#!/usr/bin/env python3
"""
SigmaFidelity Outlook Portal Bid & Addendum Monitor (Microsoft Graph API).

Watches HWB's Microsoft 365 Outlook mailboxes (hdominguez@hwbcleaning.com and
mrondinella@hwbcleaning.com) for official bid invitations, walkthrough notices,
and addenda from IonWave / Euna, TIPS-USA, BuyBoard, Bonfire, NTTA, and Texas
ISDs/cities—zero brittle portal password scraping.

Automatically vaults email text + PDF/DOCX/XLSX attachments into PostgreSQL
"BidDocuments" (BYTEA), logs addenda into "BidAddenda" (deduped by Graph
message ID), runs page-cited Gemini Go/No-Go review, and alerts CEO on Telegram.
"""

from __future__ import annotations

import argparse
import base64
import datetime
import html
import os
import re
import sys
from typing import Any, Dict, List, Optional

import msal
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
    ensure_enterprise_institutions_columns,
    review_institutional_bid,
    store_bid_document_bytes,
)
from scripts.sam_gov_sync import get_db_url

WATCHED_MAILBOXES = (
    "hdominguez@hwbcleaning.com",
    "mrondinella@hwbcleaning.com",
)

# Official procurement portal sender domains
PORTAL_DOMAINS = (
    "ionwave.net",
    "tips-usa.com",
    "tipsconstruction.com",
    "buyboard.com",
    "bonfirehub.com",
    "gobonfire.com",
    "ntta.org",
    "bidnetdirect.com",
    "publicpurchase.com",
    "periscopeholdings.com",
    "txsmartbuy.gov",
    "txsmartbuy.com",
    "eunasolutions.com",
)

# Ignore password resets, OTP codes, and generic admin emails
IGNORE_SUBJECT_RE = re.compile(
    r"(password reset|user name retrieval|one[- ]time password|otp|"
    r"tin match|registration submitted|work in progress|verify your email|"
    r"interested in doing business|welcome to|account activated)",
    re.I,
)

BID_ACTION_RE = re.compile(
    r"(bid invitation|new bid|solicitation|rfp|rfq|csp|ifb|itb|addend|amendment|"
    r"pre-?bid|walkthrough|weekly opportunities|event\s*#?\s*\d{4,}|"
    r"janitorial|custodial|floor covering|cleaning services)",
    re.I,
)

ADDENDUM_RE = re.compile(r"(addend|amendment|revised due|q\s*&\s*a|change notice)", re.I)

SOL_NUM_RE = re.compile(
    r"\b((?:RFP|RFQ|CSP|IFB|ITB|EVENT|TIPS)[\s#-]*[A-Z0-9-]*\d[A-Z0-9-]{2,12}|\d{6})\b",
    re.I,
)


def _get_graph_token() -> Optional[str]:
    cid = (os.getenv("GRAPH_API_PROD_APPLICATION_ID") or "").strip()
    csec = (os.getenv("GRAPH_API_PROD_SECRET_VALUE") or "").strip()
    tid = (os.getenv("GRAPH_API_PROD_TENANT_ID") or "").strip()
    if not (cid and csec and tid):
        return None
    app = msal.ConfidentialClientApplication(
        cid,
        authority=f"https://login.microsoftonline.com/{tid}",
        client_credential=csec,
    )
    res = app.acquire_token_for_client(scopes=["https://graph.microsoft.com/.default"])
    return res.get("access_token")


def _clean_html(raw: str) -> str:
    txt = html.unescape(raw or "")
    txt = re.sub(r"<style.*?</style>|<script.*?</script>", " ", txt, flags=re.I | re.S)
    txt = re.sub(r"<br\s*/?>|</p>|</div>|</tr>", "\n", txt, flags=re.I)
    txt = re.sub(r"<[^>]+>", " ", txt)
    txt = re.sub(r"[ \t]+", " ", txt)
    txt = re.sub(r"\n{3,}", "\n\n", txt)
    return txt.strip()


def _detect_portal_label(sender_email: str, body_text: str) -> str:
    low = f"{sender_email} {body_text[:400]}".lower()
    if "tips-usa" in low or "tips.ionwave" in low:
        return "TIPS / IonWave e-Bidding"
    if "ionwave" in low or "euna" in low:
        return "IonWave / Euna Supplier Portal"
    if "buyboard" in low:
        return "TASB BuyBoard Vendor Portal"
    if "bonfire" in low:
        return "Bonfire Procurement Hub"
    if "ntta.org" in low:
        return "NTTA Marketplace"
    if "txsmartbuy" in low:
        return "Texas ESBD (TxSmartBuy)"
    return "Public Portal Email Alert"


def _extract_portal_link(raw_html: str) -> str:
    for m in re.finditer(r'https?://[^\s"\'<>]+', raw_html or ""):
        u = m.group(0).rstrip(".,;)")
        low = u.lower()
        if any(k in low for k in ("ionwave.net", "tips-usa.com", "bonfirehub.com", "buyboard.com", "ntta", "txsmartbuy")):
            if not any(skip in low for skip in ("unsubscribe", "logo", ".png", ".jpg", ".gif", "privacy")):
                return u[:500]
    return ""


def _fetch_message_attachments(
    mbox: str, msg_id: str, headers: Dict[str, str]
) -> List[Dict[str, Any]]:
    try:
        r = requests.get(
            f"https://graph.microsoft.com/v1.0/users/{mbox}/messages/{msg_id}/attachments",
            headers=headers,
            timeout=20,
        )
        if r.status_code != 200:
            return []
        return r.json().get("value") or []
    except Exception:
        return []


def run_outlook_portal_monitor(days: int = 14, send_telegram: bool = True) -> Dict[str, Any]:
    """Scan HWB Outlook mailboxes for official portal bid invitations & addenda."""
    print(f"--- SigmaFidelity Outlook Portal Bid Monitor (Last {days}d) ---", flush=True)
    token = _get_graph_token()
    if not token:
        print("[PORTAL_MAIL] Microsoft Graph token unavailable.", flush=True)
        return {"status": "error", "reason": "missing_graph_token"}

    headers = {"Authorization": f"Bearer {token}", "Accept": "application/json"}
    cutoff = (
        datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(days=days)
    ).strftime("%Y-%m-%dT%H:%M:%SZ")

    conn = psycopg2.connect(get_db_url())
    processed_msgs = 0
    bids_ingested = 0
    addenda_logged = 0
    docs_vaulted = 0
    seen_msg_keys = set()

    try:
        ensure_enterprise_institutions_columns(conn)
        for mbox in WATCHED_MAILBOXES:
            r = requests.get(
                f"https://graph.microsoft.com/v1.0/users/{mbox}/messages",
                headers=headers,
                params={
                    "$filter": f"receivedDateTime ge {cutoff}",
                    "$select": "id,internetMessageId,subject,from,receivedDateTime,body,hasAttachments",
                    "$top": 50,
                    "$orderby": "receivedDateTime desc",
                },
                timeout=20,
            )
            if r.status_code != 200:
                print(f"[PORTAL_MAIL] Mailbox {mbox} returned HTTP {r.status_code}", flush=True)
                continue

            for msg in r.json().get("value") or []:
                imsg_id = str(msg.get("internetMessageId") or msg.get("id") or "").strip()
                if not imsg_id or imsg_id in seen_msg_keys:
                    continue
                seen_msg_keys.add(imsg_id)

                subj = str(msg.get("subject") or "").strip()
                frm_obj = (msg.get("from") or {}).get("emailAddress") or {}
                sender_email = str(frm_obj.get("address") or "").strip().lower()
                sender_name = str(frm_obj.get("name") or "").strip()

                if not any(dom in sender_email for dom in PORTAL_DOMAINS):
                    continue
                if IGNORE_SUBJECT_RE.search(subj):
                    continue

                body_html = str((msg.get("body") or {}).get("content") or "")
                body_plain = _clean_html(body_html)
                if not BID_ACTION_RE.search(f"{subj} {body_plain[:800]}"):
                    continue

                processed_msgs += 1
                portal_label = _detect_portal_label(sender_email, body_plain)
                portal_link = _extract_portal_link(body_html)
                rec_dt = str(msg.get("receivedDateTime") or "")[:10]

                # Match solicitation number if mentioned
                m_sol = SOL_NUM_RE.search(f"{subj} {body_plain[:600]}")
                sol_num = (
                    re.sub(r"\s+", "-", m_sol.group(1).upper().strip("#"))
                    if m_sol
                    else f"MAIL-{abs(hash(imsg_id)) % 10**7}"
                )

                with conn.cursor() as cur:
                    # Check if this exact solicitation or email already exists
                    cur.execute(
                        """
                        SELECT id, solicitation_number FROM "InstitutionalBids"
                        WHERE solicitation_number = %s
                           OR solicitation_number ILIKE %s
                           OR portal_doc_id = %s
                        LIMIT 1;
                        """,
                        (sol_num, f"%{sol_num}%", imsg_id[:100]),
                    )
                    existing = cur.fetchone()
                    if existing:
                        bid_id = int(existing[0])
                        sol_num = str(existing[1])
                    else:
                        cur.execute(
                            """
                            INSERT INTO "InstitutionalBids" (
                                solicitation_number, title, agency_name, sector, portal_name,
                                portal_doc_id, procurement_officer, officer_email,
                                cleanable_sqft, facilities_count, published_budget,
                                hwb_bid_total, monthly_base_rate, annual_base_rate, hourly_porter_rate,
                                status, compliance_status, rfp_url, notes, tenant_id
                            ) VALUES (
                                %s, %s, %s, 'Public Portal / Cooperative', %s,
                                %s, %s, %s,
                                0, 1, 0.00, 0.00, 0.00, 0.00, 0.00,
                                'Opportunity Scouting', 'Auto-Captured via Outlook Portal Monitor',
                                %s, %s, 1
                            ) RETURNING id;
                            """,
                            (
                                sol_num[:100],
                                subj[:255],
                                (sender_name or portal_label)[:255],
                                portal_label[:100],
                                imsg_id[:100],
                                sender_name[:150],
                                sender_email[:150],
                                portal_link,
                                f"[Outlook Auto-Capture {rec_dt} from {sender_email}] {body_plain[:500]}",
                            ),
                        )
                        bid_id = int(cur.fetchone()[0])
                        bids_ingested += 1
                conn.commit()

                # Vault email notice text into BidDocuments (BYTEA)
                email_doc = (
                    f"FROM: {sender_name} <{sender_email}>\n"
                    f"DATE: {msg.get('receivedDateTime')}\n"
                    f"SUBJECT: {subj}\n"
                    f"PORTAL: {portal_label}\n"
                    f"LINK: {portal_link}\n\n"
                    f"{body_plain}\n"
                )
                _, is_new_doc, _ = store_bid_document_bytes(
                    conn=conn,
                    institutional_bid_id=bid_id,
                    filename=f"Portal_Email_{rec_dt}_{sol_num}.txt",
                    file_bytes=email_doc.encode("utf-8"),
                    source_url=portal_link,
                    mime_type="text/plain",
                    notes=f"Auto-captured from {mbox} ({sender_email}).",
                    detect_addendum=False,
                )
                if is_new_doc:
                    docs_vaulted += 1

                # Download any PDF/DOCX/XLSX attachments on the email
                if msg.get("hasAttachments"):
                    allowed = {".pdf", ".docx", ".doc", ".xlsx", ".xls", ".txt", ".csv"}
                    for att in _fetch_message_attachments(mbox, msg["id"], headers):
                        if att.get("@odata.type") != "#microsoft.graph.fileAttachment":
                            continue
                        aname = str(att.get("name") or "")
                        if os.path.splitext(aname)[1].lower() not in allowed:
                            continue
                        raw_b64 = att.get("contentBytes")
                        if not raw_b64:
                            continue
                        raw_bytes = base64.b64decode(raw_b64)
                        if not raw_bytes or len(raw_bytes) > MAX_DOWNLOAD_BYTES:
                            continue
                        _, is_new_a, is_add_a = store_bid_document_bytes(
                            conn=conn,
                            institutional_bid_id=bid_id,
                            filename=aname,
                            file_bytes=raw_bytes,
                            mime_type=str(att.get("contentType") or ""),
                            notes=f"Email attachment from {sender_email} ({rec_dt}).",
                            detect_addendum=True,
                        )
                        if is_new_a:
                            docs_vaulted += 1
                        if is_add_a:
                            addenda_logged += 1

                # Log addendum record if subject/body announces an addendum
                if ADDENDUM_RE.search(subj):
                    with conn.cursor() as cur:
                        cur.execute(
                            'SELECT id FROM "BidAddenda" WHERE institutional_bid_id = %s AND source_email_id = %s LIMIT 1;',
                            (bid_id, imsg_id[:250]),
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
                                (bid_id, f"MAIL-{anum:02d}", f"{subj} — {body_plain[:400]}", imsg_id[:250]),
                            )
                            addenda_logged += 1
                    conn.commit()

                if is_new_doc:
                    review_institutional_bid(conn, bid_id)
    finally:
        conn.close()

    print(
        f"[PORTAL_MAIL] Complete: {processed_msgs} portal notices processed | "
        f"New bids: {bids_ingested} | Docs vaulted: {docs_vaulted} | Addenda logged: {addenda_logged}",
        flush=True,
    )
    return {
        "status": "success",
        "processed_messages": processed_msgs,
        "bids_ingested": bids_ingested,
        "docs_vaulted": docs_vaulted,
        "addenda_logged": addenda_logged,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="SigmaFidelity Outlook Portal Bid Monitor")
    parser.add_argument("--days", type=int, default=14, help="Lookback window in days (default: 14)")
    parser.add_argument("--no-telegram", action="store_true", help="Skip Telegram alerts")
    args = parser.parse_args()
    run_outlook_portal_monitor(days=args.days, send_telegram=not args.no_telegram)


if __name__ == "__main__":
    main()
