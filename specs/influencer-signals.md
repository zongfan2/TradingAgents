# Spec: Influencer calls — shadow evaluation from YouTube titles

**Builder**: Claude Code · **Status**: Implemented (2026-11-25, shadow only)

## Why

User decision 2026-11-25: try two Chinese-language US-stock influencers as an
auxiliary sentiment and turning-point signal. Before any of it may touch a
trigger, a gate or an order, its predictive value is measured on our own
prices ("shadow"). This first step reads only what is public and free on a
compliant path: each source's YouTube upload titles and publish times.

- **Victor美股投资** (`@victormeigu`, channel `UClzA2Ebxj7P_x4cgaqFj-Hw`): ~2
  videos a week on index and semiconductor turning points plus single names
  that overlap our pool (NVDA, SOXX, SPCX, INTC, MU, AMAT, PANW). No captions;
  its Telegram is a paid member group.
- **Brant** (`@BrantChinesefn` on X): not included yet. X needs the paid API
  (no compliant unattended read; logged-in browser automation is against X's
  terms and was declined); his YouTube channel 布布为赢
  (`UCEzs0TzO8rQJ05IbjnasWsw`) can be added to `SOURCES` as one line once the
  user asks.

Video content is out of scope: neither channel has captions, the YouTube
captions API serves only the owner, and downloading audio is against
YouTube's terms. Comments (15–120 a video) were judged too thin to use alone.

## Design

### R1 — Collect (daily, inside the daily review)

`pipeline.influencer_calls.refresh(config)` reads each source's public
YouTube Atom feed (`/feeds/videos.xml?channel_id=…`, no key, the latest 15
uploads) and keeps one row per video in
`state_dir/influencers/<source>.jsonl` (atomic rewrite): video id, title as
first read, `published_at` (the feed's UTC instant), `first_seen_at`, the
feed's `feed_updated` (for audit), `targets` (R2) and, once known,
`outcomes` (R3). A failed feed read is logged and retried on the next run;
rows are never dropped. New titles go in one call; a title that call did
not settle (any failure — a web tool, no structured output, an error result,
a timeout, an exit code — or an answer that omitted it) is retried alone, at
most five a run, least recently tried first, so one title the model cannot
handle never holds back the rest. A failure alone is charged to the title
only in a run where another call answered (the route works, so the title is
the cause); after 5 charges it is given up (no targets, `extract_failed`). A
run in which no call answers stops after two failures and charges nothing:
an outage, or a route that drops the schema, never gives a title up. The
step has a 90 s budget inside the review (the whole review must fit the
watchdog's 15-minute task limit): no call starts after it, waiting titles
stay pending, and the store is saved after each call so an interrupted run
keeps its progress.

### R2 — Extract (schema-bound calls: new titles together, retries alone)

The titles are untrusted data. A hermetic `claude -p` call on the digest's
summary model (Haiku 5.5, role `collect`, usage component
`influencer_calls`) turns each new title into `targets`: `{symbol, stance}`
with stance `bullish` / `bearish` / `neutral` / `unclear`. The prompt maps
market words to fixed symbols (美股/标普/大盘 → SPY, 纳指 → QQQ, 半导体/芯片 →
SOXX, 黄金 → GLD, 原油 → USO, 比特币 → BTC-USD, 美元 → UUP, 港股/恒指 → 2800.HK,
A股 → 510300.SS) and asks for a stance only where the title states one (a
question title without a lean is `unclear`). Output is schema-bound; a
symbol outside the ticker pattern, an unknown video id or a stance outside
the enum is dropped. A symbol is a numeric exchange code (0700.HK,
510300.SS) or a letter-led ticker with an optional crypto (-USD) or US
share-class (BRK-B; A–C) suffix: a domain-like symbol (X.COM, BABA.HK) is
dropped, as the review's output check rejects any host but a numeric
exchange code, and so are a bare number (500 from 标普500) and a foreign
listing (VOD.L, which would be scored on the US clock and its calendar). At most 8 targets are kept per
title (the summary reaches the review prompt). One stance per symbol
and video: a symbol read two ways in one title is `unclear`. A call that used
a web tool, or gave no structured output, fails (R1: retried alone, charged
only when another call of the run answered).

### R3 — Shadow evaluation

For each `bullish` / `bearish` target, the entry is the first daily close
**after** `published_at` (the market's close time in its own zone — US
16:00 New York, cn 15:00 Shanghai, hk 16:00 Hong Kong; crypto at the next
UTC midnight), so a title posted after the move it describes never earns
that move (2026-11-23: a bullish NVDA title went up after NVDA's +31 %
close). Over 1, 3 and 5 sessions from that close: the signed return (stance
sign × return) and, for US names (any US symbol but the fixed index proxies:
single names and other ETFs such as SMH alike), the signed excess over SPY on
the same dates. A horizon is complete only when its exit bar is final at the time
of the read (the review's read-after time — US 16:30 New York, cn 16:00
Shanghai, hk 17:00 Hong Kong; crypto 00:30 UTC the next day): Yahoo's bar for
a session still trading is the live price, and a catch-up review or a crypto
bar can see one. The read (two months, SPY first, plus each target market's
benchmark — 2800.HK, 510300.SS) must reach back to a close at or before
publication, or the entry would be a guess, and the span from that close to
the exit must list every session of the market (crypto: every day; another
market: every date any series of that market lists in the read, which must
hold the market's benchmark — without it the target would be checked
against itself, so the horizon waits for the next run), or an unlisted
session would shift the entry and shorten the horizon. A missing close
stays in place (sessions are never miscounted) and leaves the horizon
incomplete, as does a US name's missing SPY close (a stored outcome
never lacks its excess). A complete horizon is stored on the row and never
recomputed; an incomplete one is computed again on the next run, for calls up
to 40 days old.

`shadow_summary` gives, per source and horizon: `n`, the hit rate (signed
return > 0), the mean signed return and the US names' mean signed excess
(`us_names_n`, `us_names_mean_signed_excess_pct`) — following the call;
fading it is the same numbers with the sign flipped (the prior art finds
most finfluencers anti-skilled) — plus the last five calls with their
outcomes. The daily review's facts carry it as
`influencer_shadow`; the prompt says it is shadow data, not a rule, and
that under 10 samples it is a watch item only.

### R4 — Archive

The review's archive copies `influencers/<source>.jsonl` to
`<root>/influencers/<day>/<source>.jsonl` — only on the day itself (New York
date): a later archive of an older day would file outcomes priced after it.

Nothing in this spec changes a trigger, a gate, an order, the research
digest or the brief prompts. Using the signal is a later user decision on
the shadow results (proposal: at least 30 calls a source, a consistent
direction over 3d and 5d).

## Known limits

- Titles are ambiguous; two extractions of the same title can differ (live
  2026-11-25: 10-07's 标普500新高但虚的很 read unclear once, bearish/bullish
  another time). A title is extracted once and its stance kept, so the
  record is stable; the noise is part of what the shadow measures.
- The entry uses each market's regular close. On an early-close day (US
  13:00 New York the day after Thanksgiving and on Christmas Eve; Hong Kong
  half days) a title posted between the early and the regular close gets
  that day's already-printed close. No exchange calendar is in the
  dependencies; it is a few hours a year.
- A title edited before our first read is scored as edited: the feed has no
  title history. The title is kept as first read, and `first_seen_at` /
  `feed_updated` are stored so such rows can be found later.
- A title that fails alone while no other call of the run answers is never
  charged: with no new titles it is retried one call a run until a run with
  a new title answers (2–3 a week), so giving it up can take weeks. It never
  holds back new titles, which go first.
- A session missing from every series of its market in the read, the
  benchmark's included, cannot be seen.
- First live sample (Victor, 15 videos back to 10-07): 6 scored calls —
  1d hit 67 % / mean −0.20 %, 3d 17 % / −1.86 %, 5d 67 % / −0.63 %. Far too
  small for any conclusion.

## Prior art (specs/README.md rule 6)

- **feedparser** — https://github.com/kurtmckee/feedparser @ `a22c5521cbb1`,
  BSD-2-Clause: the reference Atom/RSS parser. Not taken as a dependency: a
  YouTube feed is one fixed Atom shape, read with the standard library's
  `xml.etree`; taken: treat every field as optional and the entry id as the
  key (re-reads are idempotent).
- **yt-dlp** — https://github.com/yt-dlp/yt-dlp @ `da452a569fb3`, Unlicense,
  and **youtube-transcript-api** — https://github.com/jdepoix/youtube-transcript-api
  @ `de797bfa1c27`, MIT: the usual ways to get video content. Avoided:
  downloading media is against YouTube's terms, and neither channel exposes
  captions for the transcript library to read.
- **Finfluencers** — Kakhbod, Kazempour, Livdan, Schürhoff, Swiss Finance
  Institute Research Paper 23-30 (2023; CEPR DP 20204, 2025): 28 % of
  finfluencers skilled, 16 % unskilled, 56 % anti-skilled; fading the
  anti-skilled earned ~1.2 % a month out of sample. Taken: score each source
  both ways and judge it only on out-of-sample, after-publication returns.

## Acceptance criteria

1. A feed read adds one row per new video, idempotently; a failed read or
   extraction loses nothing and is retried; a provider outage charges no
   title; the step stays within its time budget.
2. Extraction is schema-bound, tool-free and validated (symbol pattern,
   stance enum, known video ids).
3. A call's entry is the first close after its publish time in the
   instrument's own market; horizons 1/3/5; an outcome is stored only once
   its exit bar is final, and then never recomputed.
4. The review's facts carry the per-source summary; the prompt marks it
   shadow-only; no trading path reads it.
5. Tests are offline (feed, model and prices stubbed).
