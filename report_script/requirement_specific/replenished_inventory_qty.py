"""
KNC Amazon replenished-inventory tracker (geo-wise).

Notebook source: report_script/requirement_specific/replenished_inventory_qty.ipynb
(UK prototype). This script runs the same ETL for every KNC Amazon geography
(UK, DE, AE). Shopify-only geos such as IE are skipped.

Inputs (Amazon):
  - Local COGS: cogs/knc/{geo}_amazon_cogs.parquet
  - Shipping queue: Azure sanity_data/shipping_queue/{GEO}_shipping_queue.parquet
    (fallback: sanity_data/KNC/shipping_queue/{GEO}_amazon_shipping_queue.parquet)
  - Inventory: Azure sanity_data/inventory/overall_inventory_database.parquet
    (fallback: sanity_data/KNC/inventory_database/{GEO}_amazon_inventory_database.parquet)
  - Orders: Azure sanity_data/orders/overall_orders_database.parquet
    (fallback: sanity_data/KNC/orders/{GEO}_amazon_orders_database.parquet)

Outputs:
  - Local: sanity_data/KNC/replenished_inventory/{GEO}_replenished_inventory_tracker.parquet|.csv
  - Azure: thrive-client-kinetica /
      sanity_data/datahive/{GEO}_replenished_inventory_tracker.parquet

Connection string comes from .env (AZURE_STORAGE_CONNECTION_STRING). Do not hardcode keys.

Style: step-by-step prints (>>> STEP). Notebook formulas preserved.

Run:
    python report_script/requirement_specific/replenished_inventory_qty.py
    python report_script/requirement_specific/replenished_inventory_qty.py --geos UK,DE,AE
    python report_script/requirement_specific/replenished_inventory_qty.py --no-azure
"""

from __future__ import annotations

import argparse
import io
import sys
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Dict, List, Optional, Sequence

import numpy as np
import pandas as pd

_PROJECT_ROOT = Path(__file__).resolve().parents[2]
if str(_PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(_PROJECT_ROOT))

from config_manager import cogs_local, layouts, paths as cfg_paths
from config_manager.report_helpers import print_script_completed
from report_script.amazon_reports.azure_parquet_upload import azure_connection_string
from report_script.amazon_reports.run_logs import ReportRunLog


# =============================================================================
# Run knobs
# =============================================================================

CLIENT = "KNC"
PROCESS_GEOS: Optional[List[str]] = None
SAVE_OUTPUT = True
UPLOAD_TO_AZURE = True
MAX_WORKERS = 4

AZURE_CONTAINER = "thrive-client-kinetica"
AZURE_BLOB_FOLDER = "sanity_data/datahive/replenished_inventory"
OUTPUT_SUBDIR = "replenished_inventory"
FILE_STEM = "replenished_inventory_tracker"

LEAD_TIME_DAYS = 14
TARGET_DOS = 60

INVENTORY_BLOB = "sanity_data/inventory/overall_inventory_database.parquet"
ORDERS_BLOB = "sanity_data/orders/overall_orders_database.parquet"

COGS_COLS = [
    "sku",
    "asin",
    "country",
    "channel",
    "amazon_selling_price",
    "case_value",
    "units_per_pallet",
]
SHIPPING_COLS = [
    "shipment_id",
    "shipment_status",
    "receiving_date",
    "sku",
    "total_received_quantity",
    "platform",
    "country",
]
INVENTORY_COLS = [
    "date",
    "sku",
    "asin",
    "product_category",
    "afn_fulfillable_quantity",
    "fc_transfer",
    "amazon_reserved",
    "country",
    "geography",
    "platform",
]
ORDERS_COLS = [
    "year_month",
    "purchase_date",
    "sku",
    "quantity",
    "country",
    "geography",
    "platform",
]

PREFERRED_COLS = [
    "country",
    "platform",
    "client",
    "date",
    "product_category",
    "asin",
    "sku",
    "amazon_selling_price",
    "afn_fulfillable_quantity",
    "fc_transfer",
    "amazon_reserved",
    "amazon_sellable",
    "dos",
    "stock_status",
    "total_received_quantity",
    "total_receiving_qty",
    "qty_sold_7days",
    "qty_sold_14days",
    "qty_sold_30days",
    "daily_run_rate_7days",
    "daily_run_rate_14days",
    "daily_run_rate_30days",
    "WARR",
    "sellable_with_inbound",
    "lead_time_adjusted_inventory",
    "lead_time_adjusted_dos",
    "estimated_shipment_qty",
    "case_value",
    "units_per_pallet",
]

COUNTRY_ALIASES = {
    "UK": {"UK", "GB", "UNITED KINGDOM"},
    "DE": {"DE", "GERMANY"},
    "AE": {"AE", "UAE", "UNITED ARAB EMIRATES"},
    "IE": {"IE", "IRELAND"},
}


# =============================================================================
# Geography
# =============================================================================

def amazon_geos(geos: Optional[Sequence[str]] = None) -> List[str]:
    """KNC Amazon geos from geography.yaml. Shopify-only geos (IE) are skipped."""
    allowed = layouts.geos_with_channel(CLIENT, "amazon")
    if geos:
        wanted = [str(g).strip().upper() for g in geos if str(g).strip()]
        selected = [g for g in wanted if g in allowed]
        skipped = [g for g in wanted if g not in allowed]
        if skipped:
            print(
                f"[WARN] [{CLIENT}] geos without Amazon channel skipped: "
                f"{', '.join(skipped)}"
            )
        return selected or allowed
    return allowed


def output_dir() -> Path:
    return cfg_paths.sanity_data_root() / CLIENT / OUTPUT_SUBDIR


def azure_blob_name(geo: str) -> str:
    """sanity_data/datahive/{GEO}_replenished_inventory_tracker.parquet"""
    return f"{AZURE_BLOB_FOLDER}/{str(geo).strip().upper()}_{FILE_STEM}.parquet"


# =============================================================================
# IO
# =============================================================================

def _existing_columns(path: Path) -> List[str]:
    import pyarrow.parquet as pq

    return list(pq.ParquetFile(path).schema_arrow.names)


def read_parquet_columns(source, columns: Sequence[str]) -> pd.DataFrame:
    """Read a local path or bytes-like parquet, keeping only columns that exist."""
    if isinstance(source, (bytes, bytearray)):
        source = io.BytesIO(source)
    if isinstance(source, Path):
        available = set(_existing_columns(source))
        keep = [c for c in columns if c in available]
        if not keep:
            return pd.DataFrame()
        return pd.read_parquet(source, columns=keep)
    frame = pd.read_parquet(source)
    keep = [c for c in columns if c in frame.columns]
    if not keep:
        return pd.DataFrame()
    return frame.loc[:, keep].copy()


_AZURE_CACHE: Dict[str, pd.DataFrame] = {}
_AZURE_LOCKS: Dict[str, threading.Lock] = {}
_AZURE_LOCKS_GUARD = threading.Lock()


def _azure_blob_lock(blob_name: str) -> threading.Lock:
    with _AZURE_LOCKS_GUARD:
        lock = _AZURE_LOCKS.get(blob_name)
        if lock is None:
            lock = threading.Lock()
            _AZURE_LOCKS[blob_name] = lock
        return lock


def download_azure_parquet(blob_name: str, columns: Sequence[str]) -> pd.DataFrame:
    """Download one parquet from thrive-client-kinetica. Cached so parallel geos share it."""
    lock = _azure_blob_lock(blob_name)
    with lock:
        cached = _AZURE_CACHE.get(blob_name)
        if cached is not None:
            print(f"  [azure] cache hit {blob_name} ({len(cached):,} rows)")
            return cached.copy()

        conn = azure_connection_string()
        if not conn:
            print(f"  [azure] no connection string; skip {blob_name}")
            frame = pd.DataFrame()
            _AZURE_CACHE[blob_name] = frame
            return frame.copy()
        from azure.storage.blob import BlobServiceClient

        print(f"  [azure] read {AZURE_CONTAINER}/{blob_name}")
        try:
            client = BlobServiceClient.from_connection_string(conn)
            blob = client.get_blob_client(container=AZURE_CONTAINER, blob=blob_name)
            raw = blob.download_blob().readall()
        except Exception as exc:  # noqa: BLE001
            print(f"  [azure] {blob_name} unavailable: {type(exc).__name__}: {exc}")
            frame = pd.DataFrame()
            _AZURE_CACHE[blob_name] = frame
            return frame.copy()
        if not raw:
            print(f"  [azure] {blob_name} is empty")
            frame = pd.DataFrame()
            _AZURE_CACHE[blob_name] = frame
            return frame.copy()
        frame = read_parquet_columns(raw, columns)
        print(f"  [azure] {blob_name} -> {len(frame):,} rows")
        _AZURE_CACHE[blob_name] = frame
        return frame.copy()


def _country_series(df: pd.DataFrame) -> pd.Series:
    if "country" in df.columns:
        return df["country"].astype(str).str.strip().str.upper()
    if "geography" in df.columns:
        return df["geography"].astype(str).str.strip().str.upper()
    return pd.Series("", index=df.index)


def _filter_geo(df: pd.DataFrame, geo: str) -> pd.DataFrame:
    if df.empty:
        return df
    aliases = COUNTRY_ALIASES.get(geo.upper(), {geo.upper()})
    country = _country_series(df)
    out = df.loc[country.isin(aliases)].copy()
    out["country"] = geo.upper()
    if "platform" in out.columns:
        plat = out["platform"].astype(str).str.strip().str.lower()
        out = out.loc[plat.isin({"amazon", "nan", "none", ""}) | plat.isna()].copy()
    out["platform"] = "amazon"
    return out


def load_cogs(geo: str) -> pd.DataFrame:
    print(f"\n>>> STEP: [{geo}] load Amazon COGS")
    frame = cogs_local.load_cogs_frames(
        CLIENT,
        geos=[geo],
        channel="amazon",
        columns=COGS_COLS,
    )
    if frame.empty:
        print(f"  [{geo}] COGS empty")
        return frame
    frame = frame.rename(columns={"channel": "platform"})
    frame["country"] = geo.upper()
    frame["platform"] = "amazon"
    frame["sku"] = frame["sku"].astype(str).str.strip()
    if "asin" in frame.columns:
        frame["asin"] = frame["asin"].astype(str).str.strip()
    print(f"  [{geo}] COGS rows={len(frame):,}")
    return frame


def load_shipping(geo: str) -> pd.DataFrame:
    print(f"\n>>> STEP: [{geo}] load shipping queue (Receiving only)")
    blob = f"sanity_data/shipping_queue/{geo.upper()}_shipping_queue.parquet"
    frame = download_azure_parquet(blob, SHIPPING_COLS)
    if frame.empty:
        local = (
            cfg_paths.sanity_data_root()
            / CLIENT
            / "shipping_queue"
            / f"{geo.upper()}_amazon_shipping_queue.parquet"
        )
        print(f"  [{geo}] local shipping fallback -> {local.name}")
        if local.is_file():
            frame = read_parquet_columns(local, SHIPPING_COLS)
    if frame.empty:
        print(f"  [{geo}] shipping queue empty")
        return frame
    frame = _filter_geo(frame, geo)
    if "shipment_status" in frame.columns:
        status = frame["shipment_status"].astype(str).str.strip().str.lower()
        frame = frame.loc[status.eq("receiving")].copy()
    print(f"  [{geo}] Receiving rows={len(frame):,}")
    return frame


def pivot_shipping(shipping: pd.DataFrame, geo: str) -> pd.DataFrame:
    """
    Received qty pivoted by this geo's own receiving dates.

    Date columns are not shared across geos. If this geo has no receiving_date
    values, return an empty frame so the caller can set total_received_quantity
    to 0 on every SKU instead of writing blank date columns.
    """
    if shipping.empty or "sku" not in shipping.columns or "receiving_date" not in shipping.columns:
        print(f"  [{geo}] no receiving_date rows — total_received_quantity will be 0")
        return pd.DataFrame()

    work = shipping.copy()
    work["receiving_date"] = pd.to_datetime(work["receiving_date"], errors="coerce")
    work = work.dropna(subset=["receiving_date", "sku"])
    if work.empty:
        print(f"  [{geo}] receiving_date is blank — total_received_quantity will be 0")
        return pd.DataFrame()

    work["receiving_date"] = work["receiving_date"].dt.strftime("%Y-%m-%d")
    work["total_received_quantity"] = pd.to_numeric(
        work["total_received_quantity"], errors="coerce"
    ).fillna(0)
    work["sku"] = work["sku"].astype(str).str.strip()
    pivoted = pd.pivot_table(
        work,
        index=["sku", "country", "platform"],
        columns="receiving_date",
        values="total_received_quantity",
        aggfunc="sum",
        fill_value=0,
    ).reset_index()
    pivoted.columns.name = None
    id_cols = {"sku", "country", "platform"}
    date_cols = [c for c in pivoted.columns if c not in id_cols]
    pivoted["total_received_quantity"] = (
        pivoted[date_cols].sum(axis=1) if date_cols else 0
    )
    # Keep the notebook name used by sellable_with_inbound.
    pivoted["total_receiving_qty"] = pivoted["total_received_quantity"]
    pivoted["country"] = geo.upper()
    pivoted["platform"] = "amazon"
    front = ["sku", "country", "platform", "total_received_quantity", "total_receiving_qty"]
    pivoted = pivoted.loc[:, front + date_cols]
    print(
        f"  [{geo}] shipping pivot rows={len(pivoted):,} "
        f"receiving dates={date_cols or ['(none)']}"
    )
    return pivoted


def load_inventory(geo: str) -> pd.DataFrame:
    print(f"\n>>> STEP: [{geo}] load inventory")
    frame = download_azure_parquet(INVENTORY_BLOB, INVENTORY_COLS)
    if frame.empty:
        local = (
            cfg_paths.sanity_data_root()
            / CLIENT
            / "inventory_database"
            / f"{geo.upper()}_amazon_inventory_database.parquet"
        )
        print(f"  [{geo}] local inventory fallback -> {local.name}")
        if local.is_file():
            frame = read_parquet_columns(local, INVENTORY_COLS)
    if frame.empty:
        print(f"  [{geo}] inventory empty")
        return frame
    frame = _filter_geo(frame, geo)
    if "fc_transfer" not in frame.columns and "afn_fc_transfer_quantity" in frame.columns:
        frame["fc_transfer"] = frame["afn_fc_transfer_quantity"]
    if "amazon_reserved" not in frame.columns and "afn_reserved_quantity" in frame.columns:
        frame["amazon_reserved"] = frame["afn_reserved_quantity"]
    for col in ("afn_fulfillable_quantity", "fc_transfer", "amazon_reserved"):
        if col not in frame.columns:
            frame[col] = 0
        frame[col] = pd.to_numeric(frame[col], errors="coerce").fillna(0)
    if "date" in frame.columns:
        frame["date"] = pd.to_datetime(frame["date"], errors="coerce")
        latest = frame["date"].max()
        frame = frame.loc[frame["date"].eq(latest)].copy()
        print(f"  [{geo}] inventory snapshot date={latest} rows={len(frame):,}")
    frame["sku"] = frame["sku"].astype(str).str.strip()
    if "asin" not in frame.columns:
        frame["asin"] = ""
    if "product_category" not in frame.columns:
        frame["product_category"] = ""
    return frame


def load_rolling_sales(geo: str) -> pd.DataFrame:
    print(f"\n>>> STEP: [{geo}] load orders (current + previous month, rolling 7/14/30)")
    frame = download_azure_parquet(ORDERS_BLOB, ORDERS_COLS)
    if frame.empty:
        local = (
            cfg_paths.sanity_data_root()
            / CLIENT
            / "orders"
            / f"{geo.upper()}_amazon_orders_database.parquet"
        )
        print(f"  [{geo}] local orders fallback -> {local.name}")
        if local.is_file():
            frame = read_parquet_columns(local, ORDERS_COLS)
    empty = pd.DataFrame(
        columns=[
            "sku",
            "country",
            "platform",
            "qty_sold_7days",
            "qty_sold_14days",
            "qty_sold_30days",
        ]
    )
    if frame.empty:
        print(f"  [{geo}] orders empty")
        return empty

    frame = _filter_geo(frame, geo)
    if "year_month" in frame.columns:
        current_month = pd.Timestamp.today().strftime("%Y-%m")
        last_month = (pd.Timestamp.today() - pd.DateOffset(months=1)).strftime("%Y-%m")
        ym = frame["year_month"].astype(str).str.slice(0, 7)
        frame = frame.loc[ym.isin([last_month, current_month])].copy()
        print(f"  [{geo}] months {last_month}, {current_month} -> {len(frame):,} rows")
    if frame.empty or "purchase_date" not in frame.columns:
        return empty

    frame["purchase_date"] = pd.to_datetime(frame["purchase_date"], errors="coerce")
    frame["quantity"] = pd.to_numeric(frame["quantity"], errors="coerce").fillna(0)
    frame = frame.dropna(subset=["purchase_date"])
    if frame.empty:
        return empty

    reference_date = frame["purchase_date"].max()
    last_7 = reference_date - pd.Timedelta(days=7)
    last_14 = reference_date - pd.Timedelta(days=14)
    last_30 = reference_date - pd.Timedelta(days=30)
    frame["qty_7days"] = frame["quantity"].where(
        frame["purchase_date"].between(last_7, reference_date), 0
    )
    frame["qty_14days"] = frame["quantity"].where(
        frame["purchase_date"].between(last_14, reference_date), 0
    )
    frame["qty_30days"] = frame["quantity"].where(
        frame["purchase_date"].between(last_30, reference_date), 0
    )
    frame["sku"] = frame["sku"].astype(str).str.strip()
    rolling = (
        frame.groupby(["sku", "country", "platform"], as_index=False)
        .agg(
            qty_sold_7days=("qty_7days", "sum"),
            qty_sold_14days=("qty_14days", "sum"),
            qty_sold_30days=("qty_30days", "sum"),
        )
    )
    print(
        f"  [{geo}] reference={reference_date.date()} "
        f"7d from {last_7.date()} 14d from {last_14.date()} 30d from {last_30.date()} "
        f"sku rows={len(rolling):,}"
    )
    return rolling


# =============================================================================
# Transform (notebook cells)
# =============================================================================

def _fill_numeric(df: pd.DataFrame) -> pd.DataFrame:
    out = df.copy()
    for col in out.columns:
        if pd.api.types.is_numeric_dtype(out[col]):
            out[col] = out[col].fillna(0)
    return out


def build_geography_tracker(geo: str) -> pd.DataFrame:
    """One geography: inventory x rolling sales x COGS x receiving shipments."""
    inventory = load_inventory(geo)
    if inventory.empty:
        print(f"[{CLIENT}] [{geo}] skip — inventory is required and empty")
        return pd.DataFrame()

    sales = load_rolling_sales(geo)
    cogs = load_cogs(geo)
    shipping = pivot_shipping(load_shipping(geo), geo)

    print(f"\n>>> STEP: [{geo}] merge inventory x rolling sales")
    main = pd.merge(
        inventory,
        sales,
        on=["sku", "country", "platform"],
        how="left",
    )
    main = _fill_numeric(main)
    main["amazon_sellable"] = (
        main["afn_fulfillable_quantity"] + main["amazon_reserved"] + main["fc_transfer"]
    )

    print(f">>> STEP: [{geo}] merge COGS")
    if not cogs.empty:
        join_keys = ["sku", "country", "platform"]
        if (
            "asin" in main.columns
            and "asin" in cogs.columns
            and main["asin"].astype(str).str.strip().ne("").any()
        ):
            join_keys = ["sku", "asin", "country", "platform"]
        cogs_keep = [
            c
            for c in (
                *join_keys,
                "amazon_selling_price",
                "case_value",
                "units_per_pallet",
            )
            if c in cogs.columns
        ]
        main = pd.merge(main, cogs.loc[:, cogs_keep], on=join_keys, how="left")
        main = _fill_numeric(main)
    for col in ("amazon_selling_price", "case_value", "units_per_pallet"):
        if col not in main.columns:
            main[col] = 0

    print(f">>> STEP: [{geo}] daily run rate / DOS / stock status")
    for col in ("qty_sold_7days", "qty_sold_14days", "qty_sold_30days"):
        if col not in main.columns:
            main[col] = 0
    main["daily_run_rate_7days"] = main["qty_sold_7days"] / 7
    main["daily_run_rate_14days"] = main["qty_sold_14days"] / 14
    main["daily_run_rate_30days"] = main["qty_sold_30days"] / 30
    main["WARR"] = (
        main["daily_run_rate_7days"]
        + main["daily_run_rate_14days"]
        + main["daily_run_rate_30days"]
    ) / 3
    main["dos"] = np.where(
        (main["WARR"] == 0) | (main["amazon_sellable"] == 0),
        0,
        main["amazon_sellable"] / main["WARR"],
    )
    main["stock_status"] = np.where(
        main["dos"] <= 30,
        "Understock",
        np.where(main["dos"] > 60, "Overstock", "Healthy"),
    )

    print(f">>> STEP: [{geo}] merge receiving shipments")
    if shipping.empty:
        # No receiving dates for this geo: keep a real 0 column, not a blank date col.
        main["total_received_quantity"] = 0
        main["total_receiving_qty"] = 0
        print(f"  [{geo}] total_received_quantity filled with 0 ({len(main):,} rows)")
    else:
        main = pd.merge(
            main,
            shipping,
            on=["sku", "country", "platform"],
            how="left",
        )
        main["total_received_quantity"] = pd.to_numeric(
            main["total_received_quantity"], errors="coerce"
        ).fillna(0)
        main["total_receiving_qty"] = main["total_received_quantity"]
        for col in main.columns:
            if isinstance(col, str) and len(col) == 10 and col[4] == "-" and col[7] == "-":
                main[col] = pd.to_numeric(main[col], errors="coerce").fillna(0)

    print(f">>> STEP: [{geo}] lead-time DOS and estimated shipment qty")
    main["total_receiving_qty"] = pd.to_numeric(
        main["total_receiving_qty"], errors="coerce"
    ).fillna(0)
    main["amazon_sellable"] = pd.to_numeric(
        main["amazon_sellable"], errors="coerce"
    ).fillna(0)
    main["sellable_with_inbound"] = main["total_receiving_qty"] + main["amazon_sellable"]

    # Calculate lead time adjusted inventory
    main["lead_time_adjusted_inventory"] = np.where(
        main["sellable_with_inbound"] == 0,
        0,
        main["sellable_with_inbound"] - (LEAD_TIME_DAYS * main["daily_run_rate_30days"]),
    )

    # Divide numpy arrays. np.divide on a Series still divides by 0 and raises
    # when any SKU has daily_run_rate_30days == 0 (DE / AE).
    rate_30 = (
        pd.to_numeric(main["daily_run_rate_30days"], errors="coerce")
        .fillna(0)
        .to_numpy(dtype=float)
    )
    adjusted = (
        pd.to_numeric(main["lead_time_adjusted_inventory"], errors="coerce")
        .fillna(0)
        .to_numpy(dtype=float)
    )
    lead_dos = np.zeros(len(main), dtype=float)
    np.divide(adjusted, rate_30, out=lead_dos, where=rate_30 != 0)
    main["lead_time_adjusted_dos"] = lead_dos
    
    # Calculate estimated shipment qty
    main["estimated_shipment_qty"] = (
        (TARGET_DOS - main["lead_time_adjusted_dos"]) * main["daily_run_rate_30days"]
    ).clip(lower=0)

    main["country"] = geo.upper()
    main["platform"] = "amazon"
    main["client"] = CLIENT

    date_cols = [
        c
        for c in main.columns
        if isinstance(c, str) and len(c) == 10 and c[4] == "-" and c[7] == "-"
    ]
    preferred = [c for c in PREFERRED_COLS if c in main.columns]
    other = [
        c
        for c in main.columns
        if c not in preferred and c not in date_cols
    ]
    main = main.loc[:, preferred + other + date_cols]
    print(f"[{CLIENT}] [{geo}] tracker rows={len(main):,} cols={len(main.columns)}")
    return main.reset_index(drop=True)


# =============================================================================
# Save / upload
# =============================================================================

def save_geo_frame(df: pd.DataFrame, folder: Path, geo: str) -> List[Path]:
    """Write one geo as-is so its receiving-date columns are not mixed with other geos."""
    if df.empty:
        print(f"  [{geo}] nothing to save")
        return []
    folder.mkdir(parents=True, exist_ok=True)
    code = str(geo).upper()
    parquet_path = folder / f"{code}_{FILE_STEM}.parquet"
    csv_path = folder / f"{code}_{FILE_STEM}.csv"
    df.to_parquet(parquet_path, index=False)
    saved = [parquet_path]
    try:
        df.to_csv(csv_path, index=False)
        saved.append(csv_path)
        print(f"  [{code}] {len(df):,} rows -> {parquet_path.name}, {csv_path.name}")
    except PermissionError:
        print(
            f"  [{code}] {len(df):,} rows -> {parquet_path.name}; "
            f"csv locked, close {csv_path.name} and rerun to refresh it"
        )
    return saved


def upload_trackers(parquet_paths: Sequence[Path]) -> List[str]:
    conn = azure_connection_string()
    if not conn:
        print("[azure] Skipped upload: missing AZURE_STORAGE_CONNECTION_STRING")
        return []
    from azure.storage.blob import BlobServiceClient, ContentSettings

    client = BlobServiceClient.from_connection_string(conn)
    container = client.get_container_client(AZURE_CONTAINER)
    uploaded: List[str] = []
    print(f"\n>>> STEP: upload parquet -> {AZURE_CONTAINER}/{AZURE_BLOB_FOLDER}/")
    for path in parquet_paths:
        path = Path(path)
        if path.suffix.lower() != ".parquet" or not path.is_file():
            continue
        geo = path.name.split("_", 1)[0].upper()
        blob_name = azure_blob_name(geo)
        with path.open("rb") as handle:
            container.get_blob_client(blob_name).upload_blob(
                handle,
                overwrite=True,
                content_settings=ContentSettings(content_type="application/octet-stream"),
            )
        uploaded.append(f"{AZURE_CONTAINER}/{blob_name}")
        print(f"  [ok] {path.name} -> {AZURE_CONTAINER}/{blob_name}")
    return uploaded


# =============================================================================
# Build / CLI
# =============================================================================

def build_replenished_inventory(
    *,
    geos: Optional[Sequence[str]] = None,
    save_output: bool = SAVE_OUTPUT,
    upload_to_azure: bool = UPLOAD_TO_AZURE,
) -> pd.DataFrame:
    selected = amazon_geos(PROCESS_GEOS if geos is None else geos)
    folder = output_dir()
    print("=" * 60)
    print(f"Client : {CLIENT}")
    print(f"Script : {Path(__file__).resolve()}")
    print(f"Geos   : {selected}")
    print(f"Output : {folder}")
    print(f"Azure  : {AZURE_CONTAINER}/{AZURE_BLOB_FOLDER}/{{GEO}}_{FILE_STEM}.parquet")
    print(f"Upload : {upload_to_azure}")
    print("=" * 60)

    by_geo: Dict[str, pd.DataFrame] = {}
    master = pd.DataFrame()
    run_log = ReportRunLog(CLIENT, "replenished_inventory")
    workers = max(1, min(MAX_WORKERS, len(selected)))
    print(f"\n>>> STEP: process {len(selected)} geos in parallel (workers={workers})")
    try:
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futures = {
                pool.submit(build_geography_tracker, geo): geo for geo in selected
            }
            for fut in as_completed(futures):
                geo = futures[fut]
                try:
                    tracker = fut.result()
                    by_geo[geo] = tracker
                    run_log.append(f"[{CLIENT}] [{geo}] rows={len(tracker):,}")
                except Exception as exc:  # noqa: BLE001
                    print(f"[{CLIENT}] [{geo}] ERROR: {exc}")
                    run_log.append(f"[{CLIENT}] [{geo}] ERROR: {exc}")
                    by_geo[geo] = pd.DataFrame()

        frames = [by_geo[geo] for geo in selected if geo in by_geo and not by_geo[geo].empty]
        # Returned frame is for the console only. Files are saved per geo so
        # receiving-date columns stay specific to that geography.
        master = (
            pd.concat(frames, ignore_index=True, sort=False) if frames else pd.DataFrame()
        )
        print(
            f"\n[{CLIENT}] combined replenished inventory "
            f"geos_ok={len(frames)}/{len(selected)} rows={len(master):,}"
        )
        run_log.append(
            f"[{CLIENT}] combined geos_ok={len(frames)}/{len(selected)} rows={len(master):,}"
        )
        if save_output:
            print(f"\n>>> STEP: save local replenished inventory -> {folder}")
            saved: List[Path] = []
            for geo in selected:
                frame = by_geo.get(geo)
                if frame is None or frame.empty:
                    continue
                saved.extend(save_geo_frame(frame, folder, geo))
            if upload_to_azure and saved:
                upload_trackers(saved)
    finally:
        run_log.flush()

    print("-" * 60)
    print(f"Done. Master shape: {master.shape}")
    return master


def parse_args(argv: Optional[Sequence[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="KNC Amazon replenished inventory tracker (per geography)"
    )
    parser.add_argument("--geos", default=None, help="Comma-separated geo codes (UK,DE,AE)")
    parser.add_argument("--no-save", action="store_true")
    parser.add_argument("--no-azure", action="store_true", help="Skip Azure upload")
    return parser.parse_args(argv)


def main(argv: Optional[Sequence[str]] = None) -> pd.DataFrame:
    args = parse_args(argv)
    geos = (
        [g.strip() for g in str(args.geos).split(",") if g.strip()]
        if args.geos
        else None
    )
    master = build_replenished_inventory(
        geos=geos if geos else PROCESS_GEOS,
        save_output=not args.no_save,
        upload_to_azure=UPLOAD_TO_AZURE and not args.no_azure,
    )
    if not master.empty:
        print(master.shape)
        print(master.head())
        print(master.columns.tolist())
    return master


def run(
    *,
    client: str = CLIENT,
    geos: Optional[Sequence[str]] = None,
    **_kwargs,
) -> pd.DataFrame:
    """Pipeline entrypoint. Client is KNC; other clients are ignored."""
    key = str(client or CLIENT).strip().upper()
    if key != CLIENT:
        print(f"[WARN] replenished inventory is KNC-only; ignoring client={key}")
    argv: List[str] = []
    if geos:
        argv.extend(["--geos", ",".join(str(g) for g in geos)])
    return main(argv)


if __name__ == "__main__":
    main()
    print_script_completed("replenished_inventory_qty")
