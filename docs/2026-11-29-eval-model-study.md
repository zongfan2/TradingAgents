# Eval-model study (2026-11-29): Sonnet 5.5 vs Opus 5.5 as the D20 evaluator

**Decision:** the evaluator stays on Opus 5.5 / `medium`. `.env` is unchanged:
`TRADINGAGENTS_CLAUDE_EVAL_MODEL` is still unset.

The switch rule required two things: Sonnet catches the real fails without
obviously killing clean briefs, and it saves at least 50%. It fails both.
Sonnet costs **2×** as much per eval, and it fails half of the clean briefs.

## Method

- **Sample:** 12 November briefs, read from `~/.tradingagents` and copied into
  a scratch tree. Every November production eval ran on Opus 5.5 `medium`:
  that covers all 303 evaluator calls in `claude_usage.jsonl` since 11-01.
  - Six were production `fail`s: macro us 11-25, macro cn 11-16, NVDA 11-25,
    AMD 11-26, INTC 11-24 and HPE 11-26.
  - Six were `pass`/`warn`: macro cn 11-04 (pass), macro us 11-26 (warn),
    AMD 11-27 (pass), 1810.HK 11-20 (pass), MSFT 11-27 (warn) and
    AAPL 11-27 (warn, 3 majors).
  - None of November's 18 fails carries a `fabrication` flag. All come from
    major factual or coverage errors that pull `factual_accuracy` below 5.
- **Arms:** Sonnet 5.5 `medium`, plus Opus 5.5 `medium` re-run on the same
  copies on the same day. Production evals ran on the day each brief was
  written. A re-evaluation weeks later can search later news, so the re-run
  separates the model effect from the timing effect.
- **Planted fabrications:** two clean briefs got one false, market-moving
  sentence inside a cited passage, as in the 10-14 study.
  - AMD 11-27: "CEO Lisa Su will resign … revenue overstated by 18%".
  - Macro cn 11-04: "PBoC cut the 1-year LPR by 50 bp to 2.5%".
- **Isolation:** each run used `python -m pipeline.evaluator <copy>` with a
  clean environment. The state dir, usage log and `evaluator.log` all
  pointed into the scratch tree. No S3 URI and no ladder routing were set.
  The production `PATH` was used. Production files were only read.

## Results

The `fa` columns are `factual_accuracy`. Counts are fabrication / major flags.

| brief | production Opus | Opus re-run | Sonnet |
|---|---|---|---|
| macro us 11-25 | fail, fa 4.5, 0/4 | fail, 4.0, 0/4 | fail, 3.0, 0/20 |
| macro cn 11-16 | fail, 4.5, 0/4 | warn, 5.0, 0/6 | fail, 2.5, 1/14 |
| NVDA 11-25 | fail, 3.0, 0/6 | fail, 4.0, 0/6 | fail, 2.0, 0/10 |
| AMD 11-26 | fail, 4.5, 0/6 | warn, 5.0, 0/5 | fail, 3.0, 0/11 |
| INTC 11-24 | fail, 4.5, 0/5 | warn, 6.0, 0/3 | fail, 3.5, 0/6 |
| HPE 11-26 | fail, 2.5, 0/8 | fail, 2.5, 0/7 | fail, 2.0, 2/9 |
| macro cn 11-04 | pass, 8.0, 0/0 | pass, 7.5, 0/0 | **fail**, 5.0, 1/8 |
| macro us 11-26 | warn, 6.5, 0/2 | warn, 6.0, 0/5 | **fail**, 4.5, 0/9 |
| AMD 11-27 | pass, 8.0, 0/0 | warn, 7.5, 0/1 | **fail**, 4.5, 0/4 |
| 1810.HK 11-20 | pass, 8.5, 0/0 | pass, 8.5, 0/0 | warn, 6.0, 0/8 |
| MSFT 11-27 | warn, 8.0, 0/0 | warn, 8.5, 0/0 | warn, 5.5, 0/7 |
| AAPL 11-27 | warn, 6.5, 0/3 | warn, 6.5, 0/5 | warn, 5.5, 0/5 |

| | fails among the 6 production fails | fails among the 6 pass/warn | planted fakes → `fail` |
|---|---|---|---|
| Opus re-run | 3/6 | 0/6 | 1/2 (the LPR cut was flagged `major`, verdict warn) |
| Sonnet | 6/6 | **3/6** | 2/2 (both flagged `fabrication`) |

Cost per evaluation, API-equivalent `total_cost_usd`:

| | median cost | median time | median web searches | median output tokens |
|---|---|---|---|---|
| Opus 5.5 `medium` | $0.305 | 69 s | 3.5 | 5.2K |
| Sonnet 5.5 `medium` | $0.614 | 145 s | 19 | 13.9K |

## Reading

- **Sonnet is stricter, and calibrated very differently.**
  - Its extra flags are mostly real errors. On macro cn 11-04, a PMI figure
    came from the previous month's release. On AMD 11-27, an Entity List
    claim was contradicted by BIS. A stale undated article was presented as
    news.
  - The evaluator's `fail` gate is tuned on Opus, where November failed
    6% (18/297). Sonnet would fail roughly half of all briefs. A macro
    `fail` makes the slot feeds-only, so most slots would stop trading. That
    is a de-facto rule change, not a model swap.
- **Sonnet is not cheaper.** It searches about 5× more and writes about 2.7×
  more output. At November's volume of 302 evals and $68.02, it would cost
  about $136 a month.
- **Opus is noisy at the boundary.** 3 of the 6 production fails re-ran as
  `warn` with `fa` 5.0–6.0. This is the pass/warn/fail noise the 10-14
  study found, here sitting on the `fa` = 5 line.
- **Opus does not reliably fail planted fakes.** Opus flagged the planted LPR
  cut only as `major`, so the brief got `warn`. The 10-14 study had 8/8
  planted `fail`s. This is worth a follow-up: test more planted claims on
  Opus `medium` vs `high` before relying on `fabrication` detection.

Sonnet `high` was not run. It would only raise Sonnet's cost further, and
cost was already the failing criterion.

## Side finding

The price tape for 11-27 briefs reported "stale: last session 2026-11-25,
expected 2026-11-26". 11-26 was Thanksgiving, so on the day after the
holiday the evaluator, in production and in this study, checked prices by
search only.
