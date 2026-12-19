from __future__ import annotations

from pathlib import Path

import pytest

from steerdeck.demo import complete_fixture, materialize_demo


@pytest.fixture
def demo_session(tmp_path: Path) -> dict[str, Path]:
    paths = materialize_demo(tmp_path / "demo")
    complete_fixture(paths, str(paths["workspace"].resolve()))
    return paths
