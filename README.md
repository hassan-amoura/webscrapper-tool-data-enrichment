# Contact Email Scraper

Internal tool that scrapes contact email addresses from company websites.
Upload a CSV of leads, get back a CSV ready to import into HubSpot.

---

## Quick Start

### 1. Install Python 3.10+

Check you have it: `python3 --version`

If not, download from [python.org](https://www.python.org/downloads/).

### 2. Install dependencies

```bash
cd webscrapper-tool-data-enrichment
pip install -r requirements.txt
```

> Tip: use a virtual environment to keep things clean:
> ```bash
> python3 -m venv venv
> source venv/bin/activate   # Mac/Linux
> venv\Scripts\activate      # Windows
> pip install -r requirements.txt
> ```

### 3. Run the server

```bash
python main.py
```

Or with uvicorn directly:

```bash
uvicorn main:app --reload
```

### 4. Open the app

Go to **http://localhost:8000** in your browser.

---

## Input CSV Format

Your file must have at minimum these two columns:

| Column         | Required | Notes                           |
|----------------|----------|---------------------------------|
| `company_name` | Yes      | Display name for the company    |
| `website`      | Yes      | Domain or full URL (e.g. `acme.com` or `https://acme.com`) |

Extra columns are ignored. Column names are case-insensitive.

**Example:**
```csv
company_name,website
Acme Corporation,acme.com
Beta Studio,betastudio.io
Gamma Agency,https://gammaagency.co.uk
```

Common aliases also accepted: `company`, `name`, `org`, `url`, `domain`, `site`.

---

## Output CSV Columns

| Column         | Description                                          |
|----------------|------------------------------------------------------|
| `company_name` | From your input                                      |
| `website`      | From your input                                      |
| `email`        | Extracted email address (one row per email)          |
| `source_page`  | URL where the email was found                        |
| `status`       | `found`, `no_email_found`, `failed`, or `error`      |
| `notes`        | Failure reason or additional context                 |

If a company has multiple emails, they appear as separate rows.

---

## How the Scraper Works

1. Normalizes the URL (adds `https://` if missing)
2. Fetches the homepage
3. Extracts emails from the homepage
4. Discovers internal pages with contact-like URLs or link text (`contact`, `about`, `inquiry`, `booking`, `team`, etc.)
5. Visits up to 4 of those pages and extracts emails
6. Deduplicates all found emails per company
7. Detects basic email obfuscation (`name [at] domain [dot] com`)

---

## Running in Cursor

1. Open this folder in Cursor: `cursor .`
2. Open the integrated terminal (`Ctrl+`` `)
3. Run `pip install -r requirements.txt` (first time only)
4. Run `python main.py`
5. Click the `http://localhost:8000` link that appears in the terminal

---

## Troubleshooting

**"Module not found" error:** Run `pip install -r requirements.txt` again.

**Website shows as "failed":** The site may be down, have strict bot protection, or be very slow. Check the `notes` column for the reason.

**No emails found for a site:** The site may use contact forms instead of listing emails, or emails may be heavily obfuscated. Check the `source_page` column and visit manually.

**CSV upload error:** Make sure your file has `company_name` and `website` columns. Open the file in Excel/Sheets and check the column headers.

---

## Project Structure

```
webscrapper-tool-data-enrichment/
├── main.py          # FastAPI app, routes, job management
├── scraper.py       # Scraping logic, email extraction
├── requirements.txt # Python dependencies
├── .env.example     # Environment variable reference
└── static/
    └── index.html   # Single-page browser UI
```

---

## Future Improvements

- **HubSpot-ready export format** — add `hs_email` column mapping and generate an import-ready CSV matching HubSpot's field names
- **Email verification** — integrate with an email validation API (e.g. ZeroBounce, Hunter.io, Mailboxlayer) to flag deliverable vs. invalid emails before importing
- **Contact form URL capture** — detect and record URLs that have a contact form even when no email is listed, so a human can follow up manually
- **Concurrency / speed** — run multiple sites in parallel with a thread pool to speed up large batches (currently sequential to stay polite)
- **Persistent job history** — store results in a SQLite database so past jobs are accessible after server restart
- **Scheduled runs** — add a cron-style scheduler to re-run a saved lead list weekly and detect new emails
