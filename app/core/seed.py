from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.core.security import hash_password
from app.models.auth import Permission, Role, RolePermission, User
from app.models.catalog import CatalogItem
from app.models.epayment import EPaymentRecurringItem

PERMISSIONS_DATA: list[tuple[str, str, str]] = [
    ("overview:read", "overview", "Xem trang Tổng quan & Cảnh báo"),
    ("vb_den:read", "vb_den", "Xem Sổ Văn bản đến"),
    ("vb_den:write", "vb_den", "Thêm / Sửa Văn bản đến"),
    ("vb_den:delete", "vb_den", "Xóa Văn bản đến"),
    ("vb_di:read", "vb_di", "Xem Sổ Văn bản đi"),
    ("vb_di:write", "vb_di", "Thêm / Sửa Văn bản đi"),
    ("vb_di:delete", "vb_di", "Xóa Văn bản đi"),
    ("vb_noi_bo:read", "vb_noi_bo", "Xem Sổ Văn bản nội bộ"),
    ("vb_noi_bo:write", "vb_noi_bo", "Thêm / Sửa Văn bản nội bộ"),
    ("vb_noi_bo:delete", "vb_noi_bo", "Xóa Văn bản nội bộ"),
    ("luu_tru:read", "luu_tru", "Xem Kho lưu trữ"),
    ("luu_tru:write", "luu_tru", "Thêm / Sửa Hồ sơ lưu trữ"),
    ("luu_tru:delete", "luu_tru", "Xóa Hồ sơ lưu trữ"),
    ("muon_tra:read", "muon_tra", "Xem Sổ Mượn - Trả"),
    ("muon_tra:write", "muon_tra", "Lập phiếu Mượn / Xác nhận trả"),
    ("muon_tra:sign", "muon_tra", "Tải chữ ký số / chữ ký lên phiếu Mượn - Trả"),
    ("muon_tra:delete", "muon_tra", "Xóa phiếu Mượn - Trả"),
    ("dong_dau:read", "dong_dau", "Xem Sổ ĐK Đóng dấu"),
    ("dong_dau:write", "dong_dau", "Đăng ký / Sửa Đóng dấu"),
    ("dong_dau:delete", "dong_dau", "Xóa bản ghi Đóng dấu"),
    ("epayment:read", "epayment", "Xem phân hệ ePayment (Đầu mục tháng, Phiếu ĐNTT, Danh bạ NCC)"),
    ("epayment:write", "epayment", "Thêm / Sửa đầu mục, Phiếu ĐNTT/Tạm ứng và Danh bạ NCC"),
    ("epayment:approve", "epayment", "Duyệt / Chuyển trạng thái chi tiền trên Phiếu ePayment"),
    ("epayment:delete", "epayment", "Xóa đầu mục, Phiếu ĐNTT và Nhà cung cấp ePayment"),
    ("secret:read", "security", "Xem & tải văn bản Mật / Khẩn - Mật"),
    ("files:upload", "files", "Upload file scan lên MinIO"),
    ("files:download", "files", "Xem & tải file scan từ MinIO"),
    ("excel:import", "excel", "Import Excel 6 sheet"),
    ("excel:export", "excel", "Xuất Excel 6 sheet"),
    ("users:manage", "admin", "Quản lý người dùng & phân quyền"),
    ("audit:read", "admin", "Xem nhật ký hệ thống"),
    ("catalogs:manage", "admin", "Quản lý danh mục hệ thống"),
]

ALL_PERMISSION_CODES = [p[0] for p in PERMISSIONS_DATA]

ROLES_CONFIG: dict[str, dict] = {
    "ADMIN": {
        "name": "Quản trị hệ thống",
        "description": "Toàn quyền quản trị hệ thống, tài khoản, phân quyền và 6 sổ văn thư",
        "permissions": ALL_PERMISSION_CODES,
    },
    "VAN_THU": {
        "name": "Văn thư & Lưu trữ (HCHC)",
        "description": "Toàn quyền nghiệp vụ trên 6 sổ văn thư, đóng dấu, lưu trữ, mượn trả, MinIO và Excel",
        "permissions": [
            p for p in ALL_PERMISSION_CODES if p not in ("users:manage", "audit:read")
        ],
    },
    "LANH_DAO": {
        "name": "Ban Lãnh đạo / Quản lý",
        "description": "Xem toàn bộ văn bản (bao gồm Mật), cảnh báo, tải file scan và xuất Excel",
        "permissions": [
            "overview:read",
            "vb_den:read",
            "vb_di:read",
            "vb_noi_bo:read",
            "luu_tru:read",
            "muon_tra:read",
            "muon_tra:sign",
            "dong_dau:read",
            "epayment:read",
            "epayment:approve",
            "secret:read",
            "files:download",
            "excel:export",
        ],
    },
    "NHAN_VIEN": {
        "name": "Nhân viên / Phòng ban",
        "description": "Tra cứu văn bản thường theo cơ sở/nội bộ, xem lịch sử mượn trả và tải file không mật",
        "permissions": [
            "overview:read",
            "vb_den:read",
            "vb_di:read",
            "vb_noi_bo:read",
            "luu_tru:read",
            "muon_tra:read",
            "muon_tra:sign",
            "dong_dau:read",
            "epayment:read",
            "files:download",
        ],
    },
}

CATALOG_SEED: dict[str, list[tuple[str, str | None]]] = {
    "co_so": [
        ("HO", None),
        ("Cát Linh", None),
        ("87 BTX", None),
        ("LVL", None),
        ("41 Nghĩa Dũng", None),
        ("Quảng Ninh", None),
        ("Toàn hệ thống", None),
    ],
    "muc_do": [
        ("Thường", None),
        ("Khẩn", None),
        ("Mật", None),
        ("Khẩn - Mật", None),
    ],
    "check_xu_ly": [
        ("Chưa xử lý", None),
        ("Đang xử lý", None),
        ("Đã xử lý", None),
        ("Theo dõi", None),
    ],
    "ban_giay": [
        ("Có", None),
        ("Chưa có", None),
        ("Bản photo từ bản scan", None),
    ],
    "loai_vb": [
        ("Thông báo", "TB"),
        ("Quyết định", "QĐ"),
        ("Tờ trình", "TTr"),
        ("Giấy ủy quyền", "GUQ"),
        ("Giấy giới thiệu", "GGT"),
        ("Giấy mời", "GM"),
        ("Biên bản", "BB"),
        ("Công văn", "CV"),
        ("Hợp đồng", "HĐ"),
        ("Nghị quyết", "NQ"),
        ("Phiếu thu", "PT"),
        ("Cam kết điều trị", "CKĐT"),
    ],
    "thoi_han_luu": [
        ("Vĩnh viễn", None),
        ("01 năm", None),
        ("3 năm", None),
        ("5 năm", None),
        ("10 năm", None),
        ("20 năm", None),
        ("Khác", None),
    ],
    "loai_dau": [
        ("Công ty", None),
        ("Chức danh", None),
        ("Treo", None),
        ("Giáp lai", None),
    ],
    "noi_luu_tru_dau": [
        ("Văn thư", None),
        ("Phòng ban chuyên môn", None),
        ("Đơn vị", None),
        ("Không lưu", None),
    ],
}


def seed_initial_data(db: Session) -> None:
    """Idempotently seed permissions, roles, catalogs, and initial user accounts."""
    settings = get_settings()

    # 1. Permissions
    perm_map: dict[str, Permission] = {}
    existing_perms = db.scalars(select(Permission)).all()
    for p in existing_perms:
        perm_map[p.code] = p

    for code, module, desc in PERMISSIONS_DATA:
        if code not in perm_map:
            perm = Permission(code=code, module=module, description=desc)
            db.add(perm)
            db.flush()
            perm_map[code] = perm

    # 2. Roles & RolePermissions
    role_map: dict[str, Role] = {}
    for role_code, cfg in ROLES_CONFIG.items():
        role = db.scalar(select(Role).where(Role.code == role_code))
        if not role:
            role = Role(code=role_code, name=cfg["name"], description=cfg["description"])
            db.add(role)
            db.flush()

        existing_rp_ids = set(
            db.scalars(
                select(RolePermission.permission_id).where(RolePermission.role_id == role.id)
            ).all()
        )
        for p_code in cfg["permissions"]:
            perm = perm_map[p_code]
            if perm.id not in existing_rp_ids:
                db.add(RolePermission(role_id=role.id, permission_id=perm.id))
        role_map[role_code] = role

    # 3. Catalogs
    for category, items in CATALOG_SEED.items():
        for idx, (value, extra_code) in enumerate(items, start=1):
            exists = db.scalar(
                select(CatalogItem).where(
                    CatalogItem.category == category, CatalogItem.value == value
                )
            )
            if not exists:
                db.add(
                    CatalogItem(
                        category=category,
                        value=value,
                        extra_code=extra_code,
                        sort_order=idx,
                        is_active=True,
                    )
                )

    # 4. Initial Users (only create if username does not exist)
    default_users = [
        {
            "username": "admin",
            "email": "admin@mdt.local",
            "full_name": "Quản trị Hệ thống MDT",
            "department": "IT / Quản trị",
            "co_so": "Toàn hệ thống",
            "password": settings.SEED_DEFAULT_ADMIN_PASSWORD,
            "role_code": "ADMIN",
        },
        {
            "username": "tramanh",
            "email": "tramanh@mdt.local",
            "full_name": "Nguyễn Ngọc Trâm Anh",
            "department": "HCHC",
            "co_so": "Toàn hệ thống",
            "password": settings.SEED_DEFAULT_VANTHU_PASSWORD,
            "role_code": "VAN_THU",
        },
    ]

    for u_data in default_users:
        if not db.scalar(select(User).where(User.username == u_data["username"])):
            db.add(
                User(
                    username=u_data["username"],
                    email=u_data["email"],
                    full_name=u_data["full_name"],
                    department=u_data["department"],
                    co_so=u_data["co_so"],
                    password_hash=hash_password(u_data["password"]),
                    is_active=True,
                    role_id=role_map[u_data["role_code"]].id,
                )
            )

    # 5. Default 12 ePayment recurring categories (only if table is empty)
    if db.scalar(select(EPaymentRecurringItem.id)) is None:
        default_12_categories = [
            "Bảo vệ",
            "Cây xanh",
            "Chuyển phát",
            "Đổ mực",
            "Gửi xe",
            "Nước uống",
            "Tạp vụ",
            "Thuê nhà",
            "Tiền điện",
            "Tiền nước",
            "Viễn thông",
            "VPP",
        ]
        for idx, cat_name in enumerate(default_12_categories, start=1):
            db.add(
                EPaymentRecurringItem(
                    name=cat_name,
                    budget_code="",
                    vendor="",
                    due_day=None,
                    default_amount=0,
                    sort_order=idx,
                )
            )

    db.commit()
