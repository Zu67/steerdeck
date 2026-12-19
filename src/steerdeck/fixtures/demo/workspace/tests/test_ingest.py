from pathlib import Path

from src.ingest import load_rows


def test_load_rows_rejects_missing_amount(tmp_path: Path) -> None:
    path = tmp_path / "drop.csv"
    path.write_text("account_id,amount\nacct_1,\n", encoding="utf-8")
    try:
        load_rows(path)
    except ValueError:
        return
    raise AssertionError("expected malformed rows to fail the load")
