"""Cross-venue locked-edge arithmetic: two books, one question, no trade.

The registered measurement this serves is
`docs/hyxpredict/prereg_xvenue_fed_decision.md`; every constant that
decides a verdict lives in `simulator.run_xvenue_fed`, not here. This
module is the part that can be proven on synthetic books before a single
archived price is read:

- `PolyBooks`: Polymarket CLOB books from archived `book_events` rows. The
  venue sends no sequence numbers and a frame's rows share one `recv_ts`,
  so the unit applied is the GROUP of one token's rows at one instant.
- `kalshi_asks`: the ask ladder of a Kalshi outcome from `BookReplayer`'s
  bid-only book (buying YES lifts the NO bids, and vice versa).
- `lock_state`: the cost of buying one outcome on one venue and its
  complement on the other, both legs walked to the registered size, fees
  in -- what is left of the $1 the pair pays if the two venues resolve
  alike. It never assumes they do; the caller's gate is where that lives.
- `timeline` / `opportunities` / `covered_seconds`: the piecewise-constant
  series of that state per lock, the runs of it that lasted long enough
  for two orders to arrive, and how much of the window both books were
  known for.

A lock is `<bucket>:K-yes/P-no` (Kalshi YES + Polymarket NO) or
`<bucket>:K-no/P-yes`.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from itertools import groupby

from hyxlab.fees import FeeModel
from hyxlab.streamstore import BookEvent
from simulator.bookreplay import BookReplayer

#: Asks, cheapest first: (price, quantity on offer).
Ladder = list[tuple[float, float]]

#: Float noise guard on "edge >= theta": prices are cents and mills.
EPS = 1e-9

DIRECTIONS = ("K-yes/P-no", "K-no/P-yes")


@dataclass(frozen=True)
class Bucket:
    """One outcome listed on both venues. A pair of IDS, never of titles."""

    name: str
    kalshi: str  # market ticker
    poly_condition: str
    poly_yes: str  # CLOB token id
    poly_no: str

    def locks(self) -> tuple[str, str]:
        return (f"{self.name}:{DIRECTIONS[0]}", f"{self.name}:{DIRECTIONS[1]}")


@dataclass(frozen=True)
class Gap:
    """One `stream_gaps` row: coverage broke at `started_at`."""

    started_at: datetime
    venue: str  # 'kalshi' | 'polymarket' | '*'
    shard: int | None = None


@dataclass(frozen=True)
class Point:
    """A lock's state from `ts` until the lock's next point.

    `covered` is False while either leg's book is unknown. `edge` is the
    net dollars per contract left after both legs and both fees, or None
    when the books are known and do not hold the registered size (no lock
    exists; that is a covered instant, not a missing one).
    """

    ts: datetime
    covered: bool
    edge: float | None


@dataclass(frozen=True)
class Opportunity:
    lock: str
    start: datetime
    end: datetime
    peak: float  # best net edge inside it
    runs: int  # qualifying runs merged into it

    @property
    def bucket(self) -> str:
        return self.lock.split(":", 1)[0]


class PolyBooks:
    """Polymarket books keyed by CLOB token, built from archived rows.

    `snap` rows are a full image (they replace the book), a `void` row
    whose side is `book` is an EMPTY image, and a `delta` row is the new
    ABSOLUTE size at its level (0 removes it; measured against the live
    wire, see `collector.venues.polymarket_ws`). With no sequence number,
    two deltas for one level inside one group cannot be ordered: the book
    is then unknown until its next image, and counted in `ambiguous`.
    """

    def __init__(self) -> None:
        self._books: dict[str, dict[str, dict[float, float]]] = {}
        self.ambiguous = 0

    def invalidate(self) -> None:
        self._books.clear()

    def apply_group(self, token: str, rows: Sequence[BookEvent]) -> None:
        """Apply every row of `token` that shares one `recv_ts`."""
        snaps = [r for r in rows if r.kind == "snap"]
        if snaps or any(r.kind == "void" and r.side == "book" for r in rows):
            book: dict[str, dict[float, float]] = {"bid": {}, "ask": {}}
            for r in snaps:
                if r.side in book and r.qty > 0:
                    book[r.side][r.price] = r.qty
            self._books[token] = book
        known = self._books.get(token)
        if known is None:
            return  # unknown book; wait for an image
        seen: set[tuple[str, float]] = set()
        for r in rows:
            if r.kind != "delta" or r.side not in known:
                continue
            level = (r.side, r.price)
            if level in seen:
                self._books.pop(token, None)
                self.ambiguous += 1
                return
            seen.add(level)
            if r.qty > 0:
                known[r.side][r.price] = r.qty
            else:
                known[r.side].pop(r.price, None)

    def asks(self, token: str) -> Ladder | None:
        """The token's ask ladder, cheapest first; None while unknown."""
        book = self._books.get(token)
        if book is None:
            return None
        return sorted(book["ask"].items())


def kalshi_asks(replayer: BookReplayer, ticker: str, outcome: str) -> Ladder | None:
    """Ask ladder for buying `outcome` ('yes' | 'no'); None while unknown.

    Kalshi's book is bids only: a resting NO bid at `p` is an offer of YES
    at `1 - p`, for the same quantity.
    """
    depth = replayer.depth(ticker)
    if depth is None:
        return None
    resting = depth["no" if outcome == "yes" else "yes"]
    return sorted((round(1.0 - p, 4), q) for p, q in resting)


def walk(asks: Ladder | None, qty: float) -> list[tuple[float, float]] | None:
    """Fills for buying `qty` up the ladder; None if it holds less."""
    need = qty
    fills: list[tuple[float, float]] = []
    for price, on_offer in asks or ():
        take = min(need, on_offer)
        if take > 0:
            fills.append((price, take))
            need -= take
        if need <= EPS:
            return fills
    return None


def leg_cost(fills: Sequence[tuple[float, float]], fee: FeeModel) -> float:
    """Dollars paid for the fills, taker fee in, charged per level filled
    (each level's fee rounded as the venue's model rounds one fill -- the
    way the simulator charges it, and the costly side of Kalshi's cent
    rounding)."""
    return sum(p * q + fee.fee(p, q, taker=True) for p, q in fills)


def lock_state(
    k_asks: Ladder | None,
    p_asks: Ladder | None,
    qty: float,
    k_fee: FeeModel,
    p_fee: FeeModel,
) -> tuple[bool, float | None]:
    """(covered, net edge per contract) for one lock at one instant."""
    if k_asks is None or p_asks is None:
        return False, None
    k_fills, p_fills = walk(k_asks, qty), walk(p_asks, qty)
    if k_fills is None or p_fills is None:
        return True, None
    return True, (qty - leg_cost(k_fills, k_fee) - leg_cost(p_fills, p_fee)) / qty


def timeline(
    events: Iterable[BookEvent],
    gaps: Iterable[Gap],
    buckets: Sequence[Bucket],
    *,
    qty: float,
    k_fee: FeeModel,
    p_fee: FeeModel,
    poly: PolyBooks | None = None,
) -> dict[str, list[Point]]:
    """Every lock's state changes over `events` (both venues, `recv_ts`
    ascending, one Kalshi image's rows adjacent).

    A lock is evaluated once per instant, after EVERY row sharing that
    `recv_ts` is applied -- a half-applied image is a book that never
    existed. A gap wipes its venue's books AT its `started_at` (the last
    row archived before the break), so the dead interval reads uncovered
    instead of carrying the pre-break state across it; Kalshi gaps honour
    the shard and spare an image newer than the gap, as every other replay
    here does (`BookReplayer.invalidate`).
    """
    replayer = BookReplayer()
    poly = PolyBooks() if poly is None else poly
    by_kalshi = {b.kalshi: b for b in buckets}
    by_token = {t: b for b in buckets for t in (b.poly_yes, b.poly_no)}
    out: dict[str, list[Point]] = {lock: [] for b in buckets for lock in b.locks()}

    def evaluate(ts: datetime, touched: Iterable[Bucket]) -> None:
        for b in touched:
            states = (
                lock_state(
                    kalshi_asks(replayer, b.kalshi, "yes"), poly.asks(b.poly_no), qty, k_fee, p_fee
                ),
                lock_state(
                    kalshi_asks(replayer, b.kalshi, "no"), poly.asks(b.poly_yes), qty, k_fee, p_fee
                ),
            )
            for lock, (covered, edge) in zip(b.locks(), states, strict=True):
                series = out[lock]
                if series and (series[-1].covered, series[-1].edge) == (covered, edge):
                    continue
                if series and series[-1].ts == ts:
                    series[-1] = Point(ts, covered, edge)
                else:
                    series.append(Point(ts, covered, edge))

    def break_at(gap: Gap) -> None:
        if gap.venue in ("kalshi", "*"):
            replayer.invalidate(before=gap.started_at, shard=gap.shard)
        if gap.venue in ("polymarket", "*"):
            poly.invalidate()
        evaluate(gap.started_at, buckets)

    pending = sorted(gaps, key=lambda g: g.started_at)
    gi = 0
    for ts, group in groupby(events, key=lambda e: e.recv_ts):
        while gi < len(pending) and pending[gi].started_at <= ts:
            break_at(pending[gi])
            gi += 1
        touched: dict[str, Bucket] = {}
        poly_rows: dict[str, list[BookEvent]] = {}
        for e in group:
            if e.venue == "kalshi":
                if e.market_id in by_kalshi:
                    replayer.apply(e)
                    touched[by_kalshi[e.market_id].name] = by_kalshi[e.market_id]
            elif e.market_id in by_token:
                poly_rows.setdefault(e.market_id, []).append(e)
        for token, rows in poly_rows.items():
            poly.apply_group(token, rows)
            touched[by_token[token].name] = by_token[token]
        evaluate(ts, touched.values())
    while gi < len(pending):
        break_at(pending[gi])
        gi += 1
    return out


def clip(points: Sequence[Point], start: datetime, end: datetime) -> list[Point]:
    """The series restricted to [start, end): the state in force at
    `start` (uncovered if nothing preceded it), then every later change."""
    state = Point(start, False, None)
    out: list[Point] = []
    for p in points:
        if p.ts <= start:
            state = Point(start, p.covered, p.edge)
        elif p.ts < end:
            out.append(p)
    return [state, *out]


def covered_seconds(points: Sequence[Point], end: datetime) -> float:
    """Seconds of [points[0].ts, end) with both books known."""
    total = 0.0
    for p, nxt in zip(points, [*points[1:], None], strict=True):
        stop = end if nxt is None else nxt.ts
        if p.covered:
            total += (stop - p.ts).total_seconds()
    return total


def opportunities(
    lock: str,
    points: Sequence[Point],
    end: datetime,
    *,
    theta: float,
    persist: timedelta,
    cooldown: timedelta,
) -> list[Opportunity]:
    """Runs of net edge >= `theta` that lasted at least `persist` -- long
    enough that two orders sent when the run began arrive inside it --
    with runs of one lock less than `cooldown` apart merged into one (a
    quote flickering around the threshold is one opportunity, not many).
    """
    runs: list[tuple[datetime, datetime, float]] = []
    start: datetime | None = None
    peak = 0.0
    for p, nxt in zip(points, [*points[1:], None], strict=True):
        stop = end if nxt is None else nxt.ts
        if p.covered and p.edge is not None and p.edge >= theta - EPS:
            if start is None:
                start, peak = p.ts, p.edge
            peak = max(peak, p.edge)
            if nxt is None:
                runs.append((start, stop, peak))
        elif start is not None:
            runs.append((start, p.ts, peak))
            start = None
    merged: list[Opportunity] = []
    for a, b, pk in runs:
        if b - a < persist:
            continue
        if merged and a - merged[-1].end < cooldown:
            last = merged[-1]
            merged[-1] = Opportunity(lock, last.start, b, max(last.peak, pk), last.runs + 1)
        else:
            merged.append(Opportunity(lock, a, b, pk, 1))
    return merged
