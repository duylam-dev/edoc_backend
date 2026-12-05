from datetime import date, datetime, timedelta
import json
import threading

from sqlalchemy import Date, DateTime, delete, func, select, text
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.core.minio_client import (
    HybridStorageService,
    get_minio,
    load_system_settings_map,
    save_system_settings,
    sync_storage_from_db,
)
from app.core.security import hash_password
from app.core.timezone import vn_now
from app.models.auth import AuditLog, Permission, Role, RolePermission, User
from app.models.catalog import CatalogItem
from app.models.documents import (
    ArchiveRecord,
    DocumentFile,
    DocumentLoan,
    IncomingDocument,
    InternalDocument,
    OutgoingDocument,
    SealRegister,
)
from app.models.epayment import (
    EPaymentMonthlyLog,
    EPaymentRecurringItem,
    EPaymentVendor,
    EPaymentVendorAccount,
    EPaymentVoucher,
)

BACKUP_SETTING_KEYS = (
    "backup_enabled",
    "backup_hour",
    "backup_interval_days",
    "backup_last_date",
    "backup_last_at",
    "backup_last_file_id",
    "backup_last_filename",
    "backup_last_size",
    "backup_last_status",
    "backup_last_error",
    "backup_last_total_rows",
    "restore_last_at",
    "restore_last_source",
    "restore_last_filename",
    "restore_last_status",
    "restore_last_error",
    "restore_last_total_rows",
    "restore_last_counts_json",
)

BACKUP_TABLES: tuple[tuple[str, type, set[str]], ...] = (
    ("roles", Role, set()),
    ("permissions", Permission, set()),
    ("role_permissions", RolePermission, set()),
    ("users", User, {"password_hash"}),
    ("catalog_items", CatalogItem, set()),
    ("incoming_documents", IncomingDocument, set()),
    ("outgoing_documents", OutgoingDocument, set()),
    ("internal_documents", InternalDocument, set()),
    ("archive_records", ArchiveRecord, set()),
    ("document_loans", DocumentLoan, set()),
    ("seal_registers", SealRegister, set()),
    ("document_files", DocumentFile, set()),
    ("epayment_vendors", EPaymentVendor, set()),
    ("epayment_vendor_accounts", EPaymentVendorAccount, set()),
    ("epayment_recurring_items", EPaymentRecurringItem, set()),
    ("epayment_monthly_logs", EPaymentMonthlyLog, set()),
    ("epayment_vouchers", EPaymentVoucher, set()),
    ("audit_logs", AuditLog, set()),
)

BACKUP_PREFIX = "edoc_archive_backup_"
BACKUP_SUBFOLDER = "Backups"
_backup_run_lock = threading.Lock()
_active_job_lock = threading.Lock()
_active_job: dict[str, object] = {
    "running": False,
    "job_type": "",
    "detail": "",
    "started_at": "",
}


def _set_active_job(running: bool, job_type: str = "", detail: str = "") -> None:
    with _active_job_lock:
        _active_job["running"] = running
        _active_job["job_type"] = job_type if running else ""
        _active_job["detail"] = detail if running else ""
        _active_job["started_at"] = vn_now().isoformat() if running else ""


def _get_active_job() -> dict[str, object]:
    with _active_job_lock:
        return dict(_active_job)


def _compute_next_run(
    enabled: bool,
    gdrive_ready: bool,
    hour: int,
    interval_days: int,
    last_date: str,
) -> tuple[str, bool]:
    if not (enabled and gdrive_ready):
        return "", False
    now = vn_now()
    today = now.date()
    due_date = today
    if last_date:
        try:
            last_d = date.fromisoformat(last_date)
            candidate = last_d + timedelta(days=interval_days)
            due_date = candidate if candidate > today else today
        except ValueError:
            due_date = today
    due_dt = datetime(due_date.year, due_date.month, due_date.day, hour, 0, tzinfo=now.tzinfo)
    due_now = due_date <= today and now.hour >= hour
    return due_dt.isoformat(), due_now


def _get_db_summary_counts(db: Session) -> dict[str, int]:
    # Single SQL round-trip for all 18 tables instead of 18 sequential COUNT queries
    exprs = ", ".join(
        f"(SELECT COUNT(*) FROM `{model.__tablename__}`) AS `{key}`"
        for key, model, _ in BACKUP_TABLES
    )
    row = db.execute(text(f"SELECT {exprs}")).mappings().one()
    return {key: int(row[key] or 0) for key, _, _ in BACKUP_TABLES}


def _get_backup_history(db: Session, limit: int = 15) -> list[dict]:
    rows = db.scalars(
        select(AuditLog)
        .where(AuditLog.resource_type == "backup")
        .order_by(AuditLog.id.desc())
        .limit(limit)
    ).all()
    return [
        {
            "id": r.id,
            "created_at": r.created_at.isoformat() if r.created_at else "",
            "username": r.username,
            "action": r.action,
            "resource_id": r.resource_id,
            "detail_json": r.detail_json or {},
            "ip_address": r.ip_address,
        }
        for r in rows
    ]


def record_restore_status(
    db: Session,
    *,
    source: str,
    filename: str,
    status: str,
    error: str = "",
    counts: dict[str, int] | None = None,
) -> None:
    now = vn_now()
    clean_counts = counts or {}
    total_rows = sum(int(v) for v in clean_counts.values())
    save_system_settings(
        db,
        {
            "restore_last_at": now.isoformat(),
            "restore_last_source": source,
            "restore_last_filename": filename[:255],
            "restore_last_status": status,
            "restore_last_error": error[:500],
            "restore_last_total_rows": str(total_rows),
            "restore_last_counts_json": json.dumps(clean_counts, ensure_ascii=False),
        },
    )


def _serialize_value(val):
    if isinstance(val, (datetime, date)):
        return val.isoformat()
    return val


def _dump_model_rows(db: Session, model: type, exclude_cols: set[str]) -> list[dict]:
    pk_col = next(iter(model.__table__.primary_key.columns))
    rows = db.scalars(select(model).order_by(pk_col.asc())).all()
    cols = [c.name for c in model.__table__.columns if c.name not in exclude_cols]
    return [{col: _serialize_value(getattr(row, col)) for col in cols} for row in rows]


def build_full_backup_payload(db: Session) -> dict:
    """Serialize all application tables into a single JSON-compatible snapshot."""
    tables: dict[str, list[dict]] = {}
    counts: dict[str, int] = {}
    for key, model, excluded in BACKUP_TABLES:
        rows = _dump_model_rows(db, model, excluded)
        tables[key] = rows
        counts[key] = len(rows)

    now = vn_now()
    return {
        "app": "eDocArchive MDT",
        "schema_version": 1,
        "exported_at": now.isoformat(),
        "export_date": now.date().isoformat(),
        "counts": counts,
        "tables": tables,
    }


def serialize_full_backup_bytes(db: Session) -> tuple[str, bytes]:
    payload = build_full_backup_payload(db)
    filename = f"{BACKUP_PREFIX}{payload['export_date']}.json"
    raw = json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8")
    return filename, raw


def get_backup_status(db: Session, storage_svc=None) -> dict:
    svc = storage_svc or get_minio()
    if isinstance(svc, HybridStorageService):
        sync_storage_from_db(db, svc)
        gdrive_ready = svc.gdrive.is_configured
    else:
        gdrive_ready = False

    cfg = load_system_settings_map(db, BACKUP_SETTING_KEYS)
    enabled_raw = cfg.get("backup_enabled")
    enabled = (enabled_raw != "0") if enabled_raw is not None else gdrive_ready

    try:
        hour = int(cfg.get("backup_hour", "2"))
        if not 0 <= hour <= 23:
            hour = 2
    except ValueError:
        hour = 2

    try:
        interval_days = int(cfg.get("backup_interval_days", "1"))
        if not 1 <= interval_days <= 365:
            interval_days = 1
    except ValueError:
        interval_days = 1

    try:
        last_size = int(cfg.get("backup_last_size", "0") or 0)
    except ValueError:
        last_size = 0

    try:
        last_total_rows = int(cfg.get("backup_last_total_rows", "0") or 0)
    except ValueError:
        last_total_rows = 0

    try:
        restore_total_rows = int(cfg.get("restore_last_total_rows", "0") or 0)
    except ValueError:
        restore_total_rows = 0

    restore_counts: dict[str, int] = {}
    raw_restore_counts = cfg.get("restore_last_counts_json", "")
    if raw_restore_counts:
        try:
            parsed_counts = json.loads(raw_restore_counts)
            if isinstance(parsed_counts, dict):
                restore_counts = {str(k): int(v) for k, v in parsed_counts.items()}
        except (ValueError, TypeError):
            restore_counts = {}

    last_date = cfg.get("backup_last_date", "")
    next_run_at, due_now = _compute_next_run(
        enabled, gdrive_ready, hour, interval_days, last_date
    )

    return {
        "enabled": enabled,
        "hour": hour,
        "interval_days": interval_days,
        "gdrive_ready": gdrive_ready,
        "folder_name": f"{svc.gdrive.root_folder_name}/{BACKUP_SUBFOLDER}"
        if isinstance(svc, HybridStorageService)
        else BACKUP_SUBFOLDER,
        "last_date": last_date,
        "last_at": cfg.get("backup_last_at", ""),
        "last_file_id": cfg.get("backup_last_file_id", ""),
        "last_filename": cfg.get("backup_last_filename", ""),
        "last_size": last_size,
        "last_total_rows": last_total_rows,
        "last_status": cfg.get("backup_last_status", ""),
        "last_error": cfg.get("backup_last_error", ""),
        "next_run_at": next_run_at,
        "due_now": due_now,
        "active_job": _get_active_job(),
        "restore_last_at": cfg.get("restore_last_at", ""),
        "restore_last_source": cfg.get("restore_last_source", ""),
        "restore_last_filename": cfg.get("restore_last_filename", ""),
        "restore_last_status": cfg.get("restore_last_status", ""),
        "restore_last_error": cfg.get("restore_last_error", ""),
        "restore_last_total_rows": restore_total_rows,
        "restore_last_counts": restore_counts,
        "db_counts": _get_db_summary_counts(db),
        "history": _get_backup_history(db),
    }


def run_gdrive_full_backup(
    db: Session,
    storage_svc: HybridStorageService | None = None,
    trigger: str = "manual",
) -> dict:
    """Create full JSON backup, upload to Google Drive Backups/, and delete old backup files."""
    with _backup_run_lock:
        _set_active_job(True, "backup", "Đang xuất JSON & tải lên Google Drive...")
        try:
            svc = storage_svc or get_minio()
            sync_storage_from_db(db, svc)
            gdrive = svc.gdrive
            if not gdrive.is_configured:
                raise RuntimeError("Chưa kết nối Google Drive. Hãy ủy quyền Gmail trước.")

            cfg = load_system_settings_map(db, BACKUP_SETTING_KEYS)
            prev_file_id = cfg.get("backup_last_file_id", "")

            payload = build_full_backup_payload(db)
            filename = f"{BACKUP_PREFIX}{payload['export_date']}.json"
            raw_bytes = json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8")
            total_rows = sum(int(v) for v in payload["counts"].values())
            object_key = f"{BACKUP_SUBFOLDER}/{filename}"

            try:
                new_file_id = gdrive.upload_bytes(
                    object_key, raw_bytes, content_type="application/json"
                )
                # Delete all older daily JSON backups so only the newest file stays on Drive
                stale_ids: set[str] = set()
                if prev_file_id and prev_file_id != new_file_id:
                    stale_ids.add(prev_file_id)
                try:
                    for item in gdrive.list_folder_files([BACKUP_SUBFOLDER]):
                        fid = item.get("id", "")
                        fname = item.get("name", "")
                        if fid and fid != new_file_id and fname.startswith(BACKUP_PREFIX):
                            stale_ids.add(fid)
                except Exception:
                    pass

                for old_id in stale_ids:
                    try:
                        gdrive.delete_object(old_id)
                    except Exception:
                        pass

                now = vn_now()
                save_system_settings(
                    db,
                    {
                        "backup_enabled": cfg.get("backup_enabled", "1"),
                        "backup_last_date": now.date().isoformat(),
                        "backup_last_at": now.isoformat(),
                        "backup_last_file_id": new_file_id,
                        "backup_last_filename": filename,
                        "backup_last_size": str(len(raw_bytes)),
                        "backup_last_total_rows": str(total_rows),
                        "backup_last_status": "ok",
                        "backup_last_error": "",
                    },
                )
                db.add(
                    AuditLog(
                        username="system" if trigger == "scheduled" else "admin",
                        action="AUTO_BACKUP_GDRIVE" if trigger == "scheduled" else "MANUAL_BACKUP_GDRIVE",
                        resource_type="backup",
                        resource_id=new_file_id,
                        detail_json={
                            "filename": filename,
                            "size": len(raw_bytes),
                            "total_rows": total_rows,
                        },
                        ip_address="scheduler" if trigger == "scheduled" else "",
                    )
                )
                db.commit()
            except Exception as exc:
                db.rollback()
                now = vn_now()
                save_system_settings(
                    db,
                    {
                        "backup_last_at": now.isoformat(),
                        "backup_last_status": "error",
                        "backup_last_error": str(exc)[:500],
                    },
                )
                db.add(
                    AuditLog(
                        username="system" if trigger == "scheduled" else "admin",
                        action="BACKUP_RUN_ERROR",
                        resource_type="backup",
                        resource_id=filename,
                        detail_json={"error": str(exc)[:500], "trigger": trigger},
                        ip_address="scheduler" if trigger == "scheduled" else "",
                    )
                )
                db.commit()
                raise

            return get_backup_status(db, svc)
        finally:
            _set_active_job(False)


def run_due_daily_backup(db: Session, storage_svc: HybridStorageService | None = None) -> bool:
    """Run scheduled backup when enabled, Drive configured, interval elapsed, and hour reached."""
    svc = storage_svc or get_minio()
    sync_storage_from_db(db, svc)
    if not svc.gdrive.is_configured:
        return False

    status = get_backup_status(db, svc)
    if not status["enabled"]:
        return False

    now = vn_now()
    today_date = now.date()
    if status["last_date"]:
        try:
            last_d = date.fromisoformat(status["last_date"])
            if (today_date - last_d).days < status["interval_days"]:
                return False
        except ValueError:
            pass
    if now.hour < status["hour"]:
        return False

    # Throttle repeated error retries within 30 minutes
    if status["last_status"] == "error" and status["last_at"]:
        try:
            last_dt = datetime.fromisoformat(status["last_at"])
            if (now - last_dt).total_seconds() < 1800:
                return False
        except ValueError:
            pass

    run_gdrive_full_backup(db, svc, trigger="scheduled")
    return True


def _deserialize_column_value(col, val):
    if val is None:
        return None
    if isinstance(col.type, DateTime):
        if isinstance(val, datetime):
            return val
        if isinstance(val, str) and val.strip():
            return datetime.fromisoformat(val.strip())
        return None
    if isinstance(col.type, Date):
        if isinstance(val, date) and not isinstance(val, datetime):
            return val
        if isinstance(val, str) and val.strip():
            return date.fromisoformat(val.strip()[:10])
        return None
    return val


def _validate_backup_payload(payload: dict) -> dict[str, list[dict]]:
    if not isinstance(payload, dict) or not isinstance(payload.get("tables"), dict):
        raise ValueError("File JSON không đúng cấu trúc sao lưu của eDocArchive (thiếu mục tables)")
    tables = payload["tables"]
    known_keys = {k for k, _, _ in BACKUP_TABLES}
    if not (known_keys & set(tables.keys())):
        raise ValueError("File JSON không chứa bảng dữ liệu hợp lệ nào của eDocArchive")
    for k, rows in tables.items():
        if k in known_keys and not isinstance(rows, list):
            raise ValueError(f"Dữ liệu bảng '{k}' trong file JSON không hợp lệ")
    return tables


def restore_full_backup_payload(db: Session, payload: dict) -> dict[str, int]:
    """Safely wipe and restore all application tables from a JSON backup snapshot."""
    tables_data = _validate_backup_payload(payload)
    settings = get_settings()

    # Preserve existing user password hashes by username before clearing
    existing_users = db.execute(select(User.username, User.password_hash)).all()
    password_map = {uname: phash for uname, phash in existing_users if phash}
    fallback_admin_hash = hash_password(settings.SEED_DEFAULT_ADMIN_PASSWORD)
    fallback_user_hash = hash_password(settings.SEED_DEFAULT_VANTHU_PASSWORD)

    with _backup_run_lock:
        _set_active_job(True, "restore", "Đang khôi phục các bảng dữ liệu từ JSON...")
        try:
            # 1. Delete children -> parents cleanly
            # Clear self-referential advance_voucher_id before deleting vouchers
            db.query(EPaymentVoucher).update(
                {EPaymentVoucher.advance_voucher_id: None}, synchronize_session=False
            )
            for _, model, _ in reversed(BACKUP_TABLES):
                db.execute(delete(model))
            db.flush()

            restored_counts: dict[str, int] = {}
            is_mysql = db.bind is not None and db.bind.dialect.name == "mysql"

            # 2. Insert parents -> children preserving IDs
            for key, model, excluded in BACKUP_TABLES:
                raw_rows = tables_data.get(key)
                if not isinstance(raw_rows, list) or len(raw_rows) == 0:
                    restored_counts[key] = 0
                    continue

                rows_to_insert = [r for r in raw_rows if isinstance(r, dict)]
                if not rows_to_insert:
                    restored_counts[key] = 0
                    continue

                cols_by_name = {
                    c.name: c for c in model.__table__.columns if c.name not in excluded
                }
                pk_col = next(iter(model.__table__.primary_key.columns))

                if model is EPaymentVoucher:
                    # Flush advance/standalone vouchers before rows linking advance_voucher_id
                    first_pass = [r for r in rows_to_insert if not r.get("advance_voucher_id")]
                    second_pass = [r for r in rows_to_insert if r.get("advance_voucher_id")]
                    ordered_batches = [first_pass, second_pass]
                else:
                    ordered_batches = [rows_to_insert]

                inserted_count = 0
                for batch in ordered_batches:
                    for raw in batch:
                        kwargs = {}
                        for col_name, col in cols_by_name.items():
                            if col_name in raw:
                                kwargs[col_name] = _deserialize_column_value(col, raw[col_name])
                        if model is User:
                            uname = str(kwargs.get("username", ""))
                            if uname in password_map:
                                kwargs["password_hash"] = password_map[uname]
                            else:
                                kwargs["password_hash"] = (
                                    fallback_admin_hash if uname == "admin" else fallback_user_hash
                                )
                        db.add(model(**kwargs))
                        inserted_count += 1
                    db.flush()

                restored_counts[key] = inserted_count

                if is_mysql and rows_to_insert:
                    max_id = db.scalar(select(func.max(pk_col))) or 0
                    db.execute(
                        text(f"ALTER TABLE `{model.__tablename__}` AUTO_INCREMENT = {int(max_id) + 1}")
                    )

            db.commit()
            return restored_counts
        except Exception:
            db.rollback()
            raise
        finally:
            _set_active_job(False)


def restore_from_gdrive_backup(
    db: Session,
    storage_svc: HybridStorageService | None = None,
    file_id: str | None = None,
) -> tuple[str, dict[str, int]]:
    """Download the latest backup JSON from Google Drive and restore the database."""
    _set_active_job(True, "restore", "Đang tải bản sao lưu từ Google Drive...")
    try:
        svc = storage_svc or get_minio()
        sync_storage_from_db(db, svc)
        gdrive = svc.gdrive
        if not gdrive.is_configured:
            raise RuntimeError("Chưa kết nối Google Drive.")

        target_id = (file_id or "").strip()
        target_name = ""
        if not target_id:
            # Always look up the actual latest backup file currently on Google Drive first
            # so a stale backup_last_file_id (e.g. replaced by another instance) never 404s.
            files = [
                f
                for f in gdrive.list_folder_files([BACKUP_SUBFOLDER])
                if str(f.get("name", "")).startswith(BACKUP_PREFIX)
            ]
            files.sort(
                key=lambda f: (str(f.get("name", "")), str(f.get("modifiedTime", ""))),
                reverse=True,
            )
            if files:
                target_id = files[0]["id"]
                target_name = files[0]["name"]
            else:
                cfg = load_system_settings_map(db, BACKUP_SETTING_KEYS)
                target_id = cfg.get("backup_last_file_id", "")
                target_name = cfg.get("backup_last_filename", "")

        if not target_id:
            raise RuntimeError(
                "Không tìm thấy file sao lưu JSON nào trong thư mục Backups trên Google Drive"
            )

        obj = gdrive.get_object(target_id)
        buf = bytearray()
        try:
            for chunk in obj.stream(64 * 1024):
                buf.extend(chunk)
        finally:
            obj.close()
            obj.release_conn()

        payload = json.loads(bytes(buf).decode("utf-8"))
        counts = restore_full_backup_payload(db, payload)
        return target_name or str(payload.get("export_date", target_id)), counts
    finally:
        _set_active_job(False)

