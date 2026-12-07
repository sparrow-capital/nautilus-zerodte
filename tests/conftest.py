"""Suite-wide isolation: tests never write real run artifacts and never inherit a live opt-in."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import pytest

from nautilus_zerodte.config import LIVE_ENV_VAR, RUNS_DIR_ENV_VAR, AppConfig, load_config

REPO_ROOT = Path(__file__).resolve().parents[1]
REPO_RUNS_DIR = REPO_ROOT / "runs"


def _snapshot_runs_dir() -> dict[str, tuple[int, int]] | None:
    """(size, mtime_ns) per entry, enough to see an append; None when runs/ is absent."""
    if not REPO_RUNS_DIR.exists():
        return None
    return {
        str(path.relative_to(REPO_RUNS_DIR)): (path.stat().st_size, path.stat().st_mtime_ns)
        for path in sorted(REPO_RUNS_DIR.rglob("*"))
    }


@pytest.fixture(autouse=True)
def _isolated_environment(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> Iterator[None]:
    """Run artifacts go to tmp_path, the live opt-in starts unset, the real runs/ stays untouched.

    The redirect only covers code that asks `runs_dir()`. A hardcoded "runs/..." path bypasses
    it; the snapshot catches that, per test so that the failure names the test.
    """
    monkeypatch.setenv(RUNS_DIR_ENV_VAR, str(tmp_path / "runs"))
    monkeypatch.delenv(LIVE_ENV_VAR, raising=False)
    before = _snapshot_runs_dir()
    yield
    after = _snapshot_runs_dir()
    assert after == before, f"{request.node.nodeid} changed {REPO_RUNS_DIR}: {before} -> {after}"


@pytest.fixture
def app_config() -> AppConfig:
    return load_config(REPO_ROOT / "configs" / "btc.yaml")
