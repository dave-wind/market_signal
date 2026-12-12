"""Timestamped observations from the CNN gauge and Cboe's VIX closing file."""
from __future__ import annotations

import csv
import io
import json
import math
import re
from datetime import datetime, time, timedelta, timezone
from html.parser import HTMLParser
from http.client import HTTPException
from threading import Lock
from time import monotonic
from urllib.error import HTTPError
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo


CNN_PAGE = "https://www.cnn.com/markets/fear-and-greed"
CNN_DATA = "https://production.dataviz.cnn.io/index/fearandgreed/graphdata"
CBOE_PAGE = "https://www.cboe.com/tradable-products/vix/vix-historical-data"
CBOE_DATA = "https://cdn-api.cboe.com/api/global/us_indices/daily_prices/VIX_History.csv"
FGSCORE_PAGE = "https://fgscore.com/en/markets/sp500"
GOLD_DATA = "https://api.gold-api.com/price/XAU"
NEW_YORK = ZoneInfo("America/New_York")
_LOCKS = {url: Lock() for url in (CNN_DATA, CBOE_DATA, FGSCORE_PAGE, GOLD_DATA)}
_CACHE: dict[str, tuple[float, dict | str]] = {}
_MAX_BYTES = 4_000_000


class PublicIndicatorError(RuntimeError):
    """Short, displayable upstream failure code."""


def _download(url: str, timeout: float) -> bytes:
    request = Request(url, headers={"User-Agent": "market-signal-research/0.1"})
    try:
        with urlopen(request, timeout=timeout) as response:
            raw = response.read(_MAX_BYTES + 1)
    except HTTPError as exc:
        exc.close()
        raise PublicIndicatorError(f"http_{exc.code}") from exc
    except (HTTPException, OSError) as exc:
        raise PublicIndicatorError("network_unavailable") from exc
    if len(raw) > _MAX_BYTES:
        raise PublicIndicatorError("response_too_large")
    return raw


def _cnn_observation(raw: bytes, observed: datetime) -> dict:
    try:
        gauge = json.loads(raw)["fear_and_greed"]
        raw_value = gauge["score"]
        value = float(raw_value)
        stamp = datetime.fromisoformat(gauge["timestamp"])
        if isinstance(raw_value, bool) or not 0 <= value <= 100 or stamp.utcoffset() is None:
            raise ValueError("Invalid score or time")
    except (OverflowError, TypeError, ValueError, KeyError) as exc:
        raise PublicIndicatorError("invalid_cnn_observation") from exc
    if stamp > observed:
        raise PublicIndicatorError("future_cnn_observation")
    day = stamp.astimezone(NEW_YORK).date().isoformat()
    rating = gauge.get("rating")
    return {"value": value, "as_of": stamp.isoformat(), "session_date": day, "date": day,
            "source": "CNN Business", "source_url": CNN_PAGE, "data_url": CNN_DATA,
            "frequency": "intraday", "rating": rating if isinstance(rating, str) else None}


def _cboe_observation(raw: bytes, observed: datetime) -> dict:
    local = observed.astimezone(NEW_YORK)
    latest_eligible = local.date()
    # A DATE/CLOSE row gives no time of day. During the regular dissemination
    # session, including an early close, conservatively use an earlier date.
    if local.time() < time(16, 15):
        latest_eligible -= timedelta(days=1)
    latest_day = close = None
    try:
        rows = csv.DictReader(io.StringIO(raw.decode("utf-8-sig")))
        if not {"DATE", "CLOSE"}.issubset(rows.fieldnames or []):
            raise PublicIndicatorError("invalid_cboe_observation")
        for row in rows:
            try:
                day = datetime.strptime(row["DATE"], "%m/%d/%Y").date()
                value = float(row["CLOSE"])
            except (ValueError, TypeError, OverflowError):
                continue
            if (math.isfinite(value) and value > 0 and day <= latest_eligible
                    and (latest_day is None or day > latest_day)):
                latest_day, close = day, value
    except (UnicodeError, csv.Error) as exc:
        raise PublicIndicatorError("invalid_cboe_observation") from exc
    if latest_day is None:
        raise PublicIndicatorError("missing_cboe_close")
    day_text = latest_day.isoformat()
    return {"value": close, "as_of": None, "session_date": day_text, "date": day_text,
            "source": "Cboe", "source_url": CBOE_PAGE, "data_url": CBOE_DATA,
            "frequency": "daily_close", "rating": None}


def _fetch(url, parser, ttl, timeout):
    # Serialize per source so concurrent dashboard refreshes can share one read.
    with _LOCKS[url]:
        cached = _CACHE.get(url)
        if cached and monotonic() < cached[0]:
            if isinstance(cached[1], str):
                raise PublicIndicatorError(cached[1])
            return {**cached[1], "cache_status": "cached"}
        try:
            raw = _download(url, timeout)
            fetched_at = datetime.now(timezone.utc)
            result = parser(raw, fetched_at)
        except PublicIndicatorError as exc:
            # A rejected CNN client is unlikely to be accepted on the next UI refresh.
            retry_delay = 900 if url == CNN_DATA and str(exc) in {"http_403", "http_418"} else 30
            _CACHE[url] = (monotonic() + retry_delay, str(exc))
            raise
        result["fetched_at"] = fetched_at.isoformat()
        _CACHE[url] = (monotonic() + ttl, result)
        return {**result, "cache_status": "fetched"}


def fetch_cnn_fear_greed(timeout: float = 5) -> dict:
    """Read CNN's published score, rating and timestamp. Cache for five minutes."""
    return _fetch(CNN_DATA, _cnn_observation, 300, timeout)


def _gold_observation(raw, observed):
    try:
        row = json.loads(raw)
        stamp = datetime.fromisoformat(row["updatedAt"])
        price = float(row["price"])
        if (row.get("symbol") != "XAU" or row.get("currency") != "USD" or type(row["price"]) is bool
                or not math.isfinite(price) or price <= 0 or stamp.utcoffset() is None or stamp > observed):
            raise ValueError
    except (KeyError, ValueError, OverflowError, TypeError) as exc:
        raise PublicIndicatorError("invalid_gold_observation") from exc
    return {"value": price, "as_of": stamp.isoformat(), "data_url": GOLD_DATA}


def fetch_gold_spot(timeout: float = 5):
    return _fetch(GOLD_DATA, _gold_observation, 60, timeout)


def fetch_cboe_vix_close(timeout: float = 5) -> dict:
    """Read Cboe's latest eligible official close. Cache for an hour."""
    return _fetch(CBOE_DATA, _cboe_observation, 3600, timeout)


class _FGScorePage(HTMLParser):
    """Read the US gauge heading, attribution and its labeled band-history section."""
    def __init__(self):
        super().__init__()
        self.titles = []
        self.band_paragraphs = []
        self.band_sections = 0
        self.cnn_link = False
        self._section_depth = 0
        self._capture = None
        self._text = []

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == "section":
            if attrs.get("aria-labelledby") == "band-history":
                self.band_sections += 1
                self._section_depth = 1
            elif self._section_depth:
                self._section_depth += 1
        if tag == "a" and attrs.get("href") == CNN_PAGE:
            self.cnn_link = True
        if tag == "h1" or tag == "p" and self._section_depth:
            self._capture = tag
            self._text = []

    def handle_data(self, data):
        if self._capture:
            self._text.append(data)

    def handle_endtag(self, tag):
        if self._capture == tag:
            value = " ".join("".join(self._text).split())
            output = self.titles if tag == "h1" else self.band_paragraphs
            output.append(value)
            self._capture = None
        if tag == "section" and self._section_depth:
            self._section_depth -= 1


def _fgscore_observation(raw: bytes, observed: datetime) -> dict:
    page = _FGScorePage()
    try:
        page.feed(raw.decode("utf-8"))
        page.close()
        if (not page.cnn_link or page.titles != ["US stocks · CNN Fear & Greed Index"]
                or page.band_sections != 1):
            raise ValueError("Unidentified series")
        # Require one complete dated reading in the same user-visible section.
        # Other timestamps on this page belong to individual component series.
        timestamp_line, = (s for s in page.band_paragraphs if s.startswith("Market timestamp: "))
        score_line, = (s for s in page.band_paragraphs if "today sits at" in s)
        match = re.fullmatch(r"The (Extreme Fear|Fear|Neutral|Greed|Extreme Greed) band spans "
                             r"(\d{1,3})[–-](\d{1,3}); today sits at (\d{1,3}) within it\.", score_line)
        if match is None:
            raise ValueError("Unrecognized score")
        rating, low, high, score = match.groups()
        value = int(score)
        if not 0 <= int(low) <= value <= int(high) <= 100:
            raise ValueError("Invalid band")
        local_text, zone = timestamp_line.removeprefix("Market timestamp: ").rsplit(" ", 1)
        offsets = {"EST": "-0500", "EDT": "-0400"}
        stamp = datetime.strptime(local_text + offsets[zone], "%b %d, %Y, %I:%M %p%z")
        if stamp.astimezone(NEW_YORK).tzname() != zone or stamp > observed:
            raise ValueError("Inconsistent market timestamp")
    except (ValueError, KeyError) as exc:
        raise PublicIndicatorError("invalid_fgscore_observation") from exc
    day = stamp.date().isoformat()
    return {"value": value, "as_of": stamp.isoformat(), "session_date": day, "date": day,
            "source": "FGScore（转引 CNN）", "source_url": FGSCORE_PAGE, "data_url": FGSCORE_PAGE,
            "origin_url": CNN_PAGE, "frequency": "intraday", "rating": rating,
            "rating_source": "FGScore", "precision": "displayed_integer"}


def fetch_cnn_secondary(timeout: float = 5) -> dict:
    """Third-party display of CNN's gauge; FGScore says it checks sources hourly."""
    return _fetch(FGSCORE_PAGE, _fgscore_observation, 300, timeout)
