import argparse
import os
import sys
from pathlib import Path

from typing import Any

if sys.version_info >= (3, 11):
    import tomllib
else:
    import tomli as tomllib

from .collector import build, discover
from .runner import run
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


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="buildfarm-health")
    sub = parser.add_subparsers(dest="cmd", required=True)
    c = sub.add_parser("collect", help="run the configured collectors")
    c.add_argument("--config", default=DEFAULT_CONFIG)
    c.add_argument("--db", default="health.db")
    c.add_argument("--only", help="comma-separated collector types, e.g. github_repo,build_queue")
    sub.add_parser("list", help="list available collector types")
    args = parser.parse_args(argv)

    if args.cmd == "list":
        for kind, cls in sorted(discover().items()):
            doc = (sys.modules[cls.__module__].__doc__ or "").strip().splitlines()
            print(f"{kind:16} {getattr(cls, 'summary', doc[0] if doc else '')}")
        return 0
    return collect(args.config, args.db, args.only.split(",") if args.only else None)
