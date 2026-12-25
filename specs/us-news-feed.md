# Spec: Pre-fetched news, filings and earnings date for ticker briefs

**Builder**: Claude Code · **Status**: Implemented (2026-11-29; N6 2026-12-25), off until
`TRADINGAGENTS_US_NEWS_FEED=on`; mainland and Hong Kong headlines (N7,
2026-12-26), off until `TRADINGAGENTS_CN_NEWS_FEED=on` · Contracts: none changed
(prompt input only; the brief contract, its validation and the evaluator are
untouched).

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
- It covers the `us` session. Names of the `cn` session get N7's block instead,
  under a switch of its own.
- When off, or when every part comes back empty, the rendered ticker prompt is
  byte for byte the prompt without this feature.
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

### N7 — Headlines for mainland and Hong Kong names (2026-12-26)

Neither Alpaca nor EDGAR covers them, and their briefs find less: on 12-25 the
one for 0981.HK called the falls of 12-23 and 12-24 unexplained and gave Goldman's
target as August's 153. Futu's public news search had listed both answers before
it: mainland investors' net selling of about HK$1bn on 12-23, and the raise to
157 on 12-18. Web searches for the two titles found pages that say so.

- **Switch:** `TRADINGAGENTS_CN_NEWS_FEED`, read like the US one. When it is off or
  nothing is found, the prompt is unchanged, byte for byte.
- **Source:** `GET https://ai-news-search.futunn.com/news_search`, the endpoint of
  Futu's `futu-news-search` skill. It needs no key and no account. A request
  carries the stock code (five digits for Hong Kong, six for the mainland), the
  list, its order, its length and its language, nothing else.
  - Three requests per name: news, exchange notices, broker notes (`news_type` 1,
    2, 3), 50 each, newest first. One name at a time in the process and 0.5 s after
    each request, whatever came of it, since it states no limit. A slot has a few
    such names.
  - It is a search, not a complete list: on 12-26 it gave two items of the last
    72 hours for 0700.HK and none for 600519.SS.
- **Window:** only for a brief dated today in Shanghai: it lists what it has now,
  which a backfill must not see. Everything lies before the cutoff, the earlier of
  the collection instant and 09:30 Shanghai. News go back to the last session of
  the name's exchange before `as_of`, at least 72 h; notices and notes 14 days. A
  time of exactly midnight is a date without a time and counts from that day's end.
  At most 12 news, 6 notices and 6 notes; a title already listed is not repeated.
- **Titles only:** `- <YYYY-MM-DD HH:MM> — <title>`, in Shanghai time (the date alone
  where no time was given), cleaned like N5's headlines. There is no link: Futu's
  article pages answer a program with a script check instead of the article
  (WebFetch, 2026-12-26), so the writer could neither read nor cite them.
- **Instruction:** search for the two or three headlines that matter most, each by
  its own words; state and cite only what a page found says; write nothing about
  the list or a headline no page confirms.
- **Amounts in 亿 or 万 are copied as printed,** never converted: the titles and the
  pages behind them are full of them, and the writer (Haiku) takes 亿, 100
  million, for a billion. Two briefs of early November have such amounts, ten
  times too large (301308.SZ on 11-02, 688099.SS on 11-03), and so had two of the
  first six written with this block, one of them although it was told what 亿 is.
- **Failure:** one part of N4, `headlines`, with a deadline of 30 s. A request takes
  about a second, so a name takes about five, and its deadline starts when the
  names before it are done. A request the service fails (a timeout, a 429, a 5xx)
  is tried once more: one of 66 failed on 12-26, and the pause after it would have
  cost the slot's other names their headlines. When the second try fails too, the
  names still waiting ask nothing. A reply whose `code` is not 0 is a data error.
- Not for US names: Alpaca and EDGAR cover them, and there the search lists mostly
  automatic option notes.
- **Trial** (2026-12-26; 0981.HK, 688981.SS and 300750.SZ, one brief each way, on
  the subscription): the evaluator's mean score was 6.4 without the block and
  7.4 with it, higher for each of the three, with one `pass` instead of none.
  The briefs with it had Goldman's target of 12-18, the southbound selling of
  12-22 and CATL's agreement with Nio, which the others lacked. Writing the
  three took $0.31 instead of $0.29 at list prices. This was the third wording of
  the instruction; the second scored 7.0, held back by one brief's amounts ten
  times too large. Three names once each show a direction, not a size.

## Prior art (specs/README.md rule 6)

- **FutunnOpen/futu-agent-hub** @ `eec64ca7ee09` (MIT), skill `futu-news-search`
  0.0.4.
  - Design taken: the endpoint, its three lists and the order by time.
  - Known issues avoided: titles carry `<em>` marks, and an empty list comes
    without its `data` field.
  - The skill is not installed: it is a text for an interactive agent, and
    scheduled runs load no skills.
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
- No code is copied; the two EDGAR calls are about 40 lines on `requests`, the
  headline search about 30.

## Acceptance criteria

1. Off or every part empty: the rendered ticker prompt equals the prompt without
   this feature. Neither switch turns on the other session's block.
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
7. A cn block (N7) holds only titles published before the cutoff, each once,
   within the windows and limits, and no link. Another day than today in
   Shanghai asks nothing. The requests carry no more than N7 says and never
   overlap.
8. A hung part returns within its deadline. An outage is waited for once
   (parallel tickers share the wait) and warned about once, and is retried
   after 10 minutes. A ticker's own 4xx pauses nothing.
