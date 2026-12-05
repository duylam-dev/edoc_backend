from datetime import date, timedelta
import uuid
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from sqlalchemy import desc, func, or_, select
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.core.deps import (
    get_client_ip,
    get_current_user,
    require_permissions,
    user_has_permission,
    write_audit_log,
)
from app.core.minio_client import (
    MinioStorageService,
    copy_file_object,
    delete_file_object,
    get_minio,
)
from app.core.redis_client import RedisService, get_redis
from app.core.timezone import vn_today
from app.models.auth import User
from app.models.documents import (
    ArchiveRecord,
    DocumentFile,
    DocumentLoan,
    IncomingDocument,
    InternalDocument,
    OutgoingDocument,
    SealRegister,
)
from app.schemas.documents import (
    ArchiveRecordCreate,
    ArchiveRecordOut,
    ArchiveRecordUpdate,
    DocumentFileOut,
    DocumentLoanCreate,
    DocumentLoanOut,
    DocumentLoanUpdate,
    IncomingDocCreate,
    IncomingDocOut,
    IncomingDocUpdate,
    InternalDocCreate,
    InternalDocOut,
    InternalDocUpdate,
    OutgoingDocCreate,
    OutgoingDocOut,
    OutgoingDocUpdate,
    OverviewAlertOut,
    OverviewSummaryOut,
    PaginatedResponse,
    SealRegisterCreate,
    SealRegisterOut,
    SealRegisterUpdate,
)
from app.services.business_rules import (
    SECRET_LEVELS,
    auto_generate_mdt_filename,
    calc_archive_expiry_status,
    calc_incoming_deadline_status,
    format_date_vn,
    get_next_vbnb_code,
)

router = APIRouter(tags=["Registers & Workflow"])

AUTOCOMPLETE_CACHE_KEY = "registers:autocomplete"


def invalidate_register_caches(redis_svc: RedisService) -> None:
    redis_svc.delete_pattern("overview:summary:*")
    redis_svc.delete_pattern("registers:autocomplete:*")


def fetch_scan_files_map(
    db: Session, entity_type: str, entity_ids: list[int]
) -> dict[int, DocumentFileOut]:
    if not entity_ids:
        return {}
    files = db.scalars(
        select(DocumentFile)
        .where(DocumentFile.entity_type == entity_type, DocumentFile.entity_id.in_(entity_ids))
        .order_by(desc(DocumentFile.id))
    ).all()
    result: dict[int, DocumentFileOut] = {}
    for f in files:
        if f.entity_id not in result:
            result[f.entity_id] = DocumentFileOut.model_validate(f)
    return result


def assert_can_view_secret(user: User, muc_do: str | None) -> None:
    if muc_do in SECRET_LEVELS and not user_has_permission(user, "secret:read"):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Bạn không có quyền truy cập văn bản Mật / Khẩn - Mật",
        )


def _apply_search_filter(stmt, columns: list[Any], q: str | None):
    if q and q.strip():
        kw = f"%{q.strip()}%"
        stmt = stmt.where(or_(*[col.ilike(kw) for col in columns]))
    return stmt


def _paginate(db: Session, stmt, model, page: int, page_size: int) -> tuple[list[Any], int]:
    rows = db.scalars(
        stmt.order_by(desc(model.id)).offset((page - 1) * page_size).limit(page_size)
    ).all()
    if page == 1 and len(rows) < page_size:
        return rows, len(rows)
    count_stmt = select(func.count()).select_from(stmt.subquery())
    total = db.scalar(count_stmt) or 0
    return rows, total


def _apply_updates(record: Any, payload: dict[str, Any]) -> None:
    for key, value in payload.items():
        setattr(record, key, value)


# --- Overview & Helpers ---
@router.get("/overview/summary", response_model=OverviewSummaryOut)
def get_overview_summary(
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permissions("overview:read")),
    redis_svc: RedisService = Depends(get_redis),
):
    can_secret = user_has_permission(current_user, "secret:read")
    cache_key = f"overview:summary:{'secret' if can_secret else 'normal'}"
    cached = redis_svc.get_json(cache_key)
    if cached:
        return OverviewSummaryOut(**cached)

    inc_stmt = select(IncomingDocument)
    out_stmt = select(OutgoingDocument)
    int_stmt = select(InternalDocument)
    if not can_secret:
        inc_stmt = inc_stmt.where(IncomingDocument.muc_do.notin_(SECRET_LEVELS))
        out_stmt = out_stmt.where(OutgoingDocument.muc_do.notin_(SECRET_LEVELS))
        int_stmt = int_stmt.where(InternalDocument.muc_do.notin_(SECRET_LEVELS))

    inc_rows = db.scalars(inc_stmt).all()
    out_count = db.scalar(select(func.count()).select_from(out_stmt.subquery())) or 0
    int_count = db.scalar(select(func.count()).select_from(int_stmt.subquery())) or 0
    arch_rows = db.scalars(select(ArchiveRecord)).all()
    loan_rows = db.scalars(select(DocumentLoan)).all()
    seal_count = db.scalar(select(func.count(SealRegister.id))) or 0

    alerts: list[OverviewAlertOut] = []
    urgent_incoming = 0
    for r in inc_rows:
        st = calc_incoming_deadline_status(r.check_xu_ly, r.han_xu_ly)
        if st["is_alert"] or r.check_xu_ly != "Đã xử lý":
            urgent_incoming += 1
            alerts.append(
                OverviewAlertOut(
                    tab="vb_den",
                    record_id=r.id,
                    badge=st["label"],
                    level=st["level"],
                    title=f"[VB Đến] {r.so_den} ({r.so_ky_hieu}) - {r.trich_yeu}",
                    subtitle=f"Nơi gửi: {r.noi_gui} • Người xử lý: {r.nguoi_xu_ly} • Hạn: {format_date_vn(r.han_xu_ly)}",
                )
            )

    expiring_archive = 0
    for r in arch_rows:
        st = calc_archive_expiry_status(r.thoi_han_luu, r.ngay_bat_dau)
        if st["is_alert"]:
            expiring_archive += 1
            alerts.append(
                OverviewAlertOut(
                    tab="luu_tru",
                    record_id=r.id,
                    badge=st["label"],
                    level=st["level"],
                    title=f"[Kho Lưu trữ] {r.so_ky_hieu} - {r.ten_trich_yeu}",
                    subtitle=f"Hộp: {r.hop_so} • Thời hạn: {r.thoi_han_luu} • Hết hạn: {st['exp_date']}",
                )
            )

    today = vn_today()
    active_loans = 0
    for r in loan_rows:
        if not r.ngay_tra:
            active_loans += 1
            is_over = bool(r.han_tra and r.han_tra < today)
            alerts.append(
                OverviewAlertOut(
                    tab="muon_tra",
                    record_id=r.id,
                    badge="MƯỢN QUÁ HẠN" if is_over else "Đang mượn bản gốc",
                    level="danger" if is_over else "warning",
                    title=f"[Mượn-Trả] {r.ma_vb} - {r.ten_vb}",
                    subtitle=f"Người mượn: {r.nguoi_muon} • Hạn trả: {format_date_vn(r.han_tra)}",
                )
            )

    summary = OverviewSummaryOut(
        counts={
            "vb_den": len(inc_rows),
            "vb_di": out_count,
            "vb_noi_bo": int_count,
            "luu_tru": len(arch_rows),
            "muon_tra": len(loan_rows),
            "dong_dau": seal_count,
        },
        urgent_incoming=urgent_incoming,
        expiring_archive=expiring_archive,
        active_loans=active_loans,
        alerts=alerts,
    )
    redis_svc.set_json(cache_key, summary.model_dump(), ttl_seconds=60)
    return summary


@router.get("/registers/vb-noi-bo/next-code")
def get_vbnb_next_code(
    loai_vb: str = Query(default="Thông báo"),
    year: int | None = Query(default=None),
    db: Session = Depends(get_db),
    _: User = Depends(require_permissions("vb_noi_bo:read")),
):
    return {"so_vb": get_next_vbnb_code(db, loai_vb=loai_vb, year=year)}


@router.get("/registers/autocomplete")
def get_autocomplete_suggestions(
    db: Session = Depends(get_db),
    redis_svc: RedisService = Depends(get_redis),
    current_user: User = Depends(get_current_user),
):
    can_secret = user_has_permission(current_user, "secret:read")
    cache_key = f"registers:autocomplete:{'secret' if can_secret else 'normal'}"
    cached = redis_svc.get_json(cache_key)
    if cached:
        return cached

    ordered: dict[str, list[str]] = {}
    seen: dict[str, set[str]] = {}

    def add_val(key: str, raw: Any) -> None:
        val = str(raw or "").strip()
        if len(val) < 2:
            return
        bucket = seen.setdefault(key, set())
        low = val.lower()
        if low in bucket:
            return
        bucket.add(low)
        ordered.setdefault(key, []).append(val)

    def collect(rows, mapping: list[tuple[str, str]]):
        for row in rows:
            for attr, target_key in mapping:
                add_val(target_key, getattr(row, attr, ""))

    inc_stmt = select(IncomingDocument).order_by(desc(IncomingDocument.id)).limit(300)
    out_stmt = select(OutgoingDocument).order_by(desc(OutgoingDocument.id)).limit(300)
    int_stmt = select(InternalDocument).order_by(desc(InternalDocument.id)).limit(300)
    if not can_secret:
        inc_stmt = inc_stmt.where(IncomingDocument.muc_do.notin_(SECRET_LEVELS))
        out_stmt = out_stmt.where(OutgoingDocument.muc_do.notin_(SECRET_LEVELS))
        int_stmt = int_stmt.where(InternalDocument.muc_do.notin_(SECRET_LEVELS))

    collect(
        db.scalars(inc_stmt).all(),
        [
            ("so_ky_hieu", "so_ky_hieu"),
            ("noi_gui", "noi_gui"),
            ("nguoi_xu_ly", "nguoi_xu_ly"),
            ("trich_yeu", "trich_yeu"),
            ("hop_so", "hop_so"),
            ("vi_tri_luu", "vi_tri_luu"),
            ("ghi_chu", "ghi_chu"),
        ],
    )
    collect(
        db.scalars(out_stmt).all(),
        [
            ("ky_hieu", "ky_hieu"),
            ("trich_yeu", "trich_yeu"),
            ("nguoi_ky", "nguoi_ky"),
            ("noi_nhan", "noi_nhan"),
            ("hop_so", "hop_so"),
            ("vi_tri_luu", "vi_tri_luu"),
            ("ghi_chu", "ghi_chu"),
        ],
    )
    collect(
        db.scalars(int_stmt).all(),
        [
            ("trich_yeu", "trich_yeu"),
            ("nguoi_ky", "nguoi_ky"),
            ("noi_nhan", "noi_nhan"),
            ("hop_so", "hop_so"),
            ("vi_tri_luu", "vi_tri_luu"),
            ("ghi_chu", "ghi_chu"),
        ],
    )
    collect(
        db.scalars(select(ArchiveRecord).order_by(desc(ArchiveRecord.id)).limit(300)).all(),
        [
            ("so_ky_hieu", "so_ky_hieu"),
            ("ten_trich_yeu", "ten_trich_yeu"),
            ("ncc_doi_tac", "ncc_doi_tac"),
            ("hop_so", "hop_so"),
            ("vi_tri_luu", "vi_tri_luu"),
            ("ghi_chu", "ghi_chu"),
        ],
    )
    collect(
        db.scalars(select(DocumentLoan).order_by(desc(DocumentLoan.id)).limit(300)).all(),
        [
            ("ma_vb", "ma_vb"),
            ("ten_vb", "ten_vb"),
            ("nguoi_muon", "nguoi_muon"),
            ("tinh_trang_muon", "tinh_trang_muon"),
            ("tinh_trang_tra", "tinh_trang_tra"),
            ("ky_nhan", "ky_nhan"),
            ("ghi_chu", "ghi_chu"),
        ],
    )
    collect(
        db.scalars(select(SealRegister).order_by(desc(SealRegister.id)).limit(300)).all(),
        [
            ("ma_vb", "ma_vb"),
            ("ten_vb", "ten_vb"),
            ("trich_yeu", "trich_yeu"),
            ("nguoi_de_xuat", "nguoi_de_xuat"),
            ("hchc", "hchc"),
            ("ghi_chu", "ghi_chu"),
        ],
    )

    for default_org in ["Toàn hệ thống", "HO", "Cát Linh", "87 BTX", "LVL", "41 Nghĩa Dũng", "Quảng Ninh"]:
        add_val("noi_nhan", default_org)
    add_val("hchc", "Trâm Anh")

    result = {k: vals[:120] for k, vals in ordered.items()}
    redis_svc.set_json(cache_key, result, ttl_seconds=300)
    return result


# --- 01. Văn bản đến ---
@router.get("/registers/vb-den", response_model=PaginatedResponse[IncomingDocOut])
def list_incoming_docs(
    q: str | None = None,
    co_so: str | None = None,
    check_xu_ly: str | None = None,
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=25, ge=1, le=200),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permissions("vb_den:read")),
):
    stmt = select(IncomingDocument)
    if not user_has_permission(current_user, "secret:read"):
        stmt = stmt.where(IncomingDocument.muc_do.notin_(SECRET_LEVELS))
    if co_so:
        stmt = stmt.where(IncomingDocument.co_so == co_so)
    if check_xu_ly:
        stmt = stmt.where(IncomingDocument.check_xu_ly == check_xu_ly)
    stmt = _apply_search_filter(
        stmt,
        [
            IncomingDocument.so_den,
            IncomingDocument.so_ky_hieu,
            IncomingDocument.noi_gui,
            IncomingDocument.trich_yeu,
            IncomingDocument.nguoi_xu_ly,
            IncomingDocument.hop_so,
        ],
        q,
    )
    rows, total = _paginate(db, stmt, IncomingDocument, page, page_size)
    files_map = fetch_scan_files_map(db, "vb_den", [r.id for r in rows])
    items = []
    for r in rows:
        out = IncomingDocOut.model_validate(r)
        out.deadline_status = calc_incoming_deadline_status(r.check_xu_ly, r.han_xu_ly)
        out.scan_file = files_map.get(r.id)
        items.append(out)
    return PaginatedResponse(items=items, total=total, page=page, page_size=page_size)


@router.post("/registers/vb-den", response_model=IncomingDocOut, status_code=status.HTTP_201_CREATED)
def create_incoming_doc(
    body: IncomingDocCreate,
    request: Request,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permissions("vb_den:write")),
    redis_svc: RedisService = Depends(get_redis),
):
    data = body.model_dump()
    if not data["so_den"]:
        total_den = db.scalar(select(func.count(IncomingDocument.id))) or 0
        year = (data["ngay_nhan"] or vn_today()).year
        data["so_den"] = f"{year}/VBĐ/{total_den + 1:05d}"
    if not data["file_mem"]:
        data["file_mem"] = auto_generate_mdt_filename(
            data["so_den"], data["trich_yeu"], data["noi_gui"]
        )
    rec = IncomingDocument(**data, created_by=current_user.id)
    db.add(rec)
    db.flush()
    write_audit_log(
        db, current_user, "CREATE", "vb_den", rec.id, {"so_den": rec.so_den}, get_client_ip(request)
    )
    db.commit()
    db.refresh(rec)
    invalidate_register_caches(redis_svc)
    out = IncomingDocOut.model_validate(rec)
    out.deadline_status = calc_incoming_deadline_status(rec.check_xu_ly, rec.han_xu_ly)
    return out


@router.put("/registers/vb-den/{record_id}", response_model=IncomingDocOut)
def update_incoming_doc(
    record_id: int,
    body: IncomingDocUpdate,
    request: Request,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permissions("vb_den:write")),
    redis_svc: RedisService = Depends(get_redis),
):
    rec = db.get(IncomingDocument, record_id)
    if not rec:
        raise HTTPException(status_code=404, detail="Không tìm thấy văn bản đến")
    assert_can_view_secret(current_user, rec.muc_do)
    _apply_updates(rec, body.model_dump(exclude_unset=True))
    write_audit_log(db, current_user, "UPDATE", "vb_den", rec.id, None, get_client_ip(request))
    db.commit()
    db.refresh(rec)
    invalidate_register_caches(redis_svc)
    files_map = fetch_scan_files_map(db, "vb_den", [rec.id])
    out = IncomingDocOut.model_validate(rec)
    out.deadline_status = calc_incoming_deadline_status(rec.check_xu_ly, rec.han_xu_ly)
    out.scan_file = files_map.get(rec.id)
    return out


@router.delete("/registers/vb-den/{record_id}")
def delete_incoming_doc(
    record_id: int,
    request: Request,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permissions("vb_den:delete")),
    redis_svc: RedisService = Depends(get_redis),
    minio_svc: MinioStorageService = Depends(get_minio),
):
    rec = db.get(IncomingDocument, record_id)
    if not rec:
        raise HTTPException(status_code=404, detail="Không tìm thấy văn bản đến")
    _delete_attached_files(db, minio_svc, "vb_den", record_id)
    db.delete(rec)
    write_audit_log(db, current_user, "DELETE", "vb_den", record_id, None, get_client_ip(request))
    db.commit()
    invalidate_register_caches(redis_svc)
    return {"message": "Đã xóa văn bản đến"}


# --- 02. Văn bản đi ---
@router.get("/registers/vb-di", response_model=PaginatedResponse[OutgoingDocOut])
def list_outgoing_docs(
    q: str | None = None,
    loai_vb: str | None = None,
    muc_do: str | None = None,
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=25, ge=1, le=200),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permissions("vb_di:read")),
):
    stmt = select(OutgoingDocument)
    if not user_has_permission(current_user, "secret:read"):
        stmt = stmt.where(OutgoingDocument.muc_do.notin_(SECRET_LEVELS))
    if loai_vb:
        stmt = stmt.where(OutgoingDocument.loai_vb == loai_vb)
    if muc_do:
        stmt = stmt.where(OutgoingDocument.muc_do == muc_do)
    stmt = _apply_search_filter(
        stmt,
        [
            OutgoingDocument.so_vb,
            OutgoingDocument.ky_hieu,
            OutgoingDocument.trich_yeu,
            OutgoingDocument.nguoi_ky,
            OutgoingDocument.noi_nhan,
            OutgoingDocument.hop_so,
        ],
        q,
    )
    rows, total = _paginate(db, stmt, OutgoingDocument, page, page_size)
    files_map = fetch_scan_files_map(db, "vb_di", [r.id for r in rows])
    items = []
    for r in rows:
        out = OutgoingDocOut.model_validate(r)
        out.scan_file = files_map.get(r.id)
        items.append(out)
    return PaginatedResponse(items=items, total=total, page=page, page_size=page_size)


@router.post("/registers/vb-di", response_model=OutgoingDocOut, status_code=status.HTTP_201_CREATED)
def create_outgoing_doc(
    body: OutgoingDocCreate,
    request: Request,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permissions("vb_di:write")),
    redis_svc: RedisService = Depends(get_redis),
):
    data = body.model_dump()
    if not data["so_vb"]:
        total_di = db.scalar(select(func.count(OutgoingDocument.id))) or 0
        year = (data["ngay_vb"] or vn_today()).year
        data["so_vb"] = f"{year}/VBĐI/{total_di + 1:05d}"
    if not data["file_mem"]:
        data["file_mem"] = auto_generate_mdt_filename(
            data["so_vb"], data["trich_yeu"], data["noi_nhan"]
        )
    rec = OutgoingDocument(**data, created_by=current_user.id)
    db.add(rec)
    db.flush()
    write_audit_log(
        db, current_user, "CREATE", "vb_di", rec.id, {"so_vb": rec.so_vb}, get_client_ip(request)
    )
    db.commit()
    db.refresh(rec)
    invalidate_register_caches(redis_svc)
    return OutgoingDocOut.model_validate(rec)


@router.put("/registers/vb-di/{record_id}", response_model=OutgoingDocOut)
def update_outgoing_doc(
    record_id: int,
    body: OutgoingDocUpdate,
    request: Request,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permissions("vb_di:write")),
    redis_svc: RedisService = Depends(get_redis),
):
    rec = db.get(OutgoingDocument, record_id)
    if not rec:
        raise HTTPException(status_code=404, detail="Không tìm thấy văn bản đi")
    assert_can_view_secret(current_user, rec.muc_do)
    _apply_updates(rec, body.model_dump(exclude_unset=True))
    write_audit_log(db, current_user, "UPDATE", "vb_di", rec.id, None, get_client_ip(request))
    db.commit()
    db.refresh(rec)
    invalidate_register_caches(redis_svc)
    files_map = fetch_scan_files_map(db, "vb_di", [rec.id])
    out = OutgoingDocOut.model_validate(rec)
    out.scan_file = files_map.get(rec.id)
    return out


@router.delete("/registers/vb-di/{record_id}")
def delete_outgoing_doc(
    record_id: int,
    request: Request,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permissions("vb_di:delete")),
    redis_svc: RedisService = Depends(get_redis),
    minio_svc: MinioStorageService = Depends(get_minio),
):
    rec = db.get(OutgoingDocument, record_id)
    if not rec:
        raise HTTPException(status_code=404, detail="Không tìm thấy văn bản đi")
    _delete_attached_files(db, minio_svc, "vb_di", record_id)
    db.delete(rec)
    write_audit_log(db, current_user, "DELETE", "vb_di", record_id, None, get_client_ip(request))
    db.commit()
    invalidate_register_caches(redis_svc)
    return {"message": "Đã xóa văn bản đi"}


# --- 03. Văn bản nội bộ ---
@router.get("/registers/vb-noi-bo", response_model=PaginatedResponse[InternalDocOut])
def list_internal_docs(
    q: str | None = None,
    loai_vb: str | None = None,
    muc_do: str | None = None,
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=25, ge=1, le=200),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permissions("vb_noi_bo:read")),
):
    stmt = select(InternalDocument)
    if not user_has_permission(current_user, "secret:read"):
        stmt = stmt.where(InternalDocument.muc_do.notin_(SECRET_LEVELS))
    if loai_vb:
        stmt = stmt.where(InternalDocument.loai_vb == loai_vb)
    if muc_do:
        stmt = stmt.where(InternalDocument.muc_do == muc_do)
    stmt = _apply_search_filter(
        stmt,
        [
            InternalDocument.so_vb,
            InternalDocument.trich_yeu,
            InternalDocument.nguoi_ky,
            InternalDocument.noi_nhan,
            InternalDocument.hop_so,
        ],
        q,
    )
    rows, total = _paginate(db, stmt, InternalDocument, page, page_size)
    files_map = fetch_scan_files_map(db, "vb_noi_bo", [r.id for r in rows])
    items = []
    for r in rows:
        out = InternalDocOut.model_validate(r)
        out.scan_file = files_map.get(r.id)
        items.append(out)
    return PaginatedResponse(items=items, total=total, page=page, page_size=page_size)


@router.post("/registers/vb-noi-bo", response_model=InternalDocOut, status_code=status.HTTP_201_CREATED)
def create_internal_doc(
    body: InternalDocCreate,
    request: Request,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permissions("vb_noi_bo:write")),
    redis_svc: RedisService = Depends(get_redis),
):
    data = body.model_dump()
    if not data["so_vb"]:
        year = (data["ngay_vb"] or vn_today()).year
        data["so_vb"] = get_next_vbnb_code(db, loai_vb=data["loai_vb"], year=year)
    rec = InternalDocument(**data, created_by=current_user.id)
    db.add(rec)
    db.flush()
    write_audit_log(
        db, current_user, "CREATE", "vb_noi_bo", rec.id, {"so_vb": rec.so_vb}, get_client_ip(request)
    )
    db.commit()
    db.refresh(rec)
    invalidate_register_caches(redis_svc)
    return InternalDocOut.model_validate(rec)


@router.put("/registers/vb-noi-bo/{record_id}", response_model=InternalDocOut)
def update_internal_doc(
    record_id: int,
    body: InternalDocUpdate,
    request: Request,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permissions("vb_noi_bo:write")),
    redis_svc: RedisService = Depends(get_redis),
):
    rec = db.get(InternalDocument, record_id)
    if not rec:
        raise HTTPException(status_code=404, detail="Không tìm thấy văn bản nội bộ")
    assert_can_view_secret(current_user, rec.muc_do)
    _apply_updates(rec, body.model_dump(exclude_unset=True))
    write_audit_log(db, current_user, "UPDATE", "vb_noi_bo", rec.id, None, get_client_ip(request))
    db.commit()
    db.refresh(rec)
    invalidate_register_caches(redis_svc)
    files_map = fetch_scan_files_map(db, "vb_noi_bo", [rec.id])
    out = InternalDocOut.model_validate(rec)
    out.scan_file = files_map.get(rec.id)
    return out


@router.delete("/registers/vb-noi-bo/{record_id}")
def delete_internal_doc(
    record_id: int,
    request: Request,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permissions("vb_noi_bo:delete")),
    redis_svc: RedisService = Depends(get_redis),
    minio_svc: MinioStorageService = Depends(get_minio),
):
    rec = db.get(InternalDocument, record_id)
    if not rec:
        raise HTTPException(status_code=404, detail="Không tìm thấy văn bản nội bộ")
    _delete_attached_files(db, minio_svc, "vb_noi_bo", record_id)
    db.delete(rec)
    write_audit_log(db, current_user, "DELETE", "vb_noi_bo", record_id, None, get_client_ip(request))
    db.commit()
    invalidate_register_caches(redis_svc)
    return {"message": "Đã xóa văn bản nội bộ"}


# --- 04. Kho lưu trữ ---
@router.get("/registers/luu-tru", response_model=PaginatedResponse[ArchiveRecordOut])
def list_archive_records(
    q: str | None = None,
    phan_loai: str | None = None,
    thoi_han_luu: str | None = None,
    hop_so: str | None = None,
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=25, ge=1, le=200),
    db: Session = Depends(get_db),
    _: User = Depends(require_permissions("luu_tru:read")),
):
    stmt = select(ArchiveRecord)
    if phan_loai:
        stmt = stmt.where(ArchiveRecord.phan_loai == phan_loai)
    if thoi_han_luu:
        stmt = stmt.where(ArchiveRecord.thoi_han_luu == thoi_han_luu)
    if hop_so:
        stmt = stmt.where(ArchiveRecord.hop_so == hop_so)
    stmt = _apply_search_filter(
        stmt,
        [
            ArchiveRecord.so_ky_hieu,
            ArchiveRecord.ten_trich_yeu,
            ArchiveRecord.ncc_doi_tac,
            ArchiveRecord.hop_so,
            ArchiveRecord.vi_tri_luu,
        ],
        q,
    )
    rows, total = _paginate(db, stmt, ArchiveRecord, page, page_size)
    files_map = fetch_scan_files_map(db, "luu_tru", [r.id for r in rows])
    items = []
    for r in rows:
        out = ArchiveRecordOut.model_validate(r)
        out.expiry_status = calc_archive_expiry_status(r.thoi_han_luu, r.ngay_bat_dau)
        out.scan_file = files_map.get(r.id)
        items.append(out)
    return PaginatedResponse(items=items, total=total, page=page, page_size=page_size)


@router.get("/registers/luu-tru/boxes")
def list_archive_boxes(
    db: Session = Depends(get_db),
    _: User = Depends(require_permissions("luu_tru:read")),
):
    boxes = db.scalars(
        select(ArchiveRecord.hop_so).distinct().order_by(ArchiveRecord.hop_so.asc())
    ).all()
    return {"boxes": [b for b in boxes if b]}


@router.post("/registers/luu-tru", response_model=ArchiveRecordOut, status_code=status.HTTP_201_CREATED)
def create_archive_record(
    body: ArchiveRecordCreate,
    request: Request,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permissions("luu_tru:write")),
    redis_svc: RedisService = Depends(get_redis),
):
    rec = ArchiveRecord(**body.model_dump(), created_by=current_user.id)
    db.add(rec)
    db.flush()
    write_audit_log(
        db,
        current_user,
        "CREATE",
        "luu_tru",
        rec.id,
        {"so_ky_hieu": rec.so_ky_hieu},
        get_client_ip(request),
    )
    db.commit()
    db.refresh(rec)
    invalidate_register_caches(redis_svc)
    out = ArchiveRecordOut.model_validate(rec)
    out.expiry_status = calc_archive_expiry_status(rec.thoi_han_luu, rec.ngay_bat_dau)
    return out


@router.put("/registers/luu-tru/{record_id}", response_model=ArchiveRecordOut)
def update_archive_record(
    record_id: int,
    body: ArchiveRecordUpdate,
    request: Request,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permissions("luu_tru:write")),
    redis_svc: RedisService = Depends(get_redis),
):
    rec = db.get(ArchiveRecord, record_id)
    if not rec:
        raise HTTPException(status_code=404, detail="Không tìm thấy hồ sơ lưu trữ")
    _apply_updates(rec, body.model_dump(exclude_unset=True))
    write_audit_log(db, current_user, "UPDATE", "luu_tru", rec.id, None, get_client_ip(request))
    db.commit()
    db.refresh(rec)
    invalidate_register_caches(redis_svc)
    files_map = fetch_scan_files_map(db, "luu_tru", [rec.id])
    out = ArchiveRecordOut.model_validate(rec)
    out.expiry_status = calc_archive_expiry_status(rec.thoi_han_luu, rec.ngay_bat_dau)
    out.scan_file = files_map.get(rec.id)
    return out


@router.delete("/registers/luu-tru/{record_id}")
def delete_archive_record(
    record_id: int,
    request: Request,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permissions("luu_tru:delete")),
    redis_svc: RedisService = Depends(get_redis),
    minio_svc: MinioStorageService = Depends(get_minio),
):
    rec = db.get(ArchiveRecord, record_id)
    if not rec:
        raise HTTPException(status_code=404, detail="Không tìm thấy hồ sơ lưu trữ")
    _delete_attached_files(db, minio_svc, "luu_tru", record_id)
    db.delete(rec)
    write_audit_log(db, current_user, "DELETE", "luu_tru", record_id, None, get_client_ip(request))
    db.commit()
    invalidate_register_caches(redis_svc)
    return {"message": "Đã xóa hồ sơ lưu trữ"}


# --- 05. Mượn - Trả ---
def _to_loan_out(
    r: DocumentLoan,
    sig_file: DocumentFileOut | None = None,
    borrower_sig_file: DocumentFileOut | None = None,
) -> DocumentLoanOut:
    today = vn_today()
    is_over = bool(not r.ngay_tra and r.han_tra and r.han_tra < today)
    status_label = "Đã trả" if r.ngay_tra else ("QUÁ HẠN" if is_over else "Đang mượn")
    out = DocumentLoanOut.model_validate(r)
    out.is_overdue = is_over
    out.status_label = status_label
    out.signature_file = sig_file
    out.borrower_signature_file = borrower_sig_file
    return out


@router.get("/registers/muon-tra", response_model=PaginatedResponse[DocumentLoanOut])
def list_loans(
    q: str | None = None,
    status_filter: str | None = None,
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=25, ge=1, le=200),
    db: Session = Depends(get_db),
    _: User = Depends(require_permissions("muon_tra:read")),
):
    stmt = select(DocumentLoan)
    if status_filter == "Đang mượn":
        stmt = stmt.where(DocumentLoan.ngay_tra.is_(None))
    elif status_filter == "Đã trả":
        stmt = stmt.where(DocumentLoan.ngay_tra.is_not(None))
    stmt = _apply_search_filter(
        stmt,
        [DocumentLoan.ma_vb, DocumentLoan.ten_vb, DocumentLoan.nguoi_muon, DocumentLoan.ky_nhan],
        q,
    )
    rows, total = _paginate(db, stmt, DocumentLoan, page, page_size)
    ids = [r.id for r in rows]
    sig_map = fetch_scan_files_map(db, "muon_tra", ids)
    borrower_map = fetch_scan_files_map(db, "muon_tra_borrower", ids)
    return PaginatedResponse(
        items=[_to_loan_out(r, sig_map.get(r.id), borrower_map.get(r.id)) for r in rows],
        total=total,
        page=page,
        page_size=page_size,
    )


@router.post("/registers/muon-tra", response_model=DocumentLoanOut, status_code=status.HTTP_201_CREATED)
def create_loan(
    body: DocumentLoanCreate,
    request: Request,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permissions("muon_tra:write")),
    redis_svc: RedisService = Depends(get_redis),
):
    rec = DocumentLoan(**body.model_dump(), created_by=current_user.id)
    db.add(rec)
    db.flush()
    write_audit_log(
        db, current_user, "CREATE", "muon_tra", rec.id, {"ma_vb": rec.ma_vb}, get_client_ip(request)
    )
    db.commit()
    db.refresh(rec)
    invalidate_register_caches(redis_svc)
    return _to_loan_out(rec)


@router.put("/registers/muon-tra/{record_id}", response_model=DocumentLoanOut)
def update_loan(
    record_id: int,
    body: DocumentLoanUpdate,
    request: Request,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permissions("muon_tra:write")),
    redis_svc: RedisService = Depends(get_redis),
):
    rec = db.get(DocumentLoan, record_id)
    if not rec:
        raise HTTPException(status_code=404, detail="Không tìm thấy phiếu mượn - trả")
    _apply_updates(rec, body.model_dump(exclude_unset=True))
    write_audit_log(db, current_user, "UPDATE", "muon_tra", rec.id, None, get_client_ip(request))
    db.commit()
    db.refresh(rec)
    invalidate_register_caches(redis_svc)
    sig_map = fetch_scan_files_map(db, "muon_tra", [rec.id])
    borrower_map = fetch_scan_files_map(db, "muon_tra_borrower", [rec.id])
    return _to_loan_out(rec, sig_map.get(rec.id), borrower_map.get(rec.id))


@router.post("/registers/muon-tra/{record_id}/confirm-return", response_model=DocumentLoanOut)
def confirm_return_loan(
    record_id: int,
    request: Request,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permissions("muon_tra:write")),
    redis_svc: RedisService = Depends(get_redis),
):
    rec = db.get(DocumentLoan, record_id)
    if not rec:
        raise HTTPException(status_code=404, detail="Không tìm thấy phiếu mượn - trả")
    rec.ngay_tra = vn_today()
    rec.tinh_trang_tra = "Đầy đủ, nguyên vẹn"
    write_audit_log(
        db, current_user, "CONFIRM_RETURN", "muon_tra", rec.id, {"ma_vb": rec.ma_vb}, get_client_ip(request)
    )
    db.commit()
    db.refresh(rec)
    invalidate_register_caches(redis_svc)
    sig_map = fetch_scan_files_map(db, "muon_tra", [rec.id])
    borrower_map = fetch_scan_files_map(db, "muon_tra_borrower", [rec.id])
    return _to_loan_out(rec, sig_map.get(rec.id), borrower_map.get(rec.id))


@router.delete("/registers/muon-tra/{record_id}")
def delete_loan(
    record_id: int,
    request: Request,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permissions("muon_tra:delete")),
    redis_svc: RedisService = Depends(get_redis),
    minio_svc: MinioStorageService = Depends(get_minio),
):
    rec = db.get(DocumentLoan, record_id)
    if not rec:
        raise HTTPException(status_code=404, detail="Không tìm thấy phiếu mượn - trả")
    _delete_attached_files(db, minio_svc, "muon_tra", record_id)
    _delete_attached_files(db, minio_svc, "muon_tra_borrower", record_id)
    db.delete(rec)
    write_audit_log(db, current_user, "DELETE", "muon_tra", record_id, None, get_client_ip(request))
    db.commit()
    invalidate_register_caches(redis_svc)
    return {"message": "Đã xóa phiếu mượn - trả"}


@router.post("/registers/muon-tra/{record_id}/sign-with-profile", response_model=DocumentLoanOut)
def sign_loan_with_profile(
    record_id: int,
    request: Request,
    ky_nhan: str | None = Query(default=None),
    signer_role: str = Query(default="archivist"),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
    redis_svc: RedisService = Depends(get_redis),
    minio_svc: MinioStorageService = Depends(get_minio),
):
    can_sign = user_has_permission(current_user, "muon_tra:sign") or user_has_permission(
        current_user, "muon_tra:write"
    )
    if not can_sign:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Bạn không có quyền ký phiếu Mượn - Trả",
        )

    rec = db.get(DocumentLoan, record_id)
    if not rec:
        raise HTTPException(status_code=404, detail="Không tìm thấy phiếu mượn - trả")

    profile_sig = db.scalar(
        select(DocumentFile)
        .where(
            DocumentFile.entity_type == "user_signature",
            DocumentFile.entity_id == current_user.id,
        )
        .order_by(desc(DocumentFile.id))
    )
    if not profile_sig:
        raise HTTPException(
            status_code=400,
            detail="Bạn chưa tải lên chữ ký số cá nhân. Vui lòng tải file chữ ký lên trước.",
        )

    target_entity = "muon_tra_borrower" if signer_role == "borrower" else "muon_tra"
    dst_key = (
        f"{vn_today().year}/{target_entity}/{record_id}/"
        f"{uuid.uuid4().hex}_{profile_sig.original_filename}"
    )
    try:
        stored_dst_key = copy_file_object(minio_svc, profile_sig, dst_key)
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"Không thể sao chép chữ ký trên kho lưu trữ: {exc}")

    _delete_attached_files(db, minio_svc, target_entity, record_id)
    loan_sig = DocumentFile(
        entity_type=target_entity,
        entity_id=record_id,
        bucket=minio_svc.bucket,
        object_key=stored_dst_key,
        original_filename=profile_sig.original_filename,
        mime_type=profile_sig.mime_type,
        size_bytes=profile_sig.size_bytes,
        sha256=profile_sig.sha256,
        uploaded_by=current_user.id,
    )
    db.add(loan_sig)
    if target_entity == "muon_tra":
        rec.ky_nhan = (ky_nhan or current_user.full_name).strip()[:150]
    db.flush()
    write_audit_log(
        db,
        current_user,
        "LOAN_SIGN_PROFILE",
        target_entity,
        record_id,
        {"filename": profile_sig.original_filename, "signer_role": signer_role},
        get_client_ip(request),
    )
    db.commit()
    db.refresh(rec)
    invalidate_register_caches(redis_svc)
    sig_map = fetch_scan_files_map(db, "muon_tra", [rec.id])
    borrower_map = fetch_scan_files_map(db, "muon_tra_borrower", [rec.id])
    return _to_loan_out(rec, sig_map.get(rec.id), borrower_map.get(rec.id))


# --- 07. Sổ ĐK Đóng dấu ---
@router.get("/registers/dong-dau", response_model=PaginatedResponse[SealRegisterOut])
def list_seal_registers(
    q: str | None = None,
    loai_dau: str | None = None,
    noi_luu_tru: str | None = None,
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=25, ge=1, le=200),
    db: Session = Depends(get_db),
    _: User = Depends(require_permissions("dong_dau:read")),
):
    stmt = select(SealRegister)
    if loai_dau:
        stmt = stmt.where(SealRegister.loai_dau == loai_dau)
    if noi_luu_tru:
        stmt = stmt.where(SealRegister.noi_luu_tru == noi_luu_tru)
    stmt = _apply_search_filter(
        stmt,
        [
            SealRegister.ma_vb,
            SealRegister.ten_vb,
            SealRegister.trich_yeu,
            SealRegister.nguoi_de_xuat,
            SealRegister.hchc,
        ],
        q,
    )
    rows, total = _paginate(db, stmt, SealRegister, page, page_size)
    files_map = fetch_scan_files_map(db, "dong_dau", [r.id for r in rows])
    items = []
    for r in rows:
        out = SealRegisterOut.model_validate(r)
        out.scan_file = files_map.get(r.id)
        items.append(out)
    return PaginatedResponse(
        items=items,
        total=total,
        page=page,
        page_size=page_size,
    )


@router.post("/registers/dong-dau", response_model=SealRegisterOut, status_code=status.HTTP_201_CREATED)
def create_seal_register(
    body: SealRegisterCreate,
    request: Request,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permissions("dong_dau:write")),
    redis_svc: RedisService = Depends(get_redis),
):
    rec = SealRegister(**body.model_dump(), created_by=current_user.id)
    db.add(rec)
    db.flush()
    write_audit_log(
        db, current_user, "CREATE", "dong_dau", rec.id, {"ma_vb": rec.ma_vb}, get_client_ip(request)
    )
    db.commit()
    db.refresh(rec)
    invalidate_register_caches(redis_svc)
    files_map = fetch_scan_files_map(db, "dong_dau", [rec.id])
    out = SealRegisterOut.model_validate(rec)
    out.scan_file = files_map.get(rec.id)
    return out


@router.put("/registers/dong-dau/{record_id}", response_model=SealRegisterOut)
def update_seal_register(
    record_id: int,
    body: SealRegisterUpdate,
    request: Request,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permissions("dong_dau:write")),
    redis_svc: RedisService = Depends(get_redis),
):
    rec = db.get(SealRegister, record_id)
    if not rec:
        raise HTTPException(status_code=404, detail="Không tìm thấy bản ghi đóng dấu")
    _apply_updates(rec, body.model_dump(exclude_unset=True))
    write_audit_log(db, current_user, "UPDATE", "dong_dau", rec.id, None, get_client_ip(request))
    db.commit()
    db.refresh(rec)
    invalidate_register_caches(redis_svc)
    files_map = fetch_scan_files_map(db, "dong_dau", [rec.id])
    out = SealRegisterOut.model_validate(rec)
    out.scan_file = files_map.get(rec.id)
    return out


@router.delete("/registers/dong-dau/{record_id}")
def delete_seal_register(
    record_id: int,
    request: Request,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permissions("dong_dau:delete")),
    redis_svc: RedisService = Depends(get_redis),
    minio_svc: MinioStorageService = Depends(get_minio),
):
    rec = db.get(SealRegister, record_id)
    if not rec:
        raise HTTPException(status_code=404, detail="Không tìm thấy bản ghi đóng dấu")
    _delete_attached_files(db, minio_svc, "dong_dau", record_id)
    db.delete(rec)
    write_audit_log(db, current_user, "DELETE", "dong_dau", record_id, None, get_client_ip(request))
    db.commit()
    invalidate_register_caches(redis_svc)
    return {"message": "Đã xóa bản ghi đóng dấu"}


# --- One-Click Workflow Transitions ---
@router.post("/registers/{src_tab}/{record_id}/push-to-archive", response_model=ArchiveRecordOut)
def push_to_archive(
    src_tab: str,
    record_id: int,
    request: Request,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permissions("luu_tru:write")),
    redis_svc: RedisService = Depends(get_redis),
    minio_svc: MinioStorageService = Depends(get_minio),
):
    src_models = {
        "vb_den": IncomingDocument,
        "vb_di": OutgoingDocument,
        "vb_noi_bo": InternalDocument,
    }
    model = src_models.get(src_tab)
    if not model:
        raise HTTPException(status_code=400, detail="Nguồn văn bản không hợp lệ")

    src = db.get(model, record_id)
    if not src:
        raise HTTPException(status_code=404, detail="Không tìm thấy văn bản nguồn")
    assert_can_view_secret(current_user, getattr(src, "muc_do", None))

    if src_tab == "vb_den":
        code = src.so_ky_hieu or src.so_den
        partner = src.noi_gui
        phan_loai = "Công văn"
        retention = "5 năm"
        default_box = src.hop_so or "2026/VBĐ/HC01"
    elif src_tab == "vb_di":
        code = src.ky_hieu or src.so_vb
        partner = src.noi_nhan
        phan_loai = src.loai_vb or "Công văn"
        retention = "5 năm"
        default_box = src.hop_so or "2026/VBĐI/HC01"
    else:
        code = src.so_vb
        partner = "Nội bộ MDT"
        phan_loai = src.loai_vb or "Thông báo"
        retention = src.thoi_han_luu or "Vĩnh viễn"
        default_box = src.hop_so or "2026/VBNB/HC01"

    existing = db.scalar(select(ArchiveRecord).where(ArchiveRecord.so_ky_hieu == code))
    if existing:
        raise HTTPException(
            status_code=409,
            detail=f'Hồ sơ "{code}" đã tồn tại trong 04. Kho lưu trữ!',
        )

    today = vn_today()
    arch = ArchiveRecord(
        nam=today.year,
        so_ky_hieu=code,
        phan_loai=phan_loai,
        ten_trich_yeu=src.trich_yeu,
        ncc_doi_tac=partner,
        so_luong=1,
        thoi_han_luu=retention,
        ngay_bat_dau=today,
        so_to=1,
        hop_so=default_box,
        vi_tri_luu=src.vi_tri_luu or "Tủ A1 - Ngăn 1",
        ban_mem=src.file_mem or "",
        ghi_chu=f"Chuyển từ {src_tab.upper()}",
        source_type=src_tab,
        source_id=src.id,
        created_by=current_user.id,
    )
    db.add(arch)
    db.flush()

    # Copy attached scan file in MinIO if present
    src_file = db.scalar(
        select(DocumentFile)
        .where(DocumentFile.entity_type == src_tab, DocumentFile.entity_id == src.id)
        .order_by(desc(DocumentFile.id))
    )
    cloned_file_out = None
    if src_file:
        dst_key = f"{today.year}/luu_tru/{arch.id}/{uuid.uuid4().hex}_{src_file.original_filename}"
        try:
            stored_dst_key = copy_file_object(minio_svc, src_file, dst_key)
            cloned = DocumentFile(
                entity_type="luu_tru",
                entity_id=arch.id,
                bucket=minio_svc.bucket,
                object_key=stored_dst_key,
                original_filename=src_file.original_filename,
                mime_type=src_file.mime_type,
                size_bytes=src_file.size_bytes,
                sha256=src_file.sha256,
                uploaded_by=current_user.id,
            )
            db.add(cloned)
            db.flush()
            cloned_file_out = DocumentFileOut.model_validate(cloned)
        except Exception:
            # Keep metadata reference even if MinIO copy cannot run
            pass

    write_audit_log(
        db,
        current_user,
        "PUSH_TO_ARCHIVE",
        "luu_tru",
        arch.id,
        {"source_type": src_tab, "source_id": src.id, "so_ky_hieu": code},
        get_client_ip(request),
    )
    db.commit()
    db.refresh(arch)
    invalidate_register_caches(redis_svc)

    out = ArchiveRecordOut.model_validate(arch)
    out.expiry_status = calc_archive_expiry_status(arch.thoi_han_luu, arch.ngay_bat_dau)
    out.scan_file = cloned_file_out
    return out


@router.post("/registers/{src_tab}/{record_id}/push-to-seal", response_model=SealRegisterOut)
def push_to_seal(
    src_tab: str,
    record_id: int,
    request: Request,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permissions("dong_dau:write")),
    redis_svc: RedisService = Depends(get_redis),
):
    src_models = {"vb_di": OutgoingDocument, "vb_noi_bo": InternalDocument}
    model = src_models.get(src_tab)
    if not model:
        raise HTTPException(status_code=400, detail="Chỉ hỗ trợ đẩy từ VB Đi hoặc VB Nội bộ")

    src = db.get(model, record_id)
    if not src:
        raise HTTPException(status_code=404, detail="Không tìm thấy văn bản nguồn")
    assert_can_view_secret(current_user, getattr(src, "muc_do", None))

    code = getattr(src, "ky_hieu", "") or src.so_vb
    seal = SealRegister(
        ma_vb=code,
        ten_vb=f"{src.loai_vb or 'Văn bản'} {code}".strip(),
        trich_yeu=src.trich_yeu,
        loai_vb=src.loai_vb or "Công văn",
        ngay_dong_dau=vn_today(),
        loai_dau="Giáp lai" if src.loai_vb == "Hợp đồng" else "Công ty",
        noi_luu_tru="Văn thư",
        nguoi_de_xuat=src.nguoi_ky or current_user.full_name,
        so_ban=2,
        hchc=current_user.full_name,
        ghi_chu="",
        source_type=src_tab,
        source_id=src.id,
        created_by=current_user.id,
    )
    db.add(seal)
    db.flush()
    write_audit_log(
        db,
        current_user,
        "PUSH_TO_SEAL",
        "dong_dau",
        seal.id,
        {"source_type": src_tab, "source_id": src.id, "ma_vb": code},
        get_client_ip(request),
    )
    db.commit()
    db.refresh(seal)
    invalidate_register_caches(redis_svc)
    return SealRegisterOut.model_validate(seal)


def _delete_attached_files(
    db: Session, minio_svc: MinioStorageService, entity_type: str, entity_id: int
) -> None:
    files = db.scalars(
        select(DocumentFile).where(
            DocumentFile.entity_type == entity_type, DocumentFile.entity_id == entity_id
        )
    ).all()
    for f in files:
        delete_file_object(minio_svc, f)
        db.delete(f)
