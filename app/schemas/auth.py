from datetime import datetime
from typing import Annotated, Any

from pydantic import BaseModel, BeforeValidator, ConfigDict, Field

from app.core.timezone import ensure_vn_tz

VNDateTime = Annotated[datetime, BeforeValidator(ensure_vn_tz)]


class PermissionOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    code: str
    module: str
    description: str


class RoleOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    code: str
    name: str
    description: str
    permissions: list[PermissionOut] = []


class RolePermissionsUpdate(BaseModel):
    permission_codes: list[str]


class UserOut(BaseModel):
    id: int
    username: str
    email: str | None = None
    full_name: str
    department: str
    co_so: str
    is_active: bool
    must_change_password: bool = False
    role_code: str
    role_name: str
    permissions: list[str]
    created_at: VNDateTime


class UserCreate(BaseModel):
    username: str = Field(..., min_length=3, max_length=64)
    email: str | None = None
    full_name: str = Field(..., min_length=1, max_length=150)
    department: str = ""
    co_so: str = "HO"
    password: str = Field(..., min_length=6, max_length=128)
    role_code: str = "NHAN_VIEN"
    is_active: bool = True


class UserUpdate(BaseModel):
    email: str | None = None
    full_name: str | None = Field(default=None, min_length=1, max_length=150)
    department: str | None = None
    co_so: str | None = None
    role_code: str | None = None
    is_active: bool | None = None
    password: str | None = Field(default=None, min_length=6, max_length=128)


class LoginRequest(BaseModel):
    username: str = Field(..., min_length=1)
    password: str = Field(..., min_length=1)


class RefreshRequest(BaseModel):
    refresh_token: str = Field(..., min_length=1)


class ChangePasswordRequest(BaseModel):
    current_password: str = Field(..., min_length=1)
    new_password: str = Field(..., min_length=6, max_length=128)


class AdminResetPasswordRequest(BaseModel):
    new_password: str | None = Field(default=None, min_length=6, max_length=128)


class AdminResetPasswordOut(BaseModel):
    user_id: int
    username: str
    temporary_password: str
    must_change_password: bool


class TokenResponse(BaseModel):
    access_token: str
    refresh_token: str
    token_type: str = "bearer"
    expires_in: int
    user: UserOut


class AuditLogOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    user_id: int | None
    username: str
    action: str
    resource_type: str
    resource_id: str
    detail_json: dict[str, Any] | None = None
    ip_address: str
    created_at: VNDateTime
