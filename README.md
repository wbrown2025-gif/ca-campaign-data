# CA Campaign Data

Nightly CAL-ACCESS build for botassistant.dev (`campaigns.db.gz`), plus the
**influence map**: code that turns that data, and other public filings, into
one linked graph of who gives, who is paid, and who is tied to whom.

## Influence map

```
python -m influence.build_graph campaigns.db.gz graph.db   # about 15 seconds
python -m influence.query search "new car dealers"
python -m influence.query brief 327 > rivas.md              # briefing for one entity
python -m influence.query path 1711 203873                  # shortest chain of filings between two
python -m influence.query shared 327 1711                   # everything both are tied to
python -m influence.query receipts 1711 1052                # filing ids behind one link
```

- `influence/schema.sql`: `entities`, `aliases` (every spelling merged, with confidence), `edges` (one row per filing line, with its filing id), `links` (rolled up for graph walks).
- `influence/normalize.py`: matching rules. Organizations merge on a normalized name; people merge only on last name, first name and city.
- `influence/build_graph.py`: one loader per source. Today: `load_campaigns` (candidates, their committees, contributions, payments, other committees' spending).
- `influence/query.py`, `influence/briefing.py`: search, path, shared ties, receipts, and the per-entity briefing.

### Status (2026-12-09)

Built from the existing nightly database only: 2026 statewide and legislative
candidate committees. Not loaded yet, in priority order:

1. Full CAL-ACCESS raw export: every committee (PACs, parties, measures, IE committees) and committee names for the `name pending` spenders.
2. CAL-ACCESS lobbying tables: firms, lobbyists, clients, quarterly payments, activity expenses, bills lobbied.
3. FPPC behested payments (Form 803).
4. Nonprofit 990s, Attorney General charity registry, Secretary of State business officers.
5. Bills, votes and hearing testimony.

Design notes and open decisions: https://claude.ai/artifact/KdUDe68LVJaPjcvd8vt4iB

Tests: `python -m pytest tests`
