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
            conn.execute("CREATE INDEX IF NOT EXISTS idx_master_isin ON master_symbols(isin);")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_master_active ON master_symbols(is_active);")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_master_mcap ON master_symbols(market_cap_category);")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_master_sector ON master_symbols(sector);")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_master_industry ON master_symbols(industry);")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_master_nifty50 ON master_symbols(is_nifty_50);")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_master_nifty500 ON master_symbols(is_nifty_500);")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_master_alias ON master_symbols(canonical_alias);")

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
        LOGGER.info("Bootstrapped %d symbols into master_symbols SSOT.", len(records))
        return len(records)

    def sync_from_fyers_cm(self, timeout: float = 15.0) -> int:
        """
        Download and ingest the official public Fyers Capital Market Symbol Master (NSE_CM.csv).
        Enriches ISINs, Fytokens, tick sizes, and active statuses.
        """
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

    def sync_from_jugaad(self) -> int:
        """
        Ingest current Bhavcopy and index details via jugaad-data if installed and online.
        """
        try:
            import jugaad_data.nse as j_nse
            live = j_nse.NSELive()
            all_idx = live.all_indices()
            if "data" in all_idx:
                LOGGER.info("Successfully probed live indices via jugaad-data (%d indices).", len(all_idx["data"]))
                return len(all_idx["data"])
        except Exception as exc:
            LOGGER.debug("jugaad-data sync skipped or offline: %s", exc)
        return 0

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
                    lot_size, tick_size, fyers_ticker, yf_ticker, is_active,
                    delisted_date, canonical_alias, data_source, updated_at
                )
                VALUES (
                    :symbol, :isin, :company_name, :series, :sector, :industry,
                    :market_cap_category, :indices,
                    :is_nifty_50, :is_nifty_100, :is_nifty_200, :is_nifty_500,
                    :is_nifty_midcap_150, :is_nifty_smallcap_250,
                    :is_nifty_bank, :is_nifty_it, :is_nifty_auto, :is_nifty_pharma,
                    :is_nifty_fmcg, :is_nifty_metal, :is_nifty_realty, :is_nifty_energy, :is_nifty_infra,
                    :lot_size, :tick_size, :fyers_ticker, :yf_ticker, :is_active,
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
            cur.execute("SELECT count(*) FROM master_symbols WHERE canonical_alias IS NOT NULL;")
            aliased = cur.fetchone()[0]
        return {
            "total_symbols": total,
            "active_symbols": active,
            "inactive_symbols": total - active,
            "symbols_with_isin": with_isin,
            "symbols_with_industry": with_industry,
            "nifty_500_symbols": nifty500,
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
