"""
scraper.py — Core scraping and email extraction logic.

Visits a company website, discovers likely contact pages,
extracts and deduplicates email addresses and phone numbers.

Low-level extractors are reused by gather_site_contact_data() (structured enrichment)
and scrape_company() (legacy multi-row API for the web UI).
"""

from __future__ import annotations

import logging
import re
import time
import urllib3
from collections import defaultdict
from dataclasses import dataclass, field
from typing import DefaultDict, Dict, List, Optional, Set, Tuple

import requests
from bs4 import BeautifulSoup
from urllib.parse import urljoin, urlparse

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

logger = logging.getLogger(__name__)

# Matches standard email addresses
EMAIL_REGEX = re.compile(
    r"\b[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,7}\b"
)

# US phone: (xxx) xxx-xxxx, xxx-xxx-xxxx, xxx.xxx.xxxx, +1xxxxxxxxxx
PHONE_REGEX = re.compile(
    r"(?:"
    r"\+1\s*\d{10}|"
    r"\(\s*\d{3}\s*\)\s*\d{3}\s*[-.\s]\s*\d{4}|"
    r"\d{3}[-.]\d{3}[-.]\d{4}"
    r")"
)

CONTACT_KEYWORDS = [
    "contact", "contact-us", "contactus", "get-in-touch", "getintouch",
    "reach-us", "reachus", "reach-out", "reachout",
    "about", "about-us", "aboutus", "our-team", "ourteam", "team",
    "inquiry", "inquire", "inquiries", "enquiry", "enquire",
    "booking", "bookings", "book-now", "booknow", "book",
    "hello", "connect", "info", "support", "help",
    "locations", "location", "find-us", "findus",
]

JUNK_EMAIL_DOMAINS = {
    "example.com", "yourdomain.com", "domain.com", "email.com",
    "sentry.io", "sentry-next.wixpress.com", "wixpress.com", "schema.org", "w3.org",
    "wordpress.com", "squarespace.com", "shopify.com",
    "google.com", "facebook.com", "twitter.com", "instagram.com",
    "amazonaws.com", "cloudfront.net", "jsdelivr.net",
    "placeholder.com", "test.com", "sample.com",
}

JUNK_EMAIL_PREFIXES = {
    "noreply", "no-reply", "donotreply", "do-not-reply",
    "mailer-daemon", "postmaster", "webmaster",
}

FRANCHISE_CORPORATE_EMAIL_DOMAINS = {
    "tapsnap.net",
    "alphalitletters.com",
    "ledmarquee.com",
    "marqueelightsrental.com",
    "events365rentals.com",
}

JUNK_EMAIL_TLD_WORDS = {
    "we", "our", "how", "do", "go", "as", "it", "to", "if", "my",
    "the", "see", "you", "now", "no",
}

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/120.0.0.0 Safari/537.36"
    )
}

REQUEST_TIMEOUT = (8, 15)
MAX_CONTACT_PAGES = 4
MAX_FETCH_RETRIES = 3
RETRY_BACKOFF_SEC = 1.5
CONTACT_PAGE_DELAY_SEC = 0.5


@dataclass
class SiteGatherResult:
    """Raw extractions from homepage + contact pages (one structured bundle per site)."""

    company_name: str
    website: str
    base_url: str
    status: str  # ok | failed
    fetch_error: str
    email_placements: Dict[str, List[Tuple[str, str]]] = field(default_factory=dict)
    phone_placements: Dict[str, List[Tuple[str, str]]] = field(default_factory=dict)
    phone_is_toll_free: Dict[str, bool] = field(default_factory=dict)
    all_emails: List[str] = field(default_factory=list)
    all_phones: List[str] = field(default_factory=list)
    pages_checked: int = 0


def normalize_url(url: str) -> str:
    url = url.strip().rstrip("/")
    if not url.startswith(("http://", "https://")):
        url = "https://" + url
    return url


def _site_hostname(website: str) -> str:
    host = urlparse(normalize_url(website)).netloc.lower()
    if host.startswith("www."):
        host = host[4:]
    return host


def _email_domain_matches_site(email_domain: str, website: str) -> bool:
    host = _site_hostname(website)
    email_domain = email_domain.lower()
    if email_domain == host:
        return True
    return host.endswith("." + email_domain)


def is_franchise_direct_row(email: str, phone: str, website: str) -> bool:
    if phone and phone.strip():
        return True
    if not email:
        return False
    _, dom = email.split("@", 1)
    return not _email_domain_matches_site(dom, website)


def normalize_phone_digits(raw: str) -> Optional[str]:
    d = re.sub(r"\D", "", raw)
    if len(d) == 11 and d[0] == "1":
        d = d[1:]
    if len(d) != 10:
        return None
    return d


def is_toll_free_digits(digits10: str) -> bool:
    return digits10[:3] in ("800", "888", "877", "866")


def format_us_phone(digits10: str) -> str:
    return f"({digits10[0:3]}) {digits10[3:6]}-{digits10[6:10]}"


def _add_phone_from_raw(raw: str, out: Set[str]) -> None:
    d = normalize_phone_digits(raw)
    if not d or is_toll_free_digits(d):
        return
    out.add(format_us_phone(d))


def _add_phone_from_raw_keep_toll(raw: str, out: Dict[str, bool]) -> None:
    """Map formatted phone -> is_toll_free (first seen wins)."""
    d = normalize_phone_digits(raw)
    if not d:
        return
    fmt = format_us_phone(d)
    if fmt not in out:
        out[fmt] = is_toll_free_digits(d)


def fetch_page(url: str) -> tuple:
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


def fetch_page_with_retry(url: str) -> Tuple[Optional[str], str]:
    """Fetch with exponential backoff; returns (html, error)."""
    last_err = ""
    for attempt in range(MAX_FETCH_RETRIES):
        html, err = fetch_page(url)
        if html:
            return html, ""
        last_err = err
        if attempt < MAX_FETCH_RETRIES - 1:
            delay = RETRY_BACKOFF_SEC * (2**attempt)
            logger.debug("Retry fetch %s in %.1fs (%s)", url, delay, err)
            time.sleep(delay)
    return None, last_err


def is_junk_email(email: str) -> bool:
    email = email.lower()
    if len(email) > 254:
        return True
    if email.count("@") != 1:
        return True
    prefix, domain = email.split("@", 1)
    if domain in JUNK_EMAIL_DOMAINS:
        return True
    if prefix in JUNK_EMAIL_PREFIXES:
        return True
    if prefix == "info" and domain in FRANCHISE_CORPORATE_EMAIL_DOMAINS:
        return True
    junk_extensions = (".png", ".jpg", ".jpeg", ".gif", ".svg", ".webp", ".css", ".js")
    if any(prefix.endswith(ext) for ext in junk_extensions):
        return True
    if len(prefix) < 4:
        return True
    tld = domain.rsplit(".", 1)[-1].lower()
    if tld in JUNK_EMAIL_TLD_WORDS:
        return True
    return False


def extract_emails(html: str) -> Set[str]:
    emails: Set[str] = set()
    soup = BeautifulSoup(html, "lxml")

    for tag in soup.find_all("a", href=True):
        href = tag["href"].strip()
        if href.lower().startswith("mailto:"):
            raw = href[7:].split("?")[0].strip()
            if EMAIL_REGEX.match(raw):
                emails.add(raw.lower())

    text = soup.get_text(separator=" ")
    for match in EMAIL_REGEX.finditer(text):
        emails.add(match.group().lower())
    for match in EMAIL_REGEX.finditer(html):
        emails.add(match.group().lower())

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


def collect_phones_from_page(html: str) -> Dict[str, bool]:
    """
    Same four-pass strategy as extract_phones, but keeps toll-free numbers too.
    Returns formatted phone -> is_toll_free.
    """
    found: Dict[str, bool] = {}
    soup = BeautifulSoup(html, "lxml")

    for tag in soup.find_all("a", href=True):
        href = tag["href"].strip()
        if href.lower().startswith("tel:"):
            raw = href[4:].split("?")[0].strip()
            _add_phone_from_raw_keep_toll(raw, found)

    text = soup.get_text(separator=" ")
    for match in PHONE_REGEX.finditer(text):
        _add_phone_from_raw_keep_toll(match.group(), found)
    for match in PHONE_REGEX.finditer(html):
        _add_phone_from_raw_keep_toll(match.group(), found)

    obfuscated = re.findall(
        r"(\d{3})\s*[\[\(]?\s*(?:-|\.|dot)\s*[\]\)]?\s*"
        r"(\d{3})\s*[\[\(]?\s*(?:-|\.|dot)\s*[\]\)]?\s*(\d{4})",
        text, re.IGNORECASE,
    )
    for a, b, c in obfuscated:
        _add_phone_from_raw_keep_toll(f"{a}{b}{c}", found)

    return found


def extract_phones(html: str) -> Set[str]:
    """Local (non toll-free) phones only — same logic as before."""
    phones: Dict[str, bool] = collect_phones_from_page(html)
    return {p for p, is_tf in phones.items() if not is_tf}


def find_contact_page_links(html: str, base_url: str) -> List[str]:
    soup = BeautifulSoup(html, "lxml")
    base_domain = urlparse(base_url).netloc
    seen_paths: set = set()
    candidates: List[tuple[int, str]] = []

    for tag in soup.find_all("a", href=True):
        href = tag["href"].strip()
        if href.startswith(("#", "javascript:", "mailto:", "tel:")):
            continue
        full_url = urljoin(base_url, href)
        parsed = urlparse(full_url)
        if parsed.netloc and parsed.netloc != base_domain:
            continue
        skip_exts = (".pdf", ".jpg", ".png", ".gif", ".zip", ".mp4", ".svg", ".xml")
        if any(parsed.path.lower().endswith(ext) for ext in skip_exts):
            continue
        path_lower = parsed.path.lower()
        text_lower = tag.get_text().strip().lower()
        if path_lower in seen_paths:
            continue
        score = sum(1 for kw in CONTACT_KEYWORDS if kw in path_lower or kw in text_lower)
        if score > 0:
            seen_paths.add(path_lower)
            candidates.append((score, full_url))

    candidates.sort(key=lambda x: x[0], reverse=True)
    return [url for _, url in candidates[:MAX_CONTACT_PAGES]]


def _merge_email_placements(
    acc: DefaultDict[str, List[Tuple[str, str]]],
    html: str,
    page_url: str,
    role: str,
) -> None:
    for email in extract_emails(html):
        acc[email].append((page_url, role))


def _merge_phone_placements(
    acc: DefaultDict[str, List[Tuple[str, str]]],
    toll_map: Dict[str, bool],
    html: str,
    page_url: str,
    role: str,
) -> None:
    for fmt, is_tf in collect_phones_from_page(html).items():
        acc[fmt].append((page_url, role))
        if fmt not in toll_map:
            toll_map[fmt] = is_tf


def gather_site_contact_data(company_name: str, website: str) -> SiteGatherResult:
    """
    Homepage + ranked contact pages; records every placement for scoring.
    """
    base_url = normalize_url(website)
    email_placements: DefaultDict[str, List[Tuple[str, str]]] = defaultdict(list)
    phone_placements: DefaultDict[str, List[Tuple[str, str]]] = defaultdict(list)
    phone_toll: Dict[str, bool] = {}
    pages_checked = 0

    homepage_html, error = fetch_page_with_retry(base_url)
    if not homepage_html:
        return SiteGatherResult(
            company_name=company_name,
            website=website,
            base_url=base_url,
            status="failed",
            fetch_error=error or "Unknown fetch error",
        )

    pages_checked += 1
    _merge_email_placements(email_placements, homepage_html, base_url, "homepage")
    _merge_phone_placements(phone_placements, phone_toll, homepage_html, base_url, "homepage")

    contact_urls = find_contact_page_links(homepage_html, base_url)
    for url in contact_urls:
        time.sleep(CONTACT_PAGE_DELAY_SEC)
        page_html, err = fetch_page_with_retry(url)
        if not page_html:
            logger.debug("Failed contact page %s: %s", url, err)
            continue
        pages_checked += 1
        _merge_email_placements(email_placements, page_html, url, "contact")
        _merge_phone_placements(phone_placements, phone_toll, page_html, url, "contact")

    all_emails = list(email_placements.keys())
    all_phones = list(phone_placements.keys())

    return SiteGatherResult(
        company_name=company_name,
        website=website,
        base_url=base_url,
        status="ok",
        fetch_error="",
        email_placements=dict(email_placements),
        phone_placements=dict(phone_placements),
        phone_is_toll_free=phone_toll,
        all_emails=all_emails,
        all_phones=all_phones,
        pages_checked=pages_checked,
    )


def scrape_company(company_name: str, website: str) -> List[dict]:
    """
    Legacy API: multiple rows per company (one per email) for the FastAPI UI.
    Uses the same gather pass as HubSpot enrichment.
    """
    g = gather_site_contact_data(company_name, website)
    if g.status == "failed":
        return [
            _row(
                company_name, website, "", "", g.base_url, "failed", False, g.fetch_error,
            )
        ]

    found_emails = {e: pl[0][0] for e, pl in g.email_placements.items()}
    found_phones = {
        p: pl[0][0]
        for p, pl in g.phone_placements.items()
        if not g.phone_is_toll_free.get(p, False)
    }

    primary_phone = next(iter(found_phones.keys()), "") if found_phones else ""

    if found_emails:
        return [
            _row(
                company_name,
                website,
                email,
                primary_phone,
                source,
                "found",
                is_franchise_direct_row(email, primary_phone, website),
                "",
            )
            for email, source in found_emails.items()
        ]

    if found_phones:
        first_phone, phone_source = next(iter(found_phones.items()))
        return [
            _row(
                company_name,
                website,
                "",
                first_phone,
                phone_source,
                "found",
                is_franchise_direct_row("", first_phone, website),
                "",
            )
        ]

    notes = f"Checked {g.pages_checked} page(s)"
    return [
        _row(
            company_name, website, "", "", g.base_url, "no_email_found", False, notes,
        )
    ]


def _row(
    company_name: str,
    website: str,
    email: str,
    phone: str,
    source_page: str,
    status: str,
    is_franchise_direct: bool,
    notes: str,
) -> dict:
    return {
        "company_name": company_name,
        "website": website,
        "email": email,
        "phone": phone,
        "source_page": source_page,
        "status": status,
        "is_franchise_direct": is_franchise_direct,
        "notes": notes,
    }
