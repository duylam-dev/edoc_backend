import json
import threading
import time
from typing import BinaryIO
from urllib.parse import parse_qs, urlencode, urlparse
import uuid

import httpx

from app.core.config import get_settings

GDRIVE_BUCKET = "gdrive"
OAUTH_AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
OAUTH_TOKEN_URL = "https://oauth2.googleapis.com/token"
DEFAULT_REDIRECT_URI = "http://127.0.0.1:8765/callback"
DRIVE_FILES_URL = "https://www.googleapis.com/drive/v3/files"
DRIVE_UPLOAD_URL = "https://www.googleapis.com/upload/drive/v3/files"
DRIVE_ABOUT_URL = "https://www.googleapis.com/drive/v3/about"
FOLDER_MIME = "application/vnd.google-apps.folder"


def build_oauth_url(
    client_id: str,
    redirect_uri: str = DEFAULT_REDIRECT_URI,
    full_drive: bool = False,
) -> str:
    scope = (
        "https://www.googleapis.com/auth/drive"
        if full_drive
        else "https://www.googleapis.com/auth/drive.file"
    )
    params = {
        "client_id": client_id.strip(),
        "redirect_uri": redirect_uri,
        "response_type": "code",
        "scope": scope,
        "access_type": "offline",
        "prompt": "consent",
    }
    return f"{OAUTH_AUTH_URL}?{urlencode(params)}"


def extract_oauth_code(code_or_url: str) -> str:
    raw = (code_or_url or "").strip()
    if raw.startswith("http://") or raw.startswith("https://"):
        qs = parse_qs(urlparse(raw).query)
        return (qs.get("code") or [""])[0]
    return raw


def exchange_oauth_code(
    client_id: str,
    client_secret: str,
    code_or_url: str,
    redirect_uri: str = DEFAULT_REDIRECT_URI,
    transport: httpx.BaseTransport | None = None,
) -> str:
    code = extract_oauth_code(code_or_url)
    if not code:
        raise RuntimeError("Thiếu mã ủy quyền Google OAuth (code)")
    with httpx.Client(timeout=30.0, transport=transport) as client:
        resp = client.post(
            OAUTH_TOKEN_URL,
            data={
                "client_id": client_id.strip(),
                "client_secret": client_secret.strip(),
                "code": code,
                "redirect_uri": redirect_uri,
                "grant_type": "authorization_code",
            },
        )
    if resp.status_code >= 400:
        raise RuntimeError(f"Đổi mã OAuth thất bại ({resp.status_code}): {resp.text}")
    refresh_token = resp.json().get("refresh_token", "")
    if not refresh_token:
        raise RuntimeError(
            "Google không trả về refresh_token. Hãy thử thu hồi quyền cũ tại myaccount.google.com/permissions rồi cấp quyền lại."
        )
    return refresh_token


def _escape_drive_query(value: str) -> str:
    return value.replace("\\", "\\\\").replace("'", "\\'")


class _GDriveStreamObject:
    """Wrap an httpx streaming response with MinIO's stream/close/release_conn contract."""

    def __init__(self, stream_ctx) -> None:
        self._stream_ctx = stream_ctx
        self._closed = False
        self._response = stream_ctx.__enter__()
        if self._response.status_code >= 400:
            body = self._response.read().decode("utf-8", errors="ignore")
            self.close()
            raise RuntimeError(f"Google Drive download failed ({self._response.status_code}): {body}")

    def stream(self, amt: int = 65536):
        yield from self._response.iter_bytes(chunk_size=amt)

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            self._stream_ctx.__exit__(None, None, None)
        except Exception:
            pass

    def release_conn(self) -> None:
        self.close()


class GDriveStorageService:
    """Google Drive REST API v3 storage backend using personal OAuth 2.0 refresh token."""

    def __init__(
        self,
        client_id: str | None = None,
        client_secret: str | None = None,
        refresh_token: str | None = None,
        root_folder_id: str | None = None,
        root_folder_name: str | None = None,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        settings = get_settings()
        self.bucket = GDRIVE_BUCKET
        self.client_id = (client_id if client_id is not None else settings.GOOGLE_DRIVE_CLIENT_ID).strip()
        self.client_secret = (
            client_secret if client_secret is not None else settings.GOOGLE_DRIVE_CLIENT_SECRET
        ).strip()
        self.refresh_token = (
            refresh_token if refresh_token is not None else settings.GOOGLE_DRIVE_REFRESH_TOKEN
        ).strip()
        self.root_folder_id = (
            root_folder_id if root_folder_id is not None else settings.GOOGLE_DRIVE_ROOT_FOLDER_ID
        ).strip()
        self.root_folder_name = (
            root_folder_name
            if root_folder_name is not None
            else settings.GOOGLE_DRIVE_ROOT_FOLDER_NAME
        ).strip() or "eDocArchive"

        self._client = httpx.Client(
            timeout=httpx.Timeout(60.0, connect=15.0),
            transport=transport,
        )
        self._token_lock = threading.Lock()
        self._access_token = ""
        self._token_expires_at = 0.0

        self._folder_lock = threading.Lock()
        self._resolved_root_id = self.root_folder_id
        self._folder_cache: dict[tuple[str, str], str] = {}

    @property
    def is_configured(self) -> bool:
        return bool(self.client_id and self.client_secret and self.refresh_token)

    def _get_access_token(self) -> str:
        if not self.is_configured:
            raise RuntimeError(
                "Chưa cấu hình Google Drive OAuth (GOOGLE_DRIVE_CLIENT_ID / CLIENT_SECRET / REFRESH_TOKEN)"
            )
        now = time.monotonic()
        if self._access_token and now < self._token_expires_at - 60:
            return self._access_token

        with self._token_lock:
            now = time.monotonic()
            if self._access_token and now < self._token_expires_at - 60:
                return self._access_token

            resp = self._client.post(
                OAUTH_TOKEN_URL,
                data={
                    "client_id": self.client_id,
                    "client_secret": self.client_secret,
                    "refresh_token": self.refresh_token,
                    "grant_type": "refresh_token",
                },
            )
            if resp.status_code >= 400:
                raise RuntimeError(f"Không thể làm mới token Google Drive ({resp.status_code}): {resp.text}")
            payload = resp.json()
            token = payload.get("access_token", "")
            if not token:
                raise RuntimeError("Google OAuth không trả về access_token")
            expires_in = float(payload.get("expires_in", 3600) or 3600)
            self._access_token = token
            self._token_expires_at = time.monotonic() + expires_in
            return self._access_token

    def _auth_headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self._get_access_token()}"}

    def _request(self, method: str, url: str, **kwargs) -> httpx.Response:
        headers = dict(kwargs.pop("headers", {}) or {})
        headers.update(self._auth_headers())
        resp = self._client.request(method, url, headers=headers, **kwargs)
        if resp.status_code == 401:
            # Invalidate cached access token and retry once cleanly
            with self._token_lock:
                self._access_token = ""
                self._token_expires_at = 0.0
            headers.update(self._auth_headers())
            resp = self._client.request(method, url, headers=headers, **kwargs)
        return resp

    def _find_or_create_folder(self, parent_id: str, name: str) -> str:
        cache_key = (parent_id, name)
        with self._folder_lock:
            cached = self._folder_cache.get(cache_key)
            if cached:
                return cached

            query = (
                f"name = '{_escape_drive_query(name)}' "
                f"and '{_escape_drive_query(parent_id)}' in parents "
                f"and mimeType = '{FOLDER_MIME}' "
                f"and trashed = false"
            )
            list_resp = self._request(
                "GET",
                DRIVE_FILES_URL,
                params={"q": query, "fields": "files(id,name)", "spaces": "drive", "pageSize": 1},
            )
            if list_resp.status_code >= 400:
                raise RuntimeError(
                    f"Lỗi tìm thư mục Google Drive '{name}' ({list_resp.status_code}): {list_resp.text}"
                )
            files = list_resp.json().get("files", [])
            if files:
                folder_id = files[0]["id"]
                self._folder_cache[cache_key] = folder_id
                return folder_id

            create_resp = self._request(
                "POST",
                DRIVE_FILES_URL,
                params={"fields": "id"},
                json={"name": name, "mimeType": FOLDER_MIME, "parents": [parent_id]},
            )
            if create_resp.status_code >= 400:
                raise RuntimeError(
                    f"Lỗi tạo thư mục Google Drive '{name}' ({create_resp.status_code}): {create_resp.text}"
                )
            folder_id = create_resp.json()["id"]
            self._folder_cache[cache_key] = folder_id
            return folder_id

    def _ensure_root_folder(self) -> str:
        if self._resolved_root_id:
            return self._resolved_root_id
        self._resolved_root_id = self._find_or_create_folder("root", self.root_folder_name)
        return self._resolved_root_id

    def _resolve_target(self, object_key: str) -> tuple[str, str]:
        parts = [p for p in object_key.strip("/").split("/") if p]
        if not parts:
            parts = ["scan.bin"]
        parent_id = self._ensure_root_folder()
        for folder_name in parts[:-1]:
            parent_id = self._find_or_create_folder(parent_id, folder_name)
        return parent_id, parts[-1][:255]

    def ensure_bucket(self) -> None:
        self._ensure_root_folder()

    def get_about(self) -> dict:
        resp = self._request(
            "GET",
            DRIVE_ABOUT_URL,
            params={"fields": "user(displayName,emailAddress),storageQuota(limit,usage)"},
        )
        if resp.status_code >= 400:
            raise RuntimeError(f"Google Drive about failed ({resp.status_code}): {resp.text}")
        return resp.json()

    def health_check(self) -> bool:
        try:
            if not self.is_configured:
                return False
            self.get_about()
            return True
        except Exception:
            return False

    def upload_bytes(
        self,
        object_key: str,
        data: bytes,
        content_type: str = "application/octet-stream",
    ) -> str:
        parent_id, filename = self._resolve_target(object_key)
        metadata = json.dumps(
            {
                "name": filename,
                "parents": [parent_id],
            },
            ensure_ascii=False,
        ).encode("utf-8")

        boundary = f"edoc_{uuid.uuid4().hex}"
        mime = (content_type or "application/octet-stream").replace("\r", "").replace("\n", "")
        body = (
            f"--{boundary}\r\n"
            f"Content-Type: application/json; charset=UTF-8\r\n\r\n"
        ).encode("utf-8") + metadata + (
            f"\r\n--{boundary}\r\n"
            f"Content-Type: {mime}\r\n\r\n"
        ).encode("utf-8") + data + f"\r\n--{boundary}--\r\n".encode("utf-8")

        resp = self._request(
            "POST",
            DRIVE_UPLOAD_URL,
            params={"uploadType": "multipart", "fields": "id"},
            headers={"Content-Type": f"multipart/related; boundary={boundary}"},
            content=body,
        )
        if resp.status_code >= 400:
            raise RuntimeError(f"Lỗi tải file lên Google Drive ({resp.status_code}): {resp.text}")
        return str(resp.json()["id"])

    def upload_stream(
        self,
        object_key: str,
        stream: BinaryIO,
        length: int,
        content_type: str = "application/octet-stream",
    ) -> str:
        data = stream.read(length) if length > 0 else stream.read()
        return self.upload_bytes(object_key, data, content_type=content_type)

    def get_object(self, object_key: str) -> _GDriveStreamObject:
        stream_ctx = self._client.stream(
            "GET",
            f"{DRIVE_FILES_URL}/{object_key}",
            params={"alt": "media"},
            headers=self._auth_headers(),
        )
        try:
            return _GDriveStreamObject(stream_ctx)
        except RuntimeError as exc:
            if "(401)" not in str(exc):
                raise
            with self._token_lock:
                self._access_token = ""
                self._token_expires_at = 0.0
            retry_ctx = self._client.stream(
                "GET",
                f"{DRIVE_FILES_URL}/{object_key}",
                params={"alt": "media"},
                headers=self._auth_headers(),
            )
            return _GDriveStreamObject(retry_ctx)

    def copy_object(self, src_key: str, dst_key: str) -> str:
        parent_id, filename = self._resolve_target(dst_key)
        resp = self._request(
            "POST",
            f"{DRIVE_FILES_URL}/{src_key}/copy",
            params={"fields": "id"},
            json={
                "name": filename,
                "parents": [parent_id],
            },
        )
        if resp.status_code >= 400:
            raise RuntimeError(f"Lỗi sao chép file trên Google Drive ({resp.status_code}): {resp.text}")
        return str(resp.json()["id"])

    def delete_object(self, object_key: str) -> None:
        if not object_key:
            return
        resp = self._request("DELETE", f"{DRIVE_FILES_URL}/{object_key}")
        if resp.status_code not in (200, 204, 404):
            raise RuntimeError(f"Lỗi xóa file trên Google Drive ({resp.status_code}): {resp.text}")

    def list_folder_files(self, folder_parts: list[str]) -> list[dict]:
        """List non-folder files inside a subfolder under root (returns [{id, name}, ...])."""
        parent_id = self._ensure_root_folder()
        for folder_name in folder_parts:
            parent_id = self._find_or_create_folder(parent_id, folder_name)
        query = (
            f"'{_escape_drive_query(parent_id)}' in parents "
            f"and mimeType != '{FOLDER_MIME}' "
            f"and trashed = false"
        )
        resp = self._request(
            "GET",
            DRIVE_FILES_URL,
            params={
                "q": query,
                "fields": "files(id,name,modifiedTime)",
                "spaces": "drive",
                "pageSize": 100,
            },
        )
        if resp.status_code >= 400:
            raise RuntimeError(
                f"Lỗi liệt kê file trên Google Drive ({resp.status_code}): {resp.text}"
            )
        return resp.json().get("files", [])
