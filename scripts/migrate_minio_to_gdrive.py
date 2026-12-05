#!/usr/bin/env python3
"""Migrate existing document_files between MinIO and Google Drive safely & idempotently."""

from __future__ import annotations

import argparse
from pathlib import Path
import sys

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from sqlalchemy import select  # noqa: E402

from app.core.config import get_settings  # noqa: E402
from app.core.database import SessionLocal  # noqa: E402
from app.core.gdrive_client import GDRIVE_BUCKET, GDriveStorageService  # noqa: E402
from app.core.minio_client import (  # noqa: E402
    HybridStorageService,
    MinioStorageService,
    migrate_storage_files,
)
from app.models.documents import DocumentFile  # noqa: E402


def migrate_all(
    dry_run: bool = False,
    delete_minio: bool = False,
    direction: str = "minio_to_gdrive",
    minio_svc: MinioStorageService | None = None,
    gdrive_svc: GDriveStorageService | None = None,
    db_factory=SessionLocal,
) -> tuple[int, int, int]:
    """Return (migrated, skipped, failed)."""
    settings = get_settings()
    hybrid = HybridStorageService()
    if minio_svc is not None:
        hybrid._minio = minio_svc
    if gdrive_svc is not None:
        hybrid._gdrive = gdrive_svc

    db = db_factory()
    try:
        if dry_run:
            rows = db.scalars(select(DocumentFile).order_by(DocumentFile.id.asc())).all()
            migrated = 0
            skipped = 0
            to_gdrive = direction == "minio_to_gdrive"
            for idx, doc in enumerate(rows, start=1):
                is_gd = (doc.bucket or "").strip().lower() == GDRIVE_BUCKET
                if (to_gdrive and is_gd) or (not to_gdrive and not is_gd):
                    skipped += 1
                    continue
                bkt = doc.bucket or settings.MINIO_BUCKET
                print(f"[DRY-RUN {idx}/{len(rows)}] #{doc.id} {bkt}/{doc.object_key} ({doc.size_bytes} B)")
                migrated += 1
            print(f"Ket qua: migrated={migrated}, skipped={skipped}, failed=0")
            return migrated, skipped, 0

        if direction == "minio_to_gdrive":
            about = hybrid.gdrive.get_about()
            print(f"Ket noi Google Drive OK: {about.get('user', {}).get('emailAddress', 'unknown')}")

        migrated, skipped, failed = migrate_storage_files(
            db, hybrid, direction=direction, delete_source=delete_minio
        )
        print(f"Ket qua: migrated={migrated}, skipped={skipped}, failed={failed}")
        return migrated, skipped, failed
    finally:
        db.close()


def main() -> int:
    parser = argparse.ArgumentParser(description="Migrate document_files between MinIO and Google Drive")
    parser.add_argument("--dry-run", action="store_true", help="List files without uploading")
    parser.add_argument(
        "--direction",
        choices=("minio_to_gdrive", "gdrive_to_minio"),
        default="minio_to_gdrive",
    )
    parser.add_argument(
        "--delete-minio",
        action="store_true",
        help="Delete source objects after ALL files migrate cleanly",
    )
    args = parser.parse_args()

    _, _, failed = migrate_all(
        dry_run=args.dry_run, delete_minio=args.delete_minio, direction=args.direction
    )
    return 1 if failed > 0 else 0


if __name__ == "__main__":
    raise SystemExit(main())
