#!/usr/bin/env python3
"""
Back-compat wrapper — KNC shipping queue.

Prefer the shared module:
  report_script/shipping_queue/shipping_queue_report.py
  python .../shipping_queue_report.py --client KNC

Azure output:
  container thrive-client-kinetica
  sanity_data/shipping_queue/{GEO}_shipping_queue.parquet

At the end of the run the shared report prints a boxed checklist
(previous local file vs this run) for each KNC geography.
"""

from __future__ import annotations

from typing import Optional, Sequence

from report_script.shipping_queue.shipping_queue_report import (  # noqa: F401
    CLIENT_CONFIGS,
    LOOKBACK_DAYS,
    UPLOAD_TO_AZURE,
    get_client_config,
    main as _main,
    run as _run,
)
from config_manager.report_helpers import print_script_completed

CLIENT = "KNC"


def run(*, client: str = CLIENT, **kwargs):
    """Pipeline entrypoint forced to KNC unless an explicit supported client is passed."""
    key = str(client or CLIENT).strip().upper()
    if key not in CLIENT_CONFIGS:
        key = CLIENT
    return _run(client=key, **kwargs)


def main(argv: Optional[Sequence[str]] = None):
    import sys

    args = list(argv) if argv is not None else list(sys.argv[1:])
    if "--client" not in args:
        args = ["--client", CLIENT, *args]
    return _main(args)


if __name__ == "__main__":
    main()
    print_script_completed("knc_shipping_queue")
