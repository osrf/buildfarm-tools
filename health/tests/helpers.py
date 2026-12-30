"""Shared by the page and alert tests."""

from buildfarm_health.collector import discover
from buildfarm_health.layout import Distro
from buildfarm_health.store import Store

DISTROS = [Distro("rolling", "Rci", "Rolling"), Distro("lyrical", "Lci", "Lyrical"),
           Distro("jazzy", "Jci", "Jazzy"), Distro("humble", "Hci", "Humble"), Distro("x", "Xci", "X")]


def new_store(path):
    store = Store(str(path))
    for cls in discover().values():
        store.ensure(cls.schema)
    return store


def write(store, ts, records):
    for record in records:
        store.execute(record.statements(store, ts))
