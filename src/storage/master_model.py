"""
File: src/storage/master_model.py
Purpose: Single Source of Truth (SSOT) Master Symbol Model for Fortune ADSS.
         Unifies multi-source symbols (NSE sec_list, NSE official index lists,
         Fyers NSE_CM, Yahoo Finance, jugaad-data, and local Parquet lake)
         into an authoritative, indexed SQLite repository in data/sync_ledger.db.
"""

from __future__ import annotations

import csv
import io
import json
import logging
import os
import sqlite3
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

import pandas as pd

LOGGER = logging.getLogger(__name__)

# Known historical renames / ETF restructures mapped to active canonical tickers
CANONICAL_ALIASES: dict[str, str] = {
    "SETFNIF50": "NIFTYBEES",
    "SETFGOLD": "GOLDBEES",
    "SETFNN50": "JUNIORBEES",
    "SETFNIFBK": "BANKBEES",
    "SETFIT": "ITBEES",
    "SBIETFCON": "ICICICONSU",
    "SBIETFIT": "ITBEES",
    "SBIETFPB": "PSUBNKBEES",
    "SBIETFQLTY": "NIFTYBEES",
    "SBINEQWETF": "NIFTYBEES",
    "SBINMID150": "MID150BEES",
    "SETF10GILT": "GILT5YBEES",
    "NSEI": "NIFTYBEES",
    "^NSEI": "NIFTYBEES",
}

FYERS_CM_URL = "https://public.fyers.in/sym_details/NSE_CM.csv"
FYERS_FO_URL = "https://public.fyers.in/sym_details/NSE_FO.csv"

FYERS_SEGMENT_URLS: dict[str, str] = {
    "NSE_CM": "https://public.fyers.in/sym_details/NSE_CM.csv",
    "BSE_CM": "https://public.fyers.in/sym_details/BSE_CM.csv",
    "NSE_FO": "https://public.fyers.in/sym_details/NSE_FO.csv",
    "BSE_FO": "https://public.fyers.in/sym_details/BSE_FO.csv",
    "NSE_CD": "https://public.fyers.in/sym_details/NSE_CD.csv",
    "MCX_COM": "https://public.fyers.in/sym_details/MCX_COM.csv",
    "NSE_COM": "https://public.fyers.in/sym_details/NSE_COM.csv",
}

NSE_NIFTY500_URL = "https://nsearchives.nseindia.com/content/indices/ind_nifty500list.csv"
NSE_MIDCAP150_URL = "https://nsearchives.nseindia.com/content/indices/ind_niftymidcap150list.csv"
NSE_SMALLCAP250_URL = "https://nsearchives.nseindia.com/content/indices/ind_niftysmallcap250list.csv"

# Sector column to display name mapping
INDEX_SECTOR_MAP = {
    "is_nifty_it": "Information Technology",
    "is_nifty_bank": "Banking & Financial Services",
    "is_nifty_psu_bank": "Banking & Financial Services",
    "is_nifty_fin_service": "Banking & Financial Services",
    "is_nifty_pvt_bank": "Banking & Financial Services",
    "is_nifty_auto": "Automobile & Components",
    "is_nifty_pharma": "Healthcare & Pharma",
    "is_nifty_metal": "Metals & Mining",
    "is_nifty_fmcg": "Fast Moving Consumer Goods",
    "is_nifty_energy": "Energy & Oil",
    "is_nifty_realty": "Realty & Infrastructure",
    "is_nifty_infra": "Realty & Infrastructure",
    "is_nifty_media": "Media & Entertainment",
    "is_nifty_commodities": "Commodities",
    "is_nifty_consumption": "Consumption",
}


@dataclass(slots=True)
class MasterSymbol:
    symbol: str
    isin: str = ""
    company_name: str = ""
    series: str = "EQ"
    sector: str = "Other"
    industry: str = "Other"
    market_cap_category: str = "Other"
    indices: list[str] = field(default_factory=list)
    is_nifty_50: bool = False
    is_nifty_100: bool = False
    is_nifty_200: bool = False
    is_nifty_500: bool = False
    is_nifty_midcap_150: bool = False
    is_nifty_smallcap_250: bool = False
    is_nifty_bank: bool = False
    is_nifty_it: bool = False
    is_nifty_auto: bool = False
    is_nifty_pharma: bool = False
    is_nifty_fmcg: bool = False
    is_nifty_metal: bool = False
    is_nifty_realty: bool = False
    is_nifty_energy: bool = False
    is_nifty_infra: bool = False
    is_fo_eligible: bool = False
    fo_lot_size: int = 1
    lot_size: int = 1
    tick_size: float = 0.05
    fyers_ticker: str = ""
    yf_ticker: str = ""
    is_active: bool = True
    delisted_date: str | None = None
    canonical_alias: str | None = None
    data_source: str = "local"
    updated_at: str = ""


class MasterSymbolModel:
    """
    Central Single Source of Truth (SSOT) for all symbols in Fortune ADSS.
    Integrates NSE Master, Fyers CM, Yahoo Finance, and jugaad-data.
    """

    def __init__(self, db_path: str = "data/sync_ledger.db") -> None:
        self.db_path = db_path
        os.makedirs(os.path.dirname(os.path.abspath(db_path)), exist_ok=True)
        self._init_db()

    def _get_connection(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, timeout=30.0)
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA synchronous=NORMAL;")
        conn.row_factory = sqlite3.Row
        return conn

    def _init_db(self) -> None:
        """Create relational master tables and indexes if they do not exist."""
        with self._get_connection() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS master_symbols (
                    symbol                 TEXT PRIMARY KEY,
                    isin                   TEXT,
                    company_name           TEXT,
                    series                 TEXT DEFAULT 'EQ',
                    sector                 TEXT DEFAULT 'Other',
                    industry               TEXT DEFAULT 'Other',
                    market_cap_category    TEXT DEFAULT 'Other',
                    indices                TEXT DEFAULT '[]',
                    is_nifty_50            INTEGER DEFAULT 0,
                    is_nifty_100           INTEGER DEFAULT 0,
                    is_nifty_200           INTEGER DEFAULT 0,
                    is_nifty_500           INTEGER DEFAULT 0,
                    is_nifty_midcap_150    INTEGER DEFAULT 0,
                    is_nifty_smallcap_250  INTEGER DEFAULT 0,
                    is_nifty_bank          INTEGER DEFAULT 0,
                    is_nifty_it            INTEGER DEFAULT 0,
                    is_nifty_auto          INTEGER DEFAULT 0,
                    is_nifty_pharma        INTEGER DEFAULT 0,
                    is_nifty_fmcg          INTEGER DEFAULT 0,
                    is_nifty_metal         INTEGER DEFAULT 0,
                    is_nifty_realty        INTEGER DEFAULT 0,
                    is_nifty_energy        INTEGER DEFAULT 0,
                    is_nifty_infra         INTEGER DEFAULT 0,
                    is_fo_eligible         INTEGER DEFAULT 0,
                    fo_lot_size            INTEGER DEFAULT 1,
                    lot_size               INTEGER DEFAULT 1,
                    tick_size              REAL DEFAULT 0.05,
                    fyers_ticker           TEXT,
                    yf_ticker              TEXT,
                    is_active              INTEGER DEFAULT 1,
                    delisted_date          TEXT,
                    canonical_alias        TEXT,
                    data_source            TEXT DEFAULT 'local',
                    updated_at             TEXT
                );
                """
            )
            # Automatic schema migration for existing databases
            cur = conn.cursor()
            cur.execute("PRAGMA table_info(master_symbols);")
            cols = {row["name"] for row in cur.fetchall()}
            if "is_fo_eligible" not in cols:
                conn.execute("ALTER TABLE master_symbols ADD COLUMN is_fo_eligible INTEGER DEFAULT 0;")
            if "fo_lot_size" not in cols:
                conn.execute("ALTER TABLE master_symbols ADD COLUMN fo_lot_size INTEGER DEFAULT 1;")

            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS derivative_contracts (
                    fytoken             TEXT PRIMARY KEY,
                    symbol              TEXT,
                    description         TEXT,
                    instrument_type     INTEGER,
                    lot_size            INTEGER DEFAULT 1,
                    tick_size           REAL DEFAULT 0.05,
                    isin                TEXT,
                    expiry_timestamp    INTEGER,
                    expiry_date         TEXT,
                    strike_price        REAL DEFAULT -1.0,
                    option_type         TEXT DEFAULT 'XX',
                    underlying_symbol   TEXT,
                    exchange            INTEGER DEFAULT 10,
                    segment             INTEGER DEFAULT 11,
                    updated_at          TEXT
                );
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS fyers_instruments (
                    fytoken             TEXT PRIMARY KEY,
                    symbol              TEXT,
                    description         TEXT,
                    instrument_type     INTEGER,
                    lot_size            INTEGER DEFAULT 1,
                    tick_size           REAL DEFAULT 0.05,
                    isin                TEXT,
                    segment             TEXT,
                    underlying_symbol   TEXT,
                    updated_at          TEXT
                );
                """
            )
            conn.execute("CREATE INDEX IF NOT EXISTS idx_master_isin ON master_symbols(isin);")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_master_active ON master_symbols(is_active);")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_master_mcap ON master_symbols(market_cap_category);")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_master_sector ON master_symbols(sector);")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_master_industry ON master_symbols(industry);")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_master_nifty50 ON master_symbols(is_nifty_50);")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_master_nifty500 ON master_symbols(is_nifty_500);")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_master_fo ON master_symbols(is_fo_eligible);")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_master_alias ON master_symbols(canonical_alias);")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_deriv_underlying ON derivative_contracts(underlying_symbol);")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_deriv_expiry ON derivative_contracts(expiry_date);")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_deriv_strike ON derivative_contracts(strike_price);")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_deriv_type ON derivative_contracts(instrument_type);")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_fyers_inst_sym ON fyers_instruments(symbol);")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_fyers_inst_seg ON fyers_instruments(segment);")

    def resolve_symbol(self, raw_input: str) -> MasterSymbol | None:
        """
        Resolve any symbol string (clean, .NS, NSE:*-EQ, ISIN, or alias) to canonical MasterSymbol.
        """
        if not raw_input:
            return None

        clean = raw_input.strip().upper().replace("^", "")
        if clean.endswith(".NS"):
            clean = clean[:-3]
        if clean.startswith("NSE:") and clean.endswith("-EQ"):
            clean = clean[4:-3]

        if clean in CANONICAL_ALIASES:
            clean = CANONICAL_ALIASES[clean]

        with self._get_connection() as conn:
            cur = conn.cursor()
            cur.execute("SELECT * FROM master_symbols WHERE symbol = ?", (clean,))
            row = cur.fetchone()
            if row:
                if row["canonical_alias"]:
                    return self.resolve_symbol(row["canonical_alias"])
                return self._row_to_obj(row)

            cur.execute(
                """
                SELECT * FROM master_symbols 
                WHERE isin = ? OR fyers_ticker = ? OR canonical_alias = ?
                LIMIT 1
                """,
                (clean, raw_input.strip().upper(), clean),
            )
            row = cur.fetchone()
            if row:
                return self._row_to_obj(row)

        return MasterSymbol(
            symbol=clean,
            isin="",
            company_name=clean,
            fyers_ticker=f"NSE:{clean}-EQ",
            yf_ticker=f"{clean}.NS",
            is_active=True,
            data_source="adhoc",
        )

    def get_ticker_for_source(self, symbol: str, source: str = "yfinance") -> str:
        """Return provider-specific formatted ticker string for an NSE symbol."""
        ms = self.resolve_symbol(symbol)
        sym = ms.symbol if ms else symbol.strip().upper()
        src = source.lower()
        if src in ("yfinance", "yf", "yahoo"):
            return ms.yf_ticker if ms and ms.yf_ticker else f"{sym}.NS"
        elif src == "fyers":
            return ms.fyers_ticker if ms and ms.fyers_ticker else f"NSE:{sym}-EQ"
        elif src in ("nse", "bhavcopy", "jugaad", "nse_charts"):
            return sym
        return sym

    def get_active_symbols(
        self,
        category: str | None = None,
        index_name: str | None = None,
        sector: str | None = None,
    ) -> list[str]:
        """
        Return list of all currently active trading symbols with sub-millisecond SQLite queries.
        """
        with self._get_connection() as conn:
            cur = conn.cursor()
            query = "SELECT symbol FROM master_symbols WHERE is_active = 1"
            params: list[Any] = []

            if category and category.lower() != "all":
                query += " AND LOWER(market_cap_category) = LOWER(?)"
                params.append(category)

            if sector and sector.lower() != "all":
                query += " AND LOWER(sector) = LOWER(?)"
                params.append(sector)

            if index_name:
                idx_clean = index_name.lower().replace(" ", "_").replace("-", "_")
                col = f"is_{idx_clean}"
                # Safe column check against whitelist
                valid_cols = {
                    "is_nifty_50", "is_nifty_100", "is_nifty_200", "is_nifty_500",
                    "is_nifty_midcap_150", "is_nifty_smallcap_250",
                    "is_nifty_bank", "is_nifty_it", "is_nifty_auto", "is_nifty_pharma",
                    "is_nifty_fmcg", "is_nifty_metal", "is_nifty_realty", "is_nifty_energy", "is_nifty_infra"
                }
                if col in valid_cols:
                    query += f" AND {col} = 1"

            query += " ORDER BY symbol ASC;"
            cur.execute(query, params)
            symbols = [r["symbol"] for r in cur.fetchall()]

        # Fallback if table empty
        if not symbols:
            with self._get_connection() as conn:
                cur = conn.cursor()
                cur.execute("SELECT DISTINCT symbol FROM sync_ledger WHERE status = 'OK' ORDER BY symbol ASC;")
                symbols = [r[0] for r in cur.fetchall()]

        return symbols

    def get_sector_map(self) -> dict[str, str]:
        """Return a mapping of {symbol: sector} for all active symbols."""
        with self._get_connection() as conn:
            cur = conn.cursor()
            cur.execute("SELECT symbol, sector FROM master_symbols WHERE is_active = 1;")
            return {r["symbol"]: (r["sector"] or "Other") for r in cur.fetchall()}

    def get_industry_map(self) -> dict[str, str]:
        """Return a mapping of {symbol: industry} for all active symbols."""
        with self._get_connection() as conn:
            cur = conn.cursor()
            cur.execute("SELECT symbol, industry FROM master_symbols WHERE is_active = 1;")
            return {r["symbol"]: (r["industry"] or "Other") for r in cur.fetchall()}

    def bootstrap_from_local(
        self,
        data_dir: str = "data",
        hist_dir: str = "data/historical/1d",
    ) -> int:
        """
        Bootstrap master_symbols from local nse_equity_master Parquets and local lake.
        Runs 100% offline with zero network calls.
        """
        records: list[dict[str, Any]] = []
        now_iso = datetime.now(timezone.utc).isoformat()

        import glob
        master_files = sorted(glob.glob(os.path.join(data_dir, "nse_equity_master_*.parquet")), reverse=True)
        known_symbols: set[str] = set()

        if master_files:
            try:
                df_master = pd.read_parquet(master_files[0])
                for _, row in df_master.iterrows():
                    sym = str(row.get("Symbol", "")).strip().upper()
                    if not sym:
                        continue
                    known_symbols.add(sym)
                    name = str(row.get("SecurityName", sym))
                    ser = str(row.get("Series", "EQ")).strip().upper()
                    mcap = str(row.get("market_cap_category", "Other"))
                    alias = CANONICAL_ALIASES.get(sym)

                    # Determine sector from boolean index flags if available
                    matched_sector = "Other"
                    matched_indices: list[str] = []
                    for col_name, sec_name in INDEX_SECTOR_MAP.items():
                        if col_name in row and row[col_name] == True:
                            matched_sector = sec_name
                            break

                    for idx_col in [
                        "is_nifty_50", "is_nifty_100", "is_nifty_200", "is_nifty_500",
                        "is_nifty_next_50", "is_nifty_midcap_150", "is_nifty_smallcap_250",
                        "is_nifty_bank", "is_nifty_it", "is_nifty_auto", "is_nifty_pharma"
                    ]:
                        if idx_col in row and row[idx_col] == True:
                            matched_indices.append(idx_col.replace("is_", "").replace("_", " ").upper())

                    records.append({
                        "symbol": sym,
                        "isin": "",
                        "company_name": name,
                        "series": ser,
                        "sector": matched_sector,
                        "industry": "Other",
                        "market_cap_category": mcap,
                        "indices": json.dumps(matched_indices),
                        "is_nifty_50": int(row.get("is_nifty_50", False)),
                        "is_nifty_100": int(row.get("is_nifty_100", False)),
                        "is_nifty_200": int(row.get("is_nifty_200", False)),
                        "is_nifty_500": int(row.get("is_nifty_500", False)),
                        "is_nifty_midcap_150": int(row.get("is_nifty_midcap_150", False)),
                        "is_nifty_smallcap_250": int(row.get("is_nifty_smallcap_250", False)),
                        "is_nifty_bank": int(row.get("is_nifty_bank", False)),
                        "is_nifty_it": int(row.get("is_nifty_it", False)),
                        "is_nifty_auto": int(row.get("is_nifty_auto", False)),
                        "is_nifty_pharma": int(row.get("is_nifty_pharma", False)),
                        "is_nifty_fmcg": int(row.get("is_nifty_fmcg", False)),
                        "is_nifty_metal": int(row.get("is_nifty_metal", False)),
                        "is_nifty_realty": int(row.get("is_nifty_realty", False)),
                        "is_nifty_energy": int(row.get("is_nifty_energy", False)),
                        "is_nifty_infra": int(row.get("is_nifty_infra", False)),
                        "is_fo_eligible": 0,
                        "fo_lot_size": 1,
                        "lot_size": 1,
                        "tick_size": 0.05,
                        "fyers_ticker": f"NSE:{sym}-{ser}",
                        "yf_ticker": f"{sym}.NS",
                        "is_active": 1,
                        "delisted_date": None,
                        "canonical_alias": alias,
                        "data_source": "nse_equity_master",
                        "updated_at": now_iso,
                    })
            except Exception as exc:
                LOGGER.warning("Could not read nse_equity_master: %s", exc)

        # 2. Add remaining local Parquet lake symbols as historical/inactive if not in master
        if os.path.exists(hist_dir):
            for fname in os.listdir(hist_dir):
                if fname.endswith(".parquet"):
                    sym = fname[:-8].upper()
                    if sym not in known_symbols:
                        alias = CANONICAL_ALIASES.get(sym)
                        records.append({
                            "symbol": sym,
                            "isin": "",
                            "company_name": sym,
                            "series": "EQ",
                            "sector": "Other",
                            "industry": "Other",
                            "market_cap_category": "Other",
                            "indices": "[]",
                            "is_nifty_50": 0,
                            "is_nifty_100": 0,
                            "is_nifty_200": 0,
                            "is_nifty_500": 0,
                            "is_nifty_midcap_150": 0,
                            "is_nifty_smallcap_250": 0,
                            "is_nifty_bank": 0,
                            "is_nifty_it": 0,
                            "is_nifty_auto": 0,
                            "is_nifty_pharma": 0,
                            "is_nifty_fmcg": 0,
                            "is_nifty_metal": 0,
                            "is_nifty_realty": 0,
                            "is_nifty_energy": 0,
                            "is_nifty_infra": 0,
                            "is_fo_eligible": 0,
                            "fo_lot_size": 1,
                            "lot_size": 1,
                            "tick_size": 0.05,
                            "fyers_ticker": f"NSE:{sym}-EQ",
                            "yf_ticker": f"{sym}.NS",
                            "is_active": 0 if alias else 1,
                            "delisted_date": None,
                            "canonical_alias": alias,
                            "data_source": "historical_lake",
                            "updated_at": now_iso,
                        })

        if not records:
            return 0

        self._upsert_batch(records)

        # 3. Offline enrichment from data/staging/equity_master
        stg_equity = sorted(glob.glob(os.path.join(data_dir, "staging/equity_master/*/*.parquet")), reverse=True)
        if stg_equity:
            try:
                df_stg = pd.read_parquet(stg_equity[0])
                stg_recs = []
                for _, row in df_stg.iterrows():
                    sym = str(row.get("symbol", "")).strip().upper()
                    isin = str(row.get("isin", "")).strip()
                    sec = str(row.get("sector", "Other")).strip()
                    if sym and (isin or sec != "Other"):
                        stg_recs.append((isin, sec, now_iso, sym))
                if stg_recs:
                    with self._get_connection() as conn:
                        conn.executemany(
                            """
                            UPDATE master_symbols
                            SET isin = CASE WHEN isin = '' THEN ? ELSE isin END,
                                sector = CASE WHEN sector = 'Other' THEN ? ELSE sector END,
                                updated_at = ?
                            WHERE symbol = ?;
                            """,
                            stg_recs,
                        )
            except Exception as exc:
                LOGGER.debug("Offline staging equity enrichment skipped: %s", exc)

        # 4. Offline F&O eligibility enrichment from data/staging/fo_mktlots and data/landing/nse_fo_mktlots
        fo_symbols: set[str] = set()
        stg_fo = sorted(glob.glob(os.path.join(data_dir, "staging/fo_mktlots/*/*.parquet")), reverse=True)
        if stg_fo:
            try:
                df_fo = pd.read_parquet(stg_fo[0])
                if "symbol" in df_fo.columns:
                    fo_symbols.update(df_fo["symbol"].dropna().str.strip().str.upper().tolist())
            except Exception as exc:
                LOGGER.debug("Offline staging fo_mktlots skipped: %s", exc)

        landing_fo = sorted(glob.glob(os.path.join(data_dir, "landing/nse_fo_mktlots/*/*/fo_mktlots.csv")), reverse=True)
        if landing_fo:
            try:
                with open(landing_fo[0], "r", encoding="utf-8", errors="ignore") as f:
                    for line in f:
                        parts = [p.strip() for p in line.split(",")]
                        if len(parts) >= 2 and parts[1] and parts[1] not in ("SYMBOL", "Symbol"):
                            fo_symbols.add(parts[1].upper())
            except Exception as exc:
                LOGGER.debug("Offline landing fo_mktlots skipped: %s", exc)

        if fo_symbols:
            with self._get_connection() as conn:
                conn.executemany(
                    "UPDATE master_symbols SET is_fo_eligible = 1 WHERE symbol = ?;",
                    [(s,) for s in fo_symbols],
                )

        # 5. Offline industry enrichment from landing index constituents CSVs
        landing_indices = glob.glob(os.path.join(data_dir, "landing/nse_index_constituents/*/*/*.csv"))
        if landing_indices:
            ind_recs = []
            for csv_path in landing_indices:
                try:
                    df_idx = pd.read_csv(csv_path)
                    if "Symbol" in df_idx.columns and "Industry" in df_idx.columns:
                        for _, row in df_idx.iterrows():
                            sym = str(row["Symbol"]).strip().upper()
                            ind = str(row["Industry"]).strip()
                            isin = str(row.get("ISIN Code", "")).strip()
                            if sym and ind and ind != "Other":
                                ind_recs.append((ind, ind, isin, now_iso, sym))
                except Exception:
                    continue
            if ind_recs:
                with self._get_connection() as conn:
                    conn.executemany(
                        """
                        UPDATE master_symbols
                        SET industry = ?, sector = ?,
                            isin = CASE WHEN isin = '' THEN ? ELSE isin END,
                            updated_at = ?
                        WHERE symbol = ?;
                        """,
                        ind_recs,
                    )

        LOGGER.info("Bootstrapped %d symbols into master_symbols SSOT (with offline staging/F&O enrichment).", len(records))
        return len(records)

    def sync_from_fyers_cm(self, timeout: float = 15.0, csv_path: str | None = None) -> int:
        """
        Download and ingest the official public Fyers Capital Market Symbol Master (NSE_CM.csv).
        Enriches ISINs, Fytokens, tick sizes, and active statuses.
        """
        if csv_path and os.path.exists(csv_path):
            with open(csv_path, "r", encoding="utf-8", errors="ignore") as f:
                content = f.read()
        else:
            req = urllib.request.Request(FYERS_CM_URL, headers={"User-Agent": "Mozilla/5.0 (Fortune ADSS SSOT)"})
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                content = resp.read().decode("utf-8", errors="ignore")

        reader = csv.reader(io.StringIO(content))
        records: list[dict[str, Any]] = []
        now_iso = datetime.now(timezone.utc).isoformat()

        for row in reader:
            if len(row) < 14:
                continue
            try:
                name = row[1].strip()
                lot = int(row[3]) if row[3].isdigit() else 1
                tick = float(row[4]) if row[4] else 0.05
                isin = row[5].strip()
                fyers_sym = row[9].strip()
                sym = row[13].strip().upper()
                if not sym:
                    continue

                ser = "EQ"
                if "-" in fyers_sym:
                    ser = fyers_sym.split("-")[-1]

                alias = CANONICAL_ALIASES.get(sym)
                records.append({
                    "symbol": sym,
                    "isin": isin,
                    "company_name": name,
                    "series": ser,
                    "lot_size": lot,
                    "tick_size": tick,
                    "fyers_ticker": fyers_sym,
                    "yf_ticker": f"{sym}.NS",
                    "is_active": 1,
                    "canonical_alias": alias,
                    "data_source": "fyers_cm",
                    "updated_at": now_iso,
                })
            except Exception:
                continue

        if records:
            with self._get_connection() as conn:
                conn.executemany(
                    """
                    INSERT INTO master_symbols (
                        symbol, isin, company_name, series, lot_size, tick_size,
                        fyers_ticker, yf_ticker, is_active, canonical_alias, data_source, updated_at
                    )
                    VALUES (
                        :symbol, :isin, :company_name, :series, :lot_size, :tick_size,
                        :fyers_ticker, :yf_ticker, :is_active, :canonical_alias, :data_source, :updated_at
                    )
                    ON CONFLICT(symbol) DO UPDATE SET
                        isin=CASE WHEN excluded.isin != '' THEN excluded.isin ELSE master_symbols.isin END,
                        company_name=CASE WHEN excluded.company_name != '' THEN excluded.company_name ELSE master_symbols.company_name END,
                        lot_size=excluded.lot_size,
                        tick_size=excluded.tick_size,
                        fyers_ticker=excluded.fyers_ticker,
                        is_active=excluded.is_active,
                        canonical_alias=COALESCE(excluded.canonical_alias, master_symbols.canonical_alias),
                        updated_at=excluded.updated_at;
                    """,
                    records,
                )
            LOGGER.info("Synced %d active symbols from Fyers NSE_CM master.", len(records))

        return len(records)

    def sync_from_fyers_fo(self, timeout: float = 20.0, csv_path: str | None = None) -> tuple[int, int]:
        """
        Download and ingest the official public Fyers Equity Derivatives Master (NSE_FO.csv).
        Populates derivative_contracts and tags F&O-eligible underlying equities.
        Returns: (contracts_synced, fo_stocks_tagged)
        """
        if csv_path and os.path.exists(csv_path):
            with open(csv_path, "r", encoding="utf-8", errors="ignore") as f:
                content = f.read()
        else:
            req = urllib.request.Request(FYERS_FO_URL, headers={"User-Agent": "Mozilla/5.0 (Fortune ADSS SSOT)"})
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                content = resp.read().decode("utf-8", errors="ignore")

        reader = csv.reader(io.StringIO(content))
        contracts: list[dict[str, Any]] = []
        fo_underlyings: dict[str, int] = {}
        now_iso = datetime.now(timezone.utc).isoformat()

        for row in reader:
            if len(row) < 14:
                continue
            try:
                fytoken = row[0].strip()
                desc = row[1].strip()
                inst_type = int(row[2]) if row[2].isdigit() else 0
                lot_size = int(row[3]) if row[3].isdigit() else 1
                tick_size = float(row[4]) if row[4] else 0.05
                isin = row[5].strip()
                exp_ts = int(row[8]) if row[8].isdigit() else 0
                exp_date = (
                    datetime.fromtimestamp(exp_ts, tz=timezone.utc).strftime("%Y-%m-%d")
                    if exp_ts > 0
                    else ""
                )
                sym = row[9].strip()
                exchange = int(row[10]) if len(row) > 10 and row[10].isdigit() else 10
                segment = int(row[11]) if len(row) > 11 and row[11].isdigit() else 11
                underlying = row[13].strip().upper()
                strike = float(row[15]) if len(row) > 15 and row[15] else -1.0
                opt_type = row[16].strip().upper() if len(row) > 16 and row[16] else "XX"

                contracts.append({
                    "fytoken": fytoken,
                    "symbol": sym,
                    "description": desc,
                    "instrument_type": inst_type,
                    "lot_size": lot_size,
                    "tick_size": tick_size,
                    "isin": isin,
                    "expiry_timestamp": exp_ts,
                    "expiry_date": exp_date,
                    "strike_price": strike,
                    "option_type": opt_type,
                    "underlying_symbol": underlying,
                    "exchange": exchange,
                    "segment": segment,
                    "updated_at": now_iso,
                })

                if inst_type in (12, 14) and underlying:
                    fo_underlyings[underlying] = lot_size
            except Exception:
                continue

        if contracts:
            with self._get_connection() as conn:
                conn.executemany(
                    """
                    INSERT INTO derivative_contracts (
                        fytoken, symbol, description, instrument_type, lot_size, tick_size,
                        isin, expiry_timestamp, expiry_date, strike_price, option_type,
                        underlying_symbol, exchange, segment, updated_at
                    )
                    VALUES (
                        :fytoken, :symbol, :description, :instrument_type, :lot_size, :tick_size,
                        :isin, :expiry_timestamp, :expiry_date, :strike_price, :option_type,
                        :underlying_symbol, :exchange, :segment, :updated_at
                    )
                    ON CONFLICT(fytoken) DO UPDATE SET
                        symbol=excluded.symbol,
                        description=excluded.description,
                        instrument_type=excluded.instrument_type,
                        lot_size=excluded.lot_size,
                        tick_size=excluded.tick_size,
                        expiry_timestamp=excluded.expiry_timestamp,
                        expiry_date=excluded.expiry_date,
                        strike_price=excluded.strike_price,
                        option_type=excluded.option_type,
                        underlying_symbol=excluded.underlying_symbol,
                        updated_at=excluded.updated_at;
                    """,
                    contracts,
                )

                if fo_underlyings:
                    conn.executemany(
                        """
                        UPDATE master_symbols
                        SET is_fo_eligible = 1, fo_lot_size = ?
                        WHERE symbol = ?;
                        """,
                        [(lot, sym) for sym, lot in fo_underlyings.items()],
                    )

            LOGGER.info(
                "Ingested %d derivative contracts and tagged %d F&O stocks.",
                len(contracts),
                len(fo_underlyings),
            )

        return len(contracts), len(fo_underlyings)

    def sync_fyers_segment(
        self,
        segment_key: str,
        timeout: float = 20.0,
        csv_path: str | None = None,
    ) -> int:
        """
        Download and ingest multi-segment instruments from Fyers master URLs
        (e.g. BSE_CM, BSE_FO, NSE_CD, MCX_COM, NSE_COM).
        """
        seg_clean = segment_key.strip().upper()
        if seg_clean not in FYERS_SEGMENT_URLS:
            raise ValueError(f"Unknown segment: {segment_key}. Choose from {list(FYERS_SEGMENT_URLS.keys())}")

        url = FYERS_SEGMENT_URLS[seg_clean]
        if csv_path and os.path.exists(csv_path):
            with open(csv_path, "r", encoding="utf-8", errors="ignore") as f:
                content = f.read()
        else:
            req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 (Fortune ADSS SSOT)"})
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                content = resp.read().decode("utf-8", errors="ignore")

        reader = csv.reader(io.StringIO(content))
        records: list[dict[str, Any]] = []
        now_iso = datetime.now(timezone.utc).isoformat()

        for row in reader:
            if len(row) < 10:
                continue
            try:
                fytoken = row[0].strip()
                desc = row[1].strip()
                inst_type = int(row[2]) if row[2].isdigit() else 0
                lot = int(row[3]) if row[3].isdigit() else 1
                tick = float(row[4]) if row[4] else 0.05
                isin = row[5].strip() if len(row) > 5 else ""
                sym = row[9].strip()
                underlying = row[13].strip().upper() if len(row) > 13 else ""

                records.append({
                    "fytoken": fytoken,
                    "symbol": sym,
                    "description": desc,
                    "instrument_type": inst_type,
                    "lot_size": lot,
                    "tick_size": tick,
                    "isin": isin,
                    "segment": seg_clean,
                    "underlying_symbol": underlying,
                    "updated_at": now_iso,
                })
            except Exception:
                continue

        if records:
            with self._get_connection() as conn:
                conn.executemany(
                    """
                    INSERT INTO fyers_instruments (
                        fytoken, symbol, description, instrument_type,
                        lot_size, tick_size, isin, segment, underlying_symbol, updated_at
                    )
                    VALUES (
                        :fytoken, :symbol, :description, :instrument_type,
                        :lot_size, :tick_size, :isin, :segment, :underlying_symbol, :updated_at
                    )
                    ON CONFLICT(fytoken) DO UPDATE SET
                        symbol=excluded.symbol,
                        description=excluded.description,
                        instrument_type=excluded.instrument_type,
                        lot_size=excluded.lot_size,
                        tick_size=excluded.tick_size,
                        segment=excluded.segment,
                        underlying_symbol=excluded.underlying_symbol,
                        updated_at=excluded.updated_at;
                    """,
                    records,
                )
            LOGGER.info("Synced %d instruments for segment %s.", len(records), seg_clean)

        return len(records)

    def sync_from_nse_index_lists(self, timeout: float = 15.0) -> int:
        """
        Download official NSE Nifty 500, Midcap 150, and Smallcap 250 index constituent CSVs.
        Enriches official Industry, Sector, and index memberships.
        """
        urls = [
            (NSE_NIFTY500_URL, "NIFTY 500", "Large"),
            (NSE_MIDCAP150_URL, "NIFTY MIDCAP 150", "Mid"),
            (NSE_SMALLCAP250_URL, "NIFTY SMALLCAP 250", "Small"),
        ]
        total_enriched = 0
        now_iso = datetime.now(timezone.utc).isoformat()

        for url, idx_name, mcap_tier in urls:
            try:
                req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 (Fortune ADSS)"})
                with urllib.request.urlopen(req, timeout=timeout) as resp:
                    df = pd.read_csv(io.BytesIO(resp.read()))

                if "Symbol" not in df.columns or "Industry" not in df.columns:
                    continue

                records: list[tuple[str, str, str, str, str, str]] = []
                for _, row in df.iterrows():
                    sym = str(row["Symbol"]).strip().upper()
                    ind = str(row["Industry"]).strip()
                    isin = str(row.get("ISIN Code", "")).strip()
                    records.append((ind, ind, mcap_tier, isin, now_iso, sym))

                with self._get_connection() as conn:
                    conn.executemany(
                        """
                        UPDATE master_symbols
                        SET industry = ?, sector = ?, market_cap_category = ?,
                            isin = CASE WHEN isin = '' THEN ? ELSE isin END,
                            updated_at = ?
                        WHERE symbol = ?;
                        """,
                        records,
                    )
                total_enriched += len(records)
                LOGGER.info("Enriched %d symbols from %s with official Industry/Sector.", len(records), idx_name)
            except Exception as exc:
                LOGGER.warning("Could not sync index list from %s: %s", url, exc)

        return total_enriched

    def sync_from_jugaad(self) -> dict[str, Any]:
        """
        Probe NSE Bhavcopy and live indices via jugaad-data (with offline safety checks).
        """
        res: dict[str, Any] = {
            "online": False,
            "indices_count": 0,
            "offline_bhavcopies": 0,
        }
        # Check online live indices
        try:
            import jugaad_data.nse as j_nse
            live = j_nse.NSELive()
            all_idx = live.all_indices()
            if "data" in all_idx:
                res["online"] = True
                res["indices_count"] = len(all_idx["data"])
                LOGGER.info("Probed live indices via jugaad-data (%d indices).", len(all_idx["data"]))
        except Exception as exc:
            LOGGER.debug("jugaad-data live probe offline: %s", exc)

        # Check offline raw Bhavcopies
        import glob
        bhavs = glob.glob("data/raw/BhavCopy_NSE_CM_*.csv.zip")
        res["offline_bhavcopies"] = len(bhavs)
        return res

    def get_fo_symbols(self) -> list[str]:
        """Return list of active symbols eligible for F&O derivative trading."""
        with self._get_connection() as conn:
            cur = conn.cursor()
            cur.execute("SELECT symbol FROM master_symbols WHERE is_fo_eligible = 1 AND is_active = 1 ORDER BY symbol ASC;")
            return [r["symbol"] for r in cur.fetchall()]

    def get_derivative_contracts(
        self,
        underlying: str,
        expiry_date: str | None = None,
    ) -> list[dict[str, Any]]:
        """Return derivative contracts (futures & options) for a given underlying symbol."""
        clean = underlying.strip().upper()
        with self._get_connection() as conn:
            cur = conn.cursor()
            if expiry_date:
                cur.execute(
                    """
                    SELECT * FROM derivative_contracts
                    WHERE underlying_symbol = ? AND expiry_date = ?
                    ORDER BY strike_price ASC, option_type ASC;
                    """,
                    (clean, expiry_date),
                )
            else:
                cur.execute(
                    """
                    SELECT * FROM derivative_contracts
                    WHERE underlying_symbol = ?
                    ORDER BY expiry_timestamp ASC, strike_price ASC, option_type ASC;
                    """,
                    (clean,),
                )
            return [dict(r) for r in cur.fetchall()]

    def get_expiry_dates(self, underlying: str) -> list[str]:
        """Return distinct sorted expiry dates (YYYY-MM-DD) for an underlying symbol."""
        clean = underlying.strip().upper()
        with self._get_connection() as conn:
            cur = conn.cursor()
            cur.execute(
                """
                SELECT DISTINCT expiry_date FROM derivative_contracts
                WHERE underlying_symbol = ? AND expiry_date != ''
                ORDER BY expiry_date ASC;
                """,
                (clean,),
            )
            return [r["expiry_date"] for r in cur.fetchall()]

    def _upsert_batch(self, records: list[dict[str, Any]]) -> None:
        """Perform bulk atomic upsert of symbol records."""
        with self._get_connection() as conn:
            conn.executemany(
                """
                INSERT INTO master_symbols (
                    symbol, isin, company_name, series, sector, industry,
                    market_cap_category, indices,
                    is_nifty_50, is_nifty_100, is_nifty_200, is_nifty_500,
                    is_nifty_midcap_150, is_nifty_smallcap_250,
                    is_nifty_bank, is_nifty_it, is_nifty_auto, is_nifty_pharma,
                    is_nifty_fmcg, is_nifty_metal, is_nifty_realty, is_nifty_energy, is_nifty_infra,
                    is_fo_eligible, fo_lot_size, lot_size, tick_size,
                    fyers_ticker, yf_ticker, is_active,
                    delisted_date, canonical_alias, data_source, updated_at
                )
                VALUES (
                    :symbol, :isin, :company_name, :series, :sector, :industry,
                    :market_cap_category, :indices,
                    :is_nifty_50, :is_nifty_100, :is_nifty_200, :is_nifty_500,
                    :is_nifty_midcap_150, :is_nifty_smallcap_250,
                    :is_nifty_bank, :is_nifty_it, :is_nifty_auto, :is_nifty_pharma,
                    :is_nifty_fmcg, :is_nifty_metal, :is_nifty_realty, :is_nifty_energy, :is_nifty_infra,
                    :is_fo_eligible, :fo_lot_size, :lot_size, :tick_size,
                    :fyers_ticker, :yf_ticker, :is_active,
                    :delisted_date, :canonical_alias, :data_source, :updated_at
                )
                ON CONFLICT(symbol) DO UPDATE SET
                    isin=CASE WHEN excluded.isin != '' THEN excluded.isin ELSE master_symbols.isin END,
                    company_name=CASE WHEN excluded.company_name != '' THEN excluded.company_name ELSE master_symbols.company_name END,
                    series=excluded.series,
                    sector=CASE WHEN excluded.sector != 'Other' THEN excluded.sector ELSE master_symbols.sector END,
                    industry=CASE WHEN excluded.industry != 'Other' THEN excluded.industry ELSE master_symbols.industry END,
                    market_cap_category=CASE WHEN excluded.market_cap_category != 'Other' THEN excluded.market_cap_category ELSE master_symbols.market_cap_category END,
                    indices=excluded.indices,
                    is_nifty_50=excluded.is_nifty_50,
                    is_nifty_100=excluded.is_nifty_100,
                    is_nifty_200=excluded.is_nifty_200,
                    is_nifty_500=excluded.is_nifty_500,
                    is_nifty_midcap_150=excluded.is_nifty_midcap_150,
                    is_nifty_smallcap_250=excluded.is_nifty_smallcap_250,
                    is_nifty_bank=excluded.is_nifty_bank,
                    is_nifty_it=excluded.is_nifty_it,
                    is_nifty_auto=excluded.is_nifty_auto,
                    is_nifty_pharma=excluded.is_nifty_pharma,
                    is_nifty_fmcg=excluded.is_nifty_fmcg,
                    is_nifty_metal=excluded.is_nifty_metal,
                    is_nifty_realty=excluded.is_nifty_realty,
                    is_nifty_energy=excluded.is_nifty_energy,
                    is_nifty_infra=excluded.is_nifty_infra,
                    is_fo_eligible=CASE WHEN excluded.is_fo_eligible = 1 THEN 1 ELSE master_symbols.is_fo_eligible END,
                    fo_lot_size=CASE WHEN excluded.fo_lot_size > 1 THEN excluded.fo_lot_size ELSE master_symbols.fo_lot_size END,
                    lot_size=excluded.lot_size,
                    tick_size=excluded.tick_size,
                    fyers_ticker=excluded.fyers_ticker,
                    yf_ticker=excluded.yf_ticker,
                    is_active=excluded.is_active,
                    canonical_alias=COALESCE(excluded.canonical_alias, master_symbols.canonical_alias),
                    data_source=excluded.data_source,
                    updated_at=excluded.updated_at;
                """,
                records,
            )

    def get_stats(self) -> dict[str, Any]:
        """Return counts of active, inactive, and mapped symbols."""
        with self._get_connection() as conn:
            cur = conn.cursor()
            cur.execute("SELECT count(*) FROM master_symbols;")
            total = cur.fetchone()[0]
            cur.execute("SELECT count(*) FROM master_symbols WHERE is_active = 1;")
            active = cur.fetchone()[0]
            cur.execute("SELECT count(*) FROM master_symbols WHERE isin != '';")
            with_isin = cur.fetchone()[0]
            cur.execute("SELECT count(*) FROM master_symbols WHERE industry != 'Other';")
            with_industry = cur.fetchone()[0]
            cur.execute("SELECT count(*) FROM master_symbols WHERE is_nifty_500 = 1;")
            nifty500 = cur.fetchone()[0]
            cur.execute("SELECT count(*) FROM master_symbols WHERE is_fo_eligible = 1;")
            fo_eligible = cur.fetchone()[0]
            cur.execute("SELECT count(*) FROM derivative_contracts;")
            deriv_count = cur.fetchone()[0]
            cur.execute("SELECT count(*) FROM fyers_instruments;")
            fyers_inst_count = cur.fetchone()[0]
            cur.execute("SELECT count(*) FROM master_symbols WHERE canonical_alias IS NOT NULL;")
            aliased = cur.fetchone()[0]
        return {
            "total_symbols": total,
            "active_symbols": active,
            "inactive_symbols": total - active,
            "symbols_with_isin": with_isin,
            "symbols_with_industry": with_industry,
            "nifty_500_symbols": nifty500,
            "fo_eligible_symbols": fo_eligible,
            "derivative_contracts": deriv_count,
            "fyers_instruments": fyers_inst_count,
            "aliased_symbols": aliased,
        }

    @staticmethod
    def _row_to_obj(row: sqlite3.Row) -> MasterSymbol:
        indices_list: list[str] = []
        try:
            if row["indices"]:
                indices_list = json.loads(row["indices"])
        except Exception:
            indices_list = []

        keys = set(row.keys())
        return MasterSymbol(
            symbol=row["symbol"],
            isin=row["isin"] or "",
            company_name=row["company_name"] or "",
            series=row["series"] or "EQ",
            sector=row["sector"] or "Other",
            industry=row["industry"] or "Other",
            market_cap_category=row["market_cap_category"] or "Other",
            indices=indices_list,
            is_nifty_50=bool(row["is_nifty_50"]),
            is_nifty_100=bool(row["is_nifty_100"]),
            is_nifty_200=bool(row["is_nifty_200"]),
            is_nifty_500=bool(row["is_nifty_500"]),
            is_nifty_midcap_150=bool(row["is_nifty_midcap_150"]),
            is_nifty_smallcap_250=bool(row["is_nifty_smallcap_250"]),
            is_nifty_bank=bool(row["is_nifty_bank"]),
            is_nifty_it=bool(row["is_nifty_it"]),
            is_nifty_auto=bool(row["is_nifty_auto"]),
            is_nifty_pharma=bool(row["is_nifty_pharma"]),
            is_nifty_fmcg=bool(row["is_nifty_fmcg"]),
            is_nifty_metal=bool(row["is_nifty_metal"]),
            is_nifty_realty=bool(row["is_nifty_realty"]),
            is_nifty_energy=bool(row["is_nifty_energy"]),
            is_nifty_infra=bool(row["is_nifty_infra"]),
            is_fo_eligible=bool(row["is_fo_eligible"]) if "is_fo_eligible" in keys else False,
            fo_lot_size=row["fo_lot_size"] if "fo_lot_size" in keys and row["fo_lot_size"] else 1,
            lot_size=row["lot_size"] or 1,
            tick_size=row["tick_size"] or 0.05,
            fyers_ticker=row["fyers_ticker"] or "",
            yf_ticker=row["yf_ticker"] or "",
            is_active=bool(row["is_active"]),
            delisted_date=row["delisted_date"],
            canonical_alias=row["canonical_alias"],
            data_source=row["data_source"] or "",
            updated_at=row["updated_at"] or "",
        )


# Global singleton instance
_GLOBAL_MASTER_MODEL: MasterSymbolModel | None = None


def get_master_model(db_path: str = "data/sync_ledger.db") -> MasterSymbolModel:
    """Return the global or initialized MasterSymbolModel singleton."""
    global _GLOBAL_MASTER_MODEL
    if _GLOBAL_MASTER_MODEL is None or _GLOBAL_MASTER_MODEL.db_path != db_path:
        _GLOBAL_MASTER_MODEL = MasterSymbolModel(db_path=db_path)
    return _GLOBAL_MASTER_MODEL
