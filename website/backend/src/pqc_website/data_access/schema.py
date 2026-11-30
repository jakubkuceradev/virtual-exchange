"""The tables of website.sqlite3 and how older files are upgraded.

Every store keeps its tables in this one file. The file records its version in
`PRAGMA user_version`; `MIGRATIONS[n]` upgrades a version-n file to n + 1.
"""

SCHEMA_VERSION = 5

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
    id INTEGER PRIMARY KEY AUTOINCREMENT,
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

MARKS_PER_INSTRUMENT = """
-- Price samples per instrument. Samples of the single earlier instrument are
-- dropped (they cover only the last few minutes), and so is the last
-- observation, whose rows had one cash and one asset amount.
DROP TABLE marks;
CREATE TABLE marks (
    instrument_id TEXT NOT NULL,
    at INTEGER NOT NULL,
    price TEXT,
    PRIMARY KEY (instrument_id, at)
) WITHOUT ROWID;
UPDATE state SET body = json_remove(body, '$.last');
"""

BOT_RUN_IDS = """
-- Unique per-run identifier sent as bot_run_id so status reports match the
-- current run without wall-clock comparison or deleted-id collisions, and
-- block starting another bot while one is still stopping.
ALTER TABLE bots ADD COLUMN run_id TEXT;
UPDATE bots SET run_id = CAST(id AS TEXT) WHERE status IS NOT NULL;
DROP INDEX bots_one_running_per_account;
CREATE UNIQUE INDEX bots_one_running_per_account
    ON bots (account_id) WHERE desired = 'running' OR status = 'stopping';
"""

SCHEMA = (
    COMPETITION_TABLES
    + BOT_REGISTRY_TABLES
    + BOT_INSTRUMENTS
    + MARKS_PER_INSTRUMENT
    + BOT_RUN_IDS
)

MIGRATIONS = {
    1: BOT_REGISTRY_TABLES,
    2: BOT_INSTRUMENTS,
    3: MARKS_PER_INSTRUMENT,
    4: BOT_RUN_IDS,
}
