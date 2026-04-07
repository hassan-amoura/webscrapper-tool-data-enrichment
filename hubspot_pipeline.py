"""
HubSpot CSV enrichment: resolve website per row, scrape once per domain (cache),
merge structured results, export import-ready CSV.

For Streamlit / programmatic use, call :func:`process_hubspot_enrichment` with a DataFrame.
"""

from __future__ import annotations

import io
import logging
import re
from typing import Any, Callable, Dict, List, Optional, Tuple, Union

import pandas as pd

from hubspot_config import OVERWRITE_MAIN_CONTACT_FIELDS
from scraper import _site_hostname, normalize_url
from site_enrichment import scrape_site_best_contact

logger = logging.getLogger(__name__)

# Column name hints (lowercased, compared flexibly)
WEBSITE_COLUMN_HINTS = (
    "website",
    "company website",
    "web site",
    "url",
    "company url",
)
DOMAIN_COLUMN_HINTS = (
    "company domain",
    "domain",
    "company domain name",
    "email domain",
)
ASSOCIATED_COMPANY_HINTS = (
    "associated company",
    "parent company",
)

RECORD_ID_HINTS = ("record id", "hs_object_id", "id")

EMAIL_COL_HINTS = ("email", "email address")
PHONE_COL_HINTS = ("phone", "phone number", "mobile phone")


def _norm_header(h: str) -> str:
    return h.strip().lower().replace("_", " ")


def _find_column(df: pd.DataFrame, hints: Tuple[str, ...]) -> Optional[str]:
    return _find_column_in_list(list(df.columns), hints)


def _find_column_in_list(columns: List[str], hints: Tuple[str, ...]) -> Optional[str]:
    for col in columns:
        n = _norm_header(str(col))
        for h in hints:
            if n == h or h in n:
                return col
    return None


def _has_website_or_domain_columns(columns: List[str]) -> bool:
    """True if the export has at least one column we can use to resolve URLs."""
    if _find_column_in_list(columns, WEBSITE_COLUMN_HINTS):
        return True
    if _find_column_in_list(columns, DOMAIN_COLUMN_HINTS):
        return True
    for c in columns:
        n = _norm_header(c)
        if any(h in n for h in ASSOCIATED_COMPANY_HINTS):
            return True
    return False


def validate_hubspot_export(df: pd.DataFrame) -> None:
    """
    Validate a HubSpot export before enrichment.
    Raises ValueError with a user-facing message on failure.
    """
    if df is None or len(df) == 0:
        raise ValueError("The CSV has no data rows. Export contacts from HubSpot and try again.")

    if _find_column(df, RECORD_ID_HINTS) is None:
        raise ValueError(
            'Missing "Record ID" (or equivalent ID) column. '
            "Include Record ID in your HubSpot export so imports can match existing contacts."
        )

    if not _has_website_or_domain_columns(list(df.columns)):
        raise ValueError(
            "No website or domain column found. Your export should include at least one of: "
            "Website, Company Domain, or Associated Company (with a domain)."
        )


def _looks_like_url_or_domain(text: str) -> bool:
    t = text.strip()
    if not t or " " in t and "@" not in t and "." not in t.split()[0]:
        return False
    if t.startswith("http://") or t.startswith("https://"):
        return True
    if "@" in t:
        return False
    if "." in t and len(t) < 256 and not t.startswith("."):
        parts = t.split(".")
        if len(parts) >= 2 and len(parts[-1]) >= 2:
            return True
    return False


_DOMAIN_FINDER = re.compile(
    r"\b([a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?"
    r"(?:\.[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?)+)\b"
)


def _extract_domain_from_text(text: str) -> Optional[str]:
    if not text or not isinstance(text, str):
        return None
    candidates: List[str] = []
    for m in _DOMAIN_FINDER.finditer(text):
        g = m.group(1).lower()
        if "." in g and not g.endswith("."):
            candidates.append(g)
    if not candidates:
        return None
    candidates.sort(key=len, reverse=True)
    return candidates[0]


def resolve_row_website(row: pd.Series, df_columns: List[str]) -> Tuple[Optional[str], str]:
    col_map = {c: str(row.get(c, "") or "").strip() for c in df_columns}

    wcol = _find_column_in_list(df_columns, WEBSITE_COLUMN_HINTS)
    if wcol and col_map.get(wcol):
        val = col_map[wcol]
        if _looks_like_url_or_domain(val):
            if not val.startswith(("http://", "https://")):
                return normalize_url("https://" + val), f"from column {wcol}"
            return normalize_url(val), f"from column {wcol}"

    dcol = _find_column_in_list(df_columns, DOMAIN_COLUMN_HINTS)
    if dcol and col_map.get(dcol):
        val = col_map[dcol]
        dom = _extract_domain_from_text(val) or val.strip()
        if dom and "." in dom:
            return normalize_url("https://" + dom.lstrip("/")), f"from column {dcol}"

    for c in df_columns:
        n = _norm_header(c)
        if not any(h in n for h in ASSOCIATED_COMPANY_HINTS):
            continue
        val = col_map.get(c, "")
        if not val:
            continue
        dom = _extract_domain_from_text(val)
        if dom and _looks_like_url_or_domain(dom):
            return normalize_url("https://" + dom), f"inferred domain from column {c}"

    return None, "No reliable website or domain in export"


def _cache_key_for_url(url: str) -> str:
    try:
        return _site_hostname(url)
    except Exception:
        return url.lower()


def _apply_overwrite_columns(
    out_df: pd.DataFrame,
    *,
    overwrite_email: bool,
    overwrite_phone: bool,
) -> None:
    """Mutates out_df in place when overwrite flags are True."""
    if overwrite_email:
        em_col = _find_column(out_df, EMAIL_COL_HINTS)
        if em_col:
            mask = out_df["Scraped Email"].astype(str).str.strip() != ""
            out_df.loc[mask, em_col] = out_df.loc[mask, "Scraped Email"]
    if overwrite_phone:
        ph_col = _find_column(out_df, PHONE_COL_HINTS)
        if ph_col:
            mask = out_df["Scraped Phone"].astype(str).str.strip() != ""
            out_df.loc[mask, ph_col] = out_df.loc[mask, "Scraped Phone"]


def filter_review_only_rows(enriched_df: pd.DataFrame) -> pd.DataFrame:
    """
    Rows that should be reviewed manually: needs review, corporate leads, or failed scrapes.
    """
    if enriched_df.empty:
        return enriched_df.copy()

    def _truthy_needs_review(val: Any) -> bool:
        s = str(val).strip().lower()
        return s in ("true", "1", "yes")

    nr = enriched_df["Needs Review"].map(_truthy_needs_review)
    corp = enriched_df["Lead Type"].astype(str).str.strip().str.lower() == "corporate"
    failed = enriched_df["Scrape Status"].astype(str).str.strip().str.lower() == "failed"
    return enriched_df.loc[nr | corp | failed].copy()


def process_hubspot_enrichment(
    df: pd.DataFrame,
    *,
    dry_run_limit: Optional[int] = None,
    overwrite_email: bool = False,
    overwrite_phone: bool = False,
    progress_callback: Optional[Callable[[int, int], None]] = None,
) -> Tuple[Dict[str, Any], pd.DataFrame]:
    """
    Run enrichment on an in-memory DataFrame (one output row per input row).

    ``overwrite_email`` / ``overwrite_phone`` override :mod:`hubspot_config` for this run.
    """
    validate_hubspot_export(df)

    original_columns = list(df.columns)
    n = len(df)

    enrich_cols = {
        "Scraped Email": [],
        "Scraped Phone": [],
        "Scraped Source Page": [],
        "Scrape Status": [],
        "Lead Type": [],
        "Needs Review": [],
        "Scrape Notes": [],
        "All Found Emails": [],
        "All Found Phones": [],
    }

    domain_cache: Dict[str, Dict[str, Any]] = {}
    summary: Dict[str, Any] = {
        "total_rows": n,
        "franchise": 0,
        "corporate": 0,
        "review": 0,
        "failed": 0,
        "skipped_no_website": 0,
        "dry_run_skipped": 0,
        "with_scraped_email": 0,
        "with_scraped_phone": 0,
    }

    company_col = _find_column(df, ("company", "company name", "firstname"))

    for i in range(n):
        row = df.iloc[i]
        company_name = ""
        if company_col:
            company_name = str(row.get(company_col, "") or "").strip()
        if not company_name:
            company_name = f"row_{i + 2}"

        if dry_run_limit is not None and i >= dry_run_limit:
            for k in enrich_cols:
                enrich_cols[k].append("")
            enrich_cols["Scrape Status"][-1] = "dry_run_skipped"
            enrich_cols["Scrape Notes"][-1] = "Not processed (dry run limit)"
            enrich_cols["Lead Type"][-1] = "review"
            enrich_cols["Needs Review"][-1] = "True"
            summary["dry_run_skipped"] += 1
            if progress_callback:
                progress_callback(i + 1, n)
            continue

        url, resolved_note = resolve_row_website(row, original_columns)
        if not url:
            summary["skipped_no_website"] += 1
            for k in enrich_cols:
                enrich_cols[k].append("")
            enrich_cols["Scrape Status"][-1] = "skipped_no_website"
            enrich_cols["Lead Type"][-1] = "review"
            enrich_cols["Needs Review"][-1] = "True"
            enrich_cols["Scrape Notes"][-1] = resolved_note
            summary["review"] += 1
            if progress_callback:
                progress_callback(i + 1, n)
            continue

        ckey = _cache_key_for_url(url)
        if ckey in domain_cache:
            result = domain_cache[ckey]
            logger.info("Row %s: cache hit %s", i + 1, ckey)
        else:
            logger.info("Row %s: scraping %s", i + 1, url)
            try:
                result = scrape_site_best_contact(company_name, url)
            except Exception as exc:
                logger.exception("Scrape failed for %s", url)
                result = {
                    "best_email": "",
                    "best_phone": "",
                    "all_emails": [],
                    "all_phones": [],
                    "source_page": url,
                    "status": "failed",
                    "lead_type": "review",
                    "needs_review": True,
                    "notes": f"Scraper error: {exc}"[:500],
                }
            domain_cache[ckey] = result

        be = result.get("best_email", "")
        bp = result.get("best_phone", "")
        enrich_cols["Scraped Email"].append(be)
        enrich_cols["Scraped Phone"].append(bp)
        enrich_cols["Scraped Source Page"].append(result.get("source_page", ""))
        enrich_cols["Scrape Status"].append(result.get("status", ""))
        enrich_cols["Lead Type"].append(result.get("lead_type", ""))
        enrich_cols["Needs Review"].append(str(bool(result.get("needs_review", False))))
        notes = result.get("notes", "")
        if resolved_note and "from" in resolved_note:
            notes = f"{notes}; URL {resolved_note}" if notes else f"URL {resolved_note}"
        enrich_cols["Scrape Notes"].append(notes)
        enrich_cols["All Found Emails"].append("; ".join(result.get("all_emails", [])))
        enrich_cols["All Found Phones"].append("; ".join(result.get("all_phones", [])))

        lt = result.get("lead_type", "")
        if lt == "franchise":
            summary["franchise"] += 1
        elif lt == "corporate":
            summary["corporate"] += 1
        else:
            summary["review"] += 1

        st = result.get("status", "")
        if st == "failed":
            summary["failed"] += 1
        if be:
            summary["with_scraped_email"] += 1
        if bp:
            summary["with_scraped_phone"] += 1

        if progress_callback:
            progress_callback(i + 1, n)

    out_df = df.copy()
    for col, vals in enrich_cols.items():
        out_df[col] = vals

    _apply_overwrite_columns(
        out_df, overwrite_email=overwrite_email, overwrite_phone=overwrite_phone
    )

    return summary, out_df


def read_hubspot_csv(
    source: Union[str, io.BytesIO, io.StringIO],
) -> pd.DataFrame:
    """Read CSV with UTF-8 BOM support; raises ValueError on parse failure."""
    try:
        return pd.read_csv(source, dtype=str, encoding="utf-8-sig").fillna("")
    except Exception as exc:
        raise ValueError(
            f"Could not read the file as CSV. Save a .csv from HubSpot and try again. ({exc})"
        ) from exc


def process_hubspot_csv(
    input_csv: str,
    output_csv: str,
    *,
    dry_run_limit: Optional[int] = None,
    overwrite_email: Optional[bool] = None,
    overwrite_phone: Optional[bool] = None,
) -> Dict[str, Any]:
    """
    CLI-friendly: read path, write path, return summary.
    If overwrite flags are omitted, uses ``hubspot_config.OVERWRITE_MAIN_CONTACT_FIELDS`` for both.
    """
    oe = (
        overwrite_email
        if overwrite_email is not None
        else OVERWRITE_MAIN_CONTACT_FIELDS
    )
    op = (
        overwrite_phone
        if overwrite_phone is not None
        else OVERWRITE_MAIN_CONTACT_FIELDS
    )
    df = read_hubspot_csv(input_csv)
    summary, out_df = process_hubspot_enrichment(
        df,
        dry_run_limit=dry_run_limit,
        overwrite_email=oe,
        overwrite_phone=op,
    )
    out_df.to_csv(output_csv, index=False, encoding="utf-8-sig")
    logger.info("Wrote %s rows to %s", len(out_df), output_csv)
    return summary


def dataframe_to_csv_bytes(df: pd.DataFrame) -> bytes:
    """UTF-8 with BOM for Excel / HubSpot compatibility."""
    buffer = io.BytesIO()
    df.to_csv(buffer, index=False, encoding="utf-8-sig")
    return buffer.getvalue()


def print_review_summary(summary: Dict[str, Any]) -> None:
    print("\n--- Enrichment summary ---")
    print(f"Total rows:           {summary['total_rows']}")
    print(f"Lead franchise:       {summary['franchise']}")
    print(f"Lead corporate:       {summary['corporate']}")
    print(f"Lead review:          {summary['review']}")
    print(f"Failed scrapes:       {summary['failed']}")
    print(f"Skipped (no website): {summary['skipped_no_website']}")
    if summary.get("dry_run_skipped"):
        print(f"Dry-run skipped rows: {summary['dry_run_skipped']}")
    print(f"Rows w/ scraped email:{summary['with_scraped_email']}")
    print(f"Rows w/ scraped phone:{summary['with_scraped_phone']}")
    print("--------------------------\n")
