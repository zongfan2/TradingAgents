"""specs/ohlcv-fallback.md — an incomplete Yahoo OHLCV frame and the opt-in
Alpaca daily-bar fallback.

SNDK after its 2026-11-20 8:1 split: Yahoo listed the 11-20 session with
volume and no prices, so the cleaned frame silently ended at 11-19; ten days
later every run failed as stale. All network is faked here.
"""
from __future__ import annotations

import json
from datetime import date, datetime, timezone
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
@pytest.mark.parametrize(("newest", "curr", "incomplete"), [
    ("2026-12-03", "2026-12-04", False),  # a normal pre-market run
    ("2026-12-04", "2026-12-04", False),  # after the close
    ("2026-11-25", "2026-11-27", False),  # Thanksgiving: one weekday missing
    ("2026-12-04", "2026-12-07", False),  # a weekend
    ("2026-12-02", "2026-12-07", True),   # two weekdays missing
    ("2026-11-19", "2026-11-24", True),   # SNDK 11-24: silently five days stale
])
def test_a_frame_two_or_more_weekdays_short_is_incomplete(newest, curr, incomplete):
    priced = pd.DataFrame({"Date": [pd.Timestamp(newest)], "Close": [1.0]})
    assert (su.incomplete_reason(priced, [], pd.Timestamp(curr)) is not None) is incomplete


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


def _api_error(status):
    """alpaca-py's own APIError around a requests HTTPError with ``status``."""
    import requests
    from alpaca.common.exceptions import APIError

    response = requests.Response()
    response.status_code = status
    return APIError('{"message": "x"}', requests.exceptions.HTTPError(response=response))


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


@pytest.mark.unit
@pytest.mark.parametrize(("position", "usable"), [(-1, False), (-15, False), (-16, True)])
def test_a_bar_whose_range_was_filled_is_not_used(mu, monkeypatch, position, usable):
    """A close without a high is filled from the day before by the cleaning:
    harmless outside the fifteen bars read, never inside them."""
    frame = _yahoo(_rising(DAYS))
    frame.iloc[position, frame.columns.get_loc("High")] = float("nan")
    monkeypatch.setattr(su.yf, "download", lambda *a, **k: frame.copy())
    expected = (119.0, 1.0) if usable else (None, None)
    assert ar.default_ohlcv_fetcher("MU", RUN_DAY, now=PRE_MARKET) == expected


@pytest.mark.unit
def test_one_missing_weekday_is_a_holiday_and_other_markets_close_for_weeks(mu):
    mu["yahoo"] = _rising(DAYS[:-1])
    assert ar.default_ohlcv_fetcher("MU", RUN_DAY, now=PRE_MARKET) == (118.0, 1.0)
    mu["yahoo"] = _rising(DAYS[:-4])  # four weekdays short: fine in Hong Kong, not in New York
    assert ar.default_ohlcv_fetcher("0700.HK", RUN_DAY, now=PRE_MARKET) == (115.0, 1.0)
    assert ar.default_ohlcv_fetcher("AMD", RUN_DAY, now=PRE_MARKET) == (None, None)


@pytest.mark.unit
def test_the_validators_log_line_carries_the_analysis_date(mu):
    log = mu["dir"] / "events.jsonl"
    mu["fallback"], mu["log"] = "alpaca", str(log)
    mu["yahoo"] = [*_rising(DAYS[:-1]), (DAYS[-1], None)]
    mu["alpaca"] = lambda: _yahoo(_rising(DAYS)).reset_index()
    ar.default_ohlcv_fetcher("MU", RUN_DAY, now=PRE_MARKET)
    assert [(r["date"], r["outcome"], r["through"]) for r in _events(log)] == [
        ("2026-12-16", "served", "2026-12-15")]


@pytest.mark.unit
def test_concurrent_jobs_read_prices_one_at_a_time(monkeypatch):
    """``yf.download`` shares module globals between threads."""
    import threading
    import time as _time
    from concurrent.futures import ThreadPoolExecutor

    guard, active, peak = threading.Lock(), [0], [0]

    def slow_read(symbol, requested_date, last_day, bars):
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
