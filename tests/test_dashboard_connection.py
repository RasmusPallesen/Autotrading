"""
Guard for the dashboard's database connection.

The dashboard only reads. Without autocommit, psycopg2 opens a transaction on the first SELECT
and never ends it, so the cached connection sat "idle in transaction" holding an ACCESS SHARE
lock on every table it had read. That blocks any ALTER TABLE: it stalled a schema change on
research_signals in production. (Verified on a real Postgres: before -> 1 idle-in-transaction
session and the ALTER could not get its lock; after -> 0 and it could.)

dashboard_cloud.py needs streamlit and a live database to import, so this checks the source.
"""

import ast
from pathlib import Path

SRC = Path(__file__).resolve().parent.parent / "dashboard_cloud.py"


def _tree():
    return ast.parse(SRC.read_text(encoding="utf-8"))


def test_get_conn_enables_autocommit():
    get_conn = next(
        n for n in _tree().body if isinstance(n, ast.FunctionDef) and n.name == "get_conn"
    )
    enabled = [
        n for n in ast.walk(get_conn)
        if isinstance(n, ast.Assign)
        and any(isinstance(t, ast.Attribute) and t.attr == "autocommit" for t in n.targets)
        and isinstance(n.value, ast.Constant) and n.value.value is True
    ]
    assert enabled, "get_conn() must set conn.autocommit = True (read-only dashboard)"


def test_there_is_a_single_place_that_opens_a_database_connection():
    """A second psycopg2.connect() would need the same autocommit treatment."""
    calls = [
        n for n in ast.walk(_tree())
        if isinstance(n, ast.Call)
        and isinstance(n.func, ast.Attribute) and n.func.attr == "connect"
        and isinstance(n.func.value, ast.Name) and n.func.value.id == "psycopg2"
    ]
    assert len(calls) == 1, f"expected exactly one psycopg2.connect call, found {len(calls)}"


def test_dashboard_does_not_write_to_the_database():
    """autocommit is only safe because the dashboard never writes; if that changes, revisit it."""
    import re
    write_sql = re.compile(
        r"^\s*(insert\s+into|delete\s+from|update\s+\w+\s+set|truncate|drop\s+table|alter\s+table)\b",
        re.IGNORECASE | re.MULTILINE,
    )
    offenders = [
        n.value[:60] for n in ast.walk(_tree())            # string literals only: comments are ignored
        if isinstance(n, ast.Constant) and isinstance(n.value, str) and write_sql.search(n.value)
    ]
    assert not offenders, f"dashboard now contains write SQL, re-check the autocommit assumption: {offenders}"
