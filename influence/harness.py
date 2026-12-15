"""Try a loader against an existing graph without rebuilding it (about a minute instead of a full build).

    from influence.harness import graph_from
    g = graph_from("graph.db")            # every entity of that graph, keyed as Graph keys them
    load_something(g, "something.duckdb")  # the loader adds entities and edges the usual way
    g.new_entities()                        # rows the loader created
    g.edges                                 # edges it added: (src, dst, type, amount, date, category, note, source, filing_id, n)

Committees are registered as org aliases (Graph.org then resolves a committee's name to it, as load_calaccess
arranges in a real build). Nothing is written to the existing graph: the scratch file only holds an empty schema.
Edges are kept in memory (flush is turned off), so keep test runs to one loader at a time.
"""
import sqlite3

from .build_graph import Graph
from .normalize import org_key


class HarnessGraph(Graph):
    def flush(self):     # keep every edge in memory for inspection
        pass

    def new_entities(self):
        return [r for r in self.rows[self.loaded:] if r]


def graph_from(path, scratch="/tmp/harness_scratch.db"):
    g = HarnessGraph(scratch)
    con = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    top = con.execute("SELECT MAX(id) FROM entities").fetchone()[0] or 0
    g.rows = [None] * top
    for eid, kind, name, norm, city, state, ext, detail in con.execute(
            "SELECT id, kind, name, norm, city, state, ext_id, detail FROM entities"):
        g.ids[(kind, norm)] = eid
        g.rows[eid - 1] = [eid, kind, name, norm, city, state, ext, detail]
        if kind == "committee" and name:
            g.org_alias.setdefault(org_key(name), eid)
    g.loaded = top
    con.close()
    return g
