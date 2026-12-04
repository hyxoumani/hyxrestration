"""Maker bracket direction verdict, read ACROSS readings.

`direction_verdict` partitions four readings inside ONE run. Across runs it
prints the same sentence -- "0 significant, N powered" -- whether the bracket
is gaining independent units on econ or has swapped to a weather market set
that never had the power to reject anything. That is the atlas quoted-tier
defect at a second site (mistakes #33's escalation rule), so the trajectory is
a field, with the units and the power ceilings beside every count.
"""

import ast
import json
from pathlib import Path

from simulator.queuescore import (
    DIRECTION_STATUSES,
    VERDICT_FIELDS,
    direction_stability,
    series_family,
)


def _report(
    tag,
    *,
    markets,
    underlyings,
    powered=4,
    significant=0,
    composition=None,
    at="2026-08-01 00:00:00",
):
    """A bracket report whose four direction readings are all `not_significant`
    unless `significant` says otherwise, over a known unit count."""
    counts = dict.fromkeys(DIRECTION_STATUSES, 0)
    counts["significant_over"] = significant
    counts["underpowered"] = 4 - powered
    counts["not_significant"] = powered - significant
    return {
        "generated_at": at,
        "orders": 100,
        "window_hours": 336.0,
        "market_composition": composition or {"KXCPI": 100},
        "concentration": {
            "markets": markets,
            "underlyings": underlyings,
            "market_min_sign_p": 0.0625,
            "underlying_min_sign_p": 0.125,
        },
        "concentration_strict": {
            "markets": markets,
            "underlyings": underlyings,
            "market_min_sign_p": 0.125,
            "underlying_min_sign_p": 0.25,
        },
        "direction_verdict": {
            "counts": counts,
            "powered": powered,
            "significant": significant,
        },
        # the reading's data identity: which virtual orders it scored
        "orders_detail": [
            {"market_id": f"KXCPI-{tag}-T0", "placed": f"2026-08-0{i} 00:00:00", "price": 0.5}
            for i in range(1, 4)
        ],
    }


def _write(out_dir, name, report):
    (out_dir / f"{name}.json").write_text(json.dumps(report))


def test_a_prior_that_predates_the_field_is_absent_not_a_zero(tmp_path):
    """The load-bearing case. `direction_verdict` shipped 34 runs into the
    archive; plotting those priors as `powered: 0, significant: 0` would read
    as 33 consecutive readings that tested a fill-model direction and found
    none -- an absent measurement drawn as a measured null."""
    old = _report("a", markets=8, underlyings=4)
    del old["direction_verdict"]
    _write(tmp_path, "20260801T140000", old)
    _write(tmp_path, "20260802T140000", _report("b", markets=8, underlyings=5))

    ds = direction_stability(tmp_path, _report("c", markets=20, underlyings=9))["direction_verdict"]

    assert ds["readings"] == 2  # the carrying prior and the current one
    assert ds["absent_in_priors"] == 1
    assert [p["units"]["underlyings"] for p in ds["trajectory"]] == [5, 9]


def test_a_prior_with_a_different_status_set_is_also_absent(tmp_path):
    """The counts must PARTITION the four readings against the same status
    enum. A report missing a status does not, and reading it as if it did
    attributes a reading nobody classified."""
    stale = _report("a", markets=8, underlyings=5)
    del stale["direction_verdict"]["counts"]["no_direction"]
    _write(tmp_path, "20260801T140000", stale)

    ds = direction_stability(tmp_path, _report("b", markets=8, underlyings=5))["direction_verdict"]

    assert ds["absent_in_priors"] == 1
    assert ds["readings"] == 1
    assert ds["delta_vs_prior"] is None  # nothing to compare against


def test_identical_counts_over_a_moved_unit_count_are_not_the_same_reading(tmp_path):
    """Every status count is IDENTICAL across the two readings while the
    independent units doubled. The delta has to show that, or "0 significant"
    reads as a null that firmed up when it was a different bracket entirely
    (mistakes #35)."""
    _write(tmp_path, "20260801T140000", _report("a", markets=8, underlyings=5))

    ds = direction_stability(tmp_path, _report("b", markets=20, underlyings=10))[
        "direction_verdict"
    ]

    d = ds["delta_vs_prior"]
    assert d["counts"]["significant_over"] == 0
    assert d["counts"]["not_significant"] == 0
    assert d["powered"] == 0
    assert d["markets"] == 12
    assert d["underlyings"] == 5


def test_powered_moves_are_visible_even_when_significance_never_does(tmp_path):
    """A run that could not have rejected anything and a run that tested and
    found nothing print the same `significant: 0`. `powered` is the field that
    tells them apart, so its trajectory is published first-to-latest."""
    _write(tmp_path, "20260801T140000", _report("a", markets=4, underlyings=3, powered=0))

    ds = direction_stability(tmp_path, _report("b", markets=20, underlyings=9))["direction_verdict"]

    assert ds["powered_first"] == 0
    assert ds["powered_latest"] == 4
    assert ds["delta_vs_prior"]["powered"] == 4
    assert ds["delta_vs_prior"]["counts"]["underpowered"] == -4


def test_a_weather_reading_is_not_spliced_into_an_econ_trajectory(tmp_path):
    """The bracket's market set is chosen by `--series`, so consecutive reports
    can measure two different populations. Splicing them manufactures movement
    out of a command-line flag, exactly the comparability rule
    `independence_vs_prior` already applies."""
    _write(
        tmp_path,
        "20260801T140000",
        _report("a", markets=8, underlyings=3, powered=0, composition={"KXHIGHNY": 100}),
    )
    _write(tmp_path, "20260802T140000", _report("b", markets=8, underlyings=5))

    ds = direction_stability(tmp_path, _report("c", markets=20, underlyings=9))["direction_verdict"]

    assert ds["incomparable_composition"] == 1
    assert ds["reports_read"] == 2
    assert ds["readings"] == 2
    assert ds["powered_first"] == 4  # the econ prior, not the weather one


def test_one_shared_strike_does_not_splice_a_weather_run_onto_econ(tmp_path):
    """THE REGRESSION (2026-10-07). The default width-24 run's top-N picked up
    one econ series (`KXHIGHNY 891, KXHIGHMIA 375, KXCPIYOY 342`), and "shares
    any series" made the 09-16 ECON bracket its prior reading: the weather
    trajectory printed `significant -2`, two econ market-tier verdicts
    vanishing. Family is the plurality, which one strike cannot move."""
    _write(
        tmp_path,
        "20260916T021727",
        _report("w", markets=24, underlyings=16, composition={"KXHIGHNY": 836, "KXHIGHMIA": 391}),
    )
    _write(
        tmp_path,
        "20260916T021816",
        _report(
            "e",
            markets=24,
            underlyings=9,
            significant=2,
            composition={"KXCPIYOY": 1635, "KXCPI": 1251},
        ),
    )
    mixed = {"KXHIGHNY": 891, "KXHIGHMIA": 375, "KXCPIYOY": 342}
    current = _report("m", markets=24, underlyings=17, composition=mixed)

    ds = direction_stability(tmp_path, current)["direction_verdict"]

    assert ds["incomparable_composition"] == 1
    assert ds["delta_vs_prior"]["counts"]["significant_over"] == 0
    assert ds["delta_vs_prior"]["underlyings"] == 1  # 16 -> 17, not econ's 9 -> 17


def test_a_rerun_on_the_same_orders_does_not_compare_against_itself(tmp_path):
    """Re-running minutes after shipping a field is how the archive got its
    08-03 pair. The current run's own orders must be excluded, or the delta
    reads a guaranteed zero and the trajectory gains a free reading."""
    _write(tmp_path, "20260801T140000", _report("a", markets=8, underlyings=5))
    current = _report("b", markets=20, underlyings=9)
    _write(tmp_path, "20260802T140000", current)  # already on disk, same orders

    ds = direction_stability(tmp_path, current)["direction_verdict"]

    assert ds["readings"] == 2
    assert ds["delta_vs_prior"]["underlyings"] == 4


def test_a_silent_unit_count_makes_the_delta_absent_not_zero(tmp_path):
    """`concentration` predates the unit fields on the oldest reports. A
    missing markets count is not a count of zero, and differencing it would
    print a fabricated -8."""
    prior = _report("a", markets=8, underlyings=5)
    del prior["concentration"]["markets"]
    _write(tmp_path, "20260801T140000", prior)

    ds = direction_stability(tmp_path, _report("b", markets=20, underlyings=9))["direction_verdict"]

    assert ds["delta_vs_prior"]["markets"] is None
    assert ds["delta_vs_prior"]["underlyings"] == 4


def test_the_power_ceiling_is_carried_per_reading_not_per_run(tmp_path):
    """`min_sign_p` is 2^-decisive and `decisive` differs between the floor and
    the ceiling -- the two bounds lean different numbers of units. One number
    per run would report the wrong ceiling for two of the four readings."""
    ds = direction_stability(tmp_path, _report("a", markets=8, underlyings=5))["direction_verdict"]

    point = ds["trajectory"][-1]
    assert set(point["min_sign_p"]) == {
        "market_pess",
        "market_opt",
        "underlying_pess",
        "underlying_opt",
    }
    assert point["min_sign_p"]["underlying_pess"] != point["min_sign_p"]["underlying_opt"]
    assert sum(point["counts"].values()) == 4


def test_every_published_verdict_is_registered_for_tracking(tmp_path):
    """Sweep by ROLE and pin the answer (mistakes #37): a second `*_verdict`
    added to this report must be registered for tracking, or it is a red suite
    rather than a field nobody thought to compare across readings."""
    tree = ast.parse(Path("simulator/queuescore.py").read_text())
    published = {
        k.value
        for node in ast.walk(tree)
        if isinstance(node, ast.Dict)
        for k in node.keys
        if isinstance(k, ast.Constant) and isinstance(k.value, str) and k.value.endswith("_verdict")
    }
    assert published == set(VERDICT_FIELDS)
    assert VERDICT_FIELDS["direction_verdict"] == DIRECTION_STATUSES


def test_two_reports_over_the_same_orders_are_one_reading(tmp_path):
    """The archive holds a re-run pair minutes apart (08-03). Counting report
    FILES gives that pair a guaranteed-identical verdict step -- the same
    orders must yield the same verdict -- and biases the trajectory toward
    stable, the unit-of-counting class `new_share_vs_all` already handles."""
    _write(tmp_path, "20260801T140000", _report("a", markets=8, underlyings=5))
    _write(tmp_path, "20260801T142200", _report("a", markets=8, underlyings=5))

    ds = direction_stability(tmp_path, _report("b", markets=20, underlyings=9))["direction_verdict"]

    assert ds["reports_read"] == 2
    assert ds["comparable_readings"] == 1  # one data state, read twice
    assert ds["readings"] == 2  # that state, plus the current run


def _with_units(report, *, here, new_vs_prior, same_sign):
    """A reading carrying the unit-independence tier."""
    report["independence"] = {
        "units": {
            "tier": "underlying",
            "here": here,
            "new_vs_prior": new_vs_prior,
            "repeat_sign": {"same_sign": same_sign},
        }
    }
    return report


def test_an_identical_unit_count_does_not_mean_the_same_units_rolled_over(tmp_path):
    """`underlyings 0` in the delta is a count, not an identity. Two readings
    that both sample 7 underlyings print the same delta whether the events
    rolled over completely or not at all -- and in the 08-29/09-12 econ pair it
    was not at all. The trajectory must carry the novelty beside the count."""
    _write(
        tmp_path,
        "20260829T082019",
        _with_units(_report("a", markets=24, underlyings=7), here=7, new_vs_prior=3, same_sign=1),
    )
    here = _with_units(_report("b", markets=24, underlyings=7), here=7, new_vs_prior=0, same_sign=5)

    d = direction_stability(tmp_path, here)["direction_verdict"]["delta_vs_prior"]

    assert d["underlyings"] == 0  # the same COUNT of units...
    assert d["new_underlyings"] == 0  # ...and not one of them is a new event
    assert d["repeated_underlyings_same_sign"] == 5


def test_a_prior_without_the_units_tier_reports_not_measured_not_zero(tmp_path):
    """Same rule as `_verdict_point` returning None: 0 new underlyings means
    'the events did not roll over', which is the opposite of 'nobody looked'.
    Every report archived before this tier must read as the latter."""
    _write(tmp_path, "20260829T082019", _report("a", markets=24, underlyings=7))
    here = _report("b", markets=24, underlyings=7)  # no independence block either

    d = direction_stability(tmp_path, here)["direction_verdict"]["delta_vs_prior"]

    assert d["underlyings"] == 0
    assert d["new_underlyings"] is None
    assert d["repeated_underlyings_same_sign"] is None


#: The unfiltered width-24 run on the 12-03 slot, as it scored.
_SPORTS = {"KXNFLGAME": 3380, "KXNCAAFGAME": 189, "KXNBAGAME": 169, "KXBTC15M": 9}


def test_not_weather_is_not_a_family():
    """THE REGRESSION (2026-12-04): `weather` or else `econ` filed the first
    sports bracket as econ. Every composition the archive holds keeps the
    family it had; the new populations get their own."""
    assert series_family(_SPORTS) == "sports"
    assert series_family({"KXBTC15M": 40, "KXETH15M": 9}) == "other"
    # Unchanged: the six econ series, weather, the 10-07 mixed run, nothing scored.
    assert series_family({"KXCPI": 9, "KXCPIYOY": 7, "KXU3": 3, "KXFED": 2}) == "econ"
    assert series_family({"KXJOBLESSCLAIMS": 300, "KXPAYROLLS": 93}) == "econ"
    assert series_family({"KXHIGHNY": 891, "KXHIGHMIA": 375, "KXCPIYOY": 342}) == "weather"
    assert series_family({"KXLOWTCHI": 5}) == "weather"
    assert series_family({}) is None and series_family(None) is None
    # Weather is a MAJORITY test, as it always was: at exactly half it is not weather,
    # and the rest decides -- a tie among the rest goes to the earlier name.
    assert series_family({"KXHIGHNY": 5, "KXCPI": 3, "KXNFLGAME": 2}) == "econ"
    assert series_family({"KXHIGHNY": 4, "KXCPI": 2, "KXNFLGAME": 5}) == "sports"
    assert series_family({"KXCPI": 3, "KXNFLGAME": 3}) == "econ"
    # A weather or econ series is never a sports one for containing a league's letters.
    assert series_family({"KXHIGHTNBA": 1}) == "weather"
    assert series_family({"KXCPINFL": 1}) == "econ"
    assert series_family({"KXCPINFL": 2, "KXBTC15M": 3}) == "other"  # counted once, as econ
    for league in ("KXNFLGAME", "KXNBAGAME", "KXNCAAFGAME", "KXNHLGAME", "KXMLBGAME", "KXUFCFIGHT"):
        assert series_family({league: 2, "KXBTC15M": 1}) == "sports", league


def test_a_sports_reading_is_not_spliced_into_an_econ_trajectory(tmp_path):
    """What the 12-04 pair printed: the sports run read thirteen econ brackets
    as its trajectory, and the econ run after it lost four `significant`
    readings it never had."""
    _write(tmp_path, "20261125T082159", _report("econ-prior", markets=24, underlyings=8))
    _write(
        tmp_path,
        "20261204T024702",
        _report("sports", markets=24, underlyings=18, significant=4, composition=_SPORTS),
    )

    econ = direction_stability(tmp_path, _report("econ", markets=24, underlyings=8))
    ds = econ["direction_verdict"]
    assert ds["incomparable_composition"] == 1
    assert ds["readings"] == 2 and ds["delta_vs_prior"]["counts"]["significant_over"] == 0
    assert [p["significant"] for p in ds["trajectory"]] == [0, 0]

    sports = direction_stability(
        tmp_path,
        _report("sports-next", markets=24, underlyings=11, significant=4, composition=_SPORTS),
    )["direction_verdict"]
    assert sports["incomparable_composition"] == 1  # the econ prior
    assert sports["readings"] == 2 and sports["delta_vs_prior"]["underlyings"] == -7
    assert [p["units"]["underlyings"] for p in sports["trajectory"]] == [18, 11]
