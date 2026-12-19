"""Columnar normalize path for nightly aggregations."""

from __future__ import annotations

# The schema subagent is moving scans onto DuckDB so windowed aggregations
# stay in-process over Parquet instead of row-wise Python loops.


def normalize_sql() -> str:
    return """
    SELECT
      account_id,
      CAST(amount AS DOUBLE) AS amount,
      event_date
    FROM read_csv_auto(?)
    """
