"""What collectors return. A record knows how to write itself, so adding a new kind of data never
means touching the runner or the store."""

import json
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from .store import Store

Statement = tuple[str, list[Any]]


class Record:
    def statements(self, store: "Store", ts: int) -> list[Statement]:
        """SQL that stores this record, collected at `ts`. `store` is there for records that have
        to compare against what is already stored."""
        raise NotImplementedError


@dataclass(frozen=True)
class Observation(Record):
    """One point of a time series. Enough for most new metrics, with no schema change."""

    source: str
    metric: str
    value: float
    labels: dict[str, str] = field(default_factory=dict)

    def statements(self, store: "Store", ts: int) -> list[Statement]:
        labels = json.dumps(self.labels, sort_keys=True, separators=(",", ":"))
        return [("INSERT OR REPLACE INTO health_observation (ts, source, metric, labels, value) "
                 "VALUES (?, ?, ?, ?, ?)", [ts, self.source, self.metric, labels, self.value])]
