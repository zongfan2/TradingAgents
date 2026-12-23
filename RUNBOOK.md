# Pipeline v2 Operational Runbook

How to stand up, babysit, and tune the scheduled deep-search + paper-execution
pipeline on this machine. This is the *how*; the *why* lives in
[`specs/2026-08-03-pipeline-v2-design.md`](specs/2026-08-03-pipeline-v2-design.md)
and the per-component specs indexed in [`specs/README.md`](specs/README.md).
All commands run from the repo root with the project venv (`.venv/bin/python`).

## 1. Prerequisites

- **Python env**: `.venv` with the package installed editable, including the
  Alpaca SDK extra the execution adapter lazy-imports:

  ```bash
  uv pip install -e ".[execution]"
  ```

- **`.env` at the repo root** (never committed). Required keys:
  - Alpaca **paper** credentials. Canonical names `ALPACA_API_KEY` /
    `ALPACA_SECRET_KEY`; the alternate names `ALPACA_API_KEY_ID` /
    `ALPACA_API_SECRET_KEY` are accepted as fallbacks — this machine's `.env`
    uses the alternate pair. Use paper keys only: the adapter refuses any
    account whose number does not start with `PA` and pins the endpoint to
    `https://paper-api.alpaca.markets` (no override exists).
  - `FRED_API_KEY` — needed **only for the `feeds` arm** (macro data at
    analysis time). The `brief` arm is offline on the news side and needs no
    data-API keys.
  - LLM API keys only if you run per-token presets (`luna`/`deepseek`); the
    default pipeline runs on subscription CLIs.
- **Logged-in CLIs** (D20 roles, defaults from `pipeline/config.py`):
  - `claude` CLI — default backend for **both** roles, on different pinned
    models: collection (macro briefs, pool nomination, ticker briefs) on
    `claude-sonnet-5-5` / effort `medium`, evaluation (identity
    `claude-eval`) on `claude-opus-5-5` / effort `medium`. Every call is a
    hermetic web-only `claude -p` (no hooks, plugins, MCP servers or
    CLAUDE.md from your interactive setup) and appends its token usage to
    `~/.tradingagents/claude_usage.jsonl`.
  - `codex` CLI — optional; selectable per role via
    `TRADINGAGENTS_COLLECT_BACKEND` / `TRADINGAGENTS_EVAL_BACKEND`.
  - Collector and evaluator must not run on the same model (same backend
    and, for claude, the same pinned model warns loudly — independence).
- **Runtime home**: everything lives under `~/.tradingagents/`
  (`TRADINGAGENTS_STATE_DIR`) — briefs, pools, ledger, status files, logs.
  Never inside the repo.

## 2. Watchlists (core layer)

The user-maintained core layer is one YAML file per session, read verbatim by
the pool builder (`pool_builder.load_core` — read-only truth):

- `~/.tradingagents/pools/core.cn.yaml` — A-shares/HK (`.SS`/`.SZ`/`.HK` suffixes)
- `~/.tradingagents/pools/core.us.yaml` — everything else

Format: a YAML list of `{ticker, note?}` mappings (bare ticker strings also
accepted):

```yaml
- ticker: NVDA
  note: 英伟达 半导体
- ticker: MSFT
```

Editing rules:

- **Session suffix rule**: a ticker must belong to the file's market —
  `.SS`/`.SZ`/`.HK` ⇒ `cn`, anything else ⇒ `us`. A wrong-session ticker makes
  the pool build fail hard (holdings coverage must never silently shrink).
- **Soft cap ~10 per market** (both files currently hold 10). Core tickers are
  analyzed **every slot**, so each addition costs a daily ticker deep-search +
  paired analyses; the fan-out and run budgets absorb small growth but quota
  does not.
- A missing core file is only a warning (empty core); a malformed one is a
  hard failure. Dropped tickers simply stop being collected next slot — no
  scheduler surgery needed (design D4/D5).

## 3. Schedule install (launchd)

Preview what will fire, then install:

```bash
.venv/bin/python -m pipeline.install_schedule --print-schedule
.venv/bin/python -m pipeline.install_schedule
```

The installer writes three plists to `~/Library/LaunchAgents`
(`com.tradingagents.pipeline.cn`, `.us`, `.watchdog`) and **never runs
`launchctl` itself** — it prints the load commands for you to run:

```bash
launchctl load ~/Library/LaunchAgents/com.tradingagents.pipeline.cn.plist
launchctl load ~/Library/LaunchAgents/com.tradingagents.pipeline.us.plist
launchctl load ~/Library/LaunchAgents/com.tradingagents.pipeline.watchdog.plist
```

What the fire times look like on this host (US Eastern —
`/etc/localtime` → `America/Indiana/Indianapolis`), from `--print-schedule`:

- `cn`: slot_time 08:30 Asia/Shanghai → host **19:30 and 20:30 the previous
  local evening** (both DST renderings are installed; the wrapper gate makes
  the extra one a no-op).
- `us`: slot_time 08:30 America/New_York → host **08:30**.
- watchdog: every 3600 s.

Each fire runs `pipeline.orchestrator slot`, which only proceeds within
slot_time ± 15 min **in the session timezone**, on session-local weekdays;
any other fire exits 0. **Slot dates are session-local**: the cn slot that
fires Sunday evening host-time runs Monday's cn slot. The hourly watchdog
notifies (once per session/day) if a weekday slot has not started by
slot_time + 1 h. Changing `TRADINGAGENTS_SLOT_TIME_CN/US` requires re-running
the installer — plists and gate are both generated from config.

### 3a. Schedule install on the Windows server (WSL)

Since 2026-10-15 production runs on the Windows server's WSL distro
(`Ubuntu-24.04`, checkout `/mnt/d/Projects/TradingAgents`). Under WSL the
installer defaults to `--target windows-tasks`: WSL only runs while something
starts it, so Windows Task Scheduler is the trigger. From a WSL shell in the
repo root:

```bash
.venv/bin/python -m pipeline.install_schedule --print-schedule
.venv/bin/python -m pipeline.install_schedule
```

It writes `pipeline.{cn,us,watchdog}.xml` — plus `pipeline.us-execution.xml`
when `TRADINGAGENTS_EXECUTION_TIME_US` is set — (UTF-16, as `schtasks` requires) to
`~/.tradingagents/windows-tasks/` and prints the registration commands, which
it never runs itself:

```bash
schtasks.exe /Create /TN '\TradingAgents\pipeline.cn' /XML "$(wslpath -w ~/.tradingagents/windows-tasks/pipeline.cn.xml)" /F
```

On this host (`Asia/Shanghai`, which the Windows timezone must match —
`tzutil.exe /g` shows `China Standard Time`):

- `cn`: **08:30**.
- `us`: `.env` sets `TRADINGAGENTS_SLOT_TIME_US=05:30` (New York), so
  **17:30 and 18:30** (EDT / EST renderings; the wrapper gate no-ops the
  wrong one). The default 08:30 would give 20:30 and 21:30.
- `us-execution`: `.env` sets `TRADINGAGENTS_EXECUTION_TIME_US=09:45` (New
  York), so **21:45 and 22:45**. The 05:30 us slot records step 7 as
  `skipped — deferred to the execution task`; this task runs
  `orchestrator execute`, which first runs a full `execution_adapter
  refresh` (re-submitting yesterday's unfilled closes with fresh quotes —
  settle's pre-market refresh skips that duty) and then submits in the
  finished slot once IEX quotes are fresh. Alpaca's default IEX feed has no quotes before ~09:20 New York,
  so an inline step 7 at ~07:00 skipped every order as `stale-quote`
  (specs/orchestrator.md "Deferred us execution"). If the slot is still
  running or never ran, execute skips and notifies; the watchdog alerts once
  if step 7 is still deferred (or the slot is stuck re-opened) at 10:45. Manual run:
  `.venv/bin/python -m pipeline.orchestrator execute --now [--date YYYY-MM-DD]`.
  If an execute was killed (sleep, shutdown, `wsl --shutdown`), its lock
  `~/.tradingagents/locks/us-<date>.lock` stays for up to 12 h and
  `execute --now` exits 1 naming it: confirm no `pipeline.orchestrator
  execute` process is alive, delete the lock, and run `execute --now` again
  (S4 dedupe keeps the re-run from double-submitting).
- watchdog: hourly on the hour.

Run the installer from a login shell (`ssh dev`, or `bash -l`). A non-login
shell has no `~/.local/bin` on PATH, so the installer warns `'claude' not
found` and bakes a PATH under which every scheduled collection fails.

Each task runs `conhost.exe --headless wsl.exe … /bin/sh -c "<job>"`, so no
console window appears, and appends to
`~/.tradingagents/scheduler.<job>.{out,err}.log`. Tasks run only while the
Windows user `Zzz` is logged on (a locked screen is fine) and wake the machine
from sleep. Notifications (failures, the watchdog's missed-slot alert, the
slot summary) appear as Windows toasts. They need WSL→Windows interop, and on
this systemd distro that only survives boots because of
`/etc/binfmt.d/WSLInterop.conf` (`:WSLInterop:M::MZ::/init:PF`; see
microsoft/WSL#8843). Without it, every `.exe` fails with "Exec format error"
and notifications degrade to log-only.

Toasts only reach someone sitting at the server. To also receive every
notification in Lark/Feishu, add a custom bot to a group (group settings →
Bots → Add bot → Custom bot), turn on **signature verification**, and put
both values in `.env` — they are credentials, never commit or paste them
elsewhere:

```bash
TRADINGAGENTS_LARK_WEBHOOK_URL=https://open.feishu.cn/open-apis/bot/v2/hook/<token>
TRADINGAGENTS_LARK_WEBHOOK_SECRET=<signing secret>
```

Write the values unquoted, with no trailing comment. Every job reads `.env`
at start, so no re-install is needed. A Lark failure (bad token, `code 19021`
sign mismatch, network) is logged as `lark notifier failed (...)` in
`scheduler.<job>.err.log` and never affects the slot or the toast. A
malformed value (quoted, commented, `http://`, a secret without a URL)
disables only Lark: each job logs `Lark notifications disabled: …` and runs
on with toasts. If the bot uses keyword security instead, the keyword
`TradingAgents` matches every message (it is the first line).

Inspect or remove the tasks with:

```bash
schtasks.exe /Query /TN '\TradingAgents\pipeline.us' /V /FO LIST
schtasks.exe /Delete /TN '\TradingAgents\pipeline.us' /F
```

## 4. First manual slot

Run one slot by hand (no window gate) and watch it:

```bash
.venv/bin/python -m pipeline.orchestrator run --session us
.venv/bin/python -m pipeline.orchestrator run --session cn --date 2026-08-10
```

Recovery flags (mutually exclusive):

- `--only COMPONENT` — one component, by status-file name: `settle`,
  `macro_collector`, `macro_evaluator`, `pool_builder`, `ticker_collectors`,
  `ticker_evaluators`, `analysis_runner`, `execution_adapter`.
- `--from N` — resume from step N (0–7, same order as above).

Where to look:

| What | Path |
|---|---|
| Per-session status (rewritten after every state change) | `~/.tradingagents/pipeline_status.<session>.json` |
| Orchestrator log (size-rotated; also trade notifications' `reconcile-stale` / `reconcile-recovered` lines) | `~/.tradingagents/orchestrator.log` |
| launchd stdout/stderr | `~/.tradingagents/launchd.<session>.{out,err}.log` (+ `launchd.watchdog.*`) |
| Windows-task stdout/stderr (WSL server) | `~/.tradingagents/scheduler.<session>.{out,err}.log` (+ `scheduler.watchdog.*`) |
| Component logs | `~/.tradingagents/collector.log`, `analysis_runner.log`, `execution_adapter.log` |
| Slot lock (double-fire dedupe) | `~/.tradingagents/locks/<session>-<date>.lock` |
| Outputs | `macro_briefs/`, `ticker_briefs/`, `pools/`, `ledger/` under `~/.tradingagents/` |

Web UI (localhost-only, no auth — see [`specs/webui-pages.md`](specs/webui-pages.md)):

```bash
.venv/bin/uvicorn webui.server:app --port 8321
```

On the Windows server, set `TRADINGAGENTS_WEBUI_PORT=8321` in `.env` and
re-run the installer: it adds `\TradingAgents\pipeline.webui`, which keeps
the server up on `127.0.0.1` (re-fired every 10 min; a running instance is
left alone; logs in `scheduler.webui.{out,err}.log`). It is never bound to
a network interface — view it from another machine through an SSH tunnel:

```bash
ssh -N -L 8321:localhost:8321 dev   # then open http://localhost:8321 locally
```

Open http://127.0.0.1:8321. Pipeline pages: **status banner** (per-component
red/green for both sessions; a session goes red if no slot started by
slot_time + 1 h), **pool view** (all four lists, gate verdicts, a
`carried_forward` warning badge), **briefs view** (macro + ticker briefs with
eval verdicts and flagged claims), **A/B aggregates** (computed on demand from
the ledger, never persisted), **decisions & orders** (decision rows joined
with order state and outcomes), **决策漏斗** (decision funnel: where every
considered ticker stopped and why, per slot, plus cross-date statistics and a
CSV export — specs/decision-funnel.md). Its only two write actions: a manual analysis
trigger (`trigger: manual` — never auto-executed) and the `EXECUTION_HALT`
toggle.

**Read-only viewing over Tailscale** (phone / another machine, no SSH;
decision-funnel R5). The tailnet URL can read every page but every write is
refused (403), and Tailscale **Funnel** (public internet) traffic is refused
outright — never run `tailscale funnel` for this port. One-time setup:

1. Tailscale admin console → DNS: MagicDNS on, **HTTPS Certificates
   enabled** (serve needs them).
2. Add the server's tailnet name to the Host allowlist in `.env` (plain
   hostname only — wildcards/ports are ignored):
   `TRADINGAGENTS_WEBUI_ALLOWED_HOSTS=desktop-p5u8dva.tailc36a4b.ts.net`,
   then restart the webui (it reads the value at start): stop the running
   `uvicorn webui.server:app` process; the `pipeline.webui` task starts it
   again within 10 minutes (or run the task by hand).
3. On the Windows host (PowerShell, or from WSL via
   `"/mnt/c/Program Files/Tailscale/tailscale.exe"`):
   `tailscale serve --bg 8321` — proxies `https://desktop-p5u8dva.tailc36a4b.ts.net`
   to `127.0.0.1:8321` (WSL localhost forwarding). Check with
   `tailscale serve status`; remove with `tailscale serve reset`.
4. Open `https://desktop-p5u8dva.tailc36a4b.ts.net/pipeline.html` on a device
   in the tailnet: the header shows **只读** and the halt toggle and manual
   trigger are hidden. Change state only through the SSH tunnel
   (`http://localhost:8321`) or `touch ~/.tradingagents/EXECUTION_HALT`.

Every device that can reach this node in the tailnet can read the pages
(positions, decisions, briefs) — keep the tailnet ACLs to your own devices.

## 5. Dry-run ramp to paper execution

Execution is **off by default**: `execution_enabled=false`
(env `TRADINGAGENTS_EXECUTION_ENABLED`). The adapter still runs every us slot
and appends the orders it *would* place to `ledger/orders.jsonl` with
`dry_run: true` — so you review real order construction risk-free.

Quality checklist before flipping the switch (review over ≥ 1–2 weeks of
dry-run slots, in the webui decisions/orders and briefs pages):

- **plan_valid rate**: invalid TradePlans should be rare; a high invalid rate
  means the trader prompt or levels are broken — fix before executing.
- **Eval verdicts**: macro/ticker evals mostly `pass`/`warn`; recurring `fail`
  means collection quality problems (see §8) — `fail` rows never execute.
- **Trigger volume**: catalyst triggers per slot should be a handful, not the
  whole pool; a flood means the 7.0 threshold is too low for current briefs.
- **Order reasonableness**: dry-run qty/limit/stop/target consistent with the
  caps (per-order ≤ 15% equity, risk ≈ 1%/trade); no perverse sizes.

Enable (the env must be visible to the process running the slot — export it
in your shell for manual runs; for launchd jobs, `launchctl setenv
TRADINGAGENTS_EXECUTION_ENABLED true` and reload the jobs):

```bash
export TRADINGAGENTS_EXECUTION_ENABLED=true
```

Controls and guarantees:

- **Kill switch**: `touch ~/.tradingagents/EXECUTION_HALT` (or the webui
  toggle) ⇒ dry-run behavior; checked at startup **and** before every
  individual submission, so a mid-slot halt stops the remaining queue.
  Remove the file to resume.
- **Paper-only, fail-closed**: endpoint pinned to
  `https://paper-api.alpaca.markets` (the only endpoint literal in the
  codebase); both entrypoints fetch the account first and refuse to run unless
  the account number starts with `PA`. Live trading is a structural non-goal.
- Scope: us session only, `brief` arm only, BUY/SELL of longs only (no short
  opening), one entry per ticker/day, market-state guards (calendar, halt,
  quote age ≤ 15 min) skip rather than submit on any doubt.
- Manual-trigger records never auto-execute; the only manual path is
  `python -m pipeline.execution_adapter submit --run-id <id> --execute`
  (execution_enabled, the halt file, and every guard still apply).
  `submit --dry-run` forces dry-run regardless of config.

## 6. A/B campaign (feeds vs brief)

Pairing runs automatically once slots are scheduled — defaults (analysis
runner, env-overridable): `ab_pairing=paired` (`TRADINGAGENTS_AB_PAIRING`,
`off|paired`), 3 rotating core pairs per slot
(`TRADINGAGENTS_AB_CORE_PAIRS_PER_SLOT`) + every catalyst-triggered ticker,
budget `max_runs_per_slot=30` (`TRADINGAGENTS_MAX_RUNS_PER_SLOT`), preset
recorded per row (`--preset` / `TRADINGAGENTS_ANALYSIS_PRESET`). Only the
brief arm executes; feeds is shadow. Analysis jobs default to
`analysis_job_concurrency=2` (`TRADINGAGENTS_ANALYSIS_JOB_CONCURRENCY`): this
changes peak analysis load from one to two children, but does not change the
selected runs or theoretical total model spend. Arms within one ticker job
remain sequential, and ledger rows are written immediately.

Campaign discipline (design-doc A/B protocol + ledger contract caveats):

- **Read no conclusions before ≥ 100 pairs**, where a pair counts
  deduplicated `(date, session, ticker)` (latest complete attempt only) —
  roughly **2–4 weeks** at the default cadence across both slots.
- Read aggregates in the webui A/B page **with the caveats it renders**:
  catalyst-triggered pairs are a *conditional* comparison (selection decided
  by the brief arm's catalyst score — only core-rotation pairs approximate an
  unconditional one); same-ticker daily rows are not independent (see the
  per-ticker clustered / per-date stratified views); use eval-weighted
  variants (excluding `fail`-brief rows) alongside the raw ones; fills, not
  submissions, where execution matters. This is sequential monitoring, not a
  one-shot significance test.
- **Early stop**: brief eval fail-rate > 20% or anomalous direction
  disagreement ⇒ pause the campaign, fix collection quality (prompts,
  backend), and **restart the pair count** — don't average bad briefs in.
- **Decision tree after ≥ 100 pairs**:
  1. Brief arm no worse (direction agreement sane, hit-rate/excess return not
     inferior, plan quality comparable) → keep brief as the executing arm at
     near-zero info cost; move on to alpha attribution / backend comparison.
  2. Brief worse only in the unweighted view but fine eval-weighted → the
     collector is the problem: improve collection, resume the count.
  3. Brief genuinely worse → keep feeds as the information source; the brief
     subsystem stays as a shadow until collection improves.
- **One axis at a time**: an info-source A/B fixes the LLM preset; a backend
  comparison fixes the info source. Never tune both mid-campaign.

## 7. Threshold tuning

Strategy knobs, their verified defaults, and where they live. Change **one
axis at a time**, and let ≥ 2 weeks of slots accumulate before judging.

| Knob | Default | Override |
|---|---|---|
| Analysis trigger (`catalyst_score ≥`) | 7.0 | `TRADINGAGENTS_TRIGGER_THRESHOLD` |
| Post-catalyst follow-up (sessions after the catalyst window a followed name keeps a brief-arm run, whatever its score) | 0 (off) | `TRADINGAGENTS_POST_CATALYST_SESSIONS` (specs/analysis-runner.md "Trigger rules"); step 5 evaluates those briefs too, so each follow-up adds one evaluation |
| Pool entry / exit score | 6.0 / 4.0 | code default (`pool_builder.LifecycleRules`) — no env |
| Bollinger gate | 20-day window, 2.0σ, daily close ≤ upper band × 1.02, ≥ 60 daily bars (weekly leg effectively needs ~100) | code defaults (`pool_builder.GateRules`) |
| Liquidity floor (20d avg dollar volume) | us $20M / cn 100M (listing currency) | `TRADINGAGENTS_MIN_AVG_DOLLAR_VOLUME_US` / `_CN` |
| Volume confirmation (5d/20d ratio, else demote to watch) | 1.2 | `TRADINGAGENTS_VOLUME_CONFIRM_RATIO` |
| Plan sizing risk | `risk_pct` ~1%, validator bounds 0.1–2.0 | validator constant (ledger contract) |
| Adapter caps | per-order 15% equity, gross 100%, total risk 5%, ≤ 10 positions, ≤ 10 orders/slot, ≤ 2 tranches, ≥ 3 days apart, per-ticker 20%, pyramid-up only | code defaults (`execution_adapter.AdapterSettings`) — no env |
| Backend roles (D20) | collect=`claude` on `claude-sonnet-5-5`/`medium`, eval=`claude` on `claude-opus-5-5`/`medium` | `TRADINGAGENTS_COLLECT_BACKEND` / `TRADINGAGENTS_EVAL_BACKEND`; `TRADINGAGENTS_CLAUDE_{COLLECT,EVAL}_{MODEL,EFFORT}` (roles must not share a model; per-run `--backend` overrides) |

Raising the trigger threshold cuts quota spend and sample size; lowering it
floods slots (the 30-run budget then drops catalyst runs). Entry/exit
hysteresis (6.0 in / 4.0 out) is deliberately asymmetric — enter fast, exit
slow; narrow it and the opportunity layer churns.

**Judge threshold changes on the decision funnel** (specs/decision-funnel.md).
Each slot writes `~/.tradingagents/funnel/<session>/<date>.json`, which records
where every considered ticker stopped and why: `stop.code` (e.g.
`below-threshold`, `watch`, `stale-quote`) and per-stage `provenance`
(`recorded` / `reconstructed` / `unknown`). The orchestrator builds it at slot
end and again after the us execute job; a build failure is only a `warn` on
the `funnel` component. To rebuild by hand:

```bash
.venv/bin/python -m pipeline.funnel build --session us --date 2026-10-26
.venv/bin/python -m pipeline.funnel backfill --since 2026-10-14   # every slot with inputs
```

**Analysis LLM routing and cost** (specs/llm-cost.md). `TRADINGAGENTS_LLM_ROUTING=claude-first`
runs each analysis on Claude (quick roles `claude-haiku-5-5` effort low,
judges `claude-opus-5-5` effort medium) while this calendar month's (UTC)
Anthropic spend is below `TRADINGAGENTS_ANTHROPIC_MONTHLY_BUDGET_USD` (190),
then on DeepSeek (`deepseek-v4-pro` / `deepseek-flash`, quick role without
thinking). `claude` / `deepseek` pin one profile; unset keeps the legacy
single-provider env. Every run's tokens and cost land in
`~/.tradingagents/llm_usage.jsonl`; the end-of-slot notification shows the
slot's LLM cost and the month's Anthropic spend. If Anthropic answers
"credit balance is too low" or "You have reached your specified API usage
limits" (the console's own spend limit), the runner writes
`~/.tradingagents/llm_budget/<YYYY-MM>.exhausted` and reruns that run on
the next rung — delete the marker to go back to Claude after topping up or
raising the console limit (otherwise Claude stays off until the next UTC
month). `python -m pipeline.llm_budget status` shows the marker's reason.
Run-volume cuts (same spec, R6): `TRADINGAGENTS_CORE_ANALYSIS_SESSIONS=us`
makes cn slots catalyst-only (core tickers carry funnel code
`core-session-off`); `TRADINGAGENTS_CORE_SKIP_UNCHANGED=on` skips a core
ticker whose last HOLD is ≤ 4 trading days old when nothing changed (no
position, no catalyst ≥ trigger, and no price move since that HOLD: no
session ≥ 5 %, total < 8 %) — funnel code `core-unchanged`; every core
ticker still gets a full run at least weekly. A HOLD given while the position
state was `UNKNOWN` (ledger `position_unknown`) never counts, so the slot after
a missing or stale positions snapshot runs those names. Unknown price data (a
yfinance failure, a stale tape, a gap, a split) runs the ticker, so a
data outage or a holiday raises core run volume. A session outside
`TRADINGAGENTS_CORE_ANALYSIS_SESSIONS` also collects and evaluates no core
briefs (R8). The Claude CLI steps (collection, evaluation) bill the same
Anthropic key and count toward the same monthly budget; once it is spent
they run on DeepSeek Flash through DeepSeek's Anthropic-compatible endpoint
(R7). `claude_usage.jsonl` lines carry `billing` and `billed_usd`.

## 7a. Trade notifications (separate Lark group)

Trades go to their own Lark group (specs/trade-notifications.md); the
existing bot keeps the ops messages. Setup, once:

1. In Lark create a group, add a **custom bot** with signature verification,
   and put its webhook and secret in `.env`:
   `TRADINGAGENTS_LARK_TRADES_WEBHOOK_URL=…` and
   `TRADINGAGENTS_LARK_TRADES_WEBHOOK_SECRET=…`.
2. Re-run the schedule installer, which now also generates
   `pipeline.trade-monitor.xml` (always-on listener), and register that one
   task from an **elevated** Windows PowerShell (re-registering tasks from
   WSL is refused: "Access is denied"):
   `schtasks /Create /TN "\TradingAgents\pipeline.trade-monitor" /XML <path> /F`.

The listener sends each order placed, fill, stop/target exit (with P&L) and
cancel/expiry/reject within seconds; the hourly watchdog re-sends anything
it missed and, after 16:15 ET on trading days, the daily report. It only
reads the paper account. Check it: `~/.tradingagents/scheduler.trade-monitor.err.log`.

Every broker read has a 10 s connect / 30 s read timeout, and a read that
timed out or could not connect is sent once more after 2 s (`broker read
failed (ReadTimeout) — sending it once more`); nothing that writes is ever
resent (specs/trade-notifications.md T7). A single failed hourly or
listener reconcile is only a warning line. When the last **successful**
reconcile is more than 30 minutes old (two listener periods) — the broker
will not build, a reconcile keeps failing, or a batch stays incomplete —
one ERROR line `trade notifications: reconciliation stale — last successful
reconcile … (N min ago); latest attempt: <cause>` goes to the err log of
whichever job noticed it (watchdog or listener) and one `trade_notify |
reconcile-stale` line to `orchestrator.log`; the marker
`~/.tradingagents/trade_notify/reconcile_stale` holds it until a fresh
reconcile logs `reconciliation recovered` / `reconcile-recovered` once.
Nothing is sent to Lark for it. While it lasts, missed fills are not
reported: check the broker keys, the network and the listener task.

The trades group also gets one **research digest** per slot (cn and us,
right after the end-of-slot summary), in Chinese: positions and planned
orders, the macro read, and every ticker grouped as analysed (the action in
plain words), blocked, triggered but not analysed, or not triggered (with
the reason)
(specs/research-digest.md). It is built from the slot's files plus one
small summary call (Haiku, ≈ $0.002) and sent once per slot day, only by a
full slot run (never by
`--only`). Where a missing one shows up: the slot's own attempt logs to
`scheduler.<session>.err.log` and the hourly retry to
`scheduler.watchdog.err.log`. Both run the same build-and-send path, so
either log can show any of these lines:

- `research digest for <session> <date> not sent` — a local failure; the
  digest stays pending and is retried.
- `research digest not queued within 90s — the hourly watchdog retries it`
  / `research digest not started` — slot end only; retried.
- `research digest not marked pending … — sending without a retry` — slot
  end only; sent at once, but not retried if that send fails.
- `research digest failed` — slot end only (the module could not load);
  **not retried**: re-run the slot once fixed.
- `research digest: macro brief unreadable` / `research digest: skipped a
  malformed funnel row` — that line or row only; the digest still goes out.
- `research digest: earnings discovery unavailable` — the 财报发现 lines only
  (§7e); the digest still goes out.
- `research digest: Chinese summaries unavailable` — the one small model
  call failed or timed out (45 s); the digest goes out without the 要点 /
  per-name summary lines.
- `research digest: fills unavailable` / `research digest: entry date
  unknown for <T>` / `research digest: closes for <T> unavailable` — the
  跑输 SPY check (a Hold-rated held name) could not read the account's fills,
  replay a held name's entry (its position predates the year of fills read,
  or a fill is missing), or read a price series; that name (or every name,
  for fills or SPY) gets no 跑输 SPY line this slot, the rest of the digest
  is unchanged.
- `research digest: lag check budget spent — <T…> not checked` — the
  跑输 SPY check's 30 s budget (fills, SPY and the names together) ran out;
  no 跑输 SPY line this slot. `research digest: lag check capped at 5 names —
  <T…> not checked` — more than five held Hold-rated names could get the
  line; the rest are named. `research digest: lag check failed` — an
  unexpected error in the check; no 跑输 SPY line this slot.
- `research digest: fills read truncated at <n>` — the account has more
  fills in a year than the reader's page cap (5,000); no 跑输 SPY line rather
  than an entry replayed from an incomplete read.
- `research digest retry failed` — watchdog only.
- `research digest for <session> <date> dropped: not queued within 3 days`
  — watchdog only; given up.
- `trade notification research:<session>:<date> not sent` (Lark refused it,
  it stays queued) / `… dropped after 10 failed sends` (given up).

`scheduler.trade-monitor.err.log` (the listener flushes the same queue)
can show only the last pair.

## 7c. Daily review and data archive

After every US trading day the hourly watchdog starts the day's review
once the New York clock is past 17:00 (specs/daily-review.md), inline (its
log is `scheduler.watchdog.err.log`): it archives
the day under `/mnt/d/massive/stock/<category>/<YYYY-MM-DD>/` (override
`TRADINGAGENTS_ARCHIVE_DIR`) — macro and ticker briefs with their evals,
funnel snapshots, ledger decisions and orders, research digests, closes,
LLM usage, a read-only broker snapshot — and sends one Chinese review to
the Lark trades group: summary, issues with evidence, a strategy verdict
(需要优化 / 继续观察 / 暂不调整) and proposals. **It never changes the
strategy**: act on a proposal yourself. Copies land in
`reviews/<date>/review.md` and `review.json`. Marks:
`~/.tradingagents/daily_review/<date>.started|done` (a run stuck 2 h is
retried; a day left undone is still picked up up to 3 days later; a market
holiday is archived without a review). The review as queued is kept in
`<date>.queued.json`, so a retry re-archives that text without a second
model call — delete it to have `run --date D` write a fresh review. By hand: `python -m pipeline.daily_review run --date D`;
backfill the archive only: `python -m pipeline.daily_review archive --since D`.

SPY, the US benchmark, is read again once when Yahoo fails or returns an
unusable or partial history, then from Alpaca's split-only SIP daily bars
(the `.env` Alpaca keys; none → `no-keys`, the review goes on), then from
`~/.tradingagents/daily_review/benchmark/SPY.json` — the last complete read,
rewritten after each one (specs/daily-review.md R2). A message line
`⚠️ 基准 SPY 行情来自…，收盘截至 <date>` names the source, the newest close,
the sources not used and any gap left (`ℹ️` when only Yahoo's second read
was needed); `review.json` has the same under `price_reads.benchmark`. The
gap is `gap:<date>` (a session with no close; NYSE holidays are not gaps),
`short:<date>` (under 20 closes, from that date), `stale:<date>` or
`day-missing`. After a one-off market closure, expect `gap:` for about two
months if Alpaca cannot confirm it. The
cache never stands in for a close it does not hold: after its last date the
day's move (unless the quote fills it) and the excess stay empty. Deleting
the cache file is safe — the next complete read writes it again.

The message keeps three things apart: the model's reading of the directional
scoreboard (never trade profit); `今日 Trader/PM`, what each side said in the
day's scheduled US brief runs before any gate; and `已平仓纸面交易`, the gross
win rate and average winner of the closed paper trades. `暂无可统计的交易`
means no data, not a 0 % win rate. That line is as of the latest settlement
(the start of a slot): a trade that exited today usually appears the next day.

## 7d. Offline replay comparison (research only)

Compares entry filters on the recorded US BUY plans (specs/daily-review.md
R4). It reads the ledger and the ticker briefs, uses no network and writes
nothing; nothing in the pipeline reads its output.

```bash
.venv/bin/python -m devtools.strategy_replay --until 2026-12-16 --cost-bps 10
```

`--split D` sets the first date of the later period (default: the closed
trades' median date), `--json` prints the report as JSON, and `--ledger-dir` /
`--ticker-brief-dir` point it at a copy.

`--until D` reads only rows decided or settled by the end of D (UTC), so a
later rerun of an old slot does not change the statistics. They repeat as long
as the older ledger rows are unchanged, nothing is written with an earlier
date, and the ticker briefs are still there unmodified. The printed SHA-256
values cover the whole ledger files: they change as the ledger grows, even when
the `--until` statistics stay the same. To repeat a run exactly, SHA-256
included, keep a copy of the ledger and the briefs.

Read the report in this order:

1. `states`: only `closed` replays are in the rates; unfilled, ambiguous,
   open, closed-market and missing ones are counted there and nowhere else.
2. `closed_by_brief`: `unverified` briefs (missing or changed since the run)
   are only in `all`; runs that read no brief have their own row,
   `no_brief_reference`.
3. A filter is worth a closer look only if it holds before and from the split
   date, and in both `any_eval` and `without_missing_eval`.

It replays each plan alone on daily bars, without portfolio caps, and one
ticker's consecutive plans overlap. Never change a gate from it alone.

## 7e. US earnings discovery (research only)

specs/earnings-discovery.md. After the scheduled us morning slot, a second
candidate pool is updated from the Yahoo earnings calendar, SEC 8-K item 2.02
filings and the macro briefs, and a few lines are added to the us research
digest. It places no order, changes no pool and calls no model.

- On by default when `TRADINGAGENTS_SEC_USER_AGENT` is set; off with
  `TRADINGAGENTS_US_EARNINGS_DISCOVERY=off`. Prices need the Alpaca keys;
  without them the follow-up is marked failed and the list is still kept.
- Only `orchestrator slot --session us` runs it (not `run` or `execute`). It
  adds at most 120 s between the slot's end and the digest.
- Preview with real sources, no model and no message (run from the repo root;
  keys and the SEC agent are read from its `.env`):

      .venv/bin/python -m pipeline.earnings_discovery --state-dir /tmp/ed-preview

- `†` / `时点未知按申报次日 N 条`: no release-time evidence, so D1 is the session
  after the filing date and may be later than the real reaction. The EDGAR
  acceptance lookup is retried on later runs and corrects it.
- `行情 … priced/requested` shows whenever a name is not priced: 正常 (up to
  10 % have no bars), 缺数据 (more than that), 不完整 or 失败 (request outage,
  rate limit or auth refusal).
- A same-day rerun that reads any source worse than before keeps the earlier
  snapshot and report.
- Full list: `<state_dir>/earnings_discovery/snapshots/<date>.json`. ★ in the
  digest marks a breakout for review; it is not a buy signal.
- `来源` shows each source. `SEC 缺 …` lists filing dates without a complete
  read made after the day ended: retried for 7 days, then shown as a gap while
  their filings would still be listed. Today is re-read later, not a gap. A
  `本次运行未完成` line means discovery had not finished when the digest was
  built.
- `旧池`: the trading pool compared is an earlier day's; check the pool builder.
- While the us slot runs discovery it holds that day's digest claim, so the
  hourly watchdog leaves the digest to it (`claimed`/`sent by the watchdog` log
  lines are informational).
- An unreadable `pool.json` stops the run and is left untouched: move it aside
  to start a new pool (the dated snapshots keep the old lists).

## 7b. LLM provider ladder (Claude → OpenAI → DeepSeek)

With `TRADINGAGENTS_LLM_ROUTING=ladder` (specs/llm-provider-ladder.md) the
pipeline spends Anthropic credits first (budget $190 per UTC month), then
OpenAI, then DeepSeek. The OpenAI API key cannot read the account balance,
so **confirm it once a month** from the OpenAI console before the rung is
used; until then it is skipped (Lark: "OpenAI balance unconfirmed"):

```bash
.venv/bin/python -m pipeline.llm_budget confirm openai 71   # USD left this month
.venv/bin/python -m pipeline.llm_budget status
```

Spend recorded after the confirmation is deducted; the rung stops $5
before zero (`TRADINGAGENTS_OPENAI_BALANCE_MARGIN_USD`), and OpenAI's own
`insufficient_quota` error writes `llm_budget/openai/<YYYY-MM>.exhausted`
(delete it after a top-up, then confirm again). Collection and evaluation
on this rung run `codex exec` hermetically on the API key
(`~/.tradingagents/codex_home`, never `~/.codex`), launching codex's
native binary directly (found behind the npm `codex` launcher, so a
timeout kills it). The scheduled jobs' PATH must find `codex` — without
it the CLI steps skip to DeepSeek. On the Windows server this is a
symlink in a directory the tasks' PATH already has (re-registering the
tasks needs an elevated Windows shell):
`ln -s ~/.nvm/versions/node/<version>/bin/codex ~/.local/bin/codex`
(re-point it after an nvm Node upgrade).

## 7f. Subscription-exit experiment (no Claude; analysis on the PAID DeepSeek API, the ChatGPT subscription covers the codex CLI only)

`TRADINGAGENTS_LLM_ROUTING=subscription-exit` (specs/llm-subscription-exit.md)
is an **experimental, opt-in** route: analysis on the DeepSeek profile only
(billed to `DEEPSEEK_API_KEY` — also for a direct `python -m pipeline.run_one`),
and every CLI step (collectors, pool nomination, evaluator, daily review,
digest, influencer extraction) on native `codex exec` under your own
ChatGPT login, pinned to `gpt-6.1-terra` / `medium`, `--ephemeral`,
read-only, live web search, no shell. Nothing falls back to Claude or to an
API key.

Before enabling it:

```bash
codex login            # interactively, choose "Sign in with ChatGPT"
codex login status     # must print exactly: Logged in using ChatGPT
grep -q DEEPSEEK_API_KEY .env && echo ok   # required — the slot fails closed without it
```

- Unset `TRADINGAGENTS_COLLECT_BACKEND` / `TRADINGAGENTS_EVAL_BACKEND` (or keep
  `claude`): `codex` there is refused in this mode (it would bypass the
  hermetic call).
- Usage lines read `billing: chatgpt-subscription`, `billed_usd: 0`; plan
  usage limits are not metered — a limit is an ordinary failure.
- New briefs/pools carry `generator: codex-chatgpt-deep-search`, evals
  `evaluator: codex-chatgpt:gpt-6.1-terra`.
- Extra gates in this mode only: ticker briefs must write tape figures as
  `(YYYY-MM-DD close 123.45, +1.23%) [price tape]` and match the tape; pool
  nominations must re-score every current non-core member (otherwise the
  pool carries forward).
- Collector and evaluator share one model (the independence warning names
  `gpt-6.1-terra`; expected).
- The ChatGPT login is re-checked before every codex call; switching codex to
  an API-key login mid-slot fails the next call (no fallback).
- Known limit: the calls run on your real codex home, and
  `--ignore-user-config --ephemeral` may not stop codex from loading a global
  `AGENTS.md` / `AGENTS.override.md` there. Every call therefore refuses
  (`SubscriptionExitError`, no process started) while the effective home —
  `$CODEX_HOME`, else `~/.codex` — contains either name (a symlink counts);
  an unreadable home fails closed too. The check only tests presence and never
  touches the files: move such a file out yourself, or point `CODEX_HOME` at a
  logged-in home without one, before the slot.
- `CODEX_HOME` (and `HOME`, when `CODEX_HOME` is unset) must be an absolute
  path as written: a relative path, `~/…` (not expanded) or surrounding
  whitespace is refused (`SubscriptionExitError`, no process started). An
  empty `CODEX_HOME` counts as unset (`~/.codex`). E.g.
  `export CODEX_HOME="$HOME/.codex-alt"` (the shell expands it), not
  `CODEX_HOME='~/.codex-alt'`.
- **Direct commands.** The orchestrator (`orchestrator run …`) and
  `python -m pipeline.run_one` load the repo `.env`, so the routing set there
  applies to them. Direct component commands — manual backfills and
  re-evaluations with `pipeline.macro_collector`, `pipeline.ticker_collector`,
  `pipeline.pool_builder`, `pipeline.evaluator`, `pipeline.analysis_runner`,
  etc. — do **not** read `.env`. When `TRADINGAGENTS_LLM_ROUTING` is absent
  from the process but `.env` sets `subscription-exit` (and
  `TRADINGAGENTS_SKIP_DOTENV` is unset), the collectors, pool builder,
  evaluator and analysis runner refuse before any work (exit 2; only that one
  key is read, nothing is imported or printed). A missing `.env` is the
  ordinary default; one that exists but cannot be read or is not valid
  UTF-8 makes them refuse too (exit 2, one line, no path or content). For
  the collectors, pool builder and evaluator, export
  `TRADINGAGENTS_LLM_ROUTING` to the route you intend, or set
  `TRADINGAGENTS_SKIP_DOTENV=1` only if the process is meant to ignore
  `.env`; either only gets past this guard and repairs nothing. For
  `pipeline.analysis_runner` the only remedy is to repair `.env` (readable,
  valid UTF-8): exporting the route or the skip would pass this guard only,
  while its later `tradingagents` import and `run_one` children still load
  that file. `pipeline.analysis_runner` is
  not itself a CLI step: it starts `run_one` children and passes them the
  route it resolved at startup (empty when unset), so a child never switches
  to a route from `.env` — not even one loaded into the runner itself later
  (importing `tradingagents` loads `.env`) or one the guard cannot parse.
  Other commands without the variable keep the default route. In the repo
  `.env` write the route as an unquoted exact line,
  `TRADINGAGENTS_LLM_ROUTING=subscription-exit` (no quotes, spaces or
  `export` prefix), so the guard and `run_one` read it; for direct runs
  `export` it in the same shell first and check it:

  ```bash
  export TRADINGAGENTS_LLM_ROUTING=subscription-exit
  python -c 'from pipeline.llm_routing import subscription_exit_active as a; print("subscription-exit" if a() else "NOT ACTIVE")'
  ```

  A direct `pipeline.analysis_runner` additionally needs `DEEPSEEK_API_KEY`
  **exported** in its environment: it checks right after reading its
  settings, before importing `tradingagents`, so a key in `.env` does not
  count (exit 1, nothing run or written). Provide it through your usual
  secret mechanism — never paste the key into docs or history, and do not
  `source .env` into the shell. The guards inspect only the route and this
  key; they are no secret boundary — the runner's later `tradingagents`
  import and its `run_one` children still load other `.env` values
  (setdefault: exported values win), so nothing guarantees production
  credentials stay out of the process. Unset the variables (or close the
  shell) afterwards so later manual commands take the default route again.
- **Isolated research trials (research only).** Run trials only as the
  direct component commands above, never with the orchestrator, the
  scheduled tasks, the execution adapter or any broker command. A separate
  state directory alone is **not** a safeguard: it hides the production
  `EXECUTION_HALT` marker, the order/position history and any operator
  overrides kept in `~/.tradingagents`, and it does not disable trading.
  Before any trial, in a subshell (so every variable is gone when it exits):
  export `TRADINGAGENTS_EXECUTION_ENABLED=false` and
  `TRADINGAGENTS_NOTIFICATIONS_ENABLED=false`, clear the optional upload
  (`MACRO_BRIEF_S3_URI=`), create a **new** private trial directory under
  `~/.tradingagents/research/` (never in the repo), and point every data
  path at fresh absolute paths under it:

  ```bash
  (
    set -eu
    T="$HOME/.tradingagents/research/subexit-$(date -u +%Y%m%dT%H%M%SZ)"
    case "$T" in /*) ;; *) echo "trial dir must be absolute" >&2; exit 1 ;; esac
    mkdir -p "$HOME/.tradingagents/research" && mkdir -m 700 "$T"   # fails if it exists
    export TRADINGAGENTS_EXECUTION_ENABLED=false TRADINGAGENTS_NOTIFICATIONS_ENABLED=false
    export MACRO_BRIEF_S3_URI=
    export TRADINGAGENTS_STATE_DIR="$T/state" TRADINGAGENTS_LEDGER_DIR="$T/ledger" \
           TRADINGAGENTS_POOL_DIR="$T/pools" TRADINGAGENTS_MACRO_BRIEF_DIR="$T/macro" \
           TRADINGAGENTS_TICKER_BRIEF_DIR="$T/tickers" TRADINGAGENTS_CACHE_DIR="$T/cache" \
           TRADINGAGENTS_CLAUDE_USAGE_LOG="$T/state/claude_usage.jsonl" \
           TRADINGAGENTS_OHLCV_FALLBACK_LOG="$T/state/ohlcv_fallback.jsonl" \
           TRADINGAGENTS_RESULTS_DIR="$T/logs" \
           TRADINGAGENTS_MEMORY_LOG_PATH="$T/memory/trading_memory.md"
    # run_one children override the last two per arm; set anyway so nothing
    # falls back to a production path from .env.
    export TRADINGAGENTS_LLM_ROUTING=subscription-exit
    # Only when testing pools: copy the core list, nothing else.
    # mkdir "$T/pools" && cp ~/.tradingagents/pools/core.us.yaml "$T/pools/"
    python -m pipeline.macro_collector --session us   # …then the other direct commands
  )
  ```

  Copy nothing else in: no broker state, orders/positions files or old
  ledgers. Do not `source .env` or export broker/notification credentials
  in that shell (see the caveat above on what `.env` still supplies).
- Rollback: restore the previous `TRADINGAGENTS_LLM_ROUTING` value (unset for
  the default, or e.g. `ladder`); nothing else changes.

## 8. Troubleshooting

**Missed slot.** The watchdog notifies once per session/day when a weekday
slot hasn't started by slot_time + 1 h; check
`~/.tradingagents/launchd.<session>.err.log` and `orchestrator.log`. A held
slot lock (`~/.tradingagents/locks/<session>-<date>.lock`) makes double fires
exit 0 — normal; locks older than 12 h are auto-broken with a warning. To
recover a missed slot: `orchestrator run --session <s> --date <d>` (or
`--from N` if it died mid-slot — the status file names the failed step).
No catch-up slot is run without explicit authorization.

**"⚠ analysis …: N/M runs failed".** Most analysis runs of a slot ended in
ERROR. The alert names the kinds: `API key refused` means a provider
answered 401 — the ladder already stepped down for that slot (Anthropic →
OpenAI → DeepSeek), but every rung refusing (or a fixed routing) leaves the
slot without decisions: fix the key in `.env`, then re-run the slot from
step 6 (`orchestrator run --session <s> --date <d> --from 6`, the session
and date the alert names) — `--from 6` also reaches step 7: inline it
submits, deferred it records the skip that re-arms the missed-execute
watchdog (`--only analysis_runner` would leave recovered plans unexecuted
with no signal). Past the us execution time, submit with
`orchestrator execute --now --date <d>` afterwards (without `--date` it
targets today's New York slot, not the recovered one). `credits
exhausted` / `timed out` point at the budget and the run timeout.

**"⚠ analysis …: repeated failures — SNDK 5 analysed slots in a row …".**
One ticker keeps failing while the rest of the slot works. `no usable market
data` means Yahoo's OHLCV for it is missing recent sessions (e.g. after a
split): set `TRADINGAGENTS_OHLCV_FALLBACK=alpaca` in `.env` so incomplete
Yahoo frames are re-read from Alpaca daily bars (specs/ohlcv-fallback.md),
and set `TRADINGAGENTS_OHLCV_FALLBACK_LOG` so every decision lands in that
JSON-lines file (`outcome` served / failed / not-newer, with the error in
`detail`); the daily review prints the day's as `行情兜底：…`. Other
causes: check that ticker's `error` in
`~/.tradingagents/funnel/<session>/<date>/analysis_runner.out.json`.

**BUY plans invalid with `reference data unusable`.** The plan check found no
price series it can trust (specs/ohlcv-fallback.md "Plan validator"); the
runner's log names the reason per ticker. On the first US session after a
market holiday this is expected for every ticker: the check has no exchange
calendar, so it cannot tell the holiday from a missing session.

**Component failure ≠ slot failure.** Every component failure/timeout is
recorded in the status file and the slot continues, degrading per D12:
macro eval `fail` ⇒ runs forced to feeds + flagged (no auto-execution);
ticker eval `fail` ⇒ auto-trigger suppressed, core runs proceed with the
brief withheld; eval `missing` ⇒ proceed flagged, execution blocked unless
`TRADINGAGENTS_EXECUTE_ON_MISSING_EVAL`. Pool nomination failure degrades to
a **carried-forward pool** (webui badge), and a pool older than
`pool_max_staleness_days` (3) drops the opportunity layer — the ticker
collector falls back to core-only.

**Exit codes** (verified constants):

- macro_collector: 0 ok/already-collected, 1 any failure, 130 interrupted.
- ticker_collector: 0 ok, 1 failure or all tickers failed, 3 no tickers to
  collect (broken pool/core config), 130 interrupted.
- evaluator: 0 completed **regardless of verdict** (or skipped — hash match),
  1 unreadable input, 2 argparse usage, 3 backend failure (CLI failed or JSON
  invalid twice), 4 structural refusal — the *brief* violates its contract,
  i.e. a collector bug, not an evaluation result.
- analysis_runner: 0 slot ran (per-run failures become `decision: "ERROR"`
  rows), 1 hard failure, 2 usage, 130 interrupted.
- pool_builder: non-zero only on hard failures (unreadable core, contract or
  write errors); nomination trouble is the exit-0 carried-forward path.

**Eval `fail` verdicts.** Open the brief in the webui briefs page and read the
flagged claims. Verdicts are revision-bound (`brief_sha256`): re-collecting a
brief invalidates its old eval, and re-evaluation happens automatically next
slot (or manually: `python -m pipeline.evaluator <brief-path>`; `--force` to
override a hash match). Under the subscription-exit experiment, export the
routing in the shell first (§7f "Direct commands") — the evaluator does not
read `.env`.

**Subscription quota exhaustion.** Under D20 collection *and* evals burn
the Claude quota (D19 had moved collection to Codex after Claude's monthly
cap was hit once). Watch `~/.tradingagents/claude_usage.jsonl` (one line per
call: component, model, effort, `outcome` ok/error, tokens, `total_cost_usd`)
for the trend — a run of `error` lines is the earliest sign of a limit.
Symptoms: evaluator exit 3 / collector exit 1 with a backend CLI error.
Options: wait it out and backfill with `--date` (collectors skip
already-collected dates; `--force` to redo); move collection back to Codex
with `TRADINGAGENTS_COLLECT_BACKEND=codex`; or lower
`TRADINGAGENTS_CLAUDE_COLLECT_EFFORT` / `TRADINGAGENTS_CLAUDE_EVAL_EFFORT`.

**Stale briefs.** The webui banner flags sessions with no slot by
slot_time + 1 h. Backfill any gap with
`python -m pipeline.macro_collector --session <s> --date <d>` (and the
ticker collector likewise, `--tickers CSV` for a subset). Same-day rewrites
archive the displaced revision (`archive/<name>.<generated_at>`), so ledger
hashes keep resolving. Under the subscription-exit experiment, export the
routing in the shell first (§7f "Direct commands") — the collectors do not
read `.env`.

**Timezone notes.** Slot dates and weekday gates resolve in the **session**
timezone, never host time: the cn slot for Monday fires Sunday evening
host-local, and its files are dated Monday. The us watchdog deadline is
09:30 America/New_York. When backfilling, `--date` means the session-local
calendar date.
