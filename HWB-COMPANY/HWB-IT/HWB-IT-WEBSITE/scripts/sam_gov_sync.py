"""
SigmaFidelity Federal Procurement Bridge: SAM.gov Active Texas Opportunities,
100-Mile Concentric Ring Scoring, Fast-Track Classification, 1099 Crew Matching,
and Entity Registration Sync Engine.

Standard: HWB-QMS-7.8, HWB-QMS-8.9 & HWB-QMS-9.5
Authority: George (Systems Architect) | Approved: Humberto Dominguez (CEO)
"""

import argparse
import datetime
import math
import os
import re
import sys
from typing import Any, Dict, List, Optional, Tuple

import psycopg2
import requests
from dotenv import load_dotenv

APP_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
PROJECT_ROOT = os.path.abspath(os.path.join(APP_DIR, "../../.."))
if APP_DIR not in sys.path:
    sys.path.insert(0, APP_DIR)

for env_candidate in (
    os.path.join(PROJECT_ROOT, ".env"),
    os.path.join(APP_DIR, ".env"),
    "/app/.env",
):
    if os.path.exists(env_candidate):
        load_dotenv(env_candidate, override=False)

OPPORTUNITIES_ENDPOINT = "https://api.sam.gov/opportunities/v2/search"
ENTITY_ENDPOINT = "https://api.sam.gov/entity-information/v3/entities"
PORTAL_NAME = "SAM.gov Federal Opportunities"

HWB_UEI = "WLKCCBGQ9389"
# Anchor point: HWB Cleaning Services LLC North Texas HQ (McKinney / DFW)
HWB_HQ_LAT = 33.1972
HWB_HQ_LON = -96.6397

PRIMARY_NAICS = "561720"
SECONDARY_NAICS = "561210"
JANITORIAL_KEYWORDS = (
    "janitorial",
    "custodial",
    "housekeeping",
    "cleaning",
    "floor care",
    "carpet",
    "sanitation",
    "environmental services",
    "porter",
)

# Verified Texas cities & federal installation coordinates (lat, lon)
TEXAS_CITY_COORDS: Dict[str, Tuple[float, float]] = {
    # Ring 1 (0-100 mi from DFW HQ)
    "mckinney": (33.1972, -96.6397),
    "plano": (33.0198, -96.6989),
    "frisco": (33.1507, -96.8236),
    "allen": (33.1032, -96.6706),
    "prosper": (33.2362, -96.8011),
    "richardson": (32.9483, -96.7299),
    "garland": (32.9126, -96.6389),
    "carrollton": (32.9537, -96.8903),
    "lewisville": (33.0462, -96.9942),
    "denton": (33.2148, -97.1331),
    "dallas": (32.7767, -96.7970),
    "irving": (32.8140, -96.9489),
    "mesquite": (32.7668, -96.5992),
    "grand prairie": (32.7460, -96.9978),
    "arlington": (32.7357, -97.1081),
    "fort worth": (32.7555, -97.3308),
    "nas jrb": (32.7692, -97.4415),
    "carswell": (32.7692, -97.4415),
    "dfw": (32.8998, -97.0403),
    "north texas": (32.8998, -96.9000),
    "ntx": (32.8998, -96.9000),
    "lavon": (33.0273, -96.4339),
    "rockwall": (32.9312, -96.4597),
    "sherman": (33.6357, -96.6089),
    "denison": (33.7557, -96.5367),
    "greenville": (33.1384, -96.1108),
    "waxahachie": (32.3865, -96.8483),
    "mansfield": (32.5632, -97.1417),
    "weatherford": (32.7593, -97.7972),
    "corsicana": (32.0954, -96.4689),
    "paris": (33.6609, -95.5555),
    # Ring 2 (100-200 mi)
    "tyler": (32.3513, -95.3011),
    "waco": (31.5493, -97.1467),
    "longview": (32.5007, -94.7405),
    "wichita falls": (33.9137, -98.4934),
    "sheppard": (33.9888, -98.4919),
    "temple": (31.0982, -97.3428),
    "killeen": (31.1171, -97.7278),
    "fort hood": (31.1349, -97.7756),
    "fort cavazos": (31.1349, -97.7756),
    "texarkana": (33.4251, -94.0477),
    "red river": (33.4382, -94.2944),
    "abilene": (32.4487, -99.7331),
    "dyess": (32.4208, -99.8546),
    "bryan": (30.6744, -96.3700),
    "college station": (30.6280, -96.3344),
    "round rock": (30.5083, -97.6789),
    "georgetown": (30.6333, -97.6772),
    # Ring 3 (200-300 mi)
    "austin": (30.2672, -97.7431),
    "san marcos": (29.8833, -97.9414),
    "houston": (29.7604, -95.3698),
    "sugar land": (29.6197, -95.6349),
    "seabrook": (29.5641, -95.0255),
    "galveston": (29.3013, -94.7977),
    "beaumont": (30.0802, -94.1266),
    "port arthur": (29.8850, -93.9399),
    "san antonio": (29.4241, -98.4936),
    "fort sam houston": (29.4480, -98.4525),
    "jbsa": (29.4480, -98.4525),
    "lackland": (29.3866, -98.6179),
    "randolph": (29.5297, -98.2789),
    "san angelo": (31.4638, -100.4370),
    "goodfellow": (31.4301, -100.4050),
    # Ring 4 (300-400 mi)
    "lubbock": (33.5779, -101.8552),
    "amarillo": (35.2220, -101.8313),
    "midland": (31.9973, -102.0779),
    "odessa": (31.8457, -102.3676),
    "corpus christi": (27.8006, -97.3964),
    "del rio": (29.3627, -100.8968),
    "laughlin": (29.3595, -100.7779),
    "laredo": (27.5036, -99.5076),
    "eagle pass": (28.7091, -100.4995),
    # Ring 5 (400+ mi)
    "edinburg": (26.3017, -98.1633),
    "mcallen": (26.2034, -98.2300),
    "pharr": (26.1948, -98.1836),
    "harlingen": (26.1906, -97.6961),
    "brownsville": (25.9017, -97.4975),
    "el paso": (31.7619, -106.4850),
    "fort bliss": (31.8123, -106.4213),
}

OUT_OF_STATE_BASES = (
    "fort benning",
    "fort moore",
    "fort stewart",
    "fort leonard wood",
    "fort gordon",
    "fort eisenhower",
    "fort gillem",
    "ft gillem",
    "fort bragg",
    "fort liberty",
    "fort campbell",
    "fort drum",
    "fort carson",
    "fort riley",
    "fort knox",
    "king salmon",
    "morristown",
    "south florida",
)

US_NON_TX_STATES = {
    "AL", "AK", "AZ", "AR", "CA", "CO", "CT", "DE", "FL", "GA", "HI", "ID",
    "IL", "IN", "IA", "KS", "KY", "LA", "ME", "MD", "MA", "MI", "MN", "MS",
    "MO", "MT", "NE", "NV", "NH", "NJ", "NM", "NY", "NC", "ND", "OH", "OK",
    "OR", "PA", "RI", "SC", "SD", "TN", "UT", "VT", "VA", "WA", "WV", "WI",
    "WY", "DC", "PR", "GU", "VI",
}


def get_db_url() -> str:
    """Returns PostgreSQL connection URL from environment."""
    return os.getenv(
        "DATABASE_URL",
        "postgresql://hwbdev:hwbpassword@db:5432/hwb_dev_db",
    )


def get_sam_api_key() -> Optional[str]:
    """Returns SAM_API_KEY strictly from environment."""
    key = (os.getenv("SAM_API_KEY") or "").strip()
    return key or None


def haversine_miles(lat1: float, lon1: float, lat2: float, lon2: float) -> int:
    """Calculates straight-line distance in miles between two lat/lon points."""
    r_miles = 3958.8
    phi1, phi2 = math.radians(lat1), math.radians(lat2)
    dphi = math.radians(lat2 - lat1)
    dlam = math.radians(lon2 - lon1)
    a = (
        math.sin(dphi / 2.0) ** 2
        + math.cos(phi1) * math.cos(phi2) * math.sin(dlam / 2.0) ** 2
    )
    return int(round(2.0 * r_miles * math.atan2(math.sqrt(a), math.sqrt(1.0 - a))))


def classify_texas_ring(location_text: str) -> Tuple[int, Optional[int], str]:
    """
    Maps a Texas city/title into concentric 100-mile rings from McKinney HQ.
    Returns (ring_number, distance_miles, ring_label).
    """
    text_lower = (location_text or "").lower()
    best_dist: Optional[int] = None

    for city_key, (lat, lon) in TEXAS_CITY_COORDS.items():
        if re.search(rf"\b{re.escape(city_key)}\b", text_lower):
            dist = haversine_miles(HWB_HQ_LAT, HWB_HQ_LON, lat, lon)
            if best_dist is None or dist < best_dist:
                best_dist = dist

    if best_dist is None:
        return 0, None, "TX RING TBD"
    if best_dist <= 100:
        return 1, best_dist, f"RING 1 ({best_dist} mi | 0-100 mi)"
    if best_dist <= 200:
        return 2, best_dist, f"RING 2 ({best_dist} mi | 100-200 mi)"
    if best_dist <= 300:
        return 3, best_dist, f"RING 3 ({best_dist} mi | 200-300 mi)"
    if best_dist <= 400:
        return 4, best_dist, f"RING 4 ({best_dist} mi | 300-400 mi)"
    return 5, best_dist, f"RING 5 ({best_dist} mi | 400+ mi)"


def classify_fast_track_tier(notice_type: str, title: str) -> str:
    """Labels fast-turn federal bids vs early Sources Sought vs formal RFPs."""
    nt = (notice_type or "").lower()
    tl = (title or "").lower()
    if "combined" in nt or "rfq" in tl or "interim" in tl or "emergency" in tl:
        return "FAST-TRACK COMBINED / RFQ"
    if "sources sought" in nt or "presolicitation" in nt or "market survey" in tl:
        return "EARLY SOURCES SOUGHT"
    return "STANDARD SOLICITATION"


def load_tx_subcontractor_ring_counts(conn: Any) -> Dict[int, int]:
    """Counts active/vetting Texas 1099 subcontractor partners per 100-mile ring."""
    ring_counts: Dict[int, int] = {1: 0, 2: 0, 3: 0, 4: 0, 5: 0}
    try:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT COALESCE(city, ''), COALESCE(coverage_counties, ''), COALESCE(state, '')
                FROM "SubcontractorPartners"
                WHERE COALESCE(status, '') NOT IN ('Rejected', 'Archived', 'Blocked');
                """
            )
            for city, counties, state in cur.fetchall():
                st_upper = (state or "").strip().upper()
                if st_upper and st_upper not in ("TX", "TEXAS"):
                    continue
                blob = f"{city} {counties}".lower()
                matched_rings = set()
                for city_key, (lat, lon) in TEXAS_CITY_COORDS.items():
                    if re.search(rf"\b{re.escape(city_key)}\b", blob):
                        dist = haversine_miles(HWB_HQ_LAT, HWB_HQ_LON, lat, lon)
                        ring = min(5, max(1, (dist // 100) + 1))
                        matched_rings.add(ring)
                for r in matched_rings:
                    ring_counts[r] = ring_counts.get(r, 0) + 1
    except Exception as exc:
        print(f"[SAM_SYNC] 1099 partner ring lookup skipped: {exc}", flush=True)
    return ring_counts


def _extract_pop_state_city(opp: Dict[str, Any]) -> Tuple[str, str]:
    """Extracts normalized Place-of-Performance state code and city name."""
    pop = opp.get("placeOfPerformance") or {}
    state_raw = pop.get("state")
    if isinstance(state_raw, dict):
        pop_state = str(state_raw.get("code") or "").strip().upper()
    else:
        pop_state = str(state_raw or "").strip().upper()

    city_raw = pop.get("city")
    if isinstance(city_raw, dict):
        pop_city = str(city_raw.get("name") or "").strip()
    else:
        pop_city = str(city_raw or "").strip()

    return pop_state, pop_city


def is_true_texas_opportunity(opp: Dict[str, Any]) -> Tuple[bool, int, Optional[int], str, str]:
    """
    Validates that the physical job site is genuinely in Texas and maps it to a
    100-mile concentric ring from McKinney HQ.
    Returns (is_tx, ring_num, dist_mi, ring_label, location_label).
    """
    pop_state, pop_city = _extract_pop_state_city(opp)
    title = str(opp.get("title") or "").strip()
    title_lower = title.lower()

    if pop_state == "TX":
        loc = f"{pop_city}, TX" if pop_city else "Texas (Statewide)"
    elif pop_state in US_NON_TX_STATES:
        return False, 0, None, "", ""
    else:
        if any(base in title_lower for base in OUT_OF_STATE_BASES):
            return False, 0, None, "", ""
        tx_pattern = re.search(r"(,\s*tx\b|\btexas\b|\bntx\b|\bdfw\b)", title_lower)
        if not tx_pattern:
            return False, 0, None, "", ""
        loc = f"{pop_city}, TX" if pop_city else "Texas (Title Verified)"

    ring_num, dist_mi, ring_label = classify_texas_ring(f"{pop_city} {title}")
    return True, ring_num, dist_mi, ring_label, loc


def parse_sam_datetime(raw_value: Optional[str]) -> Optional[datetime.datetime]:
    """Parses SAM.gov ISO timestamps or MM/DD/YYYY dates into aware UTC/local dt."""
    if not raw_value:
        return None
    val = str(raw_value).strip()
    if not val:
        return None
    try:
        iso_val = val.replace("Z", "+00:00")
        dt = datetime.datetime.fromisoformat(iso_val)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=datetime.timezone.utc)
        return dt
    except ValueError:
        pass
    for fmt in ("%Y-%m-%d", "%m/%d/%Y"):
        try:
            dt = datetime.datetime.strptime(val[:10], fmt)
            return dt.replace(tzinfo=datetime.timezone.utc)
        except ValueError:
            continue
    return None


def is_open_opportunity(
    opp: Dict[str, Any],
    now_utc: datetime.datetime,
    include_recent_closed: bool = False,
) -> Tuple[bool, Optional[datetime.datetime]]:
    """Checks whether a SAM.gov notice is active and still open for response."""
    active_flag = str(opp.get("active") or "").strip().lower()
    if active_flag and active_flag not in ("yes", "true", "1"):
        return False, None

    due_dt = parse_sam_datetime(opp.get("responseDeadLine"))
    if due_dt is not None:
        if due_dt >= now_utc:
            return True, due_dt
        if include_recent_closed:
            cutoff = now_utc - datetime.timedelta(days=30)
            return due_dt >= cutoff, due_dt
        return False, due_dt

    posted_dt = parse_sam_datetime(opp.get("postedDate"))
    if posted_dt is not None and (now_utc - posted_dt).days <= 30:
        return True, None
    return False, None


def _matches_janitorial_scope(naics: str, opp: Dict[str, Any]) -> bool:
    """Keeps all NAICS 561720 notices and janitorial-related NAICS 561210 notices."""
    if naics == PRIMARY_NAICS:
        return True
    title = str(opp.get("title") or "").lower()
    return any(kw in title for kw in JANITORIAL_KEYWORDS)


def fetch_sam_opportunities(
    api_key: str,
    days: int = 60,
    max_pages: int = 5,
    include_recent_closed: bool = False,
    ring_partner_counts: Optional[Dict[int, int]] = None,
) -> List[Dict[str, Any]]:
    """
    Fetches national NAICS 561720 & 561210 notices and filters strictly to
    open, true Texas Place-of-Performance opportunities scored by 100-mile ring.
    """
    now_utc = datetime.datetime.now(datetime.timezone.utc)
    today = datetime.date.today()
    posted_from = (today - datetime.timedelta(days=days)).strftime("%m/%d/%Y")
    posted_to = today.strftime("%m/%d/%Y")
    partner_map = ring_partner_counts or {}

    verified: Dict[str, Dict[str, Any]] = {}

    for naics in (PRIMARY_NAICS, SECONDARY_NAICS):
        offset = 0
        for _ in range(max_pages):
            params = {
                "api_key": api_key,
                "ncode": naics,
                "postedFrom": posted_from,
                "postedTo": posted_to,
                "ptype": "o,k,p,r",
                "limit": 100,
                "offset": offset,
            }
            resp = requests.get(OPPORTUNITIES_ENDPOINT, params=params, timeout=25)
            if resp.status_code == 429:
                print("[SAM_SYNC] Rate limit hit (HTTP 429); stopping scan.", flush=True)
                return list(verified.values())
            if resp.status_code != 200:
                print(
                    f"[SAM_SYNC] NAICS {naics} returned HTTP {resp.status_code}",
                    flush=True,
                )
                break

            payload = resp.json()
            rows = payload.get("opportunitiesData") or []
            total = int(payload.get("totalRecords") or 0)

            for opp in rows:
                if not _matches_janitorial_scope(naics, opp):
                    continue
                is_tx, ring_num, dist_mi, ring_label, loc_label = (
                    is_true_texas_opportunity(opp)
                )
                if not is_tx:
                    continue
                is_open, due_dt = is_open_opportunity(
                    opp,
                    now_utc=now_utc,
                    include_recent_closed=include_recent_closed,
                )
                if not is_open:
                    continue

                sol_num = str(
                    opp.get("solicitationNumber") or opp.get("noticeId") or ""
                ).strip()
                if not sol_num:
                    continue

                notice_id = str(opp.get("noticeId") or "").strip()
                title = str(opp.get("title") or "Federal Custodial Opportunity").strip()
                poc_list = opp.get("pointOfContact") or []
                primary_poc = (
                    poc_list[0] if isinstance(poc_list, list) and poc_list else {}
                )

                notice_type = str(
                    opp.get("type") or opp.get("baseType") or "Solicitation"
                ).strip()
                speed_tier = classify_fast_track_tier(notice_type, title)
                set_aside = str(
                    opp.get("typeOfSetAsideDescription")
                    or opp.get("typeOfSetAside")
                    or "Full & Open / Unrestricted"
                ).strip()
                agency_raw = str(
                    opp.get("fullParentPathName") or "U.S. Federal Agency"
                ).strip()
                agency_parts = [
                    p.strip().title() for p in agency_raw.split(".") if p.strip()
                ]
                agency_clean = (
                    " — ".join(agency_parts[:2])[:250]
                    if agency_parts
                    else "U.S. Federal Agency"
                )

                rfp_url = str(opp.get("uiLink") or "").strip()
                if not rfp_url and notice_id:
                    rfp_url = f"https://sam.gov/opp/{notice_id}/view"

                status_label = (
                    "Active Solicitation"
                    if "solicitation" in notice_type.lower()
                    and "presolicitation" not in notice_type.lower()
                    else "Presolicitation / Sources Sought"
                )
                days_due_str = "Open / TBD"
                if due_dt is not None:
                    days_left = (due_dt - now_utc).days
                    days_due_str = (
                        f"Due in {days_left}d" if days_left >= 0 else "Closed"
                    )
                    if due_dt < now_utc:
                        status_label = "Recently Closed (Reference)"

                crew_count = partner_map.get(ring_num, 0)
                crew_note = (
                    f"{crew_count} Registered 1099 Partners in Ring {ring_num}"
                    if crew_count > 0
                    else (
                        "Direct DFW Self-Perform Zone"
                        if ring_num == 1
                        else f"0 Local 1099 Partners in Ring {ring_num} — Vet Local Crew Before Bidding"
                    )
                )

                posted_str = str(opp.get("postedDate") or "").strip()
                notes_text = (
                    f"[{ring_label}] [{speed_tier}] [{days_due_str}] "
                    f"[{crew_note}] | Location: {loc_label} | NAICS: {naics} | "
                    f"Notice Type: {notice_type} | Set-Aside: {set_aside} | "
                    f"Posted: {posted_str} | SAM Notice ID: {notice_id}"
                )

                verified[sol_num] = {
                    "solicitation_number": sol_num[:100],
                    "title": title[:255],
                    "agency_name": agency_clean,
                    "sector": f"Federal Government (NAICS {naics})",
                    "portal_name": PORTAL_NAME,
                    "portal_doc_id": notice_id[:100],
                    "procurement_officer": str(
                        primary_poc.get("fullName") or ""
                    ).strip()[:150],
                    "officer_email": str(primary_poc.get("email") or "").strip()[:150],
                    "officer_phone": str(primary_poc.get("phone") or "").strip()[:50],
                    "bid_due_date": due_dt,
                    "status": status_label[:50],
                    "compliance_status": set_aside[:100],
                    "rfp_url": rfp_url,
                    "notes": notes_text,
                    "ring_num": ring_num,
                    "dist_mi": dist_mi,
                    "ring_label": ring_label,
                    "speed_tier": speed_tier,
                    "crew_note": crew_note,
                    "location_label": loc_label,
                    "resource_links": list(opp.get("resourceLinks") or []),
                    "description_url": str(opp.get("description") or "").strip(),
                }

            offset += len(rows)
            if not rows or offset >= total:
                break

    return sorted(
        verified.values(),
        key=lambda x: (x.get("ring_num") or 99, x.get("dist_mi") or 9999),
    )


def upsert_sam_opportunities(
    conn: Any,
    opportunities: List[Dict[str, Any]],
) -> Tuple[int, List[Dict[str, Any]], List[Dict[str, Any]]]:
    """
    Upserts verified Texas SAM.gov opportunities into PostgreSQL "InstitutionalBids".
    Returns (total_synced, newly_inserted_list, due_date_amendments_list).
    Zero placeholder square footage or budgets.
    """
    newly_inserted: List[Dict[str, Any]] = []
    amendments_detected: List[Dict[str, Any]] = []
    synced = 0

    with conn.cursor() as cur:
        for opp in opportunities:
            # Capture prior due date for automated amendment/extension detection
            cur.execute(
                'SELECT id, bid_due_date, status FROM "InstitutionalBids" WHERE solicitation_number = %s;',
                (opp["solicitation_number"],),
            )
            prior_row = cur.fetchone()
            prior_due = prior_row[1] if prior_row else None

            cur.execute(
                """
                INSERT INTO "InstitutionalBids" (
                    solicitation_number, title, agency_name, sector, portal_name,
                    portal_doc_id, procurement_officer, officer_email, officer_phone,
                    cleanable_sqft, facilities_count, published_budget, hwb_bid_total,
                    monthly_base_rate, annual_base_rate, hourly_porter_rate,
                    bid_due_date, status, compliance_status, rfp_url, notes, tenant_id
                ) VALUES (
                    %(solicitation_number)s, %(title)s, %(agency_name)s, %(sector)s,
                    %(portal_name)s, %(portal_doc_id)s, %(procurement_officer)s,
                    %(officer_email)s, %(officer_phone)s,
                    0, 1, 0.00, 0.00, 0.00, 0.00, 0.00,
                    %(bid_due_date)s, %(status)s, %(compliance_status)s,
                    %(rfp_url)s, %(notes)s, 1
                )
                ON CONFLICT (solicitation_number) DO UPDATE SET
                    title = EXCLUDED.title,
                    agency_name = EXCLUDED.agency_name,
                    portal_doc_id = COALESCE(NULLIF(EXCLUDED.portal_doc_id, ''), "InstitutionalBids".portal_doc_id),
                    procurement_officer = COALESCE(NULLIF(EXCLUDED.procurement_officer, ''), "InstitutionalBids".procurement_officer),
                    officer_email = COALESCE(NULLIF(EXCLUDED.officer_email, ''), "InstitutionalBids".officer_email),
                    officer_phone = COALESCE(NULLIF(EXCLUDED.officer_phone, ''), "InstitutionalBids".officer_phone),
                    bid_due_date = COALESCE(EXCLUDED.bid_due_date, "InstitutionalBids".bid_due_date),
                    status = CASE
                        WHEN "InstitutionalBids".status ILIKE 'In Progress%%'
                          OR "InstitutionalBids".status IN ('Submitted', 'Awarded')
                        THEN "InstitutionalBids".status
                        ELSE EXCLUDED.status
                    END,
                    compliance_status = EXCLUDED.compliance_status,
                    rfp_url = COALESCE(NULLIF(EXCLUDED.rfp_url, ''), "InstitutionalBids".rfp_url),
                    notes = EXCLUDED.notes,
                    updated_at = CURRENT_TIMESTAMP
                RETURNING id, (xmax = 0) AS is_new;
                """,
                opp,
            )
            row = cur.fetchone()
            bid_id = int(row[0])
            is_new = bool(row[1])
            opp["bid_id"] = bid_id
            synced += 1
            if is_new:
                newly_inserted.append(opp)
            elif (
                prior_due is not None
                and opp.get("bid_due_date") is not None
                and abs((opp["bid_due_date"] - prior_due).total_seconds()) >= 3600
            ):
                src_key = f"sam_due:{bid_id}:{opp['bid_due_date'].strftime('%Y%m%d%H%M')}"
                cur.execute(
                    'SELECT id FROM "BidAddenda" WHERE institutional_bid_id = %s AND source_email_id = %s LIMIT 1;',
                    (bid_id, src_key),
                )
                if not cur.fetchone():
                    cur.execute(
                        'SELECT COUNT(*) FROM "BidAddenda" WHERE institutional_bid_id = %s;',
                        (bid_id,),
                    )
                    anum = int(cur.fetchone()[0] or 0) + 1
                    cur.execute(
                        """
                        INSERT INTO "BidAddenda" (
                            bid_type, institutional_bid_id, addendum_number,
                            issue_date, revised_bid_due_date, summary_of_changes,
                            scope_impact, is_acknowledged, source_email_id
                        ) VALUES (
                            'InstitutionalBid', %s, %s,
                            CURRENT_TIMESTAMP, %s, %s,
                            'Schedule Change', FALSE, %s
                        );
                        """,
                        (
                            bid_id,
                            f"SAM-DUE-{anum:02d}",
                            opp["bid_due_date"],
                            f"SAM.gov response deadline changed from {prior_due.strftime('%m/%d/%Y %I:%M %p')} to {opp['bid_due_date'].strftime('%m/%d/%Y %I:%M %p')}.",
                            src_key,
                        ),
                    )
                    amendments_detected.append(opp)

    conn.commit()
    return synced, newly_inserted, amendments_detected


def sync_hwb_entity_registration(conn: Any, api_key: str) -> Optional[Dict[str, Any]]:
    """
    Checks HWB Cleaning Services LLC's live SAM.gov entity registration status
    and updates "GovernmentPrograms" (SAM_SDB) and "SigmaVault" metadata.
    """
    try:
        resp = requests.get(
            ENTITY_ENDPOINT,
            params={"api_key": api_key, "ueiSAM": HWB_UEI},
            timeout=20,
        )
        if resp.status_code != 200:
            print(
                f"[SAM_ENTITY] Entity API returned HTTP {resp.status_code}",
                flush=True,
            )
            return None

        entities = resp.json().get("entityData") or []
        active_reg = None
        active_ent = None
        for ent in entities:
            reg = ent.get("entityRegistration") or {}
            if str(reg.get("registrationStatus") or "").lower() == "active":
                active_reg = reg
                active_ent = ent
                break
        if not active_reg and entities:
            active_ent = entities[0]
            active_reg = active_ent.get("entityRegistration") or {}
        if not active_reg:
            return None

        uei = str(active_reg.get("ueiSAM") or HWB_UEI).strip()
        cage = str(active_reg.get("cageCode") or "").strip()
        reg_status = str(active_reg.get("registrationStatus") or "Unknown").strip()
        exp_date = str(active_reg.get("registrationExpirationDate") or "").strip()
        act_date = str(active_reg.get("activationDate") or "").strip()
        gs = ((active_ent or {}).get("assertions") or {}).get("goodsAndServices") or {}
        primary_naics = str(gs.get("primaryNaics") or "").strip()
        gpc_flag = (
            ((active_ent or {}).get("coreData") or {})
            .get("financialInformation", {})
            .get("creditCardUsage")
            or "N"
        )

        summary_note = (
            f"Active on SAM.gov. UEI: {uei} | CAGE: {cage} | Primary NAICS: {primary_naics} | "
            f"Accepts GPC Card: {gpc_flag} | Status: {reg_status} | "
            f"Activated: {act_date} | Renewal Due: {exp_date}."
        )

        with conn.cursor() as cur:
            cur.execute(
                """
                UPDATE "GovernmentPrograms"
                SET status = %s,
                    notes = %s,
                    updated_at = CURRENT_TIMESTAMP
                WHERE program_code = 'SAM_SDB';
                """,
                (
                    "Active / Verified"
                    if reg_status.lower() == "active"
                    else f"SAM {reg_status}",
                    summary_note,
                ),
            )
            if exp_date:
                cur.execute(
                    """
                    INSERT INTO "SigmaVault" (
                        key_name, secret_value, expiration_date, status, last_rotated, notes
                    ) VALUES (
                        'SAM_GOV_ENTITY_REG',
                        %s,
                        %s::date,
                        %s,
                        NOW(),
                        %s
                    )
                    ON CONFLICT (key_name) DO UPDATE SET
                        secret_value = EXCLUDED.secret_value,
                        expiration_date = EXCLUDED.expiration_date,
                        status = EXCLUDED.status,
                        last_rotated = NOW(),
                        notes = EXCLUDED.notes;
                    """,
                    (
                        f"UEI:{uei}|CAGE:{cage}",
                        exp_date[:10],
                        "ACTIVE" if reg_status.lower() == "active" else reg_status.upper(),
                        f"HWB Cleaning Services LLC SAM.gov Entity Registration (Primary NAICS {primary_naics}, GPC {gpc_flag}, Expires {exp_date}).",
                    ),
                )
        conn.commit()
        return {
            "uei": uei,
            "cage": cage,
            "primary_naics": primary_naics,
            "gpc_card": gpc_flag,
            "status": reg_status,
            "activation_date": act_date,
            "expiration_date": exp_date,
        }
    except Exception as exc:
        print(f"[SAM_ENTITY] Entity sync warning: {exc}", flush=True)
        return None


def send_new_sam_bid_telegram_alerts(new_bids: List[Dict[str, Any]]) -> int:
    """Sends concise Telegram alerts with 100-mile ring & 1099 crew match info."""
    if not new_bids:
        return 0
    try:
        from core.services.notification_service import (
            _is_testing_mode,
            get_active_telegram_recipients,
        )
    except Exception:
        return 0

    if _is_testing_mode():
        return 0

    bot_token = (os.getenv("TELEGRAM_BOT_TOKEN") or "").strip()
    chat_ids = get_active_telegram_recipients()
    if not bot_token or not chat_ids:
        return 0

    sent = 0
    for bid in new_bids:
        verdict = str(bid.get("go_no_go") or "CONDITIONAL GO").upper()
        if verdict == "NO-GO" and not bid.get("_is_addendum_alert"):
            continue
        due_dt = bid.get("bid_due_date")
        due_str = due_dt.strftime("%m/%d/%Y %I:%M %p UTC") if due_dt else "See Notice"
        header = (
            "🚨 *SAM.GOV BID ADDENDUM / AMENDMENT*"
            if bid.get("_is_addendum_alert")
            else "🏛️ *NEW SAM.GOV TEXAS BID*"
        )
        msg = (
            f"{header}\n"
            f"━━━━━━━━━━━━━━━━━━\n"
            f"✅ *Review:* `{verdict}` (Fit `{bid.get('fit_score', 0)}/100` | `{bid.get('docs_vaulted', 0)}` Docs)\n"
            f"🎯 *Zone:* `{bid.get('ring_label', 'TX')}`\n"
            f"⚡ *Speed:* {bid.get('speed_tier', 'Solicitation')}\n"
            f"👷 *1099 Crew Match:* {bid.get('crew_note', 'Verify')}\n"
            f"📄 *Solicitation:* `{bid['solicitation_number']}`\n"
            f"🏢 *Agency:* {bid['agency_name']}\n"
            f"🧹 *Title:* {bid['title']}\n"
            f"📍 *Location:* {bid.get('location_label', 'TX')}\n"
            f"🏷️ *Set-Aside:* {bid['compliance_status']}\n"
            f"⏰ *Due:* {due_str}\n"
            f"🔗 {bid['rfp_url']}"
        )
        for cid in chat_ids:
            try:
                r = requests.post(
                    f"https://api.telegram.org/bot{bot_token}/sendMessage",
                    json={"chat_id": cid, "text": msg, "parse_mode": "Markdown"},
                    timeout=10,
                )
                if r.status_code == 200:
                    sent += 1
            except Exception as exc:
                print(f"[SAM_SYNC] Telegram notice error for {cid}: {exc}", flush=True)
    return sent


def run_sam_sync(
    days: int = 60,
    send_telegram: bool = True,
    include_recent_closed: bool = False,
) -> Dict[str, Any]:
    """Master entrypoint for SAM.gov Texas 100-mile ring opportunities, doc vaulting, AI review & entity sync."""
    api_key = get_sam_api_key()
    if not api_key:
        print("[SAM_SYNC] SAM_API_KEY is not configured in environment.", flush=True)
        return {"status": "error", "reason": "missing_api_key"}

    from core.services.institutional_bid_intelligence import (
        archive_expired_institutional_bids,
        download_sam_attachments,
        ensure_enterprise_institutions_columns,
        review_institutional_bid,
    )

    print(
        f"--- SigmaFidelity SAM.gov Enterprise Sync (TX 100-Mile Rings, Docs Vault & AI Review, {days}d) ---",
        flush=True,
    )

    conn = psycopg2.connect(get_db_url())
    docs_downloaded = 0
    reviews_completed = 0
    addenda_alerts: List[Dict[str, Any]] = []
    try:
        ensure_enterprise_institutions_columns(conn)
        expired_archived = archive_expired_institutional_bids(conn)
        ring_partners = load_tx_subcontractor_ring_counts(conn)
        opportunities = fetch_sam_opportunities(
            api_key=api_key,
            days=days,
            include_recent_closed=include_recent_closed,
            ring_partner_counts=ring_partners,
        )
        synced_count, new_bids, due_amendments = upsert_sam_opportunities(conn, opportunities)
        addenda_alerts.extend([{**b, "_is_addendum_alert": True} for b in due_amendments])

        # Vault attachments & run page-cited Go/No-Go review on each synced open bid
        for opp in opportunities:
            bid_id = opp.get("bid_id")
            if not bid_id:
                continue
            dl = download_sam_attachments(
                conn=conn,
                institutional_bid_id=bid_id,
                solicitation_number=opp["solicitation_number"],
                resource_links=opp.get("resource_links") or [],
                description_url=opp.get("description_url") or "",
                api_key=api_key,
            )
            docs_downloaded += int(dl.get("downloaded") or 0)
            if dl.get("addenda_detected"):
                addenda_alerts.append({**opp, "_is_addendum_alert": True})

            with conn.cursor() as cur:
                cur.execute(
                    'SELECT review_updated_at, go_no_go, fit_score, source_attachment_count FROM "InstitutionalBids" WHERE id = %s;',
                    (bid_id,),
                )
                rstat = cur.fetchone()
            needs_review = (
                rstat is None
                or rstat[0] is None
                or int(dl.get("downloaded") or 0) > 0
            )
            if needs_review:
                rev = review_institutional_bid(conn, bid_id)
                reviews_completed += 1
                opp["go_no_go"] = rev.get("verdict")
                opp["fit_score"] = rev.get("fit_score")
                opp["docs_vaulted"] = len(rev.get("_documents_reviewed") or [])
            else:
                opp["go_no_go"] = rstat[1]
                opp["fit_score"] = rstat[2]
                opp["docs_vaulted"] = rstat[3]

        entity_info = sync_hwb_entity_registration(conn, api_key)
    finally:
        conn.close()

    alerts_sent = 0
    if send_telegram and (new_bids or addenda_alerts):
        alerts_sent = send_new_sam_bid_telegram_alerts(new_bids + addenda_alerts)

    print(
        f"[SAM_SYNC] Complete: {synced_count} active TX bids synced ({len(new_bids)} new) | "
        f"Docs vaulted: {docs_downloaded} | AI reviews: {reviews_completed} | "
        f"Expired archived: {expired_archived} | Addenda alerts: {len(addenda_alerts)} | "
        f"Telegram alerts: {alerts_sent} | Entity: {entity_info}",
        flush=True,
    )
    return {
        "status": "success",
        "synced_count": synced_count,
        "new_count": len(new_bids),
        "new_bids": [b["solicitation_number"] for b in new_bids],
        "docs_downloaded": docs_downloaded,
        "reviews_completed": reviews_completed,
        "expired_archived": expired_archived,
        "addenda_alerts": len(addenda_alerts),
        "ring_partners": ring_partners,
        "telegram_alerts_sent": alerts_sent,
        "entity": entity_info,
    }


def main() -> None:
    parser = argparse.ArgumentParser(
        description="SigmaFidelity SAM.gov Texas 100-Mile Ring & Entity Sync"
    )
    parser.add_argument(
        "--days",
        type=int,
        default=60,
        help="Posted lookback window in days (default: 60)",
    )
    parser.add_argument(
        "--no-telegram",
        action="store_true",
        help="Skip Telegram alert notifications",
    )
    parser.add_argument(
        "--include-recent-closed",
        action="store_true",
        help="Also include notices closed within the last 30 days for reference",
    )
    args = parser.parse_args()
    run_sam_sync(
        days=args.days,
        send_telegram=not args.no_telegram,
        include_recent_closed=args.include_recent_closed,
    )


if __name__ == "__main__":
    main()
