from datetime import date, datetime
import re
import unicodedata

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.timezone import vn_today
from app.models.documents import InternalDocument

VBNB_TYPE_CODES: dict[str, str] = {
    "Thông báo": "TB",
    "Quyết định": "QĐ",
    "Tờ trình": "TTr",
    "Giấy ủy quyền": "GUQ",
    "Giấy giới thiệu": "GGT",
    "Giấy mời": "GM",
    "Biên bản": "BB",
    "Công văn": "CV",
    "Hợp đồng": "HĐ",
    "Nghị quyết": "NQ",
    "Phiếu thu": "PT",
    "Cam kết điều trị": "CKĐT",
}

VBNB_START_NUMBERS: dict[str, int] = {
    "Thông báo": 160,
    "Quyết định": 159,
    "Tờ trình": 158,
    "Giấy ủy quyền": 1,
    "Giấy giới thiệu": 1,
    "Giấy mời": 1,
    "Biên bản": 1,
    "Công văn": 155,
    "Nghị quyết": 1,
}

SECRET_LEVELS = {"Mật", "Khẩn - Mật"}


def format_date_vn(d: date | None) -> str:
    if not d:
        return "—"
    return d.strftime("%d/%m/%Y")


def parse_flexible_date(val) -> date | None:
    if val is None or val == "":
        return None
    if isinstance(val, datetime):
        return val.date()
    if isinstance(val, date):
        return val
    s = str(val).strip()
    for fmt in ("%Y-%m-%d", "%d/%m/%Y", "%d-%m-%Y", "%Y/%m/%d"):
        try:
            return datetime.strptime(s[:10], fmt).date()
        except ValueError:
            continue
    return None


def remove_accents(text: str) -> str:
    s = unicodedata.normalize("NFD", str(text or ""))
    s = "".join(ch for ch in s if unicodedata.category(ch) != "Mn")
    s = s.replace("đ", "d").replace("Đ", "D")
    s = re.sub(r"[^a-zA-Z0-9\s]", "", s)
    return s.strip()


def to_pascal_case_short(text: str, max_words: int = 4) -> str:
    words = remove_accents(text).split()[:max_words]
    return "".join(w.capitalize() for w in words if w)


def auto_generate_mdt_filename(prefix_code: str, summary: str, org: str) -> str:
    clean_code = (prefix_code or "2026/VBĐ/00001").replace("/", ".")
    s1 = to_pascal_case_short(summary, 4) or "NoiDung"
    s2 = to_pascal_case_short(org, 3) or "MDT"
    return f"{clean_code}.MDT_{s1}_{s2}.pdf"


def sanitize_filename(filename: str) -> str:
    base = re.sub(r"[^\w.\-]", "_", filename.strip())
    return base[:180] or "scan_file.bin"


def calc_incoming_deadline_status(
    check_xu_ly: str, han_xu_ly: date | None, today: date | None = None
) -> dict:
    if check_xu_ly == "Đã xử lý":
        return {"label": "Hoàn thành", "level": "success", "is_alert": False}
    if not han_xu_ly:
        return {"label": "Chưa đặt hạn", "level": "neutral", "is_alert": False}
    ref = today or vn_today()
    diff_days = (han_xu_ly - ref).days
    if diff_days < 0:
        return {
            "label": f"QUÁ HẠN ({abs(diff_days)} ngày)",
            "level": "danger",
            "is_alert": True,
        }
    if diff_days <= 2:
        return {
            "label": f"SẮP HẠN ({diff_days} ngày)",
            "level": "warning",
            "is_alert": True,
        }
    return {"label": f"Còn {diff_days} ngày", "level": "info", "is_alert": False}


def calc_archive_expiry_status(
    thoi_han_luu: str, ngay_bat_dau: date | None, today: date | None = None
) -> dict:
    term = (thoi_han_luu or "").strip()
    if not term or term == "Vĩnh viễn" or term == "Khác":
        return {
            "exp_date": "Vĩnh viễn" if term == "Vĩnh viễn" else "—",
            "label": "Đang lưu",
            "level": "success",
            "is_alert": False,
        }

    m = re.search(r"(\d+)", term)
    if not m or not ngay_bat_dau:
        return {"exp_date": "—", "label": "Đang lưu", "level": "success", "is_alert": False}

    years = int(m.group(1))
    try:
        exp_date = ngay_bat_dau.replace(year=ngay_bat_dau.year + years)
    except ValueError:
        # Handle Feb 29 -> Feb 28
        exp_date = ngay_bat_dau.replace(year=ngay_bat_dau.year + years, day=28)

    ref = today or vn_today()
    diff_days = (exp_date - ref).days
    exp_str = format_date_vn(exp_date)

    if diff_days < 0:
        return {
            "exp_date": exp_str,
            "label": "HẾT HẠN LƯU",
            "level": "danger",
            "is_alert": True,
        }
    if diff_days <= 90:
        return {
            "exp_date": exp_str,
            "label": f"SẮP HẾT HẠN ({diff_days}d)",
            "level": "warning",
            "is_alert": True,
        }
    return {"exp_date": exp_str, "label": "Đang lưu", "level": "success", "is_alert": False}


def get_next_vbnb_code(db: Session, loai_vb: str = "Thông báo", year: int | None = None) -> str:
    target_year = year or vn_today().year
    abbr = VBNB_TYPE_CODES.get(loai_vb, "VB")
    abbr_upper = abbr.upper()
    start_num = VBNB_START_NUMBERS.get(loai_vb, 1)
    max_seq = max(0, start_num - 1)

    rows = db.execute(
        select(InternalDocument.so_vb, InternalDocument.loai_vb, InternalDocument.ngay_vb)
    ).all()
    for code, row_loai_vb, row_ngay_vb in rows:
        code_str = str(code or "").strip()
        if not code_str:
            continue
        # Match full format: 153/2026/TB/MDT or 153/2026/TB
        m_full = re.match(r"^(\d+)\s*/\s*(\d{4})\s*/\s*([^/\s]+)", code_str)
        if m_full:
            seq = int(m_full.group(1))
            y = int(m_full.group(2))
            code_abbr = m_full.group(3).strip().upper()
            if y == target_year and (code_abbr == abbr_upper or (row_loai_vb or "").strip() == loai_vb):
                if seq > max_seq:
                    max_seq = seq
            continue

        # Match short format: 153/TB or 153/VB
        m_short = re.match(r"^(\d+)\s*/\s*([^/\s]+)", code_str)
        if m_short:
            seq = int(m_short.group(1))
            code_abbr = m_short.group(2).strip().upper()
            row_year = row_ngay_vb.year if row_ngay_vb else target_year
            if row_year == target_year and (code_abbr == abbr_upper or (row_loai_vb or "").strip() == loai_vb):
                if seq > max_seq:
                    max_seq = seq

    return f"{max_seq + 1}/{target_year}/{abbr}/MDT"
