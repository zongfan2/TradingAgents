# Spec: Ticker Brief — Collector

**Builder**: Claude Code · **Status**: Open · Contracts:
[ticker-brief-data-contract.md](ticker-brief-data-contract.md),
[pool-data-contract.md](pool-data-contract.md) (reader)

## Goal

For every `core` ∪ `opportunity` member of the session's pool file, run a
per-ticker deep search and write the day's ticker brief per the contract.
Pool-driven fan-out: membership in the pool file IS the collection schedule —
a ticker dropped from the pool is simply not collected next slot; no schedule
state is created or deleted anywhere.

## Requirements

- **R1 — Input**: `--session cn|us` (+ optional `--date`, `--tickers` subset
  for manual runs). Reads the pool per the pool contract's reading rule
  (newest ≤ date, staleness warning, `pool_max_staleness_days` cap with
  core-yaml fallback); exits distinctly only when even the fallback yields no
  tickers.
- **R2 — Render**: `prompts/ticker_deep_search.md` with `{{DATE}}`,
  `{{TICKER}}`, `{{SESSION}}`, `{{GENERATOR}}` (US names: plus the
  pre-fetched news and filings block, specs/us-news-feed.md), and the pool entry's
  `catalyst_type`/`rationale` as the investigation seed. The prompt instructs
  the model to score `catalyst_score` per the contract's scale and to prefer
  primary sources / major wires, mirroring the macro prompt's rules —
  its source-conflict rule included (specs/macro-brief-collector.md R1,
  2026-11-28: NVDA's brief failed eval 11-24..11-27 on the superseded
  "will not reinstate Huang" statement, AMD's and INTC's once each, and
  briefs cited months-old articles as current).
- **R3 — Generate**: subscription CLI backend, selectable like the macro
  collector. **Concurrency-capped fan-out** (config
  `ticker_collect_concurrency`, default 3) — subscription rate limits are the
  shared budget; a failed ticker never aborts the others.
- **R4 — Validate before write**: the ticker contract's hard requirements
  (5 sections + Impact line, ≥ 5 body-counted citations, frontmatter/filename
  agreement, word bounds 250–2000) with the standard retry-once-then-fail.
  Before validating each attempt the collector overwrites a single
  top-level frontmatter `sources_count:` line with the body-counted citation
  total (same rule as macro collector R3), so a model miscount never
  discards a brief; the ≥ 5 floor still applies to the body count.
  Once an attempt passes, `generated_at` is stamped from the collector's own
  UTC clock and the stamped text is validated again (contract "Timestamp
  provenance"; a stamp failure is a validation failure of that attempt).
  Under `TRADINGAGENTS_LLM_ROUTING=subscription-exit` only, each attempt is
  also checked against the writer's verified tape (specs/price-tape.md P4).
  - **Final Impact line (2026-12-18)**: AMD's 2026-12-17 brief was rejected
    twice for a missing or malformed final line (the raw output was not
    kept). The prompt no longer shows a `<a|b|c>` choice to copy: it lists the
    four exact openings (`**Impact**: bullish —` …) and asks for one of them,
    one real reason on the same line and nothing after it. The retry prompt
    ends with the same instruction, after the error list.
  - Before validating each attempt (first and retry) the collector also
    rewrites the brief's **last non-blank line** to the contract's form,
    `**Impact**: <direction> — <rationale>`, when that line is an explicit
    Impact differing only in: the label's bold (`**Impact:**`, `Impact:`), a
    full-width colon (`：`), a bold or capitalized direction, or the dash
    (`—`, `–`, or a hyphen with spaces around it). The rationale's characters
    and every other line are kept; a line the validator already accepts is
    never touched.
  - Any other variant goes to the validator as written, which rejects it as
    before: no direction or more than one, a qualified one
    (`Impact: bullish-leaning`), no rationale or a placeholder, another line
    with an Impact label in the brief, or text after the line. The collector
    never infers or defaults a direction, never moves a line, and makes no
    extra backend call. The shared validator and the macro collector are
    unchanged.
  - The collector's own validation, on each attempt, also rejects four
    briefs the shared validator accepts. Three have a final line in the
    contract's form:
    - its reason is only a placeholder (`**Impact**: bullish — <one-line
      rationale>`, `TBD`, `...`);
    - its direction is followed by a single ASCII hyphen without whitespace
      on both sides (`**Impact**: bullish-mixed — …`, `bullish-leaning …`).
      Such a hyphen makes a compound word, for this label as for the variants
      above; `—`, `–` and `--` separate with or without spaces
      (`**Impact**:bullish—tight` is valid);
    - its reason gives a second verdict: another Impact label followed by a
      contract direction (`good. Impact: mixed — …`), or a contract direction
      that opens the reason or a clause (after `.` `;` `!` `?` `|` or a dash)
      and is the whole clause or is followed by a dash, a colon or `|`
      (`bullish — mixed — …`, `guide; bearish — …`).

    The fourth has Impact-label lines that differ from each other, wherever
    they stand (`**Impact**: mixed — …` above a final `**Impact**: bullish —
    …`). Exact repeats of one line carry one read and stay valid (MU's
    2026-11-30 brief). The reason's prose is not judged beyond these forms:
    "the read is mixed: …" inside a real reason is valid. The errors name the
    problem and never quote the brief. Only new collections are checked;
    existing files are neither re-validated nor changed.
  - **Impact-label line**, for the rewrite and the collector's validation
    alike: a physical line where only whitespace, decimal digits, punctuation
    or symbols (underscore included) stand before the word `impact` in any
    case, followed by optional `*`/`_`, optional spaces or tabs, and `:` or
    `：`. List markers, quotes, indentation and emphasis therefore count in any
    combination (`1. **Impact**:`, `2) Impact:`, `+ Impact:`, `• Impact:`,
    `> - __Impact__:`). A letter before the word makes the line prose
    (`The impact: …`, `Net impact: …`). The rule reads form, not meaning:
    `2027 impact: …` opening a line counts too. It does not widen which final
    lines are accepted or rewritten.
- **R5 — Atomic + idempotent**: per-ticker temp+rename; existing same-day
  brief ⇒ skip unless `--force`.
- **R6 — Partial success is success**: exit 0 when ≥ 1 requested brief was
  written; report per-ticker outcomes on stdout as one JSON summary line
  (consumed by the orchestrator for status/notifications); non-zero only when
  every ticker failed or the pool file was unreadable.
- **R7 — Log**: one line per ticker (date, session, ticker, sources_count,
  catalyst_score, outcome) to `ticker_briefs/collector.log`.

### Runtime deadline policy (P0)

The fan-out aggregate deadline reserves 120 seconds of headroom. For `jobs`
tickers and concurrency `concurrency`, each job window is
`(component_budget - headroom) / ceil(jobs / concurrency)`; the calculation
does not divide by a hypothetical retry. Each job's retry consumes only that
job window's remainder, capped by the aggregate deadline.

## Non-goals

- No pool mutation (the builder owns the pool; the collector only reads it).
- No analysis triggering (the runner reads `catalyst_score` itself).
- No cross-ticker synthesis (portfolio-level context is the macro brief's job).

## Acceptance criteria

1. Fan-out over a fixture pool writes contract-valid briefs for all members,
   respects the concurrency cap (observable via an injected fake backend), and
   isolates a failing ticker (others still written, summary marks the failure).
2. Killing the process mid-run leaves no partial brief files.
3. Validation rejects a brief whose frontmatter ticker mismatches its
   directory, with retry firing exactly once.
4. `--tickers NVDA` collects only that subset; `--force` overwrites.
5. A final Impact line in one of R4's listed variants is written in the
   contract's form without a retry, on either attempt, and a `mixed` one still
   blocks the BUY downstream (execution-adapter S8c); an ambiguous, incomplete
   or missing one — a placeholder reason, a compound direction, a second
   verdict or differing Impact lines included — gets the single retry, then
   fails visibly with nothing written; a valid brief already in the
   contract's form is written byte for byte.
