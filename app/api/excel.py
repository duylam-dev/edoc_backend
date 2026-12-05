from datetime import date, timedelta
from io import BytesIO
from urllib.parse import quote

from fastapi import APIRouter, Depends, File, HTTPException, Request, UploadFile
from fastapi.responses import StreamingResponse
import openpyxl
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.api.registers import invalidate_register_caches
from app.core.database import get_db
from app.core.deps import get_client_ip, require_permissions, user_has_permission, write_audit_log
from app.core.redis_client import RedisService, get_redis
from app.core.timezone import vn_today
from app.models.auth import User
from app.models.documents import (
    ArchiveRecord,
    DocumentLoan,
    IncomingDocument,
    InternalDocument,
    OutgoingDocument,
    SealRegister,
)
from app.services.business_rules import (
    SECRET_LEVELS,
    calc_archive_expiry_status,
    calc_incoming_deadline_status,
    format_date_vn,
    parse_flexible_date,
)

router = APIRouter(prefix="/excel", tags=["Excel & Sample Data"])


def _read_sheet_dicts(wb: openpyxl.Workbook, keyword: str) -> list[dict]:
    sheet_name = next((n for n in wb.sheetnames if keyword in n.upper()), None)
    if not sheet_name:
        return []
    ws = wb[sheet_name]
    rows_iter = ws.iter_rows(values_only=True)
    headers_row = next(rows_iter, None)
    if not headers_row:
        return []
    headers = [str(h).strip() if h is not None else "" for h in headers_row]
    result: list[dict] = []
    for row in rows_iter:
        if all(cell is None or str(cell).strip() == "" for cell in row):
            continue
        item = {headers[i]: (row[i] if i < len(row) else "") for i in range(len(headers)) if headers[i]}
        result.append(item)
    return result


def _str(val, default: str = "") -> str:
    if val is None:
        return default
    s = str(val).strip()
    return s if s else default


def _int(val, default: int = 1) -> int:
    try:
        return int(float(val))
    except (TypeError, ValueError):
        return default


@router.post("/import")
async def import_6_sheet_excel(
    request: Request,
    file: UploadFile = File(...),
    replace_existing: bool = False,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permissions("excel:import")),
    redis_svc: RedisService = Depends(get_redis),
):
    raw = await file.read()
    try:
        wb = openpyxl.load_workbook(BytesIO(raw), data_only=True)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"Không thể đọc file Excel: {exc}")

    if replace_existing:
        for model in (
            IncomingDocument,
            OutgoingDocument,
            InternalDocument,
            ArchiveRecord,
            DocumentLoan,
            SealRegister,
        ):
            db.query(model).delete()

    counts = {"vb_den": 0, "vb_di": 0, "vb_noi_bo": 0, "luu_tru": 0, "muon_tra": 0, "dong_dau": 0}

    # 01_VB_DEN
    for idx, r in enumerate(_read_sheet_dicts(wb, "01_VB_DEN"), start=1):
        trich_yeu = _str(r.get("Trích yếu nội dung") or r.get("Trích yếu"))
        so_kh = _str(r.get("Số/Ký hiệu VB") or r.get("Số/Ký hiệu"))
        noi_gui = _str(r.get("Nơi gửi") or r.get("Cơ quan ban hành"))
        if not (trich_yeu or so_kh or noi_gui):
            continue
        db.add(
            IncomingDocument(
                so_den=_str(r.get("Số đến"), f"2026/VBĐ/{idx:05d}"),
                ngay_nhan=parse_flexible_date(r.get("Ngày nhận")),
                so_ky_hieu=so_kh or f"VBĐ-{idx}",
                ngay_vb=parse_flexible_date(r.get("Ngày VB")),
                noi_gui=noi_gui or "Chưa rõ",
                trich_yeu=trich_yeu or "Chưa có trích yếu",
                co_so=_str(r.get("Cơ sở"), "HO"),
                nguoi_xu_ly=_str(r.get("Đơn vị/Người xử lý") or r.get("Người xử lý"), "Trâm Anh/HCHC"),
                han_xu_ly=parse_flexible_date(r.get("Hạn xử lý")),
                ngay_chuyen=parse_flexible_date(r.get("Ngày chuyển")),
                check_xu_ly=_str(r.get("Check xử lý hồ sơ") or r.get("Check xử lý"), "Đã xử lý"),
                muc_do=_str(r.get("Mức độ"), "Thường"),
                ban_giay=_str(r.get("Bản giấy"), "Có"),
                file_mem=_str(r.get("File mềm")),
                hop_so=_str(r.get("Hộp số")),
                vi_tri_luu=_str(r.get("Vị trí lưu")),
                ghi_chu=_str(r.get("Ghi chú")),
                created_by=current_user.id,
            )
        )
        counts["vb_den"] += 1

    # 02_VB_DI
    for idx, r in enumerate(_read_sheet_dicts(wb, "02_VB_DI"), start=1):
        trich_yeu = _str(r.get("Trích yếu nội dung") or r.get("Trích yếu"))
        ky_hieu = _str(r.get("Ký hiệu"))
        if not (trich_yeu or ky_hieu):
            continue
        db.add(
            OutgoingDocument(
                so_vb=_str(r.get("Số VB"), f"2026/VBĐI/{idx:05d}"),
                ngay_vb=parse_flexible_date(r.get("Ngày VB")),
                ky_hieu=ky_hieu or f"VBĐI-{idx}",
                loai_vb=_str(r.get("Loại VB"), "Công văn"),
                trich_yeu=trich_yeu or "Chưa có trích yếu",
                nguoi_ky=_str(r.get("Người ký")),
                noi_nhan=_str(r.get("Nơi nhận"), "Chưa rõ"),
                ngay_phat_hanh=parse_flexible_date(r.get("Ngày phát hành")),
                muc_do=_str(r.get("Mức độ"), "Thường"),
                ban_goc_hchc=_str(r.get("Bản gốc HCHC"), "Có"),
                ban_nguoi_soan=_str(r.get("Bản người soạn"), "Có"),
                file_mem=_str(r.get("File mềm")),
                hop_so=_str(r.get("Hộp số")),
                vi_tri_luu=_str(r.get("Vị trí lưu")),
                ghi_chu=_str(r.get("Ghi chú")),
                created_by=current_user.id,
            )
        )
        counts["vb_di"] += 1

    # 03_VB_NOI_BO
    for idx, r in enumerate(_read_sheet_dicts(wb, "03_VB_NOI_BO"), start=1):
        trich_yeu = _str(r.get("Trích yếu nội dung") or r.get("Trích yếu"))
        so_vb = _str(r.get("Số VB"))
        if not (trich_yeu or so_vb):
            continue
        db.add(
            InternalDocument(
                so_vb=so_vb or f"{154 + idx}/2026/TB/MDT",
                ngay_vb=parse_flexible_date(r.get("Ngày VB")),
                loai_vb=_str(r.get("Loại VB"), "Thông báo"),
                trich_yeu=trich_yeu or "Chưa có trích yếu",
                nguoi_ky=_str(r.get("Người ký")),
                noi_nhan=_str(r.get("Nơi nhận"), "Toàn hệ thống"),
                phat_hanh=_str(r.get("Phát hành"), "Đã phát hành"),
                thoi_han_luu=_str(r.get("Thời hạn lưu"), "Vĩnh viễn"),
                muc_do=_str(r.get("Mức độ"), "Thường"),
                ban_goc_hchc=_str(r.get("Bản gốc HCHC"), "Có"),
                ban_nguoi_soan=_str(r.get("Bản người soạn"), "Có"),
                file_mem=_str(r.get("File mềm")),
                hop_so=_str(r.get("Hộp số")),
                vi_tri_luu=_str(r.get("Vị trí lưu")),
                ghi_chu=_str(r.get("Ghi chú")),
                created_by=current_user.id,
            )
        )
        counts["vb_noi_bo"] += 1

    # 04_LUU_TRU
    for idx, r in enumerate(_read_sheet_dicts(wb, "04_LUU_TRU"), start=1):
        ten = _str(r.get("Tên loại & trích yếu") or r.get("Tên loại & Trích yếu"))
        so_kh = _str(r.get("Số/Ký hiệu"))
        if not (ten or so_kh):
            continue
        db.add(
            ArchiveRecord(
                nam=_int(r.get("Năm"), 2026),
                so_ky_hieu=so_kh or f"LT-{idx}",
                phan_loai=_str(r.get("Phân loại"), "Công văn"),
                ten_trich_yeu=ten or "Hồ sơ lưu trữ",
                ncc_doi_tac=_str(r.get("NCC/Đối tác") or r.get("NCC / Đối tác")),
                so_luong=_int(r.get("Số lượng"), 1),
                thoi_han_luu=_str(r.get("Thời hạn lưu"), "5 năm"),
                ngay_bat_dau=parse_flexible_date(r.get("Ngày bắt đầu lưu")),
                so_to=_int(r.get("Số tờ"), 1),
                hop_so=_str(r.get("Hộp số"), "2026/VBĐ/HC01"),
                vi_tri_luu=_str(r.get("Vị trí lưu")),
                ban_mem=_str(r.get("Bản mềm")),
                ghi_chu=_str(r.get("Ghi chú")),
                created_by=current_user.id,
            )
        )
        counts["luu_tru"] += 1

    # 05_MUON_TRA
    for r in _read_sheet_dicts(wb, "05_MUON_TRA"):
        ma_vb = _str(r.get("Mã/Số văn bản"))
        ten_vb = _str(r.get("Tên văn bản/hồ sơ"))
        if not (ma_vb or ten_vb):
            continue
        ngay_muon = parse_flexible_date(r.get("Ngày mượn")) or vn_today()
        han_tra = parse_flexible_date(r.get("Hạn trả")) or (ngay_muon + timedelta(days=7))
        db.add(
            DocumentLoan(
                ma_vb=ma_vb or "—",
                ten_vb=ten_vb or "Hồ sơ mượn",
                nguoi_muon=_str(r.get("Đơn vị/Người mượn"), "Chưa rõ"),
                ngay_muon=ngay_muon,
                han_tra=han_tra,
                ngay_tra=parse_flexible_date(r.get("Ngày trả")),
                tinh_trang_muon=_str(r.get("Tình trạng khi mượn"), "Bản gốc nguyên vẹn"),
                tinh_trang_tra=_str(r.get("Tình trạng khi trả")),
                ky_nhan=_str(r.get("Ký nhận")),
                ghi_chu=_str(r.get("Ghi chú")),
                created_by=current_user.id,
            )
        )
        counts["muon_tra"] += 1

    # 07_SO_DANG_KY_DONG_DAU
    for r in _read_sheet_dicts(wb, "07_SO_DANG_KY_DONG_DAU"):
        ten_vb = _str(r.get("Tên văn bản/hồ sơ"))
        trich_yeu = _str(r.get("Trích yếu nội dung văn bản"))
        ma_vb = _str(r.get("Mã/Số văn bản"))
        if not (ten_vb or trich_yeu or ma_vb):
            continue
        db.add(
            SealRegister(
                ma_vb=ma_vb,
                ten_vb=ten_vb or ma_vb or "Văn bản đóng dấu",
                trich_yeu=trich_yeu or ten_vb,
                loai_vb=_str(r.get("Loại VB"), "Công văn"),
                ngay_dong_dau=parse_flexible_date(r.get("Ngày đóng dấu")) or vn_today(),
                loai_dau=_str(r.get("Phân loại dấu đóng"), "Công ty"),
                noi_luu_tru=_str(r.get("Phân loại lưu trữ"), "Văn thư"),
                nguoi_de_xuat=_str(r.get("Đơn vị/Người đề xuất"), "Chưa rõ"),
                so_ban=_int(r.get("Số bản"), 2),
                hchc=_str(r.get("HCHC"), "Trâm Anh"),
                ghi_chu=_str(r.get("Ghi chú")),
                created_by=current_user.id,
            )
        )
        counts["dong_dau"] += 1

    total = sum(counts.values())
    write_audit_log(
        db,
        current_user,
        "EXCEL_IMPORT",
        "excel",
        total,
        {"counts": counts, "replace_existing": replace_existing},
        get_client_ip(request),
    )
    db.commit()
    invalidate_register_caches(redis_svc)
    return {"total_imported": total, "counts": counts}


@router.get("/export")
def export_6_sheet_excel(
    request: Request,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permissions("excel:export")),
):
    can_secret = user_has_permission(current_user, "secret:read")
    wb = openpyxl.Workbook()
    # Remove default sheet after creating ours
    default_ws = wb.active

    def write_sheet(title: str, headers: list[str], rows: list[list]):
        ws = wb.create_sheet(title=title)
        ws.append(headers)
        for r in rows:
            ws.append(r)

    inc_stmt = select(IncomingDocument)
    out_stmt = select(OutgoingDocument)
    int_stmt = select(InternalDocument)
    if not can_secret:
        inc_stmt = inc_stmt.where(IncomingDocument.muc_do.notin_(SECRET_LEVELS))
        out_stmt = out_stmt.where(OutgoingDocument.muc_do.notin_(SECRET_LEVELS))
        int_stmt = int_stmt.where(InternalDocument.muc_do.notin_(SECRET_LEVELS))

    inc_rows = db.scalars(inc_stmt).all()
    write_sheet(
        "01_VB_DEN",
        [
            "STT", "Số đến", "Ngày nhận", "Số/Ký hiệu VB", "Ngày VB", "Nơi gửi",
            "Trích yếu nội dung", "Cơ sở", "Đơn vị/Người xử lý", "Hạn xử lý",
            "Ngày chuyển", "Thời hạn xử lý", "Check xử lý hồ sơ", "Mức độ",
            "Bản giấy", "File mềm", "Hộp số", "Vị trí lưu", "Ghi chú",
        ],
        [
            [
                i, r.so_den, format_date_vn(r.ngay_nhan), r.so_ky_hieu, format_date_vn(r.ngay_vb),
                r.noi_gui, r.trich_yeu, r.co_so, r.nguoi_xu_ly, format_date_vn(r.han_xu_ly),
                format_date_vn(r.ngay_chuyen),
                calc_incoming_deadline_status(r.check_xu_ly, r.han_xu_ly)["label"],
                r.check_xu_ly, r.muc_do, r.ban_giay, r.file_mem, r.hop_so, r.vi_tri_luu, r.ghi_chu,
            ]
            for i, r in enumerate(inc_rows, start=1)
        ],
    )

    out_rows = db.scalars(out_stmt).all()
    write_sheet(
        "02_VB_DI",
        [
            "STT", "Số VB", "Ngày VB", "Ký hiệu", "Loại VB", "Trích yếu nội dung",
            "Người ký", "Nơi nhận", "Ngày phát hành", "Mức độ", "Bản gốc HCHC",
            "Bản người soạn", "File mềm", "Hộp số", "Vị trí lưu", "Ghi chú",
        ],
        [
            [
                i, r.so_vb, format_date_vn(r.ngay_vb), r.ky_hieu, r.loai_vb, r.trich_yeu,
                r.nguoi_ky, r.noi_nhan, format_date_vn(r.ngay_phat_hanh), r.muc_do,
                r.ban_goc_hchc, r.ban_nguoi_soan, r.file_mem, r.hop_so, r.vi_tri_luu, r.ghi_chu,
            ]
            for i, r in enumerate(out_rows, start=1)
        ],
    )

    int_rows = db.scalars(int_stmt).all()
    write_sheet(
        "03_VB_NOI_BO",
        [
            "STT", "Số VB", "Ngày VB", "Loại VB", "Trích yếu nội dung", "Người ký",
            "Nơi nhận", "Phát hành", "Thời hạn lưu", "Mức độ", "Bản gốc HCHC",
            "Bản người soạn", "File mềm", "Hộp số", "Vị trí lưu", "Ghi chú",
        ],
        [
            [
                i, r.so_vb, format_date_vn(r.ngay_vb), r.loai_vb, r.trich_yeu, r.nguoi_ky,
                r.noi_nhan, r.phat_hanh, r.thoi_han_luu, r.muc_do, r.ban_goc_hchc,
                r.ban_nguoi_soan, r.file_mem, r.hop_so, r.vi_tri_luu, r.ghi_chu,
            ]
            for i, r in enumerate(int_rows, start=1)
        ],
    )

    arch_rows = db.scalars(select(ArchiveRecord)).all()
    write_sheet(
        "04_LUU_TRU",
        [
            "STT", "Năm", "Số/Ký hiệu", "Phân loại", "Tên loại & trích yếu", "NCC/Đối tác",
            "Số lượng", "Thời hạn lưu", "Ngày bắt đầu lưu", "Ngày hết hạn", "Số tờ",
            "Hộp số", "Vị trí lưu", "Bản mềm", "Tình trạng", "Ghi chú",
        ],
        [
            [
                i, r.nam, r.so_ky_hieu, r.phan_loai, r.ten_trich_yeu, r.ncc_doi_tac,
                r.so_luong, r.thoi_han_luu, format_date_vn(r.ngay_bat_dau),
                calc_archive_expiry_status(r.thoi_han_luu, r.ngay_bat_dau)["exp_date"],
                r.so_to, r.hop_so, r.vi_tri_luu, r.ban_mem,
                calc_archive_expiry_status(r.thoi_han_luu, r.ngay_bat_dau)["label"],
                r.ghi_chu,
            ]
            for i, r in enumerate(arch_rows, start=1)
        ],
    )

    loan_rows = db.scalars(select(DocumentLoan)).all()
    write_sheet(
        "05_MUON_TRA",
        [
            "STT", "Mã/Số văn bản", "Tên văn bản/hồ sơ", "Đơn vị/Người mượn",
            "Ngày mượn", "Hạn trả", "Ngày trả", "Tình trạng khi mượn",
            "Tình trạng khi trả", "Ký nhận", "Trạng thái", "Ghi chú",
        ],
        [
            [
                i, r.ma_vb, r.ten_vb, r.nguoi_muon, format_date_vn(r.ngay_muon),
                format_date_vn(r.han_tra), format_date_vn(r.ngay_tra),
                r.tinh_trang_muon, r.tinh_trang_tra, r.ky_nhan,
                "Đã trả" if r.ngay_tra else "Đang mượn", r.ghi_chu,
            ]
            for i, r in enumerate(loan_rows, start=1)
        ],
    )

    seal_rows = db.scalars(select(SealRegister)).all()
    write_sheet(
        "07_SO_DANG_KY_DONG_DAU",
        [
            "STT", "Mã/Số văn bản", "Tên văn bản/hồ sơ", "Trích yếu nội dung văn bản",
            "Loại VB", "Ngày đóng dấu", "Phân loại dấu đóng", "Phân loại lưu trữ",
            "Đơn vị/Người đề xuất", "Số bản", "HCHC", "Ghi chú",
        ],
        [
            [
                i, r.ma_vb, r.ten_vb, r.trich_yeu, r.loai_vb,
                format_date_vn(r.ngay_dong_dau), r.loai_dau, r.noi_luu_tru,
                r.nguoi_de_xuat, r.so_ban, r.hchc, r.ghi_chu,
            ]
            for i, r in enumerate(seal_rows, start=1)
        ],
    )

    wb.remove(default_ws)
    buf = BytesIO()
    wb.save(buf)
    buf.seek(0)

    write_audit_log(db, current_user, "EXCEL_EXPORT", "excel", "all", None, get_client_ip(request))
    db.commit()

    filename = quote(f"00.MDT_Quan_ly_van_ban_luu_tru_{vn_today().isoformat()}.xlsx")
    return StreamingResponse(
        buf,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f"attachment; filename*=UTF-8''{filename}"},
    )


@router.post("/load-sample")
def load_mdt_sample_data(
    request: Request,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permissions("excel:import")),
    redis_svc: RedisService = Depends(get_redis),
):
    today = vn_today()
    if db.query(IncomingDocument).count() > 0 or db.query(InternalDocument).count() > 0:
        raise HTTPException(
            status_code=400,
            detail="Hệ thống đã có dữ liệu. Vui lòng dùng Import Excel hoặc xóa bớt bản ghi nếu muốn nạp lại.",
        )

    db.add_all(
        [
            IncomingDocument(
                so_den="2026/VBĐ/00001",
                ngay_nhan=date(2026, 1, 23),
                so_ky_hieu="02/2026/CV-NH",
                ngay_vb=date(2026, 1, 22),
                noi_gui="Công ty CP TM & DV Ngọc Hà",
                trich_yeu="Công văn đề nghị điều chỉnh đơn giá cung cấp văn phòng phẩm định kỳ năm 2026",
                co_so="HO",
                nguoi_xu_ly="Trâm Anh/HCHC",
                han_xu_ly=date(2026, 1, 28),
                ngay_chuyen=date(2026, 1, 23),
                check_xu_ly="Đã xử lý",
                muc_do="Thường",
                ban_giay="Có",
                file_mem="2026.VBĐ.00001.MDT_DieuChinhGiaVPP_NgocHa.pdf",
                hop_so="2026/VBĐ/HC01",
                vi_tri_luu="Tủ A1 - Ngăn 1",
                ghi_chu="Đã trình ký phụ lục giá mới",
                created_by=current_user.id,
            ),
            IncomingDocument(
                so_den="2026/VBĐ/00002",
                ngay_nhan=date(2026, 3, 4),
                so_ky_hieu="115/SYT-NVY",
                ngay_vb=date(2026, 3, 2),
                noi_gui="Sở Y tế Hà Nội",
                trich_yeu="V/v kiểm tra điều kiện hoạt động khám chữa bệnh chuyên khoa Răng Hàm Mặt tại 12M Cát Linh",
                co_so="Cát Linh",
                nguoi_xu_ly="Trâm Anh/HCHC",
                han_xu_ly=today + timedelta(days=1),
                ngay_chuyen=date(2026, 3, 4),
                check_xu_ly="Đang xử lý",
                muc_do="Khẩn",
                ban_giay="Có",
                file_mem="2026.VBĐ.00002.MDT_KiemTraDieuKienKCB_SYT.pdf",
                hop_so="2026/VBĐ/HC01",
                vi_tri_luu="Tủ A1 - Ngăn 1",
                ghi_chu="",
                created_by=current_user.id,
            ),
        ]
    )
    db.add_all(
        [
            OutgoingDocument(
                so_vb="2026/VBĐI/00001",
                ngay_vb=date(2026, 2, 12),
                ky_hieu="12/2026/CV-MDT",
                loai_vb="Công văn",
                trich_yeu="V/v đề nghị nghiệm thu hệ thống xử lý nước thải y tế tại Phòng khám MedDental Lê Văn Lương",
                nguoi_ky="Trần Phương Bình",
                noi_nhan="Phòng TN&MT Quận Thanh Xuân",
                ngay_phat_hanh=date(2026, 2, 12),
                muc_do="Thường",
                ban_goc_hchc="Có",
                ban_nguoi_soan="Có",
                file_mem="2026.VBĐI.00001.MDT_NghiemThuNuocThai_LVL.pdf",
                hop_so="2026/VBĐI/HC01",
                vi_tri_luu="Tủ A1 - Ngăn 3",
                created_by=current_user.id,
            ),
        ]
    )
    db.add_all(
        [
            InternalDocument(
                so_vb="151/2026/QĐ/MDT",
                ngay_vb=date(2026, 9, 15),
                loai_vb="Quyết định",
                trich_yeu="Quyết định bổ nhiệm chức vụ Quản lý vận hành cơ sở MedDental Lê Văn Lương",
                nguoi_ky="Trần Phương Bình",
                noi_nhan="CS LVL, Phòng Nhân sự, Kế toán",
                phat_hanh="Đã phát hành",
                thoi_han_luu="Vĩnh viễn",
                muc_do="Thường",
                hop_so="2026/VBNB/HC01",
                vi_tri_luu="Tủ A2 - Ngăn 1",
                created_by=current_user.id,
            ),
            InternalDocument(
                so_vb="152/2026/TB/MDT",
                ngay_vb=date(2026, 11, 20),
                loai_vb="Thông báo",
                trich_yeu="Thông báo quy định đăng ký gửi xe tháng và cấp phát đồng phục CBNV khối HO & Cát Linh",
                nguoi_ky="Đinh Việt Hùng",
                noi_nhan="Toàn hệ thống",
                phat_hanh="Đã phát hành",
                thoi_han_luu="Vĩnh viễn",
                muc_do="Thường",
                hop_so="2026/VBNB/HC01",
                vi_tri_luu="Tủ A2 - Ngăn 1",
                created_by=current_user.id,
            ),
        ]
    )
    db.add_all(
        [
            ArchiveRecord(
                nam=2026,
                so_ky_hieu="45/2026/HĐNT-MDT",
                phan_loai="Hợp đồng",
                ten_trich_yeu="Hợp đồng thu gom và xử lý chất thải y tế CS 12M Cát Linh",
                ncc_doi_tac="Môi trường Đô thị Đống Đa",
                so_luong=2,
                thoi_han_luu="10 năm",
                ngay_bat_dau=date(2026, 5, 18),
                so_to=14,
                hop_so="2026/HĐ/HC01",
                vi_tri_luu="Tủ Hợp đồng - Ngăn 1",
                ban_mem="2026.VBĐI.00002.MDT_HopDongRacThaiYTe_CatLinh.pdf",
                created_by=current_user.id,
            ),
        ]
    )
    db.add(
        DocumentLoan(
            ma_vb="45/2026/HĐNT-MDT",
            ten_vb="Hợp đồng thu gom và xử lý chất thải y tế CS 12M Cát Linh",
            nguoi_muon="Phạm Thu Giang (Phòng Kế toán)",
            ngay_muon=today - timedelta(days=3),
            han_tra=today + timedelta(days=4),
            tinh_trang_muon="Bản gốc nguyên vẹn (14 tờ)",
            ky_nhan="Giang",
            ghi_chu="Mượn đối chiếu thanh toán rác thải y tế",
            created_by=current_user.id,
        )
    )
    db.add(
        SealRegister(
            ma_vb="P801/2026/2810",
            ten_vb="Biên bản nghiệm thu chất thải y tế Cát Linh",
            trich_yeu="Nghiệm thu khối lượng thu gom rác thải y tế tại 12M Cát Linh",
            loai_vb="Biên bản",
            ngay_dong_dau=today,
            loai_dau="Công ty",
            noi_luu_tru="Văn thư",
            nguoi_de_xuat="Nguyễn Văn Đại",
            so_ban=2,
            hchc="Trâm Anh",
            created_by=current_user.id,
        )
    )
    write_audit_log(db, current_user, "LOAD_SAMPLE", "system", "sample", None, get_client_ip(request))
    db.commit()
    invalidate_register_caches(redis_svc)
    return {"message": "Đã nạp dữ liệu mẫu MDT thành công!"}
