"""Minimal stdlib JSON bridge exposing learning's SMC & data-lake state to the Next.js UI."""

from __future__ import annotations

import csv
import dataclasses
import json
import logging
import math
import os
import sqlite3
import subprocess
import threading
from datetime import date
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pandas as pd

from src.core.config import get_stored_data_info
from src.engine.capsule_engine import analyze_capsule_strategy
from src.engine.smc_scanner import run_smc_scan
from src.storage.smc_db import SMCDatabase

LOGGER = logging.getLogger(__name__)


def _smc_already_scanned_today(db_path: str = "data/signals.db") -> bool:
    """Return True if data/signals.db already has an SMC signal with today's run_id date prefix."""
    p = Path(db_path)
    if not p.exists():
        return False
    today_prefix = f"run_{date.today():%Y%m%d}_%"
    try:
        with sqlite3.connect(str(p), timeout=5.0) as conn:
            row = conn.execute(
                "SELECT 1 FROM signals WHERE run_id LIKE ? LIMIT 1", (today_prefix,)
            ).fetchone()
            return row is not None
    except Exception:
        return False


def _evaluate_pending(calls: list[dict[str, Any]], hist_dir: str) -> list[dict[str, Any]]:
    """Evaluate PENDING BUY and SELL/BEAR calls against latest Parquet close for Edge Report stats."""
    hist = Path(hist_dir)
    for c in calls:
        if str(c.get("status") or "").upper() != "PENDING" or c.get("pnl_pct") is not None:
            continue
        p = hist / f"{str(c.get('symbol') or '').upper()}.parquet"
        entry = float(c.get("entry_price") or c.get("entry") or 0)
        stop = float(c.get("stop_loss") or c.get("stop") or 0)
        target = float(c.get("target_1") or c.get("target_price") or c.get("target") or 0)
        if not p.exists() or entry <= 0:
            continue
        try:
            df = pd.read_parquet(p)
            df.columns = [col.lower() for col in df.columns]
            last_close = float(df["close"].iloc[-1])
            side_str = str(c.get("direction") or c.get("bias") or c.get("side") or "").upper()
            is_buy = any(k in side_str for k in ("BUY", "BULL", "LONG"))
            is_sell = any(k in side_str for k in ("SELL", "BEAR", "SHORT"))
            if is_buy:
                c["pnl_pct"] = round(((last_close - entry) / entry) * 100, 2)
                if target > 0 and last_close >= target:
                    c["status"] = "WIN"
                elif stop > 0 and last_close <= stop:
                    c["status"] = "LOSS"
            elif is_sell:
                c["pnl_pct"] = round(((entry - last_close) / entry) * 100, 2)
                if target > 0 and last_close <= target:
                    c["status"] = "WIN"
                elif stop > 0 and last_close >= stop:
                    c["status"] = "LOSS"
        except Exception:
            continue
    return calls


def build_edge_summary(calls: list[dict[str, Any]]) -> dict[str, Any]:
    """Aggregate win/loss, net expectancy (after 0.1% NSE cost), and status counts."""
    total = len(calls)
    by_status: dict[str, int] = {}
    wins = losses = 0
    pnls: list[float] = []
    for c in calls:
        status = str(c.get("status") or "UNKNOWN")
        by_status[status] = by_status.get(status, 0) + 1
        pnl = c.get("pnl_pct")
        if isinstance(pnl, (int, float)) and not math.isnan(float(pnl)):
            pnls.append(float(pnl))
            if pnl > 0:
                wins += 1
            elif pnl < 0:
                losses += 1
    closed = wins + losses
    avg_pnl = round(sum(pnls) / len(pnls), 2) if pnls else 0.0
    return {
        "total": total,
        "by_status": by_status,
        "closed": closed,
        "wins": wins,
        "losses": losses,
        "win_rate_pct": round((wins / closed) * 100, 2) if closed else 0.0,
        "avg_pnl_pct": avg_pnl,
        "net_expectancy_pct": round(avg_pnl - 0.10, 2) if pnls else 0.0,
    }


def _normalize_call(c: dict[str, Any]) -> dict[str, Any]:
    """Ensure every setup has consistent non-null symbol/side/price fields for the UI."""
    return {
        "symbol": str(c.get("symbol") or "").strip().upper(),
        "side": str(c.get("direction") or c.get("bias") or c.get("side") or "NEUTRAL").upper(),
        "status": str(c.get("status") or "PENDING").upper(),
        "entry": c.get("entry_price") or c.get("entry") or 0.0,
        "stop": c.get("stop_loss") or c.get("stop") or 0.0,
        "target": c.get("target_1") or c.get("target_price") or c.get("target") or 0.0,
        "timeframe": c.get("timeframe") or "1D",
        "created_at": str(c.get("created_at") or ""),
        "pnl_pct": c.get("pnl_pct"),
    }


def _clean_json(obj: Any) -> Any:
    """Replace NaN/Inf floats with None so json.dumps produces strict RFC-8259 JSON."""
    if isinstance(obj, float):
        return None if (math.isnan(obj) or math.isinf(obj)) else obj
    if isinstance(obj, dict):
        return {k: _clean_json(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_clean_json(v) for v in obj]
    return obj


CLI_TASKS: dict[str, list[str]] = {
    "sync-history": ["uv", "run", "main.py", "sync-history"],
    "screen": ["uv", "run", "main.py", "screen"],
    "smc-scan": ["uv", "run", "main.py", "smc-scan"],
    "dq-check": ["uv", "run", "main.py", "dq-check"],
    "repair-ta": ["uv", "run", "main.py", "repair-ta"],
    "fo-ban": ["uv", "run", "main.py", "fo-ban"],
    "build-master": ["uv", "run", "main.py", "build-master"],
    "fyers-login": ["uv", "run", "main.py", "fyers-login"],
}
TASK_LOG: dict[str, Any] = {"running": False, "last_task": None, "exit_code": None, "output": ""}


def _run_cli_task(cmd: list[str], name: str) -> None:
    TASK_LOG.update({"running": True, "last_task": name, "exit_code": None, "output": f"Running {' '.join(cmd)}...\n"})
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=600)
        out = (proc.stdout or "") + ("\n" + proc.stderr if proc.stderr else "")
        TASK_LOG.update({"running": False, "exit_code": proc.returncode, "output": out[-4000:]})
        if name in ("sync-history", "smc-scan"):
            BridgeHandler._eval_cache = _evaluate_pending(
                SMCDatabase(db_path=BridgeHandler.db_path).get_calls(), BridgeHandler.hist_dir
            )
            _warm_capsule_cache(BridgeHandler.hist_dir)
    except Exception as exc:
        TASK_LOG.update({"running": False, "exit_code": -1, "output": str(exc)})


def _inspect_stock(symbol: str, hist_dir: str) -> dict[str, Any] | None:
    from src.engine.smc import calculate_smc

    sym = symbol.strip().upper()
    p = Path(hist_dir) / f"{sym}.parquet"
    if not p.exists():
        return None
    df = pd.read_parquet(p)
    df_cap = df.copy()
    df_cap.columns = [c.capitalize() for c in df_cap.columns]
    if "Date" in df_cap.columns and not isinstance(df_cap.index, pd.DatetimeIndex):
        df_cap = df_cap.set_index(pd.to_datetime(df_cap["Date"]))
    capsule = analyze_capsule_strategy(sym, df_cap)
    df_low = df.copy()
    df_low.columns = [c.lower() for c in df_low.columns]
    smc = calculate_smc(df_low, swing_length=20, internal_length=5)
    obs = [
        {"low": round(ob.bar_low, 2), "high": round(ob.bar_high, 2), "bias": "BULL" if ob.bias > 0 else "BEAR", "mitigated": ob.mitigated}
        for ob in (smc.order_blocks or [])[-6:]
    ]
    fvgs = [
        {"bottom": round(f.bottom, 2), "top": round(f.top, 2), "bias": "BULL" if f.bias > 0 else "BEAR", "mitigated": f.mitigated}
        for f in (smc.fair_value_gaps or [])[-6:]
    ]
    return {
        "symbol": sym,
        "close": round(float(df_low["close"].iloc[-1]), 2),
        "bars": len(df_low),
        "capsule": dataclasses.asdict(capsule) if capsule else None,
        "order_blocks": obs,
        "fvgs": fvgs,
    }


class BridgeHandler(BaseHTTPRequestHandler):
    db_path: str = "data/signals.db"
    hist_dir: str = "data/historical/1d"

    def _send_json(self, payload: Any, status: int = 200) -> None:
        body = json.dumps(_clean_json(payload), default=str, allow_nan=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def do_GET(self) -> None:
        path = self.path.split("?", 1)[0]
        if path == "/":
            self._send_json({
                "service": "Fortune ADSS API Bridge",
                "endpoints": ["/api/status", "/api/setups", "/api/edge", "/api/screener", "/api/quant", "/api/portfolio", "/api/capsule", "/api/tasks", "/api/stock/<SYMBOL>", "POST /api/run/<task>"],
            })
        elif path == "/api/status":
            self._send_json(get_stored_data_info(self.hist_dir))
        elif path == "/api/tasks":
            self._send_json(TASK_LOG)
        elif path.startswith("/api/stock/"):
            sym = path.split("/api/stock/", 1)[1].strip("/")
            info = _inspect_stock(sym, self.hist_dir) if sym else None
            if info is None:
                self._send_json({"error": f"Symbol {sym} not found"}, status=404)
            else:
                self._send_json(info)
        elif path == "/api/setups":
            calls = getattr(BridgeHandler, "_eval_cache", None)
            if calls is None:
                calls = _evaluate_pending(SMCDatabase(db_path=self.db_path).get_calls(), self.hist_dir)
                BridgeHandler._eval_cache = calls
            items = [_normalize_call(c) for c in calls if c.get("symbol")]
            self._send_json({"count": len(items), "setups": items})
        elif path == "/api/edge":
            calls = getattr(BridgeHandler, "_eval_cache", None)
            if calls is None:
                calls = _evaluate_pending(SMCDatabase(db_path=self.db_path).get_calls(), self.hist_dir)
                BridgeHandler._eval_cache = calls
            self._send_json(build_edge_summary(calls))
        elif path == "/api/screener":
            csvs = sorted(
                list(Path("data/processed").glob("top_250_enriched_*.csv"))
                + list(Path("data/historical").glob("top_250_analyzed_*.csv"))
                + list(Path("data/historical").glob("top_250_enriched_*.csv")),
                key=lambda p: p.stat().st_mtime,
                reverse=True,
            )
            if not csvs:
                csvs = sorted(Path("data/screener_output").glob("*.csv"), key=lambda p: p.stat().st_mtime, reverse=True)
            rows: list[dict[str, Any]] = []
            if csvs:
                with csvs[0].open(newline="", encoding="utf-8") as f:
                    rows = list(csv.DictReader(f))[:100]
            self._send_json({"file": csvs[0].name if csvs else None, "count": len(rows), "rows": rows})
        elif path == "/api/quant":
            csvs = sorted(Path("data/processed").glob("*.csv"), key=lambda p: p.stat().st_mtime, reverse=True)
            rows = []
            if csvs:
                with csvs[0].open(newline="", encoding="utf-8") as f:
                    rows = list(csv.DictReader(f))[:100]
            self._send_json({"file": csvs[0].name if csvs else None, "count": len(rows), "rows": rows})
        elif path == "/api/portfolio":
            pfile = Path("user_data/portfolio.json")
            if not pfile.exists():
                pfile.parent.mkdir(parents=True, exist_ok=True)
                pfile.write_text(json.dumps({"positions": [], "cash": 0.0}, indent=2), encoding="utf-8")
            try:
                data = json.loads(pfile.read_text(encoding="utf-8"))
            except Exception:
                data = {"positions": [], "cash": 0.0}
            self._send_json(data)
        elif path == "/api/capsule":
            rows = getattr(BridgeHandler, "_capsule_cache", [])
            self._send_json({"count": len(rows), "rows": rows})
        else:
            self._send_json({"error": "not found"}, status=404)

    def do_POST(self) -> None:
        path = self.path.split("?", 1)[0]
        if path == "/api/sync":
            threading.Thread(target=_run_cli_task, args=(CLI_TASKS["sync-history"], "sync-history"), daemon=True).start()
            self._send_json({"started": True, "command": "uv run main.py sync-history"})
        elif path.startswith("/api/run/"):
            parts = path.split("/api/run/", 1)[1].split("/")
            task = parts[0]
            arg = parts[1].strip().upper() if len(parts) > 1 else ""
            if task in CLI_TASKS:
                cmd = CLI_TASKS[task]
            elif task in ("backtest", "ml-anomaly") and arg:
                cmd = ["uv", "run", "main.py", task, "--symbol", arg]
            else:
                self._send_json({"error": f"Unknown task: {task}"}, status=400)
                return
            threading.Thread(target=_run_cli_task, args=(cmd, task), daemon=True).start()
            self._send_json({"started": True, "task": task, "command": " ".join(cmd)})
        else:
            self._send_json({"error": "not found"}, status=404)

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        return  # keep stdout clean


def _load_capsule_universe(hist_dir: str) -> set[str] | None:
    """Load symbol universe from latest top_250_enriched_*.csv under data/historical if present."""
    parent = Path(hist_dir).parent if Path(hist_dir).name == "1d" else Path("data/historical")
    universe_files = sorted(parent.glob("top_250_enriched_*.csv"), key=lambda p: p.stat().st_mtime, reverse=True)
    if not universe_files:
        return None
    try:
        with universe_files[0].open(newline="", encoding="utf-8") as f:
            reader = csv.DictReader(f)
            cols = reader.fieldnames or []
            sym_col = next((c for c in ("Symbol", "SYMBOL", "TckrSymb") if c in cols), None)
            if not sym_col:
                return None
            syms = {str(r[sym_col]).strip().upper() for r in reader if r.get(sym_col)}
            return syms or None
    except Exception:
        return None


def _scan_capsule(hist_dir: str, limit: int | None = None) -> list[dict[str, Any]]:
    rows = []
    files = sorted(Path(hist_dir).glob("*.parquet"))
    universe = _load_capsule_universe(hist_dir)
    if universe:
        files = [p for p in files if p.stem.upper() in universe]
    if limit is not None:
        files = files[:limit]
    for p in files:
        try:
            df = pd.read_parquet(p)
            df.columns = [c.capitalize() for c in df.columns]
            if "Date" in df.columns and not isinstance(df.index, pd.DatetimeIndex):
                df = df.set_index(pd.to_datetime(df["Date"]))
            res = analyze_capsule_strategy(p.stem, df)
            if res is not None and res.recommended_action != "WATCH" and not math.isnan(float(res.close)):
                d = dataclasses.asdict(res)
                rows.append({
                    "Symbol": d["symbol"],
                    "Close": round(float(d["close"]), 2),
                    "Action": d.get("recommended_action", "WATCH"),
                    "Stars": f"{d.get('total_stars', 0)}/5",
                    "Farms(M)": "✓" if d.get("star_monthly_farms") else "-",
                    "Sunflowers(W)": "✓" if d.get("star_weekly_sunflowers") else "-",
                    "Seeds(D)": "✓" if d.get("star_daily_seeds") else "-",
                    "Stop / Target": f"{d.get('stop_loss', 0)} / {d.get('target_price', 0)}",
                })
        except Exception:
            continue
    return rows


def _warm_capsule_cache(hist_dir: str = "data/historical/1d") -> None:
    BridgeHandler._capsule_cache = _scan_capsule(hist_dir)


def _warm_all() -> None:
    _warm_capsule_cache()
    BridgeHandler._eval_cache = _evaluate_pending(
        SMCDatabase(db_path=BridgeHandler.db_path).get_calls(), BridgeHandler.hist_dir
    )
    if _smc_already_scanned_today(BridgeHandler.db_path):
        LOGGER.info("Skipping startup run_smc_scan(): signals.db already scanned today.")
    else:
        run_smc_scan(hist_dir=BridgeHandler.hist_dir, db_path=BridgeHandler.db_path)


def run_server(host: str = "127.0.0.1", port: int = 8000) -> None:
    server = ThreadingHTTPServer((host, port), BridgeHandler)
    print(f"Fortune ADSS API bridge listening on http://{host}:{port}", flush=True)
    threading.Thread(target=_warm_all, daemon=True).start()
    server.serve_forever()


if __name__ == "__main__":
    run_server(port=int(os.environ.get("BRIDGE_PORT", "8000")))
