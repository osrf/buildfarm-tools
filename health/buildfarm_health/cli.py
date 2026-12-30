import argparse
import os
import sys
import time
from pathlib import Path

from typing import Any

if sys.version_info >= (3, 11):
    import tomllib
else:
    import tomli as tomllib

from .alerts import Thresholds, evaluate
from .collector import build, discover
from .layout import Distro
from .runner import run
from .site import render
from .store import Store

DEFAULT_CONFIG = Path(__file__).resolve().parents[1] / "config.toml"


def load_config(path: str | Path) -> dict[str, Any]:
    with open(path, "rb") as f:
        return tomllib.load(f)


def collect(config: str | Path, db: str, only: list[str] | None = None) -> int:
    """Exit non-zero only when every collector that was asked for failed."""
    entries = load_config(config).get("collectors", [])
    if only:
        entries = [e for e in entries if e["type"] in only]
    if not entries:
        raise SystemExit(f"no collectors configured{f' of type {only}' if only else ''}")
    collectors = build(entries)
    store = Store(db)
    try:
        failed = run(store, collectors)
    finally:
        store.close()
    if os.environ.get("GITHUB_ACTIONS"):
        for name, error in failed.items():
            print(f"::warning title=collector {name} failed::{error}")
    if failed:
        print(f"{len(failed)} of {len(collectors)} collector(s) failed", file=sys.stderr)
    return 1 if len(failed) == len(collectors) else 0


def show(config: str | Path, db: str, out: str | None) -> int:
    """Render the page to `out`; without it, print the alerts and exit 2 if any are 'bad'."""
    cfg = load_config(config)
    distros = [Distro(**d) for d in cfg.get("site", {}).get("distros", [])]
    thresholds = Thresholds.from_config(cfg.get("alerts"))
    collectors = {c.name for c in build(cfg.get("collectors", []))}
    if not Path(db).exists():
        raise SystemExit(f"no database at {db}; run `collect` first")
    store = Store(db)
    try:
        if out is not None:
            print(render(store, out, distros, thresholds, collectors))
            return 0
        found = evaluate(store, time.time(), distros, thresholds, collectors)
    finally:
        store.close()
    for a in found:
        print(f"[{a.severity}] {a.tab}: {a.title}" + (f" ({a.detail})" if a.detail else ""))
    print(f"{len(found)} alert(s)")
    return 2 if any(a.severity == "bad" for a in found) else 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="buildfarm-health")
    sub = parser.add_subparsers(dest="cmd", required=True)
    c = sub.add_parser("collect", help="run the configured collectors")
    c.add_argument("--config", default=DEFAULT_CONFIG)
    c.add_argument("--db", default="health.db")
    c.add_argument("--only", help="comma-separated collector types, e.g. github_repo,build_queue")
    r = sub.add_parser("render", help="write the status page")
    r.add_argument("--out", default="site")
    a = sub.add_parser("alerts", help="print firing alerts")
    for p in (r, a):
        p.add_argument("--config", default=DEFAULT_CONFIG)
        p.add_argument("--db", default="health.db")
    sub.add_parser("list", help="list available collector types")
    args = parser.parse_args(argv)

    if args.cmd == "list":
        for kind, cls in sorted(discover().items()):
            doc = (sys.modules[cls.__module__].__doc__ or "").strip().splitlines()
            print(f"{kind:16} {getattr(cls, 'summary', doc[0] if doc else '')}")
        return 0
    if args.cmd in ("render", "alerts"):
        return show(args.config, args.db, args.out if args.cmd == "render" else None)
    return collect(args.config, args.db, args.only.split(",") if args.only else None)
