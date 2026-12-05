from __future__ import annotations

import json
import threading
import urllib.request
from http.server import ThreadingHTTPServer

from pathlib import Path

from src.api.bridge import (
    BridgeHandler,
    _clean_json,
    _evaluate_pending,
    _smc_already_scanned_today,
    build_edge_summary,
)


def test_clean_json_replaces_nan():
    cleaned = _clean_json({"Symbol": "3PLAND", "Close": float("nan"), "Stop": float("inf")})
    raw = json.dumps(cleaned, allow_nan=False)
    assert json.loads(raw) == {"Symbol": "3PLAND", "Close": None, "Stop": None}


def test_build_edge_summary():
    calls = [
        {"symbol": "RELIANCE", "status": "WIN", "pnl_pct": 2.5},
        {"symbol": "TCS", "status": "LOSS", "pnl_pct": -1.0},
        {"symbol": "INFY", "status": "PENDING", "pnl_pct": None},
    ]
    res = build_edge_summary(calls)
    assert res["total"] == 3
    assert res["wins"] == 1
    assert res["losses"] == 1
    assert res["win_rate_pct"] == 50.0
    assert res["by_status"]["PENDING"] == 1
    assert res["avg_pnl_pct"] == 0.75
    assert res["net_expectancy_pct"] == 0.65


def test_evaluate_pending_buy_and_sell(tmp_path: Path):
    import pandas as pd

    df = pd.DataFrame({"close": [100.0, 110.0], "high": [101.0, 111.0], "low": [99.0, 109.0]})
    df.to_parquet(tmp_path / "TCS.parquet")
    calls = [
        {"symbol": "TCS", "direction": "BUY", "status": "PENDING", "entry_price": 100.0, "stop_loss": 95.0, "target_1": 108.0},
        {"symbol": "TCS", "direction": "SELL", "status": "PENDING", "entry_price": 120.0, "stop_loss": 125.0, "target_1": 112.0},
        {"symbol": "TCS", "direction": "SELL", "status": "PENDING", "entry_price": 105.0, "stop_loss": 108.0, "target_1": 95.0},
        {"symbol": "TCS", "direction": "BUY", "status": "PENDING", "entry_price": 115.0, "stop_loss": 100.0, "target_1": 130.0},
    ]
    res = _evaluate_pending(calls, str(tmp_path))
    assert (res[0]["status"], res[0]["pnl_pct"]) == ("WIN", 10.0)
    assert (res[1]["status"], res[1]["pnl_pct"]) == ("WIN", 8.33)
    assert (res[2]["status"], res[2]["pnl_pct"]) == ("LOSS", -4.76)
    assert (res[3]["status"], res[3]["pnl_pct"]) == ("PENDING", -4.35)


def test_smc_already_scanned_today(tmp_path: Path):
    from datetime import date
    from src.engine.smc_decision import TradingCall
    from src.storage.smc_db import SMCDatabase

    db_path = str(tmp_path / "signals.db")
    assert _smc_already_scanned_today(db_path) is False
    db = SMCDatabase(db_path=db_path)
    db.create_call(
        TradingCall(symbol="TCS", direction="BUY", setup_type="FVG_FILL", entry_price=100.0, stop_loss=95.0, target_1=110.0, target_2=120.0, risk_reward=2.0, timestamp=date.today().isoformat()),
        run_id=f"run_{date.today():%Y%m%d}_120000_smc",
    )
    assert _smc_already_scanned_today(db_path) is True


def test_bridge_http_endpoints():
    server = ThreadingHTTPServer(("127.0.0.1", 0), BridgeHandler)
    port = server.server_address[1]
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    try:
        for ep in ("/api/status", "/api/setups", "/api/edge", "/api/portfolio", "/api/tasks", "/api/stock/RELIANCE"):
            with urllib.request.urlopen(f"http://127.0.0.1:{port}{ep}", timeout=10) as r:
                assert r.status == 200
                data = json.loads(r.read().decode("utf-8"))
                assert isinstance(data, dict)
    finally:
        server.shutdown()
        server.server_close()
