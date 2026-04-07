"""
HubSpot enrichment settings — edit corporate suppression lists here.

Matched emails / phones / domains are treated as shared corporate MLR contact info.
"""

# If True, exported CSV copies Scraped Email → Email and Scraped Phone → Phone Number
OVERWRITE_MAIN_CONTACT_FIELDS = False

# Known shared corporate contact emails (lowercase)
CORPORATE_KNOWN_EMAILS: frozenset[str] = frozenset(
    {
        # "example@marqueelightsrental.com",
    }
)

# Known shared corporate phone numbers — 10-digit US digits only (no formatting)
CORPORATE_KNOWN_PHONES: frozenset[str] = frozenset(
    {
        # "8005551234",
    }
)

# Domains where @domain addresses are treated as corporate (lowercase)
CORPORATE_KNOWN_DOMAINS: frozenset[str] = frozenset(
    {
        "marqueelightsrental.com",
        "events365rentals.com",
        "tapsnap.net",
        "alphalitletters.com",
        "ledmarquee.com",
    }
)

# Generic local-part hints — penalized in scoring (not auto-junk)
GENERIC_EMAIL_LOCAL_PARTS: frozenset[str] = frozenset(
    {"info", "sales", "support", "hello", "contact", "admin", "office", "team"}
)
