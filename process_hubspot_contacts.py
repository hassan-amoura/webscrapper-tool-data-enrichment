#!/usr/bin/env python3
"""
CLI for HubSpot contact re-enrichment from an export CSV.

Edit corporate suppression lists and overwrite behavior in hubspot_config.py:
  - CORPORATE_KNOWN_EMAILS, CORPORATE_KNOWN_PHONES, CORPORATE_KNOWN_DOMAINS
  - OVERWRITE_MAIN_CONTACT_FIELDS (copy scraped values into Email / Phone Number)

Example:
  python process_hubspot_contacts.py hubspot-export.csv enriched.csv
  python process_hubspot_contacts.py hubspot-export.csv enriched.csv --dry-run 20
"""

from __future__ import annotations

import argparse
import logging
import sys

from hubspot_config import OVERWRITE_MAIN_CONTACT_FIELDS
from hubspot_pipeline import print_review_summary, process_hubspot_csv

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger(__name__)


def main() -> int:
    p = argparse.ArgumentParser(
        description="Scrape websites from a HubSpot export and append enrichment columns."
    )
    p.add_argument("input_csv", help="Path to HubSpot contacts CSV export")
    p.add_argument("output_csv", help="Path for enriched CSV (import-ready)")
    p.add_argument(
        "--dry-run",
        type=int,
        metavar="N",
        default=None,
        help="Only scrape the first N data rows; remaining rows are marked dry_run_skipped",
    )
    args = p.parse_args()

    logger.info(
        "OVERWRITE_MAIN_CONTACT_FIELDS=%s (change in hubspot_config.py)",
        OVERWRITE_MAIN_CONTACT_FIELDS,
    )

    summary = process_hubspot_csv(
        args.input_csv,
        args.output_csv,
        dry_run_limit=args.dry_run,
    )
    print_review_summary(summary)
    return 0


if __name__ == "__main__":
    sys.exit(main())
