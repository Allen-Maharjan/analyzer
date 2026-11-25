"""Collection jobs: fetch from a source, persist, and record the run.

Each job is idempotent, so overlapping windows and retries are safe. The run record is
written in its own transaction so a failed collection is still visible in source health.
"""

import logging
import time
from collections.abc import Callable
from dataclasses import replace
from datetime import date, datetime, timedelta

from sqlalchemy import func, select

from gold_advisor import quotes
from gold_advisor.assets import ASSETS, AssetDefinition, GOLD
from gold_advisor.collectors import dukascopy, fenegosida, fomc, fred, gold_api, nrb, swissquote, yahoo
from gold_advisor.collectors.http import make_client
from gold_advisor.collectors.types import Candle, CollectionResult, SpotQuote
from gold_advisor.config import get_settings
from gold_advisor.domain import (
    DERIVED_TIMEFRAMES,
    NEPAL_TZ,
    UTC,
    Instrument,
    MassUnit,
    Metal,
    PriceSide,
    QualityFlag,
    Purity,
    RunStatus,
    Source,
    Timeframe,
)
from gold_advisor.market import is_xau_open, last_open_instant
from gold_advisor.persistence import market_data, repository
from gold_advisor.persistence.db import session_scope
from gold_advisor.persistence.models import (
    CandleRow,
    CollectionRunRow,
    FxRateRow,
    LocalMetalRateRow,
    MacroObservationRow,
)
from gold_advisor.resample import bucket_start, derive

log = logging.getLogger(__name__)

# How far back each incremental run re-reads, so late revisions are picked up.
CANDLE_OVERLAP_BARS = 3
FX_OVERLAP_DAYS = 3
MACRO_OVERLAP_DAYS = 30
NEPAL_HISTORY_PAUSE_SECONDS = 1.0
CANDLE_CHUNK = {Timeframe.M15: timedelta(days=15), Timeframe.H1: timedelta(days=60), Timeframe.D1: timedelta(days=730)}


def _now() -> datetime:
    return datetime.now(UTC)


def run_job(job: str, source: Source, work: Callable[[], CollectionResult]) -> CollectionResult:
    with session_scope() as session:
        run = CollectionRunRow(source=source.value, job=job, status=RunStatus.RUNNING.value, started_at=_now())
        session.add(run)
    try:
        result = work()
    except Exception as exc:
        log.exception("job %s failed", job)
        with session_scope() as session:
            row = session.get(CollectionRunRow, run.id)
            row.status, row.finished_at, row.error = RunStatus.FAILED.value, _now(), f"{type(exc).__name__}: {exc}"[:2000]
        raise
    with session_scope() as session:
        row = session.get(CollectionRunRow, run.id)
        row.status, row.finished_at = RunStatus.SUCCESS.value, _now()
        row.rows_inserted, row.rows_revised, row.rows_unchanged = result.inserted, result.revised, result.unchanged
        row.notes = sorted(set(result.notes))[:50]
    return result


# --- Live spot ---------------------------------------------------------------------------

SPOT_SOURCES = ((Source.GOLD_API, gold_api.fetch), (Source.SWISSQUOTE, swissquote.fetch))


def _fetch_spot(fetch, asset: AssetDefinition, **kwargs):
    with make_client() as client:
        return fetch(client, now=_now(), asset=asset, **kwargs)


def save_checked_quote(quote: SpotQuote, other: SpotQuote | None, asset: AssetDefinition) -> CollectionResult:
    """Store a quote with the cross-check flags from ``quotes.flags``: against the previous usable
    stored quote and against the other source's quote from the same run."""
    with session_scope() as session:
        prev = market_data.latest_quote(session, asset, tuple(s for s, _ in SPOT_SOURCES))
        extra = quotes.flags(
            float(quote.price),
            quote.observed_at,
            (float(prev.price), prev.observed_at) if prev else None,
            (float(other.price), other.observed_at) if other else None,
        )
        flagged = replace(quote, quality_flags=tuple(dict.fromkeys((*quote.quality_flags, *extra))))
        return repository.save_spot_quote(session, flagged)


def collect_gold_spot(asset: AssetDefinition = GOLD) -> CollectionResult:
    """Both sources every run, so they can be cross-checked. Each source's failure is recorded on
    its own run row; this fails only when neither source gave a price. Each price keeps its source."""
    fetched: dict[Source, SpotQuote | Exception] = {}
    for source, fetch in SPOT_SOURCES:
        try:
            fetched[source] = _fetch_spot(fetch, asset)
        except Exception as exc:  # noqa: BLE001 - recorded below in collection_runs
            fetched[source] = exc
    total, saved = CollectionResult(), 0
    for source, item in fetched.items():
        other = next((q for s, q in fetched.items() if s is not source and isinstance(q, SpotQuote)), None)

        def work(item=item, other=other) -> CollectionResult:
            if isinstance(item, Exception):
                raise item
            return save_checked_quote(item, other, asset)

        try:
            total.add(run_job(asset.job(f"{source.value}.spot"), source, work))
            saved += 1
        except Exception:  # noqa: BLE001 - failure already recorded in collection_runs
            continue
    if not saved:
        raise RuntimeError(f"no world {asset.label.lower()} price from either source")
    return total


# --- Nepal published rates ---------------------------------------------------------------


def _nepal_today() -> date:
    return _now().astimezone(NEPAL_TZ).date()


def has_nepal_rate_for(day: date, asset: AssetDefinition = GOLD) -> bool:
    with session_scope() as session:
        return session.scalar(
            select(func.count()).where(
                LocalMetalRateRow.source == Source.FENEGOSIDA.value,
                LocalMetalRateRow.metal == asset.metal.value,
                LocalMetalRateRow.purity == asset.purity.value,
                LocalMetalRateRow.unit == MassUnit.TOLA.value,
                LocalMetalRateRow.rate_date == day,
            )
        ) > 0


def has_usd_rate_for(day: date) -> bool:
    with session_scope() as session:
        return session.scalar(
            select(func.count()).where(
                FxRateRow.source == Source.NRB.value, FxRateRow.currency == "USD", FxRateRow.rate_date == day
            )
        ) > 0


def _skipped(reason: str) -> CollectionResult:
    return CollectionResult(notes=[f"skipped: {reason}"])


def collect_nepal_today(force: bool = False) -> CollectionResult:
    """Nepal publishes once a day. Scheduled runs stop calling the source once today's rate
    is stored; ``force`` (the refresh button) always calls it, which also picks up corrections."""
    if not force and all(has_nepal_rate_for(_nepal_today(), asset) for asset in ASSETS.values() if asset.metal is not None):
        return _skipped("today's Nepal rate already stored")

    def work() -> CollectionResult:
        from gold_advisor import news_service

        with fenegosida.make_fenegosida_client() as client:
            rates, notes = fenegosida.fetch_today(client)
        today = _nepal_today()
        with session_scope() as session:
            before = news_service.today_prices(session, today)
            result = repository.save_local_rates(session, rates)
            # Same transaction: a news job exists exactly when today's price was inserted or revised.
            queued = news_service.enqueue_for_price_changes(session, before, news_service.today_prices(session, today), today, _now())
        result.notes.extend(notes)
        result.notes.extend(f"news refresh queued for {asset_id}" for asset_id in queued)
        return result

    return run_job("fenegosida.today", Source.FENEGOSIDA, work)


def _month_starts_back(today: date, months: int) -> list[date]:
    out, year, month = [], today.year, today.month
    for _ in range(months):
        out.append(date(year, month, 1))
        year, month = (year, month - 1) if month > 1 else (year - 1, 12)
    return out


def collect_nepal_history(months: int | None = None) -> CollectionResult:
    months = months or get_settings().backfill_nepal_months

    def work() -> CollectionResult:
        total = CollectionResult()
        with fenegosida.make_fenegosida_client() as client:
            for month_start in _month_starts_back(_now().astimezone(NEPAL_TZ).date(), months):
                rates, notes = fenegosida.fetch_month(client, month_start)
                with session_scope() as session:
                    total.add(repository.save_local_rates(session, rates))
                total.notes.extend(notes)
                time.sleep(NEPAL_HISTORY_PAUSE_SECONDS)
        return total

    return run_job("fenegosida.history", Source.FENEGOSIDA, work)


# --- NRB USD/NPR -------------------------------------------------------------------------


def collect_fx(force: bool = False) -> CollectionResult:
    """NRB publishes once a day; same skip rule as ``collect_nepal_today``."""
    if not force and has_usd_rate_for(_nepal_today()):
        return _skipped("today's NRB rate already stored")

    def work() -> CollectionResult:
        today = _nepal_today()
        with session_scope() as session:
            latest = session.scalar(
                select(func.max(FxRateRow.rate_date)).where(FxRateRow.source == Source.NRB.value)
            )
        start = latest - timedelta(days=FX_OVERLAP_DAYS) if latest else today - timedelta(days=get_settings().backfill_fx_days)
        total = CollectionResult()
        with nrb.make_nrb_client() as client:
            for rates in nrb.fetch_range(client, start, today):
                with session_scope() as session:
                    total.add(repository.save_fx_rates(session, rates))
        return total

    return run_job("nrb.fx", Source.NRB, work)


# --- FRED yields -------------------------------------------------------------------------


def collect_macro() -> CollectionResult:
    settings = get_settings()

    def work() -> CollectionResult:
        total = CollectionResult()
        today = _now().date()
        with make_client() as client:
            for series_id in settings.fred_series:
                with session_scope() as session:
                    latest = session.scalar(
                        select(func.max(MacroObservationRow.obs_date)).where(
                            MacroObservationRow.source == Source.FRED.value,
                            MacroObservationRow.series_id == series_id,
                        )
                    )
                start = (
                    latest - timedelta(days=MACRO_OVERLAP_DAYS)
                    if latest
                    else today.replace(year=today.year - settings.backfill_macro_years)
                )
                observations = fred.fetch(client, series_id, start)
                with session_scope() as session:
                    total.add(repository.save_macro(session, observations))
        return total

    return run_job("fred.yields", Source.FRED, work)


# --- Dukascopy candles and derived bars --------------------------------------------------


def _backfill_start(timeframe: Timeframe, now: datetime) -> datetime:
    s = get_settings()
    window = {
        Timeframe.M15: timedelta(days=s.backfill_m15_days),
        Timeframe.H1: timedelta(days=s.backfill_hourly_days),
        Timeframe.D1: timedelta(days=365 * s.backfill_daily_years),
    }[timeframe]
    return bucket_start(now - window, Timeframe.D1)


def _latest_bucket(timeframe: Timeframe, asset: AssetDefinition = GOLD) -> datetime | None:
    """Newest bar from any candle source, so the primary and the backup never store the same bucket."""
    with session_scope() as session:
        return session.scalar(
            select(func.max(CandleRow.bucket_start)).where(
                CandleRow.source.in_(asset.candle_sources),
                CandleRow.instrument == asset.instrument,
                CandleRow.timeframe == timeframe.value,
            )
        )


def _taken(timeframe: Timeframe, asset: AssetDefinition, source: Source, since: datetime) -> set[datetime]:
    """Buckets since ``since`` already stored under another candle source."""
    with session_scope() as session:
        return set(session.scalars(
            select(CandleRow.bucket_start).where(
                CandleRow.source.in_([s for s in asset.candle_sources if s != source.value]),
                CandleRow.instrument == asset.instrument,
                CandleRow.timeframe == timeframe.value,
                CandleRow.bucket_start >= since,
            )
        ).all())


def _save_new(candles: list[Candle], timeframe: Timeframe, asset: AssetDefinition, source: Source) -> CollectionResult:
    """Save bars, skipping buckets another candle source already holds (one source per bucket)."""
    if not candles:
        return CollectionResult()
    taken = _taken(timeframe, asset, source, min(c.bucket_start for c in candles))
    with session_scope() as session:
        return repository.save_candles(session, [c for c in candles if c.bucket_start not in taken])


def collect_candles(timeframe: Timeframe, asset: AssetDefinition = GOLD) -> CollectionResult:
    def work() -> CollectionResult:
        now = _now()
        latest = _latest_bucket(timeframe, asset)
        start = latest - CANDLE_OVERLAP_BARS * timeframe.duration if latest else _backfill_start(timeframe, now)
        total = CollectionResult()
        chunk_start = start
        while chunk_start < now:
            chunk_end = min(now, chunk_start + CANDLE_CHUNK[timeframe])
            candles = dukascopy.fetch(timeframe, chunk_start, chunk_end, now=now, asset=asset)
            total.add(_save_new(candles, timeframe, asset, Source.DUKASCOPY))
            chunk_start = chunk_end
        for target, underlying in DERIVED_TIMEFRAMES.items():
            if underlying is timeframe:
                total.add(_derive(target, now, asset))
        return total

    return run_job(asset.job(f"dukascopy.{timeframe.value}"), Source.DUKASCOPY, work)


def _live_spot(asset: AssetDefinition) -> SpotQuote:
    """A spot price fetched now (not stored), for scaling Yahoo's futures onto spot."""
    errors = []
    for _, fetch in SPOT_SOURCES:
        try:
            return _fetch_spot(fetch, asset)
        except Exception as exc:  # noqa: BLE001 - try the next source
            errors.append(f"{type(exc).__name__}: {exc}")
    raise RuntimeError(f"no spot price to adjust Yahoo futures: {'; '.join(errors)}")


def collect_backup_candles(asset: AssetDefinition = GOLD) -> CollectionResult:
    """Yahoo 15m and 1h bars after the newest stored bar, scaled onto spot. Daily bars are built
    from the hourly ones, then 4h and weekly as usual. The cycle runs this only when Dukascopy fails."""

    def work() -> CollectionResult:
        now, total = _now(), CollectionResult()
        spot = _live_spot(asset)
        with make_client() as client:
            for tf in yahoo.INTERVALS:
                latest = _latest_bucket(tf, asset)
                start = latest + tf.duration if latest else now - yahoo.MAX_HISTORY[tf]
                futures = yahoo.fetch(client, tf, start, now, now=now, asset=asset)
                bars = [c for c in yahoo.adjust(futures, spot.price, spot.observed_at, tf, asset) if c.bucket_start >= start]
                total.add(_save_new(bars, tf, asset, Source.YAHOO))
        total.add(_derive(Timeframe.D1, now, asset, Timeframe.H1, new_only=True))
        for target in DERIVED_TIMEFRAMES:
            total.add(_derive(target, now, asset))
        return total

    return run_job(asset.job("yahoo.candles"), Source.YAHOO, work)


def _derive(target: Timeframe, now: datetime, asset: AssetDefinition = GOLD, underlying_tf: Timeframe | None = None,
            new_only: bool = False) -> CollectionResult:
    underlying_tf = underlying_tf or DERIVED_TIMEFRAMES[target]
    latest_derived = _latest_bucket(target, asset)
    with session_scope() as session:
        query = select(CandleRow).where(
            CandleRow.source.in_(asset.candle_sources),
            CandleRow.instrument == asset.instrument,
            CandleRow.timeframe == underlying_tf.value,
        )
        if latest_derived is not None:
            # Daily bars built from hours (backup source): only days after the newest stored daily bar.
            since = latest_derived + target.duration if new_only else latest_derived - CANDLE_OVERLAP_BARS * target.duration
            query = query.where(CandleRow.bucket_start >= since)
        rows = session.scalars(query.order_by(CandleRow.bucket_start)).all()
    bars = [
        Candle(
            source=Source(r.source),
            instrument=r.instrument,
            timeframe=underlying_tf,
            bucket_start=r.bucket_start,
            open=r.open,
            high=r.high,
            low=r.low,
            close=r.close,
            volume=r.volume,
            price_side=PriceSide(r.price_side),
            quality_flags=tuple(QualityFlag(f) for f in r.quality_flags),
        )
        for r in rows
    ]
    if not bars:
        return CollectionResult(notes=[f"no {underlying_tf} bars to derive {target}"])
    complete_through = max(b.bucket_end for b in bars)
    # Over a market closure no further bars will arrive, so data through the close is complete.
    if not asset.calendar.is_open(now) and complete_through >= asset.calendar.last_open(now) - underlying_tf.duration:
        complete_through = now
    total = CollectionResult()
    derived = derive(bars, target, complete_through, underlying_tf)
    for source in {c.source for c in derived}:
        total.add(_save_new([c for c in derived if c.source is source], target, asset, source))
    return total


# --- Economic calendar -------------------------------------------------------------------


def collect_events() -> CollectionResult:
    def work() -> CollectionResult:
        with make_client() as client:
            events = fomc.fetch(client)
        with session_scope() as session:
            return repository.save_events(session, events)

    return run_job("federal_reserve.fomc", Source.FEDERAL_RESERVE, work)


def collect_us_releases() -> CollectionResult:
    """US inflation (CPI), jobs (NFP) and PCE release dates. Separate job so a FRED page change
    never stops the FOMC calendar."""
    from gold_advisor.collectors import us_releases

    def work() -> CollectionResult:
        with make_client() as client:
            events = us_releases.fetch(client, _now().date())
        with session_scope() as session:
            return repository.save_events(session, events)

    return run_job("fred.release_calendar", Source.FRED, work)


# --- Analysis ----------------------------------------------------------------------------


def run_analysis(asset: AssetDefinition = GOLD) -> str:
    from gold_advisor import analysis

    with session_scope() as session:
        return analysis.build(session, asset=asset).id
