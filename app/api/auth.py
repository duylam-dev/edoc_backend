from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException, Request, status
from fastapi.security import HTTPAuthorizationCredentials
import jwt
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.core.deps import (
    bearer_scheme,
    get_client_ip,
    get_current_user,
    get_user_permission_codes,
    invalidate_user_cache,
    write_audit_log,
)
from app.core.redis_client import RedisService, get_redis
from app.core.security import (
    create_access_token,
    create_refresh_token,
    decode_token,
    hash_password,
    hash_token,
    verify_password,
)
from app.models.auth import User
from app.schemas.auth import (
    ChangePasswordRequest,
    LoginRequest,
    RefreshRequest,
    TokenResponse,
    UserOut,
)

router = APIRouter(prefix="/auth", tags=["Authentication"])


def build_user_out(user: User) -> UserOut:
    return UserOut(
        id=user.id,
        username=user.username,
        email=user.email,
        full_name=user.full_name,
        department=user.department,
        co_so=user.co_so,
        is_active=user.is_active,
        must_change_password=bool(getattr(user, "must_change_password", False)),
        role_code=user.role.code if user.role else "",
        role_name=user.role.name if user.role else "",
        permissions=get_user_permission_codes(user),
        created_at=user.created_at,
    )


def _issue_token_pair(user: User, redis_svc: RedisService) -> TokenResponse:
    perms = get_user_permission_codes(user)
    role_code = user.role.code if user.role else ""
    access_token, _, access_ttl = create_access_token(
        subject=user.username,
        role=role_code,
        permissions=perms,
        co_so=user.co_so,
    )
    refresh_token, refresh_jti, refresh_ttl = create_refresh_token(subject=user.username)
    redis_svc.store_refresh_token(
        user_id=user.id,
        jti=refresh_jti,
        token_hash=hash_token(refresh_token),
        ttl_seconds=refresh_ttl,
    )
    return TokenResponse(
        access_token=access_token,
        refresh_token=refresh_token,
        expires_in=access_ttl,
        user=build_user_out(user),
    )


@router.post("/login", response_model=TokenResponse)
def login(
    body: LoginRequest,
    request: Request,
    db: Session = Depends(get_db),
    redis_svc: RedisService = Depends(get_redis),
):
    ip = get_client_ip(request)
    rl_id = f"{ip}:{body.username.lower()}"
    allowed, _ = redis_svc.check_and_increment_login_attempt(rl_id)
    if not allowed:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="Quá nhiều lần đăng nhập sai. Vui lòng thử lại sau 5 phút.",
        )

    user = db.scalar(select(User).where(User.username == body.username.strip()))
    if not user or not verify_password(body.password, user.password_hash):
        write_audit_log(
            db,
            None,
            "LOGIN_FAILED",
            "auth",
            body.username,
            {"reason": "invalid_credentials"},
            ip,
        )
        db.commit()
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Tên đăng nhập hoặc mật khẩu không đúng",
        )

    if not user.is_active:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Tài khoản đã bị khóa. Liên hệ Quản trị viên.",
        )

    redis_svc.reset_login_attempts(rl_id)
    token_res = _issue_token_pair(user, redis_svc)
    write_audit_log(db, user, "LOGIN_SUCCESS", "auth", user.id, None, ip)
    db.commit()
    return token_res


@router.post("/refresh", response_model=TokenResponse)
def refresh_tokens(
    body: RefreshRequest,
    db: Session = Depends(get_db),
    redis_svc: RedisService = Depends(get_redis),
):
    try:
        payload = decode_token(body.refresh_token)
    except jwt.PyJWTError:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Refresh token không hợp lệ hoặc đã hết hạn",
        )

    if payload.get("type") != "refresh":
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Loại token không hợp lệ",
        )

    username = payload.get("sub")
    jti = payload.get("jti", "")
    user = db.scalar(select(User).where(User.username == username))
    if not user or not user.is_active:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Tài khoản không hợp lệ hoặc đã bị khóa",
        )

    stored_hash = redis_svc.get_refresh_token_hash(user.id, jti)
    if not stored_hash or stored_hash != hash_token(body.refresh_token):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Phiên làm việc đã bị thu hồi",
        )

    redis_svc.revoke_refresh_token(user.id, jti)
    return _issue_token_pair(user, redis_svc)


@router.post("/logout")
def logout(
    request: Request,
    body: RefreshRequest | None = None,
    credentials: HTTPAuthorizationCredentials | None = Depends(bearer_scheme),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
    redis_svc: RedisService = Depends(get_redis),
):
    if credentials:
        try:
            payload = decode_token(credentials.credentials)
            jti = payload.get("jti", "")
            exp = int(payload.get("exp", 0))
            now_ts = int(datetime.now(timezone.utc).timestamp())
            if jti and exp > now_ts:
                redis_svc.blacklist_access_token(jti, exp - now_ts)
        except jwt.PyJWTError:
            pass

    if body and body.refresh_token:
        try:
            r_payload = decode_token(body.refresh_token)
            r_jti = r_payload.get("jti", "")
            if r_jti:
                redis_svc.revoke_refresh_token(current_user.id, r_jti)
        except jwt.PyJWTError:
            pass

    write_audit_log(
        db, current_user, "LOGOUT", "auth", current_user.id, None, get_client_ip(request)
    )
    db.commit()
    return {"message": "Đã đăng xuất thành công"}


@router.get("/me", response_model=UserOut)
def get_me(current_user: User = Depends(get_current_user)):
    return build_user_out(current_user)


@router.post("/change-password")
def change_password(
    body: ChangePasswordRequest,
    request: Request,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
    redis_svc: RedisService = Depends(get_redis),
):
    db_user = db.get(User, current_user.id)
    if not db_user or not verify_password(body.current_password, db_user.password_hash):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Mật khẩu hiện tại không đúng",
        )
    db_user.password_hash = hash_password(body.new_password)
    db_user.must_change_password = False
    redis_svc.revoke_all_user_refresh_tokens(db_user.id)
    write_audit_log(
        db,
        db_user,
        "CHANGE_PASSWORD",
        "users",
        db_user.id,
        None,
        get_client_ip(request),
    )
    db.commit()
    invalidate_user_cache(db_user.username)
    return {"message": "Đã đổi mật khẩu thành công"}
