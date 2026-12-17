# Spec: Brief Evaluator (macro + ticker)

**Builder**: Claude Code · **Status**: Open · Contracts:
[macro-brief-data-contract.md](macro-brief-data-contract.md) (v2),
[ticker-brief-data-contract.md](ticker-brief-data-contract.md)

## Goal

Score briefs for accuracy using a web-search-enabled CLI backend — default
**`claude -p`** (identity `claude-eval`) on pinned **Opus 5.5** per D20, with
**GPT-5.6 Terra** (via `codex exec`) selectable — writing
the eval json next to each brief per its contract. The eval serves two
purposes: (a) catch fabrication/staleness before a brief feeds trading
analysis (see gating below), (b) provide a quality weight when A/B-comparing
brief-arm vs feeds-arm runs.

## Scope

One evaluator handles both brief kinds; it detects the kind from the
frontmatter (`ticker` present ⇒ ticker brief) and applies the matching
contract's structural definition. Quota policy (enforced by the orchestrator,
not the evaluator): macro briefs are always evaluated; ticker briefs are
evaluated for **every collected core brief** (core runs happen — and may
execute — every slot, so D12 requires their inputs checked) and every
opportunity brief whose `catalyst_score` ≥ the analysis trigger threshold,
or that step 6 will run below it as a **post-catalyst follow-up**
(analysis-runner.md "Trigger rules"; 2026-12-18: ORCL, score 4 on 2026-12-17,
was followed up but never evaluated, so its run was flagged
`ticker-eval-missing` and could not execute). The evaluator does not restate
that rule: it calls the runner's own predicate, window parsing and ledger
reader on the day's own brief, with the same setting
(`TRADINGAGENTS_POST_CATALYST_SESSIONS`, default 0 = off). The check depends
on no other runner setting, and reads the ledger at most once, only when a
below-threshold brief needs it. An unusable setting or unreadable history warns on stderr and leaves
those briefs skipped; core and at-threshold evaluations are unaffected. A
follow-up counts in the summary's `requested` (and `post_catalyst`), not in
`below_threshold`, and its funnel event is its verdict (the reason names the
follow-up), never `skipped-below-threshold`.
On a slot whose own macro eval is a revision-bound `fail` the orchestrator
runs the batch with `--macro-eval-fail` instead: the same scope, no backend
call, each in-scope brief recorded `macro-eval-fail` (specs/llm-cost.md R13).

## Dimensions (scores 0–10)

- **factual_accuracy** — spot-check concrete numbers and events against
  independent searches, not just the brief's own citations.
- **citation_support** — fetch a sample (≥ 5, always including the most
  market-moving claims) of cited URLs and verify each supports the claim it
  anchors. Unreachable URL = `minor`; URL that contradicts or does not contain
  the claim = `major`; fabricated-looking source = `fabrication`.
  Ticker briefs differ (specs/price-tape.md P3): a URL that does not contain a
  claim verified elsewhere = `minor`, and `[price tape]` is a valid URL-less
  citation.
- **coverage** — run an independent "what moved this market / this name in the
  last 48h" search; score down for obvious misses (list them in notes).
- **timeliness** — is the content actually about the trailing 48h/week?
- **consistency** — internal contradictions between sections / Impact lines.
  For ticker briefs this includes `catalyst_score` inflation: a score ≥ 7 with
  no dated catalyst inside ~2 weeks in the body is a `major` flag.
  For macro briefs (2026-11-06): every Impact line `mixed` with rationales
  that never say why the forces balance or which matters most is a `minor`
  coverage flag — no read at all (the 11-05 brief; the collector is not
  forced to pick a direction, specs/macro-brief-collector.md R1). This flag
  alone must not take any dimension score below 6, so it never changes the
  verdict by itself (`compute_verdict` ignores `minor` flags but warns on
  any score below 6).

## Requirements

- **R1**: input = brief path; refuse to run on a file that fails its
  contract's hard structural requirements (that's a collector bug — exit
  distinctly).
- **R2**: backend selectable — `--backend claude|codex`, default from config
  `eval_backend` (env `TRADINGAGENTS_EVAL_BACKEND`), `claude` per D19/D20.
  The Claude backend invokes a hermetic web-only `claude -p` (D20 flags:
  `--safe-mode`, `--tools WebSearch,WebFetch`, `--strict-mcp-config`,
  `--permission-mode dontAsk`, `--no-session-persistence`) pinned to config
  `claude_eval_model` / `claude_eval_effort` (default `claude-opus-5-5` /
  `medium`, per the 2026-10-14 eval-effort study) with `--output-format json
  --json-schema <schema>` (evaluator identity `claude-eval`), consumes only
  the envelope's `structured_output` object, and appends the envelope's usage
  to `claude_usage.jsonl` — `outcome: error` for a failed call that still
  printed an envelope (best-effort, never a failure). A non-zero exit,
  `is_error`, malformed envelope, or missing structured output is a backend
  failure. Schema retry remains only for an actual `_ModelJudgment` contract
  failure. The `codex` backend runs model `gpt-5.6-terra` through `codex exec`
  with web search enabled (identity `gpt-5.6-terra`).
  Independence: the evaluator must NOT reuse the collector's backend session
  or context, and must not run on the collector's model — eval backend equal
  to `collect_backend` *and* (for claude) `claude_eval_model` equal to
  `claude_collect_model` is a loud stderr warning (never a failure). Claude on
  both roles with distinct pinned models (the D20 default) is independent.
- **R3**: output the eval json per the brief's contract schema (including
  `session` for macro, `ticker` for ticker briefs, and always
  `brief_sha256`/`brief_generated_at` of the exact revision evaluated),
  atomic write. Idempotency is **hash-scoped**: skip only when an existing
  eval's `brief_sha256` matches the current brief's hash; a mismatch (the
  brief was re-collected) re-evaluates without `--force`, archiving the stale
  eval per the contract. `--force` re-evaluates even on a hash match.
- **R4**: `verdict` rule: `fail` if any `fabrication` flag or
  factual_accuracy < 5; `warn` if any `major` flag or any score < 6; else `pass`.
- **R5**: a completed evaluation exits 0 **regardless of verdict** (the
  component worked; the content failed) — a `fail` verdict additionally prints
  the flagged claims to stderr, and the orchestrator alerts by reading the
  verdict from the eval json. Non-zero exits are reserved for the structural
  refusal (R1, distinct code) and crashes, which gating treats as `missing`.
- **R6**: append one line (date, session/ticker, verdict, min-score, flags
  count) to `macro_briefs/evaluator.log`.

## Gating (informative — the normative rules live in analysis-runner.md)

Summary: macro `fail` ⇒ the run is forced to the feeds arm and flagged; ticker
`fail` ⇒ the catalyst auto-trigger is suppressed, and on a core run the ticker
brief is **withheld** (DATA_UNAVAILABLE) while the run stays in the brief
bundle — the offline arm never falls back to live news APIs (D7). `missing`
⇒ proceed, tagged `"missing"` in the ledger row. A/B aggregation excludes
`fail` rows per the ledger contract's aggregate definitions.

## Acceptance criteria

1. Given a valid macro brief, produces schema-valid eval json; running twice
   on the same revision without `--force` does not re-spend tokens, while a
   re-collected brief (changed hash) triggers re-evaluation automatically and
   archives the stale eval.
2. Given a valid ticker brief, detects the kind and applies the ticker
   contract (section titles, catalyst_score consistency check).
3. A brief with a planted false claim (test fixture) yields a `fabrication` or
   `major` flag and a non-pass verdict.
4. A structurally broken brief is refused with the distinct exit code.
5. The batch evaluates exactly the below-threshold briefs step 6 follows up,
   including when today's brief names no window and an earlier run's brief
   does; with the setting off, the window expired or no earlier catalyst run
   they stay skipped. With `--macro-eval-fail` a follow-up is recorded like
   the rest of the scope. A failed follow-up evaluation leaves the verdict
   `missing`, blocked from execution by the runner's unchanged state table.
