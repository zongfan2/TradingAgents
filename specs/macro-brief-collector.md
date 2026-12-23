# Spec: Macro Brief — Collector

**Builder**: Codex · **Status**: Open ·
Contract: [macro-brief-data-contract.md](macro-brief-data-contract.md) (v2)

## Goal

A scheduled job that runs a deep web search for global macro conditions and
writes one session-scoped brief per invocation (`cn` pre-Asia-open, `us`
pre-US-open). Runs on the user's machine using subscription-backed CLIs
(`claude -p` with WebSearch, and/or `codex exec`) — no per-search API billing.
Invoked by the [orchestrator](orchestrator.md); also runnable standalone.

## Bootstrap (works today, manual)

```bash
DATE=$(date +%F); mkdir -p ~/.tradingagents/macro_briefs && \
sed "s/{{DATE}}/$DATE/g; s/{{SESSION}}/us/g; s/{{GENERATOR}}/claude-deep-search/g" \
  prompts/macro_deep_search.md | \
claude -p --allowedTools "WebSearch,WebFetch" > ~/.tradingagents/macro_briefs/$DATE.us.md
```

The robust version below replaces this one-liner.

## Requirements

- **R1 — Render**: substitute in `prompts/macro_deep_search.md`:
  `{{DATE}}` = the as-of date in the session's local calendar (default: today;
  `--date` override for catch-up) — always the same date used for the filename
  and frontmatter; `{{SESSION}}` = `cn` | `us` (required `--session` flag);
  `{{GENERATOR}}` = the invoked backend's identity (`claude-deep-search` for
  `--backend claude`, `codex-deep-search` or the model id for `--backend codex`).
  The prompt template gains a session block: the `cn` render emphasizes the
  Asia session setup (overnight US close, Asia calendars); the `us` render
  recaps the Asia session and US pre-market data (releases land 08:30 ET).
  The block names the session's **configured** slot time (shared config
  `sessions.<session>.slot_time`, env `TRADINGAGENTS_SLOT_TIME_<SESSION>`,
  default 08:30), never a hard-coded 08:30; the US releases' 08:30 ET is a
  separate calendar fact — a us slot at or before it lists them as scheduled,
  a later slot may report a figure only from a dated source published after
  the release (2026-12-23; the schedule itself is unchanged).
  Coverage rules (2026-11-06, after the 11-05 review: Qualcomm's guide after
  the 11-04 close went unmentioned before a −5.5% Nasdaq day, the midterm
  result was read only as relief, and all six Impact lines were `mixed`):
  Growth & Earnings always covers results and guidance released after the
  previous close and before the open by mega-caps and sector bellwethers
  (semiconductors / AI infrastructure first), naming each report found with
  its date, the guidance versus consensus and the move it caused — or the
  names searched when none was found; Geopolitics states an election or
  policy outcome's second-order sector effects; the Watchlist adds the
  session's latest tape — `us`: US index futures and the largest pre-market
  movers; `cn`: the last US session's close and after-hours movers and the
  Asian index futures — with reasons, or says it was not found. (A
  "dominant direction instead of `mixed`" rule was tried and dropped: on a
  re-collection of 11-05 it turned four sections `bullish` on a −4.4% day —
  a forced call is worse than honest uncertainty; an all-`mixed` brief with
  no reason given is a `minor` coverage flag for the evaluator,
  specs/macro-brief-evaluator.md.)
  Source-conflict rule (2026-11-28, after the us briefs of 11-25 and 11-27
  failed eval for holding NVIDIA's board's ~11-17 "no plans to reinstate
  Huang" against its confirmed 11-23 reinstatement and the +31 % day, and
  11-27's dated a September Dell article as a 11-24 report): when sources
  disagree the latest dated primary source wins; a past event dated to a
  day needs a source published on or after it, and older context keeps its
  own date; a statement a later event reversed is reported as superseded,
  with both dates, never used to dismiss the later event; before calling a
  market-moving report unreliable the writer checks the issuer's own
  newsroom or filings and the price move. The ticker prompt carries the
  same rule (specs/ticker-brief-collector.md R2).
  Verification rule (2026-12-22, after the 2026-12-18 evaluation: four
  `major` flags, among them a Dow/Nasdaq miscitation, and coverage 3.5 —
  the evaluator fetches cited pages and flags `major` a URL that does not
  contain its claim): before citing a figure the writer confirms the page
  states that number for that same index or instrument and session date
  (opening it when the search result does not show that); writes the
  instrument's exact name, its session date and whether it is a close, an
  intraday or a futures / pre-market level; never lets one source stand
  for several indexes it does not quote; ends research with a sweep for
  what moved the session's markets in the trailing 48 hours and works in
  what it missed; states only what its citation supports — a cause needs a
  source that gives it, interpretation stays in the Impact lines, anything
  unconfirmed is `unverified` or left out. Sections, citations, Impact
  lines and the search budget are unchanged.
- **R2 — Generate**: invoke the deep-search backend. The primary backend is
  selectable via config `collect_backend` (env `TRADINGAGENTS_COLLECT_BACKEND`),
  default `claude` per D20 — a hermetic web-only `claude -p` (`--safe-mode`,
  `--tools WebSearch,WebFetch`, `--strict-mcp-config`, `--permission-mode
  dontAsk`, `--no-session-persistence`) pinned to config
  `claude_collect_model` / `claude_collect_effort` (default
  `claude-sonnet-5-5` / `medium`) with `--output-format json`: the brief is
  the envelope's `result`, an unusable envelope is a backend failure, and the
  envelope's usage is appended to `claude_usage.jsonl` (best-effort; a failed
  call that still printed an envelope is logged as `outcome: error`). The
  stamped generator id stays the CLI-level `claude-deep-search` per R1. The
  other backend is `codex exec` with web search enabled
  (`--skip-git-repo-check`: components inherit an arbitrary cwd); it
  deliberately passes no `--model` and rides the codex CLI's user-configured
  default model, stamping `codex-deep-search`. An explicit
  `--backend claude|codex` overrides the config default per invocation so
  collector quality itself can be compared later.
- **R3 — Validate before write** (all checks are hard failures unless marked
  warn): frontmatter parses and fields present; `as_of_date` and `session`
  match the filename; `generator` matches the invoked backend; all 7 sections
  present in order; ≥ 8 distinct citation URLs **counted from the body** (and
  frontmatter `sources_count` equals that body count — never trust the
  self-reported number: before validating each attempt the collector
  overwrites a single top-level `sources_count:` line with the body count,
  so a model miscount never discards a brief; the floor still applies to the
  body count); `**Impact**:` lines present in sections 1–6; word
  count within 500–2500 (hard bounds; additionally warn when outside the
  800–1500 target). On validation failure: retry once with the validator's
  error list appended to the prompt; then fail. Once an attempt passes, the
  collector stamps `generated_at` from its own UTC clock and validates the
  stamped text again (contract "Timestamp provenance"); a stamp failure
  (ambiguous or malformed key) is a validation failure of that attempt.
- **R4 — Atomic write**: temp file + rename into
  `$TRADINGAGENTS_MACRO_BRIEF_DIR` (default `~/.tradingagents/macro_briefs/`).
- **R5 — Idempotent**: if this session's brief exists for the date, skip
  (exit 0) unless `--force`.
- **R6 — Loud failure**: non-zero exit + one-line reason on stderr; never write
  a partial/invalid brief. The orchestrator turns non-zero exits into status
  entries and notifications — the collector itself does not notify.
- **R7 — Optional S3 sync**: when `MACRO_BRIEF_S3_URI` is set, copy the brief
  (and later its eval json) after write; local remains the source of truth.
- **R8 — Log**: append one line per run (date, session, backend,
  sources_count, outcome) to `macro_briefs/collector.log`.
- **R9 — Scheduling**: the collector owns no schedule. The orchestrator invokes
  it once per session slot (see [orchestrator.md](orchestrator.md)); `--date`
  backfill remains available for catch-up.

### Runtime deadline policy (P0)

The first attempt receives the component budget minus headroom (the current
headroom is 120 seconds). Retry does not receive a speculative half-budget:
it may consume only the remaining time before the same absolute component
deadline. A retry that has no positive remainder fails immediately.

## Non-goals

- No reading of TradingAgents state, results, pools, or presets.
- No trading signals or recommendations inside the brief — information only.
- Evaluation is the evaluator's job (separate spec); the collector's validation
  is structural only.

## Acceptance criteria

1. Fresh machine + logged-in `claude` CLI (the D20 default backend; a logged-in
   `codex` CLI for `--backend codex`) → one command per session produces a
   contract-valid `YYYY-MM-DD.<session>.md`; a second run for the same session
   and day exits 0 without rewriting.
2. Killing the process mid-run leaves no partial file.
3. Structural validation rejects a brief missing a section, the `session`
   field, or citations, with a clear error; the retry path fires exactly once.
4. `--date 2026-07-25 --session us` back-fills `2026-07-25.us.md` as a
   best-effort reconstruction as of that date (the prompt's
   published-after-`{{DATE}}` cutoff applies). `generated_at` (the collector's
   clock at acceptance) being later than `as_of_date` is the backfill marker.
5. The `cn` and `us` renders of the same date produce prompts that differ in
   the session block (covered by a unit test on the renderer); a configured
   slot time other than 08:30 appears in the block.
6. A brief whose model-written `generated_at` is in the future is published
   with the collector clock's instant instead (unit tests with a fixed clock,
   duplicated/quoted/indented/missing keys, retry, and archive naming).
