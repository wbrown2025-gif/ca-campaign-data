-- One node per real-world person, organization, committee or official.
CREATE TABLE entities (
    id INTEGER PRIMARY KEY,
    kind TEXT NOT NULL,        -- person | org | committee | candidate | (later) firm, nonprofit, bill
    name TEXT NOT NULL,        -- best display name
    norm TEXT NOT NULL,        -- normalized key used for matching
    city TEXT, state TEXT,
    ext_id TEXT,               -- state filer id where one exists
    detail TEXT                -- party, office, role ...
);
CREATE UNIQUE INDEX ux_entity ON entities(kind, norm);
CREATE INDEX ix_entity_ext ON entities(ext_id);

-- Keys of nodes folded into another one, so a file keyed by an old name still finds the surviving node.
CREATE TABLE merged (kind TEXT NOT NULL, norm TEXT NOT NULL, id INTEGER NOT NULL, PRIMARY KEY (kind, norm));
CREATE VIEW entity_keys AS SELECT kind, norm, id FROM entities UNION ALL SELECT kind, norm, id FROM merged;

-- Every raw spelling that was merged into an entity, with how sure the match is.
CREATE TABLE aliases (
    entity_id INTEGER NOT NULL, raw_name TEXT NOT NULL, source TEXT NOT NULL,
    n INTEGER NOT NULL DEFAULT 1, confidence REAL NOT NULL DEFAULT 1.0,
    PRIMARY KEY (entity_id, raw_name, source)
);

-- One row per reported transaction or relationship. filing_id is the receipt.
CREATE TABLE edges (
    id INTEGER PRIMARY KEY,
    src INTEGER NOT NULL, dst INTEGER NOT NULL,
    type TEXT NOT NULL,        -- gave | paid | ie_support | ie_oppose | controls | employs
    amount REAL, date TEXT,
    category TEXT,             -- expense code, form schedule ...
    note TEXT,
    source TEXT NOT NULL,      -- which dataset
    filing_id TEXT,
    n INTEGER NOT NULL DEFAULT 1   -- transactions summed into this row (bulk sources arrive pre-summed)
);
CREATE INDEX ix_edges_src ON edges(src, type);
CREATE INDEX ix_edges_dst ON edges(dst, type);

-- Rolled-up edges for graph walks.
CREATE TABLE links (
    src INTEGER NOT NULL, dst INTEGER NOT NULL, type TEXT NOT NULL,
    total REAL, n INTEGER, first_date TEXT, last_date TEXT,
    PRIMARY KEY (src, dst, type)
);
CREATE INDEX ix_links_dst ON links(dst);

CREATE VIRTUAL TABLE entity_fts USING fts5(name, content='entities', content_rowid='id');
CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT);
