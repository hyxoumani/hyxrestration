"""The CLOB's batch price-history request, as probed 2026-12-05.

Not yet called by the sweep; these pin the contract the batching plan will
stand on -- above all that a refusal is `None` (ask singly) and never an
empty history, which the sweep would archive as "no prices today".
"""

import pytest

from collector.venues import polymarket_prices as pp


class _Resp:
    def __init__(self, status=200, body=None, raises=False):
        self.status_code = status
        self._body = body
        self._raises = raises

    def json(self):
        if self._raises:
            raise ValueError("not json")
        return self._body


class _Sess:
    def __init__(self, resp):
        self.resp = resp
        self.calls: list[tuple[str, dict]] = []

    def post(self, url, json=None, timeout=None):
        self.calls.append((url, json))
        return self.resp


POINTS = [{"t": 1796292013, "p": 0.034}, {"t": 1796295610, "p": 0.035}]


def test_one_request_carries_every_token_in_the_venues_own_field_names():
    sess = _Sess(_Resp(body={"history": {"a": POINTS, "b": []}}))
    got = pp.prices_batch(["a", "b"], 100, 200, session=sess)
    assert got == {"a": POINTS, "b": []}
    assert sess.calls == [
        (
            "https://clob.polymarket.com/batch-prices-history",
            {"markets": ["a", "b"], "start_ts": 100, "end_ts": 200, "fidelity": 60},
        )
    ]


def test_a_token_absent_from_the_answer_has_no_points_and_is_not_an_error():
    got = pp.prices_batch(
        ["a", "gone"], 100, 200, session=_Sess(_Resp(body={"history": {"a": POINTS}}))
    )
    assert got == {"a": POINTS, "gone": []}


def test_a_token_the_caller_did_not_ask_for_is_dropped():
    got = pp.prices_batch(
        ["a"], 100, 200, session=_Sess(_Resp(body={"history": {"a": POINTS, "x": POINTS}}))
    )
    assert got == {"a": POINTS}


def test_a_repeated_token_is_asked_once():
    sess = _Sess(_Resp(body={"history": {"a": POINTS}}))
    assert pp.prices_batch(["a", "a"], 100, 200, session=sess) == {"a": POINTS}
    assert sess.calls[0][1]["markets"] == ["a"]


@pytest.mark.parametrize(
    "resp",
    [
        _Resp(status=400, body={"error": "invalid filters"}),
        _Resp(status=500, body={"history": {"a": POINTS}}),
        _Resp(status=429, body=None),
        _Resp(body={"error": "no history key"}),
        _Resp(body={"history": []}),
        _Resp(body=[1, 2]),
        _Resp(raises=True),
    ],
)
def test_a_refusal_is_none_and_never_an_empty_history(resp, capsys):
    assert pp.prices_batch(["a", "b"], 100, 200, session=_Sess(resp)) is None
    assert "prices_batch a+1 refused" in capsys.readouterr().out


def test_more_tokens_than_the_venue_takes_is_the_callers_error_before_any_request():
    sess = _Sess(_Resp(body={"history": {}}))
    with pytest.raises(ValueError, match="21 tokens in one batch"):
        pp.prices_batch([f"t{i}" for i in range(pp.BATCH_TOKENS + 1)], 100, 200, session=sess)
    assert sess.calls == []
    assert (
        pp.prices_batch([f"t{i}" for i in range(pp.BATCH_TOKENS)], 100, 200, session=sess)
        is not None
    )


def test_a_span_past_the_venues_limit_is_the_callers_error_before_any_request():
    sess = _Sess(_Resp(body={"history": {}}))
    with pytest.raises(ValueError, match="span in one batch"):
        pp.prices_batch(["a"], 0, pp.BATCH_MAX_SPAN_S + 1, session=sess)
    assert sess.calls == []
    assert pp.prices_batch(["a"], 0, pp.BATCH_MAX_SPAN_S, session=sess) == {"a": []}


def test_the_bounds_are_the_probed_ones():
    assert pp.BATCH_TOKENS == 20
    assert pp.BATCH_MAX_SPAN_S == 14 * 86400
