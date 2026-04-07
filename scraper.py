"""
scraper.py — Core scraping and email extraction logic.

Visits a company website, discovers likely contact pages,
extracts and deduplicates email addresses and phone numbers.
"""

import re
import time
import logging
import urllib3
from typing import Dict, List, Optional, Set
from urllib.parse import urljoin, urlparse

import requests
from bs4 import BeautifulSoup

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

# info@ on these corporate franchise domains is treated as junk (not local owner)
FRANCHISE_CORPORATE_EMAIL_DOMAINS = {
    "tapsnap.net",
    "alphalitletters.com",
    "ledmarquee.com",
    "marqueelightsrental.com",
    "events365rentals.com",
}

# If the email's domain TLD (last label) is a common English word, likely noise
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

REQUEST_TIMEOUT = (8, 15)  # (connect timeout, read timeout) in seconds
MAX_CONTACT_PAGES = 4       # Max additional pages to crawl per domain


def normalize_url(url: str) -> str:
    """Ensure URL has a scheme; default to https."""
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
    """True when the email appears to be on the same brand/site domain."""
    host = _site_hostname(website)
    email_domain = email_domain.lower()
    if email_domain == host:
        return True
    return host.endswith("." + email_domain)


def is_franchise_direct_row(email: str, phone: str, website: str) -> bool:
    """
    True for likely independent / local operators (ICP): non-toll-free phone
    present, or email not on the site's brand domain.
    """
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
    """
    Extract all valid-looking email addresses from HTML.
    Checks mailto links, visible text, raw HTML, and common obfuscation patterns.
    """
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


def extract_phones(html: str) -> Set[str]:
    """
    Extract US phone numbers from HTML using the same four-pass strategy as emails:
    tel links, visible text, raw HTML, obfuscated digit patterns.
    Excludes toll-free 800/888/877/866.
    """
    phones: Set[str] = set()
    soup = BeautifulSoup(html, "lxml")

    for tag in soup.find_all("a", href=True):
        href = tag["href"].strip()
        if href.lower().startswith("tel:"):
            raw = href[4:].split("?")[0].strip()
            _add_phone_from_raw(raw, phones)

    text = soup.get_text(separator=" ")
    for match in PHONE_REGEX.finditer(text):
        _add_phone_from_raw(match.group(), phones)

    for match in PHONE_REGEX.finditer(html):
        _add_phone_from_raw(match.group(), phones)

    obfuscated = re.findall(
        r"(\d{3})\s*[\[\(]?\s*(?:-|\.|dot)\s*[\]\)]?\s*"
        r"(\d{3})\s*[\[\(]?\s*(?:-|\.|dot)\s*[\]\)]?\s*(\d{4})",
        text, re.IGNORECASE,
    )
    for a, b, c in obfuscated:
        _add_phone_from_raw(f"{a}{b}{c}", phones)

    return phones


def find_contact_page_links(html: str, base_url: str) -> List[str]:
    """
    Parse the homepage and return up to MAX_CONTACT_PAGES URLs that
    look like contact/about pages, ranked by keyword match quality.
    """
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


def scrape_company(company_name: str, website: str) -> List[dict]:
    """
    Scrape a single company's website for contact emails and phones.

    Returns a list of result rows. Each row includes company_name, website,
    email, phone, source_page, status, is_franchise_direct, notes.

    If no emails but phones exist, returns one row with status 'found' and
    phone set. If neither, status 'no_email_found'. On fetch failure, 'failed'.
    """
    base_url = normalize_url(website)
    found_emails: Dict[str, str] = {}
    found_phones: Dict[str, str] = {}
    pages_checked = 0

    homepage_html, error = fetch_page(base_url)
    if not homepage_html:
        return [
            _row(
                company_name, website, "", "", base_url, "failed", False, error,
            )
        ]

    pages_checked += 1
    for email in extract_emails(homepage_html):
        if email not in found_emails:
            found_emails[email] = base_url
    for phone in extract_phones(homepage_html):
        if phone not in found_phones:
            found_phones[phone] = base_url

    contact_urls = find_contact_page_links(homepage_html, base_url)

    for url in contact_urls:
        time.sleep(0.5)
        page_html, err = fetch_page(url)
        if not page_html:
            logger.debug(f"Failed to fetch contact page {url}: {err}")
            continue
        pages_checked += 1
        for email in extract_emails(page_html):
            if email not in found_emails:
                found_emails[email] = url
        for phone in extract_phones(page_html):
            if phone not in found_phones:
                found_phones[phone] = url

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

    notes = (
        f"Checked {pages_checked} page(s), {len(contact_urls)} contact page(s) attempted"
    )
    return [
        _row(
            company_name, website, "", "", base_url, "no_email_found", False, notes,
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
