# Spec: Ticker brief carry-over (cross-day dedup)

**Builder**: Claude Code · **Status**: Tested 2026-12-25, **not adopted**: the
trial's briefs scored lower and saved little. Nothing of it runs; the code and
its tests are on the unmerged branch `feat/brief-carry-over`. Replaces the draft
of 2026-11-01 (a dossier file per ticker with its own prompt, run and
evaluation).

## Why

Most of a brief is background, and every day it is researched and evaluated
again. On the 99 briefs of the ten us core names of 12-14..12-25:

- a brief has 19.3 bullets, 4.2 of them on the last 48 hours; the others are
  the calendar, suppliers and competitors, analyst views and risks;
- writing one took 7.6 searches and $0.103, evaluating it 2.9 and $0.207
  (12-17..12-25, billed to the Anthropic API key).

The same facts come back through other pages (10-16..10-30: 77 % of the dated
sources were older than 7 days, and only 26 % of those had been cited the day
before), so skipping known URLs would remove only a small part of the work.

## What was tested

The brief of the day before already is the dossier the draft wanted: it was
researched in full and evaluated. So the program offers its points to today's
writer, with no second document, run or refresh schedule.

- **Points**: the one-line bullets with a source of the newest brief of the last
  7 days that passed its evaluation (`pass` or `warn`). Left out: a point an
  evaluation has flagged, one that speaks from its own day or names a day that
  has passed, one first written more than 7 days ago (3 for the 48-hour
  section). No points at all after a session that moved 8 % or more, after the
  brief's catalyst, or with fewer than 4 left.
- **Writing**: the prompt lists them as `[B1] (date) text`. To keep one the
  writer puts its id alone in a bullet, and the program writes the point there
  word for word with its first date. At most 5 searches instead of 8, for what
  is new and for facts that contradict a point; a new fact replaces the point
  and says whether it strengthens, weakens or overturns the earlier view.
- **Evaluation**: the evaluator is told how many bullets are kept ones. It
  samples the others and, of the kept ones, only the one that matters most.

## Result

Eight core names (AMD, INTC, MSFT, MU, NVDA, SNDK, SPCX, TSLA), brief date
2026-12-25, writer Haiku 5.5, evaluator Opus 5.5. A is what the slot wrote at
18:30 Shanghai; B was written with points at 21:51, with the news up to then and
Yahoo's earnings date in its feed (us-news-feed.md N6).

| | A: as today | B: with points |
|---|---|---|
| Writing one: cost, searches | $0.1076, 7.75 | $0.0615, 4.25 |
| Evaluating it: cost, searches | $0.1850, 2.5 | $0.2157, 3.0 |
| Both: cost | $0.2926 | $0.2772 |
| Evaluation `pass` / `warn` / `fail` | 5 / 3 / 0 | 2 / 6 / 0 |
| Flagged claims, of them major | 40, 5 | 42, 10 |
| Mean score | 7.60 | 7.20 |
| factual_accuracy, citation_support | 8.00, 7.44 | 7.31, 6.69 |
| coverage, timeliness, consistency | 6.69, 7.75, 8.12 | 6.19, 7.94, 7.88 |

- 2 of the 37 kept points were flagged (one major) and 40 flags fell on what was
  written that day. That says little about the kept points, because the
  evaluator checked about one per brief.
- Fewer searches are a likely cause. SPCX's writer spent its five and left the
  main news of the window as "could not be checked"; the evaluator's searches
  confirmed it: two of the ten major flags. B also had later news, Yahoo's date
  and an evaluator with other instructions, any of which can move flags and
  scores, so the trial does not isolate the cause.
- The writer mentioned "the earlier point" to a reader who does not see it, or
  put an id where a phrase belonged: three minor flags.

Eight pairs of single draws do not prove that B is worse (mean score −0.40,
standard error 0.25). But the rule was set before the run, adopt only if
verdicts and flags are no worse. And evaluating took back two thirds of what
writing saved: $0.015 a brief is left, about $0.12 a day for the eight names.

## If it is taken up again

- Keep the full search cap. Little is saved then, so the points would have to
  earn their place with fewer major flags, on more than eight pairs.
- Have the evaluator check kept points like any other, at least in the trial:
  otherwise their accuracy stays unknown.
- An id only ever alone in a bullet, and no word about earlier points in the
  text. A misused id must never fail a brief: rejecting it cost retries and one
  brief in the first trials.
- A wrong fact its evaluation missed would stay for up to a week, where today it
  is written afresh every day, right or wrong.

## Prior art (specs/README.md rule 6)

- **anthropics/financial-services** @ `18162e3` (Apache-2.0), skills
  `thesis-tracker` and `catalyst-calendar`: a dated log of data points, each
  saying whether it strengthens or weakens the thesis; disconfirming evidence
  tracked as carefully as confirming; past catalysts kept with their outcome.
  Taken as rules for the writer. Not taken: scorecards, conviction and position
  actions, which are the analysis's work, not a brief's.
- **tradermonty/claude-trading-skills** @ `3c75788` (MIT), skill
  `trader-memory-core`: one stored object per thesis with states, provenance
  and review dates. Taken: a point keeps its first date and must be reviewed by
  a date. Not taken: a separate store, which would need its own schema, locking
  and migration beside the briefs that already hold the text.

No code was copied.
