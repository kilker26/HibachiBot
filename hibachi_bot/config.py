"""Configuration models and helpers for the Hibachi trading bot."""
from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional
import json
import logging
import os
import random

try:
    import yaml  # type: ignore
except ImportError:  # pragma: no cover - optional dependency
    yaml = None  # type: ignore




@dataclass(slots=True)
class ProxySettings:
    """Optional HTTP/HTTPS proxy configuration."""

    http: Optional[str] = None
    https: Optional[str] = None

    def as_mapping(self) -> Dict[str, str]:
        mapping: Dict[str, str] = {}
        if self.http:
            mapping['http'] = self.http
        if self.https:
            mapping['https'] = self.https
        return mapping

@dataclass(slots=True)
class OrderValueRange:
    """Min/max notional for per-account orders."""

    minimum: Decimal
    maximum: Decimal

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "OrderValueRange":
        try:
            minimum = Decimal(str(data["min"]))
            maximum = Decimal(str(data["max"]))
        except KeyError as exc:  # pragma: no cover - defensive
            raise ValueError("order_value_usd must include 'min' and 'max'") from exc
        if minimum <= 0 or maximum <= 0:
            raise ValueError("order_value_usd min/max must be positive")
        if maximum < minimum:
            raise ValueError("order_value_usd max must be >= min")
        return cls(minimum=minimum, maximum=maximum)


@dataclass(slots=True)
class RangeValue:
    """Represents a sampled range for timing-related settings."""

    minimum: Decimal
    maximum: Decimal

    def ensure_valid(self, field_name: str) -> None:
        if self.minimum < 0 or self.maximum < 0:
            raise ValueError(f"{field_name} must be non-negative")
        if self.maximum < self.minimum:
            raise ValueError(f"{field_name} max must be >= min")

    def sample(self, rng: random.Random) -> Decimal:
        if self.minimum == self.maximum:
            return self.minimum
        value = rng.uniform(float(self.minimum), float(self.maximum))
        return Decimal(str(value))


@dataclass(slots=True)
class AccountConfig:
    """Per-account authentication and preferences."""

    name: str
    account_id: str
    api_key: str
    secret_key: str
    signing_method: str = "hmac"  # or "ecdsa"
    taker_fee_rate_override: Optional[Decimal] = None
    maker_fee_rate_override: Optional[Decimal] = None

    def normalized_signing_method(self) -> str:
        method = self.signing_method.strip().lower()
        if method not in {"hmac", "ecdsa"}:
            raise ValueError(
                f"Unsupported signing_method '{self.signing_method}'. Expected 'hmac' or 'ecdsa'."
            )
        if method == "hmac":
            key_lower = self.secret_key.strip().lower()
            if key_lower.startswith("0x") and len(key_lower) in {64, 66}:
                logging.getLogger(__name__).info(
                    "Auto-switching signing_method to 'ecdsa' for account %s based on key format",
                    self.name,
                )
                return "ecdsa"
        return method

    def authorization_header(self) -> str:
        return self.api_key.strip()


@dataclass(slots=True)
class TradingSettings:
    """Runtime trading settings."""

    symbol: str
    order_value_usd: OrderValueRange
    order_duration: RangeValue
    delay_between_trading_cycles: RangeValue
    delay_between_opening_orders: RangeValue
    ltv_checks_sec: Decimal
    max_position_ltv: Decimal
    retries: int = 3
    taker_fee_buffer_bps: Decimal = Decimal("5")
    price_slippage_bps: Decimal = Decimal("10")
    hedge_size_deviation_bps: RangeValue = field(default_factory=lambda: RangeValue(Decimal('0'), Decimal('0')))
    maker_refresh_interval: RangeValue = field(default_factory=lambda: RangeValue(Decimal('1'), Decimal('1')))
    maker_price_offset_ticks: Decimal = Decimal('1')
    close_positions_on_shutdown: bool = True
    notes: Dict[str, str] = field(default_factory=dict)

    def __post_init__(self) -> None:
        self.order_duration.ensure_valid("order_duration_min")
        self.delay_between_trading_cycles.ensure_valid("delay_between_trading_cycles_min")
        self.delay_between_opening_orders.ensure_valid("delay_between_opening_orders_sec")
        self.hedge_size_deviation_bps.ensure_valid("hedge_size_deviation_bps")
        self.maker_refresh_interval.ensure_valid("maker_refresh_interval_sec")
        if self.maker_price_offset_ticks <= 0:
            raise ValueError("maker_price_offset_ticks must be positive")
        if self.ltv_checks_sec <= 0:
            raise ValueError("ltv_checks_sec must be positive")
        if self.max_position_ltv <= 0:
            raise ValueError("max_position_ltv must be positive")
        if self.retries < 0:
            raise ValueError("retries cannot be negative")


@dataclass(slots=True)
class ApiEndpoints:
    """API endpoint configuration."""

    rest_base: str = "https://api.hibachi.xyz"
    data_base: str = "https://data-api.hibachi.xyz"


@dataclass(slots=True)
class BotConfig:
    accounts: List[AccountConfig]
    trading: TradingSettings
    api: ApiEndpoints = field(default_factory=ApiEndpoints)
    proxy: Optional[ProxySettings] = None
    neutral_account_pairs: List[List[str]] = field(default_factory=list)

    def resolve_account_pairs(self) -> List[List[AccountConfig]]:
        if not self.accounts:
            raise ValueError("At least one account must be configured")
        accounts_by_name = {acct.name: acct for acct in self.accounts}
        if self.neutral_account_pairs:
            result: List[List[AccountConfig]] = []
            for pair in self.neutral_account_pairs:
                if len(pair) != 2:
                    raise ValueError("Each neutral_account_pairs entry must contain exactly 2 account names")
                try:
                    result.append([accounts_by_name[pair[0]], accounts_by_name[pair[1]]])
                except KeyError as exc:
                    raise ValueError(f"Unknown account referenced in neutral_account_pairs: {exc}") from exc
            return result
        if len(self.accounts) % 2 != 0:
            raise ValueError(
                "Number of accounts must be even or specify neutral_account_pairs explicitly for odd counts"
            )
        pairs: List[List[AccountConfig]] = []
        iterator = iter(self.accounts)
        for first in iterator:
            second = next(iterator)
            pairs.append([first, second])
        return pairs


def _ensure_decimal(value: Any, field_name: str) -> Decimal:
    try:
        return Decimal(str(value))
    except Exception as exc:  # pragma: no cover - defensive
        raise ValueError(f"Invalid decimal value for {field_name}: {value}") from exc


def _parse_range_value(value: Any, field_name: str) -> RangeValue:
    if isinstance(value, dict):
        try:
            minimum = Decimal(str(value["min"]))
            maximum = Decimal(str(value["max"]))
        except KeyError as exc:  # pragma: no cover - defensive
            raise ValueError(f"{field_name} range must include 'min' and 'max'") from exc
        return RangeValue(minimum=minimum, maximum=maximum)
    decimal_value = _ensure_decimal(value, field_name)
    return RangeValue(minimum=decimal_value, maximum=decimal_value)


def parse_trading_settings(data: Dict[str, Any]) -> TradingSettings:
    order_value = OrderValueRange.from_dict(data["order_value_usd"])
    notes = data.get("notes", {})
    return TradingSettings(
        symbol=str(data["symbol"]),
        order_value_usd=order_value,
        order_duration=_parse_range_value(data["order_duration_min"], "order_duration_min"),
        delay_between_trading_cycles=_parse_range_value(
            data.get("delay_between_trading_cycles_min", 0), "delay_between_trading_cycles_min"
        ),
        delay_between_opening_orders=_parse_range_value(
            data.get("delay_between_opening_orders_sec", 0), "delay_between_opening_orders_sec"
        ),
        ltv_checks_sec=_ensure_decimal(data["ltv_checks_sec"], "ltv_checks_sec"),
        max_position_ltv=_ensure_decimal(data["max_position_ltv"], "max_position_ltv"),
        retries=int(data.get("retries", 3)),
        taker_fee_buffer_bps=_ensure_decimal(data.get("taker_fee_buffer_bps", "5"), "taker_fee_buffer_bps"),
        price_slippage_bps=_ensure_decimal(data.get("price_slippage_bps", "10"), "price_slippage_bps"),
        close_positions_on_shutdown=bool(data.get("close_positions_on_shutdown", True)),
        hedge_size_deviation_bps=_parse_range_value(
            data.get("hedge_size_deviation_bps", 0), "hedge_size_deviation_bps"
        ),
        maker_refresh_interval=_parse_range_value(
            data.get("maker_refresh_interval_sec", data.get("delay_between_opening_orders_sec", 0)),
            "maker_refresh_interval_sec",
        ),
        maker_price_offset_ticks=_ensure_decimal(
            data.get("maker_price_offset_ticks", "1"), "maker_price_offset_ticks"
        ),
        notes=notes,
    )


def parse_accounts(data: Iterable[Dict[str, Any]]) -> List[AccountConfig]:
    accounts: List[AccountConfig] = []
    for entry in data:
        accounts.append(
            AccountConfig(
                name=str(entry["name"]),
                account_id=str(entry["account_id"]),
                api_key=str(entry["api_key"]),
                secret_key=str(entry["secret_key"]),
                signing_method=str(entry.get("signing_method", "hmac")),
                taker_fee_rate_override=
                    _ensure_decimal(entry["taker_fee_rate_override"], "taker_fee_rate_override")
                    if "taker_fee_rate_override" in entry else None,
                maker_fee_rate_override=
                    _ensure_decimal(entry["maker_fee_rate_override"], "maker_fee_rate_override")
                    if "maker_fee_rate_override" in entry else None,
            )
        )
    if not accounts:
        raise ValueError("accounts list cannot be empty")
    return accounts


def load_config(path: str | os.PathLike[str]) -> BotConfig:
    """Load configuration from JSON or YAML file."""

    file_path = Path(path)
    if not file_path.exists():
        raise FileNotFoundError(f"Config file not found: {file_path}")
    raw_text = file_path.read_text(encoding="utf-8")
    data: Dict[str, Any]
    try:
        data = json.loads(raw_text)
    except json.JSONDecodeError:
        if yaml is None:
            raise
        data = yaml.safe_load(raw_text)  # type: ignore
    accounts = parse_accounts(data["accounts"])
    trading = parse_trading_settings(data["trading"])
    api_cfg = data.get("api", {})
    api = ApiEndpoints(
        rest_base=api_cfg.get("rest_base", ApiEndpoints.rest_base),
        data_base=api_cfg.get("data_base", ApiEndpoints.data_base),
    )
    proxy_cfg = data.get("proxy")
    proxy = None
    if proxy_cfg:
        proxy = ProxySettings(
            http=proxy_cfg.get("http"),
            https=proxy_cfg.get("https"),
        )
    neutral_pairs = data.get("neutral_account_pairs", [])
    return BotConfig(accounts=accounts, trading=trading, api=api, proxy=proxy, neutral_account_pairs=neutral_pairs)


def write_example_config(path: str | os.PathLike[str]) -> None:
    """Create an annotated example configuration file."""

    example = {
        "api": {
            "rest_base": "https://api.hibachi.xyz",
            "data_base": "https://data-api.hibachi.xyz",
        },
        "accounts": [
            {
                "name": "account_long",
                "account_id": "1234567890",
                "api_key": "Bearer YOUR_API_KEY",
                "secret_key": "0xYOUR_PRIVATE_KEY",
                "signing_method": "ecdsa"
            },
            {
                "name": "account_short",
                "account_id": "0987654321",
                "api_key": "Bearer YOUR_API_KEY_2",
                "secret_key": "0xYOUR_PRIVATE_KEY_2",
                "signing_method": "ecdsa"
            }
        ],
        "neutral_account_pairs": [["account_long", "account_short"]],
        "trading": {
            "symbol": "ETH/USDT-P",
            "order_value_usd": {"min": 200, "max": 300},
            "order_duration_min": {"min": 1, "max": 5},
            "delay_between_trading_cycles_min": {"min": 1, "max": 5},
            "delay_between_opening_orders_sec": {"min": 1, "max": 5},
            "ltv_checks_sec": 30,
            "max_position_ltv": 80,
            "retries": 3,
            "taker_fee_buffer_bps": 5,
            "price_slippage_bps": 10,
            "notes": {
                "order_value_usd": "Диапазон среднего объёма позиции на аккаунт (USD)",
                "order_duration_min": "Сколько минут позиция удерживается перед закрытием",
                "delay_between_trading_cycles_min": "Пауза между циклами торговли",
                "delay_between_opening_orders_sec": "Максимальное время ожидания заполнения лимитки перед переходом ко второй сделке",
                "ltv_checks_sec": "Частота проверки LTV",
                "max_position_ltv": "Порог LTV, при достижении которого закрываем все позиции",
                "retries": "Количество повторных попыток при ошибках API",
                "taker_fee_buffer_bps": "Добавка к биржевому тейкерскому сбору (в б.п.)",
                "price_slippage_bps": "Расчётная поправка к цене при выставлении лимитных/рыночных ордеров"
            }
        }
    }
    Path(path).write_text(json.dumps(example, indent=2, ensure_ascii=False), encoding="utf-8")

