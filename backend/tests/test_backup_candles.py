from datetime import date, datetime, timedelta
from decimal import Decimal

import pandas as pd
import pytest

from gold_advisor.analytics import position
from gold_advisor.assets import ASSETS, GOLD
from gold_advisor.collectors import yahoo
from gold_advisor.collectors.types import SourceSchemaError
from gold_advisor.decision import nepal
from gold_advisor.domain import NEPAL_TZ, UTC, QualityFlag, Source, Timeframe

NOW = datetime(2026, 11, 25, 3, 50, tzinfo=UTC)


def _payload(symbol="GC=F", price=3548.7, at=NOW - timedelta(minutes=5)):
    start = int(datetime(2026, 11, 25, 1, tzinfo=UTC).timestamp())
    return {"chart": {"result": [{
        "meta": {"symbol": symbol, "currency": "USD", "regularMarketPrice": price, "regularMarketTime": int(at.timestamp())},
        # 01:00 and 02:00 complete, a null gap at 03:00 not complete anyway, and a live off-grid row.
        "timestamp": [start, start + 3600, start + 7200, int((NOW - timedelta(minutes=3)).timestamp())],
        "indicators": {"quote": [{
            "open": [3550.0, 3552.0, None, 3548.0],
            "high": [3556.0, 3553.0, None, 3549.0],
            "low": [3548.0, 3540.0, None, 3547.0],
            "close": [3552.0, 3545.0, None, 3548.7],
        }]},
    }]}}


def test_yahoo_keeps_completed_bars_and_scales_them_onto_spot():
    futures = yahoo.parse(_payload(), Timeframe.H1, now=NOW, asset=GOLD)
    assert [b[0].hour for b in futures.bars] == [1, 2]
    bars = yahoo.adjust(futures, Decimal("3551.5"), NOW - timedelta(minutes=2), Timeframe.H1, GOLD)
    factor = Decimal("3551.5") / Decimal("3548.7")
    assert bars[1].close == (Decimal("3545.0") * factor).quantize(Decimal("0.0001"))
    assert bars[0].source is Source.YAHOO and bars[0].quality_flags == (QualityFlag.FUTURES_ADJUSTED,)


def test_yahoo_refuses_without_a_spot_price_close_in_time_or_for_the_wrong_symbol():
    futures = yahoo.parse(_payload(), Timeframe.H1, now=NOW, asset=GOLD)
    with pytest.raises(SourceSchemaError):
        yahoo.adjust(futures, Decimal("3551.5"), NOW - timedelta(hours=2), Timeframe.H1, GOLD)
    with pytest.raises(SourceSchemaError):
        yahoo.adjust(futures, Decimal("3700"), NOW, Timeframe.H1, GOLD)  # 4% gap: not a futures premium
    with pytest.raises(SourceSchemaError):
        yahoo.parse(_payload(symbol="SI=F"), Timeframe.H1, now=NOW, asset=GOLD)


def _pub(day: int, price: float) -> nepal.Publication:
    return nepal.Publication(date(2026, 11, day), datetime(2026, 11, day, 10, 43, tzinfo=NEPAL_TZ), price)


def test_no_next_price_estimate_when_the_newest_nepal_price_falls_in_a_gap_in_world_prices():
    # World hourly closes stop on 3 Nov (the Dukascopy block); Nepal kept publishing to 24 Nov.
    hours = pd.date_range("2026-10-01", "2026-11-03 02:00", freq="1h", tz=UTC)
    xau_by_end = pd.Series(3945.0, index=hours + timedelta(hours=1))
    fx = pd.Series(148.66, index=pd.date_range("2026-10-01", "2026-11-25", freq="1D"))
    pubs = [_pub(d, 275000.0) for d in range(1, 4)] + [_pub(24, 247900.0)]
    lag = nepal.analyse(pubs, xau_by_end, fx, 3551.5)
    assert lag.latest.rate_date == date(2026, 11, 3)  # 24 Nov is not paired with a 3 Nov world price
    assert nepal.forecast_next(lag, NOW, 0.002, lambda _: True, 100.0, date(2026, 11, 24)) is None
    assert nepal.forecast_next(lag, NOW, 0.002, lambda _: True, 100.0, date(2026, 11, 3)) is not None


def test_world_price_below_the_stored_yearly_low_is_called_the_lowest():
    d1 = pd.DataFrame({"open": [50.0] * 40, "high": [52.0] * 40, "low": [46.855] * 40, "close": [50.0] * 40},
                      index=pd.date_range("2026-09-01", periods=40, freq="1D", tz=UTC))
    # Make the low old enough that the "N days ago" sentence does not apply.
    d1.iloc[0, d1.columns.get_loc("low")] = 46.0
    p = position.position("Silver", [(date(2026, 11, 24), 3145.0)], d1, 40.64, NOW)
    assert "World silver is at its lowest price of the past year." in p.plain
    assert "-" not in p.plain.split("World")[1]
