from io import BytesIO
import time
from typing import BinaryIO

from minio import Minio
from minio.commonconfig import CopySource
from minio.error import S3Error
import urllib3

from app.core.config import get_settings
from app.core.gdrive_client import GDRIVE_BUCKET, GDriveStorageService


class MinioStorageService:
    """Service wrapper around MinIO S3-compatible object storage."""

    def __init__(self) -> None:
        settings = get_settings()
        self.bucket = settings.MINIO_BUCKET
        http_client = urllib3.PoolManager(
            timeout=urllib3.Timeout(connect=1.5, read=20.0),
            retries=False,
        )
        self.client = Minio(
            settings.MINIO_ENDPOINT,
            access_key=settings.MINIO_ACCESS_KEY,
            secret_key=settings.MINIO_SECRET_KEY,
            secure=settings.MINIO_SECURE,
            http_client=http_client,
        )

    def ensure_bucket(self) -> None:
        if not self.client.bucket_exists(self.bucket):
            self.client.make_bucket(self.bucket)

    def health_check(self) -> bool:
        try:
            self.client.bucket_exists(self.bucket)
            return True
        except Exception:
            return False

    def upload_bytes(
        self,
        object_key: str,
        data: bytes,
        content_type: str = "application/octet-stream",
    ) -> str:
        self.ensure_bucket()
        stream = BytesIO(data)
        self.client.put_object(
            bucket_name=self.bucket,
            object_name=object_key,
            data=stream,
            length=len(data),
            content_type=content_type,
        )
        return object_key

    def upload_stream(
        self,
        object_key: str,
        stream: BinaryIO,
        length: int,
        content_type: str = "application/octet-stream",
    ) -> str:
        self.ensure_bucket()
        self.client.put_object(
            bucket_name=self.bucket,
            object_name=object_key,
            data=stream,
            length=length,
            content_type=content_type,
        )
        return object_key

    def get_object(self, object_key: str):
        """Return an HTTPResponse-like stream; caller must close & release_conn."""
        return self.client.get_object(self.bucket, object_key)

    def copy_object(self, src_key: str, dst_key: str) -> str:
        self.ensure_bucket()
        self.client.copy_object(
            self.bucket,
            dst_key,
            CopySource(self.bucket, src_key),
        )
        return dst_key

    def delete_object(self, object_key: str) -> None:
        try:
            self.client.remove_object(self.bucket, object_key)
        except S3Error:
            pass


class HybridStorageService:
    """Routes writes to the configured primary backend and reads/deletes by file bucket."""

    def __init__(self) -> None:
        settings = get_settings()
        self.backend_name = (settings.STORAGE_BACKEND or "minio").strip().lower()
        self._gdrive_overrides: dict[str, str] = {}
        self._minio: MinioStorageService | None = None
        self._gdrive: GDriveStorageService | None = None

    def apply_runtime_config(
        self,
        backend_name: str | None = None,
        client_id: str | None = None,
        client_secret: str | None = None,
        refresh_token: str | None = None,
        root_folder_id: str | None = None,
        root_folder_name: str | None = None,
    ) -> None:
        if backend_name in ("minio", "gdrive"):
            self.backend_name = backend_name
        updates = {
            "client_id": client_id,
            "client_secret": client_secret,
            "refresh_token": refresh_token,
            "root_folder_id": root_folder_id,
            "root_folder_name": root_folder_name,
        }
        changed = False
        for k, v in updates.items():
            if v is not None:
                clean = v.strip()
                if self._gdrive_overrides.get(k) != clean:
                    self._gdrive_overrides[k] = clean
                    changed = True
        if changed:
            self._gdrive = None

    @property
    def minio(self) -> MinioStorageService:
        if self._minio is None:
            self._minio = MinioStorageService()
        return self._minio

    @property
    def gdrive(self) -> GDriveStorageService:
        if self._gdrive is None:
            self._gdrive = GDriveStorageService(
                client_id=self._gdrive_overrides.get("client_id"),
                client_secret=self._gdrive_overrides.get("client_secret"),
                refresh_token=self._gdrive_overrides.get("refresh_token"),
                root_folder_id=self._gdrive_overrides.get("root_folder_id"),
                root_folder_name=self._gdrive_overrides.get("root_folder_name"),
            )
        return self._gdrive

    @property
    def active(self):
        return self.gdrive if self.backend_name == "gdrive" else self.minio

    @property
    def bucket(self) -> str:
        return self.active.bucket

    def _backend_for_bucket(self, bucket: str | None):
        if (bucket or "").strip().lower() == GDRIVE_BUCKET:
            return self.gdrive
        return self.minio

    def ensure_bucket(self) -> None:
        self.active.ensure_bucket()

    def health_check(self) -> bool:
        return self.active.health_check()

    def upload_bytes(
        self,
        object_key: str,
        data: bytes,
        content_type: str = "application/octet-stream",
    ) -> str:
        return self.active.upload_bytes(object_key, data, content_type=content_type)

    def upload_stream(
        self,
        object_key: str,
        stream: BinaryIO,
        length: int,
        content_type: str = "application/octet-stream",
    ) -> str:
        return self.active.upload_stream(object_key, stream, length, content_type=content_type)

    def get_object(self, object_key: str):
        return self.active.get_object(object_key)

    def get_for_file(self, bucket: str | None, object_key: str):
        return self._backend_for_bucket(bucket).get_object(object_key)

    def copy_object(self, src_key: str, dst_key: str) -> str:
        return self.active.copy_object(src_key, dst_key)

    def copy_for_file(
        self, src_bucket: str | None, src_key: str, dst_key: str, content_type: str = "application/octet-stream"
    ) -> str:
        src_backend = self._backend_for_bucket(src_bucket)
        dst_backend = self.active
        if type(src_backend) is type(dst_backend):
            return dst_backend.copy_object(src_key, dst_key)
        obj = src_backend.get_object(src_key)
        buf = bytearray()
        try:
            for chunk in obj.stream(64 * 1024):
                buf.extend(chunk)
        finally:
            obj.close()
            obj.release_conn()
        return dst_backend.upload_bytes(dst_key, bytes(buf), content_type=content_type)

    def delete_object(self, object_key: str) -> None:
        self.active.delete_object(object_key)

    def delete_for_file(self, bucket: str | None, object_key: str) -> None:
        self._backend_for_bucket(bucket).delete_object(object_key)


def upload_file_object(
    storage_svc, object_key: str, data: bytes, content_type: str = "application/octet-stream"
) -> str:
    """Upload bytes and return the persisted object_key (preserving test fake compatibility)."""
    result = storage_svc.upload_bytes(object_key, data, content_type=content_type)
    return result or object_key


def get_file_object(storage_svc, doc_file):
    if hasattr(storage_svc, "get_for_file"):
        return storage_svc.get_for_file(getattr(doc_file, "bucket", None), doc_file.object_key)
    return storage_svc.get_object(doc_file.object_key)


def copy_file_object(storage_svc, doc_file, dst_key: str) -> str:
    if hasattr(storage_svc, "copy_for_file"):
        return (
            storage_svc.copy_for_file(
                getattr(doc_file, "bucket", None),
                doc_file.object_key,
                dst_key,
                content_type=getattr(doc_file, "mime_type", None) or "application/octet-stream",
            )
            or dst_key
        )
    result = storage_svc.copy_object(doc_file.object_key, dst_key)
    return result or dst_key


def delete_file_object(storage_svc, doc_file) -> None:
    try:
        if hasattr(storage_svc, "delete_for_file"):
            storage_svc.delete_for_file(getattr(doc_file, "bucket", None), doc_file.object_key)
        else:
            storage_svc.delete_object(doc_file.object_key)
    except Exception:
        pass


_storage_service: HybridStorageService | None = None

STORAGE_SETTING_KEYS = (
    "storage_backend",
    "gdrive_client_id",
    "gdrive_client_secret",
    "gdrive_refresh_token",
    "gdrive_root_folder_id",
    "gdrive_root_folder_name",
)


def get_minio() -> HybridStorageService:
    global _storage_service
    if _storage_service is None:
        _storage_service = HybridStorageService()
    return _storage_service


def load_system_settings_map(db, keys: tuple[str, ...] = STORAGE_SETTING_KEYS) -> dict[str, str]:
    from sqlalchemy import select
    from app.models.catalog import SystemSetting

    rows = db.scalars(
        select(SystemSetting).where(SystemSetting.key.in_(keys))
    ).all()
    return {r.key: r.value for r in rows}


_storage_sync_ts: float = 0.0
_STORAGE_SYNC_TTL_SECONDS = 30.0


def save_system_settings(db, updates: dict[str, str]) -> None:
    global _storage_sync_ts
    from app.models.catalog import SystemSetting

    for key, value in updates.items():
        row = db.get(SystemSetting, key)
        if row:
            row.value = value
        else:
            db.add(SystemSetting(key=key, value=value))
    db.flush()
    _storage_sync_ts = 0.0


def sync_storage_from_db(
    db,
    storage_svc: HybridStorageService | None = None,
    *,
    force: bool = False,
) -> HybridStorageService:
    """Sync HybridStorageService configuration from persisted system_settings."""
    global _storage_sync_ts
    svc = storage_svc or get_minio()
    now = time.monotonic()
    if (
        not force
        and storage_svc is None
        and _storage_sync_ts > 0
        and (now - _storage_sync_ts) < _STORAGE_SYNC_TTL_SECONDS
    ):
        return svc
    cfg = load_system_settings_map(db)
    svc.apply_runtime_config(
        backend_name=cfg.get("storage_backend") or None,
        client_id=cfg.get("gdrive_client_id"),
        client_secret=cfg.get("gdrive_client_secret"),
        refresh_token=cfg.get("gdrive_refresh_token"),
        root_folder_id=cfg.get("gdrive_root_folder_id"),
        root_folder_name=cfg.get("gdrive_root_folder_name"),
    )
    if storage_svc is None:
        _storage_sync_ts = now
    return svc


def migrate_storage_files(
    db,
    storage_svc: HybridStorageService,
    direction: str = "minio_to_gdrive",
    delete_source: bool = False,
) -> tuple[int, int, int]:
    """Migrate DocumentFile blobs between MinIO and Google Drive (shared by API & CLI)."""
    from sqlalchemy import select
    from app.models.documents import DocumentFile

    if direction not in ("minio_to_gdrive", "gdrive_to_minio"):
        raise ValueError(f"Unsupported migration direction: {direction}")

    settings = get_settings()
    to_gdrive = direction == "minio_to_gdrive"
    dst_backend = storage_svc.gdrive if to_gdrive else storage_svc.minio
    if to_gdrive and not storage_svc.gdrive.is_configured:
        raise RuntimeError("Chưa cấu hình hoặc chưa cấp quyền Google Drive")
    dst_backend.ensure_bucket()

    rows = db.scalars(select(DocumentFile).order_by(DocumentFile.id.asc())).all()
    migrated = 0
    skipped = 0
    failed = 0
    cleanup_targets: list[tuple[str, str]] = []

    for doc in rows:
        is_gdrive = (doc.bucket or "").strip().lower() == GDRIVE_BUCKET
        if (to_gdrive and is_gdrive) or (not to_gdrive and not is_gdrive):
            skipped += 1
            continue

        src_bucket = doc.bucket or settings.MINIO_BUCKET
        src_key = doc.object_key
        try:
            src_backend = storage_svc.minio if to_gdrive else storage_svc.gdrive
            obj = (
                src_backend.client.get_object(src_bucket, src_key)
                if to_gdrive
                else src_backend.get_object(src_key)
            )
            buf = bytearray()
            try:
                for chunk in obj.stream(64 * 1024):
                    buf.extend(chunk)
            finally:
                obj.close()
                obj.release_conn()
            data = bytes(buf)

            if to_gdrive:
                new_key = dst_backend.upload_bytes(
                    src_key, data, content_type=doc.mime_type or "application/octet-stream"
                )
            else:
                safe_tail = "".join(
                    ch if (ch.isascii() and (ch.isalnum() or ch in "._-")) else "_"
                    for ch in (doc.original_filename or "scan.bin")
                ) or "scan.bin"
                dst_key = f"{(doc.created_at.year if doc.created_at else 2026)}/{doc.entity_type}/{doc.entity_id}/{src_key}_{safe_tail}"
                new_key = dst_backend.upload_bytes(
                    dst_key, data, content_type=doc.mime_type or "application/octet-stream"
                )

            doc.bucket = dst_backend.bucket
            doc.object_key = new_key
            doc.size_bytes = len(data)
            db.commit()
            migrated += 1
            cleanup_targets.append((src_bucket, src_key))
        except Exception:
            db.rollback()
            failed += 1

    if delete_source and failed == 0:
        for bkt, key in cleanup_targets:
            try:
                if to_gdrive:
                    storage_svc.minio.client.remove_object(bkt, key)
                else:
                    storage_svc.gdrive.delete_object(key)
            except Exception:
                pass

    return migrated, skipped, failed
