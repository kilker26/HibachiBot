"""High-level Hibachi API helpers backed by the official SDK."""
from __future__ import annotations

import logging
import sys
from dataclasses import dataclass, asdict
from decimal import Decimal, ROUND_DOWN, getcontext
from pathlib import Path
from typing import Any, Dict, Optional, List

from .config import AccountConfig, ApiEndpoints

getcontext().prec = 36

_LOGGER = logging.getLogger(__name__)


def _ensure_sdk_path() -> None:
    sdk_path = Path(__file__).resolve().parents[1] / "temp_yule" / "python-sdk"
    if sdk_path.exists():
        sdk_str = str(sdk_path)
        if sdk_str not in sys.path:
            sys.path.insert(0, sdk_str)


_ensure_sdk_path()

try:
    from hibachi_xyz import HibachiApiClient
    from hibachi_xyz.types import FutureContract, HibachiApiError, Side
except ModuleNotFoundError as exc:  # pragma: no cover - defensive
    raise RuntimeError(
        "hibachi_xyz SDK not available. Ensure the yule-os repository is cloned "
        "and dependencies installed."
    ) from exc


@dataclass(slots=True)
class ContractInfo:
    symbol: str
    contract_id: int
    underlying_decimals: int
    settlement_decimals: int
    tick_size: Decimal
    step_size: Decimal
    min_order_size: Decimal
    min_notional: Decimal
    taker_fee_rate: Decimal
    maker_fee_rate: Decimal
    orderbook_granularities: tuple[str, ...]


class ExchangeInfoCache:
    """Caches contract metadata fetched via the official SDK."""

    def __init__(self, sdk_client: HibachiApiClient) -> None:
        self._sdk_client = sdk_client
        self._contracts: Dict[str, ContractInfo] = {}
        self._fee_config: Dict[str, Decimal] = {}

    def refresh(self) -> None:
        exchange_info = self._sdk_client.get_exchange_info()
        taker_fee = Decimal(exchange_info.feeConfig.tradeTakerFeeRate)
        maker_fee = Decimal(exchange_info.feeConfig.tradeMakerFeeRate)
        self._fee_config = {
            "tradeTakerFeeRate": taker_fee,
            "tradeMakerFeeRate": maker_fee,
        }
        contracts: Dict[str, ContractInfo] = {}
        for contract in exchange_info.futureContracts:
            contracts[contract.symbol] = _convert_contract(contract, taker_fee, maker_fee)
        self._contracts = contracts

    def get_contract(self, symbol: str) -> ContractInfo:
        if not self._contracts:
            self.refresh()
        try:
            return self._contracts[symbol]
        except KeyError as exc:  # pragma: no cover - defensive
            raise KeyError(f"Symbol {symbol} not found in exchange info cache") from exc

    @property
    def taker_fee_rate(self) -> Decimal:
        return self._fee_config.get("tradeTakerFeeRate", Decimal("0.00045"))


class AccountClient:
    """Thin wrapper around HibachiApiClient with quantity/price helpers."""

    def __init__(
        self,
        rest_endpoints: ApiEndpoints,
        account: AccountConfig,
        exchange_cache: ExchangeInfoCache,
        sdk_client: Optional[HibachiApiClient] = None,
    ) -> None:
        self._rest_endpoints = rest_endpoints
        self._account_cfg = account
        self._exchange_cache = exchange_cache
        self._sdk = sdk_client or HibachiApiClient(
            api_url=rest_endpoints.rest_base.rstrip("/"),
            data_api_url=rest_endpoints.data_base.rstrip("/"),
            account_id=int(account.account_id),
            api_key=account.api_key.strip(),
            private_key=account.secret_key.strip(),
        )


    def _reset_sdk(self) -> None:
        self._sdk = HibachiApiClient(
            api_url=self._rest_endpoints.rest_base.rstrip("/"),
            data_api_url=self._rest_endpoints.data_base.rstrip("/"),
            account_id=int(self._account_cfg.account_id),
            api_key=self._account_cfg.api_key.strip(),
            private_key=self._account_cfg.secret_key.strip(),
        )

    @property
    def account_id_number(self) -> int:
        return int(self._account_cfg.account_id)

    @property
    def name(self) -> str:
        return self._account_cfg.name

    @property
    def taker_fee_rate(self) -> Decimal:
        if self._account_cfg.taker_fee_rate_override is not None:
            return self._account_cfg.taker_fee_rate_override
        return self._exchange_cache.taker_fee_rate

    def get_account_info(self, *, retries: int = 0) -> Dict[str, Any]:  # noqa: ARG002
        info = self._sdk.get_account_info()
        return asdict(info)

    def get_open_orders(self, *, retries: int = 0) -> Any:  # noqa: ARG002
        pending = self._sdk.get_pending_orders()
        return asdict(pending)

    def place_order(
        self,
        *,
        symbol: str,
        side: str,
        order_type: str,
        quantity: Decimal,
        price: Decimal,
        max_fees_percent: Decimal,
        client_id: Optional[str] = None,
        retries: int = 0,  # noqa: ARG002
    ) -> Dict[str, Any]:
        contract = self._exchange_cache.get_contract(symbol)
        adjusted_qty = _quantize(quantity, contract.step_size)
        if adjusted_qty < contract.min_order_size:
            raise ValueError(
                f"Quantity {adjusted_qty} below min_order_size {contract.min_order_size} for {symbol}"
            )
        adjusted_price = _quantize(price, contract.tick_size)
        side_enum = Side.BID if side.upper() == "BID" else Side.ASK
        order_id: Optional[int] = None
        nonce: Optional[int] = None
        def submit() -> tuple[Optional[int], Optional[int]]:
            if order_type.upper() == "LIMIT" or adjusted_price > 0:
                return self._sdk.place_limit_order(
                    symbol=symbol,
                    quantity=float(adjusted_qty),
                    price=float(adjusted_price),
                    side=side_enum,
                    max_fees_percent=float(max_fees_percent),
                )
            return self._sdk.place_market_order(
                symbol=symbol,
                quantity=float(adjusted_qty),
                side=side_enum,
                max_fees_percent=float(max_fees_percent),
            )

        try:
            nonce, order_id = submit()
        except HibachiApiError as exc:
            message = getattr(exc, 'message', str(exc))
            if 'Invalid signature' not in message:
                raise
            _LOGGER.warning("Signature failed; resetting SDK for account %s", self.name)
            self._reset_sdk()
            nonce, order_id = submit()
        payload = {
            "order_id": str(order_id) if order_id is not None else None,
            "nonce": str(nonce) if nonce is not None else None,
            "clientId": client_id,
        }
        _LOGGER.info(
            "Placed %s %s order on %s qty=%s price=%s order_id=%s",
            side,
            order_type.upper(),
            symbol,
            adjusted_qty,
            adjusted_price,
            payload["order_id"],
        )
        return payload

    def cancel_order(
        self,
        *,
        order_id: Optional[str] = None,
        client_id: Optional[str] = None,
        retries: int = 0,  # noqa: ARG002
    ) -> Any:
        if client_id:
            _LOGGER.warning("client_id cancel not supported via SDK; ignoring client_id %s", client_id)
        if order_id is None:
            raise ValueError("order_id required when cancelling via SDK")
        return self._sdk.cancel_order(order_id=int(order_id))

    def cancel_all_orders(self, *, retries: int = 0) -> Any:  # noqa: ARG002
        return self._sdk.cancel_all_orders()

    def get_orderbook(
        self, symbol: str, *, depth: int = 5, granularity: Optional[float] = None, retries: int = 0  # noqa: ARG002
    ) -> Dict[str, Any]:
        contract = self._exchange_cache.get_contract(symbol)
        if granularity is not None:
            selected_granularity = Decimal(str(granularity))
        elif contract.orderbook_granularities:
            selected_granularity = min(
                (Decimal(str(value)) for value in contract.orderbook_granularities),
                key=lambda item: item,
            )
        else:
            selected_granularity = contract.tick_size
        book = self._sdk.get_orderbook(symbol, depth, selected_granularity)
        return {
            "bids": [
                {"price": Decimal(level.price), "quantity": Decimal(level.quantity)}
                for level in book.bid
            ],
            "asks": [
                {"price": Decimal(level.price), "quantity": Decimal(level.quantity)}
                for level in book.ask
            ],
            "granularity": selected_granularity,
        }

    def get_prices(self, symbol: str, *, retries: int = 0) -> Dict[str, Any]:  # noqa: ARG002
        price_response = self._sdk.get_prices(symbol)
        return asdict(price_response)


def _convert_contract(
    contract: FutureContract,
    taker_fee: Decimal,
    maker_fee: Decimal,
) -> ContractInfo:
    return ContractInfo(
        symbol=contract.symbol,
        contract_id=int(contract.id),
        underlying_decimals=int(contract.underlyingDecimals),
        settlement_decimals=int(contract.settlementDecimals),
        tick_size=Decimal(contract.tickSize),
        step_size=Decimal(contract.stepSize),
        min_order_size=Decimal(contract.minOrderSize),
        min_notional=Decimal(contract.minNotional),
        taker_fee_rate=taker_fee,
        maker_fee_rate=maker_fee,
        orderbook_granularities=tuple(contract.orderbookGranularities or []),
    )


def _quantize(value: Decimal, step: Decimal) -> Decimal:
    if step <= 0:
        return value
    steps = (value / step).to_integral_value(rounding=ROUND_DOWN)
    return steps * step

