"""SQLite storage. Every table is prefixed `health_`, so the data can live in its own file or
alongside the buildfarmer tables without colliding with them."""

import sqlite3
from typing import Any

from .records import Statement

DAY = 86400

# Tables every collector can rely on.
CORE_SCHEMA = """
CREATE TABLE IF NOT EXISTS health_observation (
  ts      INTEGER NOT NULL,              -- unix seconds, collection time
  source  TEXT    NOT NULL,              -- e.g. 'rosdistro'
  metric  TEXT    NOT NULL,              -- e.g. 'open_prs'
  labels  TEXT    NOT NULL DEFAULT '{}', -- canonical JSON (sorted keys)
  value   REAL    NOT NULL,
  PRIMARY KEY (ts, source, metric, labels)
);
CREATE INDEX IF NOT EXISTS health_observation_series
  ON health_observation (source, metric, labels, ts);

-- One row per collector per run, so consumers can tell "no data" from "collection is broken".
CREATE TABLE IF NOT EXISTS health_run (
  ts         INTEGER NOT NULL,
  collector  TEXT    NOT NULL,
  ok         INTEGER NOT NULL,
  error      TEXT,
  PRIMARY KEY (ts, collector)
);
"""


class Store:
    def __init__(self, path: str):
        self.db = sqlite3.connect(path)
        self.db.row_factory = sqlite3.Row
        self.ensure(CORE_SCHEMA)

    def ensure(self, schema: str) -> None:
        """Apply idempotent (`IF NOT EXISTS`) DDL."""
        self.db.executescript(schema)

    def close(self) -> None:
        self.db.close()

    def execute(self, stmts: list[Statement]) -> None:
        """Run statements in one transaction."""
        with self.db:
            for sql, params in stmts:
                self.db.execute(sql, params)

    def query(self, sql: str, params: list[Any] | None = None) -> list[dict[str, Any]]:
        return [dict(r) for r in self.db.execute(sql, params or [])]
