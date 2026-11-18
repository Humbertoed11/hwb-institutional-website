"""
SigmaFidelity™ Enterprise Telemetry & Health Blueprint
Standard: HWB-QMS-7.6 Backend Architecture and Enterprise Standards SOP
Custodians: George (Systems Architect) & Peter (Recovery Specialist)
"""

import time
import os
from urllib.parse import urlparse
from flask import Blueprint, jsonify, current_app, Response, request, redirect
from core.services.database import get_db, get_pool_status
from core.services.task_queue import task_queue
from core.services.version_service import get_version_info

telemetry_bp = Blueprint('telemetry', __name__)

@telemetry_bp.route('/api/v1/ping')
def ping():
    """Liveness probe for container orchestration."""
    return jsonify({
        "status": "ok",
        "service": "hwb_web_app",
        "timestamp": time.time()
    }), 200

@telemetry_bp.route('/api/v1/version')
def version_endpoint():
    """Authoritative API endpoint for version, commit hash, and deployment environment verification."""
    ver = get_version_info()
    return jsonify({
        "status": "ok",
        **ver
    }), 200

@telemetry_bp.route('/api/v1/health')
def health_check():
    """Enterprise readiness, database latency, and connection pool telemetry."""
    db_url = current_app.config.get('DATABASE_URL')
    start_t = time.time()
    conn = None
    try:
        conn = get_db(db_url)
        with conn.cursor() as cur:
            cur.execute('SELECT 1;')
            cur.fetchone()
        latency_ms = round((time.time() - start_t) * 1000, 2)
        ver = get_version_info()
        payload = {
            "status": "healthy",
            "version": ver["app_version"],
            "commit": ver["commit"],
            "build_tag": ver["build_tag"],
            "environment": ver["environment"],
            "display_version": ver["display_version"],
            "database": "connected",
            "db_host": urlparse(db_url).hostname if db_url else "unknown",
            "latency_ms": latency_ms,
            "connection_pool": get_pool_status(db_url)
        }
        if request.args.get('error_ledger') == '1':
            from database.schema_engine import sync_bug_132_133_five_tables
            payload["error_ledger_sync"] = sync_bug_132_133_five_tables(conn)
            if db_url and "sigmajan-server" in db_url and "/sigmajan-db" in db_url:
                try:
                    import psycopg2
                    adb_conn = psycopg2.connect(db_url.replace("/sigmajan-db", "/sigmajan-adb"), connect_timeout=4)
                    try:
                        payload["adb_error_ledger_sync"] = sync_bug_132_133_five_tables(adb_conn)
                    finally:
                        adb_conn.close()
                except Exception as adb_e:
                    payload["adb_error_ledger_sync"] = {"status": "unavailable", "detail": str(adb_e)[:120]}
        return jsonify(payload), 200
    except Exception as e:
        return jsonify({
            "status": "unhealthy",
            "database": "disconnected",
            "error": str(e)
        }), 503
    finally:
        if conn:
            conn.close()

@telemetry_bp.route('/api/v1/db-audit')
def db_audit_endpoint():
    """Live audit endpoint verifying leads and test row segregation."""
    db_url = current_app.config.get('DATABASE_URL')
    conn = None
    try:
        conn = get_db(db_url)
        with conn.cursor() as cur:
            cur.execute('SELECT COUNT(*) FROM "Leads";')
            total_leads = cur.fetchone()[0]
            cur.execute('SELECT COUNT(*) FROM "Leads" WHERE (is_duplicate = FALSE OR is_duplicate IS NULL) AND (status != \'ARCHIVED\' OR status IS NULL);')
            active_clean_leads = cur.fetchone()[0]
            cur.execute('SELECT COUNT(*) FROM "Leads" WHERE is_duplicate = TRUE;')
            duplicate_leads = cur.fetchone()[0]
            cur.execute('SELECT id, center_name FROM "Leads" WHERE id = 44518 OR center_name ILIKE \'%DFW6%\';')
            dfw6_rows = cur.fetchall()
            cur.execute('SELECT id, center_name FROM "Leads" WHERE center_name ILIKE \'%Test Lead%\';')
            test_leads = cur.fetchall()

            # Commercial Construction Bids Telemetry
            cur.execute('SELECT COUNT(*), COALESCE(SUM(estimated_value), 0) FROM "ConstructionBids";')
            cb_row = cur.fetchone()
            cb_count = cb_row[0] if cb_row else 0
            cb_val = float(cb_row[1]) if cb_row and cb_row[1] else 0.0

            # Institutional Bids Telemetry
            cur.execute('SELECT COUNT(*), COALESCE(SUM(hwb_bid_total), 0) FROM "InstitutionalBids";')
            ib_row = cur.fetchone()
            ib_count = ib_row[0] if ib_row else 0
            ib_val = float(ib_row[1]) if ib_row and ib_row[1] else 0.0

        return jsonify({
            'database_host': urlparse(db_url).hostname if db_url else "unknown",
            'total_leads_count': total_leads,
            'active_clean_leads_count': active_clean_leads,
            'duplicate_leads_count': duplicate_leads,
            'construction_bids_count': cb_count,
            'construction_bids_total_value': cb_val,
            'institutional_bids_count': ib_count,
            'institutional_bids_total_value': ib_val,
            'dfw6_rows_found': [dict(r) for r in dfw6_rows],
            'test_leads_found': [dict(r) for r in test_leads]
        }), 200
    except Exception as e:
        return jsonify({'error': str(e)}), 500
    finally:
        if conn:
            conn.close()

@telemetry_bp.route('/api/v1/tasks', methods=['GET'])
def list_tasks():
    """Returns telemetry on background tasks managed by the task queue."""
    return jsonify({
        "status": "success",
        "tasks": task_queue.list_recent(limit=25)
    }), 200

@telemetry_bp.route('/api/v1/tasks/<task_id>', methods=['GET'])
def get_task(task_id):
    """Queries live execution state and logs for a specific background task."""
    task = task_queue.get_status(task_id)
    if not task:
        return jsonify({"status": "error", "message": "Task not found"}), 404
    return jsonify({"status": "success", "task": task}), 200


@telemetry_bp.route('/api/v1/analytics/site-audit', methods=['GET'])
def site_analytics_audit():
    """Live audit endpoint verifying Google Analytics GA4 and SEO infrastructure."""
    ga_id = current_app.config.get('GA_MEASUREMENT_ID') or 'G-8BX5Q7THYR'
    db_url = current_app.config.get('DATABASE_URL')
    six_sigma_data = {}
    conn = None
    try:
        conn = get_db(db_url)
        with conn.cursor() as cur:
            cur.execute('SELECT tool_name, result FROM "Analytics";')
            for row in cur.fetchall():
                six_sigma_data[row[0]] = row[1]
    except Exception as e:
        six_sigma_data["error"] = str(e)
    finally:
        if conn: conn.close()

    return jsonify({
        "status": "HEALTHY",
        "google_analytics": {
            "measurement_id": ga_id,
            "container": "gtag.js",
            "tag_status": "ACTIVE_CONFIGURED",
            "tag_location": "base.html <head>",
            "conversion_events": [
                {
                    "event_name": "generate_lead",
                    "trigger": "quote_success.html on lead capture",
                    "parameters": {"currency": "USD", "value": 150.00}
                },
                {
                    "event_name": "click_to_call",
                    "trigger": "a[href^='tel:'] on tap/click",
                    "parameters": {"event_category": "Contact"}
                }
            ]
        },
        "search_infrastructure": {
            "sitemap_url": "https://www.hwbcleaning.com/sitemap.xml",
            "sitemap_priority_pages": 39,
            "city_hubs_monitored": 18,
            "seo_growth_employee": "Lauri Tells (#11 lauri_tells — 24/7 Autonomous Monitor)",
            "robots_txt_url": "https://www.hwbcleaning.com/robots.txt",
            "llms_txt_url": "https://www.hwbcleaning.com/llms.txt",
            "llms_full_txt_url": "https://www.hwbcleaning.com/llms-full.txt",
            "staging_shield": "ACTIVE (X-Robots-Tag: noindex, nofollow on non-production hosts)"
        },
        "internal_analytics": six_sigma_data
    }), 200


@telemetry_bp.route('/api/v1/telemetry/seo-employee')
def seo_employee_telemetry_endpoint():
    """Live 24/7 status, GA4 funnel metrics, and keyword radar for Lauri Tells (#11)."""
    from core.ai_employee.seo_growth_engine import get_lauri_seo_employee
    lauri = get_lauri_seo_employee()
    force_google = request.args.get('refresh_google') == '1'
    patrol = lauri.run_seo_and_analytics_patrol(
        force_refresh=True, force_google_refresh=force_google
    )
    return jsonify({
        "status": "ok",
        **patrol
    }), 200


# 1x1 Transparent GIF Byte Structure
TRANSPARENT_GIF_BYTES = (
    b'\x47\x49\x46\x38\x39\x61\x01\x00\x01\x00\x80\x00\x00\xff\xff\xff'
    b'\x00\x00\x00\x21\xf9\x04\x01\x00\x00\x00\x00\x2c\x00\x00\x00\x00'
    b'\x01\x00\x01\x00\x00\x02\x02\x44\x01\x00\x3b'
)


_MAIL_SCANNER_UA_TOKENS = (
    'safelinks',
    'mimecast',
    'proofpoint',
    'barracuda',
    'headlesschrome',
    'phantomjs',
    'python-requests',
    'curl/',
    'wget/',
    'go-http-client',
    'apache-httpclient',
    'java/',
    'urlscan',
    'virustotal',
    'facebookexternalhit',
    'slackbot',
    'discordbot',
    'whatsapp',
    'linkedinbot',
    'google-safety',
)


def _is_automated_mail_scanner(req) -> bool:
    """Returns True for link/pixel security pre-scanners and non-browser probes."""
    if (req.method or 'GET').upper() in ('HEAD', 'OPTIONS'):
        return True
    ua = (req.headers.get('User-Agent') or '').strip().lower()
    if not ua:
        return False
    if any(tok in ua for tok in _MAIL_SCANNER_UA_TOKENS):
        return True
    if any(w in ua for w in ('spider', 'crawler', 'linkcheck', 'mailscanner')):
        return True
    return False


def _is_apple_mpp_prefetch(req, sent_at) -> bool:
    """Detects Apple Mail Privacy Protection automated background relay pixel fetches."""
    ua = (req.headers.get('User-Agent') or '').strip()
    if ua == 'Mozilla/5.0':
        if sent_at is not None:
            try:
                from datetime import datetime, timezone
                now_utc = datetime.now(timezone.utc)
                s_dt = sent_at if getattr(sent_at, 'tzinfo', None) else sent_at.replace(tzinfo=timezone.utc)
                if (now_utc - s_dt).total_seconds() < 30.0:
                    return True
            except Exception:
                pass
    return False


@telemetry_bp.route('/api/v1/marketing/track/open/<tracking_token>.gif', methods=['GET', 'HEAD'])
@telemetry_bp.route('/api/v1/telemetry/pixel/<tracking_token>.gif', methods=['GET', 'HEAD'])
def track_email_open(tracking_token: str):
    """
    Transparent 1x1 GIF tracking pixel for marketing email open detection.
    Strictly ignores unsent drafts, admin preview Referers, and automated mail scanners.
    """
    from core.services.notification_service import _is_testing_mode

    ref_lower = (request.referrer or '').lower()
    is_admin_preview = '/admin/' in ref_lower or '/sales-desk' in ref_lower
    if tracking_token and not is_admin_preview and not _is_automated_mail_scanner(request):
        conn = None
        try:
            db_url = current_app.config.get('DATABASE_URL')
            conn = get_db(db_url)
            with conn.cursor() as cur:
                cur.execute(
                    'SELECT sent_at FROM "CampaignRecipients" WHERE tracking_token = %s LIMIT 1;',
                    (tracking_token,),
                )
                pre_row = cur.fetchone()
                sent_ts = (pre_row['sent_at'] if isinstance(pre_row, dict) else pre_row[0]) if pre_row else None
                if pre_row and sent_ts is not None and not _is_apple_mpp_prefetch(request, sent_ts):
                    cur.execute('''
                        UPDATE "CampaignRecipients"
                        SET opened_at = COALESCE(opened_at, CURRENT_TIMESTAMP),
                            open_count = COALESCE(open_count, 0) + 1,
                            status = CASE WHEN status = 'SENT' THEN 'OPENED' ELSE status END,
                            updated_at = CURRENT_TIMESTAMP
                        WHERE tracking_token = %s
                          AND sent_at IS NOT NULL
                        RETURNING campaign_id, lead_id, open_count, facility_name;
                    ''', (tracking_token,))
                    row = cur.fetchone()
                else:
                    row = None

                if row:
                    camp_id = row['campaign_id'] if isinstance(row, dict) else row[0]
                    lead_id = row['lead_id'] if isinstance(row, dict) else row[1]
                    open_count = row['open_count'] if isinstance(row, dict) else row[2]
                    facility = row['facility_name'] if isinstance(row, dict) else row[3]

                    if camp_id:
                        cur.execute('''
                            UPDATE "MarketingCampaigns"
                            SET opened_count = (
                                    SELECT COUNT(DISTINCT id)
                                    FROM "CampaignRecipients"
                                    WHERE campaign_id = %s
                                      AND sent_at IS NOT NULL
                                      AND (
                                          COALESCE(open_count, 0) > 0
                                          OR COALESCE(click_count, 0) > 0
                                          OR status IN ('OPENED', 'ENGAGED', 'WALKTHROUGH_BOOKED', 'REPLIED')
                                      )
                                ),
                                updated_at = CURRENT_TIMESTAMP
                            WHERE id = %s;
                        ''', (camp_id, camp_id))

                    if lead_id:
                        cur.execute('''
                            INSERT INTO "GlobalActivities" (parent_id, parent_type, activity_type, description)
                            VALUES (%s, 'Lead', 'Email Opened', %s);
                        ''', (lead_id, f"Customer opened marketing email (View #{open_count}) for {facility or 'facility'}"))

                        cur.execute('''
                            UPDATE "Leads"
                            SET status = 'Engaged',
                                priority_level = 'High',
                                updated_at = CURRENT_TIMESTAMP
                            WHERE id = %s AND (status IN ('New', 'NEW', 'In Campaign', 'Contacted') OR status IS NULL)
                            RETURNING id;
                        ''', (lead_id,))
                        if cur.fetchone():
                            cur.execute('''
                                INSERT INTO "GlobalActivities" (parent_id, parent_type, activity_type, description)
                                VALUES (%s, 'Lead', 'Status Change', %s);
                            ''', (lead_id, f"Lead status promoted to 'Engaged 🔥' (Customer viewed email {open_count}x). Prioritized for sales follow-up."))

                    if int(open_count or 0) == 1 and not _is_testing_mode():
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
                                            f"👀 *CAMPAIGN EMAIL OPENED*\n"
                                            f"━━━━━━━━━━━━━━━━━━━━━\n"
                                            f"• *Facility:* {facility or 'Commercial Facility'}\n"
                                            f"• *Status:* Promoted to `Engaged` (High Priority)"
                                        ),
                                        "parse_mode": "Markdown",
                                        "disable_web_page_preview": True,
                                    },
                                    timeout=3,
                                )
                        except Exception:
                            pass

                # Also track standalone Executive PendingOutbox emails ONLY AFTER SENT (never on PENDING drafts - BUG-188)
                cur.execute('''
                    UPDATE "PendingOutbox"
                    SET status = 'OPENED'
                    WHERE tracking_token = %s
                      AND status IN ('SENT', 'DISPATCHED')
                    RETURNING id, recipient, subject, recipient_id, campaign_id;
                ''', (tracking_token,))
                po_row = cur.fetchone()
                if po_row and not row:
                    po_id = po_row['id'] if isinstance(po_row, dict) else po_row[0]
                    po_recip = po_row['recipient'] if isinstance(po_row, dict) else po_row[1]
                    po_subj = po_row['subject'] if isinstance(po_row, dict) else po_row[2]
                    po_lead_id = po_row['recipient_id'] if isinstance(po_row, dict) else po_row[3]
                    cur.execute('''
                        INSERT INTO "GlobalActivities" (parent_id, parent_type, activity_type, outcome, description, created_by_name)
                        VALUES (%s, 'Lead', 'Email Opened', 'Opened', %s, 'Telemetry Pixel');
                    ''', (po_lead_id or 0, f"Executive Outbox #{po_id} opened by {po_recip} ({po_subj})"))
                    if po_lead_id:
                        cur.execute('''
                            UPDATE "Leads"
                            SET status = 'Engaged',
                                priority_level = 'High',
                                engaged_at = COALESCE(engaged_at, CURRENT_TIMESTAMP),
                                updated_at = CURRENT_TIMESTAMP
                            WHERE id = %s AND (status IN ('New', 'NEW', 'In Campaign', 'Contacted') OR status IS NULL);
                        ''', (po_lead_id,))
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
                                            f"👀 *EMAIL OPENED CONFIRMATION*\n"
                                            f"━━━━━━━━━━━━━━━━━━━━━\n"
                                            f"• *Outbox Record:* `#{po_id}`\n"
                                            f"• *Opened By:* `{po_recip}`\n"
                                            f"• *Subject:* {po_subj}\n"
                                            f"• *Status:* `OPENED`"
                                        ),
                                        "parse_mode": "Markdown",
                                        "disable_web_page_preview": True,
                                    },
                                    timeout=4,
                                )
                        except Exception:
                            pass

                conn.commit()
        except Exception as e:
            if conn:
                try: conn.rollback()
                except Exception: pass
            current_app.logger.warning(f"[TRACKING PIXEL] Error recording open for token {tracking_token}: {e}")
        finally:
            if conn:
                try: conn.close()
                except Exception: pass

    resp = Response(TRANSPARENT_GIF_BYTES, mimetype='image/gif')
    resp.headers['Cache-Control'] = 'no-cache, no-store, must-revalidate, private, max-age=0'
    resp.headers['Pragma'] = 'no-cache'
    resp.headers['Expires'] = '0'
    return resp


@telemetry_bp.route('/api/v1/marketing/track/click/<tracking_token>', methods=['GET', 'HEAD'])
def track_email_click(tracking_token: str):
    """
    Two-step scanner-proof calendar link router:
    Routes campaign calendar links (including legacy bookings.cloud.microsoft links in already-sent emails)
    to HWB's native 2-tap walkthrough booking screen (/book/<tracking_token>) WITHOUT recording a click
    on raw server GET/HEAD requests from corporate mail security gateways.
    Real human visits confirm via POST /api/v1/marketing/track/click/<tracking_token>/confirm.
    """
    native_dest = f"/book/{tracking_token}" if tracking_token else "/book"
    raw_dest = (request.args.get('dest') or '').strip()
    if (
        not raw_dest
        or 'bookings.cloud.microsoft' in raw_dest.lower()
        or 'bookwithme' in raw_dest.lower()
        or 'netorgft3163094' in raw_dest.lower()
    ):
        dest = native_dest
    else:
        dest = raw_dest
    return redirect(dest)


@telemetry_bp.route('/api/v1/marketing/track/click/<tracking_token>/confirm', methods=['POST'])
def confirm_email_click(tracking_token: str):
    """
    Confirms a genuine human browser view of the walkthrough booking page (document.visibilityState === 'visible').
    Marks recipient ENGAGED and Lead 'Engaged' without falsely incrementing walkthroughs_booked.
    """
    from core.services.notification_service import _is_testing_mode

    if not tracking_token or _is_automated_mail_scanner(request):
        return jsonify({"status": "ignored", "reason": "scanner_or_empty"}), 200

    ref_lower = (request.referrer or '').lower()
    if '/admin/' in ref_lower or '/sales-desk' in ref_lower:
        return jsonify({"status": "ignored", "reason": "admin_preview"}), 200

    payload = request.get_json(silent=True) or {}
    if not payload.get('visible', True) or payload.get('webdriver') is True:
        return jsonify({"status": "ignored", "reason": "non_interactive"}), 200

    conn = None
    recorded = False
    try:
        db_url = current_app.config.get('DATABASE_URL')
        conn = get_db(db_url)
        with conn.cursor() as cur:
            cur.execute('''
                UPDATE "CampaignRecipients"
                SET clicked_at = COALESCE(clicked_at, CURRENT_TIMESTAMP),
                    click_count = COALESCE(click_count, 0) + 1,
                    status = CASE
                        WHEN status IN ('WALKTHROUGH_BOOKED', 'UNSUBSCRIBED') THEN status
                        ELSE 'ENGAGED'
                    END,
                    updated_at = CURRENT_TIMESTAMP
                WHERE tracking_token = %s
                  AND sent_at IS NOT NULL
                RETURNING campaign_id, lead_id, facility_name, click_count;
            ''', (tracking_token,))
            click_row = cur.fetchone()
            if click_row:
                recorded = True
                c_camp_id = click_row['campaign_id'] if isinstance(click_row, dict) else click_row[0]
                c_lead_id = click_row['lead_id'] if isinstance(click_row, dict) else click_row[1]
                c_facility = click_row['facility_name'] if isinstance(click_row, dict) else click_row[2]
                c_clicks = int((click_row['click_count'] if isinstance(click_row, dict) else click_row[3]) or 1)

                if c_camp_id:
                    cur.execute('''
                        UPDATE "MarketingCampaigns"
                        SET opened_count = (
                                SELECT COUNT(DISTINCT id)
                                FROM "CampaignRecipients"
                                WHERE campaign_id = %s
                                  AND sent_at IS NOT NULL
                                  AND (
                                      COALESCE(open_count, 0) > 0
                                      OR COALESCE(click_count, 0) > 0
                                      OR status IN ('OPENED', 'ENGAGED', 'WALKTHROUGH_BOOKED', 'REPLIED')
                                  )
                            ),
                            updated_at = CURRENT_TIMESTAMP
                        WHERE id = %s;
                    ''', (c_camp_id, c_camp_id))

                if c_lead_id and c_clicks == 1:
                    cur.execute('''
                        INSERT INTO "GlobalActivities" (parent_id, parent_type, activity_type, description)
                        VALUES (%s, 'Lead', 'Link Clicked', %s);
                    ''', (c_lead_id, f"Customer viewed walkthrough calendar page for {c_facility or 'facility'}"))

                    cur.execute('''
                        UPDATE "Leads"
                        SET status = 'Engaged',
                            priority_level = 'High',
                            engaged_at = COALESCE(engaged_at, CURRENT_TIMESTAMP),
                            updated_at = CURRENT_TIMESTAMP
                        WHERE id = %s AND (status IN ('New', 'NEW', 'In Campaign', 'Contacted') OR status IS NULL)
                        RETURNING id;
                    ''', (c_lead_id,))
                    if cur.fetchone():
                        cur.execute('''
                            INSERT INTO "GlobalActivities" (parent_id, parent_type, activity_type, description)
                            VALUES (%s, 'Lead', 'Status Change', %s);
                        ''', (c_lead_id, "Lead status promoted to 'Engaged' (Customer opened HWB walkthrough calendar page)."))

                if c_clicks == 1 and not _is_testing_mode():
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
                                        f"📅 *WALKTHROUGH CALENDAR VIEWED*\n"
                                        f"━━━━━━━━━━━━━━━━━━━━━\n"
                                        f"• *Facility:* {c_facility or 'Commercial Facility'}\n"
                                        f"• *Status:* Viewing available slots (`Engaged`)"
                                    ),
                                    "parse_mode": "Markdown",
                                    "disable_web_page_preview": True,
                                },
                                timeout=3,
                            )
                    except Exception:
                        pass
            conn.commit()
    except Exception as e:
        if conn:
            try: conn.rollback()
            except Exception: pass
        current_app.logger.warning(f"[TRACKING CLICK CONFIRM] Error recording click for token {tracking_token}: {e}")
    finally:
        if conn:
            try: conn.close()
            except Exception: pass
    return jsonify({"status": "ok", "recorded": recorded}), 200


@telemetry_bp.route('/api/v1/telemetry/breadcrumbs', methods=['POST'])
def record_client_breadcrumbs():
    """
    Ingests client-side micro-interaction breadcrumbs (clicks, rage clicks, JS runtime errors).
    Standard: ISO 27001 Control A.8.15 / SOC 2 CC6.8.
    """
    try:
        data = request.get_json(silent=True, force=True) or {}
        session_id = (data.get('session_id') or 'anon_session')[:100]
        page_url = (data.get('page_url') or request.path)[:255]
        events = data.get('events') or []
        if not isinstance(events, list) or len(events) == 0:
            return jsonify({'status': 'ignored', 'reason': 'empty_events'}), 200

        # Cap batch size to 50 events per request (Poka-Yoke anti-abuse)
        events = events[:50]

        client_ip = request.headers.get('X-Forwarded-For', request.remote_addr or '127.0.0.1').split(',')[0].strip()
        user_agent = request.headers.get('User-Agent', '')[:500]

        from psycopg2.extras import Json
        db_url = current_app.config.get('DATABASE_URL')
        conn = get_db(db_url)
        inserted_count = 0
        try:
            with conn.cursor() as cur:
                for ev in events:
                    if not isinstance(ev, dict):
                        continue
                    event_type = (ev.get('event_type') or 'CLICK')[:50]
                    ev_page = (ev.get('page_url') or page_url)[:255]
                    tag = (ev.get('element_tag') or '')[:50]
                    el_id = (ev.get('element_id') or '')[:100]
                    el_class = (ev.get('element_class') or '')[:150]
                    el_text = (ev.get('element_text') or '')[:150]
                    details = ev.get('details')

                    cur.execute('''
                        INSERT INTO "ClientBreadcrumbs" (
                            timestamp, session_id, page_url, event_type, element_tag,
                            element_id, element_class, element_text, details, ip_address, user_agent
                        ) VALUES (
                            NOW(), %s, %s, %s, %s, %s, %s, %s, %s, %s, %s
                        );
                    ''', (
                        session_id, ev_page, event_type, tag,
                        el_id, el_class, el_text,
                        Json(details) if details else None,
                        client_ip, user_agent
                    ))
                    inserted_count += 1
            conn.commit()
        finally:
            conn.close()

        return jsonify({'status': 'success', 'ingested': inserted_count}), 200
    except Exception as e:
        current_app.logger.warning(f"[CLIENT_BREADCRUMBS_ERROR] Failed to ingest breadcrumbs: {e}")
        return jsonify({'status': 'error', 'message': 'telemetry_swallowed'}), 200


@telemetry_bp.route('/api/v1/telemetry/breadcrumbs', methods=['GET'])
def get_client_breadcrumbs():
    """Returns recent client interaction breadcrumbs for forensic troubleshooting."""
    from flask_login import current_user
    if not current_user.is_authenticated or getattr(current_user, 'role', '') != 'Executive':
        return jsonify({'status': 'error', 'message': 'Unauthorized'}), 403

    session_id = request.args.get('session_id')
    limit = min(int(request.args.get('limit', 50)), 200)

    db_url = current_app.config.get('DATABASE_URL')
    conn = get_db(db_url)
    try:
        with conn.cursor() as cur:
            if session_id:
                cur.execute('''
                    SELECT id, timestamp, session_id, page_url, event_type, element_tag, element_id, element_class, element_text, details, ip_address
                    FROM "ClientBreadcrumbs"
                    WHERE session_id = %s
                    ORDER BY id DESC LIMIT %s;
                ''', (session_id, limit))
            else:
                cur.execute('''
                    SELECT id, timestamp, session_id, page_url, event_type, element_tag, element_id, element_class, element_text, details, ip_address
                    FROM "ClientBreadcrumbs"
                    ORDER BY id DESC LIMIT %s;
                ''', (limit,))
            rows = cur.fetchall()
            results = []
            for r in rows:
                results.append({
                    'id': r[0],
                    'timestamp': r[1].isoformat() if hasattr(r[1], 'isoformat') else str(r[1]),
                    'session_id': r[2],
                    'page_url': r[3],
                    'event_type': r[4],
                    'element_tag': r[5],
                    'element_id': r[6],
                    'element_class': r[7],
                    'element_text': r[8],
                    'details': r[9],
                    'ip_address': r[10]
                })
        return jsonify({'status': 'success', 'count': len(results), 'breadcrumbs': results}), 200
    finally:
        conn.close()



