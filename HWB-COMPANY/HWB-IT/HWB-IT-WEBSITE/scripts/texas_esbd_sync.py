#!/usr/bin/env python3
"""
SigmaFidelity Texas ESBD (Electronic State Business Daily) Enterprise Miner.

Mines live open Texas state agency, university, ISD, and municipal janitorial,
custodial, carpet, and floor-care solicitations directly from the Texas
Comptroller public ESBD JSON API (txsmartbuy.gov/esbd), auto-downloads all
PDF/DOCX/XLSX attachments into PostgreSQL "BidDocuments" (BYTEA), detects
addenda into "BidAddenda", runs page-cited Gemini Go/No-Go review, and alerts
CEO Humberto Dominguez via Telegram for high-fit opportunities.
"""

from __future__ import annotations

import argparse
import datetime
import html
import os
import re
import sys
from typing import Any, Dict, List, Optional, Tuple
from zoneinfo import ZoneInfo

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

from core.services.institutional_bid_intelligence import (
    MAX_DOWNLOAD_BYTES,
    archive_expired_institutional_bids,
    ensure_enterprise_institutions_columns,
    review_institutional_bid,
    store_bid_document_bytes,
)
from scripts.sam_gov_sync import (
    classify_texas_ring,
    get_db_url,
    load_tx_subcontractor_ring_counts,
)

CENTRAL_TZ = ZoneInfo("America/Chicago")
ESBD_BASE = "https://www.txsmartbuy.gov/app/extensions/CPA/CPAMain/1.0.0/services/"
ESBD_LIST_URL = ESBD_BASE + "ESBD.Service.ss"
ESBD_DETAILS_URL = ESBD_BASE + "ESBD.Details.Service.ss"
ESBD_ORIGIN = "https://www.txsmartbuy.gov"
PORTAL_NAME = "Texas ESBD (TxSmartBuy)"

SEARCH_KEYWORDS = (
    "janitorial",
    "custodial",
    "floor care",
    "carpet cleaning",
    "post construction cleaning",
    "window cleaning",
)

# Exclude clearly non-cleaning construction/equipment-repair titles
EXCLUDE_TITLE_TERMS = (
    "equipment repair",
    "purchase and installation of carpet",
    "carpet replacement",
    "roof replacement",
    "parking lot",
    "hvac",
    "plumbing",
)

CLEANING_INCLUDE_TERMS = (
    "janitorial",
    "custodial",
    "cleaning",
    "housekeeping",
    "floor care",
    "floor maintenance",
    "carpet cleaning",
    "sanitation",
    "porter",
    "strip and wax",
)


def _strip_html(raw: str) -> str:
    txt = html.unescape(raw or "")
    txt = re.sub(r"<br\s*/?>", "\n", txt, flags=re.I)
    txt = re.sub(r"</p>|</div>|</li>", "\n", txt, flags=re.I)
    txt = re.sub(r"<[^>]+>", " ", txt)
    txt = re.sub(r"[ \t]+", " ", txt)
    txt = re.sub(r"\n{3,}", "\n\n", txt)
    return txt.strip()


def _parse_esbd_due_date(date_str: str, time_str: str) -> Optional[datetime.datetime]:
    ds = (date_str or "").strip()
    ts = (time_str or "3:00 PM").strip()
    if not ds:
        return None
    for fmt in ("%m/%d/%Y %I:%M %p", "%m/%d/%Y %H:%M", "%m/%d/%Y"):
        try:
            dt = datetime.datetime.strptime(
                f"{ds} {ts}" if "%H" in fmt or "%I" in fmt else ds,
                fmt,
            )
            if "%H" not in fmt and "%I" not in fmt:
                dt = dt.replace(hour=15, minute=0)
            return dt.replace(tzinfo=CENTRAL_TZ)
        except Exception:
            continue
    return None


def _is_relevant_cleaning_esbd(row: Dict[str, Any]) -> bool:
    title = (row.get("title") or "").lower()
    nigp = (row.get("nigpCodes") or "").lower()
    if any(ex in title for ex in EXCLUDE_TITLE_TERMS):
        return False
    if any(inc in title for inc in CLEANING_INCLUDE_TERMS):
        return True
    if "91039" in nigp or "91009" in nigp or "91025" in nigp:
        return any(inc in f"{title} {nigp}" for inc in CLEANING_INCLUDE_TERMS)
    return False


def fetch_open_texas_esbd(
    ring_partner_counts: Optional[Dict[int, int]] = None,
) -> List[Dict[str, Any]]:
    """Query live open Texas ESBD solicitations matching HWB cleaning services."""
    headers = {
        "User-Agent": "Mozilla/5.0 (compatible; HWB-GovCon-Sync/1.0)",
        "Content-Type": "application/json",
        "Accept": "application/json",
    }
    now_ct = datetime.datetime.now(CENTRAL_TZ)
    partner_map = ring_partner_counts or {}
    raw_by_id: Dict[str, Dict[str, Any]] = {}

    for kw in SEARCH_KEYWORDS:
        try:
            resp = requests.post(
                ESBD_LIST_URL,
                json={"page": 1, "status": "1", "keyword": kw},
                headers=headers,
                timeout=20,
            )
            if resp.status_code != 200:
                continue
            for item in resp.json().get("lines") or []:
                sid = str(item.get("solicitationId") or "").strip()
                if not sid or sid in raw_by_id:
                    continue
                if _is_relevant_cleaning_esbd(item):
                    raw_by_id[sid] = item
        except Exception as exc:
            print(f"[ESBD_SYNC] List query warning ({kw}): {exc}", flush=True)

    results: List[Dict[str, Any]] = []
    for sid, base_row in raw_by_id.items():
        details: Dict[str, Any] = {}
        try:
            rd = requests.get(
                ESBD_DETAILS_URL,
                params={"urlRoot": "esbd", "identification": sid},
                headers={"User-Agent": headers["User-Agent"]},
                timeout=20,
            )
            if rd.status_code == 200 and rd.text.strip().startswith("{"):
                parsed = rd.json()
                if not parsed.get("errorStatusCode"):
                    details = parsed
        except Exception as exc:
            print(f"[ESBD_SYNC] Details warning ({sid}): {exc}", flush=True)

        due_dt = _parse_esbd_due_date(
            details.get("responseDue") or base_row.get("responseDue") or "",
            details.get("responseTime") or base_row.get("responseTime") or "",
        )
        if due_dt is not None and due_dt < now_ct:
            continue

        title = str(details.get("title") or base_row.get("title") or sid).strip()
        agency = str(details.get("agencyName") or base_row.get("agencyName") or "Texas State Agency").strip()
        desc_plain = _strip_html(details.get("description") or "")
        addendum_plain = _strip_html(details.get("addendum") or "")
        nigp_codes = str(details.get("nigpCodes") or base_row.get("nigpCodes") or "").strip()

        # Infer city/zone from agency & description for 100-mile TX ring scoring
        ring_num, dist_mi, ring_label = classify_texas_ring(
            f"{agency} {title} {desc_plain[:400]}"
        )
        crew_count = partner_map.get(ring_num, 0)
        crew_note = (
            f"{crew_count} Registered 1099 Partners in Ring {ring_num}"
            if crew_count > 0
            else (
                "Direct DFW Self-Perform Zone"
                if ring_num == 1
                else f"0 Local 1099 Partners in Ring {ring_num} — Vet Local Crew"
            )
        )

        ext_url = str(details.get("url") or "").strip()
        rfp_url = ext_url or f"{ESBD_ORIGIN}/esbd/{sid}"
        status_name = str(details.get("statusName") or base_row.get("statusName") or "Posted").strip()
        status_label = "Active Solicitation"

        notes_text = (
            f"[{ring_label}] [{crew_note}] | ESBD Status: {status_name} | "
            f"Agency: {agency} | ESBD ID: {base_row.get('internalid', '')} | "
            f"NIGP: {nigp_codes.replace(chr(10), ' ')[:240]}"
        )

        results.append(
            {
                "solicitation_number": f"ESBD-{sid}"[:100],
                "raw_sid": sid,
                "internalid": str(base_row.get("internalid") or ""),
                "title": title[:255],
                "agency_name": agency[:255],
                "sector": "State of Texas / Public Entity (ESBD)",
                "portal_name": PORTAL_NAME,
                "portal_doc_id": str(base_row.get("internalid") or sid)[:100],
                "procurement_officer": str(details.get("contactName") or "").strip()[:150],
                "officer_email": str(details.get("contactEmail") or "").strip()[:150],
                "officer_phone": str(details.get("contactNumber") or "").strip()[:50],
                "bid_due_date": due_dt,
                "status": status_label,
                "compliance_status": f"TX ESBD ({status_name})"[:100],
                "rfp_url": rfp_url,
                "notes": notes_text,
                "description_plain": desc_plain,
                "addendum_plain": addendum_plain,
                "attachments": details.get("attachments") or [],
                "ring_num": ring_num,
                "ring_label": ring_label,
                "crew_note": crew_note,
            }
        )

    return sorted(results, key=lambda x: (x.get("ring_num") or 99, str(x.get("bid_due_date") or "")))


def _download_esbd_attachments(conn: Any, bid_id: int, opp: Dict[str, Any]) -> Dict[str, Any]:
    """Vault official ESBD description + all PDF/DOCX/XLSX attachments into PostgreSQL BYTEA."""
    downloaded = 0
    skipped = 0
    addenda = 0
    errors: List[str] = []
    raw_sid = opp["raw_sid"]

    # 1. Vault full official ESBD description + addendum text
    notice_body = (
        f"SOLICITATION: {raw_sid}\n"
        f"TITLE: {opp['title']}\n"
        f"AGENCY: {opp['agency_name']}\n"
        f"DUE: {opp.get('bid_due_date')}\n"
        f"CONTACT: {opp.get('procurement_officer')} | {opp.get('officer_email')} | {opp.get('officer_phone')}\n"
        f"PORTAL URL: {opp.get('rfp_url')}\n\n"
        f"=== DESCRIPTION ===\n{opp.get('description_plain') or 'See attached solicitation files.'}\n"
    )
    if opp.get("addendum_plain"):
        notice_body += f"\n=== ESBD ADDENDA LOG ===\n{opp['addendum_plain']}\n"

    _, is_new, _ = store_bid_document_bytes(
        conn=conn,
        institutional_bid_id=bid_id,
        filename=f"ESBD_{raw_sid}_Notice_Description.txt",
        file_bytes=notice_body.encode("utf-8"),
        source_url=f"{ESBD_ORIGIN}/esbd/{raw_sid}",
        mime_type="text/plain",
        notes="Official Texas ESBD notice description.",
        detect_addendum=False,
    )
    if is_new:
        downloaded += 1
    else:
        skipped += 1

    # 2. Log ESBD addendum banner if present
    if opp.get("addendum_plain"):
        src_key = f"esbd_add:{bid_id}:{abs(hash(opp['addendum_plain'])) % 10**9}"
        with conn.cursor() as cur:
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
                        issue_date, summary_of_changes, scope_impact,
                        is_acknowledged, source_email_id
                    ) VALUES (
                        'InstitutionalBid', %s, %s,
                        CURRENT_TIMESTAMP, %s, 'Review Required',
                        FALSE, %s
                    );
                    """,
                    (bid_id, f"ESBD-{anum:02d}", opp["addendum_plain"][:1200], src_key),
                )
                addenda += 1
        conn.commit()

    # 3. Download every PDF / DOCX / XLSX / TXT attachment (skip giant ZIPs > 20 MB)
    allowed_exts = {".pdf", ".docx", ".doc", ".xlsx", ".xls", ".txt", ".csv"}
    for att in opp.get("attachments") or []:
        furl = str(att.get("fileURL") or "").strip()
        fname = str(att.get("fileName") or "").strip()
        if not furl or not fname:
            continue
        ext = os.path.splitext(fname)[1].lower()
        if ext not in allowed_exts:
            continue
        full_url = furl if furl.startswith("http") else f"{ESBD_ORIGIN}{furl}"
        try:
            resp = requests.get(
                full_url,
                headers={"User-Agent": "Mozilla/5.0"},
                timeout=35,
                stream=True,
                allow_redirects=True,
            )
            if resp.status_code != 200:
                errors.append(f"{fname}: HTTP {resp.status_code}")
                continue
            chunks: List[bytes] = []
            tot = 0
            too_big = False
            for ch in resp.iter_content(chunk_size=65536):
                if ch:
                    tot += len(ch)
                    if tot > MAX_DOWNLOAD_BYTES:
                        too_big = True
                        break
                    chunks.append(ch)
            if too_big or tot == 0:
                continue
            _, is_new, is_add = store_bid_document_bytes(
                conn=conn,
                institutional_bid_id=bid_id,
                filename=fname,
                file_bytes=b"".join(chunks),
                source_url=full_url,
                mime_type=resp.headers.get("Content-Type") or "",
                notes=f"Auto-downloaded from Texas ESBD ({att.get('fileDescription') or 'Attachment'}).",
                detect_addendum=True,
            )
            if is_new:
                downloaded += 1
            else:
                skipped += 1
            if is_add:
                addenda += 1
        except Exception as exc:
            errors.append(f"{fname}: {exc}")

    return {"downloaded": downloaded, "skipped": skipped, "addenda": addenda, "errors": errors}


def _send_esbd_telegram_alerts(items: List[Dict[str, Any]]) -> int:
    if not items:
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
    for bid in items:
        verdict = str(bid.get("go_no_go") or "CONDITIONAL GO").upper()
        if verdict == "NO-GO" and not bid.get("_is_addendum_alert"):
            continue
        due_dt = bid.get("bid_due_date")
        due_str = due_dt.strftime("%m/%d/%Y %I:%M %p CST") if due_dt else "See Notice"
        msg = (
            f"🤠 *NEW TEXAS ESBD BID*\n"
            f"━━━━━━━━━━━━━━━━━━\n"
            f"✅ *Review:* `{verdict}` (Fit `{bid.get('fit_score', 0)}/100` | `{bid.get('docs_vaulted', 0)}` Docs)\n"
            f"🎯 *Zone:* `{bid.get('ring_label', 'TX')}`\n"
            f"👷 *1099 Crew Match:* {bid.get('crew_note', 'Verify')}\n"
            f"📄 *Solicitation:* `{bid['solicitation_number']}`\n"
            f"🏢 *Agency:* {bid['agency_name']}\n"
            f"🧹 *Title:* {bid['title']}\n"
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
            except Exception:
                pass
    return sent


def run_texas_esbd_sync(send_telegram: bool = True) -> Dict[str, Any]:
    """Execute full Texas ESBD Class 910 open bid discovery, BYTEA vaulting, and AI review."""
    print("--- SigmaFidelity Texas ESBD Enterprise Sync (Open TX State Bids) ---", flush=True)
    conn = psycopg2.connect(get_db_url())
    synced = 0
    new_bids: List[Dict[str, Any]] = []
    docs_vaulted = 0
    reviews_done = 0
    addenda_found = 0

    try:
        ensure_enterprise_institutions_columns(conn)
        archive_expired_institutional_bids(conn)
        ring_partners = load_tx_subcontractor_ring_counts(conn)
        opps = fetch_open_texas_esbd(ring_partner_counts=ring_partners)

        for opp in opps:
            with conn.cursor() as cur:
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
                bid_id, is_new = int(row[0]), bool(row[1])
            conn.commit()
            synced += 1
            opp["bid_id"] = bid_id

            dl = _download_esbd_attachments(conn, bid_id, opp)
            docs_vaulted += int(dl["downloaded"])
            addenda_found += int(dl["addenda"])

            with conn.cursor() as cur:
                cur.execute(
                    'SELECT review_updated_at, go_no_go, fit_score, source_attachment_count FROM "InstitutionalBids" WHERE id = %s;',
                    (bid_id,),
                )
                rstat = cur.fetchone()
            if rstat is None or rstat[0] is None or int(dl["downloaded"]) > 0:
                rev = review_institutional_bid(conn, bid_id)
                reviews_done += 1
                opp["go_no_go"] = rev.get("verdict")
                opp["fit_score"] = rev.get("fit_score")
                opp["docs_vaulted"] = len(rev.get("_documents_reviewed") or [])
            else:
                opp["go_no_go"] = rstat[1]
                opp["fit_score"] = rstat[2]
                opp["docs_vaulted"] = rstat[3]

            if is_new:
                new_bids.append(opp)
    finally:
        conn.close()

    alerts_sent = _send_esbd_telegram_alerts(new_bids) if send_telegram else 0
    print(
        f"[ESBD_SYNC] Complete: {synced} open TX bids synced ({len(new_bids)} new) | "
        f"Docs vaulted: {docs_vaulted} | AI reviews: {reviews_done} | "
        f"Addenda logged: {addenda_found} | Telegram alerts: {alerts_sent}",
        flush=True,
    )
    return {
        "status": "success",
        "synced_count": synced,
        "new_count": len(new_bids),
        "docs_vaulted": docs_vaulted,
        "reviews_done": reviews_done,
        "addenda_found": addenda_found,
        "telegram_alerts_sent": alerts_sent,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="SigmaFidelity Texas ESBD Enterprise Miner")
    parser.add_argument("--no-telegram", action="store_true", help="Skip Telegram alerts")
    args = parser.parse_args()
    run_texas_esbd_sync(send_telegram=not args.no_telegram)


if __name__ == "__main__":
    main()
