"""
Streamlit UI for HubSpot contact re-enrichment.

Non-technical users upload a HubSpot export, run the scraper, and download
import-ready CSVs without using the terminal.

Run locally:
    streamlit run app.py
"""

from __future__ import annotations

import logging
from typing import Any, Dict, Optional

import streamlit as st

from hubspot_pipeline import (
    dataframe_to_csv_bytes,
    filter_review_only_rows,
    process_hubspot_enrichment,
    read_hubspot_csv,
    validate_hubspot_export,
)

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

# --- Session state keys (persist results across reruns) ---
SS_READY = "hubspot_ready_df"
SS_REVIEW = "review_only_df"
SS_SUMMARY = "enrichment_summary"
SS_ERROR = "last_error"


def _reset_results() -> None:
    for k in (SS_READY, SS_REVIEW, SS_SUMMARY, SS_ERROR):
        st.session_state.pop(k, None)


def main() -> None:
    st.set_page_config(
        page_title="HubSpot contact enrichment",
        page_icon="📇",
        layout="wide",
    )

    st.title("HubSpot contact enrichment")
    st.markdown(
        """
        **How it works:** Upload a **HubSpot contacts CSV export** (include **Record ID** and a
        **website or domain** column). Click **Run Scrape**. Then download:

        - **hubspot_ready.csv** — full results; import this back into HubSpot to update contacts.
        - **review_only.csv** — rows that need a human look (needs review, corporate, or failed scrape).

        Original columns are preserved; enrichment fields are added on the right.
        """
    )

    uploaded = st.file_uploader("HubSpot export (.csv)", type=["csv"])

    col_a, col_b = st.columns(2)
    with col_a:
        dry_run = st.checkbox("Dry run (only process the first N rows)", value=False)
    with col_b:
        dry_n = st.number_input(
            "Dry run row count (N)",
            min_value=1,
            max_value=100_000,
            value=20,
            step=1,
            disabled=not dry_run,
        )

    st.subheader("Overwrite main HubSpot fields (optional)")
    st.caption(
        "When enabled, scraped values replace the **Email** and **Phone Number** columns "
        "for rows where a value was found. **Off by default** for safety."
    )
    oc1, oc2 = st.columns(2)
    with oc1:
        overwrite_email = st.checkbox("Overwrite main **Email** field", value=False)
    with oc2:
        overwrite_phone = st.checkbox(
            "Overwrite main **Phone Number** field", value=False
        )

    run = st.button("Run Scrape", type="primary")

    progress_placeholder = st.empty()
    status_box = st.empty()

    if run:
        _reset_results()
        if uploaded is None:
            st.error("Please upload a CSV file first.")
            return

        try:
            df = read_hubspot_csv(uploaded)
            validate_hubspot_export(df)
        except ValueError as e:
            st.session_state[SS_ERROR] = str(e)
            st.error(str(e))
            return
        except Exception as e:
            logger.exception("CSV load/validate failed")
            st.session_state[SS_ERROR] = str(e)
            st.error(f"Invalid or unreadable CSV: {e}")
            return

        def _on_progress(done: int, total: int) -> None:
            if total <= 0:
                return
            pct = min(1.0, done / total)
            progress_placeholder.progress(pct)

        try:
            status_box.info("Scraping… this may take several minutes for large files.")
            progress_placeholder.progress(0)
            summary, enriched = process_hubspot_enrichment(
                df,
                dry_run_limit=int(dry_n) if dry_run else None,
                overwrite_email=overwrite_email,
                overwrite_phone=overwrite_phone,
                progress_callback=_on_progress,
            )
            review_df = filter_review_only_rows(enriched)
            st.session_state[SS_SUMMARY] = summary
            st.session_state[SS_READY] = enriched
            st.session_state[SS_REVIEW] = review_df
            progress_placeholder.progress(1.0)
            status_box.success("Scrape finished.")
        except ValueError as e:
            st.session_state[SS_ERROR] = str(e)
            st.error(str(e))
            progress_placeholder.empty()
            status_box.empty()
            return
        except Exception as e:
            logger.exception("Enrichment failed")
            st.session_state[SS_ERROR] = str(e)
            st.error(f"Enrichment failed: {e}")
            progress_placeholder.empty()
            status_box.empty()
            return

    # --- Results (show after run or on rerun if state exists) ---
    summary: Optional[Dict[str, Any]] = st.session_state.get(SS_SUMMARY)
    ready = st.session_state.get(SS_READY)
    review = st.session_state.get(SS_REVIEW)

    if summary and ready is not None and review is not None:
        st.success(
            "**Next steps:** Import **hubspot_ready.csv** into HubSpot to update your contacts. "
            "Open **review_only.csv** in Excel or Google Sheets to manually review flagged rows "
            "before acting on them."
        )

        m1, m2, m3, m4 = st.columns(4)
        m1.metric("Total rows", summary["total_rows"])
        m2.metric("Franchise", summary["franchise"])
        m3.metric("Corporate", summary["corporate"])
        m4.metric("Review", summary["review"])

        m5, m6, m7, m8 = st.columns(4)
        m5.metric("Failed scrapes", summary["failed"])
        m6.metric("Rows w/ scraped email", summary["with_scraped_email"])
        m7.metric("Rows w/ scraped phone", summary["with_scraped_phone"])
        m8.metric(
            "Skipped / dry-run",
            summary.get("skipped_no_website", 0) + summary.get("dry_run_skipped", 0),
        )

        d1, d2 = st.columns(2)
        with d1:
            st.download_button(
                label="Download hubspot_ready.csv",
                data=dataframe_to_csv_bytes(ready),
                file_name="hubspot_ready.csv",
                mime="text/csv",
                use_container_width=True,
            )
        with d2:
            st.download_button(
                label="Download review_only.csv",
                data=dataframe_to_csv_bytes(review),
                file_name="review_only.csv",
                mime="text/csv",
                use_container_width=True,
            )

        with st.expander("Technical notes / suggested refactors"):
            st.markdown(
                """
                - **Pipeline:** `process_hubspot_enrichment()` in `hubspot_pipeline.py` is the
                  single entry point used here and keeps one row in → one row out.
                - **Review export:** `filter_review_only_rows()` centralizes the OR logic for
                  Needs Review, corporate, and failed status.
                - **Possible enhancements:** background jobs + polling for very large CSVs;
                  optional email when a batch finishes; persist corporate lists only in
                  `hubspot_config.py` (already separate).

                If enrichment fails mid-run, check **Scrape Notes** and **Scrape Status** in the
                downloaded CSV for per-row errors.
                """
            )


if __name__ == "__main__":
    main()
