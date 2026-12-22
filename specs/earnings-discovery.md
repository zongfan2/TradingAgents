# US earnings discovery (research only)

Builder: Claude Code. Status: implemented, awaiting independent review.

## Why

The US pool is nominated by one model call. On 2026-11-04 APP reported after the
close and the 11/05 CN macro brief named it, but the US pool never nominated it;
37 of 40 strong earnings names were missed. This adds a second, deterministic
candidate pool that costs no model call and no prompt token.

## Boundaries

- E1 Research only: no order, no change to the trading pool, entry, evaluation,
  ledger or schedule. Nothing in the trading path reads this pool.
- E2 No model call, no new API key, no new message. The only output outside its
  own directory is a few lines appended to the existing US research digest,
  after the summary model's input is formed.
- E3 Runs only on the scheduled US morning slot (`orchestrator slot`, not
  `run`/`execute`), when `TRADINGAGENTS_SEC_USER_AGENT` is set and
  `TRADINGAGENTS_US_EARNINGS_DISCOVERY` is not `off`/`0`/`false`/`no`.
- E4 It runs after the slot lock is released and the slot is recorded finished,
  before the digest, on a daemon thread joined for at most 120 s. Any failure
  is logged and changes no slot outcome. The digest's retry mark is written
  before it starts.
- E5 Observation only: the slot date must be today in New York. There is no
  historical backfill: `file_date` is not a release time, and every record keeps
  the instant it was first observed.

## Sources

| Source | What it gives | Status values |
|---|---|---|
| yfinance `Calendars.get_earnings_calendar` (`filter_most_active=False`, 100 per page, ≤ 20 pages), slot date + 7 days | leads only: symbol, date, timing. No actuals are read | ok / partial (page failed, cap or time) / empty / failed |
| SEC EDGAR full-text search (`forms=8-K`, one filing date per query, 100 per page) | confirmed disclosures: form exactly `8-K` with item exactly `2.02`, accession, filing link, SIC | ok / partial (dates listed) / failed |
| Macro briefs `<date>.{cn,us}.md`, slot date and 3 days before | company mentions, with brief name and sha256 (never brief text) | ok / empty / failed |

SEC requests go through `news_feed.default_sec_get` (declared User-Agent,
process-wide pacing). Weekdays in the last 4 days are queried every run; older
dates (≤ 7 days) only while not yet read completely. A date never read
completely that leaves the window is reported as a gap. A disclosure is *not*
claimed to be a final result or a beat.

## Symbol mapping

Every candidate must map through SEC `company_tickers.json` (cached 7 days).
Rejected and counted: more than one issuer symbol on a filing, no ticker, a
ticker that disagrees with the filing's display name, and non-US shapes (OTC
five-letter `…F`/`…Y`, warrants/rights/units, preferreds). One issuer with
several listings uses the first plain one in SEC's order.

Brief mentions match only: `$TICK`, `(NASDAQ: TICK)`/`(NYSE: TICK)`, a unique
company name of two or more words with at least one non-generic word, a single
internally capitalised word (`AppLovin`), or a short alias list (Nvidia,
Micron, …). Bare upper-case words never match. URLs are ignored.

## Prices and follow-up

Daily SIP split-only bars through the Alpaca adapter (100 symbols per request,
bounded requests and time), disclosed names first. Only finished sessions (a
session finishes at 16:30 New York). SPY's bars are the session calendar.

- Liquidity: mean close × volume of the 20 sessions before, ≥ $20 M.
- Reaction day (D1): from a calendar lead's timing (BMO ⇒ that session, AMC ⇒
  the next). Unknown timing waits for both the filing date's session and the
  next, takes the first that meets the breakout rule, else the higher volume
  ratio (`volume-inferred`).
- Breakout (a review mark, never an order or a filter): liquid, D1 volume ≥ 2×
  the 20-session mean, and D1 return − SPY's ≥ 5 points.
- Follow-up D1, D3, D5, D10: return from the close before D1 to the Dn close,
  less SPY's. A missing bar is `missing`, never a neighbouring one; a computed
  value is kept through later outages. A sign change against D1 marks
  `reversal`. Non-breakouts are followed the same way.

## Priority (deterministic)

Tier 1 disclosed with a breakout; 2 other disclosed; 3 sector peer (same SEC SIC
code as a tier-1 name, not itself disclosed, with a lead or a mention); 4 brief
mention; 5 upcoming.
Within a tier: not in the trading pool first, then liquidity, then symbol.
No candidate is capped out of the pool; only the digest shortlist is short.

## State (`<state_dir>/earnings_discovery/`)

| File | Content |
|---|---|
| `pool.json` | the persistent candidate pool; candidates idle > 35 days leave it |
| `snapshots/<date>.json` | the day's full list and coverage; a changed rerun archives the previous revision |
| `reports/<date>.json` | the digest lines (read again on a digest retry) |
| `sec_companies.json` | SEC ticker/CIK/name cache |

All writes are atomic and under a non-blocking lock. A run in which neither the
calendar nor SEC answered keeps the date's existing snapshot and report. An
unreadable `pool.json` stops the run and is left as it is.

## Preview

    python -m pipeline.earnings_discovery --state-dir /tmp/ed-preview

Real sources, isolated state (the live state dir is refused), no model, no
message. Briefs and pool are read from the configured directories.

## Known limits

- EDGAR gives no release time here: inferred reaction days can be wrong, and an
  8-K filed a day or more after the release measures the wrong session.
- Companies that announce without item 2.02, and foreign filers (6-K), are not
  seen as disclosures.
- Name matching is conservative and will miss single-word names outside the
  alias list.
- Sector peers exist only for companies whose SIC has been seen in an 8-K.
- The calendar is Yahoo's and is unverified.
