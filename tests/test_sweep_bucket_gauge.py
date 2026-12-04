"""The sweep records the rate-limit bucket level the venue reports (2026-12-04).

Every costed Kalshi response carries `x-ratelimit-remaining` of a 600-deep
bucket refilled at 200 a second and shared by every unauthenticated process
on the box (venues.md). The 429 ledger saw only refusals; the sweep's session
now reads the level off each response, for the done line (`bucket`) and, per
stretch, for the progress line.

A gauge must never cost the request it reads, and a 429 or a header-less
`/markets` answer is not a reading of zero.
"""

from contextlib import contextmanager

import requests
from requests.adapters import BaseAdapter

from collector import sweep as sweep_mod


class _Resp:
    def __init__(self, status=200, remaining=None):
        self.status_code = status
        self.headers = {} if remaining is None else {"x-ratelimit-remaining": remaining}


def _fresh(monkeypatch):
    run, span = sweep_mod.BucketGauge(), sweep_mod.BucketGauge()
    monkeypatch.setattr(sweep_mod, "_BUCKET", run)
    monkeypatch.setattr(sweep_mod, "_BUCKET_SPAN", span)
    return run, span


def test_the_gauge_reads_the_level_and_counts_the_low_readings():
    g = sweep_mod.BucketGauge()
    for v in ("550", "300", "299", "100", "80"):  # AT a level is not under it
        g.note(200, v)
    assert g.block() == {
        "n": 5,
        "min": 80.0,
        "mean": 265.8,
        "under_100": 1,
        "under_300": 3,
        "refused": 0,
        "no_header": 0,
    }


def test_a_refusal_and_a_header_less_answer_are_not_readings_of_zero():
    g = sweep_mod.BucketGauge()
    g.note(429, None)
    g.note(200, None)
    g.note(200, "")
    assert g.block() == {
        "n": 0,
        "min": None,
        "mean": None,
        "under_100": 0,
        "under_300": 0,
        "refused": 1,
        "no_header": 2,
    }
    assert g.tag() == "bucket unread (1 refused)"


def test_the_tag_says_the_level_since_the_last_line():
    g = sweep_mod.BucketGauge()
    for v in ("550", "50", "300"):
        g.note(200, v)
    g.note(429, None)
    assert g.tag() == "bucket min 50 mean 300 of 600 over 3 (1 under 100, 1 refused)"


def test_the_hook_feeds_both_gauges_and_swallows_a_header_it_cannot_read(monkeypatch):
    run, span = _fresh(monkeypatch)
    sweep_mod._note_bucket(_Resp(200, "507"))
    sweep_mod._note_bucket(_Resp(200, "not-a-number"))  # must not raise
    sweep_mod._note_bucket(object())  # nor this: no headers at all
    assert (run.n, span.n, run.low) == (1, 1, 507.0)


def test_watching_a_session_is_idempotent_and_tolerates_a_stand_in():
    sess = requests.Session()
    sweep_mod.watch_bucket(sess)
    sweep_mod.watch_bucket(sess)
    assert sess.hooks["response"].count(sweep_mod._note_bucket) == 1
    sweep_mod.watch_bucket(None)
    sweep_mod.watch_bucket(object())


def test_a_real_request_through_the_session_is_read(monkeypatch):
    # Not the hook called by hand: `requests` itself must dispatch it.
    run, _ = _fresh(monkeypatch)

    class _Adapter(BaseAdapter):
        def send(self, request, **kw):
            r = requests.Response()
            r.status_code = 200
            r.headers["x-ratelimit-remaining"] = "423"
            r.request = request
            r.url = request.url
            return r

        def close(self):
            pass

    sess = requests.Session()
    sess.mount("https://", _Adapter())
    sweep_mod.watch_bucket(sess)
    sess.get("https://venue.invalid/trade-api/v2/markets/trades")
    assert run.block()["min"] == 423.0


def test_the_done_dict_carries_the_run_and_each_progress_line_its_own_stretch(monkeypatch, capsys):
    class _S:
        def log_sweep(self, *a):
            pass

        def counts(self):
            return {}

        def close(self):
            pass

    @contextmanager
    def fake_burst(db, lock_file=None):
        yield _S()

    tickers = [f"KX{i:03d}" for i in range(200)]

    def fake_series(db, ticker, days, sess, budget, **k):
        # the first hundred series see a full bucket, the second a drained one
        sweep_mod._note_bucket(_Resp(200, "550" if tickers.index(ticker) < 100 else "40"))
        return 1, 0, False

    # a reading left over from an earlier run in this process must not leak in
    sweep_mod._BUCKET.note(200, "1")
    sweep_mod._BUCKET_SPAN.note(200, "1")
    targets = [{"ticker": t, "category": "Test"} for t in tickers]
    monkeypatch.setattr(sweep_mod.kalshi, "get_series_list", lambda sess: [])
    monkeypatch.setattr(sweep_mod, "refresh_series", lambda store, sess, series=None: targets)
    monkeypatch.setattr(sweep_mod, "writer_burst", fake_burst)
    monkeypatch.setattr(sweep_mod, "sweep_series", fake_series)
    sess = requests.Session()
    totals = sweep_mod.run_sweep("unused.duckdb", 2, ["Test"], session=sess)
    # the run's own session is the one being read, or the gauge is dead in production
    assert sweep_mod._note_bucket in sess.hooks["response"]
    assert totals["bucket"] == {
        "n": 200,
        "min": 40.0,
        "mean": 295.0,
        "under_100": 100,
        "under_300": 100,
        "refused": 0,
        "no_header": 0,
    }
    lines = [ln for ln in capsys.readouterr().out.splitlines() if "min left" in ln]
    assert lines[0].endswith("bucket min 550 mean 550 of 600 over 100 (0 under 100, 0 refused)")
    assert lines[1].endswith("bucket min 40 mean 40 of 600 over 100 (100 under 100, 0 refused)")
