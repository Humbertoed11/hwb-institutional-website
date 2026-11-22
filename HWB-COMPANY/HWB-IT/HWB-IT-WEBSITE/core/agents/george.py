"""
SigmaFidelity George Agent (Federal Bridge)
Version: 2.0.0 (PostgreSQL InstitutionalBids Parity)

Delegates federal SAM.gov opportunity ingestion and entity status checks
directly to scripts/sam_gov_sync.py using PostgreSQL and chmod 600 .env secrets.
"""

import os
from typing import Any, Dict, Optional

from core.agents.base import SigmaAgent
from scripts.sam_gov_sync import run_sam_sync


class GeorgeAgent(SigmaAgent):
    def __init__(self, db_url: Optional[str] = None) -> None:
        super().__init__(agent_id="George", db_url=db_url)
        self.api_endpoint = "https://api.sam.gov/opportunities/v2/search"
        self.naics_codes = ["561720", "561210"]

    def execute(self, task_data: Dict[str, Any]) -> bool:
        task_id = str(task_data.get("task_id", "MANUAL"))
        payload = task_data.get("payload") or {}
        days = int(payload.get("days", 60))
        return self.sync_sam(task_id=task_id, days=days)

    def get_api_key(self) -> Optional[str]:
        return os.getenv("SAM_API_KEY")

    def sync_sam(
        self,
        task_id: str = "MANUAL",
        state: Optional[str] = "TX",
        days: int = 60,
    ) -> bool:
        self.log_telemetry(
            task_id,
            "SAM_SYNC",
            "RUNNING",
            data={"state": state or "TX", "days": days},
        )
        result = run_sam_sync(days=days, send_telegram=True)
        if result.get("status") == "success":
            self.log_telemetry(task_id, "SAM_SYNC", "SUCCESS", data=result)
            return True
        self.log_telemetry(
            task_id,
            "SAM_SYNC",
            "FAILED",
            error=str(result.get("reason", "unknown_error")),
        )
        return False
