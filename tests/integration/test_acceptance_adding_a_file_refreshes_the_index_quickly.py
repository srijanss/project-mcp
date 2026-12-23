import re

from project_mcp.config import load_config
from project_mcp.db import get_connection
from project_mcp.indexer import refresh_index, run_scan

# draw.py imports app.shapes before that file exists.
EARLIER_FILES = {
    "app/__init__.py": "",
    "app/draw.py": (
        "from app.shapes import SIDES, Shape, build\n\n\n"
        "class Square(Shape):\n"
        "    def size(self, other):\n"
        "        build()\n"
        "        return other.colour, SIDES\n"
    ),
}
ADDED_FILE = (
    "app/shapes.py",
    "SIDES = 4\n\n\n"
    "class Shape:\n"
    "    colour = 'red'\n\n\n"
    "def build():\n"
    "    return Shape()\n",
)


def _write(project_root, path, source):
    (project_root / path).parent.mkdir(parents=True, exist_ok=True)
    (project_root / path).write_text(source)


def _links(conn):
    """Every relationship, with row ids replaced by the names they stand for."""
    names = {
        "file": dict(conn.execute("SELECT id, path FROM files")),
        "symbol": dict(conn.execute("SELECT id, qualified_name FROM symbols")),
    }
    return sorted(
        (
            kind,
            confidence or "",
            names[source_type][source_id],
            names[target_type][target_id],
            evidence or "",
        )
        for source_type, source_id, target_type, target_id, kind, confidence, evidence in (
            conn.execute(
                "SELECT source_entity_type, source_entity_id, target_entity_type,"
                " target_entity_id, relationship_type, confidence, evidence_json"
                " FROM relationships"
            )
        )
    )


def test_adding_a_file_removes_old_links_by_source_and_links_like_a_full_build(tmp_path):
    refreshed_root, built_root = tmp_path / "refreshed", tmp_path / "built"
    for path, source in EARLIER_FILES.items():
        _write(refreshed_root, path, source)
        _write(built_root, path, source)
    _write(built_root, *ADDED_FILE)
    built = get_connection(built_root)
    run_scan(built, built_root, load_config(built_root))
    conn = get_connection(refreshed_root)
    config = load_config(refreshed_root)
    run_scan(conn, refreshed_root, config)

    _write(refreshed_root, *ADDED_FILE)
    statements = []
    conn.set_trace_callback(statements.append)
    refresh_index(conn, refreshed_root, config)
    conn.set_trace_callback(None)

    assert _links(conn) == _links(built)
    assert {("calls", "high"), ("references", "low"), ("references", "high"), ("inherits", "high")} <= {
        link[:2] for link in _links(conn)
    }
    removals = [
        sql
        for sql in statements
        if sql.lstrip().startswith("DELETE FROM relationships")
        and "target_entity_type = 'symbol'" in sql
        and "source_entity_type = 'symbol'" in sql
        and "source_entity_id IN (SELECT id FROM symbols WHERE file_id = " in sql
    ]
    # Calls, low-confidence references, inherits, constants and classes.
    shapes = {re.sub(r"\d+", "?", sql) for sql in removals}
    assert len(shapes) == 4, shapes
    assert conn.execute("SELECT name FROM sqlite_master WHERE name = 'sqlite_stat1'").fetchone() is None
    for sql in removals:
        plan = " ".join(row[-1] for row in conn.execute(f"EXPLAIN QUERY PLAN {sql}"))
        assert "relationships_by_source (source_entity_type=? AND source_entity_id=?)" in plan, plan
        # Reading every symbol once per relinked file grows with the project squared.
        assert "SCAN symbols" not in plan, plan
