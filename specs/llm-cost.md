# Spec: LLM cost — usage ledger, Claude-first routing, run-volume cuts

**Builder**: Claude Code · **Status**: Phase 1 implemented (R1–R4,
2026-10-29), Phase 2 implemented (R6, 2026-10-31); R7/R8 implemented (2026-10-31); R9/R10
implemented (2026-10-31, R10 off until the Haiku-collection comparison); R11 implemented
(2026-11-01); R12 implemented (2026-11-13); R13/R14 implemented (2026-11-29); R15 implemented
(2026-12-21); R16 implemented (2026-12-25); R5 deferred.
User decisions recorded below · Contracts: new `llm_usage.jsonl` line schema (this spec);
the decision ledger is unchanged (`preset` already names the run's profile).
Changes upstream agent behavior (DeepSeek thinking, prompt order) — this
spec is the authorization AGENTS.md requires.

## Why

DeepSeek bill for the month to 2026-10-29: **$62.54**, 10,280 requests
(9,287 Flash, 993 V4-Pro), ~160 M tokens, low cache hits, high output.
Reconciled against the ledger: 509 runs (993 Pro calls = 2 per run) —
≈ $0.12, ≈ 20 calls and ≈ 314 K tokens per run. Causes (verified in code):

1. **Thinking on everywhere.** DeepSeek V4 defaults to thinking at effort
   high (api-docs.deepseek.com/guides/thinking_mode); the client never sends
   `thinking: disabled`, so all ~18 Flash calls (analyst tool loops,
   debaters, trader) bill reasoning as output.
2. **Prompts defeat the prefix cache.** Bull/bear, the three risk debaters,
   the trader and both managers open with a role-specific preamble and
   *then* embed the same ~60 K characters of reports — the shared block
   never forms a common prefix.
3. **Runs that cannot trade.** cn: 234 runs (46%) — the adapter is us-only.
   us feeds arm: 71 (14%) — shadow, never executed. Core tickers are
   re-analysed every slot: 481 of 509 runs, 353 of them HOLD.

The user also has **$200/month of Anthropic credits** to use before DeepSeek.

## User decisions (2026-10-29)

- Claude profile: quick role `claude-haiku-5-5` effort **low**; deep role
  (Research Manager, Portfolio Manager) `claude-opus-5-5` effort **medium**.
- Switch rule: **calendar-month budget** — Anthropic until month-to-date
  spend reaches **$190**, or immediately on a "credit balance too low"
  error; DeepSeek for the rest of the month.
- cn: **catalyst-only** analysis (no daily cn core runs).
- A/B feeds arm: **paused** (`TRADINGAGENTS_AB_PAIRING=off`) after a summary
  of the existing pairs.

## Design

### R1 — Usage ledger (measure first)

- `run_one` attaches a LangChain callback (`pipeline/llm_usage.py`
  `UsageCallback`) that sums, per model, `usage_metadata` from every LLM
  call: input, output, cache-read, cache-write and reasoning tokens, and the
  call count. The result payload gains `usage: {<model>: {...}}`; the
  running total is also written to stdout after **every** call
  (`USAGE_SENTINEL` line), so a run that fails or is killed on timeout still
  reports what it spent. Best-effort: a callback failure never fails a run.
- The analysis runner appends one line per run to
  `~/.tradingagents/llm_usage.jsonl` (`locked_append`, append-only):
  `{schema, written_at, run_id, date, session, ticker, arm, profile,
  provider, models: {<model>: {calls, input, output, cache_read,
  cache_write, reasoning, truncated, cost_usd}}, cost_usd, priced}`
  (`truncated` since R15; a row without it reads as 0).
- `cost_usd` from the price table in `pipeline/llm_usage.py` (USD per 1 M
  tokens). A dated snapshot id (`-YYYYMMDD`) prices as its alias. An
  unlisted **Claude** model is budgeted at the most expensive listed Claude
  rate (flagged `priced: false`, warned) so the Anthropic budget never
  undercounts; any other unlisted model is `priced: false` with cost 0:
  `claude-opus-5-5` 4 / 20 (cache read 0.20, cache write 1.25×),
  `claude-haiku-5-5` 0.10 / 0.50 (prompt ≤ 100 K; 0.50 / 2.50 above),
  DeepSeek per the user's console (configurable; Flash 0.14 / 0.28,
  cache hit 0.0028).
- An ERROR run that spent tokens still writes its line (spend is spend).

### R2 — Claude-first routing with a monthly budget

- Profiles (`pipeline/llm_routing.py`): `claude` (above) and `deepseek`
  (deep `deepseek-v4-pro`, quick `deepseek-flash` — the current name;
  `deepseek-v4-flash` is a retired alias billed as Flash). The profile sets
  the child's `TRADINGAGENTS_LLM_PROVIDER` / `_DEEP_THINK_LLM` /
  `_QUICK_THINK_LLM` / effort env and becomes the ledger `preset`. Both
  profiles also **clear** the provider-agnostic knobs a legacy
  single-provider `.env` may carry (`LLM_BACKEND_URL`, `TEMPERATURE`, the
  shared `ANTHROPIC_EFFORT`, `OPENAI_REASONING_EFFORT`,
  `GOOGLE_THINKING_LEVEL`) with empty values — a relay URL must never send
  Claude requests elsewhere; the config digest records them as None.
- `TRADINGAGENTS_LLM_ROUTING`: `claude-first` (default once deployed),
  `claude`, `deepseek`. `TRADINGAGENTS_ANTHROPIC_MONTHLY_BUDGET_USD`
  (default 190).
- Before each **job** (not per slot; one choice covers both arms of a pair,
  so the budget crossing never splits an A/B pair), the runner sums this calendar month's
  (UTC) `cost_usd` over `provider == anthropic` lines. Below the cap and no
  exhaustion marker → `claude`; otherwise `deepseek`. The spend is a pure
  fold over the append-only ledger — no mutable budget state (LiteLLM's
  BudgetManager shows the lost-update and file-rewrite races that avoids).
  Overspend is bounded by the runs already in flight (concurrency 2 ×
  ≈ $0.5), inside the $10 margin.
- A child failing with Anthropic's "credit balance is too low" error writes
  `~/.tradingagents/llm_budget/<YYYY-MM>.exhausted` (atomic; its existence is
  the state) and that run is rerun once on `deepseek` (as are the job's
  remaining arms). This and a refused key (specs/llm-provider-ladder.md
L5: a 401 under `ladder`/`claude-first` reruns on the next rung for the rest
of the slot) are the only ways a pair can split across providers
  (first arm on Claude, second on DeepSeek): the later arm's run carries the
  flag `llm-profile-switched` (only when an earlier arm of the job really ran
  on another profile — a switch on the first arm keeps the pair on DeepSeek), and the pair's rows have different `preset`s, so
  a per-preset A/B aggregate never counts it as a complete pair. Only the final result is written to the decision ledger;
  the failed Claude attempt appears only in `llm_usage.jsonl` (`run_id`
  null). Other errors (beyond exhausted credits and, per L5, a refused key)
  are not retried here.
- The per-profile config digest is resolved before the child starts, so a
  snapshot write failure fails the run before any token is spent.
- The end-of-slot notification adds month-to-date Anthropic spend and the
  profile used.

### R3 — Claude compatibility (required for R2)

- Per-role effort: `TRADINGAGENTS_ANTHROPIC_DEEP_EFFORT` /
  `_QUICK_EFFORT` (fallback `TRADINGAGENTS_ANTHROPIC_EFFORT`).
- `_supports_effort` accepts Haiku ≥ 5.5 (Haiku 5.5 takes effort; older
  Haiku still 400).
- Structured output on Claude 5.5-family models uses
  `method="json_schema"`: langchain-anthropic's default
  `function_calling` forces `tool_choice`, which Opus/Sonnet 5.5 reject with
  a 400 (the managers then silently fell back to free text).
- Model catalog lists `claude-opus-5-5`, `claude-sonnet-5-5`,
  `claude-haiku-5-5`.

### R4 — DeepSeek quick role without thinking

The `deepseek` profile sends `extra_body={"thinking": {"type":
"disabled"}}` on the **quick** LLM only; the deep role (two judging calls)
keeps thinking. `TRADINGAGENTS_DEEPSEEK_QUICK_THINKING=enabled` restores it.
Tool calls without thinking need no `reasoning_content` round-trip.

### R5 — Cache-friendly debate prompts (deferred 2026-10-31)

**Deferred — measured, not worth it.** On 10-30 the Opus judge calls
(≈11.3K in / 1.7K out, ≈$0.08 each) read a prompt that no other call
shares, so caching saves nothing there; the Haiku roles would save
≈$2–3/month. Kept below as the design if volume grows.


Bull, bear, the three risk debaters, trader and both managers render the
shared material first — instrument context and the four reports, byte-
identical across those calls — and their role instructions after it. On
Anthropic the shared block carries `cache_control` (ephemeral); DeepSeek
caches common prefixes automatically. Behavior is otherwise unchanged
(same content, different order); measured with R1 before/after.

### R6 — Run volume

- **cn catalyst-only**: `TRADINGAGENTS_CORE_ANALYSIS_SESSIONS` (default
  `cn,us`; set `us`). A session not listed runs no core jobs; each skipped
  core ticker emits trigger `core-session-off` (excluded) in the funnel.
- **A/B paused**: `TRADINGAGENTS_AB_PAIRING=off` (existing setting).
- **Core skip-unchanged** (`analysis_runner.select_core_runs`): skip a
  core ticker's run when *all* hold — the positions snapshot passes the full
  snapshot checks of `specs/analysis-runner.md` "Position state" and shows
  neither shares nor open orders for the broker-normalized ticker;
  its latest scheduled brief-arm decision (manual and ERROR rows
  ignored, latest attempt wins) is a HOLD at most 4 trading days old
  (the session's slot days since it, this one included: no weekend, no
  holiday without a slot — so every core ticker gets a full run at least weekly) **and was decided on a known position**: a row with the
  ledger's `position_unknown` (a HOLD only because the position state was
  `UNKNOWN`, whether held back or answered by the agents) is still the latest
  decision but authorizes no skip, and an older HOLD behind it is not used
  instead — the ticker runs (rows without the field keep their old meaning);
  it has no scheduled row today yet (a same-day rerun
  is left to the already-done rule); today's brief exists, its eval is
  `pass`/`warn` and its catalyst score is below the trigger threshold (no
  brief, no score or a failed/missing eval is doubt; so is an earlier day's
  brief the reader serves in today's place — 2026-11-26: AMZN on 11-13 and
  AAPL on 11-25 were skipped on the previous day's brief after their collect
  failed; the served file's `YYYY-MM-DD.md` date must be the slot date); **and its price has
  not moved since that HOLD** (2026-11-06, after nine core names were
  skipped on 11-05 following −7%/−8% sessions, the day before a −17%/−22%
  one): over the sessions on or after the HOLD's date (it was decided
  before that day's open) and before the slot date, no session change
  reaches `CORE_MOVE_SESSION_PCT` = 5 % (the price tape's ⚠ level; both bars
  are judged on the value rounded to 2 decimals, as the tape shows it) and the
  total change from the last close before the HOLD stays below
  `CORE_MOVE_TOTAL_PCT` = 8 %; daily closes from the price tape's source
  (`price_tape.fetch_daily_closes`). No data, a read failure, a tape behind
  the last session, no session before the HOLD, a split since the close before
  it (only the closes after one are read) or a gap among the sessions is doubt. Any doubt runs the
  ticker. Funnel trigger code
  `core-unchanged` (excluded) with the age, score, threshold and the
  largest session / total move.
  `TRADINGAGENTS_CORE_SKIP_UNCHANGED=on|off` (default off). Both settings
  are part of the config digest.

### R7 — Claude CLI (collection + evaluation) inside the budget, DeepSeek Flash after

User decisions 2026-10-31: the Claude CLI steps (macro/ticker collectors,
pool nomination, evaluator) keep billing the Anthropic API key; once the
month's credits are spent they run on DeepSeek Flash.

- Measured 2026-10-30: the CLI spent $13.75 (4.5 M tokens incl. web search)
  against $4.03 for analysis; the console's $17.79 for the day is the sum.
  Before ANTHROPIC_API_KEY entered `.env` (2026-10-29) the CLI ran on the
  subscription, so older `claude_usage.jsonl` rows were never API-billed.
- Every `claude_usage.jsonl` line now records `billing`: `anthropic-api`
  (an Anthropic key in the CLI's env), `subscription` (none) or `deepseek`,
  and `billed_usd`: the CLI's `total_cost_usd` for `anthropic-api`, 0 for
  `subscription`, and the DeepSeek Flash price of its tokens for `deepseek`
  (the CLI's own figure is Anthropic-priced). Lines without `billing`
  (history) count as `subscription`.
- The monthly Anthropic spend that gates **both** analysis routing (R2) and
  the CLI is analysis spend (`llm_usage.jsonl`) plus `anthropic-api` CLI
  spend in the same UTC month.
- Route per component process (`pipeline/claude_cli.py`): decided at the
  first `claude -p` of the process with the R2 rule (`claude-first`: Claude
  below the budget and without the month's exhaustion marker; `claude` /
  `deepseek` pin; unset = legacy, never DeepSeek). DeepSeek mode points the
  process's own env at DeepSeek's Anthropic-compatible endpoint
  (`ANTHROPIC_BASE_URL=https://api.deepseek.com/anthropic`,
  `ANTHROPIC_API_KEY` = the DeepSeek key — never on argv) and pins every
  CLI model to `claude-sonnet-5-5`, which DeepSeek maps to `deepseek-flash`
  (a `claude-opus*` name would map to V4-Pro). Its server-side web search is
  supported (verified live 2026-10-31: a WebSearch call returned a dated
  headline with its URL, and a `--json-schema` call — the evaluator's mode —
  returned valid `structured_output`). Without a DeepSeek key the CLI stays on Anthropic
  (warned).
- A CLI error result reporting the credit balance as too low writes the
  month's exhaustion marker and switches the process to DeepSeek; that one
  call still fails (the components retry validation errors only), later
  calls run on Flash. The switch is one-way within a process. Overspend past
  the budget is bounded by one component's calls (~$7), inside the $10
  margin.

### R8 — Collect only what can be analysed

A session outside `TRADINGAGENTS_CORE_ANALYSIS_SESSIONS` (R6) collects and
evaluates no core-ticker briefs — those briefs had no consumer once cn
became catalyst-only (≈10 briefs + evals per day). Opportunity tickers are
collected and evaluated as before; the funnel records each skipped core
ticker at the collect stage as `not-collected-core-off` (excluded). The
setting is parsed once (`pipeline.config.core_analysis_sessions`) for the
runner, collector and evaluator. A core-off session with no usable pool has
nothing to collect: that is an empty, successful run, not the collector's
"no tickers" error.

### R9 — Research Manager on Sonnet 5.5

`research_manager_llm` (env `TRADINGAGENTS_RESEARCH_MANAGER_LLM`, default
unset = `deep_think_llm`) gives the Research Manager its own model, built
with the **deep** role's knobs (effort, thinking); the Portfolio Manager —
the call that issues the trade decision — always keeps `deep_think_llm`.
The `claude` profile sets `claude-sonnet-5-5` (≈$0.04 instead of ≈$0.08
per call, user decision 2026-10-31); the `deepseek` profile clears it, so
its Research Manager stays on `deepseek-v4-pro`. The key is part of the
analysis config digest. Takes effect at merge: it changes analysis only,
never brief collection or evaluation.

### R10 — Per-brief web-search cap for ticker collection

Web search bills $10 per 1K requests apart from tokens; on 10-30 the
ticker collectors ran ≈390 searches (≈$3.9 of $7.63). The ticker prompt's
research protocol is a `{{SEARCH_BUDGET}}` sentence:

- `TRADINGAGENTS_COLLECT_MAX_SEARCHES` unset, empty or `0` — the original
  protocol, byte for byte ("at least two distinct web searches" per
  section);
- `N ≥ 5` — "at most N web searches in total, at least one per section".
  Values that are not integers, or 1–4 (fewer than one per section), fail
  the collector before any job.

The cap is a prompt instruction (the CLI has no search-count flag), so
compliance is measured from the usage log (R11). The macro and pool prompts
gained their own caps in R14.
Rollout: off at merge; set to 8 after the Haiku-collection comparison
(≈2026-11-04), since it changes how briefs are collected.

### R11 — Web tool calls in the CLI usage log

Every `claude -p` call runs with `--output-format stream-json --verbose`:
one JSON event per line, ending with the same `result` envelope `json`
printed. `parse_envelope` takes the last `result` event (a one-line `json`
envelope still parses) and failure messages quote that envelope, never
the stream's first (`init`) event: a stream cut before its result quotes
nothing (stderr or "no output", as the old format printed nothing then). Each `claude_usage.jsonl` line adds:

- `web_search_requests` — billed searches, summed over
  `modelUsage[*].webSearchRequests`. The CLI's WebSearch is its own
  request, so `usage.server_tool_use` reads 0 for it (measured 2026-11-01;
  R10's first cut read that field and logged 0);
- `web_search_queries` / `web_fetch_urls` — the `WebSearch` queries and
  `WebFetch` URLs of the assistant `tool_use` blocks, in call order, at
  most 60 each, each cut to 300 characters, non-empty string arguments
  only (a placeholder would read as a duplicate); `web_fetch_requests`
  counts every `WebFetch` call (not capped, whatever its arguments).

A failed call with no `result` event logs nothing (a lone JSON object
with no `type` — the old envelope shape — still logs).

Events are split on `\n` only: the CLI's JSON.stringify leaves U+2028,
U+2029 and U+0085 raw inside strings, where `str.splitlines` would cut an
event (a successful call would then read as an invalid envelope).

Junk reads as 0 / empty, and logging never raises. Purpose: measure
duplicate queries within a brief and across days (the baseline for
ticker-brief-dossier.md) and the R10 cap's compliance.

### R12 — Prompt caching for the analysts' tool loops

User decision 2026-11-13 (the console showed a low prompt-cache hit rate):
the analysis graph sent ~12M input tokens a month with no cache marker, all
billed in full. On the `claude` profile the tool-calling analysts (market, news,
fundamentals; Haiku 5.5, the quick model) send the top-level `cache_control: {type: "ephemeral"}` (automatic
caching; config `anthropic_quick_prompt_cache`, env
`TRADINGAGENTS_ANTHROPIC_QUICK_PROMPT_CACHE`, default off upstream, `true` in
the `claude` profile, cleared by the others): their tool loops resend a
growing message list whose earlier blocks stay byte-identical, so each turn
reads the prefix the last one wrote. The graph builds that cached analyst
model separately (`analyst_llm`); researchers, risk debaters and the trader
keep the unmarked quick model, as does the sentiment analyst (one
pre-fetched prompt, no tool loop) — each of their calls is one fresh block
(role text, history and reports together), which could never be read back —
and so do the Portfolio Manager (Opus) and the Research Manager (Sonnet),
one call per run. Caching changes the bill, never what the model sees, so
the flag is not part of the analysis config digest. A write that
langchain-anthropic reports by TTL (`ephemeral_5m_input_tokens` /
`ephemeral_1h_input_tokens`, `cache_creation` left 0) is recorded as
`cache_write` and billed at the write rate — a 1-hour write
(`ephemeral_1h_input_tokens`) at 2 × input, priced per call and not kept as
a ledger column; Haiku's long-prompt (>100K)
write rate is 1.25 × its long input rate. Verified live 2026-11-13: a
repeated 3.2k-token Haiku prefix read 3,173 tokens from cache; a two-round
tool loop with effort `low` read 2,407 tokens and wrote only the new 2,583.
A loop's last turn writes a suffix nothing reads, so the net saving is
measured after a week of `claude`-profile runs (the ledger's Haiku cost
against the same rows repriced uncached); the flag goes off if it is not
saving.

### R13 — No ticker evaluations on a macro-fail slot (2026-11-29)

A revision-bound macro eval `fail` makes every step-6 job feeds-only, and
the adapter submits brief-arm decisions only, so no ticker eval can change
what executes. Orchestrator step 5 then runs the batch evaluator with
`--macro-eval-fail`: the same scope (core briefs + would-trigger
opportunity briefs), no model call, each in-scope brief recorded `info`
`macro-eval-fail` in the funnel; the component is `skipped`. Only a slot
whose step 2 ran in the same invocation short-circuits (orchestrator spec).
Measured on November's three macro-fail slots: 11–12 evaluations
(≈ $2.5) per slot. Side effects, both on runs that never execute: the R6
core-unchanged skip needs a `pass`/`warn` eval, so those core tickers run
feeds-only (≈ $0.15 each), and an opportunity brief is never withheld by
an eval `fail` there. Step 4 is unchanged: step 6 reads the briefs' scores
and today's brief for the R6 rule (user decision 2026-11-29).

### R14 — Web-search caps for the macro collector and the pool builder (2026-11-29)

November's medians were 29 web searches per macro brief and per pool
nomination (≈ $0.29 each in search fees alone). Two settings, parsed like
R10's (`pipeline.config`):

- `TRADINGAGENTS_MACRO_MAX_SEARCHES` — unset, empty or `0`: the macro
  prompt's protocol byte for byte ("For each of the seven sections below,
  run at least two distinct web searches …"); `N ≥ 7` (one per section):
  "at most N web searches in total for this brief, at least one per
  section". The macro collector fails before its backend call on junk or
  1–6.
- `TRADINGAGENTS_POOL_MAX_SEARCHES` — unset, empty or `0`: the nomination
  prompt byte for byte; `N ≥ 5` (the scan has no sections; R10's floor):
  one added sentence, "Run at most N web searches in total …". The pool
  builder fails (exit 1, downstream keeps the prior pool) before its
  nomination on junk or 1–4.

Compliance is measured from the usage log (R11), as for R10.

### R15 — An explicit output ceiling for Claude, and visible truncation (2026-12-21)

The `claude` profile never set `max_tokens`, so langchain-anthropic 1.5.4
sent its fallback of 4096 to Haiku, Sonnet and Opus. Haiku 5.5 thinks
adaptively even at effort `low`, and thinking counts against `max_tokens`.
Measured on the brief-arm us runs 12-07..12-21 (n = 64, `full_states_log`),
texts ending mid-sentence: bear 69 %, bull 28 %, market report 45 %,
fundamentals report 67 % (DeepSeek era, October: 0 of 194). One SNDK bear
turn was 344 characters. The Research Manager, the trader and the Portfolio
Manager read the cut texts and cited them as a reason to wait ("the bear's
rebuttal was cut off"). Nothing logged it. User decision 2026-12-21: fix it.

- Config `anthropic_max_tokens` (env `TRADINGAGENTS_ANTHROPIC_MAX_TOKENS`),
  default `None` upstream (the client's own default). When set and the
  provider is `anthropic`, every chat client the graph builds — deep (PM),
  quick (researchers, risk debaters, trader, sentiment analyst), the
  analysts' cached client (R12) and the Research Manager's (R9) — is built
  with `max_tokens` = the value. A value that is not a positive integer
  (boolean, junk, a fraction, ≤ 0) fails graph construction with
  `ValueError`. Other providers never receive it.
- The `claude` profile sets `16000`: the documented non-streaming default,
  under the Anthropic SDK's refusal of a non-streaming request it expects to
  run past 10 minutes (≈ 21,333 tokens). The `openai` and `deepseek`
  profiles clear it.
- It changes what the models write, so it is part of the analysis config
  digest, left out when unset: the `openai`/`deepseek` digests are
  unchanged, the `claude` digest changes once.
- Visibility: `UsageCallback` counts, per model, responses that stopped at
  the ceiling — `response_metadata.stop_reason == "max_tokens"` (Anthropic)
  or `finish_reason == "length"` (OpenAI-compatible: OpenAI, DeepSeek) — in
  the usage row's `truncated` column (always written; 0 when none).
  Best-effort like the rest of R1.
- The runner adds `truncated_outputs` (the run's sum over models) to each
  run line and logs a warning naming the run; the slot summary carries
  `truncated_runs` and `truncated_outputs`. A truncated run's decision,
  plan and ledger row are unchanged.
- The orchestrator maps any `truncated_runs > 0` to component `warn`
  ("N run(s) with truncated LLM output (M response(s) at the output
  ceiling)", joined to the ERROR/invalid-plan text when both apply), and the
  end-of-slot summary adds "truncated LLM output in N run(s) (M
  response(s))". A summary without the keys (older runner) reads as 0.

Cost: Haiku output is $0.50 / M; longer reports also lengthen the
downstream prompts (Opus PM ≈ 20 K input tokens). Expected well under
$0.05 per run; measured from the ledger after the first week.

### R16 — End a run at the Trader's HOLD when nothing is held (2026-12-25)

With no shares there is nothing to sell, and an entry needs the Trader's own
BUY plan next to the decision (execution-adapter's candidate filter). So once
the Trader proposes HOLD on a name that is not held, the three risk debaters
and the Portfolio Manager cannot change what is traded: of the 560 US runs
with a Trader HOLD since 2026-08-24, none has an order row. They are the
expensive part. In the 29 brief-arm US runs of 12-17..12-25, all flat and all
Trader HOLD, the Portfolio Manager rated Hold 29 times and cost $3.13 of
$4.71; the Research Manager, on the same names, said Overweight 4 times,
Underweight 8 and Hold 17. User decision 2026-12-25.

- Config `skip_flat_hold` (env `TRADINGAGENTS_SKIP_FLAT_HOLD`, boolean),
  default off: upstream's chain. It acts only in the runner's TradePlan mode,
  when the position state given to the agents is `FLAT`
  (specs/analysis-runner.md "Position state") and the Trader says HOLD
  wherever it states an action: at least one `FINAL TRANSACTION PROPOSAL`
  line and one fenced JSON block, all of them HOLD and naming no other
  action. Everything else runs the
  full chain — a held or `UNKNOWN` position, a CN/HK run (no position block),
  a BUY or SELL, a missing, unparseable or contradictory statement.
- After the Trader the graph then goes to a node without a model call
  (`tradingagents/agents/utils/flat_hold.py`). It writes the final decision:
  `**Rating**: Hold`, a sentence that neither the debate nor the Portfolio
  Manager ran, the Research Manager's plan and the Trader's reasoning — the
  memory log keeps it, and its later reflection needs a thesis. The
  risk-debate histories stay empty, and the saved report heads it "Final
  Decision", not the Portfolio Manager's.
- The decision (`HOLD`), the Trader's plan, its validation and the ledger row
  are what they were; no gate or order rule changes.
- Recorded: the child's payload, the run line and the `decide` event carry
  `pm_skipped`, a null `pm_rating` when it is true (no rating that no manager
  gave) and, for **every** run, `rm_rating`: the Research Manager's five-tier
  recommendation. It is null when its plan has no `Recommendation:` line; a
  rendered plan always has one, a free-text reply may label its view
  otherwise and is not guessed at (1 of 922 stored runs had no such line). The
  research digest and the daily review show the Research Manager's view where
  the PM's is absent.
- It changes who decides, so it is in the analysis config digest while on and
  left out while off (every digest stays as it was).
- What is given up: a second opinion on staying out. Turn it off with
  `TRADINGAGENTS_SKIP_FLAT_HOLD=false`; the next slot runs the full chain.

## Prior art (specs/README.md rule 6)

- **LiteLLM** — https://github.com/BerriAI/litellm @ `8d441ebc151c`, license
  not machine-declared (NOASSERTION; nothing copied). `budget_manager.py`:
  per-user spend with lazy period reset, persisted by rewriting a JSON file
  from background threads without a lock. Known issues avoided: lost
  updates, concurrent file rewrites, check-then-act overspend, timestamps
  fixed at import — hence the append-only ledger fold, a margin under the
  credit cap, and the provider's own credit error as the hard stop.
- **LangChain** — https://github.com/langchain-ai/langchain @ `864754c5e293`,
  MIT. `Runnable.with_fallbacks` (retry on another model on exception) and
  `usage_metadata` / callback token accounting. Taken: usage via callbacks;
  not taken: per-call fallback — switching provider mid-graph would mix two
  models inside one decision, so the switch happens per run.
- langchain-anthropic 1.5.4 (installed) — `with_structured_output` default
  `function_calling` forces `tool_choice`; `json_schema` uses native
  structured output (R3).

## Rollout

1. Phase 1: R1 + R2 + R3 + R4 (R4 is part of the `deepseek` profile), the
   A/B summary, then `AB_PAIRING=off` (done 2026-10-29). Verified live: Opus
   5.5 returns a `PortfolioDecision` via `json_schema`; Haiku 5.5 accepts
   effort `low`; `deepseek-flash` with thinking disabled reports 0
   reasoning tokens (33 vs 65 output tokens on the same one-line prompt).
2. Phase 2: R6.
3. Phase 3: R5 deferred (measured, not worth it); R9 live at merge; R10
   merged off, enabled after the Haiku-collection comparison.

Each phase: deterministic gate + Claude review (trading decisions' model
and inputs change; new ledger; scheduling of runs).

## Acceptance criteria

1. Every completed or failed run with token usage appends exactly one
   usage line; a callback or write failure never fails the run.
2. Month-to-date Anthropic spend is a pure function of the ledger; at or
   above the cap, or with the exhaustion marker, runs use `deepseek`; a
   credit-exhausted failure writes the marker and retries once on DeepSeek.
3. The managers' structured output succeeds on `claude-opus-5-5` without a
   forced tool choice; Haiku 5.5 receives `effort`.
4. With R6 on, cn slots run no core jobs, skipped tickers carry funnel
   codes, and held positions are never skipped.
5. R4/R5 change no decision-relevant content (same reports, same
   instructions), verified by prompt-content tests.
6. R9: with the model set, the Research Manager runs on it with the deep
   knobs and the Portfolio Manager on `deep_think_llm`; unset (or equal to
   the deep model) both share one client.
7. R10: with no cap the rendered ticker prompt keeps the original protocol
   text; a cap is stated in the prompt; junk fails before any job; every
   CLI usage line carries the billed search count. R14: the same for the
   macro prompt (floor 7) and the nomination prompt (floor 5).
8. R11: stream and single-envelope stdout both parse; queries and fetch
   URLs are logged in order and bounded, on ok and error calls alike.
9. R12: only the tool-calling analysts' Anthropic requests carry top-level
   `cache_control`, on the `claude` profile only; researchers, debaters,
   the trader, the Research Manager and the PM never; TTL-reported cache
   writes are billed as writes (long Haiku writes at the long write rate,
   1-hour writes at 2 × input, not kept as a ledger column);
   the config digest is unchanged.
10. R13: a slot whose own step 2 wrote a revision-bound macro `fail` runs no
   ticker evaluation — every in-scope brief is recorded `macro-eval-fail`
   and step 5 is `skipped`; `--only` / `--from-step` runs and any other
   verdict evaluate as before.
11. R15: with `anthropic_max_tokens` set, every Anthropic client of the
   graph sends it and no other provider does; unset, no client gets one;
   a bad value fails graph construction. The `claude` profile sets 16000,
   the others clear it; the key is in the `claude` digest only. A response
   with `stop_reason: max_tokens` or `finish_reason: length` is counted in
   its model's `truncated` column, the run line and the slot summary; the
   analysis component is `warn` and the end-of-slot summary names the
   count; a clean or pre-R15 summary stays `ok` and silent.
12. R16: with the switch on, a run whose position state is `FLAT` and whose
   Trader says HOLD in every statement makes no risk-debate or Portfolio
   Manager call and records decision `HOLD`, `pm_skipped`, no PM rating and
   the Research Manager's; any other position state, action or an unclear
   reply runs the full chain; with the switch off no run, agent prompt or
   record changes, the config digest included (`rm_rating` is added). The
   research digest's summary prompt has one wording for both: the manager named
   in the name's text.
