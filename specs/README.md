# Specs Index

Cross-agent specifications for the trading pipeline. Any agent (Claude Code,
Codex) picking up a task reads the **data contract first**, then its component
spec. Contracts are the only shared interfaces — components never depend on
each other's internals. The overall v2 design and decision log live in
[2026-08-03-pipeline-v2-design.md](2026-08-03-pipeline-v2-design.md).
Day-to-day operations (install, manual slots, dry-run ramp, A/B campaign, troubleshooting): see [../RUNBOOK.md](../RUNBOOK.md).

Planned reviewer alternatives and subscription-exit testing:
[reviewer fallback and DeepSeek pilot design](../docs/superpowers/specs/2026-09-07-reviewer-fallback-and-deepseek-study-design.md).
This design is awaiting written review; it does not change runtime D19 or the
current mandatory Claude review policy.
The latest [universal Flash backup amendment](../docs/superpowers/specs/2026-09-07-flash-backup-and-reviewer-study-design.md)
specifies Flash for every model-assisted backup role without activating it.

## Contracts

| Contract | Interface | Status |
|---|---|---|
| [macro-brief-data-contract.md](macro-brief-data-contract.md) | Daily macro brief files + eval json | **v2** |
| [pool-data-contract.md](pool-data-contract.md) | Tiered stock pool json + hysteresis state | **v1** |
| [ticker-brief-data-contract.md](ticker-brief-data-contract.md) | Per-ticker brief files + eval json | **v1** |
| [trade-plan-ledger-contract.md](trade-plan-ledger-contract.md) | TradePlan schema + decisions/orders/outcomes jsonl | **v1** |
| [decision-funnel.md](decision-funnel.md) (R1) | Funnel event lines `funnel/<session>/<date>.events.jsonl` (`pipeline/contracts/funnel.py`) | **v1** |

## Components

| Spec | Component | Builder | Status |
|---|---|---|---|
| [macro-brief-pipeline.md](macro-brief-pipeline.md) | Macro consumption (`get_macro_brief`, `macro_source` switch) | Claude Code | **Implemented (v1)** — v2 deltas in pipeline-consumption-v2 |
| [pipeline-consumption-v2.md](pipeline-consumption-v2.md) | Session-aware readers, `get_ticker_brief`, `ticker_source`, offline brief arm | Claude Code | **Implemented** |
| [macro-brief-collector.md](macro-brief-collector.md) | Scheduled deep-search macro briefs (dual session) | Codex | **Implemented** |
| [macro-brief-evaluator.md](macro-brief-evaluator.md) | Accuracy scoring of briefs (macro + ticker) — `claude-eval` on pinned Opus 5.5 default per D20, GPT-5.6 Terra selectable | Claude Code | **Implemented** |
| [pool-builder.md](pool-builder.md) | Deep-search nomination + Bollinger gate + hysteresis | Claude Code | **Implemented** |
| [ticker-brief-collector.md](ticker-brief-collector.md) | Pool-driven per-ticker deep-search briefs | Claude Code | **Implemented** |
| [analysis-runner.md](analysis-runner.md) | Trigger rules, A/B pairing, TradePlan + validator, ledger writes | Claude Code | **Implemented** |
| [execution-adapter.md](execution-adapter.md) | Alpaca **paper** bracket orders, fail-closed guards | Claude Code | **Implemented** |
| [orchestrator.md](orchestrator.md) | Per-session scheduling, ordering, settle job, status file, notifications | Claude Code | **Implemented** |
| [webui-pages.md](webui-pages.md) | Status banner, pool/briefs views, A/B aggregates, halt toggle | Claude Code | **Implemented** |
| [decision-funnel.md](decision-funnel.md) | Per-slot exclusion record (event log, snapshot, webui page) | Claude Code | **Implemented** (P1–P3) |
| [llm-cost.md](llm-cost.md) | LLM usage ledger, Claude-first routing with a monthly budget, run-volume cuts | Claude Code | **Implemented** (R1–R4, R6–R12; R5 deferred) |
| [price-tape.md](price-tape.md) | Verified recent closes (before as_of) in the ticker collector and evaluator prompts; citation-severity rule | Claude Code | **Implemented** |
| [us-news-feed.md](us-news-feed.md) | Pre-fetched Alpaca News headlines + SEC EDGAR filing links (before the brief's cutoff) in US ticker collection prompts; fail-open | Claude Code | **Implemented** (off until `TRADINGAGENTS_US_NEWS_FEED=on`) |
| [trade-notifications.md](trade-notifications.md) | Separate Lark trades group: real-time order/fill/exit messages (Alpaca paper stream, read-only) + hourly reconcile + daily report | Claude Code | **Implemented** |
| [research-digest.md](research-digest.md) | Each slot's research (macro read, ticker briefs, evals, decisions) as one message in the Lark trades group | Claude Code | **Implemented** |
| [earnings-discovery.md](earnings-discovery.md) | Research-only US earnings candidate pool beside the trading pool (calendar leads, SEC 8-K 2.02, macro-brief mentions, price follow-up); a few lines in the us research digest | Claude Code | **Implemented**, awaiting independent review |
| [daily-review.md](daily-review.md) | Daily post-close review (structured facts → one model call → Lark trades group) and the by-category, by-date data archive under /mnt/d/massive/stock | Claude Code | **Implemented** |
| [influencer-signals.md](influencer-signals.md) | Influencer calls from public YouTube titles, extracted and shadow-scored after publication in the daily review (no trading path reads them) | Claude Code | **Implemented (shadow)** |
| [llm-provider-ladder.md](llm-provider-ladder.md) | Claude → OpenAI (GPT, hermetic codex) → DeepSeek routing; monthly OpenAI balance confirmation (`pipeline.llm_budget`) | Claude Code | **Implemented** |
| [llm-subscription-exit.md](llm-subscription-exit.md) | Experimental `TRADINGAGENTS_LLM_ROUTING=subscription-exit`: DeepSeek analysis + native codex on the ChatGPT login for every CLI step; no Claude, no API-key billing, no fallback | Claude Code | **Implemented** (experimental, off by default) |
| [ohlcv-fallback.md](ohlcv-fallback.md) | Incomplete Yahoo OHLCV frames (priceless or missing recent sessions) re-read from Alpaca SIP daily bars when newer | Claude Code | **Implemented** (off until `TRADINGAGENTS_OHLCV_FALLBACK=alpaca`) |
| [ticker-brief-dossier.md](ticker-brief-dossier.md) | Ticker brief dossier + daily delta (cross-day research dedup) | Claude Code | **Draft** |
| [development-review.md](development-review.md) | Opt-in subscription-free development review (Astra, same-provider; required scope stays blocked) | Claude Code | **Implemented** (opt-in; adoption requires a passing independent review gate) |

## System overview

```
[08:30 Asia/Shanghai — cn]                [08:30 America/New_York — us]
   macro collector ─▶ macro_briefs/YYYY-MM-DD.<session>.md ─▶ evaluator ─▶ eval.json
   pool builder    ─▶ pools/<session>/YYYY-MM-DD.json
   ticker collectors ─▶ ticker_briefs/<TICKER>/YYYY-MM-DD.md (─▶ evaluator)
   analysis runner ─▶ ledger/decisions.jsonl  (feeds vs brief A/B pairs)
   execution adapter (us, paper, opt-in) ─▶ ledger/orders.jsonl
   settle job ─▶ ledger/outcomes.jsonl        webui ─▶ status + aggregates
```

## Rules

1. **Contract first**: a change to file location, naming, frontmatter, or schema
   lands in the contract spec before any component changes.
2. Components communicate **only through files named in the contracts** — the
   collectors never read pipeline state; the pipeline never writes to brief or
   pool directories; the evaluator writes only `*.eval.json`; only the
   execution adapter acts on the broker (orders); trade notifications
   ([trade-notifications.md](trade-notifications.md)) may only read it, and
   its read-only paper client (`AlpacaReadOnly`) is the only other broker
   access — used read-only by the research digest (fills, for the held
   names' 跑输 SPY line) and the daily review (account, positions, fills).
3. Each spec lists acceptance criteria; a component is done when they all pass.
4. Secrets (Alpaca keys, LLM keys) live in `.env` only — never in specs, code,
   pool files, the ledger, logs, or status files.
5. Every contract schema ships as a machine-readable model (Pydantic) with a
   strict validator: writers reject unknown fields, readers warn on them;
   contract compatibility tests live next to the models. Prose in a contract
   spec and its model must never disagree — the model follows the spec.
6. **Prior art before new mechanisms.** When a spec introduces a new component,
   external integration, or a mechanism with known failure modes (calendars/DST,
   order idempotency, retries, backtest bias, rate limits), survey 2–3 actively
   maintained, clearly licensed projects first and record a short "Prior art"
   section in the spec: repo URL + commit, license, the design taken, the known
   issues avoided. Prefer the official SDK or a maintained library as a
   dependency over reimplementing it. Code may be copied only from
   Apache-2.0-compatible sources (MIT/BSD/Apache) with attribution kept;
   never from GPL/AGPL, unlicensed, or unknown-origin code. Not required for
   bug fixes or changes inside an existing component.
