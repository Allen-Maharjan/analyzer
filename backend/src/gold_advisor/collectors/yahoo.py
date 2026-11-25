"""Yahoo Finance chart JSON for COMEX futures (GC=F, SI=F): the backup candle source when
Dukascopy refuses access.

Futures trade a little above spot (the gap changes as contracts roll), so every bar is scaled
by spot / futures measured at the same moment and flagged ``futures_adjusted``. Without a spot
price close in time to the futures price no bars are returned: unadjusted futures prices are
never stored as if they were spot.
"""

from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal

import httpx
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from gold_advisor.assets import GOLD, AssetDefinition
from gold_advisor.collectors.http import get_with_retries
from gold_advisor.collectors.types import Candle, SourceSchemaError
from gold_advisor.domain import UTC, PriceSide, QualityFlag, Source, Timeframe

URL = "https://query1.finance.yahoo.com/v8/finance/chart/{symbol}"
SYMBOLS = {"XAU/USD": "GC=F", "XAG/USD": "SI=F"}
INTERVALS = {Timeframe.M15: "15m", Timeframe.H1: "1h"}
# Yahoo keeps 15-minute bars for 60 days and hourly bars for 730.
MAX_HISTORY = {Timeframe.M15: timedelta(days=59), Timeframe.H1: timedelta(days=729)}
# The spot quote used for the adjustment must be this close in time to Yahoo's last price.
MAX_SPOT_GAP = timedelta(minutes=20)
# A futures/spot gap beyond this means a wrong symbol or a bad quote, not a normal premium.
MAX_BASIS = Decimal("0.03")
_PLACES = Decimal("0.0001")


class _Quote(BaseModel):
    open: list[float | None]
    high: list[float | None]
    low: list[float | None]
    close: list[float | None]


class _Meta(BaseModel):
    model_config = ConfigDict(extra="ignore")
    symbol: str
    currency: str
    regularMarketPrice: float = Field(gt=0)
    regularMarketTime: int = Field(gt=0)


class _Indicators(BaseModel):
    quote: list[_Quote] = Field(min_length=1)


class _Result(BaseModel):
    model_config = ConfigDict(extra="ignore")
    meta: _Meta
    timestamp: list[int] = []
    indicators: _Indicators


@dataclass(frozen=True)
class Futures:
    """Parsed response before the spot adjustment."""

    last_price: Decimal
    last_at: datetime
    bars: list[tuple[datetime, Decimal, Decimal, Decimal, Decimal]]


def parse(payload: object, timeframe: Timeframe, *, now: datetime, asset: AssetDefinition = GOLD) -> Futures:
    """Completed bars only; Yahoo leaves gaps as nulls, which are skipped."""
    try:
        result = _Result.model_validate(payload["chart"]["result"][0])  # type: ignore[index]
    except (KeyError, IndexError, TypeError, ValidationError) as exc:
        raise SourceSchemaError(f"yahoo {timeframe}: unexpected payload: {exc}") from exc
    if result.meta.symbol != SYMBOLS[asset.instrument] or result.meta.currency != "USD":
        raise SourceSchemaError(f"yahoo {timeframe}: answered for {result.meta.symbol} in {result.meta.currency}")
    q = result.indicators.quote[0]
    if not len(result.timestamp) == len(q.open) == len(q.high) == len(q.low) == len(q.close):
        raise SourceSchemaError(f"yahoo {timeframe}: series lengths differ")
    bars = []
    for ts, o, h, lo, c in zip(result.timestamp, q.open, q.high, q.low, q.close):
        if None in (o, h, lo, c):
            continue
        start = datetime.fromtimestamp(ts, tz=UTC)
        if start.timestamp() % timeframe.duration.total_seconds() or start + timeframe.duration > now:
            continue  # not on the bar grid (Yahoo's live partial row) or not finished yet
        o_, h_, l_, c_ = (Decimal(str(x)) for x in (o, h, lo, c))
        if not (0 < l_ <= min(o_, c_) and h_ >= max(o_, c_)):
            raise SourceSchemaError(f"yahoo {timeframe}: inconsistent OHLC at {start.isoformat()}")
        bars.append((start, o_, h_, l_, c_))
    return Futures(
        last_price=Decimal(str(result.meta.regularMarketPrice)),
        last_at=datetime.fromtimestamp(result.meta.regularMarketTime, tz=UTC),
        bars=bars,
    )


def adjust(futures: Futures, spot: Decimal, spot_at: datetime, timeframe: Timeframe, asset: AssetDefinition = GOLD) -> list[Candle]:
    """Scale futures bars onto spot with spot / futures measured within ``MAX_SPOT_GAP``."""
    if abs(spot_at - futures.last_at) > MAX_SPOT_GAP:
        raise SourceSchemaError(
            f"yahoo {timeframe}: no spot price within {MAX_SPOT_GAP} of the futures price "
            f"(spot {spot_at.isoformat()}, futures {futures.last_at.isoformat()})"
        )
    factor = spot / futures.last_price
    if abs(factor - 1) > MAX_BASIS:
        raise SourceSchemaError(f"yahoo {timeframe}: futures and spot differ by {float(factor - 1):+.2%}")

    def scaled(x: Decimal) -> Decimal:
        return (x * factor).quantize(_PLACES, rounding=ROUND_HALF_UP)

    return [
        Candle(
            source=Source.YAHOO,
            instrument=asset.instrument,
            timeframe=timeframe,
            bucket_start=start,
            open=scaled(o),
            high=scaled(h),
            low=scaled(lo),
            close=scaled(c),
            volume=None,
            price_side=PriceSide.MID,
            quality_flags=(QualityFlag.FUTURES_ADJUSTED,),
        )
        for start, o, h, lo, c in futures.bars
    ]


def fetch(client: httpx.Client, timeframe: Timeframe, start: datetime, end: datetime, *, now: datetime,
          asset: AssetDefinition = GOLD) -> Futures:
    if timeframe not in INTERVALS:
        raise ValueError(f"Yahoo collection does not support {timeframe}")
    start = max(start, now - MAX_HISTORY[timeframe])
    params = {"interval": INTERVALS[timeframe], "period1": int(start.timestamp()), "period2": int(end.timestamp())}
    response = get_with_retries(client, URL.format(symbol=SYMBOLS[asset.instrument]), params=params)
    return parse(response.json(), timeframe, now=now, asset=asset)
