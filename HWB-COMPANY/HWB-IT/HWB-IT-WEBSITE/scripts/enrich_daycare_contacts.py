#!/usr/bin/env python3
"""
HWB Cleaning Services LLC - Enterprise 3-Tier Daycare Contact Enrichment Engine v3.0
====================================================================================
Replaces fragile DuckDuckGo HTML scraping with a verified, zero-cost-capped pipeline:
  Tier 0 ($0.00): Official CorporateUmbrellas & AIEmployeeStandingOrders brand match.
  Tier 1 ($0.00 within Google free tier, hard-capped at 250 calls/mo via ApiBillingTracker):
                  Official Google Places API (New) Text Search (DFW Core Counties first)
                  with strict phone OR city+brand identity verification + closed-center check.
  Tier 2 ($0.00): Direct verified website contact crawl + TCP/UDP DNS MX check
                  (single reused DB connection -> EmailDomainHealth + campaign_ready trigger).
  Retry Discipline: Distinguishes [ENRICHED_EMAIL] (done), [CONTACT_FORM_ONLY] (90d recheck),
                    [NO_WEBSITE_FOUND] (60d recheck), and [TRANSIENT_ERROR] (always retryable).
"""

import argparse
import os
import random
import re
import socket
import struct
import sys
import time
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urljoin, urlparse

import psycopg2
import requests
from bs4 import BeautifulSoup
from dotenv import load_dotenv
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry
import urllib3.util.connection as _urllib3_cn

# Force IPv4 inside Linux/Docker containers to avoid IPv6 connect timeouts
_urllib3_cn.allowed_gai_family = lambda: socket.AF_INET

load_dotenv()

DB_URL = os.getenv(
    "DATABASE_URL", "postgresql://hwbdev:hwbpassword@db:5432/hwb_dev_db"
)
if "@localhost" in DB_URL and os.path.exists("/.dockerenv"):
    DB_URL = DB_URL.replace("@localhost", "@db")

MONTHLY_PLACES_CAP = int(os.getenv("ENRICH_MONTHLY_PLACES_CAP", "250"))
PLACES_SERVICE_NAME = "GOOGLE_PLACES_ENRICHMENT"

DFW_PRIORITY_COUNTIES = (
    "COLLIN",
    "DALLAS",
    "DENTON",
    "TARRANT",
    "ROCKWALL",
    "ELLIS",
    "GRAYSON",
    "JOHNSON",
    "KAUFMAN",
    "PARKER",
    "WISE",
    "FANNIN",
)

EMAIL_REGEX = re.compile(r"[a-zA-Z0-9_.+-]+@[a-zA-Z0-9-]+\.[a-zA-Z0-9-.]+")
IGNORE_EXTS = (
    ".png", ".jpg", ".jpeg", ".gif", ".svg", ".webp",
    ".css", ".js", ".woff", ".ttf", ".mp4", ".pdf",
)
IGNORE_DOMAINS = (
    "sentry.io", "wixpress.com", "google.com", "schema.org", "domain.com",
    "example.com", "cloudflare.com", "wordpress.org", "w3.org", "squarespace.com",
    "godaddy.com", "mysite.com", "email.com", "yoursite.com",
)
EXCLUDED_DIRECTORY_DOMAINS = (
    "yelp.com", "mapquest.com", "yellowpages.com", "texasdaycarecheck.com",
    "daycarehub.us", "childcarecenter.us", "superpages.com", "bbb.org",
    "facebook.com", "instagram.com", "linkedin.com", "indeed.com", "care.com",
    "winnie.com", "kangarootime.com", "greatschools.org", "privateschoolreview.com",
    "niche.com", "preschools.co", "daycarecenter.com", "daycare.com",
    "chamberofcommerce.com", "us-wide-childcare", "daycarepath.com",
    "childcare.gov", "txchildcaresearch.org", "hhs.texas.gov", "dfps.texas.gov",
    "mapcarta.com", "nextdoor.com", "manta.com", "opencorporates.com",
)
DUMMY_EMAIL_PATTERNS = (
    "jane@", "john@", "test@", "sample@", "example@", "name@", "user@",
    "email@", "yourname@", "someone@", "admin@domain", "info@domain",
    "@example.", "@sentry.", "@wixpress.", "domain@", "contact@domain",
    "noreply@", "no-reply@", "donotreply@", "webmaster@",
)
GENERIC_BRAND_STOPWORDS = {
    "the", "and", "for", "of", "at", "in", "on", "llc", "inc", "corp",
    "child", "care", "childcare", "daycare", "day", "center", "centre",
    "learning", "academy", "preschool", "school", "schools", "early",
    "education", "educational", "development", "kids", "kidz", "little",
    "texas", "tx", "christian", "montessori", "prep", "preparatory",
}

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
)


def _build_http_session() -> requests.Session:
    sess = requests.Session()
    retries = Retry(
        total=2,
        backoff_factor=0.6,
        status_forcelist=[500, 502, 503, 504],
    )
    adapter = HTTPAdapter(pool_connections=12, pool_maxsize=12, max_retries=retries)
    sess.mount("https://", adapter)
    sess.mount("http://", adapter)
    sess.headers.update({"User-Agent": USER_AGENT})
    return sess


HTTP_SESSION = _build_http_session()


def _digits_only(raw: Optional[str]) -> str:
    return re.sub(r"\D+", "", str(raw or ""))


def _significant_brand_tokens(name: Optional[str]) -> List[str]:
    tokens = re.findall(r"[a-z0-9]+", str(name or "").lower())
    return [t for t in tokens if len(t) >= 3 and t not in GENERIC_BRAND_STOPWORDS]


def init_billing_tracker(conn: psycopg2.extensions.connection) -> None:
    """Ensures ApiBillingTracker table exists to enforce the $0.00 monthly cap."""
    with conn.cursor() as cur:
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS "ApiBillingTracker" (
                id SERIAL PRIMARY KEY,
                timestamp TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                service_name VARCHAR(100),
                endpoint VARCHAR(255),
                lead_id INTEGER,
                cost_usd NUMERIC(8, 4),
                status VARCHAR(50)
            );
            """
        )
    conn.commit()


def check_monthly_places_budget(
    conn: psycopg2.extensions.connection,
    monthly_cap: int = MONTHLY_PLACES_CAP,
) -> Tuple[bool, int, int]:
    """
    Enforces a hard monthly Google Places call cap so HWB stays inside Google's
    1,000 free calls/month tier ($0.00 out-of-pocket).
    Returns (allowed, used_this_month, monthly_cap).
    """
    try:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT COUNT(*)
                FROM "ApiBillingTracker"
                WHERE service_name = %s
                  AND timestamp >= DATE_TRUNC('month', CURRENT_TIMESTAMP);
                """,
                (PLACES_SERVICE_NAME,),
            )
            used = int(cur.fetchone()[0] or 0)
        return used < int(monthly_cap), used, int(monthly_cap)
    except Exception as exc:
        print(f"[ENRICH BUDGET] Read warning: {exc}", flush=True)
        return False, monthly_cap, monthly_cap


def record_places_usage(
    conn: psycopg2.extensions.connection,
    lead_id: int,
    status: str,
) -> None:
    """Logs every Places API (New) lookup to ApiBillingTracker ($0.00 free tier)."""
    try:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO "ApiBillingTracker"
                    (service_name, endpoint, lead_id, cost_usd, status)
                VALUES (%s, %s, %s, 0.0000, %s);
                """,
                (PLACES_SERVICE_NAME, "places:searchText", int(lead_id), status[:48]),
            )
        conn.commit()
    except Exception as exc:
        conn.rollback()
        print(f"[ENRICH BUDGET] Log warning: {exc}", flush=True)


def verify_mx_record(
    email_address: str,
    conn: Optional[psycopg2.extensions.connection] = None,
) -> bool:
    """
    Verifies recipient domain has valid DNS MX or mail host records and records
    status in EmailDomainHealth using the caller's active PostgreSQL connection.
    """
    if not email_address or "@" not in email_address:
        return False
    domain = email_address.split("@")[-1].strip().lower()
    if not domain or "." not in domain:
        return False

    has_mx = False
    status_str = "DEAD_DOMAIN_NO_MX"

    try:
        socket.getaddrinfo(domain, 25)
        has_mx = True
        status_str = "VALID_MX_HOST"
    except Exception:
        pass

    if not has_mx:
        try:
            tid = random.randint(1, 65534)
            header = struct.pack(">HHHHHH", tid, 0x0100, 1, 0, 0, 0)
            qname = (
                b"".join(
                    struct.pack("B", len(p)) + p.encode("ascii")
                    for p in domain.split(".")
                    if p
                )
                + b"\x00"
            )
            question = qname + struct.pack(">HH", 15, 1)
            sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            sock.settimeout(2.5)
            sock.sendto(header + question, ("8.8.8.8", 53))
            data, _ = sock.recvfrom(512)
            sock.close()
            if len(data) >= 12:
                _, flags, _, ancount, _, _ = struct.unpack(">HHHHHH", data[:12])
                rcode = flags & 0x000F
                if rcode == 0 and ancount > 0:
                    has_mx = True
                    status_str = "VALID_MX_RECORD"
                elif rcode == 3:
                    status_str = "NXDOMAIN"
        except Exception:
            pass

    owns_conn = conn is None
    active_conn = conn
    try:
        if owns_conn:
            active_conn = psycopg2.connect(DB_URL)
        with active_conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO "EmailDomainHealth" (domain, has_mx, mx_records, checked_at)
                VALUES (%s, %s, %s, CURRENT_TIMESTAMP)
                ON CONFLICT (domain) DO UPDATE SET
                    has_mx = EXCLUDED.has_mx,
                    mx_records = EXCLUDED.mx_records,
                    checked_at = CURRENT_TIMESTAMP;
                """,
                (domain, has_mx, status_str),
            )
        active_conn.commit()
    except Exception as exc:
        if active_conn:
            try:
                active_conn.rollback()
            except Exception:
                pass
        print(f"[ENRICH MX] Domain health log warning ({domain}): {exc}", flush=True)
    finally:
        if owns_conn and active_conn:
            active_conn.close()

    return has_mx


def is_valid_website(url: Optional[str]) -> bool:
    """Checks if URL is an official business domain rather than an aggregator/directory."""
    if not url or str(url).strip() in ("", "--"):
        return False
    parsed = urlparse(str(url).strip())
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        return False
    domain = parsed.netloc.lower()
    path = parsed.path.lower()
    if any(ex in domain for ex in EXCLUDED_DIRECTORY_DOMAINS):
        return False
    if any(
        ex in path
        for ex in (
            "/rankings/", "/preschool-rankings/", "/directory/",
            "/listing/", "/profile/", "/reviews/",
        )
    ):
        return False
    return True


def is_email_domain_consistent(email: str, website_url: Optional[str]) -> bool:
    """Verifies extracted email belongs to the facility or a standard owner inbox."""
    if not email or not website_url:
        return True
    email_domain = email.split("@")[-1].lower().strip()
    web_domain = urlparse(website_url).netloc.lower().replace("www.", "").strip()
    if any(
        prov in email_domain
        for prov in (
            "gmail.com", "yahoo.com", "myyahoo.com", "hotmail.com",
            "outlook.com", "icloud.com", "aol.com", "att.net", "sbcglobal.net",
        )
    ):
        return True
    if (
        email_domain == web_domain
        or email_domain.endswith("." + web_domain)
        or web_domain.endswith("." + email_domain)
    ):
        return True
    brand_token = email_domain.split(".")[0]
    if len(brand_token) >= 4 and brand_token in web_domain:
        return True
    return False


def verify_place_matches_lead(
    lead_name: str,
    lead_city: str,
    lead_phone: Optional[str],
    place: Dict[str, Any],
) -> Tuple[bool, str]:
    """
    Strict entity-verification gate preventing wrong-business website contamination.
    Requires EITHER:
      1. Matching 7-to-10 digit phone number, OR
      2. Matching city in formattedAddress AND at least one significant brand token overlap
         in displayName or websiteUri.
    """
    place_name = str(((place.get("displayName") or {}).get("text")) or "").strip()
    place_addr = str(place.get("formattedAddress") or "").strip().lower()
    place_phone = _digits_only(place.get("nationalPhoneNumber"))
    place_site = str(place.get("websiteUri") or "").strip().lower()

    lead_digits = _digits_only(lead_phone)
    if len(lead_digits) >= 10 and len(place_phone) >= 10:
        if lead_digits[-10:] == place_phone[-10:]:
            return True, "PHONE_EXACT_10"
    if len(lead_digits) >= 7 and len(place_phone) >= 7:
        if lead_digits[-7:] == place_phone[-7:]:
            if not lead_city or lead_city.lower() in place_addr:
                return True, "PHONE_7_AND_CITY"

    city_clean = str(lead_city or "").strip().lower()
    city_ok = bool(city_clean and city_clean in place_addr)
    if not city_ok:
        return False, "CITY_MISMATCH"

    lead_tokens = _significant_brand_tokens(lead_name)
    place_blob = f"{place_name.lower()} {place_site}"
    matched_tokens = [tok for tok in lead_tokens if tok in place_blob]
    if matched_tokens:
        return True, f"CITY_AND_BRAND({matched_tokens[0]})"

    # Fallback for generic names (e.g., "The Learning Experience" where all words are common)
    norm_lead = re.sub(r"[^a-z0-9]+", " ", str(lead_name or "").lower()).strip()
    norm_place = re.sub(r"[^a-z0-9]+", " ", place_name.lower()).strip()
    if norm_lead and (norm_lead in norm_place or norm_place in norm_lead):
        return True, "CITY_AND_FULL_NAME"

    return False, "BRAND_MISMATCH"


def load_umbrella_catalog(
    conn: psycopg2.extensions.connection,
) -> List[Dict[str, Any]]:
    """Loads CorporateUmbrellas & AIEmployeeStandingOrders for Tier 0 ($0.00) matching."""
    catalog: List[Dict[str, Any]] = []
    try:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT umbrella_name, matching_patterns, root_domains, cleaning_delivery_model
                FROM "CorporateUmbrellas";
                """
            )
            for u_name, patterns, domains, model in cur.fetchall():
                catalog.append(
                    {
                        "umbrella_name": str(u_name or "").strip(),
                        "patterns": [str(p).lower().strip() for p in (patterns or []) if p],
                        "domains": [str(d).lower().strip() for d in (domains or []) if d],
                        "model": str(model or "").strip() or None,
                    }
                )
    except Exception as exc:
        print(f"[ENRICH TIER-0] CorporateUmbrellas load note: {exc}", flush=True)

    try:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT umbrella_name, rule_payload
                FROM "AIEmployeeStandingOrders"
                WHERE is_active = TRUE;
                """
            )
            for u_name, payload in cur.fetchall():
                if not isinstance(payload, dict):
                    continue
                subs = [str(s).lower().strip() for s in (payload.get("sub_brands") or []) if s]
                doms = [str(d).lower().strip() for d in (payload.get("email_domains") or []) if d]
                catalog.append(
                    {
                        "umbrella_name": str(u_name or payload.get("umbrella_name") or "").strip(),
                        "patterns": subs,
                        "domains": doms,
                        "model": None,
                    }
                )
    except Exception as exc:
        print(f"[ENRICH TIER-0] StandingOrders load note: {exc}", flush=True)

    return catalog


def match_umbrella_tier0(
    center_name: str,
    website_url: Optional[str],
    catalog: List[Dict[str, Any]],
) -> Tuple[Optional[str], Optional[str]]:
    """Matches a daycare against known corporate umbrellas by domain or brand name."""
    name_low = str(center_name or "").lower()
    web_dom = (
        urlparse(website_url).netloc.lower().replace("www.", "").strip()
        if website_url and website_url.startswith("http")
        else ""
    )
    for entry in catalog:
        u_name = entry.get("umbrella_name")
        if not u_name:
            continue
        if web_dom and any(
            web_dom == d or web_dom.endswith("." + d) for d in entry.get("domains", [])
        ):
            return u_name, entry.get("model")
        if u_name.lower() in name_low and len(u_name) >= 5:
            return u_name, entry.get("model")
        for pat in entry.get("patterns", []):
            if len(pat) >= 5 and pat in name_low:
                return u_name, entry.get("model")
    return None, None


def lookup_place_google_api(
    center_name: str,
    city: str,
    address: Optional[str],
    phone: Optional[str],
) -> Tuple[Optional[Dict[str, Any]], str]:
    """
    Tier 1 Official Discovery: Queries Google Places API (New) Text Search with a
    minimal FieldMask and validates entity match via verify_place_matches_lead().
    Returns (verified_place_or_None, status_code).
    Status codes: 'MATCHED', 'NO_MATCH', 'MISSING_KEY', 'TRANSIENT_ERROR'.
    """
    api_key = (os.getenv("GOOGLE_MAPS_API_KEY") or "").strip()
    if not api_key:
        return None, "MISSING_KEY"

    clean_name = (
        str(center_name or "")
        .replace(" LLC", "")
        .replace(" Inc.", "")
        .replace(" Inc", "")
        .strip()
    )
    query_parts = [clean_name]
    if address and str(address).strip() not in ("", "--"):
        query_parts.append(str(address).strip())
    if city:
        query_parts.append(f"{city}, TX")
    text_query = " ".join(query_parts)

    url = "https://places.googleapis.com/v1/places:searchText"
    headers = {
        "Content-Type": "application/json",
        "X-Goog-Api-Key": api_key,
        "X-Goog-FieldMask": (
            "places.displayName,places.formattedAddress,"
            "places.nationalPhoneNumber,places.websiteUri,places.businessStatus"
        ),
    }
    payload = {"textQuery": text_query, "maxResultCount": 3}

    try:
        resp = HTTP_SESSION.post(url, headers=headers, json=payload, timeout=10)
        if resp.status_code == 429 or resp.status_code >= 500:
            return None, "TRANSIENT_ERROR"
        if resp.status_code != 200:
            print(
                f"    [PLACES WARNING] HTTP {resp.status_code}: {resp.text[:140]}",
                flush=True,
            )
            return None, "TRANSIENT_ERROR"
        places = resp.json().get("places") or []
        for place in places:
            ok, reason = verify_place_matches_lead(center_name, city, phone, place)
            if ok:
                place["_match_reason"] = reason
                return place, "MATCHED"
        return None, "NO_MATCH"
    except Exception as exc:
        print(f"    [PLACES EXCEPTION] {exc}", flush=True)
        return None, "TRANSIENT_ERROR"


def extract_email_from_website(
    base_url: str,
    conn: Optional[psycopg2.extensions.connection] = None,
) -> Optional[str]:
    """Tier 2: Crawls verified official website contact routes and MX-verifies emails."""
    parsed = urlparse(base_url)
    clean_path = parsed.path.rstrip("/")
    if clean_path and clean_path not in ("", "/"):
        paths_to_check = [
            clean_path,
            f"{clean_path}/contact",
            f"{clean_path}/contact-us",
            f"{clean_path}/about",
            "",
            "/contact",
            "/contact-us",
            "/about",
        ]
    else:
        paths_to_check = [
            "", "/contact", "/contact-us", "/about", "/about-us", "/our-team", "/staff"
        ]

    candidates: List[str] = []
    seen: set = set()

    for path in paths_to_check:
        target_url = urljoin(f"{parsed.scheme}://{parsed.netloc}", path)
        try:
            r = HTTP_SESSION.get(target_url, timeout=6)
            if r.status_code != 200:
                continue
            soup = BeautifulSoup(r.text, "lxml")

            for mailto in soup.select('a[href^="mailto:"]'):
                clean = (
                    mailto["href"].replace("mailto:", "").split("?")[0].strip().lower()
                )
                if (
                    "@" in clean
                    and clean not in seen
                    and not clean.endswith(IGNORE_EXTS)
                    and not any(d in clean for d in IGNORE_DOMAINS)
                    and not any(p in clean for p in DUMMY_EMAIL_PATTERNS)
                ):
                    seen.add(clean)
                    candidates.append(clean)

            for tag in soup(
                ["script", "style", "noscript", "svg", "form", "input", "select", "textarea"]
            ):
                tag.decompose()

            visible_text = soup.get_text(separator=" ")
            for raw_match in EMAIL_REGEX.findall(visible_text):
                clean = raw_match.strip().lower()
                if (
                    clean not in seen
                    and not clean.endswith(IGNORE_EXTS)
                    and not any(d in clean for d in IGNORE_DOMAINS)
                    and not any(p in clean for p in DUMMY_EMAIL_PATTERNS)
                ):
                    seen.add(clean)
                    candidates.append(clean)

            if candidates:
                break
        except Exception:
            continue

    for email in candidates:
        if is_email_domain_consistent(email, base_url) and verify_mx_record(email, conn=conn):
            return email
    return None


def _get_primary_ceo_chat_id() -> Optional[str]:
    """Safely extracts ONLY the first integer CEO chat_id from comma-separated env config."""
    raw = (
        os.getenv("TELEGRAM_CEO_CHAT_ID")
        or os.getenv("TELEGRAM_CHAT_ID")
        or ""
    ).strip()
    for part in raw.split(","):
        cleaned = part.strip()
        if cleaned.lstrip("-").isdigit():
            return cleaned
    return None


def dispatch_telegram_progress(
    stats: Dict[str, Any],
    highlights: List[Dict[str, str]],
    total_ready: int,
    total_leads: int,
    places_used: int,
    places_cap: int,
) -> bool:
    """Sends plain-text CEO summary honoring SIGMA_TESTING_MODE and single-ID parsing."""
    if os.getenv("SIGMA_TESTING_MODE") == "1":
        return False
    token = (os.getenv("TELEGRAM_BOT_TOKEN") or "").strip()
    chat_id = _get_primary_ceo_chat_id()
    if not token or not chat_id:
        return False

    pct = (
        (stats["emails_recovered"] / stats["processed"] * 100.0)
        if stats["processed"] > 0
        else 0.0
    )
    lines = [
        "📬 HWB Enterprise Daycare Enrichment Summary",
        "━━━━━━━━━━━━━━━━━━━━━",
        f"• Leads Checked: {stats['processed']}",
        f"• Umbrellas Matched (Tier 0): {stats['umbrellas_matched']}",
        f"• Verified Websites Found (Tier 1): {stats['websites_found']}",
        f"• Verified Direct Emails Found (Tier 2): {stats['emails_recovered']} ({pct:.1f}%)",
        f"• Permanently Closed Flagged: {stats['closed_flagged']}",
        f"• Transient Retries Queued: {stats['transient_errors']}",
        f"• Free Places Budget Used: {places_used}/{places_cap} this month ($0.00)",
        f"• Total Texas Daycares Ready (Email): {total_ready:,} / {total_leads:,}",
    ]
    if highlights:
        lines.append("")
        lines.append("TOP RECOVERED CONTACTS")
        for h in highlights[:6]:
            lines.append(f"- {h['name']} ({h['city']}): {h['email']}")

    url = f"https://api.telegram.org/bot{token}/sendMessage"
    try:
        res = HTTP_SESSION.post(
            url,
            json={
                "chat_id": chat_id,
                "text": "\n".join(lines),
                "disable_web_page_preview": True,
            },
            timeout=15,
        )
        return res.status_code == 200
    except Exception as exc:
        print(f"[ENRICH TELEGRAM] Dispatch warning: {exc}", flush=True)
        return False


def _log_enrichment_activity(
    conn: psycopg2.extensions.connection,
    lead_id: int,
    marker: str,
    detail: str,
) -> None:
    """Records a structured retry-aware enrichment marker in GlobalActivities."""
    with conn.cursor() as cur:
        cur.execute(
            """
            INSERT INTO "GlobalActivities"
                (parent_id, parent_type, activity_type, description)
            VALUES (%s, 'Lead', 'Autonomous Ingress', %s);
            """,
            (int(lead_id), f"[{marker}] {detail}"[:450]),
        )
    conn.commit()


def run_enrichment(
    limit: int = 50,
    min_capacity: int = 50,
    dfw_first: bool = True,
    since_date: Optional[str] = None,
    notify_telegram: bool = True,
) -> Dict[str, Any]:
    """Executes one bounded, $0.00-capped Enterprise 3-Tier daycare enrichment pass."""
    print("==================================================================", flush=True)
    print("--- HWB Enterprise 3-Tier Daycare Enrichment Engine v3.0 ---", flush=True)
    print(
        f"Limit: {limit} | Min Capacity: {min_capacity} | DFW First: {dfw_first} | Since: {since_date or 'ALL'}",
        flush=True,
    )
    print("==================================================================", flush=True)

    conn = psycopg2.connect(DB_URL)
    init_billing_tracker(conn)
    umbrella_catalog = load_umbrella_catalog(conn)

    dfw_sql = ", ".join(f"'{c}'" for c in DFW_PRIORITY_COUNTIES)
    order_clause = (
        f"CASE WHEN UPPER(TRIM(COALESCE(l.county, ''))) IN ({dfw_sql}) THEN 0 ELSE 1 END ASC, "
        "COALESCE(l.input_date, l.timestamp) DESC NULLS LAST, "
        "COALESCE(l.capacity, 0) DESC"
        if dfw_first
        else "COALESCE(l.capacity, 0) DESC, COALESCE(l.estimated_annual_value, 0) DESC"
    )

    since_clause = ""
    params: List[Any] = [int(min_capacity)]
    if since_date:
        since_clause = "AND COALESCE(l.input_date, l.timestamp) >= %s::date"
        params.append(since_date)
    params.append(int(limit))

    query = f"""
        SELECT l.id, l.center_name, l.city, l.county, l.website, l.phone,
               l.director, l.capacity, l.estimated_annual_value, l.address,
               l.umbrella_name
        FROM "Leads" l
        WHERE (
            l.industry = 'Child Care'
            OR l.facility_type = 'Child Care Center'
            OR l.lead_source ILIKE '%%daycare%%'
            OR l.lead_source ILIKE '%%CCL%%'
            OR l.lead_source ILIKE '%%Childcare%%'
        )
          AND (l.email IS NULL OR TRIM(l.email) = '' OR l.email = '--')
          AND COALESCE(l.status, '') NOT IN ('Closed', 'Archived', 'Disqualified')
          AND COALESCE(l.capacity, 0) >= %s
          {since_clause}
          AND NOT EXISTS (
              SELECT 1 FROM "GlobalActivities" ga
              WHERE ga.parent_id = l.id
                AND ga.parent_type = 'Lead'
                AND ga.activity_type = 'Autonomous Ingress'
                AND (
                    ga.description LIKE '[ENRICHED_EMAIL]%%'
                    OR (ga.description LIKE '[CONTACT_FORM_ONLY]%%' AND ga.timestamp >= NOW() - INTERVAL '90 days')
                    OR (ga.description LIKE '[NO_WEBSITE_FOUND]%%' AND ga.timestamp >= NOW() - INTERVAL '60 days')
                    OR (ga.description NOT LIKE '[%%' AND ga.timestamp >= NOW() - INTERVAL '180 days')
                )
          )
        ORDER BY {order_clause}
        LIMIT %s;
    """

    with conn.cursor() as cur:
        cur.execute(query, tuple(params))
        leads = cur.fetchall()

    stats: Dict[str, Any] = {
        "processed": 0,
        "umbrellas_matched": 0,
        "websites_found": 0,
        "emails_recovered": 0,
        "closed_flagged": 0,
        "transient_errors": 0,
        "budget_paused": False,
        "pipeline_value_unlocked": 0.0,
    }
    highlights: List[Dict[str, str]] = []

    if not leads:
        print("[ENRICH] Queue empty for requested criteria.", flush=True)
        conn.close()
        return stats

    print(f"[ENRICH] Fetched {len(leads)} prioritized leads for 3-tier enrichment.", flush=True)

    for idx, row in enumerate(leads, 1):
        (
            lead_id, name, city, county, site, phone,
            director, cap, val, addr, existing_umbrella,
        ) = row
        stats["processed"] += 1
        print(
            f"[{idx}/{len(leads)}] Lead #{lead_id}: {name} ({city}, {county} Co.) | Cap:{cap}",
            flush=True,
        )

        # Tier 0: Corporate Umbrella match ($0.00)
        if not existing_umbrella:
            u_name, u_model = match_umbrella_tier0(name, site, umbrella_catalog)
            if u_name:
                with conn.cursor() as cur:
                    cur.execute(
                        """
                        UPDATE "Leads"
                        SET umbrella_name = %s,
                            cleaning_delivery_model = COALESCE(NULLIF(cleaning_delivery_model, 'UNKNOWN'), %s)
                        WHERE id = %s;
                        """,
                        (u_name, u_model, lead_id),
                    )
                conn.commit()
                stats["umbrellas_matched"] += 1
                print(f"    -> [TIER-0 UMBRELLA] Linked to '{u_name}'", flush=True)

        # Tier 1: Official Google Places API (New) if website missing/invalid
        target_website = site if is_valid_website(site) else None
        if not target_website:
            budget_ok, used_mo, cap_mo = check_monthly_places_budget(conn)
            if not budget_ok:
                stats["budget_paused"] = True
                print(
                    f"    -> [FISCAL SHIELD] Monthly free Places cap reached ({used_mo}/{cap_mo}). Stopping Tier 1.",
                    flush=True,
                )
                break

            place, p_status = lookup_place_google_api(name, city, addr, phone)
            if p_status == "MISSING_KEY":
                print("    -> [TIER-1 SKIP] GOOGLE_MAPS_API_KEY missing in .env.", flush=True)
                stats["transient_errors"] += 1
                break
            record_places_usage(conn, lead_id, p_status)

            if p_status == "TRANSIENT_ERROR":
                stats["transient_errors"] += 1
                _log_enrichment_activity(
                    conn,
                    lead_id,
                    "TRANSIENT_ERROR",
                    "Google Places transient error; eligible for automatic retry.",
                )
                continue

            if place:
                if place.get("businessStatus") == "CLOSED_PERMANENTLY":
                    stats["closed_flagged"] += 1
                    _log_enrichment_activity(
                        conn,
                        lead_id,
                        "NO_WEBSITE_FOUND",
                        f"Google Places verified match ({place.get('_match_reason')}) reports CLOSED_PERMANENTLY.",
                    )
                    print("    -> [CLOSED FLAG] Google Places reports CLOSED_PERMANENTLY.", flush=True)
                    continue

                cand_site = place.get("websiteUri")
                if cand_site and is_valid_website(cand_site):
                    target_website = cand_site
                    stats["websites_found"] += 1
                    u_name, u_model = (
                        match_umbrella_tier0(name, target_website, umbrella_catalog)
                        if not existing_umbrella
                        else (None, None)
                    )
                    with conn.cursor() as cur:
                        cur.execute(
                            'UPDATE "Leads" SET website = %s WHERE id = %s;',
                            (target_website, lead_id),
                        )
                        if u_name:
                            cur.execute(
                                """
                                UPDATE "Leads"
                                SET umbrella_name = COALESCE(NULLIF(umbrella_name, ''), %s),
                                    cleaning_delivery_model = COALESCE(NULLIF(cleaning_delivery_model, 'UNKNOWN'), %s)
                                WHERE id = %s;
                                """,
                                (u_name, u_model, lead_id),
                            )
                            stats["umbrellas_matched"] += 1
                    conn.commit()
                    print(
                        f"    -> [TIER-1 VERIFIED] {target_website} ({place.get('_match_reason')})",
                        flush=True,
                    )
                else:
                    _log_enrichment_activity(
                        conn,
                        lead_id,
                        "NO_WEBSITE_FOUND",
                        f"Google Places match ({place.get('_match_reason')}) has no official website.",
                    )
                    print("    -> [TIER-1] Verified Place has no official website.", flush=True)
            else:
                _log_enrichment_activity(
                    conn,
                    lead_id,
                    "NO_WEBSITE_FOUND",
                    "Google Places returned no verified phone/city+brand match (60d recheck).",
                )
                print("    -> [TIER-1] No verified Place match (recheck in 60d).", flush=True)

        # Tier 2: Verified Official Website Contact Crawl + Single-Connection MX Check
        if target_website:
            recovered_email = extract_email_from_website(target_website, conn=conn)
            if recovered_email:
                with conn.cursor() as cur:
                    cur.execute(
                        """
                        UPDATE "Leads"
                        SET email = %s, updated_at = CURRENT_DATE
                        WHERE id = %s;
                        """,
                        (recovered_email, lead_id),
                    )
                conn.commit()
                _log_enrichment_activity(
                    conn,
                    lead_id,
                    "ENRICHED_EMAIL",
                    f"Recovered MX-verified email '{recovered_email}' from {target_website}.",
                )
                stats["emails_recovered"] += 1
                if val:
                    stats["pipeline_value_unlocked"] += float(val)
                highlights.append(
                    {"name": name, "city": city or "TX", "email": recovered_email}
                )
                print(f"    -> [TIER-2 EMAIL RECOVERED] {recovered_email} (MX OK)", flush=True)
            else:
                _log_enrichment_activity(
                    conn,
                    lead_id,
                    "CONTACT_FORM_ONLY",
                    f"Verified website '{target_website}' has no public direct email (90d recheck).",
                )
                print("    -> [TIER-2 FORM ONLY] Website verified; contact form only.", flush=True)

        time.sleep(0.6)

    _, used_mo, cap_mo = check_monthly_places_budget(conn)
    with conn.cursor() as cur:
        base_filter = (
            "(industry = 'Child Care' OR facility_type = 'Child Care Center' "
            "OR lead_source ILIKE '%daycare%' OR lead_source ILIKE '%CCL%' "
            "OR lead_source ILIKE '%Childcare%')"
        )
        cur.execute(f'SELECT COUNT(*) FROM "Leads" WHERE {base_filter};')
        total_leads = int(cur.fetchone()[0] or 0)
        cur.execute(
            f"SELECT COUNT(*) FROM \"Leads\" WHERE {base_filter} "
            "AND email IS NOT NULL AND TRIM(email) != '' AND TRIM(email) != '--' AND email LIKE '%@%.%';"
        )
        total_ready = int(cur.fetchone()[0] or 0)
    conn.close()

    print("==================================================================", flush=True)
    print(
        f"ENRICH SUMMARY: processed={stats['processed']} | umbrellas={stats['umbrellas_matched']} | "
        f"websites={stats['websites_found']} | emails={stats['emails_recovered']} | "
        f"closed={stats['closed_flagged']} | transient={stats['transient_errors']} | "
        f"places_mo={used_mo}/{cap_mo} ($0.00)",
        flush=True,
    )
    print("==================================================================", flush=True)

    if notify_telegram and stats["processed"] > 0:
        dispatch_telegram_progress(
            stats, highlights, total_ready, total_leads, used_mo, cap_mo
        )

    return stats


def main() -> int:
    parser = argparse.ArgumentParser(
        description="HWB Enterprise 3-Tier Daycare Contact Enrichment Engine v3.0"
    )
    parser.add_argument("legacy_limit", nargs="?", default=None)
    parser.add_argument("--limit", type=int, default=50)
    parser.add_argument("--min-capacity", type=int, default=50)
    parser.add_argument("--since", type=str, default=None, help="Filter input_date >= YYYY-MM-DD")
    parser.add_argument("--statewide-capacity-order", action="store_true")
    parser.add_argument("--no-telegram", action="store_true")
    args = parser.parse_args()

    effective_limit = args.limit
    if args.legacy_limit and str(args.legacy_limit).isdigit():
        effective_limit = int(args.legacy_limit)

    run_enrichment(
        limit=effective_limit,
        min_capacity=args.min_capacity,
        dfw_first=not args.statewide_capacity_order,
        since_date=args.since,
        notify_telegram=not args.no_telegram,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
