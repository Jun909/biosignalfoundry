import math
import time
from dataclasses import dataclass, field
from datetime import date, timedelta
from functools import lru_cache

import structlog
from langchain.tools import tool

from config import FRED_API_KEY
from src.data_providers.fred import FredAPIClient

logger = structlog.get_logger()

NOT_RETRY = "Data is unavailable from the provider. Do not retry this tool call."

# FRED series each tool reads, and how often each is published. The macro data is the
# same for every company, so the tools take no ticker and FRED responses are cached.
RATE_SERIES = ("DFF", "DGS2", "DGS10", "T10Y2Y", "DFII10")
INFLATION_SERIES = ("PCEPILFE", "CPILFESL", "CPIAUCSL", "T10YIE")
ECONOMY_SERIES = ("UNRATE", "PAYEMS", "ICSA")
FINANCING_SERIES = ("BAMLH0A0HYM2", "NFCI", "VIXCLS")
FREQUENCY = {
    "DFF": "D", "DGS2": "D", "DGS10": "D", "T10Y2Y": "D", "DFII10": "D",
    "T10YIE": "D", "BAMLH0A0HYM2": "D", "VIXCLS": "D",
    "ICSA": "W", "NFCI": "W",
    "PCEPILFE": "M", "CPILFESL": "M", "CPIAUCSL": "M", "UNRATE": "M", "PAYEMS": "M",
}  # fmt: skip

# Oldest acceptable latest observation by frequency. FRED dates a monthly observation
# at the start of its month and publishes it 2-6 weeks after the month ends, so a
# healthy monthly series is normally 40-70 days "old".
STALE_DAYS = {"D": 7, "W": 14, "M": 75}
# How far back to fetch: daily and weekly series need a 12-month change plus a buffer;
# monthly ones need ~15 months before a latest month that is already ~2 months old
# (year-on-year rates, the Sahm gap).
WINDOW_DAYS = {"D": 400, "W": 400, "M": 800}

# A comparison value this far before its target date means the target is missing
# (e.g. CPI for October 2025 was never published); weekends and holidays stay under it.
SUBSTITUTE_GAP_DAYS = 10
# A 3-month move smaller than this is called steady (Fed funds moves in 0.25 steps).
RATE_STEADY_PP = 0.15
# Momentum: 3-month annualized inflation vs the year-on-year rate.
INFLATION_MOMENTUM_PP = 0.3
# Sahm rule: a gap of 0.5pp or more has signalled every US recession since 1970.
SAHM_THRESHOLD_PP = 0.5
CURVE_FLAT_BELOW_PP = 0.25
MIN_PERCENTILE_OBSERVATIONS = 20


@lru_cache(maxsize=1)
def _fred_client() -> FredAPIClient:
    """One shared instance, so its rate limiter sees every call."""
    if not FRED_API_KEY:
        raise RuntimeError("FRED_API_KEY is not set")
    return FredAPIClient(api_key=FRED_API_KEY)


# ---------------------------------------------------------------------------
# Loading and small helpers
# ---------------------------------------------------------------------------
@dataclass
class Loaded:
    """One FRED series: real observations (oldest first), or why there are none."""

    obs: list[tuple[date, float]] = field(default_factory=list)
    error: str | None = None  # the provider failed
    note: str | None = None  # the provider answered but the data is unusable


def _parse_date(value) -> date | None:
    try:
        return date.fromisoformat(str(value)[:10])
    except ValueError:
        return None


def _to_float(value) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return None if math.isnan(number) else number


def _observations(rows) -> list[tuple[date, float]]:
    """(date, value) pairs with a real value, oldest first. FRED marks holidays and
    unpublished months as NaN; those are dropped."""
    obs = []
    for row in rows or []:
        d, v = _parse_date(row.get("date")), _to_float(row.get("value"))
        if d is not None and v is not None:
            obs.append((d, v))
    obs.sort()
    return obs


def _process_series(series_id: str, rows, today: date) -> Loaded:
    obs = _observations(rows)
    if not obs:
        return Loaded(note="no observations")
    age = (today - obs[-1][0]).days
    limit = STALE_DAYS[FREQUENCY[series_id]]
    if age > limit:
        return Loaded(note=f"latest observation {obs[-1][0]} is {age} days old")
    return Loaded(obs=obs)


def _load(series_id: str, today: date) -> Loaded:
    start = today - timedelta(days=WINDOW_DAYS[FREQUENCY[series_id]])
    try:
        raw = _fred_client().get_series(series_id, observation_start=start)
    except RuntimeError as e:
        return Loaded(error=str(e))
    if not raw.get("ok"):
        return Loaded(error=str(raw.get("error") or "Unknown error")[:200])
    return _process_series(series_id, raw.get("data"), today)


def _round(value: float | None, digits: int = 2) -> float | None:
    return None if value is None else round(value, digits)


def _on_or_before(obs, target: date) -> tuple[date, float] | None:
    best = None
    for d, v in obs:
        if d > target:
            break
        best = (d, v)
    return best


def _value_ago(obs, days: int) -> float | None:
    """Value ``days`` before the latest observation, or None if that date is missing
    (the nearest older value would silently stretch the comparison period)."""
    target = obs[-1][0] - timedelta(days=days)
    past = _on_or_before(obs, target)
    if past is None or (target - past[0]).days > SUBSTITUTE_GAP_DAYS:
        return None
    return past[1]


def _change(obs, days: int) -> float | None:
    past = _value_ago(obs, days)
    return None if past is None else _round(obs[-1][1] - past)


def _shift_months(d: date, months: int) -> date:
    total = d.year * 12 + (d.month - 1) + months
    return date(total // 12, total % 12 + 1, 1)


def _month_exact(obs, month: date) -> float | None:
    return next((v for d, v in obs if d == month), None)


def _percentile_of_past_year(obs) -> int | None:
    """Where the latest value sits among the last 12 months (0 = lowest, 100 = highest)."""
    cutoff = obs[-1][0] - timedelta(days=365)
    window = [v for d, v in obs if d >= cutoff]
    if len(window) < MIN_PERCENTILE_OBSERVATIONS:
        return None
    return round(100 * sum(v <= window[-1] for v in window[:-1]) / (len(window) - 1))


def _unusable(loaded: Loaded) -> dict:
    reason = f"provider error: {loaded.error}" if loaded.error else loaded.note
    return {"available": False, "note": reason}


def _log(tool_name: str, start: float, result: dict):
    logger.info(
        "api_call",
        tool=tool_name,
        provider="fred",
        duration_ms=round((time.perf_counter() - start) * 1000),
        ok=result.get("ok"),
        available=result.get("available"),
        error=result.get("error"),
    )


def _envelope(loaded: dict[str, Loaded], measures: dict[str, dict]) -> dict:
    """Combine a tool's measures into one result.

    Every series failing at the provider is an error (do not retry); no usable
    measure is "no current data"; otherwise the usable measures are returned and the
    others say why they are missing.
    """
    if all(s.error for s in loaded.values()):
        first = next(iter(loaded.values())).error
        return {"ok": False, "error": first, "instruction": NOT_RETRY}
    if all(m.get("available") is False for m in measures.values()):
        notes = "; ".join(m["note"] for m in measures.values())
        return {"ok": True, "available": False, "note": notes}
    return {"ok": True, "available": True, **measures}


# ---------------------------------------------------------------------------
# Rate environment
# ---------------------------------------------------------------------------
def _trend(change: float | None) -> str | None:
    if change is None:
        return None
    if change > RATE_STEADY_PP:
        return "rising"
    if change < -RATE_STEADY_PP:
        return "falling"
    return "steady"


def _rate_measure(s: Loaded) -> dict:
    if not s.obs:
        return _unusable(s)
    change_3m = _change(s.obs, 91)
    return {
        "value": _round(s.obs[-1][1]),
        "as_of": s.obs[-1][0].isoformat(),
        "change_3m_pp": change_3m,
        "change_12m_pp": _change(s.obs, 365),
        "trend_3m": _trend(change_3m),
    }


def _process_rates(loaded: dict[str, Loaded]) -> dict:
    measures = {
        "fed_funds_rate": _rate_measure(loaded["DFF"]),
        "treasury_yield_2y": _rate_measure(loaded["DGS2"]),
        "treasury_yield_10y": _rate_measure(loaded["DGS10"]),
        "real_yield_10y": _rate_measure(loaded["DFII10"]),
    }
    curve = loaded["T10Y2Y"]
    if curve.obs:
        value = curve.obs[-1][1]
        measures["yield_curve_10y_minus_2y"] = {
            "value_pp": _round(value),
            "as_of": curve.obs[-1][0].isoformat(),
            "shape": (
                "inverted"
                if value < 0
                else "flat" if value < CURVE_FLAT_BELOW_PP else "positive"
            ),
            "change_3m_pp": _change(curve.obs, 91),
        }
    else:
        measures["yield_curve_10y_minus_2y"] = _unusable(curve)
    return measures


# ---------------------------------------------------------------------------
# Inflation
# ---------------------------------------------------------------------------
def _inflation_measure(s: Loaded) -> dict:
    """Year-on-year and 3-month annualized inflation from a price index series."""
    if not s.obs:
        return _unusable(s)
    month, latest = s.obs[-1]
    year_ago = _month_exact(s.obs, _shift_months(month, -12))
    three_ago = _month_exact(s.obs, _shift_months(month, -3))
    yoy = _round((latest / year_ago - 1) * 100) if year_ago else None
    annualized = _round(((latest / three_ago) ** 4 - 1) * 100) if three_ago else None
    out: dict = {
        "month": f"{month:%Y-%m}",
        "year_over_year_pct": yoy,
        "three_month_annualized_pct": annualized,
    }
    if yoy is None:
        out["note"] = (
            f"no {_shift_months(month, -12):%Y-%m} value (not published), so no "
            "year-on-year rate"
        )
    if yoy is not None and annualized is not None:
        gap = annualized - yoy
        out["momentum"] = (
            "accelerating"
            if gap > INFLATION_MOMENTUM_PP
            else "easing" if gap < -INFLATION_MOMENTUM_PP else "steady"
        )
    return out


def _process_inflation(loaded: dict[str, Loaded]) -> dict:
    breakeven = loaded["T10YIE"]
    return {
        "core_pce": _inflation_measure(loaded["PCEPILFE"]),
        "core_cpi": _inflation_measure(loaded["CPILFESL"]),
        "headline_cpi": _inflation_measure(loaded["CPIAUCSL"]),
        "breakeven_inflation_10y": (
            {
                "value_pct": _round(breakeven.obs[-1][1]),
                "as_of": breakeven.obs[-1][0].isoformat(),
                "change_3m_pp": _change(breakeven.obs, 91),
            }
            if breakeven.obs
            else _unusable(breakeven)
        ),
    }


# ---------------------------------------------------------------------------
# Economic backdrop
# ---------------------------------------------------------------------------
def _unemployment_measure(s: Loaded) -> dict:
    if not s.obs:
        return _unusable(s)
    out: dict = {
        "rate_pct": _round(s.obs[-1][1]),
        "month": f"{s.obs[-1][0]:%Y-%m}",
        "change_3m_pp": _change(s.obs, 91),
        "change_12m_pp": _change(s.obs, 365),
    }
    values = [v for _, v in s.obs]
    # Sahm rule: the 3-month average minus its lowest value over the previous 12 months.
    if len(values) >= 15:
        averages = [sum(values[i - 2 : i + 1]) / 3 for i in range(2, len(values))]
        gap = averages[-1] - min(averages[-13:-1])
        out["sahm_gap_pp"] = _round(gap)
        out["recession_signal"] = gap >= SAHM_THRESHOLD_PP
    return out


def _payrolls_measure(s: Loaded) -> dict:
    if len(s.obs) < 4:
        return (
            _unusable(s)
            if not s.obs
            else {"available": False, "note": "too little history"}
        )
    recent = s.obs[-4:]
    if any(_shift_months(a[0], 1) != b[0] for a, b in zip(recent, recent[1:])):
        return {"available": False, "note": "a month is missing from the recent data"}
    changes = [round(b[1] - a[1]) for a, b in zip(recent, recent[1:])]
    return {
        "month": f"{recent[-1][0]:%Y-%m}",
        "last_3_monthly_changes_thousands": changes,
        "average_monthly_change_thousands": round(sum(changes) / 3),
    }


def _claims_measure(s: Loaded) -> dict:
    if len(s.obs) < 52:
        return (
            _unusable(s)
            if not s.obs
            else {"available": False, "note": "too little history"}
        )
    four = sum(v for _, v in s.obs[-4:]) / 4
    year = sum(v for _, v in s.obs[-52:]) / 52
    return {
        "week_ending": s.obs[-1][0].isoformat(),
        "four_week_average": round(four),
        "fifty_two_week_average": round(year),
        "four_week_vs_52_week_pct": _round((four / year - 1) * 100, 1),
    }


def _process_economy(loaded: dict[str, Loaded]) -> dict:
    return {
        "unemployment": _unemployment_measure(loaded["UNRATE"]),
        "payrolls": _payrolls_measure(loaded["PAYEMS"]),
        "jobless_claims": _claims_measure(loaded["ICSA"]),
    }


# ---------------------------------------------------------------------------
# Financing conditions
# ---------------------------------------------------------------------------
def _financing_measure(s: Loaded, value_key: str, extra=None) -> dict:
    if not s.obs:
        return _unusable(s)
    value = s.obs[-1][1]
    out = {
        value_key: _round(value),
        "as_of": s.obs[-1][0].isoformat(),
        "change_3m": _change(s.obs, 91),
        "percentile_of_past_year": _percentile_of_past_year(s.obs),
    }
    if extra:
        out.update(extra(value))
    return out


def _process_financing(loaded: dict[str, Loaded]) -> dict:
    return {
        "high_yield_credit_spread": _financing_measure(
            loaded["BAMLH0A0HYM2"], "spread_pp"
        ),
        "chicago_fed_financial_conditions": _financing_measure(
            loaded["NFCI"],
            "index",
            lambda v: {"versus_average": "tighter" if v > 0 else "looser"},
        ),
        "vix": _financing_measure(loaded["VIXCLS"], "level"),
    }


# ---------------------------------------------------------------------------
# Tools
# ---------------------------------------------------------------------------
def _run(tool_name: str, series_ids: tuple[str, ...], process) -> dict:
    start = time.perf_counter()
    today = date.today()
    loaded = {sid: _load(sid, today) for sid in series_ids}
    result = _envelope(loaded, process(loaded))
    _log(tool_name, start, result)
    return result


@tool
def get_rate_environment() -> dict:
    """
    Provides the US interest rate environment: the Fed funds rate, 2-year and 10-year
    Treasury yields, the 10-year real yield (after inflation), and the yield curve
    (10-year minus 2-year). Each rate comes with its change over 3 and 12 months in
    percentage points and a 3-month trend. Rates matter most for biotech through the
    real yield. The data covers the whole market and takes no arguments.
    """
    return _run("get_rate_environment", RATE_SERIES, _process_rates)


@tool
def get_inflation_trend() -> dict:
    """
    Provides US inflation: core PCE (the measure the Fed targets), core CPI and headline
    CPI as year-over-year and 3-month annualized rates with a momentum label, and the
    market's 10-year breakeven inflation expectation. A year-over-year rate is missing
    when its base month was not published. The data covers the whole market and takes
    no arguments.
    """
    return _run("get_inflation_trend", INFLATION_SERIES, _process_inflation)


@tool
def get_economic_backdrop() -> dict:
    """
    Provides the state of the US economy: the unemployment rate with its changes and
    the Sahm recession gap, average monthly job growth over the last 3 months (in
    thousands), and weekly jobless claims against their 52-week average. The data
    covers the whole market and takes no arguments.
    """
    return _run("get_economic_backdrop", ECONOMY_SERIES, _process_economy)


@tool
def get_financing_conditions() -> dict:
    """
    Provides how easy it is for companies to raise money: the high-yield credit spread,
    the Chicago Fed financial conditions index (above 0 means tighter than average) and
    the VIX volatility index, each with its 3-month change and where it sits within
    the past year (percentile). Cash-burning biotechs depend on this to fund
    themselves. The data covers the whole market and takes no arguments.
    """
    return _run("get_financing_conditions", FINANCING_SERIES, _process_financing)
