from datetime import date, datetime, timedelta
from unittest.mock import MagicMock, patch

import pytest

from src.agent_tools import market_sentiment_agent_tools as tools
from src.data_providers.massive import MassiveAPIClient

TODAY = date(2026, 12, 1)


def days_ago(n: int) -> str:
    return (TODAY - timedelta(days=n)).isoformat()


@pytest.fixture(autouse=True)
def no_redis():
    """Keep these tests off the network: every call is a cache miss, writes are no-ops."""
    with patch("src.data_providers.cache.redis_client") as redis:
        redis.get.return_value = None
        yield redis


def rec(period, strong_buy=0, buy=0, hold=0, sell=0, strong_sell=0):
    return {
        "period": period,
        "strongBuy": strong_buy,
        "buy": buy,
        "hold": hold,
        "sell": sell,
        "strongSell": strong_sell,
    }


# ---------------------------------------------------------------------------
# Analyst recommendations
# ---------------------------------------------------------------------------
def test_recommendations_report_the_change_in_bullish_share():
    rows = [
        rec(days_ago(90), buy=4, hold=6),
        rec(days_ago(0), strong_buy=2, buy=6, hold=2),
        rec(days_ago(60), buy=5, hold=5),
        rec(days_ago(30), buy=7, hold=3),
    ]
    out = tools._process_recommendations("X", rows, TODAY)
    assert out["available"] is True
    assert out["bullish_pct"] == 80
    assert out["compared_with_period"] == days_ago(90)
    assert out["bullish_pct_change"] == 40


def test_stale_recommendations_are_unavailable():
    out = tools._process_recommendations("X", [rec(days_ago(92), buy=5)], TODAY)
    assert out["ok"] is True
    assert out["available"] is False
    assert "92 days old" in out["note"]
    assert "ratings" not in out


@pytest.mark.parametrize("rows", [[], None, [rec(days_ago(1))]])
def test_missing_recommendations_are_unavailable(rows):
    assert tools._process_recommendations("X", rows, TODAY)["available"] is False


# ---------------------------------------------------------------------------
# Insider transactions
# ---------------------------------------------------------------------------
def trade(code, change, price=10.0, age=5, name="A", share=100, derivative=False):
    return {
        "name": name,
        "transactionCode": code,
        "change": change,
        "transactionPrice": price,
        "transactionDate": days_ago(age),
        "share": share,
        "isDerivative": derivative,
    }


def test_insiders_keep_only_open_market_trades_and_drop_repeats():
    rows = [
        trade("P", 50, price=20),
        trade("P", 50, price=20),  # exact repeat
        trade("S", -200, name="B"),
        trade("S", -999, age=400),  # outside the window
        trade("S", -999, derivative=True),
        trade("M", 1000),
        trade("F", -100),
    ]
    out = tools._process_insiders("X", rows, TODAY)
    assert out["buys"] == {
        "transactions": 1,
        "insiders": 1,
        "shares": 50,
        "value_usd": 1000,
    }
    assert out["sells"]["shares"] == 200
    assert out["net_shares"] == -150
    assert out["net_value_usd"] == -1000
    assert len(out["recent_trades"]) == 2


def test_insiders_with_only_grants_are_available_but_empty():
    out = tools._process_insiders("X", [trade("A", 10)], TODAY)
    assert out["available"] is True
    assert out["buys"]["transactions"] == out["sells"]["transactions"] == 0
    assert "not bearish" in out["note"]


def test_no_insider_filings_is_unavailable():
    assert tools._process_insiders("X", [], TODAY)["available"] is False


def test_recent_insider_trades_are_capped():
    rows = [trade("S", -1, share=i) for i in range(30)]
    out = tools._process_insiders("X", rows, TODAY)
    assert out["sells"]["transactions"] == 30
    assert len(out["recent_trades"]) == tools.MAX_INSIDER_TRADES


# ---------------------------------------------------------------------------
# News
# ---------------------------------------------------------------------------
def article(headline, summary="", day=1, hour=12):
    return {
        "headline": headline,
        "summary": summary,
        "datetime": int(datetime(2026, 11, day, hour).timestamp()),
        "source": "Yahoo",
    }


def test_ticker_is_matched_in_capitals_only():
    items = [
        article("A rare disease market forecast"),
        article("Why RARE fell today"),
    ]
    out = tools._process_news("RARE", "", items)
    assert [a["headline"] for a in out["articles"]] == ["Why RARE fell today"]


def test_generic_first_word_needs_the_second_word():
    items = [
        article("United States data released"),
        article("United Therapeutics beats estimates", day=2),
    ]
    out = tools._process_news("UTHR", "United Therapeutics Corp", items)
    assert out["articles_about_company"] == 1


def test_news_prefers_headline_mentions_and_caps_per_day():
    items = [article(f"Corvus update {i}", day=5, hour=i) for i in range(10)]
    items.append(article("Market roundup", summary="Corvus was mentioned", day=20))
    items.append(article("Unrelated story", day=21))
    out = tools._process_news("CRVS", "Corvus Pharmaceuticals, Inc.", items)
    assert out["articles_about_company"] == 11
    assert len(out["articles"]) == tools.MAX_NEWS_PER_DAY + 1
    # Shown newest first, with the passing mention flagged.
    assert out["articles"][0]["headline_mentions_company"] is False
    assert "_timestamp" not in out["articles"][0]


def test_news_total_is_capped_and_text_cleaned():
    items = [
        article(
            f"Moderna&#39;s story {d}",
            summary="x" * 900 if d % 2 else "http://a",
            day=d,
        )
        for d in range(1, 26)
    ]
    out = tools._process_news("MRNA", "Moderna Inc", items + items)
    assert len(out["articles"]) == tools.MAX_NEWS_ARTICLES
    assert out["articles_about_company"] == 25  # repeats removed
    assert out["articles"][0]["headline"] == "Moderna's story 25"
    assert all(len(a["summary"]) <= tools.NEWS_SUMMARY_CHARS for a in out["articles"])
    assert not any(a["summary"].startswith("http") for a in out["articles"])


@pytest.mark.parametrize(
    "headline",
    [
        "COVID-19 Clinical Trials Market - Global Forecast 2026-2032: Moderna",
        "RNA Therapy Trials - Global Strategic Business Report 2026: Moderna",
        "Lymphoma Market Forecast: A 7% CAGR Through 2036, Moderna",
    ],
)
def test_market_research_adverts_are_dropped(headline):
    out = tools._process_news("MRNA", "Moderna Inc", [article(headline)])
    assert out["available"] is False


def test_no_relevant_news_is_unavailable():
    out = tools._process_news("ALDX", "Aldeyra Therapeutics", [article("Gainers")])
    assert out["available"] is False


# ---------------------------------------------------------------------------
# Short interest
# ---------------------------------------------------------------------------
def report(age, shares, dtc=2.0):
    return {
        "settlement_date": days_ago(age),
        "short_interest": shares,
        "days_to_cover": dtc,
        "avg_daily_volume": 500,
    }


def test_short_interest_reports_level_and_changes():
    rows = [report(48, 800), report(18, 1_200_000), report(33, 1_000_000)]
    out = tools._process_short_interest("X", rows, 12.0, TODAY)
    assert out["settlement_date"] == days_ago(18)
    assert out["pct_of_shares_outstanding"] == 10.0
    assert out["change_vs_previous_report_pct"] == 20
    assert [r["settlement_date"] for r in out["history"]][0] == days_ago(18)


def test_short_interest_without_share_count_has_no_percentage():
    out = tools._process_short_interest("X", [report(18, 100)], None, TODAY)
    assert out["pct_of_shares_outstanding"] is None
    assert "change_vs_previous_report_pct" not in out


@pytest.mark.parametrize("rows", [[], [report(216, 100)]])
def test_missing_or_stale_short_interest_is_unavailable(rows):
    out = tools._process_short_interest("X", rows, 10.0, TODAY)
    assert out["available"] is False


# ---------------------------------------------------------------------------
# Tools
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    "tool, method",
    [
        (tools.get_analyst_recommendations, "recommendation_trends"),
        (tools.get_insider_transactions, "stock_insider_transactions"),
        (tools.get_recent_company_news, "company_news"),
    ],
)
def test_finnhub_failure_tells_the_agent_not_to_retry(tool, method):
    failure = {"ok": False, "error": "429"}
    client = MagicMock()
    client.company_profile2.return_value = failure
    getattr(client, method).return_value = failure
    with patch.object(tools, "finnclient", client):
        out = tool.invoke({"ticker": " mrna "})
    assert out["ok"] is False
    assert out["ticker"] == "MRNA"
    assert "Do not retry" in out["instruction"]


def test_short_interest_without_api_key_is_an_error():
    tools._massive_client.cache_clear()
    with patch.object(tools, "MASSIVE_API_KEY", None):
        out = tools.get_short_interest.invoke({"ticker": "MRNA"})
    assert out["ok"] is False
    assert "MASSIVE_API_KEY" in out["error"]


# ---------------------------------------------------------------------------
# Provider: Massive short interest
# ---------------------------------------------------------------------------
def test_massive_short_interest_materializes_newest_first_and_caches(no_redis):
    client = MassiveAPIClient(api_key="k")
    client.client = MagicMock()
    client.client.list_short_interest.return_value = (
        {"settlement_date": f"2026-0{i}-01"} for i in range(9, 0, -1)
    )
    out = client.list_short_interest("MRNA", limit=3)
    assert out["ok"] is True
    assert len(out["data"]) == 3
    assert client.client.list_short_interest.call_args.kwargs["sort"] == (
        "settlement_date.desc"
    )
    no_redis.setex.assert_called_once()


def test_massive_short_interest_failure_is_not_cached(no_redis):
    client = MassiveAPIClient(api_key="k")
    client.client = MagicMock()
    client.client.list_short_interest.side_effect = RuntimeError("429")
    out = client.list_short_interest("MRNA")
    assert out["ok"] is False
    no_redis.setex.assert_not_called()


def test_massive_cache_hit_skips_the_throttle_and_request(no_redis):
    no_redis.get.return_value = '{"ok": true, "data": []}'
    client = MassiveAPIClient(api_key="k")
    client.client = MagicMock()
    with patch.object(client, "_throttle") as throttle:
        client.list_short_interest("MRNA")
    throttle.assert_not_called()
    client.client.list_short_interest.assert_not_called()
