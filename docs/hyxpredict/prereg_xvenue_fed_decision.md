# Pre-registration: cross-venue locked edge on the December 2026 Fed decision (XVenueLock v1)

**Registered 2026-12-02 20:37Z (commit `33a1c45`), BEFORE any price of these markets was
read and seven days before the window closes.** Both venues' books for
the five December buckets have been landing in the stream archive since
the 14:54Z restart of the same day (Kalshi's since 11-05); nothing below
was chosen with a quote, a trade, a candle or a spread of any of them in
view. The results section is appended after the read, unmodified. Same
discipline as `prereg_econ_claims_backtest.md`.

Strategy-verdicts queue item 4 ("Cross-venue arb -- measurement framing;
expect fee-wall null") was gated on two things: forward Polymarket books
and a hand-verified pair. The first opened today. This writes the
measurement down NOW because a registration written after a week of both
books is sitting in the archive is contaminated by whatever its author
glanced at while checking that the capture works. **It does not open the
second gate:** the scorer refuses to read a price until the user's
resolution-rule check has put the pair in `watchlist.json`.

## Disclosure: prior data contact

1. **Titles, close times, ids** of both venues' Fed-decision markets
   (11-27 lead list; `markets` table, backup slots). No price.
2. **Outcomes of settled meetings** (`research/central_bank_pair_outcomes.md`,
   11-27): 115 of 115 live Polymarket markets resolved as Kalshi's mapped
   bucket did over 36 past meetings; every move was 25 bps, so the bucket
   EDGES are untested. Results only, no price.
3. **Volume and liquidity, not price** (12-02 14:15Z run): the five
   December Polymarket markets rank 64 / 79 / 81 / 88 and past 100 by
   volume ($12.2-21.9M each, $0.3-1.5M resting). That read is why the
   books were added; it sets nothing below.
4. **This pass, counts and metadata only.** Row COUNTS per Kalshi ticker
   on the 12-02 03:30Z slot (two hours, `count(*)` by kind; all five
   December tickers have images and deltas); Kalshi's series fee type;
   and from Gamma, for the ten watchlist ids, the question, end date,
   token ids, tick size and fee schedule -- the script dropped every key
   containing price / bid / ask / spread / volume / liquidity before
   printing. No `price` or `qty` column of `book_events` was selected.
5. **The fee arithmetic.** The standing "~3c/share taker-taker at mid"
   expectation was priced on a 0.05 Polymarket rate. The venue's own
   schedule for these markets is 0.01 (below), so the wall at mid is
   ~2c and at a 5c tail ~0.4c. Read from the fee page and Gamma, not
   from a book.
6. **What the author knows without the archive:** that decision markets
   usually carry one near-certain bucket and several tails a few days
   out. Not which, and no level.

No quote of either venue has been compared with the other's, and no edge
of any kind has been computed for these markets.

## Hypothesis

At some instants between 2026-12-02 15:00Z and Kalshi's close, buying one
outcome of a December bucket on one venue and its complement on the other
costs less than the $1 the pair pays, after both taker fees, for a size
worth taking and for long enough that two orders sent when it appeared
would arrive while it is still there -- and this recurs across days and
buckets rather than at one news instant.

The null, which is the expectation: it does not. Either the fee wall and
the spreads leave no net lock, or what locks exist are flickers and
single-day dislocations.

**This is a measurement of two order books, not a trading simulation.**
It assumes nothing about which venue is right and takes no directional
position; it also models no legging risk (one leg filling without the
other), so a LEAD is an upper bound on what a trader would keep.

## Fixed configuration (binding)

- **Buckets** (a pair is a pair of IDS, never of titles; Polymarket
  lists duplicates under one title):

  | bucket | Kalshi ticker | Polymarket condition id | Polymarket title |
  |---|---|---|---|
  | cut25 | `KXFEDDECISION-26DEC-C25` | `0xf17ad24e…ceb10d0b8` | decrease 25 bps |
  | cut50 | `KXFEDDECISION-26DEC-C26` | `0xb9aee520…41cc651d` | decrease 50+ bps |
  | hold | `KXFEDDECISION-26DEC-H0` | `0x723822eb…4f1011c0` | no change |
  | hike25 | `KXFEDDECISION-26DEC-H25` | `0x8a419661…bf1a03d8` | increase 25 bps |
  | hike50 | `KXFEDDECISION-26DEC-H26` | `0xa5f8a445…1d8a5e3e` | increase 50+ bps |

  Full condition and token ids are `simulator.run_xvenue_fed.BUCKETS`
  (a test pins them to `watchlist.json`). The mapping is the one fixed
  on 11-27 before outcomes were compared: Polymarket "25 bps" = Kalshi
  "25bps"; "50+ bps" = Kalshi ">25bps". Whether those edges coincide is
  exactly the user's check.
- **Locks.** Two per bucket: `K-yes/P-no` (buy Kalshi YES, buy the
  Polymarket NO token) and `K-no/P-yes`. Ten in all. No basket across
  buckets, no maker leg.
- **Books.** Kalshi: `BookReplayer` on `book_events`; the ask ladder of
  an outcome is the other side's resting bids at `1 - p`. Polymarket:
  each token's own ask side, built from `snap` rows (a full image), a
  `void`/`book` row (an empty image) and `delta` rows (the new ABSOLUTE
  size at a level; measured on the wire 09-24). The venue sends no
  sequence number, so rows of one token sharing a `recv_ts` are applied
  as one group, image first; two deltas for one level inside a group
  cannot be ordered, and that token's book is UNKNOWN until its next
  image (counted in the report).
- **Coverage.** A `stream_gaps` row wipes its venue's books at its
  `started_at` (`kalshi`/`books` by shard, sparing an image newer than
  the gap; `polymarket`/`market`; `*` both). A lock is COVERED at an
  instant iff both of its books are known. A known book holding less
  than the size is covered with no lock.
- **Size.** 100 contracts on Kalshi and 100 shares on Polymarket, each
  leg walked up its ladder to exactly 100. No other size is scored.
- **Fees.** Kalshi: series `KXFEDDECISION` is
  `quadratic_with_maker_fees`, multiplier 1.0 -- taker `0.07 x C x P x
  (1-P)`, charged per price level filled and rounded UP to the cent per
  level, as the simulator charges a fill. Polymarket: the venue's own
  schedule for these ten markets, read from Gamma 2026-12-02 --
  `feeType economics_fees`, `feeSchedule {rate 0.01, exponent 1,
  takerOnly true}` -- taker `0.01 x C x p x (1-p)`, no rounding. Frozen:
  the operator re-reads `feeSchedule` at the read and reports a change
  as a deviation; nothing is re-scored. No rebate is credited.
- **Net edge** of a lock at an instant, per contract:
  `(100 - cost_K - fee_K - cost_P - fee_P) / 100`, evaluated once per
  distinct `recv_ts` after every row sharing it is applied.
- **Threshold.** `theta = 0.01` (1c net per contract, inclusive): one
  Kalshi tick, and room for what is not modelled (capital locked up to
  7.2 days, moving dollars between a bank and USDC).
- **Persistence.** A run is a maximal interval with net edge >= theta.
  It qualifies iff it lasts **at least 2.0 s** -- the two orders are
  sent when the run begins and must both arrive inside it. Clock:
  `recv_ts`, this box's receive time for both venues.
- **Opportunity.** Qualifying runs of one lock less than 60 s apart are
  ONE opportunity (a quote flickering around the threshold is one
  thing). An opportunity is dated by its start, UTC.
- **Late hours.** An opportunity starting in a clock hour the
  receive-lag ledger reads LATE (trades connection median >= 0.5 s
  behind the venue's send time; `hyxlab.lagledger`) is listed and NOT
  counted: the two books' relative timing is not trustworthy there.
  UNMEASURED hours count.
- **Window.** 2026-12-02 15:00:00Z to 2026-12-09 18:59:00Z (Kalshi's
  close, one minute before the statement; Polymarket's is 23:59Z).
  171 h 59 min. Books are built from 14:54:00Z so they are known at the
  start. A run open at the end closes there.
- **Source.** The first backup slot of `hyxstream.duckdb` taken an hour
  or more after the window's end. Never the live archive.
- **Code.** `simulator.xvenue` (arithmetic) and
  `simulator.run_xvenue_fed` (constants, gates, the read), committed
  with this document and proven on synthetic books only
  (`tests/test_xvenue.py`, `tests/test_run_xvenue_fed.py`).

## Gates (binding, mechanical)

The scorer checks both BEFORE it opens any file, and prints `GATED:` with
the reason otherwise:

1. **The user's rule check.** A bucket is scored only if
   `watchlist.json` `cross_venue_pairs` holds
   `["kalshi", <ticker>, "polymarket", <condition id>]`. Buckets the
   user does not verify are not scored and are named in the report; the
   thresholds below do not change with the number scored. Today the key
   is empty and the read prints
   `GATED: no registered bucket is in watchlist.json cross_venue_pairs`.
2. **A closed window on a slot.** `now >= 2026-12-09 18:59Z` and a
   covering slot exists.

`--watch` opens neither gate: it prints row counts and instants per
registered leg from the newest slot and selects no price or size column.

There is no deadline on gate 1. The books are in the archive and this
text is frozen; the read is the same whenever the pair is verified,
provided the rows are still held (`book_events` has no retention today;
a retention decision that would drop this window is a decision about
this registration too).

## Verdict (binding)

Let `N` be the counted opportunities over the scored locks, and
`covered` the mean over the scored locks of covered seconds / window
seconds.

- **INVALID-COVERAGE** if `covered < 0.50`. A window mostly missing
  cannot carry a null. The January meeting (below) becomes the primary.
- **LEAD** if `N >= 10` AND the opportunities start on `>= 3` distinct
  UTC dates AND in `>= 2` distinct buckets.
- **NULL** otherwise.

Why these: the decision this informs is whether to build Polymarket
fills into the simulator and spend the user's time on rule checks for
the whole central-bank class. One dislocation on one print day, or one
stale tail quote sitting for a week (ONE opportunity, however long),
does not justify either; ten separate ones on three days in two buckets
would.

**NULL** closes taker-taker cross-venue locks on central-bank decision
pairs: no smaller size, shorter persistence, lower threshold or other
meeting is read to rescue it, and the other banks' pairs are not
pursued under this idea. A maker-leg variant is a different idea with
its own registration.

**LEAD is not a PASS and licenses no capital.** It opens, in order: the
simulator's Polymarket fill path with legging modelled; a forward
registration of a TRADED rule on the January 2027 meeting, written
before that window; and only a pass of that, plus explicit user
authorization, reaches the capital question.

## Pre-declared descriptives (reported, no verdict weight)

Per lock: covered seconds; seconds with a lock at all; seconds with net
edge >= 0 and >= theta; seconds with GROSS edge >= 0 (both fees zero);
maximum net and gross edge; opportunities at persistence 0 s (the upper
bound) and 10 s; Polymarket groups made unknown by an unorderable
delta. Opportunities in LATE hours, listed. The ledger's `receive lag:`
line over the window.

## The January 2027 meeting is reserved

`KXFEDDECISION-27JAN-{C25,C26,H0,H25,H26}` against the five January
condition ids in `polymarket_book_markets`, same constants, window the
last 171 h 59 min before Kalshi's 2027-01-27 18:59Z close (from
2027-01-20 15:00Z). It is read as the PRIMARY if December is
INVALID-COVERAGE; it is the subject of the forward traded-rule
registration if December is LEAD; **it is not read at all if December
is NULL.** No price of the January markets is read by this
registration's December scorer.

## Known limits, stated before the read

- **The Polymarket book is the international CLOB's.** Whether a given
  trader may trade it, and whether Polymarket's US exchange lists these
  markets on a different book, is outside this measurement.
- **No legging risk, no queue, no market impact beyond the walked
  ladder.** Both legs fill at the displayed book; real two-venue
  execution keeps less.
- **Resolution timing.** Kalshi settles within hours; Polymarket through
  UMA, possibly a day or more later. Capital is locked across both.
- **`recv_ts` is this box's clock on a shared uplink.** A path stall
  delays both venues' frames, not identically; the LATE-hour rule is the
  only correction applied.
- **The disk.** On the day of registration the archive's disk had 56 GB
  free and a digest reading of `first ENOSPC in 2.8 d`; an outage like
  11-29..12-02 inside the window is what INVALID-COVERAGE is for.

## Results

_Not read. `python -m simulator.run_xvenue_fed` on 2026-12-02 20:28Z:_
`GATED: no registered bucket is in watchlist.json cross_venue_pairs`.
