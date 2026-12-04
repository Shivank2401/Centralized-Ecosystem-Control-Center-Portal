#!/usr/bin/env python3
"""
Client-aware Amazon Shipping Queue — download, SKU-map, clean, upload by country.

Covers:
  - Clients: ESH + KNC (same ETL; containers + SKU backend per client)
  - Raw Azure: CONTAINER_NAME_{ESH|KNC}[_RAW] → data_dump/shipping_queue/amazon/.../
      {cc}_shipments_summary.{json|csv|parquet}
  - SKU map: esh_sku_cleaning / knc_sku_cleaning (same as orders_report)
  - Local: sanity_data/{CLIENT}/shipping_queue/{GEO}_amazon_shipping_queue.parquet|.csv
  - Azure out:
      ESH thrive-client-ecosoulhome / KNC thrive-client-kinetica
      sanity_data/shipping_queue/{GEO}_shipping_queue.parquet

Adding a NEW client:
  1. Add client + geos in client.yaml / geography.yaml
  2. Add one `_xxx_config()` below and register in CLIENT_CONFIGS
  3. List the client on this report in report.yaml

Style: step-by-step prints (>>> STEP). Clean/discrepancy formulas unchanged.

Run:
    python report_script/shipping_queue/shipping_queue_report.py
    python report_script/shipping_queue/shipping_queue_report.py --client KNC --geos UK,DE
    # pipeline: run(client='ESH', geos=['US'])  # or client='KNC'
"""

from __future__ import annotations

import argparse
import io
import os
import sys
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from io import StringIO
from pathlib import Path
from typing import Callable, Dict, List, Optional, Sequence

import numpy as np
import pandas as pd
from azure.storage.blob import BlobServiceClient, ContentSettings
from dotenv import load_dotenv

_PROJECT_ROOT = Path(__file__).resolve().parents[2]
if str(_PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(_PROJECT_ROOT))

from config_manager import esh_sku_cleaning, knc_sku_cleaning, layouts, paths
from config_manager.report_helpers import print_script_completed
from report_script.amazon_reports.azure_parquet_upload import (
    azure_connection_string,
    azure_container_for_client,
)

# =============================================================================
# Run knobs
# =============================================================================

CLIENT = "ESH"  # CLI default; pipeline passes client= via run()
PROCESS_GEOS: Optional[List[str]] = None
LOOKBACK_DAYS = 15
UPLOAD_TO_AZURE = True

OUTPUT_SUBDIR = "shipping_queue"
NAME_SUFFIX = "amazon_shipping_queue"
AZURE_BLOB_FOLDER = "sanity_data/shipping_queue"
# Output containers (wrappers esh_shipping_queue / knc_shipping_queue)
AZURE_OUTPUT_CONTAINERS = {
    "ESH": "thrive-client-ecosoulhome",
    "KNC": "thrive-client-kinetica",
}

# Raw dump container env vars (try first, then CONTAINER_NAME_{CLIENT})
_RAW_CONTAINER_ENV: Dict[str, tuple[str, ...]] = {
    "ESH": ("CONTAINER_NAME_ESH_RAW", "CONTAINER_NAME_ESH"),
    "KNC": ("CONTAINER_NAME_KNC_RAW", "CONTAINER_NAME_KNC"),
}


# =============================================================================
# Client configuration (register new clients here)
# =============================================================================

@dataclass(frozen=True)
class ClientShippingConfig:
    client_code: str
    client_id: str
    client_name: str
    sku_backend: str  # "esh" | "knc"
    cogs_sheets: Dict[str, str]
    sku_source_by_geo: Dict[str, str] = field(default_factory=dict)


def _esh_config() -> ClientShippingConfig:
    ident = layouts.client_identity("ESH")
    return ClientShippingConfig(
        client_code=ident["client_code"],
        client_id=ident["client_id"],
        client_name=ident["client_name"],
        sku_backend="esh",
        cogs_sheets=layouts.cogs_sheets_for("ESH", channel="amazon"),
    )


def _knc_config() -> ClientShippingConfig:
    ident = layouts.client_identity("KNC")
    return ClientShippingConfig(
        client_code=ident["client_code"],
        client_id=ident["client_id"],
        client_name=ident["client_name"],
        sku_backend="knc",
        cogs_sheets=layouts.cogs_sheets_for("KNC", channel="amazon"),
        sku_source_by_geo={"AE": "amazon_ae"},
    )


CLIENT_CONFIGS: Dict[str, Callable[[], ClientShippingConfig]] = {
    "ESH": _esh_config,
    "KNC": _knc_config,
}


def get_client_config(client: str = CLIENT) -> ClientShippingConfig:
    key = str(client).strip().upper()
    if key not in CLIENT_CONFIGS:
        known = ", ".join(sorted(CLIENT_CONFIGS))
        raise ValueError(f"Unknown client '{client}'. Expected one of: {known}")
    return CLIENT_CONFIGS[key]()


def output_dir_for(client_code: str) -> Path:
    """Local root: sanity_data/{CLIENT}/shipping_queue (mirrors orders)."""
    return paths.sanity_data_root() / str(client_code).strip().upper() / OUTPUT_SUBDIR


def country_output_stem(country_code: str) -> str:
    """Local file stem, e.g. US_amazon_shipping_queue."""
    return f"{normalize_country_code(country_code).upper()}_{NAME_SUFFIX}"


def azure_output_container(client_code: str) -> str:
    """ESH -> thrive-client-ecosoulhome, KNC -> thrive-client-kinetica."""
    key = str(client_code).strip().upper()
    return AZURE_OUTPUT_CONTAINERS.get(key, "")


def azure_shipping_blob(country_code: str, suffix: str) -> str:
    """
    Azure blob name:
      sanity_data/shipping_queue/{COUNTRY}_shipping_queue.parquet
    """
    code = normalize_country_code(country_code).upper()
    ext = str(suffix).strip().lstrip(".")
    return f"{AZURE_BLOB_FOLDER}/{code}_shipping_queue.{ext}"

# =============================================================================
# COLUMN DEFINITIONS — raw Amazon export → cleaned snake_case names
# =============================================================================

# Kept from JSON/CSV/parquet dumps (see US_shipments_summary.json template)
REQUIRED_COLS = [
    "shipmentId",
    "shipmentName",
    "destinationFC",
    "shipmentStatus",
    "mskus",
    "CREATING_date",
    "RECEIVING_date",
    "SHIPPED_date",
    "CLOSED_date",
    "merchantSKU",
    "expectedQuantity_item",
    "totalReceivedQuantity",
    "totalDiscrepancyQuantity",
]

# Look for these extensions under data_dump (JSON is current primary format)
RAW_INPUT_EXTENSIONS = (".json", ".csv", ".parquet")

# dict rename: old_key → new_key (pandas .rename(columns=...))
COL_RENAME = {
    "shipmentName": "shipment_name",
    "shipmentId": "shipment_id",
    "destinationFC": "destination_fc",
    "shipmentStatus": "shipment_status",
    "mskus": "total_skus",
    "CREATING_date": "creating_date",
    "RECEIVING_date": "receiving_date",
    "SHIPPED_date": "shipped_date",
    "CLOSED_date": "closed_date",
    "merchantSKU": "sku",
    "expectedQuantity_item": "total_expected_quantity",
    "totalReceivedQuantity": "total_received_quantity",
    "totalDiscrepancyQuantity": "total_discrepancy_quantity",
}

# Parsed to YYYY-MM-DD strings after cleaning
DATE_COLS = ["creating_date", "receiving_date", "shipped_date", "closed_date"]

# Shipment lifecycle priority (higher = more advanced). CANCELLED/DELETED = 0 so they
# never override a normal in-progress / completed status (CLOSED still wins at 7).
SHIPMENT_STATUS_PRIORITY = {
    "WORKING": 1,
    "READY_TO_SHIP": 2,
    "SHIPPED": 3,
    "IN_TRANSIT": 4,
    "CHECKED_IN": 5,
    "RECEIVING": 6,
    "CLOSED": 7,
    "CANCELLED": 0,
    "CANCELED": 0,  # US spelling
    "DELETED": 0,
}

# Date columns used as tie-breakers when status priority is equal (most recent wins)
STATUS_TIEBREAK_DATE_COLS = [
    "closed_date",
    "receiving_date",
    "shipped_date",
    "creating_date",
]

# =============================================================================
# GEOGRAPHY — pipeline/CLI geos (SKU cleaning uses esh_sku_cleaning + local COGS)
# =============================================================================


def _clean_env(value: str) -> str:
    return value.strip().strip('"').strip("'").strip(",").strip()


def normalize_country_code(country_code: str) -> str:
    """Standard 2-letter ISO country code, lowercase (e.g. us, ae, uk)."""
    cc = (country_code or "").strip().lower()
    if len(cc) != 2 or not cc.isalpha():
        raise ValueError(
            f"country_code must be a 2-letter code (e.g. 'us', 'ae'), got: {country_code!r}"
        )
    return cc


def get_client_id(client_code: str = CLIENT) -> str:
    """Client identifier appended to Azure CSV/Parquet exports."""
    key = str(client_code).strip().upper()
    # Prefer client-specific env, then generic CLIENT_ID, then YAML identity
    for env_name in (f"CLIENT_ID_{key}", "CLIENT_ID"):
        env_id = _clean_env(os.getenv(env_name, ""))
        if env_id:
            return env_id
    try:
        return str(layouts.client_identity(key).get("client_id") or "").strip()
    except Exception:
        return ""


def dataframe_with_client_id(df: pd.DataFrame, client_code: str = CLIENT) -> pd.DataFrame:
    """Add client_id as the first column (Azure / local parquet exports)."""
    out = df.copy()
    if "client_id" in out.columns:
        out = out.drop(columns=["client_id"])
    client_id = get_client_id(client_code)
    if client_id:
        out.insert(0, "client_id", client_id)
    return out


def default_amazon_geos(
    client_code: str = CLIENT,
    *,
    cfg: Optional[ClientShippingConfig] = None,
) -> List[str]:
    """Amazon geos from geography.yaml / client config."""
    sheets = (
        (cfg.cogs_sheets if cfg is not None else None)
        or layouts.cogs_sheets_for(client_code, channel="amazon")
        or {}
    )
    codes: List[str] = []
    for geo in sheets.keys():
        try:
            codes.append(normalize_country_code(str(geo)))
        except ValueError:
            continue
    return sorted(set(codes))


def resolve_geographies(
    requested: Optional[Sequence[str]] = None,
    *,
    client_code: str = CLIENT,
    cfg: Optional[ClientShippingConfig] = None,
) -> dict[str, dict[str, str]]:
    """
    Build { 'us': {'country_code': 'us'}, ... }.

    Prefer explicit pipeline/CLI geos; otherwise all amazon geos for the client.
    """
    if requested:
        tokens = [str(g).strip() for g in requested if str(g).strip()]
        if tokens and not any(t.lower() == "all" for t in tokens):
            geos: dict[str, dict[str, str]] = {}
            unknown: List[str] = []
            for raw in tokens:
                try:
                    code = normalize_country_code(raw)
                except ValueError:
                    unknown.append(raw)
                    continue
                geos[code] = {"country_code": code}
            if unknown:
                print(f"Unknown/invalid countries skipped: {', '.join(unknown)}")
            return geos

    return {
        code: {"country_code": code}
        for code in default_amazon_geos(client_code, cfg=cfg)
    }


# =============================================================================
# AZURE — connection settings from .env
# =============================================================================


def load_raw_shipping_container(client_code: str = CLIENT) -> str:
    """Container for raw shipping dumps (try *_RAW then CONTAINER_NAME_{CLIENT})."""
    key = str(client_code).strip().upper()
    for env_name in _RAW_CONTAINER_ENV.get(key, (f"CONTAINER_NAME_{key}",)):
        value = _clean_env(os.getenv(env_name, ""))
        if value:
            return value
    return azure_container_for_client(key)


# =============================================================================
# AZURE — resolve raw shipping queue blob path (with lookback)
# =============================================================================


def azure_shipping_queue_blob_path(
    *,
    country_code: str,
    blob_service_client: BlobServiceClient,
    container_name: str,
    day: date | datetime | None = None,
    channel: str = "amazon",
    max_lookback_days: int = 10,
) -> str:
    """
    Walk backward from `day` (default: today) until a blob exists.

    Tries per day: {cc|CC}_shipments_summary.{json|csv|parquet}
    under data_dump/shipping_queue/amazon/YYYY/MM/DD/
    """
    cc_raw = (country_code or "").strip()
    if not cc_raw:
        raise ValueError("country_code is required (e.g. 'uk').")
    cc = cc_raw.lower()

    # channel is accepted for API compatibility; paths are Amazon-only today.
    _ = (channel or "amazon").strip().lower() or "amazon"

    d = day.date() if isinstance(day, datetime) else (day or datetime.now().date())
    container_client = blob_service_client.get_container_client(container_name)

    for i in range(max_lookback_days):
        check_date = d - timedelta(days=i)
        base = (
            f"data_dump/shipping_queue/amazon/{check_date:%Y}/{check_date:%m}/{check_date:%d}/"
        )
        # Prefer lowercase; fall back to uppercase for older dumps.
        # Prefer JSON (current), then CSV, then parquet.
        for name_cc in (cc, cc.upper()):
            for ext in RAW_INPUT_EXTENSIONS:
                blob_path = f"{base}{name_cc}_shipments_summary{ext}"
                print(f"Checking blob path: {container_name}/{blob_path}")
                blob_client = container_client.get_blob_client(blob_path)
                if blob_client.exists():
                    print(
                        f"Found shipping queue file for date: {check_date} ({ext})"
                    )
                    return blob_path

    raise FileNotFoundError(
        f"No shipping queue file found for last {max_lookback_days} days for {cc} "
        f"in container '{container_name}' "
        f"(tried {', '.join(RAW_INPUT_EXTENSIONS)})"
    )


# Back-compat alias
azure_shipping_queue_csv_blob_path = azure_shipping_queue_blob_path


def _frame_keep_required_cols(df: pd.DataFrame) -> pd.DataFrame:
    """Keep only REQUIRED_COLS that exist (ETL unchanged)."""
    if df is None or df.empty:
        return pd.DataFrame(columns=list(REQUIRED_COLS))
    keep = [c for c in REQUIRED_COLS if c in df.columns]
    if not keep:
        print(
            "[download] WARN: none of REQUIRED_COLS found; "
            f"got columns={list(df.columns)[:20]}"
        )
        return pd.DataFrame(columns=list(REQUIRED_COLS))
    missing = [c for c in REQUIRED_COLS if c not in df.columns]
    if missing:
        print(f"[download] Missing optional raw cols (ok): {missing}")
    return df.loc[:, keep].copy()


def read_shipping_queue_bytes(raw_bytes: bytes, *, blob_path: str) -> pd.DataFrame:
    """
    Parse raw blob bytes as JSON / CSV / parquet based on extension.
    Selects REQUIRED_COLS only.
    """
    if not raw_bytes:
        return pd.DataFrame(columns=list(REQUIRED_COLS))

    suffix = Path(blob_path).suffix.lower()
    if suffix == ".json":
        df = pd.read_json(io.BytesIO(raw_bytes))
    elif suffix == ".parquet":
        df = pd.read_parquet(io.BytesIO(raw_bytes))
    elif suffix == ".csv":
        text = raw_bytes.decode("utf-8", errors="replace").strip()
        if not text:
            return pd.DataFrame(columns=list(REQUIRED_COLS))
        df = pd.read_csv(StringIO(text))
    else:
        raise ValueError(
            f"Unsupported shipping queue format '{suffix}' for blob: {blob_path}"
        )

    print(f"[download] Parsed {suffix}: {len(df):,} rows, {len(df.columns)} cols")
    return _frame_keep_required_cols(df)


# =============================================================================
# AZURE — download raw JSON/CSV/parquet into a pandas DataFrame
# =============================================================================


def download_shipping_queue_file(
    *,
    country_code: str,
    client_code: str = CLIENT,
    day: date | datetime | None = None,
    connection_string: str | None = None,
    container: str | None = None,
    blob_path: str | None = None,
    max_lookback_days: int = 10,
    channel: str = "amazon",
) -> pd.DataFrame:
    """
    Download the latest available shipping queue dump from Azure Blob
    (json / csv / parquet) and keep REQUIRED_COLS.
    """
    conn_use = _clean_env(connection_string or azure_connection_string())
    cont_use = _clean_env(container or load_raw_shipping_container(client_code))
    if not conn_use:
        raise ValueError("AZURE_STORAGE_CONNECTION_STRING is missing in .env")
    if not cont_use:
        key = str(client_code).strip().upper()
        raise ValueError(
            f"Raw shipping container missing in .env for {key} "
            f"(tried {_RAW_CONTAINER_ENV.get(key, ())})"
        )

    bsc = BlobServiceClient.from_connection_string(conn_use)
    cc = normalize_country_code(country_code)

    if blob_path:
        blob = blob_path
        print(f"[download] Using explicit blob: {cont_use}/{blob}")
    else:
        print(
            f"[download] Resolving blob for {cc} in container '{cont_use}' "
            f"(lookback={max_lookback_days} days; "
            f"ext={','.join(RAW_INPUT_EXTENSIONS)})"
        )
        blob = azure_shipping_queue_blob_path(
            country_code=cc,
            blob_service_client=bsc,
            container_name=cont_use,
            day=day,
            channel=channel,
            max_lookback_days=max_lookback_days,
        )
        print(f"[download] Resolved: {cont_use}/{blob}")

    raw_bytes = bsc.get_blob_client(container=cont_use, blob=blob).download_blob().readall()
    return read_shipping_queue_bytes(raw_bytes, blob_path=blob)


# Back-compat alias used by older call sites / notebooks
def download_shipping_queue_csv(**kwargs) -> pd.DataFrame:
    return download_shipping_queue_file(**kwargs)


# =============================================================================
# COGS / SKU — same path as orders_report (esh / knc cleaners)
# =============================================================================


def load_client_sku_mapping(
    cfg: ClientShippingConfig,
    country_code: str,
) -> dict[str, str]:
    """Load alias → master SKU map for one geo (client SKU backend)."""
    cc = normalize_country_code(country_code).upper()
    if cfg.sku_backend == "knc":
        return knc_sku_cleaning.load_sku_mapping(geos=[cc], channel="amazon")
    return esh_sku_cleaning.load_sku_mapping(geos=[cc], channel="amazon")


def clean_client_skus(
    df: pd.DataFrame,
    cfg: ClientShippingConfig,
    *,
    geography_code: str,
    sku_mapping: dict[str, str],
) -> pd.DataFrame:
    """Apply client SKU cleaner; keep merchant SKU when cleaner yields null."""
    before_sku = df["sku"].astype(str).str.strip()
    rows_before = len(df)
    geo = str(geography_code).strip().upper()

    if cfg.sku_backend == "knc":
        source = cfg.sku_source_by_geo.get(geo)
        cleaned = knc_sku_cleaning.clean_sku_column(
            df,
            sku_column="sku",
            sku_mapping=sku_mapping,
            drop_missing=False,
            source=source,
        )
    else:
        cleaned = esh_sku_cleaning.clean_sku_column(
            df,
            sku_column="sku",
            sku_mapping=sku_mapping,
            drop_missing=False,
        )

    still_missing = cleaned["sku"].isna()
    if still_missing.any():
        restored = before_sku.loc[still_missing].str.upper()
        restored = restored.replace({"NAN": np.nan, "NONE": np.nan, "": np.nan})
        cleaned.loc[still_missing, "sku"] = restored
        print(
            f"  Kept {int(still_missing.sum()):,} merchant SKU(s) without COGS master match"
        )
    cleaned = cleaned[cleaned["sku"].notna()].copy()
    dropped = rows_before - len(cleaned)
    if dropped:
        print(f"  Dropped {dropped:,} row(s) with empty SKUs")
    return cleaned


# =============================================================================
# TRANSFORM — date parsing
# =============================================================================


def parse_dates(df: pd.DataFrame) -> pd.DataFrame:
    """
    Convert date columns to consistent YYYY-MM-DD strings.

    pd.to_datetime(..., errors='coerce') — invalid values become NaT.
    dayfirst=True — handles DD/MM/YYYY style exports common outside US.
    """
    out = df.copy()
    for col in DATE_COLS:
        if col not in out.columns:
            continue
        cleaned = out[col].replace(["", "nan", "None", "NaT", "NaN"], None)
        out[col] = (
            pd.to_datetime(cleaned, errors="coerce", dayfirst=True)
            .dt.strftime("%Y-%m-%d")
        )
    return out


def _normalize_status_key(series: pd.Series) -> pd.Series:
    """Case/whitespace-insensitive status key: 'In Transit' / 'in_transit' → IN_TRANSIT."""
    return (
        series.astype(str)
        .str.strip()
        .str.replace(r"[\-_]+", " ", regex=True)
        .str.replace(r"\s+", " ", regex=True)
        .str.strip()
        .str.upper()
        .str.replace(" ", "_", regex=False)
        .replace({"NAN": "", "NONE": "", "NAT": "", "": ""})
    )


def _status_priority_series(status_keys: pd.Series) -> pd.Series:
    """Map normalized status keys to lifecycle priority (unknown / null → -1)."""
    return status_keys.map(SHIPMENT_STATUS_PRIORITY).fillna(-1).astype(int)


def _status_tiebreak_timestamp(df: pd.DataFrame) -> pd.Series:
    """
    Latest valid date among closed → receiving → shipped → creating.
    Missing / invalid dates become NaT and sort last when ascending=False.
    """
    parts: list[pd.Series] = []
    for col in STATUS_TIEBREAK_DATE_COLS:
        if col in df.columns:
            cleaned = df[col].replace(["", "nan", "None", "NaT", "NaN"], None)
            parts.append(pd.to_datetime(cleaned, errors="coerce"))
    if not parts:
        return pd.Series(pd.NaT, index=df.index)
    stacked = pd.concat(parts, axis=1)
    return stacked.max(axis=1)


def keep_latest_shipment_status(df: pd.DataFrame) -> pd.DataFrame:
    """
    Keep one status *version* per shipment_id (all SKU rows of that version).

    Selection:
      1. Highest SHIPMENT_STATUS_PRIORITY (CLOSED=7; CANCELLED/DELETED=0).
      2. On tie: most recent closed/receiving/shipped/creating date.
      3. On remaining ties: last row (deterministic).

    Does not aggregate quantities — retains the full selected source rows.
    Multi-SKU shipments keep every SKU line for the winning status.
    """
    if df is None or df.empty:
        return df if isinstance(df, pd.DataFrame) else pd.DataFrame()
    if "shipment_id" not in df.columns or "shipment_status" not in df.columns:
        return df

    out = df.copy()
    before = len(out)
    out["_status_key"] = _normalize_status_key(out["shipment_status"])
    out["_status_prio"] = _status_priority_series(out["_status_key"])
    out["_tie_ts"] = _status_tiebreak_timestamp(out)

    # Rank rows within each shipment; winner = highest prio, then latest date, then last
    ranked = out.sort_values(
        ["shipment_id", "_status_prio", "_tie_ts"],
        ascending=[True, False, False],
        kind="mergesort",  # stable → deterministic on full ties
    )
    winners = (
        ranked.groupby("shipment_id", sort=False, as_index=False)
        .first()
        .loc[:, ["shipment_id", "_status_key"]]
        .rename(columns={"_status_key": "_win_status_key"})
    )
    kept = ranked.merge(winners, on="shipment_id", how="inner")
    kept = kept.loc[kept["_status_key"] == kept["_win_status_key"]].copy()

    # Same shipment_id + sku (+ optional destination) under winning status: one row
    dedupe_subset = [
        c for c in ("shipment_id", "sku", "destination_fc") if c in kept.columns
    ]
    if dedupe_subset:
        kept = kept.drop_duplicates(subset=dedupe_subset, keep="last")

    kept = kept.drop(
        columns=["_status_key", "_status_prio", "_tie_ts", "_win_status_key"],
        errors="ignore",
    )
    after = len(kept)
    if after != before:
        print(
            f"[process] Latest shipment status: {before:,} -> {after:,} rows "
            f"(dropped {before - after:,} older-status duplicates)"
        )
    return kept.reset_index(drop=True)


# =============================================================================
# TRANSFORM — core shipping queue cleaning logic
# =============================================================================


def process_shipping_queue(
    raw_df: pd.DataFrame,
    *,
    cfg: ClientShippingConfig,
    geography_code: str,
    sku_mapping: dict[str, str],
) -> pd.DataFrame:
    """
    Clean one raw shipping queue export.

    Steps:
      1. Keep only known columns, rename to snake_case.
      2. Normalize shipment_status to Title Case ("in_transit" → "In Transit").
      3. Recompute discrepancy only for Closed / Receiving statuses.
      4. Parse dates, strip trailing dashes from SKU, apply COGS mapping.
      5. Keep latest shipment status per shipment_id (lifecycle priority).
    """
    if raw_df is None or raw_df.empty:
        return pd.DataFrame()

    keep = [c for c in REQUIRED_COLS if c in raw_df.columns]
    if not keep:
        print("[process] None of the expected columns found in raw file.")
        return pd.DataFrame()

    main = raw_df.loc[:, keep].copy()
    main = main.rename(columns=COL_RENAME)

    if "sku" not in main.columns:
        return pd.DataFrame()

    # --- Shipment status: human-readable Title Case ---
    if "shipment_status" in main.columns:
        raw_status = main["shipment_status"].astype(str).str.strip()
        # Regex: collapse underscores/hyphens to spaces, then title-case
        norm = (
            raw_status.str.replace(r"[\-_]+", " ", regex=True)
            .str.replace(r"\s+", " ", regex=True)
            .str.strip()
            .str.title()
        )
        main["shipment_status"] = norm

        # Discrepancy: only meaningful when shipment is Closed or still Receiving
        # np.where(condition, value_if_true, value_if_false)
        status_check = ["Closed", "Receiving"]
        if {"total_expected_quantity", "total_received_quantity"}.issubset(main.columns):
            main["total_discrepancy_quantity"] = np.where(
                main["shipment_status"].isin(status_check),
                main["total_expected_quantity"] - main["total_received_quantity"],
                0,
            )

    main = parse_dates(main)

    # Strip trailing single/double dash from SKU (Amazon listing quirk)
    main["sku"] = (
        main["sku"].astype(str).str.replace(r"-{1,2}$", "", regex=True).str.strip()
    )

    main = clean_client_skus(
        main,
        cfg,
        geography_code=geography_code,
        sku_mapping=sku_mapping,
    )
    main["platform"] = "amazon"
    main = keep_latest_shipment_status(main)
    return main


# =============================================================================
# OUTPUT — save local CSV (append + dedupe) and upload processed files to Azure
# =============================================================================


def dedupe_keys(df: pd.DataFrame) -> list[str]:
    """
    Stable row identity for append merges.

    shipment_status is intentionally excluded — status versions are collapsed by
    keep_latest_shipment_status (lifecycle priority), not by string equality.
    """
    candidates = [
        "shipment_id",
        "sku",
        "destination_fc",
        "creating_date",
    ]
    return [c for c in candidates if c in df.columns]


def save_local_csv(df: pd.DataFrame, output_path: str) -> pd.DataFrame:
    """
    Write CSV locally. If file exists, append and dedupe (keep latest row).

    pd.concat — stack old + new rows.
    keep_latest_shipment_status — one status version per shipment_id.
    drop_duplicates(subset=..., keep='last') — last run wins on conflicts.
    """
    os.makedirs(os.path.dirname(output_path) or ".", exist_ok=True)

    if os.path.exists(output_path):
        try:
            existing = pd.read_csv(output_path)
            combined = pd.concat([existing, df], ignore_index=True, sort=False)
            # Collapse Shipped vs Closed (etc.) before identity dedupe
            combined = keep_latest_shipment_status(combined)
            keys = dedupe_keys(combined)
            if keys:
                combined = combined.drop_duplicates(subset=keys, keep="last")
            else:
                combined = combined.drop_duplicates(keep="last")
            final_df = combined
        except Exception as exc:
            print(f"[save] Append failed ({exc}); overwriting.")
            final_df = df
    else:
        final_df = keep_latest_shipment_status(df)

    final_df.to_csv(output_path, index=False)
    return final_df


def local_output_paths(
    country_code: str,
    output_dir: Path | None = None,
    *,
    client_code: str = CLIENT,
) -> tuple[Path, Path]:
    """
    Local CSV + parquet paths:
      sanity_data/{CLIENT}/shipping_queue/{COUNTRY_CODE}_amazon_shipping_queue.parquet|.csv
    """
    out = Path(output_dir) if output_dir else output_dir_for(client_code)
    stem = country_output_stem(country_code)
    return out / f"{stem}.csv", out / f"{stem}.parquet"


def save_local_outputs(
    df: pd.DataFrame,
    country_code: str,
    output_dir: Path | None = None,
    *,
    client_code: str = CLIENT,
) -> tuple[pd.DataFrame, Path, Path]:
    """Save CSV (append+dedupe) and parquet (overwrite) with client_id."""
    csv_path, pq_path = local_output_paths(
        country_code, output_dir, client_code=client_code
    )
    upload_df = dataframe_with_client_id(df, client_code)

    final_df = save_local_csv(upload_df, str(csv_path))
    # Re-apply client_id after append merge, then write both formats
    final_df = dataframe_with_client_id(final_df, client_code)
    final_df.to_csv(csv_path, index=False)
    pq_path.parent.mkdir(parents=True, exist_ok=True)
    final_df.to_parquet(pq_path, index=False, engine="pyarrow")
    print(f"[save] Local CSV ({len(final_df)} rows): {csv_path}")
    print(f"[save] Local parquet ({len(final_df)} rows): {pq_path}")
    return final_df, csv_path, pq_path


def upload_outputs_to_azure(
    df: pd.DataFrame,
    country_code: str,
    *,
    csv_path: Optional[Path] = None,
    parquet_path: Optional[Path] = None,
    client_code: str = CLIENT,
) -> list[str]:
    """
    Upload cleaned queue:

      ESH: thrive-client-ecosoulhome
      KNC: thrive-client-kinetica
      sanity_data/shipping_queue/{COUNTRY}_shipping_queue.parquet
      (CSV uses the same stem)
    """
    conn = azure_connection_string()
    container = azure_output_container(client_code)
    if not conn:
        print("[upload] Skipped: missing AZURE_STORAGE_CONNECTION_STRING")
        return []
    if not container:
        print(f"[upload] Skipped: no Azure output container for client {client_code}")
        return []

    csv_blob = azure_shipping_blob(country_code, "csv")
    pq_blob = azure_shipping_blob(country_code, "parquet")
    upload_df = dataframe_with_client_id(df, client_code)

    bsc = BlobServiceClient.from_connection_string(conn)
    container_client = bsc.get_container_client(container)
    uploaded: list[str] = []

    # Prefer uploading the just-saved local files when present
    if csv_path is not None and Path(csv_path).is_file():
        with Path(csv_path).open("rb") as fh:
            container_client.get_blob_client(csv_blob).upload_blob(
                fh,
                overwrite=True,
                content_settings=ContentSettings(content_type="text/csv"),
            )
    else:
        csv_buffer = io.StringIO()
        upload_df.to_csv(csv_buffer, index=False)
        container_client.get_blob_client(csv_blob).upload_blob(
            csv_buffer.getvalue().encode("utf-8"),
            overwrite=True,
            content_settings=ContentSettings(content_type="text/csv"),
        )
    uploaded.append(f"{container}/{csv_blob}")
    print(f"[upload] CSV  -> {container}/{csv_blob}")

    if parquet_path is not None and Path(parquet_path).is_file():
        with Path(parquet_path).open("rb") as fh:
            container_client.get_blob_client(pq_blob).upload_blob(
                fh,
                overwrite=True,
                content_settings=ContentSettings(content_type="application/octet-stream"),
            )
    else:
        pq_buffer = io.BytesIO()
        upload_df.to_parquet(pq_buffer, index=False, engine="pyarrow")
        pq_buffer.seek(0)
        container_client.get_blob_client(pq_blob).upload_blob(
            pq_buffer,
            overwrite=True,
            content_settings=ContentSettings(content_type="application/octet-stream"),
        )
    uploaded.append(f"{container}/{pq_blob}")
    print(f"[upload] Parquet -> {container}/{pq_blob}")

    return uploaded


# =============================================================================
# CHECKLIST — previous local file vs the file this run just saved
# =============================================================================

CHECKLIST_BEGIN = ">>> CHECKLIST BEGIN"
CHECKLIST_END = ">>> CHECKLIST END"


def load_previous_shipping_output(
    country_code: str,
    output_dir: Path | None = None,
    *,
    client_code: str = CLIENT,
) -> pd.DataFrame:
    """Read the last saved local shipping file (parquet, else csv). Empty if none."""
    csv_path, pq_path = local_output_paths(
        country_code, output_dir, client_code=client_code
    )
    if pq_path.is_file():
        try:
            frame = pd.read_parquet(pq_path)
            print(f"[checklist] previous parquet {pq_path.name} rows={len(frame):,}")
            return frame
        except Exception as exc:  # noqa: BLE001
            print(f"[checklist] previous parquet unreadable ({exc})")
    if csv_path.is_file():
        try:
            frame = pd.read_csv(csv_path)
            print(f"[checklist] previous csv {csv_path.name} rows={len(frame):,}")
            return frame
        except Exception as exc:  # noqa: BLE001
            print(f"[checklist] previous csv unreadable ({exc})")
    print("[checklist] no previous local file — this run is the baseline")
    return pd.DataFrame()


def _col_sum(df: pd.DataFrame, column: str) -> float:
    if df is None or df.empty or column not in df.columns:
        return 0.0
    return float(pd.to_numeric(df[column], errors="coerce").fillna(0).sum())


def _shipment_view(df: pd.DataFrame) -> pd.DataFrame:
    """One row per shipment_id: mskus, status priority, receiving date."""
    columns = ["shipment_id", "total_skus", "status_prio", "receiving_date"]
    if df is None or df.empty or "shipment_id" not in df.columns:
        return pd.DataFrame(columns=columns)
    work = df.copy()
    work["shipment_id"] = work["shipment_id"].astype(str).str.strip()
    work = work.loc[~work["shipment_id"].isin({"", "nan", "None", "NaN"})]
    if work.empty:
        return pd.DataFrame(columns=columns)
    if "shipment_status" in work.columns:
        keys = _normalize_status_key(work["shipment_status"])
        work["status_prio"] = _status_priority_series(keys)
    else:
        work["status_prio"] = -1
    if "total_skus" in work.columns:
        work["total_skus"] = pd.to_numeric(work["total_skus"], errors="coerce")
    else:
        work["total_skus"] = pd.NA
    if "receiving_date" in work.columns:
        work["receiving_date"] = pd.to_datetime(work["receiving_date"], errors="coerce")
    else:
        work["receiving_date"] = pd.NaT
    grouped = (
        work.groupby("shipment_id", sort=False)
        .agg(
            total_skus=("total_skus", "max"),
            status_prio=("status_prio", "max"),
            receiving_date=("receiving_date", "max"),
        )
        .reset_index()
    )
    return grouped


def _sample_ids(ids: Sequence[str], limit: int = 5) -> str:
    shown = [str(i) for i in list(ids)[:limit]]
    if not shown:
        return ""
    extra = len(list(ids)) - len(shown)
    text = ", ".join(shown)
    if extra > 0:
        text += f" +{extra}"
    return text


def _yn(flag: bool) -> str:
    return "YES" if flag else "NO"


def _box_rows(title: str, rows: Sequence[str], width: int = 72) -> list[str]:
    bar = "+" + ("-" * width) + "+"

    def row(text: str) -> str:
        text = " ".join(str(text).split())
        if len(text) > width - 2:
            text = text[: width - 5] + "..."
        return "| " + text.ljust(width - 2) + " |"

    lines = [bar, row(title), bar]
    lines.extend(row(item) for item in rows)
    lines.append(bar)
    return lines


def format_shipping_run_checklist(
    client: str,
    geo: str,
    previous: pd.DataFrame,
    current: pd.DataFrame,
) -> str:
    """
    Compare the previous local shipping file with the file this run saved.

    Quantity flags use column sums (previous sum - current sum).
    Shipment flags are shipment_id level.
    """
    client_code = str(client).strip().upper()
    geo_code = str(geo).strip().upper()
    had_previous = previous is not None and not previous.empty
    prev_ids = _shipment_view(previous)
    curr_ids = _shipment_view(current)
    prev_set = set(prev_ids["shipment_id"]) if not prev_ids.empty else set()
    curr_set = set(curr_ids["shipment_id"]) if not curr_ids.empty else set()
    new_ids = sorted(curr_set - prev_set) if had_previous else []
    missing_ids = sorted(prev_set - curr_set) if had_previous else []

    merged = prev_ids.merge(curr_ids, on="shipment_id", how="inner", suffixes=("_prev", "_curr"))
    mskus_changed: list[str] = []
    status_advanced: list[str] = []
    receiving_added: list[str] = []
    closed_ids: list[str] = []
    if not merged.empty:
        prev_msku = pd.to_numeric(merged["total_skus_prev"], errors="coerce")
        curr_msku = pd.to_numeric(merged["total_skus_curr"], errors="coerce")
        msku_diff = prev_msku.notna() & curr_msku.notna() & prev_msku.ne(curr_msku)
        mskus_changed = merged.loc[msku_diff, "shipment_id"].astype(str).tolist()

        prev_prio = pd.to_numeric(merged["status_prio_prev"], errors="coerce").fillna(-1)
        curr_prio = pd.to_numeric(merged["status_prio_curr"], errors="coerce").fillna(-1)
        advanced = (curr_prio > prev_prio) & (curr_prio > 0)
        status_advanced = merged.loc[advanced, "shipment_id"].astype(str).tolist()

        prev_recv = pd.to_datetime(merged["receiving_date_prev"], errors="coerce")
        curr_recv = pd.to_datetime(merged["receiving_date_curr"], errors="coerce")
        added = prev_recv.isna() & curr_recv.notna()
        receiving_added = merged.loc[added, "shipment_id"].astype(str).tolist()

        just_closed = curr_prio.eq(SHIPMENT_STATUS_PRIORITY["CLOSED"]) & prev_prio.ne(
            SHIPMENT_STATUS_PRIORITY["CLOSED"]
        )
        closed_ids = merged.loc[just_closed, "shipment_id"].astype(str).tolist()

    qty_fields = (
        ("expectedQuantity_item", "total_expected_quantity", "expected_qty_changed"),
        ("totalReceivedQuantity", "total_received_quantity", "received_qty_changed"),
        ("totalDiscrepancyQuantity", "total_discrepancy_quantity", "discrepancy_changed"),
    )
    qty_rows: list[tuple[str, str, float, float, float, bool]] = []
    for label, column, flag_name in qty_fields:
        prev_sum = _col_sum(previous, column)
        curr_sum = _col_sum(current, column)
        delta = prev_sum - curr_sum
        changed = had_previous and abs(delta) > 1e-6
        qty_rows.append((label, flag_name, prev_sum, curr_sum, delta, changed))

    new_flag = had_previous and bool(new_ids)
    missing_flag = had_previous and bool(missing_ids)
    msku_flag = had_previous and bool(mskus_changed)
    advanced_flag = had_previous and bool(status_advanced)
    recv_flag = had_previous and bool(receiving_added)
    closed_flag = had_previous and bool(closed_ids)
    overall = any(
        (
            new_flag,
            missing_flag,
            msku_flag,
            advanced_flag,
            recv_flag,
            closed_flag,
            any(item[5] for item in qty_rows),
        )
    )

    def count_line(name: str, flag: bool, ids: Sequence[str]) -> str:
        sample = _sample_ids(ids)
        suffix = f"  {sample}" if sample else ""
        return f"{name:<24} {_yn(flag):<3}  count={len(ids):<5}{suffix}"

    rows = [
        "Compared: previous local file vs this run's saved file",
        "Baseline only — flags stay NO until a previous file exists"
        if not had_previous
        else f"Previous rows={len(previous):,}  Current rows={len(current):,}",
        "",
        "shipmentId",
        count_line("  new_shipment", new_flag, new_ids),
        count_line("  shipment_missing", missing_flag, missing_ids),
        "mskus (change by shipment id)",
        count_line("  mskus_changed", msku_flag, mskus_changed),
    ]
    for label, flag_name, prev_sum, curr_sum, delta, changed in qty_rows:
        rows.append(label)
        rows.append(
            f"  prev={prev_sum:,.2f}  current={curr_sum:,.2f}  delta(prev-current)={delta:,.2f}"
        )
        rows.append(f"  {flag_name:<24} {_yn(changed)}")
    rows.extend(
        [
            count_line("status_advanced", advanced_flag, status_advanced),
            count_line("receiving_date_added", recv_flag, receiving_added),
            count_line("shipment_closed", closed_flag, closed_ids),
            f"{'overall_change':<24} {_yn(overall)}",
        ]
    )

    flags = [
        f"FLAG new_shipment {_yn(new_flag)} count={len(new_ids)}",
        f"FLAG shipment_missing {_yn(missing_flag)} count={len(missing_ids)}",
        f"FLAG mskus_changed {_yn(msku_flag)} count={len(mskus_changed)}",
    ]
    for label, flag_name, prev_sum, curr_sum, delta, changed in qty_rows:
        flags.append(
            f"FLAG {flag_name} {_yn(changed)} "
            f"prev={prev_sum:.2f} current={curr_sum:.2f} delta={delta:.2f}"
        )
    flags.extend(
        [
            f"FLAG status_advanced {_yn(advanced_flag)} count={len(status_advanced)}",
            f"FLAG receiving_date_added {_yn(recv_flag)} count={len(receiving_added)}",
            f"FLAG shipment_closed {_yn(closed_flag)} count={len(closed_ids)}",
            f"FLAG overall_change {_yn(overall)}",
        ]
    )
    if not had_previous:
        flags.insert(0, "ALERT no_previous_run baseline=created")

    lines = [
        f"{CHECKLIST_BEGIN} client={client_code} geo={geo_code} kind=shipping_queue",
        *_box_rows(f"CHECKLIST  {client_code} / {geo_code}  shipping queue", rows),
        *flags,
        CHECKLIST_END,
    ]
    return "\n".join(lines)


def format_shipping_error_checklist(client: str, geo: str, message: str) -> str:
    client_code = str(client).strip().upper()
    geo_code = str(geo).strip().upper()
    text = " ".join(str(message).split()) or "unknown error"
    rows = [
        "This geography did not finish.",
        text,
        f"{'overall_change':<24} YES",
    ]
    lines = [
        f"{CHECKLIST_BEGIN} client={client_code} geo={geo_code} kind=shipping_queue",
        *_box_rows(f"CHECKLIST  {client_code} / {geo_code}  ERROR", rows),
        f"ERROR {text}",
        "FLAG overall_change YES",
        CHECKLIST_END,
    ]
    return "\n".join(lines)


# =============================================================================
# PIPELINE — one country end-to-end
# =============================================================================


def process_country(
    cfg: ClientShippingConfig,
    geo: dict[str, str],
    output_folder: str,
    *,
    day: date | datetime | None = None,
    lookback_days: int = LOOKBACK_DAYS,
    upload_to_azure: bool = True,
) -> tuple[str, str]:
    """Download → map SKUs → clean → save local → optional Azure upload.

    Returns (local csv path or "", checklist text). The checklist is printed
    once, after every geography in the run has finished.
    """
    cc = normalize_country_code(geo["country_code"])
    client = cfg.client_code
    prefix = f"[{client}/{cc}]"
    folder = Path(output_folder)

    print(f"\n{'=' * 60}\nShipping Queue - {client}/{cc} - START\n{'=' * 60}")
    print(f"\n>>> STEP: [{cc}] read previous local file for checklist")
    previous = load_previous_shipping_output(cc, folder, client_code=client)

    print(f"\n>>> STEP: [{cc}] load COGS / SKU mapping ({cfg.sku_backend}_sku_cleaning)")
    try:
        sku_mapping = load_client_sku_mapping(cfg, cc)
        print(f"{prefix} SKU mapping entries: {len(sku_mapping):,}")
    except FileNotFoundError as exc:
        print(f"{prefix} {exc}")
        return "", format_shipping_error_checklist(client, cc, str(exc))
    except Exception as exc:
        print(f"{prefix} COGS / SKU mapping failed: {exc}")
        return "", format_shipping_error_checklist(client, cc, f"COGS / SKU mapping failed: {exc}")

    print(f"\n>>> STEP: [{cc}] download raw shipping queue (json/csv/parquet)")
    try:
        raw = download_shipping_queue_file(
            country_code=cc,
            client_code=client,
            day=day,
            max_lookback_days=lookback_days,
        )
    except FileNotFoundError as exc:
        print(f"{prefix} {exc}")
        raw = pd.DataFrame()
    except Exception as exc:
        print(f"{prefix} Download failed: {exc}")
        raw = pd.DataFrame()

    print(f"\n>>> STEP: [{cc}] clean / map SKUs / discrepancy")
    out_df = process_shipping_queue(
        raw,
        cfg=cfg,
        geography_code=cc,
        sku_mapping=sku_mapping,
    )
    if out_df.empty:
        print(f"{prefix} No rows after processing (nothing to save/upload).")
        return "", format_shipping_run_checklist(client, cc, previous, pd.DataFrame())

    out_df["country"] = cc
    out_df["client"] = client

    print(f"\n>>> STEP: [{cc}] save local CSV + parquet")
    final_df, csv_path, pq_path = save_local_outputs(
        out_df, cc, folder, client_code=client
    )
    local_path = str(csv_path)

    if upload_to_azure:
        print(
            f"\n>>> STEP: [{cc}] upload -> "
            f"{azure_output_container(client)}/{azure_shipping_blob(cc, 'parquet')}"
        )
        try:
            uploaded = upload_outputs_to_azure(
                final_df,
                cc,
                csv_path=csv_path,
                parquet_path=pq_path,
                client_code=client,
            )
            if not uploaded:
                print(
                    f"{prefix} Azure upload produced no blobs "
                    f"(check connection string / container {azure_output_container(client)})."
                )
        except Exception as exc:
            print(f"{prefix} Azure upload skipped: {type(exc).__name__}: {exc}")

    checklist = format_shipping_run_checklist(client, cc, previous, final_df)
    print(f"{'=' * 60}\nShipping Queue - {client}/{cc} - DONE\n{'=' * 60}")
    return local_path, checklist


# =============================================================================
# CLI — argparse and main entry point
# =============================================================================


def parse_args(argv: Optional[Sequence[str]] = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(
        description="Client-wise Amazon shipping queue cleaner (Azure in/out)."
    )
    p.add_argument(
        "--client",
        default=CLIENT,
        choices=sorted(CLIENT_CONFIGS.keys()),
        help="Client code (ESH or KNC).",
    )
    p.add_argument(
        "--geos",
        default=None,
        help="Comma-separated country codes (e.g. US,AE). Alias of --countries.",
    )
    p.add_argument(
        "--countries",
        default=None,
        help="Comma-separated country codes (e.g. US,AE) or ALL.",
    )
    p.add_argument(
        "--output-folder",
        default=None,
        help="Local folder for processed CSV/parquet (default: sanity_data/{CLIENT}/shipping_queue).",
    )
    p.add_argument(
        "--lookback-days",
        type=int,
        default=LOOKBACK_DAYS,
        help="Days to search backward for the latest raw shipping queue blob.",
    )
    p.add_argument(
        "--day",
        default="",
        help="Start date for blob search (YYYY-MM-DD). Default: today.",
    )
    p.add_argument(
        "--no-azure-upload",
        action="store_true",
        help="Only save local CSV/parquet; do not upload to Azure.",
    )
    p.add_argument(
        "--env-file",
        default=".env",
        help="Path to .env file (default: .env in current directory).",
    )
    return p.parse_args(argv)


def _run_with_args(args: argparse.Namespace) -> list[str]:
    load_dotenv(args.env_file)

    cfg = get_client_config(args.client)
    client = cfg.client_code
    print(f"\n>>> STEP: setup shipping queue (client={client})")
    default_out = str(output_dir_for(client))
    output_folder = args.output_folder or default_out

    day: date | None = None
    if args.day:
        day = datetime.strptime(str(args.day).strip(), "%Y-%m-%d").date()

    country_src = args.countries or args.geos or "ALL"
    if PROCESS_GEOS is not None and (
        not args.countries and not args.geos
    ):
        country_src = ",".join(PROCESS_GEOS)

    requested = [c.strip() for c in str(country_src).split(",") if c.strip()]
    print("\n>>> STEP: resolve geographies (pipeline/CLI -> geography.yaml)")
    geographies = resolve_geographies(
        requested or None, client_code=client, cfg=cfg
    )
    selected = sorted(geographies.keys())
    if not selected:
        print("No valid countries selected.")
        return []

    country_labels = ", ".join(cc.upper() for cc in selected)
    azure_names = ", ".join(azure_shipping_blob(cc, "parquet") for cc in selected)
    print(f"Client : {client} ({cfg.client_name})")
    print(f"Countries: {country_labels}")
    print(f"Local output folder: {output_folder}")
    print(
        f"Azure upload: {azure_output_container(client)}/ [{azure_names}]"
    )

    print("\n>>> STEP: process selected countries")
    finished: list[str] = []
    checklists: list[str] = []
    for code in selected:
        path, checklist = process_country(
            cfg,
            geographies[code],
            output_folder,
            day=day,
            lookback_days=int(args.lookback_days),
            upload_to_azure=UPLOAD_TO_AZURE and not args.no_azure_upload,
        )
        if path:
            print(f"Finished: {path}")
            finished.append(path)
        if checklist:
            checklists.append(checklist)

    print(f"\n>>> STEP: {client} shipping queue checklist ({len(checklists)} geo(s))")
    if checklists:
        print("\n".join(checklists))
    else:
        print("No checklist — no geographies were processed.")
    print(f"\n>>> STEP: {client} shipping queue complete ({len(finished)} file(s))")
    return finished


def run(
    *,
    client: str = CLIENT,
    geos: Optional[Sequence[str]] = None,
    countries: Optional[str] = None,
    output_folder: Optional[str] = None,
    lookback_days: int = LOOKBACK_DAYS,
    day: Optional[str] = None,
    no_azure_upload: bool = False,
    env_file: str = ".env",
    **_kwargs,
) -> list[str]:
    """Pipeline CLI entrypoint: run(client='ESH'|'KNC', geos=['US','AE'])."""
    key = str(client).strip().upper()
    if key not in CLIENT_CONFIGS:
        print(
            f"[skip] shipping_queue_report supports {', '.join(sorted(CLIENT_CONFIGS))} "
            f"only (got client={client})"
        )
        return []

    cfg = get_client_config(key)
    print(f"Shipping queue (client={cfg.client_code})")

    if countries:
        country_arg = str(countries)
    elif geos:
        country_arg = ",".join(str(g).strip() for g in geos if str(g).strip())
    else:
        country_arg = None

    ns = argparse.Namespace(
        client=key,
        geos=None,
        countries=country_arg,
        output_folder=output_folder,
        lookback_days=lookback_days,
        day=day or "",
        no_azure_upload=no_azure_upload,
        env_file=env_file,
    )
    return _run_with_args(ns)


def main(argv: Optional[Sequence[str]] = None) -> list[str]:
    return _run_with_args(parse_args(argv))


if __name__ == "__main__":
    main()
    print_script_completed("shipping_queue_report")
