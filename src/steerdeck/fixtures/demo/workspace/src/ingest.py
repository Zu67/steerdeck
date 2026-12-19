"""Nightly ingest: parse vendor drops into typed rows."""

from __future__ import annotations

import csv
from pathlib import Path


def load_rows(path: Path) -> list[dict[str, str]]:
    rows: list[dict[str, str]] = []
    with path.open(newline="", encoding="utf-8") as handle:
        reader = csv.DictReader(handle)
        for row in reader:
            if not row.get("account_id") or not row.get("amount"):
                raise ValueError(f"malformed row in {path}: {row}")
            rows.append(row)
    return rows


def nightly_load(drop_dir: Path) -> int:
    total = 0
    for path in sorted(drop_dir.glob("*.csv")):
        total += len(load_rows(path))
    return total
