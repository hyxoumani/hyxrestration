"""The boot catch-up gate (2026-10-05): a Persistent= sweep that fires before
the resolver is up must wait for it, bounded, instead of spending the day's slot
on a NameResolutionError."""

from __future__ import annotations

import re
from pathlib import Path
from urllib.parse import urlparse

import pytest
import requests

from collector import netwait
from collector.venues import kalshi, polymarket

_REAL_REACHABLE = netwait._reachable  # conftest stubs the module attribute per test
UNITS = Path(__file__).resolve().parent.parent / "scripts" / "systemd"


class FakeClock:
    def __init__(self) -> None:
        self.t = 0.0
        self.sleeps: list[float] = []

    def now(self) -> float:
        return self.t

    def sleep(self, s: float) -> None:
        self.sleeps.append(s)
        self.t += s


def test_waits_until_the_resolver_comes_up() -> None:
    clock = FakeClock()
    pending, waited = netwait.wait_for(
        ["a", "b"], 600, 5, lambda h: clock.t >= 12, clock.now, clock.sleep
    )
    assert pending == [] and waited == 15.0 and clock.sleeps == [5, 5, 5]


def test_ready_hosts_cost_no_sleep() -> None:
    clock = FakeClock()
    assert netwait.wait_for(["a"], 600, 5, lambda h: True, clock.now, clock.sleep) == ([], 0.0)
    assert clock.sleeps == []


def test_the_budget_is_a_ceiling_and_names_what_never_resolved() -> None:
    clock = FakeClock()
    pending, waited = netwait.wait_for(
        ["up", "down"], 20, 5, lambda h: h == "up", clock.now, clock.sleep
    )
    assert pending == ["down"] and waited <= 20


def test_exhaustion_fails_the_unit(monkeypatch) -> None:
    monkeypatch.setattr(netwait, "_resolves", lambda h: False)
    monkeypatch.setattr(netwait.time, "sleep", lambda s: None)
    assert netwait.main(["nowhere.invalid", "--budget-s", "0"]) == 1


def test_a_real_unresolvable_name_is_unresolved() -> None:
    # .invalid is reserved (RFC 6761): it never resolves, online or not.
    assert not netwait._resolves("hyxlab-netwait.invalid")


def _gate_hosts(unit: str) -> tuple[list[str], int, int]:
    text = (UNITS / unit).read_text()
    lines = text.splitlines()
    pre = [i for i, ln in enumerate(lines) if ln.startswith("ExecStartPre=")]
    run = [i for i, ln in enumerate(lines) if ln.startswith("ExecStart=")]
    (i,) = pre
    (j,) = run
    m = re.search(r"-m collector\.netwait (.+)$", lines[i])
    assert m, f"{unit}: ExecStartPre is not the netwait gate"
    return m.group(1).split(), i, j


def test_the_sweeps_are_gated_on_the_hosts_their_clients_call() -> None:
    """Hosts are derived from the venue clients' own base URLs, so a client
    repointed at a new host cannot leave the gate probing the old one."""
    host = lambda url: urlparse(url).hostname  # noqa: E731
    cases = {
        "hyxlab-sweep.service": {host(kalshi.BASE)},
        "hyxlab-poly-sweep.service": {
            host(polymarket.GAMMA),
            host(polymarket.CLOB),
            host(polymarket.DATA_API),
        },
    }
    for unit, want in cases.items():
        hosts, _, _ = _gate_hosts(unit)
        assert set(hosts) == want, f"{unit} gates on {hosts}, its client calls {want}"


# --- the mid-run outage pause (2026-11-10, mistakes #172) --------------------


def _pause(clock: FakeClock, up_at: float, **kw) -> netwait.OutagePause:
    return netwait.OutagePause(
        ["v"],
        tag="t",
        reachable=lambda h: clock.t >= up_at,
        clock=clock.now,
        sleep=clock.sleep,
        **kw,
    )


class Flaky:
    """Raises `exc` for the first `fails` calls, then returns 'ok'."""

    def __init__(self, exc: Exception, fails: int = 1) -> None:
        self.exc, self.fails, self.calls = exc, fails, 0

    def __call__(self) -> str:
        self.calls += 1
        if self.calls <= self.fails:
            raise self.exc
        return "ok"


def test_an_outage_is_waited_out_and_the_work_retried_once() -> None:
    clock = FakeClock()
    p = _pause(clock, up_at=780)  # the 11-09 drop: ~13 min
    call = Flaky(requests.ConnectionError("dns"))
    assert p.run(call, "KXETH") == "ok"
    assert call.calls == 2
    assert p.block() == {
        "n": 1,
        "healed": 1,
        "recovered": 1,
        "waited_s": 780.0,
        "transport_retries": 0,
    }


def test_a_transport_error_with_the_venue_reachable_is_not_an_outage() -> None:
    """The venue's own hiccup keeps its old accounting: no wait, no retry."""
    clock = FakeClock()
    p = _pause(clock, up_at=0)
    call = Flaky(requests.ReadTimeout("slow"))
    with pytest.raises(requests.ReadTimeout):
        p.run(call, "x")
    assert call.calls == 1 and clock.sleeps == []
    assert p.block() == {
        "n": 0,
        "healed": 0,
        "recovered": 0,
        "waited_s": 0.0,
        "transport_retries": 0,
    }


def test_an_answer_from_the_venue_never_pauses() -> None:
    clock = FakeClock()
    p = _pause(clock, up_at=10**9)  # unreachable forever: must not even be probed into a wait
    call = Flaky(requests.HTTPError("500"))
    with pytest.raises(requests.HTTPError):
        p.run(call, "x")
    assert call.calls == 1 and clock.sleeps == [] and p.n == 0


def test_a_pause_that_outlasts_its_budget_fails_the_work_as_before() -> None:
    clock = FakeClock()
    p = _pause(clock, up_at=10**9, per_pause_s=60, total_s=100)
    with pytest.raises(requests.ConnectionError):
        p.run(Flaky(requests.ConnectionError("x")), "a")
    assert p.block() == {
        "n": 1,
        "healed": 0,
        "recovered": 0,
        "waited_s": 60.0,
        "transport_retries": 0,
    }
    # The run budget bounds the sum: the second pause gets only what is left,
    # and once it is spent the loop is back to failing fast (the callers'
    # consecutive-error breaker must still be reachable on a day-long outage).
    with pytest.raises(requests.ConnectionError):
        p.run(Flaky(requests.ConnectionError("x")), "b")
    assert p.waited_s == 100.0 and p.n == 2
    before = len(clock.sleeps)
    with pytest.raises(requests.ConnectionError):
        p.run(Flaky(requests.ConnectionError("x")), "c")
    assert len(clock.sleeps) == before and p.n == 2


def test_a_retry_that_fails_again_raises_and_is_not_counted_recovered() -> None:
    clock = FakeClock()
    p = _pause(clock, up_at=30)
    call = Flaky(requests.ConnectionError("flap"), fails=2)
    with pytest.raises(requests.ConnectionError):
        p.run(call, "x")
    assert call.calls == 2
    assert p.block() == {
        "n": 1,
        "healed": 1,
        "recovered": 0,
        "waited_s": 30.0,
        "transport_retries": 0,
    }


def test_an_unreachable_name_is_unreachable() -> None:
    assert not _REAL_REACHABLE("hyxlab-netwait.invalid", timeout_s=1.0)


def test_both_sweeps_route_their_unit_of_work_through_the_pause() -> None:
    """And probe the hosts their per-unit fetches call, from the clients' own
    base URLs. Each done line carries the block, so a run that met an outage
    says so without a journal scrape."""
    from collector import poly_sweep, sweep

    for mod in (sweep, poly_sweep):
        src = Path(mod.__file__).read_text()
        assert "pause.run(" in src and 'totals["net_pauses"] = pause.block()' in src, mod
    assert "urlparse(kalshi.BASE).hostname" in Path(sweep.__file__).read_text()
    assert "(poly.CLOB, poly.DATA_API)" in Path(poly_sweep.__file__).read_text()


# --- the required call: an enumeration (2026-12-03, mistakes #267) -----------


class Timeouts:
    """A request that times out `fails` times, each costing `timeout_s` of the
    clock -- so a probe after it sees where the link is THEN."""

    def __init__(self, clock: FakeClock, fails: int, timeout_s: float = 30.0) -> None:
        self.clock, self.fails, self.timeout_s, self.calls = clock, fails, timeout_s, 0

    def __call__(self) -> str:
        self.calls += 1
        if self.calls <= self.fails:
            self.clock.t += self.timeout_s
            raise requests.ReadTimeout("gamma")
        return "ok"


CARRIER_LOSS_S = 25 * 60 + 12  # enp7s0, 2026-12-03 04:18:44Z -> 04:43:56Z


def test_a_looped_unit_of_work_gives_up_on_an_outage_longer_than_one_pause() -> None:
    """The contrast the required call exists for: right for a loop, which has
    a next unit and a breaker; the end of the run for its enumeration."""
    clock = FakeClock()
    p = _pause(clock, up_at=CARRIER_LOSS_S)
    with pytest.raises(requests.ReadTimeout):
        p.run(Timeouts(clock, fails=1), "0xabc")
    assert p.block()["healed"] == 0 and p.waited_s == 900.0


def test_the_same_outage_costs_a_loop_exactly_one_unit_of_work() -> None:
    """The sentence in mistakes #267 -- "thirty seconds later the same outage
    would have cost one market" -- as arithmetic rather than a reading of the
    code: the first unit's pause gives up at 15 min, the SECOND unit's pause
    is the one the link comes back inside, and everything after it runs."""
    clock = FakeClock()
    p = _pause(clock, up_at=CARRIER_LOSS_S)
    lost = 0
    for _unit in range(5):
        try:
            # A unit fails while the link is down and succeeds once it is back.
            p.run(Timeouts(clock, fails=1 if clock.t < CARRIER_LOSS_S else 0), "0xabc")
        except requests.ReadTimeout:
            lost += 1
    assert lost == 1
    assert (p.n, p.healed, p.recovered) == (2, 1, 1)
    assert p.waited_s < p.total_s  # and budget left for the rest of the run


def test_a_required_call_waits_out_an_outage_longer_than_one_pause() -> None:
    clock = FakeClock()
    p = _pause(clock, up_at=CARRIER_LOSS_S)
    call = Timeouts(clock, fails=1)
    assert p.run_required(call, "enumeration") == "ok"
    assert call.calls == 2
    assert p.block() == {
        "n": 1,
        "healed": 1,
        "recovered": 1,
        "waited_s": 1490.0,  # the first 30 s of it were the request's own timeout
        "transport_retries": 0,
    }


def test_a_required_call_rides_a_link_that_returns_and_drops_again() -> None:
    clock = FakeClock()
    down = [(0, 100), (120, 300)]
    p = netwait.OutagePause(
        ["v"],
        tag="t",
        reachable=lambda h: not any(a <= clock.t < b for a, b in down),
        clock=clock.now,
        sleep=clock.sleep,
    )
    call = Timeouts(clock, fails=2)  # the retry at t=100 times out at t=130, link down again
    assert p.run_required(call, "enumeration") == "ok"
    assert call.calls == 3
    assert (p.n, p.healed, p.recovered) == (2, 2, 1)  # one call recovered, through two pauses


def test_a_required_call_cannot_spin_on_a_probe_that_flaps() -> None:
    """Down at the probe, back by the wait's first look, the request failing
    regardless: every pause 'heals' having waited nothing, so the run budget
    never moves. The count is the bound."""
    clock = FakeClock()
    probes = [0]

    def flapping(host: str) -> bool:
        probes[0] += 1
        return probes[0] % 2 == 0

    p = netwait.OutagePause(["v"], tag="t", reachable=flapping, clock=clock.now, sleep=clock.sleep)
    call = Timeouts(clock, fails=10**6, timeout_s=0.0)
    with pytest.raises(requests.ReadTimeout):
        p.run_required(call, "enumeration")
    assert call.calls == netwait.REQUIRED_PAUSES + 1
    assert p.healed == netwait.REQUIRED_PAUSES and p.recovered == 0 and p.waited_s == 0.0


def test_a_required_call_fails_loudly_once_the_run_budget_is_spent() -> None:
    clock = FakeClock()
    p = _pause(clock, up_at=10**9, per_pause_s=60, total_s=100)
    call = Flaky(requests.ConnectionError("x"))
    with pytest.raises(requests.ConnectionError):
        p.run_required(call, "enumeration")
    assert call.calls == 1
    # The whole run budget in ONE pause, not `per_pause_s` of it.
    assert p.block() == {
        "n": 1,
        "healed": 0,
        "recovered": 0,
        "waited_s": 100.0,
        "transport_retries": 0,
    }


def test_an_outage_past_the_run_budget_is_not_mistaken_for_a_hiccup() -> None:
    """No budget left to wait with is still an outage WITNESSED: a required
    call fails at once rather than spending the hiccup ladder on a dead link."""
    clock = FakeClock()
    p = _pause(clock, up_at=10**9, total_s=100)
    with pytest.raises(requests.ConnectionError):
        p.run_required(Flaky(requests.ConnectionError("x")), "open walk")
    slept = len(clock.sleeps)
    call = Flaky(requests.ConnectionError("x"))
    with pytest.raises(requests.ConnectionError):
        p.run_required(call, "closed walk")
    assert call.calls == 1 and len(clock.sleeps) == slept and p.transport_retries == 0


def test_a_required_call_retries_the_venues_own_hiccup_on_a_short_ladder() -> None:
    clock = FakeClock()
    p = _pause(clock, up_at=0)  # reachable throughout: not an outage
    call = Flaky(requests.ReadTimeout("slow"), fails=len(netwait.REQUIRED_BACKOFF_S))
    assert p.run_required(call, "enumeration") == "ok"
    assert clock.sleeps == list(netwait.REQUIRED_BACKOFF_S)
    # Retries spent, and NOT reported as an outage recovered from.
    assert p.block() == {
        "n": 0,
        "healed": 0,
        "recovered": 0,
        "waited_s": 0.0,
        "transport_retries": len(netwait.REQUIRED_BACKOFF_S),
    }


def test_a_required_call_gives_up_past_that_ladder() -> None:
    clock = FakeClock()
    p = _pause(clock, up_at=0)
    call = Flaky(requests.ReadTimeout("slow"), fails=len(netwait.REQUIRED_BACKOFF_S) + 1)
    with pytest.raises(requests.ReadTimeout):
        p.run_required(call, "enumeration")
    assert call.calls == len(netwait.REQUIRED_BACKOFF_S) + 1
    assert clock.sleeps == list(netwait.REQUIRED_BACKOFF_S)


def test_a_required_call_never_retries_an_answer_from_the_venue() -> None:
    clock = FakeClock()
    p = _pause(clock, up_at=10**9)
    call = Flaky(requests.HTTPError("503"))
    with pytest.raises(requests.HTTPError):
        p.run_required(call, "enumeration")
    assert call.calls == 1 and clock.sleeps == [] and p.n == 0


def test_a_required_call_probes_the_hosts_it_names_not_the_loops() -> None:
    """The poly sweep's loop calls the CLOB and the Data API; its enumeration
    calls Gamma. Gamma down with the other two up is an outage for the
    enumeration and none for the loop."""
    clock = FakeClock()
    p = netwait.OutagePause(
        ["clob"],
        tag="t",
        reachable=lambda h: h == "clob" or clock.t >= 50,
        clock=clock.now,
        sleep=clock.sleep,
    )
    assert p.run_required(Flaky(requests.ConnectionError("x")), "enumeration", ["gamma"]) == "ok"
    assert (p.n, p.healed, p.waited_s) == (1, 1, 50.0)
    clock.t = 0.0
    with pytest.raises(requests.ConnectionError):
        p.run(Flaky(requests.ConnectionError("x")), "0xabc")
    assert p.n == 1  # the loop's own host answered: no pause


# --- both enumerations are required calls ------------------------------------


class _GammaPages:
    """A `requests.Session` stand-in serving a keyset walk, whose request for
    the page after `drop_at` times out once -- at the instant the link drops."""

    headers: dict = {}

    def __init__(self, pages: dict, drop_at: tuple, link: dict) -> None:
        self.pages, self.drop_at, self.link, self.cursors = pages, drop_at, link, []

    def get(self, url, params=None, timeout=None):
        cursor = (params["closed"], params.get("after_cursor"))
        self.cursors.append(cursor)
        if cursor == self.drop_at and self.cursors.count(cursor) == 1:
            self.link["up"] = False
            raise requests.ReadTimeout("Read timed out. (read timeout=30)")
        body = self.pages[cursor]

        class R:
            status_code = 200

            def json(self):
                return body

        return R()


def _outage_that_heals(monkeypatch, link: dict) -> list[str]:
    """Down at the pause's probe, back at the wait's first look (no sleep)."""
    probed: list[str] = []

    def probe(host, timeout_s=5.0):
        probed.append(host)
        was_up, link["up"] = link["up"], True
        return was_up

    monkeypatch.setattr(netwait, "_reachable", probe)
    monkeypatch.setattr(netwait.time, "sleep", lambda s: None)
    return probed


@pytest.mark.parametrize("drop_at", [("false", "C1"), ("true", None)])
def test_the_poly_sweep_resumes_its_enumeration_at_the_page_an_outage_took(
    monkeypatch, tmp_path, drop_at
) -> None:
    """2026-12-03 04:19:15Z: one ReadTimeout on one keyset page, 3 min 45 s
    in, raised out of `sweep` and spent the day's slot. Driven through the
    REAL `iter_markets_by_volume`, so the cursor it resumes on is the
    client's own -- in the open walk and in the closed one behind it."""
    from collector import poly_sweep as ps

    def mk(i):
        return {"id": str(i), "conditionId": f"0x{i:04d}", "volumeNum": 1000.0 - i}

    pages = {
        ("false", None): {"markets": [mk(0), mk(1)], "next_cursor": "C1"},
        ("false", "C1"): {"markets": [mk(2), mk(3)], "next_cursor": "C2"},
        ("false", "C2"): {"markets": [mk(4)], "next_cursor": None},
        ("true", None): {"markets": [], "next_cursor": None},
    }
    link = {"up": True}
    sess = _GammaPages(pages, drop_at=drop_at, link=link)
    probed = _outage_that_heals(monkeypatch, link)

    class _Store:
        def poly_price_watermarks(self):
            return {}

        def close(self):
            pass

    monkeypatch.setattr(ps.requests, "Session", lambda: sess)
    monkeypatch.setattr(ps.time, "sleep", lambda s: None)
    monkeypatch.setattr(ps.poly, "token_pair", lambda m: ("yes-token", "no-token"))
    monkeypatch.setattr(ps.poly, "gamma_market_info", lambda m: (m["conditionId"],))
    monkeypatch.setattr(ps.poly, "prices_history_range", lambda *a, **k: [])
    monkeypatch.setattr(ps.poly, "price_rows", lambda *a, **k: [])
    monkeypatch.setattr(ps.poly, "trades_tail", lambda cond, session=None: [])
    monkeypatch.setattr(ps.poly, "take_tail_stops", lambda: [])
    monkeypatch.setattr(ps, "_flush", lambda db, batch: None)
    monkeypatch.setattr(ps, "_open", lambda db: _Store())
    monkeypatch.setattr(ps, "note_holder", lambda path: None)
    monkeypatch.setattr(ps, "LOCK_FILE", str(tmp_path / "writer.lock"))

    totals = ps.sweep("unused.duckdb", min_volume=0.0)

    assert totals["markets"] == 5 and totals["errors"] == 0
    walk = [("false", None), ("false", "C1"), ("false", "C2"), ("true", None)]
    walk.insert(walk.index(drop_at), drop_at)  # the page twice, not the walk
    assert sess.cursors == walk
    assert probed[0] == urlparse(polymarket.GAMMA).hostname  # Gamma's host, by name
    assert totals["net_pauses"] == {
        "n": 1,
        "healed": 1,
        "recovered": 1,
        "waited_s": 0.0,
        "transport_retries": 0,
    }


def test_the_kalshi_sweep_waits_out_an_outage_at_its_series_list(monkeypatch) -> None:
    """The same shape one venue over: the whole series list is one request
    with no ladder under it, in front of a 12-hour run."""
    from contextlib import contextmanager

    from collector import sweep as sweep_mod

    link = {"up": True}
    asked = []

    def series_list(sess):
        asked.append(1)
        if len(asked) == 1:
            link["up"] = False
            raise requests.ConnectionError("Network is unreachable")
        return []

    @contextmanager
    def fake_burst(db, lock_file=None):
        yield object()

    probed = _outage_that_heals(monkeypatch, link)
    monkeypatch.setattr(sweep_mod.kalshi, "get_series_list", series_list)
    monkeypatch.setattr(
        sweep_mod,
        "refresh_series",
        lambda store, sess, series=None: [{"ticker": "S0", "category": "Test"}],
    )
    monkeypatch.setattr(sweep_mod, "writer_burst", fake_burst)
    monkeypatch.setattr(sweep_mod, "sweep_series", lambda db, t, days, sess, mm: (1, 0, False))

    totals = sweep_mod.run_sweep("unused.duckdb", 2, ["Test"])

    assert len(asked) == 2 and totals["markets"] == 1
    assert probed[0] == urlparse(kalshi.BASE).hostname
    assert totals["net_pauses"]["recovered"] == 1
