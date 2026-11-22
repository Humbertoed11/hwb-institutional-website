"""
SigmaFidelity Federal Bridge: SAM.gov Sync Wrapper
Version: 2.0.0 (PostgreSQL InstitutionalBids Parity)

Thin compatibility wrapper delegating directly to scripts/sam_gov_sync.py.
"""

import os
import sys

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
if SCRIPT_DIR not in sys.path:
    sys.path.insert(0, SCRIPT_DIR)

from sam_gov_sync import main

if __name__ == "__main__":
    main()
