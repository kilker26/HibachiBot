"""Trading workflow implementation for the Hibachi delta-neutral bot."""
from __future__ import annotations

import logging
import os
import random
import secrets
import time
from dataclasses import dataclass, field
from decimal import Decimal, ROUND_DOWN
from typing import Dict, Iterable, List, Optional, Tuple

from .api import AccountClient, ExchangeInfoCache, HibachiApiClient
from .config import BotConfig, ProxySettings
_LOGGER = logging.getLogger(__name__)





@dataclass(slots=True)
class PositionState:
    account: AccountClient
    symbol: str
    side: str  # 'BID' (long) or 'ASK' (short)
    quantity: Decimal
    order_id: Optional[str]
    client_id: Optional[str]
    liquidation_price: Optional[Decimal] = None
    opened_at: float = field(default_factory=time.time)

    def closing_side(self) -> str:
        return "ASK" if self.side.upper() == "BID" else "BID"


class TradingBot:
    def __init__(self, config: BotConfig) -> None:
        if not config.accounts:
            raise ValueError("At least one account configuration is required")
        self.config = config
        self._random = random.Random()
        if self.config.proxy:
            self._apply_proxy(self.config.proxy)

        primary_cfg = config.accounts[0]
        primary_sdk = HibachiApiClient(
            api_url=config.api.rest_base.rstrip("/"),
            data_api_url=config.api.data_base.rstrip("/"),
            account_id=int(primary_cfg.account_id),
            api_key=primary_cfg.api_key.strip(),
            private_key=primary_cfg.secret_key.strip(),
        )
        self._exchange_cache = ExchangeInfoCache(primary_sdk)

        self._account_clients: Dict[str, AccountClient] = {}
        self._account_clients[primary_cfg.name] = AccountClient(
            config.api,
            primary_cfg,
            self._exchange_cache,
            sdk_client=primary_sdk,
        )
        for acct_cfg in config.accounts[1:]:
            self._account_clients[acct_cfg.name] = AccountClient(
                config.api,
                acct_cfg,
                self._exchange_cache,
            )

        resolved_pairs = config.resolve_account_pairs()
        self._account_pairs: List[List[AccountClient]] = [
            [self._account_clients[pair[0].name], self._account_clients[pair[1].name]]
            for pair in resolved_pairs
        ]

    @property
    def accounts(self) -> Iterable[AccountClient]:
        return self._account_clients.values()

    def _make_client_id(self, prefix: str) -> str:
        safe_prefix = ''.join(ch if ch.isalnum() or ch == '-' else '-' for ch in prefix)
        safe_prefix = safe_prefix.strip('-')
        suffix = secrets.token_hex(4)
        base = f"{safe_prefix}-{suffix}" if safe_prefix else suffix
        return base[:32]


    def _apply_proxy(self, proxy: ProxySettings) -> None:
        mapping = proxy.as_mapping()
        for key, value in mapping.items():
            if value:
                upper_key = key.upper() + "_PROXY"
                lower_key = key.lower() + "_proxy"
                os.environ[upper_key] = value
                os.environ[lower_key] = value

    def start_trading(self, max_cycles: Optional[int] = None) -> None:
        settings = self.config.trading
        cycle_index = 0
        _LOGGER.info("Starting delta-neutral trading loop on %s", settings.symbol)
        try:
            while max_cycles is None or cycle_index < max_cycles:
                cycle_index += 1
                _LOGGER.info("Starting trading cycle #%s", cycle_index)
                self._execute_cycle(cycle_index)
                delay_min = settings.delay_between_trading_cycles.sample(self._random)
                if delay_min <= 0:
                    _LOGGER.info("Configured for a single cycle; exiting trading loop")
                    break
                if max_cycles is not None and cycle_index >= max_cycles:
                    _LOGGER.info("Reached max cycles (%s); stopping trading loop", max_cycles)
                    break
                _LOGGER.info("Sleeping %.2f minutes before next cycle", float(delay_min))
                time.sleep(float(delay_min) * 60)
        except KeyboardInterrupt:
            _LOGGER.warning("Received interrupt, shutting down trading loop")
            if settings.close_positions_on_shutdown:
                self.close_all_positions()
        except Exception:
            _LOGGER.exception("Trading loop terminated due to error")
            if settings.close_positions_on_shutdown:
                self.close_all_positions()
            raise

    def accounts_overview(self) -> List[Dict[str, object]]:
        summary: List[Dict[str, object]] = []
        retries = self.config.trading.retries
        for account in self.accounts:
            info = account.get_account_info(retries=retries)
            positions = [
                {
                    "symbol": pos.get("symbol"),
                    "direction": pos.get("direction"),
                    "quantity": pos.get("quantity"),
                    "entryNotional": pos.get("entryNotional"),
                    "unrealizedPnl": pos.get("unrealizedTradingPnl"),
                    "liquidationPrice": pos.get("liquidationPrice") or pos.get("liqPrice"),
                }
                for pos in info.get("positions", [])
            ]
            summary.append(
                {
                    "account": account.name,
                    "balance": info.get("balance"),
                    "maxWithdraw": info.get("maximalWithdraw"),
                    "positions": positions,
                }
            )
        return summary

    def close_all_positions(self) -> None:
        _LOGGER.info("Closing all open positions across accounts")
        self._exchange_cache.refresh()
        retries = self.config.trading.retries
        for account in self.accounts:
            info = account.get_account_info(retries=retries)
            for pos in info.get("positions", []):
                quantity = Decimal(str(pos.get("quantity", "0")))
                if quantity <= 0:
                    continue
                symbol = str(pos["symbol"])
                direction = str(pos.get("direction", "")).lower()
                close_side = "BID" if direction.startswith("short") else "ASK"
                max_fees = self._max_fees_percent(account)
                try:
                    account.place_order(
                        symbol=symbol,
                        side=close_side,
                        order_type="MARKET",
                        quantity=quantity,
                        price=Decimal("0"),
                        max_fees_percent=max_fees,
                        client_id=self._make_client_id(f"close-{account.name}"),
                        retries=retries,
                    )
                except HibachiApiError:
                    raise

    def _execute_cycle(self, cycle_index: int) -> None:
        settings = self.config.trading
        symbol = settings.symbol
        retries = settings.retries
        self._exchange_cache.refresh()
        self._ensure_accounts_flat(symbol, retries)
        mark_price = self._get_mark_price(symbol, retries)
        contract_meta = self._exchange_cache.get_contract(symbol)
        min_qty = contract_meta.min_order_size
        target_value = self._sample_order_value()
        quantity = target_value / mark_price
        if quantity < min_qty:
            quantity = min_qty
        order_duration_min = settings.order_duration.sample(self._random)
        max_fees = {acct.name: self._max_fees_percent(acct) for acct in self.accounts}

        open_positions: List[PositionState] = []

        offset_ticks = Decimal(settings.maker_price_offset_ticks)
        completion_tolerance = max(contract_meta.step_size, contract_meta.min_order_size)

        for long_account, short_account in self._account_pairs:
            maker_refresh_interval = max(float(settings.maker_refresh_interval.sample(self._random)), 0.05)
            hedge_delay = max(float(settings.delay_between_opening_orders.sample(self._random)), 0.0)
            post_delay = hedge_delay if hedge_delay > 0 else min(0.05, maker_refresh_interval)
            best_bid, best_ask = self._best_quotes(symbol, retries)
            if best_bid is None:
                best_bid = mark_price
            if best_ask is None:
                best_ask = mark_price
            maker_price = self._compute_maker_price(
                "BID",
                best_bid,
                best_ask,
                contract_meta.tick_size,
                offset_ticks,
                mark_price,
            )
            client_id_long = self._make_client_id(f"c{cycle_index}-L-{long_account.name}")
            maker_resp = long_account.place_order(
                symbol=symbol,
                side="BID",
                order_type="LIMIT",
                quantity=quantity,
                price=maker_price,
                max_fees_percent=max_fees[long_account.name],
                client_id=client_id_long,
                retries=retries,
            )
            maker_order_id = _extract_order_id(maker_resp)
            time.sleep(post_delay)
            client_id_short = self._make_client_id(f"c{cycle_index}-S-{short_account.name}")
            short_account.place_order(
                symbol=symbol,
                side="ASK",
                order_type="MARKET",
                quantity=quantity,
                price=Decimal("0"),
                max_fees_percent=max_fees[short_account.name],
                client_id=client_id_short,
                retries=retries,
            )
            time.sleep(0.2)
            if maker_order_id:
                try:
                    long_account.cancel_order(order_id=maker_order_id)
                except Exception:
                    pass
            long_qty = self._current_position_quantity(long_account, symbol, "BID", retries)
            short_qty = self._current_position_quantity(short_account, symbol, "ASK", retries)
            if long_qty <= 0 or short_qty <= 0:
                raise RuntimeError("Failed to mirror position across accounts")
            target_qty = min(long_qty, short_qty)
            if long_qty - target_qty > completion_tolerance:
                long_account.place_order(
                    symbol=symbol,
                    side="ASK",
                    order_type="MARKET",
                    quantity=long_qty - target_qty,
                    price=Decimal("0"),
                    max_fees_percent=max_fees[long_account.name],
                    client_id=self._make_client_id(f"c{cycle_index}-L-balance-{long_account.name}"),
                    retries=retries,
                )
                time.sleep(0.1)
                long_qty = self._current_position_quantity(long_account, symbol, "BID", retries)
            if short_qty - target_qty > completion_tolerance:
                short_account.place_order(
                    symbol=symbol,
                    side="BID",
                    order_type="MARKET",
                    quantity=short_qty - target_qty,
                    price=Decimal("0"),
                    max_fees_percent=max_fees[short_account.name],
                    client_id=self._make_client_id(f"c{cycle_index}-S-balance-{short_account.name}"),
                    retries=retries,
                )
                time.sleep(0.1)
                short_qty = self._current_position_quantity(short_account, symbol, "ASK", retries)
            open_positions.append(
                PositionState(
                    account=long_account,
                    symbol=symbol,
                    side="BID",
                    quantity=long_qty,
                    order_id=None,
                    client_id=client_id_long,
                )
            )
            open_positions.append(
                PositionState(
                    account=short_account,
                    symbol=symbol,
                    side="ASK",
                    quantity=short_qty,
                    order_id=None,
                    client_id=client_id_short,
                )
            )

        self._populate_position_details(open_positions, retries)
        breach = self._monitor_positions(open_positions, order_duration_min)
        if breach:
            _LOGGER.warning("LTV threshold hit; closing positions early")
        self._close_cycle_positions(open_positions)

    def _ensure_accounts_flat(self, symbol: str, retries: int) -> None:
        for account in self.accounts:
            info = account.get_account_info(retries=retries)
            for pos in info.get("positions", []):
                if pos.get("symbol") == symbol and Decimal(str(pos.get("quantity", "0"))) > 0:
                    raise RuntimeError(
                        f"Account {account.name} already has an active position on {symbol}; aborting cycle"
                    )

    def _populate_position_details(self, positions: List[PositionState], retries: int) -> None:
        for state in positions:
            info = state.account.get_account_info(retries=retries)
            matched = next((pos for pos in info.get("positions", []) if pos.get("symbol") == state.symbol), None)
            if not matched:
                continue
            state.quantity = Decimal(str(matched.get("quantity", state.quantity)))
            liq_price = matched.get("liquidationPrice") or matched.get("liqPrice")
            state.liquidation_price = Decimal(str(liq_price)) if liq_price else None

    def _current_position_quantity(
        self,
        account: AccountClient,
        symbol: str,
        side: str,
        retries: int,
    ) -> Decimal:
        info = account.get_account_info(retries=retries)
        for pos in info.get("positions", []):
            if pos.get("symbol") != symbol:
                continue
            direction = str(pos.get("direction", "")).lower()
            if side.upper() == "BID" and direction.startswith("long"):
                return Decimal(str(pos.get("quantity", "0")))
            if side.upper() == "ASK" and direction.startswith("short"):
                return Decimal(str(pos.get("quantity", "0")))
        return Decimal("0")

    def _wait_for_fill(
        self,
        account: AccountClient,
        symbol: str,
        side: str,
        target_qty: Decimal,
        timeout_sec: float,
        retries: int,
    ) -> Decimal:
        end_time = time.time() + timeout_sec
        best_qty = Decimal("0")
        while time.time() < end_time:
            qty = self._current_position_quantity(account, symbol, side, retries)
            best_qty = max(best_qty, qty)
            if qty >= target_qty:
                return qty
            time.sleep(1)
        return best_qty

    def _monitor_positions(self, positions: List[PositionState], duration_minutes: Decimal) -> bool:
        if not positions:
            return False
        settings = self.config.trading
        max_ltv = settings.max_position_ltv
        ltv_interval = float(settings.ltv_checks_sec)
        deadline = time.time() + float(duration_minutes) * 60
        symbol = settings.symbol
        retries = settings.retries
        breach_detected = False
        while time.time() < deadline and not breach_detected:
            time.sleep(ltv_interval)
            mark_price = self._get_mark_price(symbol, retries)
            contract_meta = self._exchange_cache.get_contract(symbol)
            min_qty = contract_meta.min_order_size
            for state in positions:
                qty = self._current_position_quantity(state.account, symbol, state.side, retries)
                if qty <= 0:
                    continue
                if state.liquidation_price is None:
                    info = state.account.get_account_info(retries=retries)
                    matched = next((pos for pos in info.get("positions", []) if pos.get("symbol") == symbol), None)
                    if matched:
                        liq = matched.get("liquidationPrice") or matched.get("liqPrice")
                        if liq:
                            state.liquidation_price = Decimal(str(liq))
                if state.liquidation_price is None:
                    continue
                ltv = self._compute_ltv(state.side, mark_price, state.liquidation_price)
                _LOGGER.debug(
                    "LTV for %s on %s: %.4f (threshold %.4f)",
                    state.account.name,
                    symbol,
                    ltv,
                    max_ltv,
                )
                if ltv >= max_ltv:
                    breach_detected = True
                    break
        return breach_detected

    def _close_cycle_positions(self, positions: List[PositionState]) -> None:
        symbol = self.config.trading.symbol
        retries = self.config.trading.retries
        contract_meta = self._exchange_cache.get_contract(symbol)
        offset_ticks = Decimal(self.config.trading.maker_price_offset_ticks)
        completion_tolerance = max(contract_meta.step_size, contract_meta.min_order_size)

        for long_account, short_account in self._account_pairs:
            long_qty = self._current_position_quantity(long_account, symbol, "BID", retries)
            short_qty = self._current_position_quantity(short_account, symbol, "ASK", retries)
            close_qty = min(long_qty, short_qty)

            if close_qty <= 0:
                if long_qty > completion_tolerance:
                    long_account.place_order(
                        symbol=symbol,
                        side="ASK",
                        order_type="MARKET",
                        quantity=long_qty,
                        price=Decimal("0"),
                        max_fees_percent=self._max_fees_percent(long_account),
                        client_id=self._make_client_id(f"close-{long_account.name}"),
                        retries=retries,
                    )
                    time.sleep(0.1)
                if short_qty > completion_tolerance:
                    short_account.place_order(
                        symbol=symbol,
                        side="BID",
                        order_type="MARKET",
                        quantity=short_qty,
                        price=Decimal("0"),
                        max_fees_percent=self._max_fees_percent(short_account),
                        client_id=self._make_client_id(f"close-{short_account.name}"),
                        retries=retries,
                    )
                    time.sleep(0.1)
                continue

            maker_refresh_interval = max(float(self.config.trading.maker_refresh_interval.sample(self._random)), 0.05)
            hedge_delay = max(float(self.config.trading.delay_between_opening_orders.sample(self._random)), 0.0)
            post_delay = hedge_delay if hedge_delay > 0 else min(0.05, maker_refresh_interval)

            best_bid, best_ask = self._best_quotes(symbol, retries)
            mark_price = self._get_mark_price(symbol, retries)
            if best_bid is None:
                best_bid = mark_price
            if best_ask is None:
                best_ask = mark_price

            maker_price = self._compute_maker_price(
                "ASK",
                best_bid,
                best_ask,
                contract_meta.tick_size,
                offset_ticks,
                mark_price,
            )

            client_id_long = self._make_client_id(f"close-{long_account.name}")
            maker_resp = long_account.place_order(
                symbol=symbol,
                side="ASK",
                order_type="LIMIT",
                quantity=close_qty,
                price=maker_price,
                max_fees_percent=self._max_fees_percent(long_account),
                client_id=client_id_long,
                retries=retries,
            )
            maker_order_id = _extract_order_id(maker_resp)

            time.sleep(post_delay)

            client_id_short = self._make_client_id(f"close-{short_account.name}")
            short_account.place_order(
                symbol=symbol,
                side="BID",
                order_type="MARKET",
                quantity=close_qty,
                price=Decimal("0"),
                max_fees_percent=self._max_fees_percent(short_account),
                client_id=client_id_short,
                retries=retries,
            )

            time.sleep(0.2)
            if maker_order_id:
                try:
                    long_account.cancel_order(order_id=maker_order_id)
                except Exception:
                    pass

            long_qty = self._current_position_quantity(long_account, symbol, "BID", retries)
            if long_qty > completion_tolerance:
                long_account.place_order(
                    symbol=symbol,
                    side="ASK",
                    order_type="MARKET",
                    quantity=long_qty,
                    price=Decimal("0"),
                    max_fees_percent=self._max_fees_percent(long_account),
                    client_id=self._make_client_id(f"close-final-{long_account.name}"),
                    retries=retries,
                )
                time.sleep(0.1)

            short_qty = self._current_position_quantity(short_account, symbol, "ASK", retries)
            if short_qty > completion_tolerance:
                short_account.place_order(
                    symbol=symbol,
                    side="BID",
                    order_type="MARKET",
                    quantity=short_qty,
                    price=Decimal("0"),
                    max_fees_percent=self._max_fees_percent(short_account),
                    client_id=self._make_client_id(f"close-final-{short_account.name}"),
                    retries=retries,
                )
                time.sleep(0.1)

    def _get_orderbook(self, symbol: str, retries: int) -> Dict[str, List[Dict[str, Decimal]]]:
        any_account = next(iter(self.accounts))
        return any_account.get_orderbook(symbol, retries=retries)

    def _best_quotes(self, symbol: str, retries: int) -> tuple[Optional[Decimal], Optional[Decimal]]:
        try:
            book = self._get_orderbook(symbol, retries)
        except Exception as exc:
            _LOGGER.warning("Unable to fetch order book for %s: %s", symbol, exc)
            return None, None
        bids = book.get("bids") or []
        asks = book.get("asks") or []
        best_bid = bids[0]["price"] if bids else None
        best_ask = asks[0]["price"] if asks else None
        return best_bid, best_ask

    @staticmethod
    def _quantize_price(price: Decimal, tick: Decimal) -> Decimal:
        if tick <= 0:
            return price
        steps = (price / tick).to_integral_value(rounding=ROUND_DOWN)
        return steps * tick

    def _compute_maker_price(
        self,
        side: str,
        best_bid: Optional[Decimal],
        best_ask: Optional[Decimal],
        tick: Decimal,
        offset_ticks: Decimal,
        fallback_price: Decimal,
    ) -> Decimal:
        price = fallback_price
        offset = offset_ticks if offset_ticks > 0 else Decimal("1")
        side_upper = side.upper()
        if side_upper == "BID":
            if best_bid is None and best_ask is None:
                price = fallback_price
            elif best_bid is None and best_ask is not None:
                price = best_ask - tick
            elif best_ask is None and best_bid is not None:
                price = best_bid
            else:
                price = best_bid + tick * offset
                limit_price = best_ask - tick
                if limit_price > best_bid:
                    price = min(price, limit_price)
                else:
                    price = best_bid
        else:
            if best_bid is None and best_ask is None:
                price = fallback_price
            elif best_ask is None and best_bid is not None:
                price = best_bid
            elif best_bid is None and best_ask is not None:
                price = best_ask
            else:
                price = best_ask - tick * offset
                limit_price = best_bid + tick
                if limit_price < best_ask:
                    price = max(price, limit_price)
                else:
                    price = best_ask
        price = max(price, tick)
        price = self._quantize_price(price, tick)
        if side_upper == "BID" and best_ask is not None and price >= best_ask:
            price = self._quantize_price(best_ask - tick, tick)
        if side_upper == "ASK" and best_bid is not None and price <= best_bid:
            price = self._quantize_price(best_bid + tick, tick)
        if price <= 0:
            price = tick
        return price

    def _get_mark_price(self, symbol: str, retries: int) -> Decimal:
        any_account = next(iter(self.accounts))
        data = any_account.get_prices(symbol, retries=retries)
        try:
            return Decimal(str(data["markPrice"]))
        except KeyError as exc:
            raise ValueError(f"markPrice missing in response for {symbol}: {data}") from exc

    def _sample_order_value(self) -> Decimal:
        order_range = self.config.trading.order_value_usd
        sample = self._random.uniform(float(order_range.minimum), float(order_range.maximum))
        return Decimal(str(sample))

    def _max_fees_percent(self, account: AccountClient) -> Decimal:
        buffer_fraction = Decimal(self.config.trading.taker_fee_buffer_bps) / Decimal("10000")
        return account.taker_fee_rate + buffer_fraction

    @staticmethod
    def _compute_ltv(side: str, mark_price: Decimal, liquidation_price: Decimal) -> Decimal:
        if side.upper() == "ASK":
            return (mark_price / liquidation_price) * Decimal(100)
        return (liquidation_price / mark_price) * Decimal(100)


def _extract_order_id(response: object) -> Optional[str]:
    if isinstance(response, dict):
        return response.get("order_id") or response.get("orderId")  # type: ignore[return-value]
    return None


