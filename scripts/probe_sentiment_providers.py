"""
Probe the data providers that could feed the market_sentiment subagent.

Not part of the app or CI: it makes live API calls to check that each candidate tool's
data is present, fresh and clean, and how the providers behave under load, *before* we
wrap anything as an agent tool. Raw responses are saved as JSON so the real shape can
be inspected when designing each tool's trimming.

Candidate tools (and the provider call each would use):
  get_analyst_recommendations  Finnhub  recommendation_trends
  get_insider_transactions     Finnhub  stock_insider_transactions
  get_recent_company_news      Finnhub  company_news
                               Massive  list_ticker_news       (alternative; has sentiment)
  get_short_interest           Massive  list_short_interest

Modes (--only, comma separated):
  detail  a few contrasting tickers, every call with notes about the data (default)
  sample  28 biotechs of varying size, one summary row each, then coverage and issues
  limits  burst calls to find where each provider rate limits. Burns request budget and
          waits ~65s afterwards, so run it on its own, ideally first

Usage:
    uv run python scripts/probe_sentiment_providers.py [--only detail,sample,limits]
        [--tickers MRNA,ALDX] [--out DIR] [--finnhub-delay 1.1] [--massive-delay 0]
        [--skip-massive] [--burst 70] [--massive-burst 8]

Needs FINNHUB_API_KEY and MASSIVE_API_KEY in .env. Redis is optional (Finnhub company
profiles are cached there when it is up).
"""

import argparse
import json
import os
import re
import statistics
import sys
import tempfile
import time
from collections import Counter
from datetime import date, datetime, timedelta
from itertools import islice
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from dotenv import load_dotenv  # noqa: E402

load_dotenv()

from src.data_providers.finnhub import FinnHubAPIClient  # noqa: E402
from src.data_providers.massive import MassiveAPIClient  # noqa: E402
from src.data_providers.openfda import company_search_keys  # noqa: E402

# Contrasting tickers for detail mode: large, large, small clinical-stage, small/delisted.
FOCUS = ["MRNA", "VRTX", "CRVS", "ALDX"]
SAMPLE = [
    "MRNA", "VRTX", "REGN", "GILD", "AMGN", "BIIB", "SRPT", "INCY", "EXEL", "ACAD",
    "CORT", "ARWR", "NVAX", "ALDX", "CRVS", "ITCI", "BBIO", "ETNB", "IONS", "APLS",
    "MDGL", "INSM", "RARE", "ALNY", "NBIX", "BMRN", "ASND", "ARGX",
]  # fmt: skip

# Windows and thresholds used to flag problems.
INSIDER_WINDOW_DAYS = 365
NEWS_WINDOW_DAYS = 30
SHORT_INTEREST_RECORDS = 12
NEWS_LIMIT = 20
RECS_STALE_DAYS = 90
MIN_ANALYSTS = 3
NEWS_MANY = 50  # a Finnhub month of news this long must be capped before an LLM sees it
NEWS_MIN_RELEVANT_PCT = 50
SHORT_INTEREST_STALE_DAYS = 45
RATE_LIMIT_BACKOFF_SECONDS = 20
# Finnhub marks a "Form 4" open-market purchase P and sale S; the rest are grants,
# option exercises, tax withholding, gifts and so on.
OPEN_MARKET_CODES = {"P", "S"}
# Newswire sources: company press releases rather than independent coverage.
WIRE_SOURCES = {"business wire", "globenewswire", "pr newswire", "accesswire"}

RESULTS: list[dict] = []
TICKER_METRICS: dict[str, dict] = {}
RATE_LIMIT_HITS = {"finnhub": 0, "massive": 0}
OUT_DIR = Path(tempfile.gettempdir()) / "sentiment_probe"
SECRETS = [
    v
    for v in (os.environ.get("FINNHUB_API_KEY"), os.environ.get("MASSIVE_API_KEY"))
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


PACERS = {"finnhub": Pacer(1.1), "massive": Pacer(0.0)}


def shape(obj, depth: int = 2):
    """Compact description of a JSON structure (keys, types, list lengths)."""
    if isinstance(obj, dict):
        if depth == 0:
            return f"dict({len(obj)} keys)"
        return {k: shape(v, depth - 1) for k, v in list(obj.items())[:25]}
    if isinstance(obj, list):
        if not obj:
            return "list(0)"
        return f"list({len(obj)}) of " + (
            json.dumps(shape(obj[0], depth - 1), default=str)[:300]
            if depth
            else type(obj[0]).__name__
        )
    if isinstance(obj, str):
        return f"str({len(obj)})"
    return type(obj).__name__


def parse_date(value) -> date | None:
    if isinstance(value, (int, float)):
        return datetime.fromtimestamp(value).date()
    try:
        return date.fromisoformat(str(value)[:10])
    except ValueError:
        return None


def age_days(value) -> int | None:
    d = parse_date(value)
    return (TODAY - d).days if d else None


def normalize(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", (text or "").lower()).strip()


def rate_limited(resp) -> bool:
    err = str(resp.get("error") or "").lower()
    return not resp.get("ok") and any(
        s in err
        for s in ("429", "rate limit", "limit reached", "too many", "exceeded the max")
    )


def plan_gated(resp) -> bool:
    err = str(resp.get("error") or "").lower()
    return not resp.get("ok") and any(
        s in err
        for s in (
            "403",
            "not authorized",
            "not_authorized",
            "not entitled",
            "don't have access",
            "upgrade",
        )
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


def massive_list(mclient: MassiveAPIClient, method: str, n: int, **kwargs) -> dict:
    """First ``n`` items of a paginated Massive list call, in the standard shape.

    The wrapper's own ``list_*`` methods return the SDK's lazy paginator unconsumed,
    which is not JSON-serializable (and would page without end if it were iterated).
    """
    extra = {"ticker": kwargs.get("ticker")}
    try:
        items = list(islice(getattr(mclient.client, method)(limit=n, **kwargs), n))
        return mclient._make_response(mclient.provider, method, items, extra=extra)
    except Exception as e:  # noqa: BLE001 - probe: report whatever the SDK raised
        return mclient._make_error(mclient.provider, method, redact(e), extra=extra)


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
        return
    flag = "OK " if ok else "ERR"
    print(
        f"[{flag}] {name:<46} {entry['seconds']:>5}s {entry['bytes']:>9}B"
        f" count={count}"
    )
    for n in notes:
        print(f"        - {n}")
    if entry["error"]:
        tag = "PLAN" if plan_gated(resp) else "RATE" if rate_limited(resp) else "error"
        print(f"        ! {tag}: {entry['error'][:300]}")


# ---------------------------------------------------------------------------
# Quality checks (pure functions over a response's data)
# ---------------------------------------------------------------------------
def check_recommendations(data) -> tuple[dict, list[str]]:
    rows = [r for r in data if isinstance(r, dict)] if isinstance(data, list) else []
    if not rows:
        return {"periods": 0}, ["empty"]
    rows.sort(key=lambda r: r.get("period", ""), reverse=True)
    keys = ("strongBuy", "buy", "hold", "sell", "strongSell")

    def counts(r):
        return {k: r.get(k) or 0 for k in keys}

    latest = counts(rows[0])
    analysts = sum(latest.values())
    bullish = (latest["strongBuy"] + latest["buy"]) / analysts if analysts else None
    old = counts(rows[min(3, len(rows) - 1)])
    old_n = sum(old.values())
    old_bullish = (old["strongBuy"] + old["buy"]) / old_n if old_n else None
    age = age_days(rows[0].get("period"))
    metrics = {
        "periods": len(rows),
        "latest_period": rows[0].get("period"),
        "age_days": age,
        "analysts": analysts,
        "bullish_pct": round(100 * bullish) if bullish is not None else None,
        "bullish_change_pct": (
            round(100 * (bullish - old_bullish))
            if bullish is not None and old_bullish is not None
            else None
        ),
    }
    issues = []
    if analysts < MIN_ANALYSTS:
        issues.append(f"only {analysts} analysts")
    if age is not None and age > RECS_STALE_DAYS:
        issues.append(f"stale ({age}d old)")
    return metrics, issues


def check_insiders(data) -> tuple[dict, list[str]]:
    rows = data.get("data") if isinstance(data, dict) else data
    rows = [r for r in (rows or []) if isinstance(r, dict)]
    if not rows:
        return {"rows": 0}, ["empty"]
    codes = Counter(r.get("transactionCode") for r in rows)
    market = [r for r in rows if r.get("transactionCode") in OPEN_MARKET_CODES]
    buys = [r for r in market if r["transactionCode"] == "P"]
    sells = [r for r in market if r["transactionCode"] == "S"]
    keys = [
        (
            r.get("name"),
            r.get("transactionDate"),
            r.get("transactionCode"),
            r.get("change"),
            r.get("share"),
        )
        for r in rows
    ]
    dupes = len(keys) - len(set(keys))
    wrong_sign = sum(
        1
        for r in market
        if isinstance(r.get("change"), (int, float))
        and (
            (r["transactionCode"] == "P" and r["change"] <= 0)
            or (r["transactionCode"] == "S" and r["change"] >= 0)
        )
    )
    no_price = sum(1 for r in market if not r.get("transactionPrice"))
    filings = [r.get("filingDate") for r in rows if r.get("filingDate")]
    metrics = {
        "rows": len(rows),
        "codes": dict(codes.most_common(6)),
        "buys": len(buys),
        "sells": len(sells),
        "insiders": len({r.get("name") for r in rows}),
        "latest_filing": max(filings) if filings else None,
        "age_days": age_days(max(filings)) if filings else None,
        "duplicate_rows": dupes,
        "net_open_market_shares": round(
            sum(r.get("change") or 0 for r in market if r["transactionCode"] == "P")
            + sum(r.get("change") or 0 for r in market if r["transactionCode"] == "S")
        ),
    }
    issues = []
    if not market:
        issues.append("no open-market buys or sells (only grants/exercises/etc.)")
    if dupes:
        issues.append(f"{dupes} duplicate rows")
    if wrong_sign:
        issues.append(f"{wrong_sign} P/S rows whose share change has the wrong sign")
    if market and no_price == len(market):
        issues.append("no transaction price on any open-market row")
    return metrics, issues


def _relevance(text: str, ticker: str, keys: list[str]) -> bool:
    low = normalize(text)
    return bool(
        re.search(rf"\b{re.escape(ticker.lower())}\b", low)
        or any(normalize(k) and normalize(k) in low for k in keys)
    )


def check_news(
    items, ticker: str, keys: list[str], *, source: str
) -> tuple[dict, list[str]]:
    """``source`` is 'finnhub' or 'massive'; the two have different item shapes."""
    items = [i for i in items if isinstance(i, dict)] if isinstance(items, list) else []
    if not items:
        return {"items": 0}, ["empty"]
    if source == "finnhub":
        title = lambda i: i.get("headline", "")  # noqa: E731
        body = lambda i: i.get("summary", "")  # noqa: E731
        when = lambda i: i.get("datetime")  # noqa: E731
        tickers = lambda i: [
            t for t in (i.get("related") or "").split(",") if t
        ]  # noqa: E731
        publisher = lambda i: i.get("source")  # noqa: E731
    else:
        title = lambda i: i.get("title", "")  # noqa: E731
        body = lambda i: i.get("description", "")  # noqa: E731
        when = lambda i: i.get("published_utc")  # noqa: E731
        tickers = lambda i: i.get("tickers") or []  # noqa: E731
        publisher = lambda i: (i.get("publisher") or {}).get("name")  # noqa: E731

    n = len(items)
    headlines = [normalize(title(i)) for i in items]
    relevant = sum(
        1 for i in items if _relevance(f"{title(i)} {body(i)}", ticker, keys)
    )
    ages = [a for a in (age_days(when(i)) for i in items) if a is not None]
    publishers = Counter(publisher(i) for i in items)
    wires = sum(c for p, c in publishers.items() if (p or "").lower() in WIRE_SOURCES)
    metrics = {
        "items": n,
        "newest_age_days": min(ages) if ages else None,
        "oldest_age_days": max(ages) if ages else None,
        "relevant_pct": round(100 * relevant / n),
        "duplicate_pct": round(100 * (n - len(set(headlines))) / n),
        "multi_ticker_pct": round(
            100 * sum(1 for i in items if len(tickers(i)) > 3) / n
        ),
        "wire_pct": round(100 * wires / n),
        "empty_body_pct": round(100 * sum(1 for i in items if not body(i)) / n),
        "top_publishers": dict(publishers.most_common(4)),
    }
    if source == "massive":
        mine = [
            ins
            for i in items
            for ins in (i.get("insights") or [])
            if ins.get("ticker") == ticker
        ]
        metrics["with_insight_pct"] = round(
            100
            * sum(
                1
                for i in items
                if any(x.get("ticker") == ticker for x in i.get("insights") or [])
            )
            / n
        )
        metrics["sentiments"] = dict(Counter(x.get("sentiment") for x in mine))
    issues = []
    if metrics["relevant_pct"] < NEWS_MIN_RELEVANT_PCT:
        issues.append(f"only {metrics['relevant_pct']}% mention the company")
    if metrics["duplicate_pct"] >= 20:
        issues.append(f"{metrics['duplicate_pct']}% duplicate headlines")
    if source == "finnhub" and n >= NEWS_MANY:
        issues.append(f"{n} items in {NEWS_WINDOW_DAYS}d: must be capped")
    return metrics, issues


def check_short_interest(data) -> tuple[dict, list[str]]:
    rows = [r for r in data if isinstance(r, dict)] if isinstance(data, list) else []
    if not rows:
        return {"records": 0}, ["empty"]
    rows.sort(key=lambda r: r.get("settlement_date") or "", reverse=True)
    latest = rows[0]
    si, adv, dtc = (
        latest.get("short_interest"),
        latest.get("avg_daily_volume"),
        latest.get("days_to_cover"),
    )
    previous = rows[1].get("short_interest") if len(rows) > 1 else None
    age = age_days(latest.get("settlement_date"))
    metrics = {
        "records": len(rows),
        "latest_settlement": latest.get("settlement_date"),
        "age_days": age,
        "short_interest": si,
        "days_to_cover": dtc,
        "change_pct": (
            round(100 * (si - previous) / previous) if si and previous else None
        ),
    }
    issues = []
    if age is not None and age > SHORT_INTEREST_STALE_DAYS:
        issues.append(f"stale ({age}d old)")
    if si and adv and dtc and abs(si / adv - dtc) / dtc > 0.2:
        issues.append(f"days_to_cover {dtc} disagrees with short_interest/volume")
    if si is None:
        issues.append("short_interest missing")
    return metrics, issues


# ---------------------------------------------------------------------------
# Per-ticker probe
# ---------------------------------------------------------------------------
def probe_ticker(ticker, finn, mclient, *, quiet: bool) -> dict:
    metrics: dict = {"issues": []}
    TICKER_METRICS[ticker] = metrics

    def note(source, check_result, resp, started, extra=None, count=None):
        m, issues = check_result
        metrics[source] = m
        metrics["issues"] += [f"{source}: {i}" for i in issues]
        notes = [json.dumps(m, default=str)] + (extra or [])
        for i in issues:
            notes.append(f"ISSUE: {i}")
        record(f"{source} {ticker}", resp, started, notes, count=count, quiet=quiet)

    def failed(source, resp, started):
        label = "plan-gated" if plan_gated(resp) else "failed"
        metrics[source] = {"error": label}
        metrics["issues"].append(
            f"{source}: {label}: {redact(resp.get('error'))[:120]}"
        )
        record(f"{source} {ticker}", resp, started, [], quiet=quiet)

    profile, _ = run("finnhub", finn.company_profile2, ticker)
    profile_data = profile.get("data") or {}
    name = profile_data.get("name") or ""
    keys = [k.lower() for k in company_search_keys(name)]
    metrics["name"] = name
    metrics["industry"] = profile_data.get("finnhubIndustry")
    if not name:
        metrics["issues"].append(
            "no Finnhub profile (relevance check uses ticker only)"
        )

    resp, t = run("finnhub", finn.recommendation_trends, ticker)
    if resp.get("ok"):
        data = resp["data"]
        extra = [f"shape: {shape(data[0])}"] if data else []
        note("recs", check_recommendations(data), resp, t, extra, len(data or []))
    else:
        failed("recs", resp, t)

    start = (TODAY - timedelta(days=INSIDER_WINDOW_DAYS)).isoformat()
    resp, t = run(
        "finnhub", finn.stock_insider_transactions, ticker, start, TODAY.isoformat()
    )
    if resp.get("ok"):
        data = resp["data"]
        rows = data.get("data") if isinstance(data, dict) else data
        extra = [f"shape: {shape(rows[0])}"] if rows else []
        note("insiders", check_insiders(data), resp, t, extra, len(rows or []))
    else:
        failed("insiders", resp, t)

    start = (TODAY - timedelta(days=NEWS_WINDOW_DAYS)).isoformat()
    resp, t = run("finnhub", finn.company_news, ticker, start, TODAY.isoformat())
    if resp.get("ok"):
        data = resp["data"]
        extra = [f"shape: {shape(data[0])}"] if data else []
        note(
            "fh_news",
            check_news(data, ticker, keys, source="finnhub"),
            resp,
            t,
            extra,
            len(data or []),
        )
    else:
        failed("fh_news", resp, t)

    if mclient is None:
        return metrics

    resp, t = run(
        "massive",
        massive_list,
        mclient,
        "list_short_interest",
        SHORT_INTEREST_RECORDS,
        ticker=ticker,
        # Massive takes "<field>.<direction>"; separate sort/order params are ignored
        # (the oldest records, from 2017, come back first).
        sort="settlement_date.desc",
    )
    if resp.get("ok"):
        data = resp["data"]
        extra = [f"shape: {shape(data[0])}"] if data else []
        note("short", check_short_interest(data), resp, t, extra, len(data))
    else:
        failed("short", resp, t)

    resp, t = run(
        "massive",
        massive_list,
        mclient,
        "list_ticker_news",
        NEWS_LIMIT,
        ticker=ticker,
        published_utc_gte=(TODAY - timedelta(days=NEWS_WINDOW_DAYS)).isoformat(),
        sort="published_utc",
        order="desc",
    )
    if resp.get("ok"):
        data = resp["data"]
        extra = [f"shape: {shape(data[0], 3)}"] if data else []
        note(
            "mx_news",
            check_news(data, ticker, keys, source="massive"),
            resp,
            t,
            extra,
            len(data),
        )
    else:
        failed("mx_news", resp, t)
    return metrics


def probe_wrapper(mclient: MassiveAPIClient):
    """The wrapper's list_* methods hand back an unconsumed paginator."""
    resp = mclient.list_short_interest(ticker="MRNA", limit=1)
    try:
        json.dumps(resp)
        print("[OK ] massive wrapper list_short_interest is JSON-serializable")
    except TypeError as e:
        print(
            "[ERR] massive wrapper list_short_interest returns "
            f"{type(resp.get('data')).__name__}: {e}\n"
            "      -> the tool must materialize it (islice) before returning"
        )


def row(ticker: str, m: dict) -> str:
    def part(source, fmt):
        d = m.get(source)
        if d is None:
            return "-"
        if "error" in d:
            return d["error"]
        return fmt(d)

    recs = part(
        "recs",
        lambda d: f"{d['analysts']}an {d.get('bullish_pct')}%bull {d.get('age_days')}d",
    )
    ins = part(
        "insiders",
        lambda d: f"{d['rows']}r {d.get('buys', 0)}P/{d.get('sells', 0)}S",
    )
    fh = part(
        "fh_news",
        lambda d: f"{d['items']}n {d.get('relevant_pct')}%rel {d.get('duplicate_pct')}%dup",
    )
    si = part(
        "short",
        lambda d: f"{d.get('days_to_cover')}dtc {d.get('age_days')}d",
    )
    mx = part(
        "mx_news",
        lambda d: f"{d['items']}n {d.get('relevant_pct')}%rel {d.get('with_insight_pct')}%ins",
    )
    return f"{ticker:<5} {recs:<22} {ins:<14} {fh:<22} {si:<14} {mx}"


def probe_tickers(tickers, finn, mclient, *, quiet: bool):
    if quiet:
        print(
            f"{'':<5} {'recs':<22} {'insiders':<14} {'finnhub news (30d)':<22} "
            f"{'short int.':<14} massive news"
        )
    for ticker in tickers:
        if not quiet:
            print(f"\n===== {ticker} =====")
        m = probe_ticker(ticker, finn, mclient, quiet=quiet)
        if quiet:
            print(row(ticker, m))


def summarize(tickers):
    print("\n===== COVERAGE =====")
    n = len(tickers)
    for source, label in [
        ("recs", "analyst recommendations"),
        ("insiders", "insider transactions"),
        ("fh_news", "finnhub news"),
        ("short", "short interest"),
        ("mx_news", "massive news"),
    ]:
        ms = [TICKER_METRICS[t].get(source) for t in tickers]
        ms = [m for m in ms if m is not None]
        if not ms:
            continue
        errors = sum(1 for m in ms if "error" in m)
        with_data = [
            m
            for m in ms
            if "error" not in m
            and (
                m.get("periods") or m.get("rows") or m.get("items") or m.get("records")
            )
        ]
        size_key = {
            "recs": "analysts",
            "insiders": "rows",
            "fh_news": "items",
            "short": "records",
            "mx_news": "items",
        }[source]
        sizes = [m[size_key] for m in with_data if size_key in m]
        med = statistics.median(sizes) if sizes else "-"
        print(
            f"{label:<26} data for {len(with_data):>2}/{n}, errors {errors},"
            f" median {size_key} {med}"
        )

    print("\n===== ISSUES =====")
    any_issue = False
    for t in tickers:
        for issue in TICKER_METRICS[t]["issues"]:
            any_issue = True
            print(f"{t}: {issue}")
    if not any_issue:
        print("none")


def probe_limits(finn, mclient, burst: int, massive_burst: int):
    """Fire calls back to back until the provider refuses; reports where it stopped."""
    print("\n===== RATE LIMITS =====")
    tests = [("finnhub", lambda: finn.recommendation_trends("MRNA"), burst)]
    if mclient is not None:
        tests.append(
            (
                "massive",
                lambda: massive_list(mclient, "list_short_interest", 1, ticker="MRNA"),
                massive_burst,
            )
        )
    for provider, call, n in tests:
        started = time.monotonic()
        made, error = 0, None
        for i in range(n):
            resp = call()
            if not resp.get("ok"):
                error = redact(resp.get("error"))[:200]
                break
            made += 1
        secs = round(time.monotonic() - started, 1)
        if error:
            kind = (
                "rate limited"
                if rate_limited({"ok": False, "error": error})
                else "failed"
            )
            print(f"{provider}: {made} ok in {secs}s, then {kind}: {error}")
            print("   waiting 65s for the window to reset")
            time.sleep(65)
        else:
            print(
                f"{provider}: all {made} calls ok in {secs}s (no limit hit; try --burst)"
            )


def main():
    global OUT_DIR
    parser = argparse.ArgumentParser()
    parser.add_argument("--out", help="directory for raw JSON responses")
    parser.add_argument("--only", default="detail", help="detail,sample,limits")
    parser.add_argument("--tickers", help="comma list; overrides the built-in sets")
    parser.add_argument("--finnhub-delay", type=float, default=1.1)
    parser.add_argument("--massive-delay", type=float, default=0.0)
    parser.add_argument("--skip-massive", action="store_true")
    parser.add_argument("--burst", type=int, default=70)
    parser.add_argument("--massive-burst", type=int, default=8)
    args = parser.parse_args()
    if args.out:
        OUT_DIR = Path(args.out)
    PACERS["finnhub"].delay = args.finnhub_delay
    PACERS["massive"].delay = args.massive_delay
    only = {m.strip() for m in args.only.split(",")}

    finn = FinnHubAPIClient(api_key=os.environ.get("FINNHUB_API_KEY", ""))
    massive_key = os.environ.get("MASSIVE_API_KEY")
    mclient = (
        MassiveAPIClient(api_key=massive_key)
        if massive_key and not args.skip_massive
        else None
    )
    if mclient is None:
        print("Massive probes skipped (no MASSIVE_API_KEY, or --skip-massive)\n")
    print(f"raw responses -> {OUT_DIR}\n")

    custom = (
        [t.strip().upper() for t in args.tickers.split(",")] if args.tickers else None
    )
    if "limits" in only:
        probe_limits(finn, mclient, args.burst, args.massive_burst)
    if mclient is not None and ("detail" in only or "sample" in only):
        probe_wrapper(mclient)
        print()
    if "detail" in only:
        probe_tickers(custom or FOCUS, finn, mclient, quiet=False)
    if "sample" in only:
        tickers = custom or SAMPLE
        print("\n===== SAMPLE VALIDATION =====")
        probe_tickers(tickers, finn, mclient, quiet=True)
        summarize(tickers)

    failed = [r for r in RESULTS if not r["ok"]]
    print(
        f"\n{len(RESULTS)} calls, {len(failed)} returned ok=False; rate-limit retries: "
        f"{RATE_LIMIT_HITS}"
    )
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    (OUT_DIR / "_summary.json").write_text(
        redact(
            json.dumps(
                {"calls": RESULTS, "tickers": TICKER_METRICS}, indent=2, default=str
            )
        )
    )


if __name__ == "__main__":
    main()
