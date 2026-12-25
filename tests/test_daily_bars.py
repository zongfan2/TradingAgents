"""The pipeline's shared daily-bar reader — specs/ohlcv-fallback.md "Pipeline
readers". Both networks are faked: Yahoo's frame (``_history``) and Alpaca's
client (``alpaca_bars._bars_client``)."""

import json
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace

import pandas as pd
import pytest

from pipeline import daily_bars as db, price_tape
from pipeline.price_tape import (
    fetch_daily_closes,  # the real one: the offline fixture patches the module's
)
from tradingagents.dataflows import alpaca_bars, market_calendar as mc

REAL_HISTORY = db._history
NOW = datetime(2026, 12, 23, 10, 31, tzinfo=timezone.utc)  # 05:31 New York: the us slot
NAN = float("nan")


def sessions(count, last=date(2026, 12, 22)):
    days = [mc.last_nyse_session(last)]
    while len(days) < count:
        days.append(mc.last_nyse_session(days[-1] - timedelta(days=1)))
    return days[::-1]


DAYS = sessions(40)


def yahoo_frame(closes, splits=()):
    """``closes``: day -> close; every other field is present."""
    rows = [{"Open": c, "High": c, "Low": c, "Close": c, "Volume": 1000.0, "Dividends": 0.0,
             "Stock Splits": dict(splits).get(day, 0.0)} for day, c in closes.items()]
    return pd.DataFrame(rows, index=pd.DatetimeIndex([str(day) for day in closes], tz="America/New_York"))


class Alpaca:
    """A client serving ``closes`` per adjustment; records its requests."""

    def __init__(self, split=None, raw=None, error=None):
        self.closes = {"split": split or {}, "raw": raw if raw is not None else split or {}}
        self.error, self.requests = error, []

    def get_stock_bars(self, request):
        self.requests.append((request.symbol_or_symbols, request.adjustment.value))
        if self.error is not None:
            raise self.error
        bars = [SimpleNamespace(timestamp=datetime(d.year, d.month, d.day, 5, tzinfo=timezone.utc),
                                open=c, high=c, low=c, close=c, volume=2000.0)
                for d, c in self.closes[request.adjustment.value].items()]
        return SimpleNamespace(data={request.symbol_or_symbols: bars})


@pytest.fixture
def sources(monkeypatch, tmp_path):
    """``sources(yahoo, alpaca)`` installs both; the fallback is on and logs to a scratch file."""
    log = tmp_path / "fallback.jsonl"
    monkeypatch.setenv(db.FALLBACK_ENV, "alpaca")
    monkeypatch.setenv(db.LOG_ENV, str(log))
    monkeypatch.setenv("ALPACA_API_KEY_ID", "k")
    monkeypatch.setenv("ALPACA_API_SECRET_KEY", "s")
    monkeypatch.setattr(alpaca_bars, "_sleep", lambda s: None)

    def install(yahoo, alpaca=None):
        def history(ticker, period):
            if isinstance(yahoo, Exception):
                raise yahoo
            return yahoo

        client = alpaca or Alpaca(error=AssertionError("Alpaca must not be asked"))
        monkeypatch.setattr(db, "_history", history)
        monkeypatch.setattr(alpaca_bars, "_bars_client", lambda key, secret: client)
        return client

    install.events = lambda: [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []
    return install


FULL = {day: 100.0 + i for i, day in enumerate(DAYS)}
SECOND = {day: c + 0.25 for day, c in FULL.items()}  # told apart by a quarter: the same scale
HOLED = {**FULL, DAYS[-1]: NAN}


def closes(bars):
    return [bar[4] for bar in bars.rows]


@pytest.mark.unit
def test_yahoo_is_read_as_the_pipeline_s_basis(monkeypatch):
    import yfinance

    asked = []

    class Ticker:
        def __init__(self, symbol):
            asked.append(symbol)

        def history(self, **kwargs):
            asked.append(kwargs)
            return yahoo_frame(FULL, splits={DAYS[3]: 8.0, DAYS[4]: 1.0, DAYS[5]: NAN})

    monkeypatch.setattr(yfinance, "Ticker", Ticker)
    monkeypatch.setattr(db, "_history", REAL_HISTORY)
    bars = db.yahoo("NVDA", "2mo")
    assert asked == ["NVDA", {"period": "2mo", "interval": "1d", "auto_adjust": False}]
    assert bars.rows[0] == (DAYS[0], 100.0, 100.0, 100.0, 100.0, 1000.0) and len(bars.rows) == 40
    assert bars.splits == (DAYS[3],)


@pytest.mark.unit
def test_complete_yahoo_bars_ask_no_second_source(sources):
    client = sources(yahoo_frame(FULL))
    bars = db.read("NVDA", "2mo", 16, now=NOW)
    assert closes(bars) == list(FULL.values()) and bars.gap is None
    assert client.requests == [] and sources.events() == []


@pytest.mark.unit
@pytest.mark.parametrize(("yahoo", "reason"), [
    (yahoo_frame(HOLED), "no prices for 2026-12-22"),
    (yahoo_frame({d: c for d, c in FULL.items() if d != DAYS[-1]}), "no row for 2026-12-22"),
    (yahoo_frame({d: c for d, c in FULL.items() if d != DAYS[-3]}), f"no row for {DAYS[-3]}"),
    (yahoo_frame({d: FULL[d] for d in DAYS[-9:]}), "only 9 of 16 sessions"),  # AAPL, 2026-12-16
    (yahoo_frame({}), "no rows"),
    (ConnectionError("down"), "ConnectionError"),
])
def test_an_incomplete_us_series_is_served_whole_from_alpaca(sources, yahoo, reason):
    client = sources(yahoo, Alpaca(SECOND))
    bars = db.read("NVDA", "2mo", 16, now=NOW)
    assert closes(bars) == list(SECOND.values()) and bars.gap is None  # never mixed with Yahoo's
    assert client.requests == [("NVDA", "split")]
    (event,) = sources.events()
    assert (event["symbol"], event["date"], event["outcome"], event["reason"], event["through"]) == (
        "NVDA", "2026-12-23", "served", reason, "2026-12-22")


@pytest.mark.unit
def test_an_unfinished_session_is_never_served(sources):
    running = datetime(2026, 12, 23, 15, 0, tzinfo=timezone.utc)  # 10:00 New York
    today = date(2026, 12, 23)
    sources(yahoo_frame({**FULL, today: 999.0}))
    assert db.read("NVDA", "2mo", 16, now=running).rows[-1][0] == DAYS[-1]
    sources(yahoo_frame({**HOLED, today: 999.0}), Alpaca({**SECOND, today: 998.0}))
    assert db.read("NVDA", "2mo", 16, now=running).rows[-1][:2] == (DAYS[-1], 139.25)
    closed = datetime(2026, 12, 23, 21, 31, tzinfo=timezone.utc)  # 16:31 New York
    sources(yahoo_frame({**FULL, today: 999.0}))
    assert db.read("NVDA", "2mo", 16, now=closed).rows[-1][0] == today


@pytest.mark.unit
def test_without_the_switch_yahoo_stands_and_says_what_it_lacks(sources, monkeypatch):
    monkeypatch.setenv(db.FALLBACK_ENV, "off")
    sources(yahoo_frame(HOLED))
    bars = db.read("NVDA", "2mo", 16, now=NOW)
    assert closes(bars)[:-1] == list(FULL.values())[:-1] and bars.gap == "no prices for 2026-12-22"
    sources(yahoo_frame({d: FULL[d] for d in DAYS[-9:]}))  # one source cannot tell a short history from a listing
    assert db.read("NVDA", "2mo", 16, now=NOW).gap is None
    sources(ConnectionError("down"))
    with pytest.raises(ConnectionError):
        db.read("NVDA", "2mo", 16, now=NOW)
    assert sources.events() == []


@pytest.mark.unit
@pytest.mark.parametrize("ticker", ["0700.HK", "600256.SS", "SHOP.TO"])
def test_other_exchanges_have_yahoo_only(sources, ticker):
    client = sources(yahoo_frame(HOLED))
    assert db.read(ticker, "2mo", 16, now=NOW).gap == "no prices for 2026-12-22"
    old = {**FULL, DAYS[2]: NAN}  # outside the last 20 rows
    sources(yahoo_frame(old))
    assert db.read(ticker, "2mo", 16, now=NOW).gap is None
    assert client.requests == [] and sources.events() == []


@pytest.mark.unit
@pytest.mark.parametrize(("ticker", "switch"), [("0700.HK", "alpaca"), ("NVDA", "off")])
def test_an_empty_history_is_a_gap_too(sources, monkeypatch, ticker, switch):
    """yfinance answers many a failed read with an empty frame."""
    monkeypatch.setenv(db.FALLBACK_ENV, switch)
    sources(yahoo_frame({}))
    assert db.read(ticker, "2y", 100, now=NOW) == db.DailyBars(gap="no rows")


@pytest.mark.unit
def test_alpaca_replaces_yahoo_only_when_it_prices_more(sources):
    older = {d: c for d, c in SECOND.items() if d < DAYS[-2]}
    sources(yahoo_frame(HOLED), Alpaca(older))
    bars = db.read("NVDA", "2mo", 16, now=NOW)
    assert closes(bars)[0] == 100.0 and sources.events()[-1]["outcome"] == "not-newer"
    assert bars.gap == "no prices for 2026-12-22"  # by neither: still the session every reader needs
    # An older session neither prices did not trade.
    sources(yahoo_frame({**FULL, DAYS[-2]: NAN}), Alpaca({d: c for d, c in SECOND.items() if d != DAYS[-2]}))
    assert db.read("AMD", "2mo", 16, now=NOW).gap is None
    # Yahoo reaches further but has a hole Alpaca could fill: said, not mixed in.
    sources(yahoo_frame({**FULL, DAYS[-4]: NAN}), Alpaca(older))
    bars = db.read("NVDA", "2mo", 16, now=NOW)
    assert closes(bars)[-1] == 139.0 and bars.gap == f"no prices for {DAYS[-4]}"


@pytest.mark.unit
@pytest.mark.parametrize("yahoo", [yahoo_frame({}), yahoo_frame({d: FULL[d] for d in DAYS[:3]})])
def test_two_series_that_end_long_ago_are_a_gap(sources, yahoo):
    """Else the gate judges the empty window as ``insufficient-bars``, a fail."""
    sources(yahoo, Alpaca({d: SECOND[d] for d in DAYS[:3]}))
    assert db.read("NVDA", "2mo", 16, now=NOW).gap == "no prices for 2026-12-22"
    assert "served" not in [e["outcome"] for e in sources.events()]


@pytest.mark.unit
def test_bars_that_still_lack_the_last_session_are_not_reported_as_filled(sources):
    sources(yahoo_frame({}), Alpaca(dict(list(FULL.items())[:-1])))
    bars = db.read("NVDA", "2mo", 16, now=NOW)
    assert len(bars.rows) == len(FULL) - 1 and bars.gap == "no prices for 2026-12-22"
    (event,) = sources.events()
    assert (event["outcome"], event["through"]) == ("failed", str(DAYS[-2]))
    assert event["detail"] == "StillIncomplete: no prices for 2026-12-22"


@pytest.mark.unit
def test_a_recent_listing_is_complete_when_both_agree(sources):
    new = dict.fromkeys(DAYS[-6:], 50.0)
    sources(yahoo_frame(new), Alpaca(new))
    bars = db.read("NEWCO", "2mo", 16, now=NOW)
    assert len(bars.rows) == 6 and bars.gap is None


@pytest.mark.unit
def test_a_failed_second_read_keeps_yahoo_with_its_gap(sources):
    client = sources(yahoo_frame(HOLED), Alpaca(error=PermissionError("403 https://data.example")))
    for ticker in ("NVDA", "AMD", "INTC"):
        assert db.read(ticker, "2mo", 16, now=NOW).gap == "no prices for 2026-12-22"
    asked = [symbol for symbol, _adj in client.requests]
    assert asked == ["NVDA", "NVDA", "AMD", "AMD"]  # each tried twice; INTC not asked after two failures in a row
    assert [(e["symbol"], e["outcome"]) for e in sources.events()] == [
        ("NVDA", "failed"), ("AMD", "failed"), ("INTC", "failed")]
    sources(ConnectionError("down"), Alpaca(SECOND))
    with pytest.raises(ConnectionError):  # still given up: Yahoo's own error, not a half answer
        db.read("MU", "2mo", 16, now=NOW)


@pytest.mark.unit
def test_slow_reads_stop_at_the_time_budget(sources, monkeypatch):
    """Every other read fails, so never two in a row."""
    clock, client = [0.0], sources(yahoo_frame(HOLED), Alpaca(SECOND))
    serve = client.get_stock_bars

    def slow(request):
        clock[0] += 42.0
        if len(client.requests) % 2:
            client.requests.append(request.symbol_or_symbols)
            raise Refused(403, "forbidden")
        return serve(request)

    client.get_stock_bars = slow
    monkeypatch.setattr(db, "_monotonic", lambda: clock[0])
    gaps = [db.read(f"US{chr(65 + i)}", "2y", 16, now=NOW).gap for i in range(6)]
    assert len(client.requests) == 3 and clock[0] == 126.0 <= db.READ_BUDGET_S + 42
    assert gaps == [None, "no prices for 2026-12-22", None] + ["no prices for 2026-12-22"] * 3
    assert sources.events()[-1]["detail"] == "RuntimeError: not asked: the time budget is spent"


class Refused(Exception):
    def __init__(self, status, text):
        super().__init__(text)
        self.status_code = status


@pytest.mark.unit
@pytest.mark.parametrize("client", [Alpaca({}), Alpaca(error=Refused(400, "invalid symbol: GONEA"))])
def test_a_symbol_without_bars_does_not_stop_the_others(sources, client):
    sources(yahoo_frame(HOLED), client)
    for ticker in ("GONEA", "GONEB", "GONEC"):
        assert db.read(ticker, "2mo", 16, now=NOW).gap == "no prices for 2026-12-22"
    sources(yahoo_frame(HOLED), Alpaca(SECOND))
    assert db.read("NVDA", "2mo", 16, now=NOW).gap is None


@pytest.mark.unit
def test_an_event_is_logged_once_and_never_fails_the_read(sources, monkeypatch, tmp_path):
    sources(yahoo_frame(HOLED), Alpaca(SECOND))
    for _ in range(2):
        db.read("NVDA", "2mo", 16, now=NOW)
    assert len(sources.events()) == 1
    monkeypatch.setenv(db.LOG_ENV, str(tmp_path))  # a directory
    assert db.read("AMD", "2mo", 16, now=NOW).gap is None


@pytest.mark.unit
def test_alpaca_s_splits_are_dated_from_its_own_prices(sources):
    """Yahoo is the broken source here: its split column is not asked."""
    ex = DAYS[-5]
    raw = {d: c * (8 if d < ex else 1) for d, c in SECOND.items()}
    client = sources(yahoo_frame(HOLED), Alpaca(SECOND, raw=raw))
    assert db.read("SNDK", "2mo", 16, now=NOW, with_splits=True).splits == (ex,)
    assert client.requests == [("SNDK", "split"), ("SNDK", "raw")]
    sources(yahoo_frame(HOLED), Alpaca(SECOND))
    assert db.read("SNDK", "2mo", 16, now=NOW, with_splits=True).splits == ()
    # Before the open of the ex-date every close is rescaled already, the newest too.
    sources(yahoo_frame(HOLED), Alpaca(SECOND, raw={d: 8 * c for d, c in SECOND.items()}))
    assert db.read("SNDK", "2mo", 16, now=NOW, with_splits=True).splits == (date(2026, 12, 23),)
    # Yahoo's own list counts too.
    sources(yahoo_frame(HOLED, splits={DAYS[-1]: 8.0}), Alpaca(SECOND))
    assert db.read("SNDK", "2mo", 16, now=NOW, with_splits=True).splits == (DAYS[-1],)


@pytest.mark.unit
@pytest.mark.parametrize("factor", [8.0, 1 / 10, 1.02])  # a split, a reverse split, a small spin-off
def test_bars_adjusted_differently_from_yahoo_s_are_not_served(sources, factor):
    """Served, the step would be a real move to the gate: HON's spin-off of
    2026-06-29 is in Yahoo's closes and not in Alpaca's."""
    def install(ex):
        return sources(yahoo_frame(HOLED), Alpaca({d: c * (factor if d < ex else 1) for d, c in FULL.items()}))

    install(DAYS[-5])
    bars = db.read("HON", "2mo", 16, now=NOW)
    assert closes(bars)[:-1] == list(FULL.values())[:-1] and bars.gap == "no prices for 2026-12-22"
    (event,) = sources.events()
    assert event["outcome"] == "failed" and event["detail"].startswith("ScaleMismatch")
    install(DAYS[-20])  # before the sessions needed
    assert db.read("GILD", "2mo", 16, now=NOW).gap is None and db._failures == 0


# ---------------------------------------------------------------------------
# The price tape on the shared reader
# ---------------------------------------------------------------------------


@pytest.fixture
def tape(monkeypatch):
    monkeypatch.setattr(db, "read", lambda *a, _read=db.read, **k: _read(*a, now=NOW, **k))
    return lambda ticker, as_of=date(2026, 12, 23): price_tape.render_tape(ticker, as_of, fetch=fetch_daily_closes)


@pytest.mark.unit
def test_the_tape_survives_a_yahoo_gap(sources, tape):
    """12 of 12 core and opportunity names had none on 2026-12-16 and 12-23."""
    sources(yahoo_frame(HOLED), Alpaca(SECOND))
    assert "| 2026-12-22 | 139.25 | +0.72% |" in tape("NVDA")
    sources(yahoo_frame(HOLED), Alpaca(error=PermissionError("403")))
    assert tape("AMD") == price_tape.UNAVAILABLE


@pytest.mark.unit
@pytest.mark.parametrize("vendor", ["yahoo", "alpaca"])
def test_a_split_hides_only_the_closes_before_it(sources, tape, vendor):
    """SNDK had no tape from its 2026-11-20 split on: any split in the two
    months read made the tape unavailable until late January."""
    def install(ex):
        if vendor == "yahoo":
            sources(yahoo_frame(FULL, splits={ex: 8.0}))
        else:
            sources(yahoo_frame(HOLED), Alpaca(FULL, raw={d: c * (8 if d < ex else 1) for d, c in FULL.items()}))

    install(DAYS[-20])  # before the ten sessions shown
    assert f"| {DAYS[-10]} | 130.00 | +0.78% |" in tape("SNDK")
    install(DAYS[-3])  # inside them: the closes before it are on no scale a source quoted
    text = tape("SNDK")
    assert f"| {DAYS[-3]} | 137.00 | — |" in text and f"| {DAYS[-2]} | 138.00 | +0.73% |" in text
    assert str(DAYS[-4]) not in text
    install(DAYS[-1])  # one session on the new scale is no tape
    assert tape("SNDK") == price_tape.UNAVAILABLE
    if vendor == "alpaca":  # Yahoo does not list a split before a session has traded on it
        install(date(2026, 12, 23))
        assert tape("SNDK") == price_tape.UNAVAILABLE
    install(DAYS[-20])  # a backfill from before the split
    assert tape("SNDK", as_of=DAYS[-21]) == price_tape.UNAVAILABLE


@pytest.mark.unit
def test_a_step_older_than_yahoo_s_short_history_goes_unseen(sources):
    """An accepted limit (the spec's "One scale"): refusing every series that
    cannot be compared to its start would end the fallback when it is needed."""
    alpaca = {d: c * (1.2 if d < DAYS[-12] else 1) for d, c in FULL.items()}
    sources(yahoo_frame({d: FULL[d] for d in DAYS[-9:]}), Alpaca(alpaca))
    bars = db.read("HON", "2mo", 16, now=NOW)
    assert closes(bars) == list(alpaca.values()) and bars.gap is None


@pytest.mark.unit
def test_a_split_only_alpaca_knows_cuts_yahoo_s_unadjusted_closes_too(sources, tape):
    """Yahoo's short history is neither adjusted for the split nor lists it:
    its -87 % would be the tape's "authoritative" move of the ex-date."""
    ex = DAYS[-3]
    raw = {d: c * (8 if d < ex else 1) for d, c in FULL.items()}
    sources(yahoo_frame({d: raw[d] for d in DAYS[-12:]}), Alpaca(FULL, raw=raw))
    bars = db.read("SNDK", "2mo", 16, with_splits=True)
    assert bars.splits == (ex,) and bars.gap == "only 12 of 16 sessions"
    text = tape("SNDK")
    assert f"| {ex} | 137.00 | — |" in text and str(DAYS[-4]) not in text


@pytest.mark.unit
def test_a_hold_from_before_a_split_does_not_vouch_after_it(sources, monkeypatch):
    from pipeline import analysis_runner as ar

    monkeypatch.setattr(db, "read", lambda *a, _read=db.read, **k: _read(*a, now=NOW, **k))
    monkeypatch.setattr(price_tape, "fetch_daily_closes", fetch_daily_closes)
    sources(yahoo_frame(FULL, splits={DAYS[-5]: 8.0}))
    assert ar.price_move_since("SNDK", DAYS[-5], date(2026, 12, 23)) is None  # its price levels are the old ones
    largest, _total = ar.price_move_since("SNDK", DAYS[-3], date(2026, 12, 23))
    assert largest == pytest.approx(0.735, abs=0.01)
