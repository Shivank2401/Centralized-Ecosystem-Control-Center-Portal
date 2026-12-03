# KNC replenished inventory tracker

## Module
`report_script.requirement_specific.replenished_inventory_qty`

Notebook source (UK prototype): `report_script/requirement_specific/replenished_inventory_qty.ipynb`

## Client / geos
- **KNC only**, Amazon channel geos from `geography.yaml` (UK, DE, AE).
- Shopify-only **IE** is skipped.

## Inputs
| Source | Azure (preferred) | Local fallback |
|--------|-------------------|----------------|
| COGS | — | `cogs/knc/{geo}_amazon_cogs.parquet` |
| Shipping (Receiving) | `sanity_data/shipping_queue/{GEO}_shipping_queue.parquet` | `sanity_data/KNC/shipping_queue/{GEO}_amazon_shipping_queue.parquet` |
| Inventory | `sanity_data/inventory/overall_inventory_database.parquet` | `sanity_data/KNC/inventory_database/{GEO}_amazon_inventory_database.parquet` |
| Orders | `sanity_data/orders/overall_orders_database.parquet` | `sanity_data/KNC/orders/{GEO}_amazon_orders_database.parquet` |

Container for Azure reads and the tracker upload: `thrive-client-kinetica`.
Connection string: `.env` `AZURE_STORAGE_CONNECTION_STRING` (never hardcoded).

## ETL (notebook)
Receiving qty pivoted by `receiving_date` → latest inventory snapshot × rolling 7/14/30-day sales (current + previous month) → COGS price / case / pallet → DOS, stock status, lead-time adjusted DOS (14 days), estimated shipment qty (target DOS 60).

Receiving-date columns are per geography. A geo only gets the `YYYY-MM-DD` columns that exist in its own shipping file. If that file has no `receiving_date` values, there are no date columns; `total_received_quantity` and `total_receiving_qty` are 0 on every SKU so `sellable_with_inbound` and `lead_time_adjusted_inventory` stay numeric.

Geos run in parallel (up to 4 workers). Shared overall inventory and orders blobs are downloaded once and reused. Each geo file is saved on its own so date columns are not mixed across countries.

Shopify-only IE is not an Amazon geography, so it is skipped even when named next to UK and AE.

## Outputs
- Local: `sanity_data/KNC/replenished_inventory/{GEO}_replenished_inventory_tracker.parquet|.csv`
- Azure: `thrive-client-kinetica/sanity_data/datahive/{GEO}_replenished_inventory_tracker.parquet`

## Run
```bash
python report_script/requirement_specific/replenished_inventory_qty.py --geos UK,DE,AE
python report_script/requirement_specific/replenished_inventory_qty.py --no-azure
```
