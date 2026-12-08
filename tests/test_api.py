from datetime import date, timedelta
from io import BytesIO
import os

os.environ["DATABASE_URL"] = "sqlite:///./test_edoc.db"

from fastapi.testclient import TestClient
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.core.database import Base, get_db
from app.core.minio_client import get_minio
from app.core.redis_client import get_redis
from app.core.seed import seed_initial_data
from app.main import app


class FakeRedisService:
    def __init__(self) -> None:
        self.kv: dict[str, str] = {}
        self.attempts: dict[str, int] = {}

    def ping(self) -> bool:
        return True

    def store_refresh_token(self, user_id: int, jti: str, token_hash: str, ttl_seconds: int) -> None:
        self.kv[f"auth:refresh:{user_id}:{jti}"] = token_hash

    def get_refresh_token_hash(self, user_id: int, jti: str) -> str | None:
        return self.kv.get(f"auth:refresh:{user_id}:{jti}")

    def revoke_refresh_token(self, user_id: int, jti: str) -> None:
        self.kv.pop(f"auth:refresh:{user_id}:{jti}", None)

    def revoke_all_user_refresh_tokens(self, user_id: int) -> None:
        prefix = f"auth:refresh:{user_id}:"
        for k in [key for key in self.kv if key.startswith(prefix)]:
            self.kv.pop(k, None)

    def blacklist_access_token(self, jti: str, ttl_seconds: int) -> None:
        self.kv[f"auth:blacklist:{jti}"] = "1"

    def is_access_token_blacklisted(self, jti: str) -> bool:
        return f"auth:blacklist:{jti}" in self.kv

    def check_and_increment_login_attempt(
        self, identifier: str, max_attempts: int = 10, window_seconds: int = 300
    ) -> tuple[bool, int]:
        count = self.attempts.get(identifier, 0) + 1
        self.attempts[identifier] = count
        if count > max_attempts:
            return False, 0
        return True, max_attempts - count

    def reset_login_attempts(self, identifier: str) -> None:
        self.attempts.pop(identifier, None)

    def get_json(self, key: str):
        return None

    def set_json(self, key: str, value, ttl_seconds: int = 300) -> None:
        pass

    def delete_keys(self, *keys: str) -> None:
        pass

    def delete_pattern(self, pattern: str) -> None:
        pass


class _FakeMinioObj:
    def __init__(self, data: bytes) -> None:
        self._data = data

    def stream(self, amt: int = 65536):
        yield self._data

    def close(self) -> None:
        pass

    def release_conn(self) -> None:
        pass


class FakeMinioService:
    def __init__(self) -> None:
        self.bucket = "test-bucket"
        self.objects: dict[str, bytes] = {}

    def ensure_bucket(self) -> None:
        pass

    def health_check(self) -> bool:
        return True

    def upload_bytes(self, object_key: str, data: bytes, content_type: str = "") -> None:
        self.objects[object_key] = data

    def get_object(self, object_key: str):
        if object_key not in self.objects:
            raise KeyError(object_key)
        return _FakeMinioObj(self.objects[object_key])

    def copy_object(self, src_key: str, dst_key: str) -> None:
        if src_key in self.objects:
            self.objects[dst_key] = self.objects[src_key]

    def delete_object(self, object_key: str) -> None:
        self.objects.pop(object_key, None)


@pytest.fixture()
def client():
    test_engine = create_engine(
        "sqlite:///:memory:", connect_args={"check_same_thread": False}, future=True
    )
    # Keep a single connection for sqlite :memory:
    connection = test_engine.connect()
    Base.metadata.create_all(bind=connection)
    TestingSessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=connection)

    db = TestingSessionLocal()
    seed_initial_data(db)
    db.close()
    connection.commit()

    fake_redis = FakeRedisService()
    fake_minio = FakeMinioService()

    def override_get_db():
        session = TestingSessionLocal()
        try:
            yield session
        finally:
            session.close()

    app.dependency_overrides[get_db] = override_get_db
    app.dependency_overrides[get_redis] = lambda: fake_redis
    app.dependency_overrides[get_minio] = lambda: fake_minio

    with TestClient(app) as tc:
        yield tc, fake_minio

    app.dependency_overrides.clear()
    connection.close()
    if os.path.exists("test_edoc.db"):
        os.remove("test_edoc.db")


def _login(tc: TestClient, username: str, password: str) -> dict:
    res = tc.post("/api/v1/auth/login", json={"username": username, "password": password})
    assert res.status_code == 200, res.text
    return res.json()


def test_auth_refresh_and_logout_blacklist(client):
    tc, _ = client
    tokens = _login(tc, "tramanh", "Vanthu@123")
    access = tokens["access_token"]
    refresh = tokens["refresh_token"]

    me = tc.get("/api/v1/auth/me", headers={"Authorization": f"Bearer {access}"})
    assert me.status_code == 200
    assert me.json()["role_code"] == "VAN_THU"

    # Refresh rotation
    ref = tc.post("/api/v1/auth/refresh", json={"refresh_token": refresh})
    assert ref.status_code == 200
    new_access = ref.json()["access_token"]

    # Old refresh token cannot be reused
    reuse = tc.post("/api/v1/auth/refresh", json={"refresh_token": refresh})
    assert reuse.status_code == 401

    # Logout blacklists access token
    out = tc.post(
        "/api/v1/auth/logout",
        headers={"Authorization": f"Bearer {new_access}"},
        json={"refresh_token": ref.json()["refresh_token"]},
    )
    assert out.status_code == 200

    blocked = tc.get("/api/v1/auth/me", headers={"Authorization": f"Bearer {new_access}"})
    assert blocked.status_code == 401


def test_rbac_secret_docs_and_user_management(client):
    tc, _ = client
    admin_tok = _login(tc, "admin", "Admin@123")["access_token"]
    vanthu_tok = _login(tc, "tramanh", "Vanthu@123")["access_token"]

    # Admin creates an employee account
    res_user = tc.post(
        "/api/v1/users",
        headers={"Authorization": f"Bearer {admin_tok}"},
        json={
            "username": "nv01",
            "full_name": "Nhân viên Test",
            "department": "Kế toán",
            "co_so": "HO",
            "password": "User@123",
            "role_code": "NHAN_VIEN",
        },
    )
    assert res_user.status_code == 201, res_user.text
    nv_tok = _login(tc, "nv01", "User@123")["access_token"]

    # Employee cannot create incoming docs
    forb = tc.post(
        "/api/v1/registers/vb-den",
        headers={"Authorization": f"Bearer {nv_tok}"},
        json={"so_ky_hieu": "01/TEST", "noi_gui": "Test", "trich_yeu": "Test"},
    )
    assert forb.status_code == 403

    # Van thu creates 1 normal and 1 secret incoming doc
    r1 = tc.post(
        "/api/v1/registers/vb-den",
        headers={"Authorization": f"Bearer {vanthu_tok}"},
        json={
            "so_ky_hieu": "10/CV-THUONG",
            "noi_gui": "Sở Y tế",
            "trich_yeu": "Thông báo thường",
            "muc_do": "Thường",
        },
    )
    assert r1.status_code == 201
    r2 = tc.post(
        "/api/v1/registers/vb-den",
        headers={"Authorization": f"Bearer {vanthu_tok}"},
        json={
            "so_ky_hieu": "99/CV-MAT",
            "noi_gui": "Ban Giám đốc",
            "trich_yeu": "Tài liệu mật nội bộ",
            "muc_do": "Mật",
        },
    )
    assert r2.status_code == 201

    # Employee only sees the non-secret doc
    nv_list = tc.get("/api/v1/registers/vb-den", headers={"Authorization": f"Bearer {nv_tok}"})
    assert nv_list.status_code == 200
    assert nv_list.json()["total"] == 1
    assert nv_list.json()["items"][0]["so_ky_hieu"] == "10/CV-THUONG"

    # Audit log RBAC & pagination
    assert (
        tc.get("/api/v1/audit-logs", headers={"Authorization": f"Bearer {nv_tok}"}).status_code
        == 403
    )
    assert (
        tc.get("/api/v1/audit-logs", headers={"Authorization": f"Bearer {vanthu_tok}"}).status_code
        == 403
    )
    audit_p1 = tc.get(
        "/api/v1/audit-logs?page=1&page_size=2",
        headers={"Authorization": f"Bearer {admin_tok}"},
    )
    assert audit_p1.status_code == 200, audit_p1.text
    p1_data = audit_p1.json()
    assert p1_data["page"] == 1
    assert p1_data["page_size"] == 2
    assert p1_data["total"] >= 3
    assert len(p1_data["items"]) == 2

    audit_p2 = tc.get(
        "/api/v1/audit-logs?page=2&page_size=2",
        headers={"Authorization": f"Bearer {admin_tok}"},
    )
    assert audit_p2.status_code == 200
    assert audit_p2.json()["page"] == 2
    assert len(audit_p2.json()["items"]) >= 1

    audit_filtered = tc.get(
        "/api/v1/audit-logs?q=nv01&page=1&page_size=25",
        headers={"Authorization": f"Bearer {admin_tok}"},
    )
    assert audit_filtered.status_code == 200
    assert audit_filtered.json()["total"] >= 1



def test_workflow_minio_and_excel_roundtrip(client):
    tc, fake_minio = client
    vanthu_tok = _login(tc, "tramanh", "Vanthu@123")["access_token"]
    headers = {"Authorization": f"Bearer {vanthu_tok}"}

    # 1. Check VBNB auto-numbering is independent per loai_vb
    code_res = tc.get(
        "/api/v1/registers/vb-noi-bo/next-code?loai_vb=Quyết định&year=2026", headers=headers
    )
    assert code_res.status_code == 200
    assert code_res.json()["so_vb"] == "1/2026/QĐ/MDT"

    # 2. Create VBNB Quyết định (#1) and verify next Quyết định is #2 while Thông báo is still #1
    vbnb = tc.post(
        "/api/v1/registers/vb-noi-bo",
        headers=headers,
        json={
            "loai_vb": "Quyết định",
            "trich_yeu": "Quyết định khen thưởng",
            "ngay_vb": "2026-11-30",
        },
    )
    assert vbnb.status_code == 201
    assert vbnb.json()["so_vb"] == "1/2026/QĐ/MDT"
    vbnb_id = vbnb.json()["id"]

    next_qd = tc.get(
        "/api/v1/registers/vb-noi-bo/next-code?loai_vb=Quyết định&year=2026", headers=headers
    )
    assert next_qd.status_code == 200
    assert next_qd.json()["so_vb"] == "2/2026/QĐ/MDT"

    next_tb = tc.get(
        "/api/v1/registers/vb-noi-bo/next-code?loai_vb=Thông báo&year=2026", headers=headers
    )
    assert next_tb.status_code == 200
    assert next_tb.json()["so_vb"] == "1/2026/TB/MDT"

    # Create 153/TB and verify next Thông báo is 154/2026/TB/MDT
    tb_153 = tc.post(
        "/api/v1/registers/vb-noi-bo",
        headers=headers,
        json={
            "so_vb": "153/2026/TB/MDT",
            "loai_vb": "Thông báo",
            "trich_yeu": "Thông báo 153",
            "ngay_vb": "2026-11-30",
        },
    )
    assert tb_153.status_code == 201
    next_tb_154 = tc.get(
        "/api/v1/registers/vb-noi-bo/next-code?loai_vb=Thông báo&year=2026", headers=headers
    )
    assert next_tb_154.status_code == 200
    assert next_tb_154.json()["so_vb"] == "154/2026/TB/MDT"

    # 3. Upload scan file to MinIO
    up = tc.post(
        f"/api/v1/files/vb_noi_bo/{vbnb_id}",
        headers=headers,
        files={"file": ("quyet_dinh.pdf", b"%PDF-1.4 sample content", "application/pdf")},
    )
    assert up.status_code == 200, up.text
    file_id = up.json()["id"]
    assert len(fake_minio.objects) == 1

    # Download stream
    dl = tc.get(f"/api/v1/files/{file_id}/download", headers=headers)
    assert dl.status_code == 200
    assert dl.content == b"%PDF-1.4 sample content"

    # 4. Push to archive (copies MinIO object) & Push to seal
    arch = tc.post(f"/api/v1/registers/vb_noi_bo/{vbnb_id}/push-to-archive", headers=headers)
    assert arch.status_code == 200, arch.text
    arch_id = arch.json()["id"]
    assert arch.json()["scan_file"] is not None
    assert len(fake_minio.objects) == 2

    seal = tc.post(f"/api/v1/registers/vb_noi_bo/{vbnb_id}/push-to-seal", headers=headers)
    assert seal.status_code == 200
    seal_id = seal.json()["id"]

    seal_up = tc.post(
        f"/api/v1/files/dong_dau/{seal_id}",
        headers=headers,
        files={"file": ("dong_dau_scan.pdf", b"%PDF-1.4 sealed scan", "application/pdf")},
    )
    assert seal_up.status_code == 200, seal_up.text
    assert seal_up.json()["original_filename"] == "dong_dau_scan.pdf"
    assert len(fake_minio.objects) == 3

    seal_list = tc.get("/api/v1/registers/dong-dau", headers=headers)
    assert seal_list.status_code == 200
    matched_seal = next(item for item in seal_list.json()["items"] if item["id"] == seal_id)
    assert matched_seal["scan_file"] is not None
    assert matched_seal["scan_file"]["original_filename"] == "dong_dau_scan.pdf"

    seal_del = tc.delete(f"/api/v1/registers/dong-dau/{seal_id}", headers=headers)
    assert seal_del.status_code == 200, seal_del.text
    assert len(fake_minio.objects) == 2

    # 5. Lend from archive, upload signature & confirm return
    loan = tc.post(
        "/api/v1/registers/muon-tra",
        headers=headers,
        json={
            "archive_record_id": arch_id,
            "ma_vb": arch.json()["so_ky_hieu"],
            "ten_vb": arch.json()["ten_trich_yeu"],
            "nguoi_muon": "Phòng Kế toán",
            "ngay_muon": date.today().isoformat(),
            "han_tra": (date.today() + timedelta(days=7)).isoformat(),
        },
    )
    assert loan.status_code == 201
    loan_id = loan.json()["id"]

    sig_up = tc.post(
        f"/api/v1/files/muon_tra/{loan_id}",
        headers=headers,
        files={"file": ("chu_ky_so.png", b"\x89PNG\r\n\x1a\nsig", "image/png")},
    )
    assert sig_up.status_code == 200, sig_up.text
    loans_list = tc.get("/api/v1/registers/muon-tra", headers=headers)
    assert loans_list.status_code == 200
    assert loans_list.json()["items"][0]["signature_file"]["original_filename"] == "chu_ky_so.png"

    # 5b. Employee uploads personal signature & signs loan with 1 click
    me = tc.get("/api/v1/auth/me", headers=headers).json()
    my_sig_up = tc.post(
        f"/api/v1/files/user_signature/{me['id']}",
        headers=headers,
        files={"file": ("my_sig.png", b"\x89PNG\r\n\x1a\nprof", "image/png")},
    )
    assert my_sig_up.status_code == 200, my_sig_up.text
    my_sig_get = tc.get("/api/v1/files/me/signature", headers=headers)
    assert my_sig_get.status_code == 200
    assert my_sig_get.json()["original_filename"] == "my_sig.png"

    signed = tc.post(
        f"/api/v1/registers/muon-tra/{loan_id}/sign-with-profile?ky_nhan=Tr%C3%A2m+Anh",
        headers=headers,
    )
    assert signed.status_code == 200, signed.text
    assert signed.json()["signature_file"]["original_filename"] == "my_sig.png"

    ret = tc.post(f"/api/v1/registers/muon-tra/{loan_id}/confirm-return", headers=headers)
    assert ret.status_code == 200
    assert ret.json()["status_label"] == "Đã trả"

    # 6. Export Excel 6 sheet & Re-import
    exp = tc.get("/api/v1/excel/export", headers=headers)
    assert exp.status_code == 200
    assert len(exp.content) > 1000

    imp = tc.post(
        "/api/v1/excel/import?replace_existing=true",
        headers=headers,
        files={
            "file": (
                "export.xlsx",
                BytesIO(exp.content),
                "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            )
        },
    )
    assert imp.status_code == 200, imp.text
    assert imp.json()["total_imported"] >= 3


def test_epayment_workflow_and_permissions(client):
    tc, _ = client
    admin_tok = _login(tc, "admin", "Admin@123")["access_token"]
    vanthu_tok = _login(tc, "tramanh", "Vanthu@123")["access_token"]
    vt_headers = {"Authorization": f"Bearer {vanthu_tok}"}

    # 1. Seeded 12 default recurring categories
    rec_list = tc.get("/api/v1/epayment/recurring?month=2026-12", headers=vt_headers)
    assert rec_list.status_code == 200, rec_list.text
    assert rec_list.json()["total_count"] == 12
    first_item = rec_list.json()["items"][0]

    # 2. Create voucher linked to recurring item -> upserts vendor & monthly log
    voucher_res = tc.post(
        "/api/v1/epayment/vouchers",
        headers=vt_headers,
        json={
            "voucher_type": "ĐNTT",
            "ma_ct": "01/MEDDENTAL",
            "code": "PC-01",
            "voucher_date": "2026-12-10",
            "period_month": "2026-12",
            "vendor": "Công ty Điện lực Đống Đa",
            "bank_acc": "1100223344",
            "bank_name": "Vietinbank",
            "bank_branch": "Tây Hà Nội",
            "description": "Thanh toán tiền điện tháng 12",
            "items": [
                {
                    "desc": "Tiền điện cơ sở Cát Linh",
                    "unit": "Tháng",
                    "qty": 1,
                    "price": 4500000,
                    "invoice_no": "HD001",
                    "budget_code": "HC005",
                }
            ],
            "recurring_item_id": first_item["id"],
            "approvals": {"creator": "Nguyễn Ngọc Trâm Anh", "ceo": "Trần Phương Bình"},
            "update_vendor_bank": True,
        },
    )
    assert voucher_res.status_code == 201, voucher_res.text
    v_id = voucher_res.json()["id"]
    assert voucher_res.json()["amount"] == 4500000

    # Vendor auto-saved
    vendors = tc.get("/api/v1/epayment/vendors/all", headers=vt_headers)
    assert vendors.status_code == 200
    assert any(v["name"] == "Công ty Điện lực Đống Đa" for v in vendors.json())

    # Upload scan file to voucher & download
    up = tc.post(
        f"/api/v1/files/epayment_voucher/{v_id}",
        headers=vt_headers,
        files={"file": ("hoa_don.pdf", b"%PDF-1.4 fake", "application/pdf")},
    )
    assert up.status_code == 200, up.text
    file_id = up.json()["id"]

    # Create NHAN_VIEN and check RBAC: can read, cannot write/approve
    res_nv = tc.post(
        "/api/v1/users",
        headers={"Authorization": f"Bearer {admin_tok}"},
        json={
            "username": "nv_epay",
            "full_name": "NV Test",
            "department": "Kế toán",
            "co_so": "HO",
            "password": "User@123",
            "role_code": "NHAN_VIEN",
        },
    )
    assert res_nv.status_code == 201
    nv_headers = {"Authorization": f"Bearer {_login(tc, 'nv_epay', 'User@123')['access_token']}"}
    assert tc.get("/api/v1/epayment/vouchers", headers=nv_headers).status_code == 200
    assert (
        tc.post(
            "/api/v1/epayment/vendors",
            headers=nv_headers,
            json={"name": "Blocked Vendor"},
        ).status_code
        == 403
    )
    assert tc.post(f"/api/v1/epayment/vouchers/{v_id}/cycle-status", headers=nv_headers).status_code == 403
    assert tc.get(f"/api/v1/files/{file_id}/download", headers=nv_headers).status_code == 200

    # Cycle status twice -> Đã duyệt -> Đã chi -> auto marks recurring item done
    c1 = tc.post(f"/api/v1/epayment/vouchers/{v_id}/cycle-status", headers=vt_headers)
    assert c1.status_code == 200 and c1.json()["status"] == "Đã duyệt"
    c2 = tc.post(f"/api/v1/epayment/vouchers/{v_id}/cycle-status", headers=vt_headers)
    assert c2.status_code == 200 and c2.json()["status"] == "Đã chi"

    rec_after = tc.get("/api/v1/epayment/recurring?month=2026-12", headers=vt_headers).json()
    matched = next(i for i in rec_after["items"] if i["id"] == first_item["id"])
    assert matched["done"] is True
    assert matched["amount"] == 4500000
    assert matched["scan_file"]["original_filename"] == "hoa_don.pdf"

    # Backup JSON & Excel templates
    bk = tc.get("/api/v1/epayment/backup-json", headers=vt_headers)
    assert bk.status_code == 200 and len(bk.json()["vouchers"]) == 1
    assert tc.get("/api/v1/epayment/vouchers/export-excel", headers=vt_headers).status_code == 200
    assert tc.get("/api/v1/epayment/recurring/excel-template", headers=vt_headers).status_code == 200
    assert tc.get("/api/v1/epayment/vendors/excel-template", headers=vt_headers).status_code == 200

    # Multi-account vendor management: add 2nd STK, verify default stays unchanged, then switch default
    ven_id = next(v["id"] for v in vendors.json() if v["name"] == "Công ty Điện lực Đống Đa")
    add_acc = tc.post(
        f"/api/v1/epayment/vendors/{ven_id}/accounts",
        headers=vt_headers,
        json={
            "account": "9988776655",
            "bank": "MBBank",
            "branch": "Ba Đình",
            "note": "TK phụ",
            "is_default": False,
        },
    )
    assert add_acc.status_code == 201, add_acc.text
    ven_data = add_acc.json()
    assert ven_data["account"] == "1100223344"
    assert len(ven_data["accounts"]) == 2
    second_acc = next(a for a in ven_data["accounts"] if a["account"] == "9988776655")
    assert second_acc["is_default"] is False

    set_def = tc.post(
        f"/api/v1/epayment/vendors/{ven_id}/accounts/{second_acc['id']}/set-default",
        headers=vt_headers,
    )
    assert set_def.status_code == 200, set_def.text
    assert set_def.json()["account"] == "9988776655"
    assert set_def.json()["bank"] == "MBBank"

    # Create a Tạm ứng voucher and a linked Hoàn ứng (ĐNTT tạm ứng) voucher
    adv_res = tc.post(
        "/api/v1/epayment/vouchers",
        headers=vt_headers,
        json={
            "voucher_type": "Tạm ứng",
            "ma_ct": "TU-001",
            "code": "P-TU-01",
            "voucher_date": "2026-12-02",
            "period_month": "2026-12",
            "description": "Tạm ứng chi phí văn phòng phẩm",
            "items": [{"desc": "Tạm ứng mua VPP", "unit": "Lô", "qty": 1, "price": 1000000, "total": 1000000}],
        },
    )
    assert adv_res.status_code == 201, adv_res.text
    adv_id = adv_res.json()["id"]

    hu_res = tc.post(
        "/api/v1/epayment/vouchers",
        headers=vt_headers,
        json={
            "voucher_type": "ĐNTT tạm ứng",
            "ma_ct": "HU-001",
            "code": "P-HU-01",
            "voucher_date": "2026-12-03",
            "period_month": "2026-12",
            "description": "Thanh toán chi phí văn phòng phẩm",
            "advance_paid": 1000000,
            "advance_voucher_id": adv_id,
            "items": [{"desc": "Thanh toán mua VPP", "unit": "Lô", "qty": 1, "price": 900000, "total": 900000}],
        },
    )
    assert hu_res.status_code == 201, hu_res.text
    hu_data = hu_res.json()
    assert hu_data["advance_voucher_id"] == adv_id
    assert hu_data["advance_voucher_ref"] == "TU-001"

    vouchers_list = tc.get("/api/v1/epayment/vouchers", headers=vt_headers).json()["items"]
    adv_listed = next(item for item in vouchers_list if item["id"] == adv_id)
    assert adv_listed["is_settled"] is True
    assert adv_listed["settlement_voucher_id"] == hu_data["id"]
    assert adv_listed["settlement_voucher_ref"] == "HU-001"

    # Lookup by exact linked #id search
    filtered = tc.get(f"/api/v1/epayment/vouchers?q=%23{adv_id}", headers=vt_headers).json()["items"]
    assert len(filtered) == 1 and filtered[0]["id"] == adv_id

    # Inline settlement on a Tạm ứng record without creating a new voucher row
    adv2_res = tc.post(
        "/api/v1/epayment/vouchers",
        headers=vt_headers,
        json={
            "voucher_type": "Tạm ứng",
            "ma_ct": "TU-002",
            "code": "P-TU-02",
            "voucher_date": "2026-12-04",
            "period_month": "2026-12",
            "description": "Tạm ứng công tác phí",
            "items": [{"desc": "Tạm ứng công tác phí", "unit": "Đợt", "qty": 1, "price": 2000000, "total": 2000000}],
        },
    )
    assert adv2_res.status_code == 201, adv2_res.text
    adv2_id = adv2_res.json()["id"]
    before_total = tc.get("/api/v1/epayment/vouchers", headers=vt_headers).json()["total"]

    # Cannot mark settled without a scan file uploaded
    no_scan_res = tc.put(
        f"/api/v1/epayment/vouchers/{adv2_id}/settlement",
        headers=vt_headers,
        json={
            "voucher_date": "2026-12-05",
            "period_month": "2026-12",
            "description": "Thanh toán công tác phí",
            "advance_paid": 2000000,
            "items": [{"desc": "Thanh toán vé xe & lưu trú", "unit": "Đợt", "qty": 1, "price": 1850000, "total": 1850000}],
            "is_settled": True,
        },
    )
    assert no_scan_res.status_code == 400

    # Payment scan (epayment_voucher) alone is NOT enough for settlement; needs epayment_voucher_settlement
    up_pay_scan = tc.post(
        f"/api/v1/files/epayment_voucher/{adv2_id}",
        headers=vt_headers,
        files={"file": ("tam_ung_chung_tu.pdf", b"%PDF-1.4\n%advance\n", "application/pdf")},
    )
    assert up_pay_scan.status_code == 200, up_pay_scan.text

    still_no_settlement_scan = tc.put(
        f"/api/v1/epayment/vouchers/{adv2_id}/settlement",
        headers=vt_headers,
        json={
            "voucher_date": "2026-12-05",
            "period_month": "2026-12",
            "description": "Thanh toán công tác phí",
            "advance_paid": 2000000,
            "items": [{"desc": "Thanh toán vé xe & lưu trú", "unit": "Đợt", "qty": 1, "price": 1850000, "total": 1850000}],
            "is_settled": True,
        },
    )
    assert still_no_settlement_scan.status_code == 400

    # Upload multiple payment scan files (append=true) & multiple settlement scan files
    up_pay_scan2 = tc.post(
        f"/api/v1/files/epayment_voucher/{adv2_id}?append=true",
        headers=vt_headers,
        files={"file": ("hoa_don_2.pdf", b"%PDF-1.4\n%invoice2\n", "application/pdf")},
    )
    assert up_pay_scan2.status_code == 200, up_pay_scan2.text

    # Upload settlement scan files first, then settle
    up_scan = tc.post(
        f"/api/v1/files/epayment_voucher_settlement/{adv2_id}?append=true",
        headers=vt_headers,
        files={"file": ("hoan_ung.pdf", b"%PDF-1.4\n%settlement\n", "application/pdf")},
    )
    assert up_scan.status_code == 200, up_scan.text
    scan_id = up_scan.json()["id"]

    up_scan2 = tc.post(
        f"/api/v1/files/epayment_voucher_settlement/{adv2_id}?append=true",
        headers=vt_headers,
        files={"file": ("hoan_ung_2.pdf", b"%PDF-1.4\n%settlement2\n", "application/pdf")},
    )
    assert up_scan2.status_code == 200, up_scan2.text
    scan_id2 = up_scan2.json()["id"]

    settle_res = tc.put(
        f"/api/v1/epayment/vouchers/{adv2_id}/settlement",
        headers=vt_headers,
        json={
            "voucher_date": "2026-12-05",
            "period_month": "2026-12",
            "vendor": "Công ty Điện lực Đống Đa",
            "bank_acc": "123456789",
            "bank_name": "Vietcombank",
            "description": "Thanh toán công tác phí",
            "advance_paid": 2000000,
            "items": [{"desc": "Thanh toán vé xe & lưu trú", "unit": "Đợt", "qty": 1, "price": 1850000, "total": 1850000}],
            "is_settled": True,
        },
    )
    assert settle_res.status_code == 200, settle_res.text
    settle_data = settle_res.json()
    assert settle_data["id"] == adv2_id
    assert settle_data["voucher_type"] == "Tạm ứng"
    assert settle_data["is_settled"] is True
    assert len(settle_data["scan_files"]) == 2
    assert [f["original_filename"] for f in settle_data["scan_files"]] == [
        "tam_ung_chung_tu.pdf",
        "hoa_don_2.pdf",
    ]
    assert len(settle_data["settlement_scan_files"]) == 2
    assert settle_data["settlement_scan_file"]["original_filename"] == "hoan_ung_2.pdf"
    assert settle_data["settlement_data"]["vendor"] == "Công ty Điện lực Đống Đa"
    assert settle_data["settlement_data"]["bank_acc"] == "123456789"
    assert settle_data["settlement_data"]["description"] == "Thanh toán công tác phí"
    assert settle_data["settlement_data"]["amount"] == 1850000
    after_total = tc.get("/api/v1/epayment/vouchers", headers=vt_headers).json()["total"]
    assert after_total == before_total

    # Cancel settlement manually
    cancel_res = tc.put(
        f"/api/v1/epayment/vouchers/{adv2_id}/settlement",
        headers=vt_headers,
        json={"description": "Thanh toán công tác phí", "advance_paid": 2000000, "is_settled": False},
    )
    assert cancel_res.status_code == 200 and cancel_res.json()["is_settled"] is False

    # Re-settle, delete 1 of 2 settlement scan files (is_settled stays True), then delete the last one -> False
    re_settle = tc.put(
        f"/api/v1/epayment/vouchers/{adv2_id}/settlement",
        headers=vt_headers,
        json={"description": "Thanh toán công tác phí", "advance_paid": 2000000, "is_settled": True},
    )
    assert re_settle.status_code == 200 and re_settle.json()["is_settled"] is True

    del_scan2 = tc.delete(f"/api/v1/files/{scan_id2}", headers=vt_headers)
    assert del_scan2.status_code == 200
    adv2_mid = tc.get(f"/api/v1/epayment/vouchers?q=%23{adv2_id}", headers=vt_headers).json()["items"][0]
    assert len(adv2_mid["settlement_scan_files"]) == 1
    assert adv2_mid["is_settled"] is True

    del_scan = tc.delete(f"/api/v1/files/{scan_id}", headers=vt_headers)
    assert del_scan.status_code == 200
    adv2_after_del = tc.get(f"/api/v1/epayment/vouchers?q=%23{adv2_id}", headers=vt_headers).json()["items"][0]
    assert len(adv2_after_del["scan_files"]) == 2
    assert adv2_after_del["settlement_scan_file"] is None
    assert adv2_after_del["settlement_scan_files"] == []
    assert adv2_after_del["is_settled"] is False

    # Recurring item must only pick vendors from the vendor directory
    bad_rec = tc.post(
        "/api/v1/epayment/recurring",
        headers=vt_headers,
        json={
            "name": "Chi phí ngoài danh bạ",
            "budget_code": "HC999",
            "vendor": "NCC Không Tồn Tại",
            "due_day": 15,
            "default_amount": 500000,
            "month_key": "2026-12",
        },
    )
    assert bad_rec.status_code == 400

    good_rec = tc.post(
        "/api/v1/epayment/recurring",
        headers=vt_headers,
        json={
            "name": "Chi phí điện định kỳ",
            "budget_code": "HC888",
            "vendor": "Công ty Điện lực Đống Đa",
            "due_day": 15,
            "default_amount": 500000,
            "month_key": "2026-12",
        },
    )
    assert good_rec.status_code == 201 and good_rec.json()["vendor"] == "Công ty Điện lực Đống Đa"

    # Quarterly cycle (3 months/time) starting 2026-12 -> due 2026-12 & 2027-03, off-cycle 2027-01
    q_rec = tc.post(
        "/api/v1/epayment/recurring",
        headers=vt_headers,
        json={
            "name": "Thuê văn phòng theo quý",
            "budget_code": "HC777",
            "vendor": "Công ty Điện lực Đống Đa",
            "due_day": 10,
            "cycle_months": 3,
            "start_month": "2026-12",
            "default_amount": 3000000,
            "month_key": "2026-12",
        },
    )
    assert q_rec.status_code == 201, q_rec.text
    q_id = q_rec.json()["id"]
    assert q_rec.json()["cycle_months"] == 3
    assert q_rec.json()["in_cycle"] is True
    assert q_rec.json()["amount"] == 3000000

    jan_items = tc.get("/api/v1/epayment/recurring?month=2027-01", headers=vt_headers).json()["items"]
    jan_q = next(i for i in jan_items if i["id"] == q_id)
    assert jan_q["in_cycle"] is False
    assert jan_q["amount"] == 0
    assert "Ngoài kỳ" in jan_q["due_status"]["label"]

    mar_items = tc.get("/api/v1/epayment/recurring?month=2027-03", headers=vt_headers).json()["items"]
    mar_q = next(i for i in mar_items if i["id"] == q_id)
    assert mar_q["in_cycle"] is True
    assert mar_q["amount"] == 3000000

    # Non-recurring payment item (cycle_months = 0): only active in start_month
    once_rec = tc.post(
        "/api/v1/epayment/recurring",
        headers=vt_headers,
        json={
            "name": "Sửa chữa điều hòa đột xuất",
            "budget_code": "HC666",
            "vendor": "Công ty Điện lực Đống Đa",
            "due_day": 20,
            "cycle_months": 0,
            "start_month": "2026-12",
            "default_amount": 1500000,
            "month_key": "2026-12",
        },
    )
    assert once_rec.status_code == 201, once_rec.text
    once_id = once_rec.json()["id"]
    assert once_rec.json()["cycle_months"] == 0
    assert once_rec.json()["in_cycle"] is True
    jan_items2 = tc.get("/api/v1/epayment/recurring?month=2027-01", headers=vt_headers).json()["items"]
    jan_once = next(i for i in jan_items2 if i["id"] == once_id)
    assert jan_once["in_cycle"] is False
    assert jan_once["amount"] == 0
    assert "Không lặp lại" in jan_once["due_status"]["label"]


def test_gdrive_storage_and_migration():
    import json
    from types import SimpleNamespace
    import httpx
    from app.core.gdrive_client import GDRIVE_BUCKET, GDriveStorageService
    from app.core.minio_client import HybridStorageService, copy_file_object, get_file_object
    from app.models.documents import DocumentFile
    from scripts.migrate_minio_to_gdrive import migrate_all

    # Simulated Google Drive state
    seq = {"id": 0}
    folders: dict[tuple[str, str], str] = {}
    drive_files: dict[str, bytes] = {}
    drive_meta: dict[str, dict] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url == "https://oauth2.googleapis.com/token":
            return httpx.Response(200, json={"access_token": "tok-123", "expires_in": 3600})

        assert request.headers.get("Authorization") == "Bearer tok-123"

        if request.method == "GET" and url.startswith("https://www.googleapis.com/drive/v3/about"):
            return httpx.Response(
                200,
                json={"user": {"emailAddress": "me@gmail.com"}, "storageQuota": {"limit": "15000000000"}},
            )

        if request.method == "GET" and url.startswith("https://www.googleapis.com/drive/v3/files?"):
            q = request.url.params.get("q", "")
            for (parent_id, name), fid in folders.items():
                if f"name = '{name}'" in q and f"'{parent_id}' in parents" in q:
                    return httpx.Response(200, json={"files": [{"id": fid, "name": name}]})
            return httpx.Response(200, json={"files": []})

        if request.method == "POST" and url.startswith("https://www.googleapis.com/drive/v3/files?"):
            payload = json.loads(request.content.decode("utf-8"))
            seq["id"] += 1
            fid = f"gd_{seq['id']}"
            parent = (payload.get("parents") or ["root"])[0]
            folders[(parent, payload["name"])] = fid
            return httpx.Response(200, json={"id": fid})

        if request.method == "POST" and url.startswith("https://www.googleapis.com/upload/drive/v3/files"):
            # Extract multipart JSON + file payload
            raw = request.content
            meta_start = raw.find(b"Content-Type: application/json")
            json_start = raw.find(b"\r\n\r\n", meta_start) + 4
            json_end = raw.find(b"\r\n--edoc_", json_start)
            meta = json.loads(raw[json_start:json_end].decode("utf-8"))
            data_header_end = raw.find(b"\r\n\r\n", json_end) + 4
            data_end = raw.rfind(b"\r\n--edoc_")
            seq["id"] += 1
            fid = f"gd_{seq['id']}"
            drive_files[fid] = raw[data_header_end:data_end]
            drive_meta[fid] = meta
            return httpx.Response(200, json={"id": fid})

        if request.method == "GET" and "alt=media" in url:
            fid = request.url.path.rsplit("/", 1)[-1]
            if fid not in drive_files:
                return httpx.Response(404, text="not found")
            return httpx.Response(200, content=drive_files[fid])

        if request.method == "POST" and url.endswith("/copy?fields=id"):
            src_id = request.url.path.split("/")[-2]
            payload = json.loads(request.content.decode("utf-8"))
            seq["id"] += 1
            fid = f"gd_{seq['id']}"
            drive_files[fid] = drive_files[src_id]
            drive_meta[fid] = payload
            return httpx.Response(200, json={"id": fid})

        if request.method == "DELETE" and "/drive/v3/files/" in url:
            fid = request.url.path.rsplit("/", 1)[-1]
            drive_files.pop(fid, None)
            return httpx.Response(204)

        return httpx.Response(400, text=f"Unhandled {request.method} {url}")

    gdrive = GDriveStorageService(
        client_id="cid",
        client_secret="csec",
        refresh_token="rtok",
        transport=httpx.MockTransport(handler),
    )
    assert gdrive.health_check() is True

    fid = gdrive.upload_bytes("2026/vb_den/9/scan.pdf", b"%PDF-drive", "application/pdf")
    assert fid.startswith("gd_")
    assert drive_meta[fid]["name"] == "scan.pdf"

    stream_obj = gdrive.get_object(fid)
    downloaded = b"".join(stream_obj.stream(64))
    stream_obj.close()
    stream_obj.release_conn()
    assert downloaded == b"%PDF-drive"

    copied_id = gdrive.copy_object(fid, "2026/luu_tru/3/copy.pdf")
    assert copied_id != fid and drive_files[copied_id] == b"%PDF-drive"

    # Cross-backend HybridStorageService copy & migration test
    fake_minio = FakeMinioService()
    fake_minio.upload_bytes("2026/vb_di/1/old.pdf", b"%PDF-old-minio", "application/pdf")
    fake_minio_client = SimpleNamespace(
        client=SimpleNamespace(get_object=lambda bkt, key: fake_minio.get_object(key))
    )

    hybrid = HybridStorageService()
    hybrid.backend_name = "gdrive"
    hybrid._gdrive = gdrive
    hybrid._minio = fake_minio

    old_doc = SimpleNamespace(
        bucket="test-bucket",
        object_key="2026/vb_di/1/old.pdf",
        mime_type="application/pdf",
    )
    old_stream = get_file_object(hybrid, old_doc)
    assert b"".join(old_stream.stream()) == b"%PDF-old-minio"
    old_stream.close()

    cross_id = copy_file_object(hybrid, old_doc, "2026/luu_tru/5/cloned.pdf")
    assert drive_files[cross_id] == b"%PDF-old-minio"

    # Full DB migration run & idempotency
    eng = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False}, future=True)
    Base.metadata.create_all(bind=eng)
    TestSession = sessionmaker(autocommit=False, autoflush=False, bind=eng)
    with TestSession() as db:
        db.add(
            DocumentFile(
                entity_type="vb_di",
                entity_id=1,
                bucket="test-bucket",
                object_key="2026/vb_di/1/old.pdf",
                original_filename="old.pdf",
                mime_type="application/pdf",
                size_bytes=14,
                sha256="x",
                uploaded_by=1,
            )
        )
        db.commit()

    migrated, skipped, failed = migrate_all(
        minio_svc=fake_minio_client, gdrive_svc=gdrive, db_factory=TestSession
    )
    assert (migrated, skipped, failed) == (1, 0, 0)

    # Re-run should skip the already migrated row cleanly
    migrated2, skipped2, failed2 = migrate_all(
        minio_svc=fake_minio_client, gdrive_svc=gdrive, db_factory=TestSession
    )
    assert (migrated2, skipped2, failed2) == (0, 1, 0)

    with TestSession() as db:
        row = db.query(DocumentFile).first()
        assert row.bucket == GDRIVE_BUCKET
        assert drive_files[row.object_key] == b"%PDF-old-minio"

    gdrive.delete_object(fid)
    assert fid not in drive_files


def test_admin_storage_endpoints_rbac(client):
    tc, _ = client
    admin_tok = _login(tc, "admin", "Admin@123")["access_token"]
    vt_tok = _login(tc, "tramanh", "Vanthu@123")["access_token"]

    # Non-admin cannot view or modify storage settings
    forb = tc.get("/api/v1/admin/storage", headers={"Authorization": f"Bearer {vt_tok}"})
    assert forb.status_code == 403

    res = tc.get("/api/v1/admin/storage", headers={"Authorization": f"Bearer {admin_tok}"})
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["active_backend"] == "minio"
    assert "minio" in body and "gdrive" in body

    bad_switch = tc.put(
        "/api/v1/admin/storage",
        headers={"Authorization": f"Bearer {admin_tok}"},
        json={"active_backend": "invalid"},
    )
    assert bad_switch.status_code == 400

    # Backup endpoints RBAC & JSON export
    assert tc.get("/api/v1/admin/backup", headers={"Authorization": f"Bearer {vt_tok}"}).status_code == 403
    bk = tc.get("/api/v1/admin/backup", headers={"Authorization": f"Bearer {admin_tok}"})
    assert bk.status_code == 200 and bk.json()["hour"] == 2 and bk.json()["interval_days"] == 1

    upd_bk = tc.put(
        "/api/v1/admin/backup",
        headers={"Authorization": f"Bearer {admin_tok}"},
        json={"enabled": True, "hour": 3, "interval_days": 7},
    )
    assert (
        upd_bk.status_code == 200
        and upd_bk.json()["hour"] == 3
        and upd_bk.json()["enabled"] is True
        and upd_bk.json()["interval_days"] == 7
    )

    bad_bk = tc.put(
        "/api/v1/admin/backup",
        headers={"Authorization": f"Bearer {admin_tok}"},
        json={"enabled": True, "hour": 3, "interval_days": 0},
    )
    assert bad_bk.status_code == 422

    # Create a voucher before exporting snapshot, then verify restore-upload RBAC & restoration
    create_v = tc.post(
        "/api/v1/epayment/vouchers",
        headers={"Authorization": f"Bearer {vt_tok}"},
        json={
            "voucher_type": "Tạm ứng",
            "ma_ct": "TU-BK-01",
            "code": "TU-01",
            "voucher_date": "2026-12-10",
            "description": "Tam ung backup test",
            "items": [{"desc": "Tam ung", "unit": "Lan", "qty": 1, "price": 500000}],
        },
    )
    assert create_v.status_code == 201, create_v.text
    created_vid = create_v.json()["id"]

    dl_bk = tc.get("/api/v1/admin/backup/download", headers={"Authorization": f"Bearer {admin_tok}"})
    assert dl_bk.status_code == 200
    parsed = dl_bk.json()
    assert parsed["app"] == "eDocArchive MDT"
    assert "incoming_documents" in parsed["tables"] and "epayment_vouchers" in parsed["tables"]
    for u in parsed["tables"]["users"]:
        assert "password_hash" not in u

    # Non-admin cannot restore
    assert (
        tc.post(
            "/api/v1/admin/backup/restore-upload",
            headers={"Authorization": f"Bearer {vt_tok}"},
            files={"file": ("backup.json", dl_bk.content, "application/json")},
        ).status_code
        == 403
    )

    # Invalid JSON rejected with 400 and records restore error status
    assert (
        tc.post(
            "/api/v1/admin/backup/restore-upload",
            headers={"Authorization": f"Bearer {admin_tok}"},
            files={"file": ("bad.json", b"{not-json", "application/json")},
        ).status_code
        == 400
    )
    err_bk_res = tc.get("/api/v1/admin/backup", headers={"Authorization": f"Bearer {admin_tok}"})
    assert err_bk_res.status_code == 200, err_bk_res.text
    err_bk = err_bk_res.json()
    assert err_bk["restore_last_status"] == "error", err_bk
    assert err_bk["restore_last_source"] == "upload"
    assert err_bk["restore_last_filename"] == "bad.json"
    assert err_bk["restore_last_error"]

    # Create an extra voucher after snapshot, then restore snapshot -> extra disappears, original stays
    extra_v = tc.post(
        "/api/v1/epayment/vouchers",
        headers={"Authorization": f"Bearer {vt_tok}"},
        json={
            "voucher_type": "ĐNTT",
            "ma_ct": "TT-BK-02",
            "code": "TT-02",
            "voucher_date": "2026-12-11",
            "description": "Voucher bi xoa khi restore",
            "items": [{"desc": "Tam", "unit": "Lan", "qty": 1, "price": 100000}],
        },
    )
    assert extra_v.status_code == 201, extra_v.text
    extra_vid = extra_v.json()["id"]

    restored = tc.post(
        "/api/v1/admin/backup/restore-upload",
        headers={"Authorization": f"Bearer {admin_tok}"},
        files={"file": ("backup.json", dl_bk.content, "application/json")},
    )
    assert restored.status_code == 200, restored.text
    rbody = restored.json()
    assert "khôi phục" in rbody["message"].lower()
    assert rbody["counts"]["epayment_vouchers"] >= 1
    assert rbody["status"]["restore_last_status"] == "ok"
    assert rbody["status"]["restore_last_source"] == "upload"
    assert rbody["status"]["restore_last_filename"] == "backup.json"
    assert rbody["status"]["restore_last_total_rows"] >= 1
    assert rbody["status"]["active_job"]["running"] is False
    assert rbody["status"]["db_counts"]["epayment_vouchers"] >= 1
    assert any(h["action"] == "BACKUP_RESTORE_UPLOAD" for h in rbody["status"]["history"])

    # Admin login password preserved after restore
    relogin = _login(tc, "admin", "Admin@123")
    assert "access_token" in relogin

    v_ids = [
        row["id"]
        for row in tc.get("/api/v1/epayment/vouchers", headers={"Authorization": f"Bearer {vt_tok}"}).json()["items"]
    ]
    assert created_vid in v_ids
    assert extra_vid not in v_ids


def test_daily_gdrive_backup_replaces_old_file():
    import json
    from unittest.mock import MagicMock
    from app.core.backup_service import (
        build_full_backup_payload,
        restore_from_gdrive_backup,
        restore_full_backup_payload,
        run_due_daily_backup,
        run_gdrive_full_backup,
    )
    from app.core.minio_client import HybridStorageService, save_system_settings
    from app.core.security import verify_password
    from app.models.auth import User
    from app.models.epayment import EPaymentVoucher

    eng = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False}, future=True)
    Base.metadata.create_all(bind=eng)
    TestSession = sessionmaker(autocommit=False, autoflush=False, bind=eng)
    with TestSession() as db:
        seed_initial_data(db)

    stored_drive: dict[str, tuple[str, bytes]] = {}
    seq = {"n": 0}

    fake_gdrive = MagicMock()
    fake_gdrive.is_configured = True
    fake_gdrive.root_folder_name = "eDocArchive"

    def fake_upload(object_key: str, data: bytes, content_type: str = "") -> str:
        seq["n"] += 1
        fid = f"gd_bk_{seq['n']}"
        stored_drive[fid] = (object_key.rsplit("/", 1)[-1], data)
        return fid

    def fake_list(_parts):
        return [{"id": fid, "name": info[0]} for fid, info in stored_drive.items()]

    def fake_delete(fid: str) -> None:
        stored_drive.pop(fid, None)

    def fake_get_object(fid: str):
        return _FakeMinioObj(stored_drive[fid][1])

    fake_gdrive.upload_bytes.side_effect = fake_upload
    fake_gdrive.list_folder_files.side_effect = fake_list
    fake_gdrive.delete_object.side_effect = fake_delete
    fake_gdrive.get_object.side_effect = fake_get_object

    hybrid = HybridStorageService()
    hybrid._gdrive = fake_gdrive

    with TestSession() as db:
        st1 = run_gdrive_full_backup(db, hybrid, trigger="manual")
        assert st1["last_status"] == "ok"
        first_id = st1["last_file_id"]
        assert list(stored_drive.keys()) == [first_id]
        snap = json.loads(stored_drive[first_id][1].decode("utf-8"))
        assert len(snap["tables"]["users"]) >= 2

        # Scheduled check on the same day should NOT run again
        assert run_due_daily_backup(db, hybrid) is False

        # interval_days=3 should skip when last backup was 1 day ago
        one_day_ago = (date.today() - timedelta(days=1)).isoformat()
        save_system_settings(
            db,
            {"backup_last_date": one_day_ago, "backup_hour": "0", "backup_enabled": "1", "backup_interval_days": "3"},
        )
        db.commit()
        assert run_due_daily_backup(db, hybrid) is False

        # interval_days=3 should run when last backup was >= 3 days ago, replacing old file
        three_days_ago = (date.today() - timedelta(days=3)).isoformat()
        save_system_settings(
            db,
            {"backup_last_date": three_days_ago, "backup_hour": "0", "backup_enabled": "1", "backup_interval_days": "3"},
        )
        db.commit()
        assert run_due_daily_backup(db, hybrid) is True
        assert first_id not in stored_drive
        assert len(stored_drive) == 1
        second_id = next(iter(stored_drive.keys()))
        assert second_id != first_id

        # Test self-FK EPaymentVoucher & password_hash preservation on full restore
        admin_u = db.query(User).filter(User.username == "admin").one()
        tu = EPaymentVoucher(
            ma_ct="TU-2026-0001",
            code="TU-01",
            voucher_type="Tạm ứng",
            voucher_date=date(2026, 12, 10),
            description="Tam ung goc",
            amount=1200000,
            created_by=admin_u.id,
        )
        db.add(tu)
        db.flush()
        hu = EPaymentVoucher(
            ma_ct="HU-2026-0001",
            code="HU-01",
            voucher_type="Thanh toán tạm ứng",
            voucher_date=date(2026, 12, 11),
            description="Hoan ung lien ket",
            amount=1000000,
            advance_voucher_id=tu.id,
            created_by=admin_u.id,
        )
        db.add(hu)
        db.commit()

        # Upload new backup containing self-FK vouchers to fake Google Drive
        st2 = run_gdrive_full_backup(db, hybrid, trigger="manual")
        assert st2["last_status"] == "ok"

        # Mutate database: wipe vouchers and change admin full_name
        db.query(EPaymentVoucher).update({EPaymentVoucher.advance_voucher_id: None})
        db.query(EPaymentVoucher).delete()
        admin_u.full_name = "Tam bi doi ten"
        db.commit()
        assert db.query(EPaymentVoucher).count() == 0

        # Restore directly from Google Drive backup
        fname, counts = restore_from_gdrive_backup(db, hybrid)
        assert fname.startswith("edoc_archive_backup_")
        assert counts["epayment_vouchers"] == 2
        assert db.query(EPaymentVoucher).count() == 2
        restored_hu = db.query(EPaymentVoucher).filter(EPaymentVoucher.ma_ct == "HU-2026-0001").one()
        restored_tu = db.query(EPaymentVoucher).filter(EPaymentVoucher.ma_ct == "TU-2026-0001").one()
        assert restored_hu.advance_voucher_id == restored_tu.id

        restored_admin = db.query(User).filter(User.username == "admin").one()
        assert restored_admin.full_name != "Tam bi doi ten"
        assert verify_password("Admin@123", restored_admin.password_hash)

        # Direct payload restore also preserves payload cleanly
        direct = restore_full_backup_payload(db, build_full_backup_payload(db))
        assert direct["epayment_vouchers"] == 2


def test_ip_whitelist_enforcement_and_rbac(client):
    tc, _ = client
    admin_tok = _login(tc, "admin", "Admin@123")["access_token"]
    vt_tok = _login(tc, "tramanh", "Vanthu@123")["access_token"]

    # Non-admin forbidden
    assert tc.get("/api/v1/admin/ip-whitelist", headers={"Authorization": f"Bearer {vt_tok}"}).status_code == 403

    # Default state is disabled
    init_res = tc.get(
        "/api/v1/admin/ip-whitelist",
        headers={"Authorization": f"Bearer {admin_tok}", "CF-Connecting-IP": "203.0.113.10"},
    )
    assert init_res.status_code == 200
    init_body = init_res.json()
    assert init_body["enabled"] is False
    assert init_body["your_ip"] == "203.0.113.10"
    assert init_body["your_ipv6_subnet"] == ""
    assert init_body["via_cloudflare"] is True

    v6_info = tc.get(
        "/api/v1/admin/ip-whitelist",
        headers={"Authorization": f"Bearer {admin_tok}", "CF-Connecting-IP": "2401:d800:5f70:3ca1:b822:b7ff:fe81:364e"},
    ).json()
    assert v6_info["your_ipv6_subnet"] == "2401:d800:5f70:3ca1::/64"

    # Invalid IP/CIDR rejected
    bad_ip = tc.put(
        "/api/v1/admin/ip-whitelist",
        headers={"Authorization": f"Bearer {admin_tok}"},
        json={"enabled": True, "allow_localhost": True, "entries": [{"ip": "999.999.1.1", "note": "bad"}]},
    )
    assert bad_ip.status_code == 400

    # Anti-lockout prevents enabling when admin's own CF IP is missing
    lockout = tc.put(
        "/api/v1/admin/ip-whitelist",
        headers={"Authorization": f"Bearer {admin_tok}", "CF-Connecting-IP": "203.0.113.10"},
        json={
            "enabled": True,
            "allow_localhost": False,
            "entries": [{"ip": "198.51.100.5", "note": "Other office"}],
        },
    )
    assert lockout.status_code == 400

    # Save valid whitelist with single IP + CIDR range
    ok_save = tc.put(
        "/api/v1/admin/ip-whitelist",
        headers={"Authorization": f"Bearer {admin_tok}", "CF-Connecting-IP": "203.0.113.10"},
        json={
            "enabled": True,
            "allow_localhost": False,
            "entries": [
                {"ip": "203.0.113.10", "note": "Admin IP"},
                {"ip": "198.51.100.0/24", "note": "Office subnet"},
                {"ip": "2401:d800:5f70:3ca1::/64", "note": "Office WiFi IPv6"},
            ],
        },
    )
    assert ok_save.status_code == 200, ok_save.text
    assert ok_save.json()["enabled"] is True
    assert len(ok_save.json()["entries"]) == 3

    # Allowed IPs pass /api/v1/ip-check and authenticated routes (including another device in same IPv6 /64)
    assert tc.get("/api/v1/ip-check", headers={"CF-Connecting-IP": "203.0.113.10"}).status_code == 200
    assert tc.get("/api/v1/ip-check", headers={"X-Forwarded-For": "198.51.100.42"}).status_code == 200
    assert (
        tc.get(
            "/api/v1/ip-check",
            headers={"CF-Connecting-IP": "2401:d800:5f70:3ca1:1111:2222:3333:4444"},
        ).status_code
        == 200
    )
    assert (
        tc.get(
            "/api/v1/auth/me",
            headers={"Authorization": f"Bearer {admin_tok}", "CF-Connecting-IP": "203.0.113.10"},
        ).status_code
        == 200
    )

    # Blocked IP rejected with 403 on ip-check & API, while /health stays open
    blk = tc.get("/api/v1/ip-check", headers={"CF-Connecting-IP": "8.8.8.8", "X-Original-URI": "/"})
    assert blk.status_code == 403
    # Noisy /favicon.ico and repeated hits deduplicate into 1 entry per IP
    assert tc.get("/api/v1/ip-check", headers={"CF-Connecting-IP": "8.8.8.8", "X-Original-URI": "/favicon.ico"}).status_code == 403
    assert tc.get("/api/v1/ip-check", headers={"CF-Connecting-IP": "8.8.8.8", "X-Original-URI": "/"}).status_code == 403
    assert tc.get("/health", headers={"CF-Connecting-IP": "8.8.8.8"}).status_code == 200

    # Spoofed CF-Connecting-IP from a direct LAN X-Real-IP is rejected
    spoof = tc.get(
        "/api/v1/ip-check",
        headers={"X-Real-IP": "192.168.1.50", "CF-Connecting-IP": "203.0.113.10"},
    )
    assert spoof.status_code == 403

    # Recent blocked log deduplicates 8.8.8.8 to 1 row with count == 2
    status_after = tc.get(
        "/api/v1/admin/ip-whitelist",
        headers={"Authorization": f"Bearer {admin_tok}", "CF-Connecting-IP": "203.0.113.10"},
    ).json()
    matched_8 = [b for b in status_after["recent_blocked"] if b["ip"] == "8.8.8.8"]
    assert len(matched_8) == 1 and matched_8[0]["count"] == 2 and matched_8[0]["path"] == "/"

    # WebSocket real-time push test
    with tc.websocket_connect(
        f"/api/v1/admin/ip-whitelist/ws?token={admin_tok}",
        headers={"CF-Connecting-IP": "203.0.113.10"},
    ) as ws:
        init_msg = ws.receive_json()
        assert init_msg["type"] == "blocked_ips"
        assert any(b["ip"] == "8.8.8.8" for b in init_msg["recent_blocked"])

        ws.send_text("ping")
        assert ws.receive_text() == "pong"

        # Blocking a new IP triggers real-time WS broadcast
        assert tc.get("/api/v1/ip-check", headers={"CF-Connecting-IP": "1.2.3.4", "X-Original-URI": "/"}).status_code == 403
        push1 = ws.receive_json()
        assert push1["type"] == "blocked_ips"
        assert any(b["ip"] == "1.2.3.4" and b["count"] == 1 for b in push1["recent_blocked"])

    cleared = tc.delete(
        "/api/v1/admin/ip-whitelist/blocked",
        headers={"Authorization": f"Bearer {admin_tok}", "CF-Connecting-IP": "203.0.113.10"},
    )
    assert cleared.status_code == 200 and cleared.json()["recent_blocked"] == []






