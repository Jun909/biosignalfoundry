import math
from datetime import date, timedelta
from unittest.mock import MagicMock, patch

import pytest

from src.agent_tools import macro_context_agent_tools as tools

TODAY = date(2026, 12, 8)


@pytest.fixture(autouse=True)
def no_redis():
    """Keep these tests off the network: every call is a cache miss, writes are no-ops."""
    with patch("src.data_providers.cache.redis_client") as redis:
        redis.get.return_value = None
        yield redis


def month(offset: int, base: date = date(2026, 10, 1)) -> date:
    """First day of the month ``offset`` months after ``base``."""
    return tools._shift_months(base, offset)


def monthly(values: list[float], last: date = date(2026, 10, 1)) -> list[dict]:
    """FRED-style rows, one per month, ending with ``last``."""
    n = len(values)
    return [
        {"date": month(i - n + 1, last).isoformat() + "T00:00:00", "value": v}
        for i, v in enumerate(values)
    ]


def daily(values: list[float], last: date = TODAY - timedelta(days=4)) -> list[dict]:
    n = len(values)
    return [
        {"date": (last - timedelta(days=n - 1 - i)).isoformat(), "value": v}
        for i, v in enumerate(values)
    ]


def loaded(series_id: str, rows) -> tools.Loaded:
    return tools._process_series(series_id, rows, TODAY)


# ---------------------------------------------------------------------------
# Loading: gaps and stale data
# ---------------------------------------------------------------------------
def test_missing_values_are_dropped():
    rows = daily([4.0, float("nan"), 4.1])
    s = loaded("DGS10", rows)
    assert [v for _, v in s.obs] == [4.0, 4.1]
    assert not any(math.isnan(v) for _, v in s.obs)


@pytest.mark.parametrize(
    "series_id, age, usable",
    [
        ("DGS10", 7, True),
        ("DGS10", 8, False),
        ("ICSA", 14, True),
        ("ICSA", 15, False),
        ("CPIAUCSL", 75, True),
        ("CPIAUCSL", 76, False),
    ],
)
def test_staleness_limit_depends_on_how_often_the_series_is_published(
    series_id, age, usable
):
    row = [{"date": (TODAY - timedelta(days=age)).isoformat(), "value": 1.0}]
    s = loaded(series_id, row)
    assert bool(s.obs) is usable
    if not usable:
        assert f"{age} days old" in s.note


@pytest.mark.parametrize("rows", [[], None, [{"date": "2026-12-04", "value": None}]])
def test_a_series_with_no_values_is_unusable(rows):
    s = loaded("DGS10", rows)
    assert s.obs == []
    assert s.note == "no observations"


# ---------------------------------------------------------------------------
# Rate environment
# ---------------------------------------------------------------------------
def rate_inputs(**overrides) -> dict[str, tools.Loaded]:
    # Rising across ~13 months, so 3-month and 12-month changes both exist.
    rising = [3.0 + 0.01 * i for i in range(300)]
    inputs = {
        "DFF": loaded("DFF", daily([3.9] * 300)),
        "DGS2": loaded("DGS2", daily(rising)),
        "DGS10": loaded("DGS10", daily(rising)),
        "DFII10": loaded("DFII10", daily(rising)),
        "T10Y2Y": loaded("T10Y2Y", daily([0.2] * 300)),
    }
    inputs.update(overrides)
    return inputs


def test_rates_report_value_changes_and_trend():
    out = tools._process_rates(rate_inputs())
    assert out["fed_funds_rate"]["value"] == 3.9
    assert out["fed_funds_rate"]["trend_3m"] == "steady"
    ten_year = out["treasury_yield_10y"]
    assert ten_year["value"] == pytest.approx(5.99)
    assert ten_year["change_3m_pp"] == pytest.approx(0.91)
    assert ten_year["trend_3m"] == "rising"
    assert ten_year["as_of"] == (TODAY - timedelta(days=4)).isoformat()


@pytest.mark.parametrize(
    "curve, shape", [(-0.3, "inverted"), (0.1, "flat"), (0.5, "positive")]
)
def test_yield_curve_shape(curve, shape):
    out = tools._process_rates(rate_inputs(T10Y2Y=loaded("T10Y2Y", daily([curve]))))
    assert out["yield_curve_10y_minus_2y"]["shape"] == shape


def test_a_change_is_missing_rather_than_taken_from_a_distant_date():
    """Only 30 days of history: no 3-month or 12-month change, not a made-up one."""
    out = tools._process_rates(rate_inputs(DFF=loaded("DFF", daily([3.9] * 30))))
    assert out["fed_funds_rate"]["change_3m_pp"] is None
    assert out["fed_funds_rate"]["change_12m_pp"] is None
    assert out["fed_funds_rate"]["trend_3m"] is None


# ---------------------------------------------------------------------------
# Inflation
# ---------------------------------------------------------------------------
def price_index(monthly_growth: float, n: int = 20) -> list[float]:
    return [100 * (1 + monthly_growth) ** i for i in range(n)]


def test_inflation_year_over_year_and_annualized():
    s = loaded("PCEPILFE", monthly(price_index(0.002)))
    out = tools._inflation_measure(s)
    assert out["month"] == "2026-10"
    assert out["year_over_year_pct"] == pytest.approx(2.43, abs=0.01)
    assert out["three_month_annualized_pct"] == pytest.approx(2.43, abs=0.01)
    assert out["momentum"] == "steady"


@pytest.mark.parametrize(
    "recent_growth, momentum", [(0.006, "accelerating"), (0.0005, "easing")]
)
def test_inflation_momentum_compares_recent_pace_with_the_year(recent_growth, momentum):
    values = price_index(0.002, 17)
    for _ in range(3):
        values.append(values[-1] * (1 + recent_growth))
    out = tools._inflation_measure(loaded("PCEPILFE", monthly(values)))
    assert out["momentum"] == momentum


def test_missing_base_month_gives_no_year_over_year_rate():
    """CPI for October 2025 was never published; the year-over-year rate for October
    2026 must be absent, not computed against September."""
    rows = monthly(price_index(0.002))
    rows = [r for r in rows if not r["date"].startswith("2025-10")]
    out = tools._inflation_measure(loaded("CPIAUCSL", rows))
    assert out["year_over_year_pct"] is None
    assert "2025-10" in out["note"]
    assert out["three_month_annualized_pct"] is not None
    assert "momentum" not in out


def test_inflation_tool_returns_every_measure():
    inputs = {
        "PCEPILFE": loaded("PCEPILFE", monthly(price_index(0.002))),
        "CPILFESL": loaded("CPILFESL", monthly(price_index(0.003))),
        "CPIAUCSL": loaded("CPIAUCSL", monthly(price_index(0.004))),
        "T10YIE": loaded("T10YIE", daily([2.2] * 300)),
    }
    out = tools._process_inflation(inputs)
    assert set(out) == {
        "core_pce",
        "core_cpi",
        "headline_cpi",
        "breakeven_inflation_10y",
    }
    assert out["breakeven_inflation_10y"]["value_pct"] == 2.2


# ---------------------------------------------------------------------------
# Economic backdrop
# ---------------------------------------------------------------------------
def test_sahm_gap_flags_a_rising_unemployment_rate():
    flat = [4.0] * 14
    rising = flat + [4.4, 4.8, 5.2]
    out = tools._unemployment_measure(loaded("UNRATE", monthly(rising)))
    # 3-month average 4.8 vs a 12-month low of 4.0
    assert out["sahm_gap_pp"] == pytest.approx(0.8)
    assert out["recession_signal"] is True
    assert out["rate_pct"] == 5.2


def test_sahm_gap_is_quiet_when_unemployment_is_steady():
    out = tools._unemployment_measure(loaded("UNRATE", monthly([4.0] * 20)))
    assert out["sahm_gap_pp"] == 0
    assert out["recession_signal"] is False


def test_sahm_gap_needs_enough_history():
    out = tools._unemployment_measure(loaded("UNRATE", monthly([4.0] * 10)))
    assert "sahm_gap_pp" not in out
    assert out["rate_pct"] == 4.0


def test_payrolls_average_the_last_three_monthly_changes():
    last = date(2026, 11, 1)
    out = tools._payrolls_measure(
        loaded("PAYEMS", monthly([159000, 159100, 159300, 159306], last))
    )
    assert out["last_3_monthly_changes_thousands"] == [100, 200, 6]
    assert out["average_monthly_change_thousands"] == 102
    assert out["month"] == "2026-11"


def test_payrolls_with_a_missing_month_are_unavailable():
    last = date(2026, 11, 1)
    rows = monthly([159000, 159100, 159300, 159306, 159400], last)
    del rows[2]
    out = tools._payrolls_measure(loaded("PAYEMS", rows))
    assert out["available"] is False


def test_jobless_claims_compare_four_weeks_with_the_year():
    last = TODAY - timedelta(days=10)
    values = [200000.0] * 52
    values[-4:] = [180000.0] * 4
    rows = [
        {"date": (last - timedelta(weeks=51 - i)).isoformat(), "value": v}
        for i, v in enumerate(values)
    ]
    out = tools._claims_measure(loaded("ICSA", rows))
    assert out["four_week_average"] == 180000
    assert out["fifty_two_week_average"] == 198462
    assert out["four_week_vs_52_week_pct"] == pytest.approx(-9.3)


# ---------------------------------------------------------------------------
# Financing conditions
# ---------------------------------------------------------------------------
def test_financing_reports_where_the_latest_value_sits_in_the_past_year():
    values = [float(i) for i in range(250)]  # steadily rising: latest is the highest
    inputs = {
        "BAMLH0A0HYM2": loaded("BAMLH0A0HYM2", daily(values)),
        "NFCI": loaded("NFCI", daily([-0.4] * 50, TODAY - timedelta(days=10))),
        "VIXCLS": loaded("VIXCLS", daily([20.0] * 250)),
    }
    out = tools._process_financing(inputs)
    spread = out["high_yield_credit_spread"]
    assert spread["spread_pp"] == 249.0
    assert spread["percentile_of_past_year"] == 100
    assert out["chicago_fed_financial_conditions"]["versus_average"] == "looser"
    assert out["vix"]["level"] == 20.0


def test_nfci_above_zero_is_tighter_than_average():
    inputs = {
        "BAMLH0A0HYM2": loaded("BAMLH0A0HYM2", daily([3.0] * 30)),
        "NFCI": loaded("NFCI", daily([0.3] * 30, TODAY - timedelta(days=10))),
        "VIXCLS": loaded("VIXCLS", daily([20.0] * 30)),
    }
    out = tools._process_financing(inputs)
    assert out["chicago_fed_financial_conditions"]["versus_average"] == "tighter"


def test_percentile_needs_enough_observations():
    assert tools._percentile_of_past_year([(TODAY, 1.0)] * 5) is None


# ---------------------------------------------------------------------------
# Combining measures into a result
# ---------------------------------------------------------------------------
def test_provider_failure_on_every_series_tells_the_agent_not_to_retry():
    inputs = {sid: tools.Loaded(error="boom") for sid in tools.FINANCING_SERIES}
    out = tools._envelope(inputs, tools._process_financing(inputs))
    assert out["ok"] is False
    assert out["error"] == "boom"
    assert "Do not retry" in out["instruction"]


def test_all_stale_series_are_unavailable_not_an_error():
    inputs = {
        sid: tools.Loaded(note="latest observation is old")
        for sid in tools.FINANCING_SERIES
    }
    out = tools._envelope(inputs, tools._process_financing(inputs))
    assert out["ok"] is True
    assert out["available"] is False
    assert "old" in out["note"]


def test_partial_data_keeps_the_good_measures_and_explains_the_gap():
    inputs = {
        "BAMLH0A0HYM2": tools.Loaded(error="timeout"),
        "NFCI": loaded("NFCI", daily([0.3] * 30, TODAY - timedelta(days=10))),
        "VIXCLS": tools.Loaded(note="latest observation is old"),
    }
    out = tools._envelope(inputs, tools._process_financing(inputs))
    assert out["ok"] is True and out["available"] is True
    assert out["chicago_fed_financial_conditions"]["index"] == 0.3
    assert out["high_yield_credit_spread"] == {
        "available": False,
        "note": "provider error: timeout",
    }
    assert out["vix"]["available"] is False


# ---------------------------------------------------------------------------
# The tools themselves
# ---------------------------------------------------------------------------
ALL_TOOLS = [
    tools.get_rate_environment,
    tools.get_inflation_trend,
    tools.get_economic_backdrop,
    tools.get_financing_conditions,
]


@pytest.mark.parametrize("tool", ALL_TOOLS)
def test_macro_tools_take_no_arguments(tool):
    """The backdrop is the same for every company, so nothing varies by ticker."""
    assert tool.args == {}


def fake_fred(rows_by_series: dict) -> MagicMock:
    client = MagicMock()

    def get_series(series_id, observation_start=None):
        if series_id not in rows_by_series:
            return {"ok": False, "error": "Bad Request. The series does not exist."}
        return {"ok": True, "data": rows_by_series[series_id]}

    client.get_series.side_effect = get_series
    return client


def test_financing_tool_end_to_end():
    client = fake_fred(
        {
            "BAMLH0A0HYM2": daily([3.0] * 300),
            "NFCI": daily([-0.4] * 60, date.today() - timedelta(days=5)),
            "VIXCLS": daily([20.0] * 300, date.today() - timedelta(days=1)),
        }
    )
    with patch.object(tools, "_fred_client", return_value=client):
        out = tools.get_financing_conditions.invoke({})
    assert out["ok"] is True and out["available"] is True
    assert out["vix"]["level"] == 20.0
    # Daily and weekly series ask for ~13 months; the request must be a plain date.
    start = client.get_series.call_args_list[0].kwargs["observation_start"]
    assert isinstance(start, date)


def test_tool_fetches_each_series_once_with_a_window_matching_its_frequency():
    client = fake_fred({sid: [] for sid in tools.INFLATION_SERIES})
    with patch.object(tools, "_fred_client", return_value=client):
        tools.get_inflation_trend.invoke({})
    windows = {
        c.args[0]: (date.today() - c.kwargs["observation_start"]).days
        for c in client.get_series.call_args_list
    }
    assert set(windows) == set(tools.INFLATION_SERIES)
    assert windows["PCEPILFE"] == 800  # monthly: needs ~15 months before the latest
    assert windows["T10YIE"] == 400


def test_unknown_series_error_is_reported_not_raised():
    client = fake_fred({})
    with patch.object(tools, "_fred_client", return_value=client):
        out = tools.get_rate_environment.invoke({})
    assert out["ok"] is False
    assert "does not exist" in out["error"]
    assert "Do not retry" in out["instruction"]


def test_missing_api_key_is_an_error_result():
    tools._fred_client.cache_clear()
    with patch.object(tools, "FRED_API_KEY", None):
        out = tools.get_economic_backdrop.invoke({})
    tools._fred_client.cache_clear()
    assert out["ok"] is False
    assert "FRED_API_KEY" in out["error"]
    assert "Do not retry" in out["instruction"]
