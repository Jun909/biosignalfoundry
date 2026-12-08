"""
Probe the data providers that could feed the macro_context subagent.

Not part of the app or CI: it makes live API calls to check that each candidate FRED
series is present, fresh and clean, *before* we wrap anything as an agent tool. Raw
responses are saved as JSON so the real shape can be inspected when designing each
tool's trimming.

Candidate tools (all FRED ``get_series``) and the series each would use:
  get_rate_environment      DFF, DGS2, DGS10, T10Y2Y, DFII10
  get_inflation_trend       CPIAUCSL, CPILFESL, PCEPILFE, T10YIE
  get_economic_backdrop     UNRATE, PAYEMS, ICSA (GDPC1 fetched only to confirm skipping it)
  get_financing_conditions  BAMLH0A0HYM2, NFCI, VIXCLS

Modes (--only, comma separated):
  series     per series: frequency, history start, last observation and its age, gaps,
             latest value and 1/3/12-month changes, raw payload size (default)
  derived    the figures a tool would hand the LLM (CPI year-on-year, payroll 3-month
             average, Sahm-rule gap, ...), to sanity check against published numbers
             (default)
  revisions  how much PAYEMS and CPIAUCSL moved between first release and today, to
             decide whether point-in-time (as-of) data matters. Slow, larger downloads
  compare    cross-check FRED against Massive (treasury yields, inflation) and, with
             --with-alphavantage, Alpha Vantage (10y yield, Fed funds; uses 2 of its
             ~25 daily requests)
  limits     burst calls to find where FRED rate limits. Waits ~65s afterwards when it
             hits one, so run it on its own

Usage:
    uv run python scripts/probe_macro_providers.py [--only series,derived]
        [--series DGS10,UNRATE] [--out DIR] [--fred-delay 0.6] [--burst 150]
        [--with-alphavantage]

Needs FRED_API_KEY in .env; compare mode also uses MASSIVE_API_KEY and, optionally,
ALPHAVANTAGE_API_KEY. The wrapper caches get_series and get_series_info in Redis for
6h, so a re-run soon after another may be served from the cache (Redis is optional;
when it is down every call is live). Limits mode always calls FRED directly.
"""

import argparse
import json
import math
import os
import re
import sys
import tempfile
import time
from datetime import date, timedelta
from itertools import islice
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from dotenv import load_dotenv  # noqa: E402

load_dotenv()

from src.data_providers.fred import FredAPIClient  # noqa: E402

# (series id, candidate tool, kind). ``kind`` decides how a change is expressed:
#   rate   already a percent or spread -> change in percentage points
#   index  a price index or level      -> percent change
#   count  people / claims             -> absolute change (and percent)
#   level  an index that is not a percent (VIX, NFCI) -> plain difference
SERIES: list[tuple[str, str, str]] = [
    ("DFF", "rate_environment", "rate"),  # effective Fed funds rate, daily
    ("DGS2", "rate_environment", "rate"),  # 2-year Treasury yield
    ("DGS10", "rate_environment", "rate"),  # 10-year Treasury yield
    ("T10Y2Y", "rate_environment", "rate"),  # 10y minus 2y: negative = inverted
    ("DFII10", "rate_environment", "rate"),  # 10-year real (TIPS) yield
    ("CPIAUCSL", "inflation_trend", "index"),  # headline CPI, seasonally adjusted
    ("CPILFESL", "inflation_trend", "index"),  # core CPI (ex food and energy)
    ("PCEPILFE", "inflation_trend", "index"),  # core PCE, the Fed's target measure
    ("T10YIE", "inflation_trend", "rate"),  # 10-year breakeven inflation
    ("UNRATE", "economic_backdrop", "rate"),  # unemployment rate
    ("PAYEMS", "economic_backdrop", "count"),  # nonfarm payrolls, thousands
    ("ICSA", "economic_backdrop", "count"),  # weekly initial jobless claims
    ("GDPC1", "economic_backdrop", "index"),  # real GDP, quarterly (expected to skip)
    ("BAMLH0A0HYM2", "financing_conditions", "rate"),  # high-yield credit spread
    ("NFCI", "financing_conditions", "level"),  # Chicago Fed conditions; >0 = tighter
    ("VIXCLS", "financing_conditions", "level"),  # VIX close
]

# Oldest acceptable last observation, by FRED frequency code. FRED dates a monthly
# observation at the *start* of its month and publishes it 2-6 weeks after the month
# ends, so a healthy monthly series is normally 45-75 days "old"; weekly series lag
# about a week; a quarter is dated at its start and published about a month after it
# ends. These are first guesses for the tools' staleness rules; the probe reports the
# real ages so they can be tuned.
STALE_DAYS = {"D": 7, "W": 14, "BW": 21, "M": 75, "Q": 200}
# How far back to fetch. Daily/weekly: a 12-month change plus a buffer. Monthly and
# quarterly: the latest month is already ~2 months old, and the year-on-year rate and
# the Sahm gap need ~15 months before it.
WINDOW_DAYS = 400
WINDOW_DAYS_SLOW = 800
SLOW_FREQS = {"M", "Q", "SA", "A"}
SHORT_HISTORY_YEARS = 5  # FRED serves only ~3 years of the ICE BofA series
MAX_NAN_PCT = 10  # daily series have holiday gaps; more than this needs a look
RATE_LIMIT_BACKOFF_SECONDS = 20
CHANGE_HORIZONS = (("1m", 30), ("3m", 91), ("12m", 365))

RESULTS: list[dict] = []
METRICS: dict[str, dict] = {}
OBS: dict[str, list[tuple[date, float]]] = {}
RATE_LIMIT_HITS = {"fred": 0}
OUT_DIR = Path(tempfile.gettempdir()) / "macro_probe"
SECRETS = [
    v
    for v in (
        os.environ.get("FRED_API_KEY"),
        os.environ.get("MASSIVE_API_KEY"),
        os.environ.get("ALPHAVANTAGE_API_KEY"),
    )
    if v
]
TODAY = date.today()


def redact(text) -> str:
    text = str(text)
    for secret in SECRETS:
        text = text.replace(secret, "***")
    return text


class Pacer:
    """Keeps at least ``delay`` seconds between calls to one provider."""

    def __init__(self, delay: float):
        self.delay = delay
        self.last = 0.0

    def wait(self):
        gap = self.delay - (time.monotonic() - self.last)
        if gap > 0:
            time.sleep(gap)
        self.last = time.monotonic()


# FRED allows about 120 requests a minute; 0.6s keeps a full run under 100.
PACERS = {"fred": Pacer(0.6)}


def rate_limited(resp) -> bool:
    err = str(resp.get("error") or "").lower()
    return not resp.get("ok") and any(
        s in err for s in ("429", "rate limit", "too many", "exceeded")
    )


def run(provider: str, fn, *args, **kwargs):
    """Paced provider call; retries once after a rate-limit response.

    Returns (response, start time of the last attempt).
    """
    PACERS[provider].wait()
    started = time.monotonic()
    resp = fn(*args, **kwargs)
    if rate_limited(resp):
        RATE_LIMIT_HITS[provider] += 1
        print(
            f"   ! {provider} rate limited; sleeping "
            f"{RATE_LIMIT_BACKOFF_SECONDS}s and retrying once"
        )
        time.sleep(RATE_LIMIT_BACKOFF_SECONDS)
        PACERS[provider].wait()
        started = time.monotonic()
        resp = fn(*args, **kwargs)
    return resp, started


def record(name, resp, started, notes, count=None, quiet=False):
    elapsed = time.monotonic() - started
    raw = redact(json.dumps(resp, default=str))
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    safe = re.sub(r"[^A-Za-z0-9_.-]+", "_", name)
    (OUT_DIR / f"{safe}.json").write_text(raw)
    ok = resp.get("ok") if isinstance(resp, dict) else None
    entry = {
        "name": name,
        "ok": ok,
        "seconds": round(elapsed, 2),
        "bytes": len(raw),
        "count": count,
        "notes": notes,
        "error": redact(resp.get("error")) if resp.get("error") else None,
    }
    RESULTS.append(entry)
    if quiet:
        return entry
    flag = "OK " if ok else "ERR"
    print(
        f"[{flag}] {name:<40} {entry['seconds']:>5}s {entry['bytes']:>9}B"
        f" count={count}"
    )
    for n in notes:
        print(f"        - {n}")
    if entry["error"]:
        tag = "RATE" if rate_limited(resp) else "error"
        print(f"        ! {tag}: {entry['error'][:300]}")
    return entry


# ---------------------------------------------------------------------------
# Pure helpers over observations
# ---------------------------------------------------------------------------
def parse_date(value) -> date | None:
    try:
        return date.fromisoformat(str(value)[:10])
    except ValueError:
        return None


def to_float(value) -> float | None:
    try:
        f = float(value)
    except (TypeError, ValueError):
        return None
    return None if math.isnan(f) else f


def observations(data) -> tuple[list[tuple[date, float]], int]:
    """(date, value) pairs with a real value, oldest first, and the count of gaps."""
    obs, gaps = [], 0
    for row in data or []:
        d, v = parse_date(row.get("date")), to_float(row.get("value"))
        if d is None:
            continue
        if v is None:
            gaps += 1
        else:
            obs.append((d, v))
    obs.sort()
    return obs, gaps


def on_or_before(
    obs: list[tuple[date, float]], target: date
) -> tuple[date, float] | None:
    best = None
    for d, v in obs:
        if d > target:
            break
        best = (d, v)
    return best


def exact(obs: list[tuple[date, float]], target: date) -> float | None:
    return next((v for d, v in obs if d == target), None)


def shift_months(d: date, months: int) -> date:
    total = d.year * 12 + (d.month - 1) + months
    return date(total // 12, total % 12 + 1, 1)


# A comparison value further than this before its target date means the target is
# missing (e.g. CPI for Oct 2025, never published during the government shutdown).
# Weekends and holidays stay well under it.
SUBSTITUTE_GAP_DAYS = 10


def change(obs, days: int, kind: str) -> str:
    """Change since ``days`` ago; ends in ``*`` when the value at that date was missing
    and an older one was used instead (so a "12m" change may really span 13 months)."""
    if not obs:
        return "-"
    last_d, last_v = obs[-1]
    target = last_d - timedelta(days=days)
    past = on_or_before(obs, target)
    if past is None:
        return "n/a"
    past_d, past_v = past
    mark = "*" if (target - past_d).days > SUBSTITUTE_GAP_DAYS else ""
    if kind == "rate":
        return f"{last_v - past_v:+.2f}pp{mark}"
    if kind == "level":
        return f"{last_v - past_v:+.2f}{mark}"
    if past_v == 0:
        return "n/a"
    pct = (last_v / past_v - 1) * 100
    if kind == "count":
        return f"{last_v - past_v:+,.0f} ({pct:+.1f}%){mark}"
    return f"{pct:+.2f}%{mark}"


def pct_rank(obs, days: int = 365) -> int | None:
    """Where the latest value sits within the last ``days`` (0 = low, 100 = high)."""
    if not obs:
        return None
    cutoff = obs[-1][0] - timedelta(days=days)
    window = [v for d, v in obs if d >= cutoff]
    if len(window) < 2:
        return None
    latest = window[-1]
    return round(100 * sum(v <= latest for v in window[:-1]) / (len(window) - 1))


# ---------------------------------------------------------------------------
# Modes
# ---------------------------------------------------------------------------
def probe_series(fred: FredAPIClient, series_ids: list[tuple[str, str, str]]):
    print("\n===== SERIES =====")
    for sid, tool, kind in series_ids:
        info_resp, started = run("fred", fred.get_series_info, sid)
        info = info_resp.get("data") if info_resp.get("ok") else {}
        info = info if isinstance(info, dict) else {}
        freq = str(info.get("frequency_short") or "?")
        notes = [
            f"{info.get('title', '?')} [{freq}, {info.get('units_short', '?')}, "
            f"{info.get('seasonal_adjustment_short', '?')}] -> {tool}",
            f"history from {str(info.get('observation_start'))[:10]}, "
            f"last_updated {info.get('last_updated')}",
        ]
        if "copyright" in str(info.get("notes", "")).lower():
            notes.append("notes mention copyright: check the redistribution terms")
        record(f"info_{sid}", info_resp, started, notes, quiet=True)

        window = WINDOW_DAYS_SLOW if freq in SLOW_FREQS else WINDOW_DAYS
        start = TODAY - timedelta(days=window)
        resp, started = run("fred", fred.get_series, sid, observation_start=start)
        obs, gaps = observations(resp.get("data") if resp.get("ok") else [])
        OBS[sid] = obs
        m: dict = {
            "tool": tool,
            "freq": freq,
            "history_from": str(info.get("observation_start"))[:10],
            "n": len(obs),
            "gaps": gaps,
        }
        issues = []
        if obs:
            last_d, last_v = obs[-1]
            age = (TODAY - last_d).days
            limit = STALE_DAYS.get(freq)
            m.update(last=last_d.isoformat(), age=age, limit=limit, latest=last_v)
            for label, days in CHANGE_HORIZONS:
                m[label] = change(obs, days, kind)
            if limit is not None and age > limit:
                issues.append(f"STALE: last observation {age}d old (limit {limit}d)")
            if limit is None:
                issues.append(f"unknown frequency {freq!r}: no staleness limit")
            info_end = parse_date(info.get("observation_end"))
            if info_end and info_end != last_d:
                issues.append(
                    f"info says observation_end {info_end}, last real value {last_d}"
                )
            gap_pct = round(100 * gaps / (gaps + len(obs)))
            if gap_pct > MAX_NAN_PCT:
                issues.append(f"{gap_pct}% of the window is missing values")
            history = parse_date(info.get("observation_start"))
            if history and (TODAY - history).days < SHORT_HISTORY_YEARS * 365:
                issues.append(f"short history: starts {history}")
            m["issues"] = issues
            notes = [
                f"last {last_d} ({age}d old, limit {limit}d), latest {last_v}, "
                f"gaps {gaps}",
                "change " + ", ".join(f"{k} {m[k]}" for k, _ in CHANGE_HORIZONS),
            ] + issues
        else:
            m["issues"] = issues = ["no observations"]
            notes = issues
        METRICS[sid] = m
        record(f"series_{sid}", resp, started, notes, count=len(obs))

    print(
        f"\n{'series':<13}{'tool':<21}{'f':<3}{'last obs':<11}{'age':>5}{'lim':>5} "
        f"{'latest':>10} {'1m':>16} {'3m':>16} {'12m':>16}  history"
    )
    for sid, _, _ in series_ids:
        m = METRICS.get(sid, {})
        flag = " !" if m.get("issues") else ""
        latest = m.get("latest")
        print(
            f"{sid:<13}{m.get('tool', ''):<21}{m.get('freq', ''):<3}"
            f"{m.get('last', '-'):<11}{m.get('age', '-'):>5}{m.get('limit', '-'):>5} "
            f"{latest if latest is not None else '-':>10} {m.get('1m', '-'):>16} "
            f"{m.get('3m', '-'):>16} {m.get('12m', '-'):>16}  "
            f"{m.get('history_from', '-')}{flag}"
        )


def ensure_obs(fred: FredAPIClient, sid: str) -> list[tuple[date, float]]:
    """Observations from series mode, or a fresh fetch (long window: the frequency
    is unknown without an extra info call)."""
    if sid not in OBS:
        resp, started = run(
            "fred",
            fred.get_series,
            sid,
            observation_start=TODAY - timedelta(days=WINDOW_DAYS_SLOW),
        )
        OBS[sid], _ = observations(resp.get("data") if resp.get("ok") else [])
        record(f"series_{sid}", resp, started, [], count=len(OBS[sid]), quiet=True)
    return OBS[sid]


def yoy_and_annualized(obs) -> str:
    if not obs:
        return "no data"
    d, v = obs[-1]
    year_d, three_d = shift_months(d, -12), shift_months(d, -3)
    year_ago, three_ago = exact(obs, year_d), exact(obs, three_d)
    yoy = (
        f"{(v / year_ago - 1) * 100:.2f}%"
        if year_ago
        else f"n/a (no value for {year_d:%b %Y})"
    )
    ann = (
        f"{((v / three_ago) ** 4 - 1) * 100:.2f}%"
        if three_ago
        else f"n/a (no value for {three_d:%b %Y})"
    )
    return f"{d:%b %Y}: year-on-year {yoy}, 3-month annualized {ann}"


def probe_derived(fred: FredAPIClient):
    """The figures a tool would compute; compare them with the published headlines."""
    print("\n===== DERIVED (what the tools would hand the LLM) =====")
    o = {sid: ensure_obs(fred, sid) for sid, _, _ in SERIES if sid != "GDPC1"}

    def latest(sid):
        return f"{o[sid][-1][1]:.2f} ({o[sid][-1][0]})" if o[sid] else "no data"

    print("rate_environment")
    print(f"  Fed funds {latest('DFF')}, 12m {change(o['DFF'], 365, 'rate')}")
    print(f"  2y {latest('DGS2')}, 10y {latest('DGS10')}")
    curve = o["T10Y2Y"][-1][1] if o["T10Y2Y"] else None
    shape = (
        "no data"
        if curve is None
        else "inverted" if curve < 0 else "flat" if curve < 0.25 else "positive"
    )
    print(f"  curve 10y-2y {latest('T10Y2Y')} -> {shape}")
    print(
        f"  10y real yield {latest('DFII10')}, 3m {change(o['DFII10'], 91, 'rate')}, "
        f"12m {change(o['DFII10'], 365, 'rate')}"
    )

    print("inflation_trend")
    print(f"  headline CPI  {yoy_and_annualized(o['CPIAUCSL'])}")
    print(f"  core CPI      {yoy_and_annualized(o['CPILFESL'])}")
    print(f"  core PCE      {yoy_and_annualized(o['PCEPILFE'])}")
    print(f"  10y breakeven {latest('T10YIE')}, 3m {change(o['T10YIE'], 91, 'rate')}")

    print("economic_backdrop")
    un = o["UNRATE"]
    if len(un) >= 15:
        avg3 = [sum(v for _, v in un[i - 2 : i + 1]) / 3 for i in range(2, len(un))]
        sahm = avg3[-1] - min(avg3[-13:-1])
        print(
            f"  unemployment {latest('UNRATE')}; Sahm gap {sahm:+.2f}pp "
            f"(3-month average vs its 12-month low; 0.50+ has signalled recessions)"
        )
    else:
        print(f"  unemployment {latest('UNRATE')}; too few months for the Sahm gap")
    pay = o["PAYEMS"]
    if len(pay) >= 4:
        diffs = [pay[i][1] - pay[i - 1][1] for i in range(len(pay) - 3, len(pay))]
        print(
            f"  payrolls: last 3 monthly changes {[round(x) for x in diffs]}k, "
            f"average {sum(diffs) / 3:+.0f}k/month (to {pay[-1][0]:%b %Y})"
        )
    claims = o["ICSA"]
    if len(claims) >= 52:
        four = sum(v for _, v in claims[-4:]) / 4
        year = sum(v for _, v in claims[-52:]) / 52
        print(
            f"  jobless claims 4-week average {four:,.0f} vs 52-week average "
            f"{year:,.0f} ({(four / year - 1) * 100:+.1f}%)"
        )

    print("financing_conditions")
    for sid, label in (
        ("BAMLH0A0HYM2", "high-yield spread"),
        ("NFCI", "Chicago Fed NFCI"),
        ("VIXCLS", "VIX"),
    ):
        print(
            f"  {label} {latest(sid)}, 3m {change(o[sid], 91, 'rate')}, "
            f"{pct_rank(o[sid])}th percentile of the past year"
        )


def probe_revisions(fred: FredAPIClient, months: int = 6):
    """First-release vs current values for the last few months."""
    print("\n===== REVISIONS (first release vs today) =====")
    since = TODAY - timedelta(days=31 * (months + 3))
    for sid, kind in (("PAYEMS", "count"), ("CPIAUCSL", "index")):
        resp, started = run(
            "fred", fred.get_series_all_releases, sid, realtime_start=since
        )
        rows = resp.get("data") if resp.get("ok") else []
        first: dict[date, float] = {}
        current: dict[date, float] = {}
        for row in sorted(rows or [], key=lambda r: str(r.get("realtime_start"))):
            d, v = parse_date(row.get("date")), to_float(row.get("value"))
            if d is None or v is None:
                continue
            first.setdefault(d, v)
            current[d] = v
        recent = sorted(d for d in current if d >= shift_months(TODAY, -months))
        notes = []
        for d in recent:
            delta = current[d] - first[d]
            if kind == "count":
                notes.append(
                    f"{d:%b %Y}: {first[d]:,.0f} -> {current[d]:,.0f} ({delta:+,.0f}k)"
                )
            else:
                notes.append(f"{d:%b %Y}: {first[d]} -> {current[d]} ({delta:+.3f})")
        notes.append(
            "values released before the window start count as 'first' here, so the "
            "oldest months may understate their revisions"
        )
        record(f"revisions_{sid}", resp, started, notes, count=len(rows or []))


def massive_latest(mclient, method: str, since_days: int) -> dict:
    """Newest item of a Massive economy list call, in the standard response shape.

    Filters by date instead of sorting: the endpoints default to oldest first and
    ``list_inflation`` takes no ``order`` argument.
    """
    since = (TODAY - timedelta(days=since_days)).isoformat()
    try:
        rows = list(
            islice(getattr(mclient.client, method)(date_gte=since, limit=100), 500)
        )
        items = sorted(rows, key=lambda r: str(getattr(r, "date", "")))[-1:]
        return mclient._make_response(mclient.provider, method, items)
    except Exception as e:  # noqa: BLE001 - probe: report whatever the SDK raised
        return mclient._make_error(mclient.provider, method, redact(e))


def probe_compare(fred: FredAPIClient, with_alphavantage: bool):
    print("\n===== COMPARE (FRED vs other providers) =====")
    massive_key = os.environ.get("MASSIVE_API_KEY")
    if massive_key:
        from src.data_providers.massive import MassiveAPIClient

        mclient = MassiveAPIClient(api_key=massive_key)
        dgs10, dgs2 = ensure_obs(fred, "DGS10"), ensure_obs(fred, "DGS2")
        started = time.monotonic()
        resp = massive_latest(mclient, "list_treasury_yields", 30)
        notes = []
        if resp.get("ok") and resp.get("data"):
            row = resp["data"][0]
            d = parse_date(row.get("date"))
            notes.append(
                f"Massive {d}: 2y {row.get('yield_2_year')}, 10y {row.get('yield_10_year')}"
            )
            if d:
                notes.append(
                    f"FRED   {d}: 2y {exact(dgs2, d)}, 10y {exact(dgs10, d)}"
                    f" (FRED latest {dgs10[-1][0] if dgs10 else '-'})"
                )
        record(
            "massive_treasury_yields",
            resp,
            started,
            notes,
            count=len(resp.get("data") or []),
        )

        cpi = ensure_obs(fred, "CPIAUCSL")
        started = time.monotonic()
        resp = massive_latest(mclient, "list_inflation", 150)
        notes = []
        if resp.get("ok") and resp.get("data"):
            row = resp["data"][0]
            d = parse_date(row.get("date"))
            notes.append(
                f"Massive {d}: CPI {row.get('cpi')}, YoY {row.get('cpi_year_over_year')}, "
                f"core PCE {row.get('pce_core')}"
            )
            if d:
                year_ago = exact(cpi, shift_months(d, -12))
                now = exact(cpi, d)
                yoy = (now / year_ago - 1) * 100 if now and year_ago else None
                notes.append(
                    f"FRED   {d}: CPI {now}, YoY {f'{yoy:.4f}' if yoy else 'n/a'}"
                    f" (FRED latest {cpi[-1][0] if cpi else '-'})"
                )
        record(
            "massive_inflation", resp, started, notes, count=len(resp.get("data") or [])
        )
    else:
        print("Massive skipped (no MASSIVE_API_KEY)")

    av_key = os.environ.get("ALPHAVANTAGE_API_KEY")
    if not with_alphavantage:
        print("Alpha Vantage skipped (pass --with-alphavantage; uses 2 daily requests)")
        return
    if not av_key:
        print("Alpha Vantage skipped (no ALPHAVANTAGE_API_KEY)")
        return
    from src.data_providers.alphavantage import AlphaVantageAPIClient

    av = AlphaVantageAPIClient(api_key=av_key)
    for name, call, sid in (
        ("av_treasury_10y", lambda: av.get_treasury_yield("daily", "10year"), "DGS10"),
        ("av_ffr", lambda: av.get_ffr("daily"), "DFF"),
    ):
        fred_obs = ensure_obs(fred, sid)
        started = time.monotonic()
        resp = call()
        data = resp.get("data") if resp.get("ok") else None
        # The SDK returns (DataFrame, meta): serialized as [rows, meta].
        rows = (
            data[0]
            if isinstance(data, list) and data and isinstance(data[0], list)
            else []
        )
        notes = []
        if rows:
            d, v = parse_date(rows[0].get("date")), rows[0].get("value")
            notes.append(f"Alpha Vantage {d}: {v}")
            if d:
                notes.append(
                    f"FRED {sid} {d}: {exact(fred_obs, d)}"
                    f" (FRED latest {fred_obs[-1][0] if fred_obs else '-'})"
                )
        record(name, resp, started, notes, count=len(rows))


def probe_limits(fred: FredAPIClient, burst: int):
    """Fire calls back to back until FRED refuses; reports where it stopped.

    Calls the SDK directly, skipping the wrapper's cache and its 100/min throttle,
    which would otherwise hide FRED's own limit.
    """
    print("\n===== RATE LIMITS =====")

    def raw_call() -> dict:
        try:
            fred.client.get_series_info("DFF")
            return {"ok": True}
        except Exception as e:  # noqa: BLE001 - probe: report whatever the SDK raised
            return {"ok": False, "error": str(e)}

    started = time.monotonic()
    made, error = 0, None
    for _ in range(burst):
        resp = raw_call()
        if not resp.get("ok"):
            error = redact(resp.get("error"))[:200]
            break
        made += 1
    secs = round(time.monotonic() - started, 1)
    if error:
        kind = (
            "rate limited" if rate_limited({"ok": False, "error": error}) else "failed"
        )
        print(f"fred: {made} ok in {secs}s, then {kind}: {error}")
        print("   waiting 65s for the window to reset")
        time.sleep(65)
    else:
        print(f"fred: all {made} calls ok in {secs}s (no limit hit; try --burst)")


def main():
    global OUT_DIR
    parser = argparse.ArgumentParser()
    parser.add_argument("--out", help="directory for raw JSON responses")
    parser.add_argument(
        "--only",
        default="series,derived",
        help="series,derived,revisions,compare,limits",
    )
    parser.add_argument("--series", help="comma list of FRED ids for series mode")
    parser.add_argument("--fred-delay", type=float, default=0.6)
    parser.add_argument("--burst", type=int, default=150)
    parser.add_argument("--with-alphavantage", action="store_true")
    args = parser.parse_args()
    if args.out:
        OUT_DIR = Path(args.out)
    PACERS["fred"].delay = args.fred_delay
    only = {m.strip() for m in args.only.split(",")}

    key = os.environ.get("FRED_API_KEY")
    if not key:
        sys.exit("FRED_API_KEY is not set (add it to .env)")
    fred = FredAPIClient(api_key=key)
    print(f"raw responses -> {OUT_DIR}\n")

    series = SERIES
    if args.series:
        wanted = [s.strip().upper() for s in args.series.split(",")]
        known = {sid: (sid, tool, kind) for sid, tool, kind in SERIES}
        series = [known.get(sid, (sid, "custom", "rate")) for sid in wanted]

    if "limits" in only:
        probe_limits(fred, args.burst)
    if "series" in only:
        probe_series(fred, series)
    if "derived" in only:
        probe_derived(fred)
    if "revisions" in only:
        probe_revisions(fred)
    if "compare" in only:
        probe_compare(fred, args.with_alphavantage)

    failed = [r for r in RESULTS if not r["ok"]]
    flagged = [sid for sid, m in METRICS.items() if m.get("issues")]
    print(
        f"\n{len(RESULTS)} calls, {len(failed)} returned ok=False; rate-limit retries: "
        f"{RATE_LIMIT_HITS}; series with issues: {flagged or 'none'}"
    )
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    (OUT_DIR / "_summary.json").write_text(
        redact(json.dumps({"calls": RESULTS, "series": METRICS}, indent=2, default=str))
    )


if __name__ == "__main__":
    main()
