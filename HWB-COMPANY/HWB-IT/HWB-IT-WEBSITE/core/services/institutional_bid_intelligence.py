"""Enterprise Institutional Bid Intelligence Engine.

Provides four core capabilities inside HWB's existing PostgreSQL tables
("InstitutionalBids", "BidDocuments", "BidAddenda", "PurchasingCooperatives",
"GovernmentPrograms", "ScaWageDeterminations"):
  1. Cloud-durable BYTEA solicitation document vaulting (SAM.gov resourceLinks,
     official SAM notice descriptions, and local folder ingestion for login-only
     portals like TIPS / IonWave) with SHA-256 deduplication.
  2. Automated Addendum / Amendment detection logging changes into "BidAddenda".
  3. Deterministic + page-cited Gemini JSON Go/No-Go RFP review & 0-100
     eligibility scoring cross-checked against HWB's live Texas profile.
  4. Automatic expiration hygiene moving past-due open bids to Closed / Expired.
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import re
import urllib.parse
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import requests

MAX_DOWNLOAD_BYTES = 20 * 1024 * 1024  # 20 MB per attachment cap
MAX_LLM_CONTEXT_CHARS = 55000
ADDENDUM_NAME_RE = re.compile(
    r"(amend|addend|sf[\s_-]?30|q[\s_&]*a|questions|revised|mod\s*\d|change)",
    re.I,
)
EXPIRATION_EXEMPT_STATUSES = (
    "Incumbent Intelligence",
    "Incumbent Watchdog (Renewal Window)",
    "Awarded",
    "Submitted",
    "Closed / Expired",
    "Won",
    "Lost",
)


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _safe_filename(raw_name: str, fallback: str = "document.pdf") -> str:
    name = urllib.parse.unquote_plus(raw_name or "").strip().strip('"').strip("'")
    name = os.path.basename(name)
    name = re.sub(r"[^\w.\- ()&]+", "_", name).strip()
    return (name or fallback)[:240]


def _guess_mime(filename: str, content_type: str = "") -> str:
    ext = Path(filename).suffix.lower()
    mapping = {
        ".pdf": "application/pdf",
        ".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        ".xls": "application/vnd.ms-excel",
        ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        ".doc": "application/msword",
        ".txt": "text/plain",
        ".csv": "text/csv",
    }
    if ext in mapping:
        return mapping[ext]
    ct = (content_type or "").split(";")[0].strip().lower()
    return ct[:100] if ct and ct != "application/octet-stream" else "application/octet-stream"


def _classify_doc_type(filename: str) -> str:
    low = filename.lower()
    if ADDENDUM_NAME_RE.search(low):
        return "Addendum"
    if any(k in low for k in ("wage", "sca", "wd ", "wd_", "wd-")):
        return "Wage Determination"
    if any(k in low for k in ("pric", "cost", "rate", "schedule", "quote", ".xls")):
        return "Pricing Sheet"
    if any(k in low for k in ("sow", "pws", "statement", "scope", "spec", "rfp", "rfq")):
        return "Solicitation / SOW"
    if any(k in low for k in ("agree", "contract", "sign", "confid", "ciq", "w-9", "w9")):
        return "Compliance Form"
    if "ref" in low:
        return "Reference Instructions"
    return "Attachment"


def extract_document_text(data: bytes, filename: str) -> Tuple[str, int]:
    """Extract page-indexed text from PDF, XLSX, CSV, or TXT bytes."""
    ext = Path(filename).suffix.lower()
    if ext == ".pdf":
        # Prefer PyMuPDF (pymupdf), fallback to pypdf
        try:
            import pymupdf  # type: ignore

            doc = pymupdf.open(stream=data, filetype="pdf")
            pages: List[str] = []
            for idx, page in enumerate(doc, 1):
                txt = (page.get_text("text") or "").strip()
                if txt:
                    pages.append(f"--- PAGE {idx} ---\n{txt}")
            pc = len(doc)
            doc.close()
            return "\n\n".join(pages), pc
        except Exception:
            try:
                from pypdf import PdfReader  # type: ignore

                reader = PdfReader(io.BytesIO(data))
                pages = []
                for idx, page in enumerate(reader.pages, 1):
                    txt = (page.extract_text() or "").strip()
                    if txt:
                        pages.append(f"--- PAGE {idx} ---\n{txt}")
                return "\n\n".join(pages), len(reader.pages)
            except Exception:
                return "", 0

    if ext == ".docx":
        try:
            import zipfile
            import xml.etree.ElementTree as ET

            with zipfile.ZipFile(io.BytesIO(data)) as zf:
                if "word/document.xml" in zf.namelist():
                    root = ET.fromstring(zf.read("word/document.xml"))
                    ns = {"w": "http://schemas.openxmlformats.org/wordprocessingml/2006/main"}
                    paras: List[str] = []
                    for p in root.findall(".//w:p", ns):
                        line = "".join(t.text or "" for t in p.findall(".//w:t", ns)).strip()
                        if line:
                            paras.append(line)
                    if paras:
                        return f"--- PAGE 1 ---\n" + "\n".join(paras), 1
        except Exception:
            return "", 0

    if ext == ".xlsx":
        try:
            import openpyxl  # type: ignore

            wb = openpyxl.load_workbook(
                io.BytesIO(data), data_only=True, read_only=True
            )
            blocks: List[str] = []
            for sname in wb.sheetnames:
                ws = wb[sname]
                rows_out: List[str] = [f"--- SHEET: {sname} ---"]
                for r_idx, row in enumerate(ws.iter_rows(values_only=True), 1):
                    if r_idx > 120:
                        break
                    vals = [
                        str(v).strip()
                        for v in row
                        if v is not None and str(v).strip()
                    ]
                    if vals:
                        rows_out.append(" | ".join(vals))
                if len(rows_out) > 1:
                    blocks.append("\n".join(rows_out))
            sc = len(wb.sheetnames)
            wb.close()
            return "\n\n".join(blocks), sc
        except Exception:
            return "", 0

    if ext in (".txt", ".csv", ".md", ".html", ".json"):
        raw = data.decode("utf-8", errors="replace").strip()
        if ext == ".html":
            raw = re.sub(r"<[^>]+>", " ", raw)
            raw = re.sub(r"\s+", " ", raw).strip()
        return f"--- PAGE 1 ---\n{raw}", 1

    return "", 0


def ensure_enterprise_institutions_columns(conn: Any) -> None:
    """Idempotent runtime safeguard for Phase 1 columns (mirrors Migration 060)."""
    with conn.cursor() as cur:
        cur.execute(
            """
            ALTER TABLE "BidDocuments"
                ADD COLUMN IF NOT EXISTS file_bytes BYTEA,
                ADD COLUMN IF NOT EXISTS source_url TEXT,
                ADD COLUMN IF NOT EXISTS extracted_text TEXT,
                ADD COLUMN IF NOT EXISTS page_count INTEGER DEFAULT 0;
            """
        )
        cur.execute(
            """
            ALTER TABLE "InstitutionalBids"
                ADD COLUMN IF NOT EXISTS go_no_go VARCHAR(32) DEFAULT 'PENDING REVIEW',
                ADD COLUMN IF NOT EXISTS fit_score INTEGER DEFAULT 0,
                ADD COLUMN IF NOT EXISTS ai_review_json JSONB,
                ADD COLUMN IF NOT EXISTS review_updated_at TIMESTAMPTZ,
                ADD COLUMN IF NOT EXISTS source_attachment_count INTEGER DEFAULT 0;
            """
        )
        cur.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_biddocs_inst_hash
            ON "BidDocuments" (institutional_bid_id, file_hash);
            """
        )
    conn.commit()


def archive_expired_institutional_bids(conn: Any) -> int:
    """Move past-due active solicitations cleanly to 'Closed / Expired'."""
    with conn.cursor() as cur:
        cur.execute(
            """
            UPDATE "InstitutionalBids"
            SET status = 'Closed / Expired',
                updated_at = CURRENT_TIMESTAMP
            WHERE bid_due_date IS NOT NULL
              AND bid_due_date < CURRENT_TIMESTAMP
              AND COALESCE(status, '') NOT IN %s
              AND COALESCE(status, '') NOT ILIKE 'Incumbent%%';
            """,
            (EXPIRATION_EXEMPT_STATUSES,),
        )
        archived = cur.rowcount or 0
    conn.commit()
    return archived


def store_bid_document_bytes(
    conn: Any,
    institutional_bid_id: int,
    filename: str,
    file_bytes: bytes,
    source_url: str = "",
    file_path: str = "",
    mime_type: str = "",
    notes: str = "",
    detect_addendum: bool = True,
) -> Tuple[int, bool, bool]:
    """
    Vault a solicitation file in PostgreSQL "BidDocuments" (BYTEA + SHA-256).
    Returns (document_id, is_new_document, is_addendum_logged).
    """
    clean_name = _safe_filename(filename)
    fhash = _sha256_bytes(file_bytes)
    fsize = len(file_bytes)
    mime = _guess_mime(clean_name, mime_type)
    doc_type = _classify_doc_type(clean_name)
    logical_path = file_path or f"pg-vault://BidDocuments/{institutional_bid_id}/{clean_name}"

    with conn.cursor() as cur:
        # Check if exact same hash already exists for this bid
        cur.execute(
            """
            SELECT id, (file_bytes IS NOT NULL) AS has_bytes
            FROM "BidDocuments"
            WHERE institutional_bid_id = %s AND file_hash = %s
            LIMIT 1;
            """,
            (institutional_bid_id, fhash),
        )
        existing = cur.fetchone()
        if existing:
            if not existing[1]:
                extracted, pcnt = extract_document_text(file_bytes, clean_name)
                cur.execute(
                    """
                    UPDATE "BidDocuments"
                    SET file_bytes = %s,
                        extracted_text = COALESCE(NULLIF(extracted_text, ''), %s),
                        page_count = GREATEST(COALESCE(page_count, 0), %s),
                        source_url = COALESCE(NULLIF(%s, ''), source_url),
                        updated_at = CURRENT_TIMESTAMP
                    WHERE id = %s;
                    """,
                    (
                        file_bytes,
                        extracted[:250000],
                        pcnt,
                        source_url,
                        existing[0],
                    ),
                )
                conn.commit()
            return int(existing[0]), False, False

        # Count existing documents before inserting (for addendum detection)
        cur.execute(
            'SELECT COUNT(*) FROM "BidDocuments" WHERE institutional_bid_id = %s;',
            (institutional_bid_id,),
        )
        prior_docs = int(cur.fetchone()[0] or 0)

        extracted_text, page_count = extract_document_text(file_bytes, clean_name)

        cur.execute(
            """
            INSERT INTO "BidDocuments" (
                bid_type, construction_bid_id, institutional_bid_id,
                document_name, document_type, file_path, file_size,
                mime_type, file_hash, file_bytes, source_url,
                extracted_text, page_count, notes
            ) VALUES (
                'InstitutionalBid', NULL, %s,
                %s, %s, %s, %s,
                %s, %s, %s, %s,
                %s, %s, %s
            ) RETURNING id;
            """,
            (
                institutional_bid_id,
                clean_name,
                doc_type,
                logical_path,
                fsize,
                mime,
                fhash,
                file_bytes,
                source_url,
                extracted_text[:250000],
                page_count,
                notes or f"Vaulted automatically ({page_count} pages, SHA-256 {fhash[:12]}).",
            ),
        )
        doc_id = int(cur.fetchone()[0])

        cur.execute(
            """
            UPDATE "InstitutionalBids"
            SET source_attachment_count = (
                SELECT COUNT(*) FROM "BidDocuments" WHERE institutional_bid_id = %s
            ),
            updated_at = CURRENT_TIMESTAMP
            WHERE id = %s;
            """,
            (institutional_bid_id, institutional_bid_id),
        )

        addendum_logged = False
        if detect_addendum and (
            doc_type == "Addendum" or (prior_docs > 0 and ADDENDUM_NAME_RE.search(clean_name))
        ):
            src_key = f"doc_hash:{fhash[:24]}"
            cur.execute(
                """
                SELECT id FROM "BidAddenda"
                WHERE institutional_bid_id = %s AND source_email_id = %s
                LIMIT 1;
                """,
                (institutional_bid_id, src_key),
            )
            if not cur.fetchone():
                cur.execute(
                    """
                    SELECT COUNT(*) FROM "BidAddenda"
                    WHERE institutional_bid_id = %s;
                    """,
                    (institutional_bid_id,),
                )
                next_num = int(cur.fetchone()[0] or 0) + 1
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
                    (
                        institutional_bid_id,
                        f"AUTO-{next_num:02d}",
                        f"New amendment/addendum file detected: {clean_name} ({page_count} pages).",
                        src_key,
                    ),
                )
                addendum_logged = True

    conn.commit()
    return doc_id, True, addendum_logged


def ingest_local_bid_folder(
    conn: Any,
    institutional_bid_id: int,
    folder_path: str,
) -> Dict[str, Any]:
    """Vault all PDF/XLSX/DOCX/TXT solicitation files from a local folder into PostgreSQL."""
    folder = Path(folder_path)
    if not folder.exists() or not folder.is_dir():
        return {"status": "missing_folder", "folder": str(folder), "ingested": 0}

    allowed = {".pdf", ".xlsx", ".xls", ".docx", ".doc", ".txt", ".csv"}
    ingested = 0
    skipped = 0
    addenda = 0
    for item in sorted(folder.iterdir()):
        if not item.is_file() or item.name.endswith(":Zone.Identifier"):
            continue
        if item.suffix.lower() not in allowed:
            continue
        raw = item.read_bytes()
        if not raw or len(raw) > MAX_DOWNLOAD_BYTES:
            skipped += 1
            continue
        _, is_new, is_add = store_bid_document_bytes(
            conn=conn,
            institutional_bid_id=institutional_bid_id,
            filename=item.name,
            file_bytes=raw,
            file_path=str(item),
            notes=f"Ingested from local bid folder {folder.name}",
            detect_addendum=True,
        )
        if is_new:
            ingested += 1
        else:
            skipped += 1
        if is_add:
            addenda += 1

    return {
        "status": "ok",
        "folder": str(folder),
        "ingested": ingested,
        "skipped_duplicates": skipped,
        "addenda_detected": addenda,
    }


def download_sam_attachments(
    conn: Any,
    institutional_bid_id: int,
    solicitation_number: str,
    resource_links: List[str],
    description_url: str,
    api_key: str,
) -> Dict[str, Any]:
    """
    Download SAM.gov official notice description and all resourceLinks files
    into PostgreSQL "BidDocuments" (BYTEA) with SHA-256 deduplication and
    automatic addendum detection.
    """
    downloaded = 0
    skipped = 0
    addenda = 0
    errors: List[str] = []

    # 1. Official Notice Description text (if URL provided)
    if description_url and description_url.startswith("http"):
        try:
            r = requests.get(
                description_url,
                params={"api_key": api_key} if "api_key=" not in description_url else None,
                timeout=20,
            )
            if r.status_code == 200 and r.text.strip():
                desc_text = r.text
                try:
                    jdata = r.json()
                    desc_text = str(jdata.get("description") or r.text)
                except Exception:
                    pass
                desc_clean = re.sub(r"<[^>]+>", "\n", desc_text)
                desc_clean = re.sub(r"\n{3,}", "\n\n", desc_clean).strip()
                if desc_clean:
                    _, is_new, _ = store_bid_document_bytes(
                        conn=conn,
                        institutional_bid_id=institutional_bid_id,
                        filename=f"{solicitation_number}_SAM_Notice_Description.txt",
                        file_bytes=desc_clean.encode("utf-8"),
                        source_url=description_url.split("api_key=")[0],
                        mime_type="text/plain",
                        notes="Official SAM.gov solicitation notice description.",
                        detect_addendum=False,
                    )
                    if is_new:
                        downloaded += 1
                    else:
                        skipped += 1
        except Exception as exc:
            errors.append(f"noticedesc: {exc}")

    # 2. All SAM.gov resourceLinks attachments (PDFs, SOW, Pricing, SCA Wage Det)
    for idx, link in enumerate(resource_links or [], 1):
        if not link or not str(link).startswith("http"):
            continue
        try:
            resp = requests.get(
                link,
                params={"api_key": api_key} if "api_key=" not in link else None,
                timeout=35,
                allow_redirects=True,
                stream=True,
            )
            if resp.status_code != 200:
                errors.append(f"link#{idx}: HTTP {resp.status_code}")
                continue
            chunks: List[bytes] = []
            total_b = 0
            too_big = False
            for ch in resp.iter_content(chunk_size=65536):
                if ch:
                    total_b += len(ch)
                    if total_b > MAX_DOWNLOAD_BYTES:
                        too_big = True
                        break
                    chunks.append(ch)
            if too_big or total_b == 0:
                errors.append(f"link#{idx}: skipped (size={total_b})")
                continue
            raw_bytes = b"".join(chunks)

            cd = resp.headers.get("Content-Disposition") or ""
            fname_match = re.search(r'filename\*?=(?:UTF-8\'\')?"?([^";\r\n]+)"?', cd, re.I)
            raw_fname = (
                fname_match.group(1)
                if fname_match
                else f"{solicitation_number}_attachment_{idx}.pdf"
            )
            _, is_new, is_add = store_bid_document_bytes(
                conn=conn,
                institutional_bid_id=institutional_bid_id,
                filename=raw_fname,
                file_bytes=raw_bytes,
                source_url=link.split("api_key=")[0],
                mime_type=resp.headers.get("Content-Type") or "",
                notes=f"Auto-downloaded from SAM.gov ({solicitation_number}).",
                detect_addendum=True,
            )
            if is_new:
                downloaded += 1
            else:
                skipped += 1
            if is_add:
                addenda += 1
        except Exception as exc:
            errors.append(f"link#{idx}: {exc}")

    return {
        "downloaded": downloaded,
        "skipped_duplicates": skipped,
        "addenda_detected": addenda,
        "errors": errors,
    }


def _load_hwb_capability_profile(conn: Any) -> Dict[str, Any]:
    """Read HWB's live qualifications, cooperatives, and Texas 1099 coverage."""
    profile: Dict[str, Any] = {
        "company": "HWB Cleaning Services LLC",
        "uei": "WLKCCBGQ9389",
        "cage": "880P5",
        "primary_naics": "561720",
        "hq": "McKinney / Dallas-Fort Worth, TX",
        "core_services": [
            "Commercial janitorial & nightly custodial",
            "Daycare & school cleaning and electrostatic disinfection",
            "Commercial hot-water carpet & classroom rug extraction",
            "VCT strip, seal, 4-coat waxing & high-speed burnishing",
            "Industrial warehouse concrete sweeping & auto-scrubbing (Tennant M20/S20)",
            "Ceramic tile & grout scrubbing, stone & terrazzo polishing",
            "3-phase post-construction final cleaning",
        ],
        "non_core_exclusions": [
            "New flooring / carpet / tile construction installation (JOC public works)",
            "Construction surety performance/payment bonding over $100k",
            "Landscaping, HVAC mechanical repair, plumbing, electrical, roofing",
        ],
        "insurance": "Commercial General Liability $1M/$2M, Auto, Umbrella, Texas Workers Comp",
        "safety_trir": "0.00 TRIR",
        "cooperatives": [],
        "programs": [],
        "tx_1099_partners": 0,
    }
    with conn.cursor() as cur:
        for sp_name, sql, target in [
            (
                "sp_prof_coops",
                'SELECT coop_code, active_hwb_status FROM "PurchasingCooperatives";',
                "cooperatives",
            ),
            (
                "sp_prof_progs",
                'SELECT program_code, status FROM "GovernmentPrograms";',
                "programs",
            ),
            (
                "sp_prof_subs",
                """
                SELECT COUNT(*) FROM "SubcontractorPartners"
                WHERE COALESCE(onboarding_status, '') NOT IN ('Rejected', 'Archived');
                """,
                "tx_1099_partners",
            ),
        ]:
            try:
                cur.execute(f"SAVEPOINT {sp_name};")
                cur.execute(sql)
                if target == "tx_1099_partners":
                    profile[target] = int(cur.fetchone()[0] or 0)
                else:
                    profile[target] = [f"{r[0]}: {r[1]}" for r in cur.fetchall()]
                cur.execute(f"RELEASE SAVEPOINT {sp_name};")
            except Exception:
                cur.execute(f"ROLLBACK TO SAVEPOINT {sp_name};")
    return profile


def _deterministic_signal_scan(
    bid_row: Dict[str, Any],
    docs: List[Dict[str, Any]],
) -> Dict[str, Any]:
    """Rule-based cross-check across all extracted text with exact file/page citations."""
    combined_title = f"{bid_row.get('title', '')} {bid_row.get('notes', '')}".lower()
    signals: Dict[str, Any] = {
        "bonding_hits": [],
        "walkthrough_hits": [],
        "reference_hits": [],
        "wage_hits": [],
        "sqft_hits": [],
        "scope_matches": [],
    }
    scope_terms = (
        "janitorial",
        "custodial",
        "housekeeping",
        "floor cleaning",
        "floor maintenance",
        "floor restoration",
        "carpet",
        "strip and wax",
        "vct",
        "scrubbing",
        "sanitation",
        "cleaning services",
    )
    for term in scope_terms:
        if term in combined_title:
            signals["scope_matches"].append(term)

    for doc in docs:
        fname = doc["document_name"]
        text = doc.get("extracted_text") or ""
        if not text:
            continue
        pages = re.split(r"---\s*(?:PAGE|SHEET)\s*([^-\n]+)\s*---", text)
        # pages layout: [pre, label1, content1, label2, content2, ...]
        pairs: List[Tuple[str, str]] = []
        if len(pages) >= 3:
            for i in range(1, len(pages) - 1, 2):
                pairs.append((pages[i].strip(), pages[i + 1]))
        else:
            pairs.append(("1", text))

        for pg_lbl, body in pairs:
            low = body.lower()
            cite = f"{fname}, p. {pg_lbl}"
            for term in scope_terms:
                if term in low and term not in signals["scope_matches"]:
                    signals["scope_matches"].append(term)
            if len(signals["bonding_hits"]) < 4 and re.search(
                r"\b(performance bond|payment bond|bid bond|surety bond|bonding capacity)\b",
                low,
            ):
                signals["bonding_hits"].append(cite)
            if len(signals["walkthrough_hits"]) < 4 and re.search(
                r"\b(pre-?bid|site visit|walk-?through|mandatory.*visit)\b",
                low,
            ):
                signals["walkthrough_hits"].append(cite)
            if len(signals["reference_hits"]) < 4 and re.search(
                r"\b(reference letter|past performance|three.*reference|customer reference)\b",
                low,
            ):
                signals["reference_hits"].append(cite)
            if len(signals["wage_hits"]) < 4 and re.search(
                r"\b(service contract act|wage determination|davis-?bacon|prevailing wage|living wage)\b",
                low,
            ):
                signals["wage_hits"].append(cite)
            if len(signals["sqft_hits"]) < 4:
                m_sq = re.search(
                    r"(\d{1,3}(?:,\d{3})+|\d{4,6})\s*(?:sq\.?\s*ft\.?|square\s+feet|gsf|csf|sf\b)",
                    low,
                )
                if m_sq:
                    signals["sqft_hits"].append(f"{m_sq.group(0)} ({cite})")
    return signals


def _call_gemini_structured_review(
    bid_row: Dict[str, Any],
    docs: List[Dict[str, Any]],
    profile: Dict[str, Any],
    signals: Dict[str, Any],
) -> Optional[Dict[str, Any]]:
    """Call Gemini REST API with strict JSON schema + page-citation mandate."""
    api_key = (os.getenv("GEMINI_API_KEY") or "").strip()
    if not api_key:
        return None

    # Build bounded, high-signal document corpus prioritizing SOW/RFP/Pricing/Forms over huge wage tables
    priority_order = {
        "Solicitation / SOW": 1,
        "Addendum": 2,
        "Reference Instructions": 3,
        "Pricing Sheet": 4,
        "Compliance Form": 5,
        "Attachment": 6,
        "Wage Determination": 7,
    }
    ordered_docs = sorted(
        docs,
        key=lambda d: (
            priority_order.get(d.get("document_type", "Attachment"), 6),
            len(d.get("extracted_text") or ""),
        ),
    )

    corpus_parts: List[str] = []
    used_chars = 0
    for doc in ordered_docs:
        txt = (doc.get("extracted_text") or "").strip()
        if not txt:
            continue
        cap = 16000 if doc.get("document_type") != "Wage Determination" else 2500
        snippet = txt[:cap]
        if used_chars + len(snippet) > MAX_LLM_CONTEXT_CHARS:
            snippet = snippet[: max(0, MAX_LLM_CONTEXT_CHARS - used_chars)]
        if not snippet:
            break
        corpus_parts.append(
            f"=== FILE: {doc['document_name']} (Type: {doc.get('document_type')}, Pages: {doc.get('page_count')}) ===\n{snippet}"
        )
        used_chars += len(snippet)

    prompt = (
        "You are a Senior Public Procurement Reviewer for HWB Cleaning Services LLC (Texas commercial cleaning, "
        "janitorial, floor care, carpet extraction, warehouse scrubbing, and post-construction final cleaning).\n"
        "Review ONLY the factual solicitation record and extracted document text below. NEVER invent facts.\n"
        "Every requirement MUST cite exact filename and page/sheet number when found in the documents "
        "(e.g., '261101 RFP.pdf, p. 5'). Use plain everyday English suitable for a busy CEO.\n\n"
        f"HWB LIVE PROFILE:\n{json.dumps(profile, indent=2)}\n\n"
        f"SOLICITATION METADATA:\n{json.dumps(bid_row, default=str, indent=2)}\n\n"
        f"DETERMINISTIC SIGNAL SCAN:\n{json.dumps(signals, indent=2)}\n\n"
        f"SOLICITATION DOCUMENTS ({len(ordered_docs)} files):\n"
        + ("\n\n".join(corpus_parts) if corpus_parts else "No attachment text downloaded yet; evaluate from metadata only.")
        + "\n\nReturn strictly valid JSON with this exact schema:\n"
        "{\n"
        '  "verdict": "STRONG GO" | "CONDITIONAL GO" | "NO-GO",\n'
        '  "fit_score": integer 0-100,\n'
        '  "executive_summary": "2-3 plain-English sentences summarizing what this contract is and why HWB should or should not bid.",\n'
        '  "scope_fit_reasons": ["bullet 1 with citation", "bullet 2 with citation", "bullet 3 with citation"],\n'
        '  "critical_dates": {\n'
        '    "questions_due": "MM/DD/YYYY time or Not Stated (citation)",\n'
        '    "walkthrough_site_visit": "Mandatory/Optional date & address or Not Stated (citation)",\n'
        '    "bid_due": "MM/DD/YYYY time (citation)",\n'
        '    "award_or_start": "date or Not Stated (citation)"\n'
        "  },\n"
        '  "deal_breakers_and_eligibility": {\n'
        '    "bonding_required": "No / Yes + exact rule (citation)",\n'
        '    "wage_floor": "SCA / Prevailing / Living wage details or Not Stated (citation)",\n'
        '    "reference_letters": "Exact count, age rule & format or Not Stated (citation)",\n'
        '    "insurance_minimums": "Limits or Not Stated (citation)",\n'
        '    "cleanable_sqft_estimate": "Extracted sq ft or Field Verification Required (citation)",\n'
        '    "set_aside_or_coop_rule": "Small Business / Unrestricted / TIPS Part 1 etc. (citation)"\n'
        "  },\n"
        '  "eligibility_gaps": ["Specific gap or action HWB must clear before bidding"],\n'
        '  "required_forms_checklist": ["Exact form or upload #1 (citation)", "Exact form #2"],\n'
        '  "recommended_next_step": "One concrete next action for CEO Humberto Dominguez."\n'
        "}"
    )

    payload = {
        "contents": [{"parts": [{"text": prompt}]}],
        "generationConfig": {
            "temperature": 0.1,
            "responseMimeType": "application/json",
        },
    }
    for model_name in ("gemini-2.5-flash", "gemini-2.0-flash"):
        try:
            resp = requests.post(
                f"https://generativelanguage.googleapis.com/v1beta/models/{model_name}:generateContent",
                params={"key": api_key},
                json=payload,
                timeout=45,
            )
            if resp.status_code != 200:
                continue
            body = resp.json()
            cands = body.get("candidates") or []
            if not cands:
                continue
            raw_txt = cands[0]["content"]["parts"][0]["text"].strip()
            raw_txt = re.sub(r"^```json\s*|\s*```$", "", raw_txt, flags=re.S).strip()
            parsed = json.loads(raw_txt)
            parsed["_review_engine"] = model_name
            parsed["_reviewed_at_utc"] = datetime.now(timezone.utc).isoformat()
            parsed["_documents_reviewed"] = [
                {
                    "name": d["document_name"],
                    "type": d.get("document_type"),
                    "pages": d.get("page_count", 0),
                }
                for d in ordered_docs
            ]
            return parsed
        except Exception:
            continue
    return None


def _build_deterministic_fallback_review(
    bid_row: Dict[str, Any],
    docs: List[Dict[str, Any]],
    signals: Dict[str, Any],
) -> Dict[str, Any]:
    """Zero-API deterministic fallback if Gemini is unreachable."""
    score = 40
    if signals["scope_matches"]:
        score += min(35, len(signals["scope_matches"]) * 8)
    if docs:
        score += 10
    if signals["bonding_hits"] and "part 1" not in (bid_row.get("title") or "").lower():
        score -= 15
    score = max(10, min(95, score))
    verdict = "STRONG GO" if score >= 75 else ("CONDITIONAL GO" if score >= 50 else "NO-GO")
    return {
        "verdict": verdict,
        "fit_score": score,
        "executive_summary": (
            f"Rule-based review of {bid_row.get('solicitation_number')} ({bid_row.get('agency_name')}) "
            f"across {len(docs)} vaulted document(s). Matched scope terms: "
            f"{', '.join(signals['scope_matches'][:6]) or 'none detected'}."
        ),
        "scope_fit_reasons": [
            f"Matched commercial cleaning/floor terms: {', '.join(signals['scope_matches'][:6]) or 'Review PDF manually'}",
            f"Vaulted documents analyzed: {len(docs)}",
        ],
        "critical_dates": {
            "questions_due": str(bid_row.get("questions_due_date") or "Not Stated"),
            "walkthrough_site_visit": ", ".join(signals["walkthrough_hits"]) or "Not Stated",
            "bid_due": str(bid_row.get("bid_due_date") or "See Notice"),
            "award_or_start": "Not Stated",
        },
        "deal_breakers_and_eligibility": {
            "bonding_required": ", ".join(signals["bonding_hits"]) or "None detected in scan",
            "wage_floor": ", ".join(signals["wage_hits"]) or "Not Stated",
            "reference_letters": ", ".join(signals["reference_hits"]) or "Not Stated",
            "insurance_minimums": "Verify inside RFP packet",
            "cleanable_sqft_estimate": ", ".join(signals["sqft_hits"]) or "Field Verification Required",
            "set_aside_or_coop_rule": str(bid_row.get("compliance_status") or "Verify"),
        },
        "eligibility_gaps": ["Run Gemini review or inspect vaulted attachments for full checklist."],
        "required_forms_checklist": [d["document_name"] for d in docs[:8]],
        "recommended_next_step": "Review vaulted solicitation documents and confirm walkthrough date.",
        "_review_engine": "deterministic_fallback",
        "_reviewed_at_utc": datetime.now(timezone.utc).isoformat(),
        "_documents_reviewed": [
            {"name": d["document_name"], "type": d.get("document_type"), "pages": d.get("page_count", 0)}
            for d in docs
        ],
    }


def review_institutional_bid(conn: Any, institutional_bid_id: int) -> Dict[str, Any]:
    """
    Generate and persist a page-cited structured Go/No-Go review card on
    PostgreSQL "InstitutionalBids" using all vaulted "BidDocuments".
    """
    ensure_enterprise_institutions_columns(conn)
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT id, solicitation_number, title, agency_name, sector, portal_name,
                   procurement_officer, officer_email, officer_phone,
                   published_budget, questions_due_date, bid_due_date,
                   status, compliance_status, rfp_url, notes
            FROM "InstitutionalBids"
            WHERE id = %s;
            """,
            (institutional_bid_id,),
        )
        r = cur.fetchone()
        if not r:
            raise ValueError(f"InstitutionalBid #{institutional_bid_id} not found.")
        bid_row = {
            "id": r[0],
            "solicitation_number": r[1],
            "title": r[2],
            "agency_name": r[3],
            "sector": r[4],
            "portal_name": r[5],
            "procurement_officer": r[6],
            "officer_email": r[7],
            "officer_phone": r[8],
            "published_budget": float(r[9] or 0),
            "questions_due_date": r[10].isoformat() if r[10] else None,
            "bid_due_date": r[11].isoformat() if r[11] else None,
            "status": r[12],
            "compliance_status": r[13],
            "rfp_url": r[14],
            "notes": r[15],
        }

        cur.execute(
            """
            SELECT id, document_name, document_type, page_count, extracted_text, file_bytes
            FROM "BidDocuments"
            WHERE institutional_bid_id = %s
            ORDER BY id ASC;
            """,
            (institutional_bid_id,),
        )
        docs: List[Dict[str, Any]] = []
        for dr in cur.fetchall():
            d_id, d_name, d_type, d_pages, d_text, d_bytes = dr
            if not d_text and d_bytes:
                d_text, d_pages = extract_document_text(bytes(d_bytes), d_name)
                cur.execute(
                    'UPDATE "BidDocuments" SET extracted_text = %s, page_count = %s WHERE id = %s;',
                    (d_text[:250000], d_pages, d_id),
                )
            docs.append(
                {
                    "id": d_id,
                    "document_name": d_name,
                    "document_type": d_type,
                    "page_count": d_pages or 0,
                    "extracted_text": d_text or "",
                }
            )

    profile = _load_hwb_capability_profile(conn)
    signals = _deterministic_signal_scan(bid_row, docs)
    review = _call_gemini_structured_review(bid_row, docs, profile, signals)
    if not review:
        review = _build_deterministic_fallback_review(bid_row, docs, signals)

    verdict = str(review.get("verdict") or "CONDITIONAL GO").upper()[:32]
    fit_score = int(max(0, min(100, int(review.get("fit_score") or 0))))
    summary_line = (
        f"[{verdict} | Fit {fit_score}/100 | {len(docs)} Docs] "
        f"{str(review.get('executive_summary') or '').strip()}"
    )

    with conn.cursor() as cur:
        cur.execute(
            'SELECT ai_review_json FROM "InstitutionalBids" WHERE id = %s;',
            (institutional_bid_id,),
        )
        prev_row = cur.fetchone()
        if prev_row and isinstance(prev_row[0], dict) and "_bid_execution" in prev_row[0]:
            review["_bid_execution"] = prev_row[0]["_bid_execution"]

        cur.execute(
            """
            UPDATE "InstitutionalBids"
            SET go_no_go = %s,
                fit_score = %s,
                ai_review_json = %s::jsonb,
                compliance_summary = %s,
                source_attachment_count = %s,
                review_updated_at = CURRENT_TIMESTAMP,
                updated_at = CURRENT_TIMESTAMP
            WHERE id = %s;
            """,
            (
                verdict,
                fit_score,
                json.dumps(review),
                summary_line,
                len(docs),
                institutional_bid_id,
            ),
        )
    conn.commit()
    return review
