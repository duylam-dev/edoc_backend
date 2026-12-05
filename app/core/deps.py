from collections.abc import Callable
import threading
import time
from typing import Any

from fastapi import Depends, HTTPException, Request, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
import jwt
from sqlalchemy import inspect as sa_inspect, select
from sqlalchemy.orm import Session, joinedload

from app.core.database import get_db
from app.core.ip_whitelist import extract_client_ip
from app.core.redis_client import RedisService, get_redis
from app.core.security import decode_token
from app.models.auth import AuditLog, Role, User

bearer_scheme = HTTPBearer(auto_error=False)

_user_cache_lock = threading.Lock()
_user_cache: dict[tuple[int, str], tuple[User, float]] = {}
_USER_CACHE_TTL_SECONDS = 30.0


def invalidate_user_cache(username: str | None = None) -> None:
    with _user_cache_lock:
        if username is None:
            _user_cache.clear()
        else:
            for key in [k for k in _user_cache if k[1] == username]:
                _user_cache.pop(key, None)


def get_client_ip(request: Request) -> str:
    ip_str, _ = extract_client_ip(request)
    return ip_str


def get_current_user(
    credentials: HTTPAuthorizationCredentials | None = Depends(bearer_scheme),
    db: Session = Depends(get_db),
    redis_svc: RedisService = Depends(get_redis),
) -> User:
    if not credentials or credentials.scheme.lower() != "bearer":
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Yêu cầu đăng nhập (thiếu Bearer token)",
        )

    token = credentials.credentials
    try:
        payload = decode_token(token)
    except jwt.ExpiredSignatureError:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Phiên đăng nhập đã hết hạn",
        )
    except jwt.PyJWTError:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Token không hợp lệ",
        )

    if payload.get("type") != "access":
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Loại token không hợp lệ",
        )

    jti = payload.get("jti", "")
    if jti:
        try:
            if redis_svc.is_access_token_blacklisted(jti):
                raise HTTPException(
                    status_code=status.HTTP_401_UNAUTHORIZED,
                    detail="Token đã bị thu hồi",
                )
        except HTTPException:
            raise
        except Exception:
            # Allow graceful degradation if Redis ping fails momentarily
            pass

    username = payload.get("sub")
    if not username:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Token thiếu thông tin người dùng",
        )

    bind_id = id(db.bind) if db.bind is not None else 0
    cache_key = (bind_id, str(username))
    now_mono = time.monotonic()
    with _user_cache_lock:
        cached = _user_cache.get(cache_key)
        if cached and cached[1] > now_mono:
            return cached[0]

    user = db.execute(
        select(User)
        .options(joinedload(User.role).joinedload(Role.permissions))
        .where(User.username == username)
    ).unique().scalar_one_or_none()
    if not user or not user.is_active:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Tài khoản không tồn tại hoặc đã bị khóa",
        )

    # Eagerly materialize role & permissions then detach cleanly for short TTL cache
    if user.role is not None:
        _ = user.role.code
        perms_list = list(user.role.permissions)
        for p in perms_list:
            _ = p.code
    else:
        perms_list = []

    if sa_inspect(user).persistent:
        db.expunge(user)
    if user.role is not None and sa_inspect(user.role).persistent:
        db.expunge(user.role)
    for p in perms_list:
        if sa_inspect(p).persistent:
            db.expunge(p)

    with _user_cache_lock:
        if len(_user_cache) > 500:
            _user_cache.clear()
        _user_cache[cache_key] = (user, now_mono + _USER_CACHE_TTL_SECONDS)

    return user


def get_user_permission_codes(user: User) -> list[str]:
    if not user.role:
        return []
    return [p.code for p in user.role.permissions]


def user_has_permission(user: User, permission_code: str) -> bool:
    if user.role and user.role.code == "ADMIN":
        return True
    return permission_code in get_user_permission_codes(user)


def require_permissions(*required_codes: str) -> Callable[[User], User]:
    """FastAPI dependency enforcing that the authenticated user has all required permissions."""

    def checker(current_user: User = Depends(get_current_user)) -> User:
        user_perms = set(get_user_permission_codes(current_user))
        if current_user.role and current_user.role.code == "ADMIN":
            return current_user
        missing = [code for code in required_codes if code not in user_perms]
        if missing:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=f"Bạn không có quyền thực hiện thao tác này ({', '.join(missing)})",
            )
        return current_user

    return checker


def write_audit_log(
    db: Session,
    user: User | None,
    action: str,
    resource_type: str,
    resource_id: Any = "",
    detail: dict | None = None,
    ip_address: str = "",
) -> None:
    log = AuditLog(
        user_id=user.id if user else None,
        username=user.username if user else "system",
        action=action,
        resource_type=resource_type,
        resource_id=str(resource_id) if resource_id is not None else "",
        detail_json=detail,
        ip_address=ip_address,
    )
    db.add(log)
