# Spec: Decision funnel (per-slot exclusion record + webui page)

**Builder**: Claude Code · **Status**: P1 implemented (2026-10-25; user
signed off the plan), P2 implemented (2026-10-27), P3 implemented (2026-10-29) · Contracts: new `funnel` event (model:
`pipeline/contracts/funnel.py`) + snapshot schemas (this spec);
reads pool, brief/eval, ledger and orders contracts unchanged.

## Why

Every slot narrows a universe of candidates down to a handful of orders, but
most exclusion reasons are lost: they go to component stdout/stderr or the
logger, which the orchestrator discards after computing the status line. The
user wants to see, per slot, **where each ticker dropped out and why**, and
to keep that record for later strategy validation (threshold and filter
studies).

## Gaps this closes (verified on disk 2026-10-25)

| Stage | Today on disk | Lost today |
|---|---|---|
| Pool | core/opportunity/watch/removed, scores, `gate` | dropped nominees (e.g. MOH us 2026-10-23, score 3.5); new entrants cut by the opportunity cap or the watch cap; wrong-session/duplicate nominees; **which gate rule fired** (a fetch error and a structural fail are indistinguishable); nomination-failure reason |
| Collect | `collector.log` written/failed | failure reason; watch tickers are never collected (implicit); opportunity layer dropped on a stale pool |
| Evaluate | eval verdict + flagged claims | opportunity briefs skipped below the trigger threshold (counts only) |
| Trigger | — | **opportunity tickers not triggered** (no score / eval fail / brief `catalyst_score` < 7.0, not even logged); budget-guard drops; already-done skips |
| Decide | decision, `plan_valid` | plan violations / `plan_error`, ERROR text, run flags, **PM 5-tier rating** (only in `full_states_log_<date>.json`, overwritten by a same-day rerun) |
| Execute | skip reasons for attempted orders | **non-candidates** (HOLD, feeds arm, invalid plan, action mismatch, incomplete BUY plan, cn session); superseded attempts |

## Design

### R1 — Event log (recorded at the source)

`~/.tradingagents/funnel/<session>/<date>.events.jsonl`, append-only under
`locked_append`, one line per ticker decision a component makes:

```json
{"schema": 1, "written_at": "…Z", "session": "us", "date": "2026-10-23",
 "stage": "trigger", "component": "analysis_runner", "ticker": "HUM",
 "outcome": "excluded", "code": "below-threshold",
 "reason": "brief catalyst_score 6.0 < 7.0", "details": {"score": 6.0, "threshold": 7.0}}
```

- `outcome`: `passed` | `excluded` | `info`. `code` is a stable kebab-case
  code per stage (table below) for aggregation; `reason` is human text. An
  event with an unknown stage, outcome or code is dropped with a warning.
- Every emitter instance stamps a `run` id. A rerun (or a manual subset run)
  appends new events. Supersession rule (`funnel_events.current_outcomes`,
  the reference the snapshot builder uses): per **(stage, ticker)**, the
  **latest run with a `passed`/`excluded` event** decides; within that run
  the stage outcome is the strongest event (`passed` > `excluded` > `info`)
  and all of that run's events for the key are kept (both decide arms of a
  pair, carrying `details.arm`; a SELL's `cancel`s beside its close; a
  feeds-arm non-candidate beside the brief arm's order). A run with only
  `info` events (`already-done`, `superseded`, the adapter's rerun
  `dedupe`) never replaces a decision — except that an eval verdict
  (`pass`/`warn`/`fail`/`eval-error`) always decides `evaluate`, even as a
  core ticker's `info` (a `fail` withholds the brief);
  other runs' events are kept as notes. So a rerun supersedes only what it
  re-decided. Exception, `execute`: a **live** order an earlier run placed
  stays at the broker whatever a rerun emits (its feeds-arm non-candidate,
  `dedupe`), so the latest run with a live `submitted` (`details.dry_run`
  exactly `false`, `broker_status` not `rejected`) decides, by that event —
  a rerun never downgrades a placed order. Dry-run
  submissions place nothing and follow the general rule, so a later live
  run's skip replaces them.
- Emitters are best-effort: an event-write failure logs a warning and never
  changes the component's behavior, exit code or outputs. Each component's
  funnel helper is additionally wrapped (`funnel_events.best_effort`) so a
  call-site error (argument binding, formatting) cannot escape either.
- No existing contract changes: pool files, `DecisionRecord` (`extra=forbid`)
  and `OrderRecord` stay as they are. Everything new goes in the event log.

| Stage (component) | `code` values |
|---|---|
| `nominate` (pool_builder) | `nominated`, `wrong-session`, `duplicate`, `nomination-failed` (ticker `null`, `info`) |
| `pool` (pool_builder) | `core`, `opportunity-enter`, `opportunity-stay`, `watch`, `carried-forward`, `dropped-low-score`, `dropped-gate-fail`, `cap-truncated`, `watch-cap`, `removed-low-score-streak`, `removed-gate-fail-streak`, `now-core`; `details.gate_rule`: `insufficient-bars`, `liquidity`, `bollinger-pass`, `bollinger-weekly-broken`, `bollinger-daily-extended`, `bollinger-both`, `volume-demotion`, `fetch-error`, `gate-error`; `details.thresholds` (entry/exit) |
| `collect` (ticker_collector) | `written`, `exists`, `failed` (+ reason; `info` for core — a core ticker is analysed without its brief — `excluded` for opportunity), `not-collected-watch`, `opportunity-dropped-stale-pool`, `not-collected-core-off` (`excluded`: the session's core is not analysed, specs/llm-cost.md R8) |
| `evaluate` (evaluator) | `pass`, `warn`, `fail` (`info` for core — the brief is withheld but the ticker runs; `excluded` for opportunity), `eval-error`, `skipped-below-threshold`, `skipped-absent`, `macro-eval-fail` (`info`: not evaluated — the slot's macro eval failed, step 6 runs it feeds-only; specs/llm-cost.md R13) |
| `trigger` (analysis_runner) | `core`, `core-pair`, `catalyst`, `no-score`, `eval-fail`, `below-threshold`, `budget-dropped`, `already-done`, `macro-fail-feeds-only`; `core-session-off` and `core-unchanged` (both `excluded`; core runs cut for cost, specs/llm-cost.md R6 — `core-unchanged` carries `details.last_decision_date`, `age`, `score`, `threshold`, `max_session_move_pct`, `total_move_pct`); manual runs emit nothing |
| `decide` (analysis_runner) | `BUY`, `SELL`, `HOLD`, `ERROR`; `details`: `arm`, `run_id`, `pair_id`, `pm_rating` (raw five-tier rating, now also in the child's result payload), `plan_valid`, `violations[]`, `error`, `flags`, `execute_eligible` |
| `execute` (execution_adapter) | non-candidates `hold`, `error`, `feeds-arm`, `no-plan`, `plan-invalid`, `action-mismatch`, `incomplete-plan`, `non-us-session` (from `non_candidate_reason`, the single source of the candidate filter); `superseded` (`info`); every order skip reason by its code (`stale-quote`, `total-risk`, `submit-error`, …) — except `dedupe` (`info`: an earlier run already placed the order); `submitted` (also for `recovered-intent`); `rejected` (`excluded`: the broker answered the submit with status rejected); `cancel` (`info`); every execute event carries `details.arm` |

### R2 — Component output archive (safety net)

The orchestrator saves each component's final stdout JSON summary line and
the last 64 KB of stderr to
`~/.tradingagents/funnel/<session>/<date>/<component>.out.json`, so a reason
no emitter covers is still kept. Overwritten on a rerun of the same
component; failures to write are log-only.

### R3 — Funnel snapshot (one file per slot)

`python -m pipeline.funnel build --session S --date D` (`pipeline/funnel.py`)
writes `~/.tradingagents/funnel/<session>/<date>.json` (atomic, sorted keys,
no build timestamp — identical inputs give a byte-identical file). Contract
model: `pipeline/contracts/funnel.py` `FunnelSnapshot` — the writer
validates strictly before writing, readers (P3) use `parse_lenient`; a
stage is `unknown` exactly when its `code` is null.

- `context`: macro verdict (revision-bound, the runner's rule), pool
  (`as_of_date` of the pool the collectors read, `carried_forward`, read
  error), `nomination_failed`, `thresholds` (trigger from the slot's
  `config_snapshots`, entry/exit from pool events, caps from the pool
  contract; `thresholds.source` says `config-snapshot` / `events` /
  `default` per value), `execute_ran`, `execute_uncertain` (only ambiguous
  manual-run traces), the event count, and `inputs`: a
  sha256 per file read — for the shared append-only files
  (`decisions.jsonl`, `orders.jsonl`, `collector.log`) and the slot's own
  event log only the slot's kept rows/events are hashed (manual decision
  rows, which can shadow the slot's decision, under `#manual`), so later days' appends never change an old snapshot.
- `counts`: tickers with an entry per stage, plus `final` counts.
- `tickers[]` (sorted): one entry per ticker ever considered (nominees, pool
  layers incl. `removed`, decisions) with `layer` (from the pool the
  components served — the same-day one or a warn-stale one — else the core
  yaml fallback), `furthest_stage`,
  `final`, `stop` (the first `excluded` stage **after the last stage the
  ticker passed** — an exclusion it went on past, e.g. a core collect
  failure recorded before the core rule, is not its stop: stage, code,
  reason, provenance; `null` if none), `provenance` (set over stages) and
  `stages`: per stage `outcome`, `code`, `reason`, `provenance`, `details`
  and the `events` behind it (both decide arms of a pair; every execute row
  and the superseded attempts).
- `final`: `order-live` / `order-dry` (execute `passed` with `dry_run`
  exactly `false` / `true`; anything else is `unknown`), `excluded` (a
  stop), `pending` (us, execute not run yet, and some arm is an execution
  candidate — a ticker with none, e.g. brief HOLD + feeds BUY, is excluded
  at execute by `non_candidate_reason` already), `unknown`
  (no stop, no order — e.g. a core ticker without a decision row).
- Per (stage, ticker) a **recorded** R1 result (reduced by
  `current_outcomes`) wins (exceptions for `execute`: "Live orders stand",
  "A newer ledger result …" and `manual-shadowed` below); otherwise the
  stage is **reconstructed** from
  files by a rule the component applies deterministically, or **unknown**
  with `code: null` — a code is never invented. Reconstruction rules:
  nominate — nomination cache (wrong session by `session_for_ticker`, a
  duplicate keeps its first nomination); pool — layers of the same-day pool
  file (`opportunity-enter` when `entered_on` is the slot date, else
  `-stay`; `carried-forward` on a carried pool; without a usable pool —
  none, or older than the staleness cap — the core layer is
  `core.<session>.yaml` as the components read it (as it is *now*: a
  backfill of an old degraded slot uses today's list, hashed in `inputs`)
  and a too-old pool's opportunity layer is collect
  `opportunity-dropped-stale-pool`), `removed[].reason` prefixes
  (`score<` / `technical gate fail for` / `opportunity cap`), a nominee
  missing from the pool is `unknown` (low score, gate fail and watch cap
  are indistinguishable without the gate); collect — the slot's
  `collector.log` rows (`written`; `skipped` on a rerun ⇒ `exists`;
  `failed`), watch is
  `not-collected-watch`, a brief without a log row is `unknown`; evaluate —
  the revision-bound eval verdict, `skipped-absent` without a same-day
  brief, `skipped-below-threshold` for an opportunity brief under the
  trigger — unless the slot's own rows or events show the runner chose it
  for a catalyst run anyway (a post-catalyst follow-up, analysis-runner.md
  "Trigger rules", which the evaluator had to evaluate): a scheduled
  `catalyst` decision row of the slot (any arm, `ERROR` included), a current
  `trigger` event `catalyst` or `budget-dropped`, or a current
  `trigger`/`decide` event flagged `post-catalyst`. The low score then
  explains nothing, so without a revision-bound verdict the stage is `info`,
  `unknown` (review of 1f39e99: an eval lost to a component timeout would
  read as a skip); no verdict or backend attempt is inferred. Limit: the follow-up
  rule itself is not re-run (its setting is not a slot input), so a
  follow-up that left none of these traces still reads
  `skipped-below-threshold`; trigger — the decision rows (`core`, `core-pair`, `catalyst`,
  `macro-fail-feeds-only` from the row's own macro verdict) or, for an
  untriggered opportunity ticker, `no-score` / `eval-fail` /
  `below-threshold` from its same-day brief (otherwise `unknown`: budget
  guard or run failure; a core ticker cut for cost — llm-cost R6 — has no
  decision row, so without its recorded `core-session-off` /
  `core-unchanged` event it reads `unknown`, never a guessed code); decide — latest attempt per (ticker, arm), the
  strongest arm decides, violations/PM rating/error text are not in the
  ledger; execute — cn rows are `non-us-session`; us only once the
  execute step ran (order rows or execute events exist): non-candidates by
  `non_candidate_reason`, candidates by their order rows (a live
  submission sticks, else the arm's latest deciding row; brief arm first),
  superseded attempts as `info`. Manual runs are left out — their decision
  rows, order rows and execute events — so a manual submit on the slot day
  never marks the scheduled execute step as run (`pending` stays). A
  manual run's `manual-trigger` skip (row or event) is ambiguous — the
  scheduled submit writes it when the manual attempt was latest, and so
  does an operator's `submit --run-id <manual>` without `--execute` — so it
  is no evidence either way: when it is the only execute trace,
  `context.execute_uncertain` is true and a would-be `pending` ticker is
  `unknown` (never `pending`, never `manual-shadowed`). It is hashed under
  `orders.jsonl#manual-trigger` / `<date>.events.jsonl#manual-trigger`. Execute
  events, like order rows, count only when written on the slot day
  (session-local): a later-day re-execution under the slot's run_id never
  changes the old snapshot.
- **Live orders stand** (us): an order row that is `submitted`, `dry_run`
  exactly `false`, not `rejected`, and bound to a scheduled decision of the
  slot — its `run_id`, ticker and session match, a superseded attempt
  included — makes the ticker `order-live` whatever was decided, skipped or
  recorded later, because events are best-effort and the ledger is not. The
  latest such row — or live event whose row is lost, placed as described
  below — gives the details. The stage stays `recorded` when the
  deciding event is that same order's live `submitted`: same `run_id` and
  same `client_order_id` (the close refresh submits a second close under the
  first one's `run_id`, without an event). When either side has no
  `client_order_id`, the `run_id` is enough only if one live order is known
  for it, the `order_kind`s do not differ and the order is not a refresh's
  re-submitted close. Details such a matching event lacks are filled from
  the ledger, whose entry then follows the unchanged event in `events`.
  Otherwise the stage is `reconstructed` and `events`
  holds the deciding run's recorded events followed by the ledger trail. A
  `passed` execute event, live or dry, counts only when bound to a scheduled
  decision the same way (us slot, `run_id`, ticker, and `details.arm` when
  present) and not `rejected`; a cn slot stays `non-us-session`. A row or
  event without a boolean `dry_run` is never an order, live or dry. Likewise
  a recorded `superseded` note alone never hides what the ledger shows for
  the brief arm's current scheduled attempt.
- **A newer ledger result with a lost event decides** (us, no live order for
  the ticker): the last deciding order row (dry submission, skip other than
  `dedupe`, rejection) of the brief arm's current scheduled attempt — else of
  the attempt whose event was chosen — replaces the recorded result when it
  is newer than every recorded `passed`/`excluded` execute event of the
  ticker. Another arm's exclusion (`feeds-arm`) is not compared: it says
  nothing about the brief arm. The stage is then `reconstructed`, and
  `events` holds the deciding run's recorded events followed by the ledger
  trail. A HOLD or an `intent` row is no such result; without a deciding row
  the recorded result stands.
  "Newer" is a later `written_at` (the adapter writes a row, then its event).
  Times have one-second resolution, so in a tie the row must follow, in
  ledger order, a row of that same second which the event matches (`run_id`,
  `code`, no differing detail). Otherwise the order is not certain and the
  recorded result stands; a considered row that no event records is then
  added after the recorded `events`. Limits: a tie with an event whose own
  row is lost or was written in an earlier second, and a clock set back
  between two submit runs, both keep the recorded result; a superseded
  attempt's row is considered only when its own event was chosen.
- **Recovered orders belong to the attempt that placed them.** The adapter's
  crash recovery finds a dangling intent by `client_order_id`, which all
  attempts of a ticker share, and writes the `recovered-intent` row and its
  `submitted`/`rejected` event under the *recovering* `run_id`; the event
  does not say it is a recovery. Before manual runs are left out, the owner
  is resolved as the run of the latest earlier (ledger order) live `intent`
  of the slot day with the same `client_order_id`, ticker and session:
  - a scheduled owner gets the order (`order-live`, `reconstructed`,
    `details.recorded_run_id` = the run that recorded it), also when a
    manual or another scheduled attempt recovered it;
  - an attempt that recovered another run's order gets an `info`
    `recovered-other-order` note with `details.origin_run_id`, never the
    order, so a manual order is never a scheduled one. With nothing else to
    show, the ticker's `final` is `unknown`, as with `dedupe`;
  - without such an intent, or when its run has no decision row, the owner is
    unknown: an `info` note with `code: null`, and no order for anyone;
  - a close the refresh re-submits (`-close-<n+1>`) keeps the owner of the
    close it replaces, whether that owner is known from a row, from an event
    or, with both lost, from the replaced close's latest intent.

  The notes stay in the stage's `events` even when a recorded result
  decides. Manual rows and events used here are hashed under
  `orders.jsonl#manual-recovery` / `<date>.events.jsonl#manual-recovery`.
  If the recovery row is lost, its event is still recognised when the latest
  intent for that order, no later than the event, is another run's (a normal
  submission writes its own intent first); the order then goes to that
  intent's run, and details the event lacks are filled from that intent.
  An event without a `client_order_id` stands for the one id its submit run
  can write: `-entry` for a `bracket` / BUY, `-close-1` for a `close` / SELL.
  If the event's `order_kind`, its id and its decision's action disagree (or
  none is known), the owner is unknown.

  Rows and events are resolved in one sequence, so ownership and "latest"
  agree across both. Ledger rows keep their append order whatever their
  timestamps. A live or rejected event without a row is placed after the last
  row written no later than it (a tie goes after the rows, several events
  keep file order), but always before the re-submitted close of its own
  `run_id`, which can only follow it.

  Limits: if the intents are lost too, a bound event cannot be told from a
  normal submission and stands as recorded; if both the recovery
  row and event are lost, the dangling intent alone does not prove that the
  broker has the order, so none is claimed. Ledger rows are trusted to be in
  write order; ids are not checked for forgery.
- **`manual-shadowed`** (`excluded`, `details.manual_run_id`): manual runs
  share the attempt counter, so a manual attempt can make the adapter
  supersede the slot's decision and skip the manual one. This is claimed only
  on the adapter's own evidence: a `superseded` event with the exact
  `run_id` of the arm's latest scheduled attempt, a manual attempt with a
  greater number decided no later than that event, no later result of that
  `run_id` (event, or `intent`/`submitted`/`skip` row), and no live order of
  the ticker. It overrides the recorded `superseded` or an earlier dry
  result. Timing alone proves nothing: a submit run selects its decisions
  once and then writes for a while, so another ticker's or arm's later rows
  do not show which attempt it selected. `manual_run_id` names the manual
  attempt only when it is known: the same emitter `run` also wrote a
  `manual-trigger` skip for that newer manual `run_id` (same ticker and
  arm), or only one manual attempt qualifies. Otherwise — another manual
  attempt can be decided between the adapter's selection and the event — it
  is `null` and `details.manual_candidates` lists the possible attempts.
  Limit: a selected manual attempt that is no execution candidate (e.g.
  HOLD) writes no `manual-trigger`, so it is named only when alone;
  without that event (slots before R1, a lost event write) a manual
  shadow cannot be told apart; the scheduled attempt's own last result
  stands, else the stage is `unknown`. Snapshots that inferred it from
  timing change when rebuilt.
- Built in-process by the orchestrator, recorded as status component
  `funnel`: at the end of every slot (cn and us) and again after the us
  `execute` job. A build failure is a `warn` on `funnel` (its error is
  appended to the execute notification) — never a slot or execute failure;
  the module is imported lazily so even an import error cannot stop a slot.
- `python -m pipeline.funnel backfill --since 2026-10-14 [--until D]
  [--session S]` rebuilds every slot with inputs (a same-day pool file, an
  event log or a decision row); one slot's failure is reported and the
  rest still build.

### R4 — Webui page 6 "决策漏斗"

Implemented in `webui/server.py` + `webui/funnel_view.py` (pure functions)
+ `webui/static/pipeline.{html,js}`:

- `GET /api/pipeline/funnel/dates` — snapshot dates per session, newest
  first.
- `GET /api/pipeline/funnel/{session}?date=` — one snapshot (default: the
  latest), read with the contract's lenient reader; missing → `present:
  false, message: "not yet run"`; unreadable/invalid → a message, never a
  500. A malformed date is 422, an unknown session 404.
- `GET /api/pipeline/funnel/aggregate?session=&since=&until=` — computed on
  demand, never persisted: finals, stop counts by stage × code (an
  unexplained stop counts under code `null`), per-date counts, and
  per-ticker slots / exclusions / orders / most frequent stops.
  Unreadable snapshots are listed under `skipped`, never fatal.
- `GET /api/pipeline/funnel/{session}/csv?date=` — one row per ticker
  (stop stage/code/reason/provenance and one `outcome:code` column per
  stage); cells starting with `= + - @` are prefixed with `'` (CSV
  injection: reasons are model-written text).
- Page: session + date picker; context strip (macro verdict, pool date +
  carried-forward / core-yaml fallback badges, thresholds with their
  source, execute ran / not run / uncertain, event count); stage counts as
  horizontal bars + final counts; a ticker table filterable by stop stage,
  code, final and ticker, with provenance badges 记录/重建/未知; a row
  expands to the per-stage trail (both arms) with links to the brief and
  to the decisions page prefiltered to that date/session/ticker; CSV
  export; a cross-date statistics card.

### R5 — Remote viewing over Tailscale (no public exposure)

The server is in the user's tailnet (`desktop-p5u8dva.tailc36a4b.ts.net`);
`tailscale serve` (on the Windows host) proxies a tailnet-only HTTPS URL to
`127.0.0.1:8321` (WSL localhost forwarding). Tailscale's serve proxy
preserves the client's `Host`, overwrites `X-Forwarded-For` /
`X-Forwarded-Host`, strips client-sent `Tailscale-User-*` headers and sets
its own, and marks Funnel traffic with `Tailscale-Funnel-Request`
(ipn/ipnlocal/serve.go, see Prior art). Therefore:

- `TRADINGAGENTS_WEBUI_ALLOWED_HOSTS` (process env, else the repo `.env`,
  read at server start) adds plain hostnames to the Host allowlist;
  wildcards, ports, schemes and paths are skipped with a warning. A
  foreign Host is still 400 (TrustedHost runs first).
- A request is **local** only with a loopback `Host` **and** no forwarding
  header (`X-Forwarded-For`, `X-Forwarded-Host`, `Forwarded`, `X-Real-IP`,
  `Tailscale-User-*` (prefix), `Tailscale-Headers-Info`,
  `Tailscale-App-Capabilities`) — the Host alone never
  proves it, since a tailnet client can send `Host: localhost` through
  serve. Every non-GET/HEAD/OPTIONS request that is not local is 403, so
  the tailnet URL is read-only: halt toggle, manual trigger, settings and
  analyze stay loopback-only (the halt switch remains reachable via the
  SSH tunnel or `touch ~/.tradingagents/EXECUTION_HALT`).
- Any request with `Tailscale-Funnel-Request` is 403 — the pipeline is
  never served to the public internet, even if Funnel is turned on by
  mistake.
- `GET /api/pipeline/access` tells the page whether writes are allowed;
  the page hides the halt toggle and the manual trigger and shows 只读
  when not.
- Works from a phone with the Tailscale app; the SSH tunnel keeps working.
  AWS is not needed.
- Operator steps (enable HTTPS certificates for the tailnet, `tailscale
  serve --bg`, set the env, restart the webui task): RUNBOOK §4 ("Read-only viewing over Tailscale").

## Prior art (specs/README.md rule 6)

- **P1 (event log)** predates rule 6 and adds no mechanism from the rule's
  list: it is an internal append-only JSONL log on the existing
  `locked_append` (the same primitive as `orders.jsonl`), with no external
  integration. No survey was done; none is claimed.
- **P2 (snapshot builder)** is a new component but adds no mechanism from
  the rule's list: a pure, offline fold of files the pipeline already
  writes, reusing the components' own rules and readers (`read_pool`,
  `load_decision_records`, `non_candidate_reason`, `current_outcomes`,
  `read_core_yaml`), no external integration or dependency. No survey was
  done; none is claimed.
- **P3 (R4 page)** reuses the webui's own vanilla-JS page pattern; no new
  dependency.
- **P3 (R5 Tailscale serve)** — surveyed 2026-10-29; no code copied (the
  design is taken, nothing else):
  - Tailscale itself — https://github.com/tailscale/tailscale @ `7304dd42c15f`
    (serve.go last changed `3a38840ccc77`), BSD-3-Clause; docs
    https://tailscale.com/kb/1312/serve. Taken: serve is tailnet-only (Funnel
    is the public variant, per port, last command wins); the reverse proxy
    keeps `r.Out.Host = r.In.Host`, sets `X-Forwarded-Host`, overwrites
    `X-Forwarded-For` with the peer address, deletes client-sent
    `Tailscale-User-Login/-Name/-Profile-Pic`, `Tailscale-Funnel-Request`,
    `Tailscale-Headers-Info` before setting its own, and adds
    `Tailscale-Funnel-Request: ?1` on Funnel traffic. Known issue avoided:
    because Host is passed through, Host-based loopback checks alone are
    spoofable through serve — hence the forwarding-header rule above.
    Identity headers are absent for tagged nodes, so they are not used for
    authorization, only displayed.
  - Open WebUI — https://github.com/open-webui/open-webui @ `f7ac7ee10962`,
    custom license (NOASSERTION; nothing copied); its Tailscale SSO guide
    trusts `Tailscale-User-Login` only with the backend bound to
    localhost. Taken: keep the bind on 127.0.0.1 so only serve can add the
    headers.
  - TSDProxy — https://github.com/almeidapaulopt/tsdproxy @ `cc0c124946d2`,
    MIT. Exposes containers as tailnet nodes via tsnet; not used: one
    loopback app needs no extra node or dependency — the official CLI's
    serve is enough.

## Rollout

1. **P1 — record**: R1 emitters + R2 archive. Not merged before the first
   live paper session (Mon 2026-10-26 09:45 ET) has run, since it touches the
   adapter; that day is covered by backfill.
2. **P2 — snapshot**: R3 builder, orchestrator hook, backfill from 10-14.
3. **P3 — page**: R4 page + aggregate + CSV, R5 Tailscale serve.

Each phase: deterministic gate + Claude review (new component, contracts,
orchestrator, adapter, webui write-endpoint security).

## Acceptance criteria

1. Every exclusion in the gap table emits exactly one R1 event with a code
   from the table, from fixture slots covering each code; an event-write
   failure changes no component output or exit code.
2. The snapshot of a fixture slot lists every nominated, core and pool
   ticker exactly once with the right furthest stage and code; identical
   inputs give a byte-identical snapshot.
3. Backfill of a fixture slot without events marks the affected stages
   `reconstructed`/`unknown`, never invents a code.
4. A funnel build failure is a `warn` and never fails a slot or execute.
5. Webui: pages render from fixtures; a tailnet Host can GET but every POST
   from a non-loopback Host is rejected; a foreign Host is still 400.

## Later (not in this spec)

Forward 1/5/20-day returns for every funnel ticker, excluded ones included,
to compare cohorts (e.g. tickers cut by the 7.0 trigger vs those that ran).
