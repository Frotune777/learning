"""Parity Gate B -> C verification tests.

Validates that materialized warehouse facts match historical Parquets with zero orphan FKs.
"""

from pathlib import Path

import duckdb
import pandas as pd
import pytest


@pytest.fixture
def wh_conn():
    wh_path = Path("data/warehouse.duckdb")
    if not wh_path.exists():
        pytest.skip("data/warehouse.duckdb not found. Run migration and backfill first.")
    conn = duckdb.connect(str(wh_path), read_only=True)
    yield conn
    conn.close()


def test_no_orphan_price_fks(wh_conn) -> None:
    """Verify zero orphan foreign keys from fact_price_daily to dim_symbol."""
    orphan_symbols = wh_conn.execute(
        """
        SELECT count(*) FROM fact_price_daily p
        LEFT JOIN dim_symbol s ON p.symbol_sk = s.symbol_sk
        WHERE s.symbol_sk IS NULL
        """
    ).fetchone()[0]
    assert orphan_symbols == 0, f"Found {orphan_symbols} orphan symbol FKs in fact_price_daily"


def test_no_orphan_date_fks(wh_conn) -> None:
    """Verify zero orphan foreign keys from fact_price_daily to dim_date."""
    orphan_dates = wh_conn.execute(
        """
        SELECT count(*) FROM fact_price_daily p
        LEFT JOIN dim_date d ON p.date_sk = d.date_sk
        WHERE d.date_sk IS NULL
        """
    ).fetchone()[0]
    assert orphan_dates == 0, f"Found {orphan_dates} orphan date FKs in fact_price_daily"


def test_tcs_row_count_matches(wh_conn) -> None:
    """Verify current TCS row count in warehouse matches TCS.parquet unique trading dates."""
    tcs_df = pd.read_parquet("data/historical/1d/TCS.parquet")
    date_col = "Date" if "Date" in tcs_df.columns else None
    raw_dates = tcs_df[date_col] if date_col else tcs_df.index
    expected_rows = int(pd.to_datetime(raw_dates).strftime("%Y%m%d").nunique())

    wh_rows = wh_conn.execute(
        """
        SELECT count(*) FROM fact_price_daily p
        JOIN dim_symbol s ON p.symbol_sk = s.symbol_sk
        WHERE p.symbol = 'TCS' AND s.is_current = TRUE
        """
    ).fetchone()[0]
    assert wh_rows == expected_rows, f"Expected {expected_rows} trading days for TCS, got {wh_rows}"


def test_tcs_date_bounds_match(wh_conn) -> None:
    """Verify min/max trade dates for TCS match TCS.parquet history."""
    tcs_df = pd.read_parquet("data/historical/1d/TCS.parquet")
    date_col = "Date" if "Date" in tcs_df.columns else None
    raw_dates = pd.Series(pd.to_datetime(tcs_df[date_col] if date_col else tcs_df.index)).dt.date
    expected_min, expected_max = raw_dates.min(), raw_dates.max()

    res = wh_conn.execute(
        """
        SELECT min(p.trade_date), max(p.trade_date) FROM fact_price_daily p
        JOIN dim_symbol s ON p.symbol_sk = s.symbol_sk
        WHERE p.symbol = 'TCS' AND s.is_current = TRUE
        """
    ).fetchone()
    assert res[0] == expected_min, f"Min date mismatch: {res[0]} != {expected_min}"
    assert res[1] == expected_max, f"Max date mismatch: {res[1]} != {expected_max}"


def test_dim_symbol_count(wh_conn) -> None:
    """Verify dim_symbol row count matches master (~2700)."""
    count = wh_conn.execute(
        "SELECT count(*) FROM dim_symbol WHERE is_current = TRUE"
    ).fetchone()[0]
    assert count >= 2697, f"dim_symbol count expected at least 2697, got {count}"


def test_dim_date_coverage(wh_conn) -> None:
    """Verify dim_date spans all trading days from 2000-01-01 to today."""
    res = wh_conn.execute("SELECT min(calendar_date), max(calendar_date) FROM dim_date").fetchone()
    assert res[0] <= pd.to_datetime("2000-01-01").date()
    assert res[1] > pd.Timestamp.now().date()
