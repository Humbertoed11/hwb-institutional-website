"""
SigmaFidelity™ Construction Bids & Estimating Blueprint
Standard: HWB-QMS-7.7 Commercial Construction Takeoff & Estimating Engine SOP
Custodians: George (Systems Architect) & Natalie Navy (CDO)
"""

import os
import subprocess
from flask import Blueprint, request, jsonify, render_template, redirect, url_for, current_app, abort, send_from_directory
from flask_login import login_required, current_user
from core.services.database import get_db
from core.services.sanitizer import clean_phone, clean_email
from core.security import roles_required
from core.services.task_queue import task_queue
from core.services.estimator import (
    calculate_commercial_gc_bid,
    calculate_institutional_bid,
    calculate_municipal_cluster_bid,
    calculate_federal_sca_bid,
    get_sca_wage_determination
)
from core.services.gc_vetting_engine import GCVettingEngine
from core.services.security_logger import log_security_event

bids_bp = Blueprint('bids', __name__)


def _has_bids_perm(action: str = 'view') -> bool:
    if not current_user.is_authenticated:
        return False
    if getattr(current_user, 'role', '') in ('Executive', 'Admin'):
        return True
    if hasattr(current_user, 'has_permission'):
        return bool(current_user.has_permission('bids', action))
    return False


def _verify_bid_ownership(cur, bid_id: int) -> bool:
    """Returns True if current_user is allowed to access this ConstructionBid row."""
    if getattr(current_user, 'role', '') != 'Sales':
        return True
    cur.execute('SELECT assigned_rep_id FROM "ConstructionBids" WHERE id = %s', (bid_id,))
    row = cur.fetchone()
    if not row:
        return False
    rep_id = row['assigned_rep_id'] if isinstance(row, dict) else row[0]
    return rep_id == current_user.id


@bids_bp.route('/prequal', endpoint='prequal')
def prequal():
    """Institutional Subcontractor Prequalification Portal."""
    return render_template('prequal.html')

@bids_bp.route('/csi', endpoint='csi_map')
@login_required
def csi_map():
    """Construction Specifications Institute (CSI) MasterFormat Map."""
    return render_template('HWB-WEB Csi.html')

@bids_bp.route('/tma/estimator', endpoint='tma_estimator')
def tma_estimator():
    """Telegram Mini App endpoint for interactive scope & takeoff configuration."""
    return render_template('tma_estimator.html')

@bids_bp.route('/admin/construction-bids', endpoint='admin_construction_bids')
@login_required
def admin_construction_bids():
    if not _has_bids_perm('view'):
        abort(403)
    return redirect(url_for('admin_operations', view='construction_bids'))

@bids_bp.route('/api/v1/construction-bids/create', methods=['POST'])
@login_required
def api_bid_create():
    """API Endpoint to create a new commercial construction bid record."""
    if not _has_bids_perm('edit'):
        return jsonify({'status': 'error', 'message': 'Access denied: You do not have permission to create commercial bids.'}), 403
    data = request.get_json() or {}
    gc_name = data.get('gc_name', '').strip()
    project_name = data.get('project_name', '').strip()
    if not gc_name or not project_name:
        return jsonify({'status': 'error', 'message': 'GC Name and Project Name are required'}), 400

    db_url = current_app.config['DATABASE_URL']
    conn = get_db(db_url)
    try:
        with conn.cursor() as cur:
            cleaned_est_phone = clean_phone(data.get('estimator_phone')) or data.get('estimator_phone')
            cleaned_est_email = clean_email(data.get('estimator_email')) or data.get('estimator_email')

            cur.execute('''
                SELECT id FROM "ConstructionBids"
                WHERE LOWER(TRIM(COALESCE(gc_name, ''))) = LOWER(TRIM(%s))
                  AND LOWER(TRIM(COALESCE(project_name, ''))) = LOWER(TRIM(%s))
                ORDER BY id ASC LIMIT 1;
            ''', (gc_name, project_name))
            existing_bid = cur.fetchone()

            if existing_bid:
                existing_id = existing_bid[0] if not isinstance(existing_bid, dict) else existing_bid['id']
                cur.execute('''
                    UPDATE "ConstructionBids"
                    SET project_address = COALESCE(NULLIF(%s, ''), project_address),
                        city = COALESCE(NULLIF(%s, ''), city),
                        state = COALESCE(NULLIF(%s, ''), state),
                        bid_due_date = COALESCE(NULLIF(%s, '')::timestamptz, bid_due_date),
                        cleanable_sqft = CASE WHEN COALESCE(NULLIF(%s, '')::numeric, 0) > 0 THEN COALESCE(NULLIF(%s, '')::numeric, 0) ELSE cleanable_sqft END,
                        estimated_value = CASE WHEN COALESCE(NULLIF(%s, '')::numeric, 0) > 0 THEN COALESCE(NULLIF(%s, '')::numeric, 0) ELSE estimated_value END,
                        estimator_name = COALESCE(NULLIF(%s, ''), estimator_name),
                        estimator_phone = COALESCE(NULLIF(%s, ''), estimator_phone),
                        estimator_email = COALESCE(NULLIF(%s, ''), estimator_email),
                        special_requirements = COALESCE(NULLIF(%s, ''), special_requirements)
                    WHERE id = %s;
                ''', (
                    data.get('project_address'), data.get('city'), data.get('state', 'TX'),
                    data.get('bid_due_date'),
                    data.get('cleanable_sqft'), data.get('cleanable_sqft'),
                    data.get('estimated_value'), data.get('estimated_value'),
                    data.get('estimator_name'), cleaned_est_phone, cleaned_est_email,
                    data.get('special_requirements'), existing_id
                ))
                conn.commit()
                return jsonify({
                    'status': 'already_registered',
                    'is_duplicate': True,
                    'bid_id': existing_id,
                    'message': f"Bid for {project_name} ({gc_name}) is already registered (#{existing_id}) — existing bid updated."
                })

            assigned_rep = data.get('assigned_rep_id')
            if assigned_rep in ('', None):
                assigned_rep = current_user.id if getattr(current_user, 'role', '') == 'Sales' else None
            else:
                assigned_rep = int(assigned_rep)

            cur.execute('''
                INSERT INTO "ConstructionBids" (
                    gc_name, project_name, project_address, city, state,
                    bid_due_date, cleanable_sqft, estimated_value,
                    estimator_name, estimator_phone, estimator_email,
                    special_requirements, status, prequal_status, assigned_rep_id
                ) VALUES (
                    %s, %s, %s, %s, %s,
                    NULLIF(%s, '')::timestamptz,
                    COALESCE(NULLIF(%s, '')::numeric, 0),
                    COALESCE(NULLIF(%s, '')::numeric, 0),
                    %s, %s, %s, %s, 'Invited', 'Ready', %s
                ) RETURNING id
            ''', (
                gc_name, project_name, data.get('project_address'), data.get('city'), data.get('state', 'TX'),
                data.get('bid_due_date'), data.get('cleanable_sqft'), data.get('estimated_value'),
                data.get('estimator_name'), 
                cleaned_est_phone, 
                cleaned_est_email,
                data.get('special_requirements'),
                assigned_rep
            ))
            new_row = cur.fetchone()
            new_id = new_row['id'] if isinstance(new_row, dict) else new_row[0]
            cur.execute('''
                INSERT INTO "GlobalActivities" (parent_id, parent_type, activity_type, description)
                VALUES (%s, 'ConstructionBid', 'Created', %s)
            ''', (new_id, f"Subcontract bid created for {project_name} ({gc_name})."))
            conn.commit()
            return jsonify({'status': 'success', 'is_duplicate': False, 'bid_id': new_id, 'message': 'Bid created successfully.'})
    except Exception as e:
        conn.rollback()
        return jsonify({'status': 'error', 'message': str(e)}), 500
    finally:
        if conn: conn.close()

def _run_gc_bids_sync():
    res = subprocess.run(['python', 'scripts/gc_bids_sync.py'], capture_output=True, text=True, timeout=60)
    if res.returncode != 0:
        raise RuntimeError(f"Sync failed with exit code {res.returncode}: {res.stderr}")
    return res.stdout

@bids_bp.route('/api/v1/construction-bids/sync', methods=['POST', 'GET'])
@login_required
def api_sync_construction_bids():
    """Enqueues background synchronization for GC planroom bids via managed task queue."""
    if not _has_bids_perm('edit'):
        return jsonify({'status': 'error', 'message': 'Access denied: Bid synchronization requires edit permissions.'}), 403
    task_id = task_queue.enqueue(_run_gc_bids_sync, name="GC Planroom Bids Sync", max_retries=2)
    return jsonify({
        'status': 'success',
        'task_id': task_id,
        'message': 'GC planroom sync enqueued in background task queue.'
    })

@bids_bp.route('/api/v1/construction-bids/<int:bid_id>/status', methods=['POST'])
@login_required
def api_update_bid_status(bid_id):
    if not _has_bids_perm('edit'):
        return jsonify({'status': 'error', 'message': 'Access denied: You do not have permission to update bid status.'}), 403
    data = request.get_json() or {}
    new_status = data.get('status')
    notes = data.get('notes', '').strip()
    if not new_status:
        return jsonify({'status': 'error', 'message': 'Missing status'}), 400
    conn = get_db(current_app.config['DATABASE_URL'])
    try:
        with conn.cursor() as cur:
            if not _verify_bid_ownership(cur, bid_id):
                return jsonify({'status': 'error', 'message': 'Access denied: Bid is not assigned to your profile.'}), 403
            cur.execute('''
                UPDATE "ConstructionBids"
                SET status = %s, notes = COALESCE(NULLIF(%s, ''), notes), updated_at = CURRENT_TIMESTAMP
                WHERE id = %s
            ''', (new_status, notes, bid_id))
            cur.execute('''
                INSERT INTO "GlobalActivities" (parent_id, parent_type, activity_type, description)
                VALUES (%s, 'ConstructionBid', 'Status Change', %s)
            ''', (bid_id, f"Subcontract status updated to '{new_status}'. {notes}".strip()))
            conn.commit()
            return jsonify({'status': 'success', 'message': f'Bid status updated to {new_status}'})
    except Exception as e:
        conn.rollback()
        return jsonify({'status': 'error', 'message': str(e)}), 500
    finally:
        if 'conn' in locals() and conn: conn.close()

@bids_bp.route('/api/v1/construction-bids/<int:bid_id>/assign-rep', methods=['POST'])
@login_required
def api_assign_bid_rep(bid_id):
    """Assigns or unassigns a commercial GC construction bid to a salesperson."""
    if getattr(current_user, 'role', '') == 'Sales' or not _has_bids_perm('edit'):
        return jsonify({'status': 'error', 'message': 'Access denied: Only management can assign bid ownership.'}), 403
    data = request.get_json() or {}
    raw_rep = data.get('assigned_rep_id')
    rep_id = int(raw_rep) if raw_rep not in (None, '', 'null') else None
    conn = get_db(current_app.config['DATABASE_URL'])
    try:
        with conn.cursor() as cur:
            cur.execute('''
                UPDATE "ConstructionBids"
                SET assigned_rep_id = %s, updated_at = CURRENT_TIMESTAMP
                WHERE id = %s
            ''', (rep_id, bid_id))
            conn.commit()
            return jsonify({'status': 'success', 'bid_id': bid_id, 'assigned_rep_id': rep_id})
    except Exception as e:
        conn.rollback()
        return jsonify({'status': 'error', 'message': str(e)}), 500
    finally:
        if 'conn' in locals() and conn: conn.close()

@bids_bp.route('/api/v1/construction-bids/<int:bid_id>/activity', methods=['POST'])
@login_required
def api_bid_log_activity(bid_id):
    if not _has_bids_perm('view'):
        return jsonify({'status': 'error', 'message': 'Access denied.'}), 403
    data = request.get_json() or {}
    note = data.get('note', '').strip()
    activity_type = data.get('activity_type', 'Phone Call')
    if not note:
        return jsonify({'status': 'error', 'message': 'Missing note content'}), 400
    conn = get_db(current_app.config['DATABASE_URL'])
    try:
        with conn.cursor() as cur:
            if not _verify_bid_ownership(cur, bid_id):
                return jsonify({'status': 'error', 'message': 'Access denied: Bid is not assigned to your profile.'}), 403
            cur.execute('''
                INSERT INTO "GlobalActivities" (parent_id, parent_type, activity_type, description)
                VALUES (%s, 'ConstructionBid', %s, %s)
            ''', (bid_id, activity_type, note))
            cur.execute('''
                UPDATE "ConstructionBids"
                SET last_contact_date = CURRENT_TIMESTAMP, updated_at = CURRENT_TIMESTAMP
                WHERE id = %s
            ''', (bid_id,))
            conn.commit()
            return jsonify({'status': 'success', 'message': 'Estimator cadence logged.'})
    except Exception as e:
        conn.rollback()
        return jsonify({'status': 'error', 'message': str(e)}), 500
    finally:
        if 'conn' in locals() and conn: conn.close()

@bids_bp.route('/api/v1/construction-bids/<int:bid_id>/edit', methods=['POST'])
@login_required
def api_bid_edit(bid_id):
    if not _has_bids_perm('edit'):
        return jsonify({'status': 'error', 'message': 'Access denied: You do not have permission to edit commercial bids.'}), 403
    data = request.get_json() or {}
    cleanable_sqft = data.get('cleanable_sqft')
    estimated_value = data.get('estimated_value')
    scope_phase = data.get('scope_phase')
    special_requirements = data.get('special_requirements')
    estimator_name = data.get('estimator_name')
    estimator_phone = clean_phone(data.get('estimator_phone')) or data.get('estimator_phone')
    estimator_email = clean_email(data.get('estimator_email')) or data.get('estimator_email')
    notes = data.get('notes')

    conn = get_db(current_app.config['DATABASE_URL'])
    try:
        with conn.cursor() as cur:
            if not _verify_bid_ownership(cur, bid_id):
                return jsonify({'status': 'error', 'message': 'Access denied: Bid is not assigned to your profile.'}), 403
            cur.execute('''
                UPDATE "ConstructionBids"
                SET cleanable_sqft = COALESCE(%s, cleanable_sqft),
                    estimated_value = COALESCE(%s, estimated_value),
                    scope_phase = COALESCE(%s, scope_phase),
                    special_requirements = COALESCE(%s, special_requirements),
                    estimator_name = COALESCE(%s, estimator_name),
                    estimator_phone = COALESCE(%s, estimator_phone),
                    estimator_email = COALESCE(%s, estimator_email),
                    notes = COALESCE(%s, notes),
                    updated_at = CURRENT_TIMESTAMP
                WHERE id = %s
            ''', (cleanable_sqft, estimated_value, scope_phase, special_requirements,
                  estimator_name, estimator_phone, estimator_email, notes, bid_id))
            conn.commit()
            return jsonify({'status': 'success', 'message': 'Bid parameters updated.'})
    except Exception as e:
        conn.rollback()
        return jsonify({'status': 'error', 'message': str(e)}), 500
    finally:
        if 'conn' in locals() and conn: conn.close()

# --- GC Vetting & Profile Completer Engine (Option 1 Standard) ---

@bids_bp.route('/api/v1/gc-vetting/<int:bid_id>/enrich', methods=['POST'])
@login_required
def api_enrich_single_bid(bid_id):
    """Executes on-demand autonomous profile enrichment and 4-point vetting for a bid."""
    if not _has_bids_perm('edit'):
        return jsonify({'status': 'error', 'message': 'Access denied: Profile enrichment requires bid edit permissions.'}), 403
    db_url = current_app.config['DATABASE_URL']
    if getattr(current_user, 'role', '') == 'Sales':
        conn = get_db(db_url)
        try:
            with conn.cursor() as cur:
                if not _verify_bid_ownership(cur, bid_id):
                    return jsonify({'status': 'error', 'message': 'Access denied: Bid is not assigned to your profile.'}), 403
        finally:
            conn.close()
    res = GCVettingEngine.enrich_single_bid(bid_id, db_url)
    status_code = 200 if res.get('status') == 'success' else 500
    return jsonify(res), status_code

@bids_bp.route('/api/v1/gc-vetting/enrich-all', methods=['POST'])
@login_required
def api_enrich_all_bids():
    """Executes batch autonomous profile completion across all commercial construction bids."""
    if getattr(current_user, 'role', '') == 'Sales' or not _has_bids_perm('edit'):
        return jsonify({'status': 'error', 'message': 'Access denied: Batch GC vetting requires management edit permissions.'}), 403
    db_url = current_app.config['DATABASE_URL']
    summary = GCVettingEngine.enrich_all_bids(db_url)
    return jsonify(summary)

@bids_bp.route('/api/v1/general-contractors', methods=['GET'])
@login_required
def api_list_general_contractors():
    """Fetches master directory of vetted general contractors."""
    db_url = current_app.config['DATABASE_URL']
    conn = get_db(db_url)
    try:
        with conn.cursor() as cur:
            cur.execute('''
                SELECT id, company_name, legal_name, headquarters_address, city, state, zipcode,
                       corporate_phone, website, entity_type, sos_status, certifications,
                       lead_estimator_name, lead_estimator_title, lead_estimator_email, lead_estimator_phone,
                       payment_terms, billing_format, retainage_pct, pay_rating, operating_radius_miles,
                       primary_market, vetting_score, vetting_tier, vetting_notes, is_verified
                FROM "GeneralContractors"
                ORDER BY vetting_score DESC, company_name ASC;
            ''')
            rows = cur.fetchall()
            return jsonify({'status': 'success', 'count': len(rows), 'general_contractors': [dict(r) for r in rows]})
    except Exception as e:
        return jsonify({'status': 'error', 'message': str(e)}), 500
    finally:
        if 'conn' in locals() and conn: conn.close()

# --- Institutional & Public Solicitations API (HWB-QMS-11.6) ---

@bids_bp.route('/admin/institutional-bids', endpoint='admin_institutional_bids')
@login_required
@roles_required('Executive', 'Admin', 'Manager', 'Estimator')
def admin_institutional_bids():
    """Redirect to unified operations institutional_bids view."""
    return redirect(url_for('admin_operations', view='institutional_bids'))

@bids_bp.route('/api/v1/institutional-bids/create', methods=['POST'])
@login_required
def api_inst_bid_create():
    """API Endpoint to create a new institutional/public solicitation record."""
    if not _has_bids_perm('edit'):
        return jsonify({'status': 'error', 'message': 'Access denied.'}), 403
    data = request.get_json() or {}
    solicitation_number = str(data.get('solicitation_number') or '').strip().strip('-').strip()
    title = str(data.get('title') or '').strip()
    agency_name = str(data.get('agency_name') or '').strip()
    if not solicitation_number or not title or not agency_name:
        return jsonify({'status': 'error', 'message': 'Solicitation #, Title, and Agency are required'}), 400

    raw_due = str(data.get('bid_due_date') or '').strip()
    bid_due_val = raw_due if raw_due else None

    db_url = current_app.config['DATABASE_URL']
    conn = get_db(db_url)
    try:
        with conn.cursor() as cur:
            cleaned_off_email = clean_email(data.get('officer_email')) or data.get('officer_email', '')
            cleaned_off_phone = clean_phone(data.get('officer_phone')) or data.get('officer_phone', '')

            cur.execute('''
                SELECT id FROM "InstitutionalBids"
                WHERE LOWER(TRIM(COALESCE(solicitation_number, ''))) = LOWER(TRIM(%s))
                ORDER BY id ASC LIMIT 1;
            ''', (solicitation_number,))
            existing_inst = cur.fetchone()

            if existing_inst:
                existing_id = existing_inst[0] if not isinstance(existing_inst, dict) else existing_inst['id']
                cur.execute('''
                    UPDATE "InstitutionalBids"
                    SET title = COALESCE(NULLIF(%s, ''), title),
                        agency_name = COALESCE(NULLIF(%s, ''), agency_name),
                        sector = COALESCE(NULLIF(%s, ''), sector),
                        portal_name = COALESCE(NULLIF(%s, ''), portal_name),
                        portal_doc_id = COALESCE(NULLIF(%s, ''), portal_doc_id),
                        procurement_officer = COALESCE(NULLIF(%s, ''), procurement_officer),
                        officer_email = COALESCE(NULLIF(%s, ''), officer_email),
                        officer_phone = COALESCE(NULLIF(%s, ''), officer_phone),
                        contract_term_months = %s,
                        cleanable_sqft = CASE WHEN %s > 0 THEN %s ELSE cleanable_sqft END,
                        facilities_count = %s,
                        published_budget = CASE WHEN %s > 0 THEN %s ELSE published_budget END,
                        hwb_bid_total = CASE WHEN %s > 0 THEN %s ELSE hwb_bid_total END,
                        monthly_base_rate = CASE WHEN %s > 0 THEN %s ELSE monthly_base_rate END,
                        annual_base_rate = CASE WHEN %s > 0 THEN %s ELSE annual_base_rate END,
                        hourly_porter_rate = CASE WHEN %s > 0 THEN %s ELSE hourly_porter_rate END,
                        bid_due_date = COALESCE(%s, bid_due_date),
                        status = COALESCE(NULLIF(%s, ''), status),
                        rfp_url = COALESCE(NULLIF(%s, ''), rfp_url),
                        notes = COALESCE(NULLIF(%s, ''), notes),
                        updated_at = NOW()
                    WHERE id = %s;
                ''', (
                    title, agency_name,
                    data.get('sector', 'Public Authority'),
                    data.get('portal_name', ''),
                    data.get('portal_doc_id', ''),
                    data.get('procurement_officer', ''),
                    cleaned_off_email,
                    cleaned_off_phone,
                    int(data.get('contract_term_months', 24) or 24),
                    float(data.get('cleanable_sqft', 0) or 0), float(data.get('cleanable_sqft', 0) or 0),
                    int(data.get('facilities_count', 1) or 1),
                    float(data.get('published_budget', 0) or 0), float(data.get('published_budget', 0) or 0),
                    float(data.get('hwb_bid_total', 0) or 0), float(data.get('hwb_bid_total', 0) or 0),
                    float(data.get('monthly_base_rate', 0) or 0), float(data.get('monthly_base_rate', 0) or 0),
                    float(data.get('annual_base_rate', 0) or 0), float(data.get('annual_base_rate', 0) or 0),
                    float(data.get('hourly_porter_rate', 0) or 0), float(data.get('hourly_porter_rate', 0) or 0),
                    bid_due_val,
                    str(data.get('status') or '').strip(),
                    data.get('rfp_url', ''),
                    data.get('notes', ''),
                    existing_id
                ))
                conn.commit()
                return jsonify({
                    'status': 'already_registered',
                    'is_duplicate': True,
                    'id': existing_id,
                    'message': f"Solicitation {solicitation_number} is already registered (#{existing_id}) — existing record updated."
                }), 200

            cur.execute('''
                INSERT INTO "InstitutionalBids" (
                    solicitation_number, title, agency_name, sector, portal_name, portal_doc_id,
                    procurement_officer, officer_email, officer_phone, contract_term_months,
                    cleanable_sqft, facilities_count, published_budget, hwb_bid_total,
                    monthly_base_rate, annual_base_rate, hourly_porter_rate,
                    bid_due_date, status, compliance_status, rfp_url, notes
                ) VALUES (
                    %s, %s, %s, %s, %s, %s,
                    %s, %s, %s, %s,
                    %s, %s, %s, %s,
                    %s, %s, %s,
                    %s, %s, %s, %s, %s
                ) RETURNING id
            ''', (
                solicitation_number, title, agency_name,
                data.get('sector', 'Public Authority'),
                data.get('portal_name', ''),
                data.get('portal_doc_id', ''),
                data.get('procurement_officer', ''),
                cleaned_off_email,
                cleaned_off_phone,
                int(data.get('contract_term_months', 24) or 24),
                float(data.get('cleanable_sqft', 0) or 0),
                int(data.get('facilities_count', 1) or 1),
                float(data.get('published_budget', 0) or 0),
                float(data.get('hwb_bid_total', 0) or 0),
                float(data.get('monthly_base_rate', 0) or 0),
                float(data.get('annual_base_rate', 0) or 0),
                float(data.get('hourly_porter_rate', 0) or 0),
                bid_due_val,
                data.get('status', 'Active Solicitation'),
                data.get('compliance_status', 'Pending Review'),
                data.get('rfp_url', ''),
                data.get('notes', '')
            ))
            new_id = cur.fetchone()[0]
            conn.commit()
            return jsonify({'status': 'success', 'is_duplicate': False, 'message': 'Institutional solicitation created.', 'id': new_id}), 201
    except Exception as e:
        conn.rollback()
        return jsonify({'status': 'error', 'message': str(e)}), 500
    finally:
        if 'conn' in locals() and conn: conn.close()

@bids_bp.route('/api/v1/institutional-bids/<int:bid_id>/status', methods=['POST'])
@login_required
def api_inst_bid_status(bid_id):
    """Update institutional bid pipeline or compliance status."""
    data = request.get_json() or {}
    new_status = data.get('status')
    compliance_status = data.get('compliance_status')
    if not new_status and not compliance_status:
        return jsonify({'status': 'error', 'message': 'Status parameter required'}), 400

    conn = get_db(current_app.config['DATABASE_URL'])
    try:
        with conn.cursor() as cur:
            cur.execute('''
                UPDATE "InstitutionalBids"
                SET status = COALESCE(%s, status),
                    compliance_status = COALESCE(%s, compliance_status),
                    updated_at = CURRENT_TIMESTAMP
                WHERE id = %s
            ''', (new_status, compliance_status, bid_id))
            conn.commit()
            return jsonify({'status': 'success', 'message': 'Institutional status updated.'})
    except Exception as e:
        conn.rollback()
        return jsonify({'status': 'error', 'message': str(e)}), 500
    finally:
        if 'conn' in locals() and conn: conn.close()


# ==============================================================================
# UNIFIED ESTIMATING & DIGITAL BID ROOM ENDPOINTS (SigmaEstimator™ Evolution)
# ==============================================================================

@bids_bp.route('/api/v1/bids/estimate', methods=['POST'])
@login_required
def api_bid_estimate():
    """
    Unified 3-Tier Estimating API:
    - tier: 'commercial' | 'institutional' | 'federal_sca'
    """
    data = request.get_json() or {}
    tier = data.get('tier', 'commercial').lower().strip()
    db_url = current_app.config.get('DATABASE_URL')

    try:
        if tier in ['commercial', 'gc', 'construction']:
            res = calculate_commercial_gc_bid(
                cleanable_sqft=float(data.get('cleanable_sqft', 0)),
                scope_phase=data.get('scope_phase', 'Rough, Final & Touch-Up Clean'),
                num_floors=int(data.get('num_floors', 1)),
                has_high_glass=bool(data.get('has_high_glass', False)),
                lift_rental=float(data.get('lift_rental', 0)),
                target_margin=float(data.get('target_margin', 0.20)),
                negotiation_buffer=float(data.get('negotiation_buffer', 0.04)),
                walkaway_margin=float(data.get('walkaway_margin', 0.16)),
                urban_logistics=bool(data.get('urban_logistics', False)),
                retainage_float=bool(data.get('retainage_float', False)),
                offsite_trash_hauling=bool(data.get('offsite_trash_hauling', False))
            )
        elif tier in ['institutional', 'municipal', 'tips', 'cluster', 'municipal_cluster']:
            num_facilities = int(data.get('num_facilities', 1) or 1)
            if num_facilities > 1 or tier in ['cluster', 'municipal_cluster']:
                res = calculate_municipal_cluster_bid(
                    num_facilities=num_facilities,
                    cleanable_sqft_per_facility=float(data.get('cleanable_sqft_per_facility', data.get('cleanable_sqft', 10000.0) or 10000.0)),
                    days_per_week=int(data.get('days_per_week', 5) or 5),
                    custodians_per_facility=float(data.get('custodians_per_facility', 1.0) or 1.0),
                    hours_per_day_per_custodian=float(data.get('hours_per_day', 4.0) or 4.0),
                    hourly_wage=float(data.get('base_hourly_rate', data.get('hourly_wage', 18.00)) or 18.00),
                    contract_term_months=int(data.get('term_months', 36) or 36),
                    supply_per_facility_monthly=float(data.get('supply_monthly', 150.0) or 150.0),
                    equipment_per_facility_monthly=float(data.get('equipment_monthly', 100.0) or 100.0),
                    target_margin=float(data.get('target_margin', 0.18) or 0.18),
                    negotiation_buffer=float(data.get('negotiation_buffer', 0.03) or 0.03),
                    walkaway_margin=float(data.get('walkaway_margin', 0.14) or 0.14),
                    is_mwbe_subcontract=bool(data.get('is_mwbe_subcontract', True))
                )
            else:
                res = calculate_institutional_bid(
                    cleanable_sqft=float(data.get('cleanable_sqft', 0)),
                    mandated_weekly_hours=float(data.get('weekly_hours', 40.0)),
                    term_months=int(data.get('term_months', 24)),
                    day_porters=int(data.get('day_porters', 1)),
                    night_custodians=int(data.get('night_custodians', 2)),
                    base_hourly_rate=float(data.get('base_hourly_rate', 16.00)),
                    sup_hourly_rate=float(data.get('sup_hourly_rate', 18.50)),
                    supply_monthly=float(data.get('supply_monthly', 500.0)),
                    equipment_monthly=float(data.get('equipment_monthly', 350.0)),
                    target_margin=float(data.get('target_margin', 0.18)),
                    negotiation_buffer=float(data.get('negotiation_buffer', 0.03)),
                    walkaway_margin=float(data.get('walkaway_margin', 0.14))
                )
        elif tier in ['federal', 'sca', 'federal_sca']:
            res = calculate_federal_sca_bid(
                county=data.get('county', 'Collin'),
                cleanable_sqft=float(data.get('cleanable_sqft', 25000.0)),
                weekly_labor_hours=float(data.get('weekly_hours', 40.0)),
                occupation=data.get('occupation', 'Janitor / Custodian'),
                use_eo13706=bool(data.get('use_eo13706', True)),
                vacation_weeks=int(data.get('vacation_weeks', 2)),
                paid_holidays=int(data.get('paid_holidays', 11)),
                supplies_monthly=float(data.get('supplies_monthly', 300.0)),
                equipment_monthly=float(data.get('equipment_monthly', 200.0)),
                target_margin=float(data.get('target_margin', 0.15)),
                db_url=db_url
            )
        else:
            return jsonify({'status': 'error', 'message': f"Unsupported estimating tier: '{tier}'"}), 400

        return jsonify({'status': 'success', 'data': res})
    except Exception as e:
        return jsonify({'status': 'error', 'message': str(e)}), 500


@bids_bp.route('/api/v1/bids/sca/wage-determination', methods=['GET'])
@login_required
def api_sca_wage_determination():
    """Lookup binding DOL Wage Determination for a specific Texas county and occupation."""
    county = request.args.get('county', 'Collin')
    occupation = request.args.get('occupation', 'Janitor / Custodian')
    db_url = current_app.config.get('DATABASE_URL')
    wd_info = get_sca_wage_determination(county=county, occupation=occupation, db_url=db_url)
    return jsonify({'status': 'success', 'data': wd_info})


@bids_bp.route('/api/v1/bids/<int:bid_id>/documents', methods=['GET', 'POST'])
@login_required
def api_bid_documents(bid_id):
    """Digital Bid Room: Attach or list planroom documents, specs, drawings, and submittals."""
    db_url = current_app.config['DATABASE_URL']
    conn = get_db(db_url)
    try:
        with conn.cursor() as cur:
            if request.method == 'POST':
                data = request.get_json() or {}
                doc_name = data.get('document_name', '').strip()
                file_path = data.get('file_path', '').strip()
                doc_type = data.get('document_type', 'Spec')
                bid_type = data.get('bid_type', 'ConstructionBid')
                notes = data.get('notes', '')

                if not doc_name or not file_path:
                    return jsonify({'status': 'error', 'message': 'document_name and file_path are required.'}), 400

                cur.execute('''
                    INSERT INTO "BidDocuments" (
                        bid_type, construction_bid_id, institutional_bid_id,
                        document_name, document_type, file_path, file_size, notes
                    ) VALUES (
                        %s,
                        CASE WHEN %s = 'ConstructionBid' THEN %s ELSE NULL END,
                        CASE WHEN %s = 'InstitutionalBid' THEN %s ELSE NULL END,
                        %s, %s, %s, %s, %s
                    ) RETURNING id;
                ''', (
                    bid_type, bid_type, bid_id, bid_type, bid_id,
                    doc_name, doc_type, file_path, int(data.get('file_size', 0)), notes
                ))
                new_id = cur.fetchone()[0]
                conn.commit()
                return jsonify({'status': 'success', 'document_id': new_id, 'message': 'Document attached to bid room.'}), 201
            else:
                cur.execute('''
                    SELECT id, document_name, document_type, file_path, file_size,
                           notes, created_at, file_hash,
                           (file_bytes IS NOT NULL) AS has_cloud_bytes,
                           COALESCE(page_count, 0) AS page_count
                    FROM "BidDocuments"
                    WHERE construction_bid_id = %s OR institutional_bid_id = %s
                    ORDER BY created_at DESC;
                ''', (bid_id, bid_id))
                docs = [
                    {
                        'id': r[0], 'document_name': r[1], 'document_type': r[2],
                        'file_path': r[3], 'file_size': r[4], 'notes': r[5],
                        'created_at': r[6].isoformat() if r[6] else None,
                        'file_hash': r[7],
                        'has_cloud_bytes': bool(r[8]),
                        'page_count': int(r[9] or 0),
                        'download_url': f'/api/v1/bids/documents/{r[0]}/download',
                    }
                    for r in cur.fetchall()
                ]
                return jsonify({'status': 'success', 'documents': docs})
    except Exception as e:
        if 'conn' in locals() and conn: conn.rollback()
        return jsonify({'status': 'error', 'message': str(e)}), 500
    finally:
        if 'conn' in locals() and conn: conn.close()


@bids_bp.route('/api/v1/bids/<int:bid_id>/addenda', methods=['GET', 'POST'])
@login_required
def api_bid_addenda(bid_id):
    """Addenda Sentinel: Track amendments, changes in scope, and auto-update due dates."""
    db_url = current_app.config['DATABASE_URL']
    conn = get_db(db_url)
    try:
        with conn.cursor() as cur:
            if request.method == 'POST':
                data = request.get_json() or {}
                addendum_num = data.get('addendum_number', '').strip()
                summary = data.get('summary_of_changes', '').strip()
                revised_due_date = data.get('revised_bid_due_date')
                scope_impact = data.get('scope_impact', 'No Scope Change')
                bid_type = data.get('bid_type', 'ConstructionBid')

                if not addendum_num or not summary:
                    return jsonify({'status': 'error', 'message': 'addendum_number and summary_of_changes are required.'}), 400

                cur.execute('''
                    INSERT INTO "BidAddenda" (
                        bid_type, construction_bid_id, institutional_bid_id,
                        addendum_number, revised_bid_due_date, summary_of_changes, scope_impact
                    ) VALUES (
                        %s,
                        CASE WHEN %s = 'ConstructionBid' THEN %s ELSE NULL END,
                        CASE WHEN %s = 'InstitutionalBid' THEN %s ELSE NULL END,
                        %s, NULLIF(%s, '')::timestamptz, %s, %s
                    ) RETURNING id;
                ''', (
                    bid_type, bid_type, bid_id, bid_type, bid_id,
                    addendum_num, revised_due_date, summary, scope_impact
                ))
                new_id = cur.fetchone()[0]

                # Auto-update parent bid due date if revised
                if revised_due_date:
                    if bid_type == 'ConstructionBid':
                        cur.execute('''
                            UPDATE "ConstructionBids"
                            SET bid_due_date = %s::timestamptz, updated_at = CURRENT_TIMESTAMP
                            WHERE id = %s;
                        ''', (revised_due_date, bid_id))
                    elif bid_type == 'InstitutionalBid':
                        cur.execute('''
                            UPDATE "InstitutionalBids"
                            SET bid_due_date = %s::timestamptz, updated_at = CURRENT_TIMESTAMP
                            WHERE id = %s;
                        ''', (revised_due_date, bid_id))

                cur.execute('''
                    INSERT INTO "GlobalActivities" (parent_id, parent_type, activity_type, description)
                    VALUES (%s, %s, 'Addendum Logged', %s);
                ''', (bid_id, bid_type, f"Addendum {addendum_num} recorded: {summary[:100]}"))

                conn.commit()
                return jsonify({
                    'status': 'success',
                    'addendum_id': new_id,
                    'message': f"Addendum {addendum_num} recorded successfully."
                }), 201
            else:
                cur.execute('''
                    SELECT id, addendum_number, revised_bid_due_date, summary_of_changes,
                           scope_impact, is_acknowledged, created_at
                    FROM "BidAddenda"
                    WHERE construction_bid_id = %s OR institutional_bid_id = %s
                    ORDER BY created_at DESC;
                ''', (bid_id, bid_id))
                addenda = [
                    {
                        'id': r[0], 'addendum_number': r[1],
                        'revised_bid_due_date': r[2].isoformat() if r[2] else None,
                        'summary_of_changes': r[3], 'scope_impact': r[4],
                        'is_acknowledged': r[5],
                        'created_at': r[6].isoformat() if r[6] else None
                    }
                    for r in cur.fetchall()
                ]
                return jsonify({'status': 'success', 'addenda': addenda})
    except Exception as e:
        if 'conn' in locals() and conn: conn.rollback()
        return jsonify({'status': 'error', 'message': str(e)}), 500
    finally:
        if 'conn' in locals() and conn: conn.close()


@bids_bp.route('/api/v1/bids/<int:bid_id>/rfis', methods=['GET', 'POST'])
@login_required
def api_bid_rfis(bid_id):
    """RFI Tracker: Record formal questions submitted to General Contractors and public agencies."""
    db_url = current_app.config['DATABASE_URL']
    conn = get_db(db_url)
    try:
        with conn.cursor() as cur:
            if request.method == 'POST':
                data = request.get_json() or {}
                rfi_num = data.get('rfi_number', '').strip()
                subject = data.get('subject', '').strip()
                question = data.get('question', '').strip()
                answer = data.get('answer', '')
                status = data.get('status', 'Submitted')
                bid_type = data.get('bid_type', 'ConstructionBid')

                if not rfi_num or not subject or not question:
                    return jsonify({'status': 'error', 'message': 'rfi_number, subject, and question are required.'}), 400

                cur.execute('''
                    INSERT INTO "BidRFIs" (
                        bid_type, construction_bid_id, institutional_bid_id,
                        rfi_number, subject, question, answer, status
                    ) VALUES (
                        %s,
                        CASE WHEN %s = 'ConstructionBid' THEN %s ELSE NULL END,
                        CASE WHEN %s = 'InstitutionalBid' THEN %s ELSE NULL END,
                        %s, %s, %s, NULLIF(%s, ''), %s
                    ) RETURNING id;
                ''', (
                    bid_type, bid_type, bid_id, bid_type, bid_id,
                    rfi_num, subject, question, answer, status
                ))
                new_id = cur.fetchone()[0]

                cur.execute('''
                    INSERT INTO "GlobalActivities" (parent_id, parent_type, activity_type, description)
                    VALUES (%s, %s, 'RFI Submitted', %s);
                ''', (bid_id, bid_type, f"RFI {rfi_num} ({subject}): {question[:100]}"))

                conn.commit()
                return jsonify({'status': 'success', 'rfi_id': new_id, 'message': f"RFI {rfi_num} recorded."}), 201
            else:
                cur.execute('''
                    SELECT id, rfi_number, subject, question, answer, status, date_submitted, date_answered
                    FROM "BidRFIs"
                    WHERE construction_bid_id = %s OR institutional_bid_id = %s
                    ORDER BY date_submitted DESC;
                ''', (bid_id, bid_id))
                rfis = [
                    {
                        'id': r[0], 'rfi_number': r[1], 'subject': r[2],
                        'question': r[3], 'answer': r[4], 'status': r[5],
                        'date_submitted': r[6].isoformat() if r[6] else None,
                        'date_answered': r[7].isoformat() if r[7] else None
                    }
                    for r in cur.fetchall()
                ]
                return jsonify({'status': 'success', 'rfis': rfis})
    except Exception as e:
        if 'conn' in locals() and conn: conn.rollback()
        return jsonify({'status': 'error', 'message': str(e)}), 500
    finally:
        if 'conn' in locals() and conn: conn.close()


@bids_bp.route('/api/v1/bids/documents/<int:doc_id>/download', methods=['GET'])
@login_required
def api_bid_document_cloud_download(doc_id):
    """Azure-safe download streaming directly from PostgreSQL BidDocuments BYTEA."""
    if not _has_bids_perm('view'):
        return jsonify({'status': 'error', 'message': 'Access denied.'}), 403
    db_url = current_app.config['DATABASE_URL']
    conn = get_db(db_url)
    try:
        with conn.cursor() as cur:
            cur.execute(
                '''
                SELECT document_name, mime_type, file_bytes, file_path
                FROM "BidDocuments"
                WHERE id = %s;
                ''',
                (doc_id,),
            )
            row = cur.fetchone()
        if not row:
            abort(404, "Bid document not found")
        doc_name, mime_type, file_bytes, file_path = row
        if file_bytes is not None:
            from flask import send_file
            import io as _io

            return send_file(
                _io.BytesIO(bytes(file_bytes)),
                mimetype=mime_type or 'application/octet-stream',
                as_attachment=('download' in request.args),
                download_name=doc_name,
            )
        # Fallback to legacy disk path if file_bytes not populated
        if file_path and os.path.exists(file_path) and not os.path.isdir(file_path):
            return send_from_directory(
                os.path.dirname(file_path),
                os.path.basename(file_path),
                as_attachment=('download' in request.args),
            )
        abort(404, "Document bytes unavailable")
    finally:
        if 'conn' in locals() and conn:
            conn.close()


@bids_bp.route('/api/v1/institutional-bids/<int:bid_id>/review', methods=['GET', 'POST'])
@login_required
def api_inst_bid_review(bid_id):
    """Fetch or regenerate the page-cited AI Go/No-Go scorecard for an InstitutionalBid."""
    perm_needed = 'edit' if request.method == 'POST' else 'view'
    if not _has_bids_perm(perm_needed):
        return jsonify({'status': 'error', 'message': 'Access denied.'}), 403
    db_url = current_app.config['DATABASE_URL']
    conn = get_db(db_url)
    try:
        if request.method == 'POST':
            from core.services.institutional_bid_intelligence import (
                review_institutional_bid,
            )

            review = review_institutional_bid(conn, bid_id)
            return jsonify({
                'status': 'success',
                'bid_id': bid_id,
                'verdict': review.get('verdict'),
                'fit_score': review.get('fit_score'),
                'review': review,
            })
        with conn.cursor() as cur:
            cur.execute(
                '''
                SELECT go_no_go, fit_score, ai_review_json, review_updated_at,
                       source_attachment_count
                FROM "InstitutionalBids"
                WHERE id = %s;
                ''',
                (bid_id,),
            )
            row = cur.fetchone()
        if not row:
            return jsonify({'status': 'error', 'message': 'Bid not found.'}), 404
        return jsonify({
            'status': 'success',
            'bid_id': bid_id,
            'verdict': row[0],
            'fit_score': int(row[1] or 0),
            'review': row[2],
            'review_updated_at': row[3].isoformat() if row[3] else None,
            'source_attachment_count': int(row[4] or 0),
        })
    except Exception as exc:
        if 'conn' in locals() and conn:
            conn.rollback()
        return jsonify({'status': 'error', 'message': str(exc)}), 500
    finally:
        if 'conn' in locals() and conn:
            conn.close()


@bids_bp.route('/api/v1/institutional-bids/<int:bid_id>/update', methods=['POST'])
@login_required
def api_inst_bid_update(bid_id):
    """Updates status, square footage, pricing, and estimator notes on an InstitutionalBid."""
    if not _has_bids_perm('edit'):
        return jsonify({'status': 'error', 'message': 'Access denied.'}), 403
    payload = request.get_json() or {}
    db_url = current_app.config['DATABASE_URL']
    conn = get_db(db_url)
    try:
        set_clauses = ['updated_at = NOW()']
        params = []

        if 'status' in payload and str(payload.get('status') or '').strip():
            set_clauses.append('status = %s')
            params.append(str(payload['status']).strip()[:100])
        if 'cleanable_sqft' in payload and payload.get('cleanable_sqft') not in (None, ''):
            set_clauses.append('cleanable_sqft = %s')
            params.append(float(payload['cleanable_sqft']))
        if 'facilities_count' in payload and payload.get('facilities_count') not in (None, ''):
            set_clauses.append('facilities_count = %s')
            params.append(max(1, int(payload['facilities_count'])))
        if 'contract_term_months' in payload and payload.get('contract_term_months') not in (None, ''):
            set_clauses.append('contract_term_months = %s')
            params.append(max(1, int(payload['contract_term_months'])))
        if 'hwb_bid_total' in payload and payload.get('hwb_bid_total') not in (None, ''):
            set_clauses.append('hwb_bid_total = %s')
            params.append(float(payload['hwb_bid_total']))
        if 'monthly_base_rate' in payload and payload.get('monthly_base_rate') not in (None, ''):
            set_clauses.append('monthly_base_rate = %s')
            params.append(float(payload['monthly_base_rate']))
        if 'annual_base_rate' in payload and payload.get('annual_base_rate') not in (None, ''):
            set_clauses.append('annual_base_rate = %s')
            params.append(float(payload['annual_base_rate']))
        if 'notes' in payload and payload.get('notes') is not None:
            set_clauses.append('notes = %s')
            params.append(str(payload['notes']).strip())

        params.append(bid_id)
        with conn.cursor() as cur:
            cur.execute(
                f'''
                UPDATE "InstitutionalBids"
                SET {", ".join(set_clauses)}
                WHERE id = %s
                RETURNING id, status, hwb_bid_total, monthly_base_rate, cleanable_sqft;
                ''',
                tuple(params),
            )
            updated = cur.fetchone()
            if not updated:
                conn.rollback()
                return jsonify({'status': 'error', 'message': 'Bid not found.'}), 404

            summary_bits = []
            if 'status' in payload:
                summary_bits.append(f"Status -> {updated[1]}")
            if 'hwb_bid_total' in payload and updated[2] is not None:
                summary_bits.append(f"Bid Total -> ${float(updated[2]):,.2f}")
            if 'monthly_base_rate' in payload and updated[3] is not None:
                summary_bits.append(f"Monthly -> ${float(updated[3]):,.2f}/mo")
            cur.execute(
                '''
                INSERT INTO "GlobalActivities" (
                    parent_id, parent_type, activity_type, description
                ) VALUES (%s, 'InstitutionalBid', 'Institutional Bid Updated', %s);
                ''',
                (bid_id, "; ".join(summary_bits) or "Institutional bid fields updated"),
            )
        conn.commit()

        log_security_event(
            event_category='FINANCIAL_INTEGRITY',
            event_action='INSTITUTIONAL_BID_UPDATED',
            severity='INFO',
            details={
                'bid_id': bid_id,
                'status': updated[1],
                'hwb_bid_total': float(updated[2]) if updated[2] is not None else None,
            },
        )
        return jsonify({
            'status': 'success',
            'bid_id': updated[0],
            'bid_status': updated[1],
            'hwb_bid_total': float(updated[2]) if updated[2] is not None else 0.0,
            'monthly_base_rate': float(updated[3]) if updated[3] is not None else 0.0,
            'cleanable_sqft': float(updated[4]) if updated[4] is not None else 0.0,
            'message': f'Institutional Bid #{bid_id} saved.',
        })
    except Exception as exc:
        if 'conn' in locals() and conn:
            conn.rollback()
        return jsonify({'status': 'error', 'message': str(exc)}), 500
    finally:
        if 'conn' in locals() and conn:
            conn.close()


@bids_bp.route('/api/v1/bids/addenda/<int:addendum_id>/acknowledge', methods=['POST'])
@login_required
def api_bid_addendum_acknowledge(addendum_id):
    """Marks a BidAddenda notice as reviewed and acknowledged by the current user."""
    if not _has_bids_perm('edit'):
        return jsonify({'status': 'error', 'message': 'Access denied.'}), 403
    db_url = current_app.config['DATABASE_URL']
    conn = get_db(db_url)
    try:
        actor = (
            getattr(current_user, 'full_name', None)
            or getattr(current_user, 'username', None)
            or 'Admin'
        )
        with conn.cursor() as cur:
            cur.execute(
                '''
                UPDATE "BidAddenda"
                SET is_acknowledged = TRUE,
                    acknowledged_by = %s,
                    acknowledged_at = NOW(),
                    updated_at = NOW()
                WHERE id = %s
                RETURNING id, addendum_number, institutional_bid_id;
                ''',
                (actor[:100], addendum_id),
            )
            row = cur.fetchone()
            if not row:
                conn.rollback()
                return jsonify({'status': 'error', 'message': 'Addendum not found.'}), 404
            if row[2]:
                cur.execute(
                    '''
                    INSERT INTO "GlobalActivities" (
                        parent_id, parent_type, activity_type, description
                    ) VALUES (%s, 'InstitutionalBid', 'Addendum Acknowledged', %s);
                    ''',
                    (row[2], f"Addendum {row[1]} acknowledged by {actor}"),
                )
        conn.commit()
        return jsonify({
            'status': 'success',
            'addendum_id': row[0],
            'addendum_number': row[1],
            'acknowledged_by': actor,
        })
    except Exception as exc:
        if 'conn' in locals() and conn:
            conn.rollback()
        return jsonify({'status': 'error', 'message': str(exc)}), 500
    finally:
        if 'conn' in locals() and conn:
            conn.close()


@bids_bp.route('/api/v1/institutional-bids/sync-portals', methods=['POST'])
@login_required
def api_inst_bids_sync_portals():
    """Triggers a live refresh of Texas ESBD, SAM.gov, and Outlook portal scanners."""
    if not _has_bids_perm('edit'):
        return jsonify({'status': 'error', 'message': 'Access denied.'}), 403
    import subprocess
    import sys as _sys

    app_dir = current_app.root_path
    testing_mode = os.environ.get('SIGMA_TESTING_MODE') == '1'
    if testing_mode:
        db_url = current_app.config['DATABASE_URL']
        conn = get_db(db_url)
        try:
            from core.services.institutional_bid_intelligence import (
                archive_expired_institutional_bids,
            )
            archived = archive_expired_institutional_bids(conn)
            return jsonify({
                'status': 'success',
                'archived_expired': archived,
                'message': 'Portal sync dry check completed.',
            })
        finally:
            conn.close()

    results = {}
    commands = [
        ('texas_esbd', [_sys.executable, 'scripts/texas_esbd_sync.py', '--no-telegram']),
        ('sam_gov', [_sys.executable, 'scripts/sam_gov_sync.py', '--days', '60', '--no-telegram']),
        ('outlook_portals', [_sys.executable, 'scripts/outlook_portal_bid_monitor.py', '--days', '14', '--no-telegram']),
    ]
    for label, cmd in commands:
        try:
            proc = subprocess.run(
                cmd,
                cwd=app_dir,
                capture_output=True,
                text=True,
                timeout=120,
            )
            tail = (proc.stdout or proc.stderr or '').strip().splitlines()[-1:] or ['ok']
            results[label] = {
                'ok': proc.returncode == 0,
                'summary': tail[0][:180],
            }
        except Exception as exc:
            results[label] = {'ok': False, 'summary': str(exc)[:180]}

    return jsonify({
        'status': 'success',
        'results': results,
        'message': 'Live portal refresh completed.',
    })


@bids_bp.route('/api/v1/institutional-bids/<int:bid_id>/start-bidding', methods=['POST'])
@login_required
def api_inst_bid_start_bidding(bid_id):
    """Activates Start Bidding: moves to In Progress, creates checklist & Outlook holds."""
    if not _has_bids_perm('edit'):
        return jsonify({'status': 'error', 'message': 'Access denied.'}), 403
    payload = request.get_json(silent=True) or {}
    push_calendar = bool(payload.get('push_calendar', True))
    actor = getattr(current_user, 'full_name', None) or getattr(current_user, 'username', 'Executive')
    db_url = current_app.config['DATABASE_URL']
    conn = get_db(db_url)
    try:
        from core.services.institutional_bid_execution import start_bidding_workflow
        res = start_bidding_workflow(conn, bid_id, actor=actor, push_calendar=push_calendar)
        return jsonify({'status': 'success', **res})
    except ValueError as exc:
        return jsonify({'status': 'error', 'message': str(exc)}), 404
    except Exception as exc:
        conn.rollback()
        return jsonify({'status': 'error', 'message': str(exc)}), 500
    finally:
        conn.close()


@bids_bp.route('/api/v1/institutional-bids/<int:bid_id>/checklist', methods=['POST'])
@login_required
def api_inst_bid_checklist(bid_id):
    """Saves updated mandatory forms checklist state for an InstitutionalBid."""
    if not _has_bids_perm('edit'):
        return jsonify({'status': 'error', 'message': 'Access denied.'}), 403
    payload = request.get_json(silent=True) or {}
    items = payload.get('checklist')
    if not isinstance(items, list):
        return jsonify({'status': 'error', 'message': 'checklist list is required.'}), 400
    db_url = current_app.config['DATABASE_URL']
    conn = get_db(db_url)
    try:
        from core.services.institutional_bid_execution import update_bidding_checklist
        res = update_bidding_checklist(conn, bid_id, items)
        return jsonify({'status': 'success', **res})
    except ValueError as exc:
        return jsonify({'status': 'error', 'message': str(exc)}), 404
    except Exception as exc:
        conn.rollback()
        return jsonify({'status': 'error', 'message': str(exc)}), 500
    finally:
        conn.close()


@bids_bp.route('/api/v1/institutional-bids/<int:bid_id>/rfi-stage', methods=['POST'])
@login_required
def api_inst_bid_rfi_stage(bid_id):
    """Logs a buyer clarification question in BidRFIs and stages approval email in PendingOutbox."""
    if not _has_bids_perm('edit'):
        return jsonify({'status': 'error', 'message': 'Access denied.'}), 403
    payload = request.get_json(silent=True) or {}
    subject = str(payload.get('subject') or '').strip()
    question = str(payload.get('question') or '').strip()
    stage_outbox = bool(payload.get('stage_outbox', True))
    actor = getattr(current_user, 'full_name', None) or getattr(current_user, 'username', 'Executive')
    db_url = current_app.config['DATABASE_URL']
    conn = get_db(db_url)
    try:
        from core.services.institutional_bid_execution import stage_institutional_rfi
        res = stage_institutional_rfi(
            conn,
            bid_id,
            subject=subject,
            question=question,
            stage_outbox=stage_outbox,
            actor=actor,
        )
        return jsonify({'status': 'success', **res}), 201
    except ValueError as exc:
        return jsonify({'status': 'error', 'message': str(exc)}), 400
    except Exception as exc:
        conn.rollback()
        return jsonify({'status': 'error', 'message': str(exc)}), 500
    finally:
        conn.close()


@bids_bp.route('/api/v1/institutional-bids/<int:bid_id>/generate-package', methods=['POST'])
@login_required
def api_inst_bid_generate_package(bid_id):
    """Generates branded Proposal (.docx) & Pricing Workbook (.xlsx) into cloud BidDocuments."""
    if not _has_bids_perm('edit'):
        return jsonify({'status': 'error', 'message': 'Access denied.'}), 403
    actor = getattr(current_user, 'full_name', None) or getattr(current_user, 'username', 'Executive')
    db_url = current_app.config['DATABASE_URL']
    conn = get_db(db_url)
    try:
        from core.services.institutional_bid_execution import generate_bid_submission_package
        res = generate_bid_submission_package(conn, bid_id, actor=actor)
        return jsonify({'status': 'success', **res})
    except ValueError as exc:
        return jsonify({'status': 'error', 'message': str(exc)}), 404
    except Exception as exc:
        conn.rollback()
        return jsonify({'status': 'error', 'message': str(exc)}), 500
    finally:
        conn.close()


@bids_bp.route('/api/v1/institutional-bids/<int:bid_id>/pre-submit-check', methods=['GET'])
@login_required
def api_inst_bid_pre_submit_check(bid_id):
    """Evaluates Pre-Submit Safety Gate (addenda acknowledged, checklist progress, price set)."""
    if not _has_bids_perm('view'):
        return jsonify({'status': 'error', 'message': 'Access denied.'}), 403
    db_url = current_app.config['DATABASE_URL']
    conn = get_db(db_url)
    try:
        from core.services.institutional_bid_execution import evaluate_pre_submit_gate
        gate = evaluate_pre_submit_gate(conn, bid_id)
        return jsonify({'status': 'success', 'gate': gate})
    except ValueError as exc:
        return jsonify({'status': 'error', 'message': str(exc)}), 404
    except Exception as exc:
        return jsonify({'status': 'error', 'message': str(exc)}), 500
    finally:
        conn.close()


@bids_bp.route('/api/v1/institutional-bids/<int:bid_id>/submit', methods=['POST'])
@login_required
def api_inst_bid_submit(bid_id):
    """Enforces Pre-Submit Gate, vaults optional receipt file, and marks bid as Bid Submitted."""
    if not _has_bids_perm('edit'):
        return jsonify({'status': 'error', 'message': 'Access denied.'}), 403
    actor = getattr(current_user, 'full_name', None) or getattr(current_user, 'username', 'Executive')
    confirmation_ref = ''
    receipt_filename = ''
    receipt_bytes = None
    if request.content_type and 'multipart/form-data' in request.content_type:
        confirmation_ref = (request.form.get('confirmation_ref') or '').strip()
        up = request.files.get('receipt_file')
        if up and up.filename:
            receipt_filename = up.filename
            receipt_bytes = up.read()
    else:
        payload = request.get_json(silent=True) or {}
        confirmation_ref = str(payload.get('confirmation_ref') or '').strip()

    db_url = current_app.config['DATABASE_URL']
    conn = get_db(db_url)
    try:
        from core.services.institutional_bid_execution import mark_bid_submitted
        res = mark_bid_submitted(
            conn,
            bid_id,
            confirmation_ref=confirmation_ref,
            receipt_filename=receipt_filename,
            receipt_bytes=receipt_bytes,
            actor=actor,
        )
        if res.get('status') == 'blocked':
            return jsonify(res), 400
        log_security_event(
            event_category='FINANCIAL_INTEGRITY',
            event_action='INSTITUTIONAL_BID_SUBMITTED',
            severity='INFO',
            details={'bid_id': bid_id, 'confirmation_ref': confirmation_ref},
        )
        return jsonify(res)
    except ValueError as exc:
        return jsonify({'status': 'error', 'message': str(exc)}), 404
    except Exception as exc:
        conn.rollback()
        return jsonify({'status': 'error', 'message': str(exc)}), 500
    finally:
        conn.close()


@bids_bp.route('/api/v1/institutional-bids/<int:bid_id>/debrief-request', methods=['POST'])
@login_required
def api_inst_bid_debrief_request(bid_id):
    """Stages a Texas Public Information Act debrief request in PendingOutbox for CEO approval."""
    if not _has_bids_perm('edit'):
        return jsonify({'status': 'error', 'message': 'Access denied.'}), 403
    actor = getattr(current_user, 'full_name', None) or getattr(current_user, 'username', 'Executive')
    db_url = current_app.config['DATABASE_URL']
    conn = get_db(db_url)
    try:
        from core.services.institutional_bid_execution import stage_open_records_debrief
        res = stage_open_records_debrief(conn, bid_id, actor=actor)
        return jsonify(res), 201
    except ValueError as exc:
        return jsonify({'status': 'error', 'message': str(exc)}), 404
    except Exception as exc:
        conn.rollback()
        return jsonify({'status': 'error', 'message': str(exc)}), 500
    finally:
        conn.close()


@bids_bp.route('/api/v1/bids/download-file', methods=['GET'])
@login_required
def api_bid_download_file():
    """Securely streams quote files, bid sheets, dossiers, or plans from local disk or PostgreSQL BidDocuments BYTEA vault (BUG-197)."""
    if not _has_bids_perm('view'):
        abort(403, "Access denied")
    file_path = request.args.get('path', '').strip()
    if not file_path:
        abort(400, "Missing path parameter")
    if '..' in file_path.replace('\\', '/').split('/'):
        abort(404, "File not found or access restricted")

    clean_path = file_path.replace('\\', '/')
    for pfx in ['/home/humbertoed/gemini_projects/', '/app/', '/home/humbertoed/gemini_projects', '/app']:
        if clean_path.startswith(pfx):
            clean_path = clean_path[len(pfx):]
            break
    clean_path = clean_path.lstrip('/')
    base_app_dir = current_app.root_path  # /app in Docker container
    target_abs = os.path.normpath(os.path.join(base_app_dir, clean_path))

    allowed_base = os.path.normpath(os.path.join(base_app_dir, 'HWB-COMPANY'))
    alt_allowed_base = os.path.normpath(os.path.join(base_app_dir, '../../../HWB-COMPANY'))
    qms_static_base = os.path.normpath(os.path.join(base_app_dir, 'static', 'qms'))
    basename = os.path.basename(clean_path)

    target_is_valid = False
    if target_abs.startswith(allowed_base) and os.path.isfile(target_abs):
        target_is_valid = True
    else:
        alt_target = os.path.normpath(os.path.join(base_app_dir, '../../..', clean_path))
        if alt_target.startswith(alt_allowed_base) and os.path.isfile(alt_target):
            target_abs = alt_target
            target_is_valid = True
        elif clean_path.startswith('HWB-COMPANY/HWB-QMS/') and basename:
            qms_candidate = os.path.normpath(os.path.join(qms_static_base, basename))
            if qms_candidate.startswith(qms_static_base) and os.path.isfile(qms_candidate):
                target_abs = qms_candidate
                target_is_valid = True

    if target_is_valid and not os.path.isdir(target_abs):
        directory = os.path.dirname(target_abs)
        filename = os.path.basename(target_abs)
        return send_from_directory(directory, filename, as_attachment=('download' in request.args))

    # Cloud-safe fallback: stream directly from PostgreSQL "BidDocuments" BYTEA (Azure has no local HWB-COMPANY mount)
    if basename and (clean_path.startswith('HWB-COMPANY/') or clean_path.startswith('pg-vault://') or clean_path.startswith('tmp/')):
        db_url = current_app.config.get('DATABASE_URL')
        if db_url:
            raw_bid_id = (request.args.get('bid_id') or '').strip()
            bid_id_val = int(raw_bid_id) if raw_bid_id.isdigit() else None
            conn = get_db(db_url)
            try:
                with conn.cursor() as cur:
                    row = None
                    if bid_id_val is not None:
                        cur.execute(
                            '''
                            SELECT document_name, mime_type, file_bytes
                            FROM "BidDocuments"
                            WHERE file_bytes IS NOT NULL
                              AND (institutional_bid_id = %s OR construction_bid_id = %s)
                              AND (
                                  LOWER(TRIM(COALESCE(file_path, ''))) = LOWER(%s)
                                  OR LOWER(TRIM(COALESCE(file_path, ''))) LIKE LOWER(%s)
                                  OR LOWER(TRIM(COALESCE(document_name, ''))) = LOWER(%s)
                              )
                            ORDER BY
                                CASE WHEN LOWER(TRIM(COALESCE(file_path, ''))) = LOWER(%s) THEN 0 ELSE 1 END,
                                id DESC
                            LIMIT 1;
                            ''',
                            (bid_id_val, bid_id_val, file_path, f'%/{basename}', basename, file_path),
                        )
                        row = cur.fetchone()
                    if not row:
                        cur.execute(
                            '''
                            SELECT document_name, mime_type, file_bytes
                            FROM "BidDocuments"
                            WHERE file_bytes IS NOT NULL
                              AND (
                                  LOWER(TRIM(COALESCE(file_path, ''))) = LOWER(%s)
                                  OR LOWER(TRIM(COALESCE(file_path, ''))) = LOWER(%s)
                                  OR LOWER(TRIM(COALESCE(file_path, ''))) LIKE LOWER(%s)
                                  OR LOWER(TRIM(COALESCE(document_name, ''))) = LOWER(%s)
                              )
                            ORDER BY
                                CASE
                                    WHEN LOWER(TRIM(COALESCE(file_path, ''))) = LOWER(%s) THEN 0
                                    WHEN LOWER(TRIM(COALESCE(file_path, ''))) = LOWER(%s) THEN 1
                                    ELSE 2
                                END,
                                id DESC
                            LIMIT 1;
                            ''',
                            (file_path, clean_path, f'%/{basename}', basename, file_path, clean_path),
                        )
                        row = cur.fetchone()
                if row:
                    from flask import send_file
                    import io as _io
                    import mimetypes as _mimetypes

                    if isinstance(row, dict):
                        doc_name = row.get('document_name') or basename
                        mime_type = row.get('mime_type')
                        file_bytes = row.get('file_bytes')
                    else:
                        doc_name, mime_type, file_bytes = row
                    resolved_mime = mime_type or _mimetypes.guess_type(doc_name or basename)[0] or 'application/octet-stream'
                    return send_file(
                        _io.BytesIO(bytes(file_bytes)),
                        mimetype=resolved_mime,
                        as_attachment=('download' in request.args),
                        download_name=doc_name or basename,
                    )
            finally:
                if conn:
                    conn.close()

    abort(404, "File not found or access restricted")


@bids_bp.route('/api/v1/bids/<int:bid_id>/commit-estimate', methods=['POST'])
@login_required
def api_bid_commit_estimate(bid_id):
    """Commits recalculated takeoff values, square footage, and pricing to ConstructionBids."""
    if not _has_bids_perm('edit'):
        return jsonify({'status': 'error', 'message': 'Access denied: You do not have permission to commit bid estimates.'}), 403
    payload = request.get_json() or {}
    cleanable_sqft = float(payload.get('cleanable_sqft', 0))
    estimated_value = float(payload.get('estimated_value', 0))
    scope_phase = payload.get('scope_phase', '').strip()
    status = payload.get('status', 'Takeoff Completed')
    notes = payload.get('notes', '')

    db_url = current_app.config['DATABASE_URL']
    conn = get_db(db_url)
    try:
        with conn.cursor() as cur:
            if not _verify_bid_ownership(cur, bid_id):
                return jsonify({'status': 'error', 'message': 'Access denied: Bid is not assigned to your profile.'}), 403
            cur.execute('''
                UPDATE "ConstructionBids"
                SET cleanable_sqft = %s,
                    estimated_value = %s,
                    scope_phase = COALESCE(NULLIF(%s, ''), scope_phase),
                    status = %s,
                    notes = COALESCE(NULLIF(%s, ''), notes),
                    updated_at = NOW()
                WHERE id = %s;
            ''', (cleanable_sqft, estimated_value, scope_phase, status, notes, bid_id))
            conn.commit()
        
        log_security_event(
            event_category='FINANCIAL_INTEGRITY',
            event_action='TAKEOFF_COMMITTED',
            severity='INFO',
            details={
                'bid_id': bid_id,
                'cleanable_sqft': cleanable_sqft,
                'estimated_value': estimated_value,
                'scope_phase': scope_phase,
                'status': status
            }
        )
        return jsonify({'status': 'success', 'message': f'Bid #{bid_id} updated successfully.'})
    except Exception as e:
        conn.rollback()
        return jsonify({'status': 'error', 'message': str(e)}), 500
    finally:
        conn.close()



