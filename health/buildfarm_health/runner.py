"""Run collectors. One unreachable source must not stop the others from being recorded."""

import sys
import time

from .collector import Collector, prune
from .records import Statement
from .store import Store


def _due(store: Store, collector: Collector, ts: int) -> bool:
    if not collector.interval_s:
        return True
    return not store.query("SELECT 1 FROM health_run WHERE collector = ? AND ok = 1 AND ts > ?",
                           [collector.name, ts - collector.interval_s])


def _record_run(ts: int, name: str, ok: bool, error: str | None = None) -> Statement:
    return ("INSERT OR REPLACE INTO health_run (ts, collector, ok, error) VALUES (?, ?, ?, ?)",
            [ts, name, int(ok), error])


def run(store: Store, collectors: list[Collector], ts: int | None = None) -> dict[str, str]:
    """Run each collector that is due; return {name: error} for the ones that failed. A collector's
    records are written in one transaction: all of them or none."""
    ts = int(time.time()) if ts is None else ts
    failed = {}
    for c in collectors:
        try:
            store.ensure(c.schema)
            if not _due(store, c, ts):
                print(f"{c.name}: not due")
                continue
            c.prepare(store)
            records = c.collect()
            stmts = [s for r in records for s in r.statements(store, ts)]
            store.execute(stmts + [_record_run(ts, c.name, True)])
        except Exception as e:
            print(f"{c.name}: FAILED: {e}", file=sys.stderr)
            failed[c.name] = str(e)
            store.execute([_record_run(ts, c.name, False, str(e))])
            continue
        print(f"{c.name}: {len(records)} records")
    prune(store, collectors, ts)
    return failed
