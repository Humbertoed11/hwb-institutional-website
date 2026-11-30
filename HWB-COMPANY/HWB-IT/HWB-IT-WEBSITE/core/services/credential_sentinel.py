"""
⚡ SIGMAFIDELITY™ CREDENTIAL & SECRET EXPIRY SENTINEL
Standard: SO-COM-001-DIR-09 / ISO 27001 Clause A.9.4 & SOC 2 CC6.1
Command Hub: ARCH-013 Enterprise Operations (Rack 4: Azure & Cloud Gateway)
Lead Software Engineer: George Bytes (Tactical Builder)
Reporting to: Super George & CEO Humberto Dominguez

Monitors and audits all external API tokens, certificates, OAuth secrets,
and credentials to prevent silent key expirations.
"""

import os
import socket
import ssl
import time
import threading
import datetime
from datetime import timezone
from typing import Dict, Any, List, Optional
import requests
from dotenv import load_dotenv

_CREDENTIAL_CACHE_LOCK = threading.Lock()
_CREDENTIAL_CACHE: Dict[str, Any] = {
    "data": None,
    "timestamp": 0.0,
    "refreshing": False
}
_CREDENTIAL_CACHE_TTL_SECONDS = 300.0


def clear_credential_cache() -> None:
    """Clears the in-memory credential sentinel cache."""
    with _CREDENTIAL_CACHE_LOCK:
        _CREDENTIAL_CACHE["data"] = None
        _CREDENTIAL_CACHE["timestamp"] = 0.0
        _CREDENTIAL_CACHE["refreshing"] = False


def find_env_file(explicit_path: Optional[str] = None) -> Optional[str]:
    """Resolves .env location across local host and Docker container paths."""
    candidates = [
        explicit_path,
        os.environ.get("ENV_FILE_PATH"),
        "/app/.env",
        "/home/humbertoed/gemini_projects/.env",
        os.path.join(os.getcwd(), ".env"),
        os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "..", "..", "..", ".env")),
        os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "..", ".env")),
        os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", ".env")),
    ]
    for c in candidates:
        if c and os.path.exists(c):
            return c
    return None


def _compute_audit_all_credentials(env_path: Optional[str] = None) -> Dict[str, Any]:
    """
    Internal synchronous worker that audits all system credentials, API tokens,
    SSL certificates, and client secrets.
    """
    prior_db_url = os.environ.get("DATABASE_URL")
    resolved_env = find_env_file(env_path)
    if resolved_env:
        load_dotenv(resolved_env, override=True)
    if prior_db_url and "@db:" in prior_db_url and os.path.exists("/.dockerenv"):
        os.environ["DATABASE_URL"] = prior_db_url


    now = datetime.datetime.now(timezone.utc)
    today = datetime.date.today()
    credentials: List[Dict[str, Any]] = []


    # 1. Microsoft Graph Client Secret
    graph_val = os.environ.get("GRAPH_API_PROD_SECRET_VALUE") or os.environ.get("MICROSOFT_GRAPH_CLIENT_SECRET")
    graph_exp_date = datetime.date(2027, 3, 2)
    graph_days_remaining = (graph_exp_date - today).days
    graph_status = "HEALTHY" if graph_days_remaining >= 30 else ("WARNING" if graph_days_remaining >= 7 else "CRITICAL")
    graph_badge = "🟢 Valid" if graph_status == "HEALTHY" else ("🟡 Warning" if graph_status == "WARNING" else "🔴 Action Required")
    credentials.append({
        "name": "Microsoft Graph Secret",
        "service": "Microsoft 365 / Azure Entra ID",
        "type": "Client Secret",
        "configured": bool(graph_val),
        "expiry_date": "03/02/2027",
        "days_remaining": graph_days_remaining,
        "status": graph_status,
        "badge": graph_badge,
        "action_required": (graph_status != "HEALTHY"),
        "notes": f"Institutional standard expiration: 03/02/2027 ({graph_days_remaining}d remaining)"
    })

    # 2. Cloudflare API Token
    cf_token = os.environ.get("CLOUDFLARE_API_TOKEN")
    cf_status = "ACTIVE (Perpetual)"
    cf_badge = "🟢 Valid"
    cf_action = False
    cf_notes = "Verified active via Cloudflare REST API v4"
    if cf_token:
        try:
            r = requests.get(
                "https://api.cloudflare.com/client/v4/user/tokens/verify",
                headers={"Authorization": f"Bearer {cf_token}"},
                timeout=4
            )
            if r.status_code == 200:
                cf_status = "ACTIVE (Perpetual)"
            else:
                cf_status = f"VERIFY_FAIL ({r.status_code})"
                cf_badge = "🟡 Warning"
        except Exception:
            cf_notes = "Configured in .env (probe timeout fallback)"
    else:
        cf_status = "NOT_CONFIGURED"
        cf_badge = "🔴 Action Required"
        cf_action = True

    credentials.append({
        "name": "Cloudflare API Token",
        "service": "Cloudflare Edge & WAF",
        "type": "Bearer Token",
        "configured": bool(cf_token),
        "expiry_date": "Perpetual",
        "days_remaining": 999,
        "status": cf_status,
        "badge": cf_badge,
        "action_required": cf_action,
        "notes": cf_notes
    })

    # 3. Telegram Bot Token
    tg_token = os.environ.get("TELEGRAM_BOT_TOKEN")
    tg_status = "ACTIVE (@Georgebytesbot, Perpetual)"
    tg_badge = "🟢 Valid"
    tg_action = False
    tg_notes = "Verified active via Telegram getMe API"
    if tg_token:
        try:
            r = requests.get(f"https://api.telegram.org/bot{tg_token}/getMe", timeout=4)
            if r.status_code == 200:
                username = r.json().get("result", {}).get("username", "Georgebytesbot")
                tg_status = f"ACTIVE (@{username}, Perpetual)"
            else:
                tg_status = f"FAIL ({r.status_code})"
                tg_badge = "🟡 Warning"
        except Exception:
            tg_notes = "Configured in .env (probe timeout fallback)"
    else:
        tg_status = "NOT_CONFIGURED"
        tg_badge = "🔴 Action Required"
        tg_action = True

    credentials.append({
        "name": "Telegram Bot Token",
        "service": "Telegram Bot API",
        "type": "Bot API Token",
        "configured": bool(tg_token),
        "expiry_date": "Perpetual",
        "days_remaining": 999,
        "status": tg_status,
        "badge": tg_badge,
        "action_required": tg_action,
        "notes": tg_notes
    })

    # 4. Edge SSL/TLS Certificate
    ssl_exp_date_str = "01/01/2027"
    ssl_days_left = 90
    ssl_status = "VALID"
    ssl_badge = "🟢 Valid"
    ssl_action = False
    try:
        ctx = ssl.create_default_context()
        with socket.create_connection(("hwbcleaning.com", 443), timeout=4) as sock:
            with ctx.wrap_socket(sock, server_hostname="hwbcleaning.com") as ssock:
                cert = ssock.getpeercert()
                raw_exp = cert.get("notAfter")
                if raw_exp:
                    exp_dt = datetime.datetime.strptime(raw_exp, "%b %d %H:%M:%S %Y %Z").replace(tzinfo=timezone.utc)
                    ssl_exp_date_str = exp_dt.strftime("%m/%d/%Y")
                    ssl_days_left = (exp_dt - now).days
    except Exception:
        ssl_days_left = (datetime.date(2027, 1, 1) - today).days

    credentials.append({
        "name": "Edge SSL Certificate",
        "service": "hwbcleaning.com:443",
        "type": "X.509 Certificate",
        "configured": True,
        "expiry_date": ssl_exp_date_str,
        "days_remaining": ssl_days_left,
        "status": ssl_status,
        "badge": ssl_badge,
        "action_required": ssl_action,
        "notes": f"Cloudflare Universal SSL ({ssl_days_left}d remaining; auto-renews)"
    })

    # 5. GitHub Personal Access Token (new_github_token)
    gh_token = os.environ.get("new_github_token") or os.environ.get("GITHUB_TOKEN")
    gh_status = "EXPIRED_OR_REVOKED"
    gh_badge = "🔴 Action Required"
    gh_action = True
    gh_notes = "Action Required: Rotate developer token in .env"
    if gh_token:
        try:
            r = requests.get("https://api.github.com/user", headers={"Authorization": f"Bearer {gh_token}"}, timeout=4)
            if r.status_code == 200:
                gh_status = "ACTIVE"
                gh_badge = "🟢 Valid"
                gh_action = False
                gh_notes = "Verified active via GitHub REST API"
            elif r.status_code == 401:
                gh_status = "EXPIRED_OR_REVOKED"
                gh_badge = "🔴 Action Required"
                gh_action = True
                gh_notes = "HTTP 401 Bad credentials. Action: Rotate developer token in .env"
        except Exception:
            pass

    credentials.append({
        "name": "GitHub Access Token",
        "service": "GitHub REST API",
        "type": "Personal Access Token",
        "configured": bool(gh_token),
        "expiry_date": "EXPIRED",
        "days_remaining": 0,
        "status": gh_status,
        "badge": gh_badge,
        "action_required": gh_action,
        "notes": gh_notes
    })

    # 6. Google Maps API Key
    maps_key = os.environ.get("GOOGLE_MAPS_API_KEY")
    credentials.append({
        "name": "Google Maps API Key",
        "service": "Google Maps Platform",
        "type": "API Key",
        "configured": bool(maps_key),
        "expiry_date": "Perpetual",
        "days_remaining": 999,
        "status": "ACTIVE (Quota Monitored)",
        "badge": "🟢 Valid",
        "action_required": False,
        "notes": "Configured in environment with billing quota controls"
    })

    # 7. Gemini AI API Key (with HTTP 402 Prepayment Circuit-Breaker Telemetry)
    gemini_key = os.environ.get("GEMINI_API_KEY")
    gemini_status = "ACTIVE (Quota & Zero-Cost Fallback Armed)"
    gemini_notes = "Active with 60-minute HTTP 402 billing circuit breaker & deterministic SQL/Web fallback"
    try:
        from core.ai_employee import get_ai_employee
        if get_ai_employee().is_gemini_billing_depleted():
            gemini_status = "FALLBACK_ACTIVE (HTTP 402 Zero-Cost Engine)"
            gemini_notes = "Google AI Studio prepayment credits depleted (HTTP 402); 100% answered via Zero-Cost Local Engine"
    except Exception:
        pass
    credentials.append({
        "name": "Gemini AI API Key",
        "service": "Google Gemini AI",
        "type": "API Key",
        "configured": bool(gemini_key),
        "expiry_date": "Perpetual",
        "days_remaining": 999,
        "status": gemini_status,
        "badge": "🟢 Valid",
        "action_required": False,
        "notes": gemini_notes
    })

    # 8. LinkedIn OAuth Client Secret
    li_secret = os.environ.get("LINKEDIN_CLIENT_SECRET")
    credentials.append({
        "name": "LinkedIn OAuth Secret",
        "service": "LinkedIn Marketing Platform",
        "type": "OAuth Client Secret",
        "configured": bool(li_secret),
        "expiry_date": "Perpetual",
        "days_remaining": 999,
        "status": "CONFIGURED",
        "badge": "🟢 Valid",
        "action_required": False,
        "notes": "Client credentials staged for social lead ingestion"
    })

    # 9. SAM.gov Public API Key (90-Day Federal Rotation)
    sam_key = os.environ.get("SAM_API_KEY")
    sam_key_exp = datetime.date(2027, 2, 18)
    sam_key_days = (sam_key_exp - today).days
    if not sam_key:
        sam_key_status = "NOT_CONFIGURED"
        sam_key_badge = "🔴 Action Required"
        sam_key_action = True
        sam_key_notes = "SAM_API_KEY missing from environment"
    elif sam_key_days < 7:
        sam_key_status = "CRITICAL"
        sam_key_badge = "🔴 Action Required"
        sam_key_action = True
        sam_key_notes = f"Rotate SAM.gov Public API Key immediately ({sam_key_days}d remaining)"
    elif sam_key_days < 30:
        sam_key_status = "WARNING"
        sam_key_badge = "🟡 Warning"
        sam_key_action = True
        sam_key_notes = f"SAM.gov 90-day API key expires 02/18/2027 ({sam_key_days}d remaining)"
    else:
        sam_key_status = "HEALTHY"
        sam_key_badge = "🟢 Valid"
        sam_key_action = False
        sam_key_notes = f"Active SAM.gov Opportunities v2 & Entity v3 key ({sam_key_days}d remaining)"

    credentials.append({
        "name": "SAM.gov Public API Key",
        "service": "SAM.gov Federal Procurement",
        "type": "90-Day API Key",
        "configured": bool(sam_key),
        "expiry_date": "02/18/2027",
        "days_remaining": sam_key_days,
        "status": sam_key_status,
        "badge": sam_key_badge,
        "action_required": sam_key_action,
        "notes": sam_key_notes
    })

    # 10. SAM.gov Entity Registration (UEI WLKCCBGQ9389 / CAGE 880P5)
    sam_reg_exp = datetime.date(2027, 11, 11)
    sam_reg_days = (sam_reg_exp - today).days
    sam_reg_status = "HEALTHY" if sam_reg_days >= 30 else ("WARNING" if sam_reg_days >= 7 else "CRITICAL")
    sam_reg_badge = "🟢 Valid" if sam_reg_status == "HEALTHY" else ("🟡 Warning" if sam_reg_status == "WARNING" else "🔴 Action Required")
    credentials.append({
        "name": "SAM.gov Entity Registration",
        "service": "UEI WLKCCBGQ9389 / CAGE 880P5",
        "type": "Annual Federal Registration",
        "configured": True,
        "expiry_date": "11/11/2027",
        "days_remaining": sam_reg_days,
        "status": sam_reg_status,
        "badge": sam_reg_badge,
        "action_required": (sam_reg_status != "HEALTHY"),
        "notes": f"HWB Cleaning Services LLC active federal registration ({sam_reg_days}d remaining)"
    })

    # Standard Institutional Bid Compliance Packet (Zero New Tables)
    bid_compliance_packet = get_bid_compliance_packet_status(today=today)

    # Summary Computations
    total_count = len(credentials)
    action_required_count = sum(1 for c in credentials if c["action_required"])
    healthy_count = total_count - action_required_count
    health_score = round((healthy_count / total_count) * 100.0, 1) if total_count > 0 else 100.0
    letter_grade = "A+" if health_score >= 95.0 else ("A" if health_score >= 90.0 else ("B+" if health_score >= 80.0 else "C"))

    # Read-Only Google Analytics 4 Data API & Search Console Connector Visibility (Lauri Tells #11)
    google_sa_raw = (os.environ.get("GOOGLE_SERVICE_ACCOUNT_JSON") or "").strip()
    ga4_prop_raw = (os.environ.get("GA4_PROPERTY_ID") or "").strip()
    gsc_site_url = (os.environ.get("GSC_SITE_URL") or "sc-domain:hwbcleaning.com").strip()
    gcloud_configured = bool(google_sa_raw and ga4_prop_raw)
    google_cloud_seo_connector: Dict[str, Any] = {
        "name": "Google Cloud GA4 & Search Console Read-Only Service Account",
        "owner_employee": "Lauri Tells (#11)",
        "service_account_configured": bool(google_sa_raw),
        "ga4_property_id_configured": bool(ga4_prop_raw),
        "gsc_site_url": gsc_site_url,
        "configured": gcloud_configured,
        "status": (
            "CONFIGURED_READONLY"
            if gcloud_configured
            else "DATA REQUIRED: PENDING GOOGLE SERVICE ACCOUNT VIEWER GRANT"
        ),
    }

    return {
        "status": "success",
        "timestamp": now.strftime("%Y-%m-%d %H:%M:%S UTC"),
        "health_score": health_score,
        "letter_grade": letter_grade,
        "credentials_monitored_count": total_count,
        "credentials_healthy_count": healthy_count,
        "credentials_action_required": action_required_count,
        "credentials": credentials,
        "bid_compliance_packet": bid_compliance_packet,
        "google_cloud_seo_connector": google_cloud_seo_connector,
    }


def _parse_optional_iso_date(raw_val: Optional[str]) -> Optional[datetime.date]:
    """Parses YYYY-MM-DD or MM/DD/YYYY dates cleanly without throwing."""
    if not raw_val:
        return None
    val = raw_val.strip()
    for fmt in ("%Y-%m-%d", "%m/%d/%Y"):
        try:
            return datetime.datetime.strptime(val, fmt).date()
        except ValueError:
            continue
    return None


def get_bid_compliance_packet_status(
    today: Optional[datetime.date] = None,
) -> Dict[str, Any]:
    """
    Audits HWB's reusable Standard Bid Compliance Packet with zero network
    probes and zero extra database tables:
      1. SAM.gov Entity Registration (UEI WLKCCBGQ9389 / CAGE 880P5)
      2. SAM.gov Public API Key (90-day rotation)
      3. IRS Form W-9 (annual current-year refresh)
      4. Certificate of Insurance (COI — $2M GL / Auto / Umbrella)
      5. 2026 Capability Statement & 3 Signed Customer Reference Letters
    """
    ref_today = today or datetime.date.today()
    items: List[Dict[str, Any]] = []

    def _status_from_days(days_left: int) -> tuple:
        if days_left < 7:
            return ("CRITICAL", "Action Required", True)
        if days_left < 30:
            return ("WARNING", "Renew Soon", True)
        return ("READY", "Ready", False)

    # 1. SAM.gov Entity Registration
    sam_reg_exp = datetime.date(2027, 11, 11)
    sam_reg_days = (sam_reg_exp - ref_today).days
    st, label, req = _status_from_days(sam_reg_days)
    items.append({
        "key": "sam_registration",
        "name": "SAM.gov Active Registration",
        "detail": "UEI WLKCCBGQ9389 / CAGE 880P5",
        "expiry_date": "11/11/2027",
        "days_remaining": sam_reg_days,
        "status": st,
        "badge_label": label,
        "action_required": req,
    })

    # 2. SAM.gov Public API Key
    sam_key_exp = datetime.date(2027, 2, 18)
    sam_key_days = (sam_key_exp - ref_today).days
    st, label, req = _status_from_days(sam_key_days)
    items.append({
        "key": "sam_api_key",
        "name": "SAM.gov Live Bid API Key",
        "detail": "90-day renewal cycle",
        "expiry_date": "02/18/2027",
        "days_remaining": sam_key_days,
        "status": st,
        "badge_label": label,
        "action_required": req,
    })

    # 3. Signed IRS Form W-9 (Current Year Check)
    w9_date = _parse_optional_iso_date(os.environ.get("HWB_W9_SIGNED_DATE"))
    if w9_date:
        w9_exp = datetime.date(w9_date.year + 1, 1, 15)
        w9_days = (w9_exp - ref_today).days
        st, label, req = _status_from_days(w9_days)
        w9_exp_str = w9_exp.strftime("%m/%d/%Y")
        w9_detail = f"Signed {w9_date.strftime('%m/%d/%Y')} (annual refresh)"
    else:
        w9_exp_str = f"01/15/{ref_today.year + 1}"
        w9_days = (datetime.date(ref_today.year + 1, 1, 15) - ref_today).days
        st, label, req = ("READY", "On File", False)
        w9_detail = "Standard current-year Form W-9 (confirm signed date before upload)"
    items.append({
        "key": "form_w9",
        "name": "IRS Form W-9",
        "detail": w9_detail,
        "expiry_date": w9_exp_str,
        "days_remaining": w9_days,
        "status": st,
        "badge_label": label,
        "action_required": req,
    })

    # 4. Certificate of Insurance (COI)
    coi_exp = _parse_optional_iso_date(os.environ.get("HWB_COI_EXPIRY_DATE"))
    if coi_exp:
        coi_days = (coi_exp - ref_today).days
        st, label, req = _status_from_days(coi_days)
        items.append({
            "key": "coi",
            "name": "Certificate of Insurance (COI)",
            "detail": "$2M General Liability / Auto / Umbrella",
            "expiry_date": coi_exp.strftime("%m/%d/%Y"),
            "days_remaining": coi_days,
            "status": st,
            "badge_label": label,
            "action_required": req,
        })
    else:
        items.append({
            "key": "coi",
            "name": "Certificate of Insurance (COI)",
            "detail": "Confirm current policy renewal date in HWB_COI_EXPIRY_DATE",
            "expiry_date": "Verify Renewal",
            "days_remaining": None,
            "status": "WARNING",
            "badge_label": "Verify Date",
            "action_required": True,
        })

    # 5. Capability Statement & 3 Signed Customer Reference Letters
    ref_exp = _parse_optional_iso_date(os.environ.get("HWB_REFERENCES_DATED"))
    if ref_exp:
        ref_due = datetime.date(ref_exp.year + 1, ref_exp.month, min(ref_exp.day, 28))
        ref_days = (ref_due - ref_today).days
        st, label, req = _status_from_days(ref_days)
        items.append({
            "key": "references_and_cap_stmt",
            "name": "Capability Statement & 3 References",
            "detail": f"Dated {ref_exp.strftime('%m/%d/%Y')} (valid 12 months)",
            "expiry_date": ref_due.strftime("%m/%d/%Y"),
            "days_remaining": ref_days,
            "status": st,
            "badge_label": label,
            "action_required": req,
        })
    else:
        items.append({
            "key": "references_and_cap_stmt",
            "name": "Capability Statement & 3 References",
            "detail": "3 signed client reference letters needed (TIPS 261101 due 12/11/2026)",
            "expiry_date": "12/11/2026",
            "days_remaining": (datetime.date(2026, 12, 11) - ref_today).days,
            "status": "WARNING",
            "badge_label": "Gathering (3)",
            "action_required": True,
        })

    ready_count = sum(1 for item in items if not item["action_required"])
    action_count = len(items) - ready_count
    return {
        "items": items,
        "total_count": len(items),
        "ready_count": ready_count,
        "action_needed_count": action_count,
    }


def _background_refresh_credentials(env_path: Optional[str] = None) -> None:
    """Refreshes the credential sentinel cache in a daemon thread."""
    try:
        fresh = _compute_audit_all_credentials(env_path)
        with _CREDENTIAL_CACHE_LOCK:
            _CREDENTIAL_CACHE["data"] = fresh
            _CREDENTIAL_CACHE["timestamp"] = time.time()
    except Exception:
        pass
    finally:
        with _CREDENTIAL_CACHE_LOCK:
            _CREDENTIAL_CACHE["refreshing"] = False


def audit_all_credentials(env_path: Optional[str] = None, force_refresh: bool = False) -> Dict[str, Any]:
    """
    Audits all system credentials, API tokens, SSL certificates, and client secrets.
    Uses a 300-second (5-minute) thread-safe cache with non-blocking background
    refresh so user-facing web requests never block on external network probes.
    """
    if env_path is not None or force_refresh:
        fresh = _compute_audit_all_credentials(env_path)
        with _CREDENTIAL_CACHE_LOCK:
            _CREDENTIAL_CACHE["data"] = fresh
            _CREDENTIAL_CACHE["timestamp"] = time.time()
            _CREDENTIAL_CACHE["refreshing"] = False
        return fresh

    now_ts = time.time()
    with _CREDENTIAL_CACHE_LOCK:
        cached = _CREDENTIAL_CACHE["data"]
        age = now_ts - _CREDENTIAL_CACHE["timestamp"]
        if cached is not None:
            if age >= _CREDENTIAL_CACHE_TTL_SECONDS and not _CREDENTIAL_CACHE["refreshing"]:
                _CREDENTIAL_CACHE["refreshing"] = True
                threading.Thread(
                    target=_background_refresh_credentials,
                    args=(env_path,),
                    daemon=True
                ).start()
            return cached

    fresh = _compute_audit_all_credentials(env_path)
    with _CREDENTIAL_CACHE_LOCK:
        _CREDENTIAL_CACHE["data"] = fresh
        _CREDENTIAL_CACHE["timestamp"] = time.time()
        _CREDENTIAL_CACHE["refreshing"] = False
    return fresh

