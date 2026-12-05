"""QA reads the Kalshi sweep's own late-settler audit (2026-12-06).

The sweep steps over a market that settles after a later-closing sibling was
swept (mistakes #282); since 2026-12-06 its last step walks what settled,
repairs each hole and reads the repair back, and the block rides the done
line. A block nobody reads is the by-hand tool with a timer on it.
"""

import ast
import inspect
from datetime import UTC, datetime

import pytest

from collector import qa
from collector import settled_audit as sa

NOW = datetime(2026, 12, 6, 17, 10, tzinfo=UTC)
NAME = "kalshi late settlers audited and repaired"
SECTION = "kalshi-settled-audit"


@pytest.fixture(autouse=True)
def _clean_ledger():
    for lst in (qa._failures, qa._ran, qa._skipped):
        lst.clear()
    yield
    for lst in (qa._failures, qa._ran, qa._skipped):
        lst.clear()


def _block(tmp_path, monkeypatch, listing=None, repair=None, **over) -> dict:
    """A block built by the PRODUCER, so a key the step renames is a key
    this check stops finding (#95)."""
    close = int(datetime(2026, 12, 4, 6, tzinfo=UTC).timestamp())
    settled = int(datetime(2026, 12, 4, 15, 26, tzinfo=UTC).timestamp())
    look = int(datetime(2026, 12, 5, 9, 54, tzinfo=UTC).timestamp())
    if listing is None:
        listing = {
            "KXSILVERH-A": sa.Settled(close, settled, 4.0),
            "KXSILVERH-B": sa.Settled(close, settled, 0.0),
            "KXGOLDH-A": sa.Settled(close + 7 * 86400, settled, 0.0),
        }
    rows: set[str] = set()
    walks = []

    def walk(lo, hi, sess):
        walks.append(lo)
        return (listing if len(walks) == 1 else {}), 82

    def default_repair(series, at):
        rows.update(t for t in listing if sa.series_of(t) == series)
        return 2, 3, False

    monkeypatch.setattr(sa, "walk_settled", walk)
    blk = sa.run_step(
        "unused.duckdb",
        None,
        int(NOW.timestamp()) - 6 * 3600,
        repair=repair or default_repair,
        excluded=("KXMVE",),
        read=lambda db, t, s: (
            {"KXSILVERH": look, "KXGOLDH": look},
            {"KXSILVERH": look, "KXGOLDH": close},
            set(rows),
            set(),
        ),
        ledger=tmp_path / "ledger.jsonl",
        now=int(NOW.timestamp()) - 3600,
    )
    blk.update(over)
    return blk


def _line(blk: dict | None, at: str = "2026-12-06T11:31:07+0000") -> str:
    done = {"series": 4901, "markets": 83000, "errors": 0, "aborted": False}
    if blk is not None:
        done["settled_audit"] = blk
    # The Kalshi sweep prints a Python dict, not JSON.
    return f"{at} hyz python[4242]: [sweep] done: {done}"


def test_a_repaired_audit_passes_and_says_what_it_did(tmp_path, monkeypatch, capsys):
    blk = _block(tmp_path, monkeypatch)
    assert blk["status"] == "repaired"
    qa.qa_kalshi_settled_audit(_line(blk), NOW)
    assert qa._failures == [] and qa._ran == [NAME]
    out = capsys.readouterr().out.splitlines()[-1]
    assert out.startswith(f"PASS  {NAME}")
    for said in (
        "12-06 11:31Z run",
        "3 market(s) settled in 48.0 h",
        "(164 request(s)",
        "2 never listed in 1 series (1 traded)",
        "2 market(s) landed from 1 of 1 range(s), 0 left",
        "1 above a watermark",
    ):
        assert said in out, said


def test_a_clean_audit_passes(tmp_path, monkeypatch):
    blk = _block(tmp_path, monkeypatch, listing={})
    assert blk["status"] == "clean"
    qa.qa_kalshi_settled_audit(_line(blk), NOW)
    assert qa._failures == [] and qa._ran == [NAME]


def test_a_market_still_without_a_row_fails_and_is_named(tmp_path, monkeypatch, capsys):
    blk = _block(tmp_path, monkeypatch, repair=lambda s, a: (71, 12, False))
    assert blk["status"] == "unrepaired"
    qa.qa_kalshi_settled_audit(_line(blk), NOW)
    assert qa._failures == [NAME]
    out = capsys.readouterr().out
    assert "2 missed market(s) still have no row" in out and "KXSILVERH-A" in out


def test_a_market_with_no_close_time_fails(tmp_path, monkeypatch, capsys):
    settled = int(NOW.timestamp()) - 2 * 86400
    blk = _block(tmp_path, monkeypatch, listing={"KXSILVERH-X": sa.Settled(None, settled, 0.0)})
    assert (blk["status"], blk["no_close"], blk["unrepaired"]) == ("unrepaired", 1, 0)
    qa.qa_kalshi_settled_audit(_line(blk), NOW)
    assert qa._failures == [NAME]
    assert "1 missed market(s) carried no close time" in capsys.readouterr().out


def test_a_range_that_raised_fails_as_incomplete(tmp_path, monkeypatch, capsys):
    def repair(series, at):
        raise OSError("read timed out")

    blk = _block(tmp_path, monkeypatch, repair=repair)
    assert blk["status"] == "incomplete"
    qa.qa_kalshi_settled_audit(_line(blk), NOW)
    assert qa._failures == [NAME]
    out = capsys.readouterr().out
    assert "1 of 1 repair range(s) not repaired (1 raised" in out and "read timed out" in out


def test_an_audit_that_raised_fails_as_nothing_judged(tmp_path, monkeypatch, capsys):
    def walk(lo, hi, sess):
        raise RuntimeError("the settled listing did not drain")

    monkeypatch.setattr(sa, "walk_settled", walk)
    blk = sa.run_step(
        "unused.duckdb",
        None,
        0,
        repair=lambda s, a: (0, 0, False),
        excluded=(),
        read=lambda *a: ({}, {}, set(), set()),
        ledger=tmp_path / "l.jsonl",
        now=int(NOW.timestamp()),
    )
    qa.qa_kalshi_settled_audit(_line(blk), NOW)
    assert qa._failures == [NAME]
    out = capsys.readouterr().out
    assert "did not run to its end" in out and "did not drain" in out


def test_a_clipped_window_fails_even_when_everything_in_it_was_repaired(
    tmp_path, monkeypatch, capsys
):
    blk = _block(tmp_path, monkeypatch, clipped=True, window_h=168.0)
    qa.qa_kalshi_settled_audit(_line(blk), NOW)
    assert qa._failures == [NAME]
    assert "clipped at 168.0 h" in capsys.readouterr().out


def test_a_status_this_reader_does_not_know_fails(tmp_path, monkeypatch, capsys):
    blk = _block(tmp_path, monkeypatch, status="partly")
    qa.qa_kalshi_settled_audit(_line(blk), NOW)
    assert qa._failures == [NAME] and "'partly'" in capsys.readouterr().out


@pytest.mark.parametrize(
    "text, why",
    [
        (None, "journal is unreadable"),
        ("", "no done line carrying `settled_audit`"),
        (_line(None), "no done line carrying `settled_audit`"),  # a run on the old code
        (_line({"status": "not_run", "error": "the run aborted"}), "did not audit (the run abort"),
    ],
)
def test_no_audit_to_read_is_unverified_never_green(monkeypatch, capsys, text, why):
    monkeypatch.setattr(qa, "_journal", lambda *a, **k: text)
    qa.qa_kalshi_settled_audit(None, NOW)
    assert qa._failures == [] and qa._ran == []
    assert qa._skipped == [SECTION]
    out = capsys.readouterr().out
    assert out.startswith(f"SKIP  {NAME}") and why in out


def test_the_journal_read_is_the_sweeps_unit_over_the_lookback(tmp_path, monkeypatch):
    blk = _block(tmp_path, monkeypatch)
    asked = []
    monkeypatch.setattr(qa, "_journal", lambda *a: asked.append(a) or _line(blk))
    qa.qa_kalshi_settled_audit(None, NOW)
    ((unit, since, until),) = asked
    assert unit == "hyxlab-sweep.service" and until == NOW
    # From today's slot, not a count of hours back.
    assert since == datetime(2026, 12, 6, 6, 10, tzinfo=UTC)


def test_the_slot_is_the_newest_start_at_or_before_now():
    slot = qa.kalshi_sweep_slot
    assert slot(datetime(2026, 12, 6, 6, 10, tzinfo=UTC)) == datetime(
        2026, 12, 6, 6, 10, tzinfo=UTC
    )
    assert slot(datetime(2026, 12, 6, 6, 9, 59, tzinfo=UTC)) == datetime(
        2026, 12, 5, 6, 10, tzinfo=UTC
    )
    assert slot(datetime(2026, 12, 6, 23, 59, tzinfo=UTC)) == datetime(
        2026, 12, 6, 6, 10, tzinfo=UTC
    )


def test_the_slot_constant_is_the_timers():
    """A moved timer must restate it: the reader's window is anchored there."""
    import re
    from pathlib import Path

    unit = Path(__file__).resolve().parent.parent / "scripts/systemd/hyxlab-sweep.timer"
    (hh, mm) = re.search(
        r"^OnCalendar=\*-\*-\* (\d\d):(\d\d):00 UTC$", unit.read_text(), re.M
    ).groups()
    assert (int(hh), int(mm)) == qa.KALSHI_SWEEP_SLOT_UTC


def test_yesterdays_late_done_line_is_never_read_as_todays(tmp_path, monkeypatch, capsys):
    """Measured: the 12-03 catch-up run printed its done line at 21:44Z,
    19.4 h before the next day's 17:10Z QA, whose own sweep ran until
    19:13Z. A 20 h lookback judged the stale line as the day's audit."""
    stale = _block(tmp_path, monkeypatch, status="error", error="OSError: x")
    qa.qa_kalshi_settled_audit(_line(stale, "2026-12-05T21:44:59+0000"), NOW)
    assert qa._failures == [] and qa._ran == [] and qa._skipped == [SECTION]
    assert "since the sweep's 12-06 06:10Z slot" in capsys.readouterr().out


def test_the_newest_done_line_is_the_one_judged(tmp_path, monkeypatch):
    good = _block(tmp_path, monkeypatch)
    bad = dict(good, status="error", error="OSError: x")
    text = "\n".join([_line(bad, "2026-12-05T23:00:00+0000"), _line(good)])
    qa.qa_kalshi_settled_audit(text, NOW)
    assert qa._failures == []


def test_a_poly_done_line_is_not_this_checks(tmp_path, monkeypatch):
    blk = _block(tmp_path, monkeypatch)
    text = f'2026-12-06T08:41:07+0000 hyz python[1]: [poly] done: {{"markets": 1}}\n{_line(blk)}'
    assert len(qa.kalshi_settled_blocks(text)) == 1


def test_the_daily_run_calls_the_reader_outside_every_archive_section():
    tree = ast.parse(inspect.getsource(qa.main))
    calls = [
        n.value.func.id
        for n in ast.walk(tree)
        if isinstance(n, ast.Expr)
        and isinstance(n.value, ast.Call)
        and isinstance(n.value.func, ast.Name)
    ]
    assert "qa_kalshi_settled_audit" in calls
