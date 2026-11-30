"""Reconcile PostgreSQL chunk rows with the vector index.

Run from backend (one batch, cron-friendly):

    python scripts/reconcile_index.py
    python scripts/reconcile_index.py --limit 100 --grace-seconds 0 --document <uuid>

Prints a JSON stats object for logging; the retried counter flags rows that
still need attention on the next run.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import uuid
from pathlib import Path

BACKEND = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BACKEND))

os.environ.setdefault("SECRET_KEY", "reconcile-only-secret-key-1234567890")

from app.db.session import SessionLocal  # noqa: E402
from app.services.index_reconciliation import reconcile_index  # noqa: E402


def main() -> int:
    parser = argparse.ArgumentParser(description="Reconcile index outbox")
    parser.add_argument("--limit", type=int, default=None)
    parser.add_argument("--grace-seconds", type=int, default=None)
    parser.add_argument("--document", type=str, default=None)
    args = parser.parse_args()

    document_id = uuid.UUID(args.document) if args.document else None
    db = SessionLocal()
    try:
        stats = reconcile_index(
            db,
            limit=args.limit,
            grace_seconds=args.grace_seconds,
            document_id=document_id,
        )
    finally:
        db.close()
    print(json.dumps(stats, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
