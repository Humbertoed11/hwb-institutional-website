"""
SigmaFidelity™ CRM Data & REST API Blueprint
Standard: HWB-QMS-7.6 Backend Architecture and Enterprise Standards SOP
Custodians: George (Systems Architect) & Silas Sync (VP of CRM)
"""

import os
import io
import re
import urllib.parse
import csv
import json
import hashlib
import secrets
import datetime
from datetime import datetime as dt_cls
import uuid
from flask import Blueprint, request, jsonify, Response, current_app, send_file
from werkzeug.utils import secure_filename
from flask_login import login_required, current_user
from core.services.database import get_db
from core.services.email_service import transmit_email
from core.services.search import parse_advanced_search
from core.services.sanitizer import (
    clean_phone, clean_currency, clean_sqft, clean_zip, clean_email, clean_city,
    extract_phone_digits, normalize_business_name, merge_comma_list,
    clean_state, clean_website, split_address_lines, is_valid_nanp_phone
)
from core.services.rate_limiter import rate_limit
from core.services.bot_defense import evaluate_bot_defense
from core.security import (
    encrypt_pii,
    decrypt_pii,
    mask_ssn,
    mask_account,
    log_sensitive_access,
    log_security_violation
)
from core.services.security_logger import log_security_event, extract_client_ip

crm_api_bp = Blueprint('crm_api', __name__)


def serialize_row(row):
    if not row:
        return None
    d = dict(row)
    d.pop('ssn_hmac', None)
    d.pop('ein_hmac', None)
    if 'activity_id' in d and 'id' not in d:
        d['id'] = d['activity_id']
    for k, v in d.items():
        if isinstance(v, (datetime.date, datetime.datetime)):
            d[k] = v.isoformat()
        elif hasattr(v, '__str__') and 'Decimal' in str(type(v)):
            d[k] = float(v)
    return d


def _row_val(row, key: str, idx: int = 0, default=None):
    """Safely extracts a value from either a RealDictRow/dict or a positional tuple/list."""
    if not row:
        return default
    if isinstance(row, dict):
        if key in row:
            return row[key]
        vals = list(row.values())
        return vals[idx] if 0 <= idx < len(vals) else default
    if isinstance(row, (tuple, list)):
        return row[idx] if 0 <= idx < len(row) else default
    return default


try:
    from core.services.embedding import get_embedding as calculate_query_embedding
except ImportError:
    def calculate_query_embedding(text):
        embedding = [0.0] * 1536
        if not text:
            return embedding
        sha = hashlib.sha256(text.encode("utf-8")).digest()
        for i in range(1536):
            byte_val = sha[i % len(sha)]
            val = (byte_val - 128) / 128.0
            embedding[i] = round(val, 6)
        return embedding



def log_and_abort_abac(module: str, action: str):
    """Logs forensic security event to SecurityAuditLogs and returns standard HTTP 403."""
    log_security_event(
        event_category='AUTHORIZATION',
        event_action='UNAUTHORIZED_API_MUTATION_BLOCKED',
        severity='WARNING',
        status_code=403,
        details={
            'module': module,
            'action': action,
            'endpoint': request.path,
            'method': request.method,
            'username': getattr(current_user, 'username', 'anonymous'),
            'role': getattr(current_user, 'role', 'None')
        }
    )
    return jsonify({
        'status': 'error',
        'error': 'Forbidden',
        'message': f'Forbidden: You do not have permission to {action} {module}.'
    }), 403


def _sanitize_snapshot_row(row):
    """Converts a database row dict into a JSON-safe snapshot dict (excluding binary/vector blobs)."""
    if not row:
        return None
    d = dict(row)
    clean = {}
    for k, v in d.items():
        if k in (
            'embedding', 'w9_tin_encrypted', 'ssn_encrypted',
            'direct_deposit_account_encrypted', 'ssn_hmac', 'ein_hmac'
        ):
            continue
        if isinstance(v, (bytes, memoryview)):
            continue
        if isinstance(v, (datetime.date, datetime.datetime)):
            clean[k] = v.isoformat()
        elif hasattr(v, '__str__') and 'Decimal' in str(type(v)):
            clean[k] = float(v)
        else:
            clean[k] = v
    return clean


def _create_delete_snapshot(cur, entity_type: str, table_name: str, pk_col: str, ids_list: list, child_records: dict = None) -> str:
    """Stores a recoverable JSON snapshot in SecurityAuditLogs before deleting records and returns a restore_token."""
    clean_ids = [int(x) for x in ids_list if str(x).isdigit()][:200]
    if not clean_ids:
        return ''
    cur.execute(f'SELECT * FROM "{table_name}" WHERE "{pk_col}" = ANY(%s);', (clean_ids,))
    rows = [_sanitize_snapshot_row(r) for r in cur.fetchall() if r]
    if not rows:
        return ''
    restore_token = uuid.uuid4().hex
    log_security_event(
        event_category='DATA_LIFECYCLE',
        event_action='RECORD_DELETED_SNAPSHOT',
        severity='WARNING',
        details={
            'restore_token': restore_token,
            'entity_type': entity_type,
            'table_name': table_name,
            'pk_col': pk_col,
            'records': rows,
            'child_records': child_records or {},
            'deleted_by': getattr(current_user, 'username', 'operator'),
        }
    )
    return restore_token


def _delete_leads_atomic(cur, lead_ids: list) -> str:
    """Snapshots Lead(s) and their Contacts/Activities, cleans up all FK/child tables, and deletes from Leads."""
    clean_ids = [int(x) for x in lead_ids if str(x).isdigit()]
    if not clean_ids:
        return ''
    child_payload = {}
    try:
        cur.execute('SELECT * FROM "Contacts" WHERE lead_id = ANY(%s) LIMIT 500;', (clean_ids,))
        child_payload['Contacts'] = [_sanitize_snapshot_row(r) for r in cur.fetchall() if r]
        cur.execute('SELECT * FROM "GlobalActivities" WHERE parent_id = ANY(%s) AND parent_type = %s LIMIT 500;', (clean_ids, 'Lead'))
        child_payload['GlobalActivities'] = [_sanitize_snapshot_row(r) for r in cur.fetchall() if r]
    except Exception:
        pass

    restore_token = _create_delete_snapshot(cur, 'lead', 'Leads', 'id', clean_ids, child_payload)

    # Clean up child tables in FK-safe order before deleting parent Lead rows
    cur.execute(
        'DELETE FROM "PendingOutbox" WHERE recipient_id IN (SELECT id FROM "CampaignRecipients" WHERE lead_id = ANY(%s));',
        (clean_ids,)
    )
    cur.execute('DELETE FROM "CampaignRecipients" WHERE lead_id = ANY(%s);', (clean_ids,))
    cur.execute('DELETE FROM "LeadStageHistory" WHERE lead_id = ANY(%s);', (clean_ids,))
    cur.execute('DELETE FROM "Contacts" WHERE lead_id = ANY(%s);', (clean_ids,))
    cur.execute('DELETE FROM "GlobalActivities" WHERE parent_id = ANY(%s) AND parent_type = %s;', (clean_ids, 'Lead'))
    cur.execute('DELETE FROM "Leads" WHERE id = ANY(%s);', (clean_ids,))
    return restore_token


def _delete_accounts_atomic(cur, account_ids: list) -> str:
    """Snapshots Account(s) and their Contacts/Activities, cleans up child tables, and deletes from Customers."""
    clean_ids = [int(x) for x in account_ids if str(x).isdigit()]
    if not clean_ids:
        return ''
    child_payload = {}
    try:
        cur.execute('SELECT * FROM "Contacts" WHERE account_id = ANY(%s) LIMIT 500;', (clean_ids,))
        child_payload['Contacts'] = [_sanitize_snapshot_row(r) for r in cur.fetchall() if r]
        cur.execute('SELECT * FROM "GlobalActivities" WHERE parent_id = ANY(%s) AND parent_type = %s LIMIT 500;', (clean_ids, 'Account'))
        child_payload['GlobalActivities'] = [_sanitize_snapshot_row(r) for r in cur.fetchall() if r]
    except Exception:
        pass

    restore_token = _create_delete_snapshot(cur, 'account', 'Customers', 'customer_id', clean_ids, child_payload)
    cur.execute('DELETE FROM "Contacts" WHERE account_id = ANY(%s);', (clean_ids,))
    cur.execute('DELETE FROM "GlobalActivities" WHERE parent_id = ANY(%s) AND parent_type = %s;', (clean_ids, 'Account'))
    cur.execute('DELETE FROM "Customers" WHERE customer_id = ANY(%s);', (clean_ids,))
    return restore_token


def _reinsert_snapshot_rows(cur, table_name: str, pk_col: str, rows: list) -> int:
    """Re-inserts snapshot rows into a whitelisted CRM table using existing column intersection."""
    allowed_tables = {
        'Leads': 'id',
        'Customers': 'customer_id',
        'JobApplicants': 'id',
        'SubcontractorPartners': 'id',
        'Employees': 'id',
        'Contacts': 'contact_id',
        'GlobalActivities': 'id',
    }
    if table_name not in allowed_tables or not rows:
        return 0

    cur.execute(
        'SELECT column_name FROM information_schema.columns WHERE table_schema = %s AND table_name = %s;',
        ('public', table_name)
    )
    valid_cols = {
        (r['column_name'] if isinstance(r, dict) else r[0])
        for r in cur.fetchall()
    }
    restored = 0
    for rec in rows:
        if not isinstance(rec, dict):
            continue
        cols = [
            c for c in rec.keys()
            if c in valid_cols and c not in (
                'embedding', 'w9_tin_encrypted', 'ssn_encrypted', 'direct_deposit_account_encrypted'
            )
        ]
        if not cols:
            continue
        col_sql = ', '.join(f'"{c}"' for c in cols)
        val_placeholders = ', '.join(['%s'] * len(cols))
        vals = [rec[c] for c in cols]
        cur.execute(
            f'INSERT INTO "{table_name}" ({col_sql}) VALUES ({val_placeholders}) ON CONFLICT DO NOTHING;',
            tuple(vals)
        )
        restored += cur.rowcount if cur.rowcount > 0 else 1
    return restored


@crm_api_bp.route('/api/v1/crm/restore-deleted', methods=['POST'])
@login_required
def api_restore_deleted_crm_record():
    """Restores a deleted Lead, Account, Applicant, or Subcontractor from its SecurityAuditLogs snapshot token."""
    data = request.get_json() or {}
    restore_token = (data.get('restore_token') or '').strip()
    if not restore_token or not re.match(r'^[a-f0-9]{16,64}$', restore_token):
        return jsonify({'status': 'error', 'message': 'Invalid or missing restore token.'}), 400

    conn = get_db(current_app.config['DATABASE_URL'])
    try:
        with conn.cursor() as cur:
            cur.execute('''
                SELECT details FROM "SecurityAuditLogs"
                WHERE event_action = 'RECORD_DELETED_SNAPSHOT'
                  AND details::text LIKE %s
                ORDER BY id DESC LIMIT 1;
            ''', (f'%{restore_token}%',))
            row = cur.fetchone()
            if not row:
                return jsonify({'status': 'error', 'message': 'Restore snapshot not found or expired.'}), 404

            raw_details = row['details'] if isinstance(row, dict) else row[0]
            details = json.loads(raw_details) if isinstance(raw_details, str) else (raw_details or {})
            if details.get('restore_token') != restore_token:
                return jsonify({'status': 'error', 'message': 'Restore token mismatch.'}), 404

            table_name = details.get('table_name')
            pk_col = details.get('pk_col')
            entity_type = details.get('entity_type', 'record')
            records = details.get('records') or []
            child_records = details.get('child_records') or {}

            restored_count = _reinsert_snapshot_rows(cur, table_name, pk_col, records)
            for child_table, child_rows in child_records.items():
                if child_rows:
                    _reinsert_snapshot_rows(cur, child_table, 'id', child_rows)

            conn.commit()
            try:
                from blueprints.operations import invalidate_operations_caches
                invalidate_operations_caches()
            except Exception:
                pass

            log_security_event(
                event_category='DATA_LIFECYCLE',
                event_action='RECORD_RESTORED_FROM_SNAPSHOT',
                severity='INFO',
                details={
                    'restore_token': restore_token,
                    'entity_type': entity_type,
                    'table_name': table_name,
                    'restored_count': restored_count,
                    'restored_by': getattr(current_user, 'username', 'operator'),
                }
            )
            return jsonify({
                'status': 'success',
                'entity_type': entity_type,
                'restored_count': restored_count,
                'message': f'Restored {restored_count} {entity_type} record(s).'
            })
    except Exception as e:
        conn.rollback()
        return jsonify({'status': 'error', 'message': str(e)}), 500
    finally:
        conn.close()



# --- Shared Walkthrough & Site Visit Outlook Lifecycle Helpers (BUG-186) ---

def _format_time_12h_label(raw_time: str) -> str:
    """Normalizes '14:00' or '2:00 pm' into '02:00 PM' (defaults to '10:00 AM')."""
    if not raw_time or not str(raw_time).strip():
        return '10:00 AM'
    pt = str(raw_time).strip().upper()
    for fmt in ('%I:%M %p', '%I:%M%p', '%H:%M', '%H:%M:%S'):
        try:
            return datetime.datetime.strptime(pt, fmt).strftime('%I:%M %p')
        except ValueError:
            continue
    return '10:00 AM'


def _sync_facility_outlook_invite(
    facility_name: str,
    location_text: str,
    pref_date: str,
    pref_time: str,
    conductor: str = 'Humberto Dominguez',
    host_name: str = '',
    host_phone: str = '',
    host_email: str = '',
    sqf_val: int = 0,
    notes_text: str = '',
    existing_event_id: str = '',
    existing_conductor_email: str = '',
    subject_prefix: str = 'Facility Walkthrough & Scope Assessment',
    actor_name: str = '',
    actor_email: str = '',
    duration_minutes: int = 45,
    include_internal_sqf: bool = True,
) -> tuple:
    """
    Creates or updates (PATCH) a Microsoft 365 Outlook calendar invite.
    Returns (saved_event_id, saved_conductor_email, created_bool, rescheduled_bool).
    """
    saved_ev_id = (existing_event_id or '').strip() or None
    saved_cond_mb = (existing_conductor_email or '').strip() or None
    cal_created = False
    cal_rescheduled = False
    try:
        from core.services.calendar_service import (
            create_calendar_event,
            update_calendar_event,
            delete_calendar_event,
            resolve_conductor_mailbox,
            invalidate_calendar_availability_cache,
        )
        invalidate_calendar_availability_cache()
        conductor_clean = (conductor or 'Humberto Dominguez').strip()
        conductor_mailbox, _, _ = resolve_conductor_mailbox(conductor_clean)
        time_12 = _format_time_12h_label(pref_time)
        parsed_t = datetime.datetime.strptime(time_12, '%I:%M %p').time()
        start_dt = datetime.datetime.strptime(str(pref_date).strip()[:10], '%Y-%m-%d').replace(
            hour=parsed_t.hour, minute=parsed_t.minute, second=0
        )
        end_dt = start_dt + datetime.timedelta(minutes=max(10, int(duration_minutes or 45)))
        start_iso = start_dt.strftime('%Y-%m-%dT%H:%M:%S')
        end_iso = end_dt.strftime('%Y-%m-%dT%H:%M:%S')

        is_rep_conductor = (conductor_clean != 'Humberto Dominguez')
        conductor_name_label = (
            conductor_clean if conductor_clean == 'Remote Sales Rep'
            else (conductor_clean or actor_name or 'Local Sales Representative')
        )
        conductor_display = (
            f"{conductor_name_label} (HWB Cleaning Services)"
            if is_rep_conductor
            else (
                "Humberto Dominguez (Owner & Operator - HWB Cleaning Services LLC)"
                if not include_internal_sqf
                else "Humberto Dominguez (CEO - HWB Cleaning Services)"
            )
        )
        subject_tag = f" [Conductor: {conductor_name_label}]" if is_rep_conductor else ""
        subject = f"{subject_prefix} - {facility_name}{subject_tag}"

        sqf_line = f"<p><strong>Cleanable SF:</strong> {int(sqf_val or 0):,} SF</p>" if include_internal_sqf else ""
        notes_block = (
            f'<div style="background: #f8fafc; border-left: 3px solid #2563eb; padding: 8px 12px; margin: 12px 0;"><strong>Visit Notes:</strong> {notes_text}</div>'
            if (notes_text or '').strip()
            else ''
        )
        body_html = f"""
        <div style="font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, sans-serif; font-size: 14px; color: #1e293b; line-height: 1.5;">
            <h2 style="color: #0f172a; margin-bottom: 12px; border-bottom: 2px solid #2563eb; padding-bottom: 6px;">{subject_prefix}</h2>
            <p><strong>Facility:</strong> {facility_name}</p>
            <p><strong>Address:</strong> {location_text}</p>
            <p><strong>Host / Contact:</strong> {host_name or 'Facility Manager'}</p>
            <p><strong>Direct Phone:</strong> {host_phone or 'Not listed'}</p>
            <p><strong>Email:</strong> {host_email or 'Not listed'}</p>
            {sqf_line}
            <p><strong>Walkthrough Visitor:</strong> {conductor_display} · (214) 586-0257</p>
            {notes_block}
        </div>
        """
        additional_atts = []
        if actor_email and '@' in actor_email:
            additional_atts.append({
                'email': actor_email,
                'name': actor_name or 'Sales Representative',
                'type': 'required',
            })

        cur_ev_id = (existing_event_id or '').strip()
        cur_ev_mb = (existing_conductor_email or '').strip()
        ok = False
        msg = ''
        ev_data = None
        if cur_ev_id:
            if cur_ev_mb and cur_ev_mb.lower() != conductor_mailbox.lower():
                delete_calendar_event(cur_ev_id, user_id=cur_ev_mb)
                cur_ev_id = ''
            else:
                ok, msg, ev_data = update_calendar_event(
                    event_id=cur_ev_id,
                    subject=subject,
                    start_iso=start_iso,
                    end_iso=end_iso,
                    body_html=body_html,
                    location_text=location_text,
                    attendee_email=host_email if (host_email and '@' in host_email) else None,
                    attendee_name=host_name,
                    user_id=conductor_mailbox,
                    additional_attendees=additional_atts,
                )
                if ok:
                    cal_rescheduled = True
                elif msg == 'EVENT_NOT_FOUND':
                    cur_ev_id = ''

        if not cur_ev_id:
            ok, msg, ev_data = create_calendar_event(
                subject=subject,
                start_iso=start_iso,
                end_iso=end_iso,
                body_html=body_html,
                location_text=location_text,
                attendee_email=host_email if (host_email and '@' in host_email) else None,
                attendee_name=host_name,
                user_id=conductor_mailbox,
                additional_attendees=additional_atts,
            )

        cal_created = bool(ok)
        if ok and isinstance(ev_data, dict) and ev_data.get('id'):
            saved_ev_id = ev_data.get('id')
            saved_cond_mb = conductor_mailbox
        elif ok and saved_ev_id:
            saved_cond_mb = conductor_mailbox
    except Exception:
        pass
    return saved_ev_id, saved_cond_mb, cal_created, cal_rescheduled


def _cancel_lead_outlook_walkthroughs(
    cur,
    lead_ids: list,
    actor_id: int = None,
    actor_name: str = 'Operator',
    reason: str = 'Lead moved to closed stage',
) -> int:
    """
    Deletes any linked Microsoft 365 Outlook walkthrough invites for the target leads,
    clears preferred_date / preferred_time / walkthrough_event_id, and records audit entries.
    """
    clean_ids = [int(x) for x in (lead_ids or []) if str(x).isdigit()]
    if not clean_ids:
        return 0
    cur.execute(
        '''
        SELECT id, preferred_date, preferred_time, walkthrough_event_id, walkthrough_conductor_email
        FROM "Leads"
        WHERE id = ANY(%s)
          AND (
              (preferred_date IS NOT NULL AND BTRIM(CAST(preferred_date AS TEXT)) != '')
              OR (walkthrough_event_id IS NOT NULL AND BTRIM(walkthrough_event_id) != '')
          );
        ''',
        (clean_ids,),
    )
    active_rows = cur.fetchall()
    if not active_rows:
        return 0

    try:
        from core.services.calendar_service import delete_calendar_event, invalidate_calendar_availability_cache
    except Exception:
        delete_calendar_event = None
        invalidate_calendar_availability_cache = None

    cancelled_ids = []
    for r in active_rows:
        lid = r['id'] if isinstance(r, dict) else r[0]
        p_date = (r['preferred_date'] if isinstance(r, dict) else r[1]) or ''
        p_time = (r['preferred_time'] if isinstance(r, dict) else r[2]) or ''
        ev_id = ((r['walkthrough_event_id'] if isinstance(r, dict) else r[3]) or '').strip()
        ev_mb = ((r['walkthrough_conductor_email'] if isinstance(r, dict) else r[4]) or '').strip() or None
        outlook_removed = False
        if ev_id and delete_calendar_event is not None:
            try:
                outlook_removed, _ = delete_calendar_event(ev_id, user_id=ev_mb)
            except Exception:
                outlook_removed = False
        cancelled_ids.append(lid)
        slot_txt = f"{str(p_date).strip()[:10]} {p_time}".strip() or "scheduled slot"
        out_note = " (Outlook invite removed)" if outlook_removed else ""
        cur.execute(
            '''
            INSERT INTO "GlobalActivities" (
                parent_id, parent_type, activity_type, outcome, description,
                created_by_user_id, created_by_name, task_status, completed_at
            )
            VALUES (%s, 'Lead', 'WALKTHROUGH_CANCELLED', 'Cancelled', %s, %s, %s, 'CLOSED', CURRENT_TIMESTAMP);
            ''',
            (
                lid,
                f"Walkthrough ({slot_txt}) auto-cancelled by {actor_name}: {reason}{out_note}.",
                actor_id,
                actor_name,
            ),
        )

    cur.execute(
        '''
        UPDATE "Leads"
        SET preferred_date = NULL,
            preferred_time = NULL,
            walkthrough_event_id = NULL,
            walkthrough_conductor_email = NULL,
            updated_at = CURRENT_TIMESTAMP
        WHERE id = ANY(%s);
        ''',
        (cancelled_ids,),
    )
    if invalidate_calendar_availability_cache is not None:
        try:
            invalidate_calendar_availability_cache()
        except Exception:
            pass
    return len(cancelled_ids)


# --- Accounts REST Endpoints ---

@crm_api_bp.route('/api/v1/accounts/<int:id>', methods=['GET', 'PUT', 'PATCH', 'DELETE'])
@login_required
def api_account_hub(id):
    conn = get_db(current_app.config['DATABASE_URL'])
    try:
        with conn.cursor() as cur:
            if request.method == 'GET':
                if not current_user.has_permission('accounts', 'view'):
                    return log_and_abort_abac('accounts', 'view')
                cur.execute('SELECT * FROM "Customers" WHERE customer_id = %s', (id,))
                acc = cur.fetchone()
                if not acc:
                    return jsonify({'status': 'error', 'message': 'Client account not found'}), 404
                if getattr(current_user, 'role', '') == 'Sales' and acc.get('assigned_rep_id') != current_user.id:
                    return log_and_abort_abac('accounts', 'view')
                cur.execute('SELECT * FROM "Contacts" WHERE account_id = %s', (id,))
                contacts = cur.fetchall()
                cur.execute('SELECT * FROM "GlobalActivities" WHERE parent_id = %s AND parent_type = %s ORDER BY timestamp DESC', (id, "Account"))
                activities = cur.fetchall()

                return jsonify({
                    'account': serialize_row(acc),
                    'contacts': [serialize_row(c) for c in contacts],
                    'activities': [serialize_row(a) for a in activities]
                })

            elif request.method in ['PUT', 'PATCH']:
                if not current_user.has_permission('accounts', 'edit'):
                    return log_and_abort_abac('accounts', 'edit')
                data = request.json or {}
                cur.execute('SELECT * FROM "Customers" WHERE customer_id = %s', (id,))
                current_acc = cur.fetchone()
                if not current_acc:
                    return jsonify({'status': 'error', 'message': 'Account not found'}), 404
                if getattr(current_user, 'role', '') == 'Sales' and current_acc.get('assigned_rep_id') != current_user.id:
                    return log_and_abort_abac('accounts', 'edit')

                def resolve(key, db_val):
                    val = data.get(key) if key in data else db_val
                    return val if val != "" else None

                def clean_date_val(val):
                    if val is None or str(val).strip() == '':
                        return None
                    return str(val).strip()

                def clean_num(val, default=0.0):
                    if val in (None, ''):
                        return default
                    try:
                        return float(val)
                    except (ValueError, TypeError):
                        return default

                def clean_int(val, default=0):
                    if val in (None, ''):
                        return default
                    try:
                        return int(val)
                    except (ValueError, TypeError):
                        return default

                sqf_val = data.get('sqf') if 'sqf' in data else current_acc['sqf']
                revenue_val = data.get('annual_revenue') if 'annual_revenue' in data else current_acc['annual_revenue']
                sqf_val = clean_sqft(sqf_val) if sqf_val not in ('', None) else 0
                revenue_val = clean_currency(revenue_val) if revenue_val not in ('', None) else 0.0

                cleanable_sqft = clean_int(data.get('cleanable_sqft'), current_acc.get('cleanable_sqft') or 0)
                monthly_billing_rate = clean_num(data.get('monthly_billing_rate'), current_acc.get('monthly_billing_rate') or 0.0)
                overtime_billing_rate = clean_num(data.get('overtime_billing_rate'), current_acc.get('overtime_billing_rate') or 0.0)
                escalation_clause_pct = clean_num(data.get('escalation_clause_pct'), current_acc.get('escalation_clause_pct') or 0.0)

                # Compliance & Dates
                contract_start_date = clean_date_val(data.get('contract_start_date')) if 'contract_start_date' in data else current_acc.get('contract_start_date')
                contract_expiration_date = clean_date_val(data.get('contract_expiration_date')) if 'contract_expiration_date' in data else current_acc.get('contract_expiration_date')
                coi_expiration_date = clean_date_val(data.get('coi_expiration_date')) if 'coi_expiration_date' in data else current_acc.get('coi_expiration_date')

                tax_exempt = bool(data.get('tax_exempt')) if 'tax_exempt' in data else bool(current_acc.get('tax_exempt') or False)
                tax_exempt_number = resolve('tax_exempt_number', current_acc.get('tax_exempt_number'))
                additional_insured_verified = bool(data.get('additional_insured_verified')) if 'additional_insured_verified' in data else bool(current_acc.get('additional_insured_verified', True))
                sb9_fingerprint_required = bool(data.get('sb9_fingerprint_required')) if 'sb9_fingerprint_required' in data else bool(current_acc.get('sb9_fingerprint_required', False))

                coi_liability_limit = resolve('coi_liability_limit', current_acc.get('coi_liability_limit')) or '$1,000,000 / $2,000,000'
                consumables_agreement = resolve('consumables_agreement', current_acc.get('consumables_agreement')) or 'Contractor Provides All Consumables'
                closet_access_instructions = resolve('closet_access_instructions', current_acc.get('closet_access_instructions'))
                service_shift_window = resolve('service_shift_window', current_acc.get('service_shift_window')) or 'Evening Shift (6:00 PM – 11:00 PM)'
                target_quality_level = resolve('target_quality_level', current_acc.get('target_quality_level')) or 'Level 2: Ordinary Tidiness (APPA Standard)'
                umbrella_name = resolve('umbrella_name', current_acc.get('umbrella_name'))
                cleaning_delivery_model = resolve('cleaning_delivery_model', current_acc.get('cleaning_delivery_model')) or 'OUTSOURCED'
                payment_terms = resolve('payment_terms', current_acc.get('payment_terms')) or 'Net 30'
                accounts_payable_email = clean_email(resolve('accounts_payable_email', current_acc.get('accounts_payable_email')))
                accounts_payable_phone = clean_phone(resolve('accounts_payable_phone', current_acc.get('accounts_payable_phone')))

                rep_id_raw = data.get('assigned_rep_id') if 'assigned_rep_id' in data else (data.get('owner_id') if 'owner_id' in data else current_acc.get('assigned_rep_id'))
                if rep_id_raw == '' or rep_id_raw is None or str(rep_id_raw).lower() in ['none', 'null']:
                    rep_id = None
                else:
                    try:
                        rep_id = int(rep_id_raw)
                    except (ValueError, TypeError):
                        rep_id = None

                # Poka-Yoke Automated Safeguard
                new_status = resolve('status', current_acc['status']) or 'Active'
                termination_date = current_acc.get('termination_date')
                termination_reason = resolve('termination_reason', current_acc.get('termination_reason'))

                work_orders_paused = 0
                if new_status in ['Terminated', 'Canceled', 'Operational Hold']:
                    if not termination_date and new_status in ['Terminated', 'Canceled']:
                        termination_date = datetime.date.today()
                    # Auto-pause matching active work orders
                    cur.execute('''
                        UPDATE "WorkOrders"
                        SET status = 'Paused', crew_notes = COALESCE(crew_notes, '') || ' [POKA-YOKE: Account status changed to ' || %s || ']'
                        WHERE customer_id = %s AND status IN ('Active', 'Scheduled', 'In Progress');
                    ''', (new_status, id))
                    work_orders_paused = cur.rowcount
                elif new_status == 'Active':
                    termination_date = None
                    termination_reason = None

                _ensure_customers_enterprise_columns(cur)
                raw_acc_addr = resolve('company_address', current_acc.get('company_address'))
                raw_acc_line2 = resolve('address_line_2', current_acc.get('address_line_2'))
                acc_addr_1, acc_addr_2 = split_address_lines(raw_acc_addr, raw_acc_line2)
                resolved_acc_email = clean_email(resolve('email', current_acc['email'])) or resolve('email', current_acc['email'])
                resolved_acc_state = clean_state(resolve('state', current_acc['state']), default='TX')
                resolved_acc_web = clean_website(resolve('website', current_acc.get('website')), fallback_email=resolved_acc_email)

                resolved_company_name = resolve('company_name', current_acc['company_name'])
                resolved_contact_name = resolve('contact_person_name', current_acc['contact_person_name'])
                resolved_acc_phone = clean_phone(resolve('phone', current_acc['phone'])) or resolve('phone', current_acc['phone'])
                resolved_acc_city = clean_city(resolve('city', current_acc['city'])) or resolve('city', current_acc['city'])
                resolved_acc_zip = clean_zip(resolve('zip', current_acc['zip'])) or resolve('zip', current_acc['zip'])

                visit_pref_date = current_acc.get('visit_preferred_date')
                visit_pref_time = current_acc.get('visit_preferred_time')
                visit_ev_id = current_acc.get('visit_event_id')
                visit_cond_mb = current_acc.get('visit_conductor_email')
                acc_cal_created = False
                acc_cal_rescheduled = False

                if new_status in ['Terminated', 'Canceled'] and (visit_ev_id or visit_pref_date):
                    try:
                        from core.services.calendar_service import delete_calendar_event, invalidate_calendar_availability_cache
                        if visit_ev_id:
                            delete_calendar_event(visit_ev_id, user_id=visit_cond_mb or None)
                        invalidate_calendar_availability_cache()
                    except Exception:
                        pass
                    visit_pref_date = None
                    visit_pref_time = None
                    visit_ev_id = None
                    visit_cond_mb = None
                elif data.get('schedule_visit') and str(data.get('visit_date') or data.get('next_action_date') or '').strip():
                    req_v_date = str(data.get('visit_date') or data.get('next_action_date')).strip()[:10]
                    req_v_time = str(data.get('visit_time') or '10:00 AM').strip()
                    if req_v_time.lower() in ('not specified', ''):
                        req_v_time = '10:00 AM'
                    req_conductor = str(data.get('conductor') or 'Humberto Dominguez').strip()

                    from core.services.calendar_service import check_walkthrough_slot_conflict
                    slot_ok, conflict_reason = check_walkthrough_slot_conflict(
                        conn=conn,
                        preferred_date=req_v_date,
                        preferred_time=req_v_time,
                        conductor=req_conductor,
                        exclude_account_id=id,
                    )
                    if not slot_ok:
                        return jsonify({
                            'status': 'error',
                            'code': 'CALENDAR_SLOT_CONFLICT',
                            'message': conflict_reason or 'Selected site visit slot is unavailable.',
                        }), 409

                    visit_pref_date = req_v_date
                    visit_pref_time = _format_time_12h_label(req_v_time)
                    if data.get('sync_calendar', True):
                        v_mgr = str(data.get('visit_manager') or resolved_contact_name or '').strip()
                        v_ph = str(data.get('visit_phone') or resolved_acc_phone or '').strip()
                        v_inst = str(data.get('visit_instructions') or '').strip()
                        loc_txt = f"{acc_addr_1 or ''}, {resolved_acc_city or ''}, {resolved_acc_state or 'TX'} {resolved_acc_zip or ''}".strip(', ') or "DFW Metroplex"
                        visit_ev_id, visit_cond_mb, acc_cal_created, acc_cal_rescheduled = _sync_facility_outlook_invite(
                            facility_name=resolved_company_name or 'Client Facility',
                            location_text=loc_txt,
                            pref_date=visit_pref_date,
                            pref_time=visit_pref_time,
                            conductor=req_conductor,
                            host_name=v_mgr if v_mgr != '--' else (resolved_contact_name or 'Facility Manager'),
                            host_phone=v_ph if v_ph != '--' else (resolved_acc_phone or ''),
                            host_email=resolved_acc_email,
                            sqf_val=sqf_val,
                            notes_text=v_inst,
                            existing_event_id=visit_ev_id,
                            existing_conductor_email=visit_cond_mb,
                            subject_prefix="Client Site Visit & Account Review",
                            actor_name=getattr(current_user, 'full_name', None) or getattr(current_user, 'username', None) or 'Sales Representative',
                            actor_email=getattr(current_user, 'email', None) or '',
                        )

                cur.execute('''
                    UPDATE "Customers" SET 
                        company_name = %s, contact_person_name = %s, email = %s, phone = %s, 
                        company_address = %s, address_line_2 = %s, city = %s, state = %s, zip = %s, website = %s, 
                        sqf = %s, cleanable_sqft = %s, annual_revenue = %s,
                        monthly_billing_rate = %s, overtime_billing_rate = %s, payment_terms = %s,
                        accounts_payable_email = %s, accounts_payable_phone = %s,
                        tax_exempt = %s, tax_exempt_number = %s,
                        contract_period = %s, contract_start_date = %s, contract_expiration_date = %s, escalation_clause_pct = %s,
                        coi_expiration_date = %s, coi_liability_limit = %s, additional_insured_verified = %s,
                        sb9_fingerprint_required = %s, consumables_agreement = %s, closet_access_instructions = %s,
                        service_shift_window = %s, frequency = %s, traffic_cycle = %s, quote_number = %s,
                        target_quality_level = %s, umbrella_name = %s, cleaning_delivery_model = %s,
                        status = %s, termination_date = %s, termination_reason = %s,
                        billing_address = %s, start_date = %s, assigned_rep_id = %s, notes = %s,
                        visit_preferred_date = %s, visit_preferred_time = %s,
                        visit_event_id = %s, visit_conductor_email = %s
                    WHERE customer_id = %s;
                ''', (
                    resolved_company_name, 
                    resolved_contact_name, 
                    resolved_acc_email, 
                    resolved_acc_phone,
                    acc_addr_1,
                    acc_addr_2,
                    resolved_acc_city, 
                    resolved_acc_state, 
                    resolved_acc_zip, 
                    resolved_acc_web, 
                    sqf_val, cleanable_sqft, revenue_val,
                    monthly_billing_rate, overtime_billing_rate, payment_terms,
                    accounts_payable_email, accounts_payable_phone,
                    tax_exempt, tax_exempt_number,
                    resolve('contract_period', current_acc['contract_period']),
                    contract_start_date, contract_expiration_date, escalation_clause_pct,
                    coi_expiration_date, coi_liability_limit, additional_insured_verified,
                    sb9_fingerprint_required, consumables_agreement, closet_access_instructions,
                    service_shift_window, resolve('frequency', current_acc['frequency']),
                    resolve('traffic_cycle', current_acc['traffic_cycle']), resolve('quote_number', current_acc['quote_number']),
                    target_quality_level, umbrella_name, cleaning_delivery_model,
                    new_status, termination_date, termination_reason,
                    resolve('billing_address', current_acc['billing_address']), 
                    resolve('next_action_date', current_acc['start_date']),
                    rep_id, resolve('notes', current_acc['notes']),
                    visit_pref_date, visit_pref_time, visit_ev_id, visit_cond_mb,
                    id
                ))

                if 'next_action_date' in data or 'notes' in data or data.get('schedule_visit'):
                    activity_type = 'SITE_VISIT' if (data.get('schedule_visit') or 'VISIT SCHEDULED' in (data.get('notes') or '')) else 'NOTE'
                    description = data.get('notes') or "Strategic profile update."
                    if data.get('schedule_visit') and acc_cal_created:
                        description = f"{description} (Outlook Calendar Event Confirmed)".strip()
                    cur.execute('''
                        INSERT INTO "GlobalActivities" (parent_id, parent_type, activity_type, description)
                        VALUES (%s, %s, %s, %s)
                    ''', (id, 'Account', activity_type, description))

                if rep_id != current_acc.get('assigned_rep_id'):
                    cur.execute('''
                        INSERT INTO "GlobalActivities" (parent_id, parent_type, activity_type, description)
                        VALUES (%s, %s, %s, %s)
                    ''', (id, 'Account', 'REP_ASSIGNED', f"Assigned sales rep updated to ID {rep_id}"))

                conn.commit()
                return jsonify({
                    'status': 'success',
                    'customer_id': id,
                    'account_status': new_status,
                    'work_orders_paused': work_orders_paused,
                    'calendar_created': acc_cal_created,
                    'calendar_rescheduled': acc_cal_rescheduled,
                    'message': f'Account #{id} ({current_acc["company_name"]}) master dossier updated.'
                })

            elif request.method == 'DELETE':
                if not current_user.has_permission('accounts', 'delete'):
                    return log_and_abort_abac('accounts', 'delete')
                if current_user.role == 'Sales':
                    return jsonify({'status': 'error', 'message': 'Deleting customer accounts is restricted for Sales personnel.'}), 403
                restore_token = _delete_accounts_atomic(cur, [id])
                conn.commit()
                try:
                    from blueprints.operations import invalidate_operations_caches
                    invalidate_operations_caches()
                except Exception:
                    pass
                return jsonify({'status': 'success', 'deleted_id': id, 'restore_token': restore_token})
    finally:
        conn.close()


@crm_api_bp.route('/api/v1/accounts/batch-action', methods=['POST'])
@login_required
def api_batch_account_action():
    data = request.get_json() or {}
    action = data.get('action')
    account_ids = data.get('account_ids', [])
    params = data.get('params', {})

    if not account_ids and action != 'undo_assign_owner':
        return jsonify({'status': 'error', 'message': 'No account IDs provided'}), 400

    conn = get_db(current_app.config['DATABASE_URL'])
    try:
        with conn.cursor() as cur:
            restore_token = ''
            if action == 'delete':
                if not current_user.has_permission('accounts', 'delete'):
                    return log_and_abort_abac('accounts', 'delete')
                restore_token = _delete_accounts_atomic(cur, account_ids)
            elif action == 'update_status':
                if not current_user.has_permission('accounts', 'edit'):
                    return log_and_abort_abac('accounts', 'edit')
                new_status = params.get('status', 'Active')
                cur.execute('UPDATE "Customers" SET status = %s WHERE customer_id = ANY(%s);', (new_status, account_ids))
            elif action == 'assign_owner':
                if not current_user.has_permission('accounts', 'edit'):
                    return log_and_abort_abac('accounts', 'edit')
                account_ids = [int(x) for x in account_ids if str(x).isdigit()]
                only_unassigned = bool(params.get('only_unassigned', False))
                cur.execute('SELECT customer_id, assigned_rep_id FROM "Customers" WHERE customer_id = ANY(%s) ORDER BY customer_id ASC;', (account_ids,))
                current_rows = cur.fetchall()
                previous_owners = {}
                eligible_ids = []
                for r in current_rows:
                    cid = r['customer_id'] if isinstance(r, dict) else r[0]
                    prev_rep = r['assigned_rep_id'] if isinstance(r, dict) else r[1]
                    if only_unassigned and prev_rep is not None:
                        continue
                    previous_owners[str(cid)] = prev_rep
                    eligible_ids.append(cid)

                owner_ids_list = params.get('owner_ids')
                if isinstance(owner_ids_list, list) and len(owner_ids_list) > 0:
                    clean_owner_ids = [int(x) for x in owner_ids_list if str(x).isdigit()]
                else:
                    raw_owner_id = params.get('owner_id')
                    clean_owner_ids = [int(raw_owner_id)] if (raw_owner_id not in (None, '', 'null', 'None') and str(raw_owner_id).isdigit()) else [None]

                for idx, cid in enumerate(eligible_ids):
                    assigned_uid = clean_owner_ids[idx % len(clean_owner_ids)]
                    cur.execute('UPDATE "Customers" SET assigned_rep_id = %s WHERE customer_id = %s;', (assigned_uid, cid))

                conn.commit()
                return jsonify({
                    'status': 'success',
                    'affected_count': len(eligible_ids),
                    'skipped_count': len(account_ids) - len(eligible_ids),
                    'previous_owners': previous_owners,
                })
            elif action == 'undo_assign_owner':
                if not current_user.has_permission('accounts', 'edit'):
                    return log_and_abort_abac('accounts', 'edit')
                prev_map = params.get('previous_owners') or {}
                restored = 0
                for cid_str, prev_uid in prev_map.items():
                    if str(cid_str).isdigit():
                        uid_val = int(prev_uid) if (prev_uid is not None and str(prev_uid).isdigit()) else None
                        cur.execute('UPDATE "Customers" SET assigned_rep_id = %s WHERE customer_id = %s;', (uid_val, int(cid_str)))
                        restored += 1
                conn.commit()
                return jsonify({'status': 'success', 'affected_count': restored})
            else:
                return jsonify({'status': 'error', 'message': f'Unknown action: {action}'}), 400
            
            conn.commit()
            try:
                from blueprints.operations import invalidate_operations_caches
                invalidate_operations_caches()
            except Exception:
                pass
            return jsonify({'status': 'success', 'affected_count': len(account_ids), 'restore_token': restore_token})
    except Exception as e:
        conn.rollback()
        return jsonify({'status': 'error', 'message': str(e)}), 500
    finally:
        conn.close()


@crm_api_bp.route('/api/v1/accounts/export-selected', methods=['POST'])
@login_required
def api_export_selected_accounts():
    if not current_user.has_permission('accounts', 'view'):
        return log_and_abort_abac('accounts', 'view')

    account_ids_raw = request.form.get('account_ids', '[]')
    try:
        account_ids = json.loads(account_ids_raw)
    except Exception:
        return "Invalid parameters", 400
        
    if not account_ids:
        return "No accounts selected", 400
        
    conn = get_db(current_app.config['DATABASE_URL'])
    try:
        with conn.cursor() as cur:
            cur.execute("""
                SELECT customer_id, company_name, contact_person_name, email, phone, company_address, city, state, zip, annual_revenue, sqf, status
                FROM "Customers" WHERE customer_id = ANY(%s) ORDER BY customer_id ASC;
            """, (account_ids,))
            rows = cur.fetchall()
            
            output = io.StringIO()
            writer = csv.writer(output)
            writer.writerow(['Account ID', 'Company Name', 'Contact Person', 'Email', 'Phone', 'Address', 'City', 'State', 'Zipcode', 'Annual Revenue', 'SQF', 'Status'])
            
            for r in rows:
                writer.writerow([r['customer_id'], r['company_name'], r['contact_person_name'], r['email'], r['phone'], r['company_address'], r['city'], r['state'], r['zip'], r['annual_revenue'], r['sqf'], r['status']])
                
            log_security_event(
                event_category='DATA_LIFECYCLE',
                event_action='BULK_DATA_EXPORT',
                severity='WARNING',
                details={'export_type': 'accounts', 'row_count': len(rows), 'requested_count': len(account_ids)}
            )

            response = Response(output.getvalue(), mimetype='text/csv')
            response.headers['Content-Disposition'] = f'attachment; filename=hwb_accounts_export_{datetime.datetime.now().strftime("%Y%m%d")}.csv'
            return response
    except Exception as e:
        return str(e), 500
    finally:
        conn.close()


@crm_api_bp.route('/api/v1/accounts/<int:id>/contacts', methods=['POST'])
@login_required
def api_account_add_contact(id):
    if not current_user.has_permission('accounts', 'edit'):
        return log_and_abort_abac('accounts', 'edit')
    conn = get_db(current_app.config['DATABASE_URL'])
    try:
        with conn.cursor() as cur:
            data = request.json
            cur.execute('''
                INSERT INTO "Contacts" (account_id, full_name, role, email, phone)
                VALUES (%s, %s, %s, %s, %s)
            ''', (id, data.get('full_name'), data.get('role'), clean_email(data.get('email')) or data.get('email'), clean_phone(data.get('phone')) or data.get('phone')))
            conn.commit()
            return jsonify({'status': 'success'})
    except Exception as e:
        return jsonify({'status': 'error', 'message': str(e)}), 500
    finally:
        if conn: conn.close()


# --- Leads REST Endpoints & Stage History Engine (BUG-157) ---

_CLEANING_MODEL_LABELS = {
    'UNKNOWN': 'Unknown',
    'IN_HOUSE': 'In-House Cleaning',
    'OUTSOURCED': 'Contract Cleaning',
}


def _normalize_cleaning_model(val: str) -> str:
    raw = str(val or '').strip()
    upper = raw.upper().replace('-', '_').replace(' ', '_')
    if upper in ('IN_HOUSE', 'IN_HOUSE_CLEANING', 'INHOUSE'):
        return 'IN_HOUSE'
    if upper in ('OUTSOURCED', 'CONTRACT', 'CONTRACT_CLEANING'):
        return 'OUTSOURCED'
    return 'UNKNOWN'


def _normalize_lead_status_and_cleaning_model(raw_status, raw_cleaning_model, current_lead: dict) -> tuple:
    """
    Normalizes Lead Status and Who Cleans (cleaning_delivery_model).
    Also provides backward compatibility if 'In-House Cleaning' or 'Contract Cleaning'
    is passed inside the status parameter.
    """
    curr_status_raw = str(current_lead.get('status') or 'New').strip()
    if curr_status_raw.upper() == 'NEW' or not curr_status_raw:
        curr_status = 'New'
    elif curr_status_raw == 'Trained':
        curr_status = 'Walkthrough Completed'
    elif curr_status_raw == 'Lost':
        curr_status = 'Not Interested'
    else:
        curr_status = curr_status_raw

    curr_model = _normalize_cleaning_model(current_lead.get('cleaning_delivery_model') or 'UNKNOWN')
    eff_model = _normalize_cleaning_model(raw_cleaning_model) if raw_cleaning_model is not None else curr_model

    if raw_status is None or str(raw_status).strip() == '':
        eff_status = curr_status
    else:
        s_in = str(raw_status).strip()
        if s_in.upper() == 'NEW':
            eff_status = 'New'
        elif s_in == 'Trained':
            eff_status = 'Walkthrough Completed'
        elif s_in == 'Lost':
            eff_status = 'Not Interested'
        elif s_in == 'In-House Cleaning':
            eff_model = 'IN_HOUSE'
            eff_status = curr_status if curr_status not in ('New', 'In-House Cleaning', 'Contract Cleaning') else 'Contacted'
        elif s_in == 'Contract Cleaning':
            eff_model = 'OUTSOURCED'
            eff_status = curr_status if curr_status not in ('New', 'In-House Cleaning', 'Contract Cleaning') else 'Contacted'
        else:
            eff_status = s_in

    return eff_status, eff_model


def _sync_email_suppression_if_needed(cur, email_val: str, status_val: str, actor_name: str) -> None:
    clean_em = clean_email(email_val or '')
    if not clean_em or status_val not in ('Unsubscribed', 'Do Not Call (DNC)'):
        return
    reason_label = 'Unsubscribed by Lead' if status_val == 'Unsubscribed' else 'Do Not Call / Do Not Contact (DNC)'
    try:
        cur.execute('''
            INSERT INTO "EmailSuppressionList" (email, reason, source)
            SELECT %s, %s, %s
            WHERE NOT EXISTS (
                SELECT 1 FROM "EmailSuppressionList" WHERE LOWER(BTRIM(email)) = LOWER(%s)
            );
        ''', (clean_em, f"{reason_label} ({actor_name})", 'CRM_LEAD_STATUS', clean_em))
    except Exception:
        pass


def _record_lead_stage_and_model_history(
    cur,
    lead_id: int,
    current_lead: dict,
    new_status: str,
    new_cleaning_model: str,
    actor_name: str,
    actor_id=None,
    disqualified_reason: str = None,
) -> None:
    """
    Records stage and Who Cleans transitions in LeadStageHistory, updates milestone timestamps
    on Leads, and writes plain-English entries to GlobalActivities.
    """
    old_status, old_model = _normalize_lead_status_and_cleaning_model(
        current_lead.get('status'),
        current_lead.get('cleaning_delivery_model'),
        current_lead,
    )

    if new_status and new_status != old_status:
        duration_sec = 0
        prev_ts = current_lead.get('status_changed_at') or current_lead.get('updated_at') or current_lead.get('created_at')
        if prev_ts and hasattr(prev_ts, 'timestamp'):
            try:
                now_epoch = datetime.datetime.now(prev_ts.tzinfo).timestamp() if getattr(prev_ts, 'tzinfo', None) else datetime.datetime.now().timestamp()
                duration_sec = max(0, int(now_epoch - prev_ts.timestamp()))
            except Exception:
                duration_sec = 0

        cur.execute('''
            INSERT INTO "LeadStageHistory" (
                lead_id, field_name, old_value, new_value,
                changed_by_user_id, changed_by_name, duration_seconds, changed_at
            )
            VALUES (%s, 'status', %s, %s, %s, %s, %s, CURRENT_TIMESTAMP);
        ''', (lead_id, old_status, new_status, actor_id, actor_name, duration_sec))

        cur.execute('UPDATE "Leads" SET status_changed_at = CURRENT_TIMESTAMP WHERE id = %s;', (lead_id,))
        if new_status == 'In Campaign':
            cur.execute('UPDATE "Leads" SET outreach_started_at = COALESCE(outreach_started_at, CURRENT_TIMESTAMP) WHERE id = %s;', (lead_id,))
        elif new_status == 'Engaged':
            cur.execute('UPDATE "Leads" SET engaged_at = COALESCE(engaged_at, CURRENT_TIMESTAMP) WHERE id = %s;', (lead_id,))
        elif new_status == 'Contacted':
            cur.execute('UPDATE "Leads" SET contacted_at = COALESCE(contacted_at, CURRENT_TIMESTAMP) WHERE id = %s;', (lead_id,))
        elif new_status == 'Qualified':
            cur.execute('UPDATE "Leads" SET qualified_at = COALESCE(qualified_at, CURRENT_TIMESTAMP) WHERE id = %s;', (lead_id,))
        elif new_status == 'Walkthrough Completed':
            cur.execute('UPDATE "Leads" SET walkthrough_completed_at = COALESCE(walkthrough_completed_at, CURRENT_TIMESTAMP) WHERE id = %s;', (lead_id,))
        elif new_status in ('Not Interested', 'Unsubscribed', 'Do Not Call (DNC)'):
            eff_reason = (disqualified_reason or new_status)[:100]
            cur.execute('''
                UPDATE "Leads"
                SET disqualified_at = CURRENT_TIMESTAMP,
                    disqualified_reason = %s
                WHERE id = %s;
            ''', (eff_reason, lead_id))

        stage_label_map = {
            'In Campaign': 'In Email Outreach',
            'Upgraded to Account': 'Upgraded to Client Account',
        }
        old_disp = stage_label_map.get(old_status, old_status)
        new_disp = stage_label_map.get(new_status, new_status)
        cur.execute('''
            INSERT INTO "GlobalActivities" (parent_id, parent_type, activity_type, description)
            VALUES (%s, 'Lead', 'STAGE_CHANGE', %s);
        ''', (lead_id, f"Lead stage changed from {old_disp} to {new_disp} by {actor_name}."))

    if new_cleaning_model and new_cleaning_model != old_model:
        cur.execute('''
            INSERT INTO "LeadStageHistory" (
                lead_id, field_name, old_value, new_value,
                changed_by_user_id, changed_by_name, duration_seconds, changed_at
            )
            VALUES (%s, 'cleaning_delivery_model', %s, %s, %s, %s, 0, CURRENT_TIMESTAMP);
        ''', (lead_id, old_model, new_cleaning_model, actor_id, actor_name))
        new_model_label = _CLEANING_MODEL_LABELS.get(new_cleaning_model, new_cleaning_model)
        cur.execute('''
            INSERT INTO "GlobalActivities" (parent_id, parent_type, activity_type, description)
            VALUES (%s, 'Lead', 'CLEANING_SETUP_UPDATED', %s);
        ''', (lead_id, f"Who Cleans set to {new_model_label} by {actor_name}."))


def _build_lead_stage_milestones(lead_row: dict, stage_history: list) -> dict:
    """Builds a clean dictionary of stage dates and days-in-stage for the Lead Details modal."""
    def fmt_ts(val):
        if not val:
            return None
        if hasattr(val, 'isoformat'):
            return val.isoformat()
        return str(val)

    history_dates = {}
    for sh in reversed(stage_history or []):
        fn = sh.get('field_name') if isinstance(sh, dict) else None
        nv = sh.get('new_value') if isinstance(sh, dict) else None
        ca = sh.get('changed_at') if isinstance(sh, dict) else None
        if fn == 'status' and nv and ca and nv not in history_dates:
            history_dates[nv] = fmt_ts(ca)

    created_val = fmt_ts(lead_row.get('created_at')) or fmt_ts(lead_row.get('input_date'))
    status_changed = lead_row.get('status_changed_at') or lead_row.get('updated_at') or lead_row.get('created_at')
    days_in_stage = 0
    if status_changed and hasattr(status_changed, 'timestamp'):
        try:
            now_epoch = datetime.datetime.now(status_changed.tzinfo).timestamp() if getattr(status_changed, 'tzinfo', None) else datetime.datetime.now().timestamp()
            days_in_stage = max(0, int((now_epoch - status_changed.timestamp()) // 86400))
        except Exception:
            days_in_stage = 0

    return {
        'new_at': history_dates.get('New') or created_val,
        'outreach_started_at': fmt_ts(lead_row.get('outreach_started_at')) or history_dates.get('In Campaign') or fmt_ts(lead_row.get('last_campaigned_at')),
        'engaged_at': fmt_ts(lead_row.get('engaged_at')) or history_dates.get('Engaged'),
        'contacted_at': fmt_ts(lead_row.get('contacted_at')) or history_dates.get('Contacted'),
        'qualified_at': fmt_ts(lead_row.get('qualified_at')) or history_dates.get('Qualified'),
        'walkthrough_completed_at': fmt_ts(lead_row.get('walkthrough_completed_at')) or history_dates.get('Walkthrough Completed'),
        'converted_at': fmt_ts(lead_row.get('converted_at')) or history_dates.get('Upgraded to Account'),
        'disqualified_at': fmt_ts(lead_row.get('disqualified_at')) or history_dates.get('Not Interested') or history_dates.get('Unsubscribed') or history_dates.get('Do Not Call (DNC)'),
        'disqualified_reason': lead_row.get('disqualified_reason'),
        'status_changed_at': fmt_ts(status_changed),
        'days_in_current_stage': days_in_stage,
    }


_LEAD_NOTES_COLUMNS_ENSURED = False
_CUSTOMERS_COLUMNS_ENSURED = False


def _ensure_customers_enterprise_columns(cur) -> None:
    """Ensures Customers has umbrella_name and full Client Account lifecycle/billing/COI columns (runs once per worker)."""
    global _CUSTOMERS_COLUMNS_ENSURED
    if _CUSTOMERS_COLUMNS_ENSURED:
        return
    cur.execute('''
        ALTER TABLE "Customers" ADD COLUMN IF NOT EXISTS umbrella_name VARCHAR(100);
        ALTER TABLE "Customers" ADD COLUMN IF NOT EXISTS is_dnc BOOLEAN DEFAULT FALSE;
        ALTER TABLE "Customers" ADD COLUMN IF NOT EXISTS cleaning_delivery_model VARCHAR(50) DEFAULT 'DIRECT_W2';
        ALTER TABLE "Customers" ADD COLUMN IF NOT EXISTS status TEXT DEFAULT 'Active';
        ALTER TABLE "Customers" ADD COLUMN IF NOT EXISTS address_line_2 VARCHAR(100);
        ALTER TABLE "Customers" ADD COLUMN IF NOT EXISTS website TEXT;
        ALTER TABLE "Customers" ADD COLUMN IF NOT EXISTS facility_type TEXT;
        ALTER TABLE "Customers" ADD COLUMN IF NOT EXISTS industry TEXT;
        ALTER TABLE "Customers" ADD COLUMN IF NOT EXISTS sqf INTEGER DEFAULT 0;
        ALTER TABLE "Customers" ADD COLUMN IF NOT EXISTS traffic_cycle TEXT;
        ALTER TABLE "Customers" ADD COLUMN IF NOT EXISTS annual_revenue DOUBLE PRECISION DEFAULT 0.0;
        ALTER TABLE "Customers" ADD COLUMN IF NOT EXISTS assigned_rep_id INTEGER;
        ALTER TABLE "Customers" ADD COLUMN IF NOT EXISTS notes TEXT;
        ALTER TABLE "Customers" ADD COLUMN IF NOT EXISTS billing_address TEXT;
        ALTER TABLE "Customers" ADD COLUMN IF NOT EXISTS contract_period TEXT;
        ALTER TABLE "Customers" ADD COLUMN IF NOT EXISTS frequency TEXT;
        ALTER TABLE "Customers" ADD COLUMN IF NOT EXISTS quote_number TEXT;
        ALTER TABLE "Customers" ADD COLUMN IF NOT EXISTS payment_terms TEXT;
        ALTER TABLE "Customers" ADD COLUMN IF NOT EXISTS start_date DATE;
        ALTER TABLE "Customers" ADD COLUMN IF NOT EXISTS start_time TEXT;
        ALTER TABLE "Customers" ADD COLUMN IF NOT EXISTS cleanable_sqft INTEGER DEFAULT 0;
        ALTER TABLE "Customers" ADD COLUMN IF NOT EXISTS monthly_billing_rate NUMERIC(10,2) DEFAULT 0.00;
        ALTER TABLE "Customers" ADD COLUMN IF NOT EXISTS overtime_billing_rate NUMERIC(10,2) DEFAULT 0.00;
        ALTER TABLE "Customers" ADD COLUMN IF NOT EXISTS accounts_payable_email VARCHAR(150);
        ALTER TABLE "Customers" ADD COLUMN IF NOT EXISTS accounts_payable_phone VARCHAR(50);
        ALTER TABLE "Customers" ADD COLUMN IF NOT EXISTS tax_exempt BOOLEAN DEFAULT FALSE;
        ALTER TABLE "Customers" ADD COLUMN IF NOT EXISTS tax_exempt_number VARCHAR(100);
        ALTER TABLE "Customers" ADD COLUMN IF NOT EXISTS contract_start_date DATE;
        ALTER TABLE "Customers" ADD COLUMN IF NOT EXISTS contract_expiration_date DATE;
        ALTER TABLE "Customers" ADD COLUMN IF NOT EXISTS escalation_clause_pct NUMERIC(5,2) DEFAULT 0.00;
        ALTER TABLE "Customers" ADD COLUMN IF NOT EXISTS coi_expiration_date DATE;
        ALTER TABLE "Customers" ADD COLUMN IF NOT EXISTS coi_liability_limit VARCHAR(100) DEFAULT '$1,000,000 / $2,000,000';
        ALTER TABLE "Customers" ADD COLUMN IF NOT EXISTS additional_insured_verified BOOLEAN DEFAULT TRUE;
        ALTER TABLE "Customers" ADD COLUMN IF NOT EXISTS sb9_fingerprint_required BOOLEAN DEFAULT FALSE;
        ALTER TABLE "Customers" ADD COLUMN IF NOT EXISTS consumables_agreement VARCHAR(100) DEFAULT 'Contractor Provides All Consumables';
        ALTER TABLE "Customers" ADD COLUMN IF NOT EXISTS closet_access_instructions TEXT;
        ALTER TABLE "Customers" ADD COLUMN IF NOT EXISTS target_quality_level VARCHAR(100) DEFAULT 'Level 2: Ordinary Tidiness (APPA Standard)';
        ALTER TABLE "Customers" ADD COLUMN IF NOT EXISTS termination_date DATE;
        ALTER TABLE "Customers" ADD COLUMN IF NOT EXISTS termination_reason VARCHAR(255);
        ALTER TABLE "Customers" ADD COLUMN IF NOT EXISTS service_shift_window VARCHAR(100) DEFAULT 'Evening Shift (6:00 PM – 11:00 PM)';
        ALTER TABLE "Customers" ADD COLUMN IF NOT EXISTS visit_preferred_date VARCHAR(20);
        ALTER TABLE "Customers" ADD COLUMN IF NOT EXISTS visit_preferred_time VARCHAR(32);
        ALTER TABLE "Customers" ADD COLUMN IF NOT EXISTS visit_event_id VARCHAR(255);
        ALTER TABLE "Customers" ADD COLUMN IF NOT EXISTS visit_conductor_email VARCHAR(160);
    ''')
    _CUSTOMERS_COLUMNS_ENSURED = True


def _ensure_lead_notes_enterprise_columns(cur) -> None:
    """Ensures GlobalActivities and Leads have the 9-Pillar Enterprise Notes & Mandatory Follow-Up Task columns (runs once per worker)."""
    global _LEAD_NOTES_COLUMNS_ENSURED
    _ensure_customers_enterprise_columns(cur)
    if _LEAD_NOTES_COLUMNS_ENSURED:
        return
    cur.execute('''
        ALTER TABLE "GlobalActivities" ADD COLUMN IF NOT EXISTS created_by_user_id INTEGER;
        ALTER TABLE "GlobalActivities" ADD COLUMN IF NOT EXISTS created_by_name VARCHAR(120);
        ALTER TABLE "GlobalActivities" ADD COLUMN IF NOT EXISTS outcome VARCHAR(80);
        ALTER TABLE "GlobalActivities" ADD COLUMN IF NOT EXISTS is_pinned BOOLEAN DEFAULT FALSE;
        ALTER TABLE "GlobalActivities" ADD COLUMN IF NOT EXISTS updated_at TIMESTAMP WITH TIME ZONE;
        ALTER TABLE "GlobalActivities" ADD COLUMN IF NOT EXISTS edited_by_name VARCHAR(120);
        ALTER TABLE "GlobalActivities" ADD COLUMN IF NOT EXISTS revision_history JSONB DEFAULT '[]'::jsonb;
        ALTER TABLE "GlobalActivities" ADD COLUMN IF NOT EXISTS follow_up_date VARCHAR(20);
        ALTER TABLE "GlobalActivities" ADD COLUMN IF NOT EXISTS follow_up_action VARCHAR(80);
        ALTER TABLE "GlobalActivities" ADD COLUMN IF NOT EXISTS task_status VARCHAR(20) DEFAULT 'OPEN';
        ALTER TABLE "GlobalActivities" ADD COLUMN IF NOT EXISTS completed_at TIMESTAMP WITH TIME ZONE;
        ALTER TABLE "Leads" ADD COLUMN IF NOT EXISTS notes_updated_at TIMESTAMP WITH TIME ZONE;
        ALTER TABLE "Leads" ADD COLUMN IF NOT EXISTS notes_updated_by VARCHAR(120);
        ALTER TABLE "Leads" ADD COLUMN IF NOT EXISTS notes_revision_history JSONB DEFAULT '[]'::jsonb;
        ALTER TABLE "Leads" ADD COLUMN IF NOT EXISTS walkthrough_event_id VARCHAR(255);
        ALTER TABLE "Leads" ADD COLUMN IF NOT EXISTS walkthrough_conductor_email VARCHAR(160);
        ALTER TABLE "Customers" ADD COLUMN IF NOT EXISTS visit_preferred_date VARCHAR(20);
        ALTER TABLE "Customers" ADD COLUMN IF NOT EXISTS visit_preferred_time VARCHAR(32);
        ALTER TABLE "Customers" ADD COLUMN IF NOT EXISTS visit_event_id VARCHAR(255);
        ALTER TABLE "Customers" ADD COLUMN IF NOT EXISTS visit_conductor_email VARCHAR(160);
    ''')
    # Backfill open worked leads that have logged notes/touchpoints or active stages but missing/past next_action_date (BUG-165)
    try:
        next_bday_1 = compute_next_business_day_iso(1)
        next_bday_2 = compute_next_business_day_iso(2)
        next_bday_3 = compute_next_business_day_iso(3)
        today_iso = datetime.date.today().strftime('%Y-%m-%d')
        # 1. Clear next_action_date on terminal stages
        cur.execute('''
            UPDATE "Leads"
            SET next_action_date = NULL
            WHERE status IN ('Not Interested', 'Unsubscribed', 'Do Not Call (DNC)', 'ARCHIVED')
              AND next_action_date IS NOT NULL;
        ''')
        # 2. Backfill open worked leads (with notes, GlobalActivities, or active stage) whose next_action_date is NULL or in the past
        cur.execute('''
            UPDATE "Leads" l
            SET next_action_date = CASE
                WHEN l.status IN ('Walkthrough Completed', 'Qualified', 'Engaged') THEN %s
                WHEN l.status = 'Contacted' THEN %s
                ELSE %s
            END
            WHERE COALESCE(l.is_converted, FALSE) = FALSE
              AND COALESCE(l.is_duplicate, FALSE) = FALSE
              AND COALESCE(l.status, 'New') NOT IN ('Not Interested', 'Unsubscribed', 'Do Not Call (DNC)', 'ARCHIVED')
              AND (
                  NULLIF(BTRIM(COALESCE(l.next_action_date, '')), '') IS NULL
                  OR BTRIM(l.next_action_date) < %s
              )
              AND (
                  l.status IN ('In Campaign', 'Engaged', 'Contacted', 'Qualified', 'Walkthrough Completed')
                  OR NULLIF(BTRIM(COALESCE(l.notes, '')), '') IS NOT NULL
                  OR EXISTS (
                      SELECT 1 FROM "GlobalActivities" ga
                      WHERE ga.parent_type = 'Lead' AND ga.parent_id = l.id
                  )
              );
        ''', (next_bday_1, next_bday_2, next_bday_3, today_iso))
    except Exception:
        pass
    _LEAD_NOTES_COLUMNS_ENSURED = True


def compute_next_business_day_iso(offset_business_days: int = 3, base_date: datetime.date = None) -> str:
    """Calculates a future Mon-Fri business date (YYYY-MM-DD) skipping Saturdays and Sundays."""
    d = base_date or datetime.date.today()
    days_to_add = max(0, int(offset_business_days))
    if days_to_add == 0:
        if d.weekday() == 5:
            d += datetime.timedelta(days=2)
        elif d.weekday() == 6:
            d += datetime.timedelta(days=1)
        return d.strftime('%Y-%m-%d')
    added = 0
    while added < days_to_add:
        d += datetime.timedelta(days=1)
        if d.weekday() < 5:
            added += 1
    return d.strftime('%Y-%m-%d')


def compute_mandatory_followup_date(
    explicit_date: str = None,
    note_text: str = None,
    activity_type: str = None,
    outcome: str = None,
    status: str = None,
    current_next_date: str = None,
    preferred_date: str = None,
) -> tuple:
    """
    4-Pillar Mandatory Follow-Up & Task Engine (BUG-165):
    Returns (resolved_next_action_date, follow_up_action, task_status).
    - Terminal statuses ('Not Interested', 'Unsubscribed', 'Do Not Call (DNC)', 'ARCHIVED') -> (None, None, 'CLOSED')
    - Open statuses ('New', 'In Campaign', 'Engaged', 'Contacted', 'Qualified', 'Walkthrough Completed') ->
      guarantees a valid today/future YYYY-MM-DD date and an explicit follow-up task label.
    """
    norm_status = str(status or 'New').strip()
    norm_outcome = str(outcome or '').strip()
    norm_type = str(activity_type or 'Note').strip()

    if (
        norm_status in ('Not Interested', 'Unsubscribed', 'Do Not Call (DNC)', 'ARCHIVED')
        or norm_outcome in ('Not Interested', 'Unsubscribed', 'Do Not Call (DNC)')
        or norm_type in ('Not Interested', 'Unsubscribed', 'Do Not Call (DNC)')
    ):
        return None, None, 'CLOSED'

    today_iso = datetime.date.today().strftime('%Y-%m-%d')

    # Determine default follow-up action label
    combined_sig = f"{norm_type} {norm_outcome} {note_text or ''}".lower()
    if 'walkthrough' in combined_sig or 'visit' in combined_sig or norm_status == 'Walkthrough Completed':
        action_label = 'Walkthrough Follow-Up'
    elif 'quote' in combined_sig or 'proposal' in combined_sig or 'bid' in combined_sig or 'price' in combined_sig:
        action_label = 'Proposal & Quote Check-In'
    elif 'email' in combined_sig or 'info' in combined_sig or 'packet' in combined_sig or 'brochure' in combined_sig:
        action_label = 'Send Info & Call Back'
    else:
        action_label = 'Follow-Up Call'

    # 1. Explicit date supplied by caller (if today or in the future)
    if explicit_date and str(explicit_date).strip():
        cand = str(explicit_date).strip()[:10]
        if re.match(r'^\d{4}-\d{2}-\d{2}$', cand) and cand >= today_iso:
            return cand, action_label, 'OPEN'

    # 2. Walkthrough preferred date (if booking a walkthrough in the future)
    if preferred_date and str(preferred_date).strip():
        cand_pref = str(preferred_date).strip()[:10]
        if re.match(r'^\d{4}-\d{2}-\d{2}$', cand_pref) and cand_pref >= today_iso:
            return cand_pref, 'Confirm Scheduled Walkthrough', 'OPEN'

    # 3. Natural-language follow-up date extracted from note text
    if note_text:
        extracted = extract_smart_lead_fields_from_note(note_text)
        ext_date = extracted.get('next_action_date')
        if ext_date and ext_date >= today_iso:
            return ext_date, extracted.get('follow_up_action') or action_label, 'OPEN'

    # 4. Existing future next_action_date on the lead (only if caller didn't log a new call outcome requiring a fresh SLA)
    if current_next_date and str(current_next_date).strip():
        cand_curr = str(current_next_date).strip()[:10]
        if re.match(r'^\d{4}-\d{2}-\d{2}$', cand_curr) and cand_curr >= today_iso and not norm_outcome:
            return cand_curr, action_label, 'OPEN'

    # 5. Smart SLA Business-Day Fallback by Call/Note Outcome
    sig = f"{norm_type} {norm_outcome}".lower()
    if any(k in sig for k in ('no answer', 'busy', 'line busy', 'walkthrough completed', 'interested', 'walkthrough requested')):
        offset_days = 1
    elif any(k in sig for k in ('voicemail', 'left message', 'gatekeeper', 'receptionist')):
        offset_days = 2
    else:
        offset_days = 3

    return compute_next_business_day_iso(offset_days), action_label, 'OPEN'


def extract_smart_lead_fields_from_note(note_text: str) -> dict:
    """
    Zero-Double-Entry Smart Note Extractor (BUG-159).
    Detects emails, phone numbers, square footage, capacity, stated budget, and Who Cleans
    from natural-language sales notes.
    """
    if not note_text or not str(note_text).strip():
        return {}
    text = str(note_text).strip()
    extracted = {}

    # 1. Email detection
    m_email = re.search(r'\b([a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,})\b', text)
    if m_email:
        cand_email = clean_email(m_email.group(1))
        if cand_email:
            extracted['email'] = cand_email

    # 2. Phone number detection
    m_phone = re.search(r'(?<!\d)(\(?\d{3}\)?[-.\s]\d{3}[-.\s]\d{4})(?!\d)', text)
    if m_phone:
        cand_phone = clean_phone(m_phone.group(1))
        if cand_phone:
            extracted['phone'] = cand_phone

    # 3. Square Footage detection (e.g. "14,500 sqf", "14500 sf", "14,500 sq ft", "14.5k sf")
    m_sqf_k = re.search(r'\b(\d+(?:\.\d+)?)\s*k\s*(?:sq\.?\s*ft\.?|sqft|sqf|sf)\b', text, re.I)
    m_sqf = re.search(r'\b(\d{1,3}(?:,\d{3})+|\d{3,6})\s*(?:sq\.?\s*ft\.?|sqft|sqf|sf|square\s+feet)\b', text, re.I)
    if m_sqf_k:
        try:
            extracted['sqf'] = int(round(float(m_sqf_k.group(1)) * 1000))
        except Exception:
            pass
    elif m_sqf:
        try:
            extracted['sqf'] = int(m_sqf.group(1).replace(',', ''))
        except Exception:
            pass

    # 4. Capacity / Enrollment detection (e.g. "185 kids", "185 children", "capacity 185")
    m_cap = re.search(r'\b(?:capacity\s*(?:of|:)?\s*(\d{2,4})|(\d{2,4})\s*(?:kids|children|students|licensed\s+capacity))\b', text, re.I)
    if m_cap:
        try:
            cap_str = m_cap.group(1) or m_cap.group(2)
            extracted['capacity'] = int(cap_str)
        except Exception:
            pass

    # 5. Stated Budget / Monthly Rate detection (e.g. "$2,850/mo", "$2850 per month", "$34,000/yr")
    m_budget = re.search(r'(\$\s?\d{1,3}(?:,\d{3})*(?:\.\d{2})?\s*(?:/|\s*per\s*|\s*a\s*)?(?:mo|month|wk|week|yr|year)?)', text, re.I)
    if m_budget:
        raw_b = re.sub(r'\s+', ' ', m_budget.group(1)).strip()
        if any(tok in raw_b.lower() for tok in ('/mo', 'month', '/yr', 'year', '/wk', 'week')) or 'budget' in text.lower() or 'paying' in text.lower() or 'rate' in text.lower():
            extracted['budget_range'] = raw_b

    # 6. Who Cleans (In-House vs Contract Cleaning)
    lower_t = text.lower()
    if any(k in lower_t for k in ('in-house', 'in house', 'own staff', 'internal staff', 'teachers clean', 'staff cleans')):
        extracted['cleaning_delivery_model'] = 'IN_HOUSE'
    elif any(k in lower_t for k in ('jan-pro', 'janpro', 'city wide', 'citywide', 'coverall', 'anago', 'stratus', 'servicemaster', 'joro', 'contract cleaning', 'contract crew', 'outside crew', 'outside company', 'outsourced', 'current vendor')):
        extracted['cleaning_delivery_model'] = 'OUTSOURCED'

    # 7. Natural-Language Follow-Up Date & Task Action Detection (BUG-165)
    today_d = datetime.date.today()
    followup_date = None
    # Explicit MM/DD/YYYY or YYYY-MM-DD in note
    m_iso_d = re.search(r'\b(202[6-9]-\d{2}-\d{2})\b', text)
    m_us_d = re.search(r'\b(\d{1,2})/(\d{1,2})/(202[6-9])\b', text)
    if m_iso_d:
        followup_date = m_iso_d.group(1)
    elif m_us_d:
        try:
            mm, dd, yyyy = int(m_us_d.group(1)), int(m_us_d.group(2)), int(m_us_d.group(3))
            followup_date = datetime.date(yyyy, mm, dd).strftime('%Y-%m-%d')
        except Exception:
            pass
    elif re.search(r'\btomorrow\b', lower_t):
        followup_date = compute_next_business_day_iso(1, today_d)
    elif re.search(r'\bnext\s+week\b', lower_t):
        followup_date = compute_next_business_day_iso(5, today_d)
    elif re.search(r'\bnext\s+month\b', lower_t):
        followup_date = compute_next_business_day_iso(20, today_d)
    else:
        m_in_days = re.search(r'\bin\s+(\d{1,2})\s+(?:business\s+)?(day|days|week|weeks)\b', lower_t)
        if m_in_days:
            qty = int(m_in_days.group(1))
            unit = m_in_days.group(2)
            b_days = qty * 5 if 'week' in unit else qty
            followup_date = compute_next_business_day_iso(min(b_days, 60), today_d)
        else:
            weekday_map = {
                'monday': 0, 'mon': 0,
                'tuesday': 1, 'tue': 1, 'tues': 1,
                'wednesday': 2, 'wed': 2,
                'thursday': 3, 'thu': 3, 'thur': 3, 'thurs': 3,
                'friday': 4, 'fri': 4,
            }
            m_wd = re.search(
                r'\b(?:call\s+back|follow[\s-]*up|try\s+again|reach\s+out|check\s+back|on|next|this)\s+(?:on\s+|next\s+|this\s+)?(monday|tuesday|wednesday|thursday|friday|mon|tues|tue|wed|thurs|thur|thu|fri)\b',
                lower_t
            )
            if m_wd:
                target_wd = weekday_map.get(m_wd.group(1))
                if target_wd is not None:
                    days_ahead = (target_wd - today_d.weekday() + 7) % 7
                    if days_ahead == 0:
                        days_ahead = 7
                    followup_date = (today_d + datetime.timedelta(days=days_ahead)).strftime('%Y-%m-%d')

    if followup_date:
        extracted['next_action_date'] = followup_date
        if any(w in lower_t for w in ('walkthrough', 'tour', 'site visit', 'visit')):
            extracted['follow_up_action'] = 'Walkthrough Follow-Up'
        elif any(w in lower_t for w in ('email', 'send', 'packet', 'brochure', 'quote', 'proposal')):
            extracted['follow_up_action'] = 'Send Info & Call Back'
        else:
            extracted['follow_up_action'] = 'Follow-Up Call'

    return extracted


@crm_api_bp.route('/api/v1/leads/<int:id>', methods=['GET', 'PUT', 'PATCH', 'DELETE'])
@login_required
def api_lead_hub(id):
    conn = get_db(current_app.config['DATABASE_URL'])
    try:
        with conn.cursor() as cur:
            if request.method == 'GET':
                if not current_user.has_permission('leads', 'view'):
                    return log_and_abort_abac('leads', 'view')
                cur.execute('SELECT * FROM "Leads" WHERE id = %s', (id,))
                lead = cur.fetchone()
                if not lead:
                    return jsonify({'status': 'error', 'message': 'Lead not found'}), 404
                if getattr(current_user, 'role', '') == 'Sales' and lead.get('owner_id') != current_user.id:
                    return jsonify({'status': 'error', 'message': 'Access restricted: Sales representatives may only view leads assigned to their profile.'}), 403
                cur.execute('SELECT * FROM "Contacts" WHERE lead_id = %s', (id,))
                contacts = cur.fetchall()
                cur.execute('''
                    SELECT * FROM "GlobalActivities"
                    WHERE parent_id = %s AND parent_type = %s
                    ORDER BY COALESCE(is_pinned, FALSE) DESC, timestamp DESC, activity_id DESC
                ''', (id, "Lead"))
                activities = cur.fetchall()
                sister_count = 0
                if lead.get('umbrella_name'):
                    cur.execute(
                        'SELECT COUNT(*) AS cnt FROM "Leads" WHERE umbrella_name = %s AND id != %s AND COALESCE(is_converted, FALSE) = FALSE;',
                        (lead.get('umbrella_name'), id),
                    )
                    sc_row = cur.fetchone()
                    sister_count = (sc_row['cnt'] if isinstance(sc_row, dict) else sc_row[0]) if sc_row else 0
                cur.execute('''
                    SELECT cr.id as recipient_id, cr.campaign_id, mc.name as campaign_name, mc.campaign_code,
                           cr.status as campaign_status, cr.current_step, cr.open_count, cr.opened_at,
                           cr.click_count, cr.clicked_at, cr.recipient_email, mc.sender_persona
                    FROM "CampaignRecipients" cr
                    JOIN "MarketingCampaigns" mc ON cr.campaign_id = mc.id
                    WHERE cr.lead_id = %s
                    ORDER BY cr.id DESC;
                ''', (id,))
                campaigns = cur.fetchall()
                stage_history = []
                try:
                    cur.execute('''
                        SELECT id, lead_id, field_name, old_value, new_value,
                               old_value AS from_status, new_value AS to_status,
                               changed_by_user_id, changed_by_name, changed_by_name AS changed_by,
                               duration_seconds, changed_at
                        FROM "LeadStageHistory"
                        WHERE lead_id = %s
                        ORDER BY changed_at DESC, id DESC
                        LIMIT 50;
                    ''', (id,))
                    stage_history = [serialize_row(sh) for sh in cur.fetchall()]
                except Exception:
                    conn.rollback()

                serialized_lead = serialize_row(lead)
                serialized_lead['sister_count'] = sister_count
                stage_milestones = _build_lead_stage_milestones(lead, stage_history)

                return jsonify({
                    'lead': serialized_lead,
                    'sister_count': sister_count,
                    'contacts': [serialize_row(c) for c in contacts],
                    'activities': [serialize_row(a) for a in activities],
                    'campaigns': [serialize_row(c) for c in campaigns],
                    'stage_history': stage_history,
                    'stage_milestones': stage_milestones,
                })

            elif request.method in ['PUT', 'PATCH']:
                if not current_user.has_permission('leads', 'edit'):
                    return log_and_abort_abac('leads', 'edit')
                data = request.json or {}
                cur.execute('SELECT * FROM "Leads" WHERE id = %s', (id,))
                current_lead = cur.fetchone()
                if not current_lead:
                    return jsonify({'status': 'error', 'message': 'Lead not found'}), 404
                if getattr(current_user, 'role', '') == 'Sales' and current_lead.get('owner_id') != current_user.id:
                    return jsonify({'status': 'error', 'message': 'Access restricted: Sales representatives may only update leads assigned to their profile.'}), 403

                def resolve(key, db_val):
                    val = data.get(key) if key in data else db_val
                    return val if val != "" else None

                # Self-healing schema check in case worker receives PUT/PATCH before boot DDL completes
                if 'website' not in current_lead or 'student_enrollment' not in current_lead or 'address_line_2' not in current_lead:
                    cur.execute('''
                        ALTER TABLE "Leads" ADD COLUMN IF NOT EXISTS address_line_2 VARCHAR(100);
                        ALTER TABLE "Leads" ADD COLUMN IF NOT EXISTS website TEXT;
                        ALTER TABLE "Leads" ADD COLUMN IF NOT EXISTS county TEXT;
                        ALTER TABLE "Leads" ADD COLUMN IF NOT EXISTS student_enrollment INTEGER;
                        ALTER TABLE "Leads" ADD COLUMN IF NOT EXISTS owner_verification_status VARCHAR(50) DEFAULT 'PENDING_PROOF';
                        ALTER TABLE "Leads" ADD COLUMN IF NOT EXISTS preferred_date TEXT;
                        ALTER TABLE "Leads" ADD COLUMN IF NOT EXISTS preferred_time TEXT;
                        ALTER TABLE "Leads" ADD COLUMN IF NOT EXISTS budget_range TEXT;
                        ALTER TABLE "Leads" ADD COLUMN IF NOT EXISTS is_dnc BOOLEAN DEFAULT FALSE;
                        ALTER TABLE "Leads" ADD COLUMN IF NOT EXISTS campaign_ready BOOLEAN DEFAULT FALSE;
                        ALTER TABLE "Leads" ADD COLUMN IF NOT EXISTS email_hygiene_status VARCHAR(50) DEFAULT 'PHONE_ONLY';
                        ALTER TABLE "Leads" ADD COLUMN IF NOT EXISTS updated_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP;
                    ''')
                    conn.commit()

                sqf_val = data.get('sqf') if 'sqf' in data else current_lead.get('sqf')
                revenue_val = data.get('estimated_annual_value') if 'estimated_annual_value' in data else current_lead.get('estimated_annual_value')
                capacity_val = data.get('capacity') if 'capacity' in data else current_lead.get('capacity')
                if sqf_val == '' or sqf_val is None:
                    sqf_val = 0
                else:
                    try:
                        sqf_val = int(round(float(clean_sqft(sqf_val))))
                    except (ValueError, TypeError):
                        sqf_val = int(current_lead.get('sqf') or 0)
                if revenue_val == '' or revenue_val is None:
                    revenue_val = 0.0
                else:
                    revenue_val = clean_currency(revenue_val)
                if capacity_val == '' or capacity_val is None:
                    capacity_val = None
                else:
                    try:
                        capacity_val = int(round(float(str(capacity_val).replace(',', '').strip())))
                    except (ValueError, TypeError):
                        capacity_val = current_lead.get('capacity')

                umbrella_val = resolve('umbrella_name', current_lead.get('umbrella_name'))
                cleaning_model_val = resolve('cleaning_delivery_model', current_lead.get('cleaning_delivery_model'))
                acquisition_tier_val = resolve('acquisition_tier', current_lead.get('acquisition_tier'))
                ownership_type_val = resolve('ownership_type', current_lead.get('ownership_type'))
                website_val = resolve('website', current_lead.get('website'))
                county_val = resolve('county', current_lead.get('county'))
                enrollment_val = data.get('student_enrollment') if 'student_enrollment' in data else current_lead.get('student_enrollment')
                if enrollment_val == '' or enrollment_val is None:
                    enrollment_val = None
                else:
                    try:
                        enrollment_val = int(round(float(str(enrollment_val).replace(',', '').strip())))
                    except (ValueError, TypeError):
                        enrollment_val = None
                verification_val = resolve('owner_verification_status', current_lead.get('owner_verification_status'))
                pref_date_val = resolve('preferred_date', current_lead.get('preferred_date'))
                pref_time_val = resolve('preferred_time', current_lead.get('preferred_time'))
                budget_val = resolve('budget_range', current_lead.get('budget_range'))

                owner_id_val = current_lead.get('owner_id')
                if 'owner_id' in data and getattr(current_user, 'role', '') != 'Sales':
                    raw_owner = data.get('owner_id')
                    if raw_owner in ('', None, 'null', 'None'):
                        # Only clear owner_id if explicitly unassigning an already-owned lead;
                        # if the lead was previously unassigned and the user is editing/working it, auto-claim ownership.
                        if current_lead.get('owner_id') is not None and data.get('explicit_unassign'):
                            owner_id_val = None
                        elif current_lead.get('owner_id') is None and getattr(current_user, 'id', None):
                            owner_id_val = getattr(current_user, 'id', None)
                        else:
                            owner_id_val = None
                    else:
                        try:
                            owner_id_val = int(raw_owner)
                        except (ValueError, TypeError):
                            owner_id_val = None
                elif owner_id_val is None and getattr(current_user, 'id', None):
                    owner_id_val = getattr(current_user, 'id', None)

                raw_status_in = data.get('status') if 'status' in data else None
                raw_model_in = data.get('cleaning_delivery_model') if 'cleaning_delivery_model' in data else None
                resolved_status, cleaning_model_val = _normalize_lead_status_and_cleaning_model(
                    raw_status_in,
                    raw_model_in,
                    current_lead,
                )

                actor_name = getattr(current_user, 'full_name', None) or getattr(current_user, 'username', 'Operator')
                actor_id = getattr(current_user, 'id', None)

                is_dnc_val = current_lead.get('is_dnc', False)
                campaign_ready_val = current_lead.get('campaign_ready', False)
                email_hygiene_val = current_lead.get('email_hygiene_status')
                if 'status' in data:
                    if resolved_status == 'Do Not Call (DNC)':
                        is_dnc_val = True
                        campaign_ready_val = False
                        email_hygiene_val = 'DO_NOT_EMAIL'
                    elif resolved_status == 'Unsubscribed':
                        is_dnc_val = False
                        campaign_ready_val = False
                        email_hygiene_val = 'DO_NOT_EMAIL'
                    elif resolved_status == 'Not Interested':
                        campaign_ready_val = False
                        if current_lead.get('status') in ('Do Not Call (DNC)', 'Unsubscribed'):
                            is_dnc_val = False
                    elif current_lead.get('status') in ('Do Not Call (DNC)', 'Unsubscribed'):
                        is_dnc_val = False

                resolved_center_name = resolve('company_name', current_lead.get('center_name'))
                raw_addr_in = resolve('address', current_lead.get('address'))
                raw_addr2_in = resolve('address_line_2', current_lead.get('address_line_2'))
                resolved_address, resolved_address_line_2 = split_address_lines(raw_addr_in, raw_addr2_in)
                raw_city_in = resolve('city', current_lead.get('city'))
                if 'city' in data and (str(data.get('city') or '').strip() != str(current_lead.get('city') or '').strip()):
                    resolved_city = clean_city(raw_city_in) or raw_city_in
                else:
                    resolved_city = current_lead.get('city')

                resolved_email = clean_email(resolve('email', current_lead.get('email')))
                resolved_state = clean_state(resolve('state', current_lead.get('state')), default='TX')
                if 'website' in data or not website_val:
                    website_val = clean_website(website_val, fallback_email=resolved_email)

                # Prevent unique index collision on idx_leads_unique_location (lower(btrim(center_name)), lower(btrim(address)), lower(btrim(city)))
                if resolved_center_name and resolved_address and resolved_city:
                    cur.execute('''
                        SELECT id FROM "Leads"
                        WHERE id != %s
                          AND LOWER(BTRIM(COALESCE(center_name, ''))) = LOWER(BTRIM(%s))
                          AND LOWER(BTRIM(COALESCE(address, ''))) = LOWER(BTRIM(%s))
                          AND LOWER(BTRIM(COALESCE(city, ''))) = LOWER(BTRIM(%s))
                        LIMIT 1;
                    ''', (id, resolved_center_name, resolved_address, resolved_city))
                    dup_loc = cur.fetchone()
                    if dup_loc:
                        # Keep existing location tuple if it would collide with another record
                        resolved_center_name = current_lead.get('center_name')
                        resolved_address = current_lead.get('address')
                        resolved_city = current_lead.get('city')

                resolved_notes = resolve('notes', current_lead.get('notes'))
                resolved_next_action = resolve('next_action_date', current_lead.get('next_action_date'))
                old_notes_str = (current_lead.get('notes') or '').strip()
                new_notes_str = (resolved_notes or '').strip()
                notes_did_change = ('notes' in data) and (new_notes_str != old_notes_str)

                _ensure_lead_notes_enterprise_columns(cur)

                lead_cal_created = False
                lead_cal_rescheduled = False
                lead_wt_booked_log = None
                saved_wt_event_id = current_lead.get('walkthrough_event_id')
                saved_wt_conductor_mb = current_lead.get('walkthrough_conductor_email')

                # Auto-cancel Outlook walkthrough on terminal status or explicit date clear (BUG-186)
                if resolved_status in ('Not Interested', 'Unsubscribed', 'Do Not Call (DNC)', 'ARCHIVED'):
                    _cancel_lead_outlook_walkthroughs(
                        cur, [id], actor_id=actor_id, actor_name=actor_name, reason=f"Lead marked {resolved_status}"
                    )
                    pref_date_val = None
                    pref_time_val = None
                    saved_wt_event_id = None
                    saved_wt_conductor_mb = None
                elif 'preferred_date' in data and not pref_date_val and (
                    current_lead.get('preferred_date') or current_lead.get('walkthrough_event_id')
                ):
                    _cancel_lead_outlook_walkthroughs(
                        cur, [id], actor_id=actor_id, actor_name=actor_name, reason="Walkthrough date cleared in Lead Profile"
                    )
                    pref_time_val = None
                    saved_wt_event_id = None
                    saved_wt_conductor_mb = None
                elif ('preferred_date' in data or 'preferred_time' in data) and pref_date_val and resolved_status != 'Walkthrough Completed':
                    old_d_clean = str(current_lead.get('preferred_date') or '').strip()[:10]
                    new_d_clean = str(pref_date_val or '').strip()[:10]
                    old_t_norm = _format_time_12h_label(current_lead.get('preferred_time')) if old_d_clean else ''
                    new_t_norm = _format_time_12h_label(pref_time_val)
                    slot_changed = (new_d_clean != old_d_clean) or (new_t_norm != old_t_norm)
                    if new_d_clean and slot_changed:
                        req_cond = str(data.get('conductor') or 'Humberto Dominguez').strip()
                        from core.services.calendar_service import check_walkthrough_slot_conflict
                        slot_ok, conflict_reason = check_walkthrough_slot_conflict(
                            conn=conn,
                            preferred_date=new_d_clean,
                            preferred_time=new_t_norm,
                            conductor=req_cond,
                            exclude_lead_id=id,
                        )
                        if not slot_ok:
                            return jsonify({
                                'status': 'error',
                                'code': 'CALENDAR_SLOT_CONFLICT',
                                'message': conflict_reason or 'Selected walkthrough slot is unavailable.',
                            }), 409

                        pref_date_val = new_d_clean
                        pref_time_val = new_t_norm
                        if resolved_status in ('New', 'In Campaign', 'Engaged', 'Contacted'):
                            resolved_status = 'Qualified'
                        if not resolved_next_action:
                            resolved_next_action = new_d_clean

                        if data.get('sync_calendar', True):
                            loc_txt = f"{resolved_address or ''}, {resolved_city or ''}, {resolved_state or 'TX'} {clean_zip(resolve('zipcode', current_lead.get('zipcode'))) or ''}".strip(', ') or "DFW Metroplex"
                            saved_wt_event_id, saved_wt_conductor_mb, lead_cal_created, lead_cal_rescheduled = _sync_facility_outlook_invite(
                                facility_name=resolved_center_name or 'Commercial Facility',
                                location_text=loc_txt,
                                pref_date=pref_date_val,
                                pref_time=pref_time_val,
                                conductor=req_cond,
                                host_name=resolve('decision_maker', current_lead.get('decision_maker')) or 'Center Director',
                                host_phone=clean_phone(resolve('phone', current_lead.get('phone'))) or resolve('phone', current_lead.get('phone')) or '',
                                host_email=resolved_email or '',
                                sqf_val=sqf_val,
                                notes_text=resolved_notes or '',
                                existing_event_id=saved_wt_event_id,
                                existing_conductor_email=saved_wt_conductor_mb,
                                subject_prefix="Facility Walkthrough & Scope Assessment",
                                actor_name=actor_name,
                                actor_email=getattr(current_user, 'email', None) or '',
                            )
                        cond_tag = f" [Conductor: {req_cond}]" if req_cond != 'Humberto Dominguez' else ""
                        out_tag = " (Outlook Calendar Event Confirmed)" if lead_cal_created else ""
                        lead_wt_booked_log = (
                            f"🎉 Walkthrough Booked for {pref_date_val} at {pref_time_val} via Edit Lead Profile{cond_tag}.{out_tag}"
                        )

                # Mandatory Follow-Up Rule on PUT/PATCH (BUG-165):
                # 1. Terminal statuses clear next_action_date and close open GlobalActivities tasks.
                # 2. Saving a new note on an open lead guarantees a valid today/future next_action_date.
                if resolved_status in ('Not Interested', 'Unsubscribed', 'Do Not Call (DNC)', 'ARCHIVED'):
                    resolved_next_action = None
                    cur.execute('''
                        UPDATE "GlobalActivities"
                        SET task_status = 'CLOSED', completed_at = COALESCE(completed_at, CURRENT_TIMESTAMP)
                        WHERE parent_type = 'Lead' AND parent_id = %s AND COALESCE(task_status, 'OPEN') = 'OPEN';
                    ''', (id,))
                elif notes_did_change and new_notes_str:
                    resolved_next_action, _, _ = compute_mandatory_followup_date(
                        explicit_date=data.get('next_action_date'),
                        note_text=new_notes_str,
                        activity_type='NOTE',
                        outcome='',
                        status=resolved_status,
                        current_next_date=current_lead.get('next_action_date'),
                    )

                old_next_str = str(current_lead.get('next_action_date') or '')[:10]
                new_next_str = str(resolved_next_action or '')[:10]
                next_action_did_change = ('next_action_date' in data or notes_did_change) and (new_next_str != old_next_str) and bool(new_next_str)
                notes_rev_list = current_lead.get('notes_revision_history')
                if not isinstance(notes_rev_list, list):
                    try:
                        notes_rev_list = json.loads(notes_rev_list) if notes_rev_list else []
                    except Exception:
                        notes_rev_list = []
                if notes_did_change and old_notes_str:
                    notes_rev_list.append({
                        'version': len(notes_rev_list) + 1,
                        'edited_at': datetime.datetime.now(datetime.timezone.utc).strftime('%m/%d/%Y %I:%M %p'),
                        'edited_by': actor_name,
                        'old_text': old_notes_str,
                        'new_text': new_notes_str,
                    })

                cur.execute('''
                    UPDATE "Leads" SET 
                        center_name = %s, decision_maker = %s, job_title = %s, email = %s, phone = %s, 
                        address = %s, address_line_2 = %s, city = %s, state = %s, zipcode = %s, industry = %s, sqf = %s, 
                        status = %s, estimated_annual_value = %s, next_action_date = %s, notes = %s,
                        notes_updated_at = CASE WHEN %s THEN CURRENT_TIMESTAMP ELSE notes_updated_at END,
                        notes_updated_by = CASE WHEN %s THEN %s ELSE notes_updated_by END,
                        notes_revision_history = %s::jsonb,
                        facility_type = %s, lead_source = %s, service_interest = %s, priority_level = %s, traffic_cycle = %s,
                        capacity = %s, umbrella_name = %s, cleaning_delivery_model = %s,
                        acquisition_tier = %s, ownership_type = %s, owner_id = %s,
                        website = %s, county = %s, student_enrollment = %s,
                        owner_verification_status = %s, preferred_date = %s, preferred_time = %s,
                        walkthrough_event_id = %s, walkthrough_conductor_email = %s,
                        budget_range = %s, is_dnc = %s, campaign_ready = %s, email_hygiene_status = %s,
                        last_contacted_by = COALESCE(%s, last_contacted_by),
                        updated_at = CURRENT_TIMESTAMP
                    WHERE id = %s
                ''', (resolved_center_name, 
                      resolve('decision_maker', current_lead.get('decision_maker')), 
                      resolve('job_title', current_lead.get('job_title')), 
                      resolved_email, 
                      clean_phone(resolve('phone', current_lead.get('phone'))) or resolve('phone', current_lead.get('phone')), 
                      resolved_address,
                      resolved_address_line_2,
                      resolved_city, 
                      resolved_state, 
                      clean_zip(resolve('zipcode', current_lead.get('zipcode'))) or resolve('zipcode', current_lead.get('zipcode')), 
                      resolve('industry', current_lead.get('industry')),
                      sqf_val, resolved_status, revenue_val, 
                      resolved_next_action, 
                      resolved_notes,
                      notes_did_change,
                      notes_did_change, actor_name,
                      json.dumps(notes_rev_list),
                      resolve('facility_type', current_lead.get('facility_type')), 
                      resolve('lead_source', current_lead.get('lead_source')), 
                      resolve('service_interest', current_lead.get('service_interest')), 
                      resolve('priority_level', current_lead.get('priority_level')), 
                      resolve('traffic_cycle', current_lead.get('traffic_cycle')), 
                      capacity_val, umbrella_val, cleaning_model_val,
                      acquisition_tier_val, ownership_type_val, owner_id_val,
                      website_val, county_val, enrollment_val,
                      verification_val, pref_date_val, pref_time_val,
                      saved_wt_event_id, saved_wt_conductor_mb,
                      budget_val, is_dnc_val, campaign_ready_val, email_hygiene_val,
                      actor_name, id))

                if lead_wt_booked_log:
                    cur.execute('''
                        INSERT INTO "GlobalActivities" (
                            parent_id, parent_type, activity_type, outcome, description,
                            created_by_user_id, created_by_name, follow_up_date, follow_up_action, task_status
                        )
                        VALUES (%s, 'Lead', 'Walkthrough Booked', 'Walkthrough Booked', %s, %s, %s, %s, 'Walkthrough Follow-Up', 'OPEN');
                    ''', (id, lead_wt_booked_log, actor_id, actor_name, pref_date_val))

                _sync_email_suppression_if_needed(cur, resolved_email, resolved_status, actor_name)
                _record_lead_stage_and_model_history(
                    cur,
                    id,
                    current_lead,
                    resolved_status,
                    cleaning_model_val,
                    actor_name,
                    actor_id,
                    disqualified_reason=data.get('disqualified_reason'),
                )

                if 'owner_id' in data and owner_id_val != current_lead.get('owner_id'):
                    cur.execute('''
                        INSERT INTO "GlobalActivities" (parent_id, parent_type, activity_type, description, created_by_user_id, created_by_name)
                        VALUES (%s, 'Lead', 'OWNER_ASSIGNED', %s, %s, %s);
                    ''', (id, f"Lead owner updated to user ID {owner_id_val or 'Unassigned'} by {actor_name}.", actor_id, actor_name))

                if (
                    ('cleaning_delivery_model' in data or raw_status_in in ('In-House Cleaning', 'Contract Cleaning'))
                    and cleaning_model_val not in (None, '', 'UNKNOWN')
                    and cleaning_model_val != current_lead.get('cleaning_delivery_model')
                    and (umbrella_val or current_lead.get('umbrella_name'))
                ):
                    eff_umbrella = umbrella_val or current_lead.get('umbrella_name')
                    cur.execute('''
                        UPDATE "Leads"
                        SET cleaning_delivery_model = %s, updated_at = CURRENT_TIMESTAMP
                        WHERE umbrella_name = %s AND id != %s;
                    ''', (cleaning_model_val, eff_umbrella, id))

                if notes_did_change and new_notes_str:
                    activity_type = 'SITE_VISIT' if 'VISIT SCHEDULED' in new_notes_str else 'NOTE'
                    cur.execute('''
                        INSERT INTO "GlobalActivities" (parent_id, parent_type, activity_type, description, created_by_user_id, created_by_name)
                        VALUES (%s, 'Lead', %s, %s, %s, %s)
                    ''', (id, activity_type, f"Standing Facility Brief updated: {new_notes_str}", actor_id, actor_name))
                elif next_action_did_change:
                    cur.execute('''
                        INSERT INTO "GlobalActivities" (parent_id, parent_type, activity_type, description, created_by_user_id, created_by_name)
                        VALUES (%s, 'Lead', 'FOLLOW_UP_SCHEDULED', %s, %s, %s)
                    ''', (id, f"Follow-up date scheduled for {new_next_str} by {actor_name}.", actor_id, actor_name))

                conn.commit()
                try:
                    from blueprints.operations import invalidate_operations_caches
                    invalidate_operations_caches()
                except Exception:
                    pass
                return jsonify({
                    'status': 'success',
                    'resolved_status': resolved_status,
                    'cleaning_delivery_model': cleaning_model_val,
                    'calendar_created': lead_cal_created,
                    'calendar_rescheduled': lead_cal_rescheduled,
                })

            elif request.method == 'DELETE':
                if not current_user.has_permission('leads', 'delete'):
                    return log_and_abort_abac('leads', 'delete')
                if current_user.role == 'Sales':
                    return jsonify({'status': 'error', 'message': 'Deleting lead records is restricted for Sales personnel.'}), 403
                restore_token = _delete_leads_atomic(cur, [id])
                conn.commit()
                try:
                    from blueprints.operations import invalidate_operations_caches
                    invalidate_operations_caches()
                except Exception:
                    pass
                return jsonify({'status': 'success', 'deleted_id': id, 'restore_token': restore_token})
    except Exception as e:
        return jsonify({'status': 'error', 'message': str(e)}), 500
    finally:
        conn.close()


@crm_api_bp.route('/api/v1/leads/<int:id>/cadence-save', methods=['POST'])
@login_required
def api_lead_cadence_save(id):
    """Saves live contact corrections, notes, walkthrough dates, and activity outcomes in a single transaction."""
    if not current_user.has_permission('leads', 'edit'):
        return log_and_abort_abac('leads', 'edit')
    data = request.get_json() or {}
    conn = get_db(current_app.config['DATABASE_URL'])
    try:
        with conn.cursor() as cur:
            cur.execute('SELECT * FROM "Leads" WHERE id = %s', (id,))
            current_lead = cur.fetchone()
            if not current_lead:
                return jsonify({'status': 'error', 'message': 'Lead not found'}), 404
            if getattr(current_user, 'role', '') == 'Sales' and current_lead.get('owner_id') != current_user.id:
                return jsonify({'status': 'error', 'message': 'Access restricted: Sales representatives may only log call outcomes on leads assigned to their profile.'}), 403

            _ensure_lead_notes_enterprise_columns(cur)
            dm = data.get('decision_maker') if 'decision_maker' in data else current_lead['decision_maker']
            title = data.get('job_title') if 'job_title' in data else current_lead['job_title']
            phone_raw = data.get('phone') if 'phone' in data else current_lead['phone']
            phone = clean_phone(phone_raw) or phone_raw
            email_raw = data.get('email') if 'email' in data else current_lead['email']
            email = clean_email(email_raw)

            note_text = (data.get('note') or '').strip()
            activity_type = data.get('activity_type') or 'Phone Call'
            outcome_val = (data.get('outcome') or '').strip() or None
            is_pinned_val = bool(data.get('is_pinned'))
            share_umbrella = bool(data.get('share_umbrella'))

            # Zero-Double-Entry Smart Note Extraction
            extracted_fields = extract_smart_lead_fields_from_note(note_text) if note_text else {}
            auto_apply = data.get('auto_apply_extracted', True)
            applied_extracted = {}
            if auto_apply and extracted_fields:
                if extracted_fields.get('email') and not email:
                    email = extracted_fields['email']
                    applied_extracted['email'] = email
                if extracted_fields.get('phone') and not phone:
                    phone = extracted_fields['phone']
                    applied_extracted['phone'] = phone
                if extracted_fields.get('cleaning_delivery_model') and not data.get('cleaning_delivery_model') and (not current_lead.get('cleaning_delivery_model') or current_lead.get('cleaning_delivery_model') == 'UNKNOWN'):
                    data['cleaning_delivery_model'] = extracted_fields['cleaning_delivery_model']
                    applied_extracted['cleaning_delivery_model'] = extracted_fields['cleaning_delivery_model']
                if extracted_fields.get('sqf') and not data.get('sqf') and not (current_lead.get('sqf') or 0):
                    data['sqf'] = extracted_fields['sqf']
                    applied_extracted['sqf'] = extracted_fields['sqf']
                if extracted_fields.get('capacity') and not data.get('capacity') and not current_lead.get('capacity'):
                    data['capacity'] = extracted_fields['capacity']
                    applied_extracted['capacity'] = extracted_fields['capacity']
                if extracted_fields.get('budget_range') and not data.get('budget_range') and not current_lead.get('budget_range'):
                    data['budget_range'] = extracted_fields['budget_range']
                    applied_extracted['budget_range'] = extracted_fields['budget_range']

            raw_status_in = data.get('status') if 'status' in data else None
            raw_model_in = data.get('cleaning_delivery_model') if 'cleaning_delivery_model' in data else None
            status, cleaning_model_val = _normalize_lead_status_and_cleaning_model(
                raw_status_in,
                raw_model_in,
                current_lead,
            )

            # Stage-Protection Rule: Voicemail / Left Message with Staff / No Answer never downgrades
            # an advanced stage (Engaged, Contacted, Qualified, Walkthrough Completed) and never falsely
            # promotes 'New' to 'Contacted' when no decision maker was reached.
            curr_norm_status, _ = _normalize_lead_status_and_cleaning_model(
                current_lead.get('status'),
                current_lead.get('cleaning_delivery_model'),
                current_lead,
            )
            non_contact_outcomes = {
                'left voicemail',
                'voicemail left',
                'voicemail',
                'gatekeeper blocked',
                'gatekeeper / receptionist',
                'gatekeeper',
                'left message with staff',
                'left message w/ staff',
                'no answer',
                'no answer / busy',
            }
            act_lower = str(activity_type or '').strip().lower()
            is_non_contact = (
                act_lower in non_contact_outcomes
                or 'voicemail' in act_lower
                or 'gatekeeper' in act_lower
                or 'left message' in act_lower
                or 'no answer' in act_lower
                or bool(data.get('preserve_stage'))
            )
            if is_non_contact and not data.get('force_status_change'):
                if status not in ('Not Interested', 'Unsubscribed', 'Do Not Call (DNC)'):
                    status = curr_norm_status
            elif status == 'Contacted' and curr_norm_status in ('Qualified', 'Walkthrough Completed') and not data.get('force_status_change'):
                status = curr_norm_status

            is_dnc_val = current_lead.get('is_dnc', False)
            campaign_ready_val = current_lead.get('campaign_ready', False)
            email_hygiene_val = current_lead.get('email_hygiene_status')
            if status == 'Do Not Call (DNC)':
                is_dnc_val = True
                campaign_ready_val = False
                email_hygiene_val = 'DO_NOT_EMAIL'
            elif status == 'Unsubscribed':
                is_dnc_val = False
                campaign_ready_val = False
                email_hygiene_val = 'DO_NOT_EMAIL'
            elif status == 'Not Interested':
                campaign_ready_val = False
                if curr_norm_status in ('Do Not Call (DNC)', 'Unsubscribed'):
                    is_dnc_val = False
            elif curr_norm_status in ('Do Not Call (DNC)', 'Unsubscribed'):
                is_dnc_val = False

            # Walkthrough specific fields
            explicit_wt_date = str(data.get('preferred_date') or data.get('walkthrough_date') or '').strip()
            pref_date = explicit_wt_date or current_lead['preferred_date']
            pref_time = data.get('preferred_time') or data.get('walkthrough_time') or current_lead['preferred_time']
            conductor_early = (data.get('conductor') or 'Humberto Dominguez').strip()

            # Authoritative Double-Booking & 1-Hour Travel Buffer Gate (BUG-186)
            is_booking_walkthrough = bool(explicit_wt_date) and bool(
                data.get('sync_calendar') or activity_type == 'Walkthrough Booked'
            )
            if is_booking_walkthrough:
                from core.services.calendar_service import check_walkthrough_slot_conflict
                slot_ok, conflict_reason = check_walkthrough_slot_conflict(
                    conn=conn,
                    preferred_date=explicit_wt_date,
                    preferred_time=pref_time,
                    conductor=conductor_early,
                    exclude_lead_id=id,
                )
                if not slot_ok:
                    return jsonify({
                        'status': 'error',
                        'code': 'CALENDAR_SLOT_CONFLICT',
                        'message': conflict_reason or 'Selected walkthrough slot is unavailable.',
                    }), 409
            elif status in ('Not Interested', 'Unsubscribed', 'Do Not Call (DNC)', 'ARCHIVED'):
                _cancel_lead_outlook_walkthroughs(
                    cur,
                    [id],
                    actor_id=getattr(current_user, 'id', None),
                    actor_name=getattr(current_user, 'full_name', None) or getattr(current_user, 'username', 'Operator'),
                    reason=f"Lead marked {status}",
                )
                pref_date = None
                pref_time = None

            # Mandatory Follow-Up & Task Engine (BUG-165):
            # Guarantees a valid today/future business date for open leads and clears next_action_date on terminal stages.
            raw_next_date = data.get('next_action_date')
            explicit_followup_action = (data.get('follow_up_action') or '').strip()
            next_date, auto_followup_action, task_status_val = compute_mandatory_followup_date(
                explicit_date=raw_next_date,
                note_text=note_text,
                activity_type=activity_type,
                outcome=outcome_val,
                status=status,
                current_next_date=current_lead.get('next_action_date'),
                preferred_date=pref_date if activity_type == 'Walkthrough Booked' else None,
            )
            followup_action_val = explicit_followup_action or auto_followup_action
            if next_date and not raw_next_date and extracted_fields.get('next_action_date') == next_date:
                applied_extracted['next_action_date'] = next_date

            priority = data.get('priority_level') if 'priority_level' in data else current_lead['priority_level']
            sqf_val = current_lead.get('sqf') or 0
            if 'sqf' in data and data.get('sqf') not in (None, ''):
                try:
                    sqf_val = int(round(float(clean_sqft(data.get('sqf')))))
                except Exception:
                    sqf_val = current_lead.get('sqf') or 0
            est_val = current_lead.get('estimated_annual_value') or 0.0
            if 'estimated_annual_value' in data and data.get('estimated_annual_value') not in (None, ''):
                try:
                    est_val = clean_currency(data.get('estimated_annual_value'))
                except Exception:
                    est_val = current_lead.get('estimated_annual_value') or 0.0

            conductor = (data.get('conductor') or 'Humberto Dominguez').strip()
            rep_email_raw = data.get('rep_email') or ''
            rep_email = clean_email(rep_email_raw) or (rep_email_raw.strip() if '@' in rep_email_raw else '')
            rep_name = (data.get('rep_name') or '').strip()
            actor_name = getattr(current_user, 'full_name', None) or getattr(current_user, 'username', None) or rep_name or conductor

            actor_id = getattr(current_user, 'id', None)
            cap_update_val = current_lead.get('capacity')
            if 'capacity' in data and data.get('capacity') not in (None, ''):
                try:
                    cap_update_val = int(data.get('capacity'))
                except Exception:
                    pass
            budget_update_val = data.get('budget_range') if 'budget_range' in data else current_lead.get('budget_range')

            cur.execute('''
                UPDATE "Leads" SET 
                    decision_maker = %s,
                    job_title = %s,
                    phone = %s,
                    email = %s,
                    status = %s,
                    cleaning_delivery_model = %s,
                    is_dnc = %s,
                    campaign_ready = %s,
                    email_hygiene_status = %s,
                    sqf = %s,
                    capacity = %s,
                    budget_range = %s,
                    estimated_annual_value = %s,
                    next_action_date = %s,
                    preferred_date = %s,
                    preferred_time = %s,
                    priority_level = %s,
                    last_contacted_by = %s,
                    owner_id = COALESCE(owner_id, %s),
                    updated_at = CURRENT_TIMESTAMP
                WHERE id = %s
            ''', (
                dm, title, phone, email, status, cleaning_model_val,
                is_dnc_val, campaign_ready_val, email_hygiene_val,
                sqf_val, cap_update_val, budget_update_val, est_val, next_date, pref_date, pref_time, priority,
                actor_name, actor_id, id
            ))

            _sync_email_suppression_if_needed(cur, email, status, actor_name)
            _record_lead_stage_and_model_history(
                cur,
                id,
                current_lead,
                status,
                cleaning_model_val,
                actor_name,
                getattr(current_user, 'id', None),
                disqualified_reason=data.get('disqualified_reason'),
            )

            if (
                cleaning_model_val not in (None, '', 'UNKNOWN')
                and cleaning_model_val != current_lead.get('cleaning_delivery_model')
                and current_lead.get('umbrella_name')
            ):
                cur.execute('''
                    UPDATE "Leads"
                    SET cleaning_delivery_model = %s, updated_at = CURRENT_TIMESTAMP
                    WHERE umbrella_name = %s AND id != %s;
                ''', (cleaning_model_val, current_lead.get('umbrella_name'), id))

            calendar_created = False
            calendar_rescheduled = False
            calendar_message = None
            saved_event_id = current_lead.get('walkthrough_event_id')
            saved_conductor_email = current_lead.get('walkthrough_conductor_email')

            # Schedule or Reschedule on Microsoft Outlook Calendar if requested (BUG-186 Full Lifecycle)
            if data.get('sync_calendar') and pref_date:
                try:
                    from core.services.calendar_service import (
                        create_calendar_event,
                        update_calendar_event,
                        delete_calendar_event,
                        resolve_conductor_mailbox,
                        invalidate_calendar_availability_cache,
                    )
                    invalidate_calendar_availability_cache()
                    conductor_mailbox, _, uses_m365 = resolve_conductor_mailbox(conductor)
                    t_hour, t_min = 10, 0
                    if pref_time:
                        pt = str(pref_time).strip().upper()
                        try:
                            if "AM" in pt or "PM" in pt:
                                parsed_t = dt_cls.strptime(pt, "%I:%M %p").time()
                            else:
                                parsed_t = dt_cls.strptime(pt, "%H:%M").time()
                            t_hour, t_min = parsed_t.hour, parsed_t.minute
                        except Exception:
                            t_hour, t_min = 10, 0
                    
                    try:
                        start_dt = dt_cls.strptime(str(pref_date).strip()[:10], "%Y-%m-%d").replace(hour=t_hour, minute=t_min, second=0)
                        end_dt = start_dt + datetime.timedelta(minutes=45)
                        start_iso = start_dt.strftime("%Y-%m-%dT%H:%M:%S")
                        end_iso = end_dt.strftime("%Y-%m-%dT%H:%M:%S")

                        center_name = current_lead['center_name'] or 'Commercial Facility'
                        address = current_lead['address'] or ''
                        city = current_lead['city'] or ''
                        state = current_lead['state'] or 'TX'
                        zipcode = current_lead['zipcode'] or ''
                        location_text = f"{address}, {city}, {state} {zipcode}".strip(', ') or "DFW Metroplex"
                        sqf_val = current_lead['sqf'] or 0
                        cap_val = current_lead['capacity'] or 0

                        is_rep_conductor = (conductor != 'Humberto Dominguez')
                        conductor_name_label = conductor if conductor == 'Remote Sales Rep' else (conductor or rep_name or 'Local Sales Representative')
                        conductor_display = f"{conductor_name_label} (HWB Cleaning Services)" if is_rep_conductor else "Humberto Dominguez (CEO - HWB Cleaning Services)"

                        subject_tag = f" [Conductor: {conductor_name_label}]" if is_rep_conductor else ""
                        subject = f"Facility Walkthrough & Scope Assessment - {center_name}{subject_tag}"
                        
                        standing_brief_html = ""
                        if (current_lead.get('notes') or '').strip():
                            standing_brief_html = f'<div style="background: #fffbeb; border-left: 3px solid #d97706; padding: 8px 12px; margin: 12px 0;"><strong>Standing Facility Brief:</strong> {current_lead.get("notes")}</div>'

                        body_html = f"""
                        <div style="font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, sans-serif; font-size: 14px; color: #1e293b; line-height: 1.5;">
                            <h2 style="color: #0f172a; margin-bottom: 12px; border-bottom: 2px solid #2563eb; padding-bottom: 6px;">Facility Walkthrough & Proposal Assessment</h2>
                            <p><strong>Facility:</strong> {center_name}</p>
                            <p><strong>Address:</strong> {location_text}</p>
                            <p><strong>Host / Director:</strong> {dm or 'Center Director'} ({title or 'Director'})</p>
                            <p><strong>Direct Phone:</strong> {phone or 'Not listed'}</p>
                            <p><strong>Email:</strong> {email or 'Not listed'}</p>
                            <p><strong>Cleanable SF:</strong> {sqf_val:,} SF | <strong>Capacity:</strong> {cap_val} Children</p>
                            <p><strong>Walkthrough Conductor:</strong> {conductor_display}</p>
                            {f'<p><strong>Booking Sales Representative:</strong> {rep_name} ({rep_email})</p>' if (rep_email and not is_rep_conductor) else ''}
                            {standing_brief_html}
                            {f'<div style="background: #f8fafc; border-left: 3px solid #2563eb; padding: 8px 12px; margin: 12px 0;"><strong>Caller Notes:</strong> {note_text}</div>' if note_text else ''}
                            <hr style="border: 0; border-top: 1px solid #e2e8f0; margin: 16px 0;">
                            <p style="font-size: 12px; color: #64748b;"><em>Standard 10-15 minute walk: measure cleanable square footage, inspect restrooms, carpeted classrooms, entry glass, and custodial supply closet.</em></p>
                        </div>
                        """

                        additional_atts = []
                        if rep_email and '@' in rep_email:
                            additional_atts.append({
                                "email": rep_email,
                                "name": rep_name or "Sales Representative",
                                "type": "required"
                            })

                        existing_ev_id = (current_lead.get('walkthrough_event_id') or '').strip()
                        existing_ev_mb = (current_lead.get('walkthrough_conductor_email') or '').strip()
                        ok = False
                        msg = ""
                        ev_data = None

                        if existing_ev_id:
                            if existing_ev_mb and existing_ev_mb.lower() != conductor_mailbox.lower():
                                delete_calendar_event(existing_ev_id, user_id=existing_ev_mb)
                                existing_ev_id = ""
                            else:
                                ok, msg, ev_data = update_calendar_event(
                                    event_id=existing_ev_id,
                                    subject=subject,
                                    start_iso=start_iso,
                                    end_iso=end_iso,
                                    body_html=body_html,
                                    location_text=location_text,
                                    attendee_email=email if (email and '@' in email) else None,
                                    attendee_name=dm,
                                    user_id=conductor_mailbox,
                                    additional_attendees=additional_atts,
                                )
                                if ok:
                                    calendar_rescheduled = True
                                elif msg == "EVENT_NOT_FOUND":
                                    existing_ev_id = ""

                        if not existing_ev_id:
                            ok, msg, ev_data = create_calendar_event(
                                subject=subject,
                                start_iso=start_iso,
                                end_iso=end_iso,
                                body_html=body_html,
                                location_text=location_text,
                                attendee_email=email if (email and '@' in email) else None,
                                attendee_name=dm,
                                user_id=conductor_mailbox,
                                additional_attendees=additional_atts,
                            )

                        calendar_created = ok
                        calendar_message = msg
                        if ok and isinstance(ev_data, dict) and ev_data.get('id'):
                            saved_event_id = ev_data.get('id')
                            saved_conductor_email = conductor_mailbox
                            cur.execute(
                                'UPDATE "Leads" SET walkthrough_event_id = %s, walkthrough_conductor_email = %s WHERE id = %s;',
                                (saved_event_id, saved_conductor_email, id),
                            )
                    except Exception as cal_parse_err:
                        calendar_message = f"Date parsing error: {cal_parse_err}"
                except Exception as cal_err:
                    calendar_message = f"Calendar integration error: {cal_err}"

            shared_sister_count = 0
            if note_text or activity_type:
                cal_suffix = " (Outlook Calendar Event Confirmed)" if calendar_created else ""
                is_rep_cond = (conductor != 'Humberto Dominguez')
                cond_log_label = conductor if conductor == 'Remote Sales Rep' else (conductor or rep_name or 'Rep')
                rep_tag = f" [Conductor: {cond_log_label}]" if is_rep_cond else (f" [Rep: {rep_name or rep_email}]" if rep_email else "")
                if activity_type == 'Walkthrough Booked' and pref_date:
                    log_desc = f"🎉 Walkthrough Booked for {pref_date} at {pref_time or '10:00 AM'} with {dm or 'Director'}{rep_tag}. {note_text}{cal_suffix}".strip()
                else:
                    log_desc = f"{note_text}{cal_suffix}" if note_text else f"Call outcome: {activity_type}{cal_suffix}"
                # Mark previous open follow-up tasks on this lead as COMPLETED/CLOSED
                cur.execute('''
                    UPDATE "GlobalActivities"
                    SET task_status = %s,
                        completed_at = COALESCE(completed_at, CURRENT_TIMESTAMP)
                    WHERE parent_type = 'Lead'
                      AND parent_id = %s
                      AND COALESCE(task_status, 'OPEN') = 'OPEN';
                ''', ('CLOSED' if task_status_val == 'CLOSED' else 'COMPLETED', id))
                cur.execute('''
                    INSERT INTO "GlobalActivities" (
                        parent_id, parent_type, activity_type, outcome, description,
                        is_pinned, created_by_user_id, created_by_name,
                        follow_up_date, follow_up_action, task_status, completed_at
                    )
                    VALUES (%s, 'Lead', %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                ''', (
                    id, activity_type, outcome_val, log_desc, is_pinned_val, actor_id, actor_name,
                    next_date, followup_action_val, task_status_val,
                    datetime.datetime.now(datetime.timezone.utc) if task_status_val == 'CLOSED' else None
                ))

                if share_umbrella and note_text and current_lead.get('umbrella_name'):
                    umb = current_lead.get('umbrella_name')
                    src_name = current_lead.get('center_name') or f"LD-#{id}"
                    shared_desc = f"[🏢 Shared from {src_name}] {note_text}"
                    cur.execute('''
                        INSERT INTO "GlobalActivities" (
                            parent_id, parent_type, activity_type, outcome, description,
                            is_pinned, created_by_user_id, created_by_name,
                            follow_up_date, follow_up_action, task_status
                        )
                        SELECT id, 'Lead', %s, %s, %s, %s, %s, %s, %s, %s, %s
                        FROM "Leads"
                        WHERE umbrella_name = %s AND id != %s AND COALESCE(is_converted, FALSE) = FALSE;
                    ''', (activity_type, outcome_val, shared_desc, is_pinned_val, actor_id, actor_name, next_date, followup_action_val, task_status_val, umb, id))
                    shared_sister_count = cur.rowcount or 0

            conn.commit()
            try:
                from blueprints.operations import invalidate_operations_caches
                invalidate_operations_caches()
            except Exception:
                pass
            return jsonify({
                'status': 'success', 
                'message': 'Call and activity details saved.',
                'resolved_status': status,
                'next_action_date': next_date,
                'follow_up_action': followup_action_val,
                'task_status': task_status_val,
                'cleaning_delivery_model': cleaning_model_val,
                'is_dnc': is_dnc_val,
                'calendar_created': calendar_created,
                'calendar_rescheduled': calendar_rescheduled,
                'calendar_message': calendar_message,
                'walkthrough_event_id': saved_event_id,
                'preferred_date': pref_date,
                'preferred_time': pref_time,
                'applied_extracted': applied_extracted,
                'auto_updated_fields': applied_extracted,
                'shared_sister_count': shared_sister_count,
                'sister_broadcast_count': shared_sister_count,
            })
    except Exception as e:
        if 'conn' in locals() and conn: conn.rollback()
        return jsonify({'status': 'error', 'message': str(e)}), 500
    finally:
        if 'conn' in locals() and conn: conn.close()


@crm_api_bp.route('/api/v1/calendar/availability', methods=['GET'])
@login_required
def api_calendar_walkthrough_availability():
    """
    Returns a privacy-safe 5-business-day walkthrough availability grid for the selected conductor,
    enforcing the 45-minute walkthrough duration + 1-hour DFW travel buffer with zero private Outlook exposure.
    """
    if not (
        current_user.has_permission('leads', 'view')
        or current_user.has_permission('accounts', 'view')
        or current_user.has_permission('sales_desk', 'view')
    ):
        return log_and_abort_abac('leads', 'view')

    start_date_str = (request.args.get('start_date') or '').strip() or None
    days_count = max(1, min(int(request.args.get('days', 5) or 5), 10))
    conductor = (request.args.get('conductor') or 'Humberto Dominguez').strip()
    lead_id = request.args.get('lead_id', type=int)
    account_id = request.args.get('account_id', type=int)
    target_city = (request.args.get('city') or '').strip()
    force_refresh = str(request.args.get('refresh') or '').lower() in ('1', 'true', 'yes')

    conn = get_db(current_app.config['DATABASE_URL'])
    try:
        with conn.cursor() as cur:
            _ensure_lead_notes_enterprise_columns(cur)
            if lead_id and not target_city:
                cur.execute('SELECT city FROM "Leads" WHERE id = %s;', (lead_id,))
                lrow = cur.fetchone()
                if lrow:
                    target_city = (lrow['city'] if isinstance(lrow, dict) else lrow[0]) or ''
            elif account_id and not target_city:
                cur.execute('SELECT city FROM "Customers" WHERE customer_id = %s;', (account_id,))
                arow = cur.fetchone()
                if arow:
                    target_city = (arow['city'] if isinstance(arow, dict) else arow[0]) or ''
        conn.commit()

        from core.services.calendar_service import get_walkthrough_availability
        payload = get_walkthrough_availability(
            conn=conn,
            start_date_str=start_date_str,
            days_count=days_count,
            conductor=conductor,
            target_city=target_city,
            exclude_lead_id=lead_id,
            exclude_account_id=account_id,
            bypass_cache=force_refresh,
        )
        return jsonify(payload)
    except Exception as exc:
        return jsonify({'status': 'error', 'message': str(exc)}), 500
    finally:
        if conn:
            conn.close()


@crm_api_bp.route('/api/v1/leads/<int:id>/walkthrough-cancel', methods=['POST'])
@login_required
def api_lead_walkthrough_cancel(id):
    """
    Cancels a scheduled building walkthrough, deletes the linked Microsoft Outlook calendar invite,
    clears preferred_date/preferred_time on Leads, and immediately frees the calendar slot.
    """
    if not current_user.has_permission('leads', 'edit'):
        return log_and_abort_abac('leads', 'edit')

    data = request.get_json() or {}
    reason = (data.get('reason') or 'Walkthrough cancelled or awaiting reschedule.').strip()
    conn = get_db(current_app.config['DATABASE_URL'])
    try:
        with conn.cursor() as cur:
            _ensure_lead_notes_enterprise_columns(cur)
            cur.execute('SELECT * FROM "Leads" WHERE id = %s;', (id,))
            lead = cur.fetchone()
            if not lead:
                return jsonify({'status': 'error', 'message': 'Lead not found.'}), 404
            if getattr(current_user, 'role', '') == 'Sales' and lead.get('owner_id') != current_user.id:
                return jsonify({
                    'status': 'error',
                    'message': 'Access restricted: Sales representatives may only manage leads assigned to their profile.',
                }), 403

            old_date = lead.get('preferred_date')
            old_time = lead.get('preferred_time')
            ev_id = (lead.get('walkthrough_event_id') or '').strip()
            ev_mb = (lead.get('walkthrough_conductor_email') or '').strip() or None

            outlook_removed = False
            from core.services.calendar_service import delete_calendar_event, invalidate_calendar_availability_cache
            if ev_id:
                outlook_removed, _ = delete_calendar_event(ev_id, user_id=ev_mb)
            else:
                invalidate_calendar_availability_cache(ev_mb)

            next_bday = compute_next_business_day_iso(1)
            cur.execute('''
                UPDATE "Leads"
                SET preferred_date = NULL,
                    preferred_time = NULL,
                    walkthrough_event_id = NULL,
                    walkthrough_conductor_email = NULL,
                    next_action_date = %s,
                    updated_at = CURRENT_TIMESTAMP
                WHERE id = %s;
            ''', (next_bday, id))

            actor_name = getattr(current_user, 'full_name', None) or getattr(current_user, 'username', 'Operator')
            actor_id = getattr(current_user, 'id', None)
            desc = f"Walkthrough previously set for {old_date or 'TBD'} {old_time or ''} cancelled by {actor_name}. {reason}".strip()
            if outlook_removed:
                desc += " (Outlook calendar invite removed.)"

            cur.execute('''
                INSERT INTO "GlobalActivities" (
                    parent_id, parent_type, activity_type, outcome, description,
                    created_by_user_id, created_by_name, follow_up_date, follow_up_action, task_status
                ) VALUES (%s, 'Lead', 'Walkthrough Cancelled', 'Reschedule Needed', %s, %s, %s, %s, 'Follow-Up Call to Reschedule', 'OPEN');
            ''', (id, desc, actor_id, actor_name, next_bday))

        conn.commit()
        try:
            from blueprints.operations import invalidate_operations_caches
            invalidate_operations_caches()
        except Exception:
            pass
        return jsonify({
            'status': 'success',
            'outlook_removed': outlook_removed,
            'message': 'Scheduled walkthrough cancelled and calendar slot reopened.',
        })
    except Exception as exc:
        if conn:
            conn.rollback()
        return jsonify({'status': 'error', 'message': str(exc)}), 500
    finally:
        if conn:
            conn.close()


@crm_api_bp.route('/api/v1/admin/leads/forensic-recovery-1026', methods=['GET', 'POST'])
@login_required
def api_admin_leads_forensic_recovery_1026():
    """
    Executive forensic inspection & Point-In-Time Recovery (PITR) reconciliation for BUG-158.
    Inspects live Leads, PostgreSQL MVCC heap dead tuples (pageinspect), and optional PITR clone.
    """
    if getattr(current_user, 'role', '') != 'Executive':
        return jsonify({'status': 'error', 'message': 'Executive access required.'}), 403

    pitr_host = (request.args.get('pitr_host') or 'sigmajan-pitr-1026.postgres.database.azure.com').strip()
    auto_restore = (request.args.get('restore') == 'true') or (request.method == 'POST')
    db_url = current_app.config['DATABASE_URL']
    conn = get_db(db_url)
    report = {
        'live_mirna_leads': [],
        'updated_notes_leads': [],
        'heap_dead_tuples': [],
        'pitr_leads': [],
        'restored_leads': [],
        'errors': [],
    }
    try:
        with conn.cursor() as cur:
            cur.execute('''
                SELECT id, center_name, decision_maker, job_title, phone, email, address, city, zipcode,
                       status, cleaning_delivery_model, owner_id, last_contacted_by, input_date,
                       timestamp::text AS created_ts, updated_at::text AS updated_ts, notes,
                       ctid::text AS ctid_str
                FROM "Leads"
                WHERE owner_id = 3
                   OR last_contacted_by ILIKE '%Mirna%'
                   OR input_date::text = '2026-10-26'
                   OR updated_at::date = '2026-10-26'
                   OR timestamp::date = '2026-10-26'
                   OR id >= 1004658
                ORDER BY id DESC;
            ''')
            cols = [desc[0] for desc in cur.description]
            for r in cur.fetchall():
                report['live_mirna_leads'].append(dict(zip(cols, r) if not isinstance(r, dict) else r))

            cur.execute('''
                SELECT id, center_name, decision_maker, phone, email, address, city, owner_id,
                       last_contacted_by, input_date, updated_at::text AS updated_ts, notes, ctid::text AS ctid_str
                FROM "Leads"
                WHERE notes ILIKE '%[UPDATED]%'
                ORDER BY id DESC LIMIT 50;
            ''')
            u_cols = [desc[0] for desc in cur.description]
            for r in cur.fetchall():
                report['updated_notes_leads'].append(dict(zip(u_cols, r) if not isinstance(r, dict) else r))

            # Inspect PostgreSQL MVCC heap tuples via pageinspect on blocks holding today's leads
            try:
                cur.execute('CREATE EXTENSION IF NOT EXISTS pageinspect;')
                conn.commit()
                cur.execute('''
                    SELECT DISTINCT (SPLIT_PART(BTRIM(ctid::text, '()'), ',', 1))::int AS blkno
                    FROM "Leads"
                    WHERE id >= 1004655
                       OR input_date::text = '2026-10-26'
                       OR last_contacted_by ILIKE '%Mirna%';
                ''')
                blk_rows = cur.fetchall()
                blocks = [ (r['blkno'] if isinstance(r, dict) else r[0]) for r in blk_rows if (r['blkno'] if isinstance(r, dict) else r[0]) is not None ]
                cur.execute('''
                    SELECT attnum, attname, atttypid::regtype::text AS typname
                    FROM pg_attribute
                    WHERE attrelid = '"Leads"'::regclass AND attnum > 0 AND NOT attisdropped
                    ORDER BY attnum ASC;
                ''')
                att_rows = cur.fetchall()
                att_names = [ (r['attname'] if isinstance(r, dict) else r[1]) for r in att_rows ]

                for blk in blocks:
                    cur.execute('''
                        SELECT lp, t_xmin::text AS xmin, t_xmax::text AS xmax, t_ctid::text AS ctid,
                               tuple_data_split('"Leads"'::regclass, t_data, t_infomask, t_infomask2, t_bits) AS raw_attrs
                        FROM heap_page_items(get_raw_page('"Leads"', %s))
                        WHERE t_data IS NOT NULL;
                    ''', (blk,))
                    for h_row in cur.fetchall():
                        hd = h_row if isinstance(h_row, dict) else {
                            'lp': h_row[0], 'xmin': h_row[1], 'xmax': h_row[2], 'ctid': h_row[3], 'raw_attrs': h_row[4]
                        }
                        raw_attrs = hd.get('raw_attrs') or []
                        decoded = {}
                        for idx, val_bytes in enumerate(raw_attrs):
                            col_name = att_names[idx] if idx < len(att_names) else f'col_{idx}'
                            if val_bytes is None:
                                decoded[col_name] = None
                            elif col_name in ('center_name', 'decision_maker', 'job_title', 'phone', 'email', 'address', 'city', 'state', 'zipcode', 'notes', 'last_contacted_by', 'input_date', 'status', 'facility_type', 'lead_source'):
                                try:
                                    b = bytes(val_bytes)
                                    # PostgreSQL varlena text: strip 1-byte or 4-byte varlena header
                                    if len(b) > 0:
                                        if (b[0] & 1) == 1:
                                            txt = b[1:].decode('utf-8', errors='replace')
                                        else:
                                            txt = b[4:].decode('utf-8', errors='replace')
                                    else:
                                        txt = ''
                                    decoded[col_name] = txt
                                except Exception:
                                    decoded[col_name] = str(val_bytes)
                            elif col_name == 'id':
                                try:
                                    b = bytes(val_bytes)
                                    if len(b) == 4:
                                        decoded['id'] = int.from_bytes(b, byteorder='little', signed=True)
                                except Exception:
                                    pass
                        if decoded.get('id') and (decoded.get('id') >= 1004658 or hd.get('xmax') != '0'):
                            report['heap_dead_tuples'].append({
                                'block': blk,
                                'lp': hd.get('lp'),
                                'xmin': hd.get('xmin'),
                                'xmax': hd.get('xmax'),
                                'ctid': hd.get('ctid'),
                                'decoded': decoded,
                            })
            except Exception as pi_err:
                conn.rollback()
                report['errors'].append(f"pageinspect warning: {pi_err}")

            # Optional PITR server inspection if sigmajan-pitr-1026 is online
            if pitr_host and 'sigmajan-server.postgres.database.azure.com' in db_url:
                pitr_url = db_url.replace('sigmajan-server.postgres.database.azure.com', pitr_host)
                try:
                    import psycopg2
                    import psycopg2.extras
                    p_conn = psycopg2.connect(pitr_url, connect_timeout=4)
                    try:
                        with p_conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as p_cur:
                            p_cur.execute('''
                                SELECT id, center_name, decision_maker, job_title, phone, email, address, address_line_2,
                                       city, state, zipcode, county, website, industry, facility_type, sqf,
                                       status, cleaning_delivery_model, owner_id, last_contacted_by, input_date,
                                       timestamp::text AS created_ts, updated_at::text AS updated_ts, notes
                                FROM "Leads"
                                WHERE id >= 1004658
                                   OR input_date::text = '2026-10-26'
                                   OR last_contacted_by ILIKE '%Mirna%'
                                   OR updated_at::date = '2026-10-26'
                                   OR timestamp::date = '2026-10-26'
                                ORDER BY id DESC;
                            ''')
                            report['pitr_leads'] = [dict(r) for r in p_cur.fetchall()]
                    finally:
                        p_conn.close()
                except Exception as p_err:
                    report['errors'].append(f"PITR connection notice ({pitr_host}): {p_err}")

            # Restore any overwritten facility discovered via heap_dead_tuples or pitr_leads
            if auto_restore:
                candidates = []
                for ht in report['heap_dead_tuples']:
                    dec = ht.get('decoded') or {}
                    if dec.get('center_name'):
                        candidates.append(dec)
                for pl in report['pitr_leads']:
                    if pl.get('center_name'):
                        candidates.append(pl)

                for cand in candidates:
                    cname = (cand.get('center_name') or '').strip()
                    if not cname:
                        continue
                    cur.execute('''
                        SELECT id FROM "Leads"
                        WHERE LOWER(BTRIM(COALESCE(center_name, ''))) = LOWER(BTRIM(%s))
                        LIMIT 1;
                    ''', (cname,))
                    if not cur.fetchone():
                        c_email = clean_email(cand.get('email'))
                        c_phone = clean_phone(cand.get('phone')) or cand.get('phone')
                        c_city = clean_city(cand.get('city')) or cand.get('city')
                        c_state = clean_state(cand.get('state'), default='TX')
                        c_zip = clean_zip(cand.get('zipcode')) or cand.get('zipcode')
                        cur.execute('''
                            INSERT INTO "Leads" (
                                center_name, decision_maker, job_title, email, phone, address,
                                city, state, zipcode, facility_type, status, notes, input_date,
                                last_contacted_by, owner_id, is_commercial, updated_at
                            )
                            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, 3, TRUE, CURRENT_TIMESTAMP)
                            RETURNING id;
                        ''', (
                            cname,
                            cand.get('decision_maker'),
                            cand.get('job_title'),
                            c_email,
                            c_phone,
                            cand.get('address'),
                            c_city,
                            c_state,
                            c_zip,
                            cand.get('facility_type') or 'Commercial',
                            cand.get('status') or 'New',
                            cand.get('notes'),
                            cand.get('input_date') or '2026-10-26',
                            cand.get('last_contacted_by') or 'Mirna Rondinella',
                        ))
                        new_id_row = cur.fetchone()
                        new_lid = new_id_row['id'] if isinstance(new_id_row, dict) else new_id_row[0]
                        report['restored_leads'].append({'id': new_lid, 'center_name': cname, 'phone': c_phone, 'city': c_city})
                conn.commit()
    except Exception as e:
        conn.rollback()
        report['errors'].append(str(e))
    finally:
        conn.close()
    return jsonify(report)


@crm_api_bp.route('/api/v1/leads/check-duplicate', methods=['GET'])
@login_required
def api_leads_check_duplicate():
    if not current_user.has_permission('leads', 'view'):
        return jsonify({'status': 'error', 'duplicates': []}), 403
    phone_raw = (request.args.get('phone') or '').strip()
    email_raw = (request.args.get('email') or '').strip()
    company_raw = (request.args.get('company_name') or request.args.get('company') or '').strip()
    city_raw = (request.args.get('city') or '').strip()

    phone_digits = extract_phone_digits(phone_raw)
    email_clean = clean_email(email_raw)

    if not phone_digits and not email_clean and len(company_raw) < 4:
        return jsonify({'status': 'success', 'has_duplicates': False, 'matches': [], 'duplicates': []})

    conn = get_db(current_app.config['DATABASE_URL'])
    try:
        with conn.cursor() as cur:
            matches = []
            seen_ids = set()
            if phone_digits and len(phone_digits) == 10:
                cur.execute('''
                    SELECT l.id, l.center_name, l.city, l.state, l.phone, l.email, l.status, u.full_name as owner_name
                    FROM "Leads" l
                    LEFT JOIN "Users" u ON l.owner_id = u.id
                    WHERE COALESCE(l.is_duplicate, FALSE) = FALSE
                      AND RIGHT(REGEXP_REPLACE(COALESCE(l.phone, ''), '[^0-9]', '', 'g'), 10) = %s
                    ORDER BY l.id ASC LIMIT 3;
                ''', (phone_digits,))
                for r in cur.fetchall():
                    row_d = dict(r) if isinstance(r, dict) else {
                        'id': r[0], 'center_name': r[1], 'city': r[2], 'state': r[3],
                        'phone': r[4], 'email': r[5], 'status': r[6], 'owner_name': r[7]
                    }
                    row_d['match_reason'] = 'Phone Match'
                    seen_ids.add(row_d['id'])
                    matches.append(row_d)

            if email_clean and len(matches) < 3:
                cur.execute('''
                    SELECT l.id, l.center_name, l.city, l.state, l.phone, l.email, l.status, u.full_name as owner_name
                    FROM "Leads" l
                    LEFT JOIN "Users" u ON l.owner_id = u.id
                    WHERE COALESCE(l.is_duplicate, FALSE) = FALSE
                      AND LOWER(BTRIM(COALESCE(l.email, ''))) = LOWER(%s)
                    ORDER BY l.id ASC LIMIT 3;
                ''', (email_clean,))
                for r in cur.fetchall():
                    row_d = dict(r) if isinstance(r, dict) else {
                        'id': r[0], 'center_name': r[1], 'city': r[2], 'state': r[3],
                        'phone': r[4], 'email': r[5], 'status': r[6], 'owner_name': r[7]
                    }
                    if row_d['id'] not in seen_ids:
                        row_d['match_reason'] = 'Email Match'
                        seen_ids.add(row_d['id'])
                        matches.append(row_d)

            if len(company_raw) >= 4 and len(matches) < 3:
                if city_raw:
                    cur.execute('''
                        SELECT l.id, l.center_name, l.city, l.state, l.phone, l.email, l.status, u.full_name as owner_name
                        FROM "Leads" l
                        LEFT JOIN "Users" u ON l.owner_id = u.id
                        WHERE COALESCE(l.is_duplicate, FALSE) = FALSE
                          AND COALESCE(l.center_name, '') ILIKE %s
                          AND LOWER(BTRIM(COALESCE(l.city, ''))) = LOWER(BTRIM(%s))
                        ORDER BY l.id ASC LIMIT 3;
                    ''', (f"%{company_raw.strip()}%", clean_city(city_raw) or city_raw))
                else:
                    cur.execute('''
                        SELECT l.id, l.center_name, l.city, l.state, l.phone, l.email, l.status, u.full_name as owner_name
                        FROM "Leads" l
                        LEFT JOIN "Users" u ON l.owner_id = u.id
                        WHERE COALESCE(l.is_duplicate, FALSE) = FALSE
                          AND COALESCE(l.center_name, '') ILIKE %s
                        ORDER BY l.id ASC LIMIT 3;
                    ''', (f"%{company_raw.strip()}%",))
                for r in cur.fetchall():
                    row_d = dict(r) if isinstance(r, dict) else {
                        'id': r[0], 'center_name': r[1], 'city': r[2], 'state': r[3],
                        'phone': r[4], 'email': r[5], 'status': r[6], 'owner_name': r[7]
                    }
                    row_d['company_name'] = row_d.get('center_name') or ''
                    row_d['owner_name'] = row_d.get('owner_name') or 'Unassigned'
                    if row_d['id'] not in seen_ids:
                        row_d['match_reason'] = 'Company Name Match'
                        seen_ids.add(row_d['id'])
                        matches.append(row_d)

            for m in matches:
                if 'company_name' not in m:
                    m['company_name'] = m.get('center_name') or ''
                if not m.get('owner_name'):
                    m['owner_name'] = 'Unassigned'

            return jsonify({
                'status': 'success',
                'has_duplicates': len(matches) > 0,
                'matches': matches,
                'duplicates': matches,
            })
    except Exception as e:
        return jsonify({'status': 'error', 'duplicates': [], 'message': str(e)}), 500
    finally:
        conn.close()


@crm_api_bp.route('/api/v1/leads/batch-action', methods=['POST'])
@login_required
def api_batch_lead_action():
    data = request.get_json() or {}
    action = data.get('action')
    lead_ids = data.get('lead_ids', [])
    recipient_ids = data.get('recipient_ids', [])
    params = data.get('params', {})
    select_all_matching = bool(data.get('select_all_matching', False) or params.get('select_all_matching', False))
    filter_params = data.get('filter_params') or params.get('filter_params') or {}

    if not lead_ids and not recipient_ids and not select_all_matching and action != 'undo_assign_owner':
        return jsonify({'status': 'error', 'message': 'No lead IDs or recipient IDs provided'}), 400

    conn = get_db(current_app.config['DATABASE_URL'])
    try:
        with conn.cursor() as cur:
            is_sales_user = (getattr(current_user, 'role', '') == 'Sales')
            if is_sales_user and action in ('delete', 'assign_owner', 'undo_assign_owner', 'auto_merge', 'dismiss_duplicates'):
                return jsonify({'status': 'error', 'message': 'This bulk action is restricted for Sales personnel.'}), 403

            if action == 'remove_from_campaign':
                if not (current_user.has_permission('campaigns', 'delete') or current_user.has_permission('outbox', 'edit')):
                    return log_and_abort_abac('campaigns', 'delete')

            # Resolve 'select_all_matching' across all pages using the active filter criteria
            if select_all_matching:
                lead_ids = _resolve_bulk_selected_lead_ids(cur, lead_ids, select_all_matching, filter_params)

            if is_sales_user and lead_ids:
                cur.execute('SELECT id FROM "Leads" WHERE id = ANY(%s) AND owner_id = %s;', (lead_ids, current_user.id))
                lead_ids = [r[0] if isinstance(r, tuple) else r['id'] for r in cur.fetchall()]
                if not lead_ids and not recipient_ids:
                    return jsonify({'status': 'error', 'message': 'Access restricted: You may only update leads assigned to your profile.'}), 403

            restore_token = ''
            if action == 'delete':
                if not current_user.has_permission('leads', 'delete'):
                    return log_and_abort_abac('leads', 'delete')
                restore_token = _delete_leads_atomic(cur, lead_ids)
            elif action in ['update_status', 'update_cleaning_model', 'mark_dnc', 'assign_owner', 'undo_assign_owner']:
                if not current_user.has_permission('leads', 'edit'):
                    return log_and_abort_abac('leads', 'edit')
                actor_name = getattr(current_user, 'full_name', None) or getattr(current_user, 'username', 'Operator')
                actor_id = getattr(current_user, 'id', None)
                if action == 'update_status':
                    raw_status = params.get('status', 'New')
                    norm_status, inferred_model = _normalize_lead_status_and_cleaning_model(raw_status, None, {'status': 'New'})
                    if raw_status in ('In-House Cleaning', 'Contract Cleaning'):
                        cur.execute(
                            'UPDATE "Leads" SET cleaning_delivery_model = %s, updated_at = CURRENT_TIMESTAMP WHERE id = ANY(%s);',
                            (inferred_model, lead_ids),
                        )
                    else:
                        if norm_status in ('Do Not Call (DNC)', 'Unsubscribed', 'Not Interested', 'ARCHIVED'):
                            _cancel_lead_outlook_walkthroughs(
                                cur,
                                lead_ids,
                                actor_id=actor_id,
                                actor_name=actor_name,
                                reason=f"Bulk status changed to {norm_status}",
                            )
                        if norm_status == 'Do Not Call (DNC)':
                            cur.execute(
                                'UPDATE "Leads" SET status = %s, is_dnc = TRUE, campaign_ready = FALSE, email_hygiene_status = \'DO_NOT_EMAIL\', status_changed_at = CURRENT_TIMESTAMP, disqualified_at = CURRENT_TIMESTAMP, disqualified_reason = %s, updated_at = CURRENT_TIMESTAMP WHERE id = ANY(%s);',
                                (norm_status, norm_status, lead_ids),
                            )
                        elif norm_status == 'Unsubscribed':
                            cur.execute(
                                'UPDATE "Leads" SET status = %s, is_dnc = FALSE, campaign_ready = FALSE, email_hygiene_status = \'DO_NOT_EMAIL\', status_changed_at = CURRENT_TIMESTAMP, disqualified_at = CURRENT_TIMESTAMP, disqualified_reason = %s, updated_at = CURRENT_TIMESTAMP WHERE id = ANY(%s);',
                                (norm_status, norm_status, lead_ids),
                            )
                        elif norm_status == 'Not Interested':
                            cur.execute(
                                'UPDATE "Leads" SET status = %s, is_dnc = FALSE, campaign_ready = FALSE, status_changed_at = CURRENT_TIMESTAMP, disqualified_at = CURRENT_TIMESTAMP, disqualified_reason = %s, updated_at = CURRENT_TIMESTAMP WHERE id = ANY(%s);',
                                (norm_status, norm_status, lead_ids),
                            )
                        else:
                            cur.execute(
                                'UPDATE "Leads" SET status = %s, is_dnc = FALSE, status_changed_at = CURRENT_TIMESTAMP, updated_at = CURRENT_TIMESTAMP WHERE id = ANY(%s);',
                                (norm_status, lead_ids),
                            )
                            if norm_status == 'In Campaign':
                                cur.execute('UPDATE "Leads" SET outreach_started_at = COALESCE(outreach_started_at, CURRENT_TIMESTAMP) WHERE id = ANY(%s);', (lead_ids,))
                            elif norm_status == 'Engaged':
                                cur.execute('UPDATE "Leads" SET engaged_at = COALESCE(engaged_at, CURRENT_TIMESTAMP) WHERE id = ANY(%s);', (lead_ids,))
                            elif norm_status == 'Contacted':
                                cur.execute('UPDATE "Leads" SET contacted_at = COALESCE(contacted_at, CURRENT_TIMESTAMP) WHERE id = ANY(%s);', (lead_ids,))
                            elif norm_status == 'Qualified':
                                cur.execute('UPDATE "Leads" SET qualified_at = COALESCE(qualified_at, CURRENT_TIMESTAMP) WHERE id = ANY(%s);', (lead_ids,))
                            elif norm_status == 'Walkthrough Completed':
                                cur.execute('UPDATE "Leads" SET walkthrough_completed_at = COALESCE(walkthrough_completed_at, CURRENT_TIMESTAMP) WHERE id = ANY(%s);', (lead_ids,))
                        for lid in lead_ids[:250]:
                            cur.execute('''
                                INSERT INTO "LeadStageHistory" (lead_id, field_name, old_value, new_value, changed_by_user_id, changed_by_name, duration_seconds)
                                VALUES (%s, 'status', NULL, %s, %s, %s, 0);
                            ''', (lid, norm_status, actor_id, actor_name))
                elif action == 'update_cleaning_model':
                    norm_model = _normalize_cleaning_model(params.get('cleaning_delivery_model') or 'UNKNOWN')
                    cur.execute(
                        'UPDATE "Leads" SET cleaning_delivery_model = %s, updated_at = CURRENT_TIMESTAMP WHERE id = ANY(%s);',
                        (norm_model, lead_ids),
                    )
                    for lid in lead_ids[:250]:
                        cur.execute('''
                            INSERT INTO "LeadStageHistory" (lead_id, field_name, old_value, new_value, changed_by_user_id, changed_by_name, duration_seconds)
                            VALUES (%s, 'cleaning_delivery_model', NULL, %s, %s, %s, 0);
                        ''', (lid, norm_model, actor_id, actor_name))
                elif action == 'mark_dnc':
                    _cancel_lead_outlook_walkthroughs(
                        cur,
                        lead_ids,
                        actor_id=actor_id,
                        actor_name=actor_name,
                        reason="Bulk marked Do Not Call (DNC)",
                    )
                    cur.execute(
                        'UPDATE "Leads" SET status = %s, is_dnc = TRUE, campaign_ready = FALSE, email_hygiene_status = \'DO_NOT_EMAIL\', status_changed_at = CURRENT_TIMESTAMP, disqualified_at = CURRENT_TIMESTAMP, disqualified_reason = %s, updated_at = CURRENT_TIMESTAMP WHERE id = ANY(%s);',
                        ('Do Not Call (DNC)', 'Do Not Call (DNC)', lead_ids),
                    )
                    for lid in lead_ids[:250]:
                        cur.execute('''
                            INSERT INTO "LeadStageHistory" (lead_id, field_name, old_value, new_value, changed_by_user_id, changed_by_name, duration_seconds)
                            VALUES (%s, 'status', NULL, 'Do Not Call (DNC)', %s, %s, 0);
                        ''', (lid, actor_id, actor_name))
                elif action == 'assign_owner':
                    lead_ids = [int(x) for x in lead_ids if str(x).isdigit()]
                    only_unassigned = bool(params.get('only_unassigned', False))
                    next_action_date = (params.get('next_action_date') or '').strip() or None

                    # Capture previous owner snapshot for 1-click Undo & Overwrite Protection
                    cur.execute('SELECT id, owner_id FROM "Leads" WHERE id = ANY(%s) ORDER BY id ASC;', (lead_ids,))
                    existing_rows = cur.fetchall()
                    previous_owners = {}
                    eligible_lead_ids = []
                    for r in existing_rows:
                        lid = r['id'] if isinstance(r, dict) else r[0]
                        prev_uid = r['owner_id'] if isinstance(r, dict) else r[1]
                        if only_unassigned and prev_uid is not None:
                            continue
                        previous_owners[str(lid)] = prev_uid
                        eligible_lead_ids.append(lid)

                    # Support single owner_id OR multi-rep Round-Robin owner_ids list
                    owner_ids_list = params.get('owner_ids')
                    if isinstance(owner_ids_list, list) and len(owner_ids_list) > 0:
                        clean_owner_ids = []
                        for x in owner_ids_list:
                            if x in (None, '', 'null', 'None'):
                                clean_owner_ids.append(None)
                            elif str(x).isdigit():
                                clean_owner_ids.append(int(x))
                        if not clean_owner_ids:
                            clean_owner_ids = [None]
                    else:
                        raw_owner_id = params.get('owner_id')
                        if raw_owner_id in (None, '', 'null', 'None'):
                            clean_owner_ids = [None]
                        else:
                            try:
                                clean_owner_ids = [int(raw_owner_id)]
                            except (ValueError, TypeError):
                                clean_owner_ids = [None]

                    # Build user full_name lookup for audit description
                    cur.execute('SELECT id, full_name, username FROM "Users";')
                    user_lookup = {}
                    for ur in cur.fetchall():
                        uid_k = ur['id'] if isinstance(ur, dict) else ur[0]
                        ufull = ur['full_name'] if isinstance(ur, dict) else ur[1]
                        uuser = ur['username'] if isinstance(ur, dict) else ur[2]
                        user_lookup[uid_k] = ufull or uuser or f"User #{uid_k}"

                    actor_label = getattr(current_user, 'full_name', None) or getattr(current_user, 'username', 'Operator')
                    assigned_map = {}

                    if len(clean_owner_ids) == 1 and eligible_lead_ids:
                        target_uid = clean_owner_ids[0]
                        if next_action_date:
                            cur.execute(
                                'UPDATE "Leads" SET owner_id = %s, next_action_date = %s, updated_at = CURRENT_TIMESTAMP WHERE id = ANY(%s);',
                                (target_uid, next_action_date, eligible_lead_ids)
                            )
                        else:
                            cur.execute(
                                'UPDATE "Leads" SET owner_id = %s, updated_at = CURRENT_TIMESTAMP WHERE id = ANY(%s);',
                                (target_uid, eligible_lead_ids)
                            )
                        for lid in eligible_lead_ids:
                            assigned_map[str(lid)] = target_uid
                    elif len(clean_owner_ids) > 1 and eligible_lead_ids:
                        # Round-Robin bucket distribution
                        buckets = {uid: [] for uid in clean_owner_ids}
                        for idx, lid in enumerate(eligible_lead_ids):
                            target_uid = clean_owner_ids[idx % len(clean_owner_ids)]
                            buckets[target_uid].append(lid)
                            assigned_map[str(lid)] = target_uid
                        for target_uid, bucket_ids in buckets.items():
                            if not bucket_ids:
                                continue
                            if next_action_date:
                                cur.execute(
                                    'UPDATE "Leads" SET owner_id = %s, next_action_date = %s, updated_at = CURRENT_TIMESTAMP WHERE id = ANY(%s);',
                                    (target_uid, next_action_date, bucket_ids)
                                )
                            else:
                                cur.execute(
                                    'UPDATE "Leads" SET owner_id = %s, updated_at = CURRENT_TIMESTAMP WHERE id = ANY(%s);',
                                    (target_uid, bucket_ids)
                                )

                    # Log activity on updated leads (capped to 250 individual rows to keep bulk operation fast)
                    for lid in eligible_lead_ids[:250]:
                        t_uid = assigned_map.get(str(lid))
                        t_name = user_lookup.get(t_uid, 'Unassigned') if t_uid else 'Unassigned'
                        cur.execute('''
                            INSERT INTO "GlobalActivities" (parent_id, parent_type, activity_type, description)
                            VALUES (%s, 'Lead', 'OWNER_ASSIGNED', %s);
                        ''', (lid, f"Lead owner assigned to {t_name} by {actor_label}."))

                    log_security_event(
                        event_category='CRM_OPERATIONS',
                        event_action='BULK_LEAD_OWNER_ASSIGNED',
                        severity='INFO',
                        details={
                            'affected_count': len(eligible_lead_ids),
                            'skipped_count': len(lead_ids) - len(eligible_lead_ids),
                            'owner_ids': clean_owner_ids,
                            'only_unassigned': only_unassigned,
                            'select_all_matching': select_all_matching,
                            'actor': actor_label
                        }
                    )

                    # Query updated owner lead counts for live UI badge refresh
                    cur.execute('''
                        SELECT owner_id, COUNT(*) as cnt
                        FROM "Leads"
                        WHERE is_converted = FALSE AND is_commercial = TRUE AND COALESCE(is_duplicate, FALSE) = FALSE
                        GROUP BY owner_id;
                    ''')
                    updated_owner_counts = {}
                    unassigned_count = 0
                    for cr in cur.fetchall():
                        ouid = cr['owner_id'] if isinstance(cr, dict) else cr[0]
                        ocnt = int((cr['cnt'] if isinstance(cr, dict) else cr[1]) or 0)
                        if ouid is None:
                            unassigned_count = ocnt
                        else:
                            updated_owner_counts[str(ouid)] = ocnt

                    conn.commit()
                    return jsonify({
                        'status': 'success',
                        'affected_count': len(eligible_lead_ids),
                        'skipped_count': len(lead_ids) - len(eligible_lead_ids),
                        'skipped_already_assigned': len(lead_ids) - len(eligible_lead_ids),
                        'previous_owners': previous_owners,
                        'assigned_map': assigned_map,
                        'updated_owner_counts': updated_owner_counts,
                        'unassigned_count': unassigned_count,
                    })
                elif action == 'undo_assign_owner':
                    prev_map = params.get('previous_owners') or {}
                    restored = 0
                    for lid_str, prev_uid in prev_map.items():
                        if str(lid_str).isdigit():
                            uid_val = int(prev_uid) if (prev_uid not in (None, '', 'null', 'None') and str(prev_uid).isdigit()) else None
                            cur.execute(
                                'UPDATE "Leads" SET owner_id = %s, updated_at = CURRENT_TIMESTAMP WHERE id = %s;',
                                (uid_val, int(lid_str))
                            )
                            restored += 1
                    conn.commit()
                    return jsonify({'status': 'success', 'affected_count': restored})
            elif action == 'dismiss_duplicates':
                if not current_user.has_permission('leads', 'edit'):
                    return log_and_abort_abac('leads', 'edit')
                cur.execute('UPDATE "Leads" SET is_duplicate = FALSE, duplicate_group_id = NULL WHERE id = ANY(%s);', (lead_ids,))
            elif action == 'auto_merge':
                if not current_user.has_permission('leads', 'edit'):
                    return log_and_abort_abac('leads', 'edit')
                cur.execute('''
                    SELECT duplicate_group_id, MIN(id) as primary_id
                    FROM "Leads"
                    WHERE id = ANY(%s) AND duplicate_group_id IS NOT NULL
                    GROUP BY duplicate_group_id;
                ''', (lead_ids,))
                group_primaries = cur.fetchall()
                for r in group_primaries:
                    gid = r[0] if isinstance(r, tuple) else r['duplicate_group_id']
                    pri_id = r[1] if isinstance(r, tuple) else r['primary_id']
                    cur.execute('DELETE FROM "Leads" WHERE duplicate_group_id = %s AND id != %s AND id = ANY(%s);', (gid, pri_id, lead_ids))
                    cur.execute('UPDATE "Leads" SET is_duplicate = FALSE, duplicate_group_id = NULL WHERE id = %s;', (pri_id,))
            elif action == 'remove_from_campaign':
                if not (current_user.has_permission('campaigns', 'delete') or current_user.has_permission('outbox', 'edit')):
                    return log_and_abort_abac('campaigns', 'delete')
                _ensure_campaign_recipients_reversible_columns(cur)
                resolved_lead_ids = [int(x) for x in lead_ids if x is not None]
                raw_recip_ids = [int(x) for x in recipient_ids if x is not None]

                target_recips = []
                if resolved_lead_ids:
                    cur.execute('''
                        SELECT id, campaign_id, lead_id, previous_lead_status
                        FROM "CampaignRecipients"
                        WHERE lead_id = ANY(%s);
                    ''', (resolved_lead_ids,))
                    target_recips.extend(cur.fetchall())

                if raw_recip_ids:
                    if is_sales_user:
                        cur.execute('''
                            SELECT cr.id, cr.campaign_id, cr.lead_id, cr.previous_lead_status
                            FROM "CampaignRecipients" cr
                            JOIN "Leads" l ON l.id = cr.lead_id
                            WHERE cr.id = ANY(%s) AND l.owner_id = %s;
                        ''', (raw_recip_ids, current_user.id))
                    else:
                        cur.execute('''
                            SELECT id, campaign_id, lead_id, previous_lead_status
                            FROM "CampaignRecipients"
                            WHERE id = ANY(%s);
                        ''', (raw_recip_ids,))
                    for r in cur.fetchall():
                        target_recips.append(r)
                        lid = r[2] if isinstance(r, tuple) else r.get('lead_id')
                        if lid and lid not in resolved_lead_ids:
                            resolved_lead_ids.append(lid)

                if is_sales_user and not resolved_lead_ids and not target_recips:
                    return jsonify({
                        'status': 'error',
                        'message': 'Access restricted: Sales personnel may only remove leads assigned to their profile.'
                    }), 403

                recip_ids = list(set([r[0] if isinstance(r, tuple) else r.get('id') for r in target_recips]))
                affected_cids = list(set([r[1] if isinstance(r, tuple) else r.get('campaign_id') for r in target_recips if (r[1] if isinstance(r, tuple) else r.get('campaign_id'))]))
                lead_prev_status_map = {}
                for r in target_recips:
                    lid = r[2] if isinstance(r, tuple) else r.get('lead_id')
                    pstat = r[3] if isinstance(r, tuple) else r.get('previous_lead_status')
                    if lid and pstat and pstat != 'In Campaign':
                        lead_prev_status_map[int(lid)] = pstat

                # 1. Purge or Cancel unsent drafts in PendingOutbox
                if recip_ids:
                    cur.execute('''
                        DELETE FROM "PendingOutbox"
                        WHERE recipient_id = ANY(%s) 
                          AND UPPER(status) IN ('PENDING', 'AWAITING_APPROVAL', 'STAGED', 'QUEUED', 'REJECTED', 'CANCELLED');
                    ''', (recip_ids,))

                # 2. Delete recipient enrollment records
                if recip_ids:
                    cur.execute('''
                        DELETE FROM "CampaignRecipients"
                        WHERE id = ANY(%s);
                    ''', (recip_ids,))

                # 3. Restore lead status to exact pre-campaign status (or 'New' if none stored)
                if resolved_lead_ids:
                    for lid in resolved_lead_ids:
                        restored_stat = lead_prev_status_map.get(int(lid)) or 'New'
                        cur.execute('''
                            UPDATE "Leads"
                            SET status = %s, updated_at = CURRENT_TIMESTAMP
                            WHERE id = %s AND status = 'In Campaign';
                        ''', (restored_stat, lid))

                # 4. Recalculate target and staged tallies for all affected campaigns
                for cid in affected_cids:
                    sync_campaign_telemetry_counts(cur, cid)

                # 5. Insert permanent ISO 9001 audit record in GlobalActivities
                user_label = getattr(current_user, 'full_name', None) or getattr(current_user, 'username', 'Operator')
                for lid in resolved_lead_ids:
                    restored_stat = lead_prev_status_map.get(int(lid)) or 'New'
                    cur.execute('''
                        INSERT INTO "GlobalActivities" (parent_id, parent_type, activity_type, description)
                        VALUES (%s, 'Lead', 'Marketing Outreach', %s);
                    ''', (lid, f"Removed from marketing sequence by {user_label}. Unsent email drafts canceled; status restored to '{restored_stat}'."))

                conn.commit()
                try:
                    from blueprints.operations import invalidate_operations_caches
                    invalidate_operations_caches()
                except Exception:
                    pass
                count_done = len(resolved_lead_ids) or len(recip_ids)
                return jsonify({
                    'status': 'success',
                    'affected_count': count_done,
                    'message': f"Removed {count_done} lead(s) from campaign sequences and restored prior status."
                })
            else:
                return jsonify({'status': 'error', 'message': f'Unknown action: {action}'}), 400
            
            conn.commit()
            try:
                from blueprints.operations import invalidate_operations_caches
                invalidate_operations_caches()
            except Exception:
                pass
            return jsonify({'status': 'success', 'affected_count': len(lead_ids), 'restore_token': restore_token})
    except Exception as e:
        conn.rollback()
        return jsonify({'status': 'error', 'message': str(e)}), 500
    finally:
        conn.close()


@crm_api_bp.route('/api/v1/leads/export-selected', methods=['POST'])
@login_required
def api_export_selected_leads():
    if not current_user.has_permission('leads', 'view'):
        return log_and_abort_abac('leads', 'view')
    if current_user.role == 'Sales':
        return jsonify({'status': 'error', 'message': 'Exporting lead data is restricted for Sales personnel.'}), 403

    lead_ids_raw = request.form.get('lead_ids', '[]')
    try:
        lead_ids = json.loads(lead_ids_raw)
    except Exception:
        return "Invalid parameters", 400
        
    if not lead_ids:
        return "No leads selected", 400
        
    conn = get_db(current_app.config['DATABASE_URL'])
    try:
        with conn.cursor() as cur:
            cur.execute("""
                SELECT center_name, phone, address, county, zipcode, director, capacity, city, state, status, lead_source
                FROM "Leads" WHERE id = ANY(%s) ORDER BY id ASC;
            """, (lead_ids,))
            rows = cur.fetchall()
            
            output = io.StringIO()
            writer = csv.writer(output)
            writer.writerow(['Company Name', 'Phone', 'Address', 'County', 'Zipcode', 'Director', 'Capacity', 'City', 'State', 'Status', 'Source'])
            
            for r in rows:
                writer.writerow([r['center_name'], r['phone'], r['address'], r['county'], r['zipcode'], r['director'], r['capacity'], r['city'], r['state'], r['status'], r['lead_source']])
                
            log_security_event(
                event_category='DATA_LIFECYCLE',
                event_action='BULK_DATA_EXPORT',
                severity='WARNING',
                details={'export_type': 'leads', 'row_count': len(rows), 'requested_count': len(lead_ids)}
            )

            response = Response(output.getvalue(), mimetype='text/csv')
            response.headers['Content-Disposition'] = f'attachment; filename=hwb_leads_export_{datetime.datetime.now().strftime("%Y%m%d")}.csv'
            return response
    except Exception as e:
        return str(e), 500
    finally:
        conn.close()


@crm_api_bp.route('/api/v1/leads/<int:id>/promote', methods=['POST'])
@login_required
def api_lead_promote(id):
    if not current_user.has_permission('leads', 'edit'):
        return log_and_abort_abac('leads', 'edit')
    conn = get_db(current_app.config['DATABASE_URL'])
    try:
        with conn.cursor() as cur:
            cur.execute('SELECT * FROM "Leads" WHERE id = %s', (id,))
            lead = cur.fetchone()
            
            if not lead:
                return jsonify({'status': 'error', 'message': 'Lead not found'}), 404

            if getattr(current_user, 'role', '') == 'Sales' and lead.get('owner_id') != current_user.id:
                return jsonify({'status': 'error', 'message': 'Access denied: Lead is not assigned to your account.'}), 403

            body_data = request.get_json(silent=True) or {}
            contact_name = (body_data.get('contact_person_name') or lead['director'] or lead['decision_maker'] or 'PRIMARY_CONTACT')
            eff_sqf = lead['sqf'] or 0
            if body_data.get('sqf') not in (None, ''):
                try:
                    eff_sqf = int(round(float(clean_sqft(body_data.get('sqf')))))
                except Exception:
                    eff_sqf = lead['sqf'] or 0
            eff_rev = lead['estimated_annual_value'] or 0.0
            if body_data.get('annual_revenue') not in (None, ''):
                try:
                    eff_rev = clean_currency(body_data.get('annual_revenue'))
                except Exception:
                    eff_rev = lead['estimated_annual_value'] or 0.0
            eff_traffic = body_data.get('traffic_cycle') or lead['traffic_cycle']

            rep_id = lead.get('owner_id')
            if not rep_id and current_user.is_authenticated and current_user.role == 'Sales':
                rep_id = current_user.id
            actor_name = getattr(current_user, 'full_name', None) or getattr(current_user, 'username', 'Operator')
            actor_id = getattr(current_user, 'id', None)

            try:
                _ensure_customers_enterprise_columns(cur)
                _ensure_lead_notes_enterprise_columns(cur)
                lead_phone_digits = extract_phone_digits(lead['phone'] or '')
                lead_email = clean_email(lead['email'] or '') or (lead['email'] or '').strip()
                lead_company = (lead['center_name'] or '').strip()

                existing_cust = None
                if lead_phone_digits and len(lead_phone_digits) == 10:
                    cur.execute('''
                        SELECT customer_id FROM "Customers"
                        WHERE RIGHT(REGEXP_REPLACE(COALESCE(phone, ''), '[^0-9]', '', 'g'), 10) = %s
                        ORDER BY customer_id ASC LIMIT 1;
                    ''', (lead_phone_digits,))
                    existing_cust = cur.fetchone()

                if not existing_cust and lead_email:
                    cur.execute('''
                        SELECT customer_id FROM "Customers"
                        WHERE LOWER(TRIM(COALESCE(email, ''))) = LOWER(%s)
                        ORDER BY customer_id ASC LIMIT 1;
                    ''', (lead_email,))
                    existing_cust = cur.fetchone()

                if not existing_cust and lead_company:
                    cur.execute('''
                        SELECT customer_id FROM "Customers"
                        WHERE LOWER(TRIM(COALESCE(company_name, ''))) = LOWER(TRIM(%s))
                        ORDER BY customer_id ASC LIMIT 1;
                    ''', (lead_company,))
                    existing_cust = cur.fetchone()

                lead_notes_val = (lead.get('notes') or '').strip() or None
                lead_facility_type = (lead.get('facility_type') or '').strip() or None
                lead_industry = (lead.get('industry') or '').strip() or None
                if existing_cust:
                    new_acc_id = existing_cust['customer_id'] if isinstance(existing_cust, dict) else existing_cust[0]
                    cur.execute('''
                        UPDATE "Customers"
                        SET contact_person_name = COALESCE(NULLIF(%s, ''), contact_person_name),
                            email = COALESCE(NULLIF(%s, ''), email),
                            phone = COALESCE(NULLIF(%s, ''), phone),
                            company_address = COALESCE(NULLIF(%s, ''), company_address),
                            address_line_2 = COALESCE(NULLIF(%s, ''), address_line_2),
                            city = COALESCE(NULLIF(%s, ''), city),
                            state = COALESCE(NULLIF(%s, ''), state),
                            zip = COALESCE(NULLIF(%s, ''), zip),
                            website = COALESCE(NULLIF(%s, ''), website),
                            sqf = CASE WHEN %s > 0 THEN %s ELSE sqf END,
                            cleanable_sqft = CASE WHEN COALESCE(cleanable_sqft, 0) > 0 THEN cleanable_sqft ELSE %s END,
                            traffic_cycle = COALESCE(NULLIF(%s, ''), traffic_cycle),
                            annual_revenue = CASE WHEN %s > 0 THEN %s ELSE annual_revenue END,
                            status = 'Active',
                            assigned_rep_id = COALESCE(%s, assigned_rep_id),
                            umbrella_name = COALESCE(NULLIF(%s, ''), umbrella_name),
                            facility_type = COALESCE(NULLIF(%s, ''), facility_type),
                            industry = COALESCE(NULLIF(%s, ''), industry),
                            notes = COALESCE(NULLIF(%s, ''), notes)
                        WHERE customer_id = %s;
                    ''', (
                        contact_name, lead_email, lead['phone'], lead['address'],
                        lead.get('address_line_2'), lead['city'], clean_state(lead.get('state'), default='TX'), lead['zipcode'],
                        lead.get('website'),
                        eff_sqf, eff_sqf, eff_sqf, eff_traffic,
                        eff_rev, eff_rev,
                        rep_id, lead.get('umbrella_name'), lead_facility_type, lead_industry, lead_notes_val, new_acc_id
                    ))
                    is_dup_cust = True
                else:
                    cur.execute('''
                        INSERT INTO "Customers" (
                            company_name, contact_person_name, email, phone, company_address, address_line_2,
                            city, state, zip, website, sqf, cleanable_sqft, traffic_cycle, annual_revenue,
                            status, assigned_rep_id, umbrella_name, cleaning_delivery_model,
                            facility_type, industry, notes
                        )
                        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, 'Active', %s, %s, %s, %s, %s, %s)
                        RETURNING customer_id
                    ''', (
                        lead['center_name'], contact_name, lead['email'], lead['phone'],
                        lead['address'] or 'PENDING_ENTRY', lead.get('address_line_2'),
                        lead['city'], clean_state(lead.get('state'), default='TX'), lead['zipcode'],
                        lead.get('website'), eff_sqf, eff_sqf, eff_traffic,
                        eff_rev, rep_id, lead.get('umbrella_name'),
                        lead.get('cleaning_delivery_model') or 'DIRECT_W2',
                        lead_facility_type, lead_industry, lead_notes_val
                    ))
                    res_row = cur.fetchone()
                    new_acc_id = res_row['customer_id'] if isinstance(res_row, dict) else res_row[0]
                    is_dup_cust = False

                cur.execute(
                    'UPDATE "Contacts" SET account_id = %s WHERE lead_id = %s AND account_id IS NULL;',
                    (new_acc_id, id)
                )
                
                old_lead_status = lead.get('status') or 'Walkthrough Completed'
                cur.execute('''
                    UPDATE "Leads"
                    SET is_converted = TRUE,
                        converted_at = CURRENT_TIMESTAMP,
                        converted_to_customer_id = %s,
                        status = 'Upgraded to Account',
                        status_changed_at = CURRENT_TIMESTAMP,
                        updated_at = CURRENT_TIMESTAMP
                    WHERE id = %s;
                ''', (new_acc_id, id))

                cur.execute('''
                    INSERT INTO "LeadStageHistory" (
                        lead_id, field_name, old_value, new_value,
                        changed_by_user_id, changed_by_name, duration_seconds, changed_at
                    )
                    VALUES (%s, 'status', %s, 'Upgraded to Account', %s, %s, 0, CURRENT_TIMESTAMP);
                ''', (id, old_lead_status, actor_id, actor_name))

                # Copy Lead GlobalActivities history to the newly created/linked Client Account
                cur.execute('''
                    INSERT INTO "GlobalActivities" (
                        parent_id, parent_type, activity_type, outcome, description,
                        is_pinned, created_by_user_id, created_by_name, timestamp, revision_history
                    )
                    SELECT %s, 'Account', activity_type, outcome, description,
                           COALESCE(is_pinned, FALSE), created_by_user_id, created_by_name, timestamp, COALESCE(revision_history, '[]'::jsonb)
                    FROM "GlobalActivities"
                    WHERE parent_type = 'Lead' AND parent_id = %s
                    ORDER BY timestamp ASC;
                ''', (new_acc_id, id))
                
                cur.execute('INSERT INTO "GlobalActivities" (parent_id, parent_type, activity_type, description, created_by_user_id, created_by_name) VALUES (%s, %s, %s, %s, %s, %s)', 
                              (id, "Lead", "CONVERTED", f"Upgraded to Active Client Account ACC-{new_acc_id} by {actor_name} (Rep ID: {rep_id}).", actor_id, actor_name))

                cur.execute('INSERT INTO "GlobalActivities" (parent_id, parent_type, activity_type, description, created_by_user_id, created_by_name) VALUES (%s, %s, %s, %s, %s, %s)', 
                              (new_acc_id, "Account", "CONVERTED", f"Client Account {'updated from' if is_dup_cust else 'created from'} Lead #{id} by {actor_name} (Assigned Rep ID: {rep_id}).", actor_id, actor_name))
                
                conn.commit()
                try:
                    from blueprints.operations import invalidate_operations_caches
                    invalidate_operations_caches()
                except Exception:
                    pass
                return jsonify({
                    'status': 'success',
                    'customer_id': new_acc_id,
                    'account_id': new_acc_id,
                    'company_name': lead['center_name'],
                    'assigned_rep_id': rep_id,
                    'is_duplicate': is_dup_cust,
                })
            except Exception as db_e:
                conn.rollback()
                current_app.logger.error(f"[LEAD_PROMOTE] Failed upgrading Lead #{id}: {db_e}")
                return jsonify({'status': 'error', 'message': f"Database Error: {str(db_e)}"}), 500
    except Exception as e:
        return jsonify({'status': 'error', 'message': str(e)}), 500
    finally:
        if conn: conn.close()


@crm_api_bp.route('/api/v1/leads/<int:id>/contacts', methods=['POST'])
@login_required
def api_lead_add_contact(id):
    if not current_user.has_permission('leads', 'edit'):
        return log_and_abort_abac('leads', 'edit')
    conn = get_db(current_app.config['DATABASE_URL'])
    try:
        with conn.cursor() as cur:
            if getattr(current_user, 'role', '') == 'Sales':
                cur.execute('SELECT owner_id FROM "Leads" WHERE id = %s', (id,))
                lead_row = cur.fetchone()
                if not lead_row or lead_row.get('owner_id') != current_user.id:
                    return jsonify({'status': 'error', 'message': 'Access denied: Lead is not assigned to your account.'}), 403
            data = request.json
            cur.execute('''
                INSERT INTO "Contacts" (lead_id, full_name, role, email, phone)
                VALUES (%s, %s, %s, %s, %s)
            ''', (id, data.get('full_name'), data.get('role'), clean_email(data.get('email')) or data.get('email'), clean_phone(data.get('phone')) or data.get('phone')))
            conn.commit()
            return jsonify({'status': 'success'})
    except Exception as e:
        return jsonify({'status': 'error', 'message': str(e)}), 500
    finally:
        if conn: conn.close()


# --- Global Activities & 9-Pillar Enterprise Lead Notes Endpoints (BUG-159) ---

def _serialize_activity_item(r: dict) -> dict:
    rev_hist = r.get('revision_history')
    if not isinstance(rev_hist, list):
        try:
            rev_hist = json.loads(rev_hist) if rev_hist else []
        except Exception:
            rev_hist = []
    ts_val = r.get('timestamp')
    ts_str = ts_val.strftime('%m/%d/%Y %I:%M %p') if hasattr(ts_val, 'strftime') else (str(ts_val) if ts_val else '')
    up_val = r.get('updated_at')
    up_str = up_val.strftime('%m/%d/%Y %I:%M %p') if hasattr(up_val, 'strftime') else (str(up_val) if up_val else '')
    comp_val = r.get('completed_at')
    comp_str = comp_val.strftime('%m/%d/%Y %I:%M %p') if hasattr(comp_val, 'strftime') else (str(comp_val) if comp_val else '')
    return {
        'id': r.get('activity_id'),
        'activity_id': r.get('activity_id'),
        'parent_id': r.get('parent_id'),
        'parent_type': r.get('parent_type'),
        'type': r.get('activity_type') or 'Activity',
        'activity_type': r.get('activity_type') or 'Activity',
        'outcome': r.get('outcome') or '',
        'description': r.get('description') or 'Touchpoint logged.',
        'is_pinned': bool(r.get('is_pinned')),
        'follow_up_date': r.get('follow_up_date') or '',
        'follow_up_action': r.get('follow_up_action') or '',
        'task_status': r.get('task_status') or 'OPEN',
        'completed_at': comp_str,
        'created_by_user_id': r.get('created_by_user_id'),
        'created_by_name': r.get('created_by_name') or 'Humberto Dominguez',
        'updated_at': up_str,
        'edited_by_name': r.get('edited_by_name') or '',
        'revision_history': rev_hist,
        'timestamp': ts_str,
    }


@crm_api_bp.route('/api/v1/activities/<parent_type>/<int:parent_id>', methods=['GET'])
@login_required
def get_recent_activities(parent_type, parent_id):
    conn = get_db(current_app.config['DATABASE_URL'])
    try:
        with conn.cursor() as cur:
            _ensure_lead_notes_enterprise_columns(cur)
            ptype_lower = parent_type.lower()
            standing_brief = ''
            standing_brief_updated_at = ''
            standing_brief_updated_by = ''
            standing_brief_revisions = []
            company_name = ''
            umbrella_name = ''
            sister_count = 0
            next_action_date = ''
            lead_status = ''

            if ptype_lower in ('lead', 'leads'):
                ptype_canon = 'Lead'
                cur.execute('''
                    SELECT center_name, umbrella_name, notes, notes_updated_at, notes_updated_by,
                           notes_revision_history, owner_id, next_action_date, status
                    FROM "Leads" WHERE id = %s
                ''', (parent_id,))
                lead_row = cur.fetchone()
                if lead_row:
                    if getattr(current_user, 'role', '') == 'Sales' and lead_row.get('owner_id') != current_user.id:
                        return jsonify({'status': 'error', 'message': 'Access restricted to assigned leads.'}), 403
                    company_name = lead_row.get('center_name') or ''
                    umbrella_name = lead_row.get('umbrella_name') or ''
                    standing_brief = lead_row.get('notes') or ''
                    next_action_date = str(lead_row.get('next_action_date') or '')[:10]
                    lead_status = lead_row.get('status') or 'New'
                    nu_at = lead_row.get('notes_updated_at')
                    standing_brief_updated_at = nu_at.strftime('%m/%d/%Y %I:%M %p') if hasattr(nu_at, 'strftime') else (str(nu_at) if nu_at else '')
                    standing_brief_updated_by = lead_row.get('notes_updated_by') or ''
                    s_rev = lead_row.get('notes_revision_history')
                    if isinstance(s_rev, list):
                        standing_brief_revisions = s_rev
                    else:
                        try:
                            standing_brief_revisions = json.loads(s_rev) if s_rev else []
                        except Exception:
                            standing_brief_revisions = []
                    if umbrella_name:
                        cur.execute(
                            'SELECT COUNT(*) AS cnt FROM "Leads" WHERE umbrella_name = %s AND id != %s AND COALESCE(is_converted, FALSE) = FALSE;',
                            (umbrella_name, parent_id),
                        )
                        sc = cur.fetchone()
                        sister_count = (sc['cnt'] if isinstance(sc, dict) else sc[0]) if sc else 0
            elif ptype_lower in ('constructionbid', 'construction_bid', 'bid', 'gc_bid'):
                ptype_canon = 'ConstructionBid'
                cur.execute('SELECT project_name, notes FROM "ConstructionBids" WHERE id = %s', (parent_id,))
                b_row = cur.fetchone()
                if b_row:
                    company_name = b_row.get('project_name') or ''
                    standing_brief = b_row.get('notes') or ''
            else:
                ptype_canon = 'Account'
                cur.execute('SELECT company_name, umbrella_name, notes FROM "Customers" WHERE customer_id = %s', (parent_id,))
                c_row = cur.fetchone()
                if c_row:
                    company_name = c_row.get('company_name') or ''
                    umbrella_name = c_row.get('umbrella_name') or ''
                    standing_brief = c_row.get('notes') or ''

            cur.execute('''
                SELECT activity_id, parent_id, parent_type, activity_type, outcome, description,
                       COALESCE(is_pinned, FALSE) AS is_pinned, created_by_user_id, created_by_name,
                       updated_at, edited_by_name, COALESCE(revision_history, '[]'::jsonb) AS revision_history,
                       follow_up_date, follow_up_action, COALESCE(task_status, 'OPEN') AS task_status, completed_at, timestamp
                FROM "GlobalActivities"
                WHERE parent_type = %s AND parent_id = %s
                ORDER BY COALESCE(is_pinned, FALSE) DESC, timestamp DESC, activity_id DESC
                LIMIT 25
            ''', (ptype_canon, parent_id))
            rows = cur.fetchall()
            activities = [_serialize_activity_item(r) for r in rows]

            cur.execute('''
                SELECT COUNT(*) AS total_cnt,
                       COUNT(*) FILTER (WHERE COALESCE(is_pinned, FALSE) = TRUE) AS pin_cnt
                FROM "GlobalActivities"
                WHERE parent_type = %s AND parent_id = %s
            ''', (ptype_canon, parent_id))
            cnt_row = cur.fetchone()
            total_cnt = (cnt_row['total_cnt'] if isinstance(cnt_row, dict) else cnt_row[0]) if cnt_row else len(activities)
            pin_cnt = (cnt_row['pin_cnt'] if isinstance(cnt_row, dict) else cnt_row[1]) if cnt_row else 0

            return jsonify({
                'status': 'success',
                'parent_type': ptype_canon,
                'parent_id': parent_id,
                'company_name': company_name,
                'umbrella_name': umbrella_name,
                'sister_count': sister_count,
                'standing_brief': standing_brief,
                'standing_brief_updated_at': standing_brief_updated_at,
                'standing_brief_updated_by': standing_brief_updated_by,
                'standing_brief_revisions': standing_brief_revisions,
                'next_action_date': next_action_date,
                'lead_status': lead_status,
                'activity_count': total_cnt,
                'pinned_count': pin_cnt,
                'activities': activities,
            })
    except Exception as e:
        return jsonify({'status': 'error', 'message': str(e)}), 500
    finally:
        if conn: conn.close()


@crm_api_bp.route('/api/v1/leads/extract-note-intel', methods=['POST'])
@login_required
def api_extract_note_intel():
    """Live Zero-Double-Entry Smart Note Extractor preview endpoint."""
    data = request.get_json(silent=True) or {}
    note_text = (data.get('note') or data.get('description') or '').strip()
    extracted = extract_smart_lead_fields_from_note(note_text)
    return jsonify({'status': 'success', 'extracted': extracted})


@crm_api_bp.route('/api/v1/leads/<int:id>/standing-brief', methods=['PUT', 'PATCH', 'POST'])
@login_required
def api_lead_update_standing_brief(id):
    """Inline 1-click update for a Lead's Standing Facility Brief (Leads.notes) with revision history."""
    if not current_user.has_permission('leads', 'edit'):
        return log_and_abort_abac('leads', 'edit')
    data = request.get_json(silent=True) or {}
    new_brief = (data.get('standing_brief') if 'standing_brief' in data else data.get('notes') or '').strip()
    actor_name = getattr(current_user, 'full_name', None) or getattr(current_user, 'username', 'Operator')
    actor_id = getattr(current_user, 'id', None)

    conn = get_db(current_app.config['DATABASE_URL'])
    try:
        with conn.cursor() as cur:
            _ensure_lead_notes_enterprise_columns(cur)
            cur.execute('SELECT id, center_name, owner_id, status, next_action_date, notes, notes_revision_history FROM "Leads" WHERE id = %s', (id,))
            lead = cur.fetchone()
            if not lead:
                return jsonify({'status': 'error', 'message': 'Lead not found'}), 404
            if getattr(current_user, 'role', '') == 'Sales' and lead.get('owner_id') != current_user.id:
                return jsonify({'status': 'error', 'message': 'Access restricted: Sales representatives may only edit leads assigned to their profile.'}), 403

            old_brief = (lead.get('notes') or '').strip()
            rev_list = lead.get('notes_revision_history')
            if not isinstance(rev_list, list):
                try:
                    rev_list = json.loads(rev_list) if rev_list else []
                except Exception:
                    rev_list = []

            now_str = datetime.datetime.now(datetime.timezone.utc).strftime('%m/%d/%Y %I:%M %p')
            if old_brief != new_brief and old_brief:
                rev_list.append({
                    'version': len(rev_list) + 1,
                    'edited_at': now_str,
                    'edited_by': actor_name,
                    'old_text': old_brief,
                    'new_text': new_brief,
                })

            resolved_next_date = lead.get('next_action_date')
            if new_brief or data.get('next_action_date') or data.get('log_touchpoint'):
                resolved_next_date, _, _ = compute_mandatory_followup_date(
                    explicit_date=data.get('next_action_date'),
                    note_text=new_brief,
                    activity_type='NOTE',
                    outcome='',
                    status=lead.get('status') or 'New',
                    current_next_date=lead.get('next_action_date'),
                )

            cur.execute('''
                UPDATE "Leads"
                SET notes = %s,
                    next_action_date = %s,
                    notes_updated_at = CURRENT_TIMESTAMP,
                    notes_updated_by = %s,
                    notes_revision_history = %s::jsonb,
                    last_contacted_by = COALESCE(%s, last_contacted_by),
                    updated_at = CURRENT_TIMESTAMP
                WHERE id = %s
            ''', (new_brief or None, resolved_next_date, actor_name, json.dumps(rev_list), actor_name, id))

            log_security_event(
                event_category='DATA_MODIFICATION',
                event_action='LEAD_STANDING_BRIEF_UPDATED',
                severity='INFO',
                status_code=200,
                details={
                    'lead_id': id,
                    'company': lead.get('center_name'),
                    'edited_by': actor_name,
                    'edited_by_id': actor_id,
                    'old_brief': old_brief,
                    'new_brief': new_brief,
                }
            )
            conn.commit()
            try:
                from blueprints.operations import invalidate_operations_caches
                invalidate_operations_caches()
            except Exception:
                pass
            return jsonify({
                'status': 'success',
                'lead_id': id,
                'standing_brief': new_brief,
                'standing_brief_updated_at': now_str,
                'standing_brief_updated_by': actor_name,
                'standing_brief_revisions': rev_list,
                'notes_revision_history': rev_list,
            })
    except Exception as e:
        conn.rollback()
        return jsonify({'status': 'error', 'message': str(e)}), 500
    finally:
        if conn: conn.close()


@crm_api_bp.route('/api/v1/leads/<int:id>/standing-brief/restore', methods=['POST'])
@login_required
def api_lead_restore_standing_brief(id):
    """Restores a previous version of a Lead's Standing Facility Brief from notes_revision_history."""
    if not current_user.has_permission('leads', 'edit'):
        return log_and_abort_abac('leads', 'edit')
    data = request.get_json(silent=True) or {}
    target_version = data.get('version')
    actor_name = getattr(current_user, 'full_name', None) or getattr(current_user, 'username', 'Operator')

    conn = get_db(current_app.config['DATABASE_URL'])
    try:
        with conn.cursor() as cur:
            _ensure_lead_notes_enterprise_columns(cur)
            cur.execute('SELECT id, owner_id, notes, notes_revision_history FROM "Leads" WHERE id = %s', (id,))
            lead = cur.fetchone()
            if not lead:
                return jsonify({'status': 'error', 'message': 'Lead not found'}), 404
            if getattr(current_user, 'role', '') == 'Sales' and lead.get('owner_id') != current_user.id:
                return jsonify({'status': 'error', 'message': 'Access restricted to assigned leads.'}), 403

            rev_list = lead.get('notes_revision_history')
            if not isinstance(rev_list, list):
                try:
                    rev_list = json.loads(rev_list) if rev_list else []
                except Exception:
                    rev_list = []

            restored_text = None
            for rev in rev_list:
                if str(rev.get('version')) == str(target_version):
                    restored_text = rev.get('old_text')
                    break
            if restored_text is None and data.get('restore_text') is not None:
                restored_text = str(data.get('restore_text'))
            if restored_text is None:
                return jsonify({'status': 'error', 'message': 'Requested version not found in revision history.'}), 404

            old_brief = (lead.get('notes') or '').strip()
            now_str = datetime.datetime.now(datetime.timezone.utc).strftime('%m/%d/%Y %I:%M %p')
            rev_list.append({
                'version': len(rev_list) + 1,
                'edited_at': now_str,
                'edited_by': f"{actor_name} (Restored v{target_version})",
                'old_text': old_brief,
                'new_text': restored_text,
            })

            cur.execute('''
                UPDATE "Leads"
                SET notes = %s,
                    notes_updated_at = CURRENT_TIMESTAMP,
                    notes_updated_by = %s,
                    notes_revision_history = %s::jsonb,
                    updated_at = CURRENT_TIMESTAMP
                WHERE id = %s
            ''', (restored_text, actor_name, json.dumps(rev_list), id))
            conn.commit()
            try:
                from blueprints.operations import invalidate_operations_caches
                invalidate_operations_caches()
            except Exception:
                pass
            return jsonify({
                'status': 'success',
                'standing_brief': restored_text,
                'standing_brief_updated_at': now_str,
                'standing_brief_updated_by': actor_name,
                'standing_brief_revisions': rev_list,
                'notes_revision_history': rev_list,
            })
    except Exception as e:
        conn.rollback()
        return jsonify({'status': 'error', 'message': str(e)}), 500
    finally:
        if conn: conn.close()


@crm_api_bp.route('/api/v1/activities/quick-log', methods=['POST'])
@crm_api_bp.route('/api/v1/leads/<int:lead_id_param>/notes', methods=['POST'])
@login_required
def api_quick_log_activity(lead_id_param=None):
    data = request.get_json(silent=True) or {}
    parent_id = lead_id_param or data.get('parent_id')
    parent_type = 'Lead' if lead_id_param else data.get('parent_type', 'Lead')
    note_text = (data.get('note') or data.get('description') or '').strip()
    activity_type = data.get('activity_type') or ('Note' if lead_id_param else 'Phone Call')
    outcome_val = (data.get('outcome') or '').strip() or None
    is_pinned = bool(data.get('is_pinned'))
    share_umbrella = bool(data.get('share_umbrella'))
    auto_apply = data.get('auto_apply_extracted', True)

    if not parent_id or not note_text:
        return jsonify({'status': 'error', 'message': 'Missing parent ID or note'}), 400

    target_module = 'leads' if parent_type.lower() == 'lead' else 'accounts'
    if not current_user.has_permission(target_module, 'edit'):
        return log_and_abort_abac(target_module, 'edit')

    conn = get_db(current_app.config['DATABASE_URL'])
    try:
        with conn.cursor() as cur:
            _ensure_lead_notes_enterprise_columns(cur)
            ptype_lower = parent_type.lower()
            if ptype_lower == 'lead':
                ptype = 'Lead'
            elif ptype_lower in ('constructionbid', 'construction_bid', 'bid'):
                ptype = 'ConstructionBid'
            else:
                ptype = 'Account'

            actor_name = getattr(current_user, 'full_name', None) or getattr(current_user, 'username', 'Operator')
            actor_id = getattr(current_user, 'id', None)
            applied_extracted = {}
            shared_sister_count = 0
            resolved_next_date = None
            followup_action_val = (data.get('follow_up_action') or '').strip() or 'Follow-Up Call'
            task_status_val = 'OPEN'

            if ptype == 'Lead':
                cur.execute('SELECT * FROM "Leads" WHERE id = %s', (parent_id,))
                lead_row = cur.fetchone()
                if not lead_row:
                    return jsonify({'status': 'error', 'message': 'Lead not found'}), 404
                if getattr(current_user, 'role', '') == 'Sales' and lead_row.get('owner_id') != current_user.id:
                    return jsonify({'status': 'error', 'message': 'Access restricted: Sales representatives may only add notes to leads assigned to their profile.'}), 403

                extracted = extract_smart_lead_fields_from_note(note_text)
                resolved_next_date, auto_action, task_status_val = compute_mandatory_followup_date(
                    explicit_date=data.get('next_action_date'),
                    note_text=note_text,
                    activity_type=activity_type,
                    outcome=outcome_val,
                    status=data.get('status') or lead_row.get('status') or 'New',
                    current_next_date=lead_row.get('next_action_date'),
                )
                followup_action_val = (data.get('follow_up_action') or '').strip() or auto_action
                if resolved_next_date and not data.get('next_action_date') and extracted.get('next_action_date') == resolved_next_date:
                    applied_extracted['next_action_date'] = resolved_next_date

                if auto_apply and extracted:
                    set_clauses = []
                    set_params = []
                    if extracted.get('email') and not lead_row.get('email'):
                        set_clauses.append("email = %s")
                        set_params.append(extracted['email'])
                        applied_extracted['email'] = extracted['email']
                    if extracted.get('phone') and not lead_row.get('phone'):
                        set_clauses.append("phone = %s")
                        set_params.append(extracted['phone'])
                        applied_extracted['phone'] = extracted['phone']
                    if extracted.get('sqf') and not (lead_row.get('sqf') or 0):
                        set_clauses.append("sqf = %s")
                        set_params.append(extracted['sqf'])
                        applied_extracted['sqf'] = extracted['sqf']
                    if extracted.get('capacity') and not lead_row.get('capacity'):
                        set_clauses.append("capacity = %s")
                        set_params.append(extracted['capacity'])
                        applied_extracted['capacity'] = extracted['capacity']
                    if extracted.get('budget_range') and not lead_row.get('budget_range'):
                        set_clauses.append("budget_range = %s")
                        set_params.append(extracted['budget_range'])
                        applied_extracted['budget_range'] = extracted['budget_range']
                    if extracted.get('cleaning_delivery_model') and (not lead_row.get('cleaning_delivery_model') or lead_row.get('cleaning_delivery_model') == 'UNKNOWN'):
                        set_clauses.append("cleaning_delivery_model = %s")
                        set_params.append(extracted['cleaning_delivery_model'])
                        applied_extracted['cleaning_delivery_model'] = extracted['cleaning_delivery_model']
                    if set_clauses:
                        set_params.append(parent_id)
                        cur.execute(f'UPDATE "Leads" SET {", ".join(set_clauses)} WHERE id = %s', tuple(set_params))

                # Mark prior open tasks on this lead as COMPLETED/CLOSED
                cur.execute('''
                    UPDATE "GlobalActivities"
                    SET task_status = %s,
                        completed_at = COALESCE(completed_at, CURRENT_TIMESTAMP)
                    WHERE parent_type = 'Lead'
                      AND parent_id = %s
                      AND COALESCE(task_status, 'OPEN') = 'OPEN';
                ''', ('CLOSED' if task_status_val == 'CLOSED' else 'COMPLETED', parent_id))
            else:
                resolved_next_date = (data.get('next_action_date') or '').strip() or compute_next_business_day_iso(3)

            cur.execute('''
                INSERT INTO "GlobalActivities" (
                    parent_id, parent_type, activity_type, outcome, description,
                    is_pinned, created_by_user_id, created_by_name,
                    follow_up_date, follow_up_action, task_status, completed_at
                )
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                RETURNING activity_id, parent_id, parent_type, activity_type, outcome, description,
                          is_pinned, created_by_user_id, created_by_name, updated_at, edited_by_name,
                          revision_history, follow_up_date, follow_up_action, task_status, completed_at, timestamp
            ''', (
                parent_id, ptype, activity_type, outcome_val, note_text, is_pinned, actor_id, actor_name,
                resolved_next_date, followup_action_val, task_status_val,
                datetime.datetime.now(datetime.timezone.utc) if task_status_val == 'CLOSED' else None
            ))
            inserted_row = cur.fetchone()
            serialized_act = _serialize_activity_item(inserted_row) if inserted_row else None

            if ptype == 'Lead':
                cur.execute(
                    'UPDATE "Leads" SET next_action_date = %s, updated_at = CURRENT_TIMESTAMP, last_contacted_by = %s, owner_id = COALESCE(owner_id, %s) WHERE id = %s',
                    (resolved_next_date, actor_name, actor_id, parent_id),
                )
                if share_umbrella and lead_row.get('umbrella_name'):
                    umb = lead_row.get('umbrella_name')
                    src_name = lead_row.get('center_name') or f"LD-#{parent_id}"
                    shared_desc = f"[🏢 Shared from {src_name}] {note_text}"
                    cur.execute('''
                        INSERT INTO "GlobalActivities" (
                            parent_id, parent_type, activity_type, outcome, description,
                            is_pinned, created_by_user_id, created_by_name,
                            follow_up_date, follow_up_action, task_status
                        )
                        SELECT id, 'Lead', %s, %s, %s, %s, %s, %s, %s, %s, %s
                        FROM "Leads"
                        WHERE umbrella_name = %s AND id != %s AND COALESCE(is_converted, FALSE) = FALSE;
                    ''', (activity_type, outcome_val, shared_desc, is_pinned, actor_id, actor_name, resolved_next_date, followup_action_val, task_status_val, umb, parent_id))
                    shared_sister_count = cur.rowcount or 0
            elif ptype == 'ConstructionBid':
                cur.execute('UPDATE "ConstructionBids" SET updated_at = CURRENT_TIMESTAMP, last_contact_date = CURRENT_TIMESTAMP WHERE id = %s', (parent_id,))
            else:
                cur.execute('UPDATE "Customers" SET updated_at = CURRENT_TIMESTAMP WHERE customer_id = %s', (parent_id,))

            cur.execute('''
                SELECT COUNT(*) AS activity_count,
                       COUNT(*) FILTER (WHERE COALESCE(is_pinned, FALSE) = TRUE) AS pinned_count,
                       (ARRAY_AGG(CASE WHEN COALESCE(is_pinned, FALSE) THEN '📌 ' || description ELSE description END ORDER BY COALESCE(is_pinned, FALSE) DESC, timestamp DESC))[1] AS last_note
                FROM "GlobalActivities"
                WHERE parent_type = %s AND parent_id = %s
            ''', (ptype, parent_id))
            agg_row = cur.fetchone()
            act_count = (agg_row['activity_count'] if isinstance(agg_row, dict) else agg_row[0]) if agg_row else 1
            pin_count = (agg_row['pinned_count'] if isinstance(agg_row, dict) else agg_row[1]) if agg_row else (1 if is_pinned else 0)
            last_note_val = (agg_row['last_note'] if isinstance(agg_row, dict) else agg_row[2]) if agg_row else note_text

            conn.commit()
            try:
                from blueprints.operations import invalidate_operations_caches
                invalidate_operations_caches()
            except Exception:
                pass
            return jsonify({
                'status': 'success',
                'message': 'Touchpoint logged.',
                'activity': serialized_act,
                'next_action_date': resolved_next_date,
                'follow_up_action': followup_action_val,
                'task_status': task_status_val,
                'activity_count': act_count,
                'pinned_count': pin_count,
                'last_note': last_note_val,
                'applied_extracted': applied_extracted,
                'auto_updated_fields': applied_extracted,
                'shared_sister_count': shared_sister_count,
                'sister_broadcast_count': shared_sister_count,
            })
    except Exception as e:
        conn.rollback()
        return jsonify({'status': 'error', 'message': str(e)}), 500
    finally:
        if conn: conn.close()


@crm_api_bp.route('/api/v1/activities/<int:activity_id>', methods=['PUT', 'PATCH', 'DELETE'])
@login_required
def api_manage_single_activity(activity_id):
    """
    Enterprise Note Lifecycle Endpoint (BUG-159):
    - PUT / PATCH: Edit note text, action type, outcome, or pin/unpin with full revision_history JSONB & SecurityAuditLogs.
    - DELETE: Executive/Admin/Manager note removal with audit trail.
    """
    conn = get_db(current_app.config['DATABASE_URL'])
    try:
        with conn.cursor() as cur:
            _ensure_lead_notes_enterprise_columns(cur)
            cur.execute('''
                SELECT activity_id, parent_id, parent_type, activity_type, outcome, description,
                       COALESCE(is_pinned, FALSE) AS is_pinned, created_by_user_id, created_by_name,
                       updated_at, edited_by_name, COALESCE(revision_history, '[]'::jsonb) AS revision_history, timestamp
                FROM "GlobalActivities"
                WHERE activity_id = %s
            ''', (activity_id,))
            act = cur.fetchone()
            if not act:
                return jsonify({'status': 'error', 'message': 'Note / activity not found'}), 404

            ptype = act.get('parent_type') or 'Lead'
            pid = act.get('parent_id')
            target_module = 'leads' if ptype == 'Lead' else 'accounts'
            actor_name = getattr(current_user, 'full_name', None) or getattr(current_user, 'username', 'Operator')
            actor_id = getattr(current_user, 'id', None)

            if ptype == 'Lead' and getattr(current_user, 'role', '') == 'Sales':
                cur.execute('SELECT owner_id FROM "Leads" WHERE id = %s', (pid,))
                l_row = cur.fetchone()
                if not l_row or l_row.get('owner_id') != current_user.id:
                    return jsonify({'status': 'error', 'message': 'Access restricted: Sales representatives may only modify notes on leads assigned to their profile.'}), 403

            if request.method == 'DELETE':
                if getattr(current_user, 'role', '') == 'Sales':
                    return jsonify({'status': 'error', 'message': 'Deleting historical call and activity notes is restricted for Sales personnel.'}), 403
                if not current_user.has_permission(target_module, 'edit'):
                    return log_and_abort_abac(target_module, 'edit')

                cur.execute('DELETE FROM "GlobalActivities" WHERE activity_id = %s', (activity_id,))

                act_count = 0
                pin_count = 0
                last_note_val = ''
                standing_brief_val = ''

                if pid:
                    cur.execute('''
                        SELECT COUNT(*) AS activity_count,
                               COUNT(*) FILTER (WHERE COALESCE(is_pinned, FALSE) = TRUE) AS pinned_count,
                               (ARRAY_AGG(CASE WHEN COALESCE(is_pinned, FALSE) THEN '📌 ' || description ELSE description END ORDER BY COALESCE(is_pinned, FALSE) DESC, timestamp DESC, activity_id DESC))[1] AS last_note,
                               (ARRAY_AGG(description ORDER BY COALESCE(is_pinned, FALSE) DESC, timestamp DESC, activity_id DESC) FILTER (
                                   WHERE COALESCE(activity_type, '') NOT IN ('STAGE_CHANGE', 'CLEANING_SETUP_UPDATED', 'OWNER_ASSIGNED', 'LEAD_CREATED')
                               ))[1] AS latest_user_note
                        FROM "GlobalActivities"
                        WHERE parent_type = %s AND parent_id = %s
                    ''', (ptype, pid))
                    agg_row = cur.fetchone()
                    if agg_row:
                        act_count = (agg_row['activity_count'] if isinstance(agg_row, dict) else agg_row[0]) or 0
                        pin_count = (agg_row['pinned_count'] if isinstance(agg_row, dict) else agg_row[1]) or 0
                        last_note_val = (agg_row['last_note'] if isinstance(agg_row, dict) else agg_row[2]) or ''
                        latest_user_note = (agg_row['latest_user_note'] if isinstance(agg_row, dict) else agg_row[3]) or None
                    else:
                        latest_user_note = None

                    if ptype == 'Lead':
                        cur.execute('SELECT notes FROM "Leads" WHERE id = %s', (pid,))
                        l_notes_row = cur.fetchone()
                        curr_brief = ((l_notes_row['notes'] if isinstance(l_notes_row, dict) else l_notes_row[0]) if l_notes_row else '') or ''
                        old_desc_clean = (act.get('description') or '').strip()
                        if curr_brief.strip() and curr_brief.strip() == old_desc_clean:
                            cur.execute('UPDATE "Leads" SET notes = %s, updated_at = CURRENT_TIMESTAMP WHERE id = %s', (latest_user_note, pid))
                            standing_brief_val = latest_user_note or ''
                        else:
                            standing_brief_val = curr_brief
                        if not last_note_val and standing_brief_val:
                            last_note_val = standing_brief_val

                log_security_event(
                    event_category='DATA_LIFECYCLE',
                    event_action='ACTIVITY_NOTE_DELETED',
                    severity='WARNING',
                    status_code=200,
                    details={
                        'activity_id': activity_id,
                        'parent_type': ptype,
                        'parent_id': pid,
                        'deleted_by': actor_name,
                        'old_description': act.get('description'),
                    }
                )
                conn.commit()
                try:
                    from blueprints.operations import invalidate_operations_caches
                    invalidate_operations_caches()
                except Exception:
                    pass
                return jsonify({
                    'status': 'success',
                    'deleted_activity_id': activity_id,
                    'parent_id': pid,
                    'parent_type': ptype,
                    'activity_count': act_count,
                    'pinned_count': pin_count,
                    'last_note': last_note_val,
                    'standing_brief': standing_brief_val,
                })

            # PUT or PATCH
            if not current_user.has_permission(target_module, 'edit'):
                return log_and_abort_abac(target_module, 'edit')

            data = request.get_json(silent=True) or {}
            old_desc = (act.get('description') or '').strip()
            new_desc = (data.get('description') if 'description' in data else (data.get('note') if 'note' in data else old_desc)).strip()
            if not new_desc:
                return jsonify({'status': 'error', 'message': 'Note text cannot be empty.'}), 400

            new_type = (data.get('activity_type') or act.get('activity_type') or 'Note').strip()
            new_outcome = (data.get('outcome') if 'outcome' in data else (act.get('outcome') or '')).strip() or None
            if data.get('toggle_pin'):
                new_pinned = not bool(act.get('is_pinned'))
            elif 'is_pinned' in data:
                new_pinned = bool(data.get('is_pinned'))
            else:
                new_pinned = bool(act.get('is_pinned'))

            rev_list = act.get('revision_history')
            if not isinstance(rev_list, list):
                try:
                    rev_list = json.loads(rev_list) if rev_list else []
                except Exception:
                    rev_list = []

            text_changed = (new_desc != old_desc) or (new_outcome != (act.get('outcome') or None)) or (new_type != (act.get('activity_type') or 'Note'))
            now_str = datetime.datetime.now(datetime.timezone.utc).strftime('%m/%d/%Y %I:%M %p')
            if text_changed:
                rev_list.append({
                    'version': len(rev_list) + 1,
                    'edited_at': now_str,
                    'edited_by': actor_name,
                    'old_text': old_desc,
                    'new_text': new_desc,
                    'old_type': act.get('activity_type'),
                    'new_type': new_type,
                    'old_outcome': act.get('outcome') or '',
                    'new_outcome': new_outcome or '',
                })

            cur.execute('''
                UPDATE "GlobalActivities"
                SET description = %s,
                    activity_type = %s,
                    outcome = %s,
                    is_pinned = %s,
                    updated_at = CASE WHEN %s THEN CURRENT_TIMESTAMP ELSE updated_at END,
                    edited_by_name = CASE WHEN %s THEN %s ELSE edited_by_name END,
                    revision_history = %s::jsonb
                WHERE activity_id = %s
                RETURNING activity_id, parent_id, parent_type, activity_type, outcome, description,
                          is_pinned, created_by_user_id, created_by_name, updated_at, edited_by_name,
                          revision_history, follow_up_date, follow_up_action, task_status, completed_at, timestamp
            ''', (new_desc, new_type, new_outcome, new_pinned, text_changed, text_changed, actor_name, json.dumps(rev_list), activity_id))
            updated_row = cur.fetchone()

            log_security_event(
                event_category='DATA_MODIFICATION',
                event_action='ACTIVITY_NOTE_EDITED' if text_changed else 'ACTIVITY_NOTE_PIN_TOGGLED',
                severity='INFO',
                status_code=200,
                details={
                    'activity_id': activity_id,
                    'parent_type': ptype,
                    'parent_id': pid,
                    'edited_by': actor_name,
                    'is_pinned': new_pinned,
                    'old_text': old_desc,
                    'new_text': new_desc,
                }
            )
            conn.commit()
            try:
                from blueprints.operations import invalidate_operations_caches
                invalidate_operations_caches()
            except Exception:
                pass
            return jsonify({
                'status': 'success',
                'activity': _serialize_activity_item(updated_row),
            })
    except Exception as e:
        conn.rollback()
        return jsonify({'status': 'error', 'message': str(e)}), 500
    finally:
        if conn: conn.close()


@crm_api_bp.route('/api/v1/activities/<int:activity_id>/complete-task', methods=['POST'])
@login_required
def api_complete_or_reschedule_activity_task(activity_id):
    """
    1-Click Task Lifecycle Endpoint (BUG-165):
    Marks a follow-up task on GlobalActivities as COMPLETED (or reschedules it to a new business date)
    and synchronizes Leads.next_action_date so open leads always maintain a valid follow-up date.
    """
    conn = get_db(current_app.config['DATABASE_URL'])
    try:
        with conn.cursor() as cur:
            _ensure_lead_notes_enterprise_columns(cur)
            cur.execute('''
                SELECT activity_id, parent_id, parent_type, activity_type, outcome, description,
                       follow_up_date, follow_up_action, COALESCE(task_status, 'OPEN') AS task_status
                FROM "GlobalActivities"
                WHERE activity_id = %s
            ''', (activity_id,))
            act = cur.fetchone()
            if not act:
                return jsonify({'status': 'error', 'message': 'Task / note not found'}), 404

            ptype = act.get('parent_type') or 'Lead'
            pid = act.get('parent_id')
            target_module = 'leads' if ptype == 'Lead' else 'accounts'
            if not current_user.has_permission(target_module, 'edit'):
                return log_and_abort_abac(target_module, 'edit')

            if ptype == 'Lead' and getattr(current_user, 'role', '') == 'Sales':
                cur.execute('SELECT owner_id FROM "Leads" WHERE id = %s', (pid,))
                l_row = cur.fetchone()
                if not l_row or l_row.get('owner_id') != current_user.id:
                    return jsonify({'status': 'error', 'message': 'Access restricted to assigned leads.'}), 403

            data = request.get_json(silent=True) or {}
            reschedule_days = data.get('reschedule_days')
            explicit_next_date = (data.get('next_action_date') or '').strip()
            new_status = 'COMPLETED'
            next_date = None

            if reschedule_days is not None:
                next_date = compute_next_business_day_iso(int(reschedule_days))
                new_status = 'OPEN'
            elif explicit_next_date:
                next_date = explicit_next_date[:10]
                new_status = str(data.get('task_status') or 'COMPLETED').upper()
            elif ptype == 'Lead' and pid:
                cur.execute('SELECT status, next_action_date FROM "Leads" WHERE id = %s', (pid,))
                l_info = cur.fetchone()
                l_status = (l_info.get('status') if l_info else 'New') or 'New'
                if l_status not in ('Not Interested', 'Unsubscribed', 'Do Not Call (DNC)', 'ARCHIVED'):
                    next_date = compute_next_business_day_iso(3)

            cur.execute('''
                UPDATE "GlobalActivities"
                SET task_status = %s,
                    follow_up_date = COALESCE(%s, follow_up_date),
                    completed_at = CASE WHEN %s IN ('COMPLETED', 'CLOSED') THEN CURRENT_TIMESTAMP ELSE NULL END
                WHERE activity_id = %s
                RETURNING activity_id, parent_id, parent_type, activity_type, outcome, description,
                          is_pinned, created_by_user_id, created_by_name, updated_at, edited_by_name,
                          revision_history, follow_up_date, follow_up_action, task_status, completed_at, timestamp
            ''', (new_status, next_date, new_status, activity_id))
            updated_row = cur.fetchone()

            if ptype == 'Lead' and pid and next_date:
                cur.execute(
                    'UPDATE "Leads" SET next_action_date = %s, updated_at = CURRENT_TIMESTAMP WHERE id = %s',
                    (next_date, pid),
                )

            conn.commit()
            try:
                from blueprints.operations import invalidate_operations_caches
                invalidate_operations_caches()
            except Exception:
                pass
            return jsonify({
                'status': 'success',
                'activity': _serialize_activity_item(updated_row),
                'next_action_date': next_date,
                'task_status': new_status,
            })
    except Exception as e:
        conn.rollback()
        return jsonify({'status': 'error', 'message': str(e)}), 500
    finally:
        if conn: conn.close()


@crm_api_bp.route('/api/v1/activities/<int:activity_id>/restore', methods=['POST'])
@login_required
def api_restore_activity_version(activity_id):
    """Restores a previous version of an edited GlobalActivities note in 1 click."""
    conn = get_db(current_app.config['DATABASE_URL'])
    try:
        with conn.cursor() as cur:
            _ensure_lead_notes_enterprise_columns(cur)
            cur.execute('''
                SELECT activity_id, parent_id, parent_type, activity_type, outcome, description,
                       COALESCE(is_pinned, FALSE) AS is_pinned, created_by_user_id, created_by_name,
                       updated_at, edited_by_name, COALESCE(revision_history, '[]'::jsonb) AS revision_history, timestamp
                FROM "GlobalActivities"
                WHERE activity_id = %s
            ''', (activity_id,))
            act = cur.fetchone()
            if not act:
                return jsonify({'status': 'error', 'message': 'Note not found'}), 404

            ptype = act.get('parent_type') or 'Lead'
            pid = act.get('parent_id')
            target_module = 'leads' if ptype == 'Lead' else 'accounts'
            if not current_user.has_permission(target_module, 'edit'):
                return log_and_abort_abac(target_module, 'edit')

            if ptype == 'Lead' and getattr(current_user, 'role', '') == 'Sales':
                cur.execute('SELECT owner_id FROM "Leads" WHERE id = %s', (pid,))
                l_row = cur.fetchone()
                if not l_row or l_row.get('owner_id') != current_user.id:
                    return jsonify({'status': 'error', 'message': 'Access restricted to assigned leads.'}), 403

            data = request.get_json(silent=True) or {}
            target_version = data.get('version')
            actor_name = getattr(current_user, 'full_name', None) or getattr(current_user, 'username', 'Operator')

            rev_list = act.get('revision_history')
            if not isinstance(rev_list, list):
                try:
                    rev_list = json.loads(rev_list) if rev_list else []
                except Exception:
                    rev_list = []

            restored_text = None
            for rev in rev_list:
                if str(rev.get('version')) == str(target_version):
                    restored_text = rev.get('old_text')
                    break
            if restored_text is None and data.get('restore_text') is not None:
                restored_text = str(data.get('restore_text'))
            if not restored_text:
                return jsonify({'status': 'error', 'message': 'Requested version not found in revision history.'}), 404

            old_desc = (act.get('description') or '').strip()
            now_str = datetime.datetime.now(datetime.timezone.utc).strftime('%m/%d/%Y %I:%M %p')
            rev_list.append({
                'version': len(rev_list) + 1,
                'edited_at': now_str,
                'edited_by': f"{actor_name} (Restored v{target_version})",
                'old_text': old_desc,
                'new_text': restored_text,
            })

            cur.execute('''
                UPDATE "GlobalActivities"
                SET description = %s,
                    updated_at = CURRENT_TIMESTAMP,
                    edited_by_name = %s,
                    revision_history = %s::jsonb
                WHERE activity_id = %s
                RETURNING activity_id, parent_id, parent_type, activity_type, outcome, description,
                          is_pinned, created_by_user_id, created_by_name, updated_at, edited_by_name,
                          revision_history, timestamp
            ''', (restored_text, actor_name, json.dumps(rev_list), activity_id))
            updated_row = cur.fetchone()
            conn.commit()
            try:
                from blueprints.operations import invalidate_operations_caches
                invalidate_operations_caches()
            except Exception:
                pass
            return jsonify({
                'status': 'success',
                'activity': _serialize_activity_item(updated_row),
            })
    except Exception as e:
        conn.rollback()
        return jsonify({'status': 'error', 'message': str(e)}), 500
    finally:
        if conn: conn.close()


@crm_api_bp.route('/api/v1/activities', methods=['POST'])
@login_required
def api_activities():
    data = request.json or {}
    p_id, p_type, a_type, desc = data.get('parent_id'), data.get('parent_type'), data.get('activity_type'), data.get('description', '')
    outcome_val = (data.get('outcome') or '').strip() or None
    is_pinned = bool(data.get('is_pinned'))
    actor_name = getattr(current_user, 'full_name', None) or getattr(current_user, 'username', 'Operator')
    actor_id = getattr(current_user, 'id', None)
    
    conn = get_db(current_app.config['DATABASE_URL'])
    try:
        with conn.cursor() as cur:
            _ensure_lead_notes_enterprise_columns(cur)
            cur.execute('''
                INSERT INTO "GlobalActivities" (
                    parent_id, parent_type, activity_type, outcome, description,
                    is_pinned, created_by_user_id, created_by_name
                )
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
            ''', (p_id, p_type, a_type, outcome_val, desc, is_pinned, actor_id, actor_name))
            if str(p_type or '').lower() == 'lead' and p_id:
                cur.execute(
                    'UPDATE "Leads" SET updated_at = CURRENT_TIMESTAMP, last_contacted_by = %s, owner_id = COALESCE(owner_id, %s) WHERE id = %s',
                    (actor_name, actor_id, p_id),
                )
            conn.commit()
            try:
                from blueprints.operations import invalidate_operations_caches
                invalidate_operations_caches()
            except Exception:
                pass
            return jsonify({'status': 'success', 'updates_applied': []})
    except Exception as e:
        return jsonify({'status': 'error', 'message': str(e)}), 500
    finally:
        if conn: conn.close()


# --- Lead Ingestion & Scraper Sync ---

@crm_api_bp.route('/api/v1/trigger-lead-sync')
def trigger_lead_sync_endpoint():
    from psycopg2.extras import execute_values
    seed_path = os.path.join(os.path.dirname(__file__), '..', 'scripts', 'seed_data.json')
    if not os.path.exists(seed_path):
        return jsonify({'error': 'seed_data.json not found'}), 404
        
    conn = get_db(current_app.config['DATABASE_URL'])
    try:
        with conn.cursor() as cur:
            with open(seed_path, 'r') as sf:
                sdata = json.load(sf)
                leads = sdata.get('leads', [])
                
                values = []
                for l in leads:
                    if l.get('id') == 44518 or 'DFW6' in str(l.get('center_name', '')):
                        continue
                    p_clean = clean_phone(l.get('phone')) or l.get('phone')
                    e_clean = clean_email(l.get('email')) or l.get('email')
                    z_clean = clean_zip(l.get('zipcode')) or l.get('zipcode')
                    c_clean = clean_city(l.get('city')) or l.get('city')
                    values.append((
                        l.get('id'), l.get('center_name'), l.get('lead_source'), l.get('status'), p_clean, e_clean, l.get('address'), c_clean, l.get('state'), z_clean,
                        l.get('sqf'), l.get('capacity'), l.get('estimated_annual_value'), l.get('priority_level'), l.get('facility_type'), l.get('decision_maker'),
                        l.get('job_title'), l.get('traffic_cycle'), l.get('service_interest'), l.get('next_action_date'), l.get('is_dnc', False), l.get('is_converted', False), l.get('input_date')
                    ))
                
                query = '''
                    INSERT INTO "Leads" (
                        id, center_name, lead_source, status, phone, email, address, city, state, zipcode,
                        sqf, capacity, estimated_annual_value, priority_level, facility_type, decision_maker,
                        job_title, traffic_cycle, service_interest, next_action_date, is_dnc, is_converted, input_date
                    ) VALUES %s
                    ON CONFLICT (id) DO UPDATE SET
                        center_name = EXCLUDED.center_name,
                        lead_source = EXCLUDED.lead_source,
                        status = EXCLUDED.status,
                        phone = EXCLUDED.phone,
                        email = EXCLUDED.email,
                        sqf = EXCLUDED.sqf,
                        capacity = EXCLUDED.capacity,
                        estimated_annual_value = EXCLUDED.estimated_annual_value,
                        is_dnc = EXCLUDED.is_dnc,
                        is_converted = EXCLUDED.is_converted;
                '''
                
                execute_values(cur, query, values, page_size=1000)
                conn.commit()
                
                cur.execute('SELECT COUNT(*) AS cnt FROM "Leads";')
                final_count = _row_val(cur.fetchone(), 'cnt', 0, 0)
                
        return jsonify({
            'status': 'SUCCESS',
            'leads_processed': len(values),
            'final_db_lead_count': final_count
        })
    except Exception as e:
        conn.rollback()
        return jsonify({'error': str(e)}), 500
    finally:
        if conn: conn.close()


# --- Knowledge Base Hybrid Search ---

@crm_api_bp.route('/api/v1/kb/search', methods=['GET', 'POST'])
def hybrid_kb_search():
    q = request.args.get('q') or (request.json.get('q') if request.is_json and request.json else '')
    if not q or not q.strip():
        return jsonify({'error': 'Query parameter q is required.'}), 400

    query_str = q.strip()
    embed_vec = calculate_query_embedding(query_str)
    embed_str = f"[{','.join(map(str, embed_vec))}]"
    
    conn = get_db(current_app.config['DATABASE_URL'])
    try:
        with conn.cursor() as cur:
            try:
                cur.execute("""
                    WITH vector_matches AS (
                        SELECT id, RANK() OVER (ORDER BY embedding <=> %s::vector) AS v_rank
                        FROM "SigmaKnowledgeScars"
                        WHERE embedding IS NOT NULL
                        ORDER BY embedding <=> %s::vector LIMIT 10
                    ),
                    lexical_matches AS (
                        SELECT id, RANK() OVER (ORDER BY ts_rank(search_vector, plainto_tsquery('english', %s)) DESC) AS l_rank
                        FROM "SigmaKnowledgeScars"
                        WHERE search_vector @@ plainto_tsquery('english', %s)
                        LIMIT 10
                    )
                    SELECT 
                        s.id,
                        s.description,
                        s.category,
                        s.status,
                        s.impact_level,
                        s.root_cause,
                        s.implemented_fix,
                        s.preventative_rule,
                        COALESCE(1.0 / (60 + v.v_rank), 0.0) + COALESCE(1.0 / (60 + l.l_rank), 0.0) AS rrf_score
                    FROM "SigmaKnowledgeScars" s
                    LEFT JOIN vector_matches v ON s.id = v.id
                    LEFT JOIN lexical_matches l ON s.id = l.id
                    WHERE v.id IS NOT NULL OR l.id IS NOT NULL
                    ORDER BY rrf_score DESC LIMIT 5;
                """, (embed_str, embed_str, query_str, query_str))
                rows = cur.fetchall()
            except Exception:
                conn.rollback()
                cur.execute("""
                    SELECT 
                        s.id,
                        s.description,
                        s.category,
                        s.status,
                        s.impact_level,
                        s.root_cause,
                        s.implemented_fix,
                        s.preventative_rule,
                        ts_rank(search_vector, plainto_tsquery('english', %s)) AS rrf_score
                    FROM "SigmaKnowledgeScars" s
                    WHERE search_vector @@ plainto_tsquery('english', %s)
                       OR description ILIKE %s
                    ORDER BY rrf_score DESC, s.id DESC LIMIT 5;
                """, (query_str, query_str, f"%{query_str}%"))
                rows = cur.fetchall()
            results = []
            for r in rows:
                results.append({
                    'id': _row_val(r, 'id', 0),
                    'description': _row_val(r, 'description', 1),
                    'category': _row_val(r, 'category', 2),
                    'status': _row_val(r, 'status', 3),
                    'impact_level': _row_val(r, 'impact_level', 4),
                    'root_cause': _row_val(r, 'root_cause', 5),
                    'implemented_fix': _row_val(r, 'implemented_fix', 6),
                    'preventative_rule': _row_val(r, 'preventative_rule', 7),
                    'rrf_score': round(float(_row_val(r, 'rrf_score', 8, 0.0) or 0.0), 6)
                })

        return jsonify({
            'status': 'SUCCESS',
            'query': query_str,
            'results_count': len(results),
            'results': results
        })
    except Exception as e:
        return jsonify({'error': str(e)}), 500
    finally:
        if conn: conn.close()


@crm_api_bp.route('/api/v1/kb/preflight', methods=['GET', 'POST'])
def api_kb_preflight():
    """
    Automated Pre-Flight Memory Gate & Risk Audit.
    Evaluates incoming directive against SigmaKnowledgeScars to mandate
    preventative rules before execution begins.
    """
    q = request.args.get('q') or (request.json.get('q') if request.is_json and request.json else '')
    if not q or not q.strip():
        return jsonify({'error': 'Query parameter q or directive is required.'}), 400

    query_str = q.strip()
    embed_vec = calculate_query_embedding(query_str)
    embed_str = f"[{','.join(map(str, embed_vec))}]"
    
    conn = get_db(current_app.config['DATABASE_URL'])
    try:
        with conn.cursor() as cur:
            try:
                cur.execute("""
                    WITH vector_matches AS (
                        SELECT id, RANK() OVER (ORDER BY embedding <=> %s::vector) AS v_rank
                        FROM "SigmaKnowledgeScars"
                        WHERE embedding IS NOT NULL
                        ORDER BY embedding <=> %s::vector LIMIT 10
                    ),
                    lexical_matches AS (
                        SELECT id, RANK() OVER (ORDER BY ts_rank(search_vector, plainto_tsquery('english', %s)) DESC) AS l_rank
                        FROM "SigmaKnowledgeScars"
                        WHERE search_vector @@ plainto_tsquery('english', %s)
                        LIMIT 10
                    )
                    SELECT 
                        s.id,
                        s.description,
                        s.category,
                        s.status,
                        s.impact_level,
                        s.root_cause,
                        s.implemented_fix,
                        s.preventative_rule,
                        COALESCE(1.0 / (60 + v.v_rank), 0.0) + COALESCE(1.0 / (60 + l.l_rank), 0.0) AS rrf_score
                    FROM "SigmaKnowledgeScars" s
                    LEFT JOIN vector_matches v ON s.id = v.id
                    LEFT JOIN lexical_matches l ON s.id = l.id
                    WHERE v.id IS NOT NULL OR l.id IS NOT NULL
                    ORDER BY rrf_score DESC LIMIT 5;
                """, (embed_str, embed_str, query_str, query_str))
                rows = cur.fetchall()
            except Exception:
                conn.rollback()
                cur.execute("""
                    SELECT 
                        s.id,
                        s.description,
                        s.category,
                        s.status,
                        s.impact_level,
                        s.root_cause,
                        s.implemented_fix,
                        s.preventative_rule,
                        ts_rank(search_vector, plainto_tsquery('english', %s)) AS rrf_score
                    FROM "SigmaKnowledgeScars" s
                    WHERE search_vector @@ plainto_tsquery('english', %s)
                    ORDER BY rrf_score DESC LIMIT 5;
                """, (query_str, query_str))
                rows = cur.fetchall()
            scars = []
            max_impact = 1
            guardrails = []

            for r in rows:
                impact = _row_val(r, 'impact_level', 4) or 1
                if impact > max_impact:
                    max_impact = impact
                rule = (_row_val(r, 'preventative_rule', 7) or "").strip()
                if rule and rule not in guardrails:
                    guardrails.append(rule)

                scars.append({
                    'id': _row_val(r, 'id', 0),
                    'description': _row_val(r, 'description', 1),
                    'category': _row_val(r, 'category', 2),
                    'status': _row_val(r, 'status', 3),
                    'impact_level': impact,
                    'root_cause': _row_val(r, 'root_cause', 5),
                    'implemented_fix': _row_val(r, 'implemented_fix', 6),
                    'preventative_rule': _row_val(r, 'preventative_rule', 7),
                    'rrf_score': round(float(_row_val(r, 'rrf_score', 8, 0.0) or 0.0), 6)
                })

        risk_map = {1: "LOW", 2: "MEDIUM", 3: "HIGH", 4: "CRITICAL"}
        risk_level = risk_map.get(max_impact, "MEDIUM") if scars else "LOW"

        return jsonify({
            'status': 'GUARDRAILS_MANDATED' if scars else 'AUDIT_CLEARED',
            'directive': query_str,
            'risk_level': risk_level,
            'relevant_scars_count': len(scars),
            'scars': scars,
            'mandatory_guardrails': guardrails
        })
    except Exception as e:
        return jsonify({'error': str(e)}), 500
    finally:
        if conn: conn.close()


@crm_api_bp.route('/api/v1/neural/sync', methods=['POST'])
@login_required
def api_neural_sync():
    """
    Managed asynchronous neural persistence sync endpoint.
    Runs sigma_sync in the background task worker pool.
    """
    from core.services.task_queue import task_queue
    import subprocess

    def run_sync_worker():
        res = subprocess.run(["python3", "scripts/sigma_sync.py"], capture_output=True, text=True, timeout=180)
        return {
            "returncode": res.returncode,
            "success": res.returncode == 0,
            "summary": "Neural persistence sync completed successfully." if res.returncode == 0 else res.stderr[-300:]
        }

    task_id = task_queue.enqueue(run_sync_worker, name="neural_persistence_sync")
    return jsonify({
        "status": "QUEUED",
        "task_id": task_id,
        "message": "Neural persistence sync enqueued into managed background task queue."
    }), 202


# --- Duplicate Lead Management ---


@crm_api_bp.route('/api/v1/leads/duplicates/compare', methods=['GET'])
@login_required
def api_compare_duplicates():
    group_id = request.args.get('group_id')
    lead_id = request.args.get('lead_id')
    
    conn = get_db(current_app.config['DATABASE_URL'])
    try:
        with conn.cursor() as cur:
            if group_id:
                cur.execute('SELECT * FROM "Leads" WHERE duplicate_group_id = %s ORDER BY id ASC;', (group_id,))
            elif lead_id:
                cur.execute('SELECT duplicate_group_id FROM "Leads" WHERE id = %s;', (lead_id,))
                row = cur.fetchone()
                dup_gid = _row_val(row, 'duplicate_group_id', 0)
                if not dup_gid:
                    return jsonify({'status': 'error', 'message': 'Lead is not part of a duplicate group'}), 404
                cur.execute('SELECT * FROM "Leads" WHERE duplicate_group_id = %s ORDER BY id ASC;', (dup_gid,))
            else:
                return jsonify({'status': 'error', 'message': 'group_id or lead_id required'}), 400
            
            rows = cur.fetchall()
            colnames = [desc[0] for desc in cur.description]
            leads_list = []
            for r in rows:
                row_dict = dict(r) if isinstance(r, dict) else dict(zip(colnames, r))
                for k, v in row_dict.items():
                    if isinstance(v, (datetime.date, datetime.datetime)):
                        row_dict[k] = v.isoformat()
                    elif hasattr(v, '__str__') and 'Decimal' in str(type(v)):
                        row_dict[k] = float(v)
                leads_list.append(row_dict)
            return jsonify({'status': 'success', 'leads': leads_list})
    except Exception as e:
        return jsonify({'status': 'error', 'message': str(e)}), 500
    finally:
        if conn: conn.close()


@crm_api_bp.route('/api/v1/leads/duplicates/merge', methods=['POST'])
@login_required
def api_merge_duplicates():
    data = request.get_json() or {}
    primary_id = data.get('primary_id')
    secondary_id = data.get('secondary_id')
    
    if not primary_id or not secondary_id or primary_id == secondary_id:
        return jsonify({'status': 'error', 'message': 'Valid primary_id and secondary_id required'}), 400
        
    conn = get_db(current_app.config['DATABASE_URL'])
    try:
        with conn.cursor() as cur:
            cur.execute('UPDATE "GlobalActivities" SET parent_id = %s WHERE parent_id = %s AND parent_type = %s;', (primary_id, secondary_id, 'Lead'))
            cur.execute('UPDATE "Contacts" SET lead_id = %s WHERE lead_id = %s;', (primary_id, secondary_id))
            cur.execute('UPDATE "LeadStageHistory" SET lead_id = %s WHERE lead_id = %s;', (primary_id, secondary_id))
            cur.execute('DELETE FROM "PendingOutbox" WHERE recipient_id IN (SELECT id FROM "CampaignRecipients" WHERE lead_id = %s);', (secondary_id,))
            cur.execute('DELETE FROM "CampaignRecipients" WHERE lead_id = %s;', (secondary_id,))
            
            cur.execute('SELECT * FROM "Leads" WHERE id = %s;', (secondary_id,))
            sec_row = cur.fetchone()
            cur.execute('SELECT * FROM "Leads" WHERE id = %s;', (primary_id,))
            pri_row = cur.fetchone()
            
            if pri_row and sec_row:
                colnames = [desc[0] for desc in cur.description]
                pri = dict(pri_row) if isinstance(pri_row, dict) else dict(zip(colnames, pri_row))
                sec = dict(sec_row) if isinstance(sec_row, dict) else dict(zip(colnames, sec_row))
                
                updates = {}
                for field in ['phone', 'email', 'decision_maker', 'job_title', 'sqf', 'capacity', 'estimated_annual_value', 'lead_source']:
                    if field in pri and field in sec:
                        if not pri[field] and sec[field]:
                            updates[field] = sec[field]
                if updates:
                    set_clause = ", ".join([f"{k} = %s" for k in updates.keys()])
                    cur.execute(f'UPDATE "Leads" SET {set_clause} WHERE id = %s;', list(updates.values()) + [primary_id])
            
            cur.execute('DELETE FROM "Leads" WHERE id = %s;', (secondary_id,))
            
            if pri_row:
                pri_dict = dict(pri_row) if isinstance(pri_row, dict) else dict(zip([desc[0] for desc in cur.description], pri_row))
                pri_group_id = pri_dict.get('duplicate_group_id')
                if pri_group_id:
                    cur.execute('SELECT COUNT(*) AS cnt FROM "Leads" WHERE duplicate_group_id = %s;', (pri_group_id,))
                    rem_count = _row_val(cur.fetchone(), 'cnt', 0, 0)
                    if rem_count <= 1:
                        cur.execute('UPDATE "Leads" SET is_duplicate = FALSE, duplicate_group_id = NULL WHERE duplicate_group_id = %s;', (pri_group_id,))
                    
            conn.commit()
            return jsonify({'status': 'success', 'primary_id': primary_id, 'deleted_id': secondary_id})
    except Exception as e:
        conn.rollback()
        return jsonify({'status': 'error', 'message': str(e)}), 500
    finally:
        if conn: conn.close()


@crm_api_bp.route('/api/v1/leads/duplicates/dismiss', methods=['POST'])
@login_required
def api_dismiss_duplicates():
    data = request.get_json() or {}
    lead_ids = data.get('lead_ids', [])
    if not lead_ids:
        return jsonify({'status': 'error', 'message': 'No lead IDs provided'}), 400
        
    conn = get_db(current_app.config['DATABASE_URL'])
    try:
        with conn.cursor() as cur:
            cur.execute('UPDATE "Leads" SET is_duplicate = FALSE, duplicate_group_id = NULL WHERE id = ANY(%s);', (lead_ids,))
            conn.commit()
            try:
                from blueprints.operations import invalidate_operations_caches
                invalidate_operations_caches()
            except Exception:
                pass
            return jsonify({'status': 'success', 'affected_count': len(lead_ids)})
    except Exception as e:
        conn.rollback()
        return jsonify({'status': 'error', 'message': str(e)}), 500
    finally:
        if conn: conn.close()


# ==============================================================================
# SigmaFidelity™ Workforce & Subcontractor Intake API
# Standard: HWB-QMS-7.6 On-Demand Labor Architecture & Document Compliance
# ==============================================================================

@crm_api_bp.route('/api/v1/workforce/apply', methods=['POST'])
@rate_limit(limit=10, period_seconds=60, scope="workforce_apply")
def api_workforce_apply():
    """Public submission gate for cleaning technician job applicants."""
    data = request.get_json(silent=True) or request.form.to_dict() or {}
    full_name = (data.get('full_name') or '').strip()
    if not full_name:
        fn = (data.get('first_name') or '').strip()
        ln = (data.get('last_name') or '').strip()
        full_name = f"{fn} {ln}".strip()
    raw_phone = (data.get('phone') or '').strip()

    is_bot, bot_reason = evaluate_bot_defense(request)
    if is_bot:
        log_security_event(
            event_category='BOT_DEFENSE',
            event_action='BOT_DROPPED',
            severity='WARNING',
            endpoint='/api/v1/workforce/apply',
            http_method='POST',
            status_code=200,
            details={
                'form_name': 'W-2 Job Application Form',
                'reason': bot_reason,
                'target_name': full_name[:120],
                'target_email': str(data.get('email') or '')[:120],
            },
        )
        if 'Turnstile' in str(bot_reason):
            return jsonify({
                'status': 'error',
                'message': 'Please complete the quick security check and submit again, or call (214) 586-0257.',
            }), 400
        return jsonify({
            'status': 'success',
            'reference_code': 'APP-#0000',
            'message': 'Job application received.',
        }), 200

    if not full_name or not raw_phone:
        return jsonify({'status': 'error', 'message': 'Full name and phone number are required.'}), 400

    if not is_valid_nanp_phone(raw_phone):
        log_security_event(
            event_category='BOT_DEFENSE',
            event_action='BOT_DROPPED',
            severity='WARNING',
            endpoint='/api/v1/workforce/apply',
            http_method='POST',
            status_code=400,
            details={
                'form_name': 'W-2 Job Application Form',
                'reason': f"Invalid US phone format rejected ('{raw_phone[:24]}')",
                'target_name': full_name[:120],
                'target_email': str(data.get('email') or '')[:120],
            },
        )
        return jsonify({
            'status': 'error',
            'code': 'INVALID_PHONE_NUMBER',
            'message': 'Please enter a valid 10-digit US phone number (area code and prefix must begin with digits 2 through 9).',
        }), 400

    phone = clean_phone(raw_phone) or raw_phone
    email = clean_email(data.get('email')) or data.get('email')
    city = clean_city(data.get('city')) or (data.get('city') or '').strip()
    desired_role = data.get('desired_role') or 'Commercial Cleaning Technician'
    desired_shift = data.get('desired_shift') or 'Night'
    experience = data.get('experience_level') or '1-2 Years'
    has_transport = str(data.get('has_transportation', 'true')).lower() in ('true', '1', 'yes')
    authorized_us = str(data.get('authorized_to_work_us', 'true')).lower() in ('true', '1', 'yes')
    at_will_agreed = str(data.get('at_will_consent', 'true')).lower() in ('true', '1', 'yes')
    language = data.get('preferred_language') or 'English'
    status = data.get('status') or 'New'
    raw_notes = (data.get('notes') or '').strip()
    consent_tag = "[At-Will / No-Guarantee Agreed: True]" if at_will_agreed else "[At-Will / No-Guarantee Agreed: False]"
    notes = f"{consent_tag} {raw_notes}".strip() if consent_tag not in raw_notes else raw_notes
    raw_pos_id = data.get('job_position_id')
    job_position_id = None
    if raw_pos_id:
        try:
            job_position_id = int(raw_pos_id)
        except (ValueError, TypeError):
            job_position_id = None

    conn = get_db(current_app.config['DATABASE_URL'])
    try:
        with conn.cursor() as cur:
            if not job_position_id:
                cur.execute('SELECT id FROM "JobPositions" WHERE title ILIKE %s OR position_code = %s LIMIT 1;', (desired_role, desired_role))
                pos_row = cur.fetchone()
                if pos_row:
                    job_position_id = pos_row['id']
                else:
                    role_lower = (desired_role or '').lower()
                    if any(k in role_lower for k in ['account executive', 'enterprise', 'commercial account']):
                        cur.execute('SELECT id FROM "JobPositions" WHERE position_code = %s LIMIT 1;', ('HWB-POS-007',))
                    elif any(k in role_lower for k in ['outside sales', 'outside', 'field sales', 'commercial sales']):
                        cur.execute('SELECT id FROM "JobPositions" WHERE position_code = %s LIMIT 1;', ('HWB-POS-006',))
                    elif any(k in role_lower for k in ['remote', 'inside sales', 'telemarketing', 'appointment setter', 'sales']):
                        cur.execute('SELECT id FROM "JobPositions" WHERE position_code = %s LIMIT 1;', ('HWB-POS-005',))
                    elif 'floor' in role_lower:
                        cur.execute('SELECT id FROM "JobPositions" WHERE position_code = %s LIMIT 1;', ('HWB-POS-002',))
                    elif any(k in role_lower for k in ['lead', 'custodian', 'supervisor']):
                        cur.execute('SELECT id FROM "JobPositions" WHERE position_code = %s LIMIT 1;', ('HWB-POS-003',))
                    elif any(k in role_lower for k in ['cleanroom', 'sanitiz']):
                        cur.execute('SELECT id FROM "JobPositions" WHERE position_code = %s LIMIT 1;', ('HWB-POS-004',))
                    else:
                        cur.execute('SELECT id FROM "JobPositions" WHERE position_code = %s LIMIT 1;', ('HWB-POS-001',))
                    fallback_row = cur.fetchone()
                    if fallback_row:
                        job_position_id = fallback_row['id']

            from core.security import normalize_person_name_key
            phone_digits = extract_phone_digits(phone)
            clean_e = (clean_email(email) or '').strip().lower()
            cand_name_key = normalize_person_name_key(full_name)

            # BUG-182: Cross-Track & Prior-Employment Gate (Employees + SubcontractorPartners)
            cross_track_tags = []
            matched_sub_for_backstamp = None
            if len(phone_digits) == 10 or clean_e or cand_name_key:
                cur.execute('''
                    SELECT id, employee_number, first_name, last_name, phone, email, employment_status
                    FROM "Employees"
                    ORDER BY id ASC;
                ''')
                for emp_r in cur.fetchall():
                    e_phone = extract_phone_digits(emp_r.get('phone') or '')
                    e_email = (emp_r.get('email') or '').strip().lower()
                    e_name_key = normalize_person_name_key(
                        f"{emp_r.get('first_name') or ''} {emp_r.get('last_name') or ''}"
                    )
                    contact_match = bool(
                        (len(phone_digits) == 10 and e_phone == phone_digits)
                        or (clean_e and e_email == clean_e)
                    )
                    name_match = bool(cand_name_key and e_name_key == cand_name_key)
                    if contact_match and (emp_r.get('employment_status') or '') == 'Active':
                        return jsonify({
                            'status': 'error',
                            'code': 'ACTIVE_W2_ALREADY_EMPLOYED',
                            'message': (
                                'An active employee profile already exists with this phone number or email address. '
                                'Please contact HWB Human Resources at (214) 586-0257 for shift or role updates.'
                            ),
                        }), 409
                    if contact_match or name_match:
                        emp_code = emp_r.get('employee_number') or f"HWB-EMP-{emp_r['id']}"
                        emp_stat = emp_r.get('employment_status') or 'Inactive'
                        cross_track_tags.append(
                            f"[HR ALERT: Prior {emp_stat} Employee {emp_code}]"
                        )
                        break

                cur.execute('''
                    SELECT id, company_name, contact_name, legal_entity_name, msa_signer_name,
                           phone, email, status
                    FROM "SubcontractorPartners"
                    ORDER BY id ASC;
                ''')
                for sub_r in cur.fetchall():
                    s_phone = extract_phone_digits(sub_r.get('phone') or '')
                    s_email = (sub_r.get('email') or '').strip().lower()
                    s_names = {
                        normalize_person_name_key(sub_r.get('contact_name')),
                        normalize_person_name_key(sub_r.get('legal_entity_name')),
                        normalize_person_name_key(sub_r.get('msa_signer_name')),
                    }
                    s_names.discard('')
                    contact_match = bool(
                        (len(phone_digits) == 10 and s_phone == phone_digits)
                        or (clean_e and s_email == clean_e)
                    )
                    name_match = bool(cand_name_key and cand_name_key in s_names)
                    if contact_match and (sub_r.get('status') or '') == 'Active Partner':
                        return jsonify({
                            'status': 'error',
                            'code': 'ACTIVE_1099_DUAL_ENGAGEMENT_BLOCKED',
                            'message': (
                                'Active 1099 subcontractor partners cannot simultaneously submit a W-2 employee application. '
                                'Please contact HWB Operations at (214) 586-0257.'
                            ),
                        }), 409
                    if contact_match or name_match:
                        sub_code = f"SUB-#{int(sub_r['id']):04d}"
                        cross_track_tags.append(
                            f"[CROSS-TRACK 1099 PARTNER: Matches {sub_code} {sub_r.get('company_name') or ''}]"
                        )
                        matched_sub_for_backstamp = sub_r
                        break

            for ctag in cross_track_tags:
                if ctag not in notes:
                    notes = f"{notes} | {ctag}".strip(" |")

            existing_app = None
            if len(phone_digits) == 10 or clean_e:
                cur.execute('''
                    SELECT * FROM "JobApplicants"
                    WHERE (
                        (%s != '' AND RIGHT(REGEXP_REPLACE(COALESCE(phone, ''), '[^0-9]', '', 'g'), 10) = %s)
                        OR (%s != '' AND LOWER(BTRIM(COALESCE(email, ''))) = %s)
                    )
                    ORDER BY created_at ASC, id ASC
                    LIMIT 1;
                ''', (phone_digits, phone_digits, clean_e, clean_e))
                existing_app = cur.fetchone()

            if existing_app:
                master_id = existing_app['id']
                reg_dt = existing_app.get('created_at')
                reg_date_str = reg_dt.strftime('%m/%d/%Y') if hasattr(reg_dt, 'strftime') else datetime.date.today().strftime('%m/%d/%Y')
                today_str = datetime.date.today().strftime('%m/%d/%Y')
                existing_notes = (existing_app.get('notes') or '').strip()
                update_note = f"[Repeat Application Merged {today_str}: Role={desired_role}, Shift={desired_shift}]"
                merged_notes = f"{existing_notes} | {update_note}".strip(" |") if update_note not in existing_notes else existing_notes
                if raw_notes and raw_notes not in merged_notes:
                    merged_notes = f"{merged_notes} | {raw_notes}".strip(" |")
                for ctag in cross_track_tags:
                    if ctag not in merged_notes:
                        merged_notes = f"{merged_notes} | {ctag}".strip(" |")

                cur.execute('''
                    UPDATE "JobApplicants"
                    SET full_name = COALESCE(NULLIF(%s, ''), full_name),
                        phone = COALESCE(NULLIF(%s, ''), phone),
                        email = COALESCE(NULLIF(%s, ''), email),
                        city = COALESCE(NULLIF(%s, ''), city),
                        desired_role = COALESCE(NULLIF(%s, ''), desired_role),
                        desired_shift = COALESCE(NULLIF(%s, ''), desired_shift),
                        experience_level = COALESCE(NULLIF(%s, ''), experience_level),
                        has_transportation = %s,
                        authorized_to_work_us = %s,
                        preferred_language = COALESCE(NULLIF(%s, ''), preferred_language),
                        job_position_id = COALESCE(%s, job_position_id),
                        notes = %s,
                        updated_at = CURRENT_TIMESTAMP
                    WHERE id = %s;
                ''', (
                    full_name, phone, email, city, desired_role, desired_shift,
                    experience, has_transport, authorized_us, language,
                    job_position_id, merged_notes, master_id
                ))

                cur.execute('''
                    INSERT INTO "SigmaInteractionLog" (user_prompt, agent_explanation, tools_used, status)
                    VALUES (%s, %s, %s, %s)
                ''', (
                    'Workforce Applicant Intake Gate (Smart Merge)',
                    f"Merged repeat job application from {full_name} into existing record (APP-#{master_id})",
                    '["web_workforce_form", "smart_dedup_merge", "applicant_receipt"]',
                    'SUCCESS'
                ))
                conn.commit()

                repeat_payload = {
                    'applicant_id': master_id,
                    'full_name': full_name,
                    'phone': phone,
                    'email': email,
                    'city': city,
                    'desired_role': desired_role,
                    'desired_shift': desired_shift,
                    'experience_level': experience,
                    'has_transportation': has_transport,
                    'authorized_to_work_us': authorized_us,
                    'preferred_language': language,
                    'notes': merged_notes,
                    'is_repeat': True,
                    'registered_date': reg_date_str
                }
                try:
                    from core.services.task_queue import task_queue
                    from core.services.notification_service import dispatch_applicant_notifications
                    task_queue.enqueue(
                        dispatch_applicant_notifications,
                        repeat_payload,
                        name=f"applicant_repeat_receipt_{master_id}"
                    )
                except Exception as queue_err:
                    current_app.logger.warning(f"[WORKFORCE_WARN] Repeat applicant receipt enqueue error: {queue_err}")

                return jsonify({
                    'status': 'already_registered',
                    'is_duplicate': True,
                    'applicant_id': master_id,
                    'job_position_id': job_position_id or existing_app.get('job_position_id'),
                    'reference_code': f"APP-#{int(master_id):04d}",
                    'registered_date': reg_date_str,
                    'message': (
                        "You already have an active job application on file with HWB Cleaning Services. "
                        "Instead of creating a duplicate application, we have updated your existing candidate profile "
                        "with your latest role and shift preferences and emailed your confirmation summary."
                    )
                }), 200

            import psycopg2
            cur.execute('SAVEPOINT sp_job_applicant_insert;')
            try:
                cur.execute('''
                    INSERT INTO "JobApplicants" (
                        full_name, phone, email, city, state, desired_role, desired_shift,
                        experience_level, has_transportation, authorized_to_work_us,
                        preferred_language, status, notes, job_position_id
                    ) VALUES (%s, %s, %s, %s, 'TX', %s, %s, %s, %s, %s, %s, %s, %s, %s)
                    RETURNING id;
                ''', (full_name, phone, email, city, desired_role, desired_shift, experience, has_transport, authorized_us, language, status, notes, job_position_id))
                new_id = _row_val(cur.fetchone(), 'id', 0)
            except psycopg2.errors.UniqueViolation:
                cur.execute('ROLLBACK TO SAVEPOINT sp_job_applicant_insert;')
                cur.execute('''
                    SELECT id, job_position_id FROM "JobApplicants"
                    WHERE (
                        (%s != '' AND RIGHT(REGEXP_REPLACE(COALESCE(phone, ''), '[^0-9]', '', 'g'), 10) = %s)
                        OR (%s != '' AND LOWER(BTRIM(COALESCE(email, ''))) = %s)
                    )
                    ORDER BY id ASC LIMIT 1;
                ''', (phone_digits, phone_digits, clean_e, clean_e))
                race_row = cur.fetchone()
                race_id = race_row['id'] if race_row else 0
                conn.commit()
                return jsonify({
                    'status': 'already_registered',
                    'is_duplicate': True,
                    'applicant_id': race_id,
                    'reference_code': f"APP-#{int(race_id):04d}",
                    'message': 'You already have an active job application on file with HWB Cleaning Services.'
                }), 200

            if matched_sub_for_backstamp:
                back_stamp = f"[CROSS-TRACK W-2 CANDIDATE: Matches APP-#{int(new_id):04d} {full_name}]"
                cur.execute('''
                    UPDATE "SubcontractorPartners"
                    SET notes = TRIM(BOTH ' |' FROM COALESCE(notes, '') || ' | ' || %s),
                        updated_at = CURRENT_TIMESTAMP
                    WHERE id = %s AND POSITION(%s IN COALESCE(notes, '')) = 0;
                ''', (back_stamp, matched_sub_for_backstamp['id'], f"APP-#{int(new_id):04d}"))

            # Stage official email alert in PendingOutbox
            is_sales = any(k in (desired_role or '').lower() for k in ['sales', 'account executive', 'business development', 'growth', 'appointment setter'])
            applicant_type = "Sales & Revenue Applicant" if is_sales else "Technician Applicant"
            notes_str = f" Notes / Portfolio: {notes}." if notes else ""
            cur.execute('''
                INSERT INTO "PendingOutbox" (recipient, subject, body, status, created_at)
                VALUES (%s, %s, %s, %s, CURRENT_TIMESTAMP)
            ''', (
                'hdominguez@hwbcleaning.com, sales@hwbcleaning.com',
                f"ACTION REQUIRED: New {applicant_type} - {full_name} ({desired_role})",
                f"Candidate {full_name} applied for {desired_role} ({desired_shift} shift) in {city}, TX. Phone: {phone}, Email: {email}, Experience: {experience}.{notes_str}",
                'SENT'
            ))

            cur.execute('''
                INSERT INTO "SigmaInteractionLog" (user_prompt, agent_explanation, tools_used, status)
                VALUES (%s, %s, %s, %s)
            ''', (
                'Workforce Applicant Intake Gate',
                f"Captured job application from {full_name} for {desired_role} (APP-#{new_id})",
                '["web_workforce_form", "task_queue", "telegram", "graph_email"]',
                'SUCCESS'
            ))
            conn.commit()

            # Enqueue asynchronous real-time dispatch (Telegram + Graph Email)
            applicant_payload = {
                'applicant_id': new_id,
                'full_name': full_name,
                'phone': phone,
                'email': email,
                'city': city,
                'desired_role': desired_role,
                'desired_shift': desired_shift,
                'experience_level': experience,
                'has_transportation': has_transport,
                'authorized_to_work_us': authorized_us,
                'preferred_language': language,
                'notes': notes,
                'is_repeat': False,
                'registered_date': datetime.date.today().strftime('%m/%d/%Y')
            }
            try:
                from core.services.task_queue import task_queue
                from core.services.notification_service import dispatch_applicant_notifications
                task_queue.enqueue(
                    dispatch_applicant_notifications,
                    applicant_payload,
                    name=f"applicant_notify_{new_id}"
                )
            except Exception as queue_err:
                current_app.logger.warning(f"[WORKFORCE_WARN] Async task enqueue error: {queue_err}")
                try:
                    from core.services.notification_service import dispatch_applicant_notifications
                    dispatch_applicant_notifications(applicant_payload)
                except Exception as sync_err:
                    current_app.logger.error(f"[WORKFORCE_ERROR] Sync notification fallback error: {sync_err}")

            return jsonify({
                'status': 'success',
                'applicant_id': new_id,
                'reference_code': f"APP-#{int(new_id):04d}",
                'job_position_id': job_position_id,
                'message': 'Application received.'
            }), 201
    except Exception as e:
        conn.rollback()
        return jsonify({'status': 'error', 'message': str(e)}), 500
    finally:
        if conn: conn.close()


@crm_api_bp.route('/api/v1/workforce/subcontractor', methods=['POST'])
@rate_limit(limit=10, period_seconds=60, scope="workforce_subcontractor")
def api_workforce_subcontractor():
    """Public submission gate for 1099 cleaning crew subcontractor registration."""
    data = request.get_json(silent=True) or request.form.to_dict() or {}
    company_name = (data.get('company_name') or '').strip()
    contact_name = (data.get('contact_name') or '').strip()
    raw_phone = (data.get('phone') or '').strip()

    is_bot, bot_reason = evaluate_bot_defense(request)
    if is_bot:
        log_security_event(
            event_category='BOT_DEFENSE',
            event_action='BOT_DROPPED',
            severity='WARNING',
            endpoint='/api/v1/workforce/subcontractor',
            http_method='POST',
            status_code=200,
            details={
                'form_name': '1099 Subcontractor Form',
                'reason': bot_reason,
                'target_company': company_name[:120],
                'target_email': str(data.get('email') or '')[:120],
            },
        )
        if 'Turnstile' in str(bot_reason):
            return jsonify({
                'status': 'error',
                'message': 'Please complete the quick security check and submit again, or call (214) 586-0257.',
            }), 400
        return jsonify({
            'status': 'success',
            'reference_code': 'SUB-#0000',
            'message': 'Subcontractor partner registered.',
        }), 200

    if not company_name or not contact_name or not raw_phone:
        return jsonify({'status': 'error', 'message': 'Company name, contact name, and phone number are required.'}), 400

    if not is_valid_nanp_phone(raw_phone):
        log_security_event(
            event_category='BOT_DEFENSE',
            event_action='BOT_DROPPED',
            severity='WARNING',
            endpoint='/api/v1/workforce/subcontractor',
            http_method='POST',
            status_code=400,
            details={
                'form_name': '1099 Subcontractor Form',
                'reason': f"Invalid US phone format rejected ('{raw_phone[:24]}')",
                'target_company': company_name[:120],
                'target_email': str(data.get('email') or '')[:120],
            },
        )
        return jsonify({
            'status': 'error',
            'code': 'INVALID_PHONE_NUMBER',
            'message': 'Please enter a valid 10-digit US phone number (area code and prefix must begin with digits 2 through 9).',
        }), 400

    phone = clean_phone(raw_phone) or raw_phone
    email = clean_email(data.get('email')) or data.get('email')
    city = clean_city(data.get('city')) or (data.get('city') or '').strip()
    try:
        crew_size = int(data.get('crew_size', 2))
    except (ValueError, TypeError):
        crew_size = 2
    specialties = data.get('specialties') or 'Post-Construction Cleaning'
    raw_coi_status = data.get('coi_status') or 'Pending'
    # Never mark COI as 'Verified' on initial public intake without an uploaded file
    coi_status = 'Self-Reported' if raw_coi_status == 'Verified' else raw_coi_status
    hourly_rate = data.get('hourly_rate_range') or '$22 - $28/hr'
    prelim_dwc83_ack = str(data.get('dwc83_agreed', 'false')).lower() in ('true', '1', 'yes')
    dwc83_signed = False
    no_guarantee_agreed = str(data.get('sub_no_guarantee_agreed', 'false')).lower() in ('true', '1', 'yes')
    raw_notes = data.get('notes') or 'Registered via subcontractor portal.'
    sub_tag = "[Preliminary Terms Acknowledged: True]" if (prelim_dwc83_ack and no_guarantee_agreed) else "[Preliminary Terms Acknowledged: Incomplete]"
    from core.services.subcontractor_doc_extractor import infer_subcontractor_territory
    inferred_territory = infer_subcontractor_territory(
        city, data.get('state') or 'TX', data.get('coverage_counties') or ''
    )
    territory_tag = f"[Territory: {inferred_territory}]"
    notes = f"{territory_tag} {sub_tag} {raw_notes}".strip() if sub_tag not in raw_notes else f"{territory_tag} {raw_notes}".strip()

    phone_digits = extract_phone_digits(phone)
    clean_e = (clean_email(email) or '').strip().lower()
    norm_company = normalize_business_name(company_name)

    conn = get_db(current_app.config['DATABASE_URL'])
    try:
        from database.schema_engine import ensure_subcontractor_onboarding_schema
        from core.security import normalize_person_name_key
        ensure_subcontractor_onboarding_schema(conn)
        with conn.cursor() as cur:
            contact_name_key = normalize_person_name_key(contact_name)
            sub_cross_tags = []
            matched_app_ids = []

            # BUG-182: Hard-block Active W-2 employees; flag Terminated W-2 & Candidate Pool crossovers
            if len(phone_digits) == 10 or clean_e or contact_name_key:
                cur.execute('''
                    SELECT id, employee_number, first_name, last_name, phone, email, employment_status
                    FROM "Employees"
                    ORDER BY id ASC;
                ''')
                for emp_r in cur.fetchall():
                    e_phone = extract_phone_digits(emp_r.get('phone') or '')
                    e_email = (emp_r.get('email') or '').strip().lower()
                    e_name_key = normalize_person_name_key(
                        f"{emp_r.get('first_name') or ''} {emp_r.get('last_name') or ''}"
                    )
                    contact_match = bool(
                        (len(phone_digits) == 10 and e_phone == phone_digits)
                        or (clean_e and e_email == clean_e)
                    )
                    name_match = bool(contact_name_key and e_name_key == contact_name_key)
                    if (contact_match or name_match) and (emp_r.get('employment_status') or '') == 'Active':
                        return jsonify({
                            'status': 'error',
                            'code': 'ACTIVE_W2_DUAL_ENGAGEMENT_BLOCKED',
                            'message': (
                                'Active W-2 employees cannot simultaneously register as a 1099 subcontractor partner. '
                                'Please contact HWB Human Resources at (214) 586-0257.'
                            ),
                        }), 409
                    if contact_match or name_match:
                        emp_code = emp_r.get('employee_number') or f"HWB-EMP-{emp_r['id']}"
                        sub_cross_tags.append(
                            f"[HR ALERT: Prior {emp_r.get('employment_status') or 'Terminated'} Employee {emp_code}]"
                        )
                        break

                cur.execute('''
                    SELECT id, full_name, phone, email, status
                    FROM "JobApplicants"
                    ORDER BY id ASC;
                ''')
                for app_r in cur.fetchall():
                    a_phone = extract_phone_digits(app_r.get('phone') or '')
                    a_email = (app_r.get('email') or '').strip().lower()
                    a_name_key = normalize_person_name_key(app_r.get('full_name'))
                    if (
                        (len(phone_digits) == 10 and a_phone == phone_digits)
                        or (clean_e and a_email == clean_e)
                        or (contact_name_key and a_name_key == contact_name_key)
                    ):
                        app_code = f"APP-#{int(app_r['id']):04d}"
                        sub_cross_tags.append(
                            f"[CROSS-TRACK W-2 CANDIDATE: Matches {app_code} {app_r.get('full_name') or ''}]"
                        )
                        matched_app_ids.append(app_r['id'])

            for stag in sub_cross_tags:
                if stag not in notes:
                    notes = f"{notes} | {stag}".strip(" |")

            cur.execute('''
                SELECT * FROM "SubcontractorPartners"
                WHERE (
                    (%s != '' AND RIGHT(REGEXP_REPLACE(COALESCE(phone, ''), '[^0-9]', '', 'g'), 10) = %s)
                    OR (%s != '' AND LOWER(BTRIM(COALESCE(email, ''))) = %s)
                    OR LOWER(TRIM(company_name)) = LOWER(TRIM(%s))
                )
                ORDER BY created_at ASC, id ASC;
            ''', (phone_digits, phone_digits, clean_e, clean_e, company_name))
            candidates = cur.fetchall()

            existing_partner = candidates[0] if candidates else None
            if not existing_partner and norm_company:
                cur.execute('SELECT * FROM "SubcontractorPartners" ORDER BY created_at ASC, id ASC;')
                for row in cur.fetchall():
                    if normalize_business_name(row.get('company_name')) == norm_company:
                        existing_partner = row
                        break

            if existing_partner:
                master_id = existing_partner['id']
                reg_dt = existing_partner.get('created_at')
                reg_date_str = reg_dt.strftime('%m/%d/%Y') if hasattr(reg_dt, 'strftime') else datetime.date.today().strftime('%m/%d/%Y')
                today_str = datetime.date.today().strftime('%m/%d/%Y')

                merged_specialties = merge_comma_list(existing_partner.get('specialties'), specialties)
                existing_contact = (existing_partner.get('contact_name') or '').strip()
                best_contact = contact_name if (
                    not existing_contact
                    or normalize_business_name(existing_contact) == norm_company
                    or contact_name
                ) else existing_contact
                merged_crew_size = max(int(existing_partner.get('crew_size') or 0), crew_size)
                existing_notes = (existing_partner.get('notes') or '').strip()
                update_stamp = f"[Repeat Portal Submission Merged {today_str}: Contact={contact_name}, Crew={crew_size}, Rate={hourly_rate}]"
                merged_notes = f"{existing_notes} | {update_stamp}".strip(" |") if update_stamp not in existing_notes else existing_notes

                cur.execute('''
                    UPDATE "SubcontractorPartners"
                    SET contact_name = %s,
                        phone = COALESCE(NULLIF(%s, ''), phone),
                        email = COALESCE(NULLIF(%s, ''), email),
                        city = COALESCE(NULLIF(%s, ''), city),
                        crew_size = %s,
                        specialties = %s,
                        hourly_rate_range = COALESCE(NULLIF(%s, ''), hourly_rate_range),
                        dwc83_signed = (dwc83_signed OR %s),
                        notes = %s,
                        updated_at = CURRENT_TIMESTAMP
                    WHERE id = %s;
                ''', (
                    best_contact, phone, email, city, merged_crew_size,
                    merged_specialties, hourly_rate, dwc83_signed, merged_notes, master_id
                ))

                cur.execute('''
                    INSERT INTO "SigmaInteractionLog" (user_prompt, agent_explanation, tools_used, status)
                    VALUES (%s, %s, %s, %s)
                ''', (
                    'Subcontractor Intake Gate (Smart Merge)',
                    f"Merged repeat 1099 subcontractor submission from {company_name} into existing partner (SUB-#{master_id})",
                    '["web_subcontractor_form", "smart_dedup_merge", "partner_receipt"]',
                    'SUCCESS'
                ))
                conn.commit()

                repeat_payload = {
                    'partner_id': master_id,
                    'company_name': existing_partner.get('company_name') or company_name,
                    'contact_name': best_contact,
                    'phone': phone or existing_partner.get('phone'),
                    'email': email or existing_partner.get('email'),
                    'city': city or existing_partner.get('city'),
                    'crew_size': merged_crew_size,
                    'specialties': merged_specialties,
                    'hourly_rate_range': hourly_rate,
                    'dwc83_agreed': dwc83_signed,
                    'dwc83_signed': dwc83_signed,
                    'notes': merged_notes,
                    'is_repeat': True,
                    'registered_date': reg_date_str,
                    'partner_status': existing_partner.get('status') or 'Vetting'
                }
                try:
                    from core.services.task_queue import task_queue
                    from core.services.notification_service import dispatch_subcontractor_notifications
                    task_queue.enqueue(
                        dispatch_subcontractor_notifications,
                        repeat_payload,
                        name=f"subcontractor_repeat_receipt_{master_id}"
                    )
                except Exception as queue_err:
                    current_app.logger.warning(f"[WORKFORCE_WARN] Repeat subcontractor receipt enqueue error: {queue_err}")

                return jsonify({
                    'status': 'already_registered',
                    'is_duplicate': True,
                    'partner_id': master_id,
                    'reference_code': f"SUB-#{int(master_id):04d}",
                    'registered_date': reg_date_str,
                    'partner_status': existing_partner.get('status') or 'Vetting',
                    'message': (
                        "Your business is already registered in our Subcontractor Partner Network. "
                        "Instead of creating a duplicate entry, we have updated your existing partner profile "
                        "with your latest crew capacity and trade specialties, and sent a confirmation summary to your email on file."
                    )
                }), 200

            import secrets
            cur.execute('''
                CREATE TABLE IF NOT EXISTS "SystemSettings" (
                    key TEXT PRIMARY KEY,
                    value TEXT
                );
                INSERT INTO "SystemSettings" (key, value)
                VALUES ('subcontractor_auto_review_enabled', 'false')
                ON CONFLICT (key) DO NOTHING;
            ''')
            cur.execute('''
                SELECT value FROM "SystemSettings"
                WHERE key = 'subcontractor_auto_review_enabled'
                LIMIT 1;
            ''')
            setting_row = cur.fetchone()
            auto_review_enabled = bool(setting_row and str(setting_row.get('value') if isinstance(setting_row, dict) else setting_row[0]).lower() == 'true')
            passes_initial_check = bool(len(phone_digits) == 10 and clean_e and '@' in clean_e and prelim_dwc83_ack and no_guarantee_agreed)
            auto_invite_active = bool(auto_review_enabled and passes_initial_check and not sub_cross_tags)
            initial_onboarding_status = 'Invited' if auto_invite_active else 'Initial Review'

            cur.execute('''
                INSERT INTO "SubcontractorPartners" (
                    company_name, contact_name, phone, email, city, state,
                    crew_size, specialties, coi_status, hourly_rate_range,
                    dwc83_signed, status, onboarding_status, notes
                ) VALUES (%s, %s, %s, %s, %s, 'TX', %s, %s, %s, %s, %s, 'Vetting', %s, %s)
                RETURNING id;
            ''', (company_name, contact_name, phone, email, city, crew_size, specialties, coi_status, hourly_rate, dwc83_signed, initial_onboarding_status, notes))
            new_row = cur.fetchone()
            new_id = new_row['id'] if isinstance(new_row, dict) else new_row[0]
            onboarding_token = f"sub_{new_id}_{secrets.token_urlsafe(24)}"
            cur.execute('''
                UPDATE "SubcontractorPartners"
                SET onboarding_token = %s,
                    onboarding_invited_at = CASE WHEN %s THEN CURRENT_TIMESTAMP ELSE NULL END
                WHERE id = %s;
            ''', (onboarding_token, auto_invite_active, new_id))

            for aid in matched_app_ids:
                app_stamp = f"[CROSS-TRACK 1099 PARTNER: Matches SUB-#{int(new_id):04d} {company_name}]"
                cur.execute('''
                    UPDATE "JobApplicants"
                    SET notes = TRIM(BOTH ' |' FROM COALESCE(notes, '') || ' | ' || %s),
                        updated_at = CURRENT_TIMESTAMP
                    WHERE id = %s AND POSITION(%s IN COALESCE(notes, '')) = 0;
                ''', (app_stamp, aid, f"SUB-#{int(new_id):04d}"))
            onboarding_url = f"https://www.hwbcleaning.com/onboard/subcontractor/{onboarding_token}"

            # Stage official email alert in PendingOutbox (updated to SENT after verified Graph delivery)
            cur.execute('''
                INSERT INTO "PendingOutbox" (recipient, subject, body, status, created_at)
                VALUES (%s, %s, %s, %s, CURRENT_TIMESTAMP)
                RETURNING id;
            ''', (
                'hdominguez@hwbcleaning.com, sales@hwbcleaning.com',
                f"ACTION REQUIRED: New 1099 Subcontractor Crew - {company_name} ({crew_size} Cleaners)",
                f"Subcontractor {company_name} (Contact: {contact_name}) registered in {city}, TX. Phone: {phone}, Email: {email}, Crew Size: {crew_size}, Hourly Rate: {hourly_rate}. Onboarding Stage: {initial_onboarding_status}.",
                'QUEUED'
            ))
            outbox_id = _row_val(cur.fetchone(), 'id', 0)

            cur.execute('''
                INSERT INTO "SigmaInteractionLog" (user_prompt, agent_explanation, tools_used, status)
                VALUES (%s, %s, %s, %s)
            ''', (
                'Subcontractor Intake Gate',
                f"Captured 1099 subcontractor registration from {company_name} (SUB-#{new_id}) [Stage: {initial_onboarding_status}]",
                '["web_subcontractor_form", "task_queue", "telegram", "graph_email"]',
                'SUCCESS'
            ))
            conn.commit()

            # Enqueue asynchronous real-time dispatch (Telegram + Graph Email)
            partner_payload = {
                'partner_id': new_id,
                'outbox_id': outbox_id,
                'company_name': company_name,
                'contact_name': contact_name,
                'phone': phone,
                'email': email,
                'city': city,
                'crew_size': crew_size,
                'specialties': specialties,
                'hourly_rate_range': hourly_rate,
                'dwc83_agreed': dwc83_signed,
                'dwc83_signed': dwc83_signed,
                'notes': notes,
                'is_repeat': False,
                'auto_invite': auto_invite_active,
                'onboarding_url': onboarding_url,
                'review_mode': 'Automated Initial Registration Gate' if auto_invite_active else 'Manual Review Gate',
                'registered_date': datetime.date.today().strftime('%m/%d/%Y'),
                'partner_status': 'Vetting'
            }
            try:
                from core.services.task_queue import task_queue
                from core.services.notification_service import dispatch_subcontractor_notifications
                task_queue.enqueue(
                    dispatch_subcontractor_notifications,
                    partner_payload,
                    name=f"subcontractor_notify_{new_id}"
                )
            except Exception as queue_err:
                current_app.logger.warning(f"[WORKFORCE_WARN] Async task enqueue error: {queue_err}")
                try:
                    from core.services.notification_service import dispatch_subcontractor_notifications
                    dispatch_subcontractor_notifications(partner_payload)
                except Exception as sync_err:
                    current_app.logger.error(f"[WORKFORCE_ERROR] Sync notification fallback error: {sync_err}")

            return jsonify({
                'status': 'success',
                'partner_id': new_id,
                'reference_code': f"SUB-#{int(new_id):04d}",
                'onboarding_status': initial_onboarding_status,
                'auto_invited': auto_invite_active,
                'message': 'Subcontractor partner registered.'
            }), 201
    except Exception as e:
        conn.rollback()
        return jsonify({'status': 'error', 'message': str(e)}), 500
    finally:
        if conn: conn.close()


@crm_api_bp.route('/api/v1/workforce/applicants', methods=['GET'])
@login_required
def api_get_applicants():
    """Retrieve applicant records with optional filtering."""
    status_filter = request.args.get('status')
    conn = get_db(current_app.config['DATABASE_URL'])
    try:
        with conn.cursor() as cur:
            if status_filter:
                cur.execute('SELECT * FROM "JobApplicants" WHERE status = %s ORDER BY created_at DESC;', (status_filter,))
            else:
                cur.execute('SELECT * FROM "JobApplicants" ORDER BY created_at DESC;')
            rows = [serialize_row(r) for r in cur.fetchall()]
            return jsonify({'status': 'success', 'count': len(rows), 'applicants': rows})
    finally:
        if conn: conn.close()


@crm_api_bp.route('/api/v1/workforce/applicants/<int:id>', methods=['PATCH', 'DELETE'])
@login_required
def api_manage_applicant(id):
    """Update status or notes for an applicant."""
    conn = get_db(current_app.config['DATABASE_URL'])
    try:
        with conn.cursor() as cur:
            if request.method == 'DELETE':
                restore_token = _create_delete_snapshot(cur, 'applicant', 'JobApplicants', 'id', [id])
                cur.execute('DELETE FROM "JobApplicants" WHERE id = %s;', (id,))
                conn.commit()
                try:
                    from blueprints.operations import invalidate_operations_caches
                    invalidate_operations_caches()
                except Exception:
                    pass
                return jsonify({'status': 'success', 'deleted_id': id, 'restore_token': restore_token})

            data = request.get_json() or {}
            cur.execute('SELECT * FROM "JobApplicants" WHERE id = %s;', (id,))
            current_app_row = cur.fetchone()
            if not current_app_row:
                return jsonify({'status': 'error', 'message': 'Applicant not found'}), 404

            new_status = data.get('status') if 'status' in data else current_app_row['status']
            new_notes = data.get('notes') if 'notes' in data else current_app_row['notes']
            new_city = clean_city(data.get('city')) if 'city' in data else current_app_row['city']
            new_phone = clean_phone(data.get('phone')) if 'phone' in data else current_app_row['phone']
            new_email = (
                (clean_email(data.get('email')) or (data.get('email') or '').strip())
                if 'email' in data
                else current_app_row.get('email')
            )

            patch_phone_digits = extract_phone_digits(new_phone or '')
            patch_email_norm = (new_email or '').strip().lower()
            if len(patch_phone_digits) == 10 or patch_email_norm:
                cur.execute('''
                    SELECT id, full_name FROM "JobApplicants"
                    WHERE id <> %s AND (
                        (%s <> '' AND RIGHT(REGEXP_REPLACE(COALESCE(phone, ''), '[^0-9]', '', 'g'), 10) = %s)
                        OR (%s <> '' AND LOWER(BTRIM(COALESCE(email, ''))) = %s)
                    )
                    LIMIT 1;
                ''', (id, patch_phone_digits, patch_phone_digits, patch_email_norm, patch_email_norm))
                dup_app = cur.fetchone()
                if dup_app:
                    return jsonify({
                        'status': 'error',
                        'code': 'DUPLICATE_CONTACT_DETECTED',
                        'message': (
                            f"Another candidate record (APP-#{int(dup_app['id']):04d} - {dup_app.get('full_name') or ''}) "
                            "already uses this phone number or email address."
                        ),
                    }), 409

            cur.execute('''
                UPDATE "JobApplicants"
                SET status = %s, notes = %s, city = %s, phone = %s, email = %s, updated_at = CURRENT_TIMESTAMP
                WHERE id = %s;
            ''', (new_status, new_notes, new_city, new_phone, new_email, id))
            conn.commit()
            try:
                from blueprints.operations import invalidate_operations_caches
                invalidate_operations_caches()
            except Exception:
                pass
            return jsonify({'status': 'success', 'id': id})
    finally:
        if conn: conn.close()


@crm_api_bp.route('/api/v1/workforce/subcontractors', methods=['GET', 'POST'])
@login_required
def api_get_or_create_subcontractors():
    """Retrieve subcontractor records with optional filtering, or onboard a new trade partner."""
    conn = get_db(current_app.config['DATABASE_URL'])
    try:
        from database.schema_engine import ensure_subcontractor_onboarding_schema
        ensure_subcontractor_onboarding_schema(conn)
        with conn.cursor() as cur:
            if request.method == 'POST':
                data = request.get_json() or {}
                company_name = (data.get('company_name') or '').strip()
                contact_name = (data.get('contact_name') or '').strip()
                phone = clean_phone(data.get('phone') or '')
                email = (clean_email(data.get('email')) or (data.get('email') or '').strip())

                if not company_name or not contact_name or not phone:
                    return jsonify({'status': 'error', 'message': 'Company name, contact name, and phone are mandatory.'}), 400

                phone_digits = extract_phone_digits(phone)
                clean_e = email.lower()
                cur.execute('''
                    SELECT id, company_name, created_at FROM "SubcontractorPartners"
                    WHERE (
                        (%s != '' AND RIGHT(REGEXP_REPLACE(COALESCE(phone, ''), '[^0-9]', '', 'g'), 10) = %s)
                        OR (%s != '' AND LOWER(BTRIM(COALESCE(email, ''))) = %s)
                        OR LOWER(TRIM(company_name)) = LOWER(TRIM(%s))
                    )
                    ORDER BY created_at ASC, id ASC
                    LIMIT 1;
                ''', (phone_digits, phone_digits, clean_e, clean_e, company_name))
                existing_sub = cur.fetchone()
                if existing_sub:
                    return jsonify({
                        'status': 'already_registered',
                        'subcontractor_id': existing_sub['id'],
                        'message': f"Trade Partner '{existing_sub['company_name']}' is already registered (SUB-#{int(existing_sub['id']):04d}). Please edit the existing record instead of adding a duplicate."
                    }), 409

                from core.security import compute_tax_id_hmac, normalize_person_name_key
                bo_contact_key = normalize_person_name_key(contact_name)
                if len(phone_digits) == 10 or clean_e or bo_contact_key:
                    cur.execute('''
                        SELECT id, employee_number, first_name, last_name, phone, email
                        FROM "Employees"
                        WHERE employment_status = 'Active';
                    ''')
                    for emp_r in cur.fetchall():
                        e_phone = extract_phone_digits(emp_r.get('phone') or '')
                        e_email = (emp_r.get('email') or '').strip().lower()
                        e_name_key = normalize_person_name_key(
                            f"{emp_r.get('first_name') or ''} {emp_r.get('last_name') or ''}"
                        )
                        if (
                            (len(phone_digits) == 10 and e_phone == phone_digits)
                            or (clean_e and e_email == clean_e)
                            or (bo_contact_key and e_name_key == bo_contact_key)
                        ):
                            return jsonify({
                                'status': 'error',
                                'code': 'ACTIVE_W2_DUAL_ENGAGEMENT_BLOCKED',
                                'message': (
                                    f"Active W-2 employee {emp_r.get('employee_number') or ''} cannot simultaneously "
                                    "be registered as a 1099 subcontractor partner."
                                ),
                            }), 409

                if str(data.get('tax_id_mode') or '').strip().lower() == 'ssn':
                    return jsonify({
                        'status': 'error',
                        'code': 'SSN_NOT_PERMITTED_EIN_REQUIRED',
                        'message': 'Personal SSNs are not accepted for 1099 trade partners. Enter a 9-digit Federal Business EIN (XX-XXXXXXX).'
                    }), 400

                from core.services.sanitizer import clean_ein_or_ssn
                from core.services.subcontractor_doc_extractor import encrypt_and_mask_subcontractor_tin
                raw_tin = clean_ein_or_ssn(
                    data.get('ein_or_ssn') or '',
                    tax_classification='LLC',
                    tax_id_mode='ein',
                ) or ''
                ein_hmac_val = compute_tax_id_hmac(raw_tin)
                if ein_hmac_val:
                    cur.execute(
                        'SELECT id, company_name FROM "SubcontractorPartners" WHERE ein_hmac = %s LIMIT 1;',
                        (ein_hmac_val,),
                    )
                    dup_ein_sub = cur.fetchone()
                    if dup_ein_sub:
                        return jsonify({
                            'status': 'error',
                            'code': 'DUPLICATE_EIN_DETECTED',
                            'subcontractor_id': dup_ein_sub['id'],
                            'message': (
                                f"Federal Business EIN is already registered to '{dup_ein_sub['company_name']}' "
                                f"(SUB-#{int(dup_ein_sub['id']):04d})."
                            ),
                        }), 409
                masked_tin, last4_tin, encrypted_tin = encrypt_and_mask_subcontractor_tin(
                    raw_tin,
                    tax_id_mode='ein',
                )
                ein_or_ssn = masked_tin or raw_tin
                city = clean_city(data.get('city') or '')
                state = (data.get('state') or 'TX').strip()
                coverage_counties = (data.get('coverage_counties') or 'Dallas, Tarrant, Collin, Denton').strip()
                crew_size = int(data.get('crew_size') or 2)
                specialties = (data.get('specialties') or 'Commercial Cleaning').strip()
                hourly_rate_range = (data.get('hourly_rate_range') or '$25 - $35/hr').strip()
                coi_status = data.get('coi_status', 'Pending')
                coi_expiration_date = data.get('coi_expiration_date') or None
                w9_status = data.get('w9_status', 'Pending')
                dwc83_signed = bool(data.get('dwc83_signed', False))
                msa_signed = bool(data.get('msa_signed', False))
                requested_status = data.get('status') or 'Vetting'
                coi_exp_ok = False
                if coi_expiration_date:
                    try:
                        parsed_coi_exp = (
                            datetime.date.fromisoformat(str(coi_expiration_date).strip()[:10])
                            if not isinstance(coi_expiration_date, datetime.date)
                            else coi_expiration_date
                        )
                        coi_exp_ok = parsed_coi_exp >= datetime.date.today()
                    except Exception:
                        coi_exp_ok = False
                is_fully_compliant = bool(
                    coi_status == 'Verified' and w9_status == 'Verified' and msa_signed and dwc83_signed and coi_exp_ok
                )
                status = (
                    'Vetting'
                    if (requested_status == 'Active Partner' and not is_fully_compliant)
                    else requested_status
                )
                notes = (data.get('notes') or '').strip()
                init_onb_status = (
                    'Approved / Active'
                    if (status == 'Active Partner' and is_fully_compliant)
                    else (data.get('onboarding_status') or 'Invited')
                )

                cur.execute('''
                    INSERT INTO "SubcontractorPartners" (
                        company_name, ein_or_ssn, w9_ein_last4, w9_tin_encrypted, ein_hmac,
                        contact_name, phone, email,
                        city, state, coverage_counties, crew_size, specialties,
                        hourly_rate_range, coi_status, coi_expiration_date,
                        w9_status, dwc83_signed, status, onboarding_status, notes
                    ) VALUES (
                        %s, %s, %s, %s, %s,
                        %s, %s, %s,
                        %s, %s, %s, %s, %s,
                        %s, %s, %s,
                        %s, %s, %s, %s, %s
                    ) RETURNING id;
                ''', (
                    company_name, ein_or_ssn, last4_tin or None, encrypted_tin, ein_hmac_val,
                    contact_name, phone, email,
                    city, state, coverage_counties, crew_size, specialties,
                    hourly_rate_range, coi_status, coi_expiration_date,
                    w9_status, dwc83_signed, status, init_onb_status, notes
                ))
                new_id = cur.fetchone()['id']
                onboarding_token = f"sub_{new_id}_{secrets.token_urlsafe(24)}"
                cur.execute('''
                    UPDATE "SubcontractorPartners"
                    SET onboarding_token = %s,
                        onboarding_first_opened_at = NULL,
                        onboarding_token_expires_at = CURRENT_TIMESTAMP + INTERVAL '7 days',
                        onboarding_invited_at = CURRENT_TIMESTAMP
                    WHERE id = %s;
                ''', (onboarding_token, new_id))
                conn.commit()
                try:
                    from blueprints.operations import invalidate_operations_caches
                    invalidate_operations_caches()
                except Exception:
                    pass
                onboarding_url = f"https://www.hwbcleaning.com/onboard/subcontractor/{onboarding_token}"
                is_synthetic_test_email = any(
                    clean_e.endswith(dom) for dom in ('@example.com', '@example.org', '@example.net', '@test.com', '@localhost')
                )
                if email and not is_synthetic_test_email and not current_app.config.get('TESTING'):
                    backoffice_payload = {
                        'partner_id': new_id,
                        'company_name': company_name,
                        'contact_name': contact_name,
                        'phone': phone,
                        'email': email,
                        'city': city,
                        'crew_size': crew_size,
                        'specialties': specialties,
                        'hourly_rate_range': hourly_rate_range,
                        'dwc83_agreed': dwc83_signed,
                        'dwc83_signed': dwc83_signed,
                        'notes': notes or 'Added via Backoffice Workforce Hub.',
                        'is_repeat': False,
                        'auto_invite': (init_onb_status == 'Invited'),
                        'onboarding_url': onboarding_url,
                        'review_mode': 'Backoffice Operations Direct Invite',
                        'registered_date': datetime.date.today().strftime('%m/%d/%Y'),
                        'partner_status': status,
                    }
                    try:
                        from core.services.task_queue import task_queue
                        from core.services.notification_service import dispatch_subcontractor_notifications
                        task_queue.enqueue(
                            dispatch_subcontractor_notifications,
                            backoffice_payload,
                            name=f"subcontractor_backoffice_notify_{new_id}"
                        )
                    except Exception as q_err:
                        current_app.logger.warning(f"[WORKFORCE_WARN] Backoffice subcontractor notification enqueue error: {q_err}")
                return jsonify({
                    'status': 'success',
                    'subcontractor_id': new_id,
                    'onboarding_token': onboarding_token,
                    'onboarding_url': onboarding_url,
                    'onboarding_status': init_onb_status,
                    'email_queued': bool(email),
                    'message': f"Trade Partner '{company_name}' onboarded successfully."
                }), 201

            # GET method
            from database.schema_engine import ensure_subcontractor_onboarding_schema
            from core.services.subcontractor_doc_extractor import audit_subcontractor_coi_expirations
            ensure_subcontractor_onboarding_schema(conn)
            coi_watchdog_summary = audit_subcontractor_coi_expirations(conn, send_alerts=False)
            status_filter = request.args.get('status')
            if status_filter:
                cur.execute('SELECT * FROM "SubcontractorPartners" WHERE status = %s ORDER BY created_at DESC;', (status_filter,))
            else:
                cur.execute('SELECT * FROM "SubcontractorPartners" ORDER BY created_at DESC;')
            rows = []
            for r in cur.fetchall():
                s_row = serialize_row(r)
                has_enc_tin = bool(s_row.pop('w9_tin_encrypted', None))
                s_row['has_encrypted_tin'] = has_enc_tin
                rows.append(s_row)
            from core.services.labor_market_analytics import analyze_subcontractor_rates
            labor_rate_metrics = analyze_subcontractor_rates(rows)
            return jsonify({
                'status': 'success',
                'count': len(rows),
                'subcontractors': rows,
                'labor_rate_metrics': labor_rate_metrics,
                'coi_watchdog': coi_watchdog_summary,
            })
    finally:
        if conn: conn.close()


@crm_api_bp.route('/api/v1/workforce/subcontractors/labor-rate-intelligence', methods=['GET'])
@login_required
def api_subcontractor_labor_rate_intelligence():
    """Enterprise intelligence endpoint returning live 1099 subcontractor wage analytics."""
    conn = get_db(current_app.config['DATABASE_URL'])
    try:
        with conn.cursor() as cur:
            cur.execute('SELECT * FROM "SubcontractorPartners" ORDER BY created_at DESC;')
            rows = []
            for r in cur.fetchall():
                sr = serialize_row(r)
                sr.pop('w9_tin_encrypted', None)
                rows.append(sr)
            from core.services.labor_market_analytics import analyze_subcontractor_rates
            metrics = analyze_subcontractor_rates(rows)
            return jsonify({'status': 'success', 'metrics': metrics})
    finally:
        if conn: conn.close()



@crm_api_bp.route('/api/v1/workforce/subcontractors/<int:id>', methods=['GET', 'PATCH', 'DELETE'])
@login_required
def api_manage_subcontractor(id):
    """View, update, or remove a subcontractor record."""
    conn = get_db(current_app.config['DATABASE_URL'])
    try:
        from database.schema_engine import ensure_subcontractor_onboarding_schema
        ensure_subcontractor_onboarding_schema(conn)
        with conn.cursor() as cur:
            if request.method == 'GET':
                from core.services.subcontractor_doc_extractor import (
                    list_subcontractor_document_versions,
                    resolve_subcontractor_territory,
                    parse_coi_cert_holder_verified,
                    extract_bounced_email_from_notes,
                    mask_policy_number,
                )
                cur.execute('SELECT * FROM "SubcontractorPartners" WHERE id = %s;', (id,))
                sub = cur.fetchone()
                if not sub:
                    return jsonify({'status': 'error', 'message': 'Subcontractor not found'}), 404
                s_sub = serialize_row(sub)
                s_sub['has_encrypted_tin'] = bool(s_sub.pop('w9_tin_encrypted', None))
                s_sub['document_versions'] = list_subcontractor_document_versions(conn, id)
                s_sub['territory'] = resolve_subcontractor_territory(
                    s_sub.get('city'), s_sub.get('state'), s_sub.get('coverage_counties'), s_sub.get('notes')
                )
                s_sub['certificate_holder_verified'] = parse_coi_cert_holder_verified(s_sub.get('coi_extracted_json'))
                s_sub['coi_policy_masked'] = mask_policy_number(s_sub.get('coi_policy_number'))
                bounced_addr = extract_bounced_email_from_notes(s_sub.get('notes'))
                s_sub['bounced_email'] = bounced_addr
                s_sub['email_bounced'] = bool(bounced_addr)
                return jsonify({'status': 'success', 'subcontractor': s_sub})

            elif request.method == 'DELETE':
                restore_token = _create_delete_snapshot(cur, 'subcontractor', 'SubcontractorPartners', 'id', [id])
                cur.execute('DELETE FROM "SubcontractorPartners" WHERE id = %s;', (id,))
                conn.commit()
                try:
                    from blueprints.operations import invalidate_operations_caches
                    invalidate_operations_caches()
                except Exception:
                    pass
                return jsonify({'status': 'success', 'deleted_id': id, 'restore_token': restore_token})

            elif request.method == 'PATCH':
                data = request.get_json() or {}
                cur.execute('SELECT * FROM "SubcontractorPartners" WHERE id = %s;', (id,))
                current_sub = cur.fetchone()
                if not current_sub:
                    return jsonify({'status': 'error', 'message': 'Subcontractor not found'}), 404

                if str(data.get('tax_id_mode') or '').strip().lower() == 'ssn':
                    return jsonify({
                        'status': 'error',
                        'code': 'SSN_NOT_PERMITTED_EIN_REQUIRED',
                        'message': 'Personal SSNs are not accepted for 1099 trade partners. Enter a 9-digit Federal Business EIN (XX-XXXXXXX).'
                    }), 400

                from core.security import compute_tax_id_hmac
                from core.services.sanitizer import clean_ein_or_ssn
                from core.services.subcontractor_doc_extractor import encrypt_and_mask_subcontractor_tin

                company_name = data.get('company_name', current_sub['company_name'])
                contact_name = data.get('contact_name', current_sub['contact_name'])
                phone = clean_phone(data.get('phone', current_sub['phone']))
                email = (
                    (clean_email(data.get('email')) or (data.get('email') or '').strip())
                    if 'email' in data
                    else current_sub['email']
                )
                patch_sub_phone_digits = extract_phone_digits(phone or '')
                patch_sub_email_norm = (email or '').strip().lower()
                if len(patch_sub_phone_digits) == 10 or patch_sub_email_norm:
                    cur.execute('''
                        SELECT id, company_name FROM "SubcontractorPartners"
                        WHERE id <> %s AND (
                            (%s <> '' AND RIGHT(REGEXP_REPLACE(COALESCE(phone, ''), '[^0-9]', '', 'g'), 10) = %s)
                            OR (%s <> '' AND LOWER(BTRIM(COALESCE(email, ''))) = %s)
                        )
                        LIMIT 1;
                    ''', (id, patch_sub_phone_digits, patch_sub_phone_digits, patch_sub_email_norm, patch_sub_email_norm))
                    dup_sub_row = cur.fetchone()
                    if dup_sub_row:
                        return jsonify({
                            'status': 'error',
                            'code': 'DUPLICATE_CONTACT_DETECTED',
                            'message': (
                                f"Another subcontractor record (SUB-#{int(dup_sub_row['id']):04d} - "
                                f"{dup_sub_row.get('company_name') or ''}) already uses this phone number or email address."
                            ),
                        }), 409

                raw_incoming_tin = data.get('ein_or_ssn', current_sub['ein_or_ssn'])
                cleaned_tin = clean_ein_or_ssn(
                    raw_incoming_tin,
                    tax_classification='LLC',
                    tax_id_mode='ein',
                )
                patch_ein_hmac = compute_tax_id_hmac(cleaned_tin)
                if patch_ein_hmac:
                    cur.execute(
                        'SELECT id, company_name FROM "SubcontractorPartners" WHERE ein_hmac = %s AND id <> %s LIMIT 1;',
                        (patch_ein_hmac, id),
                    )
                    dup_ein_row = cur.fetchone()
                    if dup_ein_row:
                        return jsonify({
                            'status': 'error',
                            'code': 'DUPLICATE_EIN_DETECTED',
                            'message': (
                                f"Federal Business EIN is already registered to '{dup_ein_row.get('company_name') or ''}' "
                                f"(SUB-#{int(dup_ein_row['id']):04d})."
                            ),
                        }), 409

                masked_tin, last4_tin, encrypted_tin = encrypt_and_mask_subcontractor_tin(
                    cleaned_tin or '',
                    tax_id_mode='ein',
                )
                ein_or_ssn = masked_tin or cleaned_tin or current_sub['ein_or_ssn']
                city = clean_city(data.get('city', current_sub['city']))
                state = data.get('state', current_sub['state'])
                coverage_counties = data.get('coverage_counties', current_sub['coverage_counties'])
                crew_size = int(data.get('crew_size', current_sub['crew_size'] or 2))
                specialties = data.get('specialties', current_sub['specialties'])
                hourly_rate_range = data.get('hourly_rate_range', current_sub['hourly_rate_range'])
                from core.services.subcontractor_doc_extractor import (
                    upsert_subcontractor_note_tag,
                    remove_subcontractor_note_tag,
                    VALID_TERRITORIES,
                )
                coi_status = (str(data.get('coi_status') or '').strip() if 'coi_status' in data else '') or current_sub['coi_status']
                coi_expiration_date = data.get('coi_expiration_date') if 'coi_expiration_date' in data else current_sub['coi_expiration_date']
                w9_status = (str(data.get('w9_status') or '').strip() if 'w9_status' in data else '') or current_sub['w9_status']
                dwc83_signed = bool(data.get('dwc83_signed', current_sub['dwc83_signed']))
                msa_signed = bool(data.get('msa_signed', current_sub.get('msa_signed')))
                status = (str(data.get('status') or '').strip() if 'status' in data else '') or current_sub['status']
                notes = data.get('notes', current_sub['notes'])
                if 'territory' in data:
                    req_terr = str(data.get('territory') or '').strip()
                    if req_terr in VALID_TERRITORIES:
                        notes = upsert_subcontractor_note_tag(notes, 'Territory', req_terr)
                prev_email_norm = (current_sub.get('email') or '').strip().lower()
                if 'email' in data and patch_sub_email_norm != prev_email_norm:
                    notes = remove_subcontractor_note_tag(notes, 'Email Bounced')
                coi_extracted_json_val = current_sub.get('coi_extracted_json')
                if 'certificate_holder_verified' in data:
                    try:
                        parsed_coi = json.loads(coi_extracted_json_val) if isinstance(coi_extracted_json_val, str) and coi_extracted_json_val.strip() else (coi_extracted_json_val if isinstance(coi_extracted_json_val, dict) else {})
                    except Exception:
                        parsed_coi = {}
                    if not isinstance(parsed_coi, dict):
                        parsed_coi = {}
                    parsed_coi['certificate_holder_verified'] = bool(data.get('certificate_holder_verified'))
                    parsed_coi['certificate_holder_verified_by'] = getattr(current_user, 'username', 'admin')
                    parsed_coi['certificate_holder_verified_at'] = dt_cls.utcnow().isoformat() + 'Z'
                    coi_extracted_json_val = json.dumps(parsed_coi)
                rating = float(data.get('rating', current_sub['rating'] or 5.0))

                if 'status' in data and status == 'Active Partner':
                    if len(patch_sub_phone_digits) == 10 or patch_sub_email_norm:
                        cur.execute('''
                            SELECT id, employee_number FROM "Employees"
                            WHERE employment_status = 'Active' AND (
                                (%s <> '' AND RIGHT(REGEXP_REPLACE(COALESCE(phone, ''), '[^0-9]', '', 'g'), 10) = %s)
                                OR (%s <> '' AND LOWER(BTRIM(COALESCE(email, ''))) = %s)
                            )
                            LIMIT 1;
                        ''', (patch_sub_phone_digits, patch_sub_phone_digits, patch_sub_email_norm, patch_sub_email_norm))
                        active_emp_conflict = cur.fetchone()
                        if active_emp_conflict:
                            return jsonify({
                                'status': 'error',
                                'code': 'ACTIVE_W2_DUAL_ENGAGEMENT_BLOCKED',
                                'message': (
                                    f"Partner cannot be set to Active Partner while {active_emp_conflict.get('employee_number') or 'an employee'} "
                                    "remains Active on W-2 payroll."
                                ),
                            }), 409
                    has_w9 = bool(current_sub.get('w9_file_url') or w9_status == 'Verified')
                    has_coi = bool(current_sub.get('coi_file_url') or coi_status == 'Verified')
                    parsed_coi_exp = coi_expiration_date
                    if isinstance(parsed_coi_exp, str) and parsed_coi_exp.strip():
                        try:
                            parsed_coi_exp = datetime.date.fromisoformat(parsed_coi_exp.strip()[:10])
                        except Exception:
                            parsed_coi_exp = None
                    elif not isinstance(parsed_coi_exp, datetime.date):
                        parsed_coi_exp = None

                    if not (msa_signed and dwc83_signed):
                        return jsonify({
                            'status': 'error',
                            'code': 'MISSING_EXECUTED_MSA_DWC83',
                            'message': 'Partner cannot be set to Active Partner until both the Master Subcontractor Agreement (MSA) and Texas DWC Form-83 are signed.',
                        }), 400
                    if not has_w9:
                        return jsonify({
                            'status': 'error',
                            'code': 'MISSING_W9',
                            'message': 'Partner cannot be set to Active Partner without a verified Form W-9 on file.',
                        }), 400
                    if not has_coi or not parsed_coi_exp or parsed_coi_exp < datetime.date.today():
                        return jsonify({
                            'status': 'error',
                            'code': 'EXPIRED_OR_MISSING_COI_DATE',
                            'message': 'Partner cannot be set to Active Partner without an active Certificate of Insurance (COI) and future expiration date.',
                        }), 400

                cur.execute('''
                    UPDATE "SubcontractorPartners" SET
                        company_name = %s, contact_name = %s, phone = %s, email = %s,
                        ein_or_ssn = %s,
                        w9_ein_last4 = COALESCE(NULLIF(%s, ''), w9_ein_last4),
                        w9_tin_encrypted = COALESCE(%s, w9_tin_encrypted),
                        ein_hmac = COALESCE(%s, ein_hmac),
                        city = %s, state = %s, coverage_counties = %s,
                        crew_size = %s, specialties = %s, hourly_rate_range = %s,
                        coi_status = %s, coi_expiration_date = %s, w9_status = %s,
                        dwc83_signed = %s, status = %s, notes = %s, rating = %s,
                        coi_extracted_json = %s,
                        updated_at = CURRENT_TIMESTAMP
                    WHERE id = %s;
                ''', (
                    company_name, contact_name, phone, email,
                    ein_or_ssn,
                    last4_tin or '',
                    encrypted_tin,
                    patch_ein_hmac,
                    city, state, coverage_counties,
                    crew_size, specialties, hourly_rate_range,
                    coi_status, coi_expiration_date, w9_status,
                    dwc83_signed, status, notes, rating,
                    coi_extracted_json_val, id
                ))
                conn.commit()
                try:
                    from blueprints.operations import invalidate_operations_caches
                    invalidate_operations_caches()
                except Exception:
                    pass
                return jsonify({
                    'status': 'success',
                    'id': id,
                    'masked_tin': ein_or_ssn,
                    'message': 'Subcontractor profile updated successfully.'
                })
    finally:
        if conn: conn.close()


@crm_api_bp.route('/api/v1/workforce/subcontractors/<int:id>/reveal-tin', methods=['POST'])
@login_required
def api_reveal_subcontractor_tin(id):
    """
    Decrypts and reveals the AES-256 Fernet encrypted 9-digit Federal Tax ID (EIN or SSN)
    for an authorized Executive/Admin user, recording a CRITICAL PII_REVEAL audit event
    in SecurityAuditLogs (SOC 2 Processing Integrity & Confidentiality parity with W-2 SSN reveal).
    """
    from core.services.security_logger import log_security_event, extract_client_ip
    from core.services.subcontractor_doc_extractor import decrypt_subcontractor_tin

    user_role = str(getattr(current_user, 'role', 'Executive') or 'Executive').strip().lower()
    if user_role not in ('executive', 'admin', 'ceo', 'vp_finance', 'hr_admin'):
        return jsonify({
            'status': 'error',
            'message': 'Executive or Finance authorization is required to reveal unmasked Taxpayer Identification Numbers.'
        }), 403

    conn = get_db(current_app.config['DATABASE_URL'])
    try:
        with conn.cursor() as cur:
            cur.execute(
                '''
                SELECT id, company_name, ein_or_ssn, w9_ein_last4, w9_tin_encrypted
                FROM "SubcontractorPartners"
                WHERE id = %s;
                ''',
                (id,),
            )
            row = cur.fetchone()
            if not row:
                return jsonify({'status': 'error', 'message': 'Subcontractor partner not found.'}), 404

            unmasked_tin = decrypt_subcontractor_tin(
                row.get('w9_tin_encrypted'),
                fallback_tin=row.get('ein_or_ssn'),
                last4=row.get('w9_ein_last4'),
            )
            actor_name = getattr(current_user, 'full_name', None) or getattr(current_user, 'username', None) or 'Executive'
            log_security_event(
                event_category='HR_PII',
                event_action='SUBCONTRACTOR_TIN_REVEALED',
                severity='CRITICAL',
                user_id=getattr(current_user, 'id', 1),
                username=actor_name,
                ip_address=extract_client_ip(),
                details={
                    'subcontractor_id': id,
                    'company_name': row.get('company_name'),
                    'tin_last4': row.get('w9_ein_last4') or '',
                    'has_encrypted_vault_tin': bool(row.get('w9_tin_encrypted')),
                },
            )
            return jsonify({
                'status': 'success',
                'subcontractor_id': id,
                'company_name': row.get('company_name'),
                'tin': unmasked_tin,
                'has_full_tin': bool(row.get('w9_tin_encrypted')),
            })
    finally:
        if conn:
            conn.close()


@crm_api_bp.route('/api/v1/workforce/subcontractors/<int:id>/documents', methods=['POST'])
@login_required
def api_upload_subcontractor_document(id):
    """Securely uploads and deposits COI, W-9, TX DWC-83, or MSA into the HR Vault with auto-extraction."""
    if 'document' not in request.files:
        return jsonify({'status': 'error', 'message': 'No document file provided.'}), 400

    file = request.files['document']
    doc_type = (request.form.get('document_type') or 'COI').strip()
    coi_expiration = request.form.get('expiration_date') or None

    if file.filename == '':
        return jsonify({'status': 'error', 'message': 'Empty file selected.'}), 400

    raw_bytes = file.read()
    if not raw_bytes:
        return jsonify({'status': 'error', 'message': 'Uploaded file is empty.'}), 400

    from core.security import inspect_and_sanitize_file_upload
    airlock = inspect_and_sanitize_file_upload(file.filename, raw_bytes)
    if not airlock.get('allowed'):
        return jsonify({
            'status': 'error',
            'code': 'SEC11_FILE_AIRLOCK_REJECTED',
            'message': f"Security check blocked file upload: {airlock.get('rejection_reason')}",
        }), 400

    filename = secure_filename(file.filename)
    safe_name = f"sub_{id}_{doc_type.replace(' ', '_')}_{int(dt_cls.now().timestamp())}_{filename}"

    conn = get_db(current_app.config['DATABASE_URL'])
    try:
        from database.schema_engine import ensure_subcontractor_onboarding_schema
        from core.services.subcontractor_doc_extractor import (
            extract_subcontractor_document_metadata,
            encrypt_and_mask_subcontractor_tin,
            deposit_subcontractor_document_vault,
        )
        ensure_subcontractor_onboarding_schema(conn)
        vault_receipt = deposit_subcontractor_document_vault(
            conn=conn,
            subcontractor_id=id,
            doc_type=doc_type,
            file_key=safe_name,
            original_filename=filename,
            raw_bytes=raw_bytes,
            mime_type=file.mimetype or 'application/pdf',
            uploaded_by=getattr(current_user, 'username', 'admin'),
            uploaded_ip=extract_client_ip(),
            vault_dir=HR_VAULT_DIR,
        )
        extracted = {}
        with conn.cursor() as cur:
            cur.execute('SELECT * FROM "SubcontractorPartners" WHERE id = %s;', (id,))
            sub_row = cur.fetchone()
            partner_dict = dict(sub_row) if sub_row else {}
            low_type = doc_type.lower()

            if 'w-9' in low_type or 'w9' in low_type:
                from core.security import compute_tax_id_hmac
                extracted = extract_subcontractor_document_metadata(raw_bytes, filename, doc_type='w9', partner_row=partner_dict)
                raw_tin = extracted.get('ein_or_ssn') or ''
                doc_ein_hmac = compute_tax_id_hmac(raw_tin)
                if doc_ein_hmac:
                    cur.execute(
                        'SELECT id, company_name FROM "SubcontractorPartners" WHERE ein_hmac = %s AND id <> %s LIMIT 1;',
                        (doc_ein_hmac, id),
                    )
                    dup_w9_sub = cur.fetchone()
                    if dup_w9_sub:
                        conn.rollback()
                        return jsonify({
                            'status': 'error',
                            'code': 'DUPLICATE_EIN_DETECTED',
                            'message': (
                                f"Uploaded W-9 EIN is already registered to '{dup_w9_sub.get('company_name') or ''}' "
                                f"(SUB-#{int(dup_w9_sub['id']):04d})."
                            ),
                        }), 409
                masked_tin, last4_tin, encrypted_tin = encrypt_and_mask_subcontractor_tin(raw_tin)
                cur.execute('''
                    UPDATE "SubcontractorPartners" 
                    SET w9_file_url = %s,
                        w9_status = 'Verified',
                        legal_entity_name = COALESCE(NULLIF(%s, ''), legal_entity_name),
                        tax_classification = COALESCE(NULLIF(%s, ''), tax_classification),
                        street_address = COALESCE(NULLIF(%s, ''), street_address),
                        city = COALESCE(NULLIF(%s, ''), city),
                        state = COALESCE(NULLIF(%s, ''), state),
                        zip_code = COALESCE(NULLIF(%s, ''), zip_code),
                        ein_or_ssn = COALESCE(NULLIF(%s, ''), ein_or_ssn),
                        w9_ein_last4 = COALESCE(NULLIF(%s, ''), w9_ein_last4),
                        w9_tin_encrypted = COALESCE(%s, w9_tin_encrypted),
                        ein_hmac = COALESCE(%s, ein_hmac),
                        w9_extracted_json = %s,
                        updated_at = CURRENT_TIMESTAMP
                    WHERE id = %s;
                ''', (
                    safe_name,
                    extracted.get('legal_entity_name') or '',
                    extracted.get('tax_classification') or '',
                    extracted.get('street_address') or '',
                    extracted.get('city') or '',
                    extracted.get('state') or '',
                    extracted.get('zip_code') or '',
                    masked_tin or raw_tin,
                    last4_tin,
                    encrypted_tin,
                    doc_ein_hmac,
                    json.dumps({**extracted, 'ein_or_ssn': masked_tin or raw_tin}),
                    id
                ))
            elif 'dwc' in low_type:
                cur.execute('''
                    UPDATE "SubcontractorPartners" 
                    SET dwc83_file_url = %s, dwc83_signed = TRUE, updated_at = CURRENT_TIMESTAMP
                    WHERE id = %s;
                ''', (safe_name, id))
            elif 'msa' in low_type or 'agreement' in low_type:
                cur.execute('''
                    UPDATE "SubcontractorPartners" 
                    SET msa_file_url = %s, msa_signed = TRUE, msa_signed_at = COALESCE(msa_signed_at, CURRENT_TIMESTAMP), updated_at = CURRENT_TIMESTAMP
                    WHERE id = %s;
                ''', (safe_name, id))
            else:  # COI
                extracted = extract_subcontractor_document_metadata(raw_bytes, filename, doc_type='coi', partner_row=partner_dict)
                final_exp = coi_expiration or extracted.get('coi_expiration_date') or None
                parsed_coi_exp = None
                if final_exp:
                    try:
                        parsed_coi_exp = (
                            final_exp
                            if isinstance(final_exp, datetime.date)
                            else datetime.date.fromisoformat(str(final_exp)[:10])
                        )
                    except Exception:
                        parsed_coi_exp = None
                coi_verif_state = (
                    'Expired'
                    if (parsed_coi_exp and parsed_coi_exp < datetime.date.today())
                    else 'Verified'
                )
                cur.execute('''
                    UPDATE "SubcontractorPartners" 
                    SET coi_file_url = %s,
                        coi_status = %s,
                        coi_carrier = COALESCE(NULLIF(%s, ''), coi_carrier),
                        coi_policy_number = COALESCE(NULLIF(%s, ''), coi_policy_number),
                        coi_coverage_amount = COALESCE(NULLIF(%s, ''), coi_coverage_amount),
                        coi_expiration_date = COALESCE(%s::date, coi_expiration_date),
                        coi_extracted_json = %s,
                        updated_at = CURRENT_TIMESTAMP
                    WHERE id = %s;
                ''', (
                    safe_name,
                    coi_verif_state,
                    extracted.get('coi_carrier') or '',
                    extracted.get('coi_policy_number') or '',
                    extracted.get('coi_coverage_amount') or '',
                    final_exp,
                    json.dumps(extracted),
                    id
                ))

            # Auto-advance onboarding_status when documents are deposited via backoffice vault
            cur.execute('''
                SELECT w9_status, coi_status, coi_expiration_date, msa_signed, dwc83_signed, onboarding_status, status
                FROM "SubcontractorPartners" WHERE id = %s;
            ''', (id,))
            latest_sub = cur.fetchone() or {}
            curr_onb = latest_sub.get('onboarding_status') or 'Initial Review'
            next_onb = curr_onb
            latest_exp = latest_sub.get('coi_expiration_date')
            coi_unexpired = bool(latest_exp and latest_exp >= datetime.date.today())
            if (
                latest_sub.get('w9_status') == 'Verified'
                and latest_sub.get('coi_status') == 'Verified'
                and coi_unexpired
                and bool(latest_sub.get('msa_signed'))
                and bool(latest_sub.get('dwc83_signed'))
                and latest_sub.get('status') == 'Active Partner'
            ):
                next_onb = 'Approved / Active'
            elif (
                latest_sub.get('coi_status') in ('Verified', 'File Uploaded (Review)')
                and curr_onb in ('Pending COI', 'Invited', 'Initial Review', 'Docs In Progress')
            ):
                next_onb = 'Docs Under Review'

            if next_onb != curr_onb:
                cur.execute('''
                    UPDATE "SubcontractorPartners"
                    SET onboarding_status = %s, updated_at = CURRENT_TIMESTAMP
                    WHERE id = %s;
                ''', (next_onb, id))

            conn.commit()
            try:
                from blueprints.operations import invalidate_operations_caches
                invalidate_operations_caches()
            except Exception:
                pass
            return jsonify({
                'status': 'success',
                'file_name': filename,
                'document_type': doc_type,
                'onboarding_status': next_onb,
                'extracted': extracted,
                'vault_receipt': vault_receipt,
                'message': f"{doc_type} securely deposited into Encrypted Vault (v{vault_receipt['version_number']})."
            }), 201
    finally:
        if conn: conn.close()


@crm_api_bp.route('/api/v1/workforce/subcontractors/<int:id>/download/<doc_type>', methods=['GET'])
@login_required
def api_download_subcontractor_document(id, doc_type):
    """
    Securely downloads a subcontractor compliance document (COI, W-9, MSA, or DWC-83) from the
    Tier-1 Encrypted PostgreSQL Document Vault ("SubcontractorDocuments"), verifying the SHA-256
    checksum and auto-healing the container disk cache if needed.
    """
    conn = get_db(current_app.config['DATABASE_URL'])
    try:
        from database.schema_engine import ensure_subcontractor_onboarding_schema
        from core.services.subcontractor_doc_extractor import (
            retrieve_subcontractor_document_vault,
            deposit_subcontractor_document_vault,
        )
        ensure_subcontractor_onboarding_schema(conn)
        with conn.cursor() as cur:
            cur.execute('''
                SELECT company_name, coi_file_url, w9_file_url, msa_file_url, dwc83_file_url
                FROM "SubcontractorPartners" WHERE id = %s;
            ''', (id,))
            sub = cur.fetchone()
            if not sub:
                return jsonify({'status': 'error', 'message': 'Subcontractor not found'}), 404

            dt_low = doc_type.lower()
            if dt_low == 'w9':
                file_key = sub.get('w9_file_url')
            elif dt_low == 'msa':
                file_key = sub.get('msa_file_url')
            elif dt_low in ('dwc83', 'dwc'):
                file_key = sub.get('dwc83_file_url') or sub.get('msa_file_url')
            else:
                file_key = sub.get('coi_file_url')

            req_version = request.args.get('version', type=int)
            vault_doc = retrieve_subcontractor_document_vault(
                conn=conn,
                subcontractor_id=id,
                doc_type=dt_low,
                file_key=file_key,
                version_number=req_version,
                vault_dir=HR_VAULT_DIR,
            )

            inline_mode = str(request.args.get('inline') or '').strip().lower() in ('1', 'true', 'yes')
            if vault_doc and vault_doc.get('bytes'):
                ext = os.path.splitext(vault_doc.get('file_key') or file_key or '.pdf')[1] or '.pdf'
                dl_name = f"{sub['company_name'].replace(' ', '_')}_{doc_type.upper()}_v{vault_doc.get('version_number', 1)}{ext}"
                mime_guess = vault_doc.get('mime_type') or 'application/pdf'
                if ext.lower() in ('.jpg', '.jpeg'):
                    mime_guess = 'image/jpeg'
                elif ext.lower() == '.png':
                    mime_guess = 'image/png'
                elif ext.lower() == '.pdf':
                    mime_guess = 'application/pdf'
                resp = send_file(
                    io.BytesIO(vault_doc['bytes']),
                    mimetype=mime_guess,
                    as_attachment=(not inline_mode),
                    download_name=dl_name,
                )
                if inline_mode:
                    resp.headers['Content-Disposition'] = f'inline; filename="{dl_name}"'
                    resp.headers['X-Frame-Options'] = 'SAMEORIGIN'
                resp.headers['X-Sigma-Vault-SHA256'] = vault_doc.get('sha256_checksum') or ''
                resp.headers['X-Sigma-Vault-Verified'] = 'true' if vault_doc.get('checksum_verified') else 'false'
                resp.headers['X-Sigma-Vault-Version'] = str(vault_doc.get('version_number', 1))
                resp.headers['X-Sigma-Vault-Provider'] = vault_doc.get('storage_provider') or 'pg_encrypted_vault'
                return resp

            if not file_key:
                return jsonify({'status': 'error', 'message': f'No {doc_type.upper()} file deposited.'}), 404

            file_path = os.path.join(HR_VAULT_DIR, file_key)
            if not os.path.exists(file_path):
                return jsonify({'status': 'error', 'message': 'Document file not found on disk or encrypted vault'}), 404

            # Auto-backfill legacy disk-only files into "SubcontractorDocuments" encrypted vault on first read
            try:
                with open(file_path, 'rb') as lf:
                    legacy_bytes = lf.read()
                if legacy_bytes:
                    deposit_subcontractor_document_vault(
                        conn=conn,
                        subcontractor_id=id,
                        doc_type=dt_low,
                        file_key=file_key,
                        original_filename=file_key,
                        raw_bytes=legacy_bytes,
                        mime_type='application/pdf',
                        uploaded_by='legacy_disk_backfill',
                        uploaded_ip='127.0.0.1',
                    )
                    conn.commit()
            except Exception:
                conn.rollback()

            ext = os.path.splitext(file_key)[1] or '.pdf'
            dl_legacy_name = f"{sub['company_name'].replace(' ', '_')}_{doc_type.upper()}{ext}"
            resp_legacy = send_file(file_path, as_attachment=(not inline_mode), download_name=dl_legacy_name)
            if inline_mode:
                resp_legacy.headers['Content-Disposition'] = f'inline; filename="{dl_legacy_name}"'
                resp_legacy.headers['X-Frame-Options'] = 'SAMEORIGIN'
            return resp_legacy
    finally:
        if conn: conn.close()


@crm_api_bp.route('/api/v1/workforce/subcontractors/<int:id>/send-onboarding', methods=['POST'])
@login_required
def api_send_subcontractor_onboarding(id):
    """
    Approves initial registration in the backoffice, extends the 30-day magic-link TTL,
    and dispatches the pre-filled 1099 Subcontractor Onboarding Link (/onboard/subcontractor/<token>) via email.
    """
    import secrets
    conn = get_db(current_app.config['DATABASE_URL'])
    try:
        from database.schema_engine import ensure_subcontractor_onboarding_schema
        ensure_subcontractor_onboarding_schema(conn)
        with conn.cursor() as cur:
            cur.execute('SELECT * FROM "SubcontractorPartners" WHERE id = %s;', (id,))
            row = cur.fetchone()
            if not row:
                return jsonify({'status': 'error', 'message': 'Subcontractor not found'}), 404
            sub = dict(row)
            tok = sub.get('onboarding_token')
            if not tok:
                tok = f"sub_{id}_{secrets.token_urlsafe(24)}"

            cur.execute('''
                UPDATE "SubcontractorPartners"
                SET onboarding_token = %s,
                    onboarding_first_opened_at = NULL,
                    onboarding_token_expires_at = CURRENT_TIMESTAMP + INTERVAL '7 days',
                    onboarding_status = CASE
                        WHEN onboarding_status IN ('Docs Under Review', 'Approved / Active', 'Pending COI') THEN onboarding_status
                        ELSE 'Invited'
                    END,
                    onboarding_invited_at = CURRENT_TIMESTAMP,
                    updated_at = CURRENT_TIMESTAMP
                WHERE id = %s
                RETURNING onboarding_status, onboarding_token_expires_at;
            ''', (tok, id))
            new_stage_row = cur.fetchone()
            new_stage = new_stage_row['onboarding_status'] if isinstance(new_stage_row, dict) else new_stage_row[0]
            exp_ts = new_stage_row['onboarding_token_expires_at'] if isinstance(new_stage_row, dict) else new_stage_row[1]

            onboarding_url = f"https://www.hwbcleaning.com/onboard/subcontractor/{tok}"
            cur.execute('''
                INSERT INTO "GlobalActivities" (parent_id, parent_type, activity_type, description, timestamp)
                VALUES (%s, 'Subcontractor', '1099 Onboarding Link Sent', %s, CURRENT_TIMESTAMP);
            ''', (
                id,
                f"Initial registration reviewed and pre-filled 1099 onboarding link dispatched to {sub.get('company_name')} ({sub.get('email') or 'direct link'}).",
            ))
            conn.commit()

            from core.services.notification_service import send_subcontractor_onboarding_invite_email, build_subcontractor_sms_invite
            sms_pack = build_subcontractor_sms_invite({
                'partner_id': id,
                'company_name': sub.get('company_name'),
                'contact_name': sub.get('contact_name'),
                'phone': sub.get('phone'),
                'onboarding_url': onboarding_url,
            })

            email_ok = False
            email_detail = "No partner email on file — copy link below to text via SMS"
            if sub.get('email'):
                email_ok, email_detail = send_subcontractor_onboarding_invite_email({
                    'partner_id': id,
                    'company_name': sub.get('company_name'),
                    'contact_name': sub.get('contact_name'),
                    'email': sub.get('email'),
                    'onboarding_url': onboarding_url,
                    'review_mode': 'Operations Review Approved',
                })
                if email_ok and '[email bounced:' in str(sub.get('notes') or '').lower():
                    from core.services.subcontractor_doc_extractor import remove_subcontractor_note_tag
                    cleaned_notes = remove_subcontractor_note_tag(sub.get('notes'), 'Email Bounced')
                    cur.execute(
                        'UPDATE "SubcontractorPartners" SET notes = %s, updated_at = CURRENT_TIMESTAMP WHERE id = %s;',
                        (cleaned_notes, id),
                    )
                    conn.commit()
            try:
                from blueprints.operations import invalidate_operations_caches
                invalidate_operations_caches()
            except Exception:
                pass

            return jsonify({
                'status': 'success',
                'subcontractor_id': id,
                'reference_code': f"SUB-#{int(id):04d}",
                'onboarding_token': tok,
                'onboarding_token_expires_at': exp_ts.isoformat() if hasattr(exp_ts, 'isoformat') else str(exp_ts or ''),
                'onboarding_url': onboarding_url,
                'sms_body': sms_pack.get('sms_body', ''),
                'sms_uri': sms_pack.get('sms_uri', ''),
                'onboarding_status': new_stage,
                'email_sent': email_ok,
                'email_detail': email_detail,
                'message': (
                    f"Pre-filled onboarding link sent to {sub.get('email')}!"
                    if email_ok
                    else f"Onboarding link generated for {sub.get('company_name')}. Ready to copy/text."
                ),
            })
    finally:
        if conn: conn.close()


@crm_api_bp.route('/api/v1/workforce/subcontractors/<int:id>/approve-partner', methods=['POST'])
@login_required
def api_approve_subcontractor_partner(id):
    """
    Final backoffice verification gate: marks the 1099 partner as Active Partner
    and dispatches the official 'Approved for Project Dispatch' welcome email.
    """
    conn = get_db(current_app.config['DATABASE_URL'])
    try:
        from database.schema_engine import ensure_subcontractor_onboarding_schema
        ensure_subcontractor_onboarding_schema(conn)
        with conn.cursor() as cur:
            cur.execute('SELECT * FROM "SubcontractorPartners" WHERE id = %s;', (id,))
            row = cur.fetchone()
            if not row:
                return jsonify({'status': 'error', 'message': 'Subcontractor not found'}), 404
            sub = dict(row)
            app_sub_phone = extract_phone_digits(sub.get('phone') or '')
            app_sub_email = (sub.get('email') or '').strip().lower()
            if len(app_sub_phone) == 10 or app_sub_email:
                cur.execute('''
                    SELECT id, employee_number FROM "Employees"
                    WHERE employment_status = 'Active' AND (
                        (%s <> '' AND RIGHT(REGEXP_REPLACE(COALESCE(phone, ''), '[^0-9]', '', 'g'), 10) = %s)
                        OR (%s <> '' AND LOWER(BTRIM(COALESCE(email, ''))) = %s)
                    )
                    LIMIT 1;
                ''', (app_sub_phone, app_sub_phone, app_sub_email, app_sub_email))
                active_w2_conflict = cur.fetchone()
                if active_w2_conflict:
                    return jsonify({
                        'status': 'error',
                        'code': 'ACTIVE_W2_DUAL_ENGAGEMENT_BLOCKED',
                        'message': (
                            f"Partner cannot be activated while {active_w2_conflict.get('employee_number') or 'an employee'} "
                            "is Active on W-2 payroll."
                        ),
                    }), 409
            if not (bool(sub.get('msa_signed')) and bool(sub.get('dwc83_signed'))):
                return jsonify({
                    'status': 'error',
                    'code': 'MISSING_EXECUTED_MSA_DWC83',
                    'message': 'Partner cannot be activated until both the Master Subcontractor Agreement (MSA) and Texas DWC Form-83 are signed.',
                }), 400
            has_w9 = bool(sub.get('w9_file_url') or sub.get('w9_status') == 'Verified')
            if not has_w9:
                return jsonify({
                    'status': 'error',
                    'code': 'MISSING_W9',
                    'message': 'Partner cannot be activated without a verified Form W-9 on file.',
                }), 400
            has_coi = bool(sub.get('coi_file_url') or sub.get('coi_status') == 'Verified')
            if not has_coi:
                return jsonify({
                    'status': 'error',
                    'code': 'MISSING_COI',
                    'message': 'Partner cannot be activated without a Certificate of Insurance (COI) on file.',
                }), 400
            coi_exp_val = sub.get('coi_expiration_date')
            if isinstance(coi_exp_val, str) and coi_exp_val.strip():
                try:
                    coi_exp_val = datetime.date.fromisoformat(coi_exp_val.strip()[:10])
                except Exception:
                    coi_exp_val = None
            if not coi_exp_val or coi_exp_val < datetime.date.today():
                return jsonify({
                    'status': 'error',
                    'code': 'EXPIRED_OR_MISSING_COI_DATE',
                    'message': 'Partner cannot be activated with a missing or expired Certificate of Insurance expiration date.',
                }), 400

            new_coi_status = 'Verified'
            new_w9_status = 'Verified'

            cur.execute('''
                UPDATE "SubcontractorPartners"
                SET status = 'Active Partner',
                    onboarding_status = 'Approved / Active',
                    w9_status = %s,
                    coi_status = %s,
                    updated_at = CURRENT_TIMESTAMP
                WHERE id = %s;
            ''', (new_w9_status, new_coi_status, id))

            cur.execute('''
                INSERT INTO "GlobalActivities" (parent_id, parent_type, activity_type, description, timestamp)
                VALUES (%s, 'Subcontractor', '1099 Partner Activated', %s, CURRENT_TIMESTAMP);
            ''', (
                id,
                f"1099 Partner {sub.get('company_name')} (SUB-#{int(id):04d}) verified and activated for project dispatch.",
            ))
            conn.commit()

            email_ok = False
            if sub.get('email'):
                from core.services.notification_service import send_subcontractor_approved_email
                email_ok, _ = send_subcontractor_approved_email(sub)

            return jsonify({
                'status': 'success',
                'subcontractor_id': id,
                'partner_status': 'Active Partner',
                'onboarding_status': 'Approved / Active',
                'coi_status': new_coi_status,
                'w9_status': new_w9_status,
                'email_sent': email_ok,
                'message': f"{sub.get('company_name')} verified and activated as an Active Partner."
            })
    finally:
        if conn: conn.close()


@crm_api_bp.route('/api/v1/workforce/subcontractors/<int:id>/request-correction', methods=['POST'])
@login_required
def api_request_subcontractor_correction(id):
    """
    Enterprise Compliance Correction Request (BUG-202):
    Sends a plain-English correction email (e.g., asking the partner to add
    HWB Cleaning Services LLC, P.O. Box 38465, Dallas, TX 75238 as Certificate Holder)
    with a refreshed 14-day onboarding portal link and logs the outreach.
    """
    import secrets
    data = request.get_json(silent=True) or {}
    requested_items = data.get('items') or []
    if isinstance(requested_items, str):
        requested_items = [requested_items]
    requested_items = [str(it).strip() for it in requested_items if str(it).strip()]
    custom_note = str(data.get('custom_note') or '').strip()
    if not requested_items and not custom_note:
        return jsonify({
            'status': 'error',
            'message': 'Please select at least one needed item or enter a short note.'
        }), 400

    conn = get_db(current_app.config['DATABASE_URL'])
    try:
        from database.schema_engine import ensure_subcontractor_onboarding_schema
        ensure_subcontractor_onboarding_schema(conn)
        with conn.cursor() as cur:
            cur.execute('SELECT * FROM "SubcontractorPartners" WHERE id = %s;', (id,))
            row = cur.fetchone()
            if not row:
                return jsonify({'status': 'error', 'message': 'Subcontractor not found'}), 404
            sub = dict(row)
            tok = sub.get('onboarding_token') or f"sub_{id}_{secrets.token_urlsafe(24)}"

            cur.execute('''
                UPDATE "SubcontractorPartners"
                SET onboarding_token = %s,
                    onboarding_token_expires_at = CURRENT_TIMESTAMP + INTERVAL '14 days',
                    onboarding_status = CASE
                        WHEN onboarding_status = 'Approved / Active' THEN onboarding_status
                        ELSE 'Correction Requested'
                    END,
                    updated_at = CURRENT_TIMESTAMP
                WHERE id = %s
                RETURNING onboarding_status;
            ''', (tok, id))
            st_row = cur.fetchone()
            new_stage = st_row['onboarding_status'] if isinstance(st_row, dict) else st_row[0]

            onboarding_url = f"https://www.hwbcleaning.com/onboard/subcontractor/{tok}"
            summary_items = '; '.join(requested_items) if requested_items else custom_note
            cur.execute('''
                INSERT INTO "GlobalActivities" (parent_id, parent_type, activity_type, description, timestamp)
                VALUES (%s, 'Subcontractor', 'Document Correction Requested', %s, CURRENT_TIMESTAMP);
            ''', (
                id,
                f"Requested document update from {sub.get('company_name')} ({sub.get('email') or 'no email'}): {summary_items[:280]}",
            ))
            conn.commit()
            try:
                from blueprints.operations import invalidate_operations_caches
                invalidate_operations_caches()
            except Exception:
                pass

            from core.services.notification_service import send_subcontractor_correction_email
            email_ok = False
            email_detail = 'No partner email on file — copy SMS message below'
            if sub.get('email'):
                email_ok, email_detail = send_subcontractor_correction_email(
                    {
                        'partner_id': id,
                        'company_name': sub.get('company_name'),
                        'contact_name': sub.get('contact_name'),
                        'email': sub.get('email'),
                        'onboarding_url': onboarding_url,
                    },
                    requested_items=requested_items,
                    custom_note=custom_note,
                )

            first_name = (sub.get('contact_name') or 'Partner').split()[0]
            sms_body = (
                f"HWB Cleaning Services: Hi {first_name}, quick update needed on your partner file "
                f"({summary_items[:120]}). Please list HWB Cleaning Services LLC, P.O. Box 38465, "
                f"Dallas, TX 75238 as Certificate Holder and upload here: {onboarding_url} "
                f"- Questions? Call (214) 586-0257."
            )
            return jsonify({
                'status': 'success',
                'subcontractor_id': id,
                'onboarding_status': new_stage,
                'onboarding_url': onboarding_url,
                'sms_body': sms_body,
                'email_sent': email_ok,
                'email_detail': email_detail,
                'message': (
                    f"Correction request emailed to {sub.get('email')}!"
                    if email_ok
                    else f"Correction request logged for {sub.get('company_name')} ({email_detail})."
                ),
            })
    finally:
        if conn: conn.close()


@crm_api_bp.route('/api/v1/workforce/subcontractors/scan-bounces', methods=['POST'])
@login_required
def api_scan_subcontractor_bounces():
    """
    Enterprise Email Bounce Detection (BUG-202):
    Scans the Microsoft Outlook inbox for recent 550/Undeliverable bounce messages
    over the last 30 days, matches failed addresses against "SubcontractorPartners".email,
    and flags bounced partner rows visibly via [Email Bounced: <addr>] in notes.
    """
    import msal
    import requests as http_requests
    from core.services.subcontractor_doc_extractor import upsert_subcontractor_note_tag

    cfg = current_app.config
    client_id = cfg.get("GRAPH_CLIENT_ID") or cfg.get("GRAPH_API_PROD_APPLICATION_ID") or os.environ.get("GRAPH_CLIENT_ID") or os.environ.get("GRAPH_API_PROD_APPLICATION_ID")
    client_secret = cfg.get("GRAPH_CLIENT_SECRET") or cfg.get("GRAPH_API_PROD_SECRET_VALUE") or os.environ.get("GRAPH_CLIENT_SECRET") or os.environ.get("GRAPH_API_PROD_SECRET_VALUE")
    tenant_id = cfg.get("GRAPH_TENANT_ID") or cfg.get("GRAPH_API_PROD_TENANT_ID") or os.environ.get("GRAPH_TENANT_ID") or os.environ.get("GRAPH_API_PROD_TENANT_ID")
    user_id = cfg.get("GRAPH_USER_ID") or os.environ.get("GRAPH_USER_ID") or "hdominguez@hwbcleaning.com"

    if not all([tenant_id, client_id, client_secret]):
        return jsonify({
            'status': 'warning',
            'matched_count': 0,
            'newly_flagged_count': 0,
            'bounced_partners': [],
            'message': 'Outlook inbox credentials are not configured in this environment.',
        }), 200

    try:
        authority = f"https://login.microsoftonline.com/{tenant_id}"
        app_msal = msal.ConfidentialClientApplication(client_id, authority=authority, client_credential=client_secret)
        token_res = app_msal.acquire_token_for_client(scopes=["https://graph.microsoft.com/.default"])
        access_token = token_res.get("access_token")
        if not access_token:
            return jsonify({
                'status': 'warning',
                'matched_count': 0,
                'newly_flagged_count': 0,
                'bounced_partners': [],
                'message': 'Unable to authenticate with Microsoft Outlook inbox right now.',
            }), 200

        since_iso = (dt_cls.utcnow() - datetime.timedelta(days=30)).strftime('%Y-%m-%dT%H:%M:%SZ')
        url = f"https://graph.microsoft.com/v1.0/users/{user_id}/mailFolders/Inbox/messages"
        params = {
            "$top": "100",
            "$select": "subject,from,receivedDateTime,bodyPreview,body",
            "$filter": f"receivedDateTime ge {since_iso}",
            "$orderby": "receivedDateTime desc",
        }
        resp = http_requests.get(url, headers={"Authorization": f"Bearer {access_token}"}, params=params, timeout=12)
        if resp.status_code != 200:
            return jsonify({
                'status': 'warning',
                'matched_count': 0,
                'newly_flagged_count': 0,
                'bounced_partners': [],
                'message': f'Outlook inbox scan returned HTTP {resp.status_code}.',
            }), 200

        messages = resp.json().get("value", []) or []
        bounced_emails = set()
        email_regex = re.compile(r'[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}')
        bounce_keywords = ('undeliverable', 'mail delivery subsystem', 'delivery has failed', '550 5.1.1', 'address not found', 'returned mail', 'delivery status notification')

        for msg in messages:
            subj = str(msg.get("subject") or "").lower()
            from_addr = str(((msg.get("from") or {}).get("emailAddress") or {}).get("address") or "").lower()
            preview = str(msg.get("bodyPreview") or "")
            body_txt = str(((msg.get("body") or {}).get("content")) or "")
            combined_low = f"{subj} {from_addr} {preview.lower()}"
            is_ndr = (
                any(kw in combined_low for kw in bounce_keywords)
                or 'postmaster@' in from_addr
                or 'mailer-daemon' in from_addr
            )
            if not is_ndr:
                continue
            for found_email in email_regex.findall(f"{preview} {body_txt}"):
                low_em = found_email.strip().lower()
                if not low_em or low_em.endswith('@hwbcleaning.com') or 'postmaster@' in low_em or 'mailer-daemon' in low_em or 'microsoft.com' in low_em or 'protection.outlook.com' in low_em:
                    continue
                bounced_emails.add(low_em)
    except Exception as scan_err:
        current_app.logger.warning(f"[SUBCONTRACTOR BOUNCE SCAN] Outlook scan warning: {scan_err}")
        return jsonify({
            'status': 'warning',
            'matched_count': 0,
            'newly_flagged_count': 0,
            'bounced_partners': [],
            'message': f'Outlook bounce scan could not complete: {scan_err}',
        }), 200

    conn = get_db(current_app.config['DATABASE_URL'])
    try:
        matched_partners = []
        newly_flagged = 0
        with conn.cursor() as cur:
            if bounced_emails:
                cur.execute('''
                    SELECT id, company_name, email, notes
                    FROM "SubcontractorPartners"
                    WHERE LOWER(BTRIM(COALESCE(email, ''))) = ANY(%s);
                ''', (list(bounced_emails),))
                rows = cur.fetchall()
                for r in rows:
                    pid = r['id']
                    p_email = (r.get('email') or '').strip()
                    p_notes = r.get('notes') or ''
                    already_tagged = '[email bounced:' in p_notes.lower()
                    new_notes = upsert_subcontractor_note_tag(p_notes, 'Email Bounced', p_email)
                    if not already_tagged or new_notes != p_notes:
                        cur.execute('''
                            UPDATE "SubcontractorPartners"
                            SET notes = %s, updated_at = CURRENT_TIMESTAMP
                            WHERE id = %s;
                        ''', (new_notes, pid))
                        if not already_tagged:
                            newly_flagged += 1
                            cur.execute('''
                                INSERT INTO "GlobalActivities" (parent_id, parent_type, activity_type, description, timestamp)
                                VALUES (%s, 'Subcontractor', 'Email Bounce Detected', %s, CURRENT_TIMESTAMP);
                            ''', (pid, f"Outlook 550 bounce detected for {r.get('company_name')} ({p_email}). Flagged for phone/SMS follow-up."))
                    matched_partners.append({
                        'id': pid,
                        'reference_code': f"SUB-#{int(pid):04d}",
                        'company_name': r.get('company_name'),
                        'email': p_email,
                    })
                conn.commit()
                if newly_flagged > 0:
                    try:
                        from blueprints.operations import invalidate_operations_caches
                        invalidate_operations_caches()
                    except Exception:
                        pass

        return jsonify({
            'status': 'success',
            'scanned_messages': len(messages),
            'matched_count': len(matched_partners),
            'newly_flagged_count': newly_flagged,
            'bounced_partners': matched_partners,
            'message': (
                f"Bounce scan complete: {len(matched_partners)} bounced partner email(s) found ({newly_flagged} newly flagged)."
                if matched_partners
                else f"Bounce scan complete ({len(messages)} inbox emails checked): zero bounced partner emails found."
            ),
        })
    finally:
        if conn: conn.close()


@crm_api_bp.route('/api/v1/workforce/subcontractors/review-mode', methods=['GET', 'POST'])
@login_required
def api_subcontractor_review_mode():
    """
    Gets or updates the Initial Registration Review Gate mode ('manual' vs 'automatic')
    determining whether new /work-with-us registrations receive the onboarding link
    automatically upon passing initial validation or wait for manual backoffice review.
    """
    conn = get_db(current_app.config['DATABASE_URL'])
    try:
        from database.schema_engine import ensure_subcontractor_onboarding_schema
        ensure_subcontractor_onboarding_schema(conn)
        with conn.cursor() as cur:
            if request.method == 'POST':
                data = request.get_json() or {}
                auto_enabled = bool(data.get('auto_review_enabled', False))
                val_str = 'true' if auto_enabled else 'false'
                cur.execute('''
                    INSERT INTO "SystemSettings" (key, value)
                    VALUES ('subcontractor_auto_review_enabled', %s)
                    ON CONFLICT (key) DO UPDATE SET
                        value = EXCLUDED.value;
                ''', (val_str,))
                conn.commit()
                return jsonify({
                    'status': 'success',
                    'auto_review_enabled': auto_enabled,
                    'mode_label': 'Automatic Initial Review Gate' if auto_enabled else 'Manual Backoffice Review Gate',
                })

            cur.execute('''
                SELECT value FROM "SystemSettings"
                WHERE key = 'subcontractor_auto_review_enabled'
                LIMIT 1;
            ''')
            row = cur.fetchone()
            val = str(row.get('value') if isinstance(row, dict) else (row[0] if row else 'false')).lower() == 'true'
            return jsonify({
                'status': 'success',
                'auto_review_enabled': val,
                'mode_label': 'Automatic Initial Review Gate' if val else 'Manual Backoffice Review Gate',
            })
    finally:
        if conn: conn.close()


@crm_api_bp.route('/api/v1/workforce/subcontractors/coi-watchdog', methods=['GET', 'POST'])
@login_required
def api_subcontractor_coi_watchdog():
    """
    Executes the Automated Certificate of Insurance (COI) Expiration Watchdog across all
    1099 Subcontractor Partners, automatically holding expired policies from dispatch
    and optionally dispatching renewal magic links.
    """
    conn = get_db(current_app.config['DATABASE_URL'])
    try:
        from database.schema_engine import ensure_subcontractor_onboarding_schema
        from core.services.subcontractor_doc_extractor import audit_subcontractor_coi_expirations
        ensure_subcontractor_onboarding_schema(conn)
        send_alerts = False
        if request.method == 'POST':
            data = request.get_json(silent=True) or {}
            send_alerts = bool(data.get('send_alerts', False))
        summary = audit_subcontractor_coi_expirations(
            conn, send_alerts=send_alerts, host_url=request.host_url.rstrip('/')
        )
        return jsonify({
            'status': 'success',
            'watchdog': summary,
            'message': (
                f"COI Watchdog complete: {summary['expired_count']} expired, "
                f"{summary['expiring_7d_count']} critical (<=7d), "
                f"{summary['expiring_30d_count']} warning (<=30d), "
                f"{summary['healthy_count']} active."
            ),
        })
    finally:
        if conn: conn.close()


@crm_api_bp.route('/api/v1/workforce/subcontractors/export-1099-nec', methods=['GET'])
@login_required
def api_export_subcontractors_1099_nec():
    """
    Year-End IRS Form 1099-NEC Batch Exporter:
    Decrypts AES-256 Fernet encrypted 9-digit TINs from w9_tin_encrypted for authorized
    accounting export, logs a forensic SecurityAuditLogs event, and returns CSV or JSON.
    """
    if getattr(current_user, 'role', '') == 'Sales':
        return jsonify({'status': 'error', 'message': '1099-NEC tax batch export is restricted to Executive & Finance personnel.'}), 403

    conn = get_db(current_app.config['DATABASE_URL'])
    try:
        from database.schema_engine import ensure_subcontractor_onboarding_schema
        from core.services.subcontractor_doc_extractor import decrypt_subcontractor_tin
        ensure_subcontractor_onboarding_schema(conn)
        with conn.cursor() as cur:
            cur.execute('''
                SELECT id, company_name, legal_entity_name, tax_classification,
                       ein_or_ssn, w9_ein_last4, w9_tin_encrypted,
                       street_address, city, state, zip_code,
                       contact_name, phone, email,
                       w9_status, coi_status, coi_expiration_date,
                       msa_signed, dwc83_signed, msa_signature_hash,
                       onboarding_status, status
                FROM "SubcontractorPartners"
                ORDER BY id ASC;
            ''')
            rows = [dict(r) for r in cur.fetchall()]

            user_label = getattr(current_user, 'username', 'admin')
            cur.execute('''
                INSERT INTO "GlobalActivities" (parent_id, parent_type, activity_type, description, timestamp)
                VALUES (1, 'System', '1099-NEC Tax Batch Export', %s, CURRENT_TIMESTAMP);
            ''', (f"Authorized 1099-NEC tax batch export ({len(rows)} partners) executed by {user_label}.",))
            conn.commit()

        log_security_event(
            event_category='DATA_LIFECYCLE',
            event_action='1099_NEC_TAX_BATCH_EXPORT',
            severity='WARNING',
            details={'row_count': len(rows), 'exported_by': getattr(current_user, 'username', 'admin')}
        )

        export_records = []
        for r in rows:
            decrypted_tin = decrypt_subcontractor_tin(
                r.get('w9_tin_encrypted'),
                fallback_tin=r.get('ein_or_ssn'),
                last4=r.get('w9_ein_last4'),
            )
            export_records.append({
                'partner_id': f"SUB-#{int(r['id']):04d}",
                'legal_entity_name_line1': r.get('legal_entity_name') or r.get('contact_name') or '',
                'business_name_dba_line2': r.get('company_name') or '',
                'tax_classification': r.get('tax_classification') or 'Pending W-9',
                'taxpayer_tin': decrypted_tin,
                'tin_last4': r.get('w9_ein_last4') or '',
                'street_address': r.get('street_address') or '',
                'city': r.get('city') or '',
                'state': r.get('state') or 'TX',
                'zip_code': r.get('zip_code') or '',
                'contact_name': r.get('contact_name') or '',
                'phone': r.get('phone') or '',
                'email': r.get('email') or '',
                'w9_status': r.get('w9_status') or 'Pending',
                'coi_status': r.get('coi_status') or 'Pending',
                'coi_expiration_date': r['coi_expiration_date'].isoformat() if hasattr(r.get('coi_expiration_date'), 'isoformat') else str(r.get('coi_expiration_date') or ''),
                'msa_dwc83_signed': 'Yes' if (r.get('msa_signed') and r.get('dwc83_signed')) else 'No',
                'msa_signature_hash': r.get('msa_signature_hash') or '',
                'onboarding_status': r.get('onboarding_status') or 'Initial Review',
            })

        if (request.args.get('format') or '').lower() == 'json':
            return jsonify({
                'status': 'success',
                'count': len(export_records),
                'records': export_records,
            })

        output = io.StringIO()
        writer = csv.writer(output)
        writer.writerow([
            'Partner ID', 'Legal Entity Name (W-9 Line 1)', 'Business Name / DBA (W-9 Line 2)',
            'Federal Tax Classification', 'Taxpayer ID (TIN / EIN / SSN)', 'TIN Last 4',
            'Street Address', 'City', 'State', 'ZIP Code',
            'Contact Name', 'Phone', 'Email',
            'W-9 Status', 'COI Status', 'COI Expiration Date',
            'MSA & TX DWC-83 Signed', 'SHA-256 Signature Fingerprint', 'Onboarding Stage'
        ])
        for rec in export_records:
            writer.writerow([
                rec['partner_id'], rec['legal_entity_name_line1'], rec['business_name_dba_line2'],
                rec['tax_classification'], rec['taxpayer_tin'], rec['tin_last4'],
                rec['street_address'], rec['city'], rec['state'], rec['zip_code'],
                rec['contact_name'], rec['phone'], rec['email'],
                rec['w9_status'], rec['coi_status'], rec['coi_expiration_date'],
                rec['msa_dwc83_signed'], rec['msa_signature_hash'], rec['onboarding_status']
            ])

        response = Response(output.getvalue(), mimetype='text/csv')
        response.headers['Content-Disposition'] = f'attachment; filename=hwb_1099_nec_batch_{datetime.datetime.now().strftime("%Y%m%d")}.csv'
        return response
    finally:
        if conn: conn.close()


# =========================================================================
# SigmaFidelity™ Human Resources & Payroll Management Engine
# Standard: HWB-QMS-7.6 / ISO 9001:2015 Clause 7.2 (Competence)
# =========================================================================

HR_VAULT_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), '..', 'vault', 'hr_documents'))
os.makedirs(HR_VAULT_DIR, exist_ok=True)


@crm_api_bp.route('/api/v1/hr/onboard', methods=['POST'])
@login_required
def api_hr_onboard_candidate():
    """
    Onboards a candidate into the Employees ledger.
    Can be linked to an existing JobApplicant or created fresh.
    Auto-generates employee_number (HWB-EMP-####).
    """
    data = request.get_json() or {}
    applicant_id = data.get('applicant_id')
    first_name = (data.get('first_name') or '').strip()
    last_name = (data.get('last_name') or '').strip()
    phone = clean_phone(data.get('phone') or '')
    email = (data.get('email') or '').strip()
    
    if not first_name or not last_name or not phone:
        return jsonify({'status': 'error', 'message': 'First name, last name, and phone are mandatory.'}), 400

    role = (data.get('primary_role') or 'Commercial Cleaning Technician').strip()
    employment_type = data.get('employment_type', 'W-2 Full-Time')
    employment_status = data.get('employment_status', 'Active')
    hire_date = data.get('hire_date') or dt_cls.now().strftime('%Y-%m-%d')
    pay_rate = float(data.get('pay_rate_hourly') or 16.00)
    overtime_rate = float(data.get('overtime_rate_hourly') or (pay_rate * 1.5))
    pay_frequency = data.get('pay_frequency', 'Bi-Weekly')
    primary_language = data.get('primary_language', 'Spanish')
    city = clean_city(data.get('city') or '')
    state = (data.get('state') or 'TX').strip()
    emergency_name = (data.get('emergency_contact_name') or '').strip()
    emergency_phone = clean_phone(data.get('emergency_contact_phone') or '')
    assigned_customer_id = data.get('assigned_customer_id') or None
    weekly_hours = float(data.get('weekly_hours_allocated') or 40.00)
    notes = (data.get('notes') or '').strip()
    raw_pos_id = data.get('job_position_id')
    job_position_id = None
    if raw_pos_id:
        try:
            job_position_id = int(raw_pos_id)
        except (ValueError, TypeError):
            job_position_id = None

    conn = get_db(current_app.config['DATABASE_URL'])
    try:
        from database.schema_engine import ensure_employee_onboarding_schema
        from core.services.employee_doc_extractor import generate_employee_onboarding_token
        ensure_employee_onboarding_schema(conn)
        with conn.cursor() as cur:
            if not job_position_id:
                cur.execute('SELECT id, title FROM "JobPositions" WHERE title ILIKE %s OR position_code = %s LIMIT 1;', (role, role))
                pos_row = cur.fetchone()
                if pos_row:
                    job_position_id = pos_row['id']

            from core.security import compute_tax_id_hmac, normalize_person_name_key
            phone_digits = extract_phone_digits(phone)
            clean_emp_email = clean_email(email) or email
            emp_email_norm = (clean_emp_email or '').strip().lower()
            emp_name_key = normalize_person_name_key(f"{first_name} {last_name}")

            # BUG-182: Hard-block Active Partner 1099 subcontractors; flag Vetting/Inactive 1099 crossovers
            if len(phone_digits) == 10 or emp_email_norm or emp_name_key:
                cur.execute('''
                    SELECT id, company_name, contact_name, legal_entity_name, msa_signer_name,
                           phone, email, status
                    FROM "SubcontractorPartners"
                    ORDER BY id ASC;
                ''')
                for sub_r in cur.fetchall():
                    s_phone = extract_phone_digits(sub_r.get('phone') or '')
                    s_email = (sub_r.get('email') or '').strip().lower()
                    s_names = {
                        normalize_person_name_key(sub_r.get('contact_name')),
                        normalize_person_name_key(sub_r.get('legal_entity_name')),
                        normalize_person_name_key(sub_r.get('msa_signer_name')),
                    }
                    s_names.discard('')
                    contact_match = bool(
                        (len(phone_digits) == 10 and s_phone == phone_digits)
                        or (emp_email_norm and s_email == emp_email_norm)
                    )
                    name_match = bool(emp_name_key and emp_name_key in s_names)
                    if (contact_match or name_match) and (sub_r.get('status') or '') == 'Active Partner':
                        return jsonify({
                            'status': 'error',
                            'code': 'ACTIVE_1099_DUAL_ENGAGEMENT_BLOCKED',
                            'message': (
                                f"Candidate matches Active 1099 Partner '{sub_r.get('company_name') or ''}' "
                                f"(SUB-#{int(sub_r['id']):04d}). Deactivate the 1099 partner record before onboarding to W-2 payroll."
                            ),
                        }), 409
                    if contact_match or name_match:
                        sub_tag = f"[CROSS-TRACK NOTICE: Matches 1099 SUB-#{int(sub_r['id']):04d} {sub_r.get('company_name') or ''}]"
                        if sub_tag not in notes:
                            notes = f"{notes} | {sub_tag}".strip(" |")
                        break

            raw_ssn_onboard = (
                data.get('social_security_number')
                or data.get('ssn')
                or data.get('ssn_plain')
                or ''
            ).strip()
            ssn_hmac_onboard = compute_tax_id_hmac(raw_ssn_onboard)

            existing_emp = None

            emp_lookup_cols = 'id, employee_number, notes, onboarding_token, onboarding_invited_at, onboarding_first_opened_at, onboarding_token_expires_at, onboarding_packet_signed'
            if applicant_id:
                cur.execute(f'SELECT {emp_lookup_cols} FROM "Employees" WHERE applicant_id = %s ORDER BY id ASC LIMIT 1;', (applicant_id,))
                existing_emp = cur.fetchone()

            if not existing_emp and phone_digits and len(phone_digits) == 10:
                cur.execute(f'''
                    SELECT {emp_lookup_cols} FROM "Employees"
                    WHERE RIGHT(REGEXP_REPLACE(COALESCE(phone, ''), '[^0-9]', '', 'g'), 10) = %s
                    ORDER BY id ASC LIMIT 1;
                ''', (phone_digits,))
                existing_emp = cur.fetchone()

            if not existing_emp and clean_emp_email:
                cur.execute(f'''
                    SELECT {emp_lookup_cols} FROM "Employees"
                    WHERE LOWER(TRIM(COALESCE(email, ''))) = LOWER(%s)
                    ORDER BY id ASC LIMIT 1;
                ''', (clean_emp_email,))
                existing_emp = cur.fetchone()

            if ssn_hmac_onboard:
                exclude_eid = existing_emp['id'] if existing_emp else -1
                cur.execute(
                    'SELECT id, employee_number FROM "Employees" WHERE ssn_hmac = %s AND id <> %s LIMIT 1;',
                    (ssn_hmac_onboard, exclude_eid),
                )
                dup_ssn_row = cur.fetchone()
                if dup_ssn_row:
                    return jsonify({
                        'status': 'error',
                        'code': 'DUPLICATE_SSN_DETECTED',
                        'employee_id': dup_ssn_row['id'],
                        'message': (
                            f"This Social Security Number is already registered to employee "
                            f"{dup_ssn_row.get('employee_number') or dup_ssn_row['id']}."
                        ),
                    }), 409

            if existing_emp:
                from blueprints.public import _is_onboarding_token_expired
                emp_id = existing_emp['id']
                emp_number = existing_emp['employee_number']
                existing_tok = existing_emp.get('onboarding_token')
                if not existing_tok or _is_onboarding_token_expired(dict(existing_emp)):
                    emp_token = f"emp_{emp_id}_{generate_employee_onboarding_token()}"
                else:
                    emp_token = existing_tok
                prev_notes = existing_emp.get('notes') or ''
                merged_notes = f"{prev_notes}\n[PROFILE UPDATED]: {notes}".strip() if notes else prev_notes
                dup_ssn_enc = None
                dup_ssn_l4 = None
                if raw_ssn_onboard:
                    d_ssn = re.sub(r'\D', '', raw_ssn_onboard)
                    if len(d_ssn) == 9:
                        dup_ssn_enc = encrypt_pii(f"{d_ssn[:3]}-{d_ssn[3:5]}-{d_ssn[5:]}")
                        dup_ssn_l4 = d_ssn[-4:]

                cur.execute('''
                    UPDATE "Employees"
                    SET applicant_id = COALESCE(%s, applicant_id),
                        first_name = COALESCE(NULLIF(%s, ''), first_name),
                        last_name = COALESCE(NULLIF(%s, ''), last_name),
                        phone = COALESCE(NULLIF(%s, ''), phone),
                        email = COALESCE(NULLIF(%s, ''), email),
                        employment_status = COALESCE(NULLIF(%s, ''), employment_status),
                        employment_type = COALESCE(NULLIF(%s, ''), employment_type),
                        primary_role = COALESCE(NULLIF(%s, ''), primary_role),
                        pay_rate_hourly = %s,
                        overtime_rate_hourly = %s,
                        pay_frequency = COALESCE(NULLIF(%s, ''), pay_frequency),
                        primary_language = COALESCE(NULLIF(%s, ''), primary_language),
                        emergency_contact_name = COALESCE(NULLIF(%s, ''), emergency_contact_name),
                        emergency_contact_phone = COALESCE(NULLIF(%s, ''), emergency_contact_phone),
                        address_city = COALESCE(NULLIF(%s, ''), address_city),
                        address_state = COALESCE(NULLIF(%s, ''), address_state),
                        assigned_customer_id = COALESCE(%s, assigned_customer_id),
                        weekly_hours_allocated = %s,
                        notes = %s,
                        job_position_id = COALESCE(%s, job_position_id),
                        ssn_encrypted = COALESCE(%s, ssn_encrypted),
                        ssn_last_four = COALESCE(%s, ssn_last_four),
                        ssn_hmac = COALESCE(%s, ssn_hmac),
                        onboarding_token = %s,
                        onboarding_first_opened_at = NULL,
                        onboarding_invited_at = CURRENT_TIMESTAMP,
                        onboarding_token_expires_at = CURRENT_TIMESTAMP + INTERVAL '7 days',
                        updated_at = NOW()
                    WHERE id = %s;
                ''', (
                    applicant_id, first_name, last_name, phone, clean_emp_email,
                    employment_status, employment_type, role,
                    pay_rate, overtime_rate, pay_frequency, primary_language,
                    emergency_name, emergency_phone, city, state,
                    assigned_customer_id, weekly_hours, merged_notes,
                    job_position_id, dup_ssn_enc, dup_ssn_l4, ssn_hmac_onboard,
                    emp_token, emp_id
                ))

                if applicant_id:
                    cur.execute('''
                        UPDATE "JobApplicants" 
                        SET status = 'Hired', notes = COALESCE(notes, '') || E'\n[ONBOARDED] Linked to existing ' || %s || E' (' || %s || E')'
                        WHERE id = %s;
                    ''', (role, emp_number, applicant_id))

                conn.commit()
                try:
                    from blueprints.operations import invalidate_operations_caches
                    invalidate_operations_caches()
                except Exception:
                    pass
                canonical_dup_url = f"https://www.hwbcleaning.com/onboard/employee/{emp_token}"
                return jsonify({
                    'status': 'already_registered',
                    'is_duplicate': True,
                    'employee_id': emp_id,
                    'employee_number': emp_number,
                    'onboarding_token': emp_token,
                    'onboarding_path': f"/onboard/employee/{emp_token}",
                    'onboarding_url': canonical_dup_url,
                    'message': f"Employee {first_name} {last_name} ({emp_number}) is already onboarded — existing profile updated."
                }), 200

            cur.execute('SELECT MAX(id) as max_id FROM "Employees";')
            max_row = cur.fetchone()
            next_id = (max_row['max_id'] or 0) + 1001
            emp_number = f"HWB-EMP-{next_id}"
            new_token = f"emp_{next_id}_{generate_employee_onboarding_token()}"

            ssn_enc_onboard = None
            ssn_l4_onboard = None
            if raw_ssn_onboard:
                digits_ssn = re.sub(r'\D', '', raw_ssn_onboard)
                if len(digits_ssn) == 9:
                    ssn_enc_onboard = encrypt_pii(f"{digits_ssn[:3]}-{digits_ssn[3:5]}-{digits_ssn[5:]}")
                    ssn_l4_onboard = digits_ssn[-4:]
                elif len(digits_ssn) >= 4:
                    ssn_enc_onboard = encrypt_pii(raw_ssn_onboard)
                    ssn_l4_onboard = digits_ssn[-4:]

            ack_ts = dt_cls.now() if data.get('job_description_acknowledged') else None

            cur.execute('''
                INSERT INTO "Employees" (
                    employee_number, applicant_id, first_name, last_name, phone, email,
                    hire_date, employment_status, employment_type, primary_role,
                    pay_rate_hourly, overtime_rate_hourly, pay_frequency, primary_language,
                    emergency_contact_name, emergency_contact_phone, address_city, address_state,
                    assigned_customer_id, weekly_hours_allocated, notes,
                    job_position_id, job_description_acknowledged_at,
                    onboarding_token, onboarding_token_expires_at, onboarding_invited_at, onboarding_first_opened_at, onboarding_status,
                    ssn_encrypted, ssn_last_four, ssn_hmac
                ) VALUES (
                    %s, %s, %s, %s, %s, %s,
                    %s, %s, %s, %s,
                    %s, %s, %s, %s,
                    %s, %s, %s, %s,
                    %s, %s, %s,
                    %s, %s,
                    %s, CURRENT_TIMESTAMP + INTERVAL '7 days', CURRENT_TIMESTAMP, NULL, 'Pending Onboarding',
                    %s, %s, %s
                ) RETURNING id, employee_number;
            ''', (
                emp_number, applicant_id, first_name, last_name, phone, clean_emp_email,
                hire_date, employment_status, employment_type, role,
                pay_rate, overtime_rate, pay_frequency, primary_language,
                emergency_name, emergency_phone, city, state,
                assigned_customer_id, weekly_hours, notes,
                job_position_id, ack_ts, new_token,
                ssn_enc_onboard, ssn_l4_onboard, ssn_hmac_onboard
            ))
            new_emp = cur.fetchone()

            if applicant_id:
                cur.execute('''
                    UPDATE "JobApplicants" 
                    SET status = 'Hired', notes = COALESCE(notes, '') || E'\n[ONBOARDED] Hired as ' || %s || E' (' || %s || E')'
                    WHERE id = %s;
                ''', (role, emp_number, applicant_id))

            conn.commit()
            try:
                from blueprints.operations import invalidate_operations_caches
                invalidate_operations_caches()
            except Exception:
                pass

            canonical_new_url = f"https://www.hwbcleaning.com/onboard/employee/{new_token}"
            if clean_emp_email:
                try:
                    from core.services.notification_service import send_employee_onboarding_invite_email
                    send_employee_onboarding_invite_email({
                        'id': new_emp['id'],
                        'employee_number': new_emp['employee_number'],
                        'first_name': first_name,
                        'last_name': last_name,
                        'email': clean_emp_email,
                        'phone': phone,
                        'primary_role': role,
                        'onboarding_token': new_token,
                        'onboarding_url': canonical_new_url,
                    })
                except Exception:
                    pass

            return jsonify({
                'status': 'success',
                'is_duplicate': False,
                'employee_id': new_emp['id'],
                'employee_number': new_emp['employee_number'],
                'onboarding_token': new_token,
                'onboarding_path': f"/onboard/employee/{new_token}",
                'onboarding_url': canonical_new_url,
                'message': f"Employee {first_name} {last_name} ({new_emp['employee_number']}) onboarded successfully."
            }), 201
    finally:
        if conn: conn.close()


@crm_api_bp.route('/api/v1/hr/employees', methods=['GET'])
@login_required
def api_get_employees():
    """Retrieve all employees with optional role, status, or search filters."""
    status_filter = request.args.get('status')
    role_filter = request.args.get('role')
    search_q = (request.args.get('q') or '').strip().lower()

    conn = get_db(current_app.config['DATABASE_URL'])
    try:
        from database.schema_engine import ensure_employee_onboarding_schema
        ensure_employee_onboarding_schema(conn)
        with conn.cursor() as cur:
            query = '''
                SELECT e.*, c.company_name as assigned_facility_name,
                       jp.position_code as job_position_code, jp.title as job_position_title,
                       jp.hourly_min as job_position_hourly_min, jp.hourly_max as job_position_hourly_max,
                       (SELECT COUNT(*) FROM "EmployeeDocuments" d WHERE d.employee_id = e.id) as document_count
                FROM "Employees" e
                LEFT JOIN "Customers" c ON e.assigned_customer_id = c.customer_id
                LEFT JOIN "JobPositions" jp ON e.job_position_id = jp.id
                WHERE 1=1
            '''
            params = []
            if status_filter:
                query += ' AND e.employment_status = %s'
                params.append(status_filter)
            if role_filter:
                query += ' AND e.primary_role = %s'
                params.append(role_filter)
            if search_q:
                query += ' AND (LOWER(e.first_name) LIKE %s OR LOWER(e.last_name) LIKE %s OR LOWER(e.employee_number) LIKE %s OR LOWER(e.phone) LIKE %s)'
                like_term = f"%{search_q}%"
                params.extend([like_term, like_term, like_term, like_term])

            query += ' ORDER BY e.created_at DESC;'
            cur.execute(query, tuple(params))
            raw_rows = cur.fetchall()
            rows = []
            for r in raw_rows:
                s_row = serialize_row(r)
                # Security Sanitize: Zero plaintext leaks
                s_row.pop('ssn_encrypted', None)
                s_row.pop('direct_deposit_account_encrypted', None)
                s_row['has_ssn'] = bool(r.get('ssn_last_four'))
                s_row['ssn_masked'] = mask_ssn(last_four=r.get('ssn_last_four')) if r.get('ssn_last_four') else ''
                s_row['ssn_last_four'] = r.get('ssn_last_four') or ''
                if r.get('direct_deposit_account_last_four'):
                    s_row['direct_deposit_account_masked'] = mask_account(last_four=r.get('direct_deposit_account_last_four'))
                elif r.get('direct_deposit_account'):
                    s_row['direct_deposit_account_masked'] = mask_account(raw_acc=r.get('direct_deposit_account'))
                else:
                    s_row['direct_deposit_account_masked'] = ''
                s_row['direct_deposit_account'] = s_row['direct_deposit_account_masked']
                rows.append(s_row)
            return jsonify({'status': 'success', 'count': len(rows), 'employees': rows})
    finally:
        if conn: conn.close()


@crm_api_bp.route('/api/v1/hr/employees/<int:id>', methods=['GET', 'PATCH', 'DELETE'])
@login_required
def api_manage_employee(id):
    """View, update, or terminate an employee record."""
    conn = get_db(current_app.config['DATABASE_URL'])
    try:
        from database.schema_engine import ensure_employee_onboarding_schema
        ensure_employee_onboarding_schema(conn)
        with conn.cursor() as cur:
            if request.method == 'GET':
                cur.execute('''
                    SELECT e.*, c.company_name as assigned_facility_name,
                           jp.position_code as job_position_code, jp.title as job_position_title,
                           jp.department as job_position_department, jp.reports_to as job_position_reports_to,
                           jp.summary as job_position_summary, jp.key_responsibilities as job_position_responsibilities,
                           jp.required_competencies as job_position_competencies, jp.required_experience as job_position_experience,
                           jp.required_certifications as job_position_certifications, jp.physical_demands as job_position_physical_demands,
                           jp.work_environment as job_position_work_environment, jp.hourly_min as job_position_hourly_min,
                           jp.hourly_max as job_position_hourly_max, jp.sop_template_id as job_position_sop_id
                    FROM "Employees" e
                    LEFT JOIN "Customers" c ON e.assigned_customer_id = c.customer_id
                    LEFT JOIN "JobPositions" jp ON e.job_position_id = jp.id
                    WHERE e.id = %s;
                ''', (id,))
                emp = cur.fetchone()
                if not emp:
                    return jsonify({'status': 'error', 'message': 'Employee not found'}), 404
                
                cur.execute('''
                    SELECT id, employee_id, applicant_id, document_type, file_name, file_path,
                           file_size, mime_type, verification_status, expiration_date,
                           verified_by, verified_at, notes, created_at,
                           version_number, is_current, sha256_checksum, storage_provider,
                           extracted_json, uploaded_by,
                           (encrypted_payload IS NOT NULL) AS has_encrypted_vault
                    FROM "EmployeeDocuments"
                    WHERE employee_id = %s
                    ORDER BY is_current DESC, created_at DESC;
                ''', (id,))
                docs = [serialize_row(d) for d in cur.fetchall()]

                emp_data = serialize_row(emp)
                emp_data['documents'] = docs
                # PII Vault Serialization (SOC 2 / ISO 27001)
                emp_data.pop('ssn_encrypted', None)
                emp_data.pop('direct_deposit_account_encrypted', None)
                emp_data['has_ssn'] = bool(emp.get('ssn_last_four'))
                emp_data['ssn_last_four'] = emp.get('ssn_last_four') or ''
                emp_data['ssn_masked'] = mask_ssn(last_four=emp.get('ssn_last_four')) if emp.get('ssn_last_four') else ''
                if emp.get('direct_deposit_account_last_four'):
                    emp_data['direct_deposit_account_masked'] = mask_account(last_four=emp.get('direct_deposit_account_last_four'))
                elif emp.get('direct_deposit_account'):
                    emp_data['direct_deposit_account_masked'] = mask_account(raw_acc=emp.get('direct_deposit_account'))
                else:
                    emp_data['direct_deposit_account_masked'] = ''
                emp_data['direct_deposit_account'] = emp_data['direct_deposit_account_masked']
                return jsonify({'status': 'success', 'employee': emp_data})

            elif request.method == 'DELETE':
                cur.execute('SELECT id, applicant_id, employment_status, first_name, last_name, email, employee_number FROM "Employees" WHERE id = %s;', (id,))
                emp_del = cur.fetchone()
                if not emp_del:
                    return jsonify({'status': 'error', 'message': 'Employee not found'}), 404

                purge_mode = str(request.args.get('purge') or '').strip().lower() in ('1', 'true', 'yes')
                if purge_mode:
                    restore_token = _create_delete_snapshot(cur, 'employee', 'Employees', 'id', [id])
                    try:
                        cur.execute('UPDATE "WorkOrders" SET assigned_technician_id = NULL WHERE assigned_technician_id = %s;', (id,))
                        cur.execute('UPDATE "WorkOrders" SET crew_lead_id = NULL WHERE crew_lead_id = %s;', (id,))
                        cur.execute('UPDATE "AcademyEnrollments" SET employee_id = NULL WHERE employee_id = %s;', (id,))
                        cur.execute('DELETE FROM "EmployeeDocuments" WHERE employee_id = %s;', (id,))
                    except Exception:
                        pass
                    cur.execute('DELETE FROM "Employees" WHERE id = %s;', (id,))
                    conn.commit()
                    try:
                        from blueprints.operations import invalidate_operations_caches
                        invalidate_operations_caches()
                    except Exception:
                        pass
                    return jsonify({
                        'status': 'success',
                        'action': 'purged',
                        'deleted_id': id,
                        'restore_token': restore_token,
                        'message': f"Employee #{id} ({emp_del.get('first_name') or ''} {emp_del.get('last_name') or ''}) permanently removed."
                    })

                cur.execute('''
                    UPDATE "Employees" 
                    SET employment_status = 'Terminated',
                        badge_status = 'Revoked',
                        termination_date = CURRENT_DATE,
                        onboarding_token_expires_at = CURRENT_TIMESTAMP - INTERVAL '1 second',
                        updated_at = CURRENT_TIMESTAMP
                    WHERE id = %s;
                ''', (id,))
                if emp_del.get('applicant_id'):
                    cur.execute('''
                        UPDATE "JobApplicants"
                        SET status = 'Terminated', updated_at = CURRENT_TIMESTAMP
                        WHERE id = %s;
                    ''', (emp_del['applicant_id'],))
                del_email_norm = (emp_del.get('email') or '').strip().lower()
                cur.execute('''
                    UPDATE "AcademyEnrollments"
                    SET magic_token = NULL,
                        status = CASE WHEN status = 'PASSED' THEN status ELSE 'REVOKED' END,
                        updated_at = CURRENT_TIMESTAMP
                    WHERE employee_id = %s
                       OR (%s <> '' AND LOWER(BTRIM(COALESCE(student_email, ''))) = %s);
                ''', (id, del_email_norm, del_email_norm))
                if del_email_norm:
                    cur.execute('''
                        UPDATE "Users"
                        SET status = 'Suspended'
                        WHERE LOWER(BTRIM(COALESCE(email, ''))) = %s
                          AND COALESCE(role, '') NOT IN ('Executive', 'Admin')
                          AND LOWER(username) NOT IN ('admin', 'hdominguez', 'humberto', 'humbertoed', 'mrondinella');
                    ''', (del_email_norm,))
                conn.commit()
                try:
                    from blueprints.operations import invalidate_operations_caches
                    invalidate_operations_caches()
                except Exception:
                    pass
                return jsonify({
                    'status': 'success',
                    'action': 'terminated',
                    'employment_status': 'Terminated',
                    'badge_status': 'Revoked',
                    'message': f'Employee #{id} marked Terminated and badge revoked.'
                })

            elif request.method == 'PATCH':
                data = request.get_json() or {}
                cur.execute('SELECT * FROM "Employees" WHERE id = %s;', (id,))
                emp = cur.fetchone()
                if not emp:
                    return jsonify({'status': 'error', 'message': 'Employee not found'}), 404

                from core.security import compute_tax_id_hmac
                first_name = data.get('first_name', emp['first_name'])
                last_name = data.get('last_name', emp['last_name'])
                phone = clean_phone(data.get('phone', emp['phone']))
                email = (
                    (clean_email(data.get('email'), allow_internal=True) or (data.get('email') or '').strip())
                    if 'email' in data
                    else emp['email']
                )
                primary_role = data.get('primary_role', emp['primary_role'])
                employment_status = data.get('employment_status', emp['employment_status'])

                patch_emp_phone_digits = extract_phone_digits(phone or '')
                patch_emp_email_norm = (email or '').strip().lower()
                if len(patch_emp_phone_digits) == 10 or patch_emp_email_norm:
                    cur.execute('''
                        SELECT id, employee_number, first_name, last_name FROM "Employees"
                        WHERE id <> %s AND (
                            (%s <> '' AND RIGHT(REGEXP_REPLACE(COALESCE(phone, ''), '[^0-9]', '', 'g'), 10) = %s)
                            OR (%s <> '' AND LOWER(BTRIM(COALESCE(email, ''))) = %s)
                        )
                        LIMIT 1;
                    ''', (id, patch_emp_phone_digits, patch_emp_phone_digits, patch_emp_email_norm, patch_emp_email_norm))
                    dup_emp_row = cur.fetchone()
                    if dup_emp_row:
                        return jsonify({
                            'status': 'error',
                            'code': 'DUPLICATE_CONTACT_DETECTED',
                            'message': (
                                f"Another employee record ({dup_emp_row.get('employee_number') or dup_emp_row['id']}) "
                                "already uses this phone number or email address."
                            ),
                        }), 409

                    if employment_status == 'Active':
                        cur.execute('''
                            SELECT id, company_name FROM "SubcontractorPartners"
                            WHERE status = 'Active Partner' AND (
                                (%s <> '' AND RIGHT(REGEXP_REPLACE(COALESCE(phone, ''), '[^0-9]', '', 'g'), 10) = %s)
                                OR (%s <> '' AND LOWER(BTRIM(COALESCE(email, ''))) = %s)
                            )
                            LIMIT 1;
                        ''', (patch_emp_phone_digits, patch_emp_phone_digits, patch_emp_email_norm, patch_emp_email_norm))
                        active_sub_conflict = cur.fetchone()
                        if active_sub_conflict:
                            return jsonify({
                                'status': 'error',
                                'code': 'ACTIVE_1099_DUAL_ENGAGEMENT_BLOCKED',
                                'message': (
                                    f"Employee cannot be set Active while '{active_sub_conflict.get('company_name') or ''}' "
                                    f"(SUB-#{int(active_sub_conflict['id']):04d}) is an Active Partner."
                                ),
                            }), 409
                employment_type = data.get('employment_type', emp['employment_type'])
                pay_rate = float(data.get('pay_rate_hourly', emp['pay_rate_hourly']))
                overtime_rate = float(data.get('overtime_rate_hourly', emp['overtime_rate_hourly']))
                primary_language = data.get('primary_language', emp['primary_language'])
                weekly_hours = float(data.get('weekly_hours_allocated', emp['weekly_hours_allocated']))
                emergency_name = data.get('emergency_contact_name', emp['emergency_contact_name'])
                emergency_phone = clean_phone(data.get('emergency_contact_phone', emp['emergency_contact_phone']))
                city = clean_city(data.get('address_city', emp['address_city']))
                street = data.get('address_street', emp.get('address_street'))
                zip_code = clean_zip(data.get('address_zip', emp.get('address_zip')))
                pay_frequency = data.get('pay_frequency', emp.get('pay_frequency') or 'Bi-Weekly')
                notes = data.get('notes', emp['notes'])

                # Assigned facility handle null/empty
                if 'assigned_customer_id' in data:
                    raw_cust = data.get('assigned_customer_id')
                    assigned_customer_id = int(raw_cust) if raw_cust not in (None, '', 0, '0') else None
                else:
                    assigned_customer_id = emp.get('assigned_customer_id')

                # Helper date/string cleaners
                def clean_date_field(val):
                    if val is None or str(val).strip() == '':
                        return None
                    return str(val).strip()

                def clean_str_field(val):
                    if val is None:
                        return None
                    s = str(val).strip()
                    return s if s else None

                # Lifecycle, W-4, and Compliance Fields
                w4_filing_status = clean_str_field(data.get('w4_filing_status')) or emp.get('w4_filing_status') or 'Single'
                w4_step2_multiple_jobs = bool(data.get('w4_step2_multiple_jobs', emp.get('w4_step2_multiple_jobs') or False))
                try:
                    w4_step3_dependents = float(data.get('w4_step3_dependents', emp.get('w4_step3_dependents') or 0.0) or 0.0)
                except (ValueError, TypeError):
                    w4_step3_dependents = 0.0
                try:
                    w4_step4c_extra_withholding = float(data.get('w4_step4c_extra_withholding', emp.get('w4_step4c_extra_withholding') or 0.0) or 0.0)
                except (ValueError, TypeError):
                    w4_step4c_extra_withholding = 0.0

                pto_start_date = clean_date_field(data['pto_start_date']) if 'pto_start_date' in data else emp.get('pto_start_date')
                pto_end_date = clean_date_field(data['pto_end_date']) if 'pto_end_date' in data else emp.get('pto_end_date')
                termination_reason = clean_str_field(data['termination_reason']) if 'termination_reason' in data else emp.get('termination_reason')

                if 'eligible_for_rehire' in data:
                    eligible_for_rehire = bool(data['eligible_for_rehire'])
                else:
                    eligible_for_rehire = True if emp.get('eligible_for_rehire') is None else bool(emp.get('eligible_for_rehire'))

                state_id_number = clean_str_field(data['state_id_number']) if 'state_id_number' in data else emp.get('state_id_number')
                state_id_expiration = clean_date_field(data['state_id_expiration']) if 'state_id_expiration' in data else emp.get('state_id_expiration')
                dps_clearance_date = clean_date_field(data['dps_clearance_date']) if 'dps_clearance_date' in data else emp.get('dps_clearance_date')
                i9_verification_date = clean_date_field(data['i9_verification_date']) if 'i9_verification_date' in data else emp.get('i9_verification_date')
                direct_deposit_bank = clean_str_field(data['direct_deposit_bank']) if 'direct_deposit_bank' in data else emp.get('direct_deposit_bank')
                direct_deposit_routing = clean_str_field(data['direct_deposit_routing']) if 'direct_deposit_routing' in data else emp.get('direct_deposit_routing')

                # PII Vault Handling: Social Security Number / ITIN
                raw_ssn = None
                if 'social_security_number' in data:
                    raw_ssn = clean_str_field(data.get('social_security_number'))
                elif 'ssn' in data:
                    raw_ssn = clean_str_field(data.get('ssn'))

                ssn_hmac = emp.get('ssn_hmac')
                if raw_ssn is not None:
                    # Check if user entered an unmasked SSN
                    if raw_ssn and not raw_ssn.startswith('***') and not raw_ssn.startswith('•••'):
                        digits = re.sub(r'\D', '', raw_ssn)
                        if len(digits) == 9:
                            ssn_hmac = compute_tax_id_hmac(digits)
                            if ssn_hmac:
                                cur.execute(
                                    'SELECT id, employee_number FROM "Employees" WHERE ssn_hmac = %s AND id <> %s LIMIT 1;',
                                    (ssn_hmac, id),
                                )
                                dup_ssn_emp = cur.fetchone()
                                if dup_ssn_emp:
                                    return jsonify({
                                        'status': 'error',
                                        'code': 'DUPLICATE_SSN_DETECTED',
                                        'message': (
                                            f"This Social Security Number is already registered to employee "
                                            f"{dup_ssn_emp.get('employee_number') or dup_ssn_emp['id']}."
                                        ),
                                    }), 409
                            formatted_ssn = f"{digits[:3]}-{digits[3:5]}-{digits[5:]}"
                            ssn_encrypted = encrypt_pii(formatted_ssn)
                            ssn_last_four = digits[-4:]
                        elif len(digits) >= 4:
                            ssn_encrypted = encrypt_pii(raw_ssn)
                            ssn_last_four = digits[-4:]
                            ssn_hmac = None
                        else:
                            ssn_encrypted = None
                            ssn_last_four = None
                            ssn_hmac = None
                    elif raw_ssn == '':
                        ssn_encrypted = None
                        ssn_last_four = None
                        ssn_hmac = None
                    else:
                        ssn_encrypted = emp.get('ssn_encrypted')
                        ssn_last_four = emp.get('ssn_last_four')
                else:
                    ssn_encrypted = emp.get('ssn_encrypted')
                    ssn_last_four = emp.get('ssn_last_four')

                # PII Vault Handling: Direct Deposit Account
                if 'direct_deposit_account' in data:
                    raw_dda = clean_str_field(data.get('direct_deposit_account'))
                    if raw_dda and not raw_dda.startswith('••••') and not raw_dda.startswith('****'):
                        dda_clean = re.sub(r'\s', '', raw_dda)
                        direct_deposit_account_encrypted = encrypt_pii(dda_clean)
                        direct_deposit_account_last_four = dda_clean[-4:] if len(dda_clean) >= 4 else dda_clean
                        direct_deposit_account = mask_account(raw_acc=dda_clean)
                    elif raw_dda == '':
                        direct_deposit_account_encrypted = None
                        direct_deposit_account_last_four = None
                        direct_deposit_account = None
                    else:
                        direct_deposit_account_encrypted = emp.get('direct_deposit_account_encrypted')
                        direct_deposit_account_last_four = emp.get('direct_deposit_account_last_four')
                        direct_deposit_account = emp.get('direct_deposit_account')
                else:
                    direct_deposit_account_encrypted = emp.get('direct_deposit_account_encrypted')
                    direct_deposit_account_last_four = emp.get('direct_deposit_account_last_four')
                    direct_deposit_account = emp.get('direct_deposit_account')

                # Automated Security Lockout Protocol (Poka-Yoke)
                badge_status = data.get('badge_status', emp.get('badge_status') or 'Active')
                termination_date = emp.get('termination_date')

                if employment_status in ['Terminated', 'Fired']:
                    badge_status = 'Revoked'
                    if not termination_date:
                        termination_date = datetime.date.today()
                    # Revoke candidate in JobApplicants table if linked
                    if emp.get('applicant_id'):
                        cur.execute('''
                            UPDATE "JobApplicants" 
                            SET status = 'Terminated', updated_at = CURRENT_TIMESTAMP 
                            WHERE id = %s;
                        ''', (emp['applicant_id'],))
                    cur.execute('''
                        UPDATE "AcademyEnrollments"
                        SET magic_token = NULL,
                            status = CASE WHEN status = 'PASSED' THEN status ELSE 'REVOKED' END,
                            updated_at = CURRENT_TIMESTAMP
                        WHERE employee_id = %s
                           OR (%s <> '' AND LOWER(BTRIM(COALESCE(student_email, ''))) = %s);
                    ''', (id, patch_emp_email_norm, patch_emp_email_norm))
                    if patch_emp_email_norm:
                        cur.execute('''
                            UPDATE "Users"
                            SET status = 'Suspended'
                            WHERE LOWER(BTRIM(COALESCE(email, ''))) = %s
                              AND COALESCE(role, '') NOT IN ('Executive', 'Admin')
                              AND LOWER(username) NOT IN ('admin', 'hdominguez', 'humberto', 'humbertoed', 'mrondinella');
                        ''', (patch_emp_email_norm,))
                elif employment_status in ['On Leave', 'Suspended']:
                    badge_status = 'Suspended'
                elif employment_status == 'Active':
                    badge_status = 'Active'

                raw_job_pos_id = data.get('job_position_id')
                if raw_job_pos_id is not None:
                    try:
                        job_position_id = int(raw_job_pos_id) if raw_job_pos_id else None
                    except (ValueError, TypeError):
                        job_position_id = emp.get('job_position_id')
                else:
                    job_position_id = emp.get('job_position_id')

                if data.get('job_description_acknowledged'):
                    job_description_acknowledged_at = dt_cls.now()
                else:
                    job_description_acknowledged_at = emp.get('job_description_acknowledged_at')

                revoke_portal_token = employment_status in ('Terminated', 'Fired', 'Suspended') or badge_status == 'Revoked'

                cur.execute('''
                    UPDATE "Employees" SET
                        first_name = %s, last_name = %s, phone = %s, email = %s,
                        primary_role = %s, employment_status = %s, employment_type = %s,
                        pay_rate_hourly = %s, overtime_rate_hourly = %s, primary_language = %s,
                        assigned_customer_id = %s, weekly_hours_allocated = %s,
                        emergency_contact_name = %s, emergency_contact_phone = %s,
                        address_street = %s, address_city = %s, address_zip = %s,
                        pay_frequency = %s, notes = %s,
                        w4_filing_status = %s, w4_step2_multiple_jobs = %s,
                        w4_step3_dependents = %s, w4_step4c_extra_withholding = %s,
                        pto_start_date = %s, pto_end_date = %s,
                        termination_reason = %s, eligible_for_rehire = %s,
                        badge_status = %s, termination_date = %s,
                        state_id_number = %s, state_id_expiration = %s,
                        dps_clearance_date = %s, i9_verification_date = %s,
                        direct_deposit_bank = %s, direct_deposit_routing = %s,
                        direct_deposit_account = %s,
                        ssn_encrypted = %s, ssn_last_four = %s, ssn_hmac = %s,
                        direct_deposit_account_encrypted = %s, direct_deposit_account_last_four = %s,
                        job_position_id = %s, job_description_acknowledged_at = %s,
                        onboarding_token_expires_at = CASE WHEN %s THEN CURRENT_TIMESTAMP - INTERVAL '1 second' ELSE onboarding_token_expires_at END,
                        updated_at = CURRENT_TIMESTAMP
                    WHERE id = %s;
                ''', (
                    first_name, last_name, phone, email,
                    primary_role, employment_status, employment_type,
                    pay_rate, overtime_rate, primary_language,
                    assigned_customer_id, weekly_hours,
                    emergency_name, emergency_phone,
                    street, city, zip_code,
                    pay_frequency, notes,
                    w4_filing_status, w4_step2_multiple_jobs,
                    w4_step3_dependents, w4_step4c_extra_withholding,
                    pto_start_date, pto_end_date,
                    termination_reason, eligible_for_rehire,
                    badge_status, termination_date,
                    state_id_number, state_id_expiration,
                    dps_clearance_date, i9_verification_date,
                    direct_deposit_bank, direct_deposit_routing,
                    direct_deposit_account,
                    ssn_encrypted, ssn_last_four, ssn_hmac,
                    direct_deposit_account_encrypted, direct_deposit_account_last_four,
                    job_position_id, job_description_acknowledged_at,
                    revoke_portal_token,
                    id
                ))
                conn.commit()
                try:
                    from blueprints.operations import invalidate_operations_caches
                    invalidate_operations_caches()
                except Exception:
                    pass
                return jsonify({
                    'status': 'success',
                    'id': id,
                    'badge_status': badge_status,
                    'has_ssn': bool(ssn_last_four),
                    'ssn_masked': mask_ssn(last_four=ssn_last_four) if ssn_last_four else '',
                    'direct_deposit_account_masked': mask_account(last_four=direct_deposit_account_last_four) if direct_deposit_account_last_four else '',
                    'message': f'Employee #{id} ({first_name} {last_name}) updated successfully.'
                })
    finally:
        if conn: conn.close()


@crm_api_bp.route('/api/v1/hr/employees/<int:id>/reveal-ssn', methods=['POST'])
@login_required
def api_reveal_employee_ssn(id):
    """
    Enterprise PII Reveal Protocol (SOC 2 / ISO 27001):
    Allows authorized administrators to decrypt and view an employee's Social Security Number
    with mandatory audit logging to GlobalActivities and automatic 30-second client-side remasking.
    """
    if current_user.role not in ['Executive', 'Admin', 'Operations']:
        log_security_violation(current_user.id, current_user.username, current_user.role, request.path, request.method)
        return jsonify({'status': 'error', 'message': 'Unauthorized to view sensitive identification data.'}), 403

    conn = get_db(current_app.config['DATABASE_URL'])
    try:
        with conn.cursor() as cur:
            cur.execute('SELECT id, first_name, last_name, ssn_encrypted, ssn_last_four FROM "Employees" WHERE id = %s;', (id,))
            emp = cur.fetchone()
            if not emp:
                return jsonify({'status': 'error', 'message': 'Employee not found'}), 404

            ssn_encrypted = emp.get('ssn_encrypted')
            if not ssn_encrypted:
                return jsonify({'status': 'error', 'message': 'No Social Security Number on file for this employee.'}), 404

            client_ip = request.headers.get('X-Forwarded-For', request.remote_addr)
            log_sensitive_access(
                user_id=current_user.id,
                username=current_user.username,
                employee_id=id,
                field_name='Social Security Number',
                ip_address=client_ip
            )

            decrypted_ssn = decrypt_pii(ssn_encrypted)
            if not decrypted_ssn:
                return jsonify({'status': 'error', 'message': 'Cryptographic decryption failed.'}), 500

            return jsonify({
                'status': 'success',
                'ssn': decrypted_ssn,
                'ssn_last_four': emp.get('ssn_last_four'),
                'remask_seconds': 30,
                'message': 'Decrypted SSN revealed. View will automatically lock and re-mask in 30 seconds.'
            })
    finally:
        if conn:
            conn.close()


@crm_api_bp.route('/api/v1/hr/employees/<int:id>/documents', methods=['POST'])
@login_required
def api_upload_employee_document(id):
    """
    Securely uploads, auto-extracts (Form W-4, Form I-9, State ID, Voided Check),
    auto-populates the Employees record, and deposits the encrypted document into
    the PostgreSQL EmployeeDocuments BYTEA Vault.
    """
    if 'document' not in request.files:
        return jsonify({'status': 'error', 'message': 'No document file provided.'}), 400

    file = request.files['document']
    doc_type = (request.form.get('document_type') or 'Form I-9').strip()
    notes = (request.form.get('notes') or '').strip()
    expiration_date = request.form.get('expiration_date') or None

    if file.filename == '':
        return jsonify({'status': 'error', 'message': 'Empty file selected.'}), 400

    filename = secure_filename(file.filename)
    raw_bytes = file.read()
    if not raw_bytes:
        return jsonify({'status': 'error', 'message': 'Uploaded file is empty.'}), 400

    from core.security import inspect_and_sanitize_file_upload
    airlock = inspect_and_sanitize_file_upload(file.filename, raw_bytes)
    if not airlock.get('allowed'):
        return jsonify({
            'status': 'error',
            'code': 'SEC11_FILE_AIRLOCK_REJECTED',
            'message': f"Security check blocked file upload: {airlock.get('rejection_reason')}",
        }), 400

    mime_type = file.mimetype or 'application/pdf'
    client_ip = request.headers.get('X-Forwarded-For', request.remote_addr or '127.0.0.1')

    from core.services.employee_doc_extractor import (
        apply_extracted_fields_to_employee,
        deposit_employee_document_vault,
        extract_employee_document_auto,
    )

    extracted = extract_employee_document_auto(doc_type, raw_bytes, filename, mime_type)
    if not expiration_date and extracted.get('state_id_expiration'):
        expiration_date = extracted['state_id_expiration']

    conn = get_db(current_app.config['DATABASE_URL'])
    try:
        try:
            updated_fields = apply_extracted_fields_to_employee(conn, id, doc_type, extracted)
        except ValueError as dup_err:
            conn.rollback()
            if 'DUPLICATE_SSN_DETECTED' in str(dup_err):
                return jsonify({
                    'status': 'error',
                    'code': 'DUPLICATE_SSN_DETECTED',
                    'message': str(dup_err).replace('DUPLICATE_SSN_DETECTED: ', ''),
                }), 409
            raise
        auto_note = (
            f"{notes} | Auto-extracted: {', '.join(updated_fields)}".strip(" |")
            if updated_fields
            else notes
        )
        vault_receipt = deposit_employee_document_vault(
            conn=conn,
            employee_id=id,
            doc_type=doc_type,
            raw_bytes=raw_bytes,
            original_filename=filename,
            mime_type=mime_type,
            expiration_date=expiration_date,
            verified_by=getattr(current_user, 'username', 'Humberto Dominguez'),
            notes=auto_note,
            uploaded_by=getattr(current_user, 'username', 'backoffice_admin'),
            uploaded_ip=client_ip,
            extracted_metadata=extracted,
        )
        safe_extracted = {
            k: v for k, v in extracted.items()
            if k not in ('ssn_raw', 'direct_deposit_account_raw')
        }
        msg_suffix = (
            f" Auto-populated: {', '.join(updated_fields)}."
            if updated_fields
            else ""
        )
        return jsonify({
            'status': 'success',
            'document_id': vault_receipt['document_id'],
            'file_name': filename,
            'version_number': vault_receipt['version_number'],
            'sha256_checksum': vault_receipt['sha256_checksum'],
            'storage_provider': vault_receipt['storage_provider'],
            'extracted_fields': safe_extracted,
            'auto_populated_fields': updated_fields,
            'message': f"{doc_type} (v{vault_receipt['version_number']}) encrypted & deposited into Vault.{msg_suffix}"
        }), 201
    finally:
        if conn:
            conn.close()


@crm_api_bp.route('/api/v1/hr/documents/<int:doc_id>/download', methods=['GET'])
@login_required
def api_download_employee_document(doc_id):
    """
    Secure authorized download/view of an employee document from the Encrypted PostgreSQL
    Vault (`EmployeeDocuments.encrypted_payload BYTEA`), with automatic container disk healing.
    """
    import io
    from core.services.employee_doc_extractor import retrieve_employee_document_vault

    conn = get_db(current_app.config['DATABASE_URL'])
    try:
        doc_bundle = retrieve_employee_document_vault(conn, doc_id)
        if not doc_bundle:
            return jsonify({'status': 'error', 'message': 'Document not found in Vault'}), 404

        return send_file(
            io.BytesIO(doc_bundle['raw_bytes']),
            mimetype=doc_bundle['mime_type'],
            as_attachment=False,
            download_name=doc_bundle['file_name'],
        )
    finally:
        if conn:
            conn.close()


@crm_api_bp.route('/api/v1/hr/payroll', methods=['GET'])
@login_required
def api_get_payroll_summary():
    """Generates the current payroll summary across all active personnel."""
    conn = get_db(current_app.config['DATABASE_URL'])
    try:
        with conn.cursor() as cur:
            cur.execute('''
                SELECT e.id, e.employee_number, e.first_name, e.last_name, e.primary_role,
                       e.employment_type, e.pay_rate_hourly, e.weekly_hours_allocated,
                       c.company_name as assigned_facility_name
                FROM "Employees" e
                LEFT JOIN "Customers" c ON e.assigned_customer_id = c.customer_id
                WHERE e.employment_status = 'Active'
                ORDER BY e.last_name ASC;
            ''')
            employees = cur.fetchall()
            
            payroll_items = []
            total_weekly_hours = 0.0
            total_biweekly_gross = 0.0

            for emp in employees:
                hours = float(emp['weekly_hours_allocated'] or 0.0)
                rate = float(emp['pay_rate_hourly'] or 0.0)
                biweekly_hours = hours * 2.0
                biweekly_gross = biweekly_hours * rate

                total_weekly_hours += hours
                total_biweekly_gross += biweekly_gross

                payroll_items.append({
                    'id': emp['id'],
                    'employee_number': emp['employee_number'],
                    'name': f"{emp['first_name']} {emp['last_name']}",
                    'role': emp['primary_role'],
                    'facility': emp['assigned_facility_name'] or 'Floater / Unassigned',
                    'weekly_hours': round(hours, 2),
                    'hourly_rate': round(rate, 2),
                    'biweekly_hours': round(biweekly_hours, 2),
                    'biweekly_gross': round(biweekly_gross, 2)
                })

            return jsonify({
                'status': 'success',
                'count': len(payroll_items),
                'total_weekly_hours': round(total_weekly_hours, 2),
                'total_biweekly_gross': round(total_biweekly_gross, 2),
                'payroll': payroll_items
            })
    finally:
        if conn: conn.close()


@crm_api_bp.route('/api/v1/hr/payroll/export', methods=['GET'])
@login_required
def api_export_payroll_csv():
    """Exports payroll summary as a CSV file formatted for QuickBooks / Gusto / ADP."""
    conn = get_db(current_app.config['DATABASE_URL'])
    try:
        with conn.cursor() as cur:
            cur.execute('''
                SELECT e.employee_number, e.first_name, e.last_name, e.phone, e.email,
                       e.primary_role, e.employment_type, e.pay_rate_hourly, e.weekly_hours_allocated,
                       c.company_name as assigned_facility_name
                FROM "Employees" e
                LEFT JOIN "Customers" c ON e.assigned_customer_id = c.customer_id
                WHERE e.employment_status = 'Active'
                ORDER BY e.last_name ASC;
            ''')
            rows = cur.fetchall()

            output = io.StringIO()
            writer = csv.writer(output)
            writer.writerow([
                'Employee ID', 'First Name', 'Last Name', 'Role', 'Employment Type',
                'Hourly Rate ($)', 'Weekly Hours', 'Bi-Weekly Hours', 'Gross Pay ($)',
                'Assigned Facility', 'Phone', 'Email'
            ])

            for r in rows:
                hours = float(r['weekly_hours_allocated'] or 0.0)
                rate = float(r['pay_rate_hourly'] or 0.0)
                biweekly_hours = hours * 2.0
                gross_pay = biweekly_hours * rate
                writer.writerow([
                    r['employee_number'], r['first_name'], r['last_name'], r['primary_role'],
                    r['employment_type'], f"{rate:.2f}", f"{hours:.2f}", f"{biweekly_hours:.2f}",
                    f"{gross_pay:.2f}", r['assigned_facility_name'] or 'Floater', r['phone'], r['email'] or ''
                ])

            output.seek(0)
            log_security_event(
                event_category='DATA_LIFECYCLE',
                event_action='BULK_DATA_EXPORT',
                severity='WARNING',
                details={'export_type': 'payroll', 'row_count': len(rows)}
            )
            timestamp = dt_cls.now().strftime('%Y%m%d')
            return Response(
                output.getvalue(),
                mimetype="text/csv",
                headers={"Content-disposition": f"attachment; filename=HWB_Payroll_Export_{timestamp}.csv"}
            )
    finally:
        if conn: conn.close()

# -------------------------------------------------------------------------
# SigmaFidelity™ Job Positions & Digital Job Descriptions (HWB-FORM-7.2-001)
# -------------------------------------------------------------------------

@crm_api_bp.route('/api/v1/hr/job-positions', methods=['GET'])
def api_get_job_positions():
    """
    Returns active job positions and specifications.
    Publicly accessible for the careers portal (/work-with-us) and backoffice hiring workflows.
    """
    conn = get_db(current_app.config['DATABASE_URL'])
    try:
        with conn.cursor() as cur:
            cur.execute('''
                SELECT id, position_code, title, department, reports_to, summary,
                       key_responsibilities, required_competencies, required_experience,
                       required_certifications, physical_demands, work_environment,
                       hourly_min, hourly_max, standard_weekly_hours, is_active,
                       sop_template_id, created_at, updated_at
                FROM "JobPositions"
                WHERE is_active = TRUE
                ORDER BY id ASC;
            ''')
            rows = cur.fetchall()
            return jsonify({
                'status': 'success',
                'count': len(rows),
                'positions': [serialize_row(r) for r in rows]
            })
    finally:
        if conn: conn.close()


@crm_api_bp.route('/api/v1/hr/job-positions/<int:id>', methods=['GET'])
def api_get_job_position_detail(id):
    """
    Returns full digital job description specifications conforming to HWB-FORM-7.2-001.
    """
    conn = get_db(current_app.config['DATABASE_URL'])
    try:
        with conn.cursor() as cur:
            cur.execute('SELECT * FROM "JobPositions" WHERE id = %s;', (id,))
            pos = cur.fetchone()
            if not pos:
                return jsonify({'status': 'error', 'message': 'Job position not found'}), 404
            return jsonify({
                'status': 'success',
                'position': serialize_row(pos)
            })
    finally:
        if conn: conn.close()


@crm_api_bp.route('/api/v1/hr/employees/<int:id>/acknowledge-job-description', methods=['POST'])
@login_required
def api_acknowledge_job_description(id):
    """
    Records official employee / supervisor acknowledgement of HWB-FORM-7.2-001 Job Description,
    generates a locked SHA-256 signed PDF certificate, and deposits it into the Encrypted
    PostgreSQL EmployeeDocuments Vault.
    """
    import hashlib
    from database.schema_engine import ensure_employee_onboarding_schema
    from core.services.employee_doc_extractor import (
        deposit_employee_document_vault,
        generate_signed_w2_onboarding_pdf,
    )

    payload = request.get_json(silent=True) or {}
    client_ip = request.headers.get('X-Forwarded-For', request.remote_addr or '127.0.0.1')

    conn = get_db(current_app.config['DATABASE_URL'])
    try:
        ensure_employee_onboarding_schema(conn)
        with conn.cursor() as cur:
            cur.execute('SELECT * FROM "Employees" WHERE id = %s;', (id,))
            emp_full = cur.fetchone()
            if not emp_full:
                return jsonify({'status': 'error', 'message': 'Employee not found'}), 404

            job_pos = None
            if emp_full.get('job_position_id'):
                cur.execute('SELECT * FROM "JobPositions" WHERE id = %s;', (emp_full['job_position_id'],))
                job_pos = cur.fetchone()

            signer_name = (
                payload.get('signer_name')
                or f"{emp_full.get('first_name', '')} {emp_full.get('last_name', '')}".strip()
                or getattr(current_user, 'username', 'Authorized Signer')
            )
            now_iso = dt_cls.now(datetime.timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')
            sig_seed = f"{id}:{emp_full.get('employee_number')}:{signer_name}:{now_iso}:{client_ip}"
            sig_hash = hashlib.sha256(sig_seed.encode('utf-8')).hexdigest()

            pdf_bytes = generate_signed_w2_onboarding_pdf(
                employee_record=dict(emp_full),
                signer_name=signer_name,
                signer_ip=client_ip,
                signed_at_iso=now_iso,
                signature_hash=sig_hash,
                job_position=dict(job_pos) if job_pos else None,
            )

            emp_num = emp_full.get('employee_number') or f"HWB-EMP-{id}"
            vault_receipt = deposit_employee_document_vault(
                conn=conn,
                employee_id=id,
                doc_type='ISO 9001 Job Description (HWB-FORM-7.2-001)',
                raw_bytes=pdf_bytes,
                original_filename=f"{emp_num}_ISO_7_2_Job_Description_Signed.pdf",
                mime_type='application/pdf',
                verified_by=getattr(current_user, 'username', 'Humberto Dominguez'),
                notes=f"Signed by {signer_name} | SHA-256: {sig_hash[:16]}...",
                uploaded_by=signer_name,
                uploaded_ip=client_ip,
            )

            cur.execute('''
                UPDATE "Employees"
                SET job_description_acknowledged_at = NOW(),
                    onboarding_packet_signed = TRUE,
                    onboarding_signer_name = %s,
                    onboarding_signed_at = NOW(),
                    onboarding_signer_ip = %s,
                    onboarding_signature_hash = %s,
                    onboarding_packet_file_url = %s,
                    updated_at = NOW()
                WHERE id = %s
                RETURNING id, employee_number, first_name, last_name, job_position_id, job_description_acknowledged_at;
            ''', (signer_name, client_ip, sig_hash, vault_receipt['file_key'], id))
            emp = cur.fetchone()

            cur.execute('''
                INSERT INTO "GlobalActivities" (parent_id, parent_type, activity_type, description)
                VALUES (%s, 'Employee', 'Compliance', %s);
            ''', (id, f"Job Description (HWB-FORM-7.2-001) signed & encrypted into Vault (Doc #{vault_receipt['document_id']}, SHA-256 {sig_hash[:12]}) for {emp['first_name']} {emp['last_name']} ({emp['employee_number']})."))

            conn.commit()
            return jsonify({
                'status': 'success',
                'message': 'Job Description signed, locked as PDF, and deposited into Encrypted HR Vault.',
                'document_id': vault_receipt['document_id'],
                'signature_hash': sig_hash,
                'employee': serialize_row(emp)
            })
    finally:
        if conn:
            conn.close()


@crm_api_bp.route('/api/v1/hr/employees/<int:id>/send-onboarding-link', methods=['POST'])
@login_required
def api_send_employee_onboarding_link(id):
    """
    Generates or refreshes a Dual-Stage (7-day unopened / 14-day active) self-service W-2
    onboarding link (/onboard/employee/<token>) pre-filled with the employee's application
    and profile information, rotates expired tokens, dispatches the onboarding email via
    Microsoft Graph, and returns the canonical URL and SMS invite URI.
    """
    from blueprints.public import _is_onboarding_token_expired
    from database.schema_engine import ensure_employee_onboarding_schema
    from core.services.employee_doc_extractor import generate_employee_onboarding_token
    from core.services.notification_service import (
        build_canonical_portal_url,
        build_employee_sms_invite,
        send_employee_onboarding_invite_email,
    )

    conn = get_db(current_app.config['DATABASE_URL'])
    try:
        ensure_employee_onboarding_schema(conn)
        with conn.cursor() as cur:
            cur.execute('SELECT * FROM "Employees" WHERE id = %s;', (id,))
            emp = cur.fetchone()
            if not emp:
                return jsonify({'status': 'error', 'message': 'Employee not found'}), 404

            emp_dict = dict(emp)
            emp_status = (emp_dict.get('employment_status') or '').strip()
            emp_badge = (emp_dict.get('badge_status') or '').strip()
            if emp_status in ('Terminated', 'Fired', 'Suspended') or emp_badge == 'Revoked':
                cur.execute('''
                    UPDATE "Employees"
                    SET onboarding_token_expires_at = CURRENT_TIMESTAMP - INTERVAL '1 second',
                        updated_at = CURRENT_TIMESTAMP
                    WHERE id = %s;
                ''', (id,))
                conn.commit()
                return jsonify({
                    'status': 'error',
                    'code': 'EMPLOYMENT_INACTIVE_LOCKED',
                    'message': f'Cannot send an onboarding link while employment status is {emp_status or "Inactive"}. Re-activate the employee first.'
                }), 403

            token = emp_dict.get('onboarding_token')
            if not token or _is_onboarding_token_expired(emp_dict):
                token = f"emp_{id}_{generate_employee_onboarding_token()}"

            cur.execute('''
                UPDATE "Employees"
                SET onboarding_token = %s,
                    onboarding_first_opened_at = NULL,
                    onboarding_token_expires_at = CURRENT_TIMESTAMP + INTERVAL '7 days',
                    onboarding_invited_at = CURRENT_TIMESTAMP,
                    updated_at = CURRENT_TIMESTAMP
                WHERE id = %s
                RETURNING onboarding_token_expires_at;
            ''', (token, id))
            exp_row = cur.fetchone()
            exp_ts = exp_row['onboarding_token_expires_at'] if isinstance(exp_row, dict) else (exp_row[0] if exp_row else None)

            portal_path = f"/onboard/employee/{token}"
            full_url = build_canonical_portal_url(portal_path, "/work-with-us")
            emp_name = f"{emp_dict.get('first_name') or ''} {emp_dict.get('last_name') or ''}".strip() or f"Employee #{id}"

            cur.execute('''
                INSERT INTO "GlobalActivities" (parent_id, parent_type, activity_type, description, timestamp)
                VALUES (%s, 'Employee', 'W-2 Onboarding Link Sent', %s, CURRENT_TIMESTAMP);
            ''', (
                id,
                f"Pre-filled W-2 onboarding portal link dispatched to {emp_name} ({emp_dict.get('email') or 'direct link'}).",
            ))
            conn.commit()
            try:
                from blueprints.operations import invalidate_operations_caches
                invalidate_operations_caches()
            except Exception:
                pass

            sms_meta = build_employee_sms_invite({
                **emp_dict,
                'onboarding_token': token,
                'onboarding_url': full_url,
            })
            email_ok = False
            email_detail = 'No email on file'
            if emp_dict.get('email'):
                try:
                    email_ok, email_detail = send_employee_onboarding_invite_email({
                        **emp_dict,
                        'onboarding_token': token,
                        'onboarding_url': full_url,
                    })
                except Exception as em_err:
                    email_detail = str(em_err)

            return jsonify({
                'status': 'success',
                'employee_id': id,
                'employee_number': emp_dict.get('employee_number'),
                'onboarding_token': token,
                'onboarding_token_expires_at': exp_ts.isoformat() if hasattr(exp_ts, 'isoformat') else str(exp_ts or ''),
                'onboarding_path': portal_path,
                'onboarding_url': full_url,
                'sms_body': sms_meta['sms_body'],
                'sms_uri': sms_meta['sms_uri'],
                'email_sent': email_ok,
                'email_detail': email_detail,
                'message': (
                    f"Pre-filled W-2 onboarding link sent to {emp_dict.get('email')}!"
                    if email_ok
                    else f"Pre-filled W-2 onboarding link ready for {emp_name}."
                ),
            })
    finally:
        if conn:
            conn.close()


@crm_api_bp.route('/api/v1/hr/compliance/id-expiration-sweep', methods=['POST', 'GET'])
@login_required
def api_employee_id_expiration_sweep():
    """Runs the automated State ID & Work Authorization expiration watchdog across active W-2 staff."""
    from core.services.employee_doc_extractor import run_employee_doc_expiration_sweep

    conn = get_db(current_app.config['DATABASE_URL'])
    try:
        report = run_employee_doc_expiration_sweep(conn)
        return jsonify({'status': 'success', 'report': report})
    finally:
        if conn:
            conn.close()


# -------------------------------------------------------------------------
# SigmaFidelity™ Work Order Dispatch & Execution Engine (HWB-QMS-11.2)
# -------------------------------------------------------------------------

@crm_api_bp.route('/api/v1/dispatch/work-orders', methods=['GET'])
@login_required
def api_get_dispatch_work_orders():
    """Returns all work orders with facility, service, technician, and shift metadata."""
    status_filter = request.args.get('status')
    customer_id = request.args.get('customer_id')
    date_filter = request.args.get('date')
    technician_id = request.args.get('technician_id')
    search_q = (request.args.get('q') or '').strip().lower()

    conn = get_db(current_app.config['DATABASE_URL'])
    try:
        with conn.cursor() as cur:
            query = '''
                SELECT w.*, 
                       c.company_name, 
                       c.company_address as facility_address,
                       c.city as facility_city,
                       COALESCE(s.service_requested, w.service_type, 'Routine Nightly Custodial') as service_name,
                       e.first_name as tech_first_name,
                       e.last_name as tech_last_name,
                       e.employee_number as tech_employee_number,
                       e.phone as tech_phone,
                       e.dps_clearance_date as tech_dps_clearance,
                       e.badge_status as tech_badge_status
                FROM "WorkOrders" w
                JOIN "Customers" c ON w.customer_id = c.customer_id
                LEFT JOIN "Services" s ON w.service_id = s.service_id
                LEFT JOIN "Employees" e ON COALESCE(w.assigned_technician_id, w.crew_lead_id) = e.id
                WHERE 1=1
            '''
            params = []
            if status_filter:
                query += ' AND UPPER(w.status) = UPPER(%s)'
                params.append(status_filter)
            if customer_id:
                query += ' AND w.customer_id = %s'
                params.append(int(customer_id))
            if date_filter:
                query += ' AND w.scheduled_date = %s'
                params.append(date_filter)
            if technician_id:
                query += ' AND COALESCE(w.assigned_technician_id, w.crew_lead_id) = %s'
                params.append(int(technician_id))
            if search_q:
                query += ''' AND (
                    LOWER(c.company_name) LIKE %s OR 
                    LOWER(COALESCE(w.service_type, '')) LIKE %s OR 
                    LOWER(COALESCE(e.first_name, '')) LIKE %s OR 
                    LOWER(COALESCE(e.last_name, '')) LIKE %s OR
                    LOWER(COALESCE(w.dock_ingress_instructions, '')) LIKE %s
                )'''
                l_term = f"%{search_q}%"
                params.extend([l_term, l_term, l_term, l_term, l_term])

            query += ' ORDER BY w.scheduled_date DESC, w.work_order_id DESC;'
            cur.execute(query, tuple(params))
            rows = [serialize_row(r) for r in cur.fetchall()]
            return jsonify({'status': 'success', 'count': len(rows), 'work_orders': rows})
    finally:
        if conn: conn.close()


@crm_api_bp.route('/api/v1/dispatch/work-orders', methods=['POST'])
@login_required
def api_create_dispatch_work_order():
    """Creates a new shift dispatch and assigns a technician."""
    data = request.get_json() or {}
    customer_id = data.get('customer_id')
    if not customer_id:
        return jsonify({'status': 'error', 'message': 'Customer ID is required.'}), 400

    service_id = data.get('service_id') or None
    if service_id in ('', '0', 0):
        service_id = None
    else:
        try:
            service_id = int(service_id)
        except (ValueError, TypeError):
            service_id = None

    scheduled_date = data.get('scheduled_date') or dt_cls.now().strftime('%Y-%m-%d')
    scheduled_time = data.get('scheduled_time') or '18:00'
    shift_window = data.get('shift_window') or 'Evening Shift (6:00 PM – 11:00 PM)'
    service_type = data.get('service_type') or 'Routine Nightly Custodial'
    
    assigned_tech_id = data.get('assigned_technician_id') or None
    if assigned_tech_id in ('', '0', 0):
        assigned_tech_id = None
    else:
        try:
            assigned_tech_id = int(assigned_tech_id)
        except (ValueError, TypeError):
            assigned_tech_id = None

    status = data.get('status') or 'Scheduled'
    client_notes = (data.get('client_notes') or '').strip()
    crew_notes = (data.get('crew_notes') or '').strip()
    dock_ingress = (data.get('dock_ingress_instructions') or '').strip()
    security_code = (data.get('security_access_code') or '').strip()

    conn = get_db(current_app.config['DATABASE_URL'])
    try:
        with conn.cursor() as cur:
            cur.execute('''
                INSERT INTO "WorkOrders" (
                    customer_id, service_id, scheduled_date, scheduled_time,
                    shift_window, service_type, assigned_technician_id, crew_lead_id,
                    status, client_notes, crew_notes, dock_ingress_instructions,
                    security_access_code
                ) VALUES (
                    %s, %s, %s, %s,
                    %s, %s, %s, %s,
                    %s, %s, %s, %s,
                    %s
                ) RETURNING work_order_id;
            ''', (
                int(customer_id), service_id, scheduled_date, scheduled_time,
                shift_window, service_type, assigned_tech_id, assigned_tech_id,
                status, client_notes, crew_notes, dock_ingress,
                security_code
            ))
            new_id = cur.fetchone()['work_order_id']

            # Log audit activity
            cur.execute('''
                INSERT INTO "GlobalActivities" (parent_id, parent_type, activity_type, description)
                VALUES (%s, 'WorkOrder', 'Shift Dispatch Created', %s);
            ''', (new_id, f"Work Order #{new_id} scheduled for {scheduled_date} ({shift_window})."))

            conn.commit()
            return jsonify({
                'status': 'success',
                'work_order_id': new_id,
                'message': f"Work Order #{new_id} successfully created and dispatched."
            }), 201
    finally:
        if conn: conn.close()


@crm_api_bp.route('/api/v1/dispatch/work-orders/<int:order_id>', methods=['GET', 'PATCH', 'DELETE'])
@login_required
def api_manage_dispatch_work_order(order_id: int):
    """Retrieves, updates, or cancels a specific dispatch work order."""
    conn = get_db(current_app.config['DATABASE_URL'])
    try:
        with conn.cursor() as cur:
            if request.method == 'GET':
                cur.execute('''
                    SELECT w.*, 
                           c.company_name, 
                           c.company_address as facility_address,
                           c.city as facility_city,
                           COALESCE(s.service_requested, w.service_type, 'Routine Nightly Custodial') as service_name,
                           e.first_name as tech_first_name,
                           e.last_name as tech_last_name,
                           e.employee_number as tech_employee_number,
                           e.phone as tech_phone,
                           e.dps_clearance_date as tech_dps_clearance,
                           e.badge_status as tech_badge_status
                    FROM "WorkOrders" w
                    JOIN "Customers" c ON w.customer_id = c.customer_id
                    LEFT JOIN "Services" s ON w.service_id = s.service_id
                    LEFT JOIN "Employees" e ON COALESCE(w.assigned_technician_id, w.crew_lead_id) = e.id
                    WHERE w.work_order_id = %s;
                ''', (order_id,))
                order = cur.fetchone()
                if not order:
                    return jsonify({'status': 'error', 'message': 'Work order not found.'}), 404
                return jsonify({'status': 'success', 'work_order': serialize_row(order)})

            elif request.method == 'DELETE':
                cur.execute('UPDATE "WorkOrders" SET status = \'Canceled\' WHERE work_order_id = %s;', (order_id,))
                conn.commit()
                return jsonify({'status': 'success', 'message': f"Work order #{order_id} marked as Canceled."})

            elif request.method == 'PATCH':
                data = request.get_json() or {}
                cur.execute('SELECT * FROM "WorkOrders" WHERE work_order_id = %s;', (order_id,))
                existing = cur.fetchone()
                if not existing:
                    return jsonify({'status': 'error', 'message': 'Work order not found.'}), 404

                fields_to_update = []
                params = []

                if 'assigned_technician_id' in data:
                    tech_id = data['assigned_technician_id']
                    val = int(tech_id) if tech_id not in (None, '', 0, '0') else None
                    fields_to_update.extend(['assigned_technician_id = %s', 'crew_lead_id = %s'])
                    params.extend([val, val])

                if 'status' in data:
                    new_st = data['status'].strip()
                    fields_to_update.append('status = %s')
                    params.append(new_st)
                    # Automatic timestamping
                    if new_st == 'In Progress' and not existing.get('actual_start_time'):
                        fields_to_update.append('actual_start_time = %s')
                        params.append(dt_cls.now().isoformat())
                    elif new_st == 'COMPLETED' and not existing.get('actual_end_time'):
                        fields_to_update.append('actual_end_time = %s')
                        params.append(dt_cls.now().isoformat())

                if 'scheduled_date' in data:
                    fields_to_update.append('scheduled_date = %s')
                    params.append(data['scheduled_date'])

                if 'scheduled_time' in data:
                    fields_to_update.append('scheduled_time = %s')
                    params.append(data['scheduled_time'])

                if 'shift_window' in data:
                    fields_to_update.append('shift_window = %s')
                    params.append(data['shift_window'])

                if 'service_type' in data:
                    fields_to_update.append('service_type = %s')
                    params.append(data['service_type'])

                if 'dock_ingress_instructions' in data:
                    fields_to_update.append('dock_ingress_instructions = %s')
                    params.append(data['dock_ingress_instructions'])

                if 'security_access_code' in data:
                    fields_to_update.append('security_access_code = %s')
                    params.append(data['security_access_code'])

                if 'client_notes' in data:
                    fields_to_update.append('client_notes = %s')
                    params.append(data['client_notes'])

                if 'crew_notes' in data:
                    fields_to_update.append('crew_notes = %s')
                    params.append(data['crew_notes'])

                if 'actual_start_time' in data:
                    fields_to_update.append('actual_start_time = %s')
                    params.append(data['actual_start_time'])

                if 'actual_end_time' in data:
                    fields_to_update.append('actual_end_time = %s')
                    params.append(data['actual_end_time'])

                if 'quality_score' in data:
                    val = float(data['quality_score']) if data['quality_score'] is not None else None
                    fields_to_update.append('quality_score = %s')
                    params.append(val)

                if 'completion_signature' in data:
                    fields_to_update.append('completion_signature = %s')
                    params.append(data['completion_signature'])

                if 'supervisor_signoff' in data:
                    fields_to_update.append('supervisor_signoff = %s')
                    params.append(data['supervisor_signoff'])

                if not fields_to_update:
                    return jsonify({'status': 'noop', 'message': 'No changes provided.'})

                query = f'UPDATE "WorkOrders" SET {", ".join(fields_to_update)} WHERE work_order_id = %s;'
                params.append(order_id)
                cur.execute(query, tuple(params))

                cur.execute('''
                    INSERT INTO "GlobalActivities" (parent_id, parent_type, activity_type, description)
                    VALUES (%s, 'WorkOrder', 'Work Order Updated', %s);
                ''', (order_id, f"Work Order #{order_id} modified via Dispatch Console."))

                conn.commit()
                return jsonify({'status': 'success', 'message': f"Work Order #{order_id} updated successfully."})
    finally:
        if conn: conn.close()


@crm_api_bp.route('/api/v1/dispatch/work-orders/<int:order_id>/assign', methods=['POST'])
@login_required
def api_quick_assign_technician(order_id: int):
    """Assigns an employee directly to a work order and reports DPS FACT compliance status."""
    data = request.get_json() or {}
    raw_tech_id = data.get('technician_id')
    tech_id = int(raw_tech_id) if raw_tech_id not in (None, '', 0, '0') else None

    conn = get_db(current_app.config['DATABASE_URL'])
    try:
        with conn.cursor() as cur:
            cur.execute('SELECT * FROM "WorkOrders" WHERE work_order_id = %s;', (order_id,))
            order = cur.fetchone()
            if not order:
                return jsonify({'status': 'error', 'message': 'Work order not found.'}), 404

            tech_info = None
            if tech_id:
                cur.execute('SELECT id, first_name, last_name, employee_number, dps_clearance_date, badge_status FROM "Employees" WHERE id = %s;', (tech_id,))
                tech_info = cur.fetchone()
                if not tech_info:
                    return jsonify({'status': 'error', 'message': f"Employee ID #{tech_id} does not exist."}), 404

            cur.execute('''
                UPDATE "WorkOrders"
                SET assigned_technician_id = %s, crew_lead_id = %s
                WHERE work_order_id = %s;
            ''', (tech_id, tech_id, order_id))

            assignee_desc = f"{tech_info['first_name']} {tech_info['last_name']} ({tech_info['employee_number']})" if tech_info else "Unassigned"
            cur.execute('''
                INSERT INTO "GlobalActivities" (parent_id, parent_type, activity_type, description)
                VALUES (%s, 'WorkOrder', 'Technician Assigned', %s);
            ''', (order_id, f"Assigned technician to Work Order #{order_id}: {assignee_desc}."))

            conn.commit()
            return jsonify({
                'status': 'success',
                'work_order_id': order_id,
                'technician_id': tech_id,
                'technician_name': f"{tech_info['first_name']} {tech_info['last_name']}" if tech_info else None,
                'dps_cleared': bool(tech_info and tech_info['dps_clearance_date']),
                'message': f"Successfully assigned {assignee_desc} to Work Order #{order_id}."
            })
    finally:
        if conn: conn.close()


@crm_api_bp.route('/api/v1/dispatch/work-orders/<int:order_id>/transition', methods=['POST'])
@login_required
def api_transition_work_order(order_id: int):
    """Transitions work order execution status and records automated timestamps."""
    data = request.get_json() or {}
    new_status = (data.get('status') or '').strip()
    valid_statuses = ['Scheduled', 'In Progress', 'Paused', 'COMPLETED', 'Canceled']
    
    # Case-insensitive match
    matched_status = next((s for s in valid_statuses if s.lower() == new_status.lower()), None)
    if not matched_status:
        return jsonify({'status': 'error', 'message': f"Invalid status '{new_status}'. Must be one of {valid_statuses}."}), 400

    conn = get_db(current_app.config['DATABASE_URL'])
    try:
        with conn.cursor() as cur:
            cur.execute('SELECT * FROM "WorkOrders" WHERE work_order_id = %s;', (order_id,))
            order = cur.fetchone()
            if not order:
                return jsonify({'status': 'error', 'message': 'Work order not found.'}), 404

            now_iso = dt_cls.now().isoformat()
            if matched_status == 'In Progress' and not order.get('actual_start_time'):
                cur.execute('''
                    UPDATE "WorkOrders"
                    SET status = %s, actual_start_time = %s
                    WHERE work_order_id = %s;
                ''', (matched_status, now_iso, order_id))
            elif matched_status == 'COMPLETED':
                cur.execute('''
                    UPDATE "WorkOrders"
                    SET status = %s, actual_end_time = COALESCE(actual_end_time, %s)
                    WHERE work_order_id = %s;
                ''', (matched_status, now_iso, order_id))
            else:
                cur.execute('''
                    UPDATE "WorkOrders"
                    SET status = %s
                    WHERE work_order_id = %s;
                ''', (matched_status, order_id))

            cur.execute('''
                INSERT INTO "GlobalActivities" (parent_id, parent_type, activity_type, description)
                VALUES (%s, 'WorkOrder', 'Status Transition', %s);
            ''', (order_id, f"Work Order #{order_id} transitioned to '{matched_status}'."))

            conn.commit()
            return jsonify({
                'status': 'success',
                'work_order_id': order_id,
                'status_applied': matched_status,
                'message': f"Work Order #{order_id} transitioned to '{matched_status}'."
            })
    finally:
        if conn: conn.close()


# ==============================================================================
# SIGMAFIDELITY™ MARKETING CAMPAIGNS & OUTBOX ENGINE (HWB-QMS-8.0 / HWB-SAL-2026-001)
# ==============================================================================

def format_marketing_letterhead(body_html: str, tracking_token: str = None) -> str:
    """
    Wraps content inside official HWB-COM-001 Letterhead Standard (v2.1.0)
    with corporate branding, booking button, and tracking pixel.
    """
    tracking_pixel_html = ""
    if tracking_token:
        tracking_pixel_html = f'<img src="https://www.hwbcleaning.com/api/v1/marketing/track/open/{tracking_token}.gif" alt="" width="1" height="1" style="display:none;width:1px;height:1px;border:0;" />'
    
    current_year = datetime.datetime.now().year
    unsub_url = f"https://www.hwbcleaning.com/unsubscribe/{tracking_token}" if tracking_token else "https://www.hwbcleaning.com/unsubscribe"
    return f"""<div class="hwb-letterhead" style="font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, Helvetica, Arial, sans-serif; padding: 32px 36px; border: 1px solid #e2e8f0; border-radius: 8px; max-width: 760px; margin: 0 auto; background: #ffffff; color: #1e293b; box-shadow: 0 4px 15px rgba(0,0,0,0.03);">
    <!-- 🏛️ MASTHEAD -->
    <div style="display: flex; justify-content: space-between; align-items: center; border-bottom: 2.5px solid #0f172a; padding-bottom: 16px; margin-bottom: 22px;">
        <div style="display: flex; align-items: center; gap: 12px;">
            <img src="https://www.hwbcleaning.com/static/logo_standard.png" alt="HWB Cleaning Services LLC" height="46" style="display: block; object-fit: contain;">
            <div>
                <div style="font-weight: 800; font-size: 15px; color: #0f172a; letter-spacing: -0.01em;">HWB CLEANING SERVICES LLC</div>
                <div style="font-weight: 700; font-size: 10.5px; color: #2563eb; letter-spacing: 0.05em; text-transform: uppercase;">Commercial &amp; Institutional Cleaning Services</div>
            </div>
        </div>
        <div style="text-align: right; font-size: 11px; color: #475569; line-height: 1.45;">
            <strong style="color: #0f172a;">Mailing Address:</strong><br>
            P.O. Box 38465, Dallas, TX 75238<br>
            Office: (214) 586-0257 | Email: sales@hwbcleaning.com<br>
            <a href="https://www.hwbcleaning.com" style="color: #2563eb; text-decoration: none; font-weight: 600;">www.hwbcleaning.com</a>
        </div>
    </div>

    <!-- 📄 BODY CONTENT -->
    <div style="padding: 10px 0 24px 0; min-height: 280px; line-height: 1.7; color: #1e293b; font-size: 14.5px;">
        {body_html}
    </div>

    <!-- 📜 FOOTER BLOCK -->
    <div style="border-top: 1px solid #e2e8f0; padding-top: 16px; margin-top: 20px; text-align: center; font-size: 11px; color: #64748b; line-height: 1.6;">
        <strong style="color: #0f172a; letter-spacing: 0.05em;">FIDELITY. SAFETY. RESPECT.</strong><br>
        HWB Cleaning Services LLC • P.O. Box 38465, Dallas, TX 75238 (Collin County &amp; DFW, TX) • Phone: (214) 586-0257<br>
        NAICS 561720 • CSI Division 01 74 23 • Commercial EMR: .43 • $2M Insured &amp; Bonded<br>
        <div style="margin-top: 10px; padding-top: 8px; border-top: 1px dashed #cbd5e1; font-size: 10.5px; color: #94a3b8;">
            You are receiving this commercial communication as an operational facility contact in Texas.<br>
            To stop receiving future marketing messages, you may <a href="{unsub_url}" style="color: #2563eb; text-decoration: underline; font-weight: 600;">Unsubscribe Instantly</a> or email <a href="mailto:info@hwbcleaning.com?subject=Unsubscribe" style="color: #2563eb; text-decoration: underline;">info@hwbcleaning.com</a>.
        </div>
    </div>
    {tracking_pixel_html}
</div>"""


COMPLIANCE_BLOCKED_STATES = ('CA', 'WA')
COMPLIANCE_BLOCKED_DOMAIN_SUFFIXES = (
    # International Anti-Spam Jurisdictions (CASL, GDPR, UK PECR, Australia Spam Act)
    '.ca', '.ca.gov', '.uk', '.co.uk', '.eu', '.de', '.fr', '.es', '.it', '.nl', '.au', '.nz', '.jp', '.cn', '.in', '.mx', '.br',
    # Public Sector, Government, Military & Public School Districts (Solicited exclusively via formal RFP/Institutional Bids)
    '.gov', '.mil', '.k12.tx.us'
)


def get_email_compliance_where_clauses(parameterized: bool = False) -> list:
    """
    Returns standard multi-jurisdictional SQL WHERE clauses enforcing:
    1. CAN-SPAM / Texas Ch. 321 & TDPSA opt-out suppression (EmailSuppressionList, is_dnc, status, email_hygiene_status)
    2. State strict-liability geofence (CA B&P § 17529.5, WA RCW 19.190)
    3. International anti-spam geofence (CASL, GDPR, UK PECR, Australia Spam Act)
    4. County / Public-sector exclusion (.gov, .mil, .k12.tx.us handled via Institutional Bids)
    """
    clauses = [
        "COALESCE(is_dnc, FALSE) = FALSE",
        "COALESCE(status, '') NOT IN ('Do Not Call (DNC)', 'Unsubscribed')",
        "UPPER(COALESCE(email_hygiene_status, '')) != 'DO_NOT_EMAIL'",
        "(state IS NULL OR UPPER(TRIM(state)) NOT IN ('CA', 'WA'))",
        "NOT EXISTS (SELECT 1 FROM \"EmailSuppressionList\" esl WHERE esl.email_lower = LOWER(TRIM(email)))"
    ]
    pct = '%%' if parameterized else '%'
    for suffix in COMPLIANCE_BLOCKED_DOMAIN_SUFFIXES:
        clauses.append(f"LOWER(TRIM(email)) NOT LIKE '{pct}{suffix}'")
    return clauses


def is_email_compliance_eligible(raw_email: str, raw_state: str = 'TX', is_dnc: bool = False, status: str = '', hygiene_status: str = '') -> bool:
    """
    Python-level verification of multi-jurisdictional email compliance for individual recipient rows.
    """
    clean_addr = (raw_email or '').strip().lower()
    if not clean_addr or '@' not in clean_addr:
        return False
    if is_dnc or (status or '').strip() in ('Do Not Call (DNC)', 'Unsubscribed') or (hygiene_status or '').strip().upper() == 'DO_NOT_EMAIL':
        return False
    clean_state = (raw_state or 'TX').strip().upper()
    if clean_state in COMPLIANCE_BLOCKED_STATES:
        return False
    if any(clean_addr.endswith(suffix) for suffix in COMPLIANCE_BLOCKED_DOMAIN_SUFFIXES):
        return False
    return True


def replace_email_tokens(template: str, recipient: dict, tracking_token: str = None) -> str:
    """
    Replaces dynamic tokens with recipient values.
    Ensures first-name only and conversational facility phrasing per CEO directive.
    """
    if not template:
        return ""
    
    env_booking = (os.getenv('HWB_CEO_BOOKING_URL') or '').strip()
    if (
        not env_booking
        or 'bookings.cloud.microsoft' in env_booking.lower()
        or 'bookwithme' in env_booking.lower()
        or 'netorgft3163094' in env_booking.lower()
    ):
        booking_dest = f"https://www.hwbcleaning.com/book/{tracking_token}" if tracking_token else "https://www.hwbcleaning.com/book"
    else:
        booking_dest = env_booking
    if tracking_token:
        encoded_dest = urllib.parse.quote_plus(booking_dest)
        booking_link = f"https://www.hwbcleaning.com/api/v1/marketing/track/click/{tracking_token}?dest={encoded_dest}"
        unsub_link = f"https://www.hwbcleaning.com/unsubscribe/{tracking_token}"
    else:
        booking_link = booking_dest
        unsub_link = "https://www.hwbcleaning.com/unsubscribe"

    raw_name = (recipient.get('recipient_name') or recipient.get('director') or "").strip()
    fac_name = (recipient.get('facility_name') or recipient.get('center_name') or "your facility").strip()
    raw_lower = raw_name.lower()
    biz_tokens = ('llc', 'inc', 'corp', 'school', 'academy', 'child', 'daycare', 'learning', 'center', 'montessori', 'kids', 'preschool', 'ministry', 'church', 'facility director', 'owner', 'none', 'unknown', 'n/a', '--')
    is_generic_or_biz = (
        not raw_name
        or raw_lower in ('facility director', 'director', 'owner', 'manager', 'none', 'unknown', 'there')
        or raw_lower == fac_name.lower()
        or any(bt in raw_lower for bt in biz_tokens)
    )
    if not is_generic_or_biz:
        parts = raw_name.replace(',', ' ').split()
        if parts:
            first = parts[0]
            if first.lower().replace('.', '') in ['mr', 'ms', 'mrs', 'dr', 'miss', 'pastor', 'rev'] and len(parts) > 1:
                first = parts[1]
            first_name = first.title() if first.isupper() or first.islower() else first
            director_display = raw_name
        else:
            first_name = "there"
            director_display = "Facility Director"
    else:
        first_name = "there"
        director_display = "Facility Director"

    city = recipient.get('city') or "North Texas"
    county = (recipient.get('county') or "Texas").title()
    cap = recipient.get('capacity')
    try:
        cap_int = int(float(cap)) if cap not in (None, '') else 0
    except Exception:
        cap_int = 0
    capacity_str = f"{cap_int} enrolled students" if cap_int > 0 else "your student body"
    sqf = recipient.get('sqf')
    try:
        sqf_int = int(float(sqf)) if sqf not in (None, '') else 0
    except Exception:
        sqf_int = 0
    sqf_str = f"{sqf_int:,} SF" if sqf_int > 0 else ""

    content = template
    replacements = {
        "{first_name}": first_name,
        "{director_first_name}": first_name,
        "{director_name}": director_display,
        "{recipient_name}": director_display,
        "{facility_name}": fac_name,
        "{center_name}": fac_name,
        "{facility}": fac_name,
        "{city}": city,
        "{county}": county,
        "{capacity}": capacity_str,
        "{sqf}": sqf_str,
        "{booking_link}": booking_link,
        "{unsubscribe_link}": unsub_link,
        "[BOOKING_LINK]": booking_link,
        "[UNSUBSCRIBE_LINK]": unsub_link,
        "{sender_name}": "Humberto Dominguez",
        "{sender_title}": "Owner & Operator"
    }
    for token, val in replacements.items():
        content = content.replace(token, str(val))
    return content


@crm_api_bp.route('/api/v1/marketing/leads/preview-count', methods=['GET'])
@login_required
def api_marketing_leads_preview_count():
    """
    Returns live count of verified campaign-ready commercial leads matching target filter criteria,
    deduplicated by email address so multi-site owners receive one email per campaign batch.
    """
    if not (current_user.has_permission('outbox', 'view') or current_user.has_permission('campaigns', 'view')):
        return log_and_abort_abac('outbox', 'view')
    sector = (request.args.get('sector') or 'all').strip().lower()
    geo = (request.args.get('geo') or 'north_texas').strip().lower()
    min_capacity = request.args.get('min_capacity', type=int) or 0
    min_sqf = request.args.get('min_sqf', type=int) or 0

    where_clauses = [
        "COALESCE(campaign_ready, FALSE) = TRUE",
        "COALESCE(is_commercial, TRUE) = TRUE",
        "email IS NOT NULL",
        "POSITION('@' IN email) > 1",
        "COALESCE(is_converted, FALSE) = FALSE",
        "COALESCE(is_duplicate, FALSE) = FALSE",
    ] + get_email_compliance_where_clauses(parameterized=True)
    params = []

    if sector in ['child care', 'childcare', 'daycare', 'licensed childcare']:
        where_clauses.append("(industry ILIKE %s OR facility_type ILIKE %s)")
        params.extend(['%child%', '%child%'])
    elif sector in ['commercial', 'office', 'corporate']:
        where_clauses.append("(industry ILIKE %s OR facility_type ILIKE %s)")
        params.extend(['%commercial%', '%commercial%'])

    if geo in ('north_texas', 'north texas', 'north texas core'):
        where_clauses.append("UPPER(TRIM(COALESCE(county, ''))) IN ('COLLIN', 'DALLAS', 'DENTON', 'TARRANT')")
    elif geo and geo not in ('all_texas', 'all', 'statewide', 'texas'):
        where_clauses.append("county ILIKE %s")
        params.append(f"%{geo}%")

    if min_capacity > 0:
        where_clauses.append("capacity >= %s")
        params.append(min_capacity)

    if min_sqf > 0:
        where_clauses.append("sqf >= %s")
        params.append(min_sqf)

    where_sql = "WHERE " + " AND ".join(where_clauses)

    db_url = current_app.config.get('DATABASE_URL')
    conn = None
    try:
        conn = get_db(db_url)
        with conn.cursor() as cur:
            cur.execute(f'''
                SELECT COUNT(*) AS total_facilities,
                       COALESCE(SUM(estimated_annual_value), 0) AS est_value,
                       COUNT(DISTINCT LOWER(TRIM(email))) AS unique_inboxes
                FROM "Leads"
                {where_sql}
            ''', tuple(params))
            row = cur.fetchone()
            total_facilities = int(_row_val(row, 'total_facilities', 0, 0) or 0)
            est_value = float(_row_val(row, 'est_value', 1, 0.0) or 0.0)
            unique_inboxes = int(_row_val(row, 'unique_inboxes', 2, total_facilities) or 0)

            cur.execute(f'''
                SELECT center_name, director, city, county, capacity, sqf, email, email_inbox_type
                FROM (
                    SELECT DISTINCT ON (LOWER(TRIM(email)))
                        id, center_name, director, city, county, capacity, sqf, email, email_inbox_type
                    FROM "Leads"
                    {where_sql}
                    ORDER BY LOWER(TRIM(email)), capacity DESC NULLS LAST, id ASC
                ) deduped
                ORDER BY capacity DESC NULLS LAST, id ASC
                LIMIT 5
            ''', tuple(params))
            samples = [dict(r) for r in cur.fetchall()]

            return jsonify({
                'status': 'success',
                'count': unique_inboxes,
                'total_matching_facilities': total_facilities,
                'unique_inboxes': unique_inboxes,
                'estimated_annual_value': est_value,
                'samples': samples
            })
    except Exception as e:
        return jsonify({'status': 'error', 'message': str(e)}), 500
    finally:
        if conn: conn.close()


@crm_api_bp.route('/api/v1/marketing/campaign/create', methods=['POST'])
@login_required
def api_marketing_campaign_create():
    """
    Creates a new marketing campaign and stages deduplicated campaign-ready commercial leads.
    """
    if not current_user.has_permission('outbox', 'edit'):
        return log_and_abort_abac('outbox', 'edit')
    data = request.get_json() or request.form
    name = (data.get('name') or '').strip()
    campaign_code = (data.get('campaign_code') or '').strip().upper()
    target_sector = (data.get('target_sector') or 'Licensed Childcare').strip()
    target_geo = (data.get('target_geo') or 'North Texas Core').strip()
    cadence_type = (data.get('cadence_type') or '1-Step Intro with Calendar Link').strip()
    sender_persona = (data.get('sender_persona') or 'Humberto Dominguez (Owner & Operator)').strip()
    daily_throttle = int(data.get('daily_throttle_limit') or 50)
    subject_tmpl = (data.get('email_subject_template') or '').strip()
    if not subject_tmpl:
        subject_tmpl = "Commercial Cleaning Proposal & Facility Walkthrough | HWB Cleaning Services"
    body_tmpl = (data.get('email_body_template') or '').strip()
    stage_leads = data.get('stage_leads', True)
    stage_limit = int(data.get('stage_limit') or 100)
    min_capacity = int(data.get('min_capacity') or 0)

    if not name:
        return jsonify({'status': 'error', 'message': 'Campaign Name is required.'}), 400
    if not campaign_code:
        campaign_code = f"CMP-{datetime.datetime.now().strftime('%Y%m%d')}-{uuid.uuid4().hex[:4].upper()}"

    db_url = current_app.config.get('DATABASE_URL')
    conn = None
    try:
        conn = get_db(db_url)
        with conn.cursor() as cur:
            cur.execute('''
                INSERT INTO "MarketingCampaigns" (
                    campaign_code, name, target_sector, target_geo, cadence_type,
                    sender_persona, status, daily_throttle_limit,
                    email_subject_template, email_body_template, created_by
                ) VALUES (%s, %s, %s, %s, %s, %s, 'Active', %s, %s, %s, %s)
                RETURNING id;
            ''', (
                campaign_code, name, target_sector, target_geo, cadence_type,
                sender_persona, daily_throttle, subject_tmpl, body_tmpl,
                f"{current_user.username if hasattr(current_user, 'username') else 'Executive'}"
            ))
            campaign_id = _row_val(cur.fetchone(), 'id', 0)

            staged_count = 0
            if stage_leads:
                where_clauses = [
                    "COALESCE(campaign_ready, FALSE) = TRUE",
                    "COALESCE(is_commercial, TRUE) = TRUE",
                    "email IS NOT NULL",
                    "POSITION('@' IN email) > 1",
                    "COALESCE(is_converted, FALSE) = FALSE",
                    "COALESCE(is_duplicate, FALSE) = FALSE",
                ] + get_email_compliance_where_clauses(parameterized=True)
                params = []
                if 'child' in target_sector.lower() or 'daycare' in target_sector.lower():
                    where_clauses.append("(industry ILIKE %s OR facility_type ILIKE %s)")
                    params.extend(['%child%', '%child%'])
                elif 'commercial' in target_sector.lower() or 'office' in target_sector.lower():
                    where_clauses.append("(industry ILIKE %s OR facility_type ILIKE %s)")
                    params.extend(['%commercial%', '%commercial%'])

                if 'north' in target_geo.lower():
                    where_clauses.append("UPPER(TRIM(COALESCE(county, ''))) IN ('COLLIN', 'DALLAS', 'DENTON', 'TARRANT')")
                elif 'statewide' in target_geo.lower() or 'texas' in target_geo.lower() or 'all' in target_geo.lower():
                    pass  # Statewide across all of Texas

                if min_capacity > 0:
                    where_clauses.append("capacity >= %s")
                    params.append(min_capacity)

                where_sql = "WHERE " + " AND ".join(where_clauses)
                params.append(stage_limit)

                cur.execute(f'''
                    SELECT id, center_name, director, email, city, county, capacity, sqf
                    FROM (
                        SELECT DISTINCT ON (LOWER(TRIM(email)))
                            id, center_name, director, email, city, county, capacity, sqf
                        FROM "Leads"
                        {where_sql}
                        ORDER BY LOWER(TRIM(email)), capacity DESC NULLS LAST, id ASC
                    ) deduped
                    ORDER BY capacity DESC NULLS LAST, id ASC
                    LIMIT %s;
                ''', tuple(params))
                matched_leads = cur.fetchall()

                for lead in matched_leads:
                    if isinstance(lead, dict):
                        lid = lead.get('id')
                        center = lead.get('center_name')
                        director = lead.get('director')
                        email = lead.get('email')
                        city = lead.get('city')
                        county = lead.get('county')
                        cap = lead.get('capacity')
                        sqf = lead.get('sqf')
                    else:
                        lid, center, director, email, city, county, cap, sqf = lead
                    token = uuid.uuid4().hex
                    director_name = director.strip() if director and director.strip() and director.strip().lower() not in ('none', 'unknown', '--') else "Facility Director"
                    clean_addr = email.strip().lower()
                    cur.execute('''
                        INSERT INTO "CampaignRecipients" (
                            campaign_id, lead_id, recipient_email, recipient_name,
                            facility_name, city, county, capacity, sqf,
                            current_step, status, tracking_token
                        ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, 1, 'STAGED', %s);
                    ''', (campaign_id, lid, clean_addr, director_name, center, city, county, cap or 0, sqf or 0, token))
                    staged_count += 1

                    if lid:
                        cur.execute('''
                            INSERT INTO "GlobalActivities" (parent_id, parent_type, activity_type, description)
                            VALUES (%s, 'Lead', 'Marketing Outreach', %s);
                        ''', (lid, f"Enrolled in marketing campaign: '{name}' ({campaign_code}) - Status: STAGED"))

                        cur.execute('''
                            UPDATE "Leads"
                            SET last_campaigned_at = CURRENT_TIMESTAMP,
                                status = CASE WHEN status ILIKE 'new' OR status IS NULL THEN 'In Campaign' ELSE status END,
                                updated_at = CURRENT_TIMESTAMP
                            WHERE id = %s
                            RETURNING (status = 'In Campaign');
                        ''', (lid,))
                        if cur.fetchone():
                            cur.execute('''
                                INSERT INTO "GlobalActivities" (parent_id, parent_type, activity_type, description)
                                VALUES (%s, 'Lead', 'Status Change', %s);
                            ''', (lid, f"Status advanced to 'In Campaign' via '{name}' ({campaign_code})"))

                cur.execute('''
                    UPDATE "MarketingCampaigns"
                    SET total_targets = (SELECT COUNT(*) FROM "CampaignRecipients" WHERE campaign_id = %s),
                        staged_count = (SELECT COUNT(*) FROM "CampaignRecipients" WHERE campaign_id = %s AND status = 'STAGED')
                    WHERE id = %s;
                ''', (campaign_id, campaign_id, campaign_id))

            conn.commit()
            return jsonify({
                'status': 'success',
                'campaign_id': campaign_id,
                'campaign_code': campaign_code,
                'staged_count': staged_count,
                'message': f"Campaign {campaign_code} created with {staged_count} staged targets."
            })
    except Exception as e:
        if conn: conn.rollback()
        return jsonify({'status': 'error', 'message': str(e)}), 500
    finally:
        if conn: conn.close()


def sync_campaign_telemetry_counts(cur, campaign_id: int) -> None:
    """
    Synchronizes total_targets, staged_count, sent_count, opened_count, and walkthroughs_booked
    on MarketingCampaigns from live CampaignRecipients records (sent_at IS NOT NULL gated - BUG-188).
    walkthroughs_booked counts strictly confirmed walkthrough appointments (never raw link clicks).
    """
    if not campaign_id:
        return
    cur.execute('''
        UPDATE "MarketingCampaigns"
        SET total_targets = (SELECT COUNT(*) FROM "CampaignRecipients" WHERE campaign_id = %s AND COALESCE(status, '') NOT IN ('CANCELLED', 'REJECTED')),
            staged_count = (SELECT COUNT(*) FROM "CampaignRecipients" WHERE campaign_id = %s AND sent_at IS NULL AND status IN ('STAGED', 'AWAITING_APPROVAL')),
            sent_count = (SELECT COUNT(*) FROM "CampaignRecipients" WHERE campaign_id = %s AND sent_at IS NOT NULL),
            opened_count = (
                SELECT COUNT(*)
                FROM "CampaignRecipients"
                WHERE campaign_id = %s
                  AND sent_at IS NOT NULL
                  AND (
                      COALESCE(open_count, 0) > 0
                      OR COALESCE(click_count, 0) > 0
                      OR status IN ('OPENED', 'ENGAGED', 'WALKTHROUGH_BOOKED', 'REPLIED')
                  )
            ),
            walkthroughs_booked = (
                SELECT COUNT(*)
                FROM "CampaignRecipients" cr
                WHERE cr.campaign_id = %s
                  AND cr.sent_at IS NOT NULL
                  AND (
                      cr.status = 'WALKTHROUGH_BOOKED'
                      OR EXISTS (
                          SELECT 1 FROM "Leads" l
                          WHERE l.id = cr.lead_id
                            AND (
                                NULLIF(TRIM(COALESCE(l.preferred_date, '')), '') IS NOT NULL
                                OR NULLIF(TRIM(COALESCE(l.walkthrough_event_id, '')), '') IS NOT NULL
                            )
                      )
                  )
            ),
            updated_at = CURRENT_TIMESTAMP
        WHERE id = %s;
    ''', (campaign_id, campaign_id, campaign_id, campaign_id, campaign_id, campaign_id))


CAMPAIGN_PLAYBOOK_PRESETS = {
    'general_commercial': {
        'label': '🏢 General Commercial Walkthrough & Flat-Rate Proposal',
        'sector': 'Commercial Facilities',
        'subject': '2027 operating budget: what is cleaning costing your team?',
        'body': """<p>Hi {first_name},</p>
<p>You probably already have in-house staff or a cleaning crew handling the cleaning. Still, staff burnout, turnover, and chasing missed tasks cost far more than reliable commercial cleaning.</p>
<p>HWB Cleaning Services LLC is my company. Through a brief, no-obligation walkthrough and written backup quote for {facility_name}, here are three specific benefits you get:</p>
<ol style="margin: 0.5rem 0 1rem 1.25rem; padding: 0; line-height: 1.6;">
    <li style="margin-bottom: 6px;"><strong>Operational Preparedness:</strong> Accurate scope and pricing ready to renegotiate your current contract, cover replacement emergencies, or submit for your 2027 budget to regional management or your board.</li>
    <li style="margin-bottom: 6px;"><strong>Custom Scope of Work:</strong> A clear, room-by-room plan built around your top priorities.</li>
    <li style="margin-bottom: 6px;"><strong>Hours Back for Your Team:</strong> Hand off nightly floors, restrooms, and trash removal so you and your staff get those hours back for other priorities.</li>
</ol>
<p>Our background-checked crews use measured floor care, color-coded cloths, and strict nightly alarm lock-up.</p>
<p>Would you be open to a brief conversation about your current cleaning program? Feel free to reply to my email or pick a time on my calendar:<br />
<a href="{booking_link}" style="display: inline-block; background: #2563eb; color: #ffffff; padding: 10px 20px; text-decoration: none; border-radius: 6px; font-weight: 700; margin-top: 10px;">Schedule a Brief Conversation on Humberto's Calendar</a></p>
<p>Sincerely,<br />
<strong>{sender_name}</strong><br />
{sender_title} | HWB Cleaning Services LLC<br />
(214) 586-0257 | sales@hwbcleaning.com</p>
<p style="font-size: 0.84rem; color: #64748b; margin-top: 14px;">
    If you prefer not to receive future emails from me, <a href="{unsubscribe_link}" style="color: #2563eb; text-decoration: underline;">click here to unsubscribe</a>.
</p>"""
    },
    'daycare': {
        'label': '🧸 Childcare & Daycare Operational Preparedness + 2027 Backup Quote',
        'sector': 'Licensed Childcare',
        'subject': '2027 operating budget: what is cleaning costing your team?',
        'body': """<p>Hi {first_name},</p>
<p>You probably already have your teachers or a cleaning crew handling the cleaning. Still, staff burnout, turnover, and retraining cost far more than professional cleaning.</p>
<p>HWB Cleaning Services is my company. Through a brief, no-obligation walkthrough and written backup quote for {facility_name}, here are three specific benefits you get:</p>
<ol style="margin: 0.5rem 0 1rem 1.25rem; padding: 0; line-height: 1.6;">
    <li style="margin-bottom: 6px;"><strong>Operational Preparedness:</strong> Accurate scope and pricing ready to renegotiate your current contract, cover replacement emergencies, or submit for your 2027 budget to regional management or your board.</li>
    <li style="margin-bottom: 6px;"><strong>Custom Scope of Work:</strong> A clear, room-by-room plan built around your top priorities.</li>
    <li style="margin-bottom: 6px;"><strong>Hours Back for Your Team:</strong> Hand off nightly floors, restrooms, and diaper pails so you and your teachers get your evenings back.</li>
</ol>
<p>Our background-checked crews use residue-free floor dilution, color-coded cloths, and strict nightly alarm lock-up (<a href="https://www.hwbcleaning.com/facilities/daycare-childcare" style="color: #2563eb; font-weight: 700; text-decoration: underline;">view our Daycare Standards</a>).</p>
<p>Would you be open to a brief conversation about your current cleaning program? Feel free to reply to my email or pick a time on my calendar:<br />
<a href="{booking_link}" style="display: inline-block; background: #2563eb; color: #ffffff; padding: 10px 20px; text-decoration: none; border-radius: 6px; font-weight: 700; margin-top: 10px;">Schedule a Brief Conversation on Humberto's Calendar</a></p>
<p>Sincerely,<br />
<strong>{sender_name}</strong><br />
{sender_title} | HWB Cleaning Services LLC<br />
(214) 586-0257 | sales@hwbcleaning.com</p>
<p style="font-size: 0.84rem; color: #64748b; margin-top: 14px;">
    If you prefer not to receive future emails from me, <a href="{unsubscribe_link}" style="color: #2563eb; text-decoration: underline;">click here to unsubscribe</a>.
</p>"""
    },
    'office': {
        'label': '🏙️ Corporate Office & Multi-Tenant Nightly Janitorial',
        'sector': 'Commercial Offices',
        'subject': 'After-hours commercial janitorial scope for {facility_name} in {city}',
        'body': """<p>Hi {first_name},</p>
<p>When managing a corporate office facility in {city}, keeping clean workspaces, spotless restrooms, and fresh breakrooms without micromanaging your night crew is critical to team morale and client first impressions.</p>
<p>HWB Cleaning Services LLC provides dedicated after-hours janitorial service with flat monthly rates, zero surprise supply charges, and full commercial liability insurance.</p>
<ul style="margin: 0.5rem 0 1rem 1.25rem; padding: 0; line-height: 1.6;">
    <li style="margin-bottom: 6px;"><strong>Restroom Deep Sanitization:</strong> Complete disinfection of toilets, urinals, mirrors, sinks, partitions, and floors every night.</li>
    <li style="margin-bottom: 6px;"><strong>Breakrooms &amp; Kitchenettes:</strong> Wipe-down of tables, countertops, coffee stations, sinks, and appliance exteriors.</li>
    <li style="margin-bottom: 6px;"><strong>Trash &amp; Recycling Removal:</strong> Nightly desk-side and common area collection taken directly to property dumpsters.</li>
    <li style="margin-bottom: 6px;"><strong>High-Traffic Floor Care:</strong> Commercial HEPA backpack vacuuming across all carpeted offices and conference rooms, plus damp mopping on hard floors.</li>
</ul>
<p style="font-size: 0.88rem; color: #64748b; background: #f8fafc; border: 1px solid #e2e8f0; padding: 10px 14px; border-radius: 6px;">
    If you prefer not to receive commercial updates, please <a href="{unsubscribe_link}" style="color: #2563eb; text-decoration: underline; font-weight: 600;">click here to unsubscribe</a>.
</p>
<p>Would you be open to a 5-minute building walkthrough this Tuesday or Thursday to get a flat-rate monthly quote for {facility_name}?</p>
<p><a href="{booking_link}" style="display: inline-block; background: #2563eb; color: #ffffff; padding: 10px 20px; text-decoration: none; border-radius: 6px; font-weight: 700; margin-top: 10px;">Book a 5-Minute Walkthrough on Humberto's Calendar</a></p>
<p>Sincerely,<br />
<strong>{sender_name}</strong><br />
{sender_title} | HWB Cleaning Services LLC<br />
(214) 586-0257 | sales@hwbcleaning.com</p>"""
    },
    'medical': {
        'label': '🩺 Medical Clinic & Outpatient Terminal Disinfection',
        'sector': 'Medical & Clinical',
        'subject': 'Clinical terminal disinfection & after-hours cleaning for {facility_name}',
        'body': """<p>Hi {first_name},</p>
<p>Healthcare and clinical facilities in {city} require a significantly higher standard of sanitation than general office buildings. Cross-contamination prevention, EPA List N hospital-grade disinfectant dwell times, and documented inspections must be consistent every night.</p>
<p>HWB Cleaning Services LLC provides specialized after-hours clinical cleaning for medical offices, dental practices, and outpatient centers across North Texas:</p>
<ul style="margin: 0.5rem 0 1rem 1.25rem; padding: 0; line-height: 1.6;">
    <li style="margin-bottom: 6px;"><strong>Exam &amp; Procedure Rooms:</strong> Hospital-grade disinfection on exam tables, stools, counters, sinks, and door hardware.</li>
    <li style="margin-bottom: 6px;"><strong>Waiting Rooms &amp; Reception:</strong> High-touch patient seating, check-in counters, glass partitions, and restroom sanitization.</li>
    <li style="margin-bottom: 6px;"><strong>Color-Coded Microfiber &amp; HEPA Filtration:</strong> Strict zone separation so restroom tools never enter clinical or waiting areas.</li>
</ul>
<p style="font-size: 0.88rem; color: #64748b; background: #f8fafc; border: 1px solid #e2e8f0; padding: 10px 14px; border-radius: 6px;">
    If you prefer not to receive commercial updates, please <a href="{unsubscribe_link}" style="color: #2563eb; text-decoration: underline; font-weight: 600;">click here to unsubscribe</a>.
</p>
<p>Would you have 5 minutes this week for a quick walkthrough and flat-rate monthly proposal for {facility_name}?</p>
<p><a href="{booking_link}" style="display: inline-block; background: #2563eb; color: #ffffff; padding: 10px 20px; text-decoration: none; border-radius: 6px; font-weight: 700; margin-top: 10px;">Select a 5-Minute Time on Humberto's Calendar</a></p>
<p>Sincerely,<br />
<strong>{sender_name}</strong><br />
{sender_title} | HWB Cleaning Services LLC<br />
(214) 586-0257 | sales@hwbcleaning.com</p>"""
    },
    'construction': {
        'label': '🏗️ Post-Construction Rough/Final Clean & Subdivision Make-Ready',
        'sector': 'Commercial & Residential Construction',
        'subject': 'Post-construction rough/final clean & jobsite crew support for {facility_name}',
        'body': """<p>Hi {first_name},</p>
<p>Whether you are turning over a commercial build-out or keeping an active residential subdivision clean during home construction in {city}, having an OSHA-certified, insured cleaning crew on schedule keeps your superintendents focused on turnover deadlines.</p>
<p>HWB Cleaning Services LLC ($2M GL / Workers' Comp, 0.43 EMR) supports General Contractors and Homebuilders across two divisions:</p>
<ul style="margin: 0.5rem 0 1rem 1.25rem; padding: 0; line-height: 1.6;">
    <li style="margin-bottom: 6px;"><strong>Commercial CSI 01 74 23 (3-Phase Turnover):</strong> Phase 1 Rough Clean, Phase 2 Final Interior &amp; Glass Detailing, and Phase 3 Certificate of Occupancy Puff Clean.</li>
    <li style="margin-bottom: 6px;"><strong>New-Home Subdivision &amp; Street Cleanup:</strong> Active build-phase trade trash/scrap haul-off, neighborhood street &amp; curb sweeping, and model/spec home buyer walk-through detailing.</li>
</ul>
<p style="font-size: 0.88rem; color: #64748b; background: #f8fafc; border: 1px solid #e2e8f0; padding: 10px 14px; border-radius: 6px;">
    If you prefer not to receive commercial updates, please <a href="{unsubscribe_link}" style="color: #2563eb; text-decoration: underline; font-weight: 600;">click here to unsubscribe</a>.
</p>
<p>Send over your plan set or subdivision lot schedule anytime and a quote will be provided, or grab 5 minutes on my calendar here:</p>
<p><a href="{booking_link}" style="display: inline-block; background: #2563eb; color: #ffffff; padding: 10px 20px; text-decoration: none; border-radius: 6px; font-weight: 700; margin-top: 10px;">Book a 5-Minute Project Review with Humberto</a></p>
<p>Sincerely,<br />
<strong>{sender_name}</strong><br />
{sender_title} | HWB Cleaning Services LLC<br />
(214) 586-0257 | sales@hwbcleaning.com</p>"""
    }
}


_CAMPAIGN_RECIPIENTS_COLS_ENSURED = False


def _ensure_campaign_recipients_reversible_columns(cur) -> None:
    """
    Ensures CampaignRecipients has previous_lead_status and skip_reason columns
    for zero-loss reversible lead status restoration without acquiring DDL locks on every call.
    """
    global _CAMPAIGN_RECIPIENTS_COLS_ENSURED
    if _CAMPAIGN_RECIPIENTS_COLS_ENSURED:
        return
    cur.execute('''
        SELECT column_name
        FROM information_schema.columns
        WHERE table_schema = 'public'
          AND table_name = 'CampaignRecipients'
          AND column_name IN ('previous_lead_status', 'skip_reason');
    ''')
    existing = {r[0] if isinstance(r, tuple) else r.get('column_name') for r in cur.fetchall()}
    if 'previous_lead_status' not in existing:
        cur.execute('ALTER TABLE "CampaignRecipients" ADD COLUMN IF NOT EXISTS previous_lead_status VARCHAR(64);')
    if 'skip_reason' not in existing:
        cur.execute('ALTER TABLE "CampaignRecipients" ADD COLUMN IF NOT EXISTS skip_reason VARCHAR(128);')
    _CAMPAIGN_RECIPIENTS_COLS_ENSURED = True


def _log_campaign_worm_audit(cur, event_action: str, actor: str, payload: dict) -> str:
    """
    Writes a cryptographic WORM SHA-256 receipt into SecurityAuditLogs.
    """
    canonical = json.dumps(payload, sort_keys=True, default=str)
    digest = hashlib.sha256(canonical.encode('utf-8')).hexdigest()
    details_json = json.dumps({**payload, 'worm_sha256': digest}, sort_keys=True, default=str)
    cur.execute('''
        INSERT INTO "SecurityAuditLogs" (
            event_category, event_action, username, ip_address,
            endpoint, http_method, status_code, severity, details
        )
        VALUES ('MARKETING_WORM', %s, %s, '127.0.0.1', '/api/v1/marketing/campaign', 'POST', 200, 'INFO', %s::jsonb);
    ''', (event_action[:50], (actor or 'Executive')[:100], details_json))
    return digest


def detect_leads_sector_playbook(leads_rows: list) -> str:
    """
    Automatically classifies bulk-selected leads into the best-matching commercial playbook
    based on center_name, industry, and facility_type keywords.
    """
    counts = {'daycare': 0, 'medical': 0, 'construction': 0, 'office': 0}
    for row in leads_rows or []:
        text = " ".join([
            str(row.get('center_name') or ''),
            str(row.get('industry') or ''),
            str(row.get('facility_type') or '')
        ]).lower()
        if any(k in text for k in ('child', 'daycare', 'montessori', 'preschool', 'academy', 'kids', 'learning', 'school', 'toddler', 'nursery')):
            counts['daycare'] += 1
        elif any(k in text for k in ('medical', 'clinic', 'dental', 'ortho', 'health', 'hospital', 'urgent care', 'pediatric', 'surgery', 'physician')):
            counts['medical'] += 1
        elif any(k in text for k in ('construct', 'builder', 'contractor', 'homes', 'development', 'grading', 'framing', 'roofing', 'architect')):
            counts['construction'] += 1
        elif any(k in text for k in ('office', 'corporate', 'tower', 'plaza', 'suite', 'financial', 'law', 'realty', 'insurance', 'bank', 'accounting', 'consulting')):
            counts['office'] += 1

    best_key, best_val = max(counts.items(), key=lambda kv: kv[1])
    total = len(leads_rows or [])
    if best_val > 0 and best_val >= max(1, int(total * 0.35)):
        return best_key
    return 'general_commercial'


def get_playbook_for_sector(target_sector: str = '', playbook_key: str = '') -> dict:
    """
    Resolves the canonical playbook dictionary from either an explicit playbook_key
    or the campaign's target_sector label. Never falls back to daycare copy for non-daycare sectors.
    """
    pk = (playbook_key or '').strip().lower()
    if pk in CAMPAIGN_PLAYBOOK_PRESETS:
        return CAMPAIGN_PLAYBOOK_PRESETS[pk]
    sec = (target_sector or '').strip().lower()
    if any(k in sec for k in ('child', 'daycare', 'school', 'montessori')):
        return CAMPAIGN_PLAYBOOK_PRESETS['daycare']
    if any(k in sec for k in ('medical', 'clinic', 'health', 'dental')):
        return CAMPAIGN_PLAYBOOK_PRESETS['medical']
    if any(k in sec for k in ('construct', 'builder', 'gc', 'subdivision')):
        return CAMPAIGN_PLAYBOOK_PRESETS['construction']
    if any(k in sec for k in ('office', 'corporate', 'tenant')):
        return CAMPAIGN_PLAYBOOK_PRESETS['office']
    return CAMPAIGN_PLAYBOOK_PRESETS['general_commercial']


@crm_api_bp.route('/api/v1/marketing/campaigns/list', methods=['GET'])
@login_required
def api_marketing_campaigns_list():
    """
    Returns active and paused marketing campaigns plus playbook presets for the Enroll Selected Leads modal.
    """
    if not (
        current_user.has_permission('campaigns', 'view')
        or current_user.has_permission('campaigns', 'edit')
        or current_user.has_permission('outbox', 'view')
    ):
        return log_and_abort_abac('campaigns', 'view')
    db_url = current_app.config.get('DATABASE_URL')
    conn = None
    try:
        conn = get_db(db_url)
        with conn.cursor() as cur:
            cur.execute('''
                SELECT id, campaign_code, name, target_sector, target_geo, status,
                       sender_persona, daily_throttle_limit, email_subject_template,
                       total_targets, staged_count, sent_count, opened_count, walkthroughs_booked
                FROM "MarketingCampaigns"
                ORDER BY (CASE WHEN LOWER(status) = 'active' THEN 0 WHEN LOWER(status) = 'paused' THEN 1 ELSE 2 END),
                         id DESC;
            ''')
            rows = [serialize_row(r) for r in cur.fetchall()]
            return jsonify({
                'status': 'success',
                'campaigns': rows,
                'playbooks': CAMPAIGN_PLAYBOOK_PRESETS
            })
    except Exception as e:
        return jsonify({'status': 'error', 'message': str(e)}), 500
    finally:
        if conn: conn.close()


def _resolve_bulk_selected_lead_ids(cur, raw_lead_ids: list, select_all_matching: bool = False, filter_params: dict = None) -> list:
    """
    Resolves either explicit lead_ids or cross-page select_all_matching filter criteria
    into a deduplicated list of integer Lead IDs.
    """
    explicit_ids = [int(x) for x in (raw_lead_ids or []) if str(x).isdigit()]
    if not select_all_matching:
        return explicit_ids

    fp = filter_params or {}
    where_parts = ['is_converted = FALSE', 'is_commercial = TRUE']
    where_vals = []
    q_str = (fp.get('q') or '').strip()
    owner_filter = str(fp.get('owner_id') or '').strip()
    m_and_a_flag = str(fp.get('m_and_a') or '').lower() == 'true'
    dup_flag = str(fp.get('duplicates_only') or '').lower() == 'true'
    camp_flag = str(fp.get('campaign_filter') or '').strip()
    active_flag = str(fp.get('active_only') or '').lower() == 'true'

    if dup_flag:
        where_parts.append('COALESCE(is_duplicate, FALSE) = TRUE')
    else:
        where_parts.append('COALESCE(is_duplicate, FALSE) = FALSE')

    if m_and_a_flag:
        where_parts.append("acquisition_tier IN ('Tier 1 Prime (10k+ SF)', 'Tier 2 Growth (5k-10k SF)', 'Tier 3 Bolt-On (<5k SF)')")

    if camp_flag == 'in_campaign':
        where_parts.append("(status = 'In Campaign' OR EXISTS (SELECT 1 FROM \"CampaignRecipients\" cr WHERE cr.lead_id = \"Leads\".id AND UPPER(COALESCE(cr.status, '')) IN ('SENT', 'OPENED', 'CLICKED', 'REPLIED', 'STAGED', 'QUEUED', 'ENROLLED')))")
    elif camp_flag == 'ready_not_enrolled':
        where_parts.append("campaign_ready = TRUE AND COALESCE(is_dnc, FALSE) = FALSE AND COALESCE(status, '') != 'In Campaign'")

    if owner_filter:
        if owner_filter.lower() in ('unassigned', 'none', 'null', '0'):
            where_parts.append('owner_id IS NULL')
        elif owner_filter.isdigit():
            where_parts.append('owner_id = %s')
            where_vals.append(int(owner_filter))

    if active_flag:
        where_parts.append('''EXISTS (
            SELECT 1 FROM "GlobalActivities" ga_f
            WHERE ga_f.parent_type = 'Lead' AND ga_f.parent_id = "Leads".id
              AND COALESCE(ga_f.description, '') NOT ILIKE '%%Auto-ingested%%'
              AND COALESCE(ga_f.description, '') NOT ILIKE '%%Bulk Import%%'
        )''')

    if q_str:
        s_clauses, s_params = parse_advanced_search(q_str, 'leads')
        if s_clauses:
            where_parts.extend(s_clauses)
            where_vals.extend(s_params)

    sql_match = f'SELECT id FROM "Leads" WHERE {" AND ".join(where_parts)} ORDER BY id ASC LIMIT 5000;'
    cur.execute(sql_match, tuple(where_vals))
    matched_ids = [r[0] if isinstance(r, tuple) else r['id'] for r in cur.fetchall()]
    combined = list(dict.fromkeys(matched_ids + explicit_ids))
    return combined


@crm_api_bp.route('/api/v1/marketing/campaign/preflight-check', methods=['POST'])
@login_required
def api_marketing_campaign_preflight_check():
    """
    Performs a real-time pre-enrollment eligibility check on bulk-selected lead_ids
    before the operator submits the Send to Campaign modal.
    Returns exact counts and facility names for:
      - eligible_leads (valid email, TX geofence, not DNC/Unsubscribed/Suppressed, not duplicate)
      - missing_email_leads (no email on file)
      - suppressed_dnc_leads (DNC, Unsubscribed, Out-of-State, or EmailSuppressionList)
      - duplicate_leads (already enrolled in the selected campaign_id or duplicate inbox in selection)
      - detected_playbook & playbooks dictionary
    """
    if not current_user.has_permission('campaigns', 'edit'):
        return log_and_abort_abac('campaigns', 'edit')
    data = request.get_json() or {}
    raw_lead_ids = data.get('lead_ids') or []
    select_all_matching = bool(data.get('select_all_matching', False))
    filter_params = data.get('filter_params') or {}
    campaign_id = data.get('campaign_id')

    db_url = current_app.config.get('DATABASE_URL')
    conn = None
    try:
        conn = get_db(db_url)
        with conn.cursor() as cur:
            _ensure_campaign_recipients_reversible_columns(cur)
            lead_ids = _resolve_bulk_selected_lead_ids(cur, raw_lead_ids, select_all_matching, filter_params)
            if not lead_ids:
                return jsonify({'status': 'error', 'message': 'No leads selected for pre-flight check.'}), 400
            if getattr(current_user, 'role', '') == 'Sales':
                cur.execute('SELECT id FROM "Leads" WHERE id = ANY(%s) AND owner_id = %s;', (lead_ids, current_user.id))
                lead_ids = [r[0] if isinstance(r, tuple) else r['id'] for r in cur.fetchall()]
                if not lead_ids:
                    return jsonify({
                        'status': 'error',
                        'message': 'Access restricted: Sales personnel may only check leads assigned to their profile.'
                    }), 403
            cur.execute('''
                SELECT id, center_name, director, email, phone, city, county, state,
                       capacity, sqf, is_dnc, status, email_hygiene_status,
                       industry, facility_type
                FROM "Leads"
                WHERE id = ANY(%s)
                ORDER BY capacity DESC NULLS LAST, id ASC;
            ''', (lead_ids,))
            leads_rows = [dict(r) for r in cur.fetchall()]

            existing_campaign_emails = set()
            if campaign_id and str(campaign_id).isdigit():
                cur.execute('''
                    SELECT LOWER(TRIM(recipient_email))
                    FROM "CampaignRecipients"
                    WHERE campaign_id = %s AND recipient_email IS NOT NULL;
                ''', (int(campaign_id),))
                for erow in cur.fetchall():
                    val = erow[0] if isinstance(erow, tuple) else erow.get('lower')
                    if val:
                        existing_campaign_emails.add(val)

            candidate_emails = list({
                (r.get('email') or '').strip().lower()
                for r in leads_rows
                if (r.get('email') or '').strip() and '@' in (r.get('email') or '')
            })
            suppressed_emails = set()
            if candidate_emails:
                cur.execute('''
                    SELECT email_lower FROM "EmailSuppressionList"
                    WHERE email_lower = ANY(%s);
                ''', (candidate_emails,))
                for srow in cur.fetchall():
                    sval = srow[0] if isinstance(srow, tuple) else srow.get('email_lower')
                    if sval:
                        suppressed_emails.add(sval)

            eligible_leads = []
            missing_email_leads = []
            suppressed_dnc_leads = []
            duplicate_leads = []
            seen_batch_emails = set()

            for lrow in leads_rows:
                lid = lrow['id']
                fname = lrow.get('center_name') or f'Lead #{lid}'
                raw_email = (lrow.get('email') or '').strip().lower()
                lstate = (lrow.get('state') or 'TX').strip().upper()
                lstatus = (lrow.get('status') or '').strip()
                is_dnc = bool(lrow.get('is_dnc'))
                hygiene = (lrow.get('email_hygiene_status') or '').strip()

                if not raw_email or '@' not in raw_email:
                    missing_email_leads.append({
                        'id': lid,
                        'facility_name': fname,
                        'city': lrow.get('city') or 'TX',
                        'phone': lrow.get('phone') or '',
                        'reason': 'Missing email address'
                    })
                    continue

                if raw_email in existing_campaign_emails or raw_email in seen_batch_emails:
                    duplicate_leads.append({
                        'id': lid,
                        'facility_name': fname,
                        'email': raw_email,
                        'reason': 'Already in campaign' if raw_email in existing_campaign_emails else 'Duplicate inbox in selection'
                    })
                    continue

                if (
                    raw_email in suppressed_emails
                    or not is_email_compliance_eligible(
                        raw_email,
                        raw_state=lstate,
                        is_dnc=is_dnc,
                        status=lstatus,
                        hygiene_status=hygiene
                    )
                ):
                    reason = 'Suppression list / Unsubscribed'
                    if is_dnc or lstatus == 'Do Not Call (DNC)':
                        reason = 'Marked Do Not Call (DNC)'
                    elif lstate in COMPLIANCE_BLOCKED_STATES:
                        reason = f'Restricted State ({lstate})'
                    elif any(raw_email.endswith(sfx) for sfx in COMPLIANCE_BLOCKED_DOMAIN_SUFFIXES):
                        reason = 'Public / Government Domain'
                    suppressed_dnc_leads.append({
                        'id': lid,
                        'facility_name': fname,
                        'email': raw_email,
                        'reason': reason
                    })
                    continue

                seen_batch_emails.add(raw_email)
                eligible_leads.append({
                    'id': lid,
                    'facility_name': fname,
                    'director': lrow.get('director') or 'Facility Director',
                    'email': raw_email,
                    'city': lrow.get('city') or 'North Texas',
                    'status': lstatus or 'New'
                })

            detected_key = detect_leads_sector_playbook(leads_rows)
            detected_pb = CAMPAIGN_PLAYBOOK_PRESETS.get(detected_key, CAMPAIGN_PLAYBOOK_PRESETS['general_commercial'])

            return jsonify({
                'status': 'success',
                'total_selected': len(leads_rows),
                'eligible_count': len(eligible_leads),
                'missing_email_count': len(missing_email_leads),
                'suppressed_dnc_count': len(suppressed_dnc_leads),
                'duplicate_count': len(duplicate_leads),
                'eligible_leads': eligible_leads[:15],
                'missing_email_leads': missing_email_leads[:15],
                'suppressed_dnc_leads': suppressed_dnc_leads[:15],
                'duplicate_leads': duplicate_leads[:15],
                'missing_email_ids': [x['id'] for x in missing_email_leads],
                'detected_playbook': detected_key,
                'detected_sector_label': detected_pb['label'],
                'playbooks': CAMPAIGN_PLAYBOOK_PRESETS
            })
    except Exception as e:
        return jsonify({'status': 'error', 'message': str(e)}), 500
    finally:
        if conn: conn.close()


@crm_api_bp.route('/api/v1/marketing/campaign/enroll-leads', methods=['POST'])
@login_required
def api_marketing_campaign_enroll_leads():
    """
    Enrolls specific checked lead_ids from the Leads module into an existing or newly created
    MarketingCampaign:
      1. Enforces CAN-SPAM / DNC / Geofence suppression and blocks creating empty 0-lead campaigns.
      2. Snapshots previous_lead_status on CampaignRecipients for zero-loss reversible rollback.
      3. Persists sector-matched Playbook subject & body templates so generate-drafts never falls back to daycare copy on non-daycare leads.
      4. Updates Leads.status to 'In Campaign' ('In Email Outreach') across all non-converted stages.
      5. Logs a cryptographic WORM SHA-256 enrollment receipt in SecurityAuditLogs.
    """
    if not current_user.has_permission('campaigns', 'edit'):
        return log_and_abort_abac('campaigns', 'edit')
    data = request.get_json() or {}
    raw_lead_ids = data.get('lead_ids') or []
    select_all_matching = bool(data.get('select_all_matching', False))
    filter_params = data.get('filter_params') or {}

    campaign_id = data.get('campaign_id')
    campaign_name = (data.get('campaign_name') or '').strip()
    stage_drafts = bool(data.get('stage_drafts', True))
    playbook_key = (data.get('playbook_key') or '').strip().lower()
    sender_persona = (data.get('sender_persona') or 'Humberto Dominguez (Owner & Operator)').strip()
    custom_subject = (data.get('email_subject_template') or '').strip()
    custom_body = (data.get('email_body_template') or '').strip()

    db_url = current_app.config.get('DATABASE_URL')
    conn = None
    try:
        conn = get_db(db_url)
        with conn.cursor() as cur:
            _ensure_campaign_recipients_reversible_columns(cur)
            lead_ids = _resolve_bulk_selected_lead_ids(cur, raw_lead_ids, select_all_matching, filter_params)
            if not lead_ids:
                return jsonify({'status': 'error', 'message': 'Please select at least one lead to enroll.'}), 400
            if getattr(current_user, 'role', '') == 'Sales':
                cur.execute('SELECT id FROM "Leads" WHERE id = ANY(%s) AND owner_id = %s;', (lead_ids, current_user.id))
                lead_ids = [r[0] if isinstance(r, tuple) else r['id'] for r in cur.fetchall()]
                if not lead_ids:
                    return jsonify({
                        'status': 'error',
                        'message': 'Access restricted: Sales personnel may only enroll leads assigned to their profile.'
                    }), 403
            user_label = getattr(current_user, 'full_name', None) or getattr(current_user, 'username', 'Executive')

            cur.execute('''
                SELECT id, center_name, director, email, city, county, state, capacity, sqf,
                       is_dnc, status, email_hygiene_status, industry, facility_type
                FROM "Leads"
                WHERE id = ANY(%s)
                ORDER BY capacity DESC NULLS LAST, id ASC;
            ''', (lead_ids,))
            leads_rows = [dict(r) for r in cur.fetchall()]

            is_existing_campaign = bool(campaign_id and str(campaign_id).isdigit())
            seen_emails = set()
            if not is_existing_campaign and campaign_name:
                # Idempotent retry guard: if an active campaign with the exact same name was created in the last 10 minutes, reuse it
                cur.execute('''
                    SELECT * FROM "MarketingCampaigns"
                    WHERE LOWER(TRIM(name)) = LOWER(TRIM(%s))
                      AND status = 'Active'
                      AND created_at >= (CURRENT_TIMESTAMP - INTERVAL '10 minutes')
                    ORDER BY id DESC
                    LIMIT 1;
                ''', (campaign_name,))
                existing_recent = cur.fetchone()
                if existing_recent:
                    is_existing_campaign = True
                    campaign = existing_recent
                    campaign_id = _row_val(campaign, 'id', 0)

            if is_existing_campaign:
                campaign_id = int(campaign_id)
                cur.execute('SELECT * FROM "MarketingCampaigns" WHERE id = %s;', (campaign_id,))
                campaign = cur.fetchone()
                if not campaign:
                    return jsonify({'status': 'error', 'message': 'Selected campaign not found.'}), 404
                campaign_code = _row_val(campaign, 'campaign_code', 1)
                campaign_name = _row_val(campaign, 'name', 2)
                sender_persona = (campaign.get('sender_persona') if isinstance(campaign, dict) else None) or sender_persona
                cur.execute('SELECT LOWER(TRIM(recipient_email)) AS email_lower FROM "CampaignRecipients" WHERE campaign_id = %s;', (campaign_id,))
                for erow in cur.fetchall():
                    val = _row_val(erow, 'email_lower', 0)
                    if val:
                        seen_emails.add(val)

            # Pre-fetch all suppressed emails in 1 set-based SQL query instead of N per-row queries
            candidate_emails = list({(r.get('email') or '').strip().lower() for r in leads_rows if (r.get('email') or '').strip()})
            suppressed_set = set()
            if candidate_emails:
                cur.execute('SELECT email_lower FROM "EmailSuppressionList" WHERE email_lower = ANY(%s);', (candidate_emails,))
                for srow in cur.fetchall():
                    sval = _row_val(srow, 'email_lower', 0)
                    if sval:
                        suppressed_set.add(sval.strip().lower())

            # Pre-validate leads before creating any new campaign record so 0-eligible selections never spawn orphan campaigns
            eligible_rows = []
            skipped_missing_email = 0
            skipped_suppressed_dnc = 0
            skipped_duplicate = 0

            for lrow in leads_rows:
                raw_email = (lrow.get('email') or '').strip().lower()
                lstate = (lrow.get('state') or 'TX').strip().upper()
                lstatus = (lrow.get('status') or '').strip()
                if not raw_email or '@' not in raw_email:
                    skipped_missing_email += 1
                    continue
                if raw_email in seen_emails:
                    skipped_duplicate += 1
                    continue
                if raw_email in suppressed_set or not is_email_compliance_eligible(
                    raw_email,
                    raw_state=lstate,
                    is_dnc=bool(lrow.get('is_dnc')),
                    status=lstatus,
                    hygiene_status=(lrow.get('email_hygiene_status') or '')
                ):
                    skipped_suppressed_dnc += 1
                    continue
                seen_emails.add(raw_email)
                eligible_rows.append(lrow)

            skipped_count = skipped_missing_email + skipped_suppressed_dnc + skipped_duplicate
            if not eligible_rows:
                reasons = []
                if skipped_missing_email:
                    reasons.append(f"{skipped_missing_email} missing email address")
                if skipped_suppressed_dnc:
                    reasons.append(f"{skipped_suppressed_dnc} DNC/Unsubscribed/Restricted")
                if skipped_duplicate:
                    reasons.append(f"{skipped_duplicate} already enrolled in this campaign")
                reason_str = ", ".join(reasons) or "none had a valid email address"
                return jsonify({
                    'status': 'error',
                    'enrolled_count': 0,
                    'skipped_count': skipped_count,
                    'skipped_breakdown': {
                        'missing_email': skipped_missing_email,
                        'suppressed_dnc': skipped_suppressed_dnc,
                        'duplicate': skipped_duplicate
                    },
                    'message': f"Cannot enroll leads: 0 of the {len(leads_rows)} selected lead(s) are eligible for email outreach ({reason_str})."
                }), 400

            auto_pb_key = playbook_key if playbook_key in CAMPAIGN_PLAYBOOK_PRESETS else detect_leads_sector_playbook(eligible_rows)
            selected_playbook = get_playbook_for_sector(playbook_key=auto_pb_key)

            if not is_existing_campaign:
                if not campaign_name:
                    campaign_name = f"Targeted Commercial Outreach ({datetime.datetime.now().strftime('%m/%d/%Y')})"
                campaign_code = f"CMP-{datetime.datetime.now().strftime('%Y%m%d')}-{uuid.uuid4().hex[:4].upper()}"
                subject_tmpl = custom_subject or selected_playbook['subject']
                body_tmpl = custom_body or selected_playbook['body']
                target_sector = selected_playbook['sector']
                cur.execute('''
                    INSERT INTO "MarketingCampaigns" (
                        campaign_code, name, target_sector, target_geo, cadence_type,
                        sender_persona, status, daily_throttle_limit,
                        email_subject_template, email_body_template, created_by
                    ) VALUES (%s, %s, %s, 'Texas Targeted', '1-Step Intro with Calendar Link',
                              %s, 'Active', 50, %s, %s, %s)
                    RETURNING *;
                ''', (campaign_code, campaign_name, target_sector, sender_persona, subject_tmpl, body_tmpl, user_label))
                campaign = cur.fetchone()
                campaign_id = campaign['id']
            else:
                fallback_pb = get_playbook_for_sector(target_sector=campaign.get('target_sector'), playbook_key=auto_pb_key)
                subject_tmpl = custom_subject or (campaign.get('email_subject_template') or '').strip() or fallback_pb['subject']
                body_tmpl = custom_body or (campaign.get('email_body_template') or '').strip() or fallback_pb['body']
                if custom_subject or custom_body or not (campaign.get('email_body_template') or '').strip():
                    cur.execute('''
                        UPDATE "MarketingCampaigns"
                        SET email_subject_template = %s,
                            email_body_template = %s,
                            updated_at = CURRENT_TIMESTAMP
                        WHERE id = %s;
                    ''', (subject_tmpl, body_tmpl, campaign_id))

            enrolled_count = 0
            drafts_created = 0
            enrolled_lead_ids = []
            created_outbox_ids = []

            is_lauri = 'lauri' in (sender_persona or '').lower()
            sender_name_val = 'Lauri Tells' if is_lauri else 'Humberto Dominguez'
            sender_title_val = 'VP of Sales & Marketing' if is_lauri else 'Owner & Operator'

            for lrow in eligible_rows:
                lid = lrow['id']
                raw_email = (lrow.get('email') or '').strip().lower()
                prev_status = (lrow.get('status') or 'New').strip() or 'New'
                if prev_status == 'In Campaign':
                    prev_status = 'New'

                token = uuid.uuid4().hex
                director_name = (lrow.get('director') or '').strip()
                if not director_name or director_name.lower() in ('none', 'unknown', '--'):
                    director_name = 'Facility Director'
                center_name = lrow.get('center_name') or 'Commercial Facility'
                city = lrow.get('city') or 'Texas'
                county = lrow.get('county') or 'Texas'
                cap = lrow.get('capacity') or 0
                sqf = lrow.get('sqf') or 0

                cur.execute('''
                    INSERT INTO "CampaignRecipients" (
                        campaign_id, lead_id, recipient_email, recipient_name,
                        facility_name, city, county, capacity, sqf,
                        current_step, status, tracking_token, previous_lead_status
                    ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, 1, 'STAGED', %s, %s)
                    RETURNING id;
                ''', (campaign_id, lid, raw_email, director_name, center_name, city, county, cap, sqf, token, prev_status))
                recip_id = _row_val(cur.fetchone(), 'id', 0)
                enrolled_count += 1
                enrolled_lead_ids.append(lid)

                if stage_drafts:
                    recip_dict = {
                        'recipient_email': raw_email,
                        'recipient_name': director_name,
                        'facility_name': center_name,
                        'city': city,
                        'county': county,
                        'capacity': cap,
                        'sqf': sqf,
                        'sender_name': sender_name_val,
                        'sender_title': sender_title_val
                    }
                    rendered_subject = replace_email_tokens(subject_tmpl, recip_dict, token)
                    rendered_body = replace_email_tokens(body_tmpl, recip_dict, token)
                    rendered_body = rendered_body.replace('{sender_name}', sender_name_val).replace('{sender_title}', sender_title_val)
                    full_html = format_marketing_letterhead(rendered_body, token)

                    cur.execute('''
                        INSERT INTO "PendingOutbox" (
                            recipient, subject, body, created_at, status, tracking_token, campaign_id, recipient_id
                        ) VALUES (%s, %s, %s, CURRENT_DATE, 'PENDING', %s, %s, %s)
                        RETURNING id;
                    ''', (raw_email, rendered_subject, full_html, token, campaign_id, recip_id))
                    outbox_id = _row_val(cur.fetchone(), 'id', 0)
                    created_outbox_ids.append(outbox_id)

                    cur.execute('''
                        UPDATE "CampaignRecipients"
                        SET outbox_id = %s, status = 'AWAITING_APPROVAL', updated_at = CURRENT_TIMESTAMP
                        WHERE id = %s;
                    ''', (outbox_id, recip_id))
                    drafts_created += 1

                cur.execute('''
                    INSERT INTO "GlobalActivities" (parent_id, parent_type, activity_type, description)
                    VALUES (%s, 'Lead', 'Marketing Outreach', %s);
                ''', (lid, f"Enrolled in marketing campaign '{campaign_name}' ({campaign_code}) by {user_label} (Prior status: '{prev_status}' -> 'In Email Outreach')."))

            if enrolled_lead_ids:
                cur.execute('''
                    UPDATE "Leads"
                    SET last_campaigned_at = CURRENT_TIMESTAMP,
                        status = CASE WHEN COALESCE(status, '') IN ('Won', 'Active Client', 'Converted') THEN status ELSE 'In Campaign' END,
                        updated_at = CURRENT_TIMESTAMP
                    WHERE id = ANY(%s);
                ''', (enrolled_lead_ids,))

            sync_campaign_telemetry_counts(cur, campaign_id)
            worm_hash = _log_campaign_worm_audit(cur, 'CAMPAIGN_ENROLLMENT_WORM', user_label, {
                'campaign_id': campaign_id,
                'campaign_code': campaign_code,
                'playbook_key': auto_pb_key,
                'enrolled_lead_ids': enrolled_lead_ids,
                'drafts_created': drafts_created,
                'skipped_breakdown': {
                    'missing_email': skipped_missing_email,
                    'suppressed_dnc': skipped_suppressed_dnc,
                    'duplicate': skipped_duplicate
                }
            })
            conn.commit()
            try:
                from blueprints.operations import invalidate_operations_caches
                invalidate_operations_caches()
            except Exception:
                pass

            skip_note = f" ({skipped_count} skipped)" if skipped_count else ""
            return jsonify({
                'status': 'success',
                'campaign_id': campaign_id,
                'campaign_code': campaign_code,
                'campaign_name': campaign_name,
                'playbook_key': auto_pb_key,
                'enrolled_count': enrolled_count,
                'enrolled_lead_ids': enrolled_lead_ids,
                'drafts_created': drafts_created,
                'outbox_ids': created_outbox_ids,
                'skipped_count': skipped_count,
                'skipped_breakdown': {
                    'missing_email': skipped_missing_email,
                    'suppressed_dnc': skipped_suppressed_dnc,
                    'duplicate': skipped_duplicate
                },
                'worm_sha256': worm_hash,
                'message': f"Enrolled {enrolled_count} lead(s) into {campaign_code}{skip_note}" + (f" and staged {drafts_created} Outbox draft(s) for CEO review." if stage_drafts else ".")
            })
    except Exception as e:
        if conn: conn.rollback()
        return jsonify({'status': 'error', 'message': str(e)}), 500
    finally:
        if conn: conn.close()


@crm_api_bp.route('/api/v1/marketing/campaign/<int:campaign_id>/complete', methods=['POST'])
@login_required
def api_marketing_campaign_complete(campaign_id):
    """
    Completes an email marketing campaign:
    1. Cancels any unsent drafts in PendingOutbox for this campaign.
    2. Restores leads whose emails were never sent (STAGED / AWAITING_APPROVAL) to their exact previous_lead_status (or 'New').
    3. Advances leads who received the email (SENT) but never opened/clicked from 'In Campaign' to 'Contacted'
       so they enter the phone follow-up pool instead of remaining stuck in 'In Campaign'.
    4. Preserves all leads who already advanced to 'Engaged' (opened), 'Qualified' (clicked), or 'Unsubscribed'.
    5. Marks MarketingCampaigns.status = 'Completed' and synchronizes all counters.
    """
    if not current_user.has_permission('outbox', 'edit'):
        return log_and_abort_abac('outbox', 'edit')
    db_url = current_app.config.get('DATABASE_URL')
    conn = None
    try:
        conn = get_db(db_url)
        with conn.cursor() as cur:
            _ensure_campaign_recipients_reversible_columns(cur)
            cur.execute('SELECT id, campaign_code, name, status FROM "MarketingCampaigns" WHERE id = %s;', (campaign_id,))
            campaign = cur.fetchone()
            if not campaign:
                return jsonify({'status': 'error', 'message': 'Campaign not found.'}), 404

            code = campaign['campaign_code']
            name = campaign['name']
            user_label = getattr(current_user, 'full_name', None) or getattr(current_user, 'username', 'Executive')

            # 1. Cancel any remaining PENDING outbox drafts for this campaign
            cur.execute('''
                UPDATE "PendingOutbox"
                SET status = 'CANCELLED'
                WHERE campaign_id = %s AND UPPER(status) = 'PENDING';
            ''', (campaign_id,))
            cancelled_drafts = cur.rowcount

            # 2. Identify recipients who were never sent an email (STAGED / AWAITING_APPROVAL) and restore previous_lead_status
            cur.execute('''
                SELECT lead_id, previous_lead_status
                FROM "CampaignRecipients"
                WHERE campaign_id = %s
                  AND status IN ('STAGED', 'AWAITING_APPROVAL', 'CANCELLED', 'REJECTED')
                  AND sent_at IS NULL
                  AND lead_id IS NOT NULL;
            ''', (campaign_id,))
            unsent_rows = cur.fetchall()

            cur.execute('''
                UPDATE "CampaignRecipients"
                SET status = 'CANCELLED', updated_at = CURRENT_TIMESTAMP
                WHERE campaign_id = %s AND status IN ('STAGED', 'AWAITING_APPROVAL') AND sent_at IS NULL;
            ''', (campaign_id,))

            reverted_to_new = 0
            for r in unsent_rows:
                lid = r[0] if isinstance(r, tuple) else r.get('lead_id')
                prev_stat = (r[1] if isinstance(r, tuple) else r.get('previous_lead_status')) or 'New'
                if prev_stat == 'In Campaign':
                    prev_stat = 'New'
                if lid:
                    cur.execute('''
                        UPDATE "Leads"
                        SET status = %s, updated_at = CURRENT_TIMESTAMP
                        WHERE id = %s AND status = 'In Campaign';
                    ''', (prev_stat, lid))
                    reverted_to_new += cur.rowcount

            # 3. Advance leads who WERE sent the email (status='SENT' or sent_at IS NOT NULL) and are still 'In Campaign' -> 'Contacted'
            cur.execute('''
                SELECT DISTINCT lead_id
                FROM "CampaignRecipients"
                WHERE campaign_id = %s
                  AND (status = 'SENT' OR sent_at IS NOT NULL)
                  AND COALESCE(open_count, 0) = 0
                  AND COALESCE(click_count, 0) = 0
                  AND status != 'UNSUBSCRIBED'
                  AND lead_id IS NOT NULL;
            ''', (campaign_id,))
            sent_unopened_lead_ids = [r[0] if isinstance(r, tuple) else r['lead_id'] for r in cur.fetchall()]

            advanced_to_contacted = 0
            if sent_unopened_lead_ids:
                cur.execute('''
                    UPDATE "Leads"
                    SET status = 'Contacted', updated_at = CURRENT_TIMESTAMP
                    WHERE id = ANY(%s) AND status = 'In Campaign';
                ''', (sent_unopened_lead_ids,))
                advanced_to_contacted = cur.rowcount
                for lid in sent_unopened_lead_ids:
                    cur.execute('''
                        INSERT INTO "GlobalActivities" (parent_id, parent_type, activity_type, description)
                        VALUES (%s, 'Lead', 'Status Change', %s);
                    ''', (lid, f"Campaign '{name}' ({code}) completed. Lead advanced from 'In Email Outreach' to 'Contacted' for phone follow-up."))

            # 4. Update campaign status to Completed and sync counters
            cur.execute('''
                UPDATE "MarketingCampaigns"
                SET status = 'Completed', updated_at = CURRENT_TIMESTAMP
                WHERE id = %s;
            ''', (campaign_id,))
            sync_campaign_telemetry_counts(cur, campaign_id)

            cur.execute('''
                INSERT INTO "GlobalActivities" (parent_id, parent_type, activity_type, description)
                VALUES (1, 'System', 'Marketing Campaign Completed', %s);
            ''', (f"Campaign '{name}' ({code}) completed by {user_label}. {advanced_to_contacted} sent leads advanced to 'Contacted', {reverted_to_new} unsent leads restored to prior status, {cancelled_drafts} pending drafts cancelled.",))

            conn.commit()
            return jsonify({
                'status': 'success',
                'campaign_id': campaign_id,
                'campaign_code': code,
                'advanced_to_contacted': advanced_to_contacted,
                'reverted_to_new': reverted_to_new,
                'cancelled_drafts': cancelled_drafts,
                'message': f"Campaign {code} marked Completed: {advanced_to_contacted} sent lead(s) moved to 'Contacted' for phone follow-up; {reverted_to_new} unsent lead(s) restored to their prior status."
            })
    except Exception as e:
        if conn: conn.rollback()
        return jsonify({'status': 'error', 'message': str(e)}), 500
    finally:
        if conn: conn.close()


@crm_api_bp.route('/api/v1/marketing/campaign/<int:campaign_id>/toggle-status', methods=['POST'])
@login_required
def api_marketing_campaign_toggle_status(campaign_id):
    """
    Toggles marketing campaign status between Active and Paused.
    """
    if not current_user.has_permission('outbox', 'edit'):
        return log_and_abort_abac('outbox', 'edit')
    db_url = current_app.config.get('DATABASE_URL')
    conn = None
    try:
        conn = get_db(db_url)
        with conn.cursor() as cur:
            cur.execute('SELECT id, campaign_code, status FROM "MarketingCampaigns" WHERE id = %s', (campaign_id,))
            campaign = cur.fetchone()
            if not campaign:
                return jsonify({'status': 'error', 'message': 'Campaign not found.'}), 404

            cur_status = campaign.get('status') or 'Active'
            new_status = 'Paused' if cur_status.strip().lower() == 'active' else 'Active'

            cur.execute('''
                UPDATE "MarketingCampaigns"
                SET status = %s, updated_at = CURRENT_TIMESTAMP
                WHERE id = %s;
            ''', (new_status, campaign_id))
            conn.commit()

            return jsonify({
                'status': 'success',
                'new_status': new_status,
                'message': f"Campaign {campaign.get('campaign_code')} is now {new_status}."
            })
    except Exception as e:
        if conn: conn.rollback()
        return jsonify({'status': 'error', 'message': str(e)}), 500
    finally:
        if conn: conn.close()


@crm_api_bp.route('/api/v1/marketing/campaign/<int:campaign_id>/delete', methods=['POST', 'DELETE'])
@login_required
def api_marketing_campaign_delete(campaign_id):
    """
    Deletes a marketing campaign, removes associated unsent drafts, and restores
    enrolled leads with status 'In Campaign' back to their exact previous_lead_status (or 'New').
    """
    if not current_user.has_permission('outbox', 'delete'):
        return log_and_abort_abac('outbox', 'delete')
    db_url = current_app.config.get('DATABASE_URL')
    conn = None
    try:
        conn = get_db(db_url)
        with conn.cursor() as cur:
            _ensure_campaign_recipients_reversible_columns(cur)
            cur.execute('SELECT id, campaign_code, name FROM "MarketingCampaigns" WHERE id = %s', (campaign_id,))
            campaign = cur.fetchone()
            if not campaign:
                return jsonify({'status': 'error', 'message': 'Campaign not found.'}), 404

            code = campaign['campaign_code'] if isinstance(campaign, dict) else campaign[1]
            name = campaign['name'] if isinstance(campaign, dict) else campaign[2]

            # 1. Identify enrolled leads and their pre-campaign status
            cur.execute('''
                SELECT lead_id, previous_lead_status
                FROM "CampaignRecipients"
                WHERE campaign_id = %s AND lead_id IS NOT NULL;
            ''', (campaign_id,))
            lead_rows = cur.fetchall()

            # 2. Restore lead status back to exact prior status (or 'New') if currently 'In Campaign'
            reset_count = 0
            for r in lead_rows:
                lid = r[0] if isinstance(r, tuple) else r.get('lead_id')
                prev_stat = (r[1] if isinstance(r, tuple) else r.get('previous_lead_status')) or 'New'
                if prev_stat == 'In Campaign':
                    prev_stat = 'New'
                if lid:
                    cur.execute('''
                        UPDATE "Leads"
                        SET status = %s, updated_at = CURRENT_TIMESTAMP
                        WHERE id = %s AND status = 'In Campaign';
                    ''', (prev_stat, lid))
                    reset_count += cur.rowcount

            # 3. Purge unsent drafts from PendingOutbox
            cur.execute('''
                DELETE FROM "PendingOutbox"
                WHERE campaign_id = %s;
            ''', (campaign_id,))
            purged_drafts = cur.rowcount

            # 4. Delete the campaign (cascades to CampaignRecipients automatically)
            cur.execute('DELETE FROM "MarketingCampaigns" WHERE id = %s;', (campaign_id,))

            # 5. Insert audit log
            user_label = getattr(current_user, 'full_name', None) or getattr(current_user, 'username', 'Operator')
            cur.execute('''
                INSERT INTO "GlobalActivities" (parent_id, parent_type, activity_type, description)
                VALUES (1, 'System', 'Marketing Campaign Deleted', %s);
            ''', (f"Campaign '{name}' ({code}) deleted by {user_label}. {reset_count} leads restored to prior status, {purged_drafts} drafts removed.",))

            conn.commit()
            return jsonify({
                'status': 'success',
                'campaign_id': campaign_id,
                'campaign_code': code,
                'leads_reset': reset_count,
                'drafts_purged': purged_drafts,
                'message': f"Campaign {code} was deleted successfully. {reset_count} leads were restored to their prior status."
            })
    except Exception as e:
        if conn: conn.rollback()
        return jsonify({'status': 'error', 'message': str(e)}), 500
    finally:
        if conn: conn.close()


@crm_api_bp.route('/api/v1/marketing/campaign/reset-all', methods=['POST'])
@login_required
def api_marketing_campaign_reset_all():
    """
    Deletes all marketing campaigns, purges all campaign drafts, and restores all
    enrolled leads back to their exact previous_lead_status (or 'New') for a clean slate.
    """
    if not current_user.has_permission('outbox', 'delete'):
        return log_and_abort_abac('outbox', 'delete')
    db_url = current_app.config.get('DATABASE_URL')
    conn = None
    try:
        conn = get_db(db_url)
        with conn.cursor() as cur:
            _ensure_campaign_recipients_reversible_columns(cur)
            cur.execute('''
                SELECT lead_id, previous_lead_status
                FROM "CampaignRecipients"
                WHERE lead_id IS NOT NULL AND previous_lead_status IS NOT NULL;
            ''')
            for r in cur.fetchall():
                lid = r[0] if isinstance(r, tuple) else r.get('lead_id')
                pstat = (r[1] if isinstance(r, tuple) else r.get('previous_lead_status')) or 'New'
                if pstat != 'In Campaign':
                    cur.execute('''
                        UPDATE "Leads"
                        SET status = %s, updated_at = CURRENT_TIMESTAMP
                        WHERE id = %s AND status = 'In Campaign';
                    ''', (pstat, lid))

            # Fallback for any remaining leads in 'In Campaign'
            cur.execute('''
                UPDATE "Leads"
                SET status = 'New', updated_at = CURRENT_TIMESTAMP
                WHERE status = 'In Campaign';
            ''')
            leads_reset = cur.rowcount

            # 2. Purge all campaign drafts from PendingOutbox
            cur.execute('''
                DELETE FROM "PendingOutbox"
                WHERE campaign_id IS NOT NULL;
            ''')
            drafts_purged = cur.rowcount

            # 3. Delete all campaigns (cascades to CampaignRecipients)
            cur.execute('DELETE FROM "MarketingCampaigns";')
            campaigns_deleted = cur.rowcount

            # 4. Insert audit log in GlobalActivities
            user_label = getattr(current_user, 'full_name', None) or getattr(current_user, 'username', 'Operator')
            cur.execute('''
                INSERT INTO "GlobalActivities" (parent_id, parent_type, activity_type, description)
                VALUES (1, 'System', 'Marketing Suite Reset', %s);
            ''', (f"Marketing suite reset by {user_label}: {campaigns_deleted} campaigns deleted, {drafts_purged} drafts purged, {leads_reset} leads restored.",))

            conn.commit()
            return jsonify({
                'status': 'success',
                'campaigns_deleted': campaigns_deleted,
                'leads_reset': leads_reset,
                'drafts_purged': drafts_purged,
                'message': f"Marketing suite reset complete: {campaigns_deleted} campaigns deleted, {leads_reset} leads restored."
            })
    except Exception as e:
        if conn: conn.rollback()
        return jsonify({'status': 'error', 'message': str(e)}), 500
    finally:
        if conn: conn.close()


@crm_api_bp.route('/api/v1/marketing/campaign/<int:campaign_id>/template', methods=['GET'])
@login_required
def api_marketing_get_campaign_template(campaign_id):
    """
    Retrieves campaign copy templates, sender persona, and authenticated user email.
    """
    if not (current_user.has_permission('outbox', 'view') or current_user.has_permission('campaigns', 'edit')):
        return log_and_abort_abac('outbox', 'view')
    db_url = current_app.config.get('DATABASE_URL')
    conn = None
    try:
        conn = get_db(db_url)
        with conn.cursor() as cur:
            cur.execute('''
                SELECT id, campaign_code, name, target_sector, target_geo, cadence_type,
                       sender_persona, status, email_subject_template, email_body_template
                FROM "MarketingCampaigns"
                WHERE id = %s;
            ''', (campaign_id,))
            campaign = cur.fetchone()
            if not campaign:
                return jsonify({'status': 'error', 'message': 'Campaign not found.'}), 404

            user_email = getattr(current_user, 'email', None)
            if not user_email and hasattr(current_user, 'id'):
                cur.execute('SELECT email FROM "Users" WHERE id = %s', (current_user.id,))
                urow = cur.fetchone()
                if urow and urow['email']:
                    user_email = urow['email']

            return jsonify({
                'status': 'success',
                'campaign': serialize_row(campaign),
                'current_user_email': user_email or 'info@hwbcleaning.com'
            })
    except Exception as e:
        return jsonify({'status': 'error', 'message': str(e)}), 500
    finally:
        if conn: conn.close()


@crm_api_bp.route('/api/v1/marketing/campaign/<int:campaign_id>/save-template', methods=['POST'])
@login_required
def api_marketing_save_campaign_template(campaign_id):
    """
    Saves campaign subject and body copy, with optional mass-recalibration of queued drafts.
    """
    if not current_user.has_permission('outbox', 'edit'):
        return log_and_abort_abac('outbox', 'edit')
    data = request.get_json() or request.form
    subject_tmpl = (data.get('email_subject_template') or '').strip()
    body_tmpl = (data.get('email_body_template') or '').strip()
    recalibrate_outbox = bool(data.get('recalibrate_outbox', False))

    if not subject_tmpl or not body_tmpl:
        return jsonify({'status': 'error', 'message': 'Both Subject Line and Body copy are required.'}), 400

    db_url = current_app.config.get('DATABASE_URL')
    conn = None
    try:
        conn = get_db(db_url)
        with conn.cursor() as cur:
            cur.execute('SELECT id, campaign_code, name FROM "MarketingCampaigns" WHERE id = %s', (campaign_id,))
            campaign = cur.fetchone()
            if not campaign:
                return jsonify({'status': 'error', 'message': 'Campaign not found.'}), 404

            cur.execute('''
                UPDATE "MarketingCampaigns"
                SET email_subject_template = %s, email_body_template = %s, updated_at = CURRENT_TIMESTAMP
                WHERE id = %s;
            ''', (subject_tmpl, body_tmpl, campaign_id))

            recalibrated_count = 0
            if recalibrate_outbox:
                cur.execute('''
                    SELECT po.id, po.recipient_id, po.tracking_token,
                           cr.recipient_email, cr.recipient_name, cr.facility_name, cr.city, cr.county, cr.capacity, cr.sqf,
                           l.director, l.center_name
                    FROM "PendingOutbox" po
                    LEFT JOIN "CampaignRecipients" cr ON po.recipient_id = cr.id OR po.tracking_token = cr.tracking_token
                    LEFT JOIN "Leads" l ON cr.lead_id = l.id
                    WHERE po.campaign_id = %s AND UPPER(po.status) = 'PENDING';
                ''', (campaign_id,))
                pending_drafts = cur.fetchall()

                for draft in pending_drafts:
                    recip_dict = {
                        'recipient_name': draft.get('recipient_name') or draft.get('director') or '',
                        'recipient_email': draft.get('recipient_email') or '',
                        'facility_name': draft.get('facility_name') or draft.get('center_name') or 'your facility',
                        'city': draft.get('city') or 'Texas',
                        'county': draft.get('county') or 'Texas',
                        'capacity': draft.get('capacity'),
                        'sqf': draft.get('sqf')
                    }
                    tok = draft.get('tracking_token')
                    new_subj = replace_email_tokens(subject_tmpl, recip_dict, tok)
                    new_body_rendered = replace_email_tokens(body_tmpl, recip_dict, tok)
                    new_letterhead = format_marketing_letterhead(new_body_rendered, tok)

                    cur.execute('''
                        UPDATE "PendingOutbox"
                        SET subject = %s, body = %s
                        WHERE id = %s;
                    ''', (new_subj, new_letterhead, draft['id']))
                    recalibrated_count += 1

                if recalibrated_count > 0:
                    cur.execute('''
                        INSERT INTO "GlobalActivities" (parent_id, parent_type, activity_type, description)
                        VALUES (%s, 'Campaign', 'Copy Recalibration', %s);
                    ''', (campaign_id, f"Campaign '{campaign['campaign_code']}' copy updated and mass-applied across {recalibrated_count} queued outbox drafts."))

            conn.commit()
            msg = f"Campaign {campaign.get('campaign_code')} master copy saved."
            if recalibrate_outbox:
                msg += f" Successfully recalibrated {recalibrated_count} queued outbox drafts."

            return jsonify({
                'status': 'success',
                'campaign_id': campaign_id,
                'recalibrated_count': recalibrated_count,
                'message': msg
            })
    except Exception as e:
        if conn: conn.rollback()
        return jsonify({'status': 'error', 'message': str(e)}), 500
    finally:
        if conn: conn.close()


@crm_api_bp.route('/api/v1/marketing/campaign/<int:campaign_id>/test-send', methods=['POST'])
@login_required
def api_marketing_test_send_proof(campaign_id):
    """
    Sends an immediate live test proof via Microsoft Graph API to whoever is logged in (or specified).
    """
    if not current_user.has_permission('outbox', 'edit'):
        return log_and_abort_abac('outbox', 'edit')
    data = request.get_json() or request.form
    target_email = (data.get('recipient_email') or '').strip()
    subject_tmpl = (data.get('email_subject_template') or '').strip()
    body_tmpl = (data.get('email_body_template') or '').strip()

    if not target_email:
        target_email = getattr(current_user, 'email', None)

    if not target_email:
        db_url = current_app.config.get('DATABASE_URL')
        try:
            with get_db(db_url).cursor() as cur:
                cur.execute('SELECT email FROM "Users" WHERE id = %s', (current_user.id,))
                urow = cur.fetchone()
                if urow and urow['email']:
                    target_email = urow['email']
        except Exception:
            pass

    if not target_email:
        target_email = 'hdominguez@hwbcleaning.com'

    if not subject_tmpl or not body_tmpl:
        return jsonify({'status': 'error', 'message': 'Subject and Body copy required to send test proof.'}), 400

    test_token = f"TEST-{uuid.uuid4().hex[:8]}"
    sample_recip = {
        'recipient_name': getattr(current_user, 'full_name', 'Operations Director'),
        'recipient_email': target_email,
        'facility_name': 'Commercial Facility (Proof Sample)',
        'city': 'McKinney',
        'county': 'Collin',
        'capacity': 150,
        'sqf': 14500
    }

    rendered_subject = f"[TEST PROOF] " + replace_email_tokens(subject_tmpl, sample_recip, test_token)
    rendered_body = replace_email_tokens(body_tmpl, sample_recip, test_token)
    full_letterhead = format_marketing_letterhead(rendered_body, test_token)

    ok, reason = transmit_email(target_email, rendered_subject, full_letterhead)
    if ok:
        return jsonify({
            'status': 'success',
            'recipient': target_email,
            'message': f"Test proof successfully delivered to {target_email} via Microsoft Graph API."
        })
    else:
        return jsonify({
            'status': 'error',
            'recipient': target_email,
            'message': f"Test send failed: {reason}"
        }), 502


@crm_api_bp.route('/api/v1/marketing/campaign/<int:campaign_id>/generate-drafts', methods=['POST'])
@login_required
def api_marketing_generate_drafts(campaign_id):
    """
    Generates personalized HWB-COM-001 drafts into PendingOutbox for staged recipients,
    using the campaign's saved template or its sector-matched Playbook (never defaulting to daycare copy for non-daycare sectors).
    """
    if not (current_user.has_permission('outbox', 'edit') or current_user.has_permission('campaigns', 'edit')):
        return log_and_abort_abac('outbox', 'edit')
    db_url = current_app.config.get('DATABASE_URL')
    conn = None
    try:
        conn = get_db(db_url)
        with conn.cursor() as cur:
            cur.execute('SELECT * FROM "MarketingCampaigns" WHERE id = %s', (campaign_id,))
            campaign = cur.fetchone()
            if not campaign:
                return jsonify({'status': 'error', 'message': 'Campaign not found.'}), 404

            sector_playbook = get_playbook_for_sector(target_sector=campaign.get('target_sector'))
            subject_tmpl = (campaign.get('email_subject_template') or '').strip() or sector_playbook['subject']
            body_tmpl = (campaign.get('email_body_template') or '').strip() or sector_playbook['body']

            limit = 50
            if request.is_json and request.json:
                limit = request.json.get('limit', 50)
            
            cur.execute('''
                SELECT * FROM "CampaignRecipients"
                WHERE campaign_id = %s AND outbox_id IS NULL AND status = 'STAGED'
                ORDER BY capacity DESC NULLS LAST, id ASC
                LIMIT %s;
            ''', (campaign_id, limit))
            recipients = cur.fetchall()

            drafts_created = 0
            for recip in recipients:
                recip_email = (recip.get('recipient_email') or '').strip().lower()
                if not recip_email or '@' not in recip_email:
                    continue

                if not is_email_compliance_eligible(recip_email):
                    cur.execute("UPDATE \"CampaignRecipients\" SET status = 'GEOFENCE_BLOCKED', updated_at = CURRENT_TIMESTAMP WHERE id = %s", (recip['id'],))
                    continue

                cur.execute('SELECT 1 FROM "EmailSuppressionList" WHERE email_lower = %s LIMIT 1;', (recip_email,))
                if cur.fetchone():
                    cur.execute("UPDATE \"CampaignRecipients\" SET status = 'UNSUBSCRIBED', updated_at = CURRENT_TIMESTAMP WHERE id = %s", (recip['id'],))
                    continue

                lid = recip.get('lead_id')
                if lid:
                    cur.execute('SELECT state, is_dnc, status, email_hygiene_status FROM "Leads" WHERE id = %s', (lid,))
                    lrow = cur.fetchone()
                    if lrow:
                        lstate = (lrow.get('state') or 'TX').strip().upper()
                        if not is_email_compliance_eligible(
                            recip_email,
                            raw_state=lstate,
                            is_dnc=bool(lrow.get('is_dnc')),
                            status=(lrow.get('status') or ''),
                            hygiene_status=(lrow.get('email_hygiene_status') or '')
                        ):
                            cur.execute("UPDATE \"CampaignRecipients\" SET status = 'GEOFENCE_BLOCKED', updated_at = CURRENT_TIMESTAMP WHERE id = %s", (recip['id'],))
                            continue

                token = recip.get('tracking_token') or uuid.uuid4().hex
                if not recip.get('tracking_token'):
                    cur.execute('UPDATE "CampaignRecipients" SET tracking_token = %s WHERE id = %s', (token, recip['id']))

                rendered_subject = replace_email_tokens(subject_tmpl, recip, token)
                rendered_body = replace_email_tokens(body_tmpl, recip, token)
                full_html = format_marketing_letterhead(rendered_body, token)

                cur.execute('''
                    INSERT INTO "PendingOutbox" (
                        recipient, subject, body, created_at, status, tracking_token, campaign_id, recipient_id
                    ) VALUES (%s, %s, %s, CURRENT_DATE, 'PENDING', %s, %s, %s)
                    RETURNING id;
                ''', (recip['recipient_email'], rendered_subject, full_html, token, campaign_id, recip['id']))
                outbox_id = _row_val(cur.fetchone(), 'id', 0)

                cur.execute('''
                    UPDATE "CampaignRecipients"
                    SET outbox_id = %s, status = 'AWAITING_APPROVAL', updated_at = CURRENT_TIMESTAMP
                    WHERE id = %s;
                ''', (outbox_id, recip['id']))
                drafts_created += 1

            sync_campaign_telemetry_counts(cur, campaign_id)
            conn.commit()
            return jsonify({
                'status': 'success',
                'drafts_created': drafts_created,
                'message': f"Generated {drafts_created} personalized drafts in PendingOutbox ready for CEO review."
            })
    except Exception as e:
        if conn: conn.rollback()
        return jsonify({'status': 'error', 'message': str(e)}), 500
    finally:
        if conn: conn.close()


@crm_api_bp.route('/api/v1/marketing/outbox/<int:email_id>', methods=['GET'])
@login_required
def api_marketing_get_outbox(email_id):
    """
    Returns full email draft content and recipient metadata for inspection and editing.
    """
    if not current_user.has_permission('outbox', 'view'):
        return log_and_abort_abac('outbox', 'view')
    db_url = current_app.config.get('DATABASE_URL')
    conn = None
    try:
        conn = get_db(db_url)
        with conn.cursor() as cur:
            cur.execute('''
                SELECT po.*, cr.facility_name, cr.recipient_name, cr.city, cr.county, cr.capacity, cr.sqf, cr.open_count, cr.opened_at
                FROM "PendingOutbox" po
                LEFT JOIN "CampaignRecipients" cr ON po.recipient_id = cr.id OR po.tracking_token = cr.tracking_token
                WHERE po.id = %s;
            ''', (email_id,))
            msg = cur.fetchone()
            if not msg:
                return jsonify({'status': 'error', 'message': 'Outbox message not found.'}), 404
            return jsonify({
                'status': 'success',
                'email': serialize_row(msg)
            })
    except Exception as e:
        return jsonify({'status': 'error', 'message': str(e)}), 500
    finally:
        if conn: conn.close()


@crm_api_bp.route('/api/v1/marketing/outbox/<int:email_id>/update', methods=['POST', 'PUT'])
@login_required
def api_marketing_update_outbox(email_id):
    """
    Allows the CEO to edit the subject line or email body before releasing.
    """
    if not current_user.has_permission('outbox', 'edit'):
        return log_and_abort_abac('outbox', 'edit')
    data = request.get_json() or request.form
    new_subject = data.get('subject')
    new_body = data.get('body') if data.get('body') is not None else data.get('body_text')

    if not new_subject and not new_body:
        return jsonify({'status': 'error', 'message': 'Subject or Body required for update.'}), 400

    db_url = current_app.config.get('DATABASE_URL')
    conn = None
    try:
        conn = get_db(db_url)
        with conn.cursor() as cur:
            cur.execute('SELECT * FROM "PendingOutbox" WHERE id = %s', (email_id,))
            existing = cur.fetchone()
            if not existing:
                return jsonify({'status': 'error', 'message': 'Email not found.'}), 404

            updated_subject = new_subject if new_subject is not None else existing['subject']
            updated_body = new_body if new_body is not None else existing['body']

            cur.execute('''
                UPDATE "PendingOutbox"
                SET subject = %s, body = %s
                WHERE id = %s;
            ''', (updated_subject, updated_body, email_id))
            conn.commit()

            return jsonify({
                'status': 'success',
                'message': f"Email #{email_id} successfully updated."
            })
    except Exception as e:
        if conn: conn.rollback()
        return jsonify({'status': 'error', 'message': str(e)}), 500
    finally:
        if conn: conn.close()


@crm_api_bp.route('/api/v1/marketing/outbox/batch-action', methods=['POST'])
@login_required
def api_marketing_outbox_batch():
    """
    Batch release or reject queued emails via Microsoft Graph API with:
      1. Optional campaign_id scoping so campaigns never bleed into each other.
      2. Daily throttle circuit breaker per campaign (daily_throttle_limit).
      3. Pre-send suppression & DNC re-verification gate right before transmission.
      4. Reversible previous_lead_status restoration on reject/cancel.
      5. Cryptographic WORM SHA-256 dispatch receipt in SecurityAuditLogs.
    """
    if not current_user.has_permission('outbox', 'edit'):
        return log_and_abort_abac('outbox', 'edit')
    data = request.get_json() or request.form
    action = data.get('action')  # 'approve' or 'reject'
    email_ids = data.get('email_ids', [])
    campaign_id_filter = data.get('campaign_id')
    limit = int(data.get('limit') or 10)

    db_url = current_app.config.get('DATABASE_URL')
    conn = None
    try:
        conn = get_db(db_url)
        with conn.cursor() as cur:
            _ensure_campaign_recipients_reversible_columns(cur)
            user_label = getattr(current_user, 'full_name', None) or getattr(current_user, 'username', 'Executive')

            if email_ids:
                cur.execute('''
                    SELECT id, recipient, subject, body, tracking_token, campaign_id, recipient_id
                    FROM "PendingOutbox"
                    WHERE id = ANY(%s) AND UPPER(status) IN ('PENDING', 'FAILED')
                    ORDER BY id ASC;
                ''', (email_ids,))
                pending_msgs = cur.fetchall()
            elif campaign_id_filter and str(campaign_id_filter).isdigit():
                cur.execute('''
                    SELECT id, recipient, subject, body, tracking_token, campaign_id, recipient_id
                    FROM "PendingOutbox"
                    WHERE campaign_id = %s AND UPPER(status) = 'PENDING'
                    ORDER BY id ASC
                    LIMIT %s;
                ''', (int(campaign_id_filter), limit))
                pending_msgs = cur.fetchall()
            else:
                cur.execute('''
                    SELECT id, recipient, subject, body, tracking_token, campaign_id, recipient_id
                    FROM "PendingOutbox"
                    WHERE UPPER(status) = 'PENDING'
                    ORDER BY id ASC
                    LIMIT %s;
                ''', (limit,))
                pending_msgs = cur.fetchall()

            # Pre-load campaign daily throttle counters
            campaign_throttle_map = {}
            cur.execute('''
                SELECT mc.id, COALESCE(mc.daily_throttle_limit, 50) AS daily_limit,
                       (SELECT COUNT(*) FROM "CampaignRecipients" cr
                        WHERE cr.campaign_id = mc.id AND cr.sent_at::date = CURRENT_DATE) AS sent_today
                FROM "MarketingCampaigns" mc;
            ''')
            for trow in cur.fetchall():
                cid_val = trow[0] if isinstance(trow, tuple) else trow.get('id')
                dlim = trow[1] if isinstance(trow, tuple) else trow.get('daily_limit')
                stoday = trow[2] if isinstance(trow, tuple) else trow.get('sent_today')
                if cid_val:
                    campaign_throttle_map[int(cid_val)] = {'limit': int(dlim or 50), 'sent_today': int(stoday or 0)}

            affected_campaigns = set()
            success_count, error_count, throttled_count, suppressed_count = 0, 0, 0, 0
            last_error_reason = ""
            dispatched_ids = []
            item_outcomes = {}
            now_label = datetime.datetime.now().strftime('%I:%M %p').lstrip('0')

            for msg in pending_msgs:
                eid = msg['id']
                cid = int(msg['campaign_id']) if msg.get('campaign_id') else None
                if cid:
                    affected_campaigns.add(cid)

                if action == 'approve':
                    # 1. Check daily throttle circuit breaker
                    if cid and cid in campaign_throttle_map:
                        tinfo = campaign_throttle_map[cid]
                        if tinfo['sent_today'] >= tinfo['limit']:
                            throttled_count += 1
                            item_outcomes[str(eid)] = {
                                'state': 'THROTTLED',
                                'label': 'Held (Daily Limit)',
                                'reason': 'Daily send limit reached for today.',
                                'campaign_id': cid,
                            }
                            continue

                    # 2. Final pre-send suppression & DNC re-verification
                    recip_addr = (msg.get('recipient') or '').strip().lower()
                    cur.execute('SELECT 1 FROM "EmailSuppressionList" WHERE email_lower = %s LIMIT 1;', (recip_addr,))
                    is_suppressed = bool(cur.fetchone())
                    if not is_suppressed and msg.get('recipient_id'):
                        cur.execute('''
                            SELECT l.is_dnc, l.status
                            FROM "CampaignRecipients" cr
                            JOIN "Leads" l ON cr.lead_id = l.id
                            WHERE cr.id = %s;
                        ''', (msg['recipient_id'],))
                        lchk = cur.fetchone()
                        if lchk and (lchk.get('is_dnc') or (lchk.get('status') or '') in ('Do Not Call (DNC)', 'Unsubscribed')):
                            is_suppressed = True

                    if is_suppressed:
                        cur.execute("UPDATE \"PendingOutbox\" SET status = 'SUPPRESSED' WHERE id = %s;", (eid,))
                        cur.execute('''
                            UPDATE "CampaignRecipients"
                            SET status = 'UNSUBSCRIBED', skip_reason = 'Blocked by DNC / Opt-Out list', updated_at = CURRENT_TIMESTAMP
                            WHERE outbox_id = %s OR tracking_token = %s;
                        ''', (eid, msg.get('tracking_token')))
                        suppressed_count += 1
                        item_outcomes[str(eid)] = {
                            'state': 'SUPPRESSED',
                            'label': 'Blocked (DNC / Opt-Out)',
                            'reason': 'Recipient is on Do Not Call or Unsubscribe list.',
                            'campaign_id': cid,
                        }
                        continue

                    ok, reason = transmit_email(
                        msg['recipient'],
                        msg['subject'],
                        msg['body'],
                        campaign_mode=bool(msg.get('campaign_id')),
                    )
                    if ok:
                        cur.execute("UPDATE \"PendingOutbox\" SET status = 'SENT' WHERE id = %s", (eid,))
                        cur.execute('''
                            UPDATE "CampaignRecipients"
                            SET status = 'SENT', sent_at = CURRENT_TIMESTAMP, skip_reason = NULL, updated_at = CURRENT_TIMESTAMP
                            WHERE outbox_id = %s OR tracking_token = %s
                            RETURNING lead_id, facility_name, campaign_id;
                        ''', (eid, msg.get('tracking_token')))
                        ret_recip = cur.fetchone()
                        if ret_recip:
                            if ret_recip.get('campaign_id'):
                                affected_campaigns.add(int(ret_recip['campaign_id']))
                            if ret_recip.get('lead_id'):
                                cur.execute('''
                                    INSERT INTO "GlobalActivities" (parent_id, parent_type, activity_type, description)
                                    VALUES (%s, 'Lead', 'Email Sent', %s);
                                ''', (ret_recip['lead_id'], f"Marketing outreach email sent to {msg['recipient']}: '{msg['subject']}'"))
                        if cid and cid in campaign_throttle_map:
                            campaign_throttle_map[cid]['sent_today'] += 1
                        success_count += 1
                        dispatched_ids.append(eid)
                        item_outcomes[str(eid)] = {
                            'state': 'SENT',
                            'label': f'Sent · {now_label}',
                            'timestamp': now_label,
                            'campaign_id': cid,
                        }
                    else:
                        error_count += 1
                        last_error_reason = str(reason or "Microsoft Graph transmission error")
                        short_err = last_error_reason[:120]
                        cur.execute("UPDATE \"PendingOutbox\" SET status = 'FAILED' WHERE id = %s", (eid,))
                        cur.execute('''
                            UPDATE "CampaignRecipients"
                            SET status = 'FAILED', skip_reason = %s, updated_at = CURRENT_TIMESTAMP
                            WHERE outbox_id = %s OR tracking_token = %s;
                        ''', (short_err, eid, msg.get('tracking_token')))
                        item_outcomes[str(eid)] = {
                            'state': 'FAILED',
                            'label': 'Send Failed',
                            'reason': short_err,
                            'campaign_id': cid,
                        }
                elif action in ('reject', 'cancel'):
                    cur.execute("UPDATE \"PendingOutbox\" SET status = 'REJECTED' WHERE id = %s", (eid,))
                    cur.execute('''
                        UPDATE "CampaignRecipients"
                        SET status = 'CANCELLED', updated_at = CURRENT_TIMESTAMP
                        WHERE outbox_id = %s OR tracking_token = %s
                        RETURNING campaign_id, lead_id, previous_lead_status;
                    ''', (eid, msg.get('tracking_token')))
                    ret_cancel = cur.fetchone()
                    if ret_cancel:
                        if ret_cancel.get('campaign_id'):
                            affected_campaigns.add(int(ret_cancel['campaign_id']))
                        if ret_cancel.get('lead_id'):
                            prev_stat = (ret_cancel.get('previous_lead_status') or 'New').strip() or 'New'
                            if prev_stat == 'In Campaign':
                                prev_stat = 'New'
                            cur.execute('''
                                UPDATE "Leads"
                                SET status = %s, updated_at = CURRENT_TIMESTAMP
                                WHERE id = %s AND status = 'In Campaign';
                            ''', (prev_stat, ret_cancel['lead_id']))
                    success_count += 1
                    dispatched_ids.append(eid)
                    item_outcomes[str(eid)] = {
                        'state': 'REJECTED',
                        'label': 'Rejected',
                        'campaign_id': cid,
                    }

            campaign_summaries = {}
            for cid in affected_campaigns:
                sync_campaign_telemetry_counts(cur, cid)
                cur.execute('''
                    SELECT id, total_targets, staged_count, sent_count, opened_count, walkthroughs_booked, daily_throttle_limit
                    FROM "MarketingCampaigns"
                    WHERE id = %s;
                ''', (cid,))
                crow = cur.fetchone()
                if crow:
                    campaign_summaries[str(cid)] = {
                        'id': int(crow['id'] if isinstance(crow, dict) else crow[0]),
                        'total_targets': int((crow['total_targets'] if isinstance(crow, dict) else crow[1]) or 0),
                        'staged_count': int((crow['staged_count'] if isinstance(crow, dict) else crow[2]) or 0),
                        'sent_count': int((crow['sent_count'] if isinstance(crow, dict) else crow[3]) or 0),
                        'opened_count': int((crow['opened_count'] if isinstance(crow, dict) else crow[4]) or 0),
                        'walkthroughs_booked': int((crow['walkthroughs_booked'] if isinstance(crow, dict) else crow[5]) or 0),
                        'daily_throttle_limit': int((crow['daily_throttle_limit'] if isinstance(crow, dict) else crow[6]) or 50),
                    }

            worm_hash = _log_campaign_worm_audit(cur, 'CAMPAIGN_DISPATCH_WORM', user_label, {
                'action': action,
                'campaign_id_filter': campaign_id_filter,
                'dispatched_ids': dispatched_ids,
                'successful': success_count,
                'errors': error_count,
                'throttled': throttled_count,
                'suppressed': suppressed_count
            })

            conn.commit()
            try:
                from blueprints.operations import invalidate_operations_caches
                invalidate_operations_caches()
            except Exception:
                pass
            action_desc = "cancelled" if action in ('reject', 'cancel') else "released"
            extra_notes = []
            if throttled_count:
                extra_notes.append(f"{throttled_count} held by daily throttle limit")
            if suppressed_count:
                extra_notes.append(f"{suppressed_count} blocked by DNC/Suppression")
            if error_count and last_error_reason:
                extra_notes.append(f"{error_count} failed: {last_error_reason[:120]}")
            note_suffix = f" ({', '.join(extra_notes)})" if extra_notes else ""
            return jsonify({
                'status': 'success' if (success_count > 0 or error_count == 0) else 'error',
                'action': action,
                'processed': len(pending_msgs),
                'successful': success_count,
                'errors': error_count,
                'throttled': throttled_count,
                'suppressed': suppressed_count,
                'item_outcomes': item_outcomes,
                'campaign_summaries': campaign_summaries,
                'worm_sha256': worm_hash,
                'message': f"Batch completed: {success_count} queued message(s) {action_desc} successfully{note_suffix}."
            })
    except Exception as e:
        if conn: conn.rollback()
        return jsonify({'status': 'error', 'message': str(e)}), 500
    finally:
        if conn: conn.close()


_LAST_BOUNCE_SYNC_TS = 0.0


def sync_campaign_bounces_from_graph(conn, force: bool = False) -> dict:
    """
    Unified Microsoft 365 Campaign Inbox Monitor (throttled to 90s unless force=True).
    Scans primary executive & operations mailboxes for:
      1. Hard Bounces / NDRs -> marks BOUNCED + DO_NOT_EMAIL
      2. Explicit Opt-Out Replies -> marks UNSUBSCRIBED + EmailSuppressionList + DO_NOT_EMAIL
      3. Staff-Turnover Auto-Replies -> logs [CAMPAIGN AUTO-REPLY] with replacement contact + Telegram notice
      4. Standard Vacation Out-of-Office -> logs quiet [OUT OF OFFICE] note
      5. Direct Human Replies -> marks REPLIED + Leads 'Engaged' (Critical) + Telegram alert
    """
    global _LAST_BOUNCE_SYNC_TS
    import time
    import hashlib
    from core.services.notification_service import _is_testing_mode

    empty_res = {
        'bounced_count': 0,
        'bounced_emails': [],
        'replied_count': 0,
        'replied_emails': [],
        'unsubscribed_count': 0,
        'auto_reply_count': 0,
    }
    if current_app and current_app.config.get('TESTING') and not force:
        return dict(empty_res)
    now_ts = time.time()
    if not force and (now_ts - _LAST_BOUNCE_SYNC_TS) < 90.0:
        return dict(empty_res)
    _LAST_BOUNCE_SYNC_TS = now_ts

    cfg = current_app.config if current_app else os.environ
    client_id = (cfg.get("GRAPH_CLIENT_ID") if hasattr(cfg, 'get') else None) or os.environ.get("GRAPH_CLIENT_ID") or os.environ.get("GRAPH_API_PROD_APPLICATION_ID")
    client_secret = (cfg.get("GRAPH_CLIENT_SECRET") if hasattr(cfg, 'get') else None) or os.environ.get("GRAPH_CLIENT_SECRET") or os.environ.get("GRAPH_API_PROD_SECRET_VALUE")
    tenant_id = (cfg.get("GRAPH_TENANT_ID") if hasattr(cfg, 'get') else None) or os.environ.get("GRAPH_TENANT_ID") or os.environ.get("GRAPH_API_PROD_TENANT_ID")
    user_id = (cfg.get("GRAPH_USER_ID") if hasattr(cfg, 'get') else None) or os.environ.get("GRAPH_USER_ID") or "hdominguez@hwbcleaning.com"
    if not all([client_id, client_secret, tenant_id]):
        return dict(empty_res)

    msgs = []
    try:
        import msal
        import requests as _req
        msal_app = msal.ConfidentialClientApplication(
            client_id,
            authority=f"https://login.microsoftonline.com/{tenant_id}",
            client_credential=client_secret,
        )
        tok_res = msal_app.acquire_token_for_client(scopes=["https://graph.microsoft.com/.default"])
        access_tok = tok_res.get("access_token")
        if not access_tok:
            return dict(empty_res)

        mailboxes = [user_id]
        extra_mb = os.environ.get("GRAPH_SECONDARY_INBOX", "mrondinella@hwbcleaning.com").strip()
        if extra_mb and extra_mb.lower() != user_id.lower() and not (current_app and current_app.config.get('TESTING')):
            mailboxes.append(extra_mb)

        seen_graph_ids = set()
        for mb in mailboxes:
            inbox_url = (
                f"https://graph.microsoft.com/v1.0/users/{mb}/mailFolders/Inbox/messages"
                "?$top=35&$orderby=receivedDateTime%20desc"
                "&$select=id,internetMessageId,receivedDateTime,subject,from,bodyPreview"
            )
            resp = _req.get(inbox_url, headers={"Authorization": f"Bearer {access_tok}"}, timeout=6)
            if resp.status_code != 200:
                continue
            for item in (resp.json().get("value") or []):
                dedup_key = str(item.get("internetMessageId") or item.get("id") or "")
                if dedup_key and dedup_key in seen_graph_ids:
                    continue
                if dedup_key:
                    seen_graph_ids.add(dedup_key)
                msgs.append(item)
    except Exception:
        return dict(empty_res)

    if not msgs:
        return dict(empty_res)

    ndr_candidates = {}
    inbound_by_sender = {}
    email_pat = re.compile(r'[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}')
    phone_pat = re.compile(r'(?:\+?1[-.\s]?)?\(?\d{3}\)?[-.\s]?\d{3}[-.\s]?\d{4}')

    for m in msgs:
        subj = str(m.get("subject") or "")
        subj_low = subj.lower()
        sender_addr = str(((m.get("from") or {}).get("emailAddress") or {}).get("address") or "").strip().lower()
        sender_name = str(((m.get("from") or {}).get("emailAddress") or {}).get("name") or "").strip()
        preview = str(m.get("bodyPreview") or "").strip()
        rec_iso = str(m.get("receivedDateTime") or "").strip()
        raw_mid = str(m.get("internetMessageId") or m.get("id") or f"{sender_addr}:{rec_iso}:{subj[:30]}")
        short_mid = hashlib.sha256(raw_mid.encode("utf-8")).hexdigest()[:12]

        is_ndr = (
            subj_low.startswith("undeliverable:")
            or "delivery has failed" in subj_low
            or "delivery status notification" in subj_low
            or "returned mail" in subj_low
            or "mail delivery subsystem" in subj_low
            or "postmaster@" in sender_addr
            or "mailer-daemon@" in sender_addr
        )
        if is_ndr:
            for found_addr in email_pat.findall(f"{subj} {preview}"):
                addr_low = found_addr.strip().lower()
                if not addr_low.endswith("@hwbcleaning.com") and "onmicrosoft.com" not in addr_low:
                    ndr_candidates[addr_low] = subj[:120]
            continue

        if (
            not sender_addr
            or "@" not in sender_addr
            or sender_addr.endswith("@hwbcleaning.com")
            or "onmicrosoft.com" in sender_addr
            or sender_addr.startswith("no-reply@")
            or sender_addr.startswith("do-not-reply@")
            or sender_addr.startswith("noreply@")
        ):
            continue

        inbound_by_sender.setdefault(sender_addr, []).append({
            "sender_addr": sender_addr,
            "sender_name": sender_name,
            "subject": subj,
            "preview": preview,
            "received_iso": rec_iso,
            "short_mid": short_mid,
        })

    bounced_list = []
    replied_list = []
    unsub_count = 0
    auto_reply_count = 0
    affected_cids = set()
    dirty = False

    with conn.cursor() as cur:
        _ensure_campaign_recipients_reversible_columns(cur)

        # 1. Process Hard Bounces / NDRs
        if ndr_candidates:
            cur.execute('''
                SELECT id, campaign_id, lead_id, outbox_id, LOWER(TRIM(recipient_email)) AS em
                FROM "CampaignRecipients"
                WHERE LOWER(TRIM(recipient_email)) = ANY(%s)
                  AND sent_at IS NOT NULL
                  AND COALESCE(status, '') NOT IN ('BOUNCED', 'RETURNED');
            ''', (list(ndr_candidates.keys()),))
            matched_rows = cur.fetchall()
            for r in matched_rows:
                rid = r['id'] if isinstance(r, dict) else r[0]
                cid = r['campaign_id'] if isinstance(r, dict) else r[1]
                lid = r['lead_id'] if isinstance(r, dict) else r[2]
                oid = r['outbox_id'] if isinstance(r, dict) else r[3]
                em = r['em'] if isinstance(r, dict) else r[4]
                reason_txt = ndr_candidates.get(em, "Returned Undeliverable (Bounce)")
                cur.execute('''
                    UPDATE "CampaignRecipients"
                    SET status = 'BOUNCED', skip_reason = %s, updated_at = CURRENT_TIMESTAMP
                    WHERE id = %s;
                ''', (reason_txt, rid))
                if oid:
                    cur.execute("UPDATE \"PendingOutbox\" SET status = 'BOUNCED' WHERE id = %s;", (oid,))
                if lid:
                    cur.execute('''
                        UPDATE "Leads"
                        SET email_hygiene_status = 'DO_NOT_EMAIL', updated_at = CURRENT_TIMESTAMP
                        WHERE id = %s;
                    ''', (lid,))
                    cur.execute('''
                        INSERT INTO "GlobalActivities" (parent_id, parent_type, activity_type, description)
                        VALUES (%s, 'Lead', 'Email Bounced', %s);
                    ''', (lid, f"Outbound email to {em} returned undeliverable ({reason_txt}). Marked DO_NOT_EMAIL."))
                if cid:
                    affected_cids.add(int(cid))
                bounced_list.append(em)
                dirty = True

        # 2. Process Replies, Opt-Outs & Auto-Replies from Enrolled Campaign Recipients
        if inbound_by_sender:
            cur.execute('''
                SELECT id, campaign_id, lead_id, facility_name, LOWER(TRIM(recipient_email)) AS em, sent_at, status
                FROM "CampaignRecipients"
                WHERE LOWER(TRIM(recipient_email)) = ANY(%s)
                  AND sent_at IS NOT NULL
                ORDER BY sent_at DESC, id DESC;
            ''', (list(inbound_by_sender.keys()),))
            recip_map = {}
            for r in cur.fetchall():
                em_key = r['em'] if isinstance(r, dict) else r[4]
                if em_key not in recip_map:
                    recip_map[em_key] = r

            for em_key, r in recip_map.items():
                rid = r['id'] if isinstance(r, dict) else r[0]
                cid = r['campaign_id'] if isinstance(r, dict) else r[1]
                lid = r['lead_id'] if isinstance(r, dict) else r[2]
                fac_name = (r['facility_name'] if isinstance(r, dict) else r[3]) or "Commercial Facility"
                sent_at_val = r['sent_at'] if isinstance(r, dict) else r[5]

                for msg_item in inbound_by_sender.get(em_key, []):
                    # Verify message arrived after campaign email was sent (allow 90s clock skew)
                    if sent_at_val and msg_item["received_iso"]:
                        try:
                            iso_clean = msg_item["received_iso"].replace("Z", "+00:00")
                            rec_dt = datetime.datetime.fromisoformat(iso_clean)
                            s_dt = sent_at_val if getattr(sent_at_val, "tzinfo", None) else sent_at_val.replace(tzinfo=datetime.timezone.utc)
                            if (rec_dt - s_dt).total_seconds() < -90.0:
                                continue
                        except Exception:
                            pass

                    marker = f"[MSGID:{msg_item['short_mid']}]"
                    if lid:
                        cur.execute(
                            'SELECT 1 FROM "GlobalActivities" WHERE parent_id = %s AND parent_type = \'Lead\' AND description LIKE %s LIMIT 1;',
                            (lid, f"%{marker}%"),
                        )
                        if cur.fetchone():
                            continue

                    subj_txt = msg_item["subject"]
                    prev_txt = re.sub(r'\s+', ' ', msg_item["preview"]).strip()
                    combined_low = f"{subj_txt} {prev_txt}".lower()

                    is_auto = (
                        subj_low_check := subj_txt.lower()
                    ) and (
                        subj_low_check.startswith("automatic reply:")
                        or subj_low_check.startswith("auto-reply:")
                        or subj_low_check.startswith("autoreply:")
                        or subj_low_check.startswith("out of office")
                        or "automatic reply" in subj_low_check
                    )
                    is_turnover = any(
                        phrase in combined_low
                        for phrase in (
                            "no longer with",
                            "no longer at",
                            "no longer employed",
                            "former director",
                            "has left",
                            "left our location",
                        )
                    )
                    is_opt_out = (not is_auto) and any(
                        phrase in combined_low
                        for phrase in (
                            "unsubscribe",
                            "remove me",
                            "remove my email",
                            "stop emailing",
                            "take me off",
                            "opt out",
                            "do not email",
                        )
                    )

                    if is_opt_out:
                        cur.execute('''
                            INSERT INTO "EmailSuppressionList" (email_lower, reason, source)
                            VALUES (%s, 'UNSUBSCRIBED', 'INBOX_REPLY_OPT_OUT')
                            ON CONFLICT (email_lower) DO NOTHING;
                        ''', (em_key,))
                        cur.execute('''
                            UPDATE "CampaignRecipients"
                            SET status = 'UNSUBSCRIBED', updated_at = CURRENT_TIMESTAMP
                            WHERE id = %s;
                        ''', (rid,))
                        if lid:
                            cur.execute('''
                                UPDATE "Leads"
                                SET status = CASE WHEN is_dnc = TRUE OR status = 'Do Not Call (DNC)' THEN 'Do Not Call (DNC)' ELSE 'Unsubscribed' END,
                                    campaign_ready = FALSE,
                                    email_hygiene_status = 'DO_NOT_EMAIL',
                                    updated_at = CURRENT_TIMESTAMP
                                WHERE id = %s;
                            ''', (lid,))
                            cur.execute('''
                                INSERT INTO "GlobalActivities" (parent_id, parent_type, activity_type, description)
                                VALUES (%s, 'Lead', 'Unsubscribed', %s);
                            ''', (lid, f"Recipient {em_key} replied requesting opt-out ('{prev_txt[:160]}'). Marked Unsubscribed & DO_NOT_EMAIL. {marker}"))
                        if cid:
                            affected_cids.add(int(cid))
                        unsub_count += 1
                        dirty = True

                    elif is_turnover:
                        alt_emails = [
                            a.lower() for a in email_pat.findall(prev_txt)
                            if a.lower() != em_key and not a.lower().endswith("@hwbcleaning.com")
                        ]
                        alt_phones = phone_pat.findall(prev_txt)
                        alt_hint = ""
                        if alt_emails or alt_phones:
                            alt_hint = f" Suggested replacement: {', '.join(alt_emails + alt_phones)}."
                        if lid:
                            cur.execute('''
                                INSERT INTO "GlobalActivities" (parent_id, parent_type, activity_type, outcome, description)
                                VALUES (%s, 'Lead', 'Note', 'Contact Change Notice', %s);
                            ''', (lid, f"[CAMPAIGN AUTO-REPLY] Staff change reply from {em_key}:{alt_hint} Excerpt: '{prev_txt[:220]}' {marker}"))
                        auto_reply_count += 1
                        dirty = True
                        if not _is_testing_mode():
                            try:
                                import requests as _req
                                tg_tok = os.environ.get('TELEGRAM_BOT_TOKEN')
                                ceo_cid = os.environ.get('TELEGRAM_CHAT_ID', '8564340073').split(',')[0].strip()
                                if tg_tok and ceo_cid:
                                    _req.post(
                                        f"https://api.telegram.org/bot{tg_tok}/sendMessage",
                                        json={
                                            "chat_id": int(ceo_cid),
                                            "text": (
                                                f"🔄 *CAMPAIGN CONTACT CHANGE AUTO-REPLY*\n"
                                                f"━━━━━━━━━━━━━━━━━━━━━\n"
                                                f"• *Facility:* {fac_name}\n"
                                                f"• *Old Email:* `{em_key}`\n"
                                                f"• *Replacement:* `{', '.join(alt_emails) or 'See note'}`\n"
                                                f"• *Message:* {prev_txt[:180]}"
                                            ),
                                            "parse_mode": "Markdown",
                                            "disable_web_page_preview": True,
                                        },
                                        timeout=4,
                                    )
                            except Exception:
                                pass

                    elif is_auto:
                        if lid:
                            cur.execute('''
                                INSERT INTO "GlobalActivities" (parent_id, parent_type, activity_type, description)
                                VALUES (%s, 'Lead', 'Note', %s);
                            ''', (lid, f"[OUT OF OFFICE] Automatic reply from {em_key}: '{prev_txt[:200]}' {marker}"))
                        auto_reply_count += 1
                        dirty = True

                    else:
                        cur.execute('''
                            UPDATE "CampaignRecipients"
                            SET status = CASE WHEN status = 'WALKTHROUGH_BOOKED' THEN status ELSE 'REPLIED' END,
                                updated_at = CURRENT_TIMESTAMP
                            WHERE id = %s;
                        ''', (rid,))
                        if lid:
                            cur.execute('''
                                UPDATE "Leads"
                                SET status = CASE WHEN status IN ('New', 'NEW', 'In Campaign', 'Contacted') OR status IS NULL THEN 'Engaged' ELSE status END,
                                    priority_level = 'Critical',
                                    engaged_at = COALESCE(engaged_at, CURRENT_TIMESTAMP),
                                    updated_at = CURRENT_TIMESTAMP
                                WHERE id = %s;
                            ''', (lid,))
                            cur.execute('''
                                INSERT INTO "GlobalActivities" (parent_id, parent_type, activity_type, outcome, description)
                                VALUES (%s, 'Lead', 'Email Received', 'Campaign Reply', %s);
                            ''', (lid, f"[CAMPAIGN REPLY] Inbound email from {msg_item['sender_name'] or em_key} <{em_key}> — Subject: '{subj_txt[:100]}' — '{prev_txt[:240]}' {marker}"))
                        if cid:
                            affected_cids.add(int(cid))
                        replied_list.append(em_key)
                        dirty = True
                        if not _is_testing_mode():
                            try:
                                import requests as _req
                                tg_tok = os.environ.get('TELEGRAM_BOT_TOKEN')
                                ceo_cid = os.environ.get('TELEGRAM_CHAT_ID', '8564340073').split(',')[0].strip()
                                if tg_tok and ceo_cid:
                                    _req.post(
                                        f"https://api.telegram.org/bot{tg_tok}/sendMessage",
                                        json={
                                            "chat_id": int(ceo_cid),
                                            "text": (
                                                f"💬 *CAMPAIGN EMAIL REPLY RECEIVED*\n"
                                                f"━━━━━━━━━━━━━━━━━━━━━\n"
                                                f"• *Facility:* {fac_name}\n"
                                                f"• *From:* {msg_item['sender_name'] or em_key} (`{em_key}`)\n"
                                                f"• *Subject:* {subj_txt[:90]}\n"
                                                f"• *Preview:* {prev_txt[:200]}"
                                            ),
                                            "parse_mode": "Markdown",
                                            "disable_web_page_preview": True,
                                        },
                                        timeout=4,
                                    )
                            except Exception:
                                pass

        for cid in affected_cids:
            sync_campaign_telemetry_counts(cur, cid)

    if dirty:
        conn.commit()

    return {
        'bounced_count': len(bounced_list),
        'bounced_emails': bounced_list,
        'replied_count': len(replied_list),
        'replied_emails': replied_list,
        'unsubscribed_count': unsub_count,
        'auto_reply_count': auto_reply_count,
    }


@crm_api_bp.route('/api/v1/marketing/outbox/sync-bounces', methods=['POST'])
@login_required
def api_marketing_sync_bounces():
    """On-demand Microsoft 365 Campaign Inbox check (replies, auto-replies, opt-outs, and bounces)."""
    if not (current_user.has_permission('outbox', 'view') or current_user.has_permission('campaigns', 'view')):
        return log_and_abort_abac('outbox', 'view')
    conn = None
    try:
        conn = get_db(current_app.config.get('DATABASE_URL'))
        res = sync_campaign_bounces_from_graph(conn, force=True)
        parts = []
        if res.get('replied_count'):
            parts.append(f"{res['replied_count']} reply(ies)")
        if res.get('auto_reply_count'):
            parts.append(f"{res['auto_reply_count']} auto-reply note(s)")
        if res.get('unsubscribed_count'):
            parts.append(f"{res['unsubscribed_count']} opt-out(s)")
        if res.get('bounced_count'):
            parts.append(f"{res['bounced_count']} bounce(s)")
        return jsonify({
            'status': 'success',
            **res,
            'message': (
                f"Synced Microsoft 365 Inbox: {', '.join(parts)}."
                if parts
                else "Checked Microsoft 365 Inbox — 0 new campaign replies or bounces."
            ),
        })
    except Exception as e:
        if conn:
            conn.rollback()
        return jsonify({'status': 'error', 'message': str(e)}), 500
    finally:
        if conn:
            conn.close()


# --- User Custom Calling Scripts REST API (HWB-SAL-2026-SCRIPTS) ---

@crm_api_bp.route('/api/v1/user/scripts', methods=['GET'], endpoint='api_get_user_scripts')
@login_required
def api_get_user_scripts():
    """Retrieves all personal and team-shared calling scripts for the authenticated user."""
    conn = None
    try:
        conn = get_db(current_app.config['DATABASE_URL'])
        with conn.cursor() as cur:
            cur.execute('''
                SELECT 
                    s.id, 
                    s.user_id, 
                    s.tab_label, 
                    s.scenario_type, 
                    s.script_text, 
                    s.operator_tip, 
                    s.is_default, 
                    s.is_shared,
                    s.created_at,
                    s.updated_at,
                    u.full_name as author_name,
                    u.username as author_username,
                    (s.user_id = %s) as is_mine
                FROM user_scripts s
                LEFT JOIN "Users" u ON s.user_id = u.id
                WHERE s.user_id = %s OR s.is_shared = TRUE
                ORDER BY s.is_default DESC, (s.user_id = %s) DESC, s.updated_at DESC;
            ''', (current_user.id, current_user.id, current_user.id))
            rows = cur.fetchall()
            scripts = []
            for r in rows:
                scripts.append({
                    'id': r['id'],
                    'user_id': r['user_id'],
                    'tab_label': r['tab_label'],
                    'scenario_type': r['scenario_type'] or 'Custom Pitch',
                    'script_text': r['script_text'],
                    'operator_tip': r['operator_tip'] or '',
                    'is_default': bool(r['is_default']),
                    'is_shared': bool(r['is_shared']),
                    'is_mine': bool(r['is_mine']),
                    'author_name': r['author_name'] or r['author_username'] or 'Team Member',
                    'created_at': r['created_at'].isoformat() if r['created_at'] else None,
                    'updated_at': r['updated_at'].isoformat() if r['updated_at'] else None
                })
            return jsonify({'status': 'success', 'scripts': scripts, 'count': len(scripts)})
    except Exception as e:
        return jsonify({'status': 'error', 'message': str(e)}), 500
    finally:
        if conn: conn.close()


@crm_api_bp.route('/api/v1/user/scripts', methods=['POST'], endpoint='api_create_user_script')
@login_required
def api_create_user_script():
    """Creates a new personal calling script for the authenticated user."""
    data = request.get_json() or {}
    tab_label = (data.get('tab_label') or '').strip()
    script_text = (data.get('script_text') or '').strip()
    scenario_type = (data.get('scenario_type') or 'Custom Pitch').strip()
    operator_tip = (data.get('operator_tip') or '').strip()
    is_default = bool(data.get('is_default', False))
    is_shared = bool(data.get('is_shared', False))

    if not tab_label:
        return jsonify({'status': 'error', 'message': 'Tab button name is required.'}), 400
    if not script_text:
        return jsonify({'status': 'error', 'message': 'Script content text is required.'}), 400

    conn = None
    try:
        conn = get_db(current_app.config['DATABASE_URL'])
        with conn.cursor() as cur:
            if is_default:
                cur.execute('UPDATE user_scripts SET is_default = FALSE WHERE user_id = %s;', (current_user.id,))

            cur.execute('''
                INSERT INTO user_scripts (user_id, tab_label, scenario_type, script_text, operator_tip, is_default, is_shared)
                VALUES (%s, %s, %s, %s, %s, %s, %s)
                RETURNING id, created_at, updated_at;
            ''', (current_user.id, tab_label, scenario_type, script_text, operator_tip, is_default, is_shared))
            res = cur.fetchone()
            conn.commit()

            return jsonify({
                'status': 'success',
                'message': 'Custom script saved to profile successfully.',
                'script': {
                    'id': res['id'],
                    'user_id': current_user.id,
                    'tab_label': tab_label,
                    'scenario_type': scenario_type,
                    'script_text': script_text,
                    'operator_tip': operator_tip,
                    'is_default': is_default,
                    'is_shared': is_shared,
                    'is_mine': True,
                    'author_name': getattr(current_user, 'full_name', None) or current_user.username
                }
            }), 201
    except Exception as e:
        if conn: conn.rollback()
        return jsonify({'status': 'error', 'message': str(e)}), 500
    finally:
        if conn: conn.close()


@crm_api_bp.route('/api/v1/user/scripts/<int:script_id>', methods=['PUT'], endpoint='api_update_user_script')
@login_required
def api_update_user_script(script_id):
    """Updates an existing personal script."""
    data = request.get_json() or {}
    tab_label = (data.get('tab_label') or '').strip()
    script_text = (data.get('script_text') or '').strip()
    scenario_type = (data.get('scenario_type') or 'Custom Pitch').strip()
    operator_tip = (data.get('operator_tip') or '').strip()
    is_default = bool(data.get('is_default', False))
    is_shared = bool(data.get('is_shared', False))

    if not tab_label or not script_text:
        return jsonify({'status': 'error', 'message': 'Tab name and script text are required.'}), 400

    conn = None
    try:
        conn = get_db(current_app.config['DATABASE_URL'])
        with conn.cursor() as cur:
            # Check ownership or executive role
            cur.execute('SELECT user_id FROM user_scripts WHERE id = %s;', (script_id,))
            row = cur.fetchone()
            if not row:
                return jsonify({'status': 'error', 'message': 'Script not found.'}), 404
            
            if row['user_id'] != current_user.id and current_user.role not in ['Executive', 'Admin']:
                return jsonify({'status': 'error', 'message': 'Unauthorized to edit this script.'}), 403

            if is_default:
                cur.execute('UPDATE user_scripts SET is_default = FALSE WHERE user_id = %s;', (current_user.id,))

            cur.execute('''
                UPDATE user_scripts
                SET tab_label = %s, scenario_type = %s, script_text = %s, operator_tip = %s,
                    is_default = %s, is_shared = %s, updated_at = CURRENT_TIMESTAMP
                WHERE id = %s;
            ''', (tab_label, scenario_type, script_text, operator_tip, is_default, is_shared, script_id))
            conn.commit()

            return jsonify({
                'status': 'success',
                'message': 'Custom script updated successfully.'
            })
    except Exception as e:
        if conn: conn.rollback()
        return jsonify({'status': 'error', 'message': str(e)}), 500
    finally:
        if conn: conn.close()


@crm_api_bp.route('/api/v1/user/scripts/<int:script_id>', methods=['DELETE'], endpoint='api_delete_user_script')
@login_required
def api_delete_user_script(script_id):
    """Deletes a custom script from the user's profile."""
    conn = None
    try:
        conn = get_db(current_app.config['DATABASE_URL'])
        with conn.cursor() as cur:
            cur.execute('SELECT user_id FROM user_scripts WHERE id = %s;', (script_id,))
            row = cur.fetchone()
            if not row:
                return jsonify({'status': 'error', 'message': 'Script not found.'}), 404
            
            if row['user_id'] != current_user.id and current_user.role not in ['Executive', 'Admin']:
                return jsonify({'status': 'error', 'message': 'Unauthorized to delete this script.'}), 403

            cur.execute('DELETE FROM user_scripts WHERE id = %s;', (script_id,))
            conn.commit()

            return jsonify({'status': 'success', 'message': 'Custom script removed from profile.'})
    except Exception as e:
        if conn: conn.rollback()
        return jsonify({'status': 'error', 'message': str(e)}), 500
    finally:
        if conn: conn.close()


