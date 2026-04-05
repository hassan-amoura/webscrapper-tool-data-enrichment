"""
scraper.py — Core scraping and email extraction logic.

Visits a company website, discovers likely contact pages,
extracts and deduplicates email addresses.
"""

import re
import time
import logging
import urllib3
from typing import List, Set
from urllib.parse import urljoin, urlparse

import requests
from bs4 import BeautifulSoup

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

logger = logging.getLogger(__name__)

# Matches standard email addresses
EMAIL_REGEX = re.compile(
    r'\b[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,7}\b'
)

# Href path segments or link text that suggest a contact page
CONTACT_KEYWORDS = [
    "contact", "contact-us", "contactus", "get-in-touch", "getintouch",
    "reach-us", "reachus", "reach-out", "reachout",
    "about", "about-us", "aboutus", "our-team", "ourteam", "team",
    "inquiry", "inquire", "inquiries", "enquiry", "enquire",
    "booking", "bookings", "book-now", "booknow", "book",
    "hello", "connect", "info", "support", "help",
    "locations", "location", "find-us", "findus",
]

# Domains commonly appearing as false-positive emails in page source
JUNK_EMAIL_DOMAINS = {
    "example.com", "yourdomain.com", "domain.com", "email.com",
    "sentry.io", "wixpress.com", "schema.org", "w3.org",
    "wordpress.com", "squarespace.com", "shopify.com",
    "google.com", "facebook.com", "twitter.com", "instagram.com",
    "amazonaws.com", "cloudfront.net", "jsdelivr.net",
    "placeholder.com", "test.com", "sample.com",
}

JUNK_EMAIL_PREFIXES = {
    "noreply", "no-reply", "donotreply", "do-not-reply",
    "mailer-daemon", "postmaster", "webmaster",
}

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/120.0.0.0 Safari/537.36"
    )
}

REQUEST_TIMEOUT = (8, 15)  # (connect timeout, read timeout) in seconds
MAX_CONTACT_PAGES = 4       # Max additional pages to crawl per domain


def normalize_url(url: str) -> str:
    """Ensure URL has a scheme; default to https."""
    url = url.strip().rstrip("/")
    if not url.startswith(("http://", "https://")):
        url = "https://" + url
    return url


def fetch_page(url: str) -> tuple:
    """
    Fetch a page and return (html, error_message).
    Tries HTTPS first; if SSL fails, retries without verification.
    Returns (None, error_message) on failure.
    """
    try:
        resp = requests.get(
            url, headers=HEADERS, timeout=REQUEST_TIMEOUT,
            allow_redirects=True, verify=False
        )
        resp.raise_for_status()
        return resp.text, ""
    except requests.exceptions.Timeout:
        return None, "Timed out"
    except requests.exceptions.TooManyRedirects:
        return None, "Too many redirects"
    except requests.exceptions.ConnectionError as e:
        return None, f"Connection error: {str(e)[:80]}"
    except requests.exceptions.HTTPError as e:
        return None, f"HTTP {e.response.status_code}"
    except Exception as e:
        return None, f"Unexpected error: {str(e)[:120]}"


def is_junk_email(email: str) -> bool:
    """Return True if the email looks like a false positive."""
    email = email.lower()

    # Filter obviously wrong patterns (file path artifacts, etc.)
    if len(email) > 254:
        return True
    if email.count("@") != 1:
        return True

    prefix, domain = email.split("@", 1)

    if domain in JUNK_EMAIL_DOMAINS:
        return True
    if prefix in JUNK_EMAIL_PREFIXES:
        return True

    # Filter emails that look like file paths or asset URLs
    junk_extensions = (".png", ".jpg", ".jpeg", ".gif", ".svg", ".webp", ".css", ".js")
    if any(prefix.endswith(ext) for ext in junk_extensions):
        return True

    # Filter single-character prefixes (likely artifacts)
    if len(prefix) < 2:
        return True

    return False


def extract_emails(html: str) -> Set[str]:
    """
    Extract all valid-looking email addresses from HTML.
    Checks mailto links, visible text, raw HTML, and common obfuscation patterns.
    """
    emails: Set[str] = set()
    soup = BeautifulSoup(html, "lxml")

    # 1. Mailto links — most reliable source
    for tag in soup.find_all("a", href=True):
        href = tag["href"].strip()
        if href.lower().startswith("mailto:"):
            raw = href[7:].split("?")[0].strip()
            if EMAIL_REGEX.match(raw):
                emails.add(raw.lower())

    # 2. Visible page text
    text = soup.get_text(separator=" ")
    for match in EMAIL_REGEX.finditer(text):
        emails.add(match.group().lower())

    # 3. Raw HTML (catches emails in data attributes, JSON-LD, scripts)
    for match in EMAIL_REGEX.finditer(html):
        emails.add(match.group().lower())

    # 4. Obfuscated patterns: name [at] domain [dot] com
    obfuscated = re.findall(
        r"([A-Za-z0-9._%+\-]+)\s*[\[\(]?\s*(?:at|\@)\s*[\]\)]?\s*"
        r"([A-Za-z0-9.\-]+)\s*[\[\(]?\s*(?:dot|\.)\s*[\]\)]?\s*([A-Za-z]{2,7})",
        text, re.IGNORECASE,
    )
    for parts in obfuscated:
        candidate = f"{parts[0]}@{parts[1]}.{parts[2]}".lower()
        if EMAIL_REGEX.match(candidate):
            emails.add(candidate)

    return {e for e in emails if not is_junk_email(e)}


def find_contact_page_links(html: str, base_url: str) -> List[str]:
    """
    Parse the homepage and return up to MAX_CONTACT_PAGES URLs that
    look like contact/about pages, ranked by keyword match quality.
    """
    soup = BeautifulSoup(html, "lxml")
    base_domain = urlparse(base_url).netloc
    seen_paths: set = set()
    candidates: List[tuple[int, str]] = []  # (score, url)

    for tag in soup.find_all("a", href=True):
        href = tag["href"].strip()

        # Skip anchors, js, mailto
        if href.startswith(("#", "javascript:", "mailto:", "tel:")):
            continue

        full_url = urljoin(base_url, href)
        parsed = urlparse(full_url)

        # Only follow same-domain links
        if parsed.netloc and parsed.netloc != base_domain:
            continue

        # Skip non-HTML resources
        skip_exts = (".pdf", ".jpg", ".png", ".gif", ".zip", ".mp4", ".svg", ".xml")
        if any(parsed.path.lower().endswith(ext) for ext in skip_exts):
            continue

        path_lower = parsed.path.lower()
        text_lower = tag.get_text().strip().lower()

        if path_lower in seen_paths:
            continue

        # Score by how many contact keywords appear in path + link text
        score = sum(1 for kw in CONTACT_KEYWORDS if kw in path_lower or kw in text_lower)
        if score > 0:
            seen_paths.add(path_lower)
            candidates.append((score, full_url))

    # Return top candidates sorted by score
    candidates.sort(key=lambda x: x[0], reverse=True)
    return [url for _, url in candidates[:MAX_CONTACT_PAGES]]


def scrape_company(company_name: str, website: str) -> List[dict]:
    """
    Scrape a single company's website for contact emails.

    Returns a list of result rows. Each row is a dict with keys:
    company_name, website, email, source_page, status, notes.

    If no emails found, returns one row with status 'no_email_found'.
    On hard failure, returns one row with status 'failed'.
    """
    base_url = normalize_url(website)
    found: dict[str, str] = {}  # email -> source_url (first occurrence wins)
    pages_checked = 0

    # --- Step 1: Fetch homepage ---
    homepage_html, error = fetch_page(base_url)
    if not homepage_html:
        return [_row(company_name, website, "", base_url, "failed", error)]

    pages_checked += 1
    for email in extract_emails(homepage_html):
        if email not in found:
            found[email] = base_url

    # --- Step 2: Discover and crawl contact pages ---
    contact_urls = find_contact_page_links(homepage_html, base_url)

    for url in contact_urls:
        time.sleep(0.5)  # be polite; avoid rate limiting
        page_html, err = fetch_page(url)
        if not page_html:
            logger.debug(f"Failed to fetch contact page {url}: {err}")
            continue
        pages_checked += 1
        for email in extract_emails(page_html):
            if email not in found:
                found[email] = url

    # --- Build result rows ---
    if found:
        return [
            _row(company_name, website, email, source, "found", "")
            for email, source in found.items()
        ]

    notes = f"Checked {pages_checked} page(s), {len(contact_urls)} contact page(s) attempted"
    return [_row(company_name, website, "", base_url, "no_email_found", notes)]


def _row(company_name, website, email, source_page, status, notes) -> dict:
    return {
        "company_name": company_name,
        "website": website,
        "email": email,
        "source_page": source_page,
        "status": status,
        "notes": notes,
    }
