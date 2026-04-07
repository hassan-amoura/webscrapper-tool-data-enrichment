"""
main.py — FastAPI application.

Handles CSV upload, background scraping jobs, status polling,
and results download. Serves the single-page frontend UI.
"""

import csv
import io
import logging
import os
import threading
import uuid
from pathlib import Path
from typing import Dict

from fastapi import FastAPI, File, HTTPException, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse, StreamingResponse

from scraper import scrape_company

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger(__name__)

app = FastAPI(title="Contact Email Scraper", docs_url=None, redoc_url=None)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)

# In-memory job store.
# Structure: { job_id: { status, total, completed, current_company, results, error } }
# Suitable for a single-instance internal tool. Not persisted across restarts.
jobs: Dict[str, dict] = {}

OUTPUT_FIELDS = [
    "company_name",
    "website",
    "email",
    "phone",
    "source_page",
    "status",
    "is_franchise_direct",
    "notes",
]

# Column name aliases: keys are what users might upload, values are canonical names
COLUMN_ALIASES = {
    "company": "company_name",
    "company name": "company_name",
    "name": "company_name",
    "organization": "company_name",
    "org": "company_name",
    "url": "website",
    "domain": "website",
    "site": "website",
    "web": "website",
}


# ---------------------------------------------------------------------------
# Background job runner
# ---------------------------------------------------------------------------

def _run_job(job_id: str, companies: list[dict]) -> None:
    """Runs in a background thread. Updates jobs[job_id] as it progresses."""
    job = jobs[job_id]
    job["status"] = "running"

    for item in companies:
        company_name = item["company_name"]
        website = item["website"]
        job["current_company"] = company_name

        try:
            rows = scrape_company(company_name, website)
            job["results"].extend(rows)
            logger.info(
                f"[{job_id[:8]}] {company_name}: "
                f"{sum(1 for r in rows if r['status'] == 'found')} email(s) found"
            )
        except Exception as exc:
            logger.exception(f"[{job_id[:8]}] Unhandled error for {website}: {exc}")
            job["results"].append({
                "company_name": company_name,
                "website": website,
                "email": "",
                "phone": "",
                "source_page": website,
                "status": "error",
                "is_franchise_direct": False,
                "notes": str(exc)[:200],
            })

        job["completed"] += 1

    job["status"] = "done"
    job["current_company"] = ""
    logger.info(f"[{job_id[:8]}] Job complete. {len(job['results'])} result rows.")


# ---------------------------------------------------------------------------
# Helper: parse and normalize CSV
# ---------------------------------------------------------------------------

def _parse_csv(content: bytes) -> list[dict]:
    """
    Parse uploaded CSV bytes into a list of {company_name, website} dicts.
    Normalizes column headers (strip whitespace, lowercase, apply aliases).
    Raises ValueError with a user-friendly message on bad input.
    """
    try:
        text = content.decode("utf-8-sig")  # handle BOM from Excel
    except UnicodeDecodeError:
        text = content.decode("latin-1")

    reader = csv.DictReader(io.StringIO(text))
    if not reader.fieldnames:
        raise ValueError("CSV appears to be empty.")

    # Normalize headers
    normalized_headers = {}
    for raw_header in reader.fieldnames:
        normalized = raw_header.strip().lower()
        canonical = COLUMN_ALIASES.get(normalized, normalized)
        normalized_headers[raw_header] = canonical

    required = {"company_name", "website"}
    present = set(normalized_headers.values())
    missing = required - present
    if missing:
        raise ValueError(
            f"CSV is missing required column(s): {', '.join(sorted(missing))}. "
            f"Expected 'company_name' and 'website'. "
            f"Found columns: {', '.join(str(h) for h in reader.fieldnames)}"
        )

    companies = []
    for i, row in enumerate(reader, start=2):  # start=2 because row 1 is header
        normalized_row = {normalized_headers[k]: v for k, v in row.items() if k in normalized_headers}
        name = normalized_row.get("company_name", "").strip()
        website = normalized_row.get("website", "").strip()
        if not name and not website:
            continue  # skip fully empty rows
        if not website:
            logger.warning(f"Row {i}: skipping '{name}' — no website provided")
            continue
        companies.append({"company_name": name or website, "website": website})

    if not companies:
        raise ValueError("No valid rows found. Each row needs a company_name and website.")

    return companies


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------

@app.get("/", response_class=HTMLResponse)
async def serve_frontend():
    """Serve the single-page UI."""
    html_path = Path(__file__).parent / "static" / "index.html"
    if not html_path.exists():
        return HTMLResponse("<h1>Frontend not found. Make sure static/index.html exists.</h1>", status_code=500)
    return HTMLResponse(html_path.read_text(encoding="utf-8"))


@app.post("/api/upload")
async def upload_csv(file: UploadFile = File(...)):
    """
    Accept a CSV upload. Parse it, validate it, then start a background scraping job.
    Returns { job_id, total } on success.
    """
    if not file.filename or not file.filename.lower().endswith(".csv"):
        raise HTTPException(status_code=400, detail="Please upload a .csv file.")

    content = await file.read()
    if len(content) > 5 * 1024 * 1024:  # 5 MB sanity limit
        raise HTTPException(status_code=400, detail="File is too large. Max 5 MB.")

    try:
        companies = _parse_csv(content)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))

    job_id = str(uuid.uuid4())
    jobs[job_id] = {
        "status": "pending",
        "total": len(companies),
        "completed": 0,
        "current_company": "",
        "results": [],
        "error": None,
    }

    thread = threading.Thread(target=_run_job, args=(job_id, companies), daemon=True)
    thread.start()

    logger.info(f"[{job_id[:8]}] Started job for {len(companies)} companies from {file.filename}")
    return {"job_id": job_id, "total": len(companies)}


@app.get("/api/status/{job_id}")
async def get_job_status(job_id: str):
    """
    Poll job progress. Returns status, counts, current company being scraped,
    and a summary of results so far.
    """
    job = jobs.get(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Job not found.")

    total = job["total"]
    completed = job["completed"]
    results = job["results"]

    found_count = sum(1 for r in results if r["status"] == "found")
    failed_count = sum(1 for r in results if r["status"] in ("failed", "error"))
    no_email_count = sum(1 for r in results if r["status"] == "no_email_found")

    return {
        "status": job["status"],
        "total": total,
        "completed": completed,
        "progress_pct": round(completed / total * 100) if total > 0 else 0,
        "current_company": job["current_company"],
        "summary": {
            "emails_found": found_count,
            "no_email": no_email_count,
            "failed": failed_count,
        },
    }


@app.get("/api/download/{job_id}")
async def download_results(job_id: str):
    """Stream the results CSV for download when the job is complete."""
    job = jobs.get(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Job not found.")
    if job["status"] != "done":
        raise HTTPException(status_code=400, detail="Job is not finished yet.")

    output = io.StringIO()
    writer = csv.DictWriter(output, fieldnames=OUTPUT_FIELDS, extrasaction="ignore")
    writer.writeheader()
    writer.writerows(job["results"])
    output.seek(0)

    filename = f"contacts_{job_id[:8]}.csv"
    return StreamingResponse(
        iter([output.getvalue()]),
        media_type="text/csv",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


# ---------------------------------------------------------------------------
# Dev entrypoint
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    import uvicorn
    port = int(os.getenv("PORT", "8000"))
    uvicorn.run("main:app", host="0.0.0.0", port=port, reload=True)
