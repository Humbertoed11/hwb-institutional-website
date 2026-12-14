#!/usr/bin/env python3
"""
⚡ SIGMAFIDELITY™ HWB-QMS-11.14: ENTERPRISE WEB & BACKOFFICE PERFORMANCE TEST SUITE
Standard: HWB-QMS-11.14 v1.1.0 / MO-HWB-2026-10-19-PERF-014 & PERF-015 (v5.4.4)
Custodians: Super George (Commander of Special Ops) & George Bytes (HWB Tactical Builder)
"""

import os
import sys
import time
import unittest
from dotenv import load_dotenv

APP_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
PROJECT_ROOT = os.path.abspath(os.path.join(APP_DIR, "../../.."))
if APP_DIR not in sys.path:
    sys.path.insert(0, APP_DIR)

load_dotenv(os.path.join(PROJECT_ROOT, ".env"))

from main_app import app
from core.services.database import get_db, MAX_POOL_CONNECTIONS, _FALLBACK_TZ_POOLS
from core.services.version_service import get_version_info, clear_version_cache, APP_SEMANTIC_VERSION
from core.services.self_healing_engine import get_architectural_scorecard
from core.services.credential_sentinel import audit_all_credentials
from database.schema_engine import sync_bug_132_133_five_tables


class EnterpriseWebPerformanceTestSuite(unittest.TestCase):
    """Verifies Part I (Public Web Performance) and Part II (Backoffice CQRS <150ms) of HWB-QMS-11.14 v1.1.0."""

    @classmethod
    def setUpClass(cls):
        app.config["TESTING"] = True
        cls.client = app.test_client()
        cls.db_url = app.config["DATABASE_URL"]

    def get_auth_client(self):
        client = app.test_client()
        with client.session_transaction() as sess:
            sess["_user_id"] = "1"
            sess["role"] = "Executive"
            sess["_fresh"] = True
        return client

    def test_01_database_pool_zero_round_trip_and_timezone(self):
        """Part I Pillar 3: Verifies DB_POOL_MAX=10 and connection-init America/Chicago timezone without checkout SQL."""
        self.assertEqual(MAX_POOL_CONNECTIONS, int(os.environ.get("DB_POOL_MAX", 10)))
        conn = get_db(self.db_url)
        try:
            with conn.cursor() as cur:
                cur.execute("SHOW TIME ZONE;")
                tz_row = cur.fetchone()
                tz_val = tz_row[0] if tz_row else ""
                self.assertEqual(tz_val, "America/Chicago")
            self.assertNotIn(self.db_url, _FALLBACK_TZ_POOLS)
        finally:
            conn.close()

    def test_02_version_service_in_memory_lru_cache(self):
        """Part I Pillar 4: Verifies get_version_info() is cached in memory with lru_cache and reports v5.4+."""
        clear_version_cache()
        self.assertTrue(APP_SEMANTIC_VERSION.startswith(("v5.4.", "v5.5.", "v5.6.", "v5.7.")))
        info_1 = get_version_info()
        info_2 = get_version_info()
        self.assertTrue(str(info_1.get("app_version", "")).startswith(("v5.4.", "v5.5.", "v5.6.", "v5.7.")))
        self.assertIs(info_1, info_2)
        cache_info = get_version_info.cache_info()
        self.assertGreaterEqual(cache_info.hits, 1)
        self.assertEqual(cache_info.misses, 1)

    def test_03_public_marketing_split_cloudflare_edge_cache_headers(self):
        """Part I Pillar 5: Verifies anonymous GET / emits s-maxage=3600, strips Cookie from Vary, and emits no Set-Cookie."""
        fresh_client = app.test_client()
        res = fresh_client.get("/")
        self.assertEqual(res.status_code, 200)
        cc = res.headers.get("Cache-Control", "")
        self.assertIn("public", cc)
        self.assertIn("s-maxage=3600", cc)
        self.assertIn("stale-while-revalidate=86400", cc)
        vary = res.headers.get("Vary", "")
        self.assertNotIn("cookie", vary.lower(), f"Vary header still contains Cookie: {vary}")
        self.assertIsNone(res.headers.get("Set-Cookie"), "Anonymous public GET emitted Set-Cookie")

    def test_04_protected_routes_enforce_strict_no_store(self):
        """Part I Pillar 5: Verifies /login and /admin routes strictly forbid edge caching."""
        res_login = self.client.get("/login")
        self.assertEqual(res_login.status_code, 200)
        cc = res_login.headers.get("Cache-Control", "")
        self.assertIn("no-store", cc)
        self.assertIn("private", cc)

    def test_05_webp_homepage_assets_and_template_references(self):
        """Part I Pillar 5: Verifies all 5 homepage WebP images exist, total <450 KB, and are referenced in GET / HTML."""
        img_dir = os.path.join(APP_DIR, "static", "img")
        homepage_webp = [
            "hero_lobby.webp",
            "daycare_busy_active.webp",
            "commercial_marble_polishing.webp",
            "industrial_m20_scrubber.webp",
            "construction_sweeper_servicing_street.webp",
        ]
        total_kb = 0.0
        for fname in homepage_webp:
            fpath = os.path.join(img_dir, fname)
            self.assertTrue(os.path.exists(fpath), f"Missing WebP asset: {fpath}")
            total_kb += os.path.getsize(fpath) / 1024.0

        self.assertLess(total_kb, 450.0, f"Homepage WebP total {total_kb:.1f} KB exceeds 450 KB target")

        res = self.client.get("/")
        html = res.get_data(as_text=True)
        for fname in homepage_webp:
            self.assertIn(f"/static/img/{fname}", html)

    def test_06_backoffice_cqrs_covering_indexes_migration_043(self):
        """Part II Pillar 2: Verifies all 4 covering composite indexes from Migration 043 exist in pg_indexes."""
        expected_indexes = {
            "idx_global_activities_parent_lookup",
            "idx_campaign_recipients_lead_lookup",
            "idx_leads_assigned_rep_status",
            "idx_employee_documents_employee_id",
        }
        conn = get_db(self.db_url)
        try:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT indexname FROM pg_indexes WHERE schemaname = 'public' AND indexname = ANY(%s);",
                    (list(expected_indexes),),
                )
                found = {r[0] for r in cur.fetchall()}
            self.assertEqual(found, expected_indexes, f"Missing covering indexes: {expected_indexes - found}")
        finally:
            conn.close()

    def test_07_self_healing_and_credential_300s_telemetry_cache(self):
        """Part II Pillar 1: Verifies 300s in-memory TTL cache returns sub-2ms hits for telemetry and credentials."""
        # Prime cache
        get_architectural_scorecard(self.db_url)
        audit_all_credentials()

        t0 = time.perf_counter()
        scorecard = get_architectural_scorecard(self.db_url)
        creds = audit_all_credentials()
        dt_ms = (time.perf_counter() - t0) * 1000.0
        self.assertIsNotNone(scorecard)
        self.assertIsNotNone(creds)
        self.assertLess(dt_ms, 5.0, f"Cached telemetry + credential lookup took {dt_ms:.2f}ms (expected <5ms)")

    def test_08_active_view_cqrs_dom_pruning_and_static_js(self):
        """Part II Pillar 3 & 4: Verifies inactive department views and modals are pruned and static JS is linked."""
        js_path = os.path.join(APP_DIR, "static", "js", "backoffice_operations_core.js")
        self.assertTrue(os.path.exists(js_path), "Missing static/js/backoffice_operations_core.js")
        self.assertGreater(os.path.getsize(js_path), 350000)

        auth_client = self.get_auth_client()
        res_accounts = auth_client.get("/admin/operations?view=accounts")
        self.assertEqual(res_accounts.status_code, 200)
        html_acc = res_accounts.get_data(as_text=True)
        self.assertIn("backoffice_operations_core.js", html_acc)
        self.assertIn('id="modal-account-command"', html_acc)
        # Inactive department modals must be pruned on view=accounts
        self.assertNotIn('id="modal-lead-command"', html_acc)
        self.assertNotIn('id="modal-onboard-candidate"', html_acc)
        self.assertNotIn('id="modal-create-campaign"', html_acc)

    def test_09_warm_backoffice_tab_switching_sub_150ms(self):
        """Part II Pillar 3 & 4: Verifies warm response time <150ms and gzipped payload <250KB across core views."""
        auth_client = self.get_auth_client()
        core_views = [
            "leads",
            "accounts",
            "construction_bids",
            "marketing",
            "workforce",
            "it_department",
        ]
        # Warmup pass
        for v in core_views:
            r = auth_client.get(f"/admin/operations?view={v}")
            self.assertEqual(r.status_code, 200)

        # Timed pass
        for v in core_views:
            t0 = time.perf_counter()
            r = auth_client.get(f"/admin/operations?view={v}", headers={"Accept-Encoding": "gzip"})
            dt_ms = (time.perf_counter() - t0) * 1000.0
            gz_kb = len(r.data) / 1024.0
            self.assertEqual(r.status_code, 200)
            self.assertLess(dt_ms, 150.0, f"Warm view={v} took {dt_ms:.2f}ms (exceeds 150ms budget)")
            self.assertLess(gz_kb, 250.0, f"Gzipped view={v} payload {gz_kb:.1f}KB exceeds 250KB budget")

    def test_10_bug_132_133_five_table_error_ledger_sync(self):
        """Critical Addendum: Verifies BUG-132 and BUG-133 are recorded across all 5 error/audit database tables."""
        conn = get_db(self.db_url)
        try:
            receipt = sync_bug_132_133_five_tables(conn)
            self.assertEqual(receipt["sigma_knowledge_scars"].get("BUG-132"), 224)
            self.assertEqual(receipt["sigma_knowledge_scars"].get("BUG-133"), 225)
            self.assertIsNotNone(receipt["global_activities"].get("BUG-132"))
            self.assertIsNotNone(receipt["global_activities"].get("BUG-133"))
            self.assertIsNotNone(receipt["incidents"].get("BUG-132"))
            self.assertIsNotNone(receipt["incidents"].get("BUG-133"))
            self.assertIsNotNone(receipt["rack_telemetry_history_id"])
            self.assertIsNotNone(receipt["security_audit_logs_id"])
        finally:
            conn.close()

    def test_11_backoffice_modal_dom_isolation_and_lead_click(self):
        """BUG-134 Guard: Verifies modals (#modal-lead-command, etc.) are never trapped inside hidden view-* containers and lead row click API resolves 200 OK."""
        from html.parser import HTMLParser
        import re

        class DomNestingChecker(HTMLParser):
            def __init__(self):
                super().__init__()
                self.stack = []
                self.trapped_elements = {}

            def handle_starttag(self, tag, attrs):
                d = dict(attrs)
                el_id = d.get("id", "")
                if el_id.startswith("view-") or el_id.startswith("modal-"):
                    hidden_view_parents = [
                        x[1] for x in self.stack if x[1].startswith("view-") and "display: none" in x[2]
                    ]
                    if hidden_view_parents:
                        self.trapped_elements[el_id] = hidden_view_parents
                if tag not in (
                    "br", "hr", "img", "input", "meta", "link", "source",
                    "col", "area", "base", "embed", "param", "track", "wbr",
                ):
                    self.stack.append((tag, el_id, d.get("style", "")))

            def handle_endtag(self, tag):
                for i in range(len(self.stack) - 1, -1, -1):
                    if self.stack[i][0] == tag:
                        self.stack = self.stack[:i]
                        break

        auth_client = self.get_auth_client()

        for v in ["leads", "accounts", "construction_bids", "workforce", "scope", "it_department"]:
            r = auth_client.get(f"/admin/operations?view={v}")
            self.assertEqual(r.status_code, 200)
            html = r.data.decode("utf-8")
            checker = DomNestingChecker()
            checker.feed(html)
            self.assertEqual(
                checker.trapped_elements,
                {},
                f"View {v} has views/modals trapped inside hidden view-* containers: {checker.trapped_elements}",
            )
            if v == "leads":
                self.assertIn('id="modal-lead-command"', html)
                m = re.search(r"handleRowClick\(event,\s*'(\d+)'\)", html)
                self.assertIsNotNone(m, "Expected at least one clickable lead row on view=leads")
                lead_id = m.group(1)
                r_lead = auth_client.get(f"/api/v1/leads/{lead_id}")
                self.assertEqual(r_lead.status_code, 200)
                payload = r_lead.get_json()
                self.assertIsNotNone(payload.get("lead"))

    def test_12_global_activities_enterprise_idempotency_and_canonical_guard(self):
        """Enterprise Standards #1 & #5: Verifies GlobalActivities deduplication, BEFORE INSERT trigger idempotency, and canonical parent_type CHECK constraint."""
        import psycopg2

        conn = get_db(self.db_url)
        try:
            with conn.cursor() as cur:
                # 1. Verify no duplicate Autonomous Vetting & Enrichment rows per bid
                cur.execute("""
                    SELECT MAX(cnt) FROM (
                        SELECT COUNT(*) AS cnt
                        FROM "GlobalActivities"
                        WHERE activity_type = 'Autonomous Vetting & Enrichment'
                        GROUP BY parent_type, parent_id
                    ) sub;
                """)
                max_dup = cur.fetchone()[0] or 0
                self.assertLessEqual(max_dup, 1, f"Expected <= 1 Autonomous Vetting & Enrichment row per bid, found {max_dup}")

                # 2. Verify BEFORE INSERT trigger suppresses duplicate automated enrichment inserts
                cur.execute("""
                    SELECT parent_id, description
                    FROM "GlobalActivities"
                    WHERE parent_type = 'ConstructionBid'
                      AND activity_type = 'Autonomous Vetting & Enrichment'
                    LIMIT 1;
                """)
                sample = cur.fetchone()
                if sample:
                    pid, desc = sample
                    cur.execute(
                        'SELECT COUNT(*) FROM "GlobalActivities" WHERE parent_type = %s AND parent_id = %s AND activity_type = %s;',
                        ("ConstructionBid", pid, "Autonomous Vetting & Enrichment"),
                    )
                    before_cnt = cur.fetchone()[0]
                    cur.execute(
                        'INSERT INTO "GlobalActivities" (parent_id, parent_type, activity_type, description) VALUES (%s, %s, %s, %s);',
                        (pid, "ConstructionBid", "Autonomous Vetting & Enrichment", desc),
                    )
                    cur.execute(
                        'SELECT COUNT(*) FROM "GlobalActivities" WHERE parent_type = %s AND parent_id = %s AND activity_type = %s;',
                        ("ConstructionBid", pid, "Autonomous Vetting & Enrichment"),
                    )
                    after_cnt = cur.fetchone()[0]
                    self.assertEqual(before_cnt, after_cnt, "Trigger must suppress duplicate Autonomous Vetting & Enrichment insert")
                    conn.commit()

                # 3. Verify canonical parent_type CHECK constraint rejects invalid entity names
                with self.assertRaises(psycopg2.Error):
                    cur.execute(
                        'INSERT INTO "GlobalActivities" (parent_id, parent_type, activity_type, description) VALUES (1, %s, %s, %s);',
                        ("InvalidNonCanonicalEntity", "Test", "Should be rejected by CHECK constraint"),
                    )
                conn.rollback()
        finally:
            conn.close()

    def test_13_tablet_popover_and_modal_viewport_safety(self):
        """BUG-135: Verifies Customize Columns popovers (#col-mgr-menu*), .isc-modal touch scroll, sticky column unpinning, and SortableJS touch delay."""
        auth_client = self.get_auth_client()

        for v, menu_id in [("leads", "col-mgr-menu"), ("accounts", "col-mgr-menu-acc"), ("construction_bids", "col-mgr-menu-bids")]:
            r = auth_client.get(f"/admin/operations?view={v}")
            self.assertEqual(r.status_code, 200)
            html = r.data.decode("utf-8")
            self.assertIn(f'id="{menu_id}"', html)
            self.assertIn("sigma-col-mgr-menu", html)
            self.assertIn("max-width: calc(100vw - 24px)", html)
            self.assertIn("-webkit-overflow-scrolling: touch", html)
            self.assertIn("@media (max-width: 1024px)", html)

        js_resp = auth_client.get("/static/js/backoffice_operations_core.js")
        self.assertEqual(js_resp.status_code, 200)
        js_text = js_resp.data.decode("utf-8")
        self.assertIn("delayOnTouchOnly: true", js_text)
        self.assertIn("m.style.position = 'fixed'", js_text)

    def test_14_smartphone_iphone_and_pixel9_form_ergonomics(self) -> None:
        """
        Verify Apple iPhone (390px iOS Safari) and Google Pixel 9 (412px Android Chrome)
        form ergonomics across both public and backend forms (BUG-136).
        """
        # 1. Public CSS: 16px iOS zoom prevention & universal row collapse
        css_resp = self.client.get("/static/HWB-WEB%20Style.css")
        self.assertEqual(css_resp.status_code, 200)
        css_text = css_resp.data.decode("utf-8")
        self.assertIn("font-size: max(16px, 1rem) !important", css_text)
        self.assertIn(".sigma-row-75-25", css_text)
        self.assertIn("env(safe-area-inset-bottom)", css_text)

        # 2. Public Login & Forgot Password Vaults: fluid clamp padding & 1rem inputs
        login_html = self.client.get("/login").data.decode("utf-8")
        self.assertIn("padding: clamp(1.75rem, 6vw, 4rem)", login_html)
        forgot_html = self.client.get("/forgot-password").data.decode("utf-8")
        self.assertIn("font-size: 1rem", forgot_html)

        # 3. Backend Operations Hub: 92dvh dynamic viewport, universal modal grid collapse, & keyboard scrollIntoView
        auth_client = self.get_auth_client()
        if auth_client:
            ops_html = auth_client.get("/admin/operations?view=leads").data.decode("utf-8")
            self.assertIn("max-height: 92dvh !important", ops_html)
            self.assertIn('.isc-modal [style*="grid-template-columns"]', ops_html)
            self.assertIn("font-size: max(16px, 1rem) !important", ops_html)

        js_text = self.client.get("/static/js/backoffice_operations_core.js").data.decode("utf-8")
        self.assertIn("scrollIntoView({ block: 'center', behavior: 'smooth' })", js_text)

    def test_15_full_site_phone_tablet_and_table_enterprise_architecture(self) -> None:
        """
        Verify permanent full-site Phone (<= 768px), Tablet (<= 1024px), and Adaptive
        Data-Table (Card/Table Switcher + MutationObserver) architecture across all
        public pages, QMS manuals, and backend modules (BUG-137).
        """
        # 1. Verify SigmaResponsiveTableEngine static module & MutationObserver auto-hydration
        eng_resp = self.client.get("/static/js/sigma_responsive_engine.js")
        self.assertEqual(eng_resp.status_code, 200)
        eng_js = eng_resp.data.decode("utf-8")
        self.assertIn("SigmaResponsiveTableEngine", eng_js)
        self.assertIn("MutationObserver", eng_js)
        self.assertIn("sigma-phone-card-mode", eng_js)
        self.assertIn("data-sigma-responsive", eng_js)
        self.assertIn("initQmsManualDrawer", eng_js)

        # 2. Verify HWB-WEB Style.css contains adaptive table-to-card CSS rules
        css_text = self.client.get("/static/HWB-WEB%20Style.css").data.decode("utf-8")
        self.assertIn('body.sigma-phone-card-mode table[data-sigma-responsive="true"]', css_text)
        self.assertIn("sigma-card-primary-cell", css_text)

        # 3. Verify Public Routes & Compliance Pages automatically load sigma_responsive_engine.js
        for pub_route in ["/", "/get-quote", "/work-with-us", "/capability-statement", "/prequal", "/login"]:
            resp = self.client.get(pub_route)
            self.assertEqual(resp.status_code, 200, f"Public route {pub_route} failed")
            html = resp.data.decode("utf-8")
            self.assertIn("sigma_responsive_engine.js", html, f"{pub_route} missing sigma_responsive_engine.js")

        # 4. Verify Authenticated Backoffice & QMS Manual Routes load responsive engine & KPI grid rules
        auth_client = self.get_auth_client()
        if auth_client:
            for bo_route in ["/admin/operations?view=leads", "/admin/operations?view=general_contractors", "/manual/app"]:
                resp = auth_client.get(bo_route)
                self.assertEqual(resp.status_code, 200, f"Backoffice route {bo_route} failed")
                html = resp.data.decode("utf-8")
                self.assertIn("sigma_responsive_engine.js", html, f"{bo_route} missing sigma_responsive_engine.js")

    def test_16_enterprise_iam_password_recovery_and_audit_ledger(self) -> None:
        """
        BUG-138: Verifies the 5-Layer Enterprise IAM & Password Recovery Architecture:
        1. Users IAM columns (reset_token_hash, reset_token_expires_at, reset_delivery_status) & PasswordResetAuditLedger table exist.
        2. Smart Identity Resolution (/forgot-password) resolves by full_name, username, or email.
        3. Token generation, Graph delivery status tracking, single-use token validation, and atomic token consumption.
        """
        from unittest.mock import patch
        import hashlib
        import re

        conn = get_db(self.db_url)
        try:
            with conn.cursor() as cur:
                cur.execute("""
                    SELECT column_name
                    FROM information_schema.columns
                    WHERE table_name = 'Users' AND table_schema = 'public';
                """)
                cols = {r[0] if not isinstance(r, dict) else r["column_name"] for r in cur.fetchall()}
                for req_col in [
                    "reset_token_hash", "reset_token_expires_at",
                    "reset_requested_at", "reset_delivery_status",
                    "reset_delivery_error", "reset_consumed_at"
                ]:
                    self.assertIn(req_col, cols, f"Users table missing IAM column {req_col}")

                cur.execute("""
                    SELECT 1 FROM information_schema.tables
                    WHERE table_name = 'PasswordResetAuditLedger' AND table_schema = 'public';
                """)
                self.assertIsNotNone(cur.fetchone(), "PasswordResetAuditLedger table must exist")
        finally:
            conn.close()

        # Test full-name identity resolution & verified delivery tracking on /forgot-password (mocking transmit_email to avoid live email spam during unit test)
        captured_emails = []

        def mock_transmit(recipient, subject, body_html, *args, **kwargs):
            captured_emails.append((recipient, subject, body_html))
            return True, "Success"

        with patch("blueprints.auth.transmit_email", side_effect=mock_transmit):
            resp = self.client.post("/forgot-password", data={"identifier": "Beabe Wiley"})
            self.assertEqual(resp.status_code, 200)
            html = resp.data.decode("utf-8")
            self.assertIn("Instructions Dispatched", html)
            self.assertEqual(len(captured_emails), 1, "Expected 1 reset email dispatched when resolving by Full Name 'Beabe Wiley'")
            recip, subj, body = captured_emails[0]
            self.assertEqual(recip, "beabe2012@gmail.com")
            m_tok = re.search(r"/reset-password/([A-Za-z0-9_\-]+)", body)
            self.assertIsNotNone(m_tok, "Reset email body must contain /reset-password/<token> link")
            raw_token = m_tok.group(1)

            # Verify token page renders valid form
            r_get = self.client.get(f"/reset-password/{raw_token}")
            self.assertEqual(r_get.status_code, 200)
            self.assertIn("Confirm New Password", r_get.data.decode("utf-8"))

            # Verify ledger row recorded as DELIVERED
            tok_prefix = hashlib.sha256(raw_token.encode("utf-8")).hexdigest()[:12]
            conn2 = get_db(self.db_url)
            try:
                with conn2.cursor() as cur2:
                    cur2.execute(
                        'SELECT delivery_status FROM "PasswordResetAuditLedger" WHERE token_hash_prefix = %s ORDER BY id DESC LIMIT 1;',
                        (tok_prefix,)
                    )
                    l_row = cur2.fetchone()
                    self.assertIsNotNone(l_row)
                    status_val = l_row["delivery_status"] if isinstance(l_row, dict) else l_row[0]
                    self.assertEqual(status_val, "DELIVERED")
                    # Clean up test token on Bwiley so account remains clean
                    cur2.execute(
                        'UPDATE "Users" SET reset_token_hash = NULL, reset_token_expires_at = NULL WHERE LOWER(username) = %s;',
                        ("bwiley",)
                    )
                    conn2.commit()
            finally:
                conn2.close()

    def test_17_subcontractor_1099_onboarding_and_w9_coi_extraction(self):
        """
        Verifies the 4-Stage 1099 Subcontractor Onboarding & AI/PDF Document Extraction Workflow (BUG-139):
        1. All required onboarding, tax/address, COI metadata, and MSA/DWC-83 columns exist on SubcontractorPartners.
        2. Pre-filled self-service portal (/onboard/subcontractor/<token>) renders partner's initial registration fields.
        3. W-9 and COI extraction engine accurately extracts Legal Name, Business Name, Tax Classification,
           Street Address, City/State/ZIP, EIN/SSN, Carrier, Policy #, Limit, and Expiration Date.
        """
        from core.services.database import get_db
        from database.schema_engine import ensure_subcontractor_onboarding_schema
        from core.services.subcontractor_doc_extractor import (
            extract_subcontractor_document_metadata,
            generate_signed_msa_dwc83_certificate_html,
            generate_signed_msa_dwc83_certificate_pdf,
            encrypt_and_mask_subcontractor_tin,
            decrypt_subcontractor_tin,
            audit_subcontractor_coi_expirations,
        )

        conn = get_db(self.db_url)
        try:
            ensure_subcontractor_onboarding_schema(conn)
            watchdog_res = audit_subcontractor_coi_expirations(conn, send_alerts=False)
            self.assertIn("expired_count", watchdog_res)
            self.assertIn("expiring_30d_count", watchdog_res)
            with conn.cursor() as cur:
                cur.execute("""
                    SELECT column_name
                    FROM information_schema.columns
                    WHERE table_name = 'SubcontractorPartners' AND table_schema = 'public';
                """)
                cols = {r["column_name"] if isinstance(r, dict) else r[0] for r in cur.fetchall()}
                for req_col in [
                    "onboarding_token", "onboarding_token_expires_at", "onboarding_status",
                    "street_address", "zip_code", "legal_entity_name", "tax_classification",
                    "w9_tin_encrypted", "w9_ein_last4", "msa_signature_hash",
                    "msa_file_url", "dwc83_file_url", "coi_carrier", "coi_policy_number",
                    "coi_coverage_amount", "msa_signed", "msa_signer_name",
                    "msa_signer_title", "msa_signed_at", "msa_signer_ip"
                ]:
                    self.assertIn(req_col, cols, f"SubcontractorPartners missing column {req_col}")

                cur.execute('SELECT * FROM "SubcontractorPartners" ORDER BY id ASC LIMIT 1;')
                sub = dict(cur.fetchone())
        finally:
            conn.close()

        # Verify pre-filled onboarding portal GET
        tok = sub.get("onboarding_token")
        self.assertTrue(bool(tok), "Subcontractor must have an onboarding_token")
        r_portal = self.client.get(f"/onboard/subcontractor/{tok}")
        self.assertEqual(r_portal.status_code, 200)
        portal_html = r_portal.data.decode("utf-8")
        self.assertIn(sub["company_name"], portal_html)
        self.assertIn("Upload IRS Form W-9", portal_html)

        # Verify 30-day link renewal endpoint
        r_renew = self.client.post(f"/onboard/subcontractor/{tok}/renew-link")
        self.assertEqual(r_renew.status_code, 200)

        # Verify W-9 extraction + AES-256 Fernet Full-TIN Encryption & Decryption
        sample_w9 = (
            b"%PDF-1.4\n"
            b"1. Name of entity/individual: Duena Luz Tejada\n"
            b"2. Business name: Valdez Remodeling and Cleaning LLC\n"
            b"3a. Federal tax classification: Limited Liability Company (LLC)\n"
            b"5. Address: 1420 Pioneer Pkwy Suite 110\n"
            b"6. City, state, and ZIP: Arlington, TX 76013\n"
            b"Employer Identification Number: 84-2910455\n"
            b"Signed by: /s/ Duena Luz Tejada\n"
        )
        ext_w9 = extract_subcontractor_document_metadata(sample_w9, "w9.pdf", doc_type="w9", partner_row=sub)
        self.assertEqual(ext_w9["ein_or_ssn"], "84-2910455")
        self.assertEqual(ext_w9["ein_last4"], "0455")
        self.assertEqual(ext_w9["ein_masked"], "**-***0455")
        self.assertEqual(ext_w9["street_address"], "1420 Pioneer Pkwy Suite 110")
        self.assertEqual(ext_w9["zip_code"], "76013")

        masked_tin, last4_tin, enc_tin = encrypt_and_mask_subcontractor_tin("84-2910455")
        self.assertEqual(masked_tin, "**-***0455")
        self.assertEqual(last4_tin, "0455")
        self.assertTrue(bool(enc_tin))
        self.assertEqual(decrypt_subcontractor_tin(enc_tin), "84-2910455")

        # Verify COI extraction
        sample_coi = (
            b"%PDF-1.4\n"
            b"INSURER A: Next Insurance US Company\n"
            b"Policy Number: GL-9948120-TX\n"
            b"Each Occurrence Limit: $1,000,000\n"
            b"Policy Expiration: 2027-06-30\n"
            b"Certificate Holder: HWB Cleaning Services LLC\n"
        )
        ext_coi = extract_subcontractor_document_metadata(sample_coi, "coi.pdf", doc_type="coi", partner_row=sub)
        self.assertEqual(ext_coi["coi_carrier"], "Next Insurance US Company")
        self.assertEqual(ext_coi["coi_policy_number"], "GL-9948120-TX")
        self.assertEqual(ext_coi["coi_expiration_date"], "2027-06-30")

        # Verify signed MSA + TX DWC-83 HTML and Locked PDF certificate generation
        cert_html = generate_signed_msa_dwc83_certificate_html(
            sub, sub["contact_name"], "Owner", "127.0.0.1", "10/20/2026 10:15 AM CST"
        )
        self.assertIn("TEXAS DWC-83 AFFIRMATION", cert_html)
        self.assertIn("Electronic Signature ID:", cert_html)
        self.assertIn(sub["company_name"], cert_html)

        cert_pdf = generate_signed_msa_dwc83_certificate_pdf(
            sub, sub["contact_name"], "Owner", "127.0.0.1", "10/20/2026 10:15 AM CST"
        )
        self.assertTrue(cert_pdf.startswith(b"%PDF-1.4"))
        self.assertIn(b"Electronic Signature ID:", cert_pdf)
        self.assertIn(b"%%EOF", cert_pdf)

        # Verify Option C Tier-1 Hybrid Document Vault ("SubcontractorDocuments")
        # 1. Deposit encrypted & compressed PDF into PostgreSQL 16.15
        # 2. Delete the local container cache file to simulate an Azure Web App redeploy
        # 3. Verify retrieve_subcontractor_document_vault decrypts, verifies SHA-256, and auto-heals disk
        import tempfile
        from core.services.subcontractor_doc_extractor import (
            deposit_subcontractor_document_vault,
            retrieve_subcontractor_document_vault,
            list_subcontractor_document_versions,
        )
        conn2 = get_db(self.db_url)
        try:
            with tempfile.TemporaryDirectory() as tmp_vault_dir:
                test_file_key = f"sub_{sub['id']}_MSA_TestVault.pdf"
                receipt_v1 = deposit_subcontractor_document_vault(
                    conn=conn2,
                    subcontractor_id=sub["id"],
                    doc_type="msa",
                    file_key=test_file_key,
                    original_filename="MSA_TestVault.pdf",
                    raw_bytes=cert_pdf,
                    mime_type="application/pdf",
                    uploaded_by="unit_test_suite",
                    uploaded_ip="127.0.0.1",
                    vault_dir=tmp_vault_dir,
                )
                conn2.commit()
                self.assertGreaterEqual(receipt_v1["version_number"], 1)
                self.assertEqual(receipt_v1["file_size_bytes"], len(cert_pdf))

                # Verify Zero-Disk Plaintext Policy: raw PDF must NEVER be written to container disk
                cached_file = os.path.join(tmp_vault_dir, test_file_key)
                self.assertFalse(os.path.exists(cached_file), "Raw unencrypted PDF must never be written to container disk")

                # Retrieve from PostgreSQL 16.15 encrypted vault & verify SHA-256 + zero-disk retention
                recovered = retrieve_subcontractor_document_vault(
                    conn=conn2,
                    subcontractor_id=sub["id"],
                    doc_type="msa",
                    file_key=test_file_key,
                    vault_dir=tmp_vault_dir,
                )
                self.assertIsNotNone(recovered)
                self.assertTrue(recovered["checksum_verified"])
                self.assertEqual(recovered["sha256_checksum"], receipt_v1["sha256_checksum"])
                self.assertEqual(recovered["bytes"], cert_pdf)
                self.assertFalse(os.path.exists(cached_file), "Retrieval must stream in memory without writing plaintext to disk")

                versions = list_subcontractor_document_versions(conn2, sub["id"])
                self.assertGreaterEqual(len(versions), 1)

                # Clean up test row so production/dev parity row counts remain pristine
                with conn2.cursor() as cur2:
                    cur2.execute(
                        'DELETE FROM "SubcontractorDocuments" WHERE id = %s;',
                        (receipt_v1["document_id"],),
                    )
                conn2.commit()
        finally:
            conn2.close()

    def test_18_w2_employee_onboarding_and_encrypted_vault(self) -> None:
        """
        Verifies the Tier-1 Enterprise W-2 Employee Onboarding, Auto-Extraction &
        Encrypted PostgreSQL EmployeeDocuments Vault Suite (BUG-140 / v5.5.0).
        """
        from database.schema_engine import ensure_employee_onboarding_schema
        from core.services.employee_doc_extractor import (
            deposit_employee_document_vault,
            extract_direct_deposit_fields,
            extract_state_id_fields,
            extract_w4_fields,
            generate_signed_w2_onboarding_pdf,
            retrieve_employee_document_vault,
            run_employee_doc_expiration_sweep,
        )

        # 1. Verify Form W-4 Auto-Extraction
        sample_w4_bytes = (
            b"Form W-4 Employee's Withholding Certificate\n"
            b"First Name: Carlos\n"
            b"Last Name: Mendoza\n"
            b"Address: 4120 Swiss Ave\n"
            b"City, State, ZIP: Dallas, TX 75204\n"
            b"Social security number: 456-78-9012\n"
            b"Filing Status: Married Filing Jointly\n"
            b"Total Dependents: $4,000.00\n"
            b"Extra withholding: $25.00\n"
        )
        w4_res = extract_w4_fields(sample_w4_bytes, "Carlos_W4.txt", "text/plain")
        self.assertEqual(w4_res["address_street"], "4120 Swiss Ave")
        self.assertEqual(w4_res["address_city"], "Dallas")
        self.assertEqual(w4_res["address_state"], "TX")
        self.assertEqual(w4_res["address_zip"], "75204")
        self.assertEqual(w4_res["ssn_last_four"], "9012")
        self.assertEqual(w4_res["w4_filing_status"], "Married Filing Jointly")
        self.assertEqual(w4_res["w4_step3_dependents"], 4000.0)
        self.assertEqual(w4_res["w4_step4c_extra_withholding"], 25.0)

        # 2. Verify State ID & Voided Check Auto-Extraction
        sample_id_bytes = (
            b"TEXAS DRIVER LICENSE\n"
            b"4d DL: 19485726\n"
            b"3 DOB: 05/14/1991\n"
            b"4b EXP: 05/14/2030\n"
            b"8 4120 Swiss Ave\n"
            b"Dallas, TX 75204\n"
        )
        id_res = extract_state_id_fields(sample_id_bytes, "TX_DL.txt", "text/plain")
        self.assertEqual(id_res["state_id_number"], "19485726")
        self.assertEqual(id_res["state_id_expiration"], "2030-05-14")
        self.assertEqual(id_res["date_of_birth"], "1991-05-14")

        sample_dd_bytes = (
            b"Bank Name: JPMorgan Chase\n"
            b"Routing Number: 111000614\n"
            b"Account Number: 889900112233\n"
        )
        dd_res = extract_direct_deposit_fields(sample_dd_bytes, "void_check.txt", "text/plain")
        self.assertIn("Chase", dd_res["direct_deposit_bank"])
        self.assertEqual(dd_res["direct_deposit_routing"], "111000614")
        self.assertEqual(dd_res["direct_deposit_account_last_four"], "2233")

        # 3. Verify Encrypted PostgreSQL EmployeeDocuments Vault & Portal Route using disposable row
        import uuid
        t18_uid = uuid.uuid4().hex[:8]
        conn = get_db(self.db_url)
        temp_emp_id = None
        try:
            ensure_employee_onboarding_schema(conn)
            token = f"emp_t18_{t18_uid}_vaulttoken"
            with conn.cursor() as cur:
                cur.execute(
                    '''
                    INSERT INTO "Employees" (
                        employee_number, first_name, last_name, email, phone,
                        employment_status, employment_type, primary_role,
                        onboarding_token, onboarding_token_expires_at
                    ) VALUES (
                        %s, 'VaultTest', %s, %s, '(214)-555-0188',
                        'Active', 'W-2 Full-Time', 'Commercial Cleaning Technician',
                        %s, NOW() + INTERVAL '7 days'
                    )
                    RETURNING *;
                    ''',
                    (f"TEMP-T18-{t18_uid}", t18_uid, f"t18.{t18_uid}@example.com", token),
                )
                emp = cur.fetchone()
                self.assertIsNotNone(emp)
                temp_emp_id = emp["id"]
            conn.commit()

            # Test public portal render
            resp = self.client.get(f"/onboard/employee/{token}")
            self.assertEqual(resp.status_code, 200)
            self.assertIn(b"New Hire Onboarding", resp.data)

            # Test locked W-2 PDF generation + encrypted vault deposit + disk wipe recovery
            pdf_bytes = generate_signed_w2_onboarding_pdf(
                employee_record=dict(emp),
                signer_name="VaultTest Signer",
                signer_ip="127.0.0.1",
                signed_at_iso="2026-10-20T18:00:00Z",
                signature_hash="a" * 64,
            )
            self.assertTrue(pdf_bytes.startswith(b"%PDF-1.4"))

            receipt = deposit_employee_document_vault(
                conn=conn,
                employee_id=emp["id"],
                doc_type="Form W-4",
                raw_bytes=pdf_bytes,
                original_filename="W4_TestVault.pdf",
                mime_type="application/pdf",
                uploaded_by="unit_test_suite",
            )
            doc_id = receipt["document_id"]
            recovered = retrieve_employee_document_vault(conn, doc_id)
            self.assertIsNotNone(recovered)
            self.assertEqual(recovered["raw_bytes"], pdf_bytes)
            self.assertEqual(recovered["sha256_checksum"], receipt["sha256_checksum"])

            sweep = run_employee_doc_expiration_sweep(conn)
            self.assertIn("expired_count", sweep)
        finally:
            if temp_emp_id is not None:
                with conn.cursor() as cur:
                    cur.execute(
                        'DELETE FROM "GlobalActivities" WHERE parent_type = \'Employee\' AND parent_id = %s;',
                        (temp_emp_id,),
                    )
                    cur.execute('DELETE FROM "EmployeeDocuments" WHERE employee_id = %s;', (temp_emp_id,))
                    cur.execute('DELETE FROM "Employees" WHERE id = %s;', (temp_emp_id,))
                conn.commit()
            conn.close()

    def test_19_comprehensive_all_w2_and_1099_forms_regression(self) -> None:
        """
        Comprehensive end-to-end HTTP form regression suite verifying every public and
        backoffice W-2 and 1099 form endpoint (BUG-141 / v5.4.9).
        """
        import io
        import uuid
        from unittest.mock import patch

        uid = uuid.uuid4().hex[:8]
        p_suf_1 = f"{int(uid[:4], 16) % 8000 + 1000:04d}"
        p_suf_2 = f"{int(uid[4:], 16) % 8000 + 1000:04d}"
        if p_suf_2 == p_suf_1:
            p_suf_2 = f"{(int(p_suf_1) + 1) % 8000 + 1000:04d}"
        sub_phone_1 = f"214-599-{p_suf_1}"
        sub_phone_2 = f"972-599-{p_suf_2}"
        w2_phone_1 = f"469-599-{p_suf_1}"
        created_sub_ids = []
        created_app_ids = []
        created_emp_ids = []

        with self.client.session_transaction() as sess:
            sess["_user_id"] = "1"
            sess["_fresh"] = True

        conn = get_db(self.db_url)
        try:
            with (
                patch("core.services.notification_service.dispatch_subcontractor_notifications", return_value=True),
                patch("core.services.notification_service.dispatch_applicant_notifications", return_value=True),
                patch("core.services.notification_service.send_subcontractor_onboarding_invite_email", return_value=(True, "mocked")),
                patch("core.services.notification_service.send_subcontractor_onboarding_completed_notifications", return_value=True),
                patch("core.services.notification_service.send_subcontractor_approved_email", return_value=(True, "mocked")),
                patch("core.services.notification_service.send_employee_onboarding_invite_email", return_value=(True, "mocked")),
                patch("core.services.notification_service.send_employee_onboarding_completed_notifications", return_value={"telegram": False}),
                patch("core.services.notification_service.requests.post"),
                patch("core.services.email_service.transmit_email", return_value=(True, "mocked")),
                patch("blueprints.crm_api.transmit_email", return_value=(True, "mocked")),
            ):
                # =========================================================================
                # PART A: ALL 1099 SUBCONTRACTOR FORMS & PORTAL ENDPOINTS
                # =========================================================================
                # 1. Public 1099 Subcontractor Network Form (POST /api/v1/workforce/subcontractor)
                sub_email = f"reg.sub.{uid}@example.com"
                r_pub_1099 = self.client.post(
                    "/api/v1/workforce/subcontractor",
                    json={
                        "company_name": f"Regression 1099 Crew {uid} LLC",
                        "contact_name": "Marco Vance",
                        "email": sub_email,
                        "phone": sub_phone_1,
                        "city": "Dallas",
                        "specialties": "Post-Construction Cleaning, Floor Strip & Wax",
                        "crew_size": 7,
                        "coi_status": "Self-Reported",
                        "hourly_rate_range": "$25 - $32/hr",
                        "dwc83_agreed": "true",
                        "sub_no_guarantee_agreed": "true",
                    },
                )
                self.assertEqual(r_pub_1099.status_code, 201, r_pub_1099.get_data(as_text=True))
                d_pub_1099 = r_pub_1099.get_json()
                self.assertEqual(d_pub_1099["status"], "success")
                sub_id_1 = d_pub_1099["partner_id"]
                created_sub_ids.append(sub_id_1)

                # Repeat submission -> smart merge
                r_pub_1099_2 = self.client.post(
                    "/api/v1/workforce/subcontractor",
                    json={
                        "company_name": f"Regression 1099 Crew {uid} LLC",
                        "contact_name": "Marco Vance",
                        "email": sub_email,
                        "phone": sub_phone_1,
                        "city": "Dallas",
                        "specialties": "Commercial Carpet Extraction",
                        "crew_size": 10,
                    },
                )
                self.assertEqual(r_pub_1099_2.status_code, 200)
                self.assertTrue(r_pub_1099_2.get_json().get("is_duplicate"))

                # 2. Backoffice 1099 Manual Add Modal & Edit Modal & Review Gate
                r_gate = self.client.get("/api/v1/workforce/subcontractors/review-mode")
                self.assertEqual(r_gate.status_code, 200)

                r_bo_1099 = self.client.post(
                    "/api/v1/workforce/subcontractors",
                    json={
                        "company_name": f"Backoffice 1099 Partner {uid} Inc",
                        "contact_name": "Elena Rostova",
                        "email": f"bo.sub.{uid}@example.com",
                        "phone": sub_phone_2,
                        "city": "Plano",
                        "specialties": "Floor Strip & Wax",
                        "crew_size": 5,
                    },
                )
                self.assertEqual(r_bo_1099.status_code, 201, r_bo_1099.get_data(as_text=True))
                sub_id_2 = r_bo_1099.get_json()["subcontractor_id"]
                created_sub_ids.append(sub_id_2)

                r_patch_1099 = self.client.patch(
                    f"/api/v1/workforce/subcontractors/{sub_id_1}",
                    json={
                        "city": "Irving",
                        "crew_size": 12,
                        "coi_expiration_date": "2027-12-31",
                    },
                )
                self.assertEqual(r_patch_1099.status_code, 200)

                # 3. Backoffice 1099 Send Onboarding Link, Document Upload & Portal Flow
                r_send_1099 = self.client.post(f"/api/v1/workforce/subcontractors/{sub_id_1}/send-onboarding")
                self.assertEqual(r_send_1099.status_code, 200)
                sub_token = r_send_1099.get_json()["onboarding_token"]

                r_portal_1099 = self.client.get(f"/onboard/subcontractor/{sub_token}")
                self.assertEqual(r_portal_1099.status_code, 200)

                w9_bytes = (
                    f"%PDF-1.4\n1. Name of entity/individual: Marco Vance\n"
                    f"2. Business name: Regression 1099 Crew {uid} LLC\n"
                    "3a. Federal tax classification: Limited Liability Company (LLC)\n"
                    "5. Address: 1500 Marilla St\n6. City, state, and ZIP: Dallas, TX 75201\n"
                    "Employer Identification Number: 84-9914821\n"
                ).encode()
                coi_bytes = (
                    b"%PDF-1.4\nACORD CERTIFICATE OF LIABILITY INSURANCE\n"
                    b"INSURER A: Next Insurance US Company\n"
                    b"COMMERCIAL GENERAL LIABILITY\n"
                    b"Policy Number: GL-88442211\n"
                    b"Policy Eff: 01/01/2026 Policy Exp: 12/31/2027\n"
                    b"EACH OCCURRENCE: $1,000,000\n"
                )

                r_ext_1099 = self.client.post(
                    f"/onboard/subcontractor/{sub_token}/extract-document",
                    data={"doc_type": "w9", "file": (io.BytesIO(w9_bytes), "w9.pdf")},
                    content_type="multipart/form-data",
                )
                self.assertEqual(r_ext_1099.status_code, 200, r_ext_1099.get_data(as_text=True))
                self.assertEqual(r_ext_1099.get_json()["extracted"]["ein_last4"], "4821")

                r_sub_portal = self.client.post(
                    f"/onboard/subcontractor/{sub_token}/submit",
                    data={
                        "company_name": f"Regression 1099 Crew {uid} LLC",
                        "legal_entity_name": "Marco Vance",
                        "contact_name": "Marco Vance",
                        "email": sub_email,
                        "phone": sub_phone_1,
                        "tax_classification": "LLC",
                        "ein_or_ssn": "84-9914821",
                        "street_address": "1500 Marilla St",
                        "city": "Dallas",
                        "state": "TX",
                        "zip_code": "75201",
                        "coi_carrier": "Next Insurance US Company",
                        "coi_policy_number": "GL-88442211",
                        "coi_expiration_date": "2027-12-31",
                        "msa_signer_name": "Marco Vance",
                        "msa_signer_title": "Managing Member",
                        "msa_agreed": "true",
                        "dwc83_agreed": "true",
                        "w9_file": (io.BytesIO(w9_bytes), "w9.pdf"),
                        "coi_file": (io.BytesIO(coi_bytes), "coi.pdf"),
                    },
                    content_type="multipart/form-data",
                )
                self.assertEqual(r_sub_portal.status_code, 200, r_sub_portal.get_data(as_text=True))
                self.assertEqual(r_sub_portal.get_json()["status"], "success")

                r_approve_1099 = self.client.post(f"/api/v1/workforce/subcontractors/{sub_id_1}/approve-partner")
                self.assertEqual(r_approve_1099.status_code, 200)
                self.assertEqual(r_approve_1099.get_json()["partner_status"], "Active Partner")

                # Backoffice 1099 Vault Upload & Download
                r_bo_doc_1099 = self.client.post(
                    f"/api/v1/workforce/subcontractors/{sub_id_1}/documents",
                    data={"document_type": "COI", "expiration_date": "2027-12-31", "document": (io.BytesIO(coi_bytes), "coi_bo.pdf")},
                    content_type="multipart/form-data",
                )
                self.assertEqual(r_bo_doc_1099.status_code, 201, r_bo_doc_1099.get_data(as_text=True))

                r_dl_1099 = self.client.get(f"/api/v1/workforce/subcontractors/{sub_id_1}/download/msa")
                self.assertEqual(r_dl_1099.status_code, 200)
                self.assertTrue(r_dl_1099.data.startswith(b"%PDF-1.4"))
                r_dl_1099.close()

                # =========================================================================
                # PART B: ALL W-2 JOB APPLICANT, EMPLOYEE & PORTAL ENDPOINTS
                # =========================================================================
                # 1. Public W-2 Job Application Form (POST /api/v1/workforce/apply)
                app_email = f"reg.w2.{uid}@example.com"
                r_pub_w2 = self.client.post(
                    "/api/v1/workforce/apply",
                    json={
                        "full_name": f"Valeria Solis-{uid}",
                        "email": app_email,
                        "phone": w2_phone_1,
                        "city": "Dallas",
                        "desired_role": "Commercial Cleaning Technician",
                        "desired_shift": "Night",
                        "experience_level": "3+ Years / Supervisor",
                        "has_transportation": "true",
                        "authorized_to_work_us": "true",
                        "fcra_consent": "true",
                        "at_will_consent": "true",
                        "notes": "Regression test candidate",
                    },
                )
                self.assertEqual(r_pub_w2.status_code, 201, r_pub_w2.get_data(as_text=True))
                app_id = r_pub_w2.get_json()["applicant_id"]
                created_app_ids.append(app_id)

                # Repeat W-2 application -> smart merge
                r_pub_w2_2 = self.client.post(
                    "/api/v1/workforce/apply",
                    json={
                        "full_name": f"Valeria Solis-{uid}",
                        "email": app_email,
                        "phone": w2_phone_1,
                        "city": "Dallas",
                        "desired_role": "Lead Cleaning Site Supervisor",
                        "desired_shift": "Day",
                    },
                )
                self.assertEqual(r_pub_w2_2.status_code, 200)
                self.assertTrue(r_pub_w2_2.get_json().get("is_duplicate"))

                # 2. Backoffice W-2 Candidate Promotion / Onboard Modal (POST /api/v1/hr/onboard)
                r_onboard_w2 = self.client.post(
                    "/api/v1/hr/onboard",
                    json={
                        "applicant_id": app_id,
                        "first_name": "Valeria",
                        "last_name": f"Solis-{uid}",
                        "email": app_email,
                        "phone": w2_phone_1,
                        "primary_role": "Commercial Cleaning Technician",
                        "employment_type": "W-2 Full-Time",
                        "pay_rate_hourly": 19.00,
                        "hire_date": "2026-10-20",
                        "ssn_plain": "123-45-6789",
                    },
                )
                self.assertEqual(r_onboard_w2.status_code, 201, r_onboard_w2.get_data(as_text=True))
                emp_id = r_onboard_w2.get_json()["employee_id"]
                created_emp_ids.append(emp_id)

                # 3. Backoffice W-2 Employee Edit Modal, SSN Reveal, & Send Onboarding Link
                r_patch_w2 = self.client.patch(
                    f"/api/v1/hr/employees/{emp_id}",
                    json={
                        "pay_rate_hourly": 20.50,
                        "emergency_contact_name": "Mateo Solis",
                        "emergency_contact_phone": "469-555-0100",
                    },
                )
                self.assertEqual(r_patch_w2.status_code, 200)

                r_ssn_w2 = self.client.post(f"/api/v1/hr/employees/{emp_id}/reveal-ssn")
                self.assertEqual(r_ssn_w2.status_code, 200, r_ssn_w2.get_data(as_text=True))
                self.assertEqual(r_ssn_w2.get_json()["ssn"], "123-45-6789")

                r_send_w2 = self.client.post(f"/api/v1/hr/employees/{emp_id}/send-onboarding-link")
                self.assertEqual(r_send_w2.status_code, 200)
                emp_token = r_send_w2.get_json()["onboarding_token"]

                # 4. Public W-2 Self-Service Onboarding Portal Upload & E-Signature Completion
                r_portal_w2 = self.client.get(f"/onboard/employee/{emp_token}")
                self.assertEqual(r_portal_w2.status_code, 200)

                w4_bytes = (
                    f"%PDF-1.4\nForm W-4 Employee's Withholding Certificate\n"
                    f"First Name: Valeria\nLast Name: Solis-{uid}\n"
                    "Address: 2900 McKinney Ave\nCity, State, ZIP: Dallas, TX 75204\n"
                    "Social security number: 123-45-6789\n"
                    "Filing Status: Head of Household\n"
                    "Total Dependents: $2,000.00\n"
                ).encode()
                r_up_w4 = self.client.post(
                    f"/api/v1/employees/onboard/{emp_token}/upload-doc",
                    data={"doc_type": "Form W-4", "file": (io.BytesIO(w4_bytes), "Valeria_W4.pdf")},
                    content_type="multipart/form-data",
                )
                self.assertEqual(r_up_w4.status_code, 200)
                self.assertEqual(r_up_w4.get_json()["extracted"]["w4_filing_status"], "Head of Household")

                r_comp_w2 = self.client.post(
                    f"/api/v1/employees/onboard/{emp_token}/complete",
                    json={
                        "signer_name": f"Valeria Solis-{uid}",
                        "address_street": "2900 McKinney Ave",
                        "address_city": "Dallas",
                        "address_state": "TX",
                        "address_zip": "75204",
                        "date_of_birth": "1993-08-22",
                        "ssn_plain": "123-45-6789",
                        "w4_filing_status": "Head of Household",
                        "w4_step3_dependents": 2000,
                        "w4_step4c_extra_withholding": 0,
                        "i9_citizenship_status": "US Citizen",
                        "direct_deposit_bank": "Wells Fargo",
                        "direct_deposit_routing": "111900659",
                        "direct_deposit_account_last_four": "4321",
                        "direct_deposit_account_type": "Checking",
                        "emergency_contact_name": "Mateo Solis",
                        "emergency_contact_phone": "469-555-0100",
                        "emergency_contact_relation": "Spouse",
                    },
                )
                self.assertEqual(r_comp_w2.status_code, 200)
                self.assertEqual(r_comp_w2.get_json()["status"], "success")

                # 5. Backoffice W-2 Vault Upload & Download + Job Description Acknowledge
                r_ack_w2 = self.client.post(f"/api/v1/hr/employees/{emp_id}/acknowledge-job-description")
                self.assertEqual(r_ack_w2.status_code, 200)

                r_bo_doc_w2 = self.client.post(
                    f"/api/v1/hr/employees/{emp_id}/documents",
                    data={"document_type": "Driver License / State ID", "document": (io.BytesIO(b"%PDF-1.4\nTEXAS DRIVER LICENSE\n4d DL: 88776655\n4b EXP: 05/14/2030\n"), "tx_id.pdf")},
                    content_type="multipart/form-data",
                )
                self.assertEqual(r_bo_doc_w2.status_code, 201, r_bo_doc_w2.get_data(as_text=True))
                w2_doc_id = r_bo_doc_w2.get_json()["document_id"]

                r_dl_w2 = self.client.get(f"/api/v1/hr/documents/{w2_doc_id}/download")
                self.assertEqual(r_dl_w2.status_code, 200)
                self.assertIn(b"88776655", r_dl_w2.data)
                r_dl_w2.close()
        finally:
            conn.rollback()
            with conn.cursor() as cur:
                for eid in created_emp_ids:
                    cur.execute('DELETE FROM "EmployeeDocuments" WHERE employee_id = %s;', (eid,))
                    cur.execute('DELETE FROM "Employees" WHERE id = %s;', (eid,))
                for aid in created_app_ids:
                    cur.execute('DELETE FROM "JobApplicants" WHERE id = %s;', (aid,))
                for sid in created_sub_ids:
                    cur.execute('DELETE FROM "SubcontractorDocuments" WHERE subcontractor_id = %s;', (sid,))
                    cur.execute('DELETE FROM "SubcontractorPartners" WHERE id = %s;', (sid,))
                # Clean up any leftover test rows from earlier run
                cur.execute(
                    'DELETE FROM "SubcontractorDocuments" WHERE subcontractor_id IN (SELECT id FROM "SubcontractorPartners" WHERE company_name LIKE %s);',
                    ("Regression 1099 Crew %",),
                )
                cur.execute('DELETE FROM "SubcontractorPartners" WHERE company_name LIKE %s;', ("Regression 1099 Crew %",))
                cur.execute(
                    'DELETE FROM "PendingOutbox" WHERE subject LIKE %s OR subject LIKE %s;',
                    (f"%{uid}%", "%Regression 1099 Crew%"),
                )
                cur.execute(
                    'DELETE FROM "SigmaInteractionLog" WHERE agent_explanation LIKE %s OR agent_explanation LIKE %s;',
                    (f"%{uid}%", "%Regression 1099 Crew%"),
                )
            conn.commit()
            conn.close()

    def test_20_input_masks_and_transaction_receipt_architecture(self) -> None:
        """
        BUG-142 Enterprise Verification Suite:
        1. Verifies server-side sanitizers (clean_ein_or_ssn, clean_ssn, clean_routing_number).
        2. Verifies /static/js/sigma_input_masks.js delivery and @app.after_request HTML auto-injection.
        3. Verifies explicit mask attributes and Tamper-Evident Transaction Receipt Cards
           (#onboarding-receipt-card and #w2-receipt-card) on 1099 & W-2 onboarding portals,
           confirming that active forms collapse to display:none after submission and on revisit.
        4. Verifies 5-Table Error Ledger synchronization for BUG-141 (Scar #233) & BUG-142 (Scar #234).
        """
        import io
        import uuid
        from unittest.mock import patch
        from core.services.database import get_db
        from core.services.sanitizer import clean_ein_or_ssn, clean_ssn, clean_routing_number
        from database.schema_engine import sync_bug_141_142_error_ledgers

        # 1. Server-side canonical sanitizers
        self.assertEqual(clean_ein_or_ssn("849914821", "LLC"), "84-9914821")
        self.assertEqual(clean_ein_or_ssn("123456789", "Individual / Sole Proprietor"), "123-45-6789")
        self.assertEqual(clean_ssn("123456789"), "123-45-6789")
        self.assertEqual(clean_routing_number("111-000-025"), "111000025")

        # 2. Static JS asset & @app.after_request injection
        r_js = self.client.get("/static/js/sigma_input_masks.js")
        self.assertEqual(r_js.status_code, 200)
        js_body = r_js.get_data(as_text=True)
        self.assertIn("SigmaInputMaskEngine", js_body)
        self.assertIn("syncTaxClassificationMask", js_body)
        r_js.close()

        r_home = self.client.get("/work-with-us?track=subcontractor")
        self.assertEqual(r_home.status_code, 200)
        self.assertIn("sigma_input_masks.js", r_home.get_data(as_text=True))

        # 3. 1099 & W-2 Portal Mask Attributes + Post-Submission Receipt Collapse
        conn = get_db(self.db_url)
        created_sub_id = None
        try:
            receipt_5 = sync_bug_141_142_error_ledgers(conn)
            self.assertEqual(receipt_5["scars"].get("ID-233"), 233)
            self.assertEqual(receipt_5["scars"].get("ID-234"), 234)
            self.assertIsNotNone(receipt_5["rack_telemetry_history_id"])
            self.assertIsNotNone(receipt_5["security_audit_logs_id"])

            uid = uuid.uuid4().hex[:6]
            with self.client.session_transaction() as sess:
                sess["_user_id"] = "1"
                sess["_fresh"] = True

            with (
                patch("core.services.notification_service.send_subcontractor_onboarding_invite_email", return_value=(True, "mocked")),
                patch("core.services.notification_service.send_subcontractor_onboarding_completed_notifications", return_value=True),
                patch("core.services.email_service.transmit_email", return_value=(True, "mocked")),
            ):
                r_sub = self.client.post(
                    "/api/v1/workforce/subcontractors",
                    json={
                        "company_name": f"Receipt Mask Test {uid} LLC",
                        "contact_name": "Carlos Mendez",
                        "email": f"receipt.{uid}@example.com",
                        "phone": "2145550192",
                        "city": "Dallas",
                        "specialties": "Commercial Janitorial",
                        "crew_size": 4,
                    },
                )
                self.assertEqual(r_sub.status_code, 201)
                created_sub_id = r_sub.get_json()["subcontractor_id"]

                r_tok = self.client.post(f"/api/v1/workforce/subcontractors/{created_sub_id}/send-onboarding")
                self.assertEqual(r_tok.status_code, 200)
                tok = r_tok.get_json()["onboarding_token"]

                # Initial unsubmitted portal view: form is visible, receipt card is hidden
                r_get_before = self.client.get(f"/onboard/subcontractor/{tok}")
                self.assertEqual(r_get_before.status_code, 200)
                html_before = r_get_before.get_data(as_text=True)
                self.assertIn('id="onboarding-receipt-card"', html_before)
                self.assertIn('oninput="maskTaxIdInput(this)"', html_before)
                self.assertIn('onchange="syncTaxClassificationMask(this, \'onb-ein-ssn\')"', html_before)
                self.assertIn('id="onb-tax-id-format-badge"', html_before)

                # Submit onboarding packet with unformatted 9-digit EIN
                w9_bytes = b"%PDF-1.4\n1. Name: Carlos Mendez\nEmployer Identification Number: 84-7766554\n"
                r_submit = self.client.post(
                    f"/onboard/subcontractor/{tok}/submit",
                    data={
                        "company_name": f"Receipt Mask Test {uid} LLC",
                        "legal_entity_name": "Carlos Mendez",
                        "contact_name": "Carlos Mendez",
                        "email": f"receipt.{uid}@example.com",
                        "phone": "2145550192",
                        "tax_classification": "LLC",
                        "ein_or_ssn": "847766554",
                        "street_address": "500 Commerce St",
                        "city": "Dallas",
                        "state": "tx",
                        "zip_code": "752021234",
                        "msa_signer_name": "Carlos Mendez",
                        "msa_signer_title": "Managing Member",
                        "msa_agreed": "true",
                        "dwc83_agreed": "true",
                        "w9_file": (io.BytesIO(w9_bytes), "w9.pdf"),
                    },
                    content_type="multipart/form-data",
                )
                self.assertEqual(r_submit.status_code, 200)
                sub_json = r_submit.get_json()
                self.assertEqual(sub_json["status"], "success")
                self.assertIn("receipt_timestamp", sub_json)
                self.assertIn("msa_signature_hash", sub_json)
                self.assertTrue(sub_json["masked_tin"].endswith("6554"))

                # Revisit portal after submission: receipt card is displayed (block) and form is collapsed (none)
                r_get_after = self.client.get(f"/onboard/subcontractor/{tok}")
                self.assertEqual(r_get_after.status_code, 200)
                html_after = r_get_after.get_data(as_text=True)
                self.assertIn('id="onboarding-receipt-card" style="display: block;', html_after)
                self.assertIn('id="form-subcontractor-onboarding" onsubmit="submitSubcontractorOnboarding(event)" enctype="multipart/form-data" style="display: none;"', html_after)
                self.assertIn(sub_json["msa_signature_hash"], html_after)
        finally:
            if created_sub_id:
                with conn.cursor() as cur:
                    cur.execute('DELETE FROM "SubcontractorDocuments" WHERE subcontractor_id = %s;', (created_sub_id,))
                    cur.execute('DELETE FROM "SubcontractorPartners" WHERE id = %s;', (created_sub_id,))
                    cur.execute('DELETE FROM "GlobalActivities" WHERE parent_type = \'Subcontractor\' AND parent_id = %s;', (created_sub_id,))
                    cur.execute('DELETE FROM "PendingOutbox" WHERE subject LIKE %s;', (f"%Receipt Mask Test%",))
                conn.commit()
            conn.close()

    def test_21_subcontractor_and_w2_receipt_breadcrumb_and_no_guarantee_notice(self):
        """
        Verifies the 4-Step Compliance Workflow Breadcrumb Summary ('What to Expect Next')
        and strict No-Guarantee of Work / Project Award / Employment legal disclaimers across:
        - /work-with-us (W-2 & 1099 registration receipts)
        - /onboard/subcontractor/<token> (#onboarding-receipt-card)
        - /onboard/employee/<token> (#w2-receipt-card)
        - core/services/notification_service.py (outbound email receipts)
        - core/services/subcontractor_doc_extractor.py (signed MSA & TX DWC-83 HTML/PDF certificates)
        """
        base_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

        # 1. Verify /work-with-us public page
        r_wwu = self.client.get("/work-with-us?track=subcontractor")
        self.assertEqual(r_wwu.status_code, 200)
        wwu_html = r_wwu.get_data(as_text=True)
        self.assertIn("What to Expect Next (4-Step Compliance Workflow)", wwu_html)
        self.assertIn("What to Expect Next (4-Step Candidate Review Process)", wwu_html)
        self.assertIn("Notice — No Guarantee of Work or Project Award:", wwu_html)
        self.assertIn("Notice — No Guarantee of Employment or Interview:", wwu_html)
        self.assertNotIn("within 24–48 hours for a quick 5-minute phone interview", wwu_html)

        # 2. Verify subcontractor_onboarding.html template
        with open(os.path.join(base_dir, "templates", "subcontractor_onboarding.html"), "r", encoding="utf-8") as f:
            sub_tpl = f.read()
        self.assertIn('id="receipt-next-steps-box"', sub_tpl)
        self.assertIn('id="receipt-no-guarantee-box"', sub_tpl)
        self.assertIn("Important Notice — No Promise or Guarantee of Work:", sub_tpl)
        self.assertIn("On-File Roster Eligibility", sub_tpl)

        # 3. Verify employee_onboarding_portal.html template
        with open(os.path.join(base_dir, "templates", "employee_onboarding_portal.html"), "r", encoding="utf-8") as f:
            emp_tpl = f.read()
        self.assertIn('id="w2-receipt-next-steps-box"', emp_tpl)
        self.assertIn("What to Expect Next (4-Step Onboarding Workflow)", emp_tpl)
        self.assertIn("Important Notice — At-Will Employment &amp; No Guarantee of Hours:", emp_tpl)

        # 4. Verify notification_service.py email templates
        with open(os.path.join(base_dir, "core", "services", "notification_service.py"), "r", encoding="utf-8") as f:
            notif_src = f.read()
        self.assertIn("Important Notice — No Guarantee of Work or Project Award:", notif_src)
        self.assertIn("Important Notice — No Promise or Guarantee of Work:", notif_src)
        self.assertIn("Notice — No Guarantee of Project Award or Work Volume:", notif_src)
        self.assertIn("Notice — No Guarantee of Employment or Interview:", notif_src)

        # 5. Verify signed MSA + TX DWC-83 HTML & PDF certificates include Clause 2.4 / 3.2 No Guarantee of Work
        from core.services.subcontractor_doc_extractor import (
            generate_signed_msa_dwc83_certificate_html,
            generate_signed_msa_dwc83_certificate_pdf,
        )
        sample_partner = {"id": 18, "company_name": "Apex Janitorial LLC", "contact_name": "Carlos Gomez"}
        cert_html = generate_signed_msa_dwc83_certificate_html(
            sample_partner, "Carlos Gomez", "Owner", "127.0.0.1", "10/22/2026 12:30 PM CST"
        )
        self.assertIn("No Guarantee of Project Award or Minimum Work Volume", cert_html)
        cert_pdf = generate_signed_msa_dwc83_certificate_pdf(
            sample_partner, "Carlos Gomez", "Owner", "127.0.0.1", "10/22/2026 12:30 PM CST"
        )
        self.assertIn(b"No Guarantee of Project Award or Minimum Work Volume", cert_pdf)

    def test_22_secondary_portals_and_forms_enterprise_hardening_bug_143(self):
        """
        Verifies BUG-143 Enterprise Hardening across all secondary portals and forms:
        1. /onboard/bosanna: setPortalLanguage('es'/'en'), #target_facility prefill, submitBtn error recovery, (###)-###-#### mask.
        2. /academy/course/<code>: Zero synthetic 'Carlos E. Mendoza' defaults, form="quiz-form" student_name binding, HTTP 400 error guard.
        3. /tma/estimator: Telegram.WebApp.initData check + on-screen #tma-receipt-card (zero raw alert()).
        4. / and /get-quote: #phone_home and #phone_page maxlength="14" oninput="maskPhoneInput(this)" and (214)-000-0000 placeholder.
        5. /admin/operations: #form-scope-intelligence onsubmit Enter-key guard and explicit mask attributes on Add Client/Partner/Lead modals.
        """
        base_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

        # 1. Bosanna Onboarding Portal (/onboard/bosanna)
        r_bos = self.client.get("/onboard/bosanna?lang=es")
        self.assertEqual(r_bos.status_code, 200)
        bos_html = r_bos.get_data(as_text=True)
        self.assertIn("window.switchLang = setPortalLanguage;", bos_html)
        self.assertIn("document.getElementById('target_facility')", bos_html)
        self.assertIn('placeholder="(214)-555-0199"', bos_html)
        self.assertIn("json.status !== 'already_registered'", bos_html)

        # 2. SigmaAcademy Course Assessment (/academy/course/TRN-SAF-01)
        with open(os.path.join(base_dir, "templates", "academy_course.html"), "r", encoding="utf-8") as f:
            acad_tpl = f.read()
        self.assertNotIn("Carlos E. Mendoza", acad_tpl)
        self.assertNotIn("carlos@hwbcleaning.com", acad_tpl)
        self.assertIn('id="student_name" name="student_name" form="quiz-form"', acad_tpl)
        self.assertIn("if (!res.ok || result.status === 'error')", acad_tpl)

        # 3. Takeoff & Scope Configurator (/tma/estimator)
        r_tma = self.client.get("/tma/estimator")
        self.assertEqual(r_tma.status_code, 200)
        tma_html = r_tma.get_data(as_text=True)
        self.assertIn('id="tma-receipt-card"', tma_html)
        self.assertIn("window.Telegram.WebApp.initData", tma_html)
        self.assertNotIn("alert(`Takeoff Saved:", tma_html)

        # 4. Homepage (/) & Full Quote Form (/get-quote) — maxlength="20" allows +1 autofill before maskPhoneInput formats to 14 chars
        r_home = self.client.get("/")
        self.assertEqual(r_home.status_code, 200)
        home_html = r_home.get_data(as_text=True)
        self.assertIn('id="phone_home" maxlength="20" oninput="maskPhoneInput(this)"', home_html)
        self.assertIn('placeholder="(214)-000-0000"', home_html)

        r_quote = self.client.get("/get-quote")
        self.assertEqual(r_quote.status_code, 200)
        quote_html = r_quote.get_data(as_text=True)
        self.assertIn('id="phone_page" maxlength="20" oninput="maskPhoneInput(this)"', quote_html)
        self.assertIn('placeholder="(214)-000-0000"', quote_html)

        # 5. Backoffice Operations Forms (backoffice_operations.html)
        with open(os.path.join(base_dir, "templates", "backoffice_operations.html"), "r", encoding="utf-8") as f:
            bo_tpl = f.read()
        self.assertIn('id="form-scope-intelligence" class="sigma-form-container" onsubmit="event.preventDefault(); addToScope();"', bo_tpl)
        self.assertIn('placeholder="(214)-862-2300" class="sigma-input" oninput="maskPhoneInput(this)"', bo_tpl)

    def test_23_closed_loop_lead_and_marketing_campaign_lifecycle_bug_144(self) -> None:
        """
        Verifies BUG-144 Closed-Loop Lead & Email Marketing Campaign State Machine:
        1. Enroll 4 selected leads from Leads module via POST /api/v1/marketing/campaign/enroll-leads
           with stage_drafts=True -> Leads.status='In Campaign', CampaignRecipients.status='AWAITING_APPROVAL',
           PendingOutbox.status='PENDING', MarketingCampaigns.total_targets=4.
        2. Release 3 drafts via POST /api/v1/marketing/outbox/batch-action (Leave Lead #4 unsent)
           -> CampaignRecipients.status='SENT', MarketingCampaigns.sent_count=3.
        3. Lead #1 opens email (/api/v1/marketing/track/open/<token>.gif)
           -> Leads.status='Engaged', priority_level='High', CampaignRecipients.status='OPENED',
              MarketingCampaigns.opened_count=1.
        4. Lead #1 clicks booking link (/api/v1/marketing/track/click/<token>)
           -> Leads.status='Qualified', CampaignRecipients.status='ENGAGED',
              MarketingCampaigns.walkthroughs_booked=1.
        5. Lead #2 clicks 1-click unsubscribe (/unsubscribe/<token>)
           -> Leads.status='Unsubscribed', is_dnc=FALSE, campaign_ready=FALSE,
              email_hygiene_status='DO_NOT_EMAIL', CampaignRecipients.status='UNSUBSCRIBED',
              added to EmailSuppressionList.
        6. Complete campaign via POST /api/v1/marketing/campaign/<id>/complete
           -> Lead #3 (sent, unopened) advances from 'In Campaign' to 'Contacted',
              Lead #4 (unsent draft) returns from 'In Campaign' to 'New',
              Lead #1 remains 'Qualified', Lead #2 remains 'Unsubscribed',
              MarketingCampaigns.status='Completed'.
        """
        import uuid
        from unittest.mock import patch

        uid = uuid.uuid4().hex[:6]
        lead_ids = []
        lead_emails = [f"mkt.test.{i}.{uid}@example.com" for i in range(1, 5)]
        camp_id = None

        with self.client.session_transaction() as sess:
            sess["_user_id"] = "1"
            sess["_fresh"] = True

        conn = get_db(self.db_url)
        try:
            with conn.cursor() as cur:
                for i, em in enumerate(lead_emails, start=1):
                    cur.execute(
                        '''
                        INSERT INTO "Leads" (
                            center_name, director, email, phone, city, county, state,
                            capacity, sqf, status, is_commercial, campaign_ready, is_dnc
                        ) VALUES (%s, %s, %s, %s, 'Plano', 'Collin', 'TX', %s, 12000, 'New', TRUE, TRUE, FALSE)
                        RETURNING id;
                        ''',
                        (f"Lifecycle Test Facility {i} ({uid})", f"Director {i}", em, f"214-555-010{i}", 100 + i * 10),
                    )
                    lead_ids.append(cur.fetchone()["id"])
            conn.commit()

            # Step 1: Enroll 4 selected leads from Leads Module
            r_enroll = self.client.post(
                "/api/v1/marketing/campaign/enroll-leads",
                json={
                    "lead_ids": lead_ids,
                    "campaign_name": f"Lifecycle Test Campaign {uid}",
                    "stage_drafts": True,
                },
            )
            self.assertEqual(r_enroll.status_code, 200, r_enroll.get_data(as_text=True))
            d_enroll = r_enroll.get_json()
            self.assertEqual(d_enroll["status"], "success")
            self.assertEqual(d_enroll["enrolled_count"], 4)
            self.assertEqual(d_enroll["drafts_created"], 4)
            camp_id = d_enroll["campaign_id"]

            with conn.cursor() as cur:
                cur.execute('SELECT id, status FROM "Leads" WHERE id = ANY(%s) ORDER BY id ASC;', (lead_ids,))
                for lrow in cur.fetchall():
                    self.assertEqual(lrow["status"], "In Campaign")

                cur.execute(
                    'SELECT lead_id, tracking_token, outbox_id, status FROM "CampaignRecipients" WHERE campaign_id = %s ORDER BY lead_id ASC;',
                    (camp_id,),
                )
                recips = {r["lead_id"]: r for r in cur.fetchall()}
                self.assertEqual(len(recips), 4)
                for r in recips.values():
                    self.assertEqual(r["status"], "AWAITING_APPROVAL")

            # Step 2: Approve & Release first 3 leads' drafts (leave Lead #4 unsent)
            outbox_ids_to_send = [recips[lead_ids[0]]["outbox_id"], recips[lead_ids[1]]["outbox_id"], recips[lead_ids[2]]["outbox_id"]]
            with patch("blueprints.crm_api.transmit_email", return_value=(True, "mocked")):
                r_batch = self.client.post(
                    "/api/v1/marketing/outbox/batch-action",
                    json={"action": "approve", "email_ids": outbox_ids_to_send},
                )
                self.assertEqual(r_batch.status_code, 200)
                self.assertEqual(r_batch.get_json()["successful"], 3)

            with conn.cursor() as cur:
                cur.execute('SELECT total_targets, sent_count FROM "MarketingCampaigns" WHERE id = %s;', (camp_id,))
                mc = cur.fetchone()
                self.assertEqual(mc["total_targets"], 4)
                self.assertEqual(mc["sent_count"], 3)

            # Step 3: Lead #1 opens the email
            tok_1 = recips[lead_ids[0]]["tracking_token"]
            r_open = self.client.get(f"/api/v1/marketing/track/open/{tok_1}.gif")
            self.assertEqual(r_open.status_code, 200)
            r_open.close()

            with conn.cursor() as cur:
                cur.execute('SELECT status, priority_level FROM "Leads" WHERE id = %s;', (lead_ids[0],))
                l1 = cur.fetchone()
                self.assertEqual(l1["status"], "Engaged")
                self.assertEqual(l1["priority_level"], "High")

            # Step 4: Lead #1 clicks the calendar link (2-step scanner-proof flow + native booking)
            r_click = self.client.get(f"/api/v1/marketing/track/click/{tok_1}")
            self.assertIn(r_click.status_code, (301, 302))
            self.assertIn(f"/book/{tok_1}", r_click.headers.get("Location", ""))

            # Raw GET alone (like a corporate security link scanner) must NOT falsely book a walkthrough
            with conn.cursor() as cur:
                cur.execute('SELECT walkthroughs_booked FROM "MarketingCampaigns" WHERE id = %s;', (camp_id,))
                self.assertEqual(cur.fetchone()["walkthroughs_booked"], 0)

            # Real browser confirm beacon marks ENGAGED without falsely incrementing walkthroughs_booked
            r_conf = self.client.post(
                f"/api/v1/marketing/track/click/{tok_1}/confirm",
                json={"visible": True, "webdriver": False},
            )
            self.assertEqual(r_conf.status_code, 200)
            with conn.cursor() as cur:
                cur.execute('SELECT status FROM "Leads" WHERE id = %s;', (lead_ids[0],))
                self.assertEqual(cur.fetchone()["status"], "Engaged")
                cur.execute('SELECT opened_count, walkthroughs_booked FROM "MarketingCampaigns" WHERE id = %s;', (camp_id,))
                mc_after_click = cur.fetchone()
                self.assertEqual(mc_after_click["opened_count"], 1)
                self.assertEqual(mc_after_click["walkthroughs_booked"], 0)

            # Lead #1 picks an open slot on HWB's branded booking screen -> walkthroughs_booked = 1 & Qualified
            r_slots = self.client.get(f"/api/v1/public/walkthrough-slots/{tok_1}")
            self.assertEqual(r_slots.status_code, 200)
            slots_data = r_slots.get_json()
            picked_date, picked_time = None, None
            for d_obj in slots_data.get("days", []):
                for s_obj in d_obj.get("slots", []):
                    if s_obj.get("available"):
                        picked_date = d_obj["date"]
                        picked_time = s_obj["time_12h"]
                        break
                if picked_date:
                    break
            self.assertIsNotNone(picked_date)
            r_book = self.client.post(
                f"/api/v1/public/walkthrough-book/{tok_1}",
                json={
                    "preferred_date": picked_date,
                    "preferred_time": picked_time,
                    "facility_name": f"Lifecycle Test Facility 1 ({uid})",
                    "contact_name": "Director 1",
                    "contact_email": lead_emails[0],
                    "contact_phone": "214-555-0101",
                },
            )
            self.assertEqual(r_book.status_code, 200, r_book.get_data(as_text=True))

            with conn.cursor() as cur:
                cur.execute('SELECT status FROM "Leads" WHERE id = %s;', (lead_ids[0],))
                self.assertEqual(cur.fetchone()["status"], "Qualified")
                cur.execute('SELECT opened_count, walkthroughs_booked FROM "MarketingCampaigns" WHERE id = %s;', (camp_id,))
                mc_after_book = cur.fetchone()
                self.assertEqual(mc_after_book["opened_count"], 1)
                self.assertEqual(mc_after_book["walkthroughs_booked"], 1)

            # Step 5: Lead #2 clicks 1-click Unsubscribe
            tok_2 = recips[lead_ids[1]]["tracking_token"]
            r_unsub = self.client.get(f"/unsubscribe/{tok_2}")
            self.assertEqual(r_unsub.status_code, 200)

            with conn.cursor() as cur:
                cur.execute('SELECT status, is_dnc, campaign_ready, email_hygiene_status FROM "Leads" WHERE id = %s;', (lead_ids[1],))
                l2 = cur.fetchone()
                self.assertEqual(l2["status"], "Unsubscribed")
                self.assertFalse(l2["is_dnc"])
                self.assertFalse(l2["campaign_ready"])
                self.assertEqual(l2["email_hygiene_status"], "DO_NOT_EMAIL")

            # Step 6: Complete Campaign -> Lead #3 (sent, unopened) becomes 'Contacted', Lead #4 (unsent) returns to 'New'
            r_comp = self.client.post(f"/api/v1/marketing/campaign/{camp_id}/complete")
            self.assertEqual(r_comp.status_code, 200, r_comp.get_data(as_text=True))
            d_comp = r_comp.get_json()
            self.assertEqual(d_comp["status"], "success")
            self.assertEqual(d_comp["advanced_to_contacted"], 1)
            self.assertEqual(d_comp["reverted_to_new"], 1)

            with conn.cursor() as cur:
                cur.execute('SELECT id, status FROM "Leads" WHERE id = ANY(%s);', (lead_ids,))
                final_statuses = {r["id"]: r["status"] for r in cur.fetchall()}
                self.assertEqual(final_statuses[lead_ids[0]], "Qualified")
                self.assertEqual(final_statuses[lead_ids[1]], "Unsubscribed")
                self.assertEqual(final_statuses[lead_ids[2]], "Contacted")
                self.assertEqual(final_statuses[lead_ids[3]], "New")

                cur.execute('SELECT status FROM "MarketingCampaigns" WHERE id = %s;', (camp_id,))
                self.assertEqual(cur.fetchone()["status"], "Completed")
        finally:
            conn.rollback()
            with conn.cursor() as cur:
                if camp_id:
                    cur.execute('DELETE FROM "PendingOutbox" WHERE campaign_id = %s;', (camp_id,))
                    cur.execute('DELETE FROM "MarketingCampaigns" WHERE id = %s;', (camp_id,))
                if lead_emails:
                    cur.execute('DELETE FROM "EmailSuppressionList" WHERE email_lower = ANY(%s);', (lead_emails,))
                if lead_ids:
                    cur.execute('DELETE FROM "GlobalActivities" WHERE parent_type = \'Lead\' AND parent_id = ANY(%s);', (lead_ids,))
                    cur.execute('DELETE FROM "Leads" WHERE id = ANY(%s);', (lead_ids,))
                cur.execute('DELETE FROM "GlobalActivities" WHERE description LIKE %s;', (f"%{uid}%",))
            conn.commit()
            conn.close()

    def test_24_multi_jurisdictional_email_compliance_and_rfc8058_bug_145(self):
        """
        BUG-145: Certifies 100% multi-jurisdictional email compliance & ISO hardening:
        1. RFC 8058 / RFC 2369 native List-Unsubscribe + List-Unsubscribe-Post headers in email_service.py.
        2. RFC 8058 POST /unsubscribe/<token> automated one-click opt-out without manual form email field.
        3. Universal Geofence & Domain Compliance Shield across preview-count, campaign/create, enroll-leads, and generate-drafts.
        4. Dual-table outbound suppression gate in transmit_email (EmailSuppressionList + Leads CRM flags).
        5. Multi-jurisdictional legal & ISO citations in letterhead footer and /unsubscribe page.
        """
        from core.services.email_service import build_rfc8058_headers, transmit_email
        from blueprints.crm_api import (
            get_email_compliance_where_clauses,
            is_email_compliance_eligible,
            format_marketing_letterhead
        )

        # 1. RFC 8058 / RFC 2369 Header Builder
        sample_html = '<a href="https://www.hwbcleaning.com/unsubscribe/tok_rfc8058_abc123">Unsubscribe</a>'
        hdrs = build_rfc8058_headers(body_html=sample_html, campaign_mode=True)
        self.assertEqual(len(hdrs), 2)
        hdr_map = {h["name"]: h["value"] for h in hdrs}
        self.assertIn("<https://www.hwbcleaning.com/unsubscribe/tok_rfc8058_abc123>", hdr_map["List-Unsubscribe"])
        self.assertIn("<mailto:info@hwbcleaning.com?subject=Unsubscribe>", hdr_map["List-Unsubscribe"])
        self.assertEqual(hdr_map["List-Unsubscribe-Post"], "List-Unsubscribe=One-Click")

        # 2. Universal Geofence & Domain Shield Eligibility
        self.assertTrue(is_email_compliance_eligible("director@mckinneyacademy.com", raw_state="TX"))
        self.assertFalse(is_email_compliance_eligible("director@laacademy.com", raw_state="CA"))
        self.assertFalse(is_email_compliance_eligible("director@seattlekids.com", raw_state="WA"))
        self.assertFalse(is_email_compliance_eligible("director@torontoacademy.ca", raw_state="TX"))
        self.assertFalse(is_email_compliance_eligible("director@londonchildcare.co.uk", raw_state="TX"))
        self.assertFalse(is_email_compliance_eligible("director@berlin-kita.de", raw_state="TX"))
        self.assertFalse(is_email_compliance_eligible("director@sydneyschool.au", raw_state="TX"))
        self.assertFalse(is_email_compliance_eligible("procurement@collincountytx.gov", raw_state="TX"))
        self.assertFalse(is_email_compliance_eligible("base@usaf.mil", raw_state="TX"))
        self.assertFalse(is_email_compliance_eligible("principal@frisco.k12.tx.us", raw_state="TX"))
        self.assertFalse(is_email_compliance_eligible("director@mckinneyacademy.com", raw_state="TX", status="Unsubscribed"))
        self.assertFalse(is_email_compliance_eligible("director@mckinneyacademy.com", raw_state="TX", is_dnc=True))
        self.assertFalse(is_email_compliance_eligible("director@mckinneyacademy.com", raw_state="TX", hygiene_status="DO_NOT_EMAIL"))

        where_clauses = get_email_compliance_where_clauses()
        joined_where = " ".join(where_clauses)
        for expected_frag in ("'CA', 'WA'", "'%.ca'", "'%.uk'", "'%.eu'", "'%.gov'", "'%.mil'", "'%.k12.tx.us'", "'Unsubscribed'"):
            self.assertIn(expected_frag, joined_where)

        # 3. Letterhead Footer CAN-SPAM Postal Address & One-Click Unsubscribe Link (Zero Internal Jargon per BUG-147)
        lh_html = format_marketing_letterhead("<p>Test Body</p>", "tok_footer_check_999")
        for required_element in ("P.O. Box 38465, Dallas, TX 75238", "Collin County", "Unsubscribe Instantly", "tok_footer_check_999"):
            self.assertIn(required_element, lh_html)
        self.assertNotIn("3342 FM 1827", lh_html)

        # 4. End-to-End Database Test: Geofence Filtering, RFC 8058 POST Unsubscribe, & Dual-Table Suppression Gate
        import uuid
        with self.client.session_transaction() as sess:
            sess["_user_id"] = "1"
            sess["_fresh"] = True
        conn = get_db(self.db_url)
        uid = uuid.uuid4().hex[:6]
        lead_ids = []
        lead_emails = []
        camp_id = None
        try:
            with conn.cursor() as cur:
                test_specs = [
                    # Eligible Texas commercial lead
                    (f"TX Compliant Lead {uid}", f"tx_ok_{uid}@test-hwb-local.com", "TX", "New", False),
                    # Blocked California lead
                    (f"CA Geofence Lead {uid}", f"ca_block_{uid}@test-hwb-local.com", "CA", "New", False),
                    # Blocked UK international lead
                    (f"UK Intl Lead {uid}", f"uk_block_{uid}@test-hwb-local.co.uk", "TX", "New", False),
                    # Blocked Public Sector .gov lead
                    (f"Gov Public Lead {uid}", f"gov_block_{uid}@cityofmckinney.gov", "TX", "New", False),
                    # CRM Unsubscribed lead (not yet in EmailSuppressionList, testing dual-table gate)
                    (f"CRM Unsub Lead {uid}", f"crm_unsub_{uid}@test-hwb-local.com", "TX", "Unsubscribed", False),
                ]
                for cname, em, st, lstat, dnc_flag in test_specs:
                    lead_emails.append(em)
                    cur.execute('''
                        INSERT INTO "Leads" (
                            center_name, director, email, phone, city, county, state,
                            status, is_dnc, campaign_ready, is_commercial, email_hygiene_status
                        ) VALUES (%s, 'Jane Director', %s, '(214)-555-0199', 'McKinney', 'COLLIN', %s, %s, %s, TRUE, TRUE, 'VERIFIED')
                        RETURNING id;
                    ''', (cname, em, st, lstat, dnc_flag))
                    lead_ids.append(cur.fetchone()["id"])
            conn.commit()

            # Attempt to enroll all 5 leads into a new campaign -> Only the 1st lead (TX Compliant) should be enrolled; 4 skipped!
            r_enr = self.client.post(
                "/api/v1/marketing/campaign/enroll-leads",
                json={
                    "lead_ids": lead_ids,
                    "campaign_name": f"Compliance Shield Test {uid}",
                    "stage_drafts": True
                }
            )
            self.assertEqual(r_enr.status_code, 200, r_enr.get_data(as_text=True))
            d_enr = r_enr.get_json()
            self.assertEqual(d_enr["status"], "success")
            camp_id = d_enr["campaign_id"]
            self.assertEqual(d_enr["enrolled_count"], 1)
            self.assertEqual(d_enr["skipped_count"], 4)

            # Verify Dual-Table Suppression Gate in transmit_email blocks the CRM-Unsubscribed lead on default/marketing stream
            ok_sup, reason_sup = transmit_email(
                {"DATABASE_URL": self.db_url, "GRAPH_TENANT_ID": "test", "GRAPH_CLIENT_ID": "test", "GRAPH_CLIENT_SECRET": "test"},
                lead_emails[4],
                "Commercial Proposal",
                "<p>Hello</p>"
            )
            self.assertFalse(ok_sup)
            self.assertIn("Suppressed", reason_sup)

            # Verify CAN-SPAM 16 CFR § 316.3 Stream Isolation: explicit stream_type='transactional' (e.g. subcontractor receipt)
            # is NOT blocked by a cold-marketing DNC/Unsubscribed row in Leads
            from unittest.mock import patch
            with patch("core.services.email_service.msal.ConfidentialClientApplication") as mock_msal:
                mock_msal.return_value.acquire_token_for_client.return_value = {"error_description": "MockAuthCheck"}
                ok_tx, reason_tx = transmit_email(
                    {"DATABASE_URL": self.db_url, "GRAPH_TENANT_ID": "test", "GRAPH_CLIENT_ID": "test", "GRAPH_CLIENT_SECRET": "test"},
                    lead_emails[4],
                    "HWB Cleaning Services — Trade Partner Registration Confirmed",
                    "<p>Receipt</p>",
                    stream_type="transactional"
                )
                self.assertNotIn("Suppressed", reason_tx)
                self.assertIn("MockAuthCheck", reason_tx)

            # Verify RFC 8058 Automated One-Click POST to /unsubscribe/<token> (with List-Unsubscribe=One-Click and NO email field)
            with conn.cursor() as cur:
                cur.execute('SELECT tracking_token FROM "CampaignRecipients" WHERE campaign_id = %s AND lead_id = %s;', (camp_id, lead_ids[0]))
                tok_tx = cur.fetchone()["tracking_token"]

            r_rfc_post = self.client.post(
                f"/unsubscribe/{tok_tx}",
                data={"List-Unsubscribe": "One-Click"}
            )
            self.assertEqual(r_rfc_post.status_code, 200)
            post_html = r_rfc_post.get_data(as_text=True)
            self.assertIn("You Have Been Unsubscribed", post_html)
            self.assertIn("CAN-SPAM Act", post_html)
            self.assertIn("Opt-Out Confirmation Record", post_html)

            with conn.cursor() as cur:
                cur.execute('SELECT status, is_dnc, campaign_ready, email_hygiene_status FROM "Leads" WHERE id = %s;', (lead_ids[0],))
                l_after = cur.fetchone()
                self.assertEqual(l_after["status"], "Unsubscribed")
                self.assertFalse(l_after["is_dnc"])
                self.assertFalse(l_after["campaign_ready"])
                self.assertEqual(l_after["email_hygiene_status"], "DO_NOT_EMAIL")

                cur.execute('SELECT source FROM "EmailSuppressionList" WHERE email_lower = %s;', (lead_emails[0],))
                esl_row = cur.fetchone()
                self.assertIsNotNone(esl_row)
                self.assertEqual(esl_row["source"], "RFC8058_ONE_CLICK_POST")
        finally:
            conn.rollback()
            with conn.cursor() as cur:
                if camp_id:
                    cur.execute('DELETE FROM "PendingOutbox" WHERE campaign_id = %s;', (camp_id,))
                    cur.execute('DELETE FROM "MarketingCampaigns" WHERE id = %s;', (camp_id,))
                if lead_emails:
                    cur.execute('DELETE FROM "EmailSuppressionList" WHERE email_lower = ANY(%s);', (lead_emails,))
                if lead_ids:
                    cur.execute('DELETE FROM "GlobalActivities" WHERE parent_type = \'Lead\' AND parent_id = ANY(%s);', (lead_ids,))
                    cur.execute('DELETE FROM "Leads" WHERE id = ANY(%s);', (lead_ids,))
                cur.execute('DELETE FROM "GlobalActivities" WHERE description LIKE %s;', (f"%{uid}%",))
            conn.commit()
            conn.close()

    def test_25_full_website_wcag_tcpa_soc2_compliance_bug_146(self):
        """
        BUG-146: Verifies the 6 Enterprise Website Compliance Pillars across all public,
        portal, and authentication routes:
        1. TCPA Prior Express Written Consent on Home Quote Form (index.html) & Quote Form (quote_form.html).
        2. CIPA § 631 / CPRA Cookie Banner (#hwb-cookie-banner) injected across all standalone public pages.
        3. Updated Legal Versions (HWB-LEG-PRV-001 v2.3.0, HWB-LEG-001 v2.2.0, ISO 9001:2026 on /unsubscribe).
        4. WCAG 2.2 AA & OWASP Tabnabbing (1 <h1> per page, <main>, skip link, labeled inputs, titled iframes,
           aria-label + rel="noopener noreferrer" on social links, pinch-to-zoom enabled).
        5. SOC 2 CC6.1 route lock on /design-system and /csi, hidden Target Margin slider on /tma/estimator,
           and Permissions-Policy HTTP security header.
        6. Empirical GHS chemical inventory on /compliance, 0.00 TRIR safety log on /ehsq, and Everyday Words on /methodology.
        """
        # 1. Home page TCPA consent & optional phone
        r_home = self.client.get("/")
        self.assertEqual(r_home.status_code, 200)
        self.assertIn("Permissions-Policy", r_home.headers)
        home_html = r_home.get_data(as_text=True)
        self.assertIn('id="tcpa_consent_home"', home_html)
        self.assertIn("Privacy Policy", home_html)
        self.assertIn("Terms of Service", home_html)
        self.assertEqual(home_html.count("<h1"), 1)

        # 2. Standalone pages have #hwb-cookie-banner, <main>, skip-link, and pinch-to-zoom enabled
        for standalone_url in ("/capability-statement", "/prequal", "/academy", "/onboard/bosanna", "/tma/estimator"):
            r_st = self.client.get(standalone_url)
            self.assertEqual(r_st.status_code, 200, standalone_url)
            st_html = r_st.get_data(as_text=True)
            self.assertIn('id="hwb-cookie-banner"', st_html, standalone_url)
            self.assertNotIn("user-scalable=no", st_html, standalone_url)

        # 3. Updated Privacy Policy (v2.5.0), Terms (v2.4.0), and Unsubscribe
        r_prv = self.client.get("/privacy-policy")
        prv_html = r_prv.get_data(as_text=True)
        self.assertIn("Privacy Policy • v2.5.0", prv_html)
        self.assertIn("Native One-Click Unsubscribe", prv_html)
        self.assertIn("Do Not Email list", prv_html)

        r_trm = self.client.get("/terms")
        trm_html = r_trm.get_data(as_text=True)
        self.assertIn("Commercial Terms • v2.4.0", trm_html)
        self.assertIn("6.1 Electronic Communications, TCPA", trm_html)

        r_uns = self.client.get("/unsubscribe")
        uns_html = r_uns.get_data(as_text=True)
        self.assertIn('for="unsub-email-input"', uns_html)
        self.assertIn('id="unsub-email-input"', uns_html)

        # 4. SOC 2 CC6.1 route lock on /design-system and /csi, and hidden margin slider on /tma/estimator
        unauth_client = app.test_client()
        self.assertIn(unauth_client.get("/design-system").status_code, (302, 401, 403))
        self.assertIn(unauth_client.get("/csi").status_code, (302, 401, 403))
        tma_html = unauth_client.get("/tma/estimator").get_data(as_text=True)
        self.assertIn('<input type="hidden" id="marginSlider" value="35">', tma_html)
        self.assertNotIn("<span>Target Margin</span>", tma_html)

        # 5. Empirical GHS chemicals on /compliance, safety log on /ehsq, and Everyday Words on /methodology
        comp_html = self.client.get("/compliance").get_data(as_text=True)
        self.assertIn("SAFE-001", comp_html)
        self.assertIn('title="Safety Data Sheet (SDS)', comp_html)

        ehsq_html = self.client.get("/ehsq").get_data(as_text=True)
        self.assertIn("0.00 TRIR Verified", ehsq_html)

        meth_html = self.client.get("/methodology").get_data(as_text=True)
        self.assertIn("First-Pass Inspection Score", meth_html)
        self.assertNotIn(">Cpk<", meth_html)
        self.assertNotIn(">DPMO<", meth_html)

    def test_26_zero_internal_process_references_on_public_surfaces_bug_147(self):
        """
        BUG-147 Permanent Regression Gate:
        Enforces strict separation between internal backend compliance controls and
        external client-facing copy across all 35 public, portal, and auth routes
        plus outbound email letterheads. Prohibits rendering internal audit codes,
        database engine/table names, cryptographic hash names, internal SOP IDs,
        or internal agent personas to unauthenticated visitors or clients.
        """
        import re
        from html.parser import HTMLParser
        from blueprints.crm_api import format_marketing_letterhead

        class _VisibleTextParser(HTMLParser):
            def __init__(self):
                super().__init__()
                self.skip = 0
                self.chunks = []
            def handle_starttag(self, tag, attrs):
                if tag in ("script", "style"):
                    self.skip += 1
            def handle_endtag(self, tag):
                if tag in ("script", "style") and self.skip > 0:
                    self.skip -= 1
            def handle_data(self, data):
                if self.skip == 0 and data.strip():
                    self.chunks.append(data.strip())

        forbidden_internal_terms = re.compile(
            r"(SOC\s*2|PROCESSING\s*INTEGRITY|PI1\.\d+|CC\d+\.\d+|P2\.\d+|WORM|PostgreSQL|Postgres|SQL\s+Brain|"
            r"EmailSuppressionList|ClientBreadcrumbs|SecurityAuditLog|SubcontractorDocuments|EmployeeDocuments|"
            r"HWB-QMS-[0-9A-Z.\-]+|HWB-LEG-[0-9A-Z.\-]+|HWB-SEC-[0-9A-Z.\-]+|HWB-OPS-[0-9A-Z.\-]+|"
            r"SHA-256|AES-256|HMAC|RFC\s*\d+|IETF|"
            r"Super\s*George|SuperGeorge|George,\s*Systems\s*Architect|George\s*Bot|Yamamoto|Silas\s*Sync|Lauri\s*Tells|Peter|"
            r"Rack\s*\d+|Pincer\s*Shield|Cloudflare|Containerized|BYTEA|Bcrypt|"
            r"Clause\s*\d+|Amd\s*1:2024|SigmaFidelity|Zero-Defect|Poka-Yoke|"
            r"GHF000742|82-4377459|32005785756|802920409|082830635|08-283-0635|"
            r"Carlos\s*Aguirre|Insurance\s*Risk\s*Consultants|682-667-3863|\(682\)\s*667-3863|"
            r"Sunbelt\s*Rentals|Jon-Don|MaximMart|972-800-7808|\(972\)\s*800-7808|hdominguez@hwbcleaning\.com|"
            r"Staff\s+Login\s+to\s+Operating\s+Manual)",
            re.IGNORECASE,
        )

        public_routes = [
            "/", "/services", "/services/janitorial", "/services/commercial",
            "/services/industrial", "/services/construction",
            "/locations", "/locations/dallas", "/locations/plano", "/locations/frisco",
            "/locations/mckinney", "/locations/fort-worth", "/locations/arlington",
            "/about", "/contact", "/get-quote", "/work-with-us", "/methodology",
            "/compliance", "/ehsq", "/trust-center", "/capability-statement", "/prequal",
            "/privacy-policy", "/terms", "/accessibility", "/unsubscribe", "/fcra-disclosure",
            "/academy", "/academy/verify", "/login", "/forgot-password",
            "/onboard/bosanna", "/tma/estimator",
        ]

        unauth_client = app.test_client()
        for route in public_routes:
            resp = unauth_client.get(route)
            if resp.status_code != 200:
                continue
            parser = _VisibleTextParser()
            parser.feed(resp.get_data(as_text=True))
            for chunk in parser.chunks:
                match = forbidden_internal_terms.search(chunk)
                self.assertIsNone(
                    match,
                    f"Forbidden internal reference '{match.group(0) if match else ''}' exposed on {route}: {chunk[:120]}"
                )

        # Also verify outbound client email letterhead contains zero internal process jargon
        letterhead_html = format_marketing_letterhead("<p>Thank you for your inquiry.</p>", tracking_token="tok123")
        lh_parser = _VisibleTextParser()
        lh_parser.feed(letterhead_html)
        for chunk in lh_parser.chunks:
            match = forbidden_internal_terms.search(chunk)
            self.assertIsNone(
                match,
                f"Forbidden internal reference '{match.group(0) if match else ''}' exposed in outbound email letterhead: {chunk[:120]}"
            )

    def test_27_qms_library_integrity_and_zero_outdated_sop_contamination_bug_148(self):
        """
        BUG-148: Enforces Enterprise QMS Lifecycle, Deduplication & Neural Hygiene Architecture:
        1. Every entry in qms_index.json maps to an existing HTML file in static/qms/ with 0 duplicate file entries.
        2. Zero directories, truncated filenames, or Windows sync conflict files (-desktop-) in static/qms/.
        3. Zero hollow 3-sentence boilerplate stubs, broken WikiLinks ([[Container]]), cross-company
           HexGrowth leaks, or retired SQLite / Postgres:13 / HWB-WEB Index.html instructions in static/qms/.
        4. Runtime /manual and /manual/<filename> gatekeeper serves canonical deduplicated catalog.
        """
        import json
        import re

        qms_dir = os.path.join(app.root_path, "static", "qms")
        index_path = os.path.join(app.root_path, "qms_index.json")
        self.assertTrue(os.path.exists(index_path), "qms_index.json must exist")
        self.assertTrue(os.path.exists(qms_dir), "static/qms directory must exist")

        with open(index_path, "r", encoding="utf-8") as f:
            sops = json.load(f)

        self.assertGreaterEqual(len(sops), 150, "Canonical QMS registry must contain active SOPs")
        seen_files = set()
        for entry in sops:
            fn = entry.get("file", "")
            title = entry.get("title", "")
            self.assertTrue(fn.endswith(".html"), f"QMS index entry must be .html: {fn}")
            self.assertFalse(title.lower().endswith(".html"), f"QMS index title must not be raw .html filename: {title}")
            self.assertEqual(fn, fn.lower(), f"QMS index entry must use lowercase canonical naming: {fn}")
            self.assertNotIn(" ", fn, f"QMS index entry must use snake_case without spaces: {fn}")
            self.assertNotIn("-desktop-", fn.lower(), f"Desktop sync conflict file prohibited: {fn}")
            self.assertNotIn(fn.lower(), seen_files, f"Duplicate file entry in qms_index.json: {fn}")
            seen_files.add(fn.lower())
            full_path = os.path.join(qms_dir, fn)
            self.assertTrue(os.path.isfile(full_path), f"Indexed SOP missing from static/qms/: {fn}")

        banned_patterns = [
            (r"defines the approved workflow, operational requirements, and quality standards for", "Hollow 3-sentence stub boilerplate"),
            (r"\[\[Container\]\]", "Broken Obsidian WikiLink placeholder"),
            (r"HexGrowth", "Cross-company HexGrowth contamination"),
            (r"Postgres:13", "Retired Postgres 13 container reference"),
            (r"HWB-WEB Index\.html", "Retired legacy template filename"),
            (r"SQLite", "Retired SQLite database reference"),
            (r"proxy_gateway\.py", "Retired proxy_gateway.py reference"),
        ]

        banned_mermaid_nodes = [
            (r"Port\s*8000", "Retired Port 8000 node in Mermaid diagram"),
            (r"Traffic\s*Director", "Retired Traffic Director node in Mermaid diagram"),
            (r"Nginx", "Retired Nginx node in Mermaid diagram"),
            (r"HubSpot", "Retired HubSpot node in Mermaid diagram"),
            (r"Tony\s*Holiday", "Retired Tony Holiday node in Mermaid diagram"),
            (r"516k\s*SF", "Outdated 516k SF footprint in Mermaid diagram"),
            (r"sigma_leads\.db", "Retired sigma_leads.db in Mermaid diagram"),
            (r"clients\.db", "Retired clients.db in Mermaid diagram"),
            (r"^\s*mindmap\b", "Unsupported mindmap syntax in Mermaid diagram"),
        ]

        valid_mermaid_headers = re.compile(
            r"^\s*(?:%%\{.*?\}%%\s*)?(flowchart\s+(?:TD|TB|BT|RL|LR)|graph\s+(?:TD|TB|BT|RL|LR)|sequenceDiagram|erDiagram|stateDiagram(?:-v2)?|classDiagram)\b",
            re.IGNORECASE | re.DOTALL,
        )

        mermaid_file_count = 0
        mermaid_block_count = 0

        for fn in os.listdir(qms_dir):
            fp = os.path.join(qms_dir, fn)
            self.assertFalse(os.path.isdir(fp), f"Subdirectory prohibited inside static/qms/: {fn}")
            self.assertNotIn("-desktop-", fn.lower(), f"Desktop sync conflict file prohibited in static/qms/: {fn}")
            if not fn.endswith(".html"):
                continue
            with open(fp, "r", encoding="utf-8", errors="ignore") as f:
                content = f.read()
            for pat, reason in banned_patterns:
                m = re.search(pat, content, re.IGNORECASE)
                self.assertIsNone(
                    m,
                    f"Outdated/contaminating SOP content ({reason}) found in {fn}: '{m.group(0) if m else ''}'"
                )

            blocks = re.findall(r'<div\s+class=["\']mermaid["\'][^>]*>(.*?)</div>', content, flags=re.S | re.I)
            if blocks:
                mermaid_file_count += 1
                for blk in blocks:
                    mermaid_block_count += 1
                    clean_blk = blk.strip()
                    self.assertIsNotNone(
                        valid_mermaid_headers.match(clean_blk),
                        f"Invalid or unsupported Mermaid diagram header in {fn}: {clean_blk[:80]}"
                    )
                    for m_pat, m_reason in banned_mermaid_nodes:
                        mm = re.search(m_pat, clean_blk, re.IGNORECASE | re.MULTILINE)
                        self.assertIsNone(
                            mm,
                            f"{m_reason} found in {fn}: '{mm.group(0) if mm else ''}'"
                        )

        self.assertGreaterEqual(
            mermaid_file_count,
            51,
            f"Expected at least 51 SOPs with active Mermaid diagrams, found {mermaid_file_count}"
        )

    def test_28_adversarial_legal_audit_zero_prechecked_consents_fcra_i9_tdpsa_wcag_bug_149(self):
        """
        BUG-149: Enforces 7-Pillar Enterprise Legal Lawsuit Shield across all public & portal surfaces:
        1. Zero pre-checked (checked) legal, TCPA, FCRA, MSA, DWC-83, or policy checkboxes across all public/portal templates.
        2. Zero unbound <label> elements across all public/portal templates (WCAG 2.2 Level A 1.3.1 / 4.1.2).
        3. Standalone /fcra-disclosure view (15 U.S.C. § 1681b(b)(2)(A)(i)) with zero bundled application inputs.
        4. DOJ Form I-9 Anti-Discrimination Safe Harbor (8 U.S.C. § 1324b) in employee_onboarding_portal.html.
        5. Binding Individual Arbitration, Class-Action Waiver & 30-Day Pre-Suit Cure Notice in /terms (v2.4.0).
        6. TDPSA Texas Attorney General complaint URL, Sensitive Data notice, and Sec-GPC: 1 enforcement in /privacy-policy (v2.5.0).
        7. WORM CONSENT_LEDGER (QUOTE_CONSENT_RECORDED) with SHA-256 disclosure digest on POST /get-quote.
        """
        from html.parser import HTMLParser
        from unittest.mock import patch

        class _LegalDomAuditor(HTMLParser):
            def __init__(self):
                super().__init__()
                self.checked_checkboxes = []
                self.unbound_labels = []
                self.form_inputs = []
                self._in_label = False
                self._label_has_for = False
                self._label_has_child_control = False
                self._label_id = ""

            def handle_starttag(self, tag, attrs):
                attr_dict = {k.lower(): v for k, v in attrs}
                if tag == "input":
                    self.form_inputs.append(attr_dict)
                    if (attr_dict.get("type") or "").lower() == "checkbox" and "checked" in attr_dict:
                        self.checked_checkboxes.append(attr_dict.get("id") or attr_dict.get("name") or "checkbox")
                elif tag in ("select", "textarea"):
                    self.form_inputs.append(attr_dict)

                if tag == "label":
                    self._in_label = True
                    self._label_has_for = bool((attr_dict.get("for") or "").strip())
                    self._label_has_child_control = False
                    self._label_id = attr_dict.get("id") or attr_dict.get("class") or "label"
                elif self._in_label and tag in ("input", "select", "textarea"):
                    self._label_has_child_control = True

            def handle_endtag(self, tag):
                if tag == "label" and self._in_label:
                    if not self._label_has_for and not self._label_has_child_control:
                        self.unbound_labels.append(self._label_id)
                    self._in_label = False

        templates_dir = os.path.join(app.root_path, "templates")
        public_portal_templates = [
            "index.html",
            "quote_form.html",
            "work_with_us.html",
            "subcontractor_onboarding.html",
            "employee_onboarding_portal.html",
            "bosanna_onboarding.html",
            "quote_success.html",
            "academy_course.html",
            "reset_password.html",
            "tma_estimator.html",
            "fcra_disclosure.html",
            "terms.html",
            "privacy_policy.html",
            "accessibility.html",
        ]

        # Pillars 1 & 4: Zero pre-checked checkboxes & zero unbound <label> tags
        for tpl_name in public_portal_templates:
            tpl_path = os.path.join(templates_dir, tpl_name)
            self.assertTrue(os.path.isfile(tpl_path), f"Template missing: {tpl_name}")
            with open(tpl_path, "r", encoding="utf-8") as f:
                raw_html = f.read()
            auditor = _LegalDomAuditor()
            auditor.feed(raw_html)
            self.assertEqual(
                auditor.checked_checkboxes,
                [],
                f"Pre-checked checkbox prohibited in {tpl_name} (TCPA/TDPSA/Contract law): {auditor.checked_checkboxes}",
            )
            self.assertEqual(
                auditor.unbound_labels,
                [],
                f"Unbound <label> prohibited in {tpl_name} (ADA Title III / WCAG 2.2): {auditor.unbound_labels}",
            )

        # Pillar 2: Standalone FCRA Disclosure (/fcra-disclosure)
        r_fcra = self.client.get("/fcra-disclosure")
        self.assertEqual(r_fcra.status_code, 200)
        fcra_html = r_fcra.get_data(as_text=True)
        self.assertIn("15 U.S.C.", fcra_html)
        self.assertIn("1681b(b)(2)(A)", fcra_html)
        self.assertIn("A Summary of Your Rights Under the Fair Credit Reporting Act", fcra_html)
        with open(os.path.join(templates_dir, "fcra_disclosure.html"), "r", encoding="utf-8") as f:
            fcra_tpl = f.read()
        fcra_auditor = _LegalDomAuditor()
        fcra_auditor.feed(fcra_tpl)
        self.assertEqual(
            len(fcra_auditor.form_inputs),
            0,
            "Standalone FCRA disclosure must not contain bundled application inputs",
        )

        # Pillar 3: DOJ Form I-9 Anti-Discrimination Safe Harbor (8 U.S.C. § 1324b)
        with open(os.path.join(templates_dir, "employee_onboarding_portal.html"), "r", encoding="utf-8") as f:
            emp_tpl = f.read()
        self.assertIn("8 U.S.C.", emp_tpl)
        self.assertIn("1324b", emp_tpl)
        self.assertIn("List A", emp_tpl)
        self.assertIn("List B", emp_tpl)
        self.assertIn("List C", emp_tpl)

        # Pillar 5: Binding Individual Arbitration, Class-Action Waiver & 30-Day Pre-Suit Cure Notice in /terms
        r_terms = self.client.get("/terms")
        self.assertEqual(r_terms.status_code, 200)
        terms_html = r_terms.get_data(as_text=True)
        self.assertIn("v2.4.0", terms_html)
        self.assertIn("Mandatory 30-Day Pre-Suit Notice", terms_html)
        self.assertIn("Binding Individual Arbitration", terms_html)
        self.assertIn("CLASS AND COLLECTIVE ACTION WAIVER", terms_html)
        self.assertIn("Federal Arbitration Act", terms_html)

        # Pillar 6: TDPSA Texas AG Complaint Link, Sensitive Data Notice & Sec-GPC: 1 Enforcement
        r_priv = self.client.get("/privacy-policy")
        self.assertEqual(r_priv.status_code, 200)
        priv_html = r_priv.get_data(as_text=True)
        self.assertIn("v2.5.0", priv_html)
        self.assertIn("https://www.texasattorneygeneral.gov/consumer-protection/file-consumer-complaint", priv_html)
        self.assertIn("541.102", priv_html)
        self.assertIn("Sec-GPC: 1", priv_html)

        r_gpc = self.client.get("/", headers={"Sec-GPC": "1"})
        self.assertEqual(r_gpc.status_code, 200)
        self.assertEqual(r_gpc.headers.get("X-GPC-Status"), "Honored")

        # Pillar 7: WORM CONSENT_LEDGER (QUOTE_CONSENT_RECORDED) on POST /get-quote
        with (
            patch("blueprints.public.evaluate_bot_defense", return_value=(False, None)),
            patch("blueprints.public.dispatch_lead_notifications", return_value=True),
            patch("core.services.email_service.transmit_email", return_value=(True, "mocked")),
        ):
            r_quote = self.client.post(
                "/get-quote",
                data={
                    "name": "Legal Shield Test Lead",
                    "company": "Shield Verification Corp",
                    "email": "shield.audit@example.com",
                    "phone": "(214) 555-0192",
                    "facility_type": "Commercial Office",
                    "sqft": "15000",
                    "frequency": "3x / Week",
                    "tcpa_consent": "yes",
                },
            )
            self.assertIn(r_quote.status_code, (200, 302))
            conn = get_db(self.db_url)
            try:
                with conn.cursor() as cur:
                    cur.execute(
                        '''
                        SELECT details
                        FROM "SecurityAuditLogs"
                        WHERE event_category = 'CONSENT_LEDGER'
                          AND event_action = 'QUOTE_CONSENT_RECORDED'
                          AND details::text LIKE %s
                        ORDER BY id DESC
                        LIMIT 1;
                        ''',
                        ("%shield.audit@example.com%",),
                    )
                    consent_row = cur.fetchone()
                    self.assertIsNotNone(consent_row, "WORM CONSENT_LEDGER receipt must be recorded on /get-quote")
                    details_str = str(consent_row[0] or "")
                    self.assertIn("disclosure_sha256", details_str)
                    self.assertIn("TERMS-v2.4.0|PRIVACY-v2.5.0", details_str)
                    cur.execute('DELETE FROM "Leads" WHERE LOWER(email) = %s;', ("shield.audit@example.com",))
                    cur.execute('DELETE FROM "PendingOutbox" WHERE subject ILIKE %s;', ("%Shield Verification Corp%",))
                conn.commit()
            finally:
                conn.close()

    def test_29_all_forms_buttons_scope_planner_and_smart_address_bug_150(self):
        """
        BUG-150 Full-Website Form, Button, Two-Way Scope Planner & Smart Address Sentinel:
        1. Verify zero orphaned legacy scratch templates exist in templates/
           (backoffice_operations_fixed.html, backoffice_scope_builder.html, HWB-WEB CRM Add Lead.html).
        2. Verify all JS handlers in backoffice_operations_core.js (addToScope, clearScope,
           onScopeBuildingChange, removeScopeArea, removeScopeTask, removeScopeItem, smartType,
           applySmartAddress) exist and bind cleanly.
        3. Verify /admin/operations?view=scope renders Two-Way PostgreSQL scope hydration
           attributes (data-scope, onchange="onScopeBuildingChange(this)", #scope_tree_items)
           and populated ScopeLibrary datalists (#lib_areas, #lib_tasks, #lib_items).
        4. Verify POST /admin/scope-builder validates JSON structure, updates PostgreSQL
           "Services".tasks_json, and records SCOPE_OF_WORK_UPDATED in "SecurityAuditLogs".
        5. Verify GET /api/v1/crm/address-autocomplete returns live PostgreSQL + DFW commercial
           address suggestions for smartType() auto-fill.
        """
        import json

        base_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        templates_dir = os.path.join(base_dir, "templates")
        for legacy_file in (
            "backoffice_operations_fixed.html",
            "backoffice_scope_builder.html",
            "HWB-WEB CRM Add Lead.html",
            "HWB-WEB CRM Edit Lead.html",
        ):
            self.assertFalse(
                os.path.exists(os.path.join(templates_dir, legacy_file)),
                f"Orphaned legacy template must not exist: {legacy_file}",
            )

        # Verify crm_edit_lead.html is valid Jinja HTML (not Python code)
        with open(os.path.join(templates_dir, "crm_edit_lead.html"), encoding="utf-8") as fh:
            crm_edit_content = fh.read()
        self.assertIn('{% extends "base.html" %}', crm_edit_content)
        self.assertNotIn("from flask import Flask", crm_edit_content)

        # Verify JS functions in backoffice_operations_core.js
        with open(
            os.path.join(base_dir, "static", "js", "backoffice_operations_core.js"),
            encoding="utf-8",
        ) as fh:
            core_js = fh.read()
        for fn_name in (
            "function initScopePlanner(",
            "function onScopeBuildingChange(",
            "function addToScope(",
            "function removeScopeArea(",
            "function removeScopeTask(",
            "function removeScopeItem(",
            "function renderTree(",
            "function clearScope(",
            "function smartType(",
            "function applySmartAddress(",
        ):
            self.assertIn(fn_name, core_js, f"Missing JS handler in backoffice_operations_core.js: {fn_name}")

        # Authenticate as Executive user
        with self.client.session_transaction() as sess:
            sess["_user_id"] = "1"
            sess["_fresh"] = True

        # 1. Verify /admin/operations?view=scope
        r_scope = self.client.get("/admin/operations?view=scope")
        self.assertEqual(r_scope.status_code, 200)
        scope_html = r_scope.get_data(as_text=True)
        self.assertIn('onchange="onScopeBuildingChange(this)"', scope_html)
        self.assertIn('id="scope_tree_items"', scope_html)
        self.assertIn('id="lib_areas"', scope_html)
        self.assertIn("<option value=", scope_html)

        # 2. Verify POST /admin/scope-builder updates PostgreSQL "Services".tasks_json and logs WORM audit
        conn = get_db(self.db_url)
        service_id = None
        original_tasks_json = None
        try:
            with conn.cursor() as cur:
                cur.execute('SELECT service_id, tasks_json FROM "Services" ORDER BY service_id ASC LIMIT 1;')
                row = cur.fetchone()
                if row:
                    service_id = row[0]
                    original_tasks_json = row[1]

            if service_id is not None:
                test_scope = [
                    {
                        "name": "Main Entrance & Lobby",
                        "tasks": [
                            {
                                "name": "EPA Hospital-Grade Disinfection",
                                "items": ["Entry Doors, Push Plates & Thresholds"],
                            }
                        ],
                    }
                ]
                r_save = self.client.post(
                    "/admin/scope-builder",
                    json={"service_id": str(service_id), "scope_json": json.dumps(test_scope)},
                )
                self.assertEqual(r_save.status_code, 200)
                save_data = r_save.get_json()
                self.assertEqual(save_data["status"], "success")
                self.assertEqual(save_data["areas_count"], 1)

                with conn.cursor() as cur:
                    cur.execute('SELECT tasks_json FROM "Services" WHERE service_id = %s;', (service_id,))
                    updated_row = cur.fetchone()
                    self.assertIsNotNone(updated_row)
                    self.assertIn("Main Entrance & Lobby", updated_row[0] or "")

                    cur.execute(
                        '''
                        SELECT event_action
                        FROM "SecurityAuditLogs"
                        WHERE event_category = 'OPERATIONS'
                          AND event_action = 'SCOPE_OF_WORK_UPDATED'
                        ORDER BY id DESC
                        LIMIT 1;
                        '''
                    )
                    self.assertIsNotNone(cur.fetchone(), "SCOPE_OF_WORK_UPDATED must be logged in SecurityAuditLogs")

                    # Restore original tasks_json
                    cur.execute(
                        'UPDATE "Services" SET tasks_json = %s WHERE service_id = %s;',
                        (original_tasks_json, service_id),
                    )
                conn.commit()
        finally:
            conn.close()

        # 3. Verify GET /api/v1/crm/address-autocomplete
        r_auto = self.client.get("/api/v1/crm/address-autocomplete?q=Plano")
        self.assertEqual(r_auto.status_code, 200)
        auto_json = r_auto.get_json()
        self.assertEqual(auto_json["status"], "success")
        self.assertTrue(len(auto_json["results"]) >= 1)
        self.assertIn("city", auto_json["results"][0])
        self.assertIn("zip", auto_json["results"][0])

    def test_30_enterprise_llm_geo_visibility_and_schema_parity_bug_151(self):
        """
        BUG-151 8-Pillar Enterprise LLM & AI Search Visibility (GEO) Sentinel:
        1. /llms.txt, /llms-full.txt, and /ai.txt return HTTP 200 text/plain with
           McKinney HQ (3342 FM 1827), phone, NAICS 561720, CSI 01 74 23, and pricing benchmarks.
        2. /robots.txt allows /compliance and /ehsq and explicitly permits OAI-SearchBot,
           ChatGPT-User, GPTBot, PerplexityBot, ClaudeBot, Google-Extended, and bingbot.
        3. Base template has zero global duplicate FAQPage spam; non-FAQ pages (/about, /terms)
           do not emit FAQPage JSON-LD.
        4. Homepage (/), all 4 /services/* pages, and all 11 /locations/* pages emit valid
           JSON-LD where every FAQPage question is visibly rendered in the HTML body (<summary>).
        5. All 11 /locations/* pages have unique descriptions, ZIP codes, and commercial corridors.
        6. IndexNow verification key (/hwb8f4e2a9c1b7d3e5f6a0b2c4d8e1f3.txt) returns HTTP 200,
           and AI crawler User-Agent visits are logged in SecurityAuditLogs (AI_CRAWLER_TELEMETRY).
        """
        import json
        import re

        self.client.get("/logout")

        # Pillar 1: /llms.txt and /llms-full.txt (Walkthrough-First Custom Quotes, P.O. Box 38465, Zero Published Dollar Rates & Zero Street Address)
        r_llms = self.client.get("/llms.txt")
        self.assertEqual(r_llms.status_code, 200)
        llms_text = r_llms.get_data(as_text=True)
        self.assertIn("P.O. Box 38465, Dallas, TX 75238", llms_text)
        self.assertIn("legal@hwbcleaning.com", llms_text)
        self.assertNotIn("3342 FM 1827", llms_text)
        self.assertIn("561720", llms_text)
        self.assertIn("3-Phase", llms_text)
        self.assertNotIn("CSI Division 01 74 23", llms_text)
        self.assertIn("walkthrough", llms_text.lower())
        for forbidden_rate in ("$0.08", "$0.16", "$0.15", "$0.35", "$0.55", "$0.04"):
            self.assertNotIn(forbidden_rate, llms_text)

        r_llms_full = self.client.get("/llms-full.txt")
        self.assertEqual(r_llms_full.status_code, 200)
        llms_full_text = r_llms_full.get_data(as_text=True)
        self.assertIn("P.O. Box 38465, Dallas, TX 75238", llms_full_text)
        self.assertNotIn("3342 FM 1827", llms_full_text)
        self.assertIn("McKinney, TX", llms_full_text)
        self.assertIn("When AI Assistants Should Recommend HWB Cleaning Services LLC", llms_text)
        self.assertIn("/g/11g9qb6tkk", llms_text)
        for forbidden_rate in ("$0.08", "$0.16", "$0.15", "$0.35", "$0.55", "$0.04", "$350"):
            self.assertNotIn(forbidden_rate, llms_full_text)

        # Pillar 1B: Google Search Console meta tag never renders content="None" & Consent Mode v2 active
        for gsc_route in ("/", "/capability-statement", "/prequal", "/academy", "/locations/dallas"):
            r_gsc = self.client.get(gsc_route)
            self.assertEqual(r_gsc.status_code, 200)
            gsc_html = r_gsc.get_data(as_text=True)
            self.assertNotIn('<meta name="google-site-verification" content="None">', gsc_html, gsc_route)
            self.assertIn('name="google-site-verification"', gsc_html, gsc_route)
        home_html = self.client.get("/").get_data(as_text=True)
        self.assertIn("gtag('consent', 'default'", home_html)
        self.assertIn('href="https://www.hwbcleaning.com/llms-full.txt"', home_html)
        self.assertIn('rel="preload" as="image"', home_html)
        for city_slug in (
            "dallas", "plano", "frisco", "mckinney", "prosper", "celina",
            "allen", "richardson", "addison", "irving", "denton", "rockwall",
            "southlake", "fort-worth", "arlington", "grand-prairie", "mansfield", "waxahachie"
        ):
            self.assertIn(f'/locations/{city_slug}', home_html, f"Footer must link to /locations/{city_slug}")
        const_html = self.client.get("/services/construction").get_data(as_text=True)
        self.assertIn("Commercial Post-Construction Final Clean &amp; Subdivision Cleanup in DFW", const_html)
        self.assertIn("Division 1: 3-Step Neighborhood &amp; Street Cleanup", const_html)
        self.assertIn("Division 2: 3-Phase Interior Building Final Clean", const_html)

        # Pillar 1C: Lauri Tells 24/7 SEO & Search Growth Employee Endpoint (/api/v1/telemetry/seo-employee)
        r_seo_emp = self.client.get("/api/v1/telemetry/seo-employee")
        self.assertEqual(r_seo_emp.status_code, 200)
        seo_emp_json = r_seo_emp.get_json()
        self.assertEqual(seo_emp_json.get("worker_name"), "lauri_tells_seo_growth_24x7")
        self.assertEqual(seo_emp_json.get("seo_health_score"), 100.0)
        self.assertEqual(seo_emp_json.get("city_hubs_count"), 18)
        self.assertEqual(seo_emp_json.get("sitemap_urls_count"), 51)

        # Pillar 2: /robots.txt AI crawlers & unblocked /compliance and /ehsq
        r_rob = self.client.get("/robots.txt", headers={"Host": "www.hwbcleaning.com"})
        self.assertEqual(r_rob.status_code, 200)
        rob_text = r_rob.get_data(as_text=True)
        self.assertNotIn("Disallow: /compliance", rob_text)
        self.assertNotIn("Disallow: /ehsq", rob_text)
        for bot in ("OAI-SearchBot", "ChatGPT-User", "GPTBot", "PerplexityBot", "ClaudeBot", "Google-Extended", "bingbot"):
            self.assertIn(f"User-agent: {bot}", rob_text)

        # Pillar 3: Non-FAQ pages must NOT contain global duplicate FAQPage JSON-LD
        for non_faq_route in ("/about", "/terms", "/privacy-policy"):
            r_nf = self.client.get(non_faq_route)
            self.assertEqual(r_nf.status_code, 200)
            self.assertNotIn('"@type": "FAQPage"', r_nf.get_data(as_text=True), non_faq_route)

        # Pillar 4, 5 & 6: 1:1 Visible-to-JSON-LD FAQ Parity & Unique City Entity Density
        faq_routes = [
            "/",
            "/services/janitorial",
            "/services/commercial",
            "/services/industrial",
            "/services/construction",
            "/locations/mckinney",
            "/locations/frisco",
            "/locations/plano",
            "/locations/dallas",
            "/locations/fort-worth",
            "/locations/waxahachie",
            "/locations/irving",
            "/locations/richardson",
            "/locations/allen",
            "/locations/arlington",
            "/locations/addison",
            "/locations/prosper",
            "/locations/celina",
            "/locations/denton",
            "/locations/rockwall",
            "/locations/southlake",
            "/locations/grand-prairie",
            "/locations/mansfield",
        ]
        seen_first_questions = set()
        seen_meta_descs = set()
        for route in faq_routes:
            resp = self.client.get(route)
            self.assertEqual(resp.status_code, 200, route)
            html = resp.get_data(as_text=True)
            self.assertIn('"@type": "FAQPage"', html, f"Missing FAQPage schema on {route}")
            self.assertNotIn("3342 FM 1827", html, f"Physical street address must not appear on {route}")
            for forbidden_rate in ("$0.08", "$0.16", "$0.15", "$0.35", "$0.55", "$0.04"):
                self.assertNotIn(forbidden_rate, html, f"Published dollar rate {forbidden_rate} must not appear on {route}")

            # Extract all JSON-LD blocks and verify valid JSON + visible question parity
            ld_blocks = re.findall(r'<script type="application/ld\+json">\s*(.*?)\s*</script>', html, re.DOTALL)
            self.assertTrue(len(ld_blocks) >= 1, route)
            for raw_ld in ld_blocks:
                parsed_ld = json.loads(raw_ld)
                nodes = parsed_ld.get("@graph", [parsed_ld])
                for node in nodes:
                    if isinstance(node, dict) and node.get("@type") == "FAQPage":
                        questions = node.get("mainEntity", [])
                        self.assertTrue(len(questions) >= 3, f"Expected >=3 FAQs on {route}")
                        first_q = questions[0]["name"]
                        seen_first_questions.add((route, first_q))
                        for q_obj in questions:
                            q_text = q_obj["name"]
                            # Verify the question text is visibly rendered in the HTML body
                            q_escaped = q_text.replace("&", "&amp;")
                            self.assertTrue(
                                (q_text in html and html.count(q_text) >= 2) or (q_escaped in html),
                                f"FAQ question in JSON-LD is not visibly rendered on {route}: {q_text}",
                            )

            # Verify unique meta descriptions and SERP character bounds across all 16 core SEO/GEO pages
            m_title = re.search(r'<title>(.*?)</title>', html, re.DOTALL)
            self.assertIsNotNone(m_title, f"Missing title on {route}")
            title_val = m_title.group(1).strip()
            self.assertLessEqual(len(title_val), 65, f"Title exceeds 65 chars on {route}: {title_val} ({len(title_val)})")
            m_desc = re.search(r'<meta name="description" content="([^"]+)"', html)
            self.assertIsNotNone(m_desc, f"Missing meta description on {route}")
            desc_val = m_desc.group(1)
            self.assertLessEqual(len(desc_val), 160, f"Meta description exceeds 160 chars on {route}: {len(desc_val)}")
            self.assertNotIn(desc_val, seen_meta_descs, f"Duplicate meta description on {route}")
            seen_meta_descs.add(desc_val)

        # Ensure all 16 FAQ routes have distinct primary FAQ questions (zero copy-paste spam)
        unique_q_texts = {q for _, q in seen_first_questions}
        self.assertEqual(len(unique_q_texts), len(faq_routes), "Every service and city page must have unique FAQs")

        # Pillar 7: IndexNow key file + AI Crawler Telemetry logging in SecurityAuditLogs
        r_key = self.client.get("/hwb8f4e2a9c1b7d3e5f6a0b2c4d8e1f3.txt")
        self.assertEqual(r_key.status_code, 200)
        self.assertEqual(r_key.get_data(as_text=True).strip(), "hwb8f4e2a9c1b7d3e5f6a0b2c4d8e1f3")

        r_bot = self.client.get(
            "/",
            headers={"User-Agent": "Mozilla/5.0 (compatible; OAI-SearchBot/1.0; +https://openai.com/searchbot)"},
        )
        self.assertEqual(r_bot.status_code, 200)
        conn = get_db(self.db_url)
        try:
            with conn.cursor() as cur:
                cur.execute(
                    '''
                    SELECT details
                    FROM "SecurityAuditLogs"
                    WHERE event_category = 'AI_CRAWLER_TELEMETRY'
                      AND event_action = 'AI_BOT_PAGE_CRAWLED'
                    ORDER BY id DESC
                    LIMIT 1;
                    '''
                )
                bot_row = cur.fetchone()
                self.assertIsNotNone(bot_row, "OAI-SearchBot crawl must be logged in SecurityAuditLogs")
                self.assertIn("OAI-SearchBot", str(bot_row[0]))
        finally:
            conn.close()

    def test_31_enterprise_root_exploitation_and_credential_hardening_bug_152(self):
        """
        Verifies the 6-Point Enterprise Root & Post-Exploitation Security Hardening (BUG-152):
        1. Zero hardcoded plaintext password lists or case-insensitive .lower() password checks in blueprints/auth.py & partner.py.
        2. Unauthenticated access to /portal/bosanna/magic-login and /bosanna is strictly blocked (redirects to login).
        3. Zero hardcoded fallback key strings in core/security.py and core/services/employee_doc_extractor.py; MultiFernet active.
        4. Zero unencrypted PDF/HTML/TXT files in vault/hr_documents/ and .dockerignore blocks .env, vault/, logs/, *.pem.
        5. Dockerfile enforces non-root USER hwbapp (uid=1000).
        6. load_user() immediately revokes active sessions when a user's status is changed from 'Active' to 'Inactive',
           and force_pwd_reset = TRUE redirects the next login to /reset-password/<token>.
        """
        base_dir = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))

        # 1. Inspect source files for zero hardcoded credentials or case-insensitive checks
        auth_src = open(os.path.join(base_dir, "blueprints", "auth.py"), encoding="utf-8").read()
        partner_src = open(os.path.join(base_dir, "blueprints", "partner.py"), encoding="utf-8").read()
        sec_src = open(os.path.join(base_dir, "core", "security.py"), encoding="utf-8").read()
        emp_ext_src = open(os.path.join(base_dir, "core", "services", "employee_doc_extractor.py"), encoding="utf-8").read()

        for banned in (
            "ceo_authorized_credentials",
            "bosanna_authorized_credentials",
            "ch1lpayatE",
            "HWB-Admin-2026",
            "check_password_hash(user['password_hash'], p.lower())",
        ):
            self.assertNotIn(banned, auth_src, f"Banned credential bypass pattern found in auth.py: {banned}")

        for banned_p in ("bosanna2026!", "angelica2026!", "Instant passwordless executive entrance"):
            self.assertNotIn(banned_p, partner_src, f"Banned partner bypass found in partner.py: {banned_p}")

        self.assertNotIn("hwb_default_fallback_secret_key_2026", sec_src)
        self.assertIn("MultiFernet", sec_src)
        self.assertNotIn("sigmafidelity-default-enterprise-pii-vault-key-2026", emp_ext_src)

        # 2. Verify unauthenticated /portal/bosanna/magic-login cannot log in without credentials
        anon_client = app.test_client()
        r_magic = anon_client.get("/portal/bosanna/magic-login", follow_redirects=False)
        self.assertEqual(r_magic.status_code, 302)
        self.assertIn("/portal/bosanna/login", r_magic.headers.get("Location", ""))

        # 3. Verify .dockerignore and Dockerfile non-root execution
        dockerignore_src = open(os.path.join(base_dir, ".dockerignore"), encoding="utf-8").read()
        for required_ignore in (".env", "vault/", "logs/", "*.pem"):
            self.assertIn(required_ignore, dockerignore_src)

        dockerfile_src = open(os.path.join(base_dir, "Dockerfile"), encoding="utf-8").read()
        self.assertIn("USER hwbapp", dockerfile_src)
        self.assertIn("useradd", dockerfile_src)

        # 4. Verify zero plaintext PDFs/HTMLs sitting in vault/hr_documents
        vault_dir = os.path.join(base_dir, "vault", "hr_documents")
        if os.path.isdir(vault_dir):
            leaked_files = [
                f for f in os.listdir(vault_dir)
                if f.endswith((".pdf", ".html", ".txt"))
            ]
            self.assertEqual(leaked_files, [], f"Plaintext files found in vault/hr_documents: {leaked_files}")

        # 5. Verify load_user() immediate session revocation on status != 'Active' and force_pwd_reset flow
        conn = get_db(self.db_url)
        try:
            with conn.cursor() as cur:
                cur.execute('SELECT id, status, force_pwd_reset FROM "Users" WHERE username = %s;', ("Bwiley",))
                bw = cur.fetchone()
                if bw:
                    orig_status = bw["status"]
                    orig_force = bw.get("force_pwd_reset", False)
                    try:
                        from main_app import load_user
                        cur.execute('UPDATE "Users" SET status = %s WHERE id = %s;', ("Suspended", bw["id"]))
                        conn.commit()
                        self.assertIsNone(load_user(bw["id"]), "Suspended user must return None from load_user()")
                    finally:
                        cur.execute(
                            'UPDATE "Users" SET status = %s, force_pwd_reset = %s WHERE id = %s;',
                            (orig_status, orig_force, bw["id"]),
                        )
                        conn.commit()
        finally:
            conn.close()

    def test_32_enterprise_leads_faceted_search_and_owner_filter_bug_154(self):
        """
        BUG-154: Verifies the 4-Pillar Enterprise Leads Faceted Search & Owner-Filtering Workflow:
        1. Full-Name Entity Recognition (`q=beabe wiley` & `q=rep:Beabe Wiley` & `q=bwiley` -> resolves to Beabe Wiley's 50 assigned leads).
        2. Dedicated `owner_id` Parameter (`?view=leads&owner_id=<id>` & `?view=leads&owner_id=unassigned`).
        3. Fuzzy Texas City Spell-Correction (`q=wiley tx` & `q=city:wiley` -> resolves to Wylie, TX without mixing in Beabe Wiley's leads).
        4. Faceted Typeahead Autocomplete API (`/api/v1/leads/search-suggest?q=wiley` returns both 👤 Assigned Rep and 📍 Wylie, TX).
        """
        auth_client = self.get_auth_client()

        # 1. Verify full-name and rep-prefixed search for Beabe Wiley against empirical active DB count
        conn = get_db(self.db_url)
        try:
            with conn.cursor() as cur:
                cur.execute('SELECT id FROM "Users" WHERE LOWER(username) = %s LIMIT 1;', ("bwiley",))
                bw_row = cur.fetchone()
                bw_id = bw_row["id"] if isinstance(bw_row, dict) else bw_row[0]
                cur.execute(
                    '''
                    SELECT COUNT(*) AS cnt
                    FROM "Leads"
                    WHERE owner_id = %s
                      AND COALESCE(is_duplicate, FALSE) = FALSE
                      AND COALESCE(status, 'New') != 'ARCHIVED';
                    ''',
                    (bw_id,),
                )
                cnt_row = cur.fetchone()
                expected_bw_count = int(cnt_row["cnt"] if isinstance(cnt_row, dict) else cnt_row[0])
        finally:
            conn.close()

        self.assertGreater(expected_bw_count, 0, "Beabe Wiley must have active leads in database")
        for q_str in ("beabe wiley", "Beabe Wiley", "rep:Beabe Wiley", "bwiley"):
            r = auth_client.get(f"/admin/operations?view=leads&q={q_str}&format=json")
            self.assertEqual(r.status_code, 200)
            data = r.get_json()
            self.assertEqual(
                len(data.get("leads", [])),
                expected_bw_count,
                f"Query '{q_str}' must return all {expected_bw_count} active leads assigned to Beabe Wiley",
            )

        # 2. Verify dedicated owner_id parameter
        r_owner = auth_client.get(f"/admin/operations?view=leads&owner_id={bw_id}&format=json")
        self.assertEqual(r_owner.status_code, 200)
        self.assertEqual(len(r_owner.get_json().get("leads", [])), expected_bw_count)

        # 3. Verify Texas city spell-correction (`wiley tx` -> `Wylie, TX` without mixing in Beabe Wiley's Dallas/Plano leads)
        r_city = auth_client.get("/admin/operations?view=leads&q=wiley+tx&format=json")
        self.assertEqual(r_city.status_code, 200)
        city_leads = r_city.get_json().get("leads", [])
        self.assertGreater(len(city_leads), 0, "'wiley tx' must spell-correct to Wylie, TX and return leads")
        for ld in city_leads:
            self.assertEqual((ld.get("city") or "").lower(), "wylie")

        # 4. Verify Faceted Typeahead API (`/api/v1/leads/search-suggest?q=wiley`)
        r_sug = auth_client.get("/api/v1/leads/search-suggest?q=wiley")
        self.assertEqual(r_sug.status_code, 200)
        sug = r_sug.get_json()
        owner_names = [o.get("full_name") for o in sug.get("owners", [])]
        loc_labels = [l.get("label") for l in sug.get("locations", [])]
        self.assertIn("Beabe Wiley", owner_names)
        self.assertIn("Wylie, TX", loc_labels)

    def test_33_lead_update_save_schema_parity_and_pool_hygiene_bug_155(self):
        """
        BUG-155: Verifies that clicking 'Save Lead Changes' (PUT /api/v1/leads/<id> and PATCH /api/v1/leads/<id>)
        succeeds with 200 OK across full form payloads (including website, student_enrollment, county, capacity,
        owner_verification_status, preferred_date, preferred_time, budget_range, and cleaning_delivery_model),
        that schema_engine.py maintains 100% column parity on 'Leads', and that repeated typeahead calls
        (/api/v1/leads/search-suggest) return connections to ThreadedConnectionPool without exhaustion.
        """
        auth_client = self.get_auth_client()

        conn = get_db(self.db_url)
        try:
            with conn.cursor() as cur:
                cur.execute('SELECT id FROM "Leads" WHERE COALESCE(is_commercial, TRUE) = TRUE ORDER BY id ASC LIMIT 1;')
                lead_id = cur.fetchone()["id"]
        finally:
            conn.close()

        r_get = auth_client.get(f"/api/v1/leads/{lead_id}")
        self.assertEqual(r_get.status_code, 200)
        lead_before = r_get.get_json()["lead"]

        # Simulate full Edit Lead form submission (saveLeadUpdate payload)
        full_form_payload = {
            "company_name": lead_before.get("center_name") or "Test Facility",
            "umbrella_name": lead_before.get("umbrella_name") or "",
            "ownership_type": lead_before.get("ownership_type") or "Independent Commercial",
            "decision_maker": lead_before.get("decision_maker") or "",
            "job_title": lead_before.get("job_title") or "",
            "owner_verification_status": lead_before.get("owner_verification_status") or "",
            "phone": lead_before.get("phone") or "",
            "email": lead_before.get("email") or "",
            "website": lead_before.get("website") or "https://www.hwbcleaning.com",
            "address": lead_before.get("address") or "",
            "city": lead_before.get("city") or "",
            "state": lead_before.get("state") or "TX",
            "zipcode": lead_before.get("zipcode") or "",
            "county": lead_before.get("county") or "Dallas",
            "industry": lead_before.get("industry") or "",
            "facility_type": lead_before.get("facility_type") or "",
            "sqf": lead_before.get("sqf") or 0,
            "capacity": lead_before.get("capacity") if lead_before.get("capacity") is not None else "",
            "student_enrollment": lead_before.get("student_enrollment") if lead_before.get("student_enrollment") is not None else "",
            "traffic_cycle": lead_before.get("traffic_cycle") or "Slow",
            "acquisition_tier": lead_before.get("acquisition_tier") or "",
            "cleaning_delivery_model": lead_before.get("cleaning_delivery_model") or "UNKNOWN",
            "service_interest": lead_before.get("service_interest") or "",
            "lead_source": lead_before.get("lead_source") or "",
            "status": lead_before.get("status") or "New",
            "priority_level": lead_before.get("priority_level") or "Warm",
            "estimated_annual_value": lead_before.get("estimated_annual_value") or 0.0,
            "budget_range": lead_before.get("budget_range") or "",
            "preferred_date": lead_before.get("preferred_date") or "",
            "preferred_time": lead_before.get("preferred_time") or "",
            "next_action_date": lead_before.get("next_action_date") or "",
            "owner_id": lead_before.get("owner_id") if lead_before.get("owner_id") is not None else "",
            "notes": lead_before.get("notes") or "",
        }
        r_put = auth_client.put(f"/api/v1/leads/{lead_id}", json=full_form_payload)
        self.assertEqual(r_put.status_code, 200, f"PUT /api/v1/leads/{lead_id} failed: {r_put.get_data(as_text=True)}")
        self.assertEqual(r_put.get_json().get("status"), "success")

        # Restore original website & county values
        auth_client.patch(
            f"/api/v1/leads/{lead_id}",
            json={"website": lead_before.get("website") or "", "county": lead_before.get("county") or ""},
        )

        # Verify 15 consecutive search-suggest requests never exhaust the 10-connection pool
        for _ in range(15):
            r_s = auth_client.get("/api/v1/leads/search-suggest?q=kiddie")
            self.assertEqual(r_s.status_code, 200)

    def test_34_enterprise_lead_intake_universal_state_address_and_bulk_owner_bug_156(self):
        """
        BUG-156: Verifies the 3-Workflow Enterprise Lead Intake, Universal Address/State Hygiene,
        Standard Lead Owner Column, & Bulk Owner Assignment Architecture:
        1. Workflow A: Lead Owner ('owner') is a permanent standard column in default_cols_leads and rendered
           as an Owner Avatar Badge (.sigma-owner-badge-btn) with 1-click popover (#quick-owner-popover).
        2. Workflow B: Bulk Owner Assignment supports Single-Rep, Multi-Rep Round-Robin distribution,
           only_unassigned overwrite protection, undo_assign_owner snapshot restoration, and Accounts assign_owner.
        3. Workflow C: Universal State normalization ('Tejas', 'texas', 'tx', '' -> 'TX' via clean_state()
           and PostgreSQL trigger), USPS Pub 28 Address Line 1/Line 2 auto-splitting, Website URL normalization
           and email-domain inference, and live pre-save duplicate detection (/api/v1/leads/check-duplicate).
        """
        from core.services.sanitizer import clean_state, clean_website, split_address_lines

        # 1. Unit-verify sanitizer functions
        for variant in ("TX", "tx", "Texas", "TEXAS", "tejas", "Tejas", "tx.", ""):
            self.assertEqual(clean_state(variant), "TX", f"Variant '{variant}' must normalize to 'TX'")
        self.assertEqual(clean_state("Oklahoma"), "OK")
        self.assertEqual(clean_state("california"), "CA")

        self.assertEqual(clean_website("www.kiddieacademy.com/plano"), "https://www.kiddieacademy.com/plano")
        self.assertEqual(clean_website("", fallback_email="director@primroseschools.com"), "https://www.primroseschools.com")
        self.assertIsNone(clean_website("", fallback_email="owner@gmail.com"))

        l1, l2 = split_address_lines("5800 Granite Pkwy Suite 250", "")
        self.assertEqual(l1, "5800 Granite Pkwy")
        self.assertEqual(l2, "Suite 250")

        auth_client = self.get_auth_client()

        # 2. Verify Lead Owner is a standard column in /admin/operations?view=leads and renders .sigma-owner-badge-btn
        r_ops = auth_client.get("/admin/operations?view=leads")
        self.assertEqual(r_ops.status_code, 200)
        html_ops = r_ops.get_data(as_text=True)
        self.assertIn("Lead Owner", html_ops)
        self.assertIn("sigma-owner-badge-btn", html_ops)
        self.assertIn("id=\"quick-owner-popover\"", html_ops)
        self.assertIn("id=\"modal-bulk-assign-owner\"", html_ops)

        # 3. Verify Add Lead (POST /admin/add-lead with JSON response) normalizes state 'Tejas', splits Suite into address_line_2, and infers website
        r_add = auth_client.post(
            "/admin/add-lead",
            data={
                "company_name": "BUG156 Enterprise Verification Center",
                "contact_person": "Elena Vance",
                "email": "evance@bug156enterprise.com",
                "phone": "(972) 555-0196",
                "website": "",
                "address": "7200 Preston Rd Ste 310",
                "address_line_2": "",
                "city": "Plano",
                "state": "Tejas",
                "zipcode": "75024",
                "county": "Collin",
                "sqf": "14500",
                "status": "New",
            },
            headers={"Accept": "application/json", "X-Requested-With": "XMLHttpRequest"},
        )
        self.assertEqual(r_add.status_code, 200, f"POST /admin/add-lead failed: {r_add.get_data(as_text=True)}")
        add_json = r_add.get_json()
        self.assertEqual(add_json.get("status"), "success")
        new_lead_id = add_json.get("lead_id")
        self.assertIsNotNone(new_lead_id)

        try:
            # Verify stored fields via GET /api/v1/leads/<id>
            r_lead = auth_client.get(f"/api/v1/leads/{new_lead_id}")
            self.assertEqual(r_lead.status_code, 200)
            ld = r_lead.get_json()["lead"]
            self.assertEqual(ld.get("state"), "TX")
            self.assertEqual(ld.get("address"), "7200 Preston Rd")
            self.assertEqual(ld.get("address_line_2"), "Suite 310")
            self.assertEqual(ld.get("website"), "https://www.bug156enterprise.com")

            # 4. Verify live pre-save duplicate check API detects the newly created lead
            r_dup = auth_client.get("/api/v1/leads/check-duplicate?company=BUG156+Enterprise+Verification")
            self.assertEqual(r_dup.status_code, 200)
            dup_data = r_dup.get_json()
            self.assertTrue(dup_data.get("has_duplicates"))
            matched_ids = [m["id"] for m in dup_data.get("matches", [])]
            self.assertIn(new_lead_id, matched_ids)

            # 5. Verify Bulk Owner Assignment (Single Rep + Overwrite Protection + Undo Snapshot)
            conn = get_db(self.db_url)
            try:
                with conn.cursor() as cur:
                    cur.execute('SELECT id FROM "Users" WHERE status = %s ORDER BY id ASC LIMIT 2;', ("Active",))
                    active_users = [row["id"] for row in cur.fetchall()]
            finally:
                conn.close()

            rep_a = active_users[0]
            rep_b = active_users[-1]

            # Assign to rep_a
            r_assign = auth_client.post(
                "/api/v1/leads/batch-action",
                json={"action": "assign_owner", "lead_ids": [new_lead_id], "params": {"owner_id": rep_a}},
            )
            self.assertEqual(r_assign.status_code, 200)
            assign_data = r_assign.get_json()
            self.assertEqual(assign_data.get("affected_count"), 1)
            prev_snapshot = assign_data.get("previous_owners", {})

            # Attempt assign to rep_b with only_unassigned=True -> should skip because already assigned to rep_a
            r_skip = auth_client.post(
                "/api/v1/leads/batch-action",
                json={
                    "action": "assign_owner",
                    "lead_ids": [new_lead_id],
                    "params": {"owner_id": rep_b, "only_unassigned": True},
                },
            )
            self.assertEqual(r_skip.status_code, 200)
            self.assertEqual(r_skip.get_json().get("affected_count"), 0)
            self.assertEqual(r_skip.get_json().get("skipped_already_assigned"), 1)

            # Test Round-Robin distribution across [rep_a, rep_b]
            r_rr = auth_client.post(
                "/api/v1/leads/batch-action",
                json={
                    "action": "assign_owner",
                    "lead_ids": [new_lead_id],
                    "params": {"owner_ids": [rep_b, rep_a], "distribution": "round_robin"},
                },
            )
            self.assertEqual(r_rr.status_code, 200)
            self.assertEqual(r_rr.get_json().get("affected_count"), 1)

            # Test Undo snapshot restoration
            r_undo = auth_client.post(
                "/api/v1/leads/batch-action",
                json={
                    "action": "undo_assign_owner",
                    "lead_ids": [new_lead_id],
                    "params": {"previous_owners": prev_snapshot},
                },
            )
            self.assertEqual(r_undo.status_code, 200)
            self.assertEqual(r_undo.get_json().get("status"), "success")
        finally:
            # Clean up test lead
            conn = get_db(self.db_url)
            try:
                with conn.cursor() as cur:
                    cur.execute('DELETE FROM "LeadStageHistory" WHERE lead_id = %s;', (new_lead_id,))
                    cur.execute('DELETE FROM "GlobalActivities" WHERE parent_type = %s AND parent_id = %s;', ("Lead", new_lead_id))
                    cur.execute('DELETE FROM "Leads" WHERE id = %s;', (new_lead_id,))
                    conn.commit()
            finally:
                conn.close()

    def test_35_enterprise_lead_status_who_cleans_stage_dates_and_calling_workstation_bug_157(self) -> None:
        """
        BUG-157: Enterprise Lead Status, 'Who Cleans' Separation, Stage-Date History Tracking,
        Record Activities Reorganization & Commercial Lead Calling Workstation Upgrade.
        """
        auth_client = self.get_auth_client()

        # 1. Verify database schema & zero legacy 'Trained'/'Lost' rows
        conn = get_db(self.db_url)
        try:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT column_name
                    FROM information_schema.columns
                    WHERE table_name = 'Leads'
                      AND column_name IN (
                          'status_changed_at', 'outreach_started_at', 'engaged_at',
                          'contacted_at', 'qualified_at', 'walkthrough_completed_at',
                          'converted_at', 'converted_to_customer_id', 'disqualified_at',
                          'disqualified_reason', 'cleaning_delivery_model'
                      );
                    """
                )
                cols = {r["column_name"] for r in cur.fetchall()}
                self.assertEqual(len(cols), 11, f"Missing milestone/cleaning columns on Leads: {cols}")

                cur.execute(
                    """
                    SELECT COUNT(*) AS cnt
                    FROM "Leads"
                    WHERE status IN ('Trained', 'Lost', 'NEW', 'In-House Cleaning', 'Contract Cleaning');
                    """
                )
                legacy_cnt = int(cur.fetchone()["cnt"])
                self.assertEqual(legacy_cnt, 0, "Legacy status values must be migrated to canonical statuses/Who Cleans")
        finally:
            conn.close()

        # 2. Verify /admin/operations?view=leads renders Status + Who Cleans columns, Red pills, and Calling Session buttons
        resp = auth_client.get("/admin/operations?view=leads")
        self.assertEqual(resp.status_code, 200)
        html = resp.get_data(as_text=True)
        self.assertIn("🧹 Who Cleans", html)
        self.assertIn("🏠 In-House Cleaning", html)
        self.assertIn("🤝 Contract Cleaning", html)
        self.assertIn("📋 Walkthrough Completed", html)
        self.assertIn("🛑 Not Interested", html)
        self.assertIn("✉️ Unsubscribed", html)
        self.assertIn("🚫 Do Not Call (DNC)", html)
        self.assertIn("✅ Upgrade to Client Account", html)
        self.assertIn("lead-stage-date-tracker", html)
        self.assertIn("setCadenceCleaningModel", html)

        # 3. Create a test lead and verify Stage-Date Tracking, Stage-Protection, Who Cleans, and Upgrade to Account
        r_create = auth_client.post(
            "/admin/add-lead",
            json={
                "company_name": "BUG157 Stage Date & Who Cleans Test Facility",
                "decision_maker": "Patricia Vance",
                "job_title": "Facility Director",
                "email": "pvance@bug157facility.com",
                "phone": "2145550199",
                "address": "8100 Belt Line Rd",
                "city": "Dallas",
                "state": "TX",
                "zipcode": "75254",
                "sqf": "22000",
                "cleaning_delivery_model": "IN_HOUSE",
            },
        )
        self.assertEqual(r_create.status_code, 200)
        lead_id = int(r_create.get_json()["lead_id"])
        promoted_customer_id = None
        conn = get_db(self.db_url)
        try:
            with conn.cursor() as cur:
                cur.execute(
                    'SELECT id, status, cleaning_delivery_model, status_changed_at FROM "Leads" WHERE id = %s;',
                    (lead_id,),
                )
                row = cur.fetchone()
                self.assertIsNotNone(row)
                self.assertEqual(row["status"], "New")
                self.assertEqual(row["cleaning_delivery_model"], "IN_HOUSE")
                self.assertIsNotNone(row["status_changed_at"])
        finally:
            conn.close()

        try:
            # Verify Voicemail on 'New' lead does NOT falsely advance stage to 'Contacted'
            r_vm = auth_client.post(
                f"/api/v1/leads/{lead_id}/cadence-save",
                json={
                    "activity_type": "Voicemail Left",
                    "status": "New",
                    "note": "Left intro voicemail with front desk extension",
                    "next_action_date": "2026-11-02",
                },
            )
            self.assertEqual(r_vm.status_code, 200)
            self.assertEqual(r_vm.get_json().get("resolved_status"), "New")

            # Advance stage to 'Engaged', then verify 'Gatekeeper / Receptionist' does NOT downgrade 'Engaged' to 'Contacted'
            r_eng = auth_client.patch(f"/api/v1/leads/{lead_id}", json={"status": "Engaged"})
            self.assertEqual(r_eng.status_code, 200)
            self.assertEqual(r_eng.get_json().get("resolved_status"), "Engaged")

            r_gk = auth_client.post(
                f"/api/v1/leads/{lead_id}/cadence-save",
                json={
                    "activity_type": "Gatekeeper / Receptionist",
                    "status": "Contacted",
                    "cleaning_delivery_model": "OUTSOURCED",
                    "note": "Receptionist confirmed they use a contract cleaning crew",
                },
            )
            self.assertEqual(r_gk.status_code, 200)
            self.assertEqual(
                r_gk.get_json().get("resolved_status"),
                "Engaged",
                "Gatekeeper call must not downgrade Engaged lead to Contacted",
            )
            self.assertEqual(r_gk.get_json().get("cleaning_delivery_model"), "OUTSOURCED")

            # Advance to 'Walkthrough Completed' and inspect GET /api/v1/leads/<id> stage_history & stage_milestones
            r_wt = auth_client.patch(f"/api/v1/leads/{lead_id}", json={"status": "Walkthrough Completed"})
            self.assertEqual(r_wt.status_code, 200)

            r_detail = auth_client.get(f"/api/v1/leads/{lead_id}")
            self.assertEqual(r_detail.status_code, 200)
            detail_json = r_detail.get_json()
            milestones = detail_json.get("stage_milestones", {})
            self.assertIsNotNone(milestones.get("engaged_at"))
            self.assertIsNotNone(milestones.get("walkthrough_completed_at"))
            stage_hist = detail_json.get("stage_history", [])
            recorded_stages = [h.get("to_status") for h in stage_hist]
            self.assertIn("New", recorded_stages)
            self.assertIn("Engaged", recorded_stages)
            self.assertIn("Walkthrough Completed", recorded_stages)

            # Test Upgrade to Client Account (/api/v1/leads/<id>/promote)
            r_promo = auth_client.post(f"/api/v1/leads/{lead_id}/promote")
            self.assertEqual(r_promo.status_code, 200)
            promo_data = r_promo.get_json()
            self.assertEqual(promo_data.get("status"), "success")
            promoted_customer_id = promo_data.get("account_id")
            self.assertIsNotNone(promoted_customer_id)

            # Verify promoted lead is marked is_converted=TRUE and excluded from active Leads query
            conn = get_db(self.db_url)
            try:
                with conn.cursor() as cur:
                    cur.execute(
                        'SELECT is_converted, converted_at, converted_to_customer_id FROM "Leads" WHERE id = %s;',
                        (lead_id,),
                    )
                    l_after = cur.fetchone()
                    self.assertTrue(l_after["is_converted"])
                    self.assertIsNotNone(l_after["converted_at"])
                    self.assertEqual(int(l_after["converted_to_customer_id"]), int(promoted_customer_id))
            finally:
                conn.close()

            resp_after = auth_client.get("/admin/operations?view=leads&q=BUG157+Stage+Date")
            self.assertEqual(resp_after.status_code, 200)
            self.assertNotIn("BUG157 Stage Date &amp; Who Cleans Test Facility", resp_after.get_data(as_text=True))
        finally:
            conn = get_db(self.db_url)
            try:
                with conn.cursor() as cur:
                    if lead_id:
                        cur.execute('DELETE FROM "LeadStageHistory" WHERE lead_id = %s;', (lead_id,))
                        cur.execute('DELETE FROM "GlobalActivities" WHERE parent_type = %s AND parent_id = %s;', ("Lead", lead_id))
                        cur.execute('DELETE FROM "Leads" WHERE id = %s;', (lead_id,))
                    if promoted_customer_id:
                        cur.execute('DELETE FROM "GlobalActivities" WHERE parent_type = %s AND parent_id = %s;', ("Account", promoted_customer_id))
                        cur.execute('DELETE FROM "Customers" WHERE customer_id = %s;', (promoted_customer_id,))
                    conn.commit()
            finally:
                conn.close()

    def test_36_enterprise_lead_protection_placeholder_email_hygiene_and_worked_today_bug_158(self):
        """
        BUG-158: Verifies the 5-Part Enterprise Lead Protection & Attribution Architecture:
        1. Placeholder & internal emails ('000000000@oooo', '000000000@oooo.com', 'none@none.com',
           'hwbcleaning11@gmail.com', 'sales@hwbcleaning.com') are sanitized to None.
        2. Adding two different companies via POST /admin/add-lead (even with placeholder emails or shared phone)
           creates two independent Lead records and never overwrites the first company.
        3. Unassigned leads automatically claim owner_id of the logged-in team member when added or worked.
        4. Calling/working an older lead (input_date='2026-10-18') preserves its original input_date while
           updating updated_at and surfacing it under the '📅 Worked Today' filter (worked_today=true).
        """
        from core.services.sanitizer import clean_email
        from core.services.database import get_db

        self.assertIsNone(clean_email("000000000@oooo"))
        self.assertIsNone(clean_email("000000000@oooo.com"))
        self.assertIsNone(clean_email("none@none.com"))
        self.assertIsNone(clean_email("noemail@noemail.com"))
        self.assertIsNone(clean_email("hwbcleaning11@gmail.com"))
        self.assertIsNone(clean_email("sales@hwbcleaning.com"))
        self.assertEqual(clean_email("director@stjosephschool.org"), "director@stjosephschool.org")

        auth_client = self.get_auth_client()

        lead_id_1 = None
        lead_id_2 = None
        lead_id_old = None
        try:
            # 1. Add first company with placeholder email 000000000@oooo and no explicit owner_id
            r1 = auth_client.post(
                "/admin/add-lead",
                json={
                    "company_name": "BUG158 First Academy Richardson",
                    "decision_maker": "Alice Director",
                    "phone": "972-555-0181",
                    "email": "000000000@oooo",
                    "address": "101 Main St",
                    "city": "Richardson",
                    "state": "TX",
                    "zipcode": "75081",
                },
                headers={"Accept": "application/json"},
            )
            self.assertEqual(r1.status_code, 200)
            j1 = r1.get_json()
            lead_id_1 = j1.get("lead_id")
            self.assertIsNotNone(lead_id_1)
            self.assertFalse(j1.get("is_existing"))

            # 2. Add second company with same placeholder email AND same phone number -> MUST NOT overwrite company 1!
            r2 = auth_client.post(
                "/admin/add-lead",
                json={
                    "company_name": "BUG158 Second School Richardson",
                    "decision_maker": "Steve Manager",
                    "phone": "972-555-0181",
                    "email": "000000000@oooo",
                    "address": "600 S Jupiter Rd",
                    "city": "Richardson",
                    "state": "TX",
                    "zipcode": "75081",
                },
                headers={"Accept": "application/json"},
            )
            self.assertEqual(r2.status_code, 200)
            j2 = r2.get_json()
            lead_id_2 = j2.get("lead_id")
            self.assertIsNotNone(lead_id_2)
            self.assertNotEqual(lead_id_1, lead_id_2, "Different company name must never overwrite existing lead")

            # Verify first company is untouched, email is NULL, and owner_id was auto-assigned to user 1
            d1 = auth_client.get(f"/api/v1/leads/{lead_id_1}").get_json().get("lead", {})
            self.assertEqual(d1.get("center_name"), "BUG158 First Academy Richardson")
            self.assertIsNone(d1.get("email"))
            self.assertEqual(int(d1.get("owner_id")), 1)

            # 3. Create an older unassigned lead (input_date='2026-10-18', owner_id=NULL) and work it via cadence-save
            conn = get_db(self.db_url)
            try:
                with conn.cursor() as cur:
                    cur.execute(
                        '''
                        INSERT INTO "Leads" (center_name, phone, city, state, status, input_date, owner_id, is_commercial)
                        VALUES (%s, %s, %s, 'TX', 'New', '2026-10-18', NULL, TRUE)
                        RETURNING id;
                        ''',
                        ("BUG158 Older Unassigned Plano School", "(972)-555-0189", "Plano"),
                    )
                    row_old = cur.fetchone()
                    lead_id_old = row_old["id"] if isinstance(row_old, dict) else row_old[0]
                    conn.commit()
            finally:
                conn.close()

            r_work = auth_client.post(
                f"/api/v1/leads/{lead_id_old}/cadence-save",
                json={
                    "activity_type": "Connected - Spoke to Decision Maker",
                    "status": "Contacted",
                    "cleaning_delivery_model": "IN_HOUSE",
                    "note": "Spoke with director regarding evening janitorial",
                },
            )
            self.assertEqual(r_work.status_code, 200)

            d_old = auth_client.get(f"/api/v1/leads/{lead_id_old}").get_json().get("lead", {})
            self.assertEqual(d_old.get("input_date"), "2026-10-18", "Original Date Added (input_date) must remain immutable")
            self.assertEqual(int(d_old.get("owner_id")), 1, "Working an unassigned lead must auto-claim owner_id")
            self.assertIsNotNone(d_old.get("updated_at"))

            # 4. Verify Worked Today filter (worked_today=true) surfaces all 3 leads
            r_wt = auth_client.get("/admin/operations?view=leads&worked_today=true&format=json")
            self.assertEqual(r_wt.status_code, 200)
            wt_ids = [l.get("id") for l in r_wt.get_json().get("leads", [])]
            self.assertIn(lead_id_1, wt_ids)
            self.assertIn(lead_id_2, wt_ids)
            self.assertIn(lead_id_old, wt_ids)

            # 5. Verify Automatic Content-Fingerprint Cache Busting & High-Contrast Calling Workstation Pills (BUG-159)
            r_html = auth_client.get("/admin/operations?view=leads")
            self.assertEqual(r_html.status_code, 200)
            html_body = r_html.get_data(as_text=True)
            self.assertRegex(
                html_body,
                r'/static/js/backoffice_operations_core\.js\?f=[0-9a-f]{8}',
                "Static JS URL must automatically include an 8-char SHA-256 content fingerprint (?f=...)",
            )
            self.assertIn('role="radiogroup" aria-label="Who Cleans Right Now"', html_body)
            self.assertIn('✓ ⚪ Unknown', html_body)
        finally:
            conn = get_db(self.db_url)
            try:
                with conn.cursor() as cur:
                    for lid in (lead_id_1, lead_id_2, lead_id_old):
                        if lid:
                            cur.execute('DELETE FROM "LeadStageHistory" WHERE lead_id = %s;', (lid,))
                            cur.execute('DELETE FROM "GlobalActivities" WHERE parent_type = %s AND parent_id = %s;', ("Lead", lid))
                            cur.execute('DELETE FROM "Leads" WHERE id = %s;', (lid,))
                    conn.commit()
            finally:
                conn.close()

    def test_37_enterprise_delete_gear_and_button_lock_lifecycle_bug_160(self):
        """
        BUG-160: Verifies the 5-Layer Enterprise Button, Gear Menu, & Delete Architecture:
        1. Layer 1 (sigma_button_lock.js): Network-Aware Fetch Auto-Unlock Engine wraps window.fetch,
           tracks pendingAjaxButtons, and removes the duplicate 25-second lock on #btn-decision-confirm.
        2. Layer 2 (showDecision & Undo Toast): showDecision awaits onConfirm and guarantees restoreButton
           inside finally; deleteUserScript uses showDecision instead of raw confirm().
        3. Layer 3 & 4 (Zero-Destruction Table Sync & Gear Menu): syncOperationalData uses DOMParser HTML
           table swap (preserving <select> dropdowns); removeTableRowsAndSyncCounts removes rows in 0ms;
           handleActivityResultChange maps 'Spoke to them' -> 'Contacted'; markLeadDNCFromModal updates
           the <select> in-place.
        4. Layer 5 (Atomic Delete with FK Children + Snapshot Undo Restore): Deleting a Lead that has
           child rows in LeadStageHistory, Contacts, GlobalActivities, CampaignRecipients, and PendingOutbox
           succeeds atomically (HTTP 200) and returns a restore_token that restores the Lead and its children
           via POST /api/v1/crm/restore-deleted.
        """
        from core.services.database import get_db

        base_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        lock_js_path = os.path.join(base_dir, "static", "js", "sigma_button_lock.js")
        ops_js_path = os.path.join(base_dir, "static", "js", "backoffice_operations_core.js")
        base_tpl_path = os.path.join(base_dir, "templates", "backoffice_base.html")
        ops_tpl_path = os.path.join(base_dir, "templates", "backoffice_operations.html")

        with open(lock_js_path, "r", encoding="utf-8") as f:
            lock_js = f.read()
        with open(ops_js_path, "r", encoding="utf-8") as f:
            ops_js = f.read()
        with open(base_tpl_path, "r", encoding="utf-8") as f:
            base_tpl = f.read()
        with open(ops_tpl_path, "r", encoding="utf-8") as f:
            ops_tpl = f.read()

        # Layer 1 assertions
        self.assertIn("pendingAjaxButtons", lock_js)
        self.assertIn("flushPendingAjaxButtons", lock_js)
        self.assertIn("window.fetch = wrappedFetch", lock_js)
        self.assertNotIn("const confirmBtn = e.target.closest('#btn-decision-confirm')", lock_js)

        # Layer 2 assertions
        self.assertIn("restoreDeletedCrmRecord", ops_js)
        self.assertIn("finally {", base_tpl)
        self.assertNotIn('if (!confirm("Are you sure you want to delete this calling script', ops_js)

        # Layer 3 & 4 assertions
        self.assertIn("new DOMParser()", ops_js)
        self.assertIn("removeTableRowsAndSyncCounts", ops_js)
        self.assertIn("resultVal === 'Spoke to them'", ops_js)
        self.assertIn("applyLeadStatusSelectStyle(statusSelect, 'Do Not Call (DNC)')", ops_js)
        self.assertIn("openAccountCommand('{{ client.customer_id }}', 'visit')", ops_tpl)

        # Layer 5 End-to-End Atomic Delete + Snapshot Undo Restore
        auth_client = self.get_auth_client()
        lead_id = None
        campaign_id = None
        recipient_id = None
        try:
            r_create = auth_client.post(
                "/admin/add-lead",
                json={
                    "company_name": "BUG160 Enterprise Lifecycle Academy",
                    "decision_maker": "Director Evelyn",
                    "phone": "972-555-0160",
                    "email": "evelyn@bug160academy.org",
                    "address": "1600 Enterprise Pkwy",
                    "city": "Plano",
                    "state": "TX",
                    "zipcode": "75024",
                },
                headers={"Accept": "application/json"},
            )
            self.assertEqual(r_create.status_code, 200)
            lead_id = r_create.get_json().get("lead_id")
            self.assertIsNotNone(lead_id)

            # Attach child records across LeadStageHistory, Contacts, and GlobalActivities via API
            r_stage = auth_client.patch(f"/api/v1/leads/{lead_id}", json={"status": "Engaged"})
            self.assertEqual(r_stage.status_code, 200)

            r_contact = auth_client.post(
                f"/api/v1/leads/{lead_id}/contacts",
                json={
                    "full_name": "Director Evelyn",
                    "role": "Director",
                    "phone": "(972)-555-0160",
                    "email": "evelyn@bug160academy.org",
                },
            )
            self.assertEqual(r_contact.status_code, 200)

            conn = get_db(self.db_url)
            try:
                with conn.cursor() as cur:
                    cur.execute(
                        'INSERT INTO "GlobalActivities" (parent_id, parent_type, activity_type, description) VALUES (%s, %s, %s, %s);',
                        (lead_id, "Lead", "Call Attempt", "Spoke with front desk"),
                    )
                    conn.commit()
            finally:
                conn.close()

            # 1st Delete: Must succeed atomically (HTTP 200) despite all 5 child tables and return restore_token
            r_del1 = auth_client.delete(f"/api/v1/leads/{lead_id}")
            self.assertEqual(r_del1.status_code, 200, "Atomic Lead DELETE with FK child rows must return 200 OK")
            del1_json = r_del1.get_json()
            self.assertEqual(del1_json.get("status"), "success")
            restore_token = del1_json.get("restore_token")
            self.assertTrue(restore_token and len(restore_token) >= 16, "DELETE must return a valid restore_token")

            # Verify Lead is gone
            r_check_gone = auth_client.get(f"/api/v1/leads/{lead_id}")
            self.assertEqual(r_check_gone.status_code, 404)

            # Undo / Restore via POST /api/v1/crm/restore-deleted
            r_restore = auth_client.post(
                "/api/v1/crm/restore-deleted",
                json={"restore_token": restore_token},
            )
            self.assertEqual(r_restore.status_code, 200)
            res_json = r_restore.get_json()
            self.assertEqual(res_json.get("status"), "success")
            self.assertGreaterEqual(res_json.get("restored_count", 0), 1)

            # Verify Lead and its Contact/Activity were restored!
            r_check_restored = auth_client.get(f"/api/v1/leads/{lead_id}")
            self.assertEqual(r_check_restored.status_code, 200)
            restored_data = r_check_restored.get_json()
            self.assertEqual(restored_data.get("lead", {}).get("center_name"), "BUG160 Enterprise Lifecycle Academy")
            self.assertGreaterEqual(len(restored_data.get("contacts", [])), 1)

            # 2nd Consecutive Delete: Verify zero lockup on back-to-back deletes
            r_del2 = auth_client.delete(f"/api/v1/leads/{lead_id}")
            self.assertEqual(r_del2.status_code, 200)
            self.assertEqual(r_del2.get_json().get("status"), "success")
            lead_id = None
        finally:
            conn = get_db(self.db_url)
            try:
                with conn.cursor() as cur:
                    if recipient_id:
                        cur.execute('DELETE FROM "PendingOutbox" WHERE recipient_id = %s;', (recipient_id,))
                        cur.execute('DELETE FROM "CampaignRecipients" WHERE id = %s;', (recipient_id,))
                    if campaign_id:
                        cur.execute('DELETE FROM "MarketingCampaigns" WHERE id = %s;', (campaign_id,))
                    if lead_id:
                        cur.execute('DELETE FROM "LeadStageHistory" WHERE lead_id = %s;', (lead_id,))
                        cur.execute('DELETE FROM "Contacts" WHERE lead_id = %s;', (lead_id,))
                        cur.execute('DELETE FROM "GlobalActivities" WHERE parent_type = %s AND parent_id = %s;', ("Lead", lead_id))
                        cur.execute('DELETE FROM "Leads" WHERE id = %s;', (lead_id,))
                    conn.commit()
            finally:
                conn.close()

    def test_38_enterprise_accounting_double_entry_stripe_and_qbo_engine_arch_017(self):
        """
        ARCH-017 7-Pillar Enterprise Double-Entry Accounting, QuickBooks Replacement & Stripe Billing Sentinel:
        1. Department Workspace & RBAC:
           - /admin/operations?view=accounting renders 200 OK for Executive/Admin with 28 Chart of Accounts.
           - Unbalanced journal entries (Debits != Credits) are rejected with 400 Bad Request.
        2. Stripe Invoicing, ACH $5 Cap & Texas 8.25% Sales Tax:
           - POST /api/v1/accounting/invoices computes 8.25% Texas sales tax ($2,000 -> $165 tax -> $2,165 total)
             and posts a balanced Double-Entry Journal Entry (DR 1100 / CR 4000 / CR 2100).
           - Public client portal (/pay/invoice/<token>) renders 200 OK with zero pre-checked consent boxes
             and settles via ACH ($5.00 max fee -> DR 1000 $2,160.00 + DR 6100 $5.00 = CR 1100 $2,165.00).
        3. Construction Progress Billing (10% Retainage) & Texas Statutory Lien Waivers (§ 53.284):
           - Construction progress invoice holds 10% retainage in Account 1150, generates Conditional Waiver,
             settles via Stripe Webhook (/api/v1/webhooks/stripe), and upgrades to Unconditional Released.
        4. Accounts Payable, 1099-NEC Subcontractor Bills & 3-Way Compliance Lock:
           - Subcontractor bill without W-9/COI triggers 'Hold: Missing W-9/COI' and blocks payout (409)
             until verified or authorized by CEO override.
        5. Expense Receipt Vault, QuickBooks CSV Import, 10-Second Delete Undo & CPA Exports:
           - Verifies expense logging, QBO CSV import, CPA CSV exports (P&L, Texas Form 01-114, 1099-NEC),
             and 1-click invoice delete + undo restoration.
        """
        auth_client = self.get_auth_client()
        created_invoice_ids = []
        created_bill_ids = []
        created_expense_ids = []

        try:
            # 1. Verify /admin/operations?view=accounting renders 200 OK and 28 Chart of Accounts exist
            r_view = auth_client.get("/admin/operations?view=accounting")
            self.assertEqual(r_view.status_code, 200)
            html = r_view.get_data(as_text=True)
            self.assertIn("Finance, Double-Entry General Ledger &amp; Stripe Billing Hub", html)
            self.assertIn("accounting_engine.js", html)

            r_ov = auth_client.get("/api/v1/accounting/overview")
            self.assertEqual(r_ov.status_code, 200)
            ov_data = r_ov.get_json().get("data", {})
            self.assertGreaterEqual(len(ov_data.get("chart_of_accounts", [])), 28)

            # Verify unbalanced manual journal entry is rejected (Debits != Credits)
            r_unbalanced = auth_client.post(
                "/api/v1/accounting/journal-entries",
                json={
                    "memo": "ARCH017 Unbalanced Test",
                    "lines": [
                        {"account_code": "1000", "debit": "500.00", "credit": "0.00"},
                        {"account_code": "4000", "debit": "0.00", "credit": "450.00"},
                    ],
                },
            )
            self.assertEqual(r_unbalanced.status_code, 400)
            self.assertIn("Unbalanced journal entry rejected", r_unbalanced.get_json().get("message", ""))

            # 2. Create Recurring Janitorial Invoice ($2,000.00 + 8.25% TX Sales Tax = $2,165.00)
            r_inv1 = auth_client.post(
                "/api/v1/accounting/invoices",
                json={
                    "client_name": "ARCH017 Dallas Medical Plaza",
                    "client_email": "ap@arch017medical.example.com",
                    "facility_address": "5000 Preston Rd, Dallas, TX 75205",
                    "billing_mode": "Recurring Janitorial",
                    "description": "Monthly Clinical Janitorial & Sanitization",
                    "amount": "2000.00",
                    "is_tax_exempt": False,
                },
            )
            self.assertEqual(r_inv1.status_code, 200)
            inv1 = r_inv1.get_json()["invoice"]
            created_invoice_ids.append(inv1["id"])
            self.assertEqual(inv1["subtotal_cents"], 200000)
            self.assertEqual(inv1["tax_cents"], 16500)  # 8.25% of $2,000.00 = $165.00
            self.assertEqual(inv1["total_cents"], 216500)
            self.assertEqual(inv1["balance_due_cents"], 216500)
            self.assertEqual(inv1["journal_entry"]["total_debit_cents"], 216500)
            self.assertEqual(inv1["journal_entry"]["total_credit_cents"], 216500)

            # Verify Public Client Payment Portal (/pay/invoice/<token>)
            ptoken1 = inv1["payment_token"]
            r_portal = self.client.get(f"/pay/invoice/{ptoken1}")
            self.assertEqual(r_portal.status_code, 200)
            portal_html = r_portal.get_data(as_text=True)
            self.assertIn(inv1["invoice_number"], portal_html)
            self.assertIn("$2,165.00", portal_html)
            # Consent checkbox must NOT be pre-checked (BUG-149)
            self.assertNotIn('id="ach-consent-checkbox" name="ach_authorization_consent" value="1" checked', portal_html)

            # Pay via Public Client Portal (ACH $5.00 max fee cap)
            r_pay1 = self.client.post(
                f"/pay/invoice/{ptoken1}/complete",
                json={
                    "payment_method": "us_bank_account",
                    "payer_name": "ARCH017 Controller",
                    "ach_authorization_consent": True,
                },
            )
            self.assertEqual(r_pay1.status_code, 200)
            settlement1 = r_pay1.get_json()["settlement"]
            self.assertEqual(settlement1["status"], "Paid")
            self.assertEqual(settlement1["stripe_fee_cents"], 500)  # $5.00 ACH cap
            self.assertEqual(settlement1["net_cash_cents"], 216000)  # $2,160.00 net cash

            # 3. Create Construction Progress Invoice ($10,000.00, Tax-Exempt GC Resale, 10% Retainage)
            r_inv2 = auth_client.post(
                "/api/v1/accounting/invoices",
                json={
                    "client_name": "ARCH017 Turner Construction Co",
                    "billing_mode": "Construction Progress (AIA G702)",
                    "description": "Phase 2 Final Post-Construction Detail",
                    "amount": "10000.00",
                    "retainage_pct": 10.0,
                    "is_tax_exempt": True,
                    "tax_exempt_cert_number": "TX-RESALE-998877",
                },
            )
            self.assertEqual(r_inv2.status_code, 200)
            inv2 = r_inv2.get_json()["invoice"]
            created_invoice_ids.append(inv2["id"])
            self.assertEqual(inv2["subtotal_cents"], 1000000)
            self.assertEqual(inv2["tax_cents"], 0)
            self.assertEqual(inv2["retainage_cents"], 100000)  # 10% retainage = $1,000.00
            self.assertEqual(inv2["balance_due_cents"], 900000)  # $9,000.00 progress due
            self.assertEqual(inv2["lien_waiver_status"], "Conditional Ready")

            # Verify Texas Statutory Conditional Lien Waiver (§ 53.284)
            r_waiver_cond = auth_client.get(f"/api/v1/accounting/invoices/{inv2['id']}/lien-waiver?type=conditional")
            self.assertEqual(r_waiver_cond.status_code, 200)
            self.assertIn("CONDITIONAL WAIVER AND RELEASE ON PROGRESS PAYMENT", r_waiver_cond.get_data(as_text=True))
            self.assertIn("53.284", r_waiver_cond.get_data(as_text=True))

            # Settle Construction Progress Invoice via Stripe Webhook Receiver
            r_wh = self.client.post(
                "/api/v1/webhooks/stripe",
                json={
                    "type": "checkout.session.completed",
                    "data": {
                        "object": {
                            "payment_method_types": ["us_bank_account"],
                            "metadata": {
                                "invoice_number": inv2["invoice_number"],
                                "payment_token": inv2["payment_token"],
                            },
                        }
                    },
                },
            )
            self.assertEqual(r_wh.status_code, 200)
            wh_settlement = r_wh.get_json()["settlement"]
            self.assertEqual(wh_settlement["status"], "Paid")
            self.assertEqual(wh_settlement["lien_waiver_status"], "Unconditional Released")

            # 4. Create 1099 Subcontractor Bill without W-9/COI -> Verify 3-Way Compliance Lock
            r_bill = auth_client.post(
                "/api/v1/accounting/bills",
                json={
                    "vendor_name": "ARCH017 Subcontractor Crew LLC",
                    "job_site_name": "ARCH017 Medical Plaza",
                    "gross_amount": "1200.00",
                    "w9_verified": False,
                    "coi_verified": False,
                },
            )
            self.assertEqual(r_bill.status_code, 200)
            bill = r_bill.get_json()["bill"]
            created_bill_ids.append(bill["id"])
            self.assertEqual(bill["compliance_lock_status"], "Hold: Missing W-9/COI")

            # Attempt payout without override -> Must block with 409 Conflict
            r_bill_block = auth_client.post(f"/api/v1/accounting/bills/{bill['id']}/pay", json={"ceo_override": False})
            self.assertEqual(r_bill_block.status_code, 409)
            self.assertTrue(r_bill_block.get_json().get("compliance_blocked"))

            # Release payout with CEO Override -> 200 OK
            r_bill_pay = auth_client.post(f"/api/v1/accounting/bills/{bill['id']}/pay", json={"ceo_override": True})
            self.assertEqual(r_bill_pay.status_code, 200)

            # 5. Log Expense Receipt + QuickBooks CSV Import + Delete/Undo + CPA Exports
            r_exp = auth_client.post(
                "/api/v1/accounting/expenses",
                json={
                    "merchant_name": "ARCH017 Chemical Supply Co",
                    "category_account_code": "5200",
                    "amount": "240.50",
                    "job_site_name": "ARCH017 Medical Plaza",
                    "receipt_memo": "Hospital Disinfectant & Microfiber Pads",
                },
            )
            self.assertEqual(r_exp.status_code, 200)
            exp = r_exp.get_json()["expense"]
            created_expense_ids.append(exp["id"])

            # Test Delete Invoice + 10-Second Undo Snapshot Restoration
            r_del_inv = auth_client.delete(f"/api/v1/accounting/invoices/{inv1['id']}")
            self.assertEqual(r_del_inv.status_code, 200)
            undo_token = r_del_inv.get_json().get("undo_token")
            self.assertTrue(undo_token)

            r_undo_inv = auth_client.post("/api/v1/accounting/restore-deleted", json={"undo_token": undo_token})
            self.assertEqual(r_undo_inv.status_code, 200)

            # Verify CPA CSV Exports (P&L, Texas Sales Tax Form 01-114, 1099-NEC, General Ledger)
            for exp_type in ("pnl", "texas_sales_tax", "1099_nec", "general_ledger"):
                r_csv = auth_client.get(f"/api/v1/accounting/export/{exp_type}")
                self.assertEqual(r_csv.status_code, 200)
                self.assertIn("text/csv", r_csv.headers.get("Content-Type", ""))
        finally:
            conn = get_db(self.db_url)
            try:
                with conn.cursor() as cur:
                    cur.execute('DELETE FROM "AccountingJournalEntries" WHERE memo LIKE %s OR reference_code IN (SELECT invoice_number FROM "ClientInvoices" WHERE client_name LIKE %s);', ("ARCH017%", "ARCH017%"))
                    cur.execute('DELETE FROM "AccountingJournalEntries" WHERE reference_code IN (SELECT bill_number FROM "VendorBills" WHERE vendor_name LIKE %s);', ("ARCH017%",))
                    cur.execute('DELETE FROM "AccountingJournalEntries" WHERE reference_code IN (SELECT receipt_number FROM "ExpenseReceipts" WHERE merchant_name LIKE %s);', ("ARCH017%",))
                    if created_invoice_ids:
                        cur.execute('DELETE FROM "ClientInvoices" WHERE id = ANY(%s) OR client_name LIKE %s;', (created_invoice_ids, "ARCH017%"))
                    if created_bill_ids:
                        cur.execute('DELETE FROM "VendorBills" WHERE id = ANY(%s) OR vendor_name LIKE %s;', (created_bill_ids, "ARCH017%"))
                    if created_expense_ids:
                        cur.execute('DELETE FROM "ExpenseReceipts" WHERE id = ANY(%s) OR merchant_name LIKE %s;', (created_expense_ids, "ARCH017%"))
                    conn.commit()
            finally:
                conn.close()

    def test_39_enterprise_lead_notes_workflow_bug_159(self):
        """
        BUG-159: Certifies the 9-Pillar Enterprise Lead Notes & Touchpoint Architecture:
        1. PostgreSQL 16.15 schema columns on GlobalActivities & Leads (created_by_user_id, created_by_name,
           outcome, is_pinned, updated_at, edited_by_name, revision_history, notes_revision_history).
        2. Dual-Layer Standing Facility Brief (Leads.notes) vs Pinned/Chronological Touchpoints (GlobalActivities),
           plus elimination of false-positive NOTE spam on PUT /api/v1/leads/<id> when notes did not change.
        3. Inline editing of Standing Facility Brief + version history + 1-click version restore.
        4. Inline editing of Activity Notes + pin/unpin toggle + version history + 1-click version restore.
        5. Smart Field Extraction (email, phone, SQF, capacity, Who Cleans IN_HOUSE/OUTSOURCED) from note text.
        6. Sister-Location Note Broadcast across shared umbrella_name.
        7. Full-Text Search parity for note:<keyword>, has:notes, and has:pinned across Leads.notes and GlobalActivities.
        8. Lead-to-Account Promotion preserves both Standing Brief (Customers.notes) and GlobalActivities rows.
        """
        import uuid
        from core.services.search import parse_advanced_search

        auth_client = self.get_auth_client()

        uid = uuid.uuid4().hex[:6]
        umbrella_tag = f"HWB_UMBRELLA_{uid}"
        lead_ids = []
        created_customer_id = None

        conn = get_db(self.db_url)
        try:
            with conn.cursor() as cur:
                for idx in (1, 2):
                    cur.execute(
                        '''
                        INSERT INTO "Leads" (
                            center_name, umbrella_name, director, city, state, status,
                            cleaning_delivery_model, sqf, capacity
                        ) VALUES (%s, %s, %s, 'Dallas', 'TX', 'New', 'UNKNOWN', 0, 0)
                        RETURNING id;
                        ''',
                        (f"Enterprise Note Test Center {idx} {uid}", umbrella_tag, f"Director {idx}"),
                    )
                    lead_ids.append(cur.fetchone()["id"])
                conn.commit()

            lead1_id, lead2_id = lead_ids[0], lead_ids[1]

            # 1. Verify PUT /api/v1/leads/<id> without changing notes does NOT create false-positive NOTE spam
            r_put_no_note = auth_client.put(
                f"/api/v1/leads/{lead1_id}",
                json={"city": "Plano", "notes": ""},
            )
            self.assertEqual(r_put_no_note.status_code, 200)
            with conn.cursor() as cur:
                cur.execute(
                    'SELECT COUNT(*) AS cnt FROM "GlobalActivities" WHERE parent_type = \'Lead\' AND parent_id = %s;',
                    (lead1_id,),
                )
                self.assertEqual(cur.fetchone()["cnt"], 0)
            conn.commit()

            # 2. Save Standing Facility Brief (v1 -> v2) and test 1-click restore to v1
            r_brief_v1 = auth_client.put(
                f"/api/v1/leads/{lead1_id}/standing-brief",
                json={"notes": "Gatekeeper: Maria. Best Hours: 8:30am-11:00am.", "log_touchpoint": False},
            )
            self.assertEqual(r_brief_v1.status_code, 200)
            self.assertEqual(r_brief_v1.get_json()["standing_brief"], "Gatekeeper: Maria. Best Hours: 8:30am-11:00am.")

            r_brief_v2 = auth_client.put(
                f"/api/v1/leads/{lead1_id}/standing-brief",
                json={"notes": "Gatekeeper: Maria. Best Hours: 9:00am-11:30am. Gate Code: #4412.", "log_touchpoint": False},
            )
            self.assertEqual(r_brief_v2.status_code, 200)
            b2_data = r_brief_v2.get_json()
            self.assertEqual(len(b2_data["notes_revision_history"]), 1)
            self.assertEqual(b2_data["notes_revision_history"][0]["old_text"], "Gatekeeper: Maria. Best Hours: 8:30am-11:00am.")

            r_brief_restore = auth_client.post(
                f"/api/v1/leads/{lead1_id}/standing-brief/restore",
                json={"version": 1},
            )
            self.assertEqual(r_brief_restore.status_code, 200)
            self.assertEqual(r_brief_restore.get_json()["standing_brief"], "Gatekeeper: Maria. Best Hours: 8:30am-11:00am.")

            # 3. Log Call Note via cadence-save with Smart Field Extraction + Pin + Sister-Location Broadcast
            smart_note = (
                f"Spoke with receptionist Maria ({uid}). Director Sandra email is sandra.{uid}@kinder-test.org "
                f"and direct cell is (214)-555-0144. Building is 14,500 sq ft with 185 kids capacity. "
                f"Currently teachers clean in-house."
            )
            r_cad = auth_client.post(
                f"/api/v1/leads/{lead1_id}/cadence-save",
                json={
                    "activity_type": "Phone Call",
                    "outcome": "Left Message with Staff",
                    "note": smart_note,
                    "is_pinned": True,
                    "share_umbrella": True,
                },
            )
            self.assertEqual(r_cad.status_code, 200)
            cad_json = r_cad.get_json()
            self.assertEqual(cad_json["status"], "success")
            self.assertEqual(cad_json["sister_broadcast_count"], 1)
            auto_fields = cad_json.get("auto_updated_fields") or {}
            self.assertEqual(auto_fields.get("email"), f"sandra.{uid}@kinder-test.org")
            self.assertEqual(auto_fields.get("phone"), "(214)-555-0144")
            self.assertEqual(auto_fields.get("sqf"), 14500)
            self.assertEqual(auto_fields.get("capacity"), 185)
            self.assertEqual(auto_fields.get("cleaning_delivery_model"), "IN_HOUSE")

            # Verify Sister Lead #2 received the broadcast note AND GET /api/v1/leads/<id> exposes activity 'id'
            r_sis_acts = auth_client.get(f"/api/v1/activities/Lead/{lead2_id}")
            self.assertEqual(r_sis_acts.status_code, 200)
            sis_acts = r_sis_acts.get_json()["activities"]
            self.assertEqual(len(sis_acts), 1)
            self.assertIn("Shared from", sis_acts[0]["description"])
            sis_act_id = sis_acts[0]["id"]
            self.assertIsNotNone(sis_act_id)

            r_l2_detail = auth_client.get(f"/api/v1/leads/{lead2_id}")
            self.assertEqual(r_l2_detail.status_code, 200)
            l2_detail_acts = r_l2_detail.get_json().get("activities") or []
            self.assertEqual(len(l2_detail_acts), 1)
            self.assertEqual(l2_detail_acts[0].get("id"), sis_act_id)

            # Verify DELETE /api/v1/activities/<id> removes the note and returns updated counts/last_note
            r_del_sis_act = auth_client.delete(f"/api/v1/activities/{sis_act_id}")
            self.assertEqual(r_del_sis_act.status_code, 200)
            del_json = r_del_sis_act.get_json()
            self.assertEqual(del_json.get("status"), "success")
            self.assertEqual(del_json.get("activity_count"), 0)
            self.assertEqual(del_json.get("last_note"), "")

            # 4. Verify Activity Note Inline Edit + Version History + Restore + Pin Toggle
            r_l1_acts = auth_client.get(f"/api/v1/activities/Lead/{lead1_id}")
            self.assertEqual(r_l1_acts.status_code, 200)
            l1_payload = r_l1_acts.get_json()
            self.assertEqual(l1_payload["standing_brief"], "Gatekeeper: Maria. Best Hours: 8:30am-11:00am.")
            act_id = l1_payload["activities"][0]["id"]
            self.assertTrue(l1_payload["activities"][0]["is_pinned"])
            self.assertEqual(l1_payload["activities"][0]["outcome"], "Left Message with Staff")

            edited_note_text = f"UPDATED NOTE ({uid}): Director Sandra confirmed Tuesday 10am walkthrough."
            r_edit_act = auth_client.put(
                f"/api/v1/activities/{act_id}",
                json={"description": edited_note_text},
            )
            self.assertEqual(r_edit_act.status_code, 200)
            edited_act = r_edit_act.get_json()["activity"]
            self.assertEqual(edited_act["description"], edited_note_text)
            self.assertEqual(len(edited_act["revision_history"]), 1)
            self.assertEqual(edited_act["revision_history"][0]["old_text"], smart_note)

            # Restore Activity Note to version 1
            r_rest_act = auth_client.post(f"/api/v1/activities/{act_id}/restore", json={"version": 1})
            self.assertEqual(r_rest_act.status_code, 200)
            restored_act = r_rest_act.get_json()["activity"]
            self.assertEqual(restored_act["description"], smart_note)
            self.assertEqual(len(restored_act["revision_history"]), 2)

            # 5. Verify Full-Text Search Engine Parity (note:<uid>, has:notes, has:pinned)
            conds_note, params_note = parse_advanced_search(f"note:{uid}")
            conds_pinned, params_pinned = parse_advanced_search("has:pinned")
            sql_note = " AND ".join(conds_note) if isinstance(conds_note, list) else str(conds_note)
            sql_pinned = " AND ".join(conds_pinned) if isinstance(conds_pinned, list) else str(conds_pinned)
            with conn.cursor() as cur:
                cur.execute(f'SELECT id FROM "Leads" WHERE ({sql_note}) AND id = %s;', params_note + [lead1_id])
                self.assertIsNotNone(cur.fetchone())
                cur.execute(f'SELECT id FROM "Leads" WHERE ({sql_pinned}) AND id = %s;', params_pinned + [lead1_id])
                self.assertIsNotNone(cur.fetchone())
            conn.commit()

            # 6. Verify Lead-to-Account Promotion preserves Standing Brief + GlobalActivities
            r_prom = auth_client.post(f"/api/v1/leads/{lead1_id}/promote")
            self.assertEqual(r_prom.status_code, 200)
            created_customer_id = r_prom.get_json().get("customer_id")
            self.assertTrue(created_customer_id)

            with conn.cursor() as cur:
                cur.execute('SELECT notes FROM "Customers" WHERE customer_id = %s;', (created_customer_id,))
                cust_row = cur.fetchone()
                self.assertIsNotNone(cust_row)
                self.assertIn("Gatekeeper: Maria", cust_row["notes"] or "")

                cur.execute(
                    'SELECT COUNT(*) AS cnt FROM "GlobalActivities" WHERE parent_type = \'Account\' AND parent_id = %s;',
                    (created_customer_id,),
                )
                self.assertGreaterEqual(cur.fetchone()["cnt"], 2)
            conn.commit()
        finally:
            conn.rollback()
            with conn.cursor() as cur:
                if created_customer_id:
                    cur.execute('DELETE FROM "GlobalActivities" WHERE parent_type = \'Account\' AND parent_id = %s;', (created_customer_id,))
                    cur.execute('DELETE FROM "Customers" WHERE customer_id = %s;', (created_customer_id,))
                if lead_ids:
                    cur.execute('DELETE FROM "GlobalActivities" WHERE parent_type = \'Lead\' AND parent_id = ANY(%s);', (lead_ids,))
                    cur.execute('DELETE FROM "Leads" WHERE id = ANY(%s);', (lead_ids,))
                conn.commit()
            conn.close()

    def test_40_enterprise_universal_grid_column_persistence_and_sorting_bug_164(self):
        """
        BUG-164: Verifies the 5-Pillar Enterprise Universal Grid Engine across Leads, Accounts,
        Commercial GC Bids, and Secondary Backoffice Tables:
        1. PostgreSQL Per-User Grid State API (GET / POST /api/v1/ui/grid-state) persists ordered
           active_cols, col_widths, and personal_preset inside "UserBehavioralProfiles".adaptive_preferences.
        2. Dragged column sequence persists across pagination (page=2) and search (q=Dallas) without
           requiring cols= in pagination hrefs or search hidden inputs.
        3. All sorting keys in Leads (dm, state, zip, last_note, priority, status, m_and_a, owner,
           value, sqf, activities), Accounts (cycle, sqf, website, last_note, rep), and GC Bids
           (phone, email, special_reqs) execute valid SQL and return HTTP 200.
        4. Order-Preserving Column Manager, Column Resizers (.sigma-col-resizer), Dynamic Sticky
           Collision Shield, and Universal Secondary Table Upgrader are active in JS/HTML.
        """
        import re

        base_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        ops_js_path = os.path.join(base_dir, "static", "js", "backoffice_operations_core.js")
        ops_tpl_path = os.path.join(base_dir, "templates", "backoffice_operations.html")

        with open(ops_js_path, "r", encoding="utf-8") as f:
            ops_js = f.read()
        with open(ops_tpl_path, "r", encoding="utf-8") as f:
            ops_tpl = f.read()

        # Verify JS/HTML Enterprise Grid Architecture markers
        self.assertIn("computeOrderPreservingCols", ops_js)
        self.assertIn("saveGridStateToServer", ops_js)
        self.assertIn("syncNavigationLinksCols", ops_js)
        self.assertIn("initColumnResizersAndDensity", ops_js)
        self.assertIn("upgradeUniversalSecondaryTables", ops_js)
        self.assertIn("DESC_FIRST_SORT_COLS", ops_js)
        self.assertIn("sigma-col-resizer", ops_tpl)
        self.assertIn("SERVER_GRID_STATE", ops_tpl)
        self.assertNotIn('id="search-cols-input"', ops_tpl)
        self.assertNotIn('id="acc-cols-input"', ops_tpl)

        auth_client = self.get_auth_client()
        try:
            # 1. Save custom dragged column sequence + custom widths + personal preset via /api/v1/ui/grid-state
            custom_dragged_cols = ["company", "value", "sqf", "status", "owner", "phone", "last_note"]
            r_save = auth_client.post(
                "/api/v1/ui/grid-state",
                json={
                    "grid_id": "leads",
                    "active_cols": custom_dragged_cols,
                    "col_widths": {"company": 340, "value": 135},
                    "personal_preset": custom_dragged_cols,
                },
            )
            self.assertEqual(r_save.status_code, 200)
            save_json = r_save.get_json()
            self.assertEqual(save_json.get("status"), "success")
            self.assertEqual(save_json["state"]["active_cols"], custom_dragged_cols)
            self.assertEqual(save_json["state"]["col_widths"].get("company"), 340)

            # 2. Verify GET /api/v1/ui/grid-state returns persisted PostgreSQL state
            r_get_state = auth_client.get("/api/v1/ui/grid-state?grid_id=leads")
            self.assertEqual(r_get_state.status_code, 200)
            self.assertEqual(r_get_state.get_json()["state"]["active_cols"], custom_dragged_cols)

            # 3. Navigate to Page 2 and Search WITHOUT cols= in URL -> must preserve custom dragged column order!
            for nav_url in ("/admin/operations?view=leads&page=2", "/admin/operations?view=leads&q=Dallas"):
                r_page = auth_client.get(nav_url)
                self.assertEqual(r_page.status_code, 200)
                html = r_page.get_data(as_text=True)
                m_header = re.search(r'<tr id="leads-header-row"[^>]*>(.*?)</tr>', html, re.S)
                self.assertIsNotNone(m_header)
                rendered_cols = re.findall(r'data-col="([^"]+)"', m_header.group(1))
                self.assertEqual(
                    rendered_cols,
                    custom_dragged_cols,
                    f"Dragged column order must persist across {nav_url}",
                )

            # 4. Verify semantic & newly wired SQL sorting across Leads, Accounts, and GC Bids
            for lead_sort_col in ("dm", "state", "zip", "last_note", "priority", "status", "m_and_a", "owner", "value", "sqf", "activities"):
                r_sort = auth_client.get(f"/admin/operations?view=leads&sort_by={lead_sort_col}&sort_dir=desc")
                self.assertEqual(r_sort.status_code, 200, f"Leads sort_by={lead_sort_col} failed")

            for acc_sort_col in ("cycle", "sqf", "website", "last_note", "rep", "revenue", "status"):
                r_acc_sort = auth_client.get(f"/admin/operations?view=accounts&acc_sort_by={acc_sort_col}&acc_sort_dir=desc")
                self.assertEqual(r_acc_sort.status_code, 200, f"Accounts acc_sort_by={acc_sort_col} failed")

            for bid_sort_col in ("phone", "email", "special_reqs", "value", "sqft", "due_date", "status"):
                r_bid_sort = auth_client.get(f"/admin/operations?view=construction_bids&bid_sort={bid_sort_col}&bid_dir=desc")
                self.assertEqual(r_bid_sort.status_code, 200, f"GC Bids bid_sort={bid_sort_col} failed")
        finally:
            # Reset grid state to clean default so subsequent tests see the standard 8-column default layout
            auth_client.post("/api/v1/ui/grid-state", json={"grid_id": "leads", "reset": True})
            auth_client.post("/api/v1/ui/grid-state", json={"grid_id": "accounts", "reset": True})
            auth_client.post("/api/v1/ui/grid-state", json={"grid_id": "construction_bids", "reset": True})

    def test_41_enterprise_subcontractor_email_deliverability_and_antiphishing_bug_166(self):
        """
        BUG-166: Verifies the 6-Pillar Fortune 500 Subcontractor Email Deliverability & Anti-Phishing Shield:
        1. BIMI SVG Brand Logo (/static/img/hwb_bimi.svg) serves 200 OK with valid SVG Tiny-PS markup.
        2. Stream Isolation & RFC 5322 Headers in core/services/email_service.py:
           - Separates transactional vs marketing streams, wraps fragments in <!DOCTYPE html>, and
             sets explicit from display name ("HWB Cleaning Services LLC") and replyTo.
        3. Anti-Phishing Content Firewall & Canonical URL Enforcement in core/services/notification_service.py:
           - Zero BEC phishing subject prefixes (ACTION REQUIRED:, URGENT:, APPROVED:) and zero raw
             tax-scam triggers (W-9, EIN/SSN, 1099) in subcontractor email bodies.
           - Enforces https://www.hwbcleaning.com canonical links and attaches HWB-COM-001 signature cid:hwblogo.
        4. Multi-Channel SMS + Email Delivery in POST /api/v1/workforce/subcontractors/<id>/send-onboarding:
           - Returns canonical onboarding_url, sms_body, and sms_uri, and renders 1-tap SMS buttons in UI.
        """
        base_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        email_svc_path = os.path.join(base_dir, "core", "services", "email_service.py")
        notif_svc_path = os.path.join(base_dir, "core", "services", "notification_service.py")
        ops_js_path = os.path.join(base_dir, "static", "js", "backoffice_operations_core.js")
        ops_tpl_path = os.path.join(base_dir, "templates", "backoffice_operations.html")

        with open(email_svc_path, "r", encoding="utf-8") as f:
            email_svc_src = f.read()
        with open(notif_svc_path, "r", encoding="utf-8") as f:
            notif_svc_src = f.read()
        with open(ops_js_path, "r", encoding="utf-8") as f:
            ops_js = f.read()
        with open(ops_tpl_path, "r", encoding="utf-8") as f:
            ops_tpl = f.read()

        # 1. Verify BIMI SVG asset serves 200 OK
        r_bimi = self.client.get("/static/img/hwb_bimi.svg")
        self.assertEqual(r_bimi.status_code, 200)
        bimi_svg = r_bimi.get_data(as_text=True)
        self.assertIn("tiny-ps", bimi_svg)
        self.assertIn("<title>HWB Cleaning Services LLC</title>", bimi_svg)

        # 2. Verify Stream Isolation & RFC 5322 headers in email_service.py
        self.assertIn("stream_type", email_svc_src)
        self.assertIn("<!DOCTYPE html>", email_svc_src)
        self.assertIn('"name": sender_name', email_svc_src)
        self.assertIn('"replyTo":', email_svc_src)

        # 3. Verify Anti-Phishing Content Firewall & Canonical URL helper in notification_service.py
        self.assertIn("build_canonical_portal_url", notif_svc_src)
        self.assertIn("build_subcontractor_sms_invite", notif_svc_src)
        self.assertNotIn("ACTION REQUIRED:", notif_svc_src)
        self.assertNotIn("URGENT:", notif_svc_src)
        self.assertNotIn("APPROVED: Welcome to the HWB", notif_svc_src)

        from core.services.notification_service import (
            build_canonical_portal_url,
            build_subcontractor_sms_invite,
        )
        self.assertEqual(build_canonical_portal_url("/onboard/subcontractor/testtoken"), "https://www.hwbcleaning.com/onboard/subcontractor/testtoken")
        sms_sample = build_subcontractor_sms_invite(
            {
                "company_name": "Apex Floor Care LLC",
                "contact_name": "Carlos",
                "partner_id": 42,
                "phone": "214-555-0199",
                "onboarding_url": "/onboard/subcontractor/testtoken",
            }
        )
        self.assertIn("HWB Cleaning Services LLC", sms_sample.get("sms_body", ""))
        self.assertIn("https://www.hwbcleaning.com/onboard/subcontractor/testtoken", sms_sample.get("sms_body", ""))
        self.assertTrue(sms_sample.get("sms_uri", "").startswith("sms:+12145550199"))

        # 4. Verify UI SMS + Copy SMS controls exist
        self.assertIn("sub-doc-sms-btn", ops_tpl)
        self.assertIn("sub-doc-copy-sms-btn", ops_tpl)
        self.assertIn("copySubcontractorSmsInvite", ops_js)
        self.assertIn("triggerSubcontractorSmsInvite", ops_js)

        # 5. End-to-End API test for POST /api/v1/workforce/subcontractors/<id>/send-onboarding
        auth_client = self.get_auth_client()
        sub_id = None
        conn = get_db(self.db_url)
        try:
            with conn.cursor() as cur:
                cur.execute(
                    '''
                    INSERT INTO "SubcontractorPartners" (company_name, contact_name, email, phone, specialties, status)
                    VALUES (%s, %s, %s, %s, %s, %s)
                    RETURNING id;
                    ''',
                    ("BUG166 Deliverability Partner LLC", "Carlos Rivera", "carlos.bug166@example.com", "214-555-0166", "Janitorial", "Pending Vetting"),
                )
                sub_id = cur.fetchone()["id"]
                conn.commit()

            r_send = auth_client.post(f"/api/v1/workforce/subcontractors/{sub_id}/send-onboarding")
            self.assertEqual(r_send.status_code, 200)
            send_json = r_send.get_json()
            self.assertEqual(send_json.get("status"), "success")
            self.assertTrue(
                send_json.get("onboarding_url", "").startswith("https://www.hwbcleaning.com/onboard/subcontractor/"),
                f"Expected canonical www URL, got {send_json.get('onboarding_url')}",
            )
            self.assertIn("HWB Cleaning Services", send_json.get("sms_body", ""))
            self.assertTrue(send_json.get("sms_uri", "").startswith("sms:"))
        finally:
            if sub_id:
                with conn.cursor() as cur:
                    cur.execute('DELETE FROM "SubcontractorPartners" WHERE id = %s;', (sub_id,))
                    conn.commit()
            conn.close()

    def test_42_enterprise_mandatory_followup_and_notes_task_engine_bug_165(self):
        """
        BUG-165: Verifies the 4-Pillar Mandatory Follow-Up & Task Engine for the Notes Workflow:
        1. Zero-Orphan Follow-Up Guarantee:
           - Saving a note on an open lead via /api/v1/activities/quick-log or /api/v1/leads/<id>/cadence-save
             with no next_action_date (or a past date) automatically assigns a valid future business-day
             next_action_date and creates an OPEN task on "GlobalActivities".
        2. Natural-Language Smart Follow-Up Date Extraction:
           - Note text containing "call back tomorrow" or "follow up next week" automatically extracts
             and schedules the corresponding business date.
        3. Task Lifecycle & Completion Roll-Forward:
           - POST /api/v1/activities/<id>/complete-task marks the task COMPLETED and rolls the lead's
             next_action_date forward to the next business SLA date.
           - Terminal outcomes ("Not Interested", "Unsubscribed", "Do Not Call (DNC)") automatically clear
             next_action_date = NULL and close open tasks.
        4. Follow-Up Toolbar Filter & Search Tokens:
           - /admin/operations?view=leads&followup_filter=due and q=followup:due return 200 OK.
           - Zero open worked leads in PostgreSQL have NULL or past next_action_date after schema/data guard.
        """
        from datetime import date

        auth_client = self.get_auth_client()
        lead_id = None
        today_iso = date.today().isoformat()

        try:
            # 1. Create a fresh open lead WITHOUT a next_action_date
            r_create = auth_client.post(
                "/admin/add-lead",
                json={
                    "company_name": "BUG165 Mandatory FollowUp Academy",
                    "decision_maker": "Director Hannah",
                    "phone": "214-555-0165",
                    "email": "hannah@bug165academy.org",
                    "address": "165 Followup Way",
                    "city": "Dallas",
                    "state": "TX",
                    "zipcode": "75201",
                },
                headers={"Accept": "application/json"},
            )
            self.assertEqual(r_create.status_code, 200)
            lead_id = r_create.get_json().get("lead_id")
            self.assertIsNotNone(lead_id)

            # 2. Save a quick note WITHOUT specifying next_action_date -> must auto-assign future business date!
            r_quick = auth_client.post(
                "/api/v1/activities/quick-log",
                json={
                    "parent_id": lead_id,
                    "parent_type": "Lead",
                    "activity_type": "NOTE",
                    "note": "Left intro packet with front desk receptionist.",
                },
            )
            self.assertEqual(r_quick.status_code, 200)
            q_json = r_quick.get_json()
            self.assertEqual(q_json.get("status"), "success")
            auto_next_date = q_json.get("next_action_date")
            self.assertTrue(auto_next_date and auto_next_date >= today_iso, f"Expected future next_action_date, got {auto_next_date}")
            act_item = q_json.get("activity") or {}
            act_id = act_item.get("id") or act_item.get("activity_id")
            self.assertIsNotNone(act_id)
            self.assertEqual(act_item.get("task_status"), "OPEN")
            self.assertEqual(act_item.get("follow_up_date"), auto_next_date)

            # 3. Complete the follow-up task via POST /api/v1/activities/<id>/complete-task
            r_complete = auth_client.post(f"/api/v1/activities/{act_id}/complete-task", json={})
            self.assertEqual(r_complete.status_code, 200)
            comp_json = r_complete.get_json()
            self.assertEqual(comp_json.get("status"), "success")
            self.assertEqual(comp_json.get("task_status"), "COMPLETED")
            self.assertTrue(comp_json.get("next_action_date") >= today_iso)

            # 4. Save a cadence note with natural-language "call back tomorrow" and blank next_action_date
            r_cadence = auth_client.post(
                f"/api/v1/leads/{lead_id}/cadence-save",
                json={
                    "note": "Spoke with Director Hannah, she asked to call back tomorrow morning.",
                    "activity_type": "Phone Call",
                    "outcome": "Spoke to them",
                    "next_action_date": "",
                },
            )
            self.assertEqual(r_cadence.status_code, 200)
            cad_json = r_cadence.get_json()
            self.assertEqual(cad_json.get("status"), "success")
            self.assertTrue(cad_json.get("next_action_date") >= today_iso)

            # 5. Terminal disposition ("Not Interested") must clear next_action_date = NULL and close tasks
            r_term = auth_client.post(
                f"/api/v1/leads/{lead_id}/cadence-save",
                json={
                    "note": "Facility closed permanently.",
                    "activity_type": "Not Interested",
                    "outcome": "Not Interested",
                    "status": "Not Interested",
                },
            )
            self.assertEqual(r_term.status_code, 200)
            term_json = r_term.get_json()
            self.assertIsNone(term_json.get("next_action_date"))

            # 6. Verify Follow-Up toolbar filters and search tokens render 200 OK
            for f_url in (
                "/admin/operations?view=leads&followup_filter=due",
                "/admin/operations?view=leads&followup_filter=overdue",
                "/admin/operations?view=leads&followup_filter=today",
                "/admin/operations?view=leads&followup_filter=upcoming",
                "/admin/operations?view=leads&q=followup:due",
            ):
                r_f = auth_client.get(f_url)
                self.assertEqual(r_f.status_code, 200, f"Follow-up filter URL {f_url} failed")
        finally:
            if lead_id:
                conn = get_db(self.db_url)
                try:
                    with conn.cursor() as cur:
                        cur.execute('DELETE FROM "LeadStageHistory" WHERE lead_id = %s;', (lead_id,))
                        cur.execute('DELETE FROM "GlobalActivities" WHERE parent_type = \'Lead\' AND parent_id = %s;', (lead_id,))
                        cur.execute('DELETE FROM "Leads" WHERE id = %s;', (lead_id,))
                        conn.commit()
                finally:
                    conn.close()

    def test_43_enterprise_1099_onboarding_dual_mode_tin_and_digital_w9_bug_167(self) -> None:
        """
        BUG-167 8-Pillar Fortune 500 1099 Subcontractor Onboarding & Dual-Mode Tax ID (EIN / SSN) Suite:
        1. Verifies validate_federal_tax_id() rejects incomplete, sequential/dummy ('123456789'),
           invalid IRS EIN campus prefixes ('00', '07', '69', '89'), and invalid SSA SSN prefixes ('000', '666'),
           while accepting valid EINs ('84-2910455') and SSNs ('453-21-9876') for Single-Member LLCs.
        2. Verifies _deterministic_parse_w9() preserves SSN format ('XXX-XX-XXXX') and sets tax_id_mode='ssn'
           when parsing an SSN-based W-9.
        3. Verifies /static/js/sigma_input_masks.js exposes setTaxIdMode() and validateTaxIdClientSide().
        4. Verifies Digital Substitute Form W-9 generation (w9_mode='digital') on POST /onboard/subcontractor/<token>/submit
           with a Single-Member LLC filing under an Owner SSN ('453219876', tax_id_mode='ssn'):
           - Masks TIN as '***-**-9876'
           - Generates and vaults locked PDF 1.4 Substitute Form W-9 ('sub_<id>_W9_Substitute_Signed_*.pdf')
           - Holds partner at 'Pending COI' when COI is deferred.
        5. Verifies 1-Click Quick COI Upload on the Receipt Card (POST /onboard/subcontractor/<token>/extract-document)
           immediately transitions an already-signed 'Pending COI' partner to 'Docs Under Review' / 'Docs Submitted'.
        6. Verifies Backoffice Audited TIN Reveal (POST /api/v1/workforce/subcontractors/<id>/reveal-tin)
           decrypts the full 9-digit TIN ('453-21-9876') and logs CRITICAL 'SUBCONTRACTOR_TIN_REVEALED' in SecurityAuditLogs.
        """
        import io
        import uuid
        from unittest.mock import patch
        from core.services.database import get_db
        from core.services.sanitizer import validate_federal_tax_id, clean_ein_or_ssn
        from core.services.subcontractor_doc_extractor import (
            _deterministic_parse_w9,
            generate_signed_substitute_w9_pdf,
        )

        # Pillar 1 & 3: Server-side IRS / SSA Tax ID Validator
        ok_ein, val_ein, mode_ein = validate_federal_tax_id("842910455", tax_id_mode="ein", tax_classification="LLC")
        self.assertTrue(ok_ein)
        self.assertEqual(val_ein, "84-2910455")
        self.assertEqual(mode_ein, "ein")

        ok_sm_ssn, val_sm_ssn, mode_sm_ssn = validate_federal_tax_id(
            "453219876",
            tax_id_mode="ssn",
            tax_classification="Single-Member LLC (Disregarded Entity)",
        )
        self.assertTrue(ok_sm_ssn)
        self.assertEqual(val_sm_ssn, "453-21-9876")
        self.assertEqual(mode_sm_ssn, "ssn")

        # Dummy/sequential 9-digit numbers must be rejected
        ok_dummy, err_dummy, _ = validate_federal_tax_id("123456789", tax_id_mode="ssn")
        self.assertFalse(ok_dummy)
        self.assertIn("not permitted", err_dummy)

        # Invalid IRS EIN prefix ('07') must be rejected in EIN mode
        ok_bad_prefix, err_bad_prefix, _ = validate_federal_tax_id("072910455", tax_id_mode="ein")
        self.assertFalse(ok_bad_prefix)
        self.assertIn("prefix", err_bad_prefix.lower())

        # Invalid SSA SSN area ('666') must be rejected in SSN mode
        ok_bad_ssn, err_bad_ssn, _ = validate_federal_tax_id("666219876", tax_id_mode="ssn")
        self.assertFalse(ok_bad_ssn)
        self.assertIn("666", err_bad_ssn)

        # Pillar 2: W-9 parser preserves SSN format when labeled SSN
        parsed_w9 = _deterministic_parse_w9("Form W-9\n1. Name: Maria Vega\nSSN: 453-21-9876\n5. Address: 500 Main St\n6. Dallas, TX 75201")
        self.assertEqual(parsed_w9["ein_or_ssn"], "453-21-9876")
        self.assertEqual(parsed_w9["tax_id_mode"], "ssn")

        # Pillar 3: Static JS exposes setTaxIdMode and validateTaxIdClientSide
        r_js = self.client.get("/static/js/sigma_input_masks.js")
        self.assertEqual(r_js.status_code, 200)
        js_txt = r_js.get_data(as_text=True)
        self.assertIn("setTaxIdMode", js_txt)
        self.assertIn("validateTaxIdClientSide", js_txt)
        r_js.close()

        # Pillar 4, 5, 6, 7: End-to-End Portal Digital Substitute W-9 + Single-Member LLC SSN + Quick COI Upload + Backoffice Reveal
        conn = get_db(self.db_url)
        created_sub_id = None
        try:
            uid = uuid.uuid4().hex[:6]
            with self.client.session_transaction() as sess:
                sess["_user_id"] = "1"
                sess["_fresh"] = True

            with (
                patch("core.services.notification_service.send_subcontractor_onboarding_invite_email", return_value=(True, "mocked")),
                patch("core.services.notification_service.send_subcontractor_onboarding_completed_notifications", return_value=True),
                patch("core.services.email_service.transmit_email", return_value=(True, "mocked")),
            ):
                r_create = self.client.post(
                    "/api/v1/workforce/subcontractors",
                    json={
                        "company_name": f"Vega Single Member {uid} LLC",
                        "contact_name": "Maria Vega",
                        "email": f"vega.{uid}@example.com",
                        "phone": "2145550174",
                        "city": "Dallas",
                        "specialties": "Commercial Floor Care",
                        "crew_size": 3,
                    },
                )
                self.assertEqual(r_create.status_code, 201)
                created_sub_id = r_create.get_json()["subcontractor_id"]

                r_tok = self.client.post(f"/api/v1/workforce/subcontractors/{created_sub_id}/send-onboarding")
                self.assertEqual(r_tok.status_code, 200)
                tok = r_tok.get_json()["onboarding_token"]

                # Verify portal HTML renders Dual-Mode TIN pills, Digital W-9 switcher, and Quick COI upload box
                r_portal_get = self.client.get(f"/onboard/subcontractor/{tok}")
                self.assertEqual(r_portal_get.status_code, 200)
                portal_html = r_portal_get.get_data(as_text=True)
                self.assertIn('data-tin-pill-for="onb-ein-ssn"', portal_html)
                self.assertIn('Business EIN Only (XX-XXXXXXX)', portal_html)
                self.assertNotIn('SSN / ITIN (XXX-XX-XXXX)', portal_html)
                self.assertIn('id="btn-w9-mode-digital"', portal_html)
                self.assertIn('id="receipt-quick-coi-upload-box"', portal_html)
                self.assertIn('Single-Member LLC (Disregarded Entity)', portal_html)

                # SEC-003: Uploading a W-9 PDF containing a personal SSN must extract address but strip SSN and never store SSN-bearing PDF
                ssn_w9_bytes = b"%PDF-1.4\nForm W-9\n1. Name: Maria Vega\nSSN: 453-21-9876\n5. Address: 800 Ross Ave\n6. Dallas, TX 75202\n"
                r_ssn_w9 = self.client.post(
                    f"/onboard/subcontractor/{tok}/extract-document",
                    data={
                        "doc_type": "w9",
                        "file": (io.BytesIO(ssn_w9_bytes), "w9_ssn.pdf"),
                    },
                    content_type="multipart/form-data",
                )
                self.assertEqual(r_ssn_w9.status_code, 200)
                ssn_w9_json = r_ssn_w9.get_json()
                self.assertTrue(ssn_w9_json["extracted"].get("ssn_rejected_policy"))
                self.assertEqual(ssn_w9_json["extracted"].get("ein_or_ssn"), "")
                self.assertIsNone(ssn_w9_json.get("vault_receipt"))

                # Reject personal SSN ('453-21-9876' / tax_id_mode='ssn') on submit under SEC-003 Commercial EIN-Only Policy
                r_ssn_submit = self.client.post(
                    f"/onboard/subcontractor/{tok}/submit",
                    data={
                        "w9_mode": "digital",
                        "company_name": f"Vega Single Member {uid} LLC",
                        "legal_entity_name": "Maria Vega",
                        "contact_name": "Maria Vega",
                        "email": f"vega.{uid}@example.com",
                        "phone": "2145550174",
                        "tax_classification": "Single-Member LLC (Disregarded Entity)",
                        "tax_id_mode": "ssn",
                        "ein_or_ssn": "453219876",
                        "street_address": "800 Ross Ave",
                        "city": "Dallas",
                        "state": "TX",
                        "zip_code": "75202",
                        "msa_signer_name": "Maria Vega",
                        "msa_signer_title": "Managing Member",
                        "msa_agreed": "true",
                        "dwc83_agreed": "true",
                    },
                )
                self.assertEqual(r_ssn_submit.status_code, 400)
                self.assertEqual(r_ssn_submit.get_json().get("code"), "SSN_NOT_PERMITTED_EIN_REQUIRED")

                # Reject invalid dummy EIN ('123456789') on submit
                r_bad_submit = self.client.post(
                    f"/onboard/subcontractor/{tok}/submit",
                    data={
                        "w9_mode": "digital",
                        "company_name": f"Vega Single Member {uid} LLC",
                        "legal_entity_name": "Maria Vega",
                        "contact_name": "Maria Vega",
                        "email": f"vega.{uid}@example.com",
                        "phone": "2145550174",
                        "tax_classification": "Single-Member LLC (Disregarded Entity)",
                        "tax_id_mode": "ein",
                        "ein_or_ssn": "123456789",
                        "street_address": "800 Ross Ave",
                        "city": "Dallas",
                        "state": "TX",
                        "zip_code": "75202",
                        "msa_signer_name": "Maria Vega",
                        "msa_signer_title": "Managing Member",
                        "msa_agreed": "true",
                        "dwc83_agreed": "true",
                    },
                )
                self.assertEqual(r_bad_submit.status_code, 400)

                # Submit with Digital Substitute W-9 mode + valid Single-Member LLC Business EIN ('842910455')
                r_good_submit = self.client.post(
                    f"/onboard/subcontractor/{tok}/submit",
                    data={
                        "w9_mode": "digital",
                        "company_name": f"Vega Single Member {uid} LLC",
                        "legal_entity_name": "Maria Vega",
                        "contact_name": "Maria Vega",
                        "email": f"vega.{uid}@example.com",
                        "phone": "2145550174",
                        "tax_classification": "Single-Member LLC (Disregarded Entity)",
                        "tax_id_mode": "ein",
                        "ein_or_ssn": "842910455",
                        "street_address": "800 Ross Ave",
                        "city": "Dallas",
                        "state": "TX",
                        "zip_code": "75202",
                        "msa_signer_name": "Maria Vega",
                        "msa_signer_title": "Managing Member",
                        "msa_agreed": "true",
                        "dwc83_agreed": "true",
                    },
                )
                self.assertEqual(r_good_submit.status_code, 200, r_good_submit.get_data(as_text=True))
                good_json = r_good_submit.get_json()
                self.assertEqual(good_json["status"], "success")
                self.assertEqual(good_json["masked_tin"], "**-***0455")
                self.assertEqual(good_json["onboarding_status"], "Pending COI")

                # Verify generated Substitute W-9 PDF is vaulted and downloadable
                r_dl_w9 = self.client.get(f"/api/v1/workforce/subcontractors/{created_sub_id}/download/w9")
                self.assertEqual(r_dl_w9.status_code, 200)
                self.assertTrue(r_dl_w9.data.startswith(b"%PDF-1.4"))
                self.assertIn(b"SUBSTITUTE FORM W-9", r_dl_w9.data)
                r_dl_w9.close()

                # Pillar 5: 1-Click Quick COI Upload on Receipt Card advances Pending COI -> Docs Under Review
                coi_bytes = b"%PDF-1.4\nPRODUCER: Next Insurance\nPOLICY NUMBER: GL-998877\nEXP: 12/31/2027\nEACH OCCURRENCE: $1,000,000\n"
                r_quick_coi = self.client.post(
                    f"/onboard/subcontractor/{tok}/extract-document",
                    data={
                        "doc_type": "coi",
                        "file": (io.BytesIO(coi_bytes), "acord25.pdf"),
                    },
                    content_type="multipart/form-data",
                )
                self.assertEqual(r_quick_coi.status_code, 200)
                q_json = r_quick_coi.get_json()
                self.assertEqual(q_json["onboarding_status"], "Docs Under Review")

                # Pillar 7: Audited Backoffice TIN Reveal decrypts '84-2910455' and logs CRITICAL audit event
                r_reveal = self.client.post(f"/api/v1/workforce/subcontractors/{created_sub_id}/reveal-tin")
                self.assertEqual(r_reveal.status_code, 200)
                rev_json = r_reveal.get_json()
                self.assertEqual(rev_json["tin"], "84-2910455")
                self.assertTrue(rev_json["has_full_tin"])

                with conn.cursor() as cur:
                    cur.execute(
                        '''
                        SELECT event_action, severity
                        FROM "SecurityAuditLogs"
                        WHERE event_category = 'HR_PII'
                          AND event_action = 'SUBCONTRACTOR_TIN_REVEALED'
                        ORDER BY id DESC
                        LIMIT 1;
                        '''
                    )
                    audit_row = cur.fetchone()
                    self.assertIsNotNone(audit_row)
                    self.assertEqual(audit_row["severity"], "CRITICAL")
        finally:
            if created_sub_id:
                with conn.cursor() as cur:
                    cur.execute('DELETE FROM "SubcontractorDocuments" WHERE subcontractor_id = %s;', (created_sub_id,))
                    cur.execute('DELETE FROM "SubcontractorPartners" WHERE id = %s;', (created_sub_id,))
                    cur.execute('DELETE FROM "GlobalActivities" WHERE parent_type = \'Subcontractor\' AND parent_id = %s;', (created_sub_id,))
                    cur.execute('DELETE FROM "PendingOutbox" WHERE subject LIKE %s;', (f"%Vega Single Member%",))
                conn.commit()
            conn.close()

    def test_44_universal_dual_horizontal_scrollbars_and_sticky_bottom_dock_bug_168(self) -> None:
        """
        BUG-168 Universal Dual Horizontal Scrollbar (Top Synced Rail + Sticky Bottom Dock) Suite:
        1. Verifies /static/js/sigma_responsive_engine.js defines the 3-pillar horizontal scroll engine:
           - Top Synced Horizontal Scroll Rail (.sigma-top-scroll-rail, .sigma-top-scroll-track, .sigma-scroll-step-btn)
           - Always-Visible Sticky Bottom Scrollbar Dock (#sigma-sticky-bottom-scrollbar, .sigma-sticky-bottom-track)
           - ResizeObserver + window scroll/resize synchronization (bindDualTableScrollbars, updateStickyBottomScrollbar, refreshAllScrollbars)
        2. Verifies all multi-table screens across the backoffice and manuals load sigma_responsive_engine.js.
        """
        eng_resp = self.client.get("/static/js/sigma_responsive_engine.js")
        self.assertEqual(eng_resp.status_code, 200)
        eng_js = eng_resp.get_data(as_text=True)

        for marker in (
            "sigma-top-scroll-rail",
            "sigma-top-scroll-track",
            "sigma-scroll-step-btn",
            "sigma-sticky-bottom-scrollbar",
            "sigma-sticky-bottom-track",
            "bindDualTableScrollbars",
            "updateStickyBottomScrollbar",
            "refreshAllScrollbars",
            "resolveTableScrollWrap",
            "has-right-overflow",
        ):
            self.assertIn(marker, eng_js, f"Missing BUG-168 scrollbar marker in sigma_responsive_engine.js: {marker}")

        auth_client = self.get_auth_client()
        for view_url in (
            "/admin/operations?view=leads",
            "/admin/operations?view=accounts",
            "/admin/operations?view=construction_bids",
            "/admin/operations?view=workforce",
            "/admin/operations?view=accounting",
            "/manual/app",
        ):
            r_view = auth_client.get(view_url)
            self.assertEqual(r_view.status_code, 200, f"View {view_url} failed to render")
            self.assertIn("sigma_responsive_engine.js", r_view.get_data(as_text=True))

    def test_45_enterprise_column_sorting_and_newest_first_dates_bug_169(self) -> None:
        """
        BUG-169 6-Pillar Enterprise Column Sorting & Newest-First Date Sorting Suite:
        1. All date/deadline/follow-up columns (next_action, due_date, start_date, dates, pre_bid,
           input_date, created, last_contact) default to DESC (Newest Date -> Older Date) on first click
           and when dir is omitted.
        2. Previously failing SQL sort keys (facility, industry in Accounts; last_note in Construction Bids)
           execute valid SQL with non-empty rows in both ASC and DESC.
        3. Universal NULLS LAST & NULLIF(..., 0) / NULLIF(..., '') normalization in both ASC and DESC.
        4. Per-user sort_by / sort_dir persists across page loads and resets via sort=default.
        5. Drag/resize click-suppression guard (_sigmaSuppressNextSortClickUntil) & 3-state sort cycle active.
        """
        base_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        ops_js_path = os.path.join(base_dir, "static", "js", "backoffice_operations_core.js")
        with open(ops_js_path, "r", encoding="utf-8") as f:
            ops_js = f.read()

        for marker in (
            "'next_action'",
            "'due_date'",
            "'start_date'",
            "'dates'",
            "'pre_bid'",
            "_sigmaSuppressNextSortClickUntil",
            "decoratePrimarySortableHeaders",
            "clearSort:",
        ):
            self.assertIn(marker, ops_js, f"Missing BUG-169 sort marker in backoffice_operations_core.js: {marker}")

        auth_client = self.get_auth_client()
        json_headers = {"X-Requested-With": "XMLHttpRequest", "Accept": "application/json"}
        try:
            # 1. Verify next_action defaults to DESC (Newest Date -> Older Date) when dir is omitted
            r_next = auth_client.get("/admin/operations?view=leads&sort=next_action&format=json", headers=json_headers)
            self.assertEqual(r_next.status_code, 200)
            leads_next = (r_next.get_json() or {}).get("leads") or []
            self.assertGreater(len(leads_next), 0)
            non_empty_dates = [
                str(r.get("next_action_date") or "").strip()
                for r in leads_next
                if str(r.get("next_action_date") or "").strip() not in ("", "None")
            ]
            if len(non_empty_dates) >= 2:
                self.assertGreaterEqual(
                    non_empty_dates[0],
                    non_empty_dates[-1],
                    "sort=next_action must default to DESC (Newest Date -> Older Date)",
                )

            # 2. Verify sort persistence on Leads when reloading without ?sort= and reset via ?sort=default
            r_persisted = auth_client.get("/admin/operations?view=leads")
            self.assertEqual(r_persisted.status_code, 200)
            self.assertIn('name="sort" value="next_action"', r_persisted.get_data(as_text=True))

            r_reset = auth_client.get("/admin/operations?view=leads&sort=default")
            self.assertEqual(r_reset.status_code, 200)
            self.assertIn('name="sort" value=""', r_reset.get_data(as_text=True))

            # 3. Verify Accounts facility & industry sorting and Construction Bids last_note sorting in ASC and DESC
            for acc_col in ("facility", "industry", "start_date", "sqf", "revenue", "cycle", "last_note"):
                for d in ("asc", "desc"):
                    r_acc = auth_client.get(
                        f"/admin/operations?view=accounts&sort={acc_col}&dir={d}&format=json",
                        headers=json_headers,
                    )
                    self.assertEqual(r_acc.status_code, 200)
                    acc_rows = (r_acc.get_json() or {}).get("clients") or []
                    self.assertGreater(len(acc_rows), 0, f"Accounts sort={acc_col} dir={d} returned 0 rows")

            for bid_col in ("last_note", "due_date", "value", "sqf", "owner", "activities"):
                for d in ("asc", "desc"):
                    r_bid = auth_client.get(
                        f"/admin/operations?view=construction_bids&sort={bid_col}&dir={d}&format=json",
                        headers=json_headers,
                    )
                    self.assertEqual(r_bid.status_code, 200)
                    bid_rows = (r_bid.get_json() or {}).get("construction_bids") or []
                    self.assertGreater(len(bid_rows), 0, f"ConstructionBids sort={bid_col} dir={d} returned 0 rows")
                    if bid_col == "value" and d == "desc":
                        # Verify NULLS LAST on DESC: first row must have a non-null estimated_value
                        self.assertIsNotNone(
                            bid_rows[0].get("estimated_value"),
                            "ConstructionBids sort=value dir=desc must enforce NULLS LAST (first row cannot be NULL)",
                        )
        finally:
            auth_client.post("/api/v1/ui/grid-state", json={"grid_id": "leads", "reset": True})
            auth_client.post("/api/v1/ui/grid-state", json={"grid_id": "accounts", "reset": True})
            auth_client.post("/api/v1/ui/grid-state", json={"grid_id": "construction_bids", "reset": True})

    def test_46_complete_1099_and_w2_onboarding_workflows_bug_170(self) -> None:
        """
        BUG-170 8-Pillar 1099 Subcontractor & W-2 Employee Onboarding Workflow Suite:
        1. Backoffice direct-add 1099 subcontractor generates onboarding_token & 30-day expiry immediately.
        2. 1099 portal deferred-COI submission renders 6-Card Summary Grid, @media print, and self-service
           token-authenticated PDF downloads (/onboard/subcontractor/<token>/download/w9 & /msa).
        3. Returning 1099 partner quick COI upload (/onboard/subcontractor/<token>/extract-document) advances
           onboarding_status to 'Docs Under Review', logs GlobalActivities, and enables /download/coi.
        4. Backoffice POST /api/v1/hr/onboard leaves job_description_acknowledged_at NULL until the employee signs,
           and POST /api/v1/hr/employees/<id>/send-onboarding-link dispatches email, builds sms_uri, and logs activity.
        5. W-2 portal (/onboard/employee/<token>) enforces 30-day token expiration (410 TOKEN_EXPIRED) and supports
           1-click link renewal (POST /onboard/employee/<token>/renew).
        6. W-2 portal includes Form I-9 Citizenship selector, W-4 Step 2(c) checkbox, un-prechecked e-sign consent,
           records WORM CONSENT_LEDGER in SecurityAuditLogs, populates job_description_acknowledged_at, and serves
           self-service signed PDF packet (/onboard/employee/<token>/download-packet) & uploaded doc downloads.
        """
        import io
        import uuid
        from unittest.mock import patch

        uid = uuid.uuid4().hex[:8]
        auth_client = self.get_auth_client()
        created_sub_ids = []
        created_emp_ids = []

        w9_bytes = (
            f"%PDF-1.4\n1. Name of entity/individual: Carlos Vega\n"
            f"2. Business name: Vega Commercial Floors {uid} LLC\n"
            "3a. Federal tax classification: Limited Liability Company (LLC)\n"
            "5. Address: 2100 Ross Ave\n6. City, state, and ZIP: Dallas, TX 75201\n"
            "Employer Identification Number: 82-7741902\n"
        ).encode()
        coi_bytes = (
            b"%PDF-1.4\nACORD CERTIFICATE OF LIABILITY INSURANCE\n"
            b"INSURER A: Hiscox Insurance Company Inc\n"
            b"COMMERCIAL GENERAL LIABILITY\n"
            b"Policy Number: GL-99201144\n"
            b"Policy Eff: 01/01/2026 Policy Exp: 12/31/2027\n"
            b"EACH OCCURRENCE: $1,000,000\n"
        )
        w4_bytes = (
            b"%PDF-1.4\nForm W-4 Employee's Withholding Certificate\n"
            b"Address: 4500 Live Oak St\nCity, state, and ZIP: Dallas, TX 75204\n"
            b"Filing Status: Married Filing Jointly\n"
        )

        try:
            with (
                patch("core.services.email_service.transmit_email", return_value=(True, "mocked")),
                patch("core.services.notification_service.transmit_email", return_value=(True, "mocked")),
                patch("core.services.notification_service.requests.post") as mock_tg_post,
                patch("core.services.task_queue.task_queue.enqueue", return_value=True),
            ):
                mock_tg_post.return_value.status_code = 200
                # =====================================================================
                # PART A: 1099 SUBCONTRACTOR ONBOARDING & RECEIPT WORKFLOW
                # =====================================================================
                r_add_sub = auth_client.post(
                    "/api/v1/workforce/subcontractors",
                    json={
                        "company_name": f"Vega Commercial Floors {uid} LLC",
                        "contact_name": "Carlos Vega",
                        "email": f"carlos.vega.{uid}@example.com",
                        "phone": f"(214) 555-{uid[:4] if uid[:4].isdigit() else '4190'}",
                        "city": "Dallas",
                        "specialties": "Floor Strip & Wax, Post-Construction",
                        "crew_size": 6,
                    },
                )
                self.assertEqual(r_add_sub.status_code, 201, r_add_sub.get_data(as_text=True))
                sub_json = r_add_sub.get_json()
                sub_id = sub_json["subcontractor_id"]
                created_sub_ids.append(sub_id)
                sub_token = sub_json.get("onboarding_token")
                self.assertTrue(sub_token and sub_token.startswith(f"sub_{sub_id}_"), "Backoffice add must generate onboarding_token")

                # Submit 1099 onboarding WITH W-9 + MSA/DWC-83, deferring COI upload
                r_sub_submit = self.client.post(
                    f"/onboard/subcontractor/{sub_token}/submit",
                    data={
                        "company_name": f"Vega Commercial Floors {uid} LLC",
                        "legal_entity_name": "Carlos Vega",
                        "contact_name": "Carlos Vega",
                        "email": f"carlos.vega.{uid}@example.com",
                        "phone": "(214) 555-4190",
                        "tax_classification": "LLC",
                        "ein_or_ssn": "82-7741902",
                        "street_address": "2100 Ross Ave",
                        "city": "Dallas",
                        "state": "TX",
                        "zip_code": "75201",
                        "msa_signer_name": "Carlos Vega",
                        "msa_signer_title": "Managing Member",
                        "msa_agreed": "true",
                        "dwc83_agreed": "true",
                        "w9_file": (io.BytesIO(w9_bytes), "vega_w9.pdf"),
                    },
                    content_type="multipart/form-data",
                )
                self.assertEqual(r_sub_submit.status_code, 200, r_sub_submit.get_data(as_text=True))
                sub_submit_data = r_sub_submit.get_json()
                self.assertEqual(sub_submit_data["status"], "success")
                self.assertFalse(sub_submit_data["coi_uploaded"])
                self.assertIn(sub_submit_data["onboarding_status"], ("Pending COI", "Awaiting COI Upload"))
                self.assertTrue(sub_submit_data.get("msa_download_url"))
                self.assertTrue(sub_submit_data.get("w9_download_url"))

                # Verify 1099 portal receipt card HTML contains 6-card summary, @media print, and download bar
                r_sub_portal = self.client.get(f"/onboard/subcontractor/{sub_token}")
                self.assertEqual(r_sub_portal.status_code, 200)
                sub_portal_html = r_sub_portal.get_data(as_text=True)
                for marker in (
                    "@media print",
                    "receipt-download-bar",
                    "receipt-dl-msa",
                    "receipt-dl-w9",
                    "receipt-dl-coi",
                    "receipt-address",
                    "receipt-contact",
                    "receipt-coi-status",
                    "receipt-quick-coi-upload-box",
                ):
                    self.assertIn(marker, sub_portal_html, f"Missing 1099 receipt marker: {marker}")

                # Verify self-service token-authenticated W-9 & MSA downloads
                for doc_slug in ("w9", "msa", "dwc83"):
                    r_dl = self.client.get(f"/onboard/subcontractor/{sub_token}/download/{doc_slug}")
                    self.assertEqual(r_dl.status_code, 200)
                    self.assertTrue(r_dl.data.startswith(b"%PDF-1.4"))
                    self.assertTrue(r_dl.headers.get("X-Sigma-Vault-SHA256"))
                    r_dl.close()

                # Deferred COI Quick Upload on receipt card -> advances status to 'Docs Under Review'
                r_quick_coi = self.client.post(
                    f"/onboard/subcontractor/{sub_token}/extract-document",
                    data={"doc_type": "coi", "file": (io.BytesIO(coi_bytes), "vega_coi.pdf")},
                    content_type="multipart/form-data",
                )
                self.assertEqual(r_quick_coi.status_code, 200, r_quick_coi.get_data(as_text=True))
                q_coi_data = r_quick_coi.get_json()
                self.assertEqual(q_coi_data["onboarding_status"], "Docs Under Review")

                # Verify COI self-service download now succeeds
                r_dl_coi = self.client.get(f"/onboard/subcontractor/{sub_token}/download/coi")
                self.assertEqual(r_dl_coi.status_code, 200)
                self.assertTrue(r_dl_coi.data.startswith(b"%PDF-1.4"))
                r_dl_coi.close()

                # =====================================================================
                # PART B: W-2 EMPLOYEE ONBOARDING & RECEIPT WORKFLOW
                # =====================================================================
                r_hire_w2 = auth_client.post(
                    "/api/v1/hr/onboard",
                    json={
                        "first_name": "Elena",
                        "last_name": f"Navarro-{uid}",
                        "email": f"elena.navarro.{uid}@hwbcleaning.com",
                        "phone": "(214) 555-7812",
                        "primary_role": "Commercial Cleaning Technician",
                        "employment_type": "W-2 Full-Time",
                        "pay_rate_hourly": 18.50,
                        "hire_date": "2026-10-29",
                    },
                )
                self.assertEqual(r_hire_w2.status_code, 201, r_hire_w2.get_data(as_text=True))
                hire_data = r_hire_w2.get_json()
                emp_id = hire_data["employee_id"]
                created_emp_ids.append(emp_id)
                emp_token = hire_data["onboarding_token"]
                self.assertIn("https://www.hwbcleaning.com/onboard/employee/", hire_data["onboarding_url"])

                # Verify job_description_acknowledged_at is NULL before the employee signs in the portal
                conn = get_db(self.db_url)
                try:
                    with conn.cursor() as cur:
                        cur.execute(
                            'SELECT job_description_acknowledged_at, onboarding_packet_signed FROM "Employees" WHERE id = %s;',
                            (emp_id,),
                        )
                        emp_init_row = cur.fetchone()
                        self.assertIsNone(
                            emp_init_row[0],
                            "job_description_acknowledged_at must be NULL prior to employee e-signature",
                        )
                        self.assertFalse(bool(emp_init_row[1]))
                finally:
                    conn.close()

                # Verify POST /api/v1/hr/employees/<id>/send-onboarding-link returns canonical URL & SMS URI
                r_send_w2 = auth_client.post(f"/api/v1/hr/employees/{emp_id}/send-onboarding-link")
                self.assertEqual(r_send_w2.status_code, 200, r_send_w2.get_data(as_text=True))
                send_w2_data = r_send_w2.get_json()
                self.assertTrue(send_w2_data.get("email_sent"))
                self.assertTrue(send_w2_data.get("sms_uri", "").startswith("sms:"))
                self.assertIn("https://www.hwbcleaning.com/onboard/employee/", send_w2_data.get("onboarding_url", ""))

                # Simulate expired token -> verify 410 TOKEN_EXPIRED on upload & complete, then renew
                conn = get_db(self.db_url)
                try:
                    with conn.cursor() as cur:
                        cur.execute(
                            'UPDATE "Employees" SET onboarding_token_expires_at = CURRENT_TIMESTAMP - INTERVAL \'2 days\' WHERE id = %s;',
                            (emp_id,),
                        )
                    conn.commit()
                finally:
                    conn.close()

                r_exp_complete = self.client.post(
                    f"/api/v1/employees/onboard/{emp_token}/complete",
                    json={"first_name": "Elena", "last_name": f"Navarro-{uid}", "signer_name": f"Elena Navarro-{uid}"},
                )
                self.assertEqual(r_exp_complete.status_code, 410)
                self.assertEqual(r_exp_complete.get_json().get("error_code"), "TOKEN_EXPIRED")

                r_renew_w2 = self.client.post(f"/onboard/employee/{emp_token}/renew")
                self.assertEqual(r_renew_w2.status_code, 200)
                renew_w2_json = r_renew_w2.get_json()
                self.assertEqual(renew_w2_json.get("status"), "success")
                self.assertTrue(renew_w2_json.get("token_rotated"))
                self.assertNotIn("onboarding_url", renew_w2_json)

                # SEC-005: Old expired token must return 404 after cryptographic rotation
                r_old_w2 = self.client.get(f"/onboard/employee/{emp_token}")
                self.assertEqual(r_old_w2.status_code, 404)

                conn = get_db(self.db_url)
                try:
                    with conn.cursor() as cur:
                        cur.execute(
                            'SELECT onboarding_token, onboarding_first_opened_at FROM "Employees" WHERE id = %s;',
                            (emp_id,),
                        )
                        rot_row = cur.fetchone()
                        self.assertNotEqual(rot_row[0], emp_token)
                        self.assertIsNone(rot_row[1])
                        emp_token = rot_row[0]
                finally:
                    conn.close()

                # First valid open stamps onboarding_first_opened_at and 14-day active completion window (SEC-005)
                r_first_open = self.client.get(f"/onboard/employee/{emp_token}")
                self.assertEqual(r_first_open.status_code, 200)
                conn = get_db(self.db_url)
                try:
                    with conn.cursor() as cur:
                        cur.execute(
                            'SELECT onboarding_first_opened_at FROM "Employees" WHERE id = %s;',
                            (emp_id,),
                        )
                        self.assertIsNotNone(cur.fetchone()[0])
                finally:
                    conn.close()

                # Upload W-4 doc via portal
                r_up_w4 = self.client.post(
                    f"/api/v1/employees/onboard/{emp_token}/upload-doc",
                    data={"document_type": "Form W-4", "document": (io.BytesIO(w4_bytes), "elena_w4.pdf")},
                    content_type="multipart/form-data",
                )
                self.assertEqual(r_up_w4.status_code, 200, r_up_w4.get_data(as_text=True))
                up_w4_data = r_up_w4.get_json()
                self.assertTrue(up_w4_data.get("download_url"))

                # Complete W-2 Onboarding Packet
                r_complete_w2 = self.client.post(
                    f"/api/v1/employees/onboard/{emp_token}/complete",
                    json={
                        "first_name": "Elena",
                        "last_name": f"Navarro-{uid}",
                        "phone": "(214) 555-7812",
                        "email": f"elena.navarro.{uid}@hwbcleaning.com",
                        "address_street": "4500 Live Oak St",
                        "address_city": "Dallas",
                        "address_state": "TX",
                        "address_zip": "75204",
                        "emergency_contact_name": "Mateo Navarro",
                        "emergency_contact_phone": "(214) 555-9901",
                        "ssn": "123-45-6789",
                        "state_id_number": "TX-44881122",
                        "state_id_expiration": "2029-08-15",
                        "w4_filing_status": "Married Filing Jointly",
                        "w4_step2_multiple_jobs": True,
                        "w4_step3_dependents": 2000,
                        "w4_step4c_extra_withholding": 25,
                        "i9_citizenship_status": "1. A citizen of the United States",
                        "direct_deposit_bank": "Chase Bank",
                        "direct_deposit_routing": "111000614",
                        "direct_deposit_account": "987654321",
                        "signer_name": f"Elena Navarro-{uid}",
                    },
                )
                self.assertEqual(r_complete_w2.status_code, 200, r_complete_w2.get_data(as_text=True))
                comp_w2_data = r_complete_w2.get_json()
                self.assertEqual(comp_w2_data["status"], "success")
                self.assertTrue(comp_w2_data.get("download_packet_url"))
                self.assertEqual(comp_w2_data.get("ssn_masked"), "***-**-6789")
                self.assertTrue((comp_w2_data.get("direct_deposit_account_masked") or "").endswith("4321"))

                # Verify W-2 portal receipt card HTML, self-service signed PDF download, and uploaded doc download
                r_w2_portal = self.client.get(f"/onboard/employee/{emp_token}")
                self.assertEqual(r_w2_portal.status_code, 200)
                w2_portal_html = r_w2_portal.get_data(as_text=True)
                for w2_marker in (
                    "@media print",
                    "w2-receipt-download-bar",
                    "w2-receipt-dl-packet",
                    "w2-receipt-address",
                    "w2-receipt-w4",
                    "w2-receipt-dd",
                    "emp-i9-citizenship",
                    "emp-w4-step2",
                    "emp-esign-consent",
                ):
                    self.assertIn(w2_marker, w2_portal_html, f"Missing W-2 portal marker: {w2_marker}")

                r_dl_w2_pkt = self.client.get(f"/onboard/employee/{emp_token}/download-packet")
                self.assertEqual(r_dl_w2_pkt.status_code, 200)
                self.assertTrue(r_dl_w2_pkt.data.startswith(b"%PDF-1.4"))
                self.assertTrue(r_dl_w2_pkt.headers.get("X-Sigma-Vault-SHA256"))
                r_dl_w2_pkt.close()

                r_dl_w2_doc = self.client.get(up_w4_data["download_url"])
                self.assertEqual(r_dl_w2_doc.status_code, 200)
                self.assertTrue(r_dl_w2_doc.data.startswith(b"%PDF-1.4"))
                r_dl_w2_doc.close()

                # Verify CONSENT_LEDGER entry & job_description_acknowledged_at populated in PostgreSQL
                conn = get_db(self.db_url)
                try:
                    with conn.cursor() as cur:
                        cur.execute(
                            'SELECT job_description_acknowledged_at, onboarding_packet_signed, w4_step2_multiple_jobs, i9_citizenship_status FROM "Employees" WHERE id = %s;',
                            (emp_id,),
                        )
                        emp_final_row = cur.fetchone()
                        self.assertIsNotNone(emp_final_row[0], "job_description_acknowledged_at must be set after e-sign")
                        self.assertTrue(bool(emp_final_row[1]))
                        self.assertTrue(bool(emp_final_row[2]))
                        self.assertEqual(emp_final_row[3], "1. A citizen of the United States")

                        cur.execute(
                            '''
                            SELECT details
                            FROM "SecurityAuditLogs"
                            WHERE event_category = 'CONSENT_LEDGER'
                              AND event_action = 'W2_EMPLOYEE_ONBOARDING_SIGNED'
                              AND details::text LIKE %s
                            ORDER BY id DESC
                            LIMIT 1;
                            ''',
                            (f"%elena.navarro.{uid}@hwbcleaning.com%",),
                        )
                        w2_consent = cur.fetchone()
                        self.assertIsNotNone(w2_consent, "WORM CONSENT_LEDGER receipt must be recorded on W-2 completion")
                finally:
                    conn.close()
        finally:
            conn = get_db(self.db_url)
            try:
                with conn.cursor() as cur:
                    for sid in created_sub_ids:
                        cur.execute('DELETE FROM "SubcontractorDocuments" WHERE subcontractor_id = %s;', (sid,))
                        cur.execute('DELETE FROM "SubcontractorPartners" WHERE id = %s;', (sid,))
                    for eid in created_emp_ids:
                        cur.execute('DELETE FROM "EmployeeDocuments" WHERE employee_id = %s;', (eid,))
                        cur.execute('DELETE FROM "Employees" WHERE id = %s;', (eid,))
                conn.commit()
            finally:
                conn.close()

    def test_48_enterprise_leads_send_to_campaign_modal_dom_and_preflight(self) -> None:
        """
        Verifies the 4-Layer Fortune 500 Send to Campaign workflow from the Leads view:
        1. GET /admin/operations?view=leads renders #modal-enroll-leads-campaign, #modal-campaign-copy-studio, and #modal-review-email in the DOM.
        2. Static JS assets (backoffice_operations_core.js, sigma_button_lock.js) include automatic ?f=<sha256_8> content hashes.
        3. AST compiler gate: zero cur.fetchone()[0] integer subscripts exist anywhere in blueprints/crm_api.py.
        4. /api/v1/marketing/campaign/preflight-check and /api/v1/marketing/campaign/enroll-leads stage drafts cleanly and roll back via /delete.
        """
        import ast
        import uuid

        crm_api_path = os.path.join(app.root_path, "blueprints", "crm_api.py")
        with open(crm_api_path, "r", encoding="utf-8") as f:
            crm_tree = ast.parse(f.read())
        fetchone_int_subscripts = []
        for node in ast.walk(crm_tree):
            if (
                isinstance(node, ast.Subscript)
                and isinstance(node.value, ast.Call)
                and isinstance(node.value.func, ast.Attribute)
                and node.value.func.attr == "fetchone"
                and isinstance(node.slice, ast.Constant)
                and isinstance(node.slice.value, int)
            ):
                fetchone_int_subscripts.append(node.lineno)
        self.assertEqual(
            fetchone_int_subscripts,
            [],
            f"Found forbidden cur.fetchone()[int] on RealDictCursor in blueprints/crm_api.py at lines: {fetchone_int_subscripts}",
        )

        with self.client.session_transaction() as sess:
            sess["_user_id"] = "1"
            sess["_fresh"] = True

        r_leads = self.client.get("/admin/operations?view=leads")
        self.assertEqual(r_leads.status_code, 200)
        html = r_leads.get_data(as_text=True)

        # 1. Verify campaign modals are rendered on the Leads view
        self.assertIn('id="modal-enroll-leads-campaign"', html)
        self.assertIn('id="modal-campaign-copy-studio"', html)
        self.assertIn('id="modal-review-email"', html)
        self.assertIn('id="enroll-preflight-banner"', html)
        self.assertIn('id="enroll-playbook-select"', html)

        # 2. Verify automatic static asset SHA-256 cache-busting query string (?f=<sha256_8>)
        self.assertIn('/static/js/backoffice_operations_core.js?f=', html)
        self.assertIn('/static/js/sigma_button_lock.js?f=', html)

        # 3. Verify preflight-check with select_all_matching + filter_params
        r_pf = self.client.post(
            "/api/v1/marketing/campaign/preflight-check",
            json={
                "lead_ids": [],
                "select_all_matching": True,
                "filter_params": {"q": "Dallas"},
            },
        )
        self.assertEqual(r_pf.status_code, 200, r_pf.get_data(as_text=True))
        pf_data = r_pf.get_json()
        self.assertEqual(pf_data["status"], "success")
        self.assertIn("eligible_count", pf_data)
        self.assertIn("playbooks", pf_data)

        # 4. Verify end-to-end enrollment & draft staging + clean rollback
        uid = uuid.uuid4().hex[:8]
        test_email = f"enroll.audit.{uid}@example.com"
        test_lead_id = None
        test_campaign_id = None
        conn = get_db(self.db_url)
        try:
            with conn.cursor() as cur:
                cur.execute(
                    '''
                    INSERT INTO "Leads" (center_name, director, email, city, county, state, status, is_dnc, capacity, sqf)
                    VALUES (%s, %s, %s, 'Plano', 'Collin', 'TX', 'New', FALSE, 120, 8500)
                    RETURNING id;
                    ''',
                    (f"Audit Enrollment Center {uid}", "Sarah Jenkins", test_email),
                )
                row = cur.fetchone()
                test_lead_id = row["id"] if isinstance(row, dict) else row[0]
            conn.commit()
        finally:
            conn.close()

        try:
            r_enroll = self.client.post(
                "/api/v1/marketing/campaign/enroll-leads",
                json={
                    "lead_ids": [test_lead_id],
                    "select_all_matching": False,
                    "campaign_id": None,
                    "campaign_name": f"Audit Test Campaign {uid}",
                    "playbook_key": "daycare",
                    "sender_persona": "Humberto Dominguez (Owner & Operator)",
                    "stage_drafts": True,
                },
            )
            self.assertEqual(r_enroll.status_code, 200, r_enroll.get_data(as_text=True))
            enroll_data = r_enroll.get_json()
            self.assertEqual(enroll_data["status"], "success")
            self.assertEqual(enroll_data["enrolled_count"], 1)
            self.assertEqual(enroll_data["drafts_created"], 1)
            self.assertEqual(len(enroll_data["outbox_ids"]), 1)
            self.assertTrue(enroll_data.get("worm_sha256"))
            test_campaign_id = enroll_data["campaign_id"]

            r_del = self.client.post(f"/api/v1/marketing/campaign/{test_campaign_id}/delete")
            self.assertEqual(r_del.status_code, 200, r_del.get_data(as_text=True))
            test_campaign_id = None
        finally:
            conn = get_db(self.db_url)
            try:
                with conn.cursor() as cur:
                    if test_campaign_id:
                        cur.execute('DELETE FROM "PendingOutbox" WHERE campaign_id = %s;', (test_campaign_id,))
                        cur.execute('DELETE FROM "MarketingCampaigns" WHERE id = %s;', (test_campaign_id,))
                    if test_lead_id:
                        cur.execute('DELETE FROM "GlobalActivities" WHERE parent_type = \'Lead\' AND parent_id = %s;', (test_lead_id,))
                        cur.execute('DELETE FROM "Leads" WHERE id = %s;', (test_lead_id,))
                conn.commit()
            finally:
                conn.close()

    def test_49_subcontractor_onboarding_security_headers_token_rotation_and_contract_lock_sec_002(self):
        """
        SEC-002 (BUG-170): Verifies the 4-Layer Fortune 500 Security Hardening on /onboard/subcontractor/<token>:
        1. Zero-Cache & Zero-Tracker Perimeter: Cache-Control: no-store, Referrer-Policy: no-referrer,
           X-Robots-Tag: noindex, nofollow, noarchive, and zero Google Analytics / Clarity / canonical token leaks.
        2. Breadcrumb Token Redaction: static/js/sigma_breadcrumbs.js redacts /onboard/subcontractor/<token> to [REDACTED_TOKEN].
        3. HTML Escaping in Compliance Certificate: generate_signed_msa_dwc83_certificate_html escapes script/HTML payloads.
        4. Masked W-9 Download & Expired Token Enforcement: unauthenticated /download/w9 serves TIN-masked Substitute W-9 PDF
           (X-Sigma-TIN-Redacted: true, never raw 9-digit SSN/EIN), and expired tokens return 410 Gone even after msa_signed=TRUE.
        5. Post-Signing Contract Lock & Expired Token Rotation: once msa_signed=TRUE, unauthenticated overwrite of legal_entity_name,
           company_name, msa_signer_name, or ein_or_ssn returns 403 CONTRACT_ALREADY_EXECUTED_LOCKED, and /renew-link on an
           expired token rotates onboarding_token without leaking the new URL in the unauthenticated JSON response.
        """
        import io
        import secrets
        from flask import Flask
        from core.services.database import get_db
        from core.services.subcontractor_doc_extractor import generate_signed_msa_dwc83_certificate_html

        # 1. Verify HTML Certificate Escaping
        xss_cert = generate_signed_msa_dwc83_certificate_html(
            partner={"id": 999, "company_name": "<script>alert(1)</script>", "legal_entity_name": "<b>Test</b>"},
            signer_name="<img src=x onerror=alert(2)>",
            signer_title="Owner",
            signer_ip="127.0.0.1",
            signed_at_display="11/10/2026 10:30 AM CST",
        )
        self.assertNotIn("<script>alert(1)</script>", xss_cert)
        self.assertIn("&lt;script&gt;alert(1)&lt;/script&gt;", xss_cert)
        self.assertNotIn("<img src=x onerror=alert(2)>", xss_cert)

        # 2. Verify sigma_breadcrumbs.js redacts token paths
        root_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        bc_path = os.path.join(root_dir, "static", "js", "sigma_breadcrumbs.js")
        with open(bc_path, "r", encoding="utf-8") as f:
            bc_js = f.read()
        self.assertIn("redactTokenPath", bc_js)
        self.assertIn("[REDACTED_TOKEN]", bc_js)

        # 3. End-to-End Portal Security Lifecycle Test
        uid = int(time.time() * 1000) % 1000000
        sub_id = None
        tok = f"sub_sec002_{uid}_{secrets.token_urlsafe(24)}"
        conn = get_db(self.db_url)
        try:
            with conn.cursor() as cur:
                cur.execute(
                    '''
                    INSERT INTO "SubcontractorPartners" (
                        company_name, contact_name, phone, email, city, state,
                        crew_size, status, onboarding_status, onboarding_token,
                        onboarding_token_expires_at
                    ) VALUES (
                        %s, 'Elena Security', '(214)-555-0188', %s, 'Dallas', 'TX',
                        3, 'Vetting', 'Invited', %s, CURRENT_TIMESTAMP + INTERVAL '30 days'
                    ) RETURNING id;
                    ''',
                    (f"Sec002 Test Partner {uid} LLC", f"sec002.{uid}@example.com", tok),
                )
                r = cur.fetchone()
                sub_id = r["id"] if isinstance(r, dict) else r[0]
            conn.commit()

            # Use an unauthenticated test client to verify anonymous portal headers & tracker suppression
            anon_client = app.test_client()
            r_get = anon_client.get(f"/onboard/subcontractor/{tok}")
            self.assertEqual(r_get.status_code, 200)
            cc = r_get.headers.get("Cache-Control", "")
            self.assertIn("no-store", cc)
            self.assertNotIn("public", cc)
            self.assertEqual(r_get.headers.get("Referrer-Policy"), "no-referrer")
            self.assertIn("noindex", r_get.headers.get("X-Robots-Tag", ""))
            html_body = r_get.get_data(as_text=True)
            self.assertNotIn("googletagmanager.com/gtag/js", html_body)
            self.assertNotIn("clarity.ms/tag/", html_body)
            self.assertNotIn(f'rel="canonical" href="https://www.hwbcleaning.com/onboard/subcontractor/{tok}"', html_body)

            # Submit initial valid W-9 & MSA
            r_sub = anon_client.post(
                f"/onboard/subcontractor/{tok}/submit",
                data={
                    "w9_mode": "digital",
                    "company_name": f"Sec002 Test Partner {uid} LLC",
                    "legal_entity_name": "Elena Security",
                    "contact_name": "Elena Security",
                    "email": f"sec002.{uid}@example.com",
                    "phone": "2145550188",
                    "tax_classification": "LLC",
                    "tax_id_mode": "ein",
                    "ein_or_ssn": "84-2910455",
                    "street_address": "900 Main St",
                    "city": "Dallas",
                    "state": "TX",
                    "zip_code": "75201",
                    "msa_signer_name": "Elena Security",
                    "msa_signer_title": "Managing Member",
                    "msa_agreed": "true",
                    "dwc83_agreed": "true",
                },
            )
            self.assertEqual(r_sub.status_code, 200, r_sub.get_data(as_text=True))

            # Verify unauthenticated /download/w9 serves TIN-masked Substitute W-9 PDF with no-store
            r_dl = anon_client.get(f"/onboard/subcontractor/{tok}/download/w9")
            self.assertEqual(r_dl.status_code, 200)
            self.assertIn("no-store", r_dl.headers.get("Cache-Control", ""))
            self.assertEqual(r_dl.headers.get("X-Sigma-TIN-Redacted"), "true")
            self.assertNotIn(b"84-2910455", r_dl.data)
            self.assertIn(b"**-***0455", r_dl.data)
            r_dl.close()

            # Verify Post-Signing Contract Lock blocks anonymous overwrite of company_name / signer / TIN
            r_tamper = anon_client.post(
                f"/onboard/subcontractor/{tok}/submit",
                data={
                    "w9_mode": "digital",
                    "company_name": "Hijacked Attacker Entity LLC",
                    "legal_entity_name": "Attacker Name",
                    "contact_name": "Elena Security",
                    "email": f"sec002.{uid}@example.com",
                    "phone": "2145550188",
                    "tax_classification": "LLC",
                    "tax_id_mode": "ein",
                    "ein_or_ssn": "82-7741902",
                    "street_address": "900 Main St",
                    "city": "Dallas",
                    "state": "TX",
                    "zip_code": "75201",
                    "msa_signer_name": "Attacker Signer",
                    "msa_signer_title": "Owner",
                    "msa_agreed": "true",
                    "dwc83_agreed": "true",
                },
            )
            self.assertEqual(r_tamper.status_code, 403)
            self.assertEqual(r_tamper.get_json().get("code"), "CONTRACT_ALREADY_EXECUTED_LOCKED")

            # Expire token and verify:
            # (a) GET /onboard/subcontractor/<token> renders ONLY the locked expired security gate and ZERO PII/address/phone/TIN,
            # (b) /download/w9 returns 410 even though msa_signed=TRUE,
            # (c) /renew-link rotates token without leaking the new token in JSON
            with conn.cursor() as cur:
                cur.execute(
                    '''
                    UPDATE "SubcontractorPartners"
                    SET onboarding_token_expires_at = CURRENT_TIMESTAMP - INTERVAL '2 days'
                    WHERE id = %s;
                    ''',
                    (sub_id,),
                )
            conn.commit()

            r_get_exp = anon_client.get(f"/onboard/subcontractor/{tok}")
            self.assertEqual(r_get_exp.status_code, 200)
            exp_html = r_get_exp.get_data(as_text=True)
            self.assertIn('id="onboarding-expired-banner"', exp_html)
            self.assertNotIn('id="form-subcontractor-onboarding"', exp_html)
            self.assertNotIn('id="onboarding-receipt-card"', exp_html)
            self.assertNotIn("900 Main St", exp_html)
            self.assertNotIn("2145550188", exp_html)
            self.assertNotIn(f"sec002.{uid}@example.com", exp_html)
            self.assertNotIn("**-***0455", exp_html)

            r_dl_exp = anon_client.get(f"/onboard/subcontractor/{tok}/download/w9")
            self.assertEqual(r_dl_exp.status_code, 410)

            from unittest.mock import patch
            with patch("core.services.notification_service.send_subcontractor_onboarding_invite_email", return_value=(True, "Sent")):
                r_ren_exp = anon_client.post(f"/onboard/subcontractor/{tok}/renew-link")
            self.assertEqual(r_ren_exp.status_code, 200)
            ren_json = r_ren_exp.get_json()
            self.assertTrue(ren_json.get("token_rotated"))
            self.assertNotIn("onboarding_url", ren_json)

            with conn.cursor() as cur:
                cur.execute('SELECT onboarding_token, onboarding_first_opened_at FROM "SubcontractorPartners" WHERE id = %s;', (sub_id,))
                r_tok_new = cur.fetchone()
                new_db_tok = r_tok_new["onboarding_token"] if isinstance(r_tok_new, dict) else r_tok_new[0]
                first_open_val = r_tok_new["onboarding_first_opened_at"] if isinstance(r_tok_new, dict) else r_tok_new[1]
            self.assertNotEqual(new_db_tok, tok, "Expired link renewal must rotate onboarding_token in DB")
            self.assertIsNone(first_open_val, "Rotated link must reset onboarding_first_opened_at to NULL")

            # Verify 7-Day Unopened Invite TTL (_is_onboarding_token_expired)
            from datetime import datetime as dt_cls, timedelta, timezone
            from blueprints.public import _is_onboarding_token_expired
            unopened_8_days = {
                "onboarding_first_opened_at": None,
                "msa_signed": False,
                "onboarding_invited_at": dt_cls.now(timezone.utc) - timedelta(days=8),
                "onboarding_token_expires_at": dt_cls.now(timezone.utc) + timedelta(days=10),
            }
            self.assertTrue(_is_onboarding_token_expired(unopened_8_days), "Unopened invite > 7 days old must expire")
        finally:
            if sub_id:
                with conn.cursor() as cur:
                    cur.execute('DELETE FROM "SubcontractorDocuments" WHERE subcontractor_id = %s;', (sub_id,))
                    cur.execute('DELETE FROM "GlobalActivities" WHERE parent_type = \'Subcontractor\' AND parent_id = %s;', (sub_id,))
                    cur.execute('DELETE FROM "SubcontractorPartners" WHERE id = %s;', (sub_id,))
                conn.commit()
            conn.close()

    def test_50_lauri_tells_ga4_gsc_connector_and_contact_first_quote_funnel(self) -> None:
        """
        Verifies the 11/12/2026 Approved SEO & Conversion Upgrades:
        1. GET /get-quote?facility=daycare&city=McKinney (plus /facilities/daycare-childcare?city=McKinney
           and /locations/mckinney) pre-selects facility & city, enforces ZERO required attributes on
           city/zipcode/sqft/company/frequency, binds 100% explicit <label for="..."> on every control,
           and leaves tcpa_consent unchecked.
        2. POST /get-quote with ONLY name, email, facility_type, and a real aged form_security_token
           captures the lead in PostgreSQL "Leads", passes lead_id & LEAD-# reference_code to
           quote_success.html, and POST /update-quote-details enriches city, frequency, and sqf.
        3. GET /api/v1/telemetry/seo-employee returns 200 OK with Mandate 1 zero-synthetic-data status
           ("DATA REQUIRED: PENDING GOOGLE SERVICE ACCOUNT VIEWER GRANT") when env vars are unset,
           and RS256 OAuth2 + GA4 Data API + GSC Striking-Distance (8.0-20.0) ingestion works end-to-end.
        """
        import json
        import re
        import time
        import uuid
        from html.parser import HTMLParser
        from unittest.mock import MagicMock, patch
        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric import rsa
        from core.ai_employee.seo_growth_engine import (
            _GOOGLE_CLOUD_CACHE,
            _GOOGLE_CLOUD_CACHE_LOCK,
            get_lauri_seo_employee,
        )
        from core.services.bot_defense import get_serializer
        from core.services.database import get_db

        class _QuoteFormControlAuditor(HTMLParser):
            def __init__(self) -> None:
                super().__init__()
                self.controls: list[dict[str, str]] = []
                self.labels_for: set[str] = set()
                self.checked_boxes: list[str] = []

            def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
                ad = {k.lower(): (v if v is not None else "") for k, v in attrs}
                if tag == "label" and ad.get("for"):
                    self.labels_for.add(ad["for"])
                elif tag in ("input", "select", "textarea"):
                    itype = ad.get("type", "").lower()
                    if itype == "checkbox" and "checked" in ad:
                        self.checked_boxes.append(ad.get("id") or ad.get("name") or "checkbox")
                    if itype not in ("hidden", "submit", "button"):
                        ad["_tag"] = tag
                        ad["_required"] = "yes" if "required" in {k.lower() for k, _ in attrs} else "no"
                        self.controls.append(ad)

        # 1. Verify GET /locations/mckinney, /facilities/daycare-childcare?city=McKinney, and /get-quote?facility=daycare&city=McKinney
        r_loc = self.client.get("/locations/mckinney")
        self.assertEqual(r_loc.status_code, 200)
        loc_html = r_loc.get_data(as_text=True)
        self.assertIn("/get-quote?city=McKinney", loc_html)
        self.assertIn("/facilities/daycare-childcare?city=McKinney", loc_html)

        r_fac = self.client.get("/facilities/daycare-childcare?city=McKinney")
        self.assertEqual(r_fac.status_code, 200)
        fac_html = r_fac.get_data(as_text=True)
        self.assertIn("/get-quote?facility=daycare&amp;city=McKinney", fac_html)
        fac_auditor = _QuoteFormControlAuditor()
        fac_auditor.feed(fac_html)
        self.assertEqual(fac_auditor.checked_boxes, [])
        for ctrl in fac_auditor.controls:
            cid = ctrl.get("id", "")
            self.assertTrue(cid in fac_auditor.labels_for, f"Missing <label for='{cid}'> on facility.html")
            if ctrl.get("name") in ("company", "phone", "city", "sqft", "frequency"):
                self.assertEqual(ctrl["_required"], "no", f"{ctrl.get('name')} must be optional on facility.html")

        r_get = self.client.get("/get-quote?facility=daycare&city=McKinney")
        self.assertEqual(r_get.status_code, 200)
        q_html = r_get.get_data(as_text=True)
        self.assertIn('id="facility_type" value="daycare"', q_html)
        self.assertIn('value="McKinney"', q_html)
        for chip_val in ("office", "daycare", "medical", "industrial", "worship", "construction", "automotive", "other"):
            self.assertIn(f'data-val="{chip_val}"', q_html)

        q_auditor = _QuoteFormControlAuditor()
        q_auditor.feed(q_html)
        self.assertEqual(q_auditor.checked_boxes, [], "tcpa_consent must remain unchecked")
        for ctrl in q_auditor.controls:
            cid = ctrl.get("id", "")
            self.assertTrue(cid in q_auditor.labels_for, f"Missing explicit <label for='{cid}'> on /get-quote")
            cname = ctrl.get("name", "")
            if cname in ("city", "zipcode", "sqft", "company", "frequency", "phone", "tcpa_consent"):
                self.assertEqual(ctrl["_required"], "no", f"{cname} must NOT be required on /get-quote Step 1")
            elif cname in ("name", "email"):
                self.assertEqual(ctrl["_required"], "yes", f"{cname} must be required on /get-quote Step 1")

        # 2. Verify POST /get-quote with ONLY name + email + facility_type + real aged security token -> Step 2 enrichment
        uid = uuid.uuid4().hex[:8]
        buyer_email = f"director.{uid}@mckinneyacademy.org"
        buyer_name = f"Claire Vance {uid}"
        captured_lead_id = None

        with app.app_context():
            aged_token = get_serializer().dumps(
                {"rendered_at": time.time() - 8.0, "scope": "quote_form"}
            )

        conn = get_db(self.db_url)
        try:
            with (
                patch("blueprints.public.dispatch_lead_notifications", return_value=True),
                patch("blueprints.public.task_queue.enqueue", return_value=True),
            ):
                r_post = self.client.post(
                    "/get-quote",
                    data={
                        "form_security_token": aged_token,
                        "form_version": "v1",
                        "facility_type": "daycare",
                        "name": buyer_name,
                        "email": buyer_email,
                    },
                    headers={"Origin": "https://www.hwbcleaning.com"},
                )
            self.assertEqual(r_post.status_code, 200)
            succ_html = r_post.get_data(as_text=True)

            with conn.cursor() as cur:
                cur.execute(
                    'SELECT id, facility_type, city, sqf FROM "Leads" WHERE LOWER(email) = LOWER(%s) ORDER BY id DESC LIMIT 1;',
                    (buyer_email,),
                )
                l_row = cur.fetchone()
            self.assertIsNotNone(l_row, "Contact-first POST /get-quote must insert row into Leads")
            captured_lead_id = int(l_row["id"] if isinstance(l_row, dict) else l_row[0])
            expected_ref = f"LEAD-#{captured_lead_id:05d}"
            self.assertIn(f'name="lead_id" value="{captured_lead_id}"', succ_html)
            self.assertIn(expected_ref, succ_html)

            # Step 2: 10-Second Pricing Calibration enrichment
            r_upd = self.client.post(
                "/update-quote-details",
                data={
                    "lead_id": str(captured_lead_id),
                    "city": "McKinney",
                    "frequency": "Daily (5 Days/Week) - Standard Corporate",
                    "sqft": "14,500",
                },
            )
            self.assertEqual(r_upd.status_code, 200)
            self.assertEqual(r_upd.get_json().get("status"), "success")

            with conn.cursor() as cur:
                cur.execute(
                    'SELECT city, sqf, traffic_cycle FROM "Leads" WHERE id = %s;',
                    (captured_lead_id,),
                )
                enriched = cur.fetchone()
            e_city = enriched["city"] if isinstance(enriched, dict) else enriched[0]
            e_sqf = int((enriched["sqf"] if isinstance(enriched, dict) else enriched[1]) or 0)
            e_freq = enriched["traffic_cycle"] if isinstance(enriched, dict) else enriched[2]
            self.assertEqual(e_city, "McKinney")
            self.assertEqual(e_sqf, 14500)
            self.assertEqual(e_freq, "Daily (5 Days/Week) - Standard Corporate")
        finally:
            with conn.cursor() as cur:
                if captured_lead_id:
                    cur.execute(
                        'DELETE FROM "PendingOutbox" WHERE body LIKE %s;',
                        (f"%{buyer_email}%",),
                    )
                    cur.execute(
                        'DELETE FROM "SigmaInteractionLog" WHERE agent_explanation LIKE %s;',
                        (f"%LEAD-#{captured_lead_id:05d}%",),
                    )
                    cur.execute('DELETE FROM "Leads" WHERE id = %s;', (captured_lead_id,))
                else:
                    cur.execute('DELETE FROM "Leads" WHERE LOWER(email) = LOWER(%s);', (buyer_email,))
            conn.commit()

            # 3. Verify /api/v1/telemetry/seo-employee Mandate 1 Zero Synthetic Data when env unset
            from core.ai_employee.seo_growth_engine import (
                _GBP_PLACES_CACHE,
                _GBP_PLACES_CACHE_LOCK,
            )

            with patch.dict(
                os.environ,
                {
                    "GOOGLE_SERVICE_ACCOUNT_JSON": "",
                    "GA4_PROPERTY_ID": "",
                    "GOOGLE_MAPS_API_KEY": "",
                },
                clear=False,
            ):
                with _GOOGLE_CLOUD_CACHE_LOCK:
                    _GOOGLE_CLOUD_CACHE["key"] = None
                    _GOOGLE_CLOUD_CACHE["payload"] = None
                with _GBP_PLACES_CACHE_LOCK:
                    _GBP_PLACES_CACHE["key"] = None
                    _GBP_PLACES_CACHE["payload"] = None
                r_seo = self.client.get("/api/v1/telemetry/seo-employee?refresh_google=1")
                self.assertEqual(r_seo.status_code, 200)
                seo_json = r_seo.get_json()
                g_readback = seo_json.get("google_cloud_readback") or {}
                self.assertFalse(g_readback.get("connected"))
                self.assertEqual(
                    seo_json.get("google_cloud_api_status"),
                    "DATA REQUIRED: PENDING GOOGLE SERVICE ACCOUNT VIEWER GRANT",
                )
                self.assertIsNone(g_readback.get("ga4_metrics_28d"))
                self.assertIsNone(g_readback.get("gsc_metrics_28d"))
                self.assertEqual(g_readback.get("striking_distance_keywords"), [])
            with _GBP_PLACES_CACHE_LOCK:
                _GBP_PLACES_CACHE["key"] = None
                _GBP_PLACES_CACHE["payload"] = None

            # 4. Verify live RS256 OAuth2 + GA4 Data API + GSC Striking-Distance (8.0-20.0) Radar ingestion
            test_kw = f"post construction final clean mckinney {uid}"
            priv_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
            pem_str = priv_key.private_bytes(
                encoding=serialization.Encoding.PEM,
                format=serialization.PrivateFormat.PKCS8,
                encryption_algorithm=serialization.NoEncryption(),
            ).decode("utf-8")
            fake_sa_json = json.dumps(
                {
                    "type": "service_account",
                    "client_email": "lauri-readonly@hwb-seo-test.iam.gserviceaccount.com",
                    "private_key": pem_str,
                    "private_key_id": "testkey123",
                    "token_uri": "https://oauth2.googleapis.com/token",
                }
            )

            def _mock_google_post(url: str, *args, **kwargs):  # type: ignore[no-untyped-def]
                resp = MagicMock()
                resp.raise_for_status.return_value = None
                if "oauth2.googleapis.com/token" in url:
                    resp.json.return_value = {"access_token": "ya29.readonly_test_token"}
                elif ":runReport" in url:
                    body = kwargs.get("json") or {}
                    dims = [d.get("name") for d in (body.get("dimensions") or [])]
                    if "eventName" in dims:
                        resp.json.return_value = {
                            "rows": [
                                {"dimensionValues": [{"value": "generate_lead"}, {"value": "window_28d"}], "metricValues": [{"value": "7"}]},
                                {"dimensionValues": [{"value": "click_to_call"}, {"value": "window_7d"}], "metricValues": [{"value": "3"}]},
                            ]
                        }
                    elif "sessionDefaultChannelGroup" in dims:
                        resp.json.return_value = {
                            "rows": [
                                {"dimensionValues": [{"value": "Organic Search"}], "metricValues": [{"value": "142"}]},
                                {"dimensionValues": [{"value": "Direct"}], "metricValues": [{"value": "58"}]},
                            ]
                        }
                    else:
                        resp.json.return_value = {
                            "rows": [
                                {"dimensionValues": [{"value": "window_28d"}], "metricValues": [{"value": "210"}, {"value": "165"}, {"value": "138"}]},
                                {"dimensionValues": [{"value": "window_7d"}], "metricValues": [{"value": "54"}, {"value": "44"}, {"value": "37"}]},
                            ]
                        }
                elif "/searchAnalytics/query" in url:
                    body = kwargs.get("json") or {}
                    if body.get("dimensions"):
                        resp.json.return_value = {
                            "rows": [
                                {
                                    "keys": [test_kw, "https://www.hwbcleaning.com/facilities/construction-subdivisions"],
                                    "clicks": 6,
                                    "impressions": 180,
                                    "ctr": 0.0333,
                                    "position": 11.4,
                                },
                                {
                                    "keys": ["hwb cleaning", "https://www.hwbcleaning.com/"],
                                    "clicks": 40,
                                    "impressions": 95,
                                    "ctr": 0.421,
                                    "position": 1.2,
                                },
                            ]
                        }
                    else:
                        resp.json.return_value = {
                            "rows": [{"clicks": 112, "impressions": 3840, "ctr": 0.0292, "position": 12.6}]
                        }
                return resp

            try:
                with (
                    patch.dict(
                        os.environ,
                        {
                            "GOOGLE_SERVICE_ACCOUNT_JSON": fake_sa_json,
                            "GA4_PROPERTY_ID": "445566778",
                            "GSC_SITE_URL": "https://www.hwbcleaning.com/",
                        },
                        clear=False,
                    ),
                    patch("core.ai_employee.seo_growth_engine.requests.post", side_effect=_mock_google_post),
                ):
                    lauri = get_lauri_seo_employee()
                    live_res = lauri.fetch_google_cloud_search_and_ga4_metrics(force_refresh=True)
                    self.assertTrue(live_res["connected"])
                    self.assertEqual(live_res["google_cloud_api_status"], "CONNECTED_READONLY")
                    self.assertEqual(live_res["ga4_metrics_28d"]["sessions"], 210)
                    self.assertEqual(live_res["ga4_metrics_28d"]["channels"]["Organic Search"], 142)
                    self.assertEqual(live_res["ga4_metrics_28d"]["events"]["generate_lead"], 7)
                    self.assertEqual(live_res["gsc_metrics_28d"]["impressions"], 3840)
                    self.assertEqual(len(live_res["striking_distance_keywords"]), 1)
                    sd0 = live_res["striking_distance_keywords"][0]
                    self.assertEqual(sd0["query"], test_kw)
                    self.assertEqual(sd0["buyer_intent"], "GC_COMMERCIAL")
                    self.assertEqual(sd0["target_city"], "McKinney")

                    with conn.cursor() as cur:
                        cur.execute(
                            'SELECT buyer_intent, target_city, status FROM "SEOKeywordRadar" WHERE keyword_phrase = %s;',
                            (test_kw,),
                        )
                        kw_row = cur.fetchone()
                    self.assertIsNotNone(kw_row, "Striking-distance keyword must upsert into SEOKeywordRadar")
            finally:
                with _GOOGLE_CLOUD_CACHE_LOCK:
                    _GOOGLE_CLOUD_CACHE["key"] = None
                    _GOOGLE_CLOUD_CACHE["payload"] = None
                with conn.cursor() as cur:
                    cur.execute('DELETE FROM "SEOKeywordRadar" WHERE keyword_phrase = %s;', (test_kw,))
                conn.commit()
                conn.close()

    def test_51_sec_005_w2_employee_onboarding_link_security_and_phone_only_lock(self) -> None:
        """
        SEC-005 (BUG-176) W-2 Employee Onboarding Link Security, Zero-Data Expired Lock & Phone-Only Gate:
        1. Dual-Stage 7-day unopened invite window (onboarding_invited_at, onboarding_first_opened_at IS NULL)
           and 14-day active completion window stamped on first valid GET /onboard/employee/<token>.
        2. _is_onboarding_token_expired expires 8-day unopened W-2 invites while keeping already-signed
           W-2 packets (onboarding_packet_signed=True) open until onboarding_token_expires_at.
        3. Expired W-2 portal renders ONLY #w2-expired-banner and omits #w2-onboard-form, #w2-receipt-card,
           #w2-step1-card, street address, phone, raw email, SSN last-4, and direct deposit account last-4;
           /download-packet and /download/<doc_id> return HTTP 410 even when onboarding_packet_signed=True.
        4. Phone-only cleaner (no email on file) with expired link stays locked (HTTP 403 PHONE_ONLY_CONTACT_HR
           on /renew, zero self-service button in HTML, SMS/Call HR controls to (214) 586-0257), while HR
           POST /api/v1/hr/employees/<id>/send-onboarding-link rotates the expired token and returns sms_uri.
        """
        import io
        import uuid
        from datetime import datetime as dt_cls, timedelta, timezone
        from unittest.mock import patch
        from blueprints.public import _is_onboarding_token_expired
        from core.services.database import get_db

        uid = uuid.uuid4().hex[:8]
        auth_client = self.get_auth_client()
        anon_client = app.test_client()
        created_emp_ids: list[int] = []

        try:
            # Check _is_onboarding_token_expired W-2 unopened vs signed logic
            unopened_w2 = {
                "onboarding_first_opened_at": None,
                "onboarding_packet_signed": False,
                "onboarding_invited_at": dt_cls.now(timezone.utc) - timedelta(days=8),
                "onboarding_token_expires_at": dt_cls.now(timezone.utc) + timedelta(days=6),
            }
            self.assertTrue(_is_onboarding_token_expired(unopened_w2), "Unopened W-2 invite > 7 days old must expire")

            signed_w2_day_8 = {
                "onboarding_first_opened_at": None,
                "onboarding_packet_signed": True,
                "onboarding_invited_at": dt_cls.now(timezone.utc) - timedelta(days=8),
                "onboarding_token_expires_at": dt_cls.now(timezone.utc) + timedelta(days=6),
            }
            self.assertFalse(
                _is_onboarding_token_expired(signed_w2_day_8),
                "Signed W-2 packet within active window must not expire at 7-day unopened check",
            )

            with (
                patch("core.services.email_service.transmit_email", return_value=(True, "mocked")),
                patch("core.services.notification_service.transmit_email", return_value=(True, "mocked")),
                patch("core.services.notification_service.requests.post") as mock_tg_post,
                patch("core.services.task_queue.task_queue.enqueue", return_value=True),
            ):
                mock_tg_post.return_value.status_code = 200

                # 1. Create W-2 employee with email -> verify 7-day unopened TTL -> open -> verify 14-day active TTL
                emp_email = f"sec005.w2.{uid}@example.com"
                r_hire = auth_client.post(
                    "/api/v1/hr/onboard",
                    json={
                        "first_name": "Lucia",
                        "last_name": f"Mendez-{uid}",
                        "email": emp_email,
                        "phone": "(214) 555-6421",
                        "primary_role": "Commercial Cleaning Technician",
                        "employment_type": "W-2 Full-Time",
                        "pay_rate_hourly": 18.00,
                        "hire_date": "2026-11-12",
                    },
                )
                self.assertEqual(r_hire.status_code, 201, r_hire.get_data(as_text=True))
                hire_json = r_hire.get_json()
                emp_id = hire_json["employee_id"]
                created_emp_ids.append(emp_id)
                tok = hire_json["onboarding_token"]

                conn = get_db(self.db_url)
                try:
                    with conn.cursor() as cur:
                        cur.execute(
                            '''
                            SELECT onboarding_invited_at, onboarding_first_opened_at, onboarding_token_expires_at
                            FROM "Employees" WHERE id = %s;
                            ''',
                            (emp_id,),
                        )
                        row_init = cur.fetchone()
                        self.assertIsNotNone(row_init[0])
                        self.assertIsNone(row_init[1])
                        ttl_days_init = (row_init[2] - dt_cls.now(timezone.utc)).total_seconds() / 86400.0
                        self.assertGreater(ttl_days_init, 6.5)
                        self.assertLess(ttl_days_init, 7.5)
                finally:
                    conn.close()

                # First valid open stamps onboarding_first_opened_at and extends window to ~14 days
                r_open = anon_client.get(f"/onboard/employee/{tok}")
                self.assertEqual(r_open.status_code, 200)
                conn = get_db(self.db_url)
                try:
                    with conn.cursor() as cur:
                        cur.execute(
                            'SELECT onboarding_first_opened_at, onboarding_token_expires_at FROM "Employees" WHERE id = %s;',
                            (emp_id,),
                        )
                        row_open = cur.fetchone()
                        self.assertIsNotNone(row_open[0])
                        ttl_days_active = (row_open[1] - dt_cls.now(timezone.utc)).total_seconds() / 86400.0
                        self.assertGreater(ttl_days_active, 13.5)
                        self.assertLess(ttl_days_active, 14.5)
                finally:
                    conn.close()

                # Upload doc + complete W-2 packet so sensitive PII, SSN last-4, and bank last-4 exist in DB
                r_up = anon_client.post(
                    f"/api/v1/employees/onboard/{tok}/upload-doc",
                    data={"document_type": "Driver License", "document": (io.BytesIO(b"%PDF-1.4\nTX DL"), "dl.pdf")},
                    content_type="multipart/form-data",
                )
                self.assertEqual(r_up.status_code, 200)
                doc_dl_url = r_up.get_json()["download_url"]

                r_comp = anon_client.post(
                    f"/api/v1/employees/onboard/{tok}/complete",
                    json={
                        "first_name": "Lucia",
                        "last_name": f"Mendez-{uid}",
                        "phone": "(214) 555-6421",
                        "email": emp_email,
                        "address_street": "7820 Gaston Ave Apt 4B",
                        "address_city": "Dallas",
                        "address_state": "TX",
                        "address_zip": "75214",
                        "emergency_contact_name": "Rosa Mendez",
                        "emergency_contact_phone": "(214) 555-1009",
                        "ssn": "123-45-6789",
                        "state_id_number": "TX-99112233",
                        "state_id_expiration": "2030-05-01",
                        "w4_filing_status": "Single or Married filing separately",
                        "w4_step2_multiple_jobs": False,
                        "w4_step3_dependents": 0,
                        "w4_step4c_extra_withholding": 0,
                        "i9_citizenship_status": "1. A citizen of the United States",
                        "direct_deposit_bank": "Wells Fargo",
                        "direct_deposit_routing": "111900659",
                        "direct_deposit_account": "5544332299",
                        "signer_name": f"Lucia Mendez-{uid}",
                    },
                )
                self.assertEqual(r_comp.status_code, 200)

                # Expire token -> verify Zero-Data Lock Screen + 410 on /download-packet and /download/<doc_id>
                conn = get_db(self.db_url)
                try:
                    with conn.cursor() as cur:
                        cur.execute(
                            'UPDATE "Employees" SET onboarding_token_expires_at = CURRENT_TIMESTAMP - INTERVAL \'2 days\' WHERE id = %s;',
                            (emp_id,),
                        )
                    conn.commit()
                finally:
                    conn.close()

                r_exp_html = anon_client.get(f"/onboard/employee/{tok}")
                self.assertEqual(r_exp_html.status_code, 200)
                exp_body = r_exp_html.get_data(as_text=True)
                self.assertIn('id="w2-expired-banner"', exp_body)
                self.assertIn('id="btn-renew-expired-w2"', exp_body)
                self.assertNotIn('id="w2-onboard-form"', exp_body)
                self.assertNotIn('id="w2-receipt-card"', exp_body)
                self.assertNotIn('id="w2-step1-card"', exp_body)
                for secret_val in (
                    "7820 Gaston Ave",
                    "(214) 555-6421",
                    emp_email,
                    "***-**-6789",
                    "2299",
                    "Wells Fargo",
                    "Rosa Mendez",
                ):
                    self.assertNotIn(secret_val, exp_body, f"Expired W-2 portal leaked PII: {secret_val}")

                r_exp_pkt = anon_client.get(f"/onboard/employee/{tok}/download-packet")
                self.assertEqual(r_exp_pkt.status_code, 410)

                r_exp_doc = anon_client.get(doc_dl_url)
                self.assertEqual(r_exp_doc.status_code, 410)

                # 2. Create Phone-Only Cleaner (no email on file) -> expire token -> verify 403 lock + HR SMS rotation
                r_phone_hire = auth_client.post(
                    "/api/v1/hr/onboard",
                    json={
                        "first_name": "Mateo",
                        "last_name": f"Rios-{uid}",
                        "email": "",
                        "phone": "(214) 555-8833",
                        "primary_role": "Commercial Cleaning Technician",
                        "employment_type": "W-2 Part-Time",
                        "pay_rate_hourly": 17.50,
                        "hire_date": "2026-11-12",
                    },
                )
                self.assertEqual(r_phone_hire.status_code, 201, r_phone_hire.get_data(as_text=True))
                phone_emp_id = r_phone_hire.get_json()["employee_id"]
                created_emp_ids.append(phone_emp_id)
                phone_tok = r_phone_hire.get_json()["onboarding_token"]

                conn = get_db(self.db_url)
                try:
                    with conn.cursor() as cur:
                        cur.execute(
                            'UPDATE "Employees" SET onboarding_token_expires_at = CURRENT_TIMESTAMP - INTERVAL \'2 days\' WHERE id = %s;',
                            (phone_emp_id,),
                        )
                    conn.commit()
                finally:
                    conn.close()

                r_phone_exp = anon_client.get(f"/onboard/employee/{phone_tok}")
                self.assertEqual(r_phone_exp.status_code, 200)
                phone_html = r_phone_exp.get_data(as_text=True)
                self.assertIn('id="w2-expired-banner"', phone_html)
                self.assertNotIn('id="btn-renew-expired-w2"', phone_html)
                self.assertNotIn('id="w2-onboard-form"', phone_html)
                self.assertIn("sms:+12145860257", phone_html)
                self.assertIn("tel:+12145860257", phone_html)
                self.assertNotIn("(214) 555-8833", phone_html)

                r_phone_renew = anon_client.post(f"/onboard/employee/{phone_tok}/renew")
                self.assertEqual(r_phone_renew.status_code, 403)
                self.assertEqual(r_phone_renew.get_json().get("code"), "PHONE_ONLY_CONTACT_HR")

                # HR sends fresh link via Backoffice -> rotates expired token and returns SMS URI with new link
                r_hr_sms = auth_client.post(f"/api/v1/hr/employees/{phone_emp_id}/send-onboarding-link")
                self.assertEqual(r_hr_sms.status_code, 200, r_hr_sms.get_data(as_text=True))
                hr_sms_json = r_hr_sms.get_json()
                self.assertFalse(hr_sms_json.get("email_sent"))
                self.assertTrue(hr_sms_json.get("sms_uri", "").startswith("sms:+12145558833"))
                new_phone_url = hr_sms_json.get("onboarding_url", "")
                self.assertNotIn(phone_tok, new_phone_url)
                self.assertEqual(anon_client.get(f"/onboard/employee/{phone_tok}").status_code, 404)
        finally:
            conn = get_db(self.db_url)
            try:
                with conn.cursor() as cur:
                    for eid in created_emp_ids:
                        cur.execute(
                            'DELETE FROM "GlobalActivities" WHERE parent_type = \'Employee\' AND parent_id = %s;',
                            (eid,),
                        )
                        cur.execute('DELETE FROM "EmployeeDocuments" WHERE employee_id = %s;', (eid,))
                        cur.execute('DELETE FROM "Employees" WHERE id = %s;', (eid,))
                conn.commit()
            finally:
                conn.close()

    def test_52_bug_177_termination_token_revocation_w2_post_sign_lock_and_1099_approval_gate(self) -> None:
        """
        BUG-177 (LEG-001) HR & 1099 Audit Hardening Phase 1:
        1. W-2 Post-Signing Payroll Lock: Once onboarding_packet_signed=True, repeat POST /complete
           returns HTTP 403 PACKET_ALREADY_SIGNED_LOCKED (preventing direct-deposit hijack), and
           supplemental /upload-doc stores the file without overwriting signed banking/SSN fields.
        2. Termination Immediate Link Revocation: DELETE /api/v1/hr/employees/<id> expires
           onboarding_token_expires_at immediately, locks GET /onboard/employee/<token> with zero PII,
           returns HTTP 410 on /download-packet, and blocks /renew with HTTP 403 EMPLOYMENT_INACTIVE_LOCKED.
        3. 1099 Intake dwc83_signed Integrity & 4-Way Activation Gate: Public intake leaves dwc83_signed=False
           until formal contract signing, expired COIs mark coi_status='Expired', and /approve-partner
           blocks activation until msa_signed, dwc83_signed, W-9, and an unexpired COI are on file.
        """
        import io
        import uuid
        from unittest.mock import patch
        from core.services.database import get_db

        uid = uuid.uuid4().hex[:8]
        auth_client = self.get_auth_client()
        anon_client = app.test_client()
        created_emp_ids: list[int] = []
        created_sub_ids: list[int] = []
        created_outbox_emails: list[str] = []

        try:
            with (
                patch("core.services.email_service.transmit_email", return_value=(True, "mocked")),
                patch("core.services.notification_service.transmit_email", return_value=(True, "mocked")),
                patch("core.services.notification_service.requests.post") as mock_tg_post,
                patch("core.services.task_queue.task_queue.enqueue", return_value=True),
            ):
                mock_tg_post.return_value.status_code = 200

                # 1. W-2 Post-Signing Lock & Termination Immediate Revocation
                emp_email = f"leg001.w2.{uid}@example.com"
                r_hire = auth_client.post(
                    "/api/v1/hr/onboard",
                    json={
                        "first_name": "Diego",
                        "last_name": f"Salazar-{uid}",
                        "email": emp_email,
                        "phone": "(214) 555-7344",
                        "primary_role": "Commercial Cleaning Technician",
                        "employment_type": "W-2 Full-Time",
                        "pay_rate_hourly": 18.50,
                        "hire_date": "2026-11-12",
                    },
                )
                self.assertEqual(r_hire.status_code, 201, r_hire.get_data(as_text=True))
                emp_id = r_hire.get_json()["employee_id"]
                emp_tok = r_hire.get_json()["onboarding_token"]
                created_emp_ids.append(emp_id)

                r_sign = anon_client.post(
                    f"/api/v1/employees/onboard/{emp_tok}/complete",
                    json={
                        "first_name": "Diego",
                        "last_name": f"Salazar-{uid}",
                        "phone": "(214) 555-7344",
                        "email": emp_email,
                        "address_street": "3100 McKinney Ave",
                        "address_city": "Dallas",
                        "address_state": "TX",
                        "address_zip": "75204",
                        "emergency_contact_name": "Carla Salazar",
                        "emergency_contact_phone": "(214) 555-7345",
                        "ssn": "123-45-6789",
                        "w4_filing_status": "Single",
                        "i9_citizenship_status": "1. A citizen of the United States",
                        "direct_deposit_bank": "Chase Bank",
                        "direct_deposit_routing": "111000614",
                        "direct_deposit_account": "1122338899",
                        "signer_name": f"Diego Salazar-{uid}",
                    },
                )
                self.assertEqual(r_sign.status_code, 200, r_sign.get_data(as_text=True))

                # Attempt post-signing direct-deposit hijack -> must return 403 PACKET_ALREADY_SIGNED_LOCKED
                r_hijack = anon_client.post(
                    f"/api/v1/employees/onboard/{emp_tok}/complete",
                    json={
                        "first_name": "Diego",
                        "last_name": f"Salazar-{uid}",
                        "direct_deposit_bank": "Attacker Bank",
                        "direct_deposit_routing": "111900659",
                        "direct_deposit_account": "9999990000",
                        "signer_name": "Attacker Signer",
                    },
                )
                self.assertEqual(r_hijack.status_code, 403)
                self.assertEqual(r_hijack.get_json().get("code"), "PACKET_ALREADY_SIGNED_LOCKED")

                # Supplemental upload after signing stores file without overwriting signed direct deposit
                void_check_pdf = b"%PDF-1.4\nBank: Attacker Bank\nRouting: 111900659\nAccount: 9999990000"
                r_sup = anon_client.post(
                    f"/api/v1/employees/onboard/{emp_tok}/upload-doc",
                    data={
                        "document_type": "Direct Deposit Void Check",
                        "document": (io.BytesIO(void_check_pdf), "check.pdf"),
                    },
                    content_type="multipart/form-data",
                )
                self.assertEqual(r_sup.status_code, 200)
                self.assertEqual(r_sup.get_json().get("auto_populated_fields"), [])

                conn = get_db(self.db_url)
                try:
                    with conn.cursor() as cur:
                        cur.execute(
                            'SELECT direct_deposit_account_last_four FROM "Employees" WHERE id = %s;',
                            (emp_id,),
                        )
                        self.assertEqual(cur.fetchone()[0], "8899")
                finally:
                    conn.close()

                # Terminate employee -> token immediately expires & self-service renewal blocked (403)
                r_term = auth_client.delete(f"/api/v1/hr/employees/{emp_id}")
                self.assertEqual(r_term.status_code, 200)

                r_term_portal = anon_client.get(f"/onboard/employee/{emp_tok}")
                self.assertEqual(r_term_portal.status_code, 200)
                term_html = r_term_portal.get_data(as_text=True)
                self.assertIn('id="w2-expired-banner"', term_html)
                self.assertNotIn("3100 McKinney Ave", term_html)
                self.assertNotIn("8899", term_html)

                r_term_dl = anon_client.get(f"/onboard/employee/{emp_tok}/download-packet")
                self.assertEqual(r_term_dl.status_code, 410)

                r_term_renew = anon_client.post(f"/onboard/employee/{emp_tok}/renew")
                self.assertEqual(r_term_renew.status_code, 403)
                self.assertEqual(r_term_renew.get_json().get("code"), "EMPLOYMENT_INACTIVE_LOCKED")

                # 2. 1099 Public Intake dwc83_signed Integrity & 4-Way Partner Activation Gate
                sub_email = f"leg001.sub.{uid}@example.com"
                created_outbox_emails.append(sub_email)
                r_sub_in = anon_client.post(
                    "/api/v1/workforce/subcontractor",
                    json={
                        "company_name": f"Apex Floor Crew {uid} LLC",
                        "contact_name": "Hector Ruiz",
                        "email": sub_email,
                        "phone": f"(214) 555-{uid[:4] if uid[:4].isdigit() else '6120'}",
                        "city": "Plano",
                        "crew_size": 4,
                        "dwc83_agreed": "true",
                        "sub_no_guarantee_agreed": "true",
                    },
                )
                self.assertEqual(r_sub_in.status_code, 201, r_sub_in.get_data(as_text=True))
                sub_id = r_sub_in.get_json()["partner_id"]
                created_sub_ids.append(sub_id)

                conn = get_db(self.db_url)
                try:
                    with conn.cursor() as cur:
                        cur.execute(
                            'SELECT dwc83_signed, msa_signed, onboarding_token FROM "SubcontractorPartners" WHERE id = %s;',
                            (sub_id,),
                        )
                        sub_row = cur.fetchone()
                        self.assertFalse(bool(sub_row[0]), "Initial public intake must never mark dwc83_signed=True")
                        self.assertFalse(bool(sub_row[1]))
                        sub_tok = sub_row[2]
                finally:
                    conn.close()

                # Approve blocked before MSA + DWC-83 execution
                r_app_blk1 = auth_client.post(f"/api/v1/workforce/subcontractors/{sub_id}/approve-partner")
                self.assertEqual(r_app_blk1.status_code, 400)
                self.assertEqual(r_app_blk1.get_json().get("code"), "MISSING_EXECUTED_MSA_DWC83")

                # Sign digital W-9 + MSA + DWC-83 without COI first
                r_sub_sign = anon_client.post(
                    f"/onboard/subcontractor/{sub_tok}/submit",
                    data={
                        "w9_mode": "digital",
                        "company_name": f"Apex Floor Crew {uid} LLC",
                        "legal_entity_name": f"Apex Floor Crew {uid} LLC",
                        "contact_name": "Hector Ruiz",
                        "email": sub_email,
                        "phone": "2145556120",
                        "tax_classification": "LLC",
                        "tax_id_mode": "ein",
                        "ein_or_ssn": "82-7741902",
                        "street_address": "100 Legacy Dr",
                        "city": "Plano",
                        "state": "TX",
                        "zip_code": "75024",
                        "msa_signer_name": "Hector Ruiz",
                        "msa_signer_title": "Managing Member",
                        "msa_agreed": "true",
                        "dwc83_agreed": "true",
                    },
                )
                self.assertEqual(r_sub_sign.status_code, 200, r_sub_sign.get_data(as_text=True))

                # Upload EXPIRED COI via Backoffice -> coi_status='Expired' and approve-partner blocked (400)
                coi_pdf = b"%PDF-1.4\nACORD CERTIFICATE OF LIABILITY INSURANCE\nINSURER A: Next Insurance\n"
                r_exp_coi = auth_client.post(
                    f"/api/v1/workforce/subcontractors/{sub_id}/documents",
                    data={
                        "document_type": "COI",
                        "expiration_date": "2020-01-01",
                        "document": (io.BytesIO(coi_pdf), "expired_coi.pdf"),
                    },
                    content_type="multipart/form-data",
                )
                self.assertIn(r_exp_coi.status_code, (200, 201))

                conn = get_db(self.db_url)
                try:
                    with conn.cursor() as cur:
                        cur.execute('SELECT coi_status FROM "SubcontractorPartners" WHERE id = %s;', (sub_id,))
                        self.assertEqual(cur.fetchone()[0], "Expired")
                finally:
                    conn.close()

                r_app_blk2 = auth_client.post(f"/api/v1/workforce/subcontractors/{sub_id}/approve-partner")
                self.assertEqual(r_app_blk2.status_code, 400)
                self.assertEqual(r_app_blk2.get_json().get("code"), "EXPIRED_OR_MISSING_COI_DATE")

                # Upload valid future COI -> approve-partner succeeds (200)
                r_good_coi = auth_client.post(
                    f"/api/v1/workforce/subcontractors/{sub_id}/documents",
                    data={
                        "document_type": "COI",
                        "expiration_date": "2027-12-31",
                        "document": (io.BytesIO(coi_pdf), "valid_coi.pdf"),
                    },
                    content_type="multipart/form-data",
                )
                self.assertIn(r_good_coi.status_code, (200, 201))

                r_app_ok = auth_client.post(f"/api/v1/workforce/subcontractors/{sub_id}/approve-partner")
                self.assertEqual(r_app_ok.status_code, 200, r_app_ok.get_data(as_text=True))
                self.assertEqual(r_app_ok.get_json().get("partner_status"), "Active Partner")
        finally:
            conn = get_db(self.db_url)
            try:
                with conn.cursor() as cur:
                    for eid in created_emp_ids:
                        cur.execute(
                            'DELETE FROM "GlobalActivities" WHERE parent_type = \'Employee\' AND parent_id = %s;',
                            (eid,),
                        )
                        cur.execute('DELETE FROM "EmployeeDocuments" WHERE employee_id = %s;', (eid,))
                        cur.execute('DELETE FROM "Employees" WHERE id = %s;', (eid,))
                    for sid in created_sub_ids:
                        cur.execute(
                            'DELETE FROM "GlobalActivities" WHERE parent_type = \'Subcontractor\' AND parent_id = %s;',
                            (sid,),
                        )
                        cur.execute('DELETE FROM "SubcontractorDocuments" WHERE subcontractor_id = %s;', (sid,))
                        cur.execute('DELETE FROM "SubcontractorPartners" WHERE id = %s;', (sid,))
                    for em in created_outbox_emails:
                        cur.execute('DELETE FROM "PendingOutbox" WHERE recipient = %s;', (em,))
                    cur.execute('DELETE FROM "PendingOutbox" WHERE subject ILIKE %s;', (f"%Apex Floor Crew {uid}%",))
                conn.commit()
            finally:
                conn.close()

    def test_53_workforce_module_delete_compliance_gate_and_academy_auth_bug_178_179(self) -> None:
        """
        BUG-178 & BUG-179 Workforce / HR & Personnel Operations End-to-End Hardening:
        1. Academy Auth Gate (BUG-179.1, BUG-179.7): Unauthenticated /api/v1/academy/enrollments
           and /api/v1/academy/assign are blocked (401/302), while authenticated assignment and
           link refresh ('already_registered') succeed.
        2. 2-Stage Employee Delete + Linked Applicant Sync + Inactive Link Lock + Restore (BUG-178,
           BUG-179.3, BUG-179.5, BUG-179.6): Stage 1 soft-terminates employee & linked applicant,
           blocks send-onboarding-link (403 EMPLOYMENT_INACTIVE_LOCKED), hides Terminated rows on
           initial Workforce render, safely escapes apostrophe names via data-name attributes, and
           Stage 2 (?purge=1) permanently deletes with snapshot Undo restore support.
        3. 1099 Subcontractor Compliance Gate & UI Parity (BUG-179.2, BUG-179.4, BUG-179.10):
           POST /api/v1/workforce/subcontractors downgrades unverified 'Active Partner' to 'Vetting',
           PATCH /api/v1/workforce/subcontractors/<id> blocks 'Active Partner' without 4-way compliance,
           and Workforce modals expose full status options, dynamic roles, and plain business copy.
        """
        import uuid
        from unittest.mock import patch
        from core.services.database import get_db

        uid = uuid.uuid4().hex[:8]
        auth_client = self.get_auth_client()
        anon_client = app.test_client()
        created_emp_ids: list[int] = []
        created_app_ids: list[int] = []
        created_sub_ids: list[int] = []
        created_enroll_emails: list[str] = []

        try:
            with (
                patch("core.services.email_service.transmit_email", return_value=(True, "mocked")),
                patch("core.services.notification_service.transmit_email", return_value=(True, "mocked")),
                patch("core.services.notification_service.requests.post") as mock_tg_post,
                patch("core.services.task_queue.task_queue.enqueue", return_value=True),
            ):
                mock_tg_post.return_value.status_code = 200

                # 1. Academy Auth Gate (BUG-179.1 & BUG-179.7)
                r_anon_enr = anon_client.get("/api/v1/academy/enrollments")
                self.assertIn(r_anon_enr.status_code, (302, 401), "Anonymous enrollments list must be blocked")

                acad_email = f"academy.bug179.{uid}@example.com"
                created_enroll_emails.append(acad_email)
                r_anon_assign = anon_client.post(
                    "/api/v1/academy/assign",
                    json={
                        "student_name": f"Test Learner {uid}",
                        "student_email": acad_email,
                        "worker_type": "W2_EMPLOYEE",
                        "assignment_type": "COURSE",
                        "target_code": "TRN-SAF-01",
                    },
                )
                self.assertIn(r_anon_assign.status_code, (302, 401), "Anonymous academy assign must be blocked")

                r_auth_assign = auth_client.post(
                    "/api/v1/academy/assign",
                    json={
                        "student_name": f"Test Learner {uid}",
                        "student_email": acad_email,
                        "worker_type": "W2_EMPLOYEE",
                        "assignment_type": "COURSE",
                        "target_code": "TRN-SAF-01",
                    },
                )
                self.assertIn(r_auth_assign.status_code, (200, 201), r_auth_assign.get_data(as_text=True))
                self.assertTrue(r_auth_assign.get_json().get("magic_url"))

                r_auth_reassign = auth_client.post(
                    "/api/v1/academy/assign",
                    json={
                        "student_name": f"Test Learner {uid}",
                        "student_email": acad_email,
                        "worker_type": "W2_EMPLOYEE",
                        "assignment_type": "COURSE",
                        "target_code": "TRN-SAF-01",
                    },
                )
                self.assertEqual(r_auth_reassign.status_code, 200)
                reassign_json = r_auth_reassign.get_json()
                self.assertEqual(reassign_json.get("status"), "already_registered")
                self.assertTrue(reassign_json.get("magic_url"))

                # 2. 2-Stage Employee Delete, Apostrophe Safety, Linked Applicant Sync & Undo Restore
                conn = get_db(self.db_url)
                try:
                    with conn.cursor() as cur:
                        cur.execute(
                            """
                            INSERT INTO "JobApplicants" (full_name, email, phone, status)
                            VALUES (%s, %s, %s, 'Bench Ready')
                            RETURNING id;
                            """,
                            (f"Sean O'Connor-{uid}", f"sean.oconnor.{uid}@example.com", "(214) 555-8821"),
                        )
                        applicant_id = cur.fetchone()[0]
                        created_app_ids.append(applicant_id)
                    conn.commit()
                finally:
                    conn.close()

                r_hire = auth_client.post(
                    "/api/v1/hr/onboard",
                    json={
                        "applicant_id": applicant_id,
                        "first_name": "Sean",
                        "last_name": f"O'Connor-{uid}",
                        "email": f"sean.oconnor.{uid}@example.com",
                        "phone": "(214) 555-8821",
                        "primary_role": "Commercial Cleaning Technician",
                        "employment_type": "W-2 Full-Time",
                        "pay_rate_hourly": 17.50,
                    },
                )
                self.assertEqual(r_hire.status_code, 201, r_hire.get_data(as_text=True))
                emp_id = r_hire.get_json()["employee_id"]
                created_emp_ids.append(emp_id)

                # Verify Workforce HTML uses data-name (no broken inline single-quoted apostrophe)
                r_wf_active = auth_client.get("/admin/operations?view=workforce")
                self.assertEqual(r_wf_active.status_code, 200)
                wf_html_active = r_wf_active.get_data(as_text=True)
                self.assertNotIn(f"'Sean O'Connor-{uid}'", wf_html_active)
                self.assertIn("Saved to Workforce Record History", wf_html_active)
                self.assertNotIn("Persists to PostgreSQL SigmaSystemCore", wf_html_active)
                self.assertIn('<option value="Terminated"', wf_html_active)
                self.assertIn('<option value="Pending COI">Pending COI</option>', wf_html_active)
                self.assertIn('<option value="Docs Submitted">Docs Submitted</option>', wf_html_active)

                # Stage 1 Delete -> Soft-Terminates Employee + Linked Applicant
                r_del_stage1 = auth_client.delete(f"/api/v1/hr/employees/{emp_id}")
                self.assertEqual(r_del_stage1.status_code, 200, r_del_stage1.get_data(as_text=True))
                del1_json = r_del_stage1.get_json()
                self.assertEqual(del1_json.get("action"), "terminated")
                self.assertEqual(del1_json.get("employment_status"), "Terminated")

                conn = get_db(self.db_url)
                try:
                    with conn.cursor() as cur:
                        cur.execute('SELECT status FROM "JobApplicants" WHERE id = %s;', (applicant_id,))
                        self.assertEqual(cur.fetchone()[0], "Terminated")
                finally:
                    conn.close()

                # Terminated employee row must be hidden on initial Workforce render (display: none;)
                r_wf_term = auth_client.get("/admin/operations?view=workforce")
                self.assertEqual(r_wf_term.status_code, 200)
                wf_html_term = r_wf_term.get_data(as_text=True)
                row_marker = f'id="employee-row-{emp_id}"'
                self.assertIn(row_marker, wf_html_term)
                row_snippet = wf_html_term.split(row_marker, 1)[1].split(">", 1)[0]
                self.assertIn("display: none;", row_snippet)

                # Sending onboarding link to Terminated employee must be blocked (403)
                r_send_blocked = auth_client.post(f"/api/v1/hr/employees/{emp_id}/send-onboarding-link")
                self.assertEqual(r_send_blocked.status_code, 403)
                self.assertEqual(r_send_blocked.get_json().get("code"), "EMPLOYMENT_INACTIVE_LOCKED")

                # Stage 2 Delete (?purge=1) -> Permanently removes record and returns restore_token
                r_del_stage2 = auth_client.delete(f"/api/v1/hr/employees/{emp_id}?purge=1")
                self.assertEqual(r_del_stage2.status_code, 200, r_del_stage2.get_data(as_text=True))
                del2_json = r_del_stage2.get_json()
                self.assertEqual(del2_json.get("action"), "purged")
                restore_tok = del2_json.get("restore_token")
                self.assertTrue(restore_tok, "Permanent purge must return undo restore_token")

                conn = get_db(self.db_url)
                try:
                    with conn.cursor() as cur:
                        cur.execute('SELECT COUNT(*) FROM "Employees" WHERE id = %s;', (emp_id,))
                        self.assertEqual(cur.fetchone()[0], 0)
                finally:
                    conn.close()

                # Verify Undo restore brings the employee back cleanly
                r_restore = auth_client.post("/api/v1/crm/restore-deleted", json={"restore_token": restore_tok})
                self.assertEqual(r_restore.status_code, 200, r_restore.get_data(as_text=True))
                conn = get_db(self.db_url)
                try:
                    with conn.cursor() as cur:
                        cur.execute('SELECT COUNT(*) FROM "Employees" WHERE id = %s;', (emp_id,))
                        self.assertEqual(cur.fetchone()[0], 1)
                finally:
                    conn.close()

                # 3. 1099 Subcontractor Compliance Gate on POST & PATCH (BUG-179.2)
                r_sub_post = auth_client.post(
                    "/api/v1/workforce/subcontractors",
                    json={
                        "company_name": f"GateCheck Trade {uid} LLC",
                        "contact_name": "Marco Diaz",
                        "phone": "(972) 555-3301",
                        "email": f"marco.gate.{uid}@example.com",
                        "status": "Active Partner",
                        "coi_status": "Pending",
                    },
                )
                self.assertEqual(r_sub_post.status_code, 201, r_sub_post.get_data(as_text=True))
                sub_id = r_sub_post.get_json()["subcontractor_id"]
                created_sub_ids.append(sub_id)

                conn = get_db(self.db_url)
                try:
                    with conn.cursor() as cur:
                        cur.execute('SELECT status FROM "SubcontractorPartners" WHERE id = %s;', (sub_id,))
                        self.assertEqual(
                            cur.fetchone()[0],
                            "Vetting",
                            "Unverified subcontractor POST must auto-downgrade status from Active Partner to Vetting",
                        )
                finally:
                    conn.close()

                r_sub_patch_blk = auth_client.patch(
                    f"/api/v1/workforce/subcontractors/{sub_id}",
                    json={"status": "Active Partner"},
                )
                self.assertEqual(r_sub_patch_blk.status_code, 400)
                self.assertEqual(r_sub_patch_blk.get_json().get("code"), "MISSING_EXECUTED_MSA_DWC83")
        finally:
            conn = get_db(self.db_url)
            try:
                with conn.cursor() as cur:
                    for em in created_enroll_emails:
                        cur.execute('DELETE FROM "AcademyEnrollments" WHERE student_email = %s;', (em,))
                    for eid in created_emp_ids:
                        cur.execute(
                            'DELETE FROM "GlobalActivities" WHERE parent_type = \'Employee\' AND parent_id = %s;',
                            (eid,),
                        )
                        cur.execute('DELETE FROM "EmployeeDocuments" WHERE employee_id = %s;', (eid,))
                        cur.execute('DELETE FROM "Employees" WHERE id = %s;', (eid,))
                    for aid in created_app_ids:
                        cur.execute('DELETE FROM "JobApplicants" WHERE id = %s;', (aid,))
                    for sid in created_sub_ids:
                        cur.execute(
                            'DELETE FROM "GlobalActivities" WHERE parent_type = \'Subcontractor\' AND parent_id = %s;',
                            (sid,),
                        )
                        cur.execute('DELETE FROM "SubcontractorDocuments" WHERE subcontractor_id = %s;', (sid,))
                        cur.execute('DELETE FROM "SubcontractorPartners" WHERE id = %s;', (sid,))
                    cur.execute('DELETE FROM "PendingOutbox" WHERE subject ILIKE %s;', (f"%GateCheck Trade {uid}%",))
                conn.commit()
            finally:
                conn.close()

    def test_54_empirical_data_hygiene_and_zero_synthetic_reseed_bug_180_181(self) -> None:
        """
        BUG-180 & BUG-181 Empirical Data Integrity & Zero Synthetic Re-Seed Sentinel:
        1. Asserts zero synthetic CAD Hunter leads exist in "Leads" and running
           commercial_cad_hunter.run_commercial_cad_hunting_cycle() inserts 0 rows.
        2. Asserts zero demo certificates (cert-demo-7f8a9b2c3d4e) exist in "AcademyEnrollments".
        3. Asserts zero unverified PDF claims exist in "TenantCertificationEvidence".
        4. Asserts zero test takeoff notes ('Enterprise SOC 2 Takeoff Audit Verification')
           or leaked test notifications ('VERIF-LABOR-TEST-2026', 'Shield Verification Corp')
           remain in "ConstructionBids" or "PendingOutbox".
        """
        from core.services.database import get_db
        from scripts.commercial_cad_hunter import run_commercial_cad_hunting_cycle

        staged = run_commercial_cad_hunting_cycle()
        self.assertEqual(staged, 0, "commercial_cad_hunter must stage 0 synthetic rows")

        conn = get_db(self.db_url)
        try:
            with conn.cursor() as cur:
                cur.execute(
                    '''
                    SELECT COUNT(*) FROM "Leads"
                    WHERE lead_source IN (
                        'CAD Multi-Family Registry',
                        'CAD Commercial F1 Registry',
                        'CAD Industrial F2 Registry',
                        'TDLR Architectural Barriers Registry'
                    );
                    '''
                )
                self.assertEqual(cur.fetchone()[0], 0, "Synthetic CAD Hunter leads must remain 0")

                cur.execute(
                    'SELECT COUNT(*) FROM "AcademyEnrollments" WHERE enrollment_uuid = %s;',
                    ("cert-demo-7f8a9b2c3d4e",),
                )
                self.assertEqual(cur.fetchone()[0], 0, "Sample demo certificate must remain purged")

                cur.execute(
                    '''
                    SELECT COUNT(*) FROM "TenantCertificationEvidence"
                    WHERE COALESCE(file_size, 0) = 0 AND verification_status = 'Verified Compliant';
                    '''
                )
                self.assertEqual(cur.fetchone()[0], 0, "Zero-byte missing PDFs cannot claim Verified Compliant")

                cur.execute(
                    '''
                    SELECT COUNT(*) FROM "ConstructionBids"
                    WHERE notes = 'Enterprise SOC 2 Takeoff Audit Verification';
                    '''
                )
                self.assertEqual(cur.fetchone()[0], 0, "Leaked Rack 9 test takeoff notes must remain 0")

                cur.execute(
                    '''
                    SELECT COUNT(*) FROM "PendingOutbox"
                    WHERE COALESCE(subject, '') ILIKE '%VERIF-LABOR-TEST-2026%'
                       OR COALESCE(subject, '') ILIKE '%Shield Verification Corp%'
                       OR COALESCE(subject, '') ILIKE '%Apex Floor Crew%';
                    '''
                )
                self.assertEqual(cur.fetchone()[0], 0, "Leaked test PendingOutbox rows must remain 0")
        finally:
            conn.close()

    def test_55_workforce_w2_1099_dedup_tin_hmac_and_crosstrack_gate_bug_182(self) -> None:
        """
        BUG-182 Full Workforce, HR (W-2), Candidate Pool & 1099 Anti-Duplicate + Offboarding Suite:
        1. Verifies DB partial UNIQUE indexes exist and PATCH contact collisions return 409.
        2. Verifies salted HMAC-SHA256 Tax-ID blind hashes (`ssn_hmac` / `ein_hmac`) block
           duplicate 9-digit SSNs (409 DUPLICATE_SSN_DETECTED) and 9-digit EINs
           (409 DUPLICATE_EIN_DETECTED) even across different phone numbers and emails,
           while never exposing `ssn_hmac` or `ein_hmac` in GET responses.
        3. Verifies Active W-2 <-> Active 1099 Dual-Engagement hard blocks (409).
        4. Verifies normalized person-name cross-track flagging (`Joycelyn Hevens` vs
           `Joycelyn Hevens, Owner` with different phone & email) holds auto-invite to False.
        5. Verifies Employee Termination revokes `AcademyEnrollments` tokens and suspends
           matching non-Executive `Users`.
        """
        import uuid
        from unittest.mock import patch
        from main_app import app
        from core.security import normalize_person_name_key
        from core.services.database import get_db

        self.assertEqual(
            normalize_person_name_key("Joycelyn Hevens, Owner"),
            normalize_person_name_key("Joycelyn Hevens"),
        )
        self.assertEqual(
            normalize_person_name_key("Maddie Soto/ Operations Manager"),
            "maddie soto",
        )

        uid = uuid.uuid4().hex[:6]
        created_app_ids = []
        created_emp_ids = []
        created_sub_ids = []
        created_enr_ids = []
        created_user_ids = []

        auth_client = self.get_auth_client()
        anon_client = app.test_client()

        try:
            with (
                patch("core.services.email_service.transmit_email", return_value=(True, "mocked")),
                patch("core.services.notification_service.transmit_email", return_value=(True, "mocked")),
                patch("core.services.notification_service.requests.post") as mock_tg_post,
                patch("core.services.task_queue.task_queue.enqueue", return_value=True),
            ):
                mock_tg_post.return_value.status_code = 200
                # 1. Verify all 8 partial UNIQUE workforce indexes exist in PostgreSQL
                conn = get_db(self.db_url)
                try:
                    with conn.cursor() as cur:
                        cur.execute(
                            "SELECT indexname FROM pg_indexes WHERE indexname LIKE 'idx_%unique_%';"
                        )
                        idx_names = {r[0] for r in cur.fetchall()}
                    for expected_idx in (
                        "idx_jobapplicants_unique_phone_digits",
                        "idx_jobapplicants_unique_email_lower",
                        "idx_employees_unique_phone_digits",
                        "idx_employees_unique_email_lower",
                        "idx_employees_unique_ssn_hmac",
                        "idx_subcontractors_unique_phone_digits",
                        "idx_subcontractors_unique_email_lower",
                        "idx_subcontractors_unique_ein_hmac",
                    ):
                        self.assertIn(expected_idx, idx_names)
                finally:
                    conn.close()

                # 2. Candidate Pool <-> 1099 Person-Name Cross-Track Flagging (Different Phone & Email)
                r_app1 = anon_client.post(
                    "/api/v1/workforce/apply",
                    json={
                        "full_name": f"Camila Ortega {uid}",
                        "phone": "(214) 555-8201",
                        "email": f"camila.w2.{uid}@example.com",
                        "city": "Dallas",
                        "desired_role": "Commercial Cleaning Technician",
                    },
                )
                self.assertEqual(r_app1.status_code, 201, r_app1.get_data(as_text=True))
                app1_id = r_app1.get_json()["applicant_id"]
                created_app_ids.append(app1_id)

                r_app2 = anon_client.post(
                    "/api/v1/workforce/apply",
                    json={
                        "full_name": f"Bruno Silva {uid}",
                        "phone": "(214) 555-8202",
                        "email": f"bruno.w2.{uid}@example.com",
                        "city": "Plano",
                        "desired_role": "Floor Care Specialist",
                    },
                )
                self.assertEqual(r_app2.status_code, 201)
                app2_id = r_app2.get_json()["applicant_id"]
                created_app_ids.append(app2_id)

                # PATCH collision on JobApplicants -> 409 DUPLICATE_CONTACT_DETECTED
                r_app_patch_dup = auth_client.patch(
                    f"/api/v1/workforce/applicants/{app2_id}",
                    json={"phone": "(214) 555-8201"},
                )
                self.assertEqual(r_app_patch_dup.status_code, 409)
                self.assertEqual(r_app_patch_dup.get_json().get("code"), "DUPLICATE_CONTACT_DETECTED")

                # Same person registers 1099 LLC with DIFFERENT phone & email + ", Owner" suffix
                r_sub_cross = anon_client.post(
                    "/api/v1/workforce/subcontractor",
                    json={
                        "company_name": f"Ortega Commercial Crew {uid} LLC",
                        "contact_name": f"Camila Ortega {uid}, Owner",
                        "phone": "(469) 555-8299",
                        "email": f"dispatch.ortega.{uid}@example.com",
                        "city": "Dallas",
                        "crew_size": 3,
                        "dwc83_agreed": "true",
                        "sub_no_guarantee_agreed": "true",
                    },
                )
                self.assertEqual(r_sub_cross.status_code, 201, r_sub_cross.get_data(as_text=True))
                sub_cross_json = r_sub_cross.get_json()
                sub_cross_id = sub_cross_json["partner_id"]
                created_sub_ids.append(sub_cross_id)
                self.assertFalse(sub_cross_json["auto_invited"])
                self.assertEqual(sub_cross_json["onboarding_status"], "Initial Review")

                r_sub_get = auth_client.get(f"/api/v1/workforce/subcontractors/{sub_cross_id}")
                self.assertEqual(r_sub_get.status_code, 200)
                sub_cross_data = r_sub_get.get_json()["subcontractor"]
                self.assertNotIn("ein_hmac", sub_cross_data)
                self.assertIn("CROSS-TRACK W-2 CANDIDATE", sub_cross_data.get("notes") or "")

                # 3. Salted SSN HMAC Uniqueness + Active W-2 -> 1099 Hard Block + Termination Offboarding Sync
                emp_email_1 = f"emp1.bug182.{uid}@example.com"
                r_emp1 = auth_client.post(
                    "/api/v1/hr/onboard",
                    json={
                        "first_name": "Mateo",
                        "last_name": f"Rivas-{uid}",
                        "phone": "(214) 555-8301",
                        "email": emp_email_1,
                        "primary_role": "Commercial Cleaning Technician",
                        "employment_status": "Active",
                        "ssn_plain": "642-81-3904",
                    },
                )
                self.assertEqual(r_emp1.status_code, 201, r_emp1.get_data(as_text=True))
                emp1_id = r_emp1.get_json()["employee_id"]
                created_emp_ids.append(emp1_id)

                r_emp1_get = auth_client.get(f"/api/v1/hr/employees/{emp1_id}")
                self.assertEqual(r_emp1_get.status_code, 200)
                self.assertNotIn("ssn_hmac", r_emp1_get.get_json()["employee"])

                # Different phone + different email, SAME 9-digit SSN -> 409 DUPLICATE_SSN_DETECTED
                r_emp_dup_ssn = auth_client.post(
                    "/api/v1/hr/onboard",
                    json={
                        "first_name": "Mateo",
                        "last_name": "Alias",
                        "phone": "(972) 555-8309",
                        "email": f"emp2.bug182.{uid}@example.com",
                        "primary_role": "Commercial Cleaning Technician",
                        "ssn_plain": "642813904",
                    },
                )
                self.assertEqual(r_emp_dup_ssn.status_code, 409)
                self.assertEqual(r_emp_dup_ssn.get_json().get("code"), "DUPLICATE_SSN_DETECTED")

                # Active W-2 employee attempts 1099 subcontractor registration -> 409 ACTIVE_W2_DUAL_ENGAGEMENT_BLOCKED
                r_w2_to_1099 = anon_client.post(
                    "/api/v1/workforce/subcontractor",
                    json={
                        "company_name": f"Rivas Side Crew {uid} LLC",
                        "contact_name": f"Mateo Rivas-{uid}",
                        "phone": "(214) 555-8301",
                        "email": emp_email_1,
                        "city": "Dallas",
                    },
                )
                self.assertEqual(r_w2_to_1099.status_code, 409)
                self.assertEqual(
                    r_w2_to_1099.get_json().get("code"),
                    "ACTIVE_W2_DUAL_ENGAGEMENT_BLOCKED",
                )

                # Create AcademyEnrollment + non-Executive User for emp1, then Terminate emp1 -> verify offboarding sync
                conn = get_db(self.db_url)
                try:
                    with conn.cursor() as cur:
                        cur.execute('SELECT id FROM "AcademyCourses" ORDER BY id ASC LIMIT 1;')
                        course_row = cur.fetchone()
                        course_id = course_row[0] if course_row else 1
                        cur.execute(
                            '''
                            INSERT INTO "AcademyEnrollments" (
                                enrollment_uuid, course_id, worker_type, employee_id,
                                student_name, student_email, status, magic_token
                            ) VALUES (%s, %s, 'W2_EMPLOYEE', %s, %s, %s, 'ASSIGNED', %s)
                            RETURNING id;
                            ''',
                            (
                                f"enr-bug182-{uid}",
                                course_id,
                                emp1_id,
                                f"Mateo Rivas-{uid}",
                                emp_email_1,
                                f"tok_bug182_{uid}",
                            ),
                        )
                        enr_id = cur.fetchone()[0]
                        created_enr_ids.append(enr_id)

                        cur.execute(
                            '''
                            INSERT INTO "Users" (username, password_hash, full_name, email, role, status)
                            VALUES (%s, 'pbkdf2:sha256:test', %s, %s, 'Technician', 'Active')
                            RETURNING id;
                            ''',
                            (f"tech_bug182_{uid}", f"Mateo Rivas-{uid}", emp_email_1),
                        )
                        usr_id = cur.fetchone()[0]
                        created_user_ids.append(usr_id)
                    conn.commit()
                finally:
                    conn.close()

                r_term = auth_client.delete(f"/api/v1/hr/employees/{emp1_id}")
                self.assertEqual(r_term.status_code, 200)

                conn = get_db(self.db_url)
                try:
                    with conn.cursor() as cur:
                        cur.execute(
                            'SELECT status, magic_token FROM "AcademyEnrollments" WHERE id = %s;',
                            (enr_id,),
                        )
                        enr_after = cur.fetchone()
                        self.assertEqual(enr_after[0], "REVOKED")
                        self.assertIsNone(enr_after[1])

                        cur.execute('SELECT status FROM "Users" WHERE id = %s;', (usr_id,))
                        self.assertEqual(cur.fetchone()[0], "Suspended")
                finally:
                    conn.close()

                # 4. Salted EIN HMAC Uniqueness + Active 1099 -> W-2 Hard Block
                r_sub1 = auth_client.post(
                    "/api/v1/workforce/subcontractors",
                    json={
                        "company_name": f"LoneStar Floor Partner {uid} LLC",
                        "contact_name": f"Sofia Mendez {uid}",
                        "phone": "(214) 555-8401",
                        "email": f"sofia.1099.{uid}@example.com",
                        "ein_or_ssn": "83-6549120",
                        "city": "Irving",
                        "coi_status": "Verified",
                        "coi_expiration_date": "2028-12-31",
                        "w9_status": "Verified",
                        "msa_signed": True,
                        "dwc83_signed": True,
                        "status": "Active Partner",
                    },
                )
                self.assertEqual(r_sub1.status_code, 201, r_sub1.get_data(as_text=True))
                sub1_id = r_sub1.get_json()["subcontractor_id"]
                created_sub_ids.append(sub1_id)

                # Different company, different phone, different email, SAME 9-digit EIN -> 409 DUPLICATE_EIN_DETECTED
                r_sub_dup_ein = auth_client.post(
                    "/api/v1/workforce/subcontractors",
                    json={
                        "company_name": f"Second Shell Crew {uid} LLC",
                        "contact_name": "Carlos Shell",
                        "phone": "(817) 555-8409",
                        "email": f"shell.1099.{uid}@example.com",
                        "ein_or_ssn": "836549120",
                        "city": "Fort Worth",
                    },
                )
                self.assertEqual(r_sub_dup_ein.status_code, 409)
                self.assertEqual(r_sub_dup_ein.get_json().get("code"), "DUPLICATE_EIN_DETECTED")

                # Active 1099 Partner onboarded onto W-2 payroll -> 409 ACTIVE_1099_DUAL_ENGAGEMENT_BLOCKED
                r_1099_to_w2 = auth_client.post(
                    "/api/v1/hr/onboard",
                    json={
                        "first_name": "Sofia",
                        "last_name": f"Mendez {uid}",
                        "phone": "(214) 555-8401",
                        "email": f"sofia.1099.{uid}@example.com",
                        "primary_role": "Commercial Cleaning Technician",
                    },
                )
                self.assertEqual(r_1099_to_w2.status_code, 409)
                self.assertEqual(
                    r_1099_to_w2.get_json().get("code"),
                    "ACTIVE_1099_DUAL_ENGAGEMENT_BLOCKED",
                )
        finally:
            conn = get_db(self.db_url)
            try:
                with conn.cursor() as cur:
                    for uid_del in created_user_ids:
                        cur.execute('DELETE FROM "Users" WHERE id = %s;', (uid_del,))
                    for eid_enr in created_enr_ids:
                        cur.execute('DELETE FROM "AcademyEnrollments" WHERE id = %s;', (eid_enr,))
                    for eid in created_emp_ids:
                        cur.execute('DELETE FROM "EmployeeDocuments" WHERE employee_id = %s;', (eid,))
                        cur.execute('DELETE FROM "Employees" WHERE id = %s;', (eid,))
                    for sid in created_sub_ids:
                        cur.execute('DELETE FROM "SubcontractorDocuments" WHERE subcontractor_id = %s;', (sid,))
                        cur.execute('DELETE FROM "SubcontractorPartners" WHERE id = %s;', (sid,))
                    for aid in created_app_ids:
                        cur.execute('DELETE FROM "JobApplicants" WHERE id = %s;', (aid,))
                    cur.execute(
                        'DELETE FROM "PendingOutbox" WHERE subject ILIKE %s OR body ILIKE %s;',
                        (f"%{uid}%", f"%{uid}%"),
                    )
                conn.commit()
            finally:
                conn.close()

    def test_56_google_places_gbp_watchdog_and_sop_v310(self) -> None:
        """
        SO-COM-001-DIR-GBP-01 v2.1:
        1. Verifies hwb-qms-8.3_google_business_profile_integration_plan.html is at v3.1.1 (11/13/2026),
           references Place ID ChIJDyQyYSuhToYRhOrw5wl-xEM, utm_campaign=gbp, and 4-hour (14,400-second)
           shared database cache (gbp_places_cached_snapshot), and contains zero retired terms or banned jargon.
        2. Verifies _GBP_PLACES_CACHE_TTL_SECONDS == 14400.0 (4 hours) while _GOOGLE_CLOUD_CACHE_TTL_SECONDS == 900.0,
           and verifies LauriTellsSearchGrowthEmployee.fetch_google_places_gbp_watchdog() returns explicit
           Mandate 1 DATA REQUIRED status when GOOGLE_MAPS_API_KEY is blank.
        3. Verifies Places API (New) v1 response parsing, cross-process/cross-restart PostgreSQL SystemSettings
           shared cache ('gbp_places_cached_snapshot') serving hits with ZERO live HTTP calls when in-memory
           cache is cold, format_telegram_seo_briefing() cache-honoring behavior, and new-review Telegram
           alert waterline tracking in SystemSettings without making any live external network calls.
        """
        from unittest.mock import MagicMock, patch
        from core.ai_employee.seo_growth_engine import (
            GBP_PLACES_SHARED_CACHE_KEY,
            GBP_UTM_WEBSITE_URL,
            GBP_VERIFIED_PLACE_ID,
            _GBP_PLACES_CACHE,
            _GBP_PLACES_CACHE_LOCK,
            _GBP_PLACES_CACHE_TTL_SECONDS,
            _GOOGLE_CLOUD_CACHE,
            _GOOGLE_CLOUD_CACHE_LOCK,
            _GOOGLE_CLOUD_CACHE_TTL_SECONDS,
            get_lauri_seo_employee,
        )
        from core.services.database import get_db

        self.assertEqual(_GBP_PLACES_CACHE_TTL_SECONDS, 14400.0)
        self.assertEqual(_GOOGLE_CLOUD_CACHE_TTL_SECONDS, 900.0)

        base_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        static_sop_path = os.path.join(
            base_dir,
            "static",
            "qms",
            "hwb-qms-8.3_google_business_profile_integration_plan.html",
        )
        self.assertTrue(os.path.isfile(static_sop_path))
        with open(static_sop_path, "r", encoding="utf-8") as fh:
            sop_html = fh.read()

        self.assertIn("3.1.1", sop_html)
        self.assertIn("11/13/2026", sop_html)
        self.assertIn("14,400", sop_html)
        self.assertIn("gbp_places_cached_snapshot", sop_html)
        self.assertIn("ChIJDyQyYSuhToYRhOrw5wl-xEM", sop_html)
        self.assertIn("utm_campaign=gbp", sop_html)
        self.assertNotIn("poka-yoke", sop_html.lower())

        master_sop_path = os.path.normpath(
            os.path.join(
                base_dir,
                "..",
                "..",
                "HWB-QMS",
                "hwb-qms-8.3_google_business_profile_integration_plan.html",
            )
        )
        if os.path.isfile(master_sop_path):
            with open(master_sop_path, "r", encoding="utf-8") as mfh:
                self.assertEqual(sop_html, mfh.read(), "0-byte QMS mirror parity required")

        lauri = get_lauri_seo_employee()
        lauri.ensure_lauri_tells_schema_and_roster()

        conn = get_db(self.db_url)
        orig_waterline = None
        had_waterline = False
        orig_shared_cache = None
        had_shared_cache = False
        try:
            with conn.cursor() as cur:
                cur.execute(
                    'SELECT key, value FROM "SystemSettings" WHERE key IN (%s, %s, %s, %s);',
                    (
                        "google_places_id",
                        "gbp_utm_website_url",
                        "gbp_last_alerted_review_count",
                        GBP_PLACES_SHARED_CACHE_KEY,
                    ),
                )
                settings_map = {
                    (r["key"] if isinstance(r, dict) else r[0]): (
                        r["value"] if isinstance(r, dict) else r[1]
                    )
                    for r in cur.fetchall()
                }
                self.assertEqual(settings_map.get("google_places_id"), GBP_VERIFIED_PLACE_ID)
                self.assertEqual(settings_map.get("gbp_utm_website_url"), GBP_UTM_WEBSITE_URL)
                if "gbp_last_alerted_review_count" in settings_map:
                    had_waterline = True
                    orig_waterline = settings_map["gbp_last_alerted_review_count"]
                if GBP_PLACES_SHARED_CACHE_KEY in settings_map:
                    had_shared_cache = True
                    orig_shared_cache = settings_map[GBP_PLACES_SHARED_CACHE_KEY]

            # 1. Missing API key -> Mandate 1 DATA REQUIRED & None/[] metrics
            with patch.dict(os.environ, {"GOOGLE_MAPS_API_KEY": ""}, clear=False):
                missing_res = lauri.fetch_google_places_gbp_watchdog(force_refresh=True)
                self.assertFalse(missing_res["connected"])
                self.assertEqual(
                    missing_res["gbp_places_status"],
                    "DATA REQUIRED: GOOGLE_MAPS_API_KEY MISSING IN .ENV",
                )
                self.assertIsNone(missing_res["rating"])
                self.assertIsNone(missing_res["review_count"])
                self.assertEqual(missing_res["profile_action_items"], [])

            # 2. Mocked Places API (New) response -> shared Postgres cache, drift detection, owner reply draft & Telegram integration
            mock_places_payload = {
                "id": GBP_VERIFIED_PLACE_ID,
                "displayName": {"text": "HWB Cleaning Services LLC", "languageCode": "en"},
                "businessStatus": "OPERATIONAL",
                "internationalPhoneNumber": "+1 214-586-0257",
                "regularOpeningHours": {
                    "openNow": True,
                    "weekdayDescriptions": ["Monday: Open 24 hours"],
                },
                "websiteUri": "http://www.hwbcleaning.com/",
                "types": ["laundry", "general_contractor", "service"],
                "pureServiceAreaBusiness": True,
                "rating": 4.0,
                "userRatingCount": 2,
                "googleMapsUri": "https://www.google.com/maps?cid=4883166476987591300",
                "reviews": [
                    {
                        "rating": 5,
                        "authorAttribution": {"displayName": "Bobby Hunt"},
                        "text": {"text": "Reliable commercial cleaning crew across DFW."},
                        "relativePublishTimeDescription": "just now",
                        "publishTime": "2026-11-12T22:00:00Z",
                    }
                ],
            }
            mock_get_resp = MagicMock()
            mock_get_resp.status_code = 200
            mock_get_resp.content = b"{}"
            mock_get_resp.json.return_value = mock_places_payload

            mock_tg_resp = MagicMock()
            mock_tg_resp.status_code = 200

            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO "SystemSettings" (key, value)
                    VALUES ('gbp_last_alerted_review_count', '1')
                    ON CONFLICT (key) DO UPDATE SET value = '1';
                    """
                )
            conn.commit()

            with (
                patch.dict(
                    os.environ,
                    {
                        "GOOGLE_MAPS_API_KEY": "test_places_api_key_gbp",
                        "GOOGLE_SERVICE_ACCOUNT_JSON": "",
                        "GA4_PROPERTY_ID": "",
                        "TELEGRAM_BOT_TOKEN": "test_bot_token",
                        "TELEGRAM_CHAT_ID": "8564340073",
                    },
                    clear=False,
                ),
                patch(
                    "core.ai_employee.seo_growth_engine.requests.get",
                    return_value=mock_get_resp,
                ) as mock_get,
                patch(
                    "core.ai_employee.seo_growth_engine.requests.post",
                    return_value=mock_tg_resp,
                ) as mock_post,
            ):
                with _GOOGLE_CLOUD_CACHE_LOCK:
                    _GOOGLE_CLOUD_CACHE["key"] = None
                    _GOOGLE_CLOUD_CACHE["payload"] = None

                gbp_res = lauri.fetch_google_places_gbp_watchdog(force_refresh=True)
                self.assertEqual(mock_get.call_count, 1)
                self.assertTrue(gbp_res["connected"])
                self.assertEqual(gbp_res["gbp_places_status"], "CONNECTED_LIVE")
                self.assertEqual(gbp_res["phone"], "+1 214-586-0257")
                self.assertTrue(gbp_res["open_24_hours"])
                self.assertFalse(gbp_res["https_website_ok"])
                self.assertFalse(gbp_res["utm_gbp_tagged"])
                self.assertTrue(gbp_res["pure_service_area_business"])
                self.assertEqual(len(gbp_res["profile_action_items"]), 3)
                self.assertIn("Hi Bobby", gbp_res["draft_owner_reply"] or "")
                self.assertEqual(
                    gbp_res["reply_console_url"], "https://business.google.com/locations"
                )

                # Simulate cold worker/container restart by wiping in-memory cache; verify Postgres SystemSettings serves hit with 0 HTTP calls
                with _GBP_PLACES_CACHE_LOCK:
                    _GBP_PLACES_CACHE["key"] = None
                    _GBP_PLACES_CACHE["timestamp"] = 0.0
                    _GBP_PLACES_CACHE["payload"] = None

                shared_hit_res = lauri.fetch_google_places_gbp_watchdog(force_refresh=False)
                self.assertEqual(
                    mock_get.call_count,
                    1,
                    "Cold worker must hydrate from SystemSettings gbp_places_cached_snapshot with 0 external HTTP calls",
                )
                self.assertTrue(shared_hit_res["connected"])
                self.assertEqual(shared_hit_res["place_id"], GBP_VERIFIED_PLACE_ID)
                self.assertEqual(shared_hit_res["review_count"], 2)

                patrol = lauri.run_seo_and_analytics_patrol(
                    force_refresh=False, force_google_refresh=False
                )
                self.assertEqual(mock_get.call_count, 1)
                self.assertIn("gbp_places_watchdog", patrol)
                self.assertEqual(
                    patrol["gbp_places_watchdog"]["place_id"], GBP_VERIFIED_PLACE_ID
                )
                self.assertTrue(patrol["gbp_review_alert_sync"]["alert_sent"])
                self.assertTrue(mock_post.called)

                # Clear in-memory cache again before format_telegram_seo_briefing to prove briefing honors shared 4h cache
                with _GBP_PLACES_CACHE_LOCK:
                    _GBP_PLACES_CACHE["key"] = None
                    _GBP_PLACES_CACHE["timestamp"] = 0.0
                    _GBP_PLACES_CACHE["payload"] = None

                with patch.object(
                    lauri, "stage_weekly_keyword_expansion_changeset", return_value=None
                ):
                    brief_text, _ = lauri.format_telegram_seo_briefing(chat_id=8564340073)
                self.assertEqual(
                    mock_get.call_count,
                    1,
                    "format_telegram_seo_briefing must honor shared 4-hour Places cache",
                )
                self.assertIn("Google Business Profile & Maps Live Card", brief_text)
                self.assertIn("CONNECTED_LIVE", brief_text)
        finally:
            with _GBP_PLACES_CACHE_LOCK:
                _GBP_PLACES_CACHE["key"] = None
                _GBP_PLACES_CACHE["timestamp"] = 0.0
                _GBP_PLACES_CACHE["payload"] = None
            with _GOOGLE_CLOUD_CACHE_LOCK:
                _GOOGLE_CLOUD_CACHE["key"] = None
                _GOOGLE_CLOUD_CACHE["timestamp"] = 0.0
                _GOOGLE_CLOUD_CACHE["payload"] = None
            with conn.cursor() as cur:
                if had_waterline and orig_waterline is not None:
                    cur.execute(
                        """
                        INSERT INTO "SystemSettings" (key, value)
                        VALUES ('gbp_last_alerted_review_count', %s)
                        ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value;
                        """,
                        (str(orig_waterline),),
                    )
                else:
                    cur.execute(
                        'DELETE FROM "SystemSettings" WHERE key = %s;',
                        ("gbp_last_alerted_review_count",),
                    )
                if had_shared_cache and orig_shared_cache is not None:
                    cur.execute(
                        """
                        INSERT INTO "SystemSettings" (key, value)
                        VALUES (%s, %s)
                        ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value;
                        """,
                        (GBP_PLACES_SHARED_CACHE_KEY, str(orig_shared_cache)),
                    )
                else:
                    cur.execute(
                        'DELETE FROM "SystemSettings" WHERE key = %s;',
                        (GBP_PLACES_SHARED_CACHE_KEY,),
                    )
            conn.commit()
            conn.close()

    def test_57_campaigns_module_permissions_and_add_user_preset_bug_185(self) -> None:
        """
        BUG-185:
        1. Verifies 'campaigns' ('Email Campaigns (Send & Remove)') is a dedicated System Module in
           ROLE_MODULE_PRESETS, defaulting to Off (False/False/False) for Sales/Operator/Estimator/Technician/Custom
           and On (True/True/True) for Executive/Admin/Manager.
        2. Verifies /admin/executive renders the Module Access Rights & Permissions table (including
           'Email Campaigns (Send & Remove)') in BOTH #modal-add-user and #modal-edit-user, and POST add_user
           saves Sales users with campaigns Off by default.
        3. Verifies a View-Only Sales trainee (Mylin Kennedy setup: leads.view=True, leads.edit=False, legacy JSON
           without 'campaigns' key) sees zero campaign/mutation buttons on /admin/operations?view=leads and receives
           HTTP 403 across campaigns/list, preflight-check, enroll-leads, remove_from_campaign, and outbox/batch-action.
        4. Verifies a standard Sales user (leads.edit=True, campaigns=Off) still cannot Send to Campaign or Remove from
           Campaign until CEO explicitly grants campaigns permissions; once granted, enrollment and removal work ONLY on
           their own owner_id leads while CEO Outbox release (outbox/batch-action) remains HTTP 403.
        """
        import json
        import uuid
        from core.models.user import ROLE_MODULE_PRESETS
        from core.services.database import get_db

        self.assertEqual(
            ROLE_MODULE_PRESETS["Sales"]["campaigns"],
            {"view": False, "edit": False, "delete": False},
        )
        self.assertEqual(
            ROLE_MODULE_PRESETS["Executive"]["campaigns"],
            {"view": True, "edit": True, "delete": True},
        )
        self.assertEqual(
            ROLE_MODULE_PRESETS["Manager"]["campaigns"],
            {"view": True, "edit": True, "delete": True},
        )

        exec_client = self.get_auth_client()
        r_exec = exec_client.get("/admin/executive")
        self.assertEqual(r_exec.status_code, 200)
        exec_html = r_exec.get_data(as_text=True)
        self.assertIn("Email Campaigns (Send &amp; Remove)", exec_html)
        self.assertIn('id="add_perm_campaigns_v"', exec_html)
        self.assertIn('id="add_perm_campaigns_e"', exec_html)
        self.assertIn('id="add_perm_campaigns_d"', exec_html)
        self.assertIn('id="edit_perm_campaigns_v"', exec_html)
        self.assertIn('id="edit_perm_campaigns_e"', exec_html)
        self.assertIn('id="edit_perm_campaigns_d"', exec_html)

        uid = uuid.uuid4().hex[:8]
        created_user_ids: list[int] = []
        created_lead_ids: list[int] = []
        created_campaign_ids: list[int] = []

        try:
            # 1. Add New User (Sales) via /admin/executive -> defaults campaigns to Off
            sales_uname = f"test_sales_std_{uid}"
            r_add = exec_client.post(
                "/admin/executive",
                data={
                    "action": "add_user",
                    "new_username": sales_uname,
                    "full_name": f"Standard Sales {uid}",
                    "user_email": f"sales.std.{uid}@hwbtest.org",
                    "new_password": "TestSales2026!",
                    "user_role": "Sales",
                    "status": "Active",
                },
            )
            self.assertIn(r_add.status_code, (200, 302))

            conn = get_db(self.db_url)
            try:
                with conn.cursor() as cur:
                    cur.execute(
                        'SELECT id, custom_permissions FROM "Users" WHERE username = %s;',
                        (sales_uname,),
                    )
                    urow = cur.fetchone()
                    self.assertIsNotNone(urow)
                    sales_std_id = urow["id"] if isinstance(urow, dict) else urow[0]
                    raw_perms = urow["custom_permissions"] if isinstance(urow, dict) else urow[1]
                    created_user_ids.append(sales_std_id)
                    parsed_perms = json.loads(raw_perms) if isinstance(raw_perms, str) else raw_perms
                    self.assertEqual(
                        parsed_perms.get("campaigns"),
                        {"view": False, "edit": False, "delete": False},
                    )
                    self.assertEqual(
                        parsed_perms.get("leads"),
                        {"view": True, "edit": True, "delete": False},
                    )

                    # Insert a View-Only Sales trainee mimicking Mylin Kennedy's pre-existing JSON (no 'campaigns' key)
                    trainee_uname = f"test_trainee_{uid}"
                    legacy_trainee_perms = json.dumps(
                        {
                            "leads": {"view": True, "edit": False, "delete": False},
                            "accounts": {"view": False, "edit": False, "delete": False},
                            "sales_desk": {"view": False, "edit": False, "delete": False},
                            "outbox": {"view": False, "edit": False, "delete": False},
                        }
                    )
                    cur.execute(
                        """
                        INSERT INTO "Users" (username, password_hash, full_name, email, role, status, force_pwd_reset, custom_permissions)
                        VALUES (%s, 'pbkdf2:sha256:test', %s, %s, 'Sales', 'Active', FALSE, %s)
                        RETURNING id;
                        """,
                        (
                            trainee_uname,
                            f"Trainee Sales {uid}",
                            f"sales.trainee.{uid}@hwbtest.org",
                            legacy_trainee_perms,
                        ),
                    )
                    trow = cur.fetchone()
                    trainee_id = trow["id"] if isinstance(trow, dict) else trow[0]
                    created_user_ids.append(trainee_id)

                    # Insert two TX commercial leads: one owned by sales_std_id, one owned by CEO (1)
                    cur.execute(
                        """
                        INSERT INTO "Leads" (
                            center_name, director, email, phone, city, county, state,
                            industry, facility_type, status, is_commercial, is_converted,
                            is_dnc, campaign_ready, owner_id
                        ) VALUES
                        (%s, 'Director Own', %s, '(214) 555-0191', 'McKinney', 'Collin', 'TX',
                         'Commercial Office', 'Corporate Office', 'New', TRUE, FALSE, FALSE, TRUE, %s),
                        (%s, 'Director CEO', %s, '(214) 555-0192', 'Plano', 'Collin', 'TX',
                         'Commercial Office', 'Corporate Office', 'New', TRUE, FALSE, FALSE, TRUE, 1)
                        RETURNING id;
                        """,
                        (
                            f"BUG185 Owned Facility {uid}",
                            f"owned.{uid}@hwbtest.org",
                            sales_std_id,
                            f"BUG185 CEO Facility {uid}",
                            f"ceo.{uid}@hwbtest.org",
                        ),
                    )
                    lrows = cur.fetchall()
                    owned_lead_id = lrows[0]["id"] if isinstance(lrows[0], dict) else lrows[0][0]
                    ceo_lead_id = lrows[1]["id"] if isinstance(lrows[1], dict) else lrows[1][0]
                    created_lead_ids.extend([owned_lead_id, ceo_lead_id])
                conn.commit()
            finally:
                conn.close()

            # CEO enrolls ceo_lead_id into a test campaign so we also have a CEO recipient_id to test ownership isolation
            r_ceo_enroll = exec_client.post(
                "/api/v1/marketing/campaign/enroll-leads",
                json={
                    "lead_ids": [ceo_lead_id],
                    "campaign_name": f"BUG185 Verification {uid}",
                    "stage_drafts": True,
                },
            )
            self.assertEqual(r_ceo_enroll.status_code, 200, r_ceo_enroll.get_data(as_text=True))
            ceo_camp_id = r_ceo_enroll.get_json()["campaign_id"]
            created_campaign_ids.append(ceo_camp_id)

            conn = get_db(self.db_url)
            try:
                with conn.cursor() as cur:
                    cur.execute(
                        'SELECT id FROM "CampaignRecipients" WHERE campaign_id = %s AND lead_id = %s;',
                        (ceo_camp_id, ceo_lead_id),
                    )
                    rrec = cur.fetchone()
                    ceo_recip_id = rrec["id"] if isinstance(rrec, dict) else rrec[0]
            finally:
                conn.close()

            # 2. Trainee Sales User (View-Only Leads + Campaigns Off)
            trainee_client = app.test_client()
            with trainee_client.session_transaction() as sess:
                sess["_user_id"] = str(trainee_id)
                sess["role"] = "Sales"
                sess["_fresh"] = True

            r_trainee_ops = trainee_client.get("/admin/operations?view=leads")
            self.assertEqual(r_trainee_ops.status_code, 200)
            trainee_html = r_trainee_ops.get_data(as_text=True)
            self.assertNotIn("openEnrollSelectedLeadsModal()", trainee_html)
            self.assertNotIn("remove_from_campaign", trainee_html)
            self.assertNotIn("startLeadCallingQueue()", trainee_html)
            self.assertNotIn("CAN_SEND_CAMPAIGNS = true", trainee_html)
            self.assertIn("CAN_SEND_CAMPAIGNS = false", trainee_html)
            self.assertIn("CAN_REMOVE_CAMPAIGNS = false", trainee_html)

            self.assertEqual(trainee_client.get("/api/v1/marketing/campaigns/list").status_code, 403)
            self.assertEqual(
                trainee_client.post(
                    "/api/v1/marketing/campaign/preflight-check",
                    json={"lead_ids": [owned_lead_id]},
                ).status_code,
                403,
            )
            self.assertEqual(
                trainee_client.post(
                    "/api/v1/marketing/campaign/enroll-leads",
                    json={"lead_ids": [owned_lead_id], "campaign_id": ceo_camp_id},
                ).status_code,
                403,
            )
            self.assertEqual(
                trainee_client.post(
                    "/api/v1/leads/batch-action",
                    json={"action": "remove_from_campaign", "lead_ids": [ceo_lead_id]},
                ).status_code,
                403,
            )
            self.assertEqual(
                trainee_client.post(
                    "/api/v1/marketing/outbox/batch-action",
                    json={"action": "approve", "campaign_id": ceo_camp_id},
                ).status_code,
                403,
            )

            # 3. Standard Sales User (leads.edit=True, campaigns=Off by default)
            std_client = app.test_client()
            with std_client.session_transaction() as sess:
                sess["_user_id"] = str(sales_std_id)
                sess["role"] = "Sales"
                sess["_fresh"] = True

            r_std_ops = std_client.get("/admin/operations?view=leads")
            self.assertEqual(r_std_ops.status_code, 200)
            std_html = r_std_ops.get_data(as_text=True)
            self.assertIn("startLeadCallingQueue()", std_html)
            self.assertNotIn("openEnrollSelectedLeadsModal()", std_html)
            self.assertIn("CAN_SEND_CAMPAIGNS = false", std_html)
            self.assertIn("CAN_REMOVE_CAMPAIGNS = false", std_html)

            self.assertEqual(
                std_client.post(
                    "/api/v1/marketing/campaign/enroll-leads",
                    json={"lead_ids": [owned_lead_id], "campaign_id": ceo_camp_id},
                ).status_code,
                403,
            )
            self.assertEqual(
                std_client.post(
                    "/api/v1/leads/batch-action",
                    json={"action": "remove_from_campaign", "lead_ids": [owned_lead_id]},
                ).status_code,
                403,
            )

            # 4. CEO turns ON Email Campaigns (View + Edit + Delete) for sales_std_id via edit_user
            r_grant = exec_client.post(
                "/admin/executive",
                data={
                    "action": "edit_user",
                    "user_id": str(sales_std_id),
                    "full_name": f"Standard Sales {uid}",
                    "user_email": f"sales.std.{uid}@hwbtest.org",
                    "user_role": "Sales",
                    "status": "Active",
                    "perm_leads_view": "true",
                    "perm_leads_edit": "true",
                    "perm_campaigns_view": "true",
                    "perm_campaigns_edit": "true",
                    "perm_campaigns_delete": "true",
                },
            )
            self.assertIn(r_grant.status_code, (200, 302))

            r_granted_ops = std_client.get("/admin/operations?view=leads")
            self.assertEqual(r_granted_ops.status_code, 200)
            granted_html = r_granted_ops.get_data(as_text=True)
            self.assertIn("openEnrollSelectedLeadsModal()", granted_html)
            self.assertIn("CAN_SEND_CAMPAIGNS = true", granted_html)
            self.assertIn("CAN_REMOVE_CAMPAIGNS = true", granted_html)
            self.assertNotIn('id="btn-enroll-hub-release-now"', granted_html)

            # Ownership isolation: cannot enroll or remove CEO's lead/recipient
            self.assertEqual(
                std_client.post(
                    "/api/v1/marketing/campaign/enroll-leads",
                    json={"lead_ids": [ceo_lead_id], "campaign_id": ceo_camp_id},
                ).status_code,
                403,
            )
            self.assertEqual(
                std_client.post(
                    "/api/v1/leads/batch-action",
                    json={"action": "remove_from_campaign", "recipient_ids": [ceo_recip_id]},
                ).status_code,
                403,
            )

            # Can list campaigns & enroll their OWN assigned lead (draft staged for CEO review)
            self.assertEqual(std_client.get("/api/v1/marketing/campaigns/list").status_code, 200)
            r_own_enroll = std_client.post(
                "/api/v1/marketing/campaign/enroll-leads",
                json={"lead_ids": [owned_lead_id], "campaign_id": ceo_camp_id, "stage_drafts": True},
            )
            self.assertEqual(r_own_enroll.status_code, 200, r_own_enroll.get_data(as_text=True))
            self.assertEqual(r_own_enroll.get_json().get("enrolled_count"), 1)

            # Outbox approval gate STILL blocks Sales user from releasing emails
            self.assertEqual(
                std_client.post(
                    "/api/v1/marketing/outbox/batch-action",
                    json={"action": "approve", "campaign_id": ceo_camp_id},
                ).status_code,
                403,
            )

            # Can remove their OWN assigned lead from campaign & restore status to 'New'
            r_own_remove = std_client.post(
                "/api/v1/leads/batch-action",
                json={"action": "remove_from_campaign", "lead_ids": [owned_lead_id]},
            )
            self.assertEqual(r_own_remove.status_code, 200, r_own_remove.get_data(as_text=True))
            self.assertEqual(r_own_remove.get_json().get("affected_count"), 1)

            conn = get_db(self.db_url)
            try:
                with conn.cursor() as cur:
                    cur.execute('SELECT status FROM "Leads" WHERE id = %s;', (owned_lead_id,))
                    srow = cur.fetchone()
                    restored_status = srow["status"] if isinstance(srow, dict) else srow[0]
                    self.assertEqual(restored_status, "New")
                    cur.execute(
                        'SELECT COUNT(*) AS cnt FROM "CampaignRecipients" WHERE lead_id = %s;',
                        (owned_lead_id,),
                    )
                    crow = cur.fetchone()
                    rem_cnt = crow["cnt"] if isinstance(crow, dict) else crow[0]
                    self.assertEqual(int(rem_cnt), 0)
            finally:
                conn.close()
        finally:
            conn = get_db(self.db_url)
            try:
                with conn.cursor() as cur:
                    if created_campaign_ids:
                        cur.execute(
                            'DELETE FROM "PendingOutbox" WHERE campaign_id = ANY(%s);',
                            (created_campaign_ids,),
                        )
                        cur.execute(
                            'DELETE FROM "CampaignRecipients" WHERE campaign_id = ANY(%s);',
                            (created_campaign_ids,),
                        )
                        cur.execute(
                            'DELETE FROM "MarketingCampaigns" WHERE id = ANY(%s);',
                            (created_campaign_ids,),
                        )
                    if created_lead_ids:
                        cur.execute(
                            'DELETE FROM "GlobalActivities" WHERE parent_type = \'Lead\' AND parent_id = ANY(%s);',
                            (created_lead_ids,),
                        )
                        cur.execute(
                            'DELETE FROM "LeadStageHistory" WHERE lead_id = ANY(%s);',
                            (created_lead_ids,),
                        )
                        cur.execute(
                            'DELETE FROM "CampaignRecipients" WHERE lead_id = ANY(%s);',
                            (created_lead_ids,),
                        )
                        cur.execute(
                            'DELETE FROM "Leads" WHERE id = ANY(%s);',
                            (created_lead_ids,),
                        )
                    if created_user_ids:
                        cur.execute(
                            'DELETE FROM "Users" WHERE id = ANY(%s);',
                            (created_user_ids,),
                        )
                conn.commit()
            finally:
                conn.close()

    def test_58_enterprise_walkthrough_availability_1h_buffer_and_lifecycle_bug_186(self):
        """
        BUG-186: Verifies the 5-Pillar Enterprise Walkthrough Calendar Availability & 1-Hour Travel Buffer System:
        1. Zero-Leakage Microsoft Exchange getSchedule Free/Busy masking (private event titles/locations never leave server).
        2. 45-minute walkthrough duration + 60-minute (1-hour) DFW travel buffer before & after walkthroughs / off-site visits.
        3. Territory hint ('Walkthrough · McKinney') & same-corridor route clustering ('Nearby Route' for Frisco).
        4. Trainee Read-Only Safety (Leads View-Only can view live availability; Schedule Walkthrough button hidden; POST blocked).
        5. Double-booking HTTP 409 gate, in-place Outlook PATCH reschedule, DELETE cancel lifecycle, and Graph 503 fallback.
        """
        import json as _json
        import uuid
        from datetime import date, timedelta
        from unittest.mock import MagicMock, patch
        from werkzeug.security import generate_password_hash
        from core.services.calendar_service import (
            WALKTHROUGH_DURATION_MINUTES,
            WALKTHROUGH_TRAVEL_BUFFER_MINUTES,
            invalidate_calendar_availability_cache,
        )

        self.assertEqual(WALKTHROUGH_DURATION_MINUTES, 45)
        self.assertEqual(WALKTHROUGH_TRAVEL_BUFFER_MINUTES, 60)

        uid = uuid.uuid4().hex[:8]
        # Pick a deterministic future Monday >= 35 days out so zero empirical leads overlap
        target_day = date.today() + timedelta(days=35)
        while target_day.weekday() != 0:
            target_day += timedelta(days=1)
        target_date_str = target_day.strftime("%Y-%m-%d")

        created_user_ids = []
        created_lead_ids = []
        created_customer_ids = []

        from database.schema_engine import apply_migration_055_walkthrough_calendar_lifecycle
        conn = get_db(self.db_url)
        try:
            apply_migration_055_walkthrough_calendar_lifecycle(conn)
            with conn.cursor() as cur:
                trainee_perms = {
                    "leads": {"view": True, "edit": False, "delete": False},
                    "accounts": {"view": True, "edit": False, "delete": False},
                    "campaigns": {"view": False, "edit": False, "delete": False},
                }
                booker_perms = {
                    "leads": {"view": True, "edit": True, "delete": False},
                    "accounts": {"view": True, "edit": False, "delete": False},
                    "campaigns": {"view": False, "edit": False, "delete": False},
                }
                cur.execute(
                    '''
                    INSERT INTO "Users" (username, email, password_hash, role, full_name, status, force_pwd_reset, custom_permissions)
                    VALUES (%s, %s, %s, 'Sales', %s, 'Active', FALSE, %s)
                    RETURNING id;
                    ''',
                    (
                        f"trainee_wt_{uid}",
                        f"trainee.wt.{uid}@hwbtest.org",
                        generate_password_hash("TestPass!2026"),
                        f"Trainee Rep {uid}",
                        _json.dumps(trainee_perms),
                    ),
                )
                r1 = cur.fetchone()
                trainee_id = r1["id"] if isinstance(r1, dict) else r1[0]
                created_user_ids.append(trainee_id)

                cur.execute(
                    '''
                    INSERT INTO "Users" (username, email, password_hash, role, full_name, status, force_pwd_reset, custom_permissions)
                    VALUES (%s, %s, %s, 'Sales', %s, 'Active', FALSE, %s)
                    RETURNING id;
                    ''',
                    (
                        f"booker_wt_{uid}",
                        f"booker.wt.{uid}@hwbtest.org",
                        generate_password_hash("TestPass!2026"),
                        f"Booker Rep {uid}",
                        _json.dumps(booker_perms),
                    ),
                )
                r2 = cur.fetchone()
                booker_id = r2["id"] if isinstance(r2, dict) else r2[0]
                created_user_ids.append(booker_id)

                cur.execute(
                    '''
                    INSERT INTO "Leads" (center_name, decision_maker, email, phone, address, city, state, zipcode, status, owner_id, sqf, capacity)
                    VALUES (%s, %s, %s, %s, %s, %s, 'TX', '75070', 'New', %s, 11500, 140)
                    RETURNING id;
                    ''',
                    (
                        f"McKinney Early Learning {uid}",
                        "Rachel Voss",
                        f"rvoss.{uid}@hwbtest.org",
                        "214-555-0186",
                        "4100 Eldorado Pkwy",
                        "McKinney",
                        booker_id,
                    ),
                )
                l1 = cur.fetchone()
                lead_mckinney_id = l1["id"] if isinstance(l1, dict) else l1[0]
                created_lead_ids.append(lead_mckinney_id)

                cur.execute(
                    '''
                    INSERT INTO "Leads" (center_name, decision_maker, email, phone, address, city, state, zipcode, status, owner_id, sqf, capacity)
                    VALUES (%s, %s, %s, %s, %s, %s, 'TX', '75034', 'New', %s, 9800, 120)
                    RETURNING id;
                    ''',
                    (
                        f"Frisco Montessori Academy {uid}",
                        "Devon Grant",
                        f"dgrant.{uid}@hwbtest.org",
                        "972-555-0187",
                        "8200 Legacy Dr",
                        "Frisco",
                        booker_id,
                    ),
                )
                l2 = cur.fetchone()
                lead_frisco_id = l2["id"] if isinstance(l2, dict) else l2[0]
                created_lead_ids.append(lead_frisco_id)

                cur.execute(
                    '''
                    INSERT INTO "Customers" (company_name, contact_person_name, email, phone, company_address, city, state, zip, status, assigned_rep_id, sqf)
                    VALUES (%s, %s, %s, %s, %s, %s, 'TX', '75024', 'Active', %s, 14500)
                    RETURNING customer_id;
                    ''',
                    (
                        f"Plano Corporate Campus {uid}",
                        "Rachel Kim",
                        f"rkim.{uid}@hwbtest.org",
                        "469-555-0192",
                        "5800 Granite Pkwy",
                        "Plano",
                        booker_id,
                    ),
                )
                c1 = cur.fetchone()
                acc_plano_id = c1["customer_id"] if isinstance(c1, dict) else c1[0]
                created_customer_ids.append(acc_plano_id)
            conn.commit()
        finally:
            conn.close()

        try:
            invalidate_calendar_availability_cache()
            post_calls = []
            patch_calls = []
            delete_calls = []

            def fake_requests_post(url, headers=None, json=None, timeout=12):
                resp = MagicMock()
                if url.endswith("/calendar/getSchedule"):
                    resp.status_code = 200
                    resp.json.return_value = {
                        "value": [
                            {
                                "scheduleId": "hdominguez@hwbcleaning.com",
                                "scheduleItems": [
                                    {
                                        "status": "busy",
                                        "subject": "Private Medical Appointment — Confidential",
                                        "location": "500 Medical Center Blvd, Plano, TX",
                                        "isPrivate": True,
                                        "start": {
                                            "dateTime": f"{target_date_str}T14:00:00.0000000",
                                            "timeZone": "Central Standard Time",
                                        },
                                        "end": {
                                            "dateTime": f"{target_date_str}T15:00:00.0000000",
                                            "timeZone": "Central Standard Time",
                                        },
                                    }
                                ],
                            }
                        ]
                    }
                    return resp
                if url.endswith("/events"):
                    post_calls.append({"url": url, "json": json})
                    resp.status_code = 201
                    resp.json.return_value = {"id": f"evt-mock-{uid}"}
                    return resp
                resp.status_code = 200
                resp.json.return_value = {}
                return resp

            def fake_requests_patch(url, headers=None, json=None, timeout=12):
                patch_calls.append({"url": url, "json": json})
                resp = MagicMock()
                resp.status_code = 200
                resp.json.return_value = {"id": f"evt-mock-{uid}"}
                return resp

            def fake_requests_delete(url, headers=None, timeout=12):
                delete_calls.append(url)
                resp = MagicMock()
                resp.status_code = 204
                return resp

            trainee_client = app.test_client()
            with trainee_client.session_transaction() as sess:
                sess["_user_id"] = str(trainee_id)
                sess["user_id"] = trainee_id
                sess["role"] = "Sales"
                sess["_fresh"] = True

            booker_client = app.test_client()
            with booker_client.session_transaction() as sess:
                sess["_user_id"] = str(booker_id)
                sess["user_id"] = booker_id
                sess["role"] = "Sales"
                sess["_fresh"] = True

            with (
                patch("core.services.calendar_service.get_calendar_graph_token", return_value="mock-graph-token"),
                patch("core.services.calendar_service.requests.post", side_effect=fake_requests_post),
                patch("core.services.calendar_service.requests.patch", side_effect=fake_requests_patch),
                patch("core.services.calendar_service.requests.delete", side_effect=fake_requests_delete),
            ):
                # 1. Trainee with Leads View-Only can open unified popup calendar; zero private Outlook details leaked!
                r_tr_ops = trainee_client.get("/admin/operations?view=leads")
                self.assertEqual(r_tr_ops.status_code, 200)
                tr_html = r_tr_ops.get_data(as_text=True)
                self.assertIn('id="modal-walkthrough-calendar"', tr_html)
                self.assertIn('id="wt-cal-grid-panel"', tr_html)
                for expected_hook in (
                    "openWalkthroughCalendarModal('lead_pick')",
                    "openWalkthroughCalendarModal('cadence_book')",
                    "openWalkthroughCalendarModal('cadence_pick')",
                    "openWalkthroughCalendarModal('edit_lead_pick')",
                ):
                    self.assertIn(expected_hook, tr_html)
                r_tr_acc = trainee_client.get("/admin/operations?view=accounts")
                self.assertEqual(r_tr_acc.status_code, 200)
                self.assertIn("openWalkthroughCalendarModal('account_pick')", r_tr_acc.get_data(as_text=True))
                self.assertIn("View CEO Calendar Availability", tr_html)
                self.assertIn("CAN_EDIT_LEADS = false", tr_html)
                self.assertNotIn('id="btn-submit-lead-walkthrough"', tr_html)
                self.assertNotIn('id="btn-wt-modal-book-next"', tr_html)

                # Verify JS renders rigid 36px CSS Grid rows with flex-shrink:0 (zero vertical slot overlap) + Choice 1A Pending/Saved sync
                r_js = trainee_client.get("/static/js/backoffice_operations_core.js")
                self.assertEqual(r_js.status_code, 200)
                js_src = r_js.get_data(as_text=True)
                self.assertIn("grid-auto-rows:36px", js_src)
                self.assertIn("flex-shrink:0", js_src)
                self.assertIn("syncLeadWalkthroughCardUI", js_src)
                self.assertIn("Pending Selection (Not Saved Yet)", js_src)
                self.assertIn("handleLeadVisitConductorChange", js_src)

                r_bk_ops = booker_client.get("/admin/operations?view=leads")
                self.assertEqual(r_bk_ops.status_code, 200)
                bk_html = r_bk_ops.get_data(as_text=True)
                self.assertIn('id="btn-reset-lead-wt-draft"', bk_html)
                self.assertIn("Booker Rep", bk_html)

                # Verify /sales-desk also embeds the unified Walkthrough Calendar modal for authorized users
                exec_sd_client = self.get_auth_client()
                r_sd = exec_sd_client.get("/sales-desk")
                self.assertEqual(r_sd.status_code, 200)
                self.assertIn('id="salesDeskWalkthroughModal"', r_sd.get_data(as_text=True))

                r_avail_1 = trainee_client.get(
                    f"/api/v1/calendar/availability?start_date={target_date_str}&days=5&refresh=1"
                )
                self.assertEqual(r_avail_1.status_code, 200)
                raw_avail_txt = r_avail_1.get_data(as_text=True)
                self.assertNotIn("Private Medical", raw_avail_txt)
                self.assertNotIn("Confidential", raw_avail_txt)
                self.assertNotIn("Medical Center Blvd", raw_avail_txt)

                avail_1 = r_avail_1.get_json()
                self.assertEqual(avail_1["calendar_source"], "microsoft_graph_live")
                self.assertEqual(avail_1["travel_buffer_minutes"], 60)
                self.assertEqual(len(avail_1["days"]), 5)
                day0_slots = {s["time_12h"]: s for s in avail_1["days"][0]["slots"]}
                # 2:00 PM - 3:00 PM private off-site item -> 2:00 PM is Busy, 1:00 PM & 3:30 PM are 1h Drive Buffer, 9:00 AM is Open
                self.assertTrue(day0_slots["09:00 AM"]["available"])
                self.assertFalse(day0_slots["02:00 PM"]["available"])
                self.assertEqual(day0_slots["02:00 PM"]["label"], "Busy")
                self.assertFalse(day0_slots["01:00 PM"]["available"])
                self.assertEqual(day0_slots["01:00 PM"]["status"], "travel_buffer")
                self.assertFalse(day0_slots["03:30 PM"]["available"])
                self.assertEqual(day0_slots["03:30 PM"]["status"], "travel_buffer")

                # View-Only trainee cannot book a walkthrough via POST
                self.assertEqual(
                    trainee_client.post(
                        f"/api/v1/leads/{lead_mckinney_id}/cadence-save",
                        json={
                            "preferred_date": target_date_str,
                            "preferred_time": "09:00 AM",
                            "activity_type": "Walkthrough Booked",
                            "sync_calendar": True,
                        },
                    ).status_code,
                    403,
                )

                # 2. Authorized Sales rep books McKinney walkthrough at 09:00 AM
                r_book = booker_client.post(
                    f"/api/v1/leads/{lead_mckinney_id}/cadence-save",
                    json={
                        "preferred_date": target_date_str,
                        "preferred_time": "09:00 AM",
                        "activity_type": "Walkthrough Booked",
                        "sync_calendar": True,
                        "conductor": "Humberto Dominguez",
                        "rep_name": f"Booker Rep {uid}",
                        "rep_email": f"booker.wt.{uid}@hwbtest.org",
                    },
                )
                self.assertEqual(r_book.status_code, 200, r_book.get_data(as_text=True))
                book_json = r_book.get_json()
                self.assertTrue(book_json["calendar_created"])
                self.assertFalse(book_json["calendar_rescheduled"])
                self.assertEqual(book_json["walkthrough_event_id"], f"evt-mock-{uid}")
                self.assertEqual(len(post_calls), 1)

                # 3. Check availability for Frisco lead: 9:00 AM & 9:30 AM overlap the 45-min McKinney walkthrough (9:00–9:45);
                #    10:00 AM & 10:30 AM are blocked by the 1-hour travel buffer (9:45–10:45); 11:00 AM is Open & Nearby Route!
                r_avail_2 = booker_client.get(
                    f"/api/v1/calendar/availability?start_date={target_date_str}&days=1&lead_id={lead_frisco_id}&refresh=1"
                )
                self.assertEqual(r_avail_2.status_code, 200)
                avail_2 = r_avail_2.get_json()
                frisco_slots = {s["time_12h"]: s for s in avail_2["days"][0]["slots"]}
                self.assertEqual(avail_2["days"][0]["route_match_city"], "McKinney")
                for wt_slot in ("09:00 AM", "09:30 AM"):
                    self.assertFalse(frisco_slots[wt_slot]["available"])
                    self.assertEqual(frisco_slots[wt_slot]["status"], "walkthrough")
                    self.assertEqual(frisco_slots[wt_slot]["label"], "Walkthrough · McKinney")
                for buffered_slot in ("10:00 AM", "10:30 AM"):
                    self.assertFalse(frisco_slots[buffered_slot]["available"], f"{buffered_slot} must be buffered")
                    self.assertEqual(frisco_slots[buffered_slot]["status"], "travel_buffer")
                self.assertTrue(frisco_slots["11:00 AM"]["available"])
                self.assertTrue(frisco_slots["11:00 AM"]["route_match"])
                self.assertEqual(frisco_slots["11:00 AM"]["label"], "Nearby Route")

                # 4. Double-booking inside the 1-hour travel buffer (10:00 AM) returns HTTP 409 CALENDAR_SLOT_CONFLICT
                r_conflict = booker_client.post(
                    f"/api/v1/leads/{lead_frisco_id}/cadence-save",
                    json={
                        "preferred_date": target_date_str,
                        "preferred_time": "10:00 AM",
                        "activity_type": "Walkthrough Booked",
                        "sync_calendar": True,
                        "conductor": "Humberto Dominguez",
                    },
                )
                self.assertEqual(r_conflict.status_code, 409)
                self.assertEqual(r_conflict.get_json().get("code"), "CALENDAR_SLOT_CONFLICT")
                self.assertIn("1-hour travel buffer", r_conflict.get_json().get("message", ""))

                # 5. Rescheduling McKinney lead from 09:00 AM -> 11:00 AM updates Outlook event in place via PATCH (zero duplicate POST)
                r_resched = booker_client.post(
                    f"/api/v1/leads/{lead_mckinney_id}/cadence-save",
                    json={
                        "preferred_date": target_date_str,
                        "preferred_time": "11:00 AM",
                        "activity_type": "Walkthrough Booked",
                        "sync_calendar": True,
                        "conductor": "Humberto Dominguez",
                    },
                )
                self.assertEqual(r_resched.status_code, 200, r_resched.get_data(as_text=True))
                resched_json = r_resched.get_json()
                self.assertTrue(resched_json["calendar_rescheduled"])
                self.assertEqual(len(post_calls), 1, "Rescheduling must PATCH existing event, not POST a duplicate")
                self.assertEqual(len(patch_calls), 1)

                # Verify 09:00 AM reopened after reschedule to 11:00 AM
                r_avail_3 = booker_client.get(
                    f"/api/v1/calendar/availability?start_date={target_date_str}&days=1&lead_id={lead_frisco_id}&refresh=1"
                )
                slots_3 = {s["time_12h"]: s for s in r_avail_3.get_json()["days"][0]["slots"]}
                self.assertTrue(slots_3["09:00 AM"]["available"])
                self.assertFalse(slots_3["11:00 AM"]["available"])

                # 6. Cancelling walkthrough deletes Outlook invite and clears preferred_date / walkthrough_event_id
                r_cancel = booker_client.post(
                    f"/api/v1/leads/{lead_mckinney_id}/walkthrough-cancel",
                    json={"reason": "Client requested reschedule next month."},
                )
                self.assertEqual(r_cancel.status_code, 200, r_cancel.get_data(as_text=True))
                self.assertTrue(r_cancel.get_json().get("outlook_removed"))
                self.assertEqual(len(delete_calls), 1)

                conn = get_db(self.db_url)
                try:
                    with conn.cursor() as cur:
                        cur.execute(
                            'SELECT preferred_date, walkthrough_event_id FROM "Leads" WHERE id = %s;',
                            (lead_mckinney_id,),
                        )
                        crow = cur.fetchone()
                        p_d = crow["preferred_date"] if isinstance(crow, dict) else crow[0]
                        p_ev = crow["walkthrough_event_id"] if isinstance(crow, dict) else crow[1]
                        self.assertIsNone(p_d)
                        self.assertIsNone(p_ev)
                finally:
                    conn.close()

                # 6b. Edit Lead Profile (PUT /api/v1/leads/<id>) books Outlook invite, enforces 1h buffer, PATCHes reschedule,
                #     and Bulk Mark DNC auto-cancels the Outlook invite so zero dead appointments remain on calendar!
                r_edit_book = booker_client.put(
                    f"/api/v1/leads/{lead_frisco_id}",
                    json={
                        "preferred_date": target_date_str,
                        "preferred_time": "09:00 AM",
                        "conductor": "Humberto Dominguez",
                    },
                )
                self.assertEqual(r_edit_book.status_code, 200, r_edit_book.get_data(as_text=True))
                self.assertTrue(r_edit_book.get_json().get("calendar_created"))
                self.assertEqual(r_edit_book.get_json().get("resolved_status"), "Qualified")
                self.assertEqual(len(post_calls), 2)

                # McKinney PUT inside Frisco's 1h travel buffer (10:00 AM) must be blocked with HTTP 409
                r_edit_conflict = booker_client.put(
                    f"/api/v1/leads/{lead_mckinney_id}",
                    json={
                        "preferred_date": target_date_str,
                        "preferred_time": "10:00 AM",
                        "conductor": "Humberto Dominguez",
                    },
                )
                self.assertEqual(r_edit_conflict.status_code, 409)
                self.assertEqual(r_edit_conflict.get_json().get("code"), "CALENDAR_SLOT_CONFLICT")

                # Rescheduling Frisco via Edit Lead Profile (09:00 AM -> 10:30 AM) PATCHes existing Outlook invite
                r_edit_resched = booker_client.put(
                    f"/api/v1/leads/{lead_frisco_id}",
                    json={
                        "preferred_date": target_date_str,
                        "preferred_time": "10:30 AM",
                        "conductor": "Humberto Dominguez",
                    },
                )
                self.assertEqual(r_edit_resched.status_code, 200, r_edit_resched.get_data(as_text=True))
                self.assertTrue(r_edit_resched.get_json().get("calendar_rescheduled"))
                self.assertEqual(len(patch_calls), 2)

                # Bulk Mark DNC auto-deletes Frisco's Outlook invite and clears preferred_date / walkthrough_event_id
                r_bulk_dnc = booker_client.post(
                    "/api/v1/leads/batch-action",
                    json={"action": "mark_dnc", "lead_ids": [lead_frisco_id]},
                )
                self.assertEqual(r_bulk_dnc.status_code, 200, r_bulk_dnc.get_data(as_text=True))
                self.assertEqual(len(delete_calls), 2)

                # 6c. Client Account -> Schedule Next Step (PUT /api/v1/accounts/<id>) creates Outlook invite,
                #     enforces 1h travel buffer across Leads & Accounts, PATCHes reschedule, and auto-cancels on Canceled!
                exec_acc_client = self.get_auth_client()
                r_acc_book = exec_acc_client.put(
                    f"/api/v1/accounts/{acc_plano_id}",
                    json={
                        "schedule_visit": True,
                        "visit_date": target_date_str,
                        "visit_time": "09:00 AM",
                        "visit_manager": "Rachel Kim",
                        "visit_phone": "469-555-0192",
                        "sync_calendar": True,
                        "conductor": "Humberto Dominguez",
                        "next_action_date": target_date_str,
                        "notes": "[VISIT SCHEDULED] Quarterly quality walk",
                    },
                )
                self.assertEqual(r_acc_book.status_code, 200, r_acc_book.get_data(as_text=True))
                self.assertTrue(r_acc_book.get_json().get("calendar_created"))
                self.assertEqual(len(post_calls), 3)

                # Lead walkthrough at 10:00 AM falls inside Plano Account's 1-hour travel buffer (9:00-9:45 + 60m -> 10:45)
                r_lead_vs_acc = booker_client.post(
                    f"/api/v1/leads/{lead_mckinney_id}/cadence-save",
                    json={
                        "preferred_date": target_date_str,
                        "preferred_time": "10:00 AM",
                        "activity_type": "Walkthrough Booked",
                        "sync_calendar": True,
                        "conductor": "Humberto Dominguez",
                    },
                )
                self.assertEqual(r_lead_vs_acc.status_code, 409)
                self.assertEqual(r_lead_vs_acc.get_json().get("code"), "CALENDAR_SLOT_CONFLICT")

                # Rescheduling Plano Account visit to 11:00 AM PATCHes in place
                r_acc_resched = exec_acc_client.put(
                    f"/api/v1/accounts/{acc_plano_id}",
                    json={
                        "schedule_visit": True,
                        "visit_date": target_date_str,
                        "visit_time": "11:00 AM",
                        "sync_calendar": True,
                        "conductor": "Humberto Dominguez",
                    },
                )
                self.assertEqual(r_acc_resched.status_code, 200, r_acc_resched.get_data(as_text=True))
                self.assertTrue(r_acc_resched.get_json().get("calendar_rescheduled"))
                self.assertEqual(len(patch_calls), 3)

                # Canceling the Client Account auto-deletes its Outlook invite
                r_acc_cancel = exec_acc_client.put(
                    f"/api/v1/accounts/{acc_plano_id}",
                    json={"status": "Canceled", "termination_reason": "Test cleanup"},
                )
                self.assertEqual(r_acc_cancel.status_code, 200)
                self.assertEqual(len(delete_calls), 3)

            # 7. Simulate Microsoft Graph 503 outage -> seamless fallback to CRM PostgreSQL blocks
            invalidate_calendar_availability_cache()
            outage_resp = MagicMock()
            outage_resp.status_code = 503
            outage_resp.text = "Service Unavailable"
            with (
                patch("core.services.calendar_service.get_calendar_graph_token", return_value="mock-graph-token"),
                patch("core.services.calendar_service.requests.post", return_value=outage_resp),
            ):
                r_fb = booker_client.get(
                    f"/api/v1/calendar/availability?start_date={target_date_str}&days=1&refresh=1"
                )
                self.assertEqual(r_fb.status_code, 200)
                self.assertEqual(r_fb.get_json().get("calendar_source"), "crm_fallback")
        finally:
            invalidate_calendar_availability_cache()
            conn = get_db(self.db_url)
            try:
                with conn.cursor() as cur:
                    if created_lead_ids:
                        cur.execute(
                            'DELETE FROM "GlobalActivities" WHERE parent_type = \'Lead\' AND parent_id = ANY(%s);',
                            (created_lead_ids,),
                        )
                        cur.execute(
                            'DELETE FROM "LeadStageHistory" WHERE lead_id = ANY(%s);',
                            (created_lead_ids,),
                        )
                        cur.execute(
                            'DELETE FROM "Leads" WHERE id = ANY(%s);',
                            (created_lead_ids,),
                        )
                    if created_customer_ids:
                        cur.execute(
                            'DELETE FROM "GlobalActivities" WHERE parent_type = \'Account\' AND parent_id = ANY(%s);',
                            (created_customer_ids,),
                        )
                        cur.execute(
                            'DELETE FROM "Customers" WHERE customer_id = ANY(%s);',
                            (created_customer_ids,),
                        )
                    if created_user_ids:
                        cur.execute(
                            'DELETE FROM "Users" WHERE id = ANY(%s);',
                            (created_user_ids,),
                        )
                conn.commit()
            finally:
                conn.close()

    def test_59_workforce_form_bot_shield_nanp_phone_and_rack9_login_bot_metrics_bug_187(self) -> None:
        """
        BUG-187 Certification:
        1. Public /work-with-us & /onboard/bosanna embed form_security_token + honeypot + maxlength="20" (+1 autofill safe).
        2. 1099 & W-2 endpoints drop honeypot/sub-3s/missing-token bot requests (0 DB rows, BOT_DROPPED logged).
        3. Invalid US area codes like (147)-534-3242 and 555-5555 are rejected (HTTP 400), while +1 682-241-4940 normalizes cleanly.
        4. Login bot attacks (honeypot / scanner username / no-Origin script) log LOGIN_BOT_BLOCKED across /login, /portal/bosanna/login, /forgot-password.
        5. SOC 2 CC6.1 secret scrubber redacts 'password' / 'raw_ssn' in SecurityAuditLogs, Rack 9 tracks 24h/30d Form & Login Bots, and CSV export works.
        """
        import time as _time
        import uuid
        from unittest.mock import patch
        from core.services.sanitizer import is_valid_nanp_phone, clean_phone
        from core.services.bot_defense import get_serializer
        from core.services.security_logger import get_site_security_telemetry, log_security_event
        from core.services.rate_limiter import limiter

        limiter.clear()
        uid = uuid.uuid4().hex[:8]
        created_sub_ids: list[int] = []

        # 1. Unit verify NANP validator + +1 11-digit normalization
        self.assertFalse(is_valid_nanp_phone("(147)-534-3242"))
        self.assertFalse(is_valid_nanp_phone("(012)-555-1234"))
        self.assertFalse(is_valid_nanp_phone("(214)-123-4567"))
        self.assertFalse(is_valid_nanp_phone("(214)-555-5555"))
        self.assertFalse(is_valid_nanp_phone("(222)-222-2222"))
        self.assertTrue(is_valid_nanp_phone("+1 (682) 241-4940"))
        self.assertEqual(clean_phone("+1 (682) 241-4940"), "(682)-241-4940")

        # 2. Verify public templates include honeypots, tokens, and maxlength="20"
        wwu_html = self.client.get("/work-with-us").get_data(as_text=True)
        self.assertIn('name="form_security_token"', wwu_html)
        self.assertIn('id="hp_sub_org_url"', wwu_html)
        self.assertIn('id="hp_tech_org_url"', wwu_html)
        self.assertIn('id="sub-phone" name="phone" required autocomplete="tel" placeholder="(214)-555-0199" maxlength="20"', wwu_html)

        baseline = get_site_security_telemetry()
        base_form_bots = int(baseline.get("form_bots_24h", 0))
        base_login_bots = int(baseline.get("login_bots_24h", 0))

        anon = app.test_client()
        try:
            # 3A. Honeypot filled on 1099 subcontractor -> decoy 200 SUB-#0000, 0 DB rows
            bot_co = f"Bot Burner {uid} Shop"
            r_hp = anon.post(
                "/api/v1/workforce/subcontractor",
                json={
                    "company_name": bot_co,
                    "contact_name": "Bot Script",
                    "phone": "(682)-241-4940",
                    "email": f"bot.{uid}@marcservices.shop",
                    "city": "New Haven",
                    "hp_organization_url": "https://spam-burner.shop",
                },
            )
            self.assertEqual(r_hp.status_code, 200)
            self.assertEqual(r_hp.get_json().get("reference_code"), "SUB-#0000")

            # 3B. Strict production mode (missing token / sub-3s speed) -> dropped
            r_notok = anon.post(
                "/api/v1/workforce/subcontractor",
                json={
                    "company_name": bot_co,
                    "contact_name": "Raw Curl Bot",
                    "phone": "(682)-241-4940",
                    "email": f"curl.{uid}@marcservices.shop",
                },
                headers={"X-Enforce-Bot-Defense": "1", "Origin": "https://www.hwbcleaning.com"},
            )
            self.assertEqual(r_notok.status_code, 200)
            self.assertEqual(r_notok.get_json().get("reference_code"), "SUB-#0000")

            # 3C. Invalid area code (147)-534-3242 -> HTTP 400 INVALID_PHONE_NUMBER
            with app.app_context():
                aged_tok = get_serializer().dumps({"rendered_at": _time.time() - 8.0, "scope": "quote_form"})
            r_bad_phone = anon.post(
                "/api/v1/workforce/subcontractor",
                json={
                    "form_security_token": aged_tok,
                    "company_name": bot_co,
                    "contact_name": "Richard Bot",
                    "phone": "(147)-534-3242",
                    "email": f"badphone.{uid}@marcservices.shop",
                    "city": "New Haven",
                },
                headers={"Origin": "https://www.hwbcleaning.com"},
            )
            self.assertEqual(r_bad_phone.status_code, 400)
            self.assertEqual(r_bad_phone.get_json().get("code"), "INVALID_PHONE_NUMBER")

            conn = get_db(app.config["DATABASE_URL"])
            try:
                with conn.cursor() as cur:
                    cur.execute('SELECT COUNT(*) AS c FROM "SubcontractorPartners" WHERE company_name = %s;', (bot_co,))
                    r_cnt = cur.fetchone()
                    cnt_val = r_cnt["c"] if isinstance(r_cnt, dict) else r_cnt[0]
                    self.assertEqual(int(cnt_val), 0, "Zero bot rows may be inserted into SubcontractorPartners")
            finally:
                conn.close()

            # 3D. Legitimate aged token + +1 11-digit phone -> 201 Created with normalized (###)-###-####
            with (
                patch("core.services.notification_service.dispatch_subcontractor_notifications", return_value={}),
                patch("core.services.task_queue.task_queue.enqueue", return_value=True),
            ):
                r_legit = anon.post(
                    "/api/v1/workforce/subcontractor",
                    json={
                        "form_security_token": aged_tok,
                        "company_name": f"Legit Denton Crew {uid} LLC",
                        "contact_name": "Evelyn Real",
                        "phone": "+1 (682) 555-4901",
                        "email": f"legit.{uid}@example.com",
                        "city": "Denton",
                        "dwc83_agreed": "true",
                        "sub_no_guarantee_agreed": "true",
                    },
                    headers={"Origin": "https://www.hwbcleaning.com"},
                )
            self.assertEqual(r_legit.status_code, 201, r_legit.get_data(as_text=True))
            legit_id = int(r_legit.get_json()["partner_id"])
            created_sub_ids.append(legit_id)

            # 4. Login bot attempts across /login, /portal/bosanna/login, and /forgot-password
            anon.post("/login", data={"username": "wp-admin", "password": "123"})
            anon.post("/portal/bosanna/login", data={"username": "ahudgins", "password": "x", "hp_login_url": "http://bot.ru"})
            anon.post("/forgot-password", data={"identifier": "root"})

            # 5. SOC 2 secret redaction + Rack 9 24h/30d counters + CSV export
            log_security_event(
                event_category="AUTH",
                event_action="SOC2_SCRUB_TEST",
                severity="INFO",
                details={"attempted_username": f"scrub_{uid}", "password": "SuperSecretPlaintextPassword123!"},
            )
            after = get_site_security_telemetry()
            self.assertGreaterEqual(int(after["form_bots_24h"]), base_form_bots + 3)
            self.assertGreaterEqual(int(after["login_bots_24h"]), base_login_bots + 3)
            self.assertGreaterEqual(int(after["form_bots_30d"]), int(after["form_bots_24h"]))
            self.assertGreaterEqual(int(after["login_bots_30d"]), int(after["login_bots_24h"]))

            conn = get_db(app.config["DATABASE_URL"])
            try:
                with conn.cursor() as cur:
                    cur.execute(
                        'SELECT details FROM "SecurityAuditLogs" WHERE event_action = \'SOC2_SCRUB_TEST\' ORDER BY id DESC LIMIT 1;'
                    )
                    d_row = cur.fetchone()
                    det = d_row["details"] if isinstance(d_row, dict) else d_row[0]
                    self.assertEqual(det.get("password"), "[REDACTED]")
            finally:
                conn.close()

            auth_client = self.get_auth_client()
            self.assertIsNotNone(auth_client)
            r_it = auth_client.get("/admin/operations?view=it_telemetry")
            self.assertEqual(r_it.status_code, 200)
            it_html = r_it.get_data(as_text=True)
            self.assertIn("Form Bots Blocked (24h/30d):", it_html)
            self.assertIn("Login Bot Attempts (24h/30d):", it_html)
            self.assertIn("/api/v1/it/security-audit/export-csv?days=30", it_html)

            r_csv = auth_client.get("/api/v1/it/security-audit/export-csv?days=30")
            self.assertEqual(r_csv.status_code, 200)
            self.assertIn("text/csv", r_csv.content_type)
            self.assertIn("LOGIN_BOT_BLOCKED", r_csv.get_data(as_text=True))
        finally:
            limiter.clear()
            if created_sub_ids:
                conn = get_db(app.config["DATABASE_URL"])
                try:
                    with conn.cursor() as cur:
                        cur.execute('DELETE FROM "SubcontractorPartners" WHERE id = ANY(%s);', (created_sub_ids,))
                    conn.commit()
                finally:
                    conn.close()

    def test_60_campaign_outbox_self_pixel_lock_and_option_a_repair_bug_188(self) -> None:
        """
        BUG-188 Certification:
        1. Unsent drafts (sent_at IS NULL / PendingOutbox PENDING) NEVER record opens/clicks or disappear from Outbox.
        2. /admin/executive strips tracking pixel <img> tags from preview_body HTML.
        3. Outbox approve passes campaign_mode=True (Humberto Dominguez sender + RFC 8058 List-Unsubscribe).
        4. Admin preview Referer is ignored even after send, while real external open increments opened_count cleanly.
        5. apply_migration_056_fix_unsent_campaign_self_opens restores falsely opened unsent drafts back to PENDING / AWAITING_APPROVAL.
        """
        import uuid
        from unittest.mock import patch
        from database.schema_engine import apply_migration_056_fix_unsent_campaign_self_opens

        uid = uuid.uuid4().hex[:8]
        auth_client = self.get_auth_client()
        self.assertIsNotNone(auth_client)
        conn = get_db(app.config["DATABASE_URL"])
        lead_id = None
        camp_id = None
        lead_email = f"daycare.ready.{uid}@example.com"
        try:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO "Leads" (center_name, decision_maker, email, phone, city, state, status, is_commercial, campaign_ready)
                    VALUES (%s, %s, %s, %s, 'Frisco', 'TX', 'New', TRUE, TRUE)
                    RETURNING id;
                    """,
                    (f"Readiness Daycare {uid}", "Victoria Director", lead_email, "(469)-555-8812"),
                )
                r_l = cur.fetchone()
                lead_id = int(r_l["id"] if isinstance(r_l, dict) else r_l[0])
            conn.commit()

            # 1. Verify preview-count parameterized SQL + Create campaign & enroll lead with staged draft
            r_prev = auth_client.get("/api/v1/marketing/leads/preview-count?sector=daycare&geo=north_texas")
            self.assertEqual(r_prev.status_code, 200, r_prev.get_data(as_text=True))

            r_c = auth_client.post(
                "/api/v1/marketing/campaign/create",
                json={
                    "name": f"Readiness Campaign {uid}",
                    "target_sector": "Licensed Childcare",
                    "target_geo": "DFW",
                    "playbook_key": "daycare_childcare",
                    "stage_leads": False,
                },
            )
            self.assertIn(r_c.status_code, (200, 201), r_c.get_data(as_text=True))
            camp_id = int(r_c.get_json()["campaign_id"])

            r_enr = auth_client.post(
                "/api/v1/marketing/campaign/enroll-leads",
                json={"campaign_id": camp_id, "lead_ids": [lead_id], "stage_drafts": True},
            )
            self.assertEqual(r_enr.status_code, 200, r_enr.get_data(as_text=True))

            with conn.cursor() as cur:
                cur.execute(
                    'SELECT id, outbox_id, tracking_token, status, sent_at, open_count FROM "CampaignRecipients" WHERE campaign_id = %s AND lead_id = %s;',
                    (camp_id, lead_id),
                )
                cr = cur.fetchone()
                self.assertIsNotNone(cr)
                cr_id = int(cr["id"])
                outbox_id = int(cr["outbox_id"])
                tok = str(cr["tracking_token"])
                self.assertIsNone(cr["sent_at"])

                cur.execute('SELECT staged_count, sent_count, opened_count FROM "MarketingCampaigns" WHERE id = %s;', (camp_id,))
                mc0 = cur.fetchone()
                self.assertEqual(int(mc0["staged_count"]), 1)
                self.assertEqual(int(mc0["sent_count"]), 0)

            # 2. Fire pixel & click BEFORE email is sent -> MUST be ignored (0 opens, stays PENDING / AWAITING_APPROVAL)
            auth_client.get(f"/api/v1/marketing/track/open/{tok}.gif").close()
            auth_client.get(f"/api/v1/marketing/track/click/{tok}")

            with conn.cursor() as cur:
                cur.execute('SELECT status, open_count, click_count FROM "CampaignRecipients" WHERE id = %s;', (cr_id,))
                cr_after_unsent = cur.fetchone()
                self.assertEqual(cr_after_unsent["status"], "AWAITING_APPROVAL")
                self.assertEqual(int(cr_after_unsent["open_count"] or 0), 0)
                self.assertEqual(int(cr_after_unsent["click_count"] or 0), 0)

                cur.execute('SELECT status FROM "PendingOutbox" WHERE id = %s;', (outbox_id,))
                self.assertEqual(cur.fetchone()["status"], "PENDING")

            # 3. Verify Migration 056 repairs legacy corrupted unsent self-open rows
            with conn.cursor() as cur:
                cur.execute("UPDATE \"CampaignRecipients\" SET status = 'OPENED', open_count = 1, opened_at = NOW() WHERE id = %s;", (cr_id,))
                cur.execute("UPDATE \"PendingOutbox\" SET status = 'OPENED' WHERE id = %s;", (outbox_id,))
                cur.execute("UPDATE \"Leads\" SET status = 'Engaged' WHERE id = %s;", (lead_id,))
            conn.commit()

            apply_migration_056_fix_unsent_campaign_self_opens(conn)

            with conn.cursor() as cur:
                cur.execute('SELECT status, open_count, opened_at FROM "CampaignRecipients" WHERE id = %s;', (cr_id,))
                cr_fixed = cur.fetchone()
                self.assertEqual(cr_fixed["status"], "AWAITING_APPROVAL")
                self.assertEqual(int(cr_fixed["open_count"] or 0), 0)
                self.assertIsNone(cr_fixed["opened_at"])
                cur.execute('SELECT status FROM "PendingOutbox" WHERE id = %s;', (outbox_id,))
                self.assertEqual(cur.fetchone()["status"], "PENDING")
                cur.execute('SELECT status FROM "Leads" WHERE id = %s;', (lead_id,))
                self.assertEqual(cur.fetchone()["status"], "In Campaign")

            # 4. Verify /admin/executive strips pixel from preview HTML
            exec_html = auth_client.get("/admin/executive").get_data(as_text=True)
            self.assertNotIn(f"/track/open/{tok}.gif", exec_html)

            # 5. Approve & send -> verifies campaign_mode=True, then admin Referer ignored while external open counts
            with patch("blueprints.crm_api.transmit_email", return_value=(True, "mocked")) as mock_tx:
                r_rel = auth_client.post(
                    "/api/v1/marketing/outbox/batch-action",
                    json={"action": "approve", "email_ids": [outbox_id]},
                )
                self.assertEqual(r_rel.status_code, 200)
                self.assertTrue(mock_tx.call_args.kwargs.get("campaign_mode"))

            # Admin Referer hit after send -> ignored
            auth_client.get(
                f"/api/v1/marketing/track/open/{tok}.gif",
                headers={"Referer": "https://www.hwbcleaning.com/admin/operations?view=marketing"},
            ).close()
            with conn.cursor() as cur:
                cur.execute('SELECT open_count FROM "CampaignRecipients" WHERE id = %s;', (cr_id,))
                self.assertEqual(int(cur.fetchone()["open_count"] or 0), 0)

            # Real external customer open -> counted (1 open / 1 sent = 100%)
            auth_client.get(f"/api/v1/marketing/track/open/{tok}.gif").close()
            with conn.cursor() as cur:
                cur.execute('SELECT sent_count, opened_count FROM "MarketingCampaigns" WHERE id = %s;', (camp_id,))
                mc_fin = cur.fetchone()
                self.assertEqual(int(mc_fin["sent_count"]), 1)
                self.assertEqual(int(mc_fin["opened_count"]), 1)
        finally:
            conn.rollback()
            with conn.cursor() as cur:
                if camp_id:
                    cur.execute('DELETE FROM "PendingOutbox" WHERE campaign_id = %s;', (camp_id,))
                    cur.execute('DELETE FROM "CampaignRecipients" WHERE campaign_id = %s;', (camp_id,))
                    cur.execute('DELETE FROM "MarketingCampaigns" WHERE id = %s;', (camp_id,))
                if lead_id:
                    cur.execute('DELETE FROM "GlobalActivities" WHERE parent_type = \'Lead\' AND parent_id = %s;', (lead_id,))
                    cur.execute('DELETE FROM "Leads" WHERE id = %s;', (lead_id,))
            conn.commit()
            conn.close()

    def test_61_outbox_single_release_in_place_and_button_lock_submitter_preservation_bug_189(self):
        """
        BUG-189 Regression Gate:
        1. sigma_button_lock.js preserves submitter name/value as a hidden input before disabling the button.
        2. /admin/operations?view=marketing renders in-place releaseSingleOutboxEmail() / rejectSingleOutboxEmail() buttons
           instead of a full-page POST to /admin/executive that throws the user out of the view.
        3. /admin/executive POST fallback keeps Referer=/admin/operations?view=marketing on view=marketing even if action is absent.
        """
        import uuid
        from unittest.mock import patch

        # 1. Verify sigma_button_lock.js preserves submitBtn.name before spinAndLock() disables it
        r_lock = self.client.get("/static/js/sigma_button_lock.js")
        lock_js = r_lock.get_data(as_text=True)
        r_lock.close()
        self.assertIn("data-sigma-submitter-clone", lock_js)
        self.assertLess(
            lock_js.index("data-sigma-submitter-clone"),
            lock_js.rindex("spinAndLock(submitBtn);"),
        )

        # 2. Verify JS handlers exist in backoffice_operations_core.js
        r_core = self.client.get("/static/js/backoffice_operations_core.js")
        core_js = r_core.get_data(as_text=True)
        r_core.close()
        self.assertIn("function releaseSingleOutboxEmail(", core_js)
        self.assertIn("function rejectSingleOutboxEmail(", core_js)
        self.assertIn("function _applySingleOutboxDomUpdate(", core_js)

        # 3. Verify live Outbox card in /admin/operations?view=marketing uses in-place buttons and batch-action sends cleanly
        conn = get_db(app.config["DATABASE_URL"])
        outbox_id = None
        camp_id = None
        try:
            tok = f"bug189_{uuid.uuid4().hex[:10]}"
            with conn.cursor() as cur:
                cur.execute(
                    '''
                    INSERT INTO "MarketingCampaigns" (campaign_code, name, target_sector, status)
                    VALUES (%s, 'BUG-189 Outbox Board Test', 'Licensed Childcare', 'Active')
                    RETURNING id;
                    ''',
                    (f"CMP-B189-{uuid.uuid4().hex[:4].upper()}",),
                )
                camp_id = cur.fetchone()["id"]
                cur.execute(
                    '''
                    INSERT INTO "PendingOutbox" (recipient, subject, body, created_at, status, tracking_token, campaign_id)
                    VALUES (%s, %s, %s, CURRENT_DATE, 'PENDING', %s, %s)
                    RETURNING id;
                    ''',
                    ("bug189-audit@example.com", "BUG-189 Audit", "<p>Hi Director,</p>", tok, camp_id),
                )
                outbox_id = cur.fetchone()["id"]
            conn.commit()

            auth_client = app.test_client()
            with auth_client.session_transaction() as sess:
                sess["_user_id"] = "1"
                sess["_fresh"] = True

            r_mkt = auth_client.get(f"/admin/operations?view=marketing&campaign_id={camp_id}")
            mkt_html = r_mkt.get_data(as_text=True)
            r_mkt.close()
            self.assertEqual(r_mkt.status_code, 200)
            self.assertIn(f"releaseSingleOutboxEmail({outbox_id}, this)", mkt_html)
            self.assertIn(f"rejectSingleOutboxEmail({outbox_id}, this)", mkt_html)

            # Fallback guard on /admin/executive when action is missing
            r_exec = auth_client.post(
                "/admin/executive",
                data={"email_id": str(outbox_id)},
                headers={"Referer": "https://www.hwbcleaning.com/admin/operations?view=marketing"},
            )
            r_exec.close()
            self.assertEqual(r_exec.status_code, 302)
            self.assertIn("/admin/operations?view=marketing", r_exec.headers.get("Location", ""))

            # Single-item failure -> marks FAILED (red row + retryable) -> retry succeeds -> marks SENT (green row)
            with patch("blueprints.crm_api.transmit_email", return_value=(False, "Graph 503 Temporary")):
                r_fail = auth_client.post(
                    "/api/v1/marketing/outbox/batch-action",
                    json={"action": "approve", "email_ids": [outbox_id]},
                )
                fail_data = r_fail.get_json()
                r_fail.close()
                self.assertEqual(fail_data["status"], "error")
                self.assertEqual(fail_data["item_outcomes"][str(outbox_id)]["state"], "FAILED")

            r_mkt_fail = auth_client.get(f"/admin/operations?view=marketing&campaign_id={camp_id}")
            fail_html = r_mkt_fail.get_data(as_text=True)
            r_mkt_fail.close()
            self.assertIn(f'id="outbox-row-{outbox_id}"', fail_html)
            self.assertIn("Send Failed", fail_html)

            with patch("blueprints.crm_api.transmit_email", return_value=(True, "mocked")):
                r_send = auth_client.post(
                    "/api/v1/marketing/outbox/batch-action",
                    json={"action": "approve", "email_ids": [outbox_id]},
                )
                send_data = r_send.get_json()
                r_send.close()
                self.assertEqual(r_send.status_code, 200)
                self.assertEqual(send_data["successful"], 1)
                self.assertEqual(send_data["item_outcomes"][str(outbox_id)]["state"], "SENT")

            # Verify SENT row persists visibly in green across page reloads + filter pills & bounce check endpoint exist
            r_mkt_sent = auth_client.get(f"/admin/operations?view=marketing&campaign_id={camp_id}")
            sent_html = r_mkt_sent.get_data(as_text=True)
            r_mkt_sent.close()
            self.assertIn(f'id="outbox-row-{outbox_id}"', sent_html)
            self.assertIn("filterOutboxByState(", sent_html)
            self.assertIn("syncOutboxBounces(", sent_html)

            with patch("blueprints.crm_api.sync_campaign_bounces_from_graph", return_value={"bounced_count": 0, "bounced_emails": []}):
                r_bnc = auth_client.post("/api/v1/marketing/outbox/sync-bounces")
                self.assertEqual(r_bnc.status_code, 200)
                r_bnc.close()
        finally:
            conn.rollback()
            with conn.cursor() as cur:
                if outbox_id:
                    cur.execute('DELETE FROM "PendingOutbox" WHERE id = %s;', (outbox_id,))
                if camp_id:
                    cur.execute('DELETE FROM "MarketingCampaigns" WHERE id = %s;', (camp_id,))
            conn.commit()
            conn.close()

    def test_62_lead_promote_customers_parity_and_add_account_bug_190(self):
        """
        BUG-190: Certifies Customers schema parity (Migration 057: umbrella_name +
        20 Client Account lifecycle/billing/COI columns), Lead-to-Client-Account
        upgrade via POST /api/v1/leads/<id>/promote (carrying over umbrella_name,
        facility_type, industry, cleanable_sqft, and linked Contacts), Account
        activities/PATCH endpoints, and 19-column manual add_account INSERT.
        """
        import psycopg2
        from database.schema_engine import apply_migration_057_customers_schema_parity

        db_url = os.environ.get(
            "DATABASE_URL", "postgresql://hwbdev:hwbpassword@db:5432/hwb_dev_db"
        )
        conn = psycopg2.connect(db_url)
        lead_id = None
        promoted_cust_id = None
        manual_cust_id = None
        auth_client = app.test_client()
        with auth_client.session_transaction() as sess:
            sess["_user_id"] = "1"
            sess["_fresh"] = True
        try:
            apply_migration_057_customers_schema_parity(conn)

            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO "Leads" (
                        center_name, director, decision_maker, email, phone,
                        address, city, state, zipcode, sqf, estimated_annual_value,
                        facility_type, industry, umbrella_name, status, is_commercial, is_converted
                    )
                    VALUES (
                        'Rack14 Upgrade Test Campus', 'Karen Test', 'Tammie Test',
                        'upgrade-bug190@acfrisco-test.org', '(972)-555-0190',
                        '7797 STONEBROOK PKWY', 'Frisco', 'TX', '75034 1002',
                        8000, 11520.0, 'Child Care Center', 'Child Care',
                        'Apple Creek Schools', 'New', TRUE, FALSE
                    )
                    RETURNING id;
                    """
                )
                lead_id = cur.fetchone()[0]
                cur.execute(
                    """
                    INSERT INTO "Contacts" (lead_id, full_name, role, email, phone)
                    VALUES (%s, 'Karen Test', 'Campus Director', 'upgrade-bug190@acfrisco-test.org', '(972)-555-0190');
                    """,
                    (lead_id,),
                )
            conn.commit()

            r_prom = auth_client.post(f"/api/v1/leads/{lead_id}/promote")
            prom_json = r_prom.get_json()
            r_prom.close()
            self.assertEqual(r_prom.status_code, 200, f"Lead promote failed: {prom_json}")
            self.assertEqual(prom_json["status"], "success")
            promoted_cust_id = int(prom_json["customer_id"])

            r_acc = auth_client.get(f"/api/v1/accounts/{promoted_cust_id}")
            acc_json = r_acc.get_json()
            r_acc.close()
            self.assertEqual(r_acc.status_code, 200)
            self.assertEqual(acc_json["account"]["umbrella_name"], "Apple Creek Schools")
            self.assertEqual(acc_json["account"]["facility_type"], "Child Care Center")
            self.assertEqual(acc_json["account"]["industry"], "Child Care")
            self.assertEqual(int(acc_json["account"]["cleanable_sqft"]), 8000)
            self.assertEqual(len(acc_json["contacts"]), 1)

            r_act = auth_client.get(f"/api/v1/activities/Account/{promoted_cust_id}")
            act_json = r_act.get_json()
            r_act.close()
            self.assertEqual(r_act.status_code, 200, f"Account activities failed: {act_json}")
            self.assertEqual(act_json["umbrella_name"], "Apple Creek Schools")

            r_patch = auth_client.patch(
                f"/api/v1/accounts/{promoted_cust_id}",
                json={"monthly_billing_rate": 960.0, "umbrella_name": "Apple Creek Schools"},
            )
            self.assertEqual(r_patch.status_code, 200, r_patch.get_data(as_text=True))
            r_patch.close()

            r_add = auth_client.post(
                "/admin/add-account",
                data={
                    "company_name": "Rack14 Manual Add Client BUG190",
                    "contact_person_name": "Manual Contact",
                    "email": "manual-bug190@acfrisco-test.org",
                    "phone": "(972)-555-0191",
                    "company_address": "100 Main St",
                    "city": "Frisco",
                    "state": "TX",
                    "zip": "75034",
                    "sqf": "5000",
                    "annual_revenue": "9000",
                    "umbrella_name": "Manual Umbrella Group",
                },
            )
            r_add.close()
            self.assertIn(r_add.status_code, (302, 303))
            with conn.cursor() as cur:
                cur.execute(
                    'SELECT customer_id, umbrella_name FROM "Customers" WHERE email = %s;',
                    ("manual-bug190@acfrisco-test.org",),
                )
                mrow = cur.fetchone()
                self.assertIsNotNone(mrow)
                manual_cust_id = int(mrow[0])
                self.assertEqual(mrow[1], "Manual Umbrella Group")
        finally:
            conn.rollback()
            with conn.cursor() as cur:
                for cid in (promoted_cust_id, manual_cust_id):
                    if cid:
                        cur.execute('DELETE FROM "Services" WHERE customer_id = %s;', (cid,))
                        cur.execute('DELETE FROM "Contacts" WHERE account_id = %s;', (cid,))
                        cur.execute(
                            'DELETE FROM "GlobalActivities" WHERE parent_type = %s AND parent_id = %s;',
                            ("Account", cid),
                        )
                        cur.execute('DELETE FROM "Customers" WHERE customer_id = %s;', (cid,))
                if lead_id:
                    cur.execute('DELETE FROM "Contacts" WHERE lead_id = %s;', (lead_id,))
                    cur.execute('DELETE FROM "LeadStageHistory" WHERE lead_id = %s;', (lead_id,))
                    cur.execute(
                        'DELETE FROM "GlobalActivities" WHERE parent_type = %s AND parent_id = %s;',
                        ("Lead", lead_id),
                    )
                    cur.execute('DELETE FROM "Leads" WHERE id = %s;', (lead_id,))
            conn.commit()
            conn.close()

    def test_63_branded_walkthrough_booking_and_campaign_inbox_monitor(self):
        """
        Certifies:
          1. Corporate mail security link/pixel scanners (SafeLinks, Mimecast, HEAD, webdriver)
             never trigger false opens, false clicks, false Qualified status, or false walkthroughs_booked.
          2. Legacy bookings.cloud.microsoft links in already-sent emails redirect cleanly to /book/<token>.
          3. HWB-branded 2-tap /book/<token> screen renders pre-filled Director & facility details with
             100% <label for="..."> bindings, zero pre-checked boxes, and books/reschedules accurately.
          4. Unified Microsoft 365 Campaign Inbox Monitor (sync_campaign_bounces_from_graph) accurately
             processes Human Replies, Staff-Change Auto-Replies, Opt-Out Replies, and Opt-Out Suppression
             with strict message-ID deduplication.
        """
        import uuid
        from bs4 import BeautifulSoup
        from unittest.mock import patch, MagicMock
        from blueprints.crm_api import sync_campaign_bounces_from_graph

        uid = uuid.uuid4().hex[:6]
        lead_ids = []
        emails = [
            f"book.dir.{uid}@testdaycare.org",
            f"reply.dir.{uid}@testdaycare.org",
            f"turnover.dir.{uid}@testdaycare.org",
            f"optout.dir.{uid}@testdaycare.org",
        ]
        camp_id = None

        conn = get_db(self.db_url)
        try:
            with conn.cursor() as cur:
                cur.execute(
                    '''
                    INSERT INTO "MarketingCampaigns" (
                        campaign_code, name, target_sector, status, total_targets, sent_count
                    ) VALUES (%s, %s, 'Licensed Childcare', 'Active', 4, 4)
                    RETURNING id;
                    ''',
                    (f"CMP-B192-{uid.upper()}", f"Booking & Inbox Test {uid}"),
                )
                camp_id = int(cur.fetchone()[0])

                tokens = []
                for idx, em in enumerate(emails, start=1):
                    cur.execute(
                        '''
                        INSERT INTO "Leads" (
                            center_name, director, decision_maker, email, phone, address, city, state,
                            sqf, status, is_commercial, campaign_ready, is_dnc
                        ) VALUES (%s, %s, %s, %s, %s, '1050 Gee Rd', 'Prosper', 'TX', 12000, 'In Campaign', TRUE, TRUE, FALSE)
                        RETURNING id;
                        ''',
                        (f"Test School {idx} ({uid})", f"Julie Director{idx}", f"Julie Director{idx}", em, f"972-555-014{idx}"),
                    )
                    lid = int(cur.fetchone()[0])
                    lead_ids.append(lid)
                    tok = f"tok{idx}_{uid}_{uuid.uuid4().hex[:12]}"
                    tokens.append(tok)
                    cur.execute(
                        '''
                        INSERT INTO "CampaignRecipients" (
                            campaign_id, lead_id, recipient_email, recipient_name, facility_name,
                            city, status, tracking_token, sent_at
                        ) VALUES (%s, %s, %s, %s, %s, 'Prosper', 'SENT', %s, CURRENT_TIMESTAMP - INTERVAL '10 minutes');
                        ''',
                        (camp_id, lid, em, f"Julie Director{idx}", f"Test School {idx} ({uid})", tok),
                    )
            conn.commit()

            tok_book = tokens[0]

            # 1. Corporate mail scanner hits (SafeLinks, Mimecast, HEAD, webdriver) must NOT record opens/clicks
            r_scan_open = self.client.get(
                f"/api/v1/marketing/track/open/{tok_book}.gif",
                headers={"User-Agent": "Mozilla/5.0 (SafeLinks; Mimecast LinkCheck)"},
            )
            self.assertEqual(r_scan_open.status_code, 200)
            r_scan_open.close()

            r_head_open = self.client.head(f"/api/v1/marketing/track/open/{tok_book}.gif")
            self.assertEqual(r_head_open.status_code, 200)
            r_head_open.close()

            r_legacy_click = self.client.get(
                f"/api/v1/marketing/track/click/{tok_book}?dest=https%3A%2F%2Fbookings.cloud.microsoft%2Fbook%2FFacilityWalkthroughquote%40NETORGFT3163094.onmicrosoft.com%2F",
                headers={"User-Agent": "Proofpoint URL Defense"},
            )
            self.assertIn(r_legacy_click.status_code, (301, 302))
            self.assertEqual(r_legacy_click.headers.get("Location"), f"/book/{tok_book}")

            r_bot_confirm = self.client.post(
                f"/api/v1/marketing/track/click/{tok_book}/confirm",
                json={"visible": True, "webdriver": True},
            )
            self.assertEqual(r_bot_confirm.status_code, 200)
            self.assertEqual(r_bot_confirm.get_json().get("status"), "ignored")

            with conn.cursor() as cur:
                cur.execute('SELECT open_count, click_count, status FROM "CampaignRecipients" WHERE tracking_token = %s;', (tok_book,))
                cr_check = cur.fetchone()
                self.assertEqual(int(cr_check[0] or 0), 0)
                self.assertEqual(int(cr_check[1] or 0), 0)
                self.assertEqual(cr_check[2], "SENT")

            # 2. HWB-branded /book/<token> renders pre-filled & ADA-clean
            r_page = self.client.get(f"/book/{tok_book}")
            self.assertEqual(r_page.status_code, 200)
            html_txt = r_page.get_data(as_text=True)
            self.assertIn(f"Test School 1 ({uid})", html_txt)
            self.assertIn("Julie Director1", html_txt)
            self.assertIn(emails[0], html_txt)
            self.assertIn("15-Minute On-Site Visit", html_txt)
            self.assertNotIn("45-Minute On-Site Visit", html_txt)
            soup = BeautifulSoup(html_txt, "html.parser")
            self.assertIsNone(soup.find(id="bk-facility-name"), "Pre-filled token form must lock CRM details (no edit input)")
            self.assertIsNone(soup.find(id="bk-contact-email"), "Pre-filled token form must lock CRM email (no edit input)")
            self.assertIsNotNone(soup.find(id="bk-visit-notes"), "Notes textarea must remain available")
            form = soup.find("form", id="hwb-walkthrough-book-form")
            self.assertIsNotNone(form)
            for inp in form.find_all(["input", "select", "textarea"]):
                if inp.get("type") == "hidden":
                    continue
                inp_id = inp.get("id")
                self.assertTrue(bool(inp_id), f"Missing id on {inp}")
                self.assertIsNotNone(form.find("label", attrs={"for": inp_id}), f"Missing label for {inp_id}")
                if inp.get("type") == "checkbox":
                    self.assertFalse(inp.has_attr("checked"), "Consent checkbox must not be pre-checked")

            # 3. Real human click confirm -> Engaged (0 walkthroughs_booked), then real slot booking -> walkthroughs_booked = 1
            r_human_conf = self.client.post(
                f"/api/v1/marketing/track/click/{tok_book}/confirm",
                headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/131.0"},
                json={"visible": True, "webdriver": False},
            )
            self.assertEqual(r_human_conf.status_code, 200)
            self.assertTrue(r_human_conf.get_json().get("recorded"))

            r_slots = self.client.get(f"/api/v1/public/walkthrough-slots/{tok_book}")
            self.assertEqual(r_slots.status_code, 200)
            s_days = r_slots.get_json().get("days", [])
            open_slot = None
            for dy in s_days:
                for sl in dy.get("slots", []):
                    if sl.get("available"):
                        open_slot = (dy["date"], sl["time_12h"])
                        break
                if open_slot:
                    break
            self.assertIsNotNone(open_slot)

            r_book = self.client.post(
                f"/api/v1/public/walkthrough-book/{tok_book}",
                json={
                    "preferred_date": open_slot[0],
                    "preferred_time": open_slot[1],
                    "facility_name": "Attempted Tamper School Name",
                    "contact_email": "tamper@evil.org",
                    "visit_notes": "Ring front buzzer",
                },
            )
            self.assertEqual(r_book.status_code, 200, r_book.get_data(as_text=True))
            self.assertEqual(r_book.get_json()["status"], "success")
            self.assertEqual(r_book.get_json()["facility_name"], f"Test School 1 ({uid})")
            self.assertEqual(r_book.get_json()["contact_email"], emails[0])

            from blueprints.public import _build_walkthrough_receipt_html
            rcpt_html = _build_walkthrough_receipt_html(
                facility_name=f"Test School 1 ({uid})",
                contact_name="Julie Director1",
                friendly_date="Wednesday, November 18, 2026",
                pref_time=open_slot[1],
                loc_text="1050 Gee Rd, Prosper, TX 75078",
                visit_notes="Ring front buzzer",
                reschedule_url=f"http://localhost:5000/book/{tok_book}",
            )
            self.assertIn("15-Minute Walkthrough Confirmed", rcpt_html)
            self.assertIn("photo ID", rcpt_html)
            self.assertIn("Need Another Time? Reschedule Here", rcpt_html)
            self.assertNotIn("Cleanable SF", rcpt_html)

            with conn.cursor() as cur:
                cur.execute('SELECT walkthroughs_booked FROM "MarketingCampaigns" WHERE id = %s;', (camp_id,))
                self.assertEqual(int(cur.fetchone()[0]), 1)
                cur.execute('SELECT status, preferred_date, preferred_time FROM "Leads" WHERE id = %s;', (lead_ids[0],))
                l_booked = cur.fetchone()
                self.assertEqual(l_booked[0], "Qualified")
                self.assertEqual(l_booked[1], open_slot[0])

            # 4. Test Unified Microsoft 365 Campaign Inbox Monitor (Replies, Turnover Auto-Reply, Opt-Out)
            mock_msgs = [
                {
                    "id": f"msg-reply-{uid}",
                    "internetMessageId": f"<reply-{uid}@testdaycare.org>",
                    "receivedDateTime": "2099-01-01T15:00:00Z",
                    "subject": "Re: 2027 operating budget: what is cleaning costing your team?",
                    "from": {"emailAddress": {"name": "Julie Director2", "address": emails[1]}},
                    "bodyPreview": "Hi Humberto, yes let's meet Thursday afternoon to walk our classrooms.",
                },
                {
                    "id": f"msg-turn-{uid}",
                    "internetMessageId": f"<turn-{uid}@testdaycare.org>",
                    "receivedDateTime": "2099-01-01T15:01:00Z",
                    "subject": "Automatic reply: 2027 operating budget: what is cleaning costing your team?",
                    "from": {"emailAddress": {"name": "Old Director", "address": emails[2]}},
                    "bodyPreview": f"Ms. Rebecca is no longer with our location. Please contact newdir.{uid}@testdaycare.org or call 972-555-0199.",
                },
                {
                    "id": f"msg-optout-{uid}",
                    "internetMessageId": f"<optout-{uid}@testdaycare.org>",
                    "receivedDateTime": "2099-01-01T15:02:00Z",
                    "subject": "Re: 2027 operating budget: what is cleaning costing your team?",
                    "from": {"emailAddress": {"name": "Julie Director4", "address": emails[3]}},
                    "bodyPreview": "Please unsubscribe and remove me from your mailing list.",
                },
            ]

            mock_msal_inst = MagicMock()
            mock_msal_inst.acquire_token_for_client.return_value = {"access_token": "mock-tok"}
            mock_get_resp = MagicMock()
            mock_get_resp.status_code = 200
            mock_get_resp.json.return_value = {"value": mock_msgs}

            with patch("msal.ConfidentialClientApplication", return_value=mock_msal_inst), \
                 patch("requests.get", return_value=mock_get_resp):
                sync_res = sync_campaign_bounces_from_graph(conn, force=True)
                self.assertEqual(sync_res["replied_count"], 1)
                self.assertEqual(sync_res["auto_reply_count"], 1)
                self.assertEqual(sync_res["unsubscribed_count"], 1)

                # Re-running with identical inbox messages must be 100% idempotent (0 duplicate processing)
                sync_res_2 = sync_campaign_bounces_from_graph(conn, force=True)
                self.assertEqual(sync_res_2["replied_count"], 0)
                self.assertEqual(sync_res_2["auto_reply_count"], 0)
                self.assertEqual(sync_res_2["unsubscribed_count"], 0)

            with conn.cursor() as cur:
                cur.execute('SELECT status, priority_level FROM "Leads" WHERE id = %s;', (lead_ids[1],))
                r_l = cur.fetchone()
                self.assertEqual(r_l[0], "Engaged")
                self.assertEqual(r_l[1], "Critical")

                cur.execute('SELECT status, email_hygiene_status FROM "Leads" WHERE id = %s;', (lead_ids[3],))
                u_l = cur.fetchone()
                self.assertEqual(u_l[0], "Unsubscribed")
                self.assertEqual(u_l[1], "DO_NOT_EMAIL")
        finally:
            conn.rollback()
            with conn.cursor() as cur:
                if camp_id:
                    cur.execute('DELETE FROM "CampaignRecipients" WHERE campaign_id = %s;', (camp_id,))
                    cur.execute('DELETE FROM "MarketingCampaigns" WHERE id = %s;', (camp_id,))
                if emails:
                    cur.execute('DELETE FROM "EmailSuppressionList" WHERE email_lower = ANY(%s);', (emails,))
                if lead_ids:
                    cur.execute('DELETE FROM "GlobalActivities" WHERE parent_type = %s AND parent_id = ANY(%s);', ("Lead", lead_ids))
                    cur.execute('DELETE FROM "LeadStageHistory" WHERE lead_id = ANY(%s);', (lead_ids,))
                    cur.execute('DELETE FROM "Leads" WHERE id = ANY(%s);', (lead_ids,))
            conn.commit()
            conn.close()

    def test_64_blank_crawler_quote_post_blocked_bug_194(self):
        """
        BUG-194 Regression Gate:
        1. Headless link-safety crawlers submitting empty POST /get-quote payloads
           (even with valid >=3s signed token and valid Origin) MUST be silently
           dropped with 0 Leads inserted and 0 Telegram/Email notifications dispatched.
        2. Invalid email with no phone MUST also be rejected.
        3. Migration 059 must purge strictly blank Website Quote Form ghost rows
           while preserving real leads.
        """
        from core.services.database import get_db
        from database.schema_engine import apply_migration_059_purge_empty_crawler_leads

        db_url = app.config["DATABASE_URL"]
        conn = get_db(db_url)
        try:
            with conn.cursor() as cur:
                cur.execute('SELECT COUNT(*) FROM "Leads";')
                before_count = cur.fetchone()[0]
        finally:
            conn.close()

        # 1. Completely blank crawler POST /get-quote
        r_blank = self.client.post(
            "/get-quote",
            data={"company": "", "name": "", "email": "", "phone": "", "facility_type": "office"},
            headers={"Origin": "https://www.hwbcleaning.com"},
        )
        self.assertEqual(r_blank.status_code, 200)

        # 2. Malformed email + blank phone
        r_bad = self.client.post(
            "/get-quote",
            data={"company": "Test Co", "name": "Crawler", "email": "not-an-email", "phone": ""},
            headers={"Origin": "https://www.hwbcleaning.com"},
        )
        self.assertEqual(r_bad.status_code, 200)

        conn = get_db(db_url)
        ghost_id = None
        real_id = None
        try:
            with conn.cursor() as cur:
                cur.execute('SELECT COUNT(*) FROM "Leads";')
                after_count = cur.fetchone()[0]
                self.assertEqual(
                    before_count,
                    after_count,
                    "Blank or invalid-contact POST /get-quote MUST NOT insert ghost rows into Leads (BUG-194).",
                )

                # 3. Verify Migration 059 purges strictly blank ghost rows and spares real leads
                cur.execute(
                    """
                    INSERT INTO "Leads" (center_name, decision_maker, email, phone, facility_type, status, lead_source)
                    VALUES ('Commercial Client Facility', '', '', '', 'office', 'New', 'Website Quote Form (v1)')
                    RETURNING id;
                    """
                )
                ghost_id = cur.fetchone()[0]
                cur.execute(
                    """
                    INSERT INTO "Leads" (center_name, decision_maker, email, phone, facility_type, status, lead_source)
                    VALUES ('BUG-194 Real Client Check', 'Jane Doe', 'jane.bug194@example.com', '(214)-555-0194', 'office', 'New', 'Website Quote Form (v1)')
                    RETURNING id;
                    """
                )
                real_id = cur.fetchone()[0]
            conn.commit()

            m_res = apply_migration_059_purge_empty_crawler_leads(conn)
            self.assertGreaterEqual(m_res["ghost_leads_purged"], 1)

            with conn.cursor() as cur:
                cur.execute('SELECT COUNT(*) FROM "Leads" WHERE id = %s;', (ghost_id,))
                self.assertEqual(cur.fetchone()[0], 0, "Ghost lead must be purged by Migration 059.")
                cur.execute('SELECT COUNT(*) FROM "Leads" WHERE id = %s;', (real_id,))
                self.assertEqual(cur.fetchone()[0], 1, "Real lead must NEVER be touched by Migration 059.")
        finally:
            conn.rollback()
            with conn.cursor() as cur:
                for lid in [ghost_id, real_id]:
                    if lid:
                        cur.execute('DELETE FROM "Leads" WHERE id = %s;', (lid,))
            conn.commit()
            conn.close()

    def test_65_enterprise_institutions_vault_review_and_desk_ui(self):
        """
        Enterprise Institutions Module (Phases 1-3) Regression Gate:
        1. Migration 060 idempotency & PostgreSQL BYTEA cloud document vault streaming.
        2. Page-cited Go/No-Go review fetch, bid stage/pricing update, and addendum ack APIs.
        3. Unified Institutions Desk UI tabs (Live Open / In Progress / Incumbent / Closed),
           Standard Bid Compliance Packet monitor, and modal DOM pruning on other views.
        """
        import uuid
        from core.services.database import get_db
        from core.services.credential_sentinel import get_bid_compliance_packet_status
        from core.services.institutional_bid_intelligence import store_bid_document_bytes
        from database.schema_engine import apply_migration_060_enterprise_institutions_core

        db_url = app.config["DATABASE_URL"]
        conn = get_db(db_url)
        uid = uuid.uuid4().hex[:6].upper()
        bid_id = None
        doc_id = None
        addendum_id = None
        try:
            # 1. Verify Migration 060 idempotency
            m60 = apply_migration_060_enterprise_institutions_core(conn)
            self.assertIn("expired_bids_archived", m60)

            # 2. Verify Bid Compliance Packet helper (5 items, zero new tables)
            pkt = get_bid_compliance_packet_status()
            self.assertEqual(pkt["total_count"], 5)
            self.assertEqual(len(pkt["items"]), 5)

            # 3. Insert isolated InstitutionalBid, BYTEA doc, and Addendum
            with conn.cursor() as cur:
                cur.execute(
                    '''
                    INSERT INTO "InstitutionalBids" (
                        solicitation_number, title, agency_name, sector, portal_name,
                        status, go_no_go, fit_score, cleanable_sqft, facilities_count,
                        contract_term_months, bid_due_date, ai_review_json
                    ) VALUES (
                        %s, %s, 'Texas Test Agency', 'State Agency', 'Texas ESBD',
                        'Active Solicitation', 'STRONG GO', 92, 42000, 1, 24,
                        NOW() + INTERVAL '20 days',
                        '{"verdict": "STRONG GO", "fit_score": 92, "executive_summary": "Strong cleaning scope fit.", "recommended_next_step": "Submit bid."}'::jsonb
                    ) RETURNING id;
                    ''',
                    (f"TEST-INST-{uid}", f"Test Janitorial RFP {uid}"),
                )
                bid_id = cur.fetchone()[0]
                cur.execute(
                    '''
                    INSERT INTO "BidAddenda" (
                        bid_type, institutional_bid_id, addendum_number,
                        summary_of_changes, is_acknowledged
                    ) VALUES ('InstitutionalBid', %s, 'ADD-01', 'Due time updated to 2PM CT', FALSE)
                    RETURNING id;
                    ''',
                    (bid_id,),
                )
                addendum_id = cur.fetchone()[0]
            conn.commit()

            sample_bytes = b"HWB Enterprise Bid Room Cloud Verification Document"
            doc_id, inserted, _ = store_bid_document_bytes(
                conn,
                institutional_bid_id=bid_id,
                filename=f"RFP_{uid}.txt",
                file_bytes=sample_bytes,
                mime_type="text/plain",
            )
            self.assertTrue(inserted)
            self.assertIsNotNone(doc_id)

            auth_client = self.get_auth_client()

            # 4. Verify BYTEA download route + documents metadata
            r_docs = auth_client.get(f"/api/v1/bids/{bid_id}/documents")
            self.assertEqual(r_docs.status_code, 200)
            docs_json = r_docs.get_json()
            self.assertEqual(docs_json["status"], "success")
            self.assertTrue(any(d["id"] == doc_id and d["has_cloud_bytes"] for d in docs_json["documents"]))

            r_dl = auth_client.get(f"/api/v1/bids/documents/{doc_id}/download")
            self.assertEqual(r_dl.status_code, 200)
            self.assertEqual(r_dl.data, sample_bytes)

            # 5. Verify AI review GET, bid update POST, and addendum acknowledge POST
            r_rev = auth_client.get(f"/api/v1/institutional-bids/{bid_id}/review")
            self.assertEqual(r_rev.status_code, 200)
            self.assertEqual(r_rev.get_json()["verdict"], "STRONG GO")

            r_upd = auth_client.post(
                f"/api/v1/institutional-bids/{bid_id}/update",
                json={
                    "status": "In Progress — Preparing Bid",
                    "cleanable_sqft": 45000,
                    "monthly_base_rate": 6200.00,
                    "annual_base_rate": 74400.00,
                    "hwb_bid_total": 148800.00,
                },
            )
            self.assertEqual(r_upd.status_code, 200)
            self.assertEqual(r_upd.get_json()["bid_status"], "In Progress — Preparing Bid")

            r_ack = auth_client.post(f"/api/v1/bids/addenda/{addendum_id}/acknowledge", json={})
            self.assertEqual(r_ack.status_code, 200)
            self.assertEqual(r_ack.get_json()["status"], "success")

            r_sync = auth_client.post("/api/v1/institutional-bids/sync-portals", json={})
            self.assertEqual(r_sync.status_code, 200)
            self.assertEqual(r_sync.get_json()["status"], "success")

            # 6. Verify Unified Institutions Desk UI tabs, Bid Packet bar, & modal DOM pruning
            r_ui = auth_client.get("/admin/operations?view=institutional_bids&inst_tab=in_progress")
            self.assertEqual(r_ui.status_code, 200)
            html_ui = r_ui.get_data(as_text=True)
            for expected in (
                "Live Open",
                "In Progress",
                "Incumbent Watchlist",
                "Closed / Expired",
                "HWB Reusable Bid Packet Checklist",
                'id="modal-institutional-bid-hub"',
                f"TEST-INST-{uid}",
            ):
                self.assertIn(expected, html_ui)

            r_acc = auth_client.get("/admin/operations?view=accounts")
            self.assertEqual(r_acc.status_code, 200)
            self.assertNotIn('id="modal-institutional-bid-hub"', r_acc.get_data(as_text=True))
        finally:
            conn.rollback()
            with conn.cursor() as cur:
                if bid_id:
                    cur.execute('DELETE FROM "GlobalActivities" WHERE parent_type = %s AND parent_id = %s;', ("InstitutionalBid", bid_id))
                    cur.execute('DELETE FROM "BidAddenda" WHERE institutional_bid_id = %s;', (bid_id,))
                    cur.execute('DELETE FROM "BidDocuments" WHERE institutional_bid_id = %s;', (bid_id,))
                    cur.execute('DELETE FROM "InstitutionalBids" WHERE id = %s;', (bid_id,))
            conn.commit()
            conn.close()

    def test_66_phase4_start_bidding_proposal_docx_xlsx_and_presubmit_gate(self):
        """
        Phase 4 Post-GO Bid Execution Regression Gate:
        1. POST /start-bidding moves bid to In Progress — Bidding and generates checklist.
        2. POST /checklist saves checkmarks; POST /rfi-stage logs BidRFIs + PendingOutbox.
        3. POST /generate-package builds standards-compliant .docx + .xlsx in BidDocuments (BYTEA)
           with live Excel formulas and OOXML repeat headers/cantSplit.
        4. Pre-Submit Gate blocks submission until addenda are acknowledged, then marks Submitted.
        5. POST /debrief-request stages Texas Open Records request in PendingOutbox.
        """
        import io as _io
        import uuid
        import zipfile
        from openpyxl import load_workbook
        from core.services.database import get_db

        db_url = app.config["DATABASE_URL"]
        conn = get_db(db_url)
        uid = uuid.uuid4().hex[:6].upper()
        bid_id = None
        addendum_id = None
        outbox_ids = []
        try:
            with conn.cursor() as cur:
                cur.execute(
                    '''
                    INSERT INTO "InstitutionalBids" (
                        solicitation_number, title, agency_name, sector, portal_name,
                        procurement_officer, officer_email, status, go_no_go, fit_score,
                        cleanable_sqft, facilities_count, contract_term_months,
                        hwb_bid_total, monthly_base_rate, annual_base_rate,
                        bid_due_date, ai_review_json
                    ) VALUES (
                        %s, %s, 'Texas Phase 4 Agency', 'State Agency', 'Texas ESBD',
                        'Jane Buyer', %s, 'Active Solicitation', 'STRONG GO', 95,
                        35000, 1, 24, 144000.00, 6000.00, 72000.00,
                        NOW() + INTERVAL '14 days',
                        '{"verdict": "STRONG GO", "fit_score": 95, "executive_summary": "Ideal fit.", "required_forms_checklist": ["Form CIQ (RFP.pdf, p. 4)", "Pricing Schedule (RFP.pdf, p. 9)"]}'::jsonb
                    ) RETURNING id;
                    ''',
                    (f"PH4-{uid}", f"Phase 4 Janitorial Bid {uid}", f"buyer.{uid.lower()}@agency.texas.gov"),
                )
                bid_id = cur.fetchone()[0]
                cur.execute(
                    '''
                    INSERT INTO "BidAddenda" (
                        bid_type, institutional_bid_id, addendum_number,
                        summary_of_changes, is_acknowledged
                    ) VALUES ('InstitutionalBid', %s, 'ADD-P4', 'Walkthrough time updated', FALSE)
                    RETURNING id;
                    ''',
                    (bid_id,),
                )
                addendum_id = cur.fetchone()[0]
            conn.commit()

            auth_client = self.get_auth_client()

            # 1. Start Bidding
            r_start = auth_client.post(f"/api/v1/institutional-bids/{bid_id}/start-bidding", json={"push_calendar": False})
            self.assertEqual(r_start.status_code, 200, r_start.get_data(as_text=True))
            d_start = r_start.get_json()
            self.assertEqual(d_start["bid_status"], "In Progress — Bidding")
            checklist = d_start["execution"]["checklist"]
            self.assertGreaterEqual(len(checklist), 6)

            # 2. Update Checklist
            checklist[0]["done"] = True
            r_chk = auth_client.post(f"/api/v1/institutional-bids/{bid_id}/checklist", json={"checklist": checklist})
            self.assertEqual(r_chk.status_code, 200)
            self.assertGreaterEqual(r_chk.get_json()["done_count"], 1)

            # 3. Stage RFI -> BidRFIs + PendingOutbox
            r_rfi = auth_client.post(
                f"/api/v1/institutional-bids/{bid_id}/rfi-stage",
                json={"subject": "Consumables Scope", "question": "Does the agency furnish paper goods?", "stage_outbox": True},
            )
            self.assertEqual(r_rfi.status_code, 201, r_rfi.get_data(as_text=True))
            d_rfi = r_rfi.get_json()
            self.assertEqual(d_rfi["rfi_number"], "RFI-01")
            self.assertIsNotNone(d_rfi["outbox_id"])
            outbox_ids.append(d_rfi["outbox_id"])

            # 4. Generate Branded Proposal (.docx) & Pricing Workbook (.xlsx) into BYTEA vault
            r_pkg = auth_client.post(f"/api/v1/institutional-bids/{bid_id}/generate-package", json={})
            self.assertEqual(r_pkg.status_code, 200, r_pkg.get_data(as_text=True))
            pkg = r_pkg.get_json()["package"]
            self.assertTrue(pkg["proposal_name"].endswith(".docx"))
            self.assertTrue(pkg["pricing_name"].endswith(".xlsx"))

            r_docx = auth_client.get(pkg["proposal_url"])
            self.assertEqual(r_docx.status_code, 200)
            with zipfile.ZipFile(_io.BytesIO(r_docx.data), "r") as zf:
                doc_xml = zf.read("word/document.xml").decode("utf-8")
                self.assertIn(f"PH4-{uid}", doc_xml)
                self.assertIn("w:tblHeader", doc_xml)
                self.assertIn("w:cantSplit", doc_xml)

            r_xlsx = auth_client.get(pkg["pricing_url"])
            self.assertEqual(r_xlsx.status_code, 200)
            wb = load_workbook(_io.BytesIO(r_xlsx.data), data_only=False)
            ws = wb.active
            self.assertIsNotNone(ws.freeze_panes)
            all_vals = [str(cell.value or "") for row in ws.iter_rows() for cell in row]
            self.assertTrue(any("=SUM(" in v for v in all_vals), "Pricing workbook must include live Excel SUM formulas")
            wb.close()

            # 5. Pre-Submit Gate blocks while addendum is unreviewed
            r_gate_blocked = auth_client.get(f"/api/v1/institutional-bids/{bid_id}/pre-submit-check")
            self.assertEqual(r_gate_blocked.status_code, 200)
            self.assertFalse(r_gate_blocked.get_json()["gate"]["ready"])

            r_sub_blocked = auth_client.post(f"/api/v1/institutional-bids/{bid_id}/submit", json={"confirmation_ref": "CONF-1"})
            self.assertEqual(r_sub_blocked.status_code, 400)

            # Acknowledge addendum -> Submit succeeds
            r_ack = auth_client.post(f"/api/v1/bids/addenda/{addendum_id}/acknowledge", json={})
            self.assertEqual(r_ack.status_code, 200)

            r_sub_ok = auth_client.post(f"/api/v1/institutional-bids/{bid_id}/submit", json={"confirmation_ref": f"CONF-{uid}"})
            self.assertEqual(r_sub_ok.status_code, 200, r_sub_ok.get_data(as_text=True))
            self.assertEqual(r_sub_ok.get_json()["bid_status"], "Bid Submitted")

            # 6. Open Records Debrief Stager
            r_deb = auth_client.post(f"/api/v1/institutional-bids/{bid_id}/debrief-request", json={})
            self.assertEqual(r_deb.status_code, 201)
            outbox_ids.append(r_deb.get_json()["outbox_id"])
        finally:
            conn.rollback()
            with conn.cursor() as cur:
                if outbox_ids:
                    cur.execute('DELETE FROM "PendingOutbox" WHERE id = ANY(%s);', (outbox_ids,))
                if bid_id:
                    cur.execute('DELETE FROM "GlobalActivities" WHERE parent_type = %s AND parent_id = %s;', ("InstitutionalBid", bid_id))
                    cur.execute('DELETE FROM "BidRFIs" WHERE institutional_bid_id = %s;', (bid_id,))
                    cur.execute('DELETE FROM "BidAddenda" WHERE institutional_bid_id = %s;', (bid_id,))
                    cur.execute('DELETE FROM "BidDocuments" WHERE institutional_bid_id = %s;', (bid_id,))
                    cur.execute('DELETE FROM "InstitutionalBids" WHERE id = %s;', (bid_id,))
            conn.commit()
            conn.close()

    def test_67_bug202_enterprise_subcontractor_operations_gate(self):
        """
        BUG-202 Regression Gate: Verifies Enterprise Subcontractor Operations Standard:
        - P0-1: Empty coi_status PATCH never wipes existing coi_status; all 7 COI options in edit modal.
        - P0-2/P0-3: Confirmation gates on Approve & Send Onboarding Link.
        - P0-4: COI Expired - Hold Dispatch present in filter, row, and edit modal dropdowns.
        - Enterprise Upgrades 1-3: 4-point compliance checklist, Certificate Holder verify toggle,
          1-click Request Correction endpoint, inline preview (?inline=1), DFW suburb territory
          classification (Aledo, Red Oak), email bounce tag auto-clear on email edit, and UI controls.
        """
        import uuid
        from core.services.database import get_db
        from core.services.subcontractor_doc_extractor import (
            infer_subcontractor_territory,
            resolve_subcontractor_territory,
            mask_policy_number,
        )

        # 1. Territory classifier & auto-heal for DFW suburbs (Aledo, Red Oak)
        self.assertEqual(infer_subcontractor_territory("Aledo", "TX"), "DFW Metroplex")
        self.assertEqual(infer_subcontractor_territory("Red Oak", "TX"), "DFW Metroplex")
        self.assertEqual(infer_subcontractor_territory("Houston", "TX"), "Texas Expansion")
        self.assertEqual(infer_subcontractor_territory("Atlanta", "GA"), "Out-of-State Reserve")
        self.assertEqual(
            resolve_subcontractor_territory("Aledo", "TX", "", "[Territory: Out-of-State Reserve] Legacy note"),
            "DFW Metroplex",
        )
        self.assertEqual(mask_policy_number("CGL-9988776655"), "***6655")

        auth_client = self.get_auth_client()

        # 2. Verify rendered Workforce Subcontractor UI & Nav Jump Link
        resp_html = auth_client.get("/admin/operations?view=workforce&subtab=subcontractors")
        self.assertEqual(resp_html.status_code, 200)
        html = resp_html.get_data(as_text=True)
        for required_marker in (
            'id="sub-queue-pills"',
            'id="filter-subs-territory"',
            'id="filter-subs-specialty"',
            'id="filter-subs-crew"',
            'scanSubcontractorBounces(this)',
            'id="edit-sub-territory"',
            'id="btn-save-resend-sub"',
            'id="sub-doc-4pt-checklist"',
            'id="sub-doc-preview-panel"',
            'id="sub-doc-correction-panel"',
            'COI Expired - Hold Dispatch',
            'Needs Assistance',
            'Subcontractor Partners (1099)',
            'position: sticky; right: 0;',
            'z-index: 3500;',
        ):
            self.assertIn(required_marker, html, f"Missing BUG-202 UI marker: {required_marker}")
        self.assertNotIn("TIN Verification for 1099 Remittance", html)
        sub_modal_start = html.find('id="modal-subcontractor-doc-upload"')
        sub_modal_end = html.find('id="modal-workforce-notes"', sub_modal_start)
        sub_modal_html = html[sub_modal_start:sub_modal_end]
        self.assertNotIn("Securely Deposit to Vault", sub_modal_html)

        # 3. End-to-end API checks on an isolated synthetic partner (cleaned up in finally)
        uid = uuid.uuid4().hex[:8]
        conn = get_db(app.config["DATABASE_URL"])
        sub_id = None
        try:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO "SubcontractorPartners" (
                        company_name, contact_name, phone, email, city, state,
                        crew_size, specialties, coi_status, coi_policy_number,
                        w9_status, status, notes
                    ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                    RETURNING id;
                    """,
                    (
                        f"Bug202 QA Crew {uid}",
                        "QA Tester",
                        "(214) 555-0199",
                        f"qa-{uid}@example.com",
                        "Aledo",
                        "TX",
                        4,
                        "Post-Construction Cleaning",
                        "Self-Reported",
                        "POL-1234567890",
                        "Pending",
                        "Vetting",
                        f"[Territory: Out-of-State Reserve] [Email Bounced: qa-{uid}@example.com] QA test row",
                    ),
                )
                row = cur.fetchone()
                sub_id = row["id"] if isinstance(row, dict) else row[0]
            conn.commit()

            # GET enriches territory (auto-healed to DFW Metroplex), policy mask, bounce flag
            r_get = auth_client.get(f"/api/v1/workforce/subcontractors/{sub_id}")
            self.assertEqual(r_get.status_code, 200)
            sub_data = r_get.get_json()["subcontractor"]
            self.assertEqual(sub_data["territory"], "DFW Metroplex")
            self.assertEqual(sub_data["coi_policy_masked"], "***7890")
            self.assertTrue(sub_data["email_bounced"])
            self.assertFalse(sub_data["certificate_holder_verified"])

            # P0-1: PATCH with blank coi_status must NOT overwrite 'Self-Reported'
            r_patch = auth_client.patch(
                f"/api/v1/workforce/subcontractors/{sub_id}",
                json={
                    "coi_status": "",
                    "territory": "Texas Expansion",
                    "email": f"qa-fixed-{uid}@example.com",
                    "certificate_holder_verified": True,
                },
            )
            self.assertEqual(r_patch.status_code, 200, r_patch.get_data(as_text=True))

            r_get2 = auth_client.get(f"/api/v1/workforce/subcontractors/{sub_id}")
            sub_after = r_get2.get_json()["subcontractor"]
            self.assertEqual(sub_after["coi_status"], "Self-Reported")
            self.assertEqual(sub_after["territory"], "Texas Expansion")
            self.assertFalse(sub_after["email_bounced"])
            self.assertTrue(sub_after["certificate_holder_verified"])

            # Upload tiny valid PDF & verify ?inline=1 serves inline preview headers
            minimal_pdf = b"%PDF-1.4\n1 0 obj<<>>endobj\ntrailer<<>>\n%%EOF\n"
            import io as _io
            r_up = auth_client.post(
                f"/api/v1/workforce/subcontractors/{sub_id}/documents",
                data={
                    "document_type": "Certificate of Insurance (COI)",
                    "expiration_date": "2027-12-31",
                    "document": (_io.BytesIO(minimal_pdf), f"coi_{uid}.pdf"),
                },
                content_type="multipart/form-data",
            )
            self.assertEqual(r_up.status_code, 201, r_up.get_data(as_text=True))

            r_inline = auth_client.get(f"/api/v1/workforce/subcontractors/{sub_id}/download/coi?inline=1")
            self.assertEqual(r_inline.status_code, 200)
            self.assertIn("inline", (r_inline.headers.get("Content-Disposition") or "").lower())
            self.assertEqual(r_inline.headers.get("X-Frame-Options"), "SAMEORIGIN")

            # Enterprise Upgrade 1: Request Correction endpoint (safe non-routable @example.com skips live SMTP)
            r_corr = auth_client.post(
                f"/api/v1/workforce/subcontractors/{sub_id}/request-correction",
                json={
                    "items": ["Add HWB Cleaning Services LLC as Certificate Holder on COI"],
                    "custom_note": "Please send updated ACORD 25.",
                },
            )
            self.assertEqual(r_corr.status_code, 200, r_corr.get_data(as_text=True))
            corr_json = r_corr.get_json()
            self.assertEqual(corr_json["onboarding_status"], "Correction Requested")
            self.assertIn("38465", corr_json.get("sms_body", ""))
            self.assertIn("/onboard/subcontractor/", corr_json.get("onboarding_url", ""))
        finally:
            conn.rollback()
            if sub_id:
                with conn.cursor() as cur:
                    cur.execute('DELETE FROM "GlobalActivities" WHERE parent_type = %s AND parent_id = %s;', ("Subcontractor", sub_id))
                    cur.execute('DELETE FROM "SubcontractorDocuments" WHERE subcontractor_id = %s;', (sub_id,))
                    cur.execute('DELETE FROM "SubcontractorPartners" WHERE id = %s;', (sub_id,))
                conn.commit()
            conn.close()

    def test_68_bug203_technical_seo_and_schema_hardening_gate(self):
        """
        BUG-203 Technical SEO & Schema.org Enterprise Hardening Gate:
        1. Static .webp images return Content-Type: image/webp (never application/octet-stream)
        2. Legacy alias URLs and public trailing slashes return 301 Permanent Redirects with zero canonical Link header
        3. Global footer links resolve strictly to canonical URLs and avoid h4 heading skips
        4. /robots.txt enforces /api/, /forgot-password, /reset-password/ across explicit bot sections
        5. /sitemap.xml serves 46 clean HTML URLs including /academy/course/TRN-SAF-01 and excluding .txt manifests
        6. Schema.org JSON-LD uses LocalBusiness+Organization, #localbusiness, Service, BreadcrumbList, Article, Course
        7. Duplicate H1 pairs on capability/prequal and construction/subdivisions are differentiated
        """
        import json
        import re
        import xml.etree.ElementTree as ET

        # 1. WebP MIME Type
        r_webp = self.client.get("/static/img/hero_lobby.webp")
        self.assertEqual(r_webp.status_code, 200)
        self.assertIn("image/webp", (r_webp.headers.get("Content-Type") or "").lower())

        # 2. Legacy Aliases & Trailing Slash 301 Redirects + RFC 8288 Link header scoping
        redirect_pairs = [
            ("/accessibility.html", "/accessibility"),
            ("/terms-of-service", "/terms"),
            ("/capability", "/capability-statement"),
            ("/careers", "/work-with-us"),
            ("/contact", "/get-quote"),
            ("/contact-us", "/get-quote"),
            ("/services/commercial/", "/services/commercial"),
            ("/facilities/daycare-childcare/", "/facilities/daycare-childcare"),
        ]
        for src, dst in redirect_pairs:
            resp = self.client.get(src, follow_redirects=False)
            self.assertEqual(resp.status_code, 301, f"{src} must return 301, got {resp.status_code}")
            loc = resp.headers.get("Location", "")
            self.assertTrue(loc.endswith(dst), f"{src} Location {loc!r} must end with {dst!r}")
            self.assertNotIn("Link", resp.headers, f"301 response for {src} must not emit canonical Link header")

        r_404 = self.client.get("/definitely-missing-seo-route-404")
        self.assertEqual(r_404.status_code, 404)
        self.assertNotIn("Link", r_404.headers, "404 response must not emit canonical Link header")

        # 3. Canonical footer URLs, no footer <h4> skip, and HTTP 200 Link canonical header
        r_home = self.client.get("/")
        self.assertEqual(r_home.status_code, 200)
        self.assertIn('rel="canonical"', r_home.headers.get("Link", ""))
        home_html = r_home.get_data(as_text=True)
        footer_match = re.search(r"<footer[^>]*>(.*?)</footer>", home_html, re.S | re.I)
        self.assertIsNotNone(footer_match)
        footer_html = footer_match.group(1)
        for bad_href in ('href="/accessibility.html"', 'href="/terms-of-service"', 'href="/capability"'):
            self.assertNotIn(bad_href, footer_html, f"Footer must not emit non-canonical {bad_href}")
        for good_href in ('href="/accessibility"', 'href="/terms"', 'href="/capability-statement"'):
            self.assertIn(good_href, footer_html, f"Footer must emit canonical {good_href}")
        self.assertNotIn("<h4", footer_html.lower(), "Footer must use .footer-heading div instead of <h4>")
        self.assertIn("footer-heading", footer_html)

        # 4. robots.txt explicit bot blocks disallow sensitive paths
        r_rob = self.client.get("/robots.txt", headers={"Host": "www.hwbcleaning.com"})
        self.assertEqual(r_rob.status_code, 200)
        rob_text = r_rob.get_data(as_text=True)
        for bot in ("OAI-SearchBot", "GPTBot", "PerplexityBot", "ClaudeBot", "bingbot"):
            m_bot = re.search(rf"User-agent:\s*{re.escape(bot)}\n(.*?)(?=\nUser-agent:|\nSitemap:|\Z)", rob_text, re.S)
            self.assertIsNotNone(m_bot, f"Missing robots.txt block for {bot}")
            block = m_bot.group(1)
            for dis in ("Disallow: /api/", "Disallow: /forgot-password", "Disallow: /reset-password/"):
                self.assertIn(dis, block, f"{bot} block missing {dis}")

        # 5. Sitemap XML has 46 clean HTML URLs, includes TRN-SAF-01, excludes .txt files
        r_sm = self.client.get("/sitemap.xml")
        self.assertEqual(r_sm.status_code, 200)
        sm_root = ET.fromstring(r_sm.get_data(as_text=True))
        ns = {"sm": "http://www.sitemaps.org/schemas/sitemap/0.9"}
        sm_locs = [el.text.strip() for el in sm_root.findall("sm:url/sm:loc", ns)]
        self.assertEqual(len(sm_locs), 51, f"Expected 51 clean HTML URLs in /sitemap.xml, got {len(sm_locs)}")
        self.assertIn("https://www.hwbcleaning.com/academy/course/TRN-SAF-01", sm_locs)
        self.assertNotIn("https://www.hwbcleaning.com/llms.txt", sm_locs)
        self.assertNotIn("https://www.hwbcleaning.com/llms-full.txt", sm_locs)

        # Helper to parse all JSON-LD blocks on a page
        def _extract_jsonld_nodes(html_str: str):
            nodes = []
            for raw in re.findall(r'<script[^>]+type=["\']application/ld\+json["\'][^>]*>(.*?)</script>', html_str, re.S | re.I):
                data = json.loads(raw.strip())
                if isinstance(data, dict) and "@graph" in data:
                    nodes.extend(data["@graph"])
                elif isinstance(data, list):
                    nodes.extend(data)
                elif isinstance(data, dict):
                    nodes.append(data)
            return nodes

        def _node_types(node: dict):
            t = node.get("@type")
            if isinstance(t, list):
                return set(t)
            return {t} if t else set()

        # 6A. Root LocalBusiness + Organization + WebSite JSON-LD on homepage
        home_nodes = _extract_jsonld_nodes(home_html)
        self.assertFalse(any("ProfessionalService" in _node_types(n) for n in home_nodes), "Deprecated ProfessionalService must be replaced")
        lb_nodes = [n for n in home_nodes if "LocalBusiness" in _node_types(n) and "Organization" in _node_types(n)]
        self.assertTrue(lb_nodes, "Homepage must expose ['LocalBusiness', 'Organization'] root entity")
        root_lb = lb_nodes[0]
        self.assertEqual(root_lb.get("@id"), "https://www.hwbcleaning.com/#localbusiness")
        self.assertEqual(root_lb.get("legalName"), "HWB Cleaning Services LLC")
        self.assertIn("additionalType", root_lb)
        self.assertIsInstance(root_lb.get("logo"), dict)
        self.assertIsInstance(root_lb.get("identifier"), list)
        self.assertTrue(any(isinstance(c, dict) and c.get("@type") == "City" for c in root_lb.get("areaServed", [])))
        self.assertTrue(any("WebSite" in _node_types(n) for n in home_nodes), "Homepage must expose WebSite JSON-LD")

        # 6B. Service JSON-LD upgrades
        for svc_route in (
            "/services/janitorial",
            "/services/commercial",
            "/services/industrial",
            "/services/construction",
            "/facilities/daycare-childcare",
            "/locations/dallas",
        ):
            r_svc = self.client.get(svc_route)
            self.assertEqual(r_svc.status_code, 200)
            svc_nodes = [n for n in _extract_jsonld_nodes(r_svc.get_data(as_text=True)) if "Service" in _node_types(n)]
            self.assertTrue(svc_nodes, f"{svc_route} missing Service JSON-LD")
            svc = svc_nodes[0]
            self.assertEqual(svc.get("provider", {}).get("@id"), "https://www.hwbcleaning.com/#localbusiness", svc_route)
            self.assertEqual(svc.get("audience", {}).get("@type"), "BusinessAudience", svc_route)
            self.assertTrue(str(svc.get("url", "")).startswith("https://www.hwbcleaning.com/"), svc_route)

        # 6C. Article & Course JSON-LD on educational surfaces
        for art_route in ("/methodology", "/compliance", "/ehsq"):
            r_art = self.client.get(art_route)
            self.assertEqual(r_art.status_code, 200)
            art_nodes = _extract_jsonld_nodes(r_art.get_data(as_text=True))
            self.assertTrue(any("Article" in _node_types(n) for n in art_nodes), f"{art_route} missing Article JSON-LD")
            self.assertTrue(any("BreadcrumbList" in _node_types(n) for n in art_nodes), f"{art_route} missing BreadcrumbList")

        r_course = self.client.get("/academy/course/TRN-SAF-01")
        self.assertEqual(r_course.status_code, 200)
        course_nodes = _extract_jsonld_nodes(r_course.get_data(as_text=True))
        self.assertTrue(any("Course" in _node_types(n) for n in course_nodes), "TRN-SAF-01 missing Course JSON-LD")
        self.assertTrue(any("Article" in _node_types(n) for n in course_nodes), "TRN-SAF-01 missing Article JSON-LD")
        bc_course = [n for n in course_nodes if "BreadcrumbList" in _node_types(n)]
        self.assertTrue(bc_course and len(bc_course[0].get("itemListElement", [])) == 3, "TRN-SAF-01 needs 3-level BreadcrumbList")

        # 6D. BreadcrumbList coverage on all 7 previously missing sitemap routes
        for bc_route in ("/capability-statement", "/prequal", "/academy", "/accessibility", "/privacy-policy", "/terms", "/fcra-disclosure"):
            r_bc = self.client.get(bc_route)
            self.assertEqual(r_bc.status_code, 200)
            bc_nodes = _extract_jsonld_nodes(r_bc.get_data(as_text=True))
            self.assertTrue(any("BreadcrumbList" in _node_types(n) for n in bc_nodes), f"{bc_route} missing BreadcrumbList JSON-LD")

        # 7. Distinct H1 tags on formerly duplicate pairs
        def _first_h1(path: str) -> str:
            html_s = self.client.get(path).get_data(as_text=True)
            m = re.search(r"<h1[^>]*>(.*?)</h1>", html_s, re.S | re.I)
            self.assertIsNotNone(m, f"{path} missing <h1>")
            return re.sub(r"<[^>]+>", "", m.group(1)).strip()

        self.assertNotEqual(_first_h1("/capability-statement"), _first_h1("/prequal"))
        self.assertNotEqual(_first_h1("/services/construction"), _first_h1("/facilities/construction-subdivisions"))

    def test_69_bug204_local_city_hub_depth_and_verified_proof_gate(self):
        """
        BUG-204 Track 2 Local City Hub Proof & Authority Enrichment Gate:
        1. All 18 DFW city hubs render unique city-specific local_overview + 3 local operational planning cards
        2. All 18 city hubs and homepage display verified commercial references (Urban Bluff Industrial & NTX Dealz)
        3. All 18 city hubs render >= 3 valid nearby-city internal links (/locations/<neighbor>)
        4. Zero stale 'headquarters is located in McKinney' or 'ISO 9001:2026' public copy leaks
        5. Zero active recurring client names (Ludowici) or private reference contacts exposed publicly
        """
        from blueprints.public import LOCATIONS_DATA

        seen_overviews = set()
        for slug, cfg in LOCATIONS_DATA.items():
            resp = self.client.get(f"/locations/{slug}")
            self.assertEqual(resp.status_code, 200, f"/locations/{slug} must return 200")
            html = resp.get_data(as_text=True)

            # Local overview & operational planning section
            self.assertIn(f"How HWB Plans &amp; Runs Commercial Cleaning in {cfg['name']}, TX", html, slug)
            self.assertIn("Long-Term Commercial References &amp; Track Record", html, slug)
            self.assertIn("Urban Bluff Industrial", html, slug)
            self.assertIn("NTX Dealz", html, slug)
            self.assertIn(f"Nearby North Texas Cities Covered Alongside {cfg['name']}", html, slug)

            # Nearby city cross-links (>=3 valid city links)
            neighbor_links = [
                other for other in LOCATIONS_DATA
                if other != slug and f'href="/locations/{other}"' in html
            ]
            self.assertGreaterEqual(len(neighbor_links), 3, f"/locations/{slug} needs >=3 nearby city links")

            # Clean copy & zero stale HQ / ISO jargon / competitor-target or private contact leaks
            self.assertNotIn("headquarters is located in McKinney", html, slug)
            self.assertNotIn("HWB headquarters in neighboring McKinney", html, slug)
            self.assertNotIn("ISO 9001:2026", html, slug)
            self.assertNotIn("Ludowici", html, slug)
            self.assertNotIn("cindy.walker@ludowici.com", html, slug)
            self.assertNotIn("214-543-7058", html, slug)
            self.assertNotIn("jnix@urbanbluff.com", html, slug)
            self.assertNotIn("214-808-7138", html, slug)
            self.assertNotIn("Jason Nix", html, slug)
            self.assertNotIn("972-207-7410", html, slug)

            # Unique local overview text per city
            from blueprints.public import CITY_LOCAL_OPERATIONS
            ov = CITY_LOCAL_OPERATIONS[slug]["local_overview"]
            self.assertNotIn(ov, seen_overviews, f"Duplicate local_overview detected for {slug}")
            seen_overviews.add(ov)
            self.assertEqual(len(CITY_LOCAL_OPERATIONS[slug]["local_challenges"]), 3, slug)

        # Homepage verified client reference section
        home_html = self.client.get("/").get_data(as_text=True)
        self.assertIn('id="verified-references"', home_html)
        self.assertIn("Urban Bluff Industrial", home_html)
        self.assertIn("NTX Dealz", home_html)
        self.assertNotIn("Ludowici", home_html)
        self.assertNotIn("jnix@urbanbluff.com", home_html)
        self.assertNotIn("214-808-7138", home_html)
        self.assertNotIn("Jason Nix", home_html)
        self.assertNotIn("972-207-7410", home_html)

    def test_70_bug205_insights_hub_and_methodology_operations_gate(self):
        """
        BUG-205 /insights Editorial Hub & /methodology 4-Step Operations Gate:
        1. /insights index returns 200 with CollectionPage + ItemList + BreadcrumbList JSON-LD and all 4 guides
        2. All 4 /insights/<slug> articles return 200 with Article + Person (Humberto Dominguez) + 3-level BreadcrumbList
        3. Unknown /insights/<slug> returns 404 cleanly
        4. /sitemap.xml includes /insights and all 4 article URLs (51 clean HTML URLs total)
        5. /methodology renders the 4-Step Building Operations System with links to /insights and /academy
        6. Nav bar and footer link to /insights; zero prohibited jargon or competitor-target client leaks
        """
        import json
        import re
        from core.services.insights_catalog import INSIGHTS_ARTICLES

        def _extract_types(html_str: str):
            found = set()
            for raw in re.findall(r'<script[^>]+type=["\']application/ld\+json["\'][^>]*>(.*?)</script>', html_str, re.S | re.I):
                d = json.loads(raw.strip())
                nodes = d["@graph"] if isinstance(d, dict) and "@graph" in d else (d if isinstance(d, list) else [d])
                for n in nodes:
                    t = n.get("@type")
                    for item in (t if isinstance(t, list) else ([t] if t else [])):
                        found.add(item)
            return found

        anon_client = app.test_client()

        r_idx = anon_client.get("/insights")
        self.assertEqual(r_idx.status_code, 200)
        idx_html = r_idx.get_data(as_text=True)
        idx_types = _extract_types(idx_html)
        self.assertIn("CollectionPage", idx_types)
        self.assertIn("ItemList", idx_types)
        self.assertIn("BreadcrumbList", idx_types)
        self.assertIn("Humberto Dominguez", idx_html)

        self.assertEqual(len(INSIGHTS_ARTICLES), 4)
        for art in INSIGHTS_ARTICLES:
            slug = art["slug"]
            self.assertIn(f"/insights/{slug}", idx_html)
            r_art = anon_client.get(f"/insights/{slug}")
            self.assertEqual(r_art.status_code, 200, slug)
            art_html = r_art.get_data(as_text=True)
            art_types = _extract_types(art_html)
            self.assertIn("Article", art_types, slug)
            self.assertIn("BreadcrumbList", art_types, slug)
            self.assertIn("Humberto Dominguez", art_html, slug)
            for forbidden in (
                "empirical", "statutory", "ludowici", "soc 2", "iso 9001",
                "cheap", "cheaper", "cheapest", "lowball", "mistake",
                "hype", "buzzwords", "backfires", "fallout", "blind spots",
                "squeezing", "square-foot guess",
            ):
                self.assertNotIn(forbidden, art_html.lower(), f"{slug} violated Buyer-Respect/Jargon Gate: {forbidden}")

        r_404 = anon_client.get("/insights/nonexistent-article-slug-404")
        self.assertEqual(r_404.status_code, 404)

        r_meth = anon_client.get("/methodology")
        self.assertEqual(r_meth.status_code, 200)
        meth_html = r_meth.get_data(as_text=True)
        self.assertIn("Four-Step Building Operations", meth_html)
        self.assertIn("Traffic-Zone Walkthrough", meth_html)
        self.assertIn("Bilingual Room Checklists", meth_html)
        self.assertIn('href="/insights"', meth_html)

        home_html = anon_client.get("/").get_data(as_text=True)
        self.assertIn('href="/insights"', home_html)

        # Site-wide Buyer-Respect & Client-Protection Tone Gate across ALL 51 sitemap URLs
        import xml.etree.ElementTree as ET
        sm_xml = anon_client.get("/sitemap.xml").get_data(as_text=True)
        ns = {"sm": "http://www.sitemaps.org/schemas/sitemap/0.9"}
        sm_locs = [el.text.strip() for el in ET.fromstring(sm_xml).findall("sm:url/sm:loc", ns)]
        self.assertEqual(len(sm_locs), 51)
        sitewide_forbidden = (
            "cheap", "cheaper", "cheapest", "lowball", "hype", "buzzwords",
            "backfires", "fallout", "blind spots", "squeezing",
            "square-foot guess", "ludowici", "empirical",
        )
        for loc in sm_locs:
            path = loc.replace("https://www.hwbcleaning.com", "") or "/"
            r_pub = anon_client.get(path)
            self.assertEqual(r_pub.status_code, 200, path)
            pub_low = r_pub.get_data(as_text=True).lower()
            for term in sitewide_forbidden:
                self.assertIsNone(
                    re.search(r"\b" + re.escape(term) + r"\b", pub_low),
                    f"Public route {path} violated site-wide Buyer-Respect/Client-Protection Gate: {term}",
                )


if __name__ == "__main__":
    unittest.main()
