"""db_release.sh against a fake `gh` that keeps one release in a directory."""

import os
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "db_release.sh"

FAKE_GH = """
import json, os, shutil, sys
from pathlib import Path

release = Path(os.environ["FAKE_RELEASE"])
command, args = sys.argv[2], sys.argv[3:]
if command in os.environ.get("FAKE_FAIL", "").split(","):
    sys.exit("HTTP 502")
if command == "list":
    if release.exists():
        print("health-data")
elif command == "create":
    release.mkdir()
elif command == "view":
    query = args[args.index("--jq") + 1]
    for path in sorted(release.iterdir(), reverse=True):
        # An empty file stands for an upload that never finished.
        if "uploaded" not in query or path.stat().st_size:
            print(path.name)
elif command == "download":
    name = args[args.index("--pattern") + 1]
    shutil.copy(release / name, args[args.index("--output") + 1])
elif command == "upload":
    shutil.copy(args[1], release)
elif command == "delete-asset":
    (release / args[1]).unlink()
"""


class Release:
    def __init__(self, root: Path) -> None:
        self.root = root
        self.dir = root / "release"
        self.db = root / "health.db"
        gh = root / "bin" / "gh"
        gh.parent.mkdir()
        gh.write_text(f"#!{sys.executable}\n{FAKE_GH}")
        gh.chmod(0o755)
        self.env = dict(os.environ, FAKE_RELEASE=str(self.dir), GITHUB_RUN_ID="7",
                        PATH=f"{gh.parent}{os.pathsep}{os.environ['PATH']}")

    def run(self, command: str, **env: str) -> "subprocess.CompletedProcess[str]":
        return subprocess.run([str(SCRIPT), command, str(self.db)], env={**self.env, **env},
                              capture_output=True, text=True)

    def save(self, stamp: str, content: str) -> str:
        self.dir.mkdir(exist_ok=True)
        name = f"health-{stamp}T000000Z-1.db"
        (self.dir / name).write_text(content)
        return name

    def names(self) -> list[str]:
        return sorted(p.name for p in self.dir.iterdir())


@pytest.fixture
def release(tmp_path: Path) -> Release:
    return Release(tmp_path)


def test_first_run_starts_without_a_database(release: Release) -> None:
    assert release.run("download").returncode == 0
    assert not release.db.exists()


def test_downloads_newest_finished_upload(release: Release) -> None:
    release.save("20260101", "old")
    release.save("20260102", "new")
    release.save("20260103", "")
    assert release.run("download").returncode == 0
    assert release.db.read_text() == "new"


@pytest.mark.parametrize("failing", ["list", "view", "download"])
def test_download_errors_are_not_mistaken_for_an_empty_release(
        release: Release, failing: str) -> None:
    release.save("20260101", "data")
    assert release.run("download", FAKE_FAIL=failing).returncode != 0
    assert not release.db.exists()


def test_upload_creates_the_release_and_round_trips(release: Release) -> None:
    release.db.write_text("data")
    assert release.run("upload").returncode == 0
    release.db.unlink()
    assert release.run("download").returncode == 0
    assert release.db.read_text() == "data"


def test_upload_keeps_only_the_newest(release: Release) -> None:
    old = [release.save(f"2026010{day}", "x") for day in (1, 2, 3)]
    (release.dir / "notes.txt").write_text("unrelated")
    release.db.write_text("data")
    assert release.run("upload", HEALTH_KEEP="2").returncode == 0
    names = release.names()
    assert len(names) == 3 and old[2] in names and "notes.txt" in names
    assert old[0] not in names and old[1] not in names


def test_failed_upload_deletes_nothing(release: Release) -> None:
    old = release.save("20260101", "x")
    release.db.write_text("data")
    assert release.run("upload", FAKE_FAIL="upload", HEALTH_KEEP="1").returncode != 0
    assert release.names() == [old]


def test_failed_prune_does_not_fail_the_upload(release: Release) -> None:
    release.save("20260101", "x")
    release.db.write_text("data")
    result = release.run("upload", FAKE_FAIL="delete-asset", HEALTH_KEEP="1")
    assert result.returncode == 0 and "could not delete" in result.stderr


def test_upload_refuses_a_missing_database(release: Release) -> None:
    assert release.run("upload").returncode != 0
    assert not release.dir.exists()
