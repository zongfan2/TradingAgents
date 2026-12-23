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
dates (≤ 7 days) while they have no final read. A read is **final** only when
made after the filing date ended in New York; today's is *provisional*
(`coverage.sec.provisional_date`), is owed again, and is not itself a hole. A
failed read, today's included, is listed in `incomplete_dates`. A date that
leaves the 7 days without a final read is a gap, listed in `gap_dates` on every
run while its filings would still be listed (16 days). A disclosure is *not*
claimed to be a final result or a beat.

A complete (`ok`) calendar read, with the ticker map available, removes every
future lead date it no longer lists: moved inside the window, beyond it, or
withdrawn. A partial, empty or failed read removes none.

## Symbol mapping

Every candidate must map through SEC `company_tickers.json` (cached 7 days).
Rejected and counted: more than one issuer symbol on a filing, no ticker, a
ticker that disagrees with the filing's display name, and non-US shapes (OTC
five-letter `…F`/`…Y`, warrants/rights/units, preferreds). One issuer with
several listings uses the first plain one in SEC's order.

Brief mentions match only: `$TICK`, `(NASDAQ: TICK)`/`(NYSE: TICK)`, a unique
company name of two or more words with at least one non-generic word, a single
internally capitalised word (`AppLovin`), or a short alias list (Nvidia,
Micron, …). Bare upper-case words never match. URLs are ignored. `S&P Global`
is not matched by name: in a brief it is the publisher of a PMI or a rating;
`$SPGI` and `(NYSE: SPGI)` still match.

## Prices and follow-up

Daily SIP split-only bars through the Alpaca adapter (100 symbols per request,
bounded requests and time), fresh disclosures first. Only finished sessions (a
session finishes at 16:30 New York). The session calendar is every date any
fetched series has a bar, so a day SPY alone lacks is `missing`, not a holiday.
The read starts 45 days before the oldest filing still being followed (or before
the slot date), so a settled record, which keeps its values, never widens it.

- Liquidity: mean close × volume of the 20 sessions before, ≥ $20 M.
- Reaction day (D1) comes from release-time evidence only; price and volume
  never choose it. A missing bar on that day is `no-data`, never a later day.
  1. `calendar-bmo` / `calendar-amc`: a lead's timing on the filing date or the
     day before (BMO ⇒ that session, AMC ⇒ the next).
  2. `acceptance`: the first session whose 09:30 New York open is after EDGAR
     accepted the 8-K. It also overrules a calendar timing that would put D1
     later (a filing cannot precede its own release becoming public).
  3. `file-date-fallback`: the first session strictly after `file_date`.
     Labelled in the record (`basis`), the digest (`†` and a count) and
     `coverage.timing`.
- D1 moves only on better evidence: a fallback record is recomputed when a
  calendar or acceptance time is known and its bars exist; an acceptance time
  may also move a later calendar D1 earlier. The replaced D1, basis and
  checkpoints stay under `revised_from`.
- Replays may pass a tz-aware acceptance time to `follow_up(accepted_at=…)`.
- Breakout (a review mark, never an order or a filter): liquid, D1 volume ≥ 2×
  the 20-session mean, and D1 return − SPY's ≥ 5 points.
- Follow-up D1, D3, D5, D10: return from the close before D1 to the Dn close,
  less SPY's. A missing bar is `missing`, never a neighbouring one; a computed
  value is kept through later outages. A sign change against D1 marks
  `reversal`. Non-breakouts are followed the same way.

## Acceptance lookup

For disclosures filed in the last 16 days with no calendar timing and no stored
time: EDGAR submissions (`news_feed.SUBMISSIONS_URL`, the same paced GET), one
request per issuer. Taken only when the response's CIK and the accession match
exactly, the form is `8-K`, and `acceptanceDateTime` carries a time zone (a
literal `Z` is UTC) and is not in the future. At most 40 requests and 15 s per
run, stopping after 2 consecutive failures. Order: fewest earlier misses, filed
within 4 days, liquid, named in a brief, larger dollar volume. A miss is a
failed request or a response without the accession, so an issuer that always
fails rotates behind those not yet tried. Stored on the
disclosure as `accepted_at` with `accepted_basis: edgar-submissions`; a name
not reached is retried next run, on the fallback day until then.

## Price coverage

`coverage.prices` gives `requested`, `priced`, `outage` (request failed or never
made) and `unavailable` (no bars). Status: `partial` (some outage), `failed`
(nothing priced because of one, or no SPY), `unavailable` (no outage, over 10 %
without bars), else `ok`. The digest shows priced/requested whenever a name is
not priced, whatever the status (`行情 正常 52/57`).

A batch request is split only when it was rejected for a symbol. A rate limit,
auth or plan refusal, or any other error ends the read; timeouts and 5xx stop it
after 2 in a row.

## Trading pool comparison

`coverage.pool` carries the compared pool's `as_of`. An earlier day's pool
(1–3 days, the pool contract's `warn`) is `stale`: logged, and the digest line
says which day it is. Older or unreadable is `failed`: no comparison.

## Digest

Lines are at most 220 characters. The follow-up line holds up to four whole
names (`等` marks omitted ones), so a percentage is never cut. The source line
lists the six most recent SEC holes and gives the total when there are more;
`coverage` keeps every date.

The us digest is built under a per-slot, non-blocking claim
(`trade_notify/research_claims/`): the slot holds it from before the retry mark,
through discovery, to the send, and the hourly watchdog skips a claimed slot.
The OS releases it if the process dies, and the retry mark then applies. cn
takes no claim. The trades lock is not held during discovery.

## Priority (deterministic)

Tier 1 disclosed with a breakout; 2 other disclosed; 3 sector peer (same SEC SIC
code as a tier-1 name, not itself disclosed, with a lead or a mention); 4 brief
mention; 5 upcoming. A name with several recent filings shows the latest that
broke out, else the latest, so tier 1 refers to the matching filing.
Within a tier: filed within 4 days first, then not in the trading pool, newer
filing, liquidity, symbol. The most recent breakout is its sector's leader.
No candidate is capped out of the pool; only the digest shortlist is short.

## State (`<state_dir>/earnings_discovery/`)

| File | Content |
|---|---|
| `pool.json` | the persistent candidate pool; leads, disclosures and mentions older than 35 days are dropped, and an emptied candidate leaves it |
| `disclosures/<accession>.<symbol>.json` | each disclosure dropped for age, written once |
| `disclosures/<accession>.<symbol>.json.republish` | an empty directory only the operator creates: allows one republication after a failed file sync |
| `disclosure_recovery/<accession>.<symbol>.<32 hex>.json` | a second copy, only where the archive file was already there when the disclosure was dropped |
| `snapshots/<date>.json` | the day's full list and coverage; a changed rerun archives the previous revision |
| `reports/<date>.json` | the digest lines (read again on a digest retry) |
| `sec_companies.json` | SEC ticker/CIK/name cache |

**History.** A snapshot lists one disclosure per issuer, filed in the last 16
days, so a D10 result (and the reversal it may set) can be computed after its
filing has left the snapshots. Every disclosure dropped for age is therefore
archived first, other filings by the same issuer included: issuer CIK and name,
accession, filing date and link, first observation, acceptance time if found,
and the follow-up as last computed. An archive file is never overwritten: it is
published by hard-linking a synced temporary file, which fails if the name is
taken. `disclosures/` and `disclosure_recovery/` are made when missing; any error
making one, except that the directory is already there, fails the attempt.
Only "no such file" on opening it counts as absent. The disclosure leaves the pool only
once the path reads back as a regular file (not a symlink) with exactly the
record's bytes, whoever wrote it, that file has been synced through the same
descriptor that read it (a restored file or another writer's may never have
been), and `disclosures/` and its parent directory have then been synced. A file
that differs or is not regular is not synced. If this run did not create the
file itself, a new *recovery copy* is needed too (below). Otherwise (it differs
or is unreadable, the write or any sync fails, or the filesystem has no hard
links) it stays in `pool.json` with a warning and is retried, without widening
the price read.

The temporary file is a second name (hard link) of the published one until it is
removed. If removing it fails, for an archive file or a recovery copy, the
attempt fails: the disclosure stays, the log names the leftover, and no published
file is removed or replaced, then or on a retry (*Leftover names* below).

*Recovery copy.* A file that was already there, or that another writer linked
first, may read back and sync from the page cache although an earlier writeback
of it failed (next paragraph), and nothing on disk need say so: the writer was
another program, or our own run died before saving `archive_unsynced`. Such a
file alone therefore never releases a disclosure. After it and both directories
have passed the checks above, the expected bytes are written from the pool again
to a new file, `disclosure_recovery/<accession>.<symbol>.<32 hex>.json`: a
synced temporary file, hard-linked under a new random name, read back as that
same regular file with exactly those bytes, synced, then `disclosure_recovery/`
and its parent synced. Only then does the disclosure leave the pool. A taken name
is a failure, and an existing recovery copy, even an equal one, is never accepted
instead. If any step fails the disclosure stays, `archive_unsynced` is not
touched (it is about the archive file), and the next run tries again with a new
file. No recovery copy is written for an archive file this run created, one that
differs, or one listed in `archive_unsynced`.

A failed attempt removes, best effort and under the writer lock, only the file it
had just linked, so most lasting faults pile no copies up. When its temporary
name could not be removed it leaves both names. No other recovery copy is ever
removed or replaced. A run that dies, or cannot save `pool.json`, after the copy
was made leaves that copy, and the next run adds another: at most one per waiting
disclosure and run.

*For operators.* The commands in this section are for GNU/Linux, in one shell,
with the filing's own values (an unexported `.env` setting must be typed in):

    ACCESSION=0001751008-26-000001
    SYMBOL=APP
    ARCHIVE="$ACCESSION.$SYMBOL.json"
    cd "${TRADINGAGENTS_STATE_DIR:-$HOME/.tradingagents}/earnings_discovery"

To find and compare the copies:

    for COPY in disclosure_recovery/"$ACCESSION.$SYMBOL".*.json; do
      cmp "disclosures/$ARCHIVE" "$COPY" && echo "same: $COPY"
    done

A file in `disclosure_recovery/` is not proof by being there: a failed or killed
attempt can leave one that was never verified. Verified copies are those a run
logged as `also kept as disclosure_recovery/...` (INFO), which it does only after
every check and sync. `cmp` reads the page cache; for what is on disk, compare
after a reboot or a remount. If files differ:

1. While the disclosure is in `pool.json`, that record is the reference.
2. Otherwise prefer a copy the log names as verified over the archive file.
3. If no log names one, or verified copies differ, none is known to be right:
   check against the filing on EDGAR and the dated snapshots.

Keep every conflicting file, unedited, where it is; nothing reads them back. Keep
recovery copies as long as the archive: one may be the only good copy.

*Leftover names.* Names starting with `.` in `disclosures/` and
`disclosure_recovery/` are temporary names a run could not remove or died before
removing. One may be another name of a published file, so writing to it, truncating
it or changing its mode changes that file too: never edit one. To see which files
share its data (use the name from the log):

    LEFTOVER="disclosures/.$ARCHIVE.abcd1234"
    find disclosures disclosure_recovery -samefile "$LEFTOVER"

If `find` prints another name as well, removing the leftover name (nothing else)
leaves the file under the other one:

    flock -n .lock rm -- "$LEFTOVER"

If it prints only the leftover, that is the last name of its data, perhaps
incomplete: keep it until the archive file or a verified recovery copy has been
checked. No run removes a leftover. A later run may release the disclosure while
one still shares data with the archive file; as that file was already there, the
release then rests on a new recovery copy, whose own temporary name was removed.

*Failed file sync.* After a failed writeback Linux filesystems may mark the
pages clean while they still hold the unwritten bytes
([Rebello et al., USENIX ATC 2020](https://www.usenix.org/conference/atc20/presentation/rebello)),
so a later read and sync of that file can succeed though the disk is wrong. When
the sync of the archive file itself fails, whoever wrote the file, its accession
is therefore added to the candidate's `archive_unsynced` list in `pool.json`
(optional; absent means none), which is saved before the run's price reads.
While it is listed nothing already at the path, or linked there first by another
writer, is accepted, and an absent file is not republished either: the fault may
have lost the name (or all of `disclosures/`), which is no sign that anyone
looked at the disk. Each run warns and keeps the disclosure until the operator
acknowledges the fault. Other failures (open, stat, read, temporary file,
directory sync) of an accession not listed are retried automatically as before.

*Acknowledgement.* An empty directory next to the archive file, named after it
plus `.republish`: `disclosures/<accession>.<symbol>.json.republish`. Only the
operator creates it, and it allows one attempt for that accession and symbol. For
a listed accession the run, under the writer lock, first removes it with `rmdir`
(which refuses a symlink, a file and a directory with content) and syncs
`disclosures/`. Only then does it try to publish a new file, with all the checks
and syncs above. If the acknowledgement is absent or invalid, or either step
fails, nothing is published. Once removed it is used up whatever follows: a
taken name, a failed write or sync, or a killed run. The disclosure leaves the
pool, and the accession the list, only when that attempt succeeds completely.

An acknowledgement must be made after the failure it answers. For an accession
that is *not* listed the run therefore first checks the name with `lstat`: if
anything is there, or the check fails with any error but "no such file", it warns
and keeps the disclosure without publishing, checking or syncing the archive
file, and leaves the name as it is. Otherwise that attempt could fail a sync and
list the accession, and the old acknowledgement would then lift the new entry.

This relies on every operator holding `.lock` while creating or removing an
acknowledgement, and on reading the entry from the saved `pool.json` under that
same lock. A log warning is not enough: the run may have died before saving the
entry. To check one filing, in the shell set up above:

    STATE='import json, sys; print("listed" if sys.argv[1] in (
      json.load(open("pool.json", encoding="utf-8"))["candidates"]
      .get(sys.argv[2], {}).get("archive_unsynced", [])) else "unlisted")'
    flock -n .lock python3 -I -c "$STATE" "$ACCESSION" "$SYMBOL"

It prints `listed` or `unlisted`; anything else means the lock is held or
`pool.json` cannot be read, so do nothing yet.

To recover a listed one, first repair the disk or filesystem and make sure it is
mounted writable; acknowledging earlier only repeats the fault. Then move
whatever is at the path into a new evidence directory and acknowledge. The entry
is checked again under the lock that covers the whole step:

    flock -n .lock sh -eu -c '
      [ "$(python3 -I -c "$4" "$2" "$3")" = listed ]
      archive="disclosures/$1"
      mkdir -p disclosures
      if [ -e "$archive" ] || [ -L "$archive" ]; then
        evidence=$(mktemp -d "$archive.suspect.XXXXXX")
        mv -nT "$archive" "$evidence/$1"
        sync "$evidence"
      fi
      sync disclosures .
      mkdir "$archive.republish"
    ' sh "$ARCHIVE" "$ACCESSION" "$SYMBOL" "$STATE"

This also covers a lost file (there is nothing to move) and a lost `disclosures/`
(it is made again; other archive files lost with it are not restored, so look for
their verified recovery copies). The evidence directory is always new, so earlier
evidence is never overwritten. A non-zero exit means a run holds the lock, the
accession is not listed or a step failed; the acknowledgement is made last, so
it was not given, unless one was already there. The next run then republishes
and logs no warning about the file. Do not copy evidence back, and do not edit `archive_unsynced`.

- *The attempt failed or was interrupted*, or `pool.json` could not be saved
  after it: the accession is still listed, the acknowledgement is gone, and a new
  file may be at the path. It is not accepted. Find the cause and run the same
  commands again; that file becomes evidence too.
- *Entries saved by earlier versions* mean the same and need an acknowledgement,
  even if the suspect file was already moved aside. A recovery copy does not lift
  them.
- *Stale acknowledgements.* One left for an accession that is not listed blocks it
  until an operator removes it. `find disclosures -name '*.republish'` shows them
  all. First find out why it is there and that no disk fault is outstanding (a
  logged sync failure whose entry was not saved is one: repair the disk first).
  Then remove it, which happens only if the accession is still unlisted and the
  name is an empty directory:

      flock -n .lock sh -eu -c '
        [ "$(python3 -I -c "$4" "$2" "$3")" = unlisted ]
        rmdir "disclosures/$1.republish"
        sync disclosures
      ' sh "$ARCHIVE" "$ACCESSION" "$SYMBOL" "$STATE"

  The next run then archives the disclosure as usual. Anything else at that name
  is not an acknowledgement: inspect it and move it elsewhere under the lock.

While it waits its record is frozen: once a filing is more than 35 days old no
follow-up is computed for it, even when its issuer is priced for another filing,
a lead or a mention, so every retry offers the bytes first published. A filing
exactly 35 days old is still followed. Not retained:
a follow-up never computed (it is archived unfinished), and leads, mentions and
liquidity beyond what a dated snapshot listed.

All writes are atomic and under a non-blocking lock. A rerun that read any of
calendar, SEC, briefs, prices or the trading pool worse than the date's recorded
snapshot keeps that snapshot and its report; `pool.json` still keeps what the
rerun did see, and the next day's run shows it. An unreadable `pool.json` stops
the run and is left as it is; only "no such file" on opening it starts an empty
pool.

A changed rerun first hard-links the day's snapshot to
`snapshots/archive/<date>.<observed_at>.json` (`.2`, `.3`, ... when another
revision has that name) and syncs `archive/` and `snapshots/`; only then does
the new snapshot atomically replace it. If any step fails (making `archive/`
included, unless it is already a directory) the run stops with the
earlier snapshot and report in place, and a retry uses the same link again. Only
"no such file" on opening it counts as no snapshot: one that is unreadable or malformed stops
the run after `pool.json` is written and is left, with its report, as it is.
Only the fields needed to name and compare snapshots are checked: the file is a
JSON object; `schema` is the integer 1, the only version this writer stores;
`slot_date` is the file's date; `observed_at` is a real UTC instant written
`YYYY-MM-DDTHH:MM:SSZ`; `coverage` is an object whose `calendar`, `sec`,
`briefs`, `prices` and `pool` entries are objects with a string `status`; and
`candidates` is a list. The candidates themselves, the `status` values and the
rest of `coverage` are not validated. Likewise the "run not finished"
placeholder is written only when the day has no report, not when checking for
one fails.

The read budgets (calendar 20 s, tickers 10 s, SEC search 35 s, prices 30 s,
acceptance 15 s) sum to under the hook's 120 s.

## Preview

    python -m pipeline.earnings_discovery --state-dir /tmp/ed-preview

Real sources, isolated state (the live state dir is refused), no model, no
message. Keys and the SEC agent come from the environment or the code's
repo-root `.env` (`orchestrator._load_repo_dotenv`; a worktree has its own root).
Briefs and pool are read from the configured directories.

## Prior art (specs/README.md rule 6)

Commits are those surveyed for [us-news-feed.md](us-news-feed.md); versions are
the installed releases. No code is copied.

- **ranaroussi/yfinance** 1.5.2 (Apache-2.0), `calendars.py`: used as a
  dependency. Known issues avoided: a page is capped at 100 (paged by offset);
  the default most-active filter narrows the list and does not work with an
  offset (`filter_most_active=False`); a cached response (`force=True`).
- **alpacahq/alpaca-py** @ `bcb514051ed5` (Apache-2.0; installed 0.43.5): the
  official SDK for daily bars.
- **dgunning/edgartools** @ `f828aafe988d` (MIT): the submissions endpoint with
  a 10-digit CIK and `company_tickers.json`, as `news_feed` already does.
- **jadchaar/sec-edgar-downloader** @ `185a5548e49f` (MIT): one limiter at SEC's
  10 requests a second and a declared User-Agent, reused through
  `news_feed.default_sec_get`.

None of these was checked for EDGAR's full-text search (`efts.sec.gov`); its
response shape rests on live reads, so a changed shape fails into coverage.

Source contracts, as observed on real responses (reported by the maintainer; the
tests use fixtures):

- EDGAR full-text search, 2026-10-12 to 11-20: 8997 hits, of which 3636 carried
  item `2.02` (`items` is a list of strings) and 3536 of those mapped to a
  symbol. On 11-04 APP was number 59 of the day.
- yfinance 1.5.2 earnings calendar: indexed by `Symbol`; columns include
  `Company`, `Event Start Date` (time-zone aware, UTC) and `Timing` (`BMO`,
  `AMC`, `TAS`; only the first two are used).

## Known limits

- Acceptance bounds the release from above: an 8-K filed well after the press
  release dates D1 late, and a fallback D1 can fall after the real reaction.
- Calendar timing is Yahoo's; where it exists no acceptance time is looked up,
  so a wrong timing goes unnoticed.
- `acceptanceDateTime` is read as literal UTC. `news_feed` distrusts the zone
  and keeps the later of two readings; a New York time labelled `Z` would move
  D1 one session early for filings accepted about 09:30–14:30.
- A session absent from every fetched series cannot be told from a holiday.
- Companies that announce without item 2.02, and foreign filers (6-K), are not
  seen as disclosures.
- Name matching is conservative and will miss single-word names outside the
  alias list.
- Sector peers exist only for companies whose SIC has been seen in an 8-K.
- The calendar is Yahoo's and is unverified.
- `archive_unsynced` covers only a sync error this code saw and then saved. For
  any other (reported to another process, or its `pool.json` update lost) the
  archive file may still be wrong on disk after its disclosure left the pool; the
  recovery copy is then the good one, and nothing detects or repairs the archive
  file. The price of the marker is that one failed sync, even a harmless one,
  needs an operator.
- A recovery copy guards against a failed writeback, not against losing the disk:
  it is on the same filesystem, and trusts what `fsync` of a new file and of its
  directories reports. A disk that lies about that, or an earlier failed sync of
  a directory that a later one hides, is not caught.
- Disclosures dropped before recovery copies existed have none, and none can be
  made: the pool no longer holds them.
- The archive relies on a trusted state directory and cooperative operators.
  Every program that writes there must hold `.lock`; nothing stops one that does
  not, or one that writes through a leftover name. An acknowledgement carries no
  identity: the code cannot tell who made it, when, or whether the disk was
  repaired. One made without the lock while a run is archiving may still be taken
  for an answer to a failure that came after it.
