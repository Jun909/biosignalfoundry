from datetime import date, datetime

from fredapi import Fred

from config import REDIS_CACHE_TTL_SECONDS_FRED

from .base import BaseClient
from .cache import cached_call


def _day(value: str | datetime | date | None) -> str | None:
    """A date argument as YYYY-MM-DD, so equal dates share one cache key whether
    they were passed as a string, a date or a datetime."""
    if isinstance(value, (datetime, date)):
        return value.isoformat()[:10]
    return value


class FredAPIClient(BaseClient):
    """
    Thin Python wrapper for FredAPIClient. Converts SDK objects to plain
    dictionaries and returns metadata in a JSON-friendly structure.
    FRED takes in series_id as parameter for most functions.
    Example of series_id: "CPIAUCSL", "GDP", "UNRATE", "FEDFUNDS" etc

    ``get_series`` and ``get_series_info`` (what the macro tools use) are cached in
    Redis. The release-history methods are not: they download every past release of
    a series (~100 KB each) and are only used for occasional analysis.
    """

    # FRED allows 120 requests a minute per API key; stay under it. Calls wait their
    # turn (per client instance) instead of failing with a 429.
    _rate_limit_calls = 100
    _rate_limit_period = 60.0

    def __init__(self, api_key: str):
        self.client = Fred(api_key=api_key)
        self.provider = "fred"

    def get_series(
        self,
        series_id: str,
        observation_start: str | datetime | date | None = None,
        observation_end: str | datetime | date | None = None,
    ):
        observation_start = _day(observation_start)
        observation_end = _day(observation_end)
        return cached_call(
            f"fred:get_series:{series_id}:{observation_start}:{observation_end}",
            REDIS_CACHE_TTL_SECONDS_FRED,
            lambda: self._call(
                self.client,
                self.provider,
                "get_series",
                series_id=series_id,
                observation_start=observation_start,
                observation_end=observation_end,
            ),
        )

    def get_series_all_releases(
        self,
        series_id: str,
        realtime_start: str | date | datetime | None = None,
        realtime_end: str | date | datetime | None = None,
    ):
        return self._call(
            self.client,
            self.provider,
            "get_series_all_releases",
            series_id=series_id,
            realtime_start=realtime_start,
            realtime_end=realtime_end,
        )

    def get_series_as_of_date(self, series_id: str, as_of_date: str | date | datetime):
        return self._call(
            self.client,
            self.provider,
            "get_series_as_of_date",
            series_id=series_id,
            as_of_date=as_of_date,
        )

    def get_series_first_release(self, series_id: str):
        return self._call(
            self.client,
            self.provider,
            "get_series_first_release",
            series_id=series_id,
        )

    def get_series_info(self, series_id: str):
        return cached_call(
            f"fred:get_series_info:{series_id}",
            REDIS_CACHE_TTL_SECONDS_FRED,
            lambda: self._call(
                self.client,
                self.provider,
                "get_series_info",
                series_id=series_id,
            ),
        )

    def get_series_latest_release(self, series_id: str):
        return self._call(
            self.client,
            self.provider,
            "get_series_latest_release",
            series_id=series_id,
        )

    def get_series_vintage_dates(self, series_id: str):
        return self._call(
            self.client,
            self.provider,
            "get_series_vintage_dates",
            series_id=series_id,
        )
