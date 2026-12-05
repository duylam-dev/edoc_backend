#!/usr/bin/env python3
"""Authorize personal Gmail / Google Drive OAuth 2.0 and store refresh_token in .env."""

from __future__ import annotations

import argparse
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
from pathlib import Path
import sys
from urllib.parse import parse_qs, urlparse

BACKEND_DIR = Path(__file__).resolve().parents[1]
REPO_ROOT = BACKEND_DIR.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.core.gdrive_client import (  # noqa: E402
    GDriveStorageService,
    build_oauth_url,
    exchange_oauth_code,
    extract_oauth_code,
)

DEFAULT_REDIRECT_PORT = 8765


def _upsert_env_file(env_path: Path, updates: dict[str, str]) -> None:
    lines: list[str] = []
    if env_path.exists():
        lines = env_path.read_text(encoding="utf-8").splitlines()

    remaining = dict(updates)
    out: list[str] = []
    for line in lines:
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in line:
            out.append(line)
            continue
        key = line.split("=", 1)[0].strip()
        if key in remaining:
            out.append(f"{key}={remaining.pop(key)}")
        else:
            out.append(line)

    if out and out[-1].strip():
        out.append("")
    for key, val in remaining.items():
        out.append(f"{key}={val}")

    env_path.write_text("\n".join(out) + "\n", encoding="utf-8")


def _wait_for_local_callback(port: int) -> str:
    result: dict[str, str] = {}

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            parsed = urlparse(self.path)
            if parsed.path != "/callback":
                self.send_response(404)
                self.end_headers()
                return
            qs = parse_qs(parsed.query)
            if "error" in qs:
                result["error"] = qs["error"][0]
                msg = f"OAuth error: {result['error']}".encode("utf-8")
            else:
                result["code"] = (qs.get("code") or [""])[0]
                msg = (
                    "<h2>Uy quyen Google Drive thanh cong!</h2>"
                    "<p>Ban co the dong tab trinh duyet nay va quay lai terminal.</p>"
                ).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
            self.wfile.write(msg)

        def log_message(self, format, *args):  # noqa: A002
            pass

    server = HTTPServer(("127.0.0.1", port), Handler)
    try:
        while "code" not in result and "error" not in result:
            server.handle_request()
    finally:
        server.server_close()

    if result.get("error"):
        raise RuntimeError(f"Google OAuth returned error: {result['error']}")
    return result["code"]


def main() -> int:
    parser = argparse.ArgumentParser(description="Setup Google Drive OAuth 2.0 for eDocArchive")
    parser.add_argument("--credentials-json", help="Path to Google OAuth client_secret_*.json")
    parser.add_argument("--client-id", default="", help="Google OAuth Client ID")
    parser.add_argument("--client-secret", default="", help="Google OAuth Client Secret")
    parser.add_argument(
        "--folder-id",
        default="",
        help="Optional existing Google Drive folder ID (leave blank to auto-create eDocArchive folder)",
    )
    parser.add_argument(
        "--folder-name",
        default="eDocArchive",
        help="Root folder name in My Drive when --folder-id is blank (default: eDocArchive)",
    )
    parser.add_argument(
        "--full-drive",
        action="store_true",
        help="Use full 'drive' scope instead of 'drive.file' (needed only if reusing an existing Drive folder)",
    )
    parser.add_argument("--port", type=int, default=DEFAULT_REDIRECT_PORT)
    parser.add_argument(
        "--manual",
        action="store_true",
        help="Paste redirect URL or authorization code manually instead of local callback server",
    )
    parser.add_argument(
        "--env-file",
        default=str(REPO_ROOT / ".env"),
        help="Path to .env file to update",
    )
    parser.add_argument("--no-write-env", action="store_true", help="Do not modify .env file")
    args = parser.parse_args()

    client_id = args.client_id.strip()
    client_secret = args.client_secret.strip()
    if args.credentials_json:
        raw = json.loads(Path(args.credentials_json).read_text(encoding="utf-8"))
        section = raw.get("installed") or raw.get("web") or raw
        client_id = client_id or section.get("client_id", "")
        client_secret = client_secret or section.get("client_secret", "")

    if not client_id or not client_secret:
        print("Thieu --client-id / --client-secret hoac --credentials-json", file=sys.stderr)
        return 1

    redirect_uri = f"http://127.0.0.1:{args.port}/callback"
    auth_link = build_oauth_url(
        client_id,
        redirect_uri=redirect_uri,
        full_drive=bool(args.full_drive or args.folder_id.strip()),
    )
    print("\n1) Mo link sau tren trinh duyet va dang nhap Gmail can luu tru:\n")
    print(auth_link)
    print()

    if args.manual:
        pasted = input("2) Dan URL sau khi redirect hoac ma 'code' vao day: ")
        code = extract_oauth_code(pasted)
    else:
        print(f"2) Dang cho Google chuyen huong ve {redirect_uri} ...")
        code = _wait_for_local_callback(args.port)

    if not code:
        print("Khong nhan duoc authorization code.", file=sys.stderr)
        return 1

    refresh_token = exchange_oauth_code(
        client_id, client_secret, code, redirect_uri=redirect_uri
    )

    svc = GDriveStorageService(
        client_id=client_id,
        client_secret=client_secret,
        refresh_token=refresh_token,
        root_folder_id=args.folder_id,
        root_folder_name=args.folder_name,
    )
    about = svc.get_about()
    root_id = svc._ensure_root_folder()
    user_email = about.get("user", {}).get("emailAddress", "unknown")
    print(f"Ket noi thanh cong Google Drive cua: {user_email}")
    print(f"Thu muc goc eDocArchive ID: {root_id}")

    if not args.no_write_env:
        env_path = Path(args.env_file)
        _upsert_env_file(
            env_path,
            {
                "STORAGE_BACKEND": "gdrive",
                "GOOGLE_DRIVE_CLIENT_ID": client_id,
                "GOOGLE_DRIVE_CLIENT_SECRET": client_secret,
                "GOOGLE_DRIVE_REFRESH_TOKEN": refresh_token,
                "GOOGLE_DRIVE_ROOT_FOLDER_ID": root_id,
                "GOOGLE_DRIVE_ROOT_FOLDER_NAME": args.folder_name,
            },
        )
        print(f"Da cap nhat cau hinh Google Drive vao {env_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
