"""
HWB Cleaning Services LLC - Azure Container Apps Scheduled Job Runner (BUG-196)

Runs scheduled cloud sync jobs against Live Azure PostgreSQL (sigmajan-server)
with a PostgreSQL advisory lock, Backoffice ActivityLog recording, and a single
1-line Telegram completion summary to CEO Humberto Dominguez.
"""

import argparse
import os
import subprocess
import sys
import time
from typing import Dict, List, Tuple

import psycopg2
import requests

LOCK_KEYS: Dict[str, int] = {
    "daycare": 196001,
    "daily-bids": 196002,
}

APP_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))


def _get_db_url() -> str:
    url = (os.getenv("DATABASE_URL") or "").strip()
    if not url:
        raise RuntimeError("DATABASE_URL is not configured.")
    return url


def _send_telegram_summary(message: str) -> None:
    if os.getenv("SIGMA_TESTING_MODE") == "1":
        return
    token = (os.getenv("TELEGRAM_BOT_TOKEN") or "").strip()
    raw_ids = (
        os.getenv("TELEGRAM_CEO_CHAT_ID")
        or os.getenv("TELEGRAM_CHAT_ID")
        or os.getenv("TELEGRAM_ALLOWED_CHAT_IDS")
        or ""
    ).strip()
    if not token or not raw_ids:
        print("[CLOUD-JOB] Telegram summary skipped (token/chat_id unset).", flush=True)
        return
    chat_ids = [c.strip() for c in raw_ids.split(",") if c.strip()][:1]
    for cid in chat_ids:
        try:
            requests.post(
                f"https://api.telegram.org/bot{token}/sendMessage",
                json={"chat_id": cid, "text": message},
                timeout=15,
            )
        except Exception as exc:
            print(f"[CLOUD-JOB] Telegram receipt warning: {exc}", flush=True)


def _log_activity(conn: psycopg2.extensions.connection, summary: str) -> None:
    try:
        with conn.cursor() as cur:
            cur.execute(
                'INSERT INTO "ActivityLog" (date, activity_name, hours, category) '
                "VALUES (CURRENT_DATE, %s, 0.05, 'Cloud Scheduled Job');",
                (summary[:250],),
            )
        conn.commit()
    except Exception as exc:
        conn.rollback()
        print(f"[CLOUD-JOB] ActivityLog write warning: {exc}", flush=True)


def _run_subprocess(
    label: str, cmd: List[str], timeout_sec: int = 900
) -> Tuple[str, bool, str]:
    t0 = time.time()
    print(f"[CLOUD-JOB] Starting {label}: {' '.join(cmd)}", flush=True)
    try:
        res = subprocess.run(
            cmd,
            cwd=APP_ROOT,
            capture_output=True,
            text=True,
            timeout=timeout_sec,
            check=False,
        )
        elapsed = time.time() - t0
        lines = [ln.strip() for ln in (res.stdout or "").splitlines() if ln.strip()]
        tail = lines[-1][:140] if lines else f"rc={res.returncode}"
        if res.stdout:
            print(res.stdout[-1200:], flush=True)
        if res.stderr:
            print(res.stderr[-600:], flush=True)
        ok = res.returncode == 0
        print(f"[CLOUD-JOB] Finished {label} ok={ok} ({elapsed:.1f}s)", flush=True)
        return label, ok, tail
    except Exception as exc:
        print(f"[CLOUD-JOB] Error in {label}: {exc}", flush=True)
        return label, False, str(exc)[:120]


def _run_campaign_inbox_sync() -> Tuple[str, bool, str]:
    sys.path.insert(0, APP_ROOT)
    try:
        from blueprints.crm_api import sync_campaign_bounces_from_graph

        conn = psycopg2.connect(_get_db_url())
        try:
            result = sync_campaign_bounces_from_graph(conn, force=True)
            msg = str(result)[:120] if result is not None else "synced"
            print(f"[CLOUD-JOB] Campaign inbox sync ok: {msg}", flush=True)
            return "CampaignInbox", True, msg
        finally:
            conn.close()
    except Exception as exc:
        print(f"[CLOUD-JOB] Campaign inbox sync warning: {exc}", flush=True)
        return "CampaignInbox", False, str(exc)[:120]


def run_job(mode: str) -> int:
    db_url = _get_db_url()
    lock_key = LOCK_KEYS[mode]
    lock_conn = psycopg2.connect(db_url)
    lock_conn.autocommit = True

    with lock_conn.cursor() as cur:
        cur.execute("SELECT pg_try_advisory_lock(%s);", (lock_key,))
        acquired = bool(cur.fetchone()[0])

    if not acquired:
        print(f"[CLOUD-JOB] Lock {lock_key} busy; skipping duplicate {mode} run.", flush=True)
        lock_conn.close()
        return 0

    t0 = time.time()
    results: List[Tuple[str, bool, str]] = []
    try:
        py = sys.executable
        if mode == "daycare":
            results.append(
                _run_subprocess(
                    "DaycareSync",
                    [py, "scripts/daycare_registry_sync.py", "--force"],
                    timeout_sec=1200,
                )
            )
            results.append(
                _run_subprocess(
                    "DaycareEnrich",
                    [
                        py,
                        "scripts/enrich_daycare_contacts.py",
                        "--limit",
                        "100",
                        "--min-capacity",
                        "50",
                        "--no-telegram",
                    ],
                    timeout_sec=900,
                )
            )
        elif mode == "daily-bids":
            results.append(
                _run_subprocess(
                    "SAM.gov",
                    [py, "scripts/sam_gov_sync.py", "--days", "60"],
                    timeout_sec=600,
                )
            )
            results.append(
                _run_subprocess(
                    "TexasESBD",
                    [py, "scripts/texas_esbd_sync.py"],
                    timeout_sec=600,
                )
            )
            results.append(
                _run_subprocess(
                    "PortalMail",
                    [py, "scripts/outlook_portal_bid_monitor.py", "--days", "14"],
                    timeout_sec=600,
                )
            )
            results.append(
                _run_subprocess(
                    "GCBids",
                    [py, "scripts/gc_bids_sync.py", "--live-only", "--days", "21"],
                    timeout_sec=600,
                )
            )
            results.append(_run_campaign_inbox_sync())

        elapsed = time.time() - t0
        passed = sum(1 for _, ok, _ in results if ok)
        total = len(results)
        detail = " | ".join(
            f"{lbl}:{'OK' if ok else 'ERR'}" for lbl, ok, _ in results
        )
        summary = (
            f"Azure Cloud Job [{mode}] {passed}/{total} OK "
            f"({elapsed:.0f}s) - {detail}"
        )
        print(f"[CLOUD-JOB] {summary}", flush=True)

        log_conn = psycopg2.connect(db_url)
        try:
            _log_activity(log_conn, summary)
        finally:
            log_conn.close()

        _send_telegram_summary(summary)
        return 0 if passed == total else 1
    finally:
        try:
            with lock_conn.cursor() as cur:
                cur.execute("SELECT pg_advisory_unlock(%s);", (lock_key,))
        finally:
            lock_conn.close()


def main() -> int:
    parser = argparse.ArgumentParser(description="HWB Azure Scheduled Job Runner")
    parser.add_argument(
        "--mode",
        default=os.getenv("HWB_JOB_MODE", ""),
        choices=sorted(LOCK_KEYS.keys()),
    )
    args = parser.parse_args()
    return run_job(args.mode)


if __name__ == "__main__":
    raise SystemExit(main())
