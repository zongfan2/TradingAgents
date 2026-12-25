"""specs/ohlcv-fallback.md — an incomplete Yahoo OHLCV frame and the opt-in
Alpaca daily-bar fallback.

SNDK after its 2026-11-20 8:1 split: Yahoo listed the 11-20 session with
volume and no prices, so the cleaned frame silently ended at 11-19; ten days
later every run failed as stale. All network is faked here.
"""
from __future__ import annotations

import json
import os
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace

import pandas as pd
import pytest

import tradingagents.dataflows.alpaca_bars as ab
import tradingagents.dataflows.stockstats_utils as su
import tradingagents.dataflows.y_finance as yfm
from pipeline import analysis_runner as ar
from tradingagents.dataflows.errors import NoMarketDataError, VendorNotConfiguredError

TODAY = pd.Timestamp("2026-12-05")
CURR = "2026-12-04"


def _yahoo(rows):
    """A yf.download-shaped frame: Date index, OHLCV; None prices = no price."""
    frame = pd.DataFrame(
        [
            {"Date": pd.Timestamp(d), "Open": c, "High": c, "Low": c, "Close": c, "Volume": 1_000}
            for d, c in rows
        ],
        columns=["Date", "Open", "High", "Low", "Close", "Volume"],
    )
    return frame.set_index("Date")


def _alpaca(days, close=100.0):
    return pd.DataFrame(
        [{"Date": pd.Timestamp(d), "Open": close, "High": close, "Low": close, "Close": close, "Volume": 5.0}
         for d in days]
    )


COMPLETE = [("2026-12-01", 90.0), ("2026-12-02", 91.0), ("2026-12-03", 92.0)]
TAIL = [("2026-11-18", 97.0), ("2026-11-19", 94.4), ("2026-12-03", None)]  # the SNDK shape
STALE = [("2026-11-18", 97.0), ("2026-11-19", 94.4)]  # 15 days before CURR
ALPACA_DAYS = ["2026-11-19", "2026-11-20", "2026-12-02", "2026-12-03", "2026-12-04", "2026-12-07"]


@pytest.fixture
def env(tmp_path, monkeypatch):
    """Cache in tmp, a fixed 'today', a switchable fallback, counted fetches."""
    state = {"fallback": "off", "yahoo": COMPLETE, "alpaca": lambda: _alpaca(ALPACA_DAYS), "fetches": 0,
             "log": ""}
    monkeypatch.setattr(
        su, "get_config", lambda: {"data_cache_dir": str(tmp_path), "ohlcv_fallback": state["fallback"],
                                   "ohlcv_fallback_log": state["log"]}
    )
    # Per-process memos start empty for every test (one test = one "run").
    monkeypatch.setattr(su, "_FAILED_FETCHES", {})
    monkeypatch.setattr(su, "_LOGGED_EVENTS", set())
    monkeypatch.setattr(su.pd.Timestamp, "today", staticmethod(lambda: TODAY))
    monkeypatch.setattr(su.yf, "download", lambda *a, **k: _yahoo(state["yahoo"]))

    def fetch(canonical, start, *, now=None):
        state["fetches"] += 1
        result = state["alpaca"]()
        if isinstance(result, Exception):
            raise result
        return result

    monkeypatch.setattr(ab, "fetch_daily_ohlcv", fetch)
    state["dir"] = tmp_path
    return state


# ---------------------------------------------------------------------------
# Completeness rules
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_a_session_listed_without_prices_after_the_newest_priced_row_is_a_tail():
    raw = _yahoo([("2026-11-19", 94.4), ("2026-11-20", None), ("2026-12-05", None)])
    assert su.priceless_tail(raw, pd.Timestamp(CURR)) == [pd.Timestamp("2026-11-20")]


@pytest.mark.unit
def test_a_priceless_row_before_a_priced_one_is_not_a_tail():
    raw = _yahoo([("2026-12-01", None), ("2026-12-02", 91.0)])
    assert su.priceless_tail(raw, pd.Timestamp(CURR)) == []


@pytest.mark.unit
@pytest.mark.parametrize(("newest", "curr", "us", "mainland", "hong_kong", "elsewhere"), [
    ("2026-12-03", "2026-12-04", False, False, False, False),  # a normal pre-market run
    ("2026-12-04", "2026-12-04", False, False, False, False),  # after the close
    ("2026-12-04", "2026-12-07", False, False, False, False),  # a weekend
    ("2026-11-25", "2026-11-27", False, True, True, False),    # Thanksgiving: Shanghai and Hong Kong traded
    ("2026-12-24", "2026-12-28", False, True, False, False),   # Christmas Friday: Shanghai traded
    ("2026-09-30", "2026-10-08", True, False, True, True),     # the mainland's National Day week
    ("2026-12-02", "2026-12-04", True, True, True, False),     # one session missing: seen where the days are known
    ("2026-12-02", "2026-12-07", True, True, True, True),      # two weekdays missing
    ("2026-11-19", "2026-11-24", True, True, True, True),      # SNDK 11-24: silently five days stale
])
def test_a_frame_that_stops_before_the_last_session_is_incomplete(newest, curr, us, mainland, hong_kong, elsewhere):
    priced = pd.DataFrame({"Date": [pd.Timestamp(newest)], "Close": [1.0]})
    for symbol, incomplete in (("SNDK", us), ("BRK-B", us), ("600519.SS", mainland), ("000001.SZ", mainland),
                               ("0700.HK", hong_kong), ("SHOP.TO", elsewhere), ("BTC-USD", elsewhere),
                               ("GC=F", elsewhere)):
        assert (su.incomplete_reason(priced, [], pd.Timestamp(curr), symbol) is not None) is incomplete, symbol


@pytest.mark.unit
def test_a_year_without_its_holidays_lets_one_weekday_pass():
    priced = pd.DataFrame({"Date": [pd.Timestamp("2099-01-05")], "Close": [1.0]})  # a Monday
    for symbol in ("0700.HK", "600519.SS"):
        assert su.incomplete_reason(priced, [], pd.Timestamp("2099-01-07"), symbol) is None
        assert su.incomplete_reason(priced, [], pd.Timestamp("2099-01-08"), symbol) is not None


# ---------------------------------------------------------------------------
# load_ohlcv
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_a_complete_yahoo_frame_never_asks_alpaca(env):
    env["fallback"] = "alpaca"
    frame, source = su.load_ohlcv_with_source("SNDK", CURR)
    assert source == "yahoo" and env["fetches"] == 0
    assert frame["Date"].max() == pd.Timestamp("2026-12-03")


@pytest.mark.unit
def test_with_the_fallback_off_an_incomplete_frame_keeps_upstream_behavior(env):
    env["yahoo"] = TAIL
    frame, source = su.load_ohlcv_with_source("SNDK", "2026-11-20")
    assert source == "yahoo" and env["fetches"] == 0
    assert frame["Date"].max() == pd.Timestamp("2026-11-19")
    env["yahoo"] = STALE
    with pytest.raises(NoMarketDataError, match="stale"):
        su.load_ohlcv("SNDK", CURR)  # a fresh day file is not cached yet: same download shape
    assert env["fetches"] == 0


@pytest.mark.unit
def test_a_priceless_tail_is_served_from_alpaca_without_look_ahead(env):
    env["fallback"], env["yahoo"] = "alpaca", TAIL
    frame, source = su.load_ohlcv_with_source("SNDK", CURR)
    assert source == "alpaca"
    assert frame["Date"].max() == pd.Timestamp(CURR)  # 12-07 is after the requested date
    assert pd.Timestamp("2026-11-20") in set(frame["Date"])


@pytest.mark.unit
def test_a_stale_yahoo_frame_is_served_from_alpaca_instead_of_failing(env):
    env["fallback"], env["yahoo"] = "alpaca", STALE
    frame = su.load_ohlcv("SNDK", CURR)
    assert frame["Date"].max() == pd.Timestamp(CURR)


@pytest.mark.unit
def test_alpaca_bars_are_cached_for_the_day(env):
    env["fallback"], env["yahoo"] = "alpaca", TAIL
    su.load_ohlcv("SNDK", CURR)
    su.load_ohlcv("SNDK", CURR)
    assert env["fetches"] == 1
    assert list(env["dir"].glob("SNDK-Alpaca-data-*.csv"))


@pytest.mark.unit
def test_a_failed_fallback_keeps_yahoo_and_its_stale_error(env):
    env["fallback"], env["yahoo"] = "alpaca", STALE
    env["alpaca"] = lambda: VendorNotConfiguredError("Alpaca keys are not set")
    with pytest.raises(NoMarketDataError, match="stale"):
        su.load_ohlcv("SNDK", CURR)
    assert not list(env["dir"].glob("SNDK-Alpaca-data-*.csv"))  # nothing cached on failure


@pytest.mark.unit
def test_alpaca_bars_no_newer_than_yahoo_are_not_used(env):
    env["fallback"], env["yahoo"] = "alpaca", TAIL
    env["alpaca"] = lambda: _alpaca(["2026-11-18", "2026-11-19"])
    frame, source = su.load_ohlcv_with_source("SNDK", "2026-11-24")
    assert source == "yahoo" and frame["Date"].max() == pd.Timestamp("2026-11-19")


@pytest.mark.unit
def test_a_symbol_alpaca_cannot_price_is_never_sent(env):
    env["fallback"], env["yahoo"] = "alpaca", TAIL
    frame, source = su.load_ohlcv_with_source("0700.HK", "2026-11-20")
    assert source == "yahoo" and env["fetches"] == 0


@pytest.mark.unit
def test_an_empty_yahoo_download_uses_alpaca_when_on_and_raises_when_off(env):
    env["yahoo"] = []
    with pytest.raises(NoMarketDataError, match="no rows"):
        su.load_ohlcv("SNDK", CURR)
    env["fallback"] = "alpaca"
    frame, source = su.load_ohlcv_with_source("SNDK", CURR)
    assert source == "alpaca" and not list(env["dir"].glob("SNDK-YFin-data-*.csv"))


# ---------------------------------------------------------------------------
# get_stock_data (yfinance vendor) renders the fallback rows
# ---------------------------------------------------------------------------


class _FakeTicker:
    def __init__(self, rows):
        self.rows = rows

    def history(self, start=None, end=None, **kwargs):
        frame = _yahoo(self.rows)
        frame.index = frame.index.tz_localize("America/New_York")
        frame["Dividends"], frame["Stock Splits"] = 0.0, 0.0
        return frame


@pytest.mark.unit
def test_get_stock_data_renders_alpaca_rows_for_an_incomplete_range(env, monkeypatch):
    env["fallback"], env["yahoo"] = "alpaca", TAIL
    monkeypatch.setattr(yfm.yf, "Ticker", lambda symbol: _FakeTicker(TAIL))
    out = yfm.get_YFin_data_online("SNDK", "2026-11-15", CURR)
    assert "# Source: Alpaca SIP daily bars" in out and "no prices for 2026-12-03" in out
    assert "2026-12-04" in out and "2026-12-07" not in out


@pytest.mark.unit
def test_get_stock_data_is_unchanged_with_the_fallback_off(env, monkeypatch):
    env["yahoo"] = TAIL
    downloads = []
    monkeypatch.setattr(su.yf, "download", lambda *a, **k: downloads.append(1) or _yahoo(TAIL))
    monkeypatch.setattr(yfm.yf, "Ticker", lambda symbol: _FakeTicker(TAIL))
    out = yfm.get_YFin_data_online("SNDK", "2026-11-15", CURR)
    assert "Alpaca" not in out and env["fetches"] == 0
    assert "2026-11-19" in out
    assert downloads == []  # no extra five-year Yahoo download either
    with pytest.raises(NoMarketDataError, match="stale"):
        monkeypatch.setattr(yfm.yf, "Ticker", lambda symbol: _FakeTicker(STALE))
        yfm.get_YFin_data_online("SNDK", "2026-11-15", CURR)
    assert downloads == []


@pytest.mark.unit
def test_get_stock_data_with_a_complete_range_never_asks_alpaca(env, monkeypatch):
    env["fallback"] = "alpaca"
    monkeypatch.setattr(yfm.yf, "Ticker", lambda symbol: _FakeTicker(COMPLETE))
    out = yfm.get_YFin_data_online("SNDK", "2026-11-15", CURR)
    assert "Alpaca" not in out and env["fetches"] == 0


# ---------------------------------------------------------------------------
# alpaca_bars
# ---------------------------------------------------------------------------


def _bar(ts, close):
    return SimpleNamespace(timestamp=ts, open=close, high=close, low=close, close=close, volume=10)


@pytest.mark.unit
def test_fetch_reads_new_york_session_dates_and_respects_the_sip_delay(monkeypatch):
    monkeypatch.setenv("ALPACA_API_KEY_ID", "k")
    monkeypatch.setenv("ALPACA_API_SECRET_KEY", "s")
    seen = {}

    class Client:
        def get_stock_bars(self, request):
            seen["request"] = request
            return SimpleNamespace(data={"BRK.B": [
                _bar(datetime(2026, 10, 30, 4, 0, tzinfo=timezone.utc), 1.0),  # EDT midnight
                _bar(datetime(2026, 12, 4, 5, 0, tzinfo=timezone.utc), 2.0),   # EST midnight
            ]})

    monkeypatch.setattr(ab, "_bars_client", lambda key, secret: Client())
    now = datetime(2026, 12, 4, 21, 0, tzinfo=timezone.utc)
    frame = ab.fetch_daily_ohlcv("BRK-B", datetime(2021, 12, 5), now=now)
    assert list(frame["Date"]) == [pd.Timestamp("2026-10-30"), pd.Timestamp("2026-12-04")]
    request = seen["request"]
    assert request.symbol_or_symbols == "BRK.B"
    # alpaca-py stores the bound as naive UTC.
    assert request.end.replace(tzinfo=None) == (now - ab.SIP_DELAY).replace(tzinfo=None)
    assert str(request.adjustment.value) == "all" and str(request.feed.value) == "sip"


@pytest.mark.unit
def test_fetch_asks_split_only_bars_only_when_told_and_refuses_other_adjustments(monkeypatch):
    monkeypatch.setenv("ALPACA_API_KEY_ID", "k")
    monkeypatch.setenv("ALPACA_API_SECRET_KEY", "s")
    requests = []

    class Client:
        def get_stock_bars(self, request):
            requests.append(request)
            return SimpleNamespace(data={"SPY": [_bar(datetime(2026, 12, 4, 5, 0, tzinfo=timezone.utc), 680.0)]})

    monkeypatch.setattr(ab, "_bars_client", lambda key, secret: Client())
    ab.fetch_daily_ohlcv("SPY", datetime(2026, 10, 1))
    ab.fetch_daily_ohlcv("SPY", datetime(2026, 10, 1), adjustment="split")
    ab.fetch_daily_ohlcv("SPY", datetime(2026, 10, 1), adjustment="raw")
    assert [str(r.adjustment.value) for r in requests] == ["all", "split", "raw"]  # the default is unchanged
    for junk in ("dividend", "ALL", ""):
        with pytest.raises(ValueError, match="adjustment"):
            ab.fetch_daily_ohlcv("SPY", datetime(2026, 10, 1), adjustment=junk)
    assert len(requests) == 3  # refused before any request


@pytest.mark.unit
def test_fetch_refuses_without_keys_or_for_non_us_symbols(monkeypatch):
    for name in ("ALPACA_API_KEY", "ALPACA_API_KEY_ID", "ALPACA_SECRET_KEY", "ALPACA_API_SECRET_KEY"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(ab, "_bars_client", lambda *a: pytest.fail("no network without keys"))
    with pytest.raises(VendorNotConfiguredError):
        ab.fetch_daily_ohlcv("SNDK", datetime(2021, 12, 5))
    for symbol in ("0700.HK", "GC=F", "^GSPC", "600519.SS"):
        assert ab.alpaca_symbol(symbol) is None
        with pytest.raises(NoMarketDataError):
            ab.fetch_daily_ohlcv(symbol, datetime(2021, 12, 5))


@pytest.mark.unit
def test_fetch_with_no_bars_is_no_market_data(monkeypatch):
    monkeypatch.setenv("ALPACA_API_KEY_ID", "k")
    monkeypatch.setenv("ALPACA_API_SECRET_KEY", "s")
    monkeypatch.setattr(ab, "_bars_client", lambda *a: SimpleNamespace(get_stock_bars=lambda r: SimpleNamespace(data={})))
    with pytest.raises(NoMarketDataError):
        ab.fetch_daily_ohlcv("ZZZZQ", datetime(2021, 12, 5))


@pytest.mark.unit
def test_the_fallback_setting_accepts_only_off_or_alpaca():
    from tradingagents.default_config import _apply_env_overrides

    assert _apply_env_overrides({"ohlcv_fallback": "off"}, {"TRADINGAGENTS_OHLCV_FALLBACK": "Alpaca"})[
        "ohlcv_fallback"] == "alpaca"
    with pytest.raises(ValueError, match="TRADINGAGENTS_OHLCV_FALLBACK"):
        _apply_env_overrides({"ohlcv_fallback": "off"}, {"TRADINGAGENTS_OHLCV_FALLBACK": "yahoo"})


@pytest.mark.unit
def test_get_stock_data_keeps_upstream_behavior_on_an_empty_range(env, monkeypatch):
    env["fallback"] = "alpaca"
    monkeypatch.setattr(yfm.yf, "Ticker", lambda symbol: SimpleNamespace(history=lambda **k: pd.DataFrame()))
    with pytest.raises(NoMarketDataError, match="no rows"):
        yfm.get_YFin_data_online("SNDK", "2026-11-15", CURR)
    assert env["fetches"] == 0


# ---------------------------------------------------------------------------
# Event log, per-run failure memo (specs/ohlcv-fallback.md "Event log")
# ---------------------------------------------------------------------------


def _events(path):
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()] if path.exists() else []


@pytest.mark.unit
def test_each_decision_is_logged_once_per_run(env):
    log = env["dir"] / "logs" / "ohlcv_fallback.jsonl"
    env["fallback"], env["yahoo"], env["log"] = "alpaca", TAIL, str(log)
    su.load_ohlcv("SNDK", CURR)
    su.load_ohlcv("SNDK", CURR)  # served again from the Alpaca cache: no second line
    rows = _events(log)
    assert [(r["symbol"], r["date"], r["outcome"], r["through"]) for r in rows] == [
        ("SNDK", CURR, "served", CURR)]
    assert rows[0]["reason"] == "no prices for 2026-12-03"


@pytest.mark.unit
def test_a_failed_read_is_logged_and_not_repeated_in_the_same_run(env):
    log = env["dir"] / "ohlcv_fallback.jsonl"
    env["fallback"], env["yahoo"], env["log"] = "alpaca", TAIL, str(log)
    env["alpaca"] = lambda: TimeoutError("Alpaca bars request exceeded 20s")
    for _ in range(3):
        frame, source = su.load_ohlcv_with_source("SNDK", "2026-11-24")  # 2 weekdays short
        assert source == "yahoo"
    assert env["fetches"] == 1
    rows = _events(log)
    assert [(r["outcome"], r["detail"]) for r in rows] == [
        ("failed", "TimeoutError: Alpaca bars request exceeded 20s")]


@pytest.mark.unit
def test_off_not_newer_and_ineligible_are_logged_and_no_path_writes_nothing(env):
    log = env["dir"] / "events.jsonl"
    env["yahoo"], env["log"] = TAIL, str(log)
    su.load_ohlcv_with_source("SNDK", "2026-11-24")              # fallback off (2 weekdays short)
    env["fallback"] = "alpaca"
    su.load_ohlcv_with_source("0700.HK", "2026-11-24")           # not a US equity
    env["alpaca"] = lambda: _alpaca(["2026-11-18", "2026-11-19"])
    su.load_ohlcv_with_source("MU", "2026-11-24")                # bars not newer
    assert [(r["symbol"], r["outcome"]) for r in _events(log)] == [
        ("SNDK", "off"), ("0700.HK", "ineligible"), ("MU", "not-newer")]
    env["log"] = ""
    su.load_ohlcv_with_source("AMD", "2026-11-24")
    assert len(_events(log)) == 3


@pytest.mark.unit
def test_an_unwritable_log_never_fails_the_read(env):
    env["fallback"], env["yahoo"] = "alpaca", TAIL
    blocker = env["dir"] / "file"
    blocker.write_text("x")
    env["log"] = str(blocker / "sub" / "log.jsonl")  # a directory under a file
    frame, source = su.load_ohlcv_with_source("SNDK", CURR)
    assert source == "alpaca"


# ---------------------------------------------------------------------------
# alpaca_bars: deadline and one retry
# ---------------------------------------------------------------------------


@pytest.fixture
def keys(monkeypatch):
    monkeypatch.setenv("ALPACA_API_KEY_ID", "k")
    monkeypatch.setenv("ALPACA_API_SECRET_KEY", "s")
    monkeypatch.setattr(ab, "_sleep", lambda s: None)


def _client(*outcomes):
    """A bars client answering each call with the next outcome (raise or return)."""
    calls = []

    def get_stock_bars(request):
        outcome = outcomes[len(calls)]
        calls.append(request)
        if callable(outcome):
            return outcome()
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome

    return SimpleNamespace(get_stock_bars=get_stock_bars), calls


OK = SimpleNamespace(data={"SNDK": [_bar(datetime(2026, 12, 4, 5, 0, tzinfo=timezone.utc), 102.46)]})


def _api_error(status, message="x"):
    """alpaca-py's own APIError around a requests HTTPError with ``status``."""
    import requests
    from alpaca.common.exceptions import APIError

    response = requests.Response()
    response.status_code = status
    return APIError(json.dumps({"message": message}), requests.exceptions.HTTPError(response=response))


@pytest.mark.unit
@pytest.mark.parametrize("transient", [
    TimeoutError("read timed out"), ConnectionError("unreachable"), OSError("reset"),
    pytest.param("requests-timeout", id="requests-ReadTimeout"),
    pytest.param("requests-connection", id="requests-ConnectionError"),
    pytest.param(503, id="alpaca-APIError-503"),
])
def test_a_transient_failure_is_retried_once(keys, monkeypatch, transient):
    import requests

    if transient == "requests-timeout":
        transient = requests.exceptions.ReadTimeout("read timed out")
    elif transient == "requests-connection":
        transient = requests.exceptions.ConnectionError("unreachable")
    elif isinstance(transient, int):
        transient = _api_error(transient)
    client, calls = _client(transient, OK)
    monkeypatch.setattr(ab, "_bars_client", lambda *a: client)
    frame = ab.fetch_daily_ohlcv("SNDK", datetime(2021, 12, 5))
    assert len(calls) == 2 and frame["Close"].iloc[-1] == 102.46


@pytest.mark.unit
def test_a_rejected_symbol_is_no_data_but_an_outage_naming_it_is_not(keys, monkeypatch):
    client, calls = _client(_api_error(400, "invalid symbol: XYZW"))
    monkeypatch.setattr(ab, "_bars_client", lambda *a: client)
    with pytest.raises(NoMarketDataError, match="rejects the symbol"):
        ab.fetch_daily_ohlcv("XYZW", datetime(2021, 12, 5))
    assert len(calls) == 1
    outage = ConnectionError("Max retries exceeded with url: /v2/stocks/bars?symbols=SNDK")
    client, calls = _client(outage, outage)
    monkeypatch.setattr(ab, "_bars_client", lambda *a: client)
    with pytest.raises(ConnectionError):
        ab.fetch_daily_ohlcv("SNDK", datetime(2021, 12, 5))
    assert len(calls) == 2


@pytest.mark.unit
def test_a_refusal_is_not_retried_and_a_second_failure_raises(keys, monkeypatch):
    client, calls = _client(_api_error(403), OK)
    monkeypatch.setattr(ab, "_bars_client", lambda *a: client)
    with pytest.raises(Exception, match="x"):
        ab.fetch_daily_ohlcv("SNDK", datetime(2021, 12, 5))
    assert len(calls) == 1
    client, calls = _client(TimeoutError("one"), TimeoutError("two"))
    monkeypatch.setattr(ab, "_bars_client", lambda *a: client)
    with pytest.raises(TimeoutError, match="two"):
        ab.fetch_daily_ohlcv("SNDK", datetime(2021, 12, 5))
    assert len(calls) == 2


@pytest.mark.unit
def test_a_stalled_request_is_abandoned_at_the_deadline(keys, monkeypatch):
    import threading
    import time as _time

    release = threading.Event()
    client, calls = _client(lambda: release.wait(5) and OK, lambda: release.wait(5) and OK)
    monkeypatch.setattr(ab, "_bars_client", lambda *a: client)
    monkeypatch.setattr(ab, "REQUEST_DEADLINE_S", 0.2)
    started = _time.monotonic()
    try:
        with pytest.raises(TimeoutError, match="exceeded"):
            ab.fetch_daily_ohlcv("SNDK", datetime(2021, 12, 5))
    finally:
        release.set()
    assert len(calls) == 2 and _time.monotonic() - started < 2.0


@pytest.mark.unit
def test_a_remembered_failure_still_logs_each_requested_date(env):
    log = env["dir"] / "ohlcv_fallback.jsonl"
    env["fallback"], env["yahoo"], env["log"] = "alpaca", TAIL, str(log)
    env["alpaca"] = lambda: TimeoutError("Alpaca bars request exceeded 20s")
    su.load_ohlcv_with_source("SNDK", "2026-11-24")
    with pytest.raises(NoMarketDataError):  # 15 days stale, Alpaca not asked again
        su.load_ohlcv_with_source("SNDK", CURR)
    assert env["fetches"] == 1
    assert [(r["date"], r["outcome"], r["detail"]) for r in _events(log)] == [
        ("2026-11-24", "failed", "TimeoutError: Alpaca bars request exceeded 20s"),
        (CURR, "failed", "TimeoutError: Alpaca bars request exceeded 20s")]


@pytest.mark.unit
def test_a_home_relative_log_path_is_the_same_file_for_writer_and_review(env, monkeypatch):
    from pipeline import daily_review as dr

    monkeypatch.setenv("HOME", str(env["dir"]))
    env["fallback"], env["yahoo"], env["log"] = "alpaca", TAIL, "~/x/log.jsonl"
    env["alpaca"] = lambda: TimeoutError("Alpaca bars request exceeded 20s")
    su.load_ohlcv_with_source("SNDK", "2026-11-24")
    assert _events(env["dir"] / "x" / "log.jsonl")[0]["outcome"] == "failed"
    facts = dr.ohlcv_fallback_facts(datetime(2026, 11, 24).date(), "~/x/log.jsonl")
    assert facts["failed"] == {"SNDK": "TimeoutError"}


# ---------------------------------------------------------------------------
# The plan validator's price reference ("Plan validator", MU 2026-12-16)
# ---------------------------------------------------------------------------

RUN_DAY = date(2026, 12, 16)  # a Wednesday
PRE_MARKET = datetime(2026, 12, 16, 11, 0, tzinfo=timezone.utc)  # 06:00 New York
CN_SLOT = datetime(2026, 12, 16, 0, 30, tzinfo=timezone.utc)  # 08:30 Shanghai
#: Twenty weekdays ending with the last finished session, 2026-12-15.
DAYS = [day.strftime("%Y-%m-%d") for day in pd.bdate_range(end="2026-12-15", periods=20)]


def _rising(days, first=100.0):
    """Closes one apart (high = low = close), so every true range is 1."""
    return [(day, first + i) for i, day in enumerate(days)]


@pytest.fixture
def mu(env, monkeypatch):
    """``env`` on the MU run day, with counted Yahoo downloads."""
    env["downloads"] = 0

    def download(*args, **kwargs):
        env["downloads"] += 1
        return _yahoo(env["yahoo"])

    monkeypatch.setattr(su.yf, "download", download)
    monkeypatch.setattr(su.pd.Timestamp, "today", staticmethod(lambda: pd.Timestamp(RUN_DAY)))
    env["yahoo"] = _rising(DAYS)
    return env


def _stamp(path, written):
    """Set a file's time explicitly: the clock of the machine running the
    tests must not decide whether a cache file is old."""
    os.utime(path, (written.timestamp(), written.timestamp()))


def _stamp_day_files(env, written):
    paths = list(env["dir"].glob("*-data-*.csv"))
    assert paths
    for path in paths:
        _stamp(path, written)


@pytest.mark.unit
def test_the_validator_reads_the_fallback_bars_the_graph_was_served(mu):
    """Yahoo lists the last two sessions without prices; the graph runs on
    Alpaca's bars, and so does the plan check — from the same cached files,
    without the in-progress bar Alpaca already shows."""
    mu["fallback"] = "alpaca"
    mu["yahoo"] = _rising(DAYS[:-2]) + [(day, None) for day in DAYS[-2:]]
    mu["alpaca"] = lambda: _yahoo([*_rising(DAYS, first=200.0), ("2026-12-16", 900.0)]).reset_index()
    frame, source = su.load_ohlcv_with_source("MU", RUN_DAY.isoformat())
    assert source == "alpaca"
    _stamp_day_files(mu, PRE_MARKET)

    assert ar.default_ohlcv_fetcher("MU", RUN_DAY, now=PRE_MARKET) == (219.0, 1.0)
    assert (mu["downloads"], mu["fetches"]) == (1, 1)  # nothing read twice


@pytest.mark.unit
@pytest.mark.parametrize(("now", "last_close"), [
    (PRE_MARKET, 119.0),
    (datetime(2026, 12, 16, 15, 0, tzinfo=timezone.utc), 119.0),   # 10:00 New York
    (datetime(2026, 12, 16, 21, 15, tzinfo=timezone.utc), 119.0),  # 16:15: not settled yet
    (datetime(2026, 12, 16, 21, 45, tzinfo=timezone.utc), 500.0),  # 16:45
])
def test_an_in_progress_bar_is_never_the_last_close(mu, now, last_close):
    mu["yahoo"] = [*_rising(DAYS), ("2026-12-16", 500.0)]
    assert ar.default_ohlcv_fetcher("MU", RUN_DAY, now=now)[0] == last_close


@pytest.mark.unit
@pytest.mark.parametrize(("hole", "expected"), [
    (None, (119.0, 1.0)),  # Yahoo's finished bars, not Alpaca's 219 or its partial 220
    (-5, (None, None)),    # a hole in them fails the check; Alpaca's bars do not stand in
])
def test_the_day_in_progress_never_picks_the_validators_source(mu, hole, expected):
    """Intended (AC9): during the session Yahoo lists the run day without a
    Close, which sends the graph to Alpaca. The validator chooses its source
    on finished sessions only, so it stays on Yahoo, for better or worse."""
    run_day = RUN_DAY.isoformat()
    rows = _rising(DAYS)
    if hole is not None:
        rows[hole] = (rows[hole][0], None)
    mu["fallback"], mu["yahoo"] = "alpaca", [*rows, (run_day, None)]
    mu["alpaca"] = lambda: _yahoo(_rising([*DAYS, run_day], first=200.0)).reset_index()
    frame, source = su.load_ohlcv_with_source("MU", run_day)
    assert source == "alpaca" and list(frame["Close"].tail(2)) == [219.0, 220.0]
    now = datetime(2026, 12, 16, 15, 0, tzinfo=timezone.utc)  # 10:00 New York
    _stamp_day_files(mu, now)

    assert ar.default_ohlcv_fetcher("MU", RUN_DAY, now=now) == expected
    assert (mu["downloads"], mu["fetches"]) == (1, 1)  # both day files reused, Alpaca not asked again


@pytest.mark.unit
@pytest.mark.parametrize(("fallback", "alpaca", "yahoo"), [
    ("off", None, [*_rising(DAYS[:-1]), (DAYS[-1], None)]),                        # last session priceless
    ("alpaca", TimeoutError("slow"), [*_rising(DAYS[:-1]), (DAYS[-1], None)]),     # ...and no rescue
    ("alpaca", "not-newer", [*_rising(DAYS[:-1]), (DAYS[-1], None)]),
    ("off", None, _rising(DAYS[:-2])),                                             # two weekdays short
    ("off", None, _rising(DAYS[-14:])),                                            # no 14 true ranges
    ("off", None, []),
])
def test_the_validator_fails_closed_on_unusable_bars(mu, fallback, alpaca, yahoo):
    """``load_ohlcv`` would still serve most of these frames; a plan is never
    validated on them."""
    mu["fallback"], mu["yahoo"] = fallback, yahoo
    if alpaca == "not-newer":
        mu["alpaca"] = lambda: _yahoo(_rising(DAYS[:-1])).reset_index()
    elif alpaca is not None:
        mu["alpaca"] = lambda: alpaca
    assert ar.default_ohlcv_fetcher("MU", RUN_DAY, now=PRE_MARKET) == (None, None)


NAN, INF = float("nan"), float("inf")


@pytest.mark.unit
@pytest.mark.parametrize(("position", "usable"), [(-1, False), (-2, False), (-15, False), (-16, True)])
@pytest.mark.parametrize(("column", "value"), [
    ("Open", NAN), ("High", NAN), ("Low", NAN),  # filled from a neighbouring session by the cleaning
    ("Close", NAN),                              # its row dropped: the next true range spans two sessions
    ("Close", INF), ("High", INF), ("Low", 0.0), ("Close", -5.0),
    ("High", 50.0), ("Low", 500.0),              # below / above the bar's own close
])
def test_a_listed_bar_without_usable_prices_is_not_used(mu, monkeypatch, column, value, position, usable):
    """Harmless before the fifteen bars read, never inside them."""
    frame = _yahoo(_rising(DAYS))
    frame.iloc[position, frame.columns.get_loc(column)] = value
    monkeypatch.setattr(su.yf, "download", lambda *a, **k: frame.copy())
    expected = (119.0, 1.0) if usable else (None, None)
    assert ar.default_ohlcv_fetcher("MU", RUN_DAY, now=PRE_MARKET) == expected


@pytest.mark.unit
def test_the_rounding_of_adjusted_prices_is_not_an_impossible_bar(mu, monkeypatch):
    """A dividend ratio can leave a high a few ulps under its own close."""
    frame = _yahoo(_rising(DAYS))
    frame["High"] *= 1 - 1e-12
    frame["Low"] *= 1 + 1e-12
    monkeypatch.setattr(su.yf, "download", lambda *a, **k: frame.copy())
    assert ar.default_ohlcv_fetcher("MU", RUN_DAY, now=PRE_MARKET) == pytest.approx((119.0, 1.0))


#: Yahoo lists the last two sessions without prices: the fallback is asked.
YAHOO_TAIL = [*_rising(DAYS[:-2]), *((day, None) for day in DAYS[-2:])]


@pytest.mark.unit
@pytest.mark.parametrize("cached", [False, True])
@pytest.mark.parametrize(("position", "usable"), [(-1, False), (-2, False), (-15, False), (-16, True)])
def test_a_hole_in_the_fallback_bars_is_not_used_either(mu, cached, position, usable):
    rows = _rising(DAYS, first=200.0)
    rows[position] = (rows[position][0], None)
    mu["fallback"], mu["yahoo"] = "alpaca", YAHOO_TAIL
    mu["alpaca"] = lambda: _yahoo(rows).reset_index()
    if cached:  # the graph's read left both day files behind
        assert su.load_ohlcv_with_source("MU", RUN_DAY.isoformat())[1] == "alpaca"
        _stamp_day_files(mu, PRE_MARKET)
    expected = (219.0, 1.0) if usable else (None, None)
    assert ar.default_ohlcv_fetcher("MU", RUN_DAY, now=PRE_MARKET) == expected
    assert mu["fetches"] == 1


@pytest.mark.unit
def test_a_yahoo_hole_never_rejects_a_complete_fallback_frame(mu):
    rows = list(YAHOO_TAIL)
    rows[-6] = (rows[-6][0], None)
    mu["fallback"], mu["yahoo"] = "alpaca", rows
    mu["alpaca"] = lambda: _yahoo(_rising(DAYS, first=200.0)).reset_index()
    assert ar.default_ohlcv_fetcher("MU", RUN_DAY, now=PRE_MARKET) == (219.0, 1.0)


@pytest.mark.unit
def test_a_hole_between_priced_rows_changes_nothing_for_the_graph(mu):
    """The graph is still served Yahoo without the row, and nobody asks
    Alpaca; only the plan check refuses those bars."""
    rows = _rising(DAYS)
    rows[-5] = (rows[-5][0], None)
    mu["fallback"], mu["yahoo"] = "alpaca", rows
    frame, source = su.load_ohlcv_with_source("MU", RUN_DAY.isoformat())
    assert source == "yahoo" and len(frame) == len(DAYS) - 1
    assert ar.default_ohlcv_fetcher("MU", RUN_DAY, now=PRE_MARKET) == (None, None)
    assert mu["fetches"] == 0


@pytest.mark.unit
def test_one_omitted_us_session_is_read_from_the_fallback(mu):
    """Until 2026-12-25 the graph ran a session behind, without a word, and
    the BUY plan failed: one missing weekday could have been a holiday."""
    mu["yahoo"] = _rising(DAYS[:-1])
    assert su.load_ohlcv_with_source("MU", RUN_DAY.isoformat())[1] == "yahoo"  # off: nothing changes
    assert ar.default_ohlcv_fetcher("MU", RUN_DAY, now=PRE_MARKET) == (None, None)
    assert mu["fetches"] == 0
    mu["fallback"] = "alpaca"
    mu["alpaca"] = lambda: _yahoo(_rising(DAYS, first=200.0)).reset_index()
    frame, source = su.load_ohlcv_with_source("MU", RUN_DAY.isoformat())
    assert source == "alpaca" and frame["Date"].max() == pd.Timestamp(DAYS[-1])
    assert ar.default_ohlcv_fetcher("MU", RUN_DAY, now=PRE_MARKET) == (200.0 + len(DAYS) - 1, 1.0)
    assert mu["fetches"] == 1


@pytest.mark.unit
def test_fallback_bars_must_reach_the_last_finished_session_too(mu):
    mu["fallback"], mu["yahoo"] = "alpaca", _rising(DAYS[:-2])
    mu["alpaca"] = lambda: _yahoo(_rising(DAYS[:-1], first=200.0)).reset_index()  # newer, still one short
    assert ar.default_ohlcv_fetcher("MU", RUN_DAY, now=PRE_MARKET) == (None, None)
    assert mu["fetches"] == 1


@pytest.mark.unit
@pytest.mark.parametrize("run_day", [date(2026, 12, 12), date(2026, 12, 13), date(2026, 12, 14)])
@pytest.mark.parametrize(("newest", "expected"), [("2026-12-11", (117.0, 1.0)), ("2026-12-10", (None, None))])
def test_a_weekend_rolls_back_to_friday(mu, run_day, newest, expected):
    """Saturday, Sunday and Monday before the open all need Friday's bar."""
    mu["yahoo"] = [row for row in _rising(DAYS) if row[0] <= newest]
    now = datetime(run_day.year, run_day.month, run_day.day, 11, 0, tzinfo=timezone.utc)
    assert ar.default_ohlcv_fetcher("MU", run_day, now=now) == expected


@pytest.mark.unit
@pytest.mark.parametrize(("newest", "run_day"), [
    ("2026-11-25", date(2026, 11, 27)),  # Thanksgiving between them
    ("2026-12-24", date(2026, 12, 28)),  # Christmas (a Friday) and a weekend
])
def test_the_session_after_a_us_holiday_has_a_price_reference(mu, newest, run_day):
    """Until 2026-12-25 the holiday read as a missing bar and every BUY plan
    of that slot was invalid. A session missing before it still is."""
    days = [day.strftime("%Y-%m-%d") for day in pd.bdate_range(end=newest, periods=20)]
    now = datetime(run_day.year, run_day.month, run_day.day, 11, 0, tzinfo=timezone.utc)
    mu["yahoo"] = _rising(days)
    assert ar.default_ohlcv_fetcher("MU", run_day, now=now) == (119.0, 1.0)
    mu["yahoo"] = _rising(days[:-1])
    for path in mu["dir"].glob("*.csv"):
        path.unlink()  # the day file of the first read
    assert ar.default_ohlcv_fetcher("MU", run_day, now=now) == (None, None)


@pytest.mark.unit
@pytest.mark.parametrize(("ticker", "reference"), [("SHOP", (119.0, 1.0)), ("SHOP.TO", (None, None))])
def test_another_exchange_s_missing_session_is_not_a_us_holiday(mu, ticker, reference):
    """Toronto traded on 2026-11-26: a frame that ends on 11-25 is short there."""
    mu["yahoo"] = _rising([day.strftime("%Y-%m-%d") for day in pd.bdate_range(end="2026-11-25", periods=20)])
    now = datetime(2026, 11, 27, 11, 0, tzinfo=timezone.utc)
    assert ar.default_ohlcv_fetcher(ticker, date(2026, 11, 27), now=now) == reference


@pytest.mark.unit
@pytest.mark.parametrize("ticker", ["0700.HK", "600519.SS", "000001.SZ"])
def test_a_cn_or_hk_plan_needs_its_exchange_s_last_session(mu, monkeypatch, ticker):
    assert ar.default_ohlcv_fetcher(ticker, RUN_DAY, now=CN_SLOT) == (119.0, 1.0)
    mu["yahoo"] = _rising(DAYS[:-4])
    for path in mu["dir"].glob("*.csv"):
        path.unlink()  # the day file of the first read
    assert ar.default_ohlcv_fetcher(ticker, RUN_DAY, now=CN_SLOT) == (None, None)
    # In a year without their holidays they are exempt: they close for whole weeks.
    monkeypatch.setattr(su, "holidays", lambda symbol, year: None)
    assert ar.default_ohlcv_fetcher(ticker, RUN_DAY, now=CN_SLOT) == (115.0, 1.0)
    assert ar.default_ohlcv_fetcher("AMD", RUN_DAY, now=PRE_MARKET) == (None, None)


@pytest.mark.unit
@pytest.mark.parametrize(("ticker", "reference"), [("600519.SS", (119.0, 1.0)), ("0700.HK", (None, None))])
def test_the_session_after_a_long_holiday_has_a_price_reference(mu, ticker, reference):
    """The mainland was closed from 10-01 to 10-07, Hong Kong on 10-01 only."""
    mu["yahoo"] = _rising([day.strftime("%Y-%m-%d") for day in pd.bdate_range(end="2026-09-30", periods=20)])
    now = datetime(2026, 10, 8, 0, 30, tzinfo=timezone.utc)  # 08:30 Shanghai
    assert ar.default_ohlcv_fetcher(ticker, date(2026, 10, 8), now=now) == reference


@pytest.mark.unit
def test_a_listed_hole_fails_a_cn_or_hk_plan_too(mu):
    mu["yahoo"] = [(day, None if day == DAYS[-4] else close) for day, close in _rising(DAYS)]
    assert ar.default_ohlcv_fetcher("0700.HK", RUN_DAY, now=CN_SLOT) == (None, None)


@pytest.mark.unit
def test_the_validators_log_line_carries_the_analysis_date(mu):
    log = mu["dir"] / "events.jsonl"
    mu["fallback"], mu["log"] = "alpaca", str(log)
    mu["yahoo"] = [*_rising(DAYS[:-1]), (DAYS[-1], None)]
    mu["alpaca"] = lambda: _yahoo(_rising(DAYS)).reset_index()
    ar.default_ohlcv_fetcher("MU", RUN_DAY, now=PRE_MARKET)
    assert [(r["date"], r["outcome"], r["through"]) for r in _events(log)] == [
        ("2026-12-16", "served", "2026-12-15")]


# The validator's cache cutoff ("Cache written after the bar was final"):
# 16:45 New York on the run day is already 2026-12-17 on the Shanghai host.

IN_SESSION = datetime(2026, 12, 16, 20, 0, tzinfo=timezone.utc)  # 15:00 New York
FINAL_AT = datetime(2026, 12, 16, 21, 30, tzinfo=timezone.utc)   # 16:30
AFTER_CLOSE = datetime(2026, 12, 16, 21, 45, tzinfo=timezone.utc)  # 16:45


def _day_file(env, source, rows, written):
    """The loader's own day file of ``source`` ("YFin" or "Alpaca") for MU."""
    today = pd.Timestamp.today()  # the fixture's
    start, end = today - pd.DateOffset(years=5), today + pd.Timedelta(days=1)
    path = env["dir"] / f"MU-{source}-data-{start:%Y-%m-%d}-{end:%Y-%m-%d}.csv"
    _yahoo(rows).reset_index().to_csv(path, index=False)
    _stamp(path, written)
    return path


def _run_day_bar(close, first=100.0):
    return [*_rising(DAYS, first=first), ("2026-12-16", close)]


@pytest.fixture
def shanghai(mu, monkeypatch):
    """``mu`` on a host whose date is already the day after the run day."""
    monkeypatch.setattr(su.pd.Timestamp, "today", staticmethod(lambda: pd.Timestamp("2026-12-17")))
    return mu


@pytest.mark.unit
@pytest.mark.parametrize(("written", "last_close", "downloads"), [
    (IN_SESSION, 120.0, 1),
    (FINAL_AT - timedelta(seconds=1), 120.0, 1),
    (FINAL_AT, 119.5, 0),  # written since: reused
])
def test_a_yahoo_file_from_before_the_final_bar_is_fetched_again(shanghai, written, last_close, downloads):
    _day_file(shanghai, "YFin", _run_day_bar(119.5), written)
    shanghai["yahoo"] = _run_day_bar(120.0)
    # The graph's own read is unchanged: a past day on this host, so the file serves.
    assert su.load_ohlcv("MU", RUN_DAY.isoformat())["Close"].iloc[-1] == 119.5
    assert shanghai["downloads"] == 0
    assert ar.default_ohlcv_fetcher("MU", RUN_DAY, now=AFTER_CLOSE)[0] == last_close
    assert shanghai["downloads"] == downloads


@pytest.mark.unit
@pytest.mark.parametrize("error", [None, ConnectionError("Yahoo is down")])
def test_a_failed_yahoo_refetch_never_returns_to_the_old_file(shanghai, monkeypatch, error):
    _day_file(shanghai, "YFin", _run_day_bar(119.5), IN_SESSION)
    asked = []

    def download(*args, **kwargs):
        asked.append(1)
        if error is not None:
            raise error
        return _yahoo([])

    monkeypatch.setattr(su.yf, "download", download)
    assert ar.default_ohlcv_fetcher("MU", RUN_DAY, now=AFTER_CLOSE) == (None, None)
    assert asked == [1]


@pytest.mark.unit
@pytest.mark.parametrize("yahoo", [
    pytest.param([], id="yahoo-empty"), pytest.param(_run_day_bar(None), id="yahoo-priceless"),
])  # the loader's two ways to the fallback
@pytest.mark.parametrize(("written", "alpaca", "last_close", "fetches"), [
    (IN_SESSION, "final", 220.0, 1),
    (FINAL_AT - timedelta(seconds=1), "final", 220.0, 1),
    (FINAL_AT, "final", 219.5, 0),
    (IN_SESSION, "fails", None, 1),
])
def test_a_fallback_file_from_before_the_final_bar_is_fetched_again(
    shanghai, yahoo, written, alpaca, last_close, fetches
):
    _day_file(shanghai, "Alpaca", _run_day_bar(219.5, first=200.0), written)
    shanghai["fallback"], shanghai["yahoo"] = "alpaca", yahoo
    shanghai["alpaca"] = lambda: (
        TimeoutError("slow") if alpaca == "fails" else _yahoo(_run_day_bar(220.0, first=200.0)).reset_index()
    )
    assert ar.default_ohlcv_fetcher("MU", RUN_DAY, now=AFTER_CLOSE)[0] == last_close
    assert shanghai["fetches"] == fetches


@pytest.mark.unit
def test_the_refresh_ttl_does_not_vouch_for_a_bar_either(mu, monkeypatch):
    """On a New York host the run day is today: the file is six minutes old,
    inside the TTL, and still from before the bar was final."""
    _day_file(mu, "YFin", _run_day_bar(119.5), FINAL_AT - timedelta(minutes=1))
    now = FINAL_AT + timedelta(minutes=5)
    monkeypatch.setattr(su, "time", SimpleNamespace(time=now.timestamp))
    mu["yahoo"] = _run_day_bar(120.0)
    assert su.load_ohlcv("MU", RUN_DAY.isoformat())["Close"].iloc[-1] == 119.5  # the graph's TTL rule
    assert ar.default_ohlcv_fetcher("MU", RUN_DAY, now=now) == (120.0, 1.0)
    assert mu["downloads"] == 1


@pytest.mark.unit
def test_the_files_age_is_taken_before_its_rows(shanghai, monkeypatch):
    """Rewritten right after the read, the file looks final; the rows are not."""
    path = _day_file(shanghai, "YFin", _run_day_bar(119.5), IN_SESSION)
    shanghai["yahoo"] = _run_day_bar(120.0)
    read_csv = pd.read_csv

    def read_then_rewritten(*args, **kwargs):
        rows = read_csv(*args, **kwargs)
        _stamp(path, AFTER_CLOSE)
        return rows

    monkeypatch.setattr(su.pd, "read_csv", read_then_rewritten)
    assert ar.default_ohlcv_fetcher("MU", RUN_DAY, now=AFTER_CLOSE)[0] == 120.0


@pytest.mark.unit
@pytest.mark.parametrize(("written", "last_close", "downloads"), [
    (datetime(2026, 12, 11, 20, 0, tzinfo=timezone.utc), 117.0, 1),  # Friday 15:00 New York
    (datetime(2026, 12, 13, 17, 0, tzinfo=timezone.utc), 116.5, 0),  # Sunday noon: Friday's bar was final
])
def test_over_a_weekend_the_cutoff_is_fridays_close(mu, monkeypatch, written, last_close, downloads):
    monday = date(2026, 12, 14)
    monkeypatch.setattr(su.pd.Timestamp, "today", staticmethod(lambda: pd.Timestamp(monday)))
    _day_file(mu, "YFin", [*_rising(DAYS[:-3]), ("2026-12-11", 116.5)], written)
    mu["yahoo"] = _rising(DAYS[:-2])
    now = datetime(2026, 12, 14, 11, 0, tzinfo=timezone.utc)
    assert ar.default_ohlcv_fetcher("MU", monday, now=now)[0] == last_close
    assert mu["downloads"] == downloads


@pytest.mark.unit
@pytest.mark.parametrize(("ticker", "last_day", "expected"), [
    ("MU", date(2026, 12, 16), FINAL_AT),
    ("MU", date(2026, 12, 13), datetime(2026, 12, 11, 21, 30, tzinfo=timezone.utc)),     # Sunday -> Friday
    ("MU", date(2026, 7, 15), datetime(2026, 7, 15, 20, 30, tzinfo=timezone.utc)),       # daylight time
    ("0700.HK", date(2026, 12, 16), datetime(2026, 12, 16, 8, 30, tzinfo=timezone.utc)),
    ("600519.SS", date(2026, 12, 12), datetime(2026, 12, 11, 7, 30, tzinfo=timezone.utc)),
])
def test_a_bar_is_final_half_an_hour_after_its_own_markets_close(ticker, last_day, expected):
    assert ar.bar_final_at(ticker, last_day) == expected


@pytest.mark.unit
def test_concurrent_jobs_read_prices_one_at_a_time(monkeypatch):
    """``yf.download`` shares module globals between threads."""
    import threading
    import time as _time
    from concurrent.futures import ThreadPoolExecutor

    guard, active, peak = threading.Lock(), [0], [0]

    def slow_read(symbol, requested_date, last_day, bars, *, final_at):
        with guard:
            active[0] += 1
            peak[0] = max(peak[0], active[0])
        _time.sleep(0.05)
        with guard:
            active[0] -= 1
        return _yahoo(_rising(DAYS[-15:])).reset_index()

    monkeypatch.setattr(su, "load_finished_ohlcv", slow_read)
    with ThreadPoolExecutor(max_workers=3) as pool:
        results = list(pool.map(
            lambda ticker: ar.default_ohlcv_fetcher(ticker, RUN_DAY, now=PRE_MARKET),
            ("MU", "AMD", "NVDA"),
        ))
    assert results == [(114.0, 1.0)] * 3 and peak[0] == 1
