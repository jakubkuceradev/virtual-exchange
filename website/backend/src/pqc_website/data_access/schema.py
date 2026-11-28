"""The tables of website.sqlite3 and how older files are upgraded.

Every store keeps its tables in this one file. The file records its version in
`PRAGMA user_version`; `MIGRATIONS[n]` upgrades a version-n file to n + 1.
"""

SCHEMA_VERSION = 3

COMPETITION_TABLES = """
CREATE TABLE state (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    body TEXT NOT NULL
);
INSERT INTO state VALUES (1, '{}');
CREATE TABLE marks (at INTEGER PRIMARY KEY, price TEXT);
CREATE TABLE baselines (
    period TEXT NOT NULL,
    start INTEGER NOT NULL,  -- 0 for the continuous period
    account_id TEXT NOT NULL,
    value TEXT NOT NULL,
    fill_count INTEGER NOT NULL,
    at INTEGER NOT NULL,
    PRIMARY KEY (period, start, account_id)
) WITHOUT ROWID;
CREATE TABLE frozen (
    period TEXT NOT NULL,
    start INTEGER NOT NULL,
    end INTEGER NOT NULL,
    frozen_at INTEGER NOT NULL,
    rows TEXT NOT NULL,
    PRIMARY KEY (period, start)
) WITHOUT ROWID;
CREATE TABLE series (
    account_id TEXT NOT NULL,
    at INTEGER NOT NULL,
    value TEXT NOT NULL,
    PRIMARY KEY (account_id, at)
) WITHOUT ROWID;
CREATE INDEX series_at ON series (at);
"""

BOT_REGISTRY_TABLES = """
CREATE TABLE bots (
    id INTEGER PRIMARY KEY,
    account_id TEXT NOT NULL,
    name TEXT NOT NULL,
    script_path TEXT NOT NULL,      -- relative to the state directory
    script_sha256 TEXT NOT NULL,
    created_at INTEGER NOT NULL,
    desired TEXT NOT NULL DEFAULT 'stopped'  -- what the user asked for
        CHECK (desired IN ('running', 'stopped')),
    status TEXT  -- what is known about the bot's process
        CHECK (status IN ('starting', 'running', 'failed', 'stopped', 'stopping')),
    status_reason TEXT,
    status_at INTEGER,
    UNIQUE (account_id, name)
);
CREATE UNIQUE INDEX bots_one_running_per_account
    ON bots (account_id) WHERE desired = 'running';
"""

BOT_INSTRUMENTS = """
-- The instrument a bot runs, or last ran, on; null until it is first started.
ALTER TABLE bots ADD COLUMN instrument_id TEXT;
"""

SCHEMA = COMPETITION_TABLES + BOT_REGISTRY_TABLES + BOT_INSTRUMENTS

MIGRATIONS = {
    1: BOT_REGISTRY_TABLES,
    2: BOT_INSTRUMENTS,
}
