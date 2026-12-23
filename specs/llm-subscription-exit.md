# Spec: Subscription-exit routing (experimental)

**Builder**: Claude Code · **Status**: Implemented (experimental, opt-in;
off by default) · Related: [llm-cost.md](llm-cost.md),
[llm-provider-ladder.md](llm-provider-ladder.md), the planned
[reviewer fallback and DeepSeek pilot design](../docs/superpowers/specs/2026-09-07-reviewer-fallback-and-deepseek-study-design.md)

## Why

The Claude subscription exit experiment needs the whole offline pipeline to
run with **no Claude executable and no Anthropic service**, and with **no
OpenAI API-key charge** for the CLI steps: analysis on DeepSeek (already a
pure graph profile), every CLI step (collectors, pool nomination, evaluator,
daily review, research digest and influencer extraction) on the native codex
CLI under the user's existing ChatGPT login. The existing `ladder` route is
not that: it bills codex to `OPENAI_API_KEY` and falls back between
providers automatically.

## Design

### E1 — Opt-in, read per call

`TRADINGAGENTS_LLM_ROUTING=subscription-exit` (case/space-insensitive)
selects the mode. Unset, or any other value, keeps every existing path
unchanged (production default, ladder, `claude-first`, the legacy explicit
`--backend codex` paths, paper trading). The CLI wrapper reads the variable
on **every** call, before and instead of the process-cached CLI route: a
route cached as `anthropic` earlier in the process is never used.

### E2 — Analysis: pure DeepSeek, fail closed

`choose_profile` returns the existing `deepseek` profile; `run_slot` and
`choose_profile` raise when `DEEPSEEK_API_KEY` is missing or blank, before
any run starts. A direct `pipeline.analysis_runner` also checks the key
right after `load_settings` resolves this route — before its resolvers
import `tradingagents` (whose dotenv hook could then supply a `.env` key)
and before any child exists — so only a key the operator exported counts
(missing or blank: one-line error, exit 1, no ledger write); the `run_slot`
check stays. A direct `python -m pipeline.run_one` enforces the same
after loading `.env` and before importing `tradingagents`: it requires the
key (else exit 1 before the graph, the key never logged) and applies the
full `deepseek` profile env, overriding any inherited provider, model or
relay URL (`TRADINGAGENTS_LLM_BACKEND_URL`). The runner's credit/refused-key step-down applies to
`ladder`/`claude-first` only, so a DeepSeek failure is an ERROR row, never a
retry on another provider. Trading decisions and the execution adapter are
untouched.

### E3 — CLI steps: hermetic native codex on the ChatGPT login

`claude_command` builds a `codex exec` argv instead of `claude -p`:

- the native binary (`codex_executable`, never the npm launcher), pinned
  `-m gpt-6.1-terra` and `model_reasoning_effort=medium` for every role;
- `--ignore-user-config --ephemeral --sandbox read-only
  --skip-git-repo-check --json`, `-c web_search="live"` (the current live
  web search config; the ladder's `tools.web_search=true` is not used here),
  and every `CODEX_DISABLED_FEATURES` entry disabled (no shell, browser,
  computer use, plugins, apps, hooks, sub-agents …);
- `--cd` an empty per-call directory under
  `<state_dir>/codex_home/calls/<id>/work` (deleted when the call is billed,
  pruned after 24 h otherwise), never the repo;
- the strict `--output-schema` conversion, JSONL envelope, failure, timeout
  and token accounting of the ladder's codex path are reused as is (with
  `--ephemeral` no rollout exists, so tokens come from `turn.completed`).

### E4 — Login, environment

The call inherits only `_CODEX_ENV_KEEP` plus `HOME`, `CODEX_HOME`, `USER`,
`LOGNAME` — the user's own codex login is used where it lives; no token is
copied, no key injected; `OPENAI_API_KEY`, `CODEX_API_KEY` and every other
secret are left out. Before **every** subscription command it builds (no
cache: the login, `HOME` or `CODEX_HOME` may change during a long slot) the
wrapper runs `codex login status` with that call's env and requires the
exact line `Logged in using ChatGPT` and no other `Logged in using …` line;
unrelated warning lines are ignored. An API-key or contradictory login, no
login, a non-zero exit, a timeout (30 s) or a missing binary raises
`SubscriptionExitError` (the status output is never echoed). No credential
file is read and the login is never changed.

The codex home must be unambiguous, so the guard below, `codex login status`
and `codex exec` (which run in different working directories) all resolve
the same path. When the sanitized env is built — before any check or
process — an empty `CODEX_HOME` is dropped (codex's default `$HOME/.codex`
applies); a non-empty `CODEX_HOME`, or `HOME` when the default is used, must
already be an absolute path: a relative path, a `~`-prefixed value (never
expanded) or one with surrounding/only whitespace raises
`SubscriptionExitError` asking for an absolute path, naming no path. Valid
values are passed verbatim (no expansion or resolution).

Known limit: the call runs on the user's real codex home, and
`--ignore-user-config --ephemeral` are not guaranteed to keep codex from
loading a global `AGENTS.md` or `AGENTS.override.md` from it. So before
every login check and exec (same per-call cadence, no cache) the wrapper
checks the effective codex home — `CODEX_HOME`, or `$HOME/.codex` when
`CODEX_HOME` is unset or empty (dropped) — for either name and, if present (a regular
file or any symlink, even a dangling one), raises `SubscriptionExitError`
naming only `$CODEX_HOME/<name>` or `~/.codex/<name>`; no process is
started. Presence only (`lstat`): no file there is read, copied, moved or
deleted. Any inspection error other than "absent" fails closed. The
legacy routes (throw-away per-call `CODEX_HOME`) are not checked. Callers turn that into their normal failure
(collector exit 1 / failed ticker, pool R4 carry-forward, evaluator exit 3).

### E5 — No bypass, no fallback

- `--backend codex` / `TRADINGAGENTS_*_BACKEND=codex` (the bare `codex exec`
  that rides the user's config and any key) is refused by the macro, ticker
  and pool collectors and the evaluator.
- A CLI error, a quota message or an exhausted-credit text never switches
  the process to DeepSeek or Anthropic and never writes an exhaustion marker.

### E6 — Billing

Usage lines carry `billing: "chatgpt-subscription"`, `billed_usd: 0`, the
served `model` (`gpt-6.1-terra`) and effort `medium`; `total_cost_usd` is the
codex envelope's API-equivalent estimate, for comparison only. No API spend
ledger (`anthropic-api`, `openai-api`) counts them.

### E7 — Provenance

Briefs and pool files written in the mode carry
`generator: codex-chatgpt-deep-search`; eval jsons carry
`evaluator: codex-chatgpt:gpt-6.1-terra`. A pool nomination cache records
`"route": "subscription-exit"` and is reused only under the same route.

### E8 — Integrity gates in this mode

Only in this mode: the ticker collector's tape-claim check
([price-tape.md](price-tape.md) P4) and the pool builder's full
member coverage ([pool-builder.md](pool-builder.md) R6). Normal runs are
unchanged.

## Limits

- Collector and evaluator run the same model (gpt-6.1-terra): evaluator R2
  independence is degraded and the evaluator warns, naming the codex model.
- Analysis is billed to the paid DeepSeek API; the ChatGPT subscription
  covers the codex CLI steps only.
- ChatGPT plan usage limits apply and are not metered here; a plan limit
  is an ordinary failure (no fallback by design).
- `web_search="live"` and the flag set are those of the codex CLI at the
  time of writing; verify against `codex exec --help` of the installed
  version before a live run. No live run is part of this change: all tests
  are offline.
- Daily review, research digest and influencer extraction reject any call
  that used web tools, as on the ladder's codex route; live search is
  enabled, so such a call fails rather than silently using outside facts.
- Not a scheduled shadow test and no runtime Bedrock; the orchestrator's
  schedule is unchanged.
- The mode is read from the process environment. The orchestrator (and the
  jobs that call its `.env` load, e.g. daily review) and `pipeline.run_one`
  fill it from the repo `.env`; direct component commands (`macro_collector`,
  `ticker_collector`, `pool_builder`, `evaluator`, `analysis_runner`, …) do
  not, so for manual runs it must be exported in the shell (RUNBOOK 7f). A
  direct `analysis_runner` likewise needs `DEEPSEEK_API_KEY` exported in
  its environment (E2 preflight). By design no `.env` load is added to
  those commands. This is not a secret boundary: the guard below inspects
  only the route key, and after the preflight the runner's `tradingagents`
  import (and every `run_one` child) may still load other `.env` values with
  setdefault semantics — nothing guarantees production secrets are absent
  from a direct process. Fail closed instead
  (E1, 2026-12-24): when the process has no `TRADINGAGENTS_LLM_ROUTING` at
  all, `TRADINGAGENTS_SKIP_DOTENV` is unset and the repo `.env` (parsed as
  `run_one` does, first non-empty value) selects subscription-exit, the
  macro/ticker collectors, pool builder, evaluator and analysis runner
  refuse before any work (exit 2), naming the export to make; only that key
  is read, nothing is imported or printed. An explicit value, even empty,
  wins over the file. A missing `.env` is the ordinary default; an existing
  one that cannot be read or is not valid UTF-8 leaves the route unknown, so
  the same commands refuse too (exit 2, one line naming only the error
  class — no path, no content, no traceback); there is no automatic
  fallback, and an explicit route or the skip still win at this guard. The
  collectors, pool builder and evaluator ask to export
  `TRADINGAGENTS_LLM_ROUTING` or, only if intended, set
  `TRADINGAGENTS_SKIP_DOTENV` — either only passes this guard and repairs
  nothing. The analysis runner's refusal asks only to repair `.env`
  (readable, valid UTF-8) before analysis: export or skip would pass this
  guard alone, while its later `tradingagents` import and `run_one`
  children still load the file. The analysis runner (not itself a CLI step) binds its
  children to the route `load_settings` resolved at startup — taken before
  its resolvers import `tradingagents` (whose import loads `.env` into the
  runner's own environment) — and passes it to every `run_one` child, empty
  when unset, before the routed profile overlay; neither that import nor the
  child's setdefault `.env` load can switch it, even when the guard skipped
  the file (`TRADINGAGENTS_SKIP_DOTENV`) or could not parse it (e.g. a
  quoted value). The route in the repo `.env` must be the unquoted exact
  line `TRADINGAGENTS_LLM_ROUTING=subscription-exit`.

## Prior art (specs/README.md rule 6)

No new mechanism beyond the ladder's codex integration
([llm-provider-ladder.md](llm-provider-ladder.md) L3/L4, whose prior art is
covered by [llm-cost.md](llm-cost.md)); no new dependency.

## Acceptance criteria (offline tests: `tests/test_subscription_exit.py`)

1. The built argv is the native codex binary with the flags of E3, the env
   of E4 has no key, and the login is checked with that env on every command.
   A relative, `~`-prefixed, padded or whitespace `CODEX_HOME`/`HOME` is
   refused before any process; an empty `CODEX_HOME` falls back to the
   default and absolute values pass verbatim.
2. Each non-ChatGPT or contradictory login status (also after the same
   binary switches to an API key), a status timeout and a missing binary
   fail closed; harmless warning lines do not.
3. A cached `anthropic` route is ignored; a quota error neither moves the
   route nor reaches Claude.
4. The legacy codex backend is refused by every collector and the evaluator.
5. Usage is billed `chatgpt-subscription` at $0 with the served model; the
   evaluator stamps `codex-chatgpt:gpt-6.1-terra`.
6. Analysis routing is DeepSeek only and fails closed without its key, also
   for a direct `pipeline.run_one` with a conflicting provider/relay
   (`tests/test_run_one.py`) and for a direct `analysis_runner` whose
   resolvers would load a key from `.env` (no resolvers, child or ledger
   write; the key never printed).
7. With the mode off, the legacy paths are unchanged.
8. A subscription-exit route only in the repo `.env` makes the direct
   entrypoints refuse with no child, CLI call or write; children receive
   the parent's route, empty when absent; an unreadable or invalid-UTF-8
   `.env` refuses cleanly without leaking path or content, the analysis
   runner asking only to repair it (`tests/test_dotenv_route_guard.py`),
   also when `.env` is loaded into the runner after its settings
   (`tests/test_subscription_exit.py`).
