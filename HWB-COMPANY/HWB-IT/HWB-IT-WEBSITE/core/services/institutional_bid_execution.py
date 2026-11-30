"""
HWB Cleaning Services LLC — Institutional Bid Execution & Proposal Builder (Phase 4)
Zero new database tables; reuses InstitutionalBids, BidDocuments (BYTEA),
BidAddenda, BidRFIs, PendingOutbox, GlobalActivities, and Microsoft Graph Calendar.
"""

from __future__ import annotations

import datetime
import html as _html
import io
import json
import os
import re
import zipfile
from typing import Any, Dict, List, Optional, Tuple
from xml.sax.saxutils import escape as _xml_escape
from zoneinfo import ZoneInfo

from openpyxl import Workbook
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter

from core.services.calendar_service import create_calendar_event
from core.services.estimator import (
    calculate_institutional_bid,
    calculate_municipal_cluster_bid,
)
from core.services.institutional_bid_intelligence import store_bid_document_bytes

CENTRAL_TZ = ZoneInfo("America/Chicago")

HWB_STANDARD_PACKET_CHECKLIST: List[Dict[str, Any]] = [
    {
        "id": "std_w9",
        "label": "Signed IRS Form W-9 (HWB Cleaning Services LLC)",
        "category": "Standard Packet",
        "done": False,
    },
    {
        "id": "std_coi",
        "label": "Certificate of Insurance (COI — $2M GL / Auto / Umbrella)",
        "category": "Standard Packet",
        "done": False,
    },
    {
        "id": "std_sam",
        "label": "SAM.gov Active Registration Confirmation (UEI WLKCCBGQ9389 / CAGE 880P5)",
        "category": "Standard Packet",
        "done": True,
    },
    {
        "id": "std_cap",
        "label": "HWB 2026 Capability Statement & Local Texas Operations Profile",
        "category": "Standard Packet",
        "done": False,
    },
]


def _load_bid_full(conn: Any, bid_id: int) -> Optional[Dict[str, Any]]:
    """Loads full InstitutionalBid record with parsed ai_review_json."""
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT id, solicitation_number, title, agency_name, sector, portal_name,
                   procurement_officer, officer_email, officer_phone,
                   contract_term_months, facilities_count, cleanable_sqft,
                   published_budget, hwb_bid_total, monthly_base_rate, annual_base_rate,
                   pre_bid_datetime, site_walk_datetime, questions_due_date, bid_due_date,
                   status, go_no_go, fit_score, ai_review_json, rfp_url, notes
            FROM "InstitutionalBids"
            WHERE id = %s;
            """,
            (bid_id,),
        )
        r = cur.fetchone()
    if not r:
        return None
    ai_rev = r[23]
    if isinstance(ai_rev, str):
        try:
            ai_rev = json.loads(ai_rev)
        except Exception:
            ai_rev = {}
    if not isinstance(ai_rev, dict):
        ai_rev = {}
    return {
        "id": r[0],
        "solicitation_number": r[1] or f"IB-{r[0]}",
        "title": r[2] or "Commercial Cleaning Services Solicitation",
        "agency_name": r[3] or "Public Agency",
        "sector": r[4] or "Public Facilities",
        "portal_name": r[5] or "Public Procurement Portal",
        "procurement_officer": r[6] or "",
        "officer_email": r[7] or "",
        "officer_phone": r[8] or "",
        "contract_term_months": int(r[9] or 24),
        "facilities_count": int(r[10] or 1),
        "cleanable_sqft": float(r[11] or 0.0),
        "published_budget": float(r[12] or 0.0),
        "hwb_bid_total": float(r[13] or 0.0),
        "monthly_base_rate": float(r[14] or 0.0),
        "annual_base_rate": float(r[15] or 0.0),
        "pre_bid_datetime": r[16],
        "site_walk_datetime": r[17],
        "questions_due_date": r[18],
        "bid_due_date": r[19],
        "status": r[20] or "Active Solicitation",
        "go_no_go": r[21] or "PENDING REVIEW",
        "fit_score": int(r[22] or 0),
        "ai_review_json": ai_rev,
        "rfp_url": r[24] or "",
        "notes": r[25] or "",
    }


def _save_execution_state(
    conn: Any,
    bid_id: int,
    ai_review: Dict[str, Any],
    exec_state: Dict[str, Any],
    new_status: Optional[str] = None,
) -> None:
    """Persists _bid_execution inside InstitutionalBids.ai_review_json (zero new tables)."""
    merged = dict(ai_review or {})
    merged["_bid_execution"] = exec_state
    with conn.cursor() as cur:
        if new_status:
            cur.execute(
                """
                UPDATE "InstitutionalBids"
                SET ai_review_json = %s::jsonb,
                    status = %s,
                    updated_at = NOW()
                WHERE id = %s;
                """,
                (json.dumps(merged), new_status, bid_id),
            )
        else:
            cur.execute(
                """
                UPDATE "InstitutionalBids"
                SET ai_review_json = %s::jsonb,
                    updated_at = NOW()
                WHERE id = %s;
                """,
                (json.dumps(merged), bid_id),
            )
    conn.commit()


def _parse_date_hint(raw_text: str) -> Optional[datetime.datetime]:
    """Extracts MM/DD/YYYY or YYYY-MM-DD from an AI-extracted critical date string."""
    if not raw_text:
        return None
    low = raw_text.lower()
    if "not stated" in low or "n/a" in low:
        return None
    m_us = re.search(r"(\d{1,2})/(\d{1,2})/(\d{4})", raw_text)
    if m_us:
        try:
            dt = datetime.datetime(
                int(m_us.group(3)), int(m_us.group(1)), int(m_us.group(2)), 10, 0
            )
            return dt.replace(tzinfo=CENTRAL_TZ)
        except ValueError:
            pass
    m_iso = re.search(r"(\d{4})-(\d{2})-(\d{2})", raw_text)
    if m_iso:
        try:
            dt = datetime.datetime(
                int(m_iso.group(1)), int(m_iso.group(2)), int(m_iso.group(3)), 10, 0
            )
            return dt.replace(tzinfo=CENTRAL_TZ)
        except ValueError:
            pass
    return None


def _build_initial_checklist(
    conn: Any,
    bid: Dict[str, Any],
    existing: Optional[List[Dict[str, Any]]] = None,
) -> List[Dict[str, Any]]:
    """Merges standard packet, RFP required forms, and addenda into one clickable list."""
    prior_done: Dict[str, bool] = {}
    items: List[Dict[str, Any]] = []
    seen_labels: set = set()

    if existing:
        for it in existing:
            lbl = str(it.get("label") or "").strip()
            if lbl:
                prior_done[lbl.lower()] = bool(it.get("done"))

    def _add(item_id: str, label: str, category: str, default_done: bool = False) -> None:
        clean = label.strip()
        if not clean:
            return
        key = clean.lower()
        if key in seen_labels:
            return
        seen_labels.add(key)
        items.append(
            {
                "id": item_id,
                "label": clean,
                "category": category,
                "done": prior_done.get(key, default_done),
            }
        )

    for std in HWB_STANDARD_PACKET_CHECKLIST:
        _add(std["id"], std["label"], std["category"], bool(std["done"]))

    rev = bid.get("ai_review_json") or {}
    req_forms = rev.get("required_forms_checklist") or []
    for idx, form_text in enumerate(req_forms, start=1):
        _add(f"rfp_form_{idx}", str(form_text), "RFP Mandatory Form", False)

    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT id, addendum_number, is_acknowledged
            FROM "BidAddenda"
            WHERE institutional_bid_id = %s
            ORDER BY id ASC;
            """,
            (bid["id"],),
        )
        for a_id, a_num, a_ack in cur.fetchall():
            _add(
                f"addendum_{a_id}",
                f"Acknowledge & Sign Addendum {a_num}",
                "Addendum",
                bool(a_ack),
            )

    if existing:
        for it in existing:
            lbl = str(it.get("label") or "").strip()
            if lbl and lbl.lower() not in seen_labels:
                _add(
                    str(it.get("id") or f"custom_{len(items) + 1}"),
                    lbl,
                    str(it.get("category") or "Custom"),
                    bool(it.get("done")),
                )
    return items


def _push_bidding_calendar_holds(
    bid: Dict[str, Any],
    existing_events: Dict[str, Any],
) -> Tuple[Dict[str, Any], List[str]]:
    """Schedules Outlook Calendar milestone holds idempotently via Microsoft Graph."""
    events_map = dict(existing_events or {})
    notes: List[str] = []

    if os.environ.get("SIGMA_TESTING_MODE") == "1":
        notes.append("Calendar sync skipped in test mode.")
        return events_map, notes

    rev = bid.get("ai_review_json") or {}
    crit = rev.get("critical_dates") or {}

    due_dt = bid.get("bid_due_date")
    if isinstance(due_dt, datetime.datetime):
        due_ct = due_dt.astimezone(CENTRAL_TZ) if due_dt.tzinfo else due_dt.replace(tzinfo=CENTRAL_TZ)
    else:
        due_ct = _parse_date_hint(str(crit.get("bid_due") or ""))

    walk_dt = bid.get("site_walk_datetime") or bid.get("pre_bid_datetime")
    if isinstance(walk_dt, datetime.datetime):
        walk_ct = walk_dt.astimezone(CENTRAL_TZ) if walk_dt.tzinfo else walk_dt.replace(tzinfo=CENTRAL_TZ)
    else:
        walk_ct = _parse_date_hint(str(crit.get("walkthrough_site_visit") or ""))

    qa_dt = bid.get("questions_due_date")
    if isinstance(qa_dt, datetime.datetime):
        qa_ct = qa_dt.astimezone(CENTRAL_TZ) if qa_dt.tzinfo else qa_dt.replace(tzinfo=CENTRAL_TZ)
    else:
        qa_ct = _parse_date_hint(str(crit.get("questions_due") or ""))

    now_ct = datetime.datetime.now(CENTRAL_TZ)
    milestones: List[Tuple[str, str, datetime.datetime, int]] = []
    if walk_ct and walk_ct > now_ct:
        milestones.append(
            ("site_walk", f"[BID SITE WALK] {bid['solicitation_number']} — {bid['agency_name']}", walk_ct, 60)
        )
    if qa_ct and qa_ct > now_ct:
        milestones.append(
            ("questions_due", f"[BID Q&A CUTOFF] {bid['solicitation_number']} — {bid['agency_name']}", qa_ct, 30)
        )
    if due_ct and due_ct > now_ct:
        review_dt = (due_ct - datetime.timedelta(days=2)).replace(hour=10, minute=0, second=0, microsecond=0)
        if review_dt > now_ct:
            milestones.append(
                ("final_review", f"[48-HR BID REVIEW] {bid['solicitation_number']} — {bid['agency_name']}", review_dt, 60)
            )
        milestones.append(
            ("bid_due", f"[BID DUE DEADLINE] {bid['solicitation_number']} — {bid['agency_name']}", due_ct, 45)
        )

    for key, subject, start_ct, mins in milestones:
        if events_map.get(key, {}).get("event_id"):
            continue
        end_ct = start_ct + datetime.timedelta(minutes=mins)
        body_html = (
            f"<p><strong>HWB Institutional Bid Milestone</strong></p>"
            f"<p><strong>Solicitation:</strong> {_html.escape(bid['solicitation_number'])}<br>"
            f"<strong>Agency:</strong> {_html.escape(bid['agency_name'])}<br>"
            f"<strong>Title:</strong> {_html.escape(bid['title'])}<br>"
            f"<strong>Portal:</strong> {_html.escape(bid['portal_name'])}</p>"
            f"<p>Portal Link: {_html.escape(bid['rfp_url'] or 'See HWB Institutions Desk')}</p>"
        )
        ok, msg, ev_data = create_calendar_event(
            subject=subject[:220],
            start_iso=start_ct.strftime("%Y-%m-%dT%H:%M:%S"),
            end_iso=end_ct.strftime("%Y-%m-%dT%H:%M:%S"),
            body_html=body_html,
            location_text=bid["portal_name"] or "HWB Bidding Desk",
        )
        if ok and ev_data:
            events_map[key] = {
                "event_id": ev_data.get("id", "created"),
                "subject": subject,
                "scheduled_ct": start_ct.strftime("%m/%d/%Y %I:%M %p CT"),
            }
            notes.append(f"Scheduled Outlook hold: {key} ({start_ct.strftime('%m/%d/%Y')})")
        else:
            notes.append(f"Outlook hold skipped ({key}): {msg[:90]}")

    return events_map, notes


def suggest_rfi_questions(bid: Dict[str, Any]) -> List[Dict[str, str]]:
    """Generates practical clarifying buyer questions from gaps in the RFP review."""
    rev = bid.get("ai_review_json") or {}
    db = rev.get("deal_breakers_and_eligibility") or {}
    suggestions: List[Dict[str, str]] = []

    if not bid.get("cleanable_sqft") and "not stated" in str(db.get("cleanable_sqft_estimate") or "not stated").lower():
        suggestions.append(
            {
                "subject": "Cleanable Square Footage & Flooring Mix",
                "question": (
                    f"For {bid['solicitation_number']}, can the agency confirm the total cleanable square footage "
                    "by building and the approximate breakdown of carpet, VCT/hard tile, and restroom areas?"
                ),
            }
        )
    if "not stated" in str(db.get("wage_floor") or "not stated").lower():
        suggestions.append(
            {
                "subject": "Minimum Wage & Staffing Hours Confirmation",
                "question": (
                    f"Does {bid['solicitation_number']} require a specific living wage floor, federal wage determination, "
                    "or minimum daily/weekly custodial labor hours?"
                ),
            }
        )
    suggestions.append(
        {
            "subject": "Consumable Paper & Soap Supply Responsibility",
            "question": (
                f"Under {bid['solicitation_number']}, will the agency furnish restroom consumables "
                "(paper towels, toilet tissue, hand soap, trash liners) or should the contractor include them in the monthly base price?"
            ),
        }
    )
    return suggestions


def start_bidding_workflow(
    conn: Any,
    bid_id: int,
    actor: str = "Executive",
    push_calendar: bool = True,
) -> Dict[str, Any]:
    """
    Executes the 1-Click 'Start Bidding' workflow:
      1. Moves bid into 'In Progress — Bidding' (unless already Submitted/Awarded).
      2. Generates & saves the interactive required forms checklist.
      3. Pushes Outlook Calendar milestone holds via Microsoft Graph.
      4. Logs activity into GlobalActivities.
    """
    bid = _load_bid_full(conn, bid_id)
    if not bid:
        raise ValueError(f"InstitutionalBid #{bid_id} not found.")

    rev = bid["ai_review_json"]
    exec_state = dict(rev.get("_bid_execution") or {})
    checklist = _build_initial_checklist(conn, bid, exec_state.get("checklist"))

    cal_events = dict(exec_state.get("calendar_events") or {})
    cal_notes: List[str] = []
    if push_calendar:
        cal_events, cal_notes = _push_bidding_calendar_holds(bid, cal_events)

    now_str = datetime.datetime.now(CENTRAL_TZ).strftime("%m/%d/%Y %I:%M %p CT")
    exec_state.update(
        {
            "bidding_started": True,
            "started_at": exec_state.get("started_at") or now_str,
            "started_by": exec_state.get("started_by") or actor,
            "checklist": checklist,
            "calendar_events": cal_events,
            "calendar_notes": cal_notes,
            "rfi_suggestions": suggest_rfi_questions(bid),
        }
    )

    cur_status = bid["status"] or ""
    target_status = (
        cur_status
        if any(k in cur_status.lower() for k in ("submitted", "awarded"))
        else "In Progress — Bidding"
    )
    _save_execution_state(conn, bid_id, rev, exec_state, new_status=target_status)

    with conn.cursor() as cur:
        cur.execute(
            """
            INSERT INTO "GlobalActivities" (
                parent_id, parent_type, activity_type, description
            ) VALUES (%s, 'InstitutionalBid', 'Bidding Started', %s);
            """,
            (
                bid_id,
                f"Start Bidding activated by {actor}: {len(checklist)} checklist items ready, "
                f"{len(cal_events)} Outlook calendar hold(s) linked.",
            ),
        )
    conn.commit()

    return {
        "bid_id": bid_id,
        "bid_status": target_status,
        "execution": exec_state,
    }


def update_bidding_checklist(
    conn: Any,
    bid_id: int,
    checklist_items: List[Dict[str, Any]],
) -> Dict[str, Any]:
    """Saves updated checklist checkmarks or custom items into _bid_execution."""
    bid = _load_bid_full(conn, bid_id)
    if not bid:
        raise ValueError(f"InstitutionalBid #{bid_id} not found.")
    rev = bid["ai_review_json"]
    exec_state = dict(rev.get("_bid_execution") or {})
    cleaned: List[Dict[str, Any]] = []
    for idx, it in enumerate(checklist_items, start=1):
        lbl = str(it.get("label") or "").strip()
        if not lbl:
            continue
        cleaned.append(
            {
                "id": str(it.get("id") or f"item_{idx}")[:64],
                "label": lbl[:300],
                "category": str(it.get("category") or "Checklist")[:64],
                "done": bool(it.get("done")),
            }
        )
    exec_state["checklist"] = cleaned
    exec_state["bidding_started"] = True
    _save_execution_state(conn, bid_id, rev, exec_state)
    done_cnt = sum(1 for c in cleaned if c["done"])
    return {
        "bid_id": bid_id,
        "checklist": cleaned,
        "done_count": done_cnt,
        "total_count": len(cleaned),
    }


def stage_institutional_rfi(
    conn: Any,
    bid_id: int,
    subject: str,
    question: str,
    stage_outbox: bool = True,
    actor: str = "Executive",
) -> Dict[str, Any]:
    """Logs a formal buyer question in BidRFIs and stages an approval email in PendingOutbox."""
    bid = _load_bid_full(conn, bid_id)
    if not bid:
        raise ValueError(f"InstitutionalBid #{bid_id} not found.")

    clean_subj = subject.strip()[:200]
    clean_q = question.strip()
    if not clean_subj or not clean_q:
        raise ValueError("Subject and question are required.")

    with conn.cursor() as cur:
        cur.execute(
            'SELECT COUNT(*) FROM "BidRFIs" WHERE institutional_bid_id = %s;',
            (bid_id,),
        )
        next_num = int(cur.fetchone()[0] or 0) + 1
        rfi_number = f"RFI-{next_num:02d}"
        cur.execute(
            """
            INSERT INTO "BidRFIs" (
                bid_type, institutional_bid_id, rfi_number, subject, question, status
            ) VALUES ('InstitutionalBid', %s, %s, %s, %s, %s)
            RETURNING id;
            """,
            (bid_id, rfi_number, clean_subj, clean_q, "Staged for Approval" if stage_outbox else "Logged"),
        )
        rfi_id = int(cur.fetchone()[0])

        outbox_id = None
        if stage_outbox and bid.get("officer_email"):
            buyer_name = bid.get("procurement_officer") or "Procurement Team"
            email_subject = f"Clarification Question ({rfi_number}) — {bid['solicitation_number']} | HWB Cleaning Services LLC"
            email_body = (
                f"<p>Hello {_html.escape(buyer_name)},</p>"
                f"<p>HWB Cleaning Services LLC is preparing a proposal for "
                f"<strong>{_html.escape(bid['solicitation_number'])} — {_html.escape(bid['title'])}</strong> "
                f"and respectfully submits the following clarification question prior to the Q&amp;A cutoff:</p>"
                f"<p><strong>Topic:</strong> {_html.escape(clean_subj)}<br>"
                f"<strong>Question:</strong> {_html.escape(clean_q)}</p>"
                f"<p>Thank you for your assistance.</p>"
                f"<p>Respectfully,<br><strong>Humberto Dominguez</strong><br>"
                f"CEO, HWB Cleaning Services LLC<br>"
                f"UEI: WLKCCBGQ9389 | CAGE: 880P5 | P.O. Box 38465, Dallas, TX 75238</p>"
            )
            cur.execute(
                """
                INSERT INTO "PendingOutbox" (recipient, subject, body, created_at, status)
                VALUES (%s, %s, %s, CURRENT_DATE, 'PENDING')
                RETURNING id;
                """,
                (bid["officer_email"], email_subject, email_body),
            )
            outbox_id = int(cur.fetchone()[0])

        cur.execute(
            """
            INSERT INTO "GlobalActivities" (
                parent_id, parent_type, activity_type, description
            ) VALUES (%s, 'InstitutionalBid', 'RFI Staged', %s);
            """,
            (bid_id, f"{rfi_number} ({clean_subj}) logged by {actor}" + (f"; email staged in Outbox #{outbox_id}" if outbox_id else "")),
        )
    conn.commit()
    return {
        "rfi_id": rfi_id,
        "rfi_number": rfi_number,
        "outbox_id": outbox_id,
        "recipient": bid.get("officer_email") or "",
    }


def _compute_bid_pricing_snapshot(bid: Dict[str, Any]) -> Dict[str, Any]:
    """Calculates or loads live pricing math for workbook and proposal generation."""
    sqft = float(bid.get("cleanable_sqft") or 0.0)
    rev = bid.get("ai_review_json") or {}
    db = rev.get("deal_breakers_and_eligibility") or {}
    is_estimated_sqft = False
    if sqft <= 0:
        m_sf = re.search(r"(\d{3,7})", str(db.get("cleanable_sqft_estimate") or "").replace(",", ""))
        if m_sf:
            sqft = float(m_sf.group(1))
        else:
            sqft = 25000.0
        is_estimated_sqft = True

    wage = 16.50
    m_wage = re.search(r"\$?\s*(\d{2}(?:\.\d{1,2})?)", str(db.get("wage_floor") or ""))
    if m_wage:
        wage = max(15.0, float(m_wage.group(1)))

    sites = max(1, int(bid.get("facilities_count") or 1))
    term = max(1, int(bid.get("contract_term_months") or 24))
    weekly_hrs = max(15.0, round((sqft / 3500.0) * 5.0))

    if sites > 1:
        est = calculate_municipal_cluster_bid(
            num_facilities=sites,
            cleanable_sqft_per_facility=max(1000.0, sqft / sites),
            hourly_wage=max(18.0, wage),
            contract_term_months=term,
        )
        totals = est["pricing_cluster_totals"]
        monthly = float(bid.get("monthly_base_rate") or totals["published_monthly"])
        annual = float(bid.get("annual_base_rate") or totals["published_annual"])
        total = float(bid.get("hwb_bid_total") or totals["published_contract_total"])
        walkaway = float(totals["walkaway_floor_monthly"])
        authorized = float(totals["authorized_monthly"])
        margin_pct = float(totals["net_margin_percentage"])
        monthly_hours = float(est["cluster_summary"]["total_monthly_hours"])
    else:
        est = calculate_institutional_bid(
            cleanable_sqft=sqft,
            mandated_weekly_hours=weekly_hrs,
            term_months=term,
            base_hourly_rate=wage,
        )
        triad = est["negotiation_triad"]
        monthly = float(bid.get("monthly_base_rate") or triad["published_submittal_monthly"])
        annual = float(bid.get("annual_base_rate") or triad["published_submittal_annual"])
        total = float(bid.get("hwb_bid_total") or triad["published_contract_total"])
        walkaway = float(triad["walkaway_floor_monthly"])
        authorized = float(triad["authorized_field_close_monthly"])
        margin_pct = float(est["net_margin_percentage"])
        monthly_hours = float(est["monthly_hours"])

    return {
        "sqft": sqft,
        "is_estimated_sqft": is_estimated_sqft,
        "sites": sites,
        "term_months": term,
        "wage": wage,
        "weekly_hours": weekly_hrs,
        "monthly_hours": monthly_hours,
        "monthly_bid": round(monthly, 2),
        "annual_bid": round(annual, 2),
        "total_bid": round(total, 2),
        "authorized_monthly": round(authorized, 2),
        "walkaway_monthly": round(walkaway, 2),
        "margin_pct": margin_pct,
        "raw_est": est,
    }


def build_pricing_workbook_xlsx(
    bid: Dict[str, Any],
    pricing: Dict[str, Any],
) -> bytes:
    """
    Generates an institutional-grade Excel (.xlsx) pricing workbook using openpyxl
    following microsoft-office-architect standards (navy header, subtle dividers,
    live formulas, currency format, freeze panes, amber estimator notice if needed).
    """
    wb = Workbook()
    ws = wb.active
    ws.title = "Institutional Bid Pricing"
    ws.views.sheetView[0].showGridLines = False

    navy_fill = PatternFill("solid", fgColor="0F172A")
    slate_fill = PatternFill("solid", fgColor="F8FAFC")
    accent_fill = PatternFill("solid", fgColor="EFF6FF")
    amber_fill = PatternFill("solid", fgColor="FEF3C7")
    green_fill = PatternFill("solid", fgColor="ECFDF5")

    thin_side = Side(style="thin", color="CBD5E1")
    bottom_border = Border(bottom=thin_side)
    total_border = Border(top=Side(style="medium", color="0F172A"), bottom=Side(style="double", color="0F172A"))

    # Title Banner
    ws.merge_cells("A1:E1")
    ws["A1"] = "HWB CLEANING SERVICES LLC — INSTITUTIONAL BID PRICING WORKBOOK"
    ws["A1"].font = Font(name="Calibri", size=14, bold=True, color="FFFFFF")
    ws["A1"].fill = navy_fill
    ws["A1"].alignment = Alignment(horizontal="left", vertical="center", indent=1)
    ws.row_dimensions[1].height = 30

    ws.merge_cells("A2:E2")
    ws["A2"] = f"{bid['solicitation_number']} | {bid['agency_name']} | Generated {datetime.datetime.now(CENTRAL_TZ).strftime('%m/%d/%Y')}"
    ws["A2"].font = Font(name="Calibri", size=10, italic=True, color="334155")
    ws["A2"].fill = accent_fill
    ws["A2"].alignment = Alignment(horizontal="left", vertical="center", indent=1)
    ws.row_dimensions[2].height = 20

    # Metadata Block
    meta_rows = [
        ("Solicitation Title", bid["title"], "Contract Term (Months)", pricing["term_months"]),
        ("Portal / Agency", f"{bid['portal_name']} — {bid['agency_name']}", "Facilities / Sites", pricing["sites"]),
        ("Cleanable Footprint (SF)", pricing["sqft"], "Base Wage Rate ($/hr)", pricing["wage"]),
        ("Estimated Monthly Hours", pricing["monthly_hours"], "Target Margin (%)", pricing["margin_pct"] / 100.0),
    ]
    for r_idx, (k1, v1, k2, v2) in enumerate(meta_rows, start=4):
        ws.cell(r_idx, 1, k1).font = Font(name="Calibri", size=10, bold=True, color="475569")
        c_v1 = ws.cell(r_idx, 2, v1)
        c_v1.font = Font(name="Calibri", size=10, color="0F172A")
        if k1 == "Cleanable Footprint (SF)":
            c_v1.number_format = "#,##0"
        ws.cell(r_idx, 4, k2).font = Font(name="Calibri", size=10, bold=True, color="475569")
        c_v2 = ws.cell(r_idx, 5, v2)
        c_v2.font = Font(name="Calibri", size=10, bold=True, color="0F172A")
        c_v2.alignment = Alignment(horizontal="right")
        if "Wage" in k2:
            c_v2.number_format = "$#,##0.00"
        elif "Margin" in k2:
            c_v2.number_format = "0.0%"
        ws.row_dimensions[r_idx].height = 19

    # Optional Amber Estimator Notice (Empirical Discrepancy Integrity)
    start_table_row = 9
    if pricing["is_estimated_sqft"]:
        ws.merge_cells("A9:E9")
        ws["A9"] = (
            "ESTIMATOR NOTICE: Cleanable square footage is a calibrated estimate — "
            "verify exact dimensions during the mandatory site walk or buyer Q&A before final portal upload."
        )
        ws["A9"].font = Font(name="Calibri", size=10, bold=True, color="92400E")
        ws["A9"].fill = amber_fill
        ws["A9"].alignment = Alignment(horizontal="left", vertical="center", wrap_text=True, indent=1)
        ws.row_dimensions[9].height = 28
        start_table_row = 11

    # Cost Breakdown Table Header
    headers = ["Cost / Pricing Component", "Basis / Quantity", "Unit Rate", "Monthly Amount", "Annual Total"]
    for col_i, h_text in enumerate(headers, start=1):
        cell = ws.cell(start_table_row, col_i, h_text)
        cell.font = Font(name="Calibri", size=10, bold=True, color="FFFFFF")
        cell.fill = navy_fill
        cell.alignment = Alignment(horizontal="right" if col_i >= 3 else "left", vertical="center")
    ws.row_dimensions[start_table_row].height = 24
    ws.freeze_panes = f"A{start_table_row + 1}"

    # Derive component figures cleanly
    base_labor_mo = round(pricing["monthly_hours"] * pricing["wage"], 2)
    burden_mo = round(base_labor_mo * 0.20, 2)
    supplies_mo = round(max(250.0, pricing["sites"] * 225.0), 2)
    equip_mo = round(max(175.0, pricing["sites"] * 150.0), 2)
    overhead_and_profit_mo = round(
        max(0.0, pricing["monthly_bid"] - (base_labor_mo + burden_mo + supplies_mo + equip_mo)),
        2,
    )

    line_items = [
        ("Direct Custodial & Porter Labor", f"{pricing['monthly_hours']:.1f} hrs/mo", pricing["wage"], base_labor_mo),
        ("Payroll Taxes, Workers Comp & GL Burden (20%)", "20% of Base Labor", 0.20, burden_mo),
        ("Cleaning Chemicals & Supplies Allocation", f"{pricing['sites']} site(s)", supplies_mo / pricing["sites"], supplies_mo),
        ("Commercial Equipment & Floor Care Reserve", f"{pricing['sites']} site(s)", equip_mo / pricing["sites"], equip_mo),
        ("Supervision, Quality Audits, G&A & Target Margin", "Full-Service Management", overhead_and_profit_mo, overhead_and_profit_mo),
    ]

    first_data_row = start_table_row + 1
    for idx, (label, basis, unit_r, mo_amt) in enumerate(line_items):
        r = first_data_row + idx
        ws.cell(r, 1, label).font = Font(name="Calibri", size=10, color="0F172A")
        ws.cell(r, 2, basis).font = Font(name="Calibri", size=10, color="475569")
        c_u = ws.cell(r, 3, unit_r)
        c_u.number_format = "0.0%" if unit_r == 0.20 else "$#,##0.00"
        c_u.alignment = Alignment(horizontal="right")
        c_m = ws.cell(r, 4, mo_amt)
        c_m.number_format = "$#,##0.00"
        c_m.alignment = Alignment(horizontal="right")
        c_a = ws.cell(r, 5, f"=D{r}*12")
        c_a.number_format = "$#,##0.00"
        c_a.alignment = Alignment(horizontal="right")
        for c_i in range(1, 6):
            ws.cell(r, c_i).border = bottom_border
            if idx % 2 == 1:
                ws.cell(r, c_i).fill = slate_fill
        ws.row_dimensions[r].height = 20

    total_row = first_data_row + len(line_items)
    ws.cell(total_row, 1, "RECOMMENDED MONTHLY & ANNUAL BID SUBMITTAL").font = Font(name="Calibri", size=10, bold=True, color="065F46")
    ws.cell(total_row, 2, f"{pricing['term_months']}-Month Term").font = Font(name="Calibri", size=10, bold=True, color="065F46")
    ws.cell(total_row, 3, f"=D{total_row}/B6").number_format = "$#,##0.000"
    ws.cell(total_row, 3).alignment = Alignment(horizontal="right")
    ws.cell(total_row, 4, f"=SUM(D{first_data_row}:D{total_row - 1})").number_format = "$#,##0.00"
    ws.cell(total_row, 5, f"=SUM(E{first_data_row}:E{total_row - 1})").number_format = "$#,##0.00"
    for c_i in range(1, 6):
        ws.cell(total_row, c_i).fill = green_fill
        ws.cell(total_row, c_i).border = total_border
        if c_i >= 4:
            ws.cell(total_row, c_i).font = Font(name="Calibri", size=11, bold=True, color="065F46")
            ws.cell(total_row, c_i).alignment = Alignment(horizontal="right")
    ws.row_dimensions[total_row].height = 24

    # Full-Term & Negotiation Floor Summary
    sum_r = total_row + 2
    triad_rows = [
        ("Full Contract Term Bid Value", f"=D{total_row}*E4"),
        ("Authorized Negotiation Close (Monthly)", pricing["authorized_monthly"]),
        ("Walkaway Margin Floor (Monthly — Do Not Bid Below)", pricing["walkaway_monthly"]),
    ]
    for off, (lbl, val) in enumerate(triad_rows):
        rr = sum_r + off
        ws.cell(rr, 1, lbl).font = Font(name="Calibri", size=10, bold=True, color="0F172A")
        cv = ws.cell(rr, 4, val)
        cv.number_format = "$#,##0.00"
        cv.font = Font(name="Calibri", size=10, bold=True, color="047857" if off == 0 else "92400E")
        cv.alignment = Alignment(horizontal="right")
        ws.row_dimensions[rr].height = 20

    col_widths = [44, 24, 16, 18, 18]
    for i, width in enumerate(col_widths, start=1):
        ws.column_dimensions[get_column_letter(i)].width = width

    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def _ooxml_p(
    text: str,
    bold: bool = False,
    size_half_pt: int = 21,
    color_hex: str = "1E293B",
    space_before: int = 60,
    space_after: int = 120,
    align: str = "left",
    shading_hex: Optional[str] = None,
    left_border_hex: Optional[str] = None,
) -> str:
    """Builds a clean styled WordprocessingML paragraph."""
    ppr_parts = [f'<w:spacing w:before="{space_before}" w:after="{space_after}"/>']
    if align != "left":
        ppr_parts.append(f'<w:jc w:val="{align}"/>')
    if shading_hex:
        ppr_parts.append(f'<w:shd w:val="clear" w:color="auto" w:fill="{shading_hex}"/>')
    if left_border_hex:
        ppr_parts.append(
            f'<w:pBdr><w:left w:val="single" w:sz="24" w:space="12" w:color="{left_border_hex}"/></w:pBdr>'
            f'<w:ind w:left="180" w:right="120"/>'
        )
    rpr_parts = [
        '<w:rFonts w:ascii="Calibri" w:hAnsi="Calibri"/>',
        f'<w:sz w:val="{size_half_pt}"/><w:szCs w:val="{size_half_pt}"/>',
        f'<w:color w:val="{color_hex}"/>',
    ]
    if bold:
        rpr_parts.append("<w:b/>")
    return (
        f"<w:p><w:pPr>{''.join(ppr_parts)}</w:pPr>"
        f"<w:r><w:rPr>{''.join(rpr_parts)}</w:rPr>"
        f'<w:t xml:space="preserve">{_xml_escape(text)}</w:t></w:r></w:p>'
    )


def _ooxml_table(headers: List[str], rows: List[List[str]], right_align_cols: Optional[List[int]] = None) -> str:
    """
    Builds a Microsoft Office Architect compliant Word table:
      - Dark navy header (#0F172A) with w:tblHeader repeat on page break
      - Subtle #CBD5E1 horizontal dividers (no harsh black gridlines)
      - 100 dxa top/bottom and 140 dxa left/right cell padding
      - w:cantSplit on every row so rows never split across pages
    """
    right_set = set(right_align_cols or [])
    tbl_pr = (
        "<w:tblPr>"
        '<w:tblW w:w="9360" w:type="dxa"/>'
        "<w:tblBorders>"
        '<w:top w:val="none"/><w:left w:val="none"/><w:right w:val="none"/><w:insideV w:val="none"/>'
        '<w:bottom w:val="single" w:sz="6" w:space="0" w:color="CBD5E1"/>'
        '<w:insideH w:val="single" w:sz="4" w:space="0" w:color="E2E8F0"/>'
        "</w:tblBorders>"
        "<w:tblCellMar>"
        '<w:top w:w="100" w:type="dxa"/><w:bottom w:w="100" w:type="dxa"/>'
        '<w:left w:w="140" w:type="dxa"/><w:right w:w="140" w:type="dxa"/>'
        "</w:tblCellMar>"
        "</w:tblPr>"
    )
    out_rows: List[str] = []
    # Header row
    h_cells = []
    for ci, h_txt in enumerate(headers):
        al = "right" if ci in right_set else "left"
        h_cells.append(
            '<w:tc><w:tcPr><w:shd w:val="clear" w:color="auto" w:fill="0F172A"/></w:tcPr>'
            + _ooxml_p(h_txt, bold=True, size_half_pt=19, color_hex="FFFFFF", space_before=20, space_after=20, align=al)
            + "</w:tc>"
        )
    out_rows.append(f"<w:tr><w:trPr><w:tblHeader/><w:cantSplit/></w:trPr>{''.join(h_cells)}</w:tr>")

    for ri, row in enumerate(rows):
        bg = "F8FAFC" if ri % 2 == 1 else "FFFFFF"
        cells = []
        for ci, val in enumerate(row):
            al = "right" if ci in right_set else "left"
            cells.append(
                f'<w:tc><w:tcPr><w:shd w:val="clear" w:color="auto" w:fill="{bg}"/></w:tcPr>'
                + _ooxml_p(str(val), bold=(ci == 0), size_half_pt=19, color_hex="1E293B", space_before=20, space_after=20, align=al)
                + "</w:tc>"
            )
        out_rows.append(f"<w:tr><w:trPr><w:cantSplit/></w:trPr>{''.join(cells)}</w:tr>")

    return f"<w:tbl>{tbl_pr}{''.join(out_rows)}</w:tbl>"


def build_proposal_draft_docx(
    bid: Dict[str, Any],
    pricing: Dict[str, Any],
    addenda: List[Dict[str, Any]],
) -> bytes:
    """
    Generates a clean, branded Institutional Technical Proposal (.docx) using pure
    Python OOXML (zero external dependencies) adhering to microsoft-office-architect rules.
    """
    rev = bid.get("ai_review_json") or {}
    dates = rev.get("critical_dates") or {}
    db = rev.get("deal_breakers_and_eligibility") or {}
    fit_reasons = rev.get("scope_fit_reasons") or []
    req_forms = rev.get("required_forms_checklist") or []
    today_str = datetime.datetime.now(CENTRAL_TZ).strftime("%m/%d/%Y")

    body_parts: List[str] = []

    # Cover Header Banner
    body_parts.append(
        _ooxml_p(
            "HWB CLEANING SERVICES LLC",
            bold=True,
            size_half_pt=24,
            color_hex="1E40AF",
            space_before=0,
            space_after=40,
        )
    )
    body_parts.append(
        _ooxml_p(
            "INSTITUTIONAL COMMERCIAL CLEANING PROPOSAL & COMPLIANCE RESPONSE",
            bold=True,
            size_half_pt=34,
            color_hex="0F172A",
            space_before=40,
            space_after=120,
        )
    )
    body_parts.append(
        _ooxml_p(
            f"Prepared For: {bid['agency_name']}  |  Solicitation: {bid['solicitation_number']}  |  Date: {today_str}",
            bold=False,
            size_half_pt=21,
            color_hex="475569",
            space_before=0,
            space_after=180,
            shading_hex="F1F5F9",
            left_border_hex="1E40AF",
        )
    )

    # Solicitation Overview Table
    body_parts.append(
        _ooxml_table(
            ["Submission Detail", "Verified Information"],
            [
                ["Solicitation Number", bid["solicitation_number"]],
                ["Project Title", bid["title"]],
                ["Issuing Agency", bid["agency_name"]],
                ["Procurement Portal", bid["portal_name"]],
                ["Proposing Contractor", "HWB Cleaning Services LLC (Texas LLC — Active & Insured)"],
                ["Federal / State Identifiers", "UEI: WLKCCBGQ9389 | CAGE: 880P5 | Primary NAICS: 561720"],
                ["Mailing Address & Contact", "P.O. Box 38465, Dallas, TX 75238 | hdominguez@hwbcleaning.com"],
            ],
        )
    )

    # Section 1: Executive Summary
    body_parts.append(_ooxml_p("1. Executive Summary & Understanding of Scope", bold=True, size_half_pt=26, color_hex="0F172A", space_before=240, space_after=80))
    exec_sum = str(rev.get("executive_summary") or "").strip()
    body_parts.append(
        _ooxml_p(
            f"HWB Cleaning Services LLC respectfully submits this proposal in response to {bid['solicitation_number']} "
            f"({bid['title']}) issued by {bid['agency_name']}. HWB delivers reliable, supervisor-verified commercial "
            "janitorial and specialty floor-care operations across Texas public facilities, schools, clinics, and office buildings."
        )
    )
    if exec_sum:
        body_parts.append(
            _ooxml_p(
                f"Scope Alignment Summary: {exec_sum}",
                shading_hex="EFF6FF",
                left_border_hex="2563EB",
            )
        )
    for reason in fit_reasons[:5]:
        body_parts.append(_ooxml_p(f"• {reason}", space_before=20, space_after=40))

    # Section 2: Operations, Staffing & Quality Control
    body_parts.append(_ooxml_p("2. Operations, Staffing & Quality Control Plan", bold=True, size_half_pt=26, color_hex="0F172A", space_before=220, space_after=80))
    body_parts.append(
        _ooxml_p(
            "HWB Cleaning Services LLC enforces strict operational accountability on every shift so building managers "
            "receive clean, safe, inspection-ready facilities every morning:"
        )
    )
    ops_bullets = [
        "Dedicated Local Supervision: An assigned Texas operations supervisor conducts routine on-site quality inspections with photo checklists and immediate corrective action.",
        "2-Hour Morning Readiness Guarantee: Any inspection deficiency reported by facility staff is resolved within 2 hours at zero extra charge.",
        "Background-Checked Personnel & Safety Compliance: All crew members complete background screening, photo ID badging, OSHA hazard communication, and bloodborne pathogen training prior to site assignment.",
        f"Wage & Labor Compliance: Staffing plan is modeled at ${pricing['wage']:.2f}/hr base wage ({pricing['weekly_hours']:.0f} weekly hours across {pricing['sites']} site(s)), adhering to applicable agency wage standards ({db.get('wage_floor') or 'Texas market rates'}).",
        "Commercial Equipment & EPA-Registered Disinfectants: HEPA filtration vacuums, color-coded microfiber cloths to prevent cross-contamination, and hospital-grade EPA List N disinfectants.",
    ]
    for b in ops_bullets:
        body_parts.append(_ooxml_p(f"• {b}", space_before=20, space_after=50))

    # Section 3: Pricing Summary
    body_parts.append(_ooxml_p("3. Proposed Commercial Pricing Summary", bold=True, size_half_pt=26, color_hex="0F172A", space_before=220, space_after=80))
    if pricing["is_estimated_sqft"]:
        body_parts.append(
            _ooxml_p(
                "ESTIMATOR NOTICE: Pricing below uses an initial cleanable square footage assumption pending site walk / buyer confirmation. Review the companion Excel Pricing Workbook before final portal submittal.",
                bold=True,
                color_hex="92400E",
                shading_hex="FEF3C7",
                left_border_hex="D97706",
            )
        )
    body_parts.append(
        _ooxml_table(
            ["Pricing Item", "Scope Basis", "Proposed Amount"],
            [
                ["Monthly Base Custodial Service", f"{pricing['sqft']:,.0f} SF ({pricing['sites']} Site(s))", f"${pricing['monthly_bid']:,.2f} / mo"],
                ["Annual Contract Value (12 Months)", "Firm Fixed Monthly Billing", f"${pricing['annual_bid']:,.2f} / yr"],
                [f"Full Contract Term Total ({pricing['term_months']} Months)", f"{pricing['term_months']}-Month Agreement", f"${pricing['total_bid']:,.2f}"],
            ],
            right_align_cols=[2],
        )
    )

    # Section 4: Addenda & Required Forms Matrix
    body_parts.append(_ooxml_p("4. Addenda & Mandatory Compliance Checklist", bold=True, size_half_pt=26, color_hex="0F172A", space_before=220, space_after=80))
    add_rows = [
        [
            f"Addendum {a['addendum_number']}",
            a["summary_of_changes"][:120],
            "Acknowledged" if a["is_acknowledged"] else "PENDING REVIEW BEFORE SUBMIT",
        ]
        for a in addenda
    ]
    if not add_rows:
        add_rows = [["None Issued", "No addenda recorded as of draft date.", "Verified"]]
    body_parts.append(_ooxml_table(["Addendum", "Summary of Change", "Status"], add_rows))

    if req_forms:
        body_parts.append(_ooxml_p("Mandatory Agency Forms Identified in RFP:", bold=True, space_before=140, space_after=40))
        for rf in req_forms[:12]:
            body_parts.append(_ooxml_p(f"☐ {rf}", space_before=10, space_after=30))

    # Section 5: Authorized Signature Block
    body_parts.append(_ooxml_p("5. Authorized Execution & Certification", bold=True, size_half_pt=26, color_hex="0F172A", space_before=240, space_after=80))
    body_parts.append(
        _ooxml_p(
            "By signing below, the authorized representative of HWB Cleaning Services LLC certifies that all information "
            "provided in this proposal is true, accurate, and compliant with all terms and addenda of the solicitation."
        )
    )
    body_parts.append(
        _ooxml_table(
            ["HWB Cleaning Services LLC (Proposer)", f"{bid['agency_name']} (Agency Acceptance)"],
            [
                ["Authorized Signature: ___________________________", "Authorized Signature: ___________________________"],
                ["Printed Name: Humberto Dominguez", "Printed Name: _________________________________"],
                ["Title: Chief Executive Officer", "Title: Contracting / Procurement Officer"],
                [f"Date: {today_str}", "Date: ________________________________________"],
            ],
        )
    )

    # Assemble minimal standards-compliant OOXML .docx package
    doc_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main" '
        'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
        "<w:body>"
        + "".join(body_parts)
        + "<w:sectPr>"
        '<w:headerReference w:type="default" r:id="rId1"/>'
        '<w:footerReference w:type="default" r:id="rId2"/>'
        '<w:pgSz w:w="12240" w:h="15840"/>'
        '<w:pgMar w:top="1080" w:right="1080" w:bottom="1080" w:left="1080" w:header="540" w:footer="540"/>'
        "</w:sectPr>"
        "</w:body></w:document>"
    )

    header_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<w:hdr xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
        + _ooxml_p(
            f"HWB Cleaning Services LLC  |  {bid['solicitation_number']} — {bid['agency_name']}",
            size_half_pt=16,
            color_hex="64748B",
            space_before=0,
            space_after=0,
            align="right",
        )
        + "</w:hdr>"
    )

    footer_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<w:ftr xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
        '<w:p><w:pPr><w:jc w:val="right"/></w:pPr>'
        '<w:r><w:rPr><w:rFonts w:ascii="Calibri" w:hAnsi="Calibri"/><w:sz w:val="16"/><w:color w:val="64748B"/></w:rPr>'
        '<w:t xml:space="preserve">HWB Cleaning Services LLC  |  Page </w:t></w:r>'
        '<w:r><w:fldChar w:fldCharType="begin"/></w:r>'
        '<w:r><w:instrText xml:space="preserve"> PAGE </w:instrText></w:r>'
        '<w:r><w:fldChar w:fldCharType="end"/></w:r>'
        '<w:r><w:rPr><w:rFonts w:ascii="Calibri" w:hAnsi="Calibri"/><w:sz w:val="16"/><w:color w:val="64748B"/></w:rPr>'
        '<w:t xml:space="preserve"> of </w:t></w:r>'
        '<w:r><w:fldChar w:fldCharType="begin"/></w:r>'
        '<w:r><w:instrText xml:space="preserve"> NUMPAGES </w:instrText></w:r>'
        '<w:r><w:fldChar w:fldCharType="end"/></w:r>'
        "</w:p></w:ftr>"
    )

    content_types = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
        '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
        '<Default Extension="xml" ContentType="application/xml"/>'
        '<Override PartName="/word/document.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/>'
        '<Override PartName="/word/header1.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.header+xml"/>'
        '<Override PartName="/word/footer1.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.footer+xml"/>'
        "</Types>"
    )
    root_rels = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="word/document.xml"/>'
        "</Relationships>"
    )
    doc_rels = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/header" Target="header1.xml"/>'
        '<Relationship Id="rId2" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/footer" Target="footer1.xml"/>'
        "</Relationships>"
    )

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("[Content_Types].xml", content_types)
        zf.writestr("_rels/.rels", root_rels)
        zf.writestr("word/_rels/document.xml.rels", doc_rels)
        zf.writestr("word/document.xml", doc_xml)
        zf.writestr("word/header1.xml", header_xml)
        zf.writestr("word/footer1.xml", footer_xml)
    return buf.getvalue()


def generate_bid_submission_package(
    conn: Any,
    bid_id: int,
    actor: str = "Executive",
) -> Dict[str, Any]:
    """
    Generates both the branded Technical Proposal (.docx) and Institutional Pricing
    Workbook (.xlsx), stores both directly in PostgreSQL BidDocuments (BYTEA),
    and returns immediate download URLs.
    """
    bid = _load_bid_full(conn, bid_id)
    if not bid:
        raise ValueError(f"InstitutionalBid #{bid_id} not found.")

    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT id, addendum_number, summary_of_changes, is_acknowledged
            FROM "BidAddenda"
            WHERE institutional_bid_id = %s
            ORDER BY id ASC;
            """,
            (bid_id,),
        )
        addenda = [
            {
                "id": r[0],
                "addendum_number": r[1],
                "summary_of_changes": r[2] or "",
                "is_acknowledged": bool(r[3]),
            }
            for r in cur.fetchall()
        ]

    pricing = _compute_bid_pricing_snapshot(bid)
    safe_sol = re.sub(r"[^A-Za-z0-9._-]+", "_", bid["solicitation_number"]).strip("_")[:48] or f"IB_{bid_id}"
    date_tag = datetime.datetime.now(CENTRAL_TZ).strftime("%m-%d-%Y")

    docx_name = f"HWB_Proposal_{safe_sol}_{date_tag}.docx"
    xlsx_name = f"HWB_Pricing_Workbook_{safe_sol}_{date_tag}.xlsx"

    docx_bytes = build_proposal_draft_docx(bid, pricing, addenda)
    xlsx_bytes = build_pricing_workbook_xlsx(bid, pricing)

    docx_id, _, _ = store_bid_document_bytes(
        conn,
        institutional_bid_id=bid_id,
        filename=docx_name,
        file_bytes=docx_bytes,
        mime_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        notes=f"Generated by {actor} via Start Bidding Package Builder",
        detect_addendum=False,
    )
    xlsx_id, _, _ = store_bid_document_bytes(
        conn,
        institutional_bid_id=bid_id,
        filename=xlsx_name,
        file_bytes=xlsx_bytes,
        mime_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        notes=f"Generated by {actor} via Start Bidding Package Builder",
        detect_addendum=False,
    )

    rev = bid["ai_review_json"]
    exec_state = dict(rev.get("_bid_execution") or {})
    exec_state["generated_package"] = {
        "generated_at": datetime.datetime.now(CENTRAL_TZ).strftime("%m/%d/%Y %I:%M %p CT"),
        "proposal_doc_id": docx_id,
        "proposal_name": docx_name,
        "proposal_url": f"/api/v1/bids/documents/{docx_id}/download?download=1",
        "pricing_doc_id": xlsx_id,
        "pricing_name": xlsx_name,
        "pricing_url": f"/api/v1/bids/documents/{xlsx_id}/download?download=1",
    }
    _save_execution_state(conn, bid_id, rev, exec_state)

    with conn.cursor() as cur:
        cur.execute(
            """
            INSERT INTO "GlobalActivities" (
                parent_id, parent_type, activity_type, description
            ) VALUES (%s, 'InstitutionalBid', 'Proposal Package Generated', %s);
            """,
            (bid_id, f"Generated {docx_name} and {xlsx_name} in cloud document vault."),
        )
    conn.commit()

    return {
        "bid_id": bid_id,
        "package": exec_state["generated_package"],
        "pricing": {
            "monthly_bid": pricing["monthly_bid"],
            "annual_bid": pricing["annual_bid"],
            "total_bid": pricing["total_bid"],
        },
    }


def evaluate_pre_submit_gate(conn: Any, bid_id: int) -> Dict[str, Any]:
    """
    Zero-Disqualification Pre-Submit Check:
      - Blocker: Any unreviewed addendum in BidAddenda.
      - Warnings: Unchecked mandatory checklist items, missing saved bid total, no generated package yet.
    """
    bid = _load_bid_full(conn, bid_id)
    if not bid:
        raise ValueError(f"InstitutionalBid #{bid_id} not found.")

    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT addendum_number
            FROM "BidAddenda"
            WHERE institutional_bid_id = %s AND COALESCE(is_acknowledged, FALSE) = FALSE;
            """,
            (bid_id,),
        )
        unack_addenda = [r[0] for r in cur.fetchall()]

    exec_state = (bid.get("ai_review_json") or {}).get("_bid_execution") or {}
    checklist = exec_state.get("checklist") or []
    open_items = [c["label"] for c in checklist if not c.get("done")]

    blockers: List[str] = []
    warnings: List[str] = []

    if unack_addenda:
        blockers.append(
            f"{len(unack_addenda)} unreviewed addend{'a' if len(unack_addenda) != 1 else 'um'} "
            f"({', '.join(unack_addenda)}) — review and acknowledge before submitting."
        )
    if not bid.get("hwb_bid_total") or bid["hwb_bid_total"] <= 0:
        warnings.append("Bid price total has not been saved yet (use Estimate This Bid).")
    if open_items:
        warnings.append(f"{len(open_items)} checklist item(s) still unchecked.")
    if not exec_state.get("generated_package"):
        warnings.append("No proposal draft or pricing workbook generated yet.")

    return {
        "bid_id": bid_id,
        "ready": len(blockers) == 0,
        "blockers": blockers,
        "warnings": warnings,
        "unack_addenda_count": len(unack_addenda),
        "checklist_done": len(checklist) - len(open_items),
        "checklist_total": len(checklist),
        "has_price": bool(bid.get("hwb_bid_total") and bid["hwb_bid_total"] > 0),
    }


def mark_bid_submitted(
    conn: Any,
    bid_id: int,
    confirmation_ref: str = "",
    receipt_filename: str = "",
    receipt_bytes: Optional[bytes] = None,
    actor: str = "Executive",
) -> Dict[str, Any]:
    """Enforces Pre-Submit Gate, vaults optional receipt, and updates stage to Bid Submitted."""
    gate = evaluate_pre_submit_gate(conn, bid_id)
    if not gate["ready"]:
        return {
            "status": "blocked",
            "message": gate["blockers"][0],
            "gate": gate,
        }

    bid = _load_bid_full(conn, bid_id)
    if not bid:
        raise ValueError(f"InstitutionalBid #{bid_id} not found.")

    receipt_doc_id = None
    if receipt_bytes and receipt_filename:
        receipt_doc_id, _, _ = store_bid_document_bytes(
            conn,
            institutional_bid_id=bid_id,
            filename=receipt_filename,
            file_bytes=receipt_bytes,
            notes=f"Portal Submission Receipt ({confirmation_ref or 'Confirmed'}) uploaded by {actor}",
            detect_addendum=False,
        )

    rev = bid["ai_review_json"]
    exec_state = dict(rev.get("_bid_execution") or {})
    now_ct = datetime.datetime.now(CENTRAL_TZ)
    exec_state["submitted_at"] = now_ct.strftime("%m/%d/%Y %I:%M %p CT")
    exec_state["submitted_by"] = actor
    exec_state["confirmation_ref"] = confirmation_ref.strip()
    if receipt_doc_id:
        exec_state["receipt_doc_id"] = receipt_doc_id

    _save_execution_state(conn, bid_id, rev, exec_state, new_status="Bid Submitted")

    with conn.cursor() as cur:
        cur.execute(
            """
            INSERT INTO "GlobalActivities" (
                parent_id, parent_type, activity_type, description
            ) VALUES (%s, 'InstitutionalBid', 'Bid Submitted', %s);
            """,
            (
                bid_id,
                f"Bid Submitted by {actor}"
                + (f" (Confirmation: {confirmation_ref.strip()})" if confirmation_ref.strip() else ""),
            ),
        )
    conn.commit()
    return {
        "status": "success",
        "bid_id": bid_id,
        "bid_status": "Bid Submitted",
        "receipt_doc_id": receipt_doc_id,
        "submitted_at": exec_state["submitted_at"],
    }


def stage_open_records_debrief(
    conn: Any,
    bid_id: int,
    actor: str = "Executive",
) -> Dict[str, Any]:
    """Stages a polite Texas Public Information Act (Ch. 552) debrief email in PendingOutbox."""
    bid = _load_bid_full(conn, bid_id)
    if not bid:
        raise ValueError(f"InstitutionalBid #{bid_id} not found.")

    recipient = bid.get("officer_email") or "records@agency.texas.gov"
    subject = f"Public Information Request — Bid Tabulation & Award Summary ({bid['solicitation_number']})"
    body = (
        f"<p>Hello {_html.escape(bid.get('procurement_officer') or 'Procurement & Public Information Officer')},</p>"
        f"<p>Under the Texas Public Information Act (Texas Government Code, Chapter 552), HWB Cleaning Services LLC "
        f"respectfully requests a copy of the final bid tabulation, winning vendor pricing summary, and evaluation "
        f"score sheet for <strong>{_html.escape(bid['solicitation_number'])} — {_html.escape(bid['title'])}</strong> "
        f"once the contract award is public.</p>"
        f"<p>Electronic delivery by email is preferred. Thank you for your time and assistance.</p>"
        f"<p>Respectfully,<br><strong>Humberto Dominguez</strong><br>CEO, HWB Cleaning Services LLC<br>"
        f"P.O. Box 38465, Dallas, TX 75238</p>"
    )
    with conn.cursor() as cur:
        cur.execute(
            """
            INSERT INTO "PendingOutbox" (recipient, subject, body, created_at, status)
            VALUES (%s, %s, %s, CURRENT_DATE, 'PENDING')
            RETURNING id;
            """,
            (recipient, subject, body),
        )
        outbox_id = int(cur.fetchone()[0])
        cur.execute(
            """
            INSERT INTO "GlobalActivities" (
                parent_id, parent_type, activity_type, description
            ) VALUES (%s, 'InstitutionalBid', 'Open Records Debrief Staged', %s);
            """,
            (bid_id, f"Texas Open Records debrief request staged in PendingOutbox #{outbox_id} by {actor}."),
        )
    conn.commit()
    return {
        "status": "success",
        "outbox_id": outbox_id,
        "recipient": recipient,
    }
