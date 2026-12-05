from __future__ import annotations

import json
import threading
import urllib.request
from http.server import ThreadingHTTPServer

from src.api.bridge import BridgeHandler, _clean_json, build_edge_summary


def test_clean_json_replaces_nan():
    cleaned = _clean_json({"Symbol": "3PLAND", "Close": float("nan"), "Stop": float("inf")})
    raw = json.dumps(cleaned, allow_nan=False)
    assert json.loads(raw) == {"Symbol": "3PLAND", "Close": None, "Stop": None}


def test_build_edge_summary():
    calls = [
        {"symbol": "RELIANCE", "status": "TRIGGERED", "pnl_pct": 2.5},
        {"symbol": "TCS", "status": "PENDING", "pnl_pct": -1.0},
        {"symbol": "INFY", "status": "PENDING", "pnl_pct": None},
    ]
    res = build_edge_summary(calls)
    assert res["total"] == 3
    assert res["wins"] == 1
    assert res["losses"] == 1
    assert res["win_rate_pct"] == 50.0
    assert res["by_status"]["PENDING"] == 2
    assert res["avg_pnl_pct"] == 0.75
    assert res["net_expectancy_pct"] == 0.65


def test_bridge_http_endpoints():
    server = ThreadingHTTPServer(("127.0.0.1", 0), BridgeHandler)
    port = server.server_address[1]
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    try:
        for ep in ("/api/status", "/api/setups", "/api/edge", "/api/tasks", "/api/stock/RELIANCE"):
            with urllib.request.urlopen(f"http://127.0.0.1:{port}{ep}", timeout=10) as r:
                assert r.status == 200
                data = json.loads(r.read().decode("utf-8"))
                assert isinstance(data, dict)
    finally:
        server.shutdown()
        server.server_close()
