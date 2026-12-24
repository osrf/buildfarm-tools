"""The collector contract and registry. See ../README.md for how to add one."""

import importlib
import pkgutil
from dataclasses import dataclass
from collections.abc import Sequence
from typing import Any, ClassVar

from .records import Record
from .store import DAY, Store


@dataclass(frozen=True)
class Retention:
    """Delete rows of `table` whose `column` (unix seconds) is older than `days`. Rows where the
    column is NULL are kept."""

    table: str
    column: str
    days: int


CORE_RETENTION = (Retention("health_observation", "ts", 120), Retention("health_run", "ts", 45))

REGISTRY: dict[str, type["Collector"]] = {}


class Collector:
    """A data source. Subclasses set `type` (the name used in config.toml) and implement `collect`.
    Constructor arguments are the keys of the config entry."""

    type: ClassVar[str]
    schema: ClassVar[str] = ""                           # extra tables, if observations don't fit
    retention: ClassVar[tuple[Retention, ...]] = ()      # how long those tables are kept
    interval_s: ClassVar[int] = 0                        # minimum time between successful runs

    def __init_subclass__(cls, **kwargs: Any) -> None:
        super().__init_subclass__(**kwargs)
        kind = cls.__dict__.get("type")
        if kind:  # classes without their own `type` are shared base classes
            if kind in REGISTRY:
                raise ValueError(f"duplicate collector type {kind!r}")
            REGISTRY[kind] = cls

    @property
    def name(self) -> str:
        """Identifies one configured instance, e.g. in health_run. Override when a type is
        configured more than once."""
        return self.type

    def prepare(self, store: Store) -> None:
        """Called before `collect`, to look up what is already stored and need not be refetched."""

    def collect(self) -> Sequence[Record]:
        raise NotImplementedError


def discover() -> dict[str, type[Collector]]:
    """Import every module in the collectors package, which registers its classes."""
    from . import collectors

    for module in pkgutil.iter_modules(collectors.__path__):
        importlib.import_module(f"{collectors.__name__}.{module.name}")
    return REGISTRY


def build(entries: list[dict[str, Any]]) -> list[Collector]:
    registry = discover()
    out = []
    for entry in entries:
        options = dict(entry)
        kind = options.pop("type")
        if kind not in registry:
            raise ValueError(f"unknown collector type {kind!r}; known: {sorted(registry)}")
        out.append(registry[kind](**options))
    names = [c.name for c in out]
    if len(names) != len(set(names)):
        raise ValueError(f"collector names must be unique: {sorted(names)}")
    return out


def prune(store: Store, collectors: list[Collector], ts: int) -> None:
    rules = set(CORE_RETENTION).union(*(c.retention for c in collectors))
    store.execute([(f"DELETE FROM {r.table} WHERE {r.column} < ?", [ts - r.days * DAY]) for r in rules])
