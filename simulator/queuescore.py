"""Maker calibration bracket: crossing rule vs queue-position bounds.

    python -m simulator.queuescore [--hours 24] [--markets N] [--qty 5]

Walks archived Kalshi windows with a deterministic join-the-touch
virtual maker (GTC bid at the current best yes-bid, one order per
market at a time, 30-min lifetime, 10-min re-arm) and scores every
resting interval under BOTH fill models:

- the sim's conservative crossing rule (fills when the ask reaches the
  limit; what backtests award today), and
- FIFO queue-position bounds from L2 deltas + the trade tape
  (simulator/queuebounds.py): pessimistic and optimistic fills.

The output bracket is the maker analogue of the taker divergence
report: how much the crossing rule under- or over-awards against what
the queue evidence supports. Ledger-only; nothing is traded.

Known v1 simplifications: coverage gaps aren't specially handled inside
an order's lifetime (orders are 30-min capped, and gap-heavy windows
show up as unmatched noise, not bias); the crossing rule is evaluated
once per snapshot at full remaining qty capped at displayed ask size.

Coverage note: by default markets are the top-N Kalshi series by stream
trade-print count. In practice these are dominated by `KXHIGH*` weather
high-temp markets (the most-active stream series), so the default
bracket's conclusions generalize to weather high-temp — the report's
`market_composition` field records the actual series mix per run. To
validate a maker registration in another category, pass `--series`
(e.g. `--series KXCPI,KXCPIYOY,KXFED`) to run the bracket against that
category's markets and close the coverage gap.
"""

from __future__ import annotations

import argparse
import json
import math
import shutil
import time
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

from hyxlab import lagledger
from hyxlab.memcap import rss_anon_mb
from hyxlab.scratch import duck_scratch_dir
from hyxlab.store import (
    attach_wait_block,
    attach_wait_line,
    held_attach,
    reset_attach_waits,
)
from hyxlab.streamstore import BookEvent

# `ARCHIVE_POOL` is re-exported: `bookreplay.copy_out`'s note names it here.
from simulator.archivepool import ARCHIVE_POOL as ARCHIVE_POOL
from simulator.archivepool import archive_pool
from simulator.bookreplay import (
    BOOK_GAPS,
    BookReplayer,
    copy_out,
    replay_snapshots,
    scratch_rows,
)
from simulator.queuebounds import QueueTracker, consuming_print

STREAM_DB = "data/hyxstream.duckdb"
LIFETIME = timedelta(minutes=30)
COOLDOWN = timedelta(minutes=10)


@dataclass
class VirtualOrder:
    market_id: str
    side: str
    price: float
    qty: float
    placed: datetime
    tracker: QueueTracker
    crossed_at: datetime | None = None
    crossed_qty: float = 0.0

    def summary(self) -> dict:
        t = self.tracker
        return {
            "market_id": self.market_id,
            "price": self.price,
            "placed": str(self.placed),
            "crossing_fill": self.crossed_qty,
            "crossing_at": str(self.crossed_at) if self.crossed_at else None,
            "fills_pess": t.filled_pess,
            "fills_opt": t.filled_opt,
            "pess_at": str(t.fill_events[0][0]) if t.fill_events else None,
        }


def order_key(o: VirtualOrder) -> list:
    """Identity of a virtual order across runs: same market, same seat time,
    same limit. Deterministic, so two runs whose windows overlap re-derive
    byte-identical keys for the orders they share."""
    return [o.market_id, str(o.placed), o.price]


def _underlying_nets(report: dict) -> dict[str, int]:
    """Per-underlying net disagreement of an archived report, keyed by event."""
    conc = report.get("concentration") or {}
    rows = conc.get("per_underlying")
    if not isinstance(rows, list):
        return {}
    return {
        r["event_ticker"]: r["net"]
        for r in rows
        if isinstance(r, dict) and "event_ticker" in r and "net" in r
    }


#: Series prefixes that make a bracket a WEATHER reading.
WEATHER_PREFIXES = ("KXHIGH", "KXLOW")
#: ... an ECON reading: the series `--series` has targeted since 08-06. Every
#: one of the 22 archived econ brackets through 2026-11-25 holds these and
#: nothing else.
ECON_PREFIXES = ("KXCPI", "KXFED", "KXU3", "KXJOBLESSCLAIMS", "KXPAYROLLS")
#: ... a SPORTS reading: a league's name inside the series (`KXNFLGAME`,
#: `KXNCAAFGAME`, `KXNBAGAME`). Anything none of the three lists claims is
#: `other`, and says so rather than joining a named family.
SPORTS_MARKERS = ("NFL", "NBA", "NCAA", "NHL", "MLB", "UFC")


def series_family(composition: dict | None) -> str | None:
    """`weather` when weather series hold the MAJORITY of a report's orders;
    otherwise whichever of `econ`, `sports` and `other` holds the most of
    them (a tie goes to the earlier name); `None` for a report that scored
    nothing.

    THE REGRESSION (2026-10-07). Both sequence filters below used to call two
    reports comparable when their compositions shared ANY series. That kept
    weather and econ apart only while no run mixed them, and the 2026-10-07
    default width-24 run did -- `KXHIGHNY 891, KXHIGHMIA 375, KXCPIYOY 342`.
    Its `direction_stability` then read the 09-16 ECON bracket as its prior
    reading and printed `significant -2` (two econ market-tier verdicts
    disappearing, in a weather trajectory), and the econ run that followed
    named the weather run as its `prior_report`. One shared strike was enough
    to splice two populations, which is the movement-out-of-a-flag the
    stability docstring forbids. A plurality cannot be held by both families,
    and it is computable from every archived report -- none of which records
    the `--series` it was run with.

    THE SAME SPLICE, THIRD POPULATION (2026-12-04). The fix above answered
    `weather` or else `econ`, which was every population the bracket had seen.
    The default top-24 by prints stopped being weather once the game markets
    carried deltas: the 12-03 slot's unfiltered run scored `KXNFLGAME 3380,
    KXNCAAFGAME 189, KXNBAGAME 169, KXBTC15M 9`, was filed `econ`, took
    thirteen econ readings as its trajectory, and the econ run after it
    printed `significant -4, underlyings -10` against it. "Not weather" is
    not a family. The weather test is unchanged and every archived report
    keeps the family it had (30 weather, 22 econ through 11-25)."""
    if not composition:
        return None
    total = sum(composition.values())
    weather = sum(n for k, n in composition.items() if k.startswith(WEATHER_PREFIXES))
    if 2 * weather > total:
        return "weather"
    econ = sum(n for k, n in composition.items() if k.startswith(ECON_PREFIXES))
    sports = sum(
        n
        for k, n in composition.items()
        if not k.startswith(WEATHER_PREFIXES + ECON_PREFIXES)
        and any(mark in k for mark in SPORTS_MARKERS)
    )
    rest = {"econ": econ, "sports": sports, "other": total - weather - econ - sports}
    return max(rest, key=rest.get)


def independence_vs_prior(
    out_dir: Path, orders: list[VirtualOrder], composition: dict, conc: dict
) -> dict:
    """How much of this run's evidence is NEW since the last comparable run.

    The window is trailing (`max(recv_ts) - N hours`), so re-running sooner
    than `--hours` re-scores orders the prior run already counted. A 336h
    econ bracket re-run 18h later shares ~90% of its orders; consecutive
    readings then agree because they are largely the same measurement, not
    because a signal confirmed. Weather brackets escape this only
    incidentally — `KXHIGH*` markets expire daily, so the top-N market set
    churns on its own.

    The immediate prior is the most recent report of the same `series_family`,
    which keeps weather and econ sequences from being compared to each other.
    The `*_vs_all` union is wider on purpose: it takes EVERY prior that shares
    a series, because an order a weather run already scored is not new
    evidence for the econ run that scores it again (2026-10-07: 342
    `KXCPIYOY` orders in both). Novelty is the side that must not be
    inflated, so its union errs toward overlap. Returns null counts when there
    is no comparable prior run.

    "New since the last run" is NOT "never scored before", because the scored
    market set is only the top-N by print count (`select_markets`) and that
    set churns: a strike that drops out of one run's top-N and returns in the
    next reads as fresh evidence against the immediate prior while an older
    run already counted it. Measured over the archive, this inflates
    `new_share` by up to ~1.9x on econ re-runs (07-24 0.265 vs 0.137 honest,
    driven by 262 `KXCPI-26JUL-T-0.1` orders absent from the prior top-N).
    `*_vs_all` therefore compares against the union of EVERY comparable prior
    and is the honest novelty read; `new_share` is kept unchanged for
    cross-report comparability with reports written before this tier.

    AND ORDER-LEVEL NOVELTY IS THE WRONG GRANULARITY FOR THE TEST IT IS READ
    TO JUSTIFY. Every `new_share` here counts ORDERS, but the direction verdict
    the reader reaches for is a sign test whose draw is an UNDERLYING -- and
    the two move independently. Measured on the first deliberately spaced pair
    (08-29 and 09-12 width-24 econ, windows 336h apart by construction so that
    `new_share_vs_all` would reach 1.0): it did reach exactly 1.0, 0 orders
    shared, while **5 of the 7 underlyings were the same events**, leaning the
    same way in both runs (KXU3-26AUG -32/-24, KXCPI-26AUG -18/-22,
    KXCPIYOY-26AUG -11/-75, KXFED-26SEP +8/+10). A pair of readings can be
    perfectly order-disjoint and still be five CPI/jobs prints agreeing with
    themselves on fresh quotes. So `units` re-runs the same novelty question
    at the tier the sign test actually samples, and `units.repeat_sign` counts
    how many shared underlyings kept their sign -- the quantity that says a
    "replication" is the same events restated. Spacing runs by `--hours` buys
    order independence only; underlying independence needs the EVENTS to roll
    over, which for monthly econ prints is a far longer clock.
    """
    keys = {tuple(order_key(o)) for o in orders}
    nets_here = {u["event_ticker"]: u["net"] for u in conc.get("per_underlying") or []}
    prior_name, prior_keys, prior_nets = None, None, None
    union: set[tuple] = set()
    union_units: set[str] = set()
    n_priors = 0
    family = series_family(composition)
    for path in sorted(out_dir.glob("*.json"), reverse=True):
        try:
            prior = json.loads(path.read_text())
        except (OSError, json.JSONDecodeError):
            continue
        if not set(prior.get("market_composition", {})) & set(composition):
            continue
        prior_keys_here = {
            (d["market_id"], d["placed"], d["price"]) for d in prior.get("orders_detail", [])
        }
        nets_there = _underlying_nets(prior)
        if prior_keys is None and series_family(prior.get("market_composition")) == family:
            prior_name, prior_keys, prior_nets = path.name, prior_keys_here, nets_there
        union |= prior_keys_here
        union_units |= set(nets_there)
        n_priors += 1
    if prior_keys is None:
        return {
            "prior_report": None,
            "orders_new": None,
            "orders_shared": None,
            "new_share": None,
            "priors_compared": 0,
            "orders_new_vs_all": None,
            "new_share_vs_all": None,
            "units": _unit_independence(nets_here, None, set()),
        }
    new = len(keys - prior_keys)
    new_all = len(keys - union)
    return {
        "prior_report": prior_name,
        "orders_new": new,
        "orders_shared": len(keys & prior_keys),
        "new_share": round(new / len(keys), 4) if keys else None,
        "priors_compared": n_priors,
        "orders_new_vs_all": new_all,
        "new_share_vs_all": round(new_all / len(keys), 4) if keys else None,
        "units": _unit_independence(nets_here, prior_nets, union_units),
    }


def _unit_independence(
    nets_here: dict[str, int], prior_nets: dict[str, int] | None, union_units: set[str]
) -> dict:
    """The same novelty question at the tier the sign test samples.

    `shared_leaning` is restricted to underlyings that lean in BOTH runs, since
    a unit with net 0 in either has no sign to repeat; `same_sign` over that set
    is the count that decides whether a repeated verdict is a second look or a
    louder first one. Returns nulls (never zeros) when there is no comparable
    prior, for the reason `_verdict_point` returns None: an absent comparison
    plotted as a measured zero reads as perfect novelty, which is the claim
    this block exists to refuse.
    """
    here = set(nets_here)
    if prior_nets is None:
        return {
            "tier": "underlying",
            "here": len(here),
            "shared_with_prior": None,
            "new_vs_prior": None,
            "new_share_vs_prior": None,
            "new_vs_all": None,
            "new_share_vs_all": None,
            "repeat_sign": None,
        }
    shared = here & set(prior_nets)
    leaning = {u for u in shared if nets_here[u] != 0 and prior_nets[u] != 0}
    same = sum(1 for u in leaning if (nets_here[u] > 0) == (prior_nets[u] > 0))
    new_units = here - set(prior_nets)
    new_units_all = here - union_units
    return {
        "tier": "underlying",
        "here": len(here),
        "shared_with_prior": len(shared),
        "new_vs_prior": len(new_units),
        "new_share_vs_prior": round(len(new_units) / len(here), 4) if here else None,
        "new_vs_all": len(new_units_all),
        "new_share_vs_all": round(len(new_units_all) / len(here), 4) if here else None,
        "repeat_sign": {
            "shared_leaning": len(leaning),
            "same_sign": same,
            "opposite_sign": len(leaning) - same,
            "repeated": sorted(leaning),
        },
    }


def event_ticker(market_id: str) -> str:
    """The Kalshi EVENT a market belongs to: `SERIES-EVENT-STRIKE` -> `SERIES-EVENT`.

    Every strike on one event resolves off a single underlying path — the three
    `KXHIGHNY-26JUL28-B{77.5,79.5,81.5}` brackets are one New York temperature,
    and `KXCPI-26JUL-T{-0.1,0.0,0.1}` is one CPI print. Split from the LEFT, not
    with `rsplit`: strike suffixes can themselves contain '-' (`...-T-0.1`),
    while Kalshi series tickers do not.
    """
    return "-".join(market_id.split("-", 2)[:2])


SIGN_ALPHA = 0.05

# Every value `_direction_tier` can return for `status`. Exhaustive on purpose:
# `direction_verdict` counts over this list, so the counts partition the four
# tier x bound readings by construction and a new status cannot be added
# without the partition test noticing.
DIRECTION_STATUSES = (
    "significant_over",
    "significant_under",
    "not_significant",
    "underpowered",
    "no_direction",
)


def sign_test_p(agreeing: int, decisive: int) -> float:
    """One-sided binomial sign test: P(X >= agreeing | X ~ Bin(decisive, 0.5)).

    The null is "the fill models disagree in a direction that is a coin flip per
    independent unit". Returns 1.0 when nothing leans, which is the honest read
    of a run with no direction to test.
    """
    if decisive <= 0:
        return 1.0
    agreeing = max(agreeing, 0)
    return sum(math.comb(decisive, i) for i in range(agreeing, decisive + 1)) / 2**decisive


def _direction_tier(nets: dict[str, int], agg: int) -> dict:
    """Shared over/under/tied split, majority test and sign test for one unit.

    `robust` is a BARE-MAJORITY test and that is much weaker than it reads: with
    an odd number of leaning units a strict majority always exists, so at k=3 —
    the default weather bracket's usual shape — it can only fail when the
    aggregate sign contradicts the unit majority. Measured over the 34-run
    archive it fires on 24 runs, 10 of them at a sign-test p of exactly 0.50.

    `sign_p` is therefore reported alongside it, and `min_sign_p` = 2^-k is the
    p this run would have produced had EVERY leaning unit agreed — the run's
    power ceiling. When `min_sign_p` > SIGN_ALPHA the run could not have
    produced a significant direction whatever the data did, which is a property
    of the bracket's configuration (top-N markets) and not of the fill models.

    `significant` is a BOOLEAN over outcomes that mean opposite things, which is
    the failure the atlas quoted tier hit (mistakes #32). It reads False for a
    run that tested a direction and found none (evidence AGAINST a fill-model
    bias) and for a run that could not have found one whatever the data did (NO
    evidence either way) — and the econ bracket has printed both: 2026-08-06 at
    4 underlyings, min_sign_p 0.0625 > 0.05, was structurally incapable of a
    verdict, while 2026-08-25 at 5 underlyings, min_sign_p 0.03125, genuinely
    tested and found nothing. `status` separates them and PARTITIONS the tier:

    - `no_direction`   — the aggregate is zero, so there is no sign to test;
    - `underpowered`   — `min_sign_p` > SIGN_ALPHA: no evidence either way;
    - `significant_over` / `significant_under` — tested, p <= SIGN_ALPHA;
    - `not_significant` — tested with the power to reject, and did not.

    `significant` itself is left exactly as it was, for cross-report
    comparability, per the day-tier / overlap-tier / quoted-tier precedent;
    `status` is a strict refinement of it, asserted as such in the tests.

    The `min_sign_p > SIGN_ALPHA` boundary is checked and UNREACHABLE: min_sign_p
    is 2^-k for integer k, which never equals 0.05, so `>` and `>=` are the same
    predicate here and a mutation between them survives the suite. Recorded
    rather than pinned with a fixture that cannot exist.
    """
    over = sum(1 for v in nets.values() if v > 0)
    under = sum(1 for v in nets.values() if v < 0)
    decisive = over + under
    agreeing = over if agg > 0 else under if agg < 0 else 0
    abs_total = sum(abs(v) for v in nets.values())
    sign_p = sign_test_p(agreeing, decisive) if agg != 0 else 1.0
    min_sign_p = sign_test_p(decisive, decisive) if decisive else None
    if agg == 0 or min_sign_p is None:
        status = "no_direction"
    elif min_sign_p > SIGN_ALPHA:
        status = "underpowered"
    elif sign_p <= SIGN_ALPHA:
        status = "significant_over" if agg > 0 else "significant_under"
    else:
        status = "not_significant"
    return {
        "units": len(nets),
        "abs_net": abs_total,
        "top_net_share": (
            round(max(abs(v) for v in nets.values()) / abs_total, 4) if abs_total else None
        ),
        "net_over": over,
        "net_under": under,
        "net_tied": len(nets) - decisive,
        "robust": agg != 0 and agreeing * 2 > decisive,
        "sign_p": round(sign_p, 6),
        "min_sign_p": None if min_sign_p is None else round(min_sign_p, 6),
        "significant": agg != 0 and sign_p <= SIGN_ALPHA,
        "status": status,
    }


def direction_verdict(concentration: dict, strict: dict) -> dict:
    """Collect the four direction readings into counts that PARTITION them.

    The bracket produces four direction readings — market and underlying, each
    against the pessimistic floor and the optimistic ceiling — and each of them
    used to be summarised by one boolean whose False collapsed "tested, no
    direction" into "could not have found one". Counting the tri-state statuses
    over `DIRECTION_STATUSES` makes the arithmetic itself the guard: the counts
    sum to 4, so a reading that carries no evidence can no longer be read as a
    measurement that came back empty. Same construction as the atlas
    `quoted_verdict` (mistakes #32).

    `powered` is the number of readings that could have rejected the coin-flip
    null at all. When it is 0, this run says nothing about fill-model direction
    however large `net_disagreement` looks — that is a property of the top-N
    market selection, not of the data.
    """
    readings = {
        "market_pess": concentration["direction_market_status"],
        "market_opt": strict["direction_market_status"],
        "underlying_pess": concentration["direction_underlying_status"],
        "underlying_opt": strict["direction_underlying_status"],
    }
    counts = dict.fromkeys(DIRECTION_STATUSES, 0)
    for status in readings.values():
        counts[status] += 1
    powered = sum(1 for v in readings.values() if v not in ("underpowered", "no_direction"))
    return {
        "readings": readings,
        "counts": counts,
        "readings_total": len(readings),
        "powered": powered,
        "significant": counts["significant_over"] + counts["significant_under"],
    }


# The verdict fields whose stability across readings is tracked, mapped to the
# status set that must PARTITION them. Enumerated on purpose: a second verdict
# field must be registered here to be tracked at all, which is the arithmetic
# guard mistakes #37 asked for -- a `*_verdict` shipped without an entry is a
# field nobody compares across time.
VERDICT_FIELDS = {"direction_verdict": DIRECTION_STATUSES}


def _reading_fingerprint(report: dict) -> str:
    """Identity of the DATA a bracket run scored: its set of virtual orders.

    Two reports over the same orders are one measurement, not two — the 08-03
    pair was a re-run minutes after shipping a tier. Counting report FILES
    would give every such pair a guaranteed-identical verdict step and bias the
    trajectory toward stable, the same unit-of-counting class as
    `new_share_vs_all` and `_distinct_readings` in the atlas. The order key is
    the one `independence_vs_prior` already uses, so a report is comparable to
    itself across both fields.
    """
    keys = sorted(
        (d["market_id"], d["placed"], d["price"]) for d in report.get("orders_detail", [])
    )
    return json.dumps(keys)


def _verdict_point(report: dict, field: str, statuses: tuple) -> dict | None:
    """One reading of a verdict, or None if the report is SILENT about it.

    `direction_verdict` shipped 2026-08-25, 34 runs into the archive: every
    older report has NO OPINION on these counts. Filling them with zeros would
    read as 33 consecutive readings that tested a fill-model direction and
    found none — which is #32's defect on a time axis, an absent measurement
    plotted as a measured zero, and precisely the reading the field was added
    to prevent.
    """
    v = report.get(field)
    if not isinstance(v, dict):
        return None
    counts = v.get("counts")
    if not isinstance(counts, dict) or set(counts) != set(statuses):
        return None
    conc = report.get("concentration") or {}
    strict = report.get("concentration_strict") or {}
    return {
        "generated_at": report.get("generated_at"),
        "counts": {s: counts[s] for s in statuses},
        "powered": v.get("powered"),
        "significant": v.get("significant"),
        # The population, published NEXT TO the counts and never inferred from
        # them. `direction_verdict` always partitions exactly four readings, so
        # unlike the atlas tiers its denominator cannot move — what moves is the
        # POWER those four readings had, and that is a property of how many
        # independent units the top-N selection reached, not of the fill models
        # (mistakes #35). A run going powered 0 -> 4 changed its market
        # selection; the counts alone cannot say so.
        "orders": report.get("orders"),
        "window_hours": report.get("window_hours"),
        "units": {"markets": conc.get("markets"), "underlyings": conc.get("underlyings")},
        # How many of those underlyings the PRIOR reading had not already
        # sampled. `units` alone cannot say: two runs both reading 7
        # underlyings print an identical `underlyings 0` delta whether the
        # events rolled over completely or not at all, and the second case is
        # the same five CPI prints re-measured. Absent (None) on reports
        # written before this tier, never 0 -- 0 here means "no new events",
        # which is the opposite of "not measured".
        "unit_novelty": ((report.get("independence") or {}).get("units") or {}).get("new_vs_prior"),
        "unit_repeat_same_sign": (
            ((report.get("independence") or {}).get("units") or {}).get("repeat_sign") or {}
        ).get("same_sign"),
        # per reading, because the ceiling is 2^-decisive and `decisive` differs
        # between the floor and the ceiling: the two bounds lean different
        # numbers of units.
        "min_sign_p": {
            "market_pess": conc.get("market_min_sign_p"),
            "market_opt": strict.get("market_min_sign_p"),
            "underlying_pess": conc.get("underlying_min_sign_p"),
            "underlying_opt": strict.get("underlying_min_sign_p"),
        },
        "composition": report.get("market_composition"),
    }


def direction_stability(out_dir: Path, current: dict) -> dict:
    """Is the bracket's "0 significant" a growing null, or one reading restated?

    `direction_verdict` partitions four readings within ONE run. Across runs it
    prints the same sentence — "0 significant, N powered" — whether the bracket
    is gaining power on econ or has just swapped to a weather market set that
    never had any. That comparison has lived only in the pass prose since the
    field shipped, exactly as the atlas quoted-tier comparison did until
    `atlas.verdict_stability` made it a field. Same defect, second site; the
    lens is swept rather than the instance fixed (mistakes #33).

    Priors are filtered by `series_family`, the rule `independence_vs_prior`
    uses for its immediate prior: a weather reading and an econ reading are
    two populations, and splicing their verdicts into one trajectory would
    manufacture movement out of a `--series` flag. (This was "shares any
    series" until 2026-10-07, when one mixed run did exactly that splice --
    see `series_family`.) Reports of the other family, or with no composition,
    are counted in `incomparable_composition`, not dropped silently.

    Never a verdict: a bracket gaining power is measurement improving, not
    evidence, and pre-registration still decides.
    """
    fp_here = _reading_fingerprint(current)
    family_here = series_family(current.get("market_composition"))
    by_fp: dict[str, dict] = {}
    n_files = 0
    n_incomparable = 0
    for path in sorted(out_dir.glob("*.json")):
        try:
            rep = json.loads(path.read_text())
        except (OSError, json.JSONDecodeError):
            continue
        n_files += 1
        family = series_family(rep.get("market_composition"))
        if family is None or family != family_here:
            n_incomparable += 1
            continue
        fp = _reading_fingerprint(rep)
        if fp == fp_here:
            continue
        by_fp[fp] = rep

    out: dict = {}
    for field, statuses in VERDICT_FIELDS.items():
        points = [_verdict_point(r, field, statuses) for r in by_fp.values()]
        carried = [p for p in points if p is not None]
        here = _verdict_point(current, field, statuses)
        if here is not None:
            carried.append(here)
        prior = carried[-2] if len(carried) > 1 else None
        latest = carried[-1] if carried else None
        out[field] = {
            "rule": (
                "counts are comparable across readings only against the "
                "`units` and `min_sign_p` printed beside them; a prior that "
                "does not carry this verdict is absent from `trajectory`, not "
                "a zero in it"
            ),
            "reports_read": n_files,
            "incomparable_composition": n_incomparable,
            "comparable_readings": len(points),
            "absent_in_priors": len(points) - len(carried) + (1 if here is not None else 0),
            "readings": len(carried),
            "trajectory": carried,
            "delta_vs_prior": (
                {
                    "counts": {s: latest["counts"][s] - prior["counts"][s] for s in statuses},
                    "powered": latest["powered"] - prior["powered"],
                    "markets": _delta(latest["units"]["markets"], prior["units"]["markets"]),
                    "underlyings": _delta(
                        latest["units"]["underlyings"], prior["units"]["underlyings"]
                    ),
                    # Carried from the LATEST reading, not differenced: it is
                    # already a comparison against that reading's prior, and
                    # differencing a novelty count would ask how much the
                    # newness changed rather than how much there was.
                    "new_underlyings": latest["unit_novelty"],
                    "repeated_underlyings_same_sign": latest["unit_repeat_same_sign"],
                }
                if prior is not None
                else None
            ),
            "powered_first": carried[0]["powered"] if carried else None,
            "powered_latest": latest["powered"] if latest else None,
        }
    return out


def _delta(a: int | None, b: int | None) -> int | None:
    """None when either side is silent about the quantity — an absent unit
    count is not a zero one, the same rule the trajectory itself follows."""
    return None if a is None or b is None else a - b


def over_award(o: VirtualOrder, bound: str) -> bool:
    """Does the crossing rule award a fill the queue evidence does not support?

    The queue evidence is a BRACKET, not a point, so "unsupported" has two
    readings and they are not the same claim:

    - `bound="pess"` — the crossing rule fills where the PESSIMISTIC floor does
      not. This is an UPPER bound on over-award: it charges the sim for every
      order the floor misses, including those the optimistic ceiling fills,
      which lie INSIDE the bracket and are exactly the cases the bracket was
      built to call unknown.
    - `bound="opt"` — the crossing rule fills where even the OPTIMISTIC ceiling
      does not. This is a LOWER bound: no queue model supports these, so they
      are unambiguously invented.

    Because `filled_pess <= filled_opt` always (verified: 0 violations in
    21,168 archived orders), the pess reading is a superset of the opt reading
    for every order. The difference is therefore ONE-SIDED — the loose test can
    only ever read MORE over, never less — so a direction test run against the
    floor alone is biased toward "the sim over-awards" by construction, not by
    the data. Read both.

    The UNDER side needs no such split: an order the sim declines while even
    the floor fills it is a forgone real fill under either bound.
    """
    if o.crossed_at is None:
        return False
    return o.tracker.filled_opt == 0 if bound == "opt" else o.tracker.filled_pess == 0


def over_award_split(orders: list[VirtualOrder]) -> dict[str, int]:
    """Partition the crossing-vs-queue disagreement into its three real states.

    `crossing_but_not_pess` is the historical field and is NOT a fourth state —
    it is the union of the first two, kept because archived reports carry it:

    - `crossing_but_not_opt` — crossed, no queue model fills it. Unambiguously
      invented; the LOWER bound on over-award.
    - `inside_bracket` — crossed, the floor misses it, the ceiling fills it.
      Ambiguous. Charging these to the sim is what makes the floor-only reading
      an UPPER bound rather than a measurement.
    - `pess_but_not_crossing` — declined by the sim, filled by even the floor.
      Unambiguously forgone, under either bound.

    The first two partition the third-from-last exactly, which is the arithmetic
    the report's fields rest on and the reason this lives in one function rather
    than as three comprehensions at the call site.
    """
    cross_only = [o for o in orders if over_award(o, "pess")]
    return {
        "crossing_but_not_pess": len(cross_only),
        "crossing_but_not_opt": sum(1 for o in orders if over_award(o, "opt")),
        "inside_bracket": sum(1 for o in cross_only if o.tracker.filled_opt > 0),
        "pess_but_not_crossing": sum(
            1 for o in orders if o.crossed_at is None and o.tracker.filled_pess > 0
        ),
    }


def concentration_by_market(orders: list[VirtualOrder], bound: str = "pess") -> dict:
    """Is the crossing-vs-queue disagreement a fill-model bias, or one market?

    The headline bracket compares `crossing_filled` against the queue bounds
    as if the run's N virtual orders were N independent draws. They are not:
    every order in a market is seated on the SAME book, so a market whose ask
    happens to walk down repeatedly contributes dozens of same-signed
    disagreements off one price path. This is the maker-side instance of the
    unit-of-independence class that the atlas settlement-day tier addresses
    (`docs/wiki/`): the coarser unit here is the market.

    Reported per run:

    - `net_disagreement` = crossing_but_not_pess - pess_but_not_crossing, the
      aggregate the headline verdict rests on;
    - `abs_net_by_market`, the same quantity summed WITHOUT letting markets
      cancel — when it dwarfs `net_disagreement`, a near-zero aggregate is
      cancellation of large opposing effects, not a tight measurement;
    - `top_market_net_share`, the tier-neutral concentration read;
    - `direction_market_robust`: the aggregate direction is supported by a
      strict majority of the markets that lean either way. False when the
      aggregate is zero (no direction to support). This is a BOUND on the
      headline verdict, deliberately harsh where markets genuinely differ —
      the headline fields are untouched for cross-report comparability, per
      the divergence-matcher and atlas-day-tier precedent.

    The market is not the coarsest unit, so the same fields are reported one
    level up over the EVENT (`direction_underlying_robust`, see
    `event_ticker`). A weather run's "8 markets" are in practice 3-4 city-days
    of strike ladders, and an econ run's are 4-5 prints; the tiers nest
    (underlyings <= markets <= orders), each strictly more conservative.

    Both tiers additionally carry `*_sign_p` / `*_min_sign_p` /
    `direction_*_significant` — a majority is not a measurement, and at the
    handful of independent units a bracket actually has, a bare majority is
    usually a coin flip. See `_direction_tier`.

    `bound` selects which end of the queue bracket decides an over-award (see
    `over_award`). The default "pess" is kept so archived reports stay
    comparable; the report also carries the "opt" reading under
    `concentration_strict`, and the two are a bracket on the DIRECTION exactly
    as pess/opt are a bracket on the fill count. A direction that holds only at
    the loose end is a property of the floor, not of the fill models.
    """
    per: dict[str, list[int]] = {}
    for o in orders:
        e = per.setdefault(o.market_id, [0, 0, 0])
        e[0] += 1
        if over_award(o, bound):
            e[1] += 1
        elif o.crossed_at is None and o.tracker.filled_pess > 0:
            e[2] += 1

    nets = {m: v[1] - v[2] for m, v in per.items()}
    agg = sum(nets.values())
    mkt = _direction_tier(nets, agg)

    und_nets: dict[str, int] = {}
    for m, v in nets.items():
        u = event_ticker(m)
        und_nets[u] = und_nets.get(u, 0) + v
    und = _direction_tier(und_nets, agg)
    return {
        "markets": len(per),
        "top_market_order_share": (
            round(max(v[0] for v in per.values()) / len(orders), 4) if orders else None
        ),
        "net_disagreement": agg,
        "abs_net_by_market": mkt["abs_net"],
        "top_market_net_share": mkt["top_net_share"],
        "markets_net_over": mkt["net_over"],
        "markets_net_under": mkt["net_under"],
        "markets_net_tied": mkt["net_tied"],
        "direction_market_robust": mkt["robust"],
        "market_sign_p": mkt["sign_p"],
        "market_min_sign_p": mkt["min_sign_p"],
        "direction_market_significant": mkt["significant"],
        "direction_market_status": mkt["status"],
        "underlyings": und["units"],
        "abs_net_by_underlying": und["abs_net"],
        "top_underlying_net_share": und["top_net_share"],
        "underlyings_net_over": und["net_over"],
        "underlyings_net_under": und["net_under"],
        "underlyings_net_tied": und["net_tied"],
        "direction_underlying_robust": und["robust"],
        "underlying_sign_p": und["sign_p"],
        "underlying_min_sign_p": und["min_sign_p"],
        "direction_underlying_significant": und["significant"],
        "direction_underlying_status": und["status"],
        "per_underlying": [
            {"event_ticker": u, "net": und_nets[u]}
            for u in sorted(und_nets, key=lambda u: -abs(und_nets[u]))
        ],
        "per_market": [
            {"market_id": m, "orders": per[m][0], "cross_only": per[m][1], "pess_only": per[m][2]}
            for m in sorted(per, key=lambda m: -abs(nets[m]))
        ],
    }


def series_composition(orders: list[VirtualOrder]) -> dict[str, int]:
    """Count virtual orders per Kalshi series (market_id prefix before the
    first '-'), high-to-low. Surfaces the bracket's coverage: in practice
    the top-print markets are all `KXHIGH*` weather high-temp."""
    comp: dict[str, int] = {}
    for o in orders:
        series = o.market_id.split("-", 1)[0]
        comp[series] = comp.get(series, 0) + 1
    return dict(sorted(comp.items(), key=lambda kv: -kv[1]))


#: `select_markets` ranks this many candidates per requested market before it
#: asks which of them carry deltas, and doubles the page while a page comes
#: back short. 199 of the top 200 did on 2026-12-03, so one round is the rule.
SELECT_CANDIDATES_PER_MARKET = 8


def select_markets(conn, since: datetime, top_n: int, series: list[str] | None = None) -> list[str]:
    """Top-N Kalshi markets by stream-print count in the window that also
    carry L2 deltas (a bracket needs both tape and book). When `series` is
    given, restrict to markets whose series prefix (before the first '-')
    is in that set — this is how a bracket targets a non-weather category
    to close the coverage gap noted in the module docstring.

    Ties in print count break on the market id, so two runs over one slot
    select one set."""
    # TWO statements, never a join of the two tables. Until 2026-12-04 this
    # was one `stream_trades ... WHERE EXISTS (SELECT 1 FROM book_events ...)`
    # and the unfiltered form died in 20 s at the 1 GiB archive pool
    # (`OutOfMemoryException: failed to pin block`, slot of 12-03, 336 h):
    # the window held 222.6M Kalshi prints over 19,614,985 DISTINCT markets
    # -- the parlay tickers, each its own market -- and a semi-join has to
    # hold one side of that. Ranked first and probed second, on the same
    # slot under the same pool: 11.8 s for the ranking, 33.6 s for the probe
    # of 200 candidates, anon RSS 2.5 GB at the end. Same selected set: a
    # market is taken in rank order iff it has a delta in the window.
    #
    # Both statements keep the venue and the window bound ON PURPOSE.
    # Without it the probe scans the WHOLE book_events table (2026-10-15:
    # the unbounded form spilled past the 16 GiB spill cap and the weather
    # width-24 bracket died where the same command had held the archive 32s
    # on 10-07). `score_market` reads deltas only inside the window anyway,
    # so a market whose deltas all pre-date `since` was never scoreable --
    # the bound changes cost, not the selected set.
    rank = "SELECT t.market_id FROM stream_trades t WHERE t.venue='kalshi' AND t.recv_ts > ?"
    rank_params: list = [since]
    if series:
        placeholders = ",".join("?" for _ in series)
        rank += f" AND split_part(t.market_id, '-', 1) IN ({placeholders})"
        rank_params.extend(series)
    rank += " GROUP BY 1 ORDER BY count(*) DESC, t.market_id LIMIT ? OFFSET ?"
    chosen: list[str] = []
    offset, page = 0, max(1, top_n * SELECT_CANDIDATES_PER_MARKET)
    while len(chosen) < top_n:
        cands = [r[0] for r in conn.execute(rank, [*rank_params, page, offset]).fetchall()]
        if not cands:
            break
        marks = ",".join("?" for _ in cands)
        have = {
            r[0]
            for r in conn.execute(
                "SELECT DISTINCT b.market_id FROM book_events b WHERE b.venue='kalshi'"
                f" AND b.kind='delta' AND b.recv_ts > ? AND b.market_id IN ({marks})",
                [since, *cands],
            ).fetchall()
        }
        chosen.extend(m for m in cands if m in have)
        if len(cands) < page:
            break
        offset, page = offset + page, page * 2
    return chosen[:top_n]


def fetch_gaps(conn, since: datetime) -> list:
    """The book-gap rows every market's replay excludes -- one read, not
    one per market (it was re-read inside the hold for each of the 24)."""
    return conn.execute(
        f"SELECT started_at, ended_at, shard FROM stream_gaps WHERE ended_at > ? AND {BOOK_GAPS}",
        [since],
    ).fetchall()


CHUNK_ROWS = 65_536


def copy_to_scratch(conn, stream_db: str | Path, markets: list[str], since: datetime, name: str):
    """`copy_out` into this process's private scratch; returns the directory,
    which the CALLER removes once it has read the rows back.

    Under `hyxlab.scratch`'s `<db>.tmp/pid-<pid>`: flock-owned for this
    process's life, so no second process can construct the path, and reaped
    by the next attach if the kernel kills this run (one was, 2026-11-13)
    before the caller's cleanup."""
    scratch = Path(duck_scratch_dir(stream_db) or ".") / name
    try:
        copy_out(conn, markets, since, scratch)
    except BaseException:
        shutil.rmtree(scratch, ignore_errors=True)
        raise
    return scratch


def iter_market_rows(
    conn,
    markets: list[str],
    since: datetime,
    chunk: int = CHUNK_ROWS,
    trade_src_ts: bool = False,
):
    """Yield `(market_id, events, trades)` per selected market from ONE scan
    per table, holding one market's rows in Python at a time.

    A `WHERE market_id=?` read over `book_events` pays the whole window's
    row volume whatever its selectivity -- measured 2026-10-29 on the live
    archive, 336h window: one market's count 5.4s, all 23 markets grouped
    7.8s -- so scoring N markets through N reads held `hyxstream.duckdb`
    (the file `collector.streamd` flushes every 15s) for N scans: 404s on
    10-29 against 101s on 10-22, four-fold in the week the stream's book
    coverage grew ~20x (#134). The other way to cut the scans -- fetch
    every market's rows, release, then replay -- was measured the same
    morning: hold 48.9s, but 2.45M Python tuples read 5,135 MB anon with
    the unit at its 6G cap, for a replay that costs 3.3s in total. So the
    rows stream: the batched query is ordered by market, pulled `chunk`
    rows at a time, and a market is yielded the moment its group ends.
    Since 2026-11-13 `main` hands this a PRIVATE connection over rows
    `copy_out` took from the archive, because the sort itself outgrew the
    hold (see there); `simulator.prioritycheck` does the same. The per-market order
    (`recv_ts, seq`) is the one-market read's, so the replay sees exactly
    what that read gave it (`tests/test_hyxlab_queuescore.py` asserts the
    two paths score identically, across chunk boundaries). Markets with no
    rows in the window are yielded last, empty, so the caller's loop is
    the selection and never a KeyError.

    `trade_src_ts=True` appends the venue's own `src_ts` to each trade row
    (`(recv_ts, price, qty, taker_side, src_ts)`) for a caller that pairs
    in venue time (`simulator.prioritycheck`); event rows carry it always.
    """
    if not markets:
        return
    ph = ",".join("?" * len(markets))
    trades_by: dict[str, list] = {m: [] for m in markets}
    for t in conn.execute(
        "SELECT recv_ts, price, qty, taker_side, market_id, src_ts FROM stream_trades"
        f" WHERE market_id IN ({ph}) AND venue='kalshi' AND recv_ts > ?"
        " ORDER BY market_id, recv_ts",
        [*markets, since],
    ).fetchall():
        trades_by[t[4]].append((*t[:4], t[5]) if trade_src_ts else t[:4])
    # The scan runs on its OWN cursor. A DuckDB connection carries ONE
    # pending result, and the caller's next `conn.execute` between two
    # yields -- a memory sample, a progress read -- replaces it: the next
    # `fetchmany` returns empty and the generator ends as if the window
    # did. Measured 2026-10-30 on the live archive: a `duckdb_memory()`
    # read after the first yield stopped the scan at exactly 12 x 65,536
    # of 6.9M rows and yielded six of eight markets EMPTY, no error.
    cur = conn.cursor()
    try:
        cur.execute(
            "SELECT venue, market_id, recv_ts, src_ts, sid, seq, kind, side, price, qty"
            f" FROM book_events WHERE market_id IN ({ph}) AND venue='kalshi' AND recv_ts > ?"
            " ORDER BY market_id, recv_ts, seq",
            [*markets, since],
        )
        seen: set[str] = set()
        current: str | None = None
        buf: list = []
        while rows := cur.fetchmany(chunk):
            for e in rows:
                if e[1] != current:
                    if current is not None:
                        seen.add(current)
                        yield current, buf, trades_by[current]
                    current, buf = e[1], []
                buf.append(e)
    finally:
        cur.close()
    if current is not None:
        seen.add(current)
        yield current, buf, trades_by[current]
    for m in markets:
        if m not in seen:
            yield m, [], trades_by[m]


def fetch_rows(conn, markets: list[str], since: datetime) -> dict[str, tuple[list, list]]:
    """Every selected market's rows at once -- the fixture/one-market path.
    `main` streams them (`iter_market_rows`); this holds them all."""
    return {m: (ev, tr) for m, ev, tr in iter_market_rows(conn, markets, since)}


def score_market(conn, market_id: str, since: datetime, qty: float) -> list[VirtualOrder]:
    """One market, read and scored under one connection -- the fixture path.
    `main` scores every market from one scan per table (`iter_market_rows`)."""
    events, trades = fetch_rows(conn, [market_id], since)[market_id]
    return score_rows(market_id, events, trades, fetch_gaps(conn, since), since, qty)


def score_rows(
    market_id: str, events: list, trades: list, gaps: list, since: datetime, qty: float
) -> list[VirtualOrder]:
    """Replay one market's rows and place the virtual maker orders. Pure
    Python over rows already in memory: no connection, no hold."""
    orders: list[VirtualOrder] = []
    state: dict = {"open": None, "next_arm": since, "ti": 0}

    def feed():
        """Yield events in order, teeing deltas and prints into the
        open order's tracker as they stream past."""
        for e in events:
            row = BookEvent(*e)
            o: VirtualOrder | None = state["open"]
            # merge tape prints up to this event's recv_ts
            while state["ti"] < len(trades) and trades[state["ti"]][0] <= row.recv_ts:
                ts, p, q, taker = trades[state["ti"]]
                state["ti"] += 1
                if o is not None and consuming_print(o.side, o.price, taker, p):
                    o.tracker.on_print(ts, q)
            if (
                o is not None
                and row.kind == "delta"
                and row.side == o.side
                and abs(row.price - o.price) < 1e-9
            ):
                o.tracker.on_delta(row.recv_ts, row.qty)
            yield row

    replayer = BookReplayer()
    for snap in replay_snapshots(feed(), gaps=gaps, replayer=replayer):
        o: VirtualOrder | None = state["open"]
        if o is not None:
            # crossing rule: ask reached our bid → sim awards a maker fill
            if o.crossed_at is None and snap.yes_ask is not None and snap.yes_ask <= o.price + 1e-9:
                o.crossed_at = snap.ts
                o.crossed_qty = min(o.qty, snap.yes_ask_size or 0.0)
            if snap.ts - o.placed >= LIFETIME or (o.tracker.done and o.crossed_at):
                state["open"] = None
                state["next_arm"] = snap.ts + COOLDOWN
        if (
            state["open"] is None
            and snap.ts >= state["next_arm"]
            and snap.yes_bid is not None
            and (snap.yes_bid_size or 0) > 0
        ):
            tracker = QueueTracker(
                side="yes", price=snap.yes_bid, qty=qty, level_size=snap.yes_bid_size
            )
            o = VirtualOrder(market_id, "yes", snap.yes_bid, qty, snap.ts, tracker)
            orders.append(o)
            state["open"] = o
    return orders


def cost_block(
    wait: dict,
    *,
    score_s: float,
    rows: dict[str, tuple[int, int]],
    rss_peak_mb: float | None,
    rss_hold_mb: float | None = None,
) -> dict:
    """What this run cost the archive's owner and itself, split where the
    split is actionable: `held_s` is the hold on `hyxstream.duckdb` (the
    attach block's own reading, #91) and `score_s` the replay's share of
    it, so `held_s - score_s` is the scans plus materialisation -- the part
    that tracks the window's row volume. `rss_peak_mb` is the holder's
    anonymous RSS sampled after each market (the cgroup's peak is page
    cache, #134): the memory the one-market-at-a-time stream actually
    holds, against the unit's `MemoryMax`. The row counts price the window;
    `book_rows_max` is the most any one replay materialised. `rss_hold_mb`
    is the same reading taken once, at the END of the hold, by a publisher
    whose compute runs after the release (the bracket since 2026-11-13): it
    splits the peak into the archive scan's share -- DuckDB's pool, sized by
    the cap -- and what the private sort and replay added on top. `None`
    for a publisher that never releases before computing."""
    book_rows = {m: n for m, (n, _) in rows.items()}
    trade_rows = {m: n for m, (_, n) in rows.items()}
    return {
        "held_s": wait.get("held_s_total"),
        "held_unknown_n": wait.get("held_unknown_n"),
        "score_s": round(score_s, 3),
        "markets": len(rows),
        "book_rows": sum(book_rows.values()),
        "trade_rows": sum(trade_rows.values()),
        "book_rows_max": max(book_rows.values(), default=0),
        "rss_peak_mb": None if rss_peak_mb is None else round(rss_peak_mb, 1),
        "rss_hold_mb": None if rss_hold_mb is None else round(rss_hold_mb, 1),
        "per_market": {m: {"book_rows": book_rows[m], "trade_rows": trade_rows[m]} for m in rows},
    }


def cost_line(cost: dict, compute: str = "replay", inside_hold: bool = True) -> str:
    """The one renderer of the cost block (#95: render a shared block in one
    place; every field but the per-market detail reaches the line). `compute`
    names what `score_s` timed for the publisher -- the bracket's replay, the
    priority check's pairing -- so a reader of the line is not told a
    pairing pass was a replay. `inside_hold=False` says the compute ran after
    the archive was released (the bracket since 2026-11-13, `copy_out`), so
    the line never reads a replay's seconds as a share of the hold."""
    held = cost["held_s"]
    held_s = "unmeasured" if held is None else f"{held:.1f}s"
    unknown = cost["held_unknown_n"]
    unknown_s = "" if not unknown else f" ({unknown} unmeasured)"
    rss = cost["rss_peak_mb"]
    rss_s = "rss_anon peak unmeasured" if rss is None else f"rss_anon peak {rss:.1f} MB"
    hold_rss = cost.get("rss_hold_mb")  # absent from blocks archived before 2026-11-13
    if hold_rss is not None:
        rss_s += f" ({hold_rss:.1f} MB at the end of the hold)"
    joint, tail = ("of which", "") if inside_hold else ("then", " after the release")
    return (
        f"held {held_s}{unknown_s} {joint} {compute} {cost['score_s']:.1f}s{tail};"
        f" {cost['markets']} markets, {cost['book_rows']} book rows"
        f" (max {cost['book_rows_max']} in one), {cost['trade_rows']} prints; {rss_s}"
    )


def main() -> None:
    ap = argparse.ArgumentParser(description="maker fill-model calibration bracket")
    ap.add_argument("--hours", type=float, default=24.0)
    ap.add_argument("--markets", type=int, default=8, help="top-N by prints")
    ap.add_argument(
        "--series",
        default=None,
        help="comma-separated Kalshi series prefixes to restrict to"
        " (e.g. KXCPI,KXCPIYOY,KXFED); default = all, which is weather-dominated",
    )
    ap.add_argument("--qty", type=float, default=5.0)
    ap.add_argument("--stream-db", default=STREAM_DB)
    ap.add_argument("--out", default="reports/maker_bracket")
    args = ap.parse_args()

    reset_attach_waits()
    # `held_attach`: the selection and the copy-out read `hyxstream.duckdb`
    # -- the file `collector.streamd` OWNS and flushes every 15s -- so the
    # hold is those scans (the replay runs after the release). This
    # report published no attach block until 2026-10-07, and was not even
    # listed as debt in `tests/test_hold_discipline.py`: a standing report
    # holding a daemon's archive with nowhere to say for how long (#91, #102).
    with held_attach(args.stream_db) as conn:
        archive_pool(conn, args.stream_db)
        # UNBOUNDED ON PURPOSE -- the one read in this path that must NOT
        # carry the #124 venue/window bound. A bare `max(recv_ts)` is folded
        # from the table's statistics (measured 2026-10-16 over 1.23e9 rows:
        # 0.085s, EXPLAIN ANALYZE total 0.0000s); the same aggregate under
        # `WHERE venue='kalshi'` loses the fold and scans the column, 2.96s,
        # 35x more and all of it a hold on streamd's file
        # (`tests/test_hyxlab_queuescore.py` pins the form).
        since = conn.execute(
            "SELECT max(recv_ts) - INTERVAL 1 HOUR * CAST(? AS INTEGER) FROM book_events",
            [int(args.hours)],
        ).fetchone()[0]
        series = [s.strip() for s in args.series.split(",") if s.strip()] if args.series else None
        markets = select_markets(conn, since, args.markets, series)
        print(
            f"[queuescore] window since {since}, {len(markets)} markets"
            + (f", series={series}" if series else "")
        )

        # Inside the hold: ONE unsorted scan per table, copied out to a
        # private scratch directory (`copy_out`). The sort and the replay
        # run after the release, on the copy.
        gaps = fetch_gaps(conn, since)
        scratch = copy_to_scratch(conn, args.stream_db, markets, since, "queuescore-rows")
        rss_hold = rss_peak = rss_anon_mb()
    print(
        f"[queuescore] rss_anon {rss_hold} MB at the end of the hold,"
        f" {rss_anon_mb()} MB after the release"
    )
    # How late the box RECEIVED the window's rows (mistakes #232): queue
    # position is read off `recv_ts`, so a late path moves every number below.
    recv_lag = lagledger.span_lag(since, since + timedelta(hours=int(args.hours)), lagledger.load())
    print(f"[queuescore] receive lag: {lagledger.span_text(recv_lag)}")
    all_orders: list[VirtualOrder] = []
    score_s = 0.0
    rows_n: dict[str, tuple[int, int]] = {}
    try:
        with scratch_rows(scratch) as sconn:
            for m, events, trades in iter_market_rows(sconn, markets, since):
                t_score = time.monotonic()
                orders = score_rows(m, events, trades, gaps, since, args.qty)
                score_s += time.monotonic() - t_score
                rows_n[m] = (len(events), len(trades))
                all_orders.extend(orders)
                print(f"  {m}: {len(orders)} virtual maker orders")
                rss = rss_anon_mb()
                if rss is not None and (rss_peak is None or rss > rss_peak):
                    rss_peak = rss
    finally:
        shutil.rmtree(scratch, ignore_errors=True)
    # After the RELEASE: `held_s` is charged by the close, so a block built
    # inside the `with` would publish `held_unknown_n 1` against this attach.
    wait = attach_wait_block(db=Path(args.stream_db).name)
    cost = cost_block(
        wait, score_s=score_s, rows=rows_n, rss_peak_mb=rss_peak, rss_hold_mb=rss_hold
    )
    print(f"[queuescore] cost: {cost_line(cost, inside_hold=False)}")

    n = len(all_orders)
    crossed = [o for o in all_orders if o.crossed_at]
    pess = [o for o in all_orders if o.tracker.filled_pess > 0]
    opt = [o for o in all_orders if o.tracker.filled_opt > 0]
    split = over_award_split(all_orders)
    composition = series_composition(all_orders)
    conc = concentration_by_market(all_orders)
    conc_strict = concentration_by_market(all_orders, bound="opt")
    out_dir = Path(args.out)
    report = {
        "generated_at": str(datetime.now(UTC).replace(tzinfo=None, microsecond=0)),
        "window_hours": args.hours,
        "orders": n,
        "crossing_filled": len(crossed),
        "queue_pess_filled": len(pess),
        "queue_opt_filled": len(opt),
        **split,
        "market_composition": composition,
        "concentration": conc,
        "concentration_strict": conc_strict,
        "direction_verdict": direction_verdict(conc, conc_strict),
        "independence": independence_vs_prior(out_dir, all_orders, composition, conc),
        "cost": cost,
        "note": (
            "crossing rule = what backtests award today; queue bounds ="
            " what L2+tape evidence supports (pess is the floor)."
            " crossing_but_not_pess counts fills the sim may be inventing;"
            " pess_but_not_crossing counts real fills the sim forgoes."
            " 'may be' is load-bearing: the queue evidence is a BRACKET, so an"
            " order the floor misses but the ceiling fills lies INSIDE it and is"
            " ambiguous, not invented. Read the three-way split —"
            " crossing_but_not_opt (no queue model fills it: unambiguously"
            " invented), inside_bracket (ambiguous), pess_but_not_crossing"
            " (unambiguously forgone). Since filled_pess <= filled_opt always,"
            " crossing_but_not_pess is an UPPER bound on over-award and"
            " crossing_but_not_opt is the LOWER bound, so any direction test run"
            " against the floor alone leans over BY CONSTRUCTION. concentration"
            " uses the floor (unchanged, for cross-report comparability);"
            " concentration_strict re-runs every tier against the ceiling. A"
            " direction significant in one and not the other is a property of"
            " which end of the bracket was charged, not of the fill models."
            " independence.new_share is the fraction of orders not scored by"
            " the prior comparable run — a low share means this reading is"
            " mostly the prior one re-measured, not a confirmation of it."
            " Read new_share_vs_all, not new_share: the scored market set is"
            " only the top-N by print count and it churns, so a strike absent"
            " from the immediate prior but present in an older run reads as"
            " fresh against new_share while never being new evidence at all."
            " Both of those count ORDERS, and the direction verdict below is a"
            " sign test whose draw is an UNDERLYING, so read independence.units"
            " before reading a repeated verdict as a replication: a pair of"
            " runs spaced a full --hours apart reaches new_share_vs_all 1.0"
            " with ZERO orders shared while still scoring the same monthly CPI"
            " and jobs prints (measured, 08-29 vs 09-12: 1.0 order novelty, 5"
            " of 7 underlyings shared, all 5 leaning the same way both times)."
            " units.repeat_sign.same_sign is that count: the number of shared"
            " underlyings that kept their sign, i.e. how much of an apparent"
            " confirmation is the same events agreeing with themselves."
            " concentration treats the MARKET as the independent unit (all"
            " orders in a market ride one book): read"
            " direction_market_robust before calling any over/under verdict,"
            " and compare abs_net_by_market against net_disagreement — a"
            " near-zero aggregate built from large opposing per-market nets"
            " is cancellation, not precision. Markets are not the coarsest"
            " unit either: every strike on one EVENT (city-day, CPI print)"
            " rides one underlying path, so underlyings is the honest sample"
            " size — a weather run's 8 markets are 3-4 city-days. But"
            " direction_*_robust is only a BARE-MAJORITY test: with an odd"
            " number of leaning units a strict majority always exists, so read"
            " underlying_sign_p (one-sided binomial on the leaning underlyings)"
            " before calling any over/under verdict —"
            " direction_underlying_robust is routinely true at p=0.50. Read"
            " underlying_min_sign_p too: it is the p this run would have"
            " produced had EVERY underlying agreed, so when it exceeds 0.05 the"
            " run could not have shown a direction whatever the data did. The"
            " default --markets 8 reaches only ~3 city-days (min_sign_p 0.125),"
            " so a directional verdict needs a wider top-N, not more runs."
            " direction_*_status is that comparison made for you, because"
            " direction_*_significant is a boolean over outcomes that mean"
            " opposite things: False covers both a run that tested and found no"
            " direction and a run that could not have found one. Read"
            " direction_verdict — its counts PARTITION the four tier x bound"
            " readings, and powered=0 means this run says nothing about"
            " fill-model direction however large net_disagreement looks."
            " Then read direction_stability: those counts are the same sentence"
            " across runs whether the bracket is gaining independent units or"
            " has swapped to a market set that never had power, so the"
            " trajectory carries units and min_sign_p BESIDE every count, and a"
            " report predating the verdict is ABSENT from it rather than a zero"
            " in it."
        ),
        "orders_detail": [o.summary() for o in all_orders],
        "attach_wait": wait,
        "recv_lag": lagledger.span_block(recv_lag),
    }
    out_dir.mkdir(parents=True, exist_ok=True)
    # computed against the archived priors, so it must run before this report is
    # written -- the current run is the comparison's subject, not one of its
    # priors.
    report["direction_stability"] = direction_stability(out_dir, report)
    out = out_dir / f"{datetime.now(UTC):%Y%m%dT%H%M%S}.json"
    out.write_text(json.dumps(report, indent=2) + "\n")
    for k, v in report.items():
        if k not in ("orders_detail", "direction_stability", "attach_wait"):
            print(f"  {k}: {v}")
    print(attach_wait_line(wait, prefix="[queuescore]"))
    # ...and the same decomposition ACROSS readings, because "0 significant,
    # N powered" is the same sentence whether the bracket is gaining power or
    # has just swapped to a market set that never had any.
    ds = report["direction_stability"]["direction_verdict"]
    d = ds["delta_vs_prior"]
    print(
        f"  direction_stability: {ds['readings']} comparable reading(s),"
        f" {ds['absent_in_priors']} prior report(s) silent about the verdict"
        f" ({ds['incomparable_composition']} of {ds['reports_read']} archived"
        f" reports cover other series); powered {ds['powered_first']} ->"
        f" {ds['powered_latest']}"
    )
    if d is not None:
        print(
            f"  direction_stability vs prior reading: powered {d['powered']:+d},"
            f" significant {d['counts']['significant_over'] + d['counts']['significant_under']:+d},"
            f" markets {d['markets']}, underlyings {d['underlyings']}"
        )
        # Printed on its own line and never folded into the delta above: the
        # delta's `underlyings 0` and this line's `0 new` are opposite facts
        # (same COUNT of units vs same UNITS), and a reader who sees only the
        # first has been told a re-measurement is a replication.
        nu, rs = d["new_underlyings"], d["repeated_underlyings_same_sign"]
        if nu is None:
            print(
                "  direction_stability unit independence: not measured"
                " (prior reading predates the units tier)"
            )
        else:
            print(
                f"  direction_stability unit independence: {nu} underlying(s) new"
                f" vs the prior reading, {rs} repeated underlying(s) kept their"
                " sign"
            )
    print(f"[queuescore] written to {out}")


if __name__ == "__main__":
    main()
