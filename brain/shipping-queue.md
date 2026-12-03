# Shipping Queue (ESH + KNC)

## Script
- **Preferred:** `report_script/shipping_queue/shipping_queue_report.py`
- Stage: `shipping_queue` (`report.yaml` + `STAGE_PATHS`)
- Report code: `shipping_queue_report` (clients: ESH, KNC)
- Legacy wrappers (disabled in YAML): `esh_shipping_queue.py`, `knc_shipping_queue.py`

## Latest shipment status
When the same `shipment_id` appears with multiple statuses (e.g. Shipped + Closed),
`keep_latest_shipment_status()` keeps the **most advanced lifecycle status**:
WORKING → READY_TO_SHIP → SHIPPED → IN_TRANSIT → CHECKED_IN → RECEIVING → **CLOSED**.
CANCELLED/DELETED are priority 0 (do not override an in-progress/completed status).
Equal priority → newest of closed/receiving/shipped/creating date. All SKU rows of the
winning status are retained (no quantity aggregation).

## Geos
- Pipeline/CLI `geos=` / `--geos` / `--countries` (no `.env` `cogs_sheet_*`)
- Fallback when ALL: amazon geos from `geography.yaml` via `layouts.cogs_sheets_for`

## SKU / COGS
- ESH: `esh_sku_cleaning` (same as orders)
- KNC: `knc_sku_cleaning` (same as orders; AE may use `sku_source_by_geo`)
- Keep merchant SKU when cleaner yields null (shipment lines retained)

## IO
- **Raw in:** `CONTAINER_NAME_{ESH|KNC}_RAW` (fallback `CONTAINER_NAME_{ESH|KNC}`)
  → `data_dump/shipping_queue/amazon/YYYY/MM/DD/{cc}_shipments_summary.{json|csv|parquet}`
- **Local:** `sanity_data/{CLIENT}/shipping_queue/{GEO}_amazon_shipping_queue.csv|.parquet`
- **Azure out:**
  - ESH container `thrive-client-ecosoulhome`
  - KNC container `thrive-client-kinetica`
  - blob `sanity_data/shipping_queue/{GEO}_shipping_queue.parquet` (CSV uses the same stem)
  - local files stay `{GEO}_amazon_shipping_queue.*`

## Run
```bash
python report_script/shipping_queue/shipping_queue_report.py --client ESH --geos US,AE
python report_script/shipping_queue/shipping_queue_report.py --client KNC --geos UK,DE
# pipeline: run(client='ESH', geos=['US'])  # executor runs each selected client
```
