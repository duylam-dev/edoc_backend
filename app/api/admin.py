import asyncio
import json

from fastapi import (
    APIRouter,
    Depends,
    File,
    HTTPException,
    Query,
    Request,
    UploadFile,
    WebSocket,
    WebSocketDisconnect,
    status,
)
from fastapi.responses import Response
from pydantic import BaseModel, Field
from sqlalchemy import desc, func, or_, select
from sqlalchemy.orm import Session, joinedload, selectinload

from app.api.auth import build_user_out
from app.core.backup_service import (
    get_backup_status,
    record_restore_status,
    restore_from_gdrive_backup,
    restore_full_backup_payload,
    run_gdrive_full_backup,
    serialize_full_backup_bytes,
)
from app.core.config import get_settings
from app.core.database import get_db
from app.core.deps import (
    get_client_ip,
    get_current_user,
    invalidate_user_cache,
    require_permissions,
    user_has_permission,
    write_audit_log,
)
from app.core.ip_whitelist import (
    IpWhitelistState,
    clear_recent_blocked_ips,
    extract_client_ip,
    get_ipv6_subnet_64,
    get_recent_blocked_ips,
    is_ip_allowed,
    load_ip_whitelist_state,
    normalize_whitelist_entries,
    register_blocked_ws,
    save_ip_whitelist_config,
    unregister_blocked_ws,
)
from app.core.gdrive_client import (
    DEFAULT_REDIRECT_URI,
    GDRIVE_BUCKET,
    GDriveStorageService,
    build_oauth_url,
    exchange_oauth_code,
)
from app.core.minio_client import (
    HybridStorageService,
    get_minio,
    migrate_storage_files,
    save_system_settings,
    sync_storage_from_db,
)
from app.core.redis_client import RedisService, get_redis
from app.core.security import decode_token, hash_password
from app.models.auth import AuditLog, Permission, Role, RolePermission, User
from app.models.catalog import CatalogItem
from app.models.documents import DocumentFile
from app.schemas.auth import (
    AdminResetPasswordOut,
    AdminResetPasswordRequest,
    AuditLogOut,
    PermissionOut,
    RoleOut,
    RolePermissionsUpdate,
    UserCreate,
    UserOut,
    UserUpdate,
)
from app.schemas.documents import PaginatedResponse

router = APIRouter(tags=["Admin & Catalogs"])

CATALOG_CACHE_KEY = "catalogs:all"


class CatalogCreate(BaseModel):
    category: str
    value: str
    extra_code: str | None = None
    sort_order: int = 100


# --- Users Management ---
@router.get("/users", response_model=list[UserOut])
def list_users(
    db: Session = Depends(get_db),
    _: User = Depends(require_permissions("users:manage")),
):
    users = (
        db.execute(
            select(User)
            .options(joinedload(User.role).joinedload(Role.permissions))
            .order_by(User.id.asc())
        )
        .unique()
        .scalars()
        .all()
    )
    return [build_user_out(u) for u in users]


@router.post("/users", response_model=UserOut, status_code=status.HTTP_201_CREATED)
def create_user(
    body: UserCreate,
    request: Request,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permissions("users:manage")),
):
    if db.scalar(select(User).where(User.username == body.username.strip())):
        raise HTTPException(status_code=400, detail="Tên đăng nhập đã tồn tại")
    if body.email and db.scalar(select(User).where(User.email == body.email.strip())):
        raise HTTPException(status_code=400, detail="Email đã tồn tại")

    role = db.scalar(select(Role).where(Role.code == body.role_code))
    if not role:
        raise HTTPException(status_code=400, detail="Vai trò không tồn tại")

    user = User(
        username=body.username.strip(),
        email=body.email.strip() if body.email else None,
        full_name=body.full_name.strip(),
        department=body.department.strip(),
        co_so=body.co_so.strip() or "HO",
        password_hash=hash_password(body.password),
        is_active=body.is_active,
        must_change_password=True,
        role_id=role.id,
    )
    db.add(user)
    db.flush()
    write_audit_log(
        db,
        current_user,
        "USER_CREATE",
        "users",
        user.id,
        {"username": user.username, "role": role.code},
        get_client_ip(request),
    )
    db.commit()
    invalidate_user_cache(user.username)
    db.refresh(user)
    return build_user_out(user)


@router.post("/users/{user_id}/reset-password", response_model=AdminResetPasswordOut)
def reset_user_password(
    user_id: int,
    body: AdminResetPasswordRequest,
    request: Request,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permissions("users:manage")),
    redis_svc: RedisService = Depends(get_redis),
):
    import secrets
    import string

    user = db.get(User, user_id)
    if not user:
        raise HTTPException(status_code=404, detail="Không tìm thấy người dùng")

    if body.new_password:
        temp_pw = body.new_password
    else:
        alphabet = string.ascii_letters + string.digits
        temp_pw = "".join(secrets.choice(alphabet) for _ in range(10))

    user.password_hash = hash_password(temp_pw)
    user.must_change_password = True
    redis_svc.revoke_all_user_refresh_tokens(user.id)
    write_audit_log(
        db,
        current_user,
        "USER_RESET_PASSWORD",
        "users",
        user.id,
        {"username": user.username},
        get_client_ip(request),
    )
    db.commit()
    invalidate_user_cache(user.username)
    return AdminResetPasswordOut(
        user_id=user.id,
        username=user.username,
        temporary_password=temp_pw,
        must_change_password=True,
    )


@router.patch("/users/{user_id}", response_model=UserOut)
def update_user(
    user_id: int,
    body: UserUpdate,
    request: Request,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permissions("users:manage")),
    redis_svc: RedisService = Depends(get_redis),
):
    user = db.get(User, user_id)
    if not user:
        raise HTTPException(status_code=404, detail="Không tìm thấy người dùng")

    if body.full_name is not None:
        user.full_name = body.full_name.strip()
    if body.email is not None:
        user.email = body.email.strip() or None
    if body.department is not None:
        user.department = body.department.strip()
    if body.co_so is not None:
        user.co_so = body.co_so.strip()
    if body.role_code is not None:
        role = db.scalar(select(Role).where(Role.code == body.role_code))
        if not role:
            raise HTTPException(status_code=400, detail="Vai trò không tồn tại")
        user.role_id = role.id
    if body.is_active is not None:
        if user.id == current_user.id and not body.is_active:
            raise HTTPException(status_code=400, detail="Không thể tự khóa tài khoản đang đăng nhập")
        user.is_active = body.is_active
        if not body.is_active:
            redis_svc.revoke_all_user_refresh_tokens(user.id)
    if body.password:
        user.password_hash = hash_password(body.password)
        redis_svc.revoke_all_user_refresh_tokens(user.id)

    write_audit_log(
        db,
        current_user,
        "USER_UPDATE",
        "users",
        user.id,
        {"username": user.username},
        get_client_ip(request),
    )
    db.commit()
    invalidate_user_cache(user.username)
    db.refresh(user)
    return build_user_out(user)


@router.post("/users/{user_id}/reset-password", response_model=AdminResetPasswordOut)
def reset_user_password(
    user_id: int,
    body: AdminResetPasswordRequest,
    request: Request,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permissions("users:manage")),
    redis_svc: RedisService = Depends(get_redis),
):
    import secrets
    import string

    user = db.get(User, user_id)
    if not user:
        raise HTTPException(status_code=404, detail="Không tìm thấy người dùng")

    if body.new_password:
        temp_pw = body.new_password
    else:
        alphabet = string.ascii_letters + string.digits
        temp_pw = "".join(secrets.choice(alphabet) for _ in range(10))

    user.password_hash = hash_password(temp_pw)
    user.must_change_password = True
    redis_svc.revoke_all_user_refresh_tokens(user.id)
    write_audit_log(
        db,
        current_user,
        "USER_RESET_PASSWORD",
        "users",
        user.id,
        {"username": user.username},
        get_client_ip(request),
    )
    db.commit()
    invalidate_user_cache(user.username)
    return AdminResetPasswordOut(
        user_id=user.id,
        username=user.username,
        temporary_password=temp_pw,
        must_change_password=True,
    )


@router.delete("/users/{user_id}")
def delete_user(
    user_id: int,
    request: Request,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permissions("users:manage")),
    redis_svc: RedisService = Depends(get_redis),
):
    if user_id == current_user.id:
        raise HTTPException(status_code=400, detail="Không thể tự xóa tài khoản của chính mình")
    user = db.get(User, user_id)
    if not user:
        raise HTTPException(status_code=404, detail="Không tìm thấy người dùng")
    username = user.username
    redis_svc.revoke_all_user_refresh_tokens(user.id)
    db.delete(user)
    write_audit_log(
        db,
        current_user,
        "USER_DELETE",
        "users",
        user_id,
        {"username": username},
        get_client_ip(request),
    )
    db.commit()
    invalidate_user_cache(username)
    return {"message": f"Đã xóa người dùng {username}"}


# --- Roles & Permissions ---
@router.get("/roles", response_model=list[RoleOut])
def list_roles(
    db: Session = Depends(get_db),
    _: User = Depends(require_permissions("users:manage")),
):
    return (
        db.scalars(
            select(Role).options(selectinload(Role.permissions)).order_by(Role.id.asc())
        ).all()
    )


@router.get("/permissions", response_model=list[PermissionOut])
def list_permissions(
    db: Session = Depends(get_db),
    _: User = Depends(require_permissions("users:manage")),
):
    return db.scalars(select(Permission).order_by(Permission.id.asc())).all()


@router.put("/roles/{role_code}/permissions", response_model=RoleOut)
def update_role_permissions(
    role_code: str,
    body: RolePermissionsUpdate,
    request: Request,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permissions("users:manage")),
):
    role = db.scalar(select(Role).where(Role.code == role_code))
    if not role:
        raise HTTPException(status_code=404, detail="Không tìm thấy vai trò")
    if role.code == "ADMIN":
        raise HTTPException(status_code=400, detail="Không thể thu hồi quyền của vai trò ADMIN")

    perms = db.scalars(select(Permission).where(Permission.code.in_(body.permission_codes))).all()
    existing = db.scalars(
        select(RolePermission).where(RolePermission.role_id == role.id)
    ).all()
    for rp in existing:
        db.delete(rp)
    db.flush()

    for perm in perms:
        db.add(RolePermission(role_id=role.id, permission_id=perm.id))

    write_audit_log(
        db,
        current_user,
        "ROLE_PERMISSIONS_UPDATE",
        "roles",
        role.code,
        {"permissions": [p.code for p in perms]},
        get_client_ip(request),
    )
    db.commit()
    invalidate_user_cache()
    db.refresh(role)
    return role


# --- Audit Logs ---
@router.get("/audit-logs", response_model=PaginatedResponse[AuditLogOut])
def list_audit_logs(
    q: str | None = None,
    action: str | None = None,
    resource_type: str | None = None,
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=25, ge=1, le=200),
    db: Session = Depends(get_db),
    _: User = Depends(require_permissions("audit:read")),
):
    stmt = select(AuditLog)
    if action and action.strip():
        stmt = stmt.where(AuditLog.action == action.strip())
    if resource_type and resource_type.strip():
        stmt = stmt.where(AuditLog.resource_type == resource_type.strip())
    if q and q.strip():
        kw = f"%{q.strip()}%"
        stmt = stmt.where(
            or_(
                AuditLog.username.ilike(kw),
                AuditLog.action.ilike(kw),
                AuditLog.resource_type.ilike(kw),
                AuditLog.resource_id.ilike(kw),
                AuditLog.ip_address.ilike(kw),
            )
        )
    total = db.scalar(select(func.count()).select_from(stmt.subquery())) or 0
    rows = db.scalars(
        stmt.order_by(desc(AuditLog.id)).offset((page - 1) * page_size).limit(page_size)
    ).all()
    return PaginatedResponse(
        items=[AuditLogOut.model_validate(r) for r in rows],
        total=total,
        page=page,
        page_size=page_size,
    )


# --- Catalogs ---
@router.get("/catalogs")
def get_catalogs(
    db: Session = Depends(get_db),
    redis_svc: RedisService = Depends(get_redis),
    _: User = Depends(get_current_user),
):
    cached = redis_svc.get_json(CATALOG_CACHE_KEY)
    if cached:
        return cached

    items = db.scalars(
        select(CatalogItem)
        .where(CatalogItem.is_active.is_(True))
        .order_by(CatalogItem.category.asc(), CatalogItem.sort_order.asc(), CatalogItem.id.asc())
    ).all()
    grouped: dict[str, list[dict]] = {}
    for item in items:
        grouped.setdefault(item.category, []).append(
            {"id": item.id, "value": item.value, "extra_code": item.extra_code}
        )
    redis_svc.set_json(CATALOG_CACHE_KEY, grouped, ttl_seconds=600)
    return grouped


@router.post("/catalogs", status_code=status.HTTP_201_CREATED)
def add_catalog_item(
    body: CatalogCreate,
    db: Session = Depends(get_db),
    redis_svc: RedisService = Depends(get_redis),
    _: User = Depends(require_permissions("catalogs:manage")),
):
    exists = db.scalar(
        select(CatalogItem).where(
            CatalogItem.category == body.category.strip(), CatalogItem.value == body.value.strip()
        )
    )
    if exists:
        raise HTTPException(status_code=400, detail="Giá trị danh mục đã tồn tại")
    item = CatalogItem(
        category=body.category.strip(),
        value=body.value.strip(),
        extra_code=body.extra_code.strip() if body.extra_code else None,
        sort_order=body.sort_order,
        is_active=True,
    )
    db.add(item)
    db.commit()
    redis_svc.delete_keys(CATALOG_CACHE_KEY)
    return {"id": item.id, "category": item.category, "value": item.value}


@router.delete("/catalogs/{item_id}")
def delete_catalog_item(
    item_id: int,
    db: Session = Depends(get_db),
    redis_svc: RedisService = Depends(get_redis),
    _: User = Depends(require_permissions("catalogs:manage")),
):
    item = db.get(CatalogItem, item_id)
    if not item:
        raise HTTPException(status_code=404, detail="Không tìm thấy mục danh mục")
    db.delete(item)
    db.commit()
    redis_svc.delete_keys(CATALOG_CACHE_KEY)
    return {"message": "Đã xóa mục danh mục"}


# --- Storage Settings (MinIO <-> Google Drive parallel switcher & migrator) ---
class StorageUpdateIn(BaseModel):
    active_backend: str
    root_folder_id: str | None = None
    root_folder_name: str | None = None


class GDriveAuthorizeIn(BaseModel):
    code_or_url: str
    root_folder_id: str = ""
    root_folder_name: str = "eDocArchive"
    activate: bool = True


class StorageMigrateIn(BaseModel):
    direction: str = "minio_to_gdrive"
    delete_source: bool = False


def _build_storage_status(db: Session, svc) -> dict:
    if isinstance(svc, HybridStorageService):
        sync_storage_from_db(db, svc)
        minio_svc = svc.minio
        gdrive_svc = svc.gdrive
        active_backend = svc.backend_name
    else:
        minio_svc = svc
        gdrive_svc = GDriveStorageService()
        active_backend = "minio"

    gdrive_count, gdrive_bytes = db.execute(
        select(func.count(DocumentFile.id), func.coalesce(func.sum(DocumentFile.size_bytes), 0)).where(
            DocumentFile.bucket == GDRIVE_BUCKET
        )
    ).one()
    minio_count, minio_bytes = db.execute(
        select(func.count(DocumentFile.id), func.coalesce(func.sum(DocumentFile.size_bytes), 0)).where(
            or_(DocumentFile.bucket != GDRIVE_BUCKET, DocumentFile.bucket.is_(None))
        )
    ).one()

    gd_ok = False
    gd_email = ""
    gd_quota_limit: int | None = None
    gd_quota_usage: int | None = None
    if gdrive_svc.is_configured:
        try:
            about = gdrive_svc.get_about()
            gd_ok = True
            gd_email = about.get("user", {}).get("emailAddress", "") or ""
            quota = about.get("storageQuota", {}) or {}
            if quota.get("limit"):
                gd_quota_limit = int(quota["limit"])
            if quota.get("usage"):
                gd_quota_usage = int(quota["usage"])
        except Exception:
            gd_ok = False

    has_client_creds = bool(gdrive_svc.client_id and gdrive_svc.client_secret)
    oauth_url = (
        build_oauth_url(gdrive_svc.client_id, redirect_uri=DEFAULT_REDIRECT_URI)
        if has_client_creds
        else ""
    )

    return {
        "active_backend": active_backend,
        "minio": {
            "ok": minio_svc.health_check(),
            "bucket": minio_svc.bucket,
            "file_count": int(minio_count or 0),
            "total_bytes": int(minio_bytes or 0),
        },
        "gdrive": {
            "configured": gdrive_svc.is_configured,
            "ok": gd_ok,
            "email": gd_email,
            "quota_limit": gd_quota_limit,
            "quota_usage": gd_quota_usage,
            "root_folder_id": gdrive_svc._resolved_root_id or gdrive_svc.root_folder_id,
            "root_folder_name": gdrive_svc.root_folder_name,
            "has_client_credentials": has_client_creds,
            "oauth_url": oauth_url,
            "redirect_uri": DEFAULT_REDIRECT_URI,
            "file_count": int(gdrive_count or 0),
            "total_bytes": int(gdrive_bytes or 0),
        },
    }


@router.get("/admin/storage")
def get_storage_settings(
    db: Session = Depends(get_db),
    _: User = Depends(require_permissions("users:manage")),
    svc=Depends(get_minio),
):
    return _build_storage_status(db, svc)


@router.put("/admin/storage")
def update_storage_settings(
    body: StorageUpdateIn,
    request: Request,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permissions("users:manage")),
    svc=Depends(get_minio),
):
    target = (body.active_backend or "").strip().lower()
    if target not in ("minio", "gdrive"):
        raise HTTPException(status_code=400, detail="Kho lưu trữ không hợp lệ (minio hoặc gdrive)")

    updates = {"storage_backend": target}
    if body.root_folder_id is not None:
        updates["gdrive_root_folder_id"] = body.root_folder_id.strip()
    if body.root_folder_name is not None and body.root_folder_name.strip():
        updates["gdrive_root_folder_name"] = body.root_folder_name.strip()

    if isinstance(svc, HybridStorageService):
        sync_storage_from_db(db, svc)
        if target == "gdrive":
            if not svc.gdrive.is_configured:
                raise HTTPException(
                    status_code=400,
                    detail="Chưa ủy quyền Google Drive. Vui lòng cấp quyền Gmail trước khi chuyển.",
                )
            if not svc.gdrive.health_check():
                raise HTTPException(
                    status_code=502,
                    detail="Không kết nối được Google Drive. Hãy kiểm tra lại OAuth token.",
                )
        else:
            if not svc.minio.health_check():
                raise HTTPException(
                    status_code=502,
                    detail="MinIO hiện không phản hồi. Hãy kiểm tra container MinIO trước khi chuyển.",
                )

    save_system_settings(db, updates)
    if isinstance(svc, HybridStorageService):
        sync_storage_from_db(db, svc)
    write_audit_log(
        db,
        current_user,
        "STORAGE_CONFIG_UPDATE",
        "system",
        "",
        {"active_backend": target},
        get_client_ip(request),
    )
    db.commit()
    return _build_storage_status(db, svc)


@router.post("/admin/storage/gdrive/authorize")
def authorize_gdrive_storage(
    body: GDriveAuthorizeIn,
    request: Request,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permissions("users:manage")),
    svc=Depends(get_minio),
):
    settings = get_settings()
    if isinstance(svc, HybridStorageService):
        sync_storage_from_db(db, svc)
        client_id = svc.gdrive.client_id or settings.GOOGLE_DRIVE_CLIENT_ID
        client_secret = svc.gdrive.client_secret or settings.GOOGLE_DRIVE_CLIENT_SECRET
    else:
        client_id = settings.GOOGLE_DRIVE_CLIENT_ID
        client_secret = settings.GOOGLE_DRIVE_CLIENT_SECRET

    if not client_id or not client_secret:
        raise HTTPException(
            status_code=400,
            detail="Backend chưa cấu hình GOOGLE_DRIVE_CLIENT_ID / GOOGLE_DRIVE_CLIENT_SECRET",
        )

    try:
        refresh_token = exchange_oauth_code(
            client_id=client_id,
            client_secret=client_secret,
            code_or_url=body.code_or_url,
            redirect_uri=DEFAULT_REDIRECT_URI,
        )
        folder_name = body.root_folder_name.strip() or "eDocArchive"
        probe = GDriveStorageService(
            client_id=client_id,
            client_secret=client_secret,
            refresh_token=refresh_token,
            root_folder_id=body.root_folder_id.strip(),
            root_folder_name=folder_name,
        )
        about = probe.get_about()
        root_id = probe._ensure_root_folder()
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"Ủy quyền Google Drive thất bại: {exc}")

    updates = {
        "gdrive_client_id": client_id,
        "gdrive_client_secret": client_secret,
        "gdrive_refresh_token": refresh_token,
        "gdrive_root_folder_id": root_id,
        "gdrive_root_folder_name": folder_name,
    }
    if body.activate:
        updates["storage_backend"] = "gdrive"

    save_system_settings(db, updates)
    if isinstance(svc, HybridStorageService):
        sync_storage_from_db(db, svc)
    write_audit_log(
        db,
        current_user,
        "GDRIVE_AUTHORIZE",
        "system",
        "",
        {
            "email": about.get("user", {}).get("emailAddress", ""),
            "root_folder_id": root_id,
            "activated": body.activate,
        },
        get_client_ip(request),
    )
    db.commit()
    return _build_storage_status(db, svc)


@router.post("/admin/storage/migrate")
def migrate_storage_endpoint(
    body: StorageMigrateIn,
    request: Request,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permissions("users:manage")),
    svc=Depends(get_minio),
):
    if body.direction not in ("minio_to_gdrive", "gdrive_to_minio"):
        raise HTTPException(status_code=400, detail="Hướng chuyển dữ liệu không hợp lệ")
    if not isinstance(svc, HybridStorageService):
        raise HTTPException(status_code=400, detail="Storage service không hỗ trợ migrate trong chế độ test")

    sync_storage_from_db(db, svc)
    try:
        migrated, skipped, failed = migrate_storage_files(
            db, svc, direction=body.direction, delete_source=body.delete_source
        )
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"Không thể chuyển dữ liệu: {exc}")

    write_audit_log(
        db,
        current_user,
        "STORAGE_MIGRATE",
        "system",
        "",
        {
            "direction": body.direction,
            "delete_source": body.delete_source,
            "migrated": migrated,
            "skipped": skipped,
            "failed": failed,
        },
        get_client_ip(request),
    )
    db.commit()
    return {
        "migrated": migrated,
        "skipped": skipped,
        "failed": failed,
        "status": _build_storage_status(db, svc),
    }


class BackupSettingsIn(BaseModel):
    enabled: bool
    hour: int = Field(default=2, ge=0, le=23)
    interval_days: int = Field(default=1, ge=1, le=365)


@router.get("/admin/backup")
def get_admin_backup_status(
    db: Session = Depends(get_db),
    _: User = Depends(require_permissions("users:manage")),
    svc=Depends(get_minio),
):
    return get_backup_status(db, svc)


@router.put("/admin/backup")
def update_admin_backup_settings(
    body: BackupSettingsIn,
    request: Request,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permissions("users:manage")),
    svc=Depends(get_minio),
):
    save_system_settings(
        db,
        {
            "backup_enabled": "1" if body.enabled else "0",
            "backup_hour": str(body.hour),
            "backup_interval_days": str(body.interval_days),
        },
    )
    write_audit_log(
        db,
        current_user,
        "BACKUP_CONFIG_UPDATE",
        "backup",
        "",
        {"enabled": body.enabled, "hour": body.hour, "interval_days": body.interval_days},
        get_client_ip(request),
    )
    db.commit()
    return get_backup_status(db, svc)


def _clear_all_data_caches(redis_svc: RedisService) -> None:
    invalidate_user_cache()
    redis_svc.delete_keys(CATALOG_CACHE_KEY)
    redis_svc.delete_pattern("overview:summary:*")
    redis_svc.delete_pattern("registers:*")


@router.post("/admin/backup/restore-upload")
async def restore_backup_from_upload(
    request: Request,
    file: UploadFile = File(...),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permissions("users:manage")),
    redis_svc: RedisService = Depends(get_redis),
    svc=Depends(get_minio),
):
    raw = await file.read()
    fname = file.filename or "upload.json"
    actor_username = str(current_user.username)
    client_ip = get_client_ip(request)
    try:
        payload = json.loads(raw.decode("utf-8"))
        counts = restore_full_backup_payload(db, payload)
    except HTTPException:
        raise
    except Exception as exc:
        db.rollback()
        record_restore_status(
            db, source="upload", filename=fname, status="error", error=str(exc)
        )
        resolved_uid = db.scalar(select(User.id).where(User.username == actor_username))
        db.add(
            AuditLog(
                user_id=resolved_uid,
                username=actor_username,
                action="BACKUP_RESTORE_ERROR",
                resource_type="backup",
                resource_id=fname,
                detail_json={"source": "upload", "error": str(exc)[:500]},
                ip_address=client_ip,
            )
        )
        db.commit()
        raise HTTPException(status_code=400, detail=f"Khôi phục thất bại: {exc}")

    _clear_all_data_caches(redis_svc)
    record_restore_status(
        db, source="upload", filename=fname, status="ok", counts=counts
    )
    resolved_uid = db.scalar(select(User.id).where(User.username == actor_username))
    db.add(
        AuditLog(
            user_id=resolved_uid,
            username=actor_username,
            action="BACKUP_RESTORE_UPLOAD",
            resource_type="backup",
            resource_id=fname,
            detail_json=counts,
            ip_address=client_ip,
        )
    )
    db.commit()
    return {
        "message": "Đã khôi phục toàn bộ dữ liệu từ file JSON thành công!",
        "filename": fname,
        "counts": counts,
        "status": get_backup_status(db, svc),
    }


@router.post("/admin/backup/restore-gdrive")
def restore_backup_from_gdrive(
    request: Request,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permissions("users:manage")),
    redis_svc: RedisService = Depends(get_redis),
    svc=Depends(get_minio),
):
    if not isinstance(svc, HybridStorageService):
        raise HTTPException(status_code=400, detail="Storage service không hỗ trợ trong chế độ test")
    actor_username = str(current_user.username)
    client_ip = get_client_ip(request)
    try:
        restored_name, counts = restore_from_gdrive_backup(db, svc)
    except Exception as exc:
        db.rollback()
        record_restore_status(
            db, source="gdrive", filename="", status="error", error=str(exc)
        )
        resolved_uid = db.scalar(select(User.id).where(User.username == actor_username))
        db.add(
            AuditLog(
                user_id=resolved_uid,
                username=actor_username,
                action="BACKUP_RESTORE_ERROR",
                resource_type="backup",
                resource_id="gdrive",
                detail_json={"source": "gdrive", "error": str(exc)[:500]},
                ip_address=client_ip,
            )
        )
        db.commit()
        raise HTTPException(status_code=400, detail=f"Khôi phục từ Google Drive thất bại: {exc}")

    _clear_all_data_caches(redis_svc)
    record_restore_status(
        db, source="gdrive", filename=restored_name, status="ok", counts=counts
    )
    resolved_uid = db.scalar(select(User.id).where(User.username == actor_username))
    db.add(
        AuditLog(
            user_id=resolved_uid,
            username=actor_username,
            action="BACKUP_RESTORE_GDRIVE",
            resource_type="backup",
            resource_id=restored_name,
            detail_json=counts,
            ip_address=client_ip,
        )
    )
    db.commit()
    return {
        "message": f"Đã khôi phục toàn bộ dữ liệu từ bản sao lưu '{restored_name}' trên Google Drive!",
        "filename": restored_name,
        "counts": counts,
        "status": get_backup_status(db, svc),
    }


@router.post("/admin/backup/run-now")
def run_admin_backup_now(
    request: Request,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permissions("users:manage")),
    svc=Depends(get_minio),
):
    if not isinstance(svc, HybridStorageService):
        raise HTTPException(status_code=400, detail="Storage service không hỗ trợ backup Google Drive trong chế độ test")
    try:
        status_out = run_gdrive_full_backup(db, svc, trigger="manual")
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"Sao lưu lên Google Drive thất bại: {exc}")
    write_audit_log(
        db,
        current_user,
        "BACKUP_RUN_NOW",
        "backup",
        status_out.get("last_file_id", ""),
        {"filename": status_out.get("last_filename", ""), "size": status_out.get("last_size", 0)},
        get_client_ip(request),
    )
    db.commit()
    return status_out


@router.get("/admin/backup/download")
def download_full_backup_json(
    db: Session = Depends(get_db),
    _: User = Depends(require_permissions("users:manage")),
):
    filename, raw_bytes = serialize_full_backup_bytes(db)
    return Response(
        content=raw_bytes,
        media_type="application/json; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


class IpWhitelistEntryIn(BaseModel):
    ip: str = Field(..., min_length=1, max_length=120)
    note: str = Field(default="", max_length=200)


class IpWhitelistUpdateIn(BaseModel):
    enabled: bool = False
    allow_localhost: bool = True
    entries: list[IpWhitelistEntryIn] = Field(default_factory=list)
    force: bool = False


def _serialize_ip_whitelist(request: Request, state: IpWhitelistState) -> dict:
    your_ip, via_cf = extract_client_ip(request)
    return {
        "enabled": state.enabled,
        "allow_localhost": state.allow_localhost,
        "entries": state.entries,
        "your_ip": your_ip,
        "your_ipv6_subnet": get_ipv6_subnet_64(your_ip),
        "your_ip_allowed": is_ip_allowed(your_ip, state, via_cloudflare=via_cf),
        "via_cloudflare": via_cf,
        "recent_blocked": get_recent_blocked_ips(),
    }


@router.get("/admin/ip-whitelist")
def get_ip_whitelist_settings(
    request: Request,
    db: Session = Depends(get_db),
    _: User = Depends(require_permissions("users:manage")),
):
    state = load_ip_whitelist_state(db, force_refresh=True)
    return _serialize_ip_whitelist(request, state)


@router.put("/admin/ip-whitelist")
def update_ip_whitelist_settings(
    body: IpWhitelistUpdateIn,
    request: Request,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permissions("users:manage")),
):
    try:
        norm_entries, networks = normalize_whitelist_entries(
            [e.model_dump() for e in body.entries]
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))

    if body.enabled and not norm_entries and not body.allow_localhost:
        raise HTTPException(
            status_code=400,
            detail="Vui lòng thêm ít nhất 1 địa chỉ IP/CIDR hoặc bật cho phép localhost trước khi kích hoạt White-list.",
        )

    your_ip, via_cf = extract_client_ip(request)
    candidate_state = IpWhitelistState(
        enabled=body.enabled,
        allow_localhost=body.allow_localhost,
        entries=norm_entries,
        networks=networks,
        loaded_at=0.0,
    )
    if (
        body.enabled
        and not body.force
        and your_ip
        and your_ip != "testclient"
        and not is_ip_allowed(your_ip, candidate_state, via_cloudflare=via_cf)
    ):
        raise HTTPException(
            status_code=400,
            detail=(
                f"Không thể bật White-list vì IP hiện tại của bạn ({your_ip}) chưa nằm trong danh sách cho phép. "
                "Hãy bấm 'Thêm IP hiện tại' trước để tránh tự khóa quyền truy cập."
            ),
        )

    saved = save_ip_whitelist_config(
        db,
        enabled=body.enabled,
        allow_localhost=body.allow_localhost,
        raw_entries=norm_entries,
    )
    write_audit_log(
        db,
        current_user,
        "IP_WHITELIST_UPDATE",
        "security",
        "",
        {
            "enabled": saved.enabled,
            "allow_localhost": saved.allow_localhost,
            "entry_count": len(saved.entries),
        },
        get_client_ip(request),
    )
    db.commit()
    return _serialize_ip_whitelist(request, saved)


@router.delete("/admin/ip-whitelist/blocked")
def clear_ip_whitelist_blocked(
    request: Request,
    db: Session = Depends(get_db),
    _: User = Depends(require_permissions("users:manage")),
):
    clear_recent_blocked_ips()
    state = load_ip_whitelist_state(db)
    return _serialize_ip_whitelist(request, state)


@router.websocket("/admin/ip-whitelist/ws")
async def ip_whitelist_blocked_ws(
    websocket: WebSocket,
    db: Session = Depends(get_db),
    redis_svc: RedisService = Depends(get_redis),
):
    token = websocket.query_params.get("token", "").strip()
    if not token:
        await websocket.close(code=4401)
        return

    try:
        payload = decode_token(token)
        if payload.get("type") != "access":
            await websocket.close(code=4401)
            return
        jti = payload.get("jti", "")
        if jti:
            try:
                if redis_svc.is_access_token_blacklisted(jti):
                    await websocket.close(code=4401)
                    return
            except Exception:
                pass
        username = payload.get("sub")
        user = db.scalar(select(User).where(User.username == username)) if username else None
        if not user or not user.is_active:
            await websocket.close(code=4401)
            return
        if not user_has_permission(user, "users:manage"):
            await websocket.close(code=4403)
            return
        state = load_ip_whitelist_state(db)
        client_ip, via_cf = extract_client_ip(websocket)  # type: ignore[arg-type]
        if state.enabled and not is_ip_allowed(client_ip, state, via_cloudflare=via_cf):
            await websocket.close(code=4403)
            return
    except Exception:
        await websocket.close(code=4401)
        return
    finally:
        # Release DB connection immediately before entering long-lived WS loop
        db.close()

    await websocket.accept()
    loop = asyncio.get_running_loop()
    register_blocked_ws(websocket, loop)
    try:
        await websocket.send_json(
            {"type": "blocked_ips", "recent_blocked": get_recent_blocked_ips()}
        )
        while True:
            msg = await websocket.receive_text()
            if msg == "ping":
                await websocket.send_text("pong")
    except WebSocketDisconnect:
        pass
    except Exception:
        pass
    finally:
        unregister_blocked_ws(websocket)
