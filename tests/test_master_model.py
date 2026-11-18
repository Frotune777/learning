"""
Tests for Single Source of Truth (SSOT) MasterSymbolModel.
"""

import os
from pathlib import Path

import pytest

from src.storage.master_model import MasterSymbolModel, get_master_model


def test_master_model_init_and_bootstrap(tmp_path: Path) -> None:
    db_file = str(tmp_path / "test_ledger.db")
    model = MasterSymbolModel(db_path=db_file)

    # Database and tables created
    assert os.path.exists(db_file)

    # Empty stats
    stats = model.get_stats()
    assert stats["total_symbols"] == 0

    # Resolve unknown returns adhoc MasterSymbol
    sym = model.resolve_symbol("INFY")
    assert sym is not None
    assert sym.symbol == "INFY"
    assert sym.yf_ticker == "INFY.NS"
    assert sym.fyers_ticker == "NSE:INFY-EQ"


def test_master_model_alias_resolution(tmp_path: Path) -> None:
    db_file = str(tmp_path / "test_ledger.db")
    model = MasterSymbolModel(db_path=db_file)

    # Resolve alias SETFNIF50 -> NIFTYBEES
    resolved = model.resolve_symbol("SETFNIF50")
    assert resolved is not None
    assert resolved.symbol == "NIFTYBEES"
    assert model.get_ticker_for_source("SETFNIF50", "yfinance") == "NIFTYBEES.NS"
    assert model.get_ticker_for_source("SETFNIF50", "fyers") == "NSE:NIFTYBEES-EQ"
    assert model.get_ticker_for_source("SETFNIF50", "nse") == "NIFTYBEES"


def test_master_model_bootstrap_from_local() -> None:
    model = get_master_model()
    # Ensure real database has bootstrapped records
    stats = model.get_stats()
    assert stats["total_symbols"] >= 2700

    # Test resolution of benchmark stock
    tcs = model.resolve_symbol("TCS")
    assert tcs is not None
    assert tcs.symbol == "TCS"
    assert tcs.is_nifty_50 is True
    assert tcs.market_cap_category == "Large"

    # Query active symbols
    active = model.get_active_symbols()
    assert len(active) >= 2500
    assert "TCS" in active
    assert "RELIANCE" in active


def test_master_model_fo_parsing_and_queries(tmp_path: Path) -> None:
    db_file = str(tmp_path / "test_ledger.db")
    model = MasterSymbolModel(db_path=db_file)

    # First add base stock
    with model._get_connection() as conn:
        conn.execute(
            """
            INSERT INTO master_symbols (symbol, company_name, is_active)
            VALUES ('RELIANCE', 'Reliance Industries', 1);
            """
        )

    # Create dummy NSE_FO.csv
    # 0: fytoken, 1: desc, 2: inst_type, 3: lot, 4: tick, 5: isin, 6: session, 7: last_upd,
    # 8: expiry_ts, 9: symbol, 10: exch, 11: seg, 12: scrip, 13: underlying, 14: und_fytoken, 15: strike, 16: opt_type
    sample_fo_csv = tmp_path / "sample_NSE_FO.csv"
    sample_fo_csv.write_text(
        "101126112361466,RELIANCE 28 Nov 2026 FUT,12,250,0.05,INE002A01018,1,20261118,1795861800,NSE:RELIANCE26NOVFUT,10,11,1001,RELIANCE,10100000001001,-1.0,XX\n"
        "101126112361467,RELIANCE 28 Nov 2026 3000 CE,14,250,0.05,INE002A01018,1,20261118,1795861800,NSE:RELIANCE26NOV3000CE,10,11,1002,RELIANCE,10100000001001,3000.0,CE\n"
        "101126112361468,RELIANCE 28 Nov 2026 3000 PE,14,250,0.05,INE002A01018,1,20261118,1795861800,NSE:RELIANCE26NOV3000PE,10,11,1003,RELIANCE,10100000001001,3000.0,PE\n"
    )

    contracts_synced, fo_stocks_tagged = model.sync_from_fyers_fo(csv_path=str(sample_fo_csv))
    assert contracts_synced == 3
    assert fo_stocks_tagged == 1

    # Check that RELIANCE is now F&O eligible with lot size 250
    rel = model.resolve_symbol("RELIANCE")
    assert rel is not None
    assert rel.is_fo_eligible is True
    assert rel.fo_lot_size == 250

    # Test get_fo_symbols
    fo_syms = model.get_fo_symbols()
    assert "RELIANCE" in fo_syms

    # Test get_derivative_contracts
    derivs = model.get_derivative_contracts("RELIANCE")
    assert len(derivs) == 3
    assert derivs[0]["underlying_symbol"] == "RELIANCE"

    # Test get_expiry_dates
    expiries = model.get_expiry_dates("RELIANCE")
    assert len(expiries) == 1
    assert expiries[0] != ""


def test_master_model_multi_segment(tmp_path: Path) -> None:
    db_file = str(tmp_path / "test_ledger.db")
    model = MasterSymbolModel(db_path=db_file)

    sample_bse_csv = tmp_path / "sample_BSE_CM.csv"
    sample_bse_csv.write_text(
        "10200000005001,TCS BSE A,0,1,0.05,INE467B01029,1,20261118,0,BSE:TCS-A,11,10,532540,TCS\n"
    )

    cnt = model.sync_fyers_segment("BSE_CM", csv_path=str(sample_bse_csv))
    assert cnt == 1

    with model._get_connection() as conn:
        cur = conn.cursor()
        cur.execute("SELECT * FROM fyers_instruments WHERE symbol = 'BSE:TCS-A';")
        row = cur.fetchone()
        assert row is not None
        assert row["segment"] == "BSE_CM"
        assert row["underlying_symbol"] == "TCS"


def test_master_model_jugaad_probe() -> None:
    model = get_master_model()
    res = model.sync_from_jugaad()
    assert isinstance(res, dict)
    assert "online" in res
    assert "offline_bhavcopies" in res
    assert res["offline_bhavcopies"] >= 0
