"""No aggregate over the three big stream tables that depends on the
statistics fold, outside `hyxlab.streamstore`'s helpers.

`docs/plans/stream-head-split/proposal.md`: once the archive is split, each
big NAME is a `UNION ALL` view, and an aggregate with no `recv_ts` bound
through it is a full scan of the archive -- `SELECT max(recv_ts) FROM
book_events` measured 75-79 s against 1.1 s, `count(*)` 52-55 s against
0.29 s, every second a hold on the daemon's file. On today's table the
same statement is free, so nothing fails when one is written; this test is
what fails instead.

The walk reads SQL from the source's string literals, which is a claim
about TEXT, and it sees a table only where the literal NAMES it: a
statement built as `f"... FROM {table}"` is invisible here (the store's own
`last_recv_ts` and `counts` were two of the seven fold-dependent statements
and were found by reading, not by this). The claim about BEHAVIOUR is made where it can be executed:
`tests/test_stream_head_split_readers.py` records the statements the
helpers issue on a real split file. What this adds is the enumeration --
every statement that names a big table with an aggregate and no `recv_ts`
comparison is either the helper's or is listed here with what it costs.
"""

from __future__ import annotations

import ast
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PACKAGES = ("collector", "simulator", "strategies", "hyxlab", "scripts")

BIG = r"(?:book_events|stream_ticker|stream_trades)"
NAMES_BIG = re.compile(rf"\b(?:FROM|JOIN)\s+{BIG}\b(?!_)", re.IGNORECASE)
AGGREGATE = re.compile(r"\b(?:max|min|count|sum|avg)\s*\(", re.IGNORECASE)
BOUNDED = re.compile(r"\brecv_ts\s*(?:>=|<=|>|<|BETWEEN\b)", re.IGNORECASE)

#: relpath::function -> why an unbounded aggregate over a big table is
#: accepted there. Each is ALREADY a full scan on today's table (a venue or
#: market predicate defeats the fold), so the split changes its cost by the
#: view's overhead, not by an order of magnitude.
ALLOWED: dict[str, str] = {
    "simulator/simui/session.py::list_events": (
        "per-market count/min/max over every Kalshi book row, grouped: a full scan"
        " today (venue predicate), by hand from the replay UI, hold reported"
    ),
    "collector/reconcile.py::diff_missing": (
        "last trade per market over all of stream_trades, grouped: a full scan today,"
        " a by-hand backfill tool"
    ),
    "simulator/bookreplay.py::_plan_walk": (
        "min/max under a WHERE the function builds itself and that always carries"
        " `recv_ts > ?` (a placeholder in the literal, so the walk cannot see it);"
        " with no prior coverage break that bound is datetime.min and the read is a"
        " full scan of the Kalshi rows today as well"
    ),
}


def _text(node: ast.AST) -> str | None:
    """The literal text of a string expression, placeholders as `{}`."""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.JoinedStr):
        return "".join(
            v.value if isinstance(v, ast.Constant) and isinstance(v.value, str) else "{}"
            for v in node.values
        )
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        left, right = _text(node.left), _text(node.right)
        if left is not None and right is not None:
            return left + right
    return None


def _docstrings(tree: ast.AST) -> set[int]:
    out = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            body = getattr(node, "body", [])
            if body and isinstance(body[0], ast.Expr) and isinstance(body[0].value, ast.Constant):
                out.add(id(body[0].value))
    return out


def fold_dependent(source: str) -> list[tuple[str, int]]:
    """(enclosing function, line) of every SQL literal in `source` that names
    a big table, aggregates, and carries no `recv_ts` comparison."""
    tree = ast.parse(source)
    skip = _docstrings(tree)
    found: list[tuple[str, int]] = []

    class V(ast.NodeVisitor):
        def __init__(self):
            self.stack: list[str] = []
            self.inside: set[int] = set()

        def _scoped(self, node):
            self.stack.append(node.name)
            self.generic_visit(node)
            self.stack.pop()

        visit_FunctionDef = visit_AsyncFunctionDef = _scoped

        def generic_visit(self, node):
            if id(node) not in self.inside and id(node) not in skip:
                text = _text(node)
                if text is not None:
                    # One literal, judged whole; do not judge its pieces again.
                    self.inside.update(id(n) for n in ast.walk(node))
                    if (
                        NAMES_BIG.search(text)
                        and AGGREGATE.search(text)
                        and not BOUNDED.search(text)
                    ):
                        found.append((self.stack[-1] if self.stack else "<module>", node.lineno))
            super().generic_visit(node)

    V().visit(tree)
    return found


def sites() -> dict[str, int]:
    out: dict[str, int] = {}
    for pkg in PACKAGES:
        for path in sorted((ROOT / pkg).rglob("*.py")):
            rel = path.relative_to(ROOT).as_posix()
            for func, line in fold_dependent(path.read_text()):
                out.setdefault(f"{rel}::{func}", line)
    return out


def test_the_walk_sees_the_statement_it_exists_for():
    """Vacuity guard, both arms, on the exact shapes the repo has used."""
    bad = """
def anchor(conn):
    return conn.execute("SELECT max(recv_ts) FROM book_events").fetchone()[0]

def window(conn, hours):
    return conn.execute(
        "SELECT max(recv_ts) - INTERVAL 1 HOUR * CAST(? AS INTEGER) FROM book_events",
        [hours],
    ).fetchone()[0]

def fresh(conn, now):
    return conn.execute("SELECT epoch(? - max(recv_ts)) FROM stream_trades", [now])

def counts(conn, t):
    q = "SELECT count(*)" + " FROM stream_ticker"
    return conn.execute(q)
"""
    assert [f for f, _ in fold_dependent(bad)] == ["anchor", "window", "fresh", "counts"]
    good = '''
def poll(conn, cursor):
    """SELECT max(recv_ts) FROM book_events -- a docstring is not a statement."""
    return conn.execute(
        "SELECT venue, market_id FROM book_events WHERE recv_ts > ? ORDER BY recv_ts", [cursor]
    )

def bounded(conn, lo):
    return conn.execute(f"SELECT count(*) FROM book_events WHERE recv_ts > ? AND {lo}")

def part(conn):
    return conn.execute("SELECT max(recv_ts) FROM book_events_head")

def helper(conn, table):
    return conn.execute(f"SELECT max(recv_ts) FROM {table}")
'''
    assert fold_dependent(good) == []


def test_no_unbounded_aggregate_over_a_big_stream_table_outside_the_helpers():
    found = sites()
    new = set(found) - set(ALLOWED)
    assert not new, (
        "an aggregate over book_events / stream_ticker / stream_trades with no recv_ts"
        " bound: on a head-split archive that is a full scan of the view (75 s for"
        " max(recv_ts), measured). Ask hyxlab.streamstore.newest_recv_ts / row_count,"
        " bound it on recv_ts, or list it in ALLOWED with what it costs: "
        + ", ".join(f"{k} (line {found[k]})" for k in sorted(new))
    )
    gone = set(ALLOWED) - set(found)
    assert not gone, f"ALLOWED names sites that no longer exist: {sorted(gone)}"
