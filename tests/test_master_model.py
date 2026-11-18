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
