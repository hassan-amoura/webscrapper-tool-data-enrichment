"""
Structured site enrichment: scoring, corporate/franchise classification,
and scrape_site_best_contact() for HubSpot one-row-per-contact workflows.
"""

from __future__ import annotations

import logging
from typing import Any, Dict, List, Tuple

from hubspot_config import (
    CORPORATE_KNOWN_DOMAINS,
    CORPORATE_KNOWN_EMAILS,
    CORPORATE_KNOWN_PHONES,
    GENERIC_EMAIL_LOCAL_PARTS,
)
from scraper import (
    SiteGatherResult,
    gather_site_contact_data,
    is_toll_free_digits,
    normalize_phone_digits,
    normalize_url,
    _email_domain_matches_site,
)

logger = logging.getLogger(__name__)

PAGE_BONUS_HOME = 20.0
PAGE_BONUS_CONTACT = 15.0
SCORE_FRANCHISE_EMAIL = 50.0
SCORE_LOCAL_PHONE = 50.0
PENALTY_CORPORATE_EMAIL = 120.0
PENALTY_CORPORATE_PHONE = 120.0
PENALTY_GENERIC_LOCAL = 25.0
PENALTY_TOLL_PHONE = 60.0
BONUS_EMAIL_OFF_BRAND = 25.0
CONFLICT_SCORE_GAP = 8.0


def is_corporate_email(email: str) -> bool:
    e = email.strip().lower()
    if e in CORPORATE_KNOWN_EMAILS:
        return True
    if "@" not in e:
        return False
    _, dom = e.split("@", 1)
    return dom in CORPORATE_KNOWN_DOMAINS


def is_corporate_phone(formatted_phone: str, phone_is_toll_free: Dict[str, bool]) -> bool:
    """Corporate MLR lines: known numbers or toll-free (not a local franchise owner line)."""
    d = normalize_phone_digits(formatted_phone)
    if not d:
        return False
    if d in CORPORATE_KNOWN_PHONES:
        return True
    return phone_is_toll_free.get(formatted_phone, False) or is_toll_free_digits(d)


def score_email_candidate(email: str, placements: List[Tuple[str, str]], website: str) -> float:
    score = 0.0
    if not email:
        return -9999.0
    if is_corporate_email(email):
        score -= PENALTY_CORPORATE_EMAIL
    else:
        score += SCORE_FRANCHISE_EMAIL
        _, dom = email.split("@", 1)
        if not _email_domain_matches_site(dom, website):
            score += BONUS_EMAIL_OFF_BRAND

    local = email.split("@", 1)[0].lower()
    if local in GENERIC_EMAIL_LOCAL_PARTS:
        score -= PENALTY_GENERIC_LOCAL

    for _url, role in placements:
        if role == "homepage":
            score += PAGE_BONUS_HOME
        elif role == "contact":
            score += PAGE_BONUS_CONTACT
    return score


def score_phone_candidate(
    phone_display: str,
    placements: List[Tuple[str, str]],
    toll_flags: Dict[str, bool],
) -> float:
    is_tf = toll_flags.get(phone_display, False)
    score = 0.0
    if is_corporate_phone(phone_display, toll_flags):
        score -= PENALTY_CORPORATE_PHONE
    elif not is_tf:
        score += SCORE_LOCAL_PHONE
    else:
        score -= PENALTY_TOLL_PHONE

    for _url, role in placements:
        if role == "homepage":
            score += PAGE_BONUS_HOME
        elif role == "contact":
            score += PAGE_BONUS_CONTACT
    return score


def _pick_best_email(
    placements: Dict[str, List[Tuple[str, str]]],
    website: str,
) -> Tuple[str, float, bool]:
    if not placements:
        return "", -9999.0, False
    scored = [(e, score_email_candidate(e, pl, website)) for e, pl in placements.items()]
    scored.sort(key=lambda x: x[1], reverse=True)
    best_e, best_s = scored[0]
    conflict = False
    if len(scored) > 1:
        second_s = scored[1][1]
        if best_s > -80 and second_s > -80 and (best_s - second_s) <= CONFLICT_SCORE_GAP:
            conflict = True
    return best_e, best_s, conflict


def _pick_best_phone(
    placements: Dict[str, List[Tuple[str, str]]],
    toll_flags: Dict[str, bool],
) -> Tuple[str, float, bool]:
    if not placements:
        return "", -9999.0, False
    scored = [
        (p, score_phone_candidate(p, pl, toll_flags)) for p, pl in placements.items()
    ]
    scored.sort(key=lambda x: x[1], reverse=True)
    best_p, best_s = scored[0]
    conflict = False
    if len(scored) > 1:
        second_s = scored[1][1]
        if best_s > -80 and second_s > -80 and (best_s - second_s) <= CONFLICT_SCORE_GAP:
            conflict = True
    return best_p, best_s, conflict


def _primary_source_page(
    best_email: str,
    best_phone: str,
    gather: SiteGatherResult,
) -> str:
    if best_email and best_email in gather.email_placements:
        return gather.email_placements[best_email][0][0]
    if best_phone and best_phone in gather.phone_placements:
        return gather.phone_placements[best_phone][0][0]
    return gather.base_url


def classify_lead(
    best_email: str,
    best_phone: str,
    all_emails: List[str],
    all_phones: List[str],
    website: str,
    email_conflict: bool,
    phone_conflict: bool,
    toll_map: Dict[str, bool],
) -> Tuple[str, bool, str]:
    notes_parts: List[str] = []

    if email_conflict:
        notes_parts.append("Multiple emails with similar scores")
    if phone_conflict:
        notes_parts.append("Multiple phones with similar scores")

    if email_conflict or phone_conflict:
        return "review", True, "; ".join(notes_parts) if notes_parts else "Conflicting candidates"

    if not best_email and not best_phone:
        if not all_emails and not all_phones:
            return "review", True, "No contact signals found"
        return "review", True, "Only suppressed or low-confidence signals"

    corp_e = bool(best_email and is_corporate_email(best_email))
    corp_p = bool(best_phone and is_corporate_phone(best_phone, toll_map))

    fr_email = bool(
        best_email
        and not is_corporate_email(best_email)
        and not (
            best_email.split("@", 1)[0].lower() in GENERIC_EMAIL_LOCAL_PARTS
            and _email_domain_matches_site(best_email.split("@", 1)[1], website)
        )
    )
    d = normalize_phone_digits(best_phone) if best_phone else None
    fr_phone = bool(
        d
        and not is_toll_free_digits(d)
        and not is_corporate_phone(best_phone, toll_map)
    )

    if corp_e or corp_p:
        if fr_email or fr_phone:
            return "review", True, "Mixed franchise and corporate signals"
        return "corporate", False, ""

    if fr_email or fr_phone:
        return "franchise", False, ""

    return "review", True, "Generic or ambiguous contact data"


def scrape_site_best_contact(company_name: str, website: str) -> Dict[str, Any]:
    """
    Returns one structured result dict for HubSpot (best email/phone + classification).
    """
    gather = gather_site_contact_data(company_name, website)

    if gather.status == "failed":
        return {
            "best_email": "",
            "best_phone": "",
            "all_emails": [],
            "all_phones": [],
            "source_page": normalize_url(website) if website else "",
            "status": "failed",
            "lead_type": "review",
            "needs_review": True,
            "notes": gather.fetch_error or "Failed to load site",
        }

    toll_map = gather.phone_is_toll_free
    best_email, em_score, em_conf = _pick_best_email(gather.email_placements, website)
    best_phone, ph_score, ph_conf = _pick_best_phone(gather.phone_placements, toll_map)

    if em_score < -300:
        best_email = ""
    if ph_score < -300:
        best_phone = ""

    src = _primary_source_page(best_email, best_phone, gather)

    lead_type, needs_review, note_cls = classify_lead(
        best_email,
        best_phone,
        gather.all_emails,
        gather.all_phones,
        gather.website,
        em_conf,
        ph_conf,
        toll_map,
    )

    parts: List[str] = []
    if gather.pages_checked:
        parts.append(f"Checked {gather.pages_checked} page(s)")
    if note_cls:
        parts.append(note_cls)
    notes = "; ".join(parts)

    status = "found"
    if not best_email and not best_phone:
        status = "no_contact_found"
    elif needs_review and lead_type == "review":
        status = "needs_review"
    elif lead_type == "corporate":
        status = "found"

    return {
        "best_email": best_email,
        "best_phone": best_phone,
        "all_emails": list(gather.all_emails),
        "all_phones": list(gather.all_phones),
        "source_page": src,
        "status": status,
        "lead_type": lead_type,
        "needs_review": needs_review,
        "notes": notes,
    }
