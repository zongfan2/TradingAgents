# Spec: Pre-fetched news, filings and earnings date for US ticker briefs

**Builder**: Claude Code · **Status**: Implemented (2026-11-29; N6 2026-12-25), off until
`TRADINGAGENTS_US_NEWS_FEED=on` · Contracts: none changed (prompt input
only; the brief contract, its validation and the evaluator are untouched).

## Why

The ticker collector spends most of its web searches finding what happened to
the name in the last 48 hours. In November that was 445 briefs at a median of
10 searches, capped at 10 by llm-cost R10, for $61 of the CLI's spend. Two
sources already return that list in one request each:

- Alpaca's news API, using the paper-trading keys `.env` already holds;
- SEC EDGAR, which is official and free.

Injecting them as leads lets the brief keep its coverage on fewer searches,
like the price tape did for closes (specs/price-tape.md).

## Design

### N1 — Scope and switch

- `TRADINGAGENTS_US_NEWS_FEED` turns the feature on. `on`, `1`, `true` or
  `yes`, case-insensitive, enable it. Unset or anything else leaves it off.
- When off, for a non-`us` session (cn and HK names never get a feed), or
  when every part comes back empty, the rendered ticker prompt is byte for
  byte the prompt without this feature.
- The feed is a collector input only. The evaluator prompt is unchanged: it
  checks the brief's claims independently, as before.

### N2 — Window (no look-ahead)

- `cutoff` is the earlier of the collection instant and `as_of`'s 09:30
  America/New_York, the open the pre-market brief is written for.
  - A live 05:30 ET run uses its own clock.
  - A backfill of a past `as_of` sees nothing published after that day's
    open.
- **News:** items with `created_at` in `[cutoff − 72 h, cutoff)`, newest
  first, at most 12. 72 h covers a Monday brief's weekend; when a NYSE
  holiday, which has no slot, lengthens it, the window reaches back to the
  slot before (96 h: from Thursday 12-24 to Monday 12-28). An item whose
  `updated_at` is at or after the cutoff is left out: Alpaca returns the
  current wording, which a backfill must not see.
- **Filings:** forms `8-K`, `10-Q`, `10-K` and their `/A` amendments, with
  `acceptanceDateTime < cutoff` (read under both UTC and New York time, the
  later instant kept, so no look-ahead whichever zone EDGAR means) and
  `filingDate` at most 14 days before
  `cutoff`'s date. Newest first, at most 8.

### N3 — Sources

- **Alpaca News:** `alpaca.data.historical.news.NewsClient`, the official
  SDK and already a dependency, imported lazily.
  - The keys are resolved like the execution adapter's S7:
    `ALPACA_API_KEY` / `ALPACA_SECRET_KEY`, with the alternates
    `ALPACA_API_KEY_ID` / `ALPACA_API_SECRET_KEY`. Without keys there is no
    news part.
  - One `NewsRequest(symbols="<ticker>", start, end, limit=50,
    sort="desc")` per brief, with `include_content` off. The SDK takes a
    comma-separated string.
  - The keys reach the collector through the orchestrator's `.env` load,
    which every component inherits.
  - Kept per item: headline, `created_at`, source and URL.
- **SEC EDGAR:** HTTPS GETs with a declared User-Agent, as SEC's
  fair-access policy requires.
  - The User-Agent comes from `TRADINGAGENTS_SEC_USER_AGENT`, a name plus a
    contact email. Unset means no filings part, and nothing is ever sent
    without a declared agent.
  - Ticker → CIK comes from `https://www.sec.gov/files/company_tickers.json`.
    It is cached at `<state_dir>/cache/sec_company_tickers.json` and
    refreshed after 7 days. A failed refresh keeps the stale cache.
  - A symbol with `.` is looked up with `-` (BRK.B → BRK-B, SEC's form).
  - Filings come from
    `https://data.sec.gov/submissions/CIK<cik, 10 digits>.json`
    (`filings.recent`).
  - Document URL:
    `https://www.sec.gov/Archives/edgar/data/<cik>/<accession, no dashes>/<primaryDocument>`.
    8-K items (`items`, e.g. `2.02,9.01`) are shown.
  - Requests are spaced at least 0.11 s apart process-wide (≤ 10 per second,
    SEC's limit; the collector runs tickers in parallel). Timeout is 10 s.

### N4 — Fail-open, silent

- Every fetch, parse or cache failure drops only that part. It is logged as
  one warning, by exception type only, and never raises out of the feed.
- Each part runs with a deadline: 15 s for news, 25 s for filings, 8 s for
  the earnings date. The SDK
  sets no request timeout and retries on its own, so a hung part is
  abandoned in its daemon thread.
- An outage skips that part for 10 minutes in the process, with one
  warning, so it costs one wait rather than one per ticker.
  - An outage is a timeout, a 429, a 5xx or an unreachable host.
  - Tickers already waiting in parallel see the pause and stop silently:
    their waits overlap, so they share it.
  - Any other 4xx, or a data error, drops only that ticker's part.
- A failed CIK refresh is not retried for 10 minutes either.
- The collector never fails, waits, retries or changes its exit code because
  of the feed.
- Nothing is persisted except the CIK cache.
- Tests are offline: an autouse fixture makes both fetches fail.

### N5 — The block

Under the price tape, `# Pre-fetched news, filings and earnings date (leads,
not verified)` introduces one fixed instruction line:

- these are leads, not verified facts;
- open a link (WebFetch) or search before stating anything from it;
- cite the article or filing URL itself;
- do not spend searches re-finding what is listed.

Then come the lists:

- `- <YYYY-MM-DD HH:MM>Z — <headline> — <source> — <url>`
- `- <filingDate> — <form>[ (items …)] — <url>`

Headlines are external text placed inside the prompt:

- newlines and control characters are collapsed;
- a headline is truncated to 200 characters;
- only `http(s)` URLs are kept;
- an item without one is dropped.

The instruction line labels the lists as data, never instructions.

### N6 — The next earnings date (2026-12-25)

Briefs took the date from whichever calendar a search returned: on 12-25 INTC's
`catalyst_window` was 01-21 (Yahoo: 01-28), SNDK's moved from 01-28..02-04 to
none, and SPCX's and SNDK's searches found no date at all. A third part gives
the one Yahoo lists, from the quote facts yfinance reads (`info`):

- `earningsTimestampStart`/`End` as New York dates. They are instants;
  yfinance's own `calendar` gives a date of the host's zone, one day late on a
  Shanghai clock.
- `isEarningsDateEstimate`: unless it is false the line says `Yahoo's estimate,
  not announced by the company`. The line carries Yahoo's quote page as its URL,
  which shows the same date and `(est.)`, so the brief can cite it.
- A fixed rule follows: the company's own announcement overrules the date;
  without one the date is expected, never confirmed; it is the
  `catalyst_window` when that report is the primary catalyst; the type
  `earnings` is the report itself, not delivery or sales figures.
- Only for a brief dated today in New York: Yahoo tells what it lists now, which
  a backfill must not see. A date already past is left out; a range that began
  before today is given from today on.
- A timeout, a connection error or a rate limit is an outage (N4). An HTTP error
  is not: yfinance (1.5.2) logs it and returns no facts, so the name has no date.
- The research digest reads it too (research-digest.md), whether or not the
  feed is on.

## Prior art (specs/README.md rule 6)

- **alpacahq/alpaca-py** @ `bcb514051ed5` (Apache-2.0): the official SDK.
  Its `NewsClient` / `NewsRequest` are used as a dependency and not
  reimplemented.
- **dgunning/edgartools** @ `f828aafe988d` (MIT).
  - Design taken: the submissions endpoint with a 10-digit zero-padded CIK
    (`edgar/urls.py` `build_submissions_url`), and ticker → CIK through
    `company_tickers.json`.
  - Known issue avoided: a dotted share class missing from the map.
- **jadchaar/sec-edgar-downloader** @ `185a5548e49f` (MIT).
  - Design taken: one process-wide limiter at SEC's 10 requests per second,
    and a User-Agent built from a user-supplied name and email
    (`_sec_gateway.py`).
  - Known issue avoided: SEC answers an undeclared agent with 403.
- No code is copied; the two EDGAR calls are about 40 lines on `requests`.

## Acceptance criteria

1. Off, a cn session, or every part empty: the rendered ticker prompt equals
   the prompt without this feature.
2. The window holds no item at or after `cutoff`, for both a live clock and a
   past `as_of`. News is limited to 72 h (96 h after a holiday weekend) and
   12 items; filings to 14 days,
   the three forms with amendments, and 8 items.
3. A fetch error, a missing key, a missing User-Agent, a corrupt cache or an
   unknown ticker drops only that part, and the collector job still succeeds.
4. The CIK cache is refreshed after 7 days, and a stale cache is used when
   the refresh fails.
5. Headlines are single-line and at most 200 characters, only http(s) URLs
   appear, and braces in a URL are percent-encoded. No `{{` ever reaches
   the template.
6. EDGAR requests carry the configured User-Agent and are spaced ≥ 0.11 s.
7. A hung part returns within its deadline. An outage is waited for once
   (parallel tickers share the wait) and warned about once, and is retried
   after 10 minutes. A ticker's own 4xx pauses nothing.
