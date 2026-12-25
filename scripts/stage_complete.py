"""Exit 0 when a freshly staged database may replace the old one: no table is gone or has lost more than half its rows.

    python3 scripts/stage_complete.py NEW.duckdb OLD.duckdb
"""
import os
import sys

import duckdb


def tables(path):
    with duckdb.connect(path, read_only=True) as con:
        names = [r[0] for r in con.execute("SELECT table_name FROM information_schema.tables").fetchall()]
        return {t: con.execute(f'SELECT count(*) FROM "{t}"').fetchone()[0] for t in names}


new, old = sys.argv[1:3]
if os.path.exists(old):
    a, b = tables(old), tables(new)
    lost = [t for t in a if a[t] and b.get(t, 0) < a[t] / 2]
    if lost:
        print(f"kept {old}: the new stage is missing most of {', '.join(lost)}")
        sys.exit(1)
