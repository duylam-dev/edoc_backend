from datetime import date, datetime
from typing import Annotated, Generic, TypeVar

from pydantic import BaseModel, BeforeValidator, ConfigDict, Field

from app.core.timezone import ensure_vn_tz

VNDateTime = Annotated[datetime, BeforeValidator(ensure_vn_tz)]

T = TypeVar("T")


class PaginatedResponse(BaseModel, Generic[T]):
    items: list[T]
    total: int
    page: int
    page_size: int


class DocumentFileOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    entity_type: str
    entity_id: int
    bucket: str
    object_key: str
    original_filename: str
    mime_type: str
    size_bytes: int
    created_at: VNDateTime


# --- 01. Văn bản đến ---
class IncomingDocBase(BaseModel):
    so_den: str = ""
    ngay_nhan: date | None = None
    so_ky_hieu: str = Field(..., min_length=1)
    ngay_vb: date | None = None
    noi_gui: str = Field(..., min_length=1)
    trich_yeu: str = Field(..., min_length=1)
    co_so: str = "HO"
    nguoi_xu_ly: str = "Trâm Anh/HCHC"
    han_xu_ly: date | None = None
    ngay_chuyen: date | None = None
    check_xu_ly: str = "Chưa xử lý"
    muc_do: str = "Thường"
    ban_giay: str = "Có"
    file_mem: str = ""
    hop_so: str = ""
    vi_tri_luu: str = ""
    ghi_chu: str = ""


class IncomingDocCreate(IncomingDocBase):
    pass


class IncomingDocUpdate(BaseModel):
    so_den: str | None = None
    ngay_nhan: date | None = None
    so_ky_hieu: str | None = None
    ngay_vb: date | None = None
    noi_gui: str | None = None
    trich_yeu: str | None = None
    co_so: str | None = None
    nguoi_xu_ly: str | None = None
    han_xu_ly: date | None = None
    ngay_chuyen: date | None = None
    check_xu_ly: str | None = None
    muc_do: str | None = None
    ban_giay: str | None = None
    file_mem: str | None = None
    hop_so: str | None = None
    vi_tri_luu: str | None = None
    ghi_chu: str | None = None


class IncomingDocOut(IncomingDocBase):
    model_config = ConfigDict(from_attributes=True)

    id: int
    created_at: VNDateTime
    updated_at: VNDateTime
    deadline_status: dict | None = None
    scan_file: DocumentFileOut | None = None


# --- 02. Văn bản đi ---
class OutgoingDocBase(BaseModel):
    so_vb: str = ""
    ngay_vb: date | None = None
    ky_hieu: str = Field(..., min_length=1)
    loai_vb: str = "Công văn"
    trich_yeu: str = Field(..., min_length=1)
    nguoi_ky: str = "Trần Phương Bình"
    noi_nhan: str = Field(..., min_length=1)
    ngay_phat_hanh: date | None = None
    muc_do: str = "Thường"
    ban_goc_hchc: str = "Có"
    ban_nguoi_soan: str = "Có"
    file_mem: str = ""
    hop_so: str = ""
    vi_tri_luu: str = ""
    ghi_chu: str = ""


class OutgoingDocCreate(OutgoingDocBase):
    pass


class OutgoingDocUpdate(BaseModel):
    so_vb: str | None = None
    ngay_vb: date | None = None
    ky_hieu: str | None = None
    loai_vb: str | None = None
    trich_yeu: str | None = None
    nguoi_ky: str | None = None
    noi_nhan: str | None = None
    ngay_phat_hanh: date | None = None
    muc_do: str | None = None
    ban_goc_hchc: str | None = None
    ban_nguoi_soan: str | None = None
    file_mem: str | None = None
    hop_so: str | None = None
    vi_tri_luu: str | None = None
    ghi_chu: str | None = None


class OutgoingDocOut(OutgoingDocBase):
    model_config = ConfigDict(from_attributes=True)

    id: int
    created_at: VNDateTime
    updated_at: VNDateTime
    scan_file: DocumentFileOut | None = None


# --- 03. Văn bản nội bộ ---
class InternalDocBase(BaseModel):
    so_vb: str = ""
    ngay_vb: date | None = None
    loai_vb: str = "Thông báo"
    trich_yeu: str = Field(..., min_length=1)
    nguoi_ky: str = "Trần Phương Bình"
    noi_nhan: str = "Toàn hệ thống"
    phat_hanh: str = "Đã phát hành"
    thoi_han_luu: str = "Vĩnh viễn"
    muc_do: str = "Thường"
    ban_goc_hchc: str = "Có"
    ban_nguoi_soan: str = "Có"
    file_mem: str = ""
    hop_so: str = ""
    vi_tri_luu: str = ""
    ghi_chu: str = ""


class InternalDocCreate(InternalDocBase):
    pass


class InternalDocUpdate(BaseModel):
    so_vb: str | None = None
    ngay_vb: date | None = None
    loai_vb: str | None = None
    trich_yeu: str | None = None
    nguoi_ky: str | None = None
    noi_nhan: str | None = None
    phat_hanh: str | None = None
    thoi_han_luu: str | None = None
    muc_do: str | None = None
    ban_goc_hchc: str | None = None
    ban_nguoi_soan: str | None = None
    file_mem: str | None = None
    hop_so: str | None = None
    vi_tri_luu: str | None = None
    ghi_chu: str | None = None


class InternalDocOut(InternalDocBase):
    model_config = ConfigDict(from_attributes=True)

    id: int
    created_at: VNDateTime
    updated_at: VNDateTime
    scan_file: DocumentFileOut | None = None


# --- 04. Kho lưu trữ ---
class ArchiveRecordBase(BaseModel):
    nam: int = 2026
    so_ky_hieu: str = Field(..., min_length=1)
    phan_loai: str = "Công văn"
    ten_trich_yeu: str = Field(..., min_length=1)
    ncc_doi_tac: str = ""
    so_luong: int = 1
    thoi_han_luu: str = "5 năm"
    ngay_bat_dau: date | None = None
    so_to: int = 1
    hop_so: str = Field(..., min_length=1)
    vi_tri_luu: str = ""
    ban_mem: str = ""
    ghi_chu: str = ""


class ArchiveRecordCreate(ArchiveRecordBase):
    pass


class ArchiveRecordUpdate(BaseModel):
    nam: int | None = None
    so_ky_hieu: str | None = None
    phan_loai: str | None = None
    ten_trich_yeu: str | None = None
    ncc_doi_tac: str | None = None
    so_luong: int | None = None
    thoi_han_luu: str | None = None
    ngay_bat_dau: date | None = None
    so_to: int | None = None
    hop_so: str | None = None
    vi_tri_luu: str | None = None
    ban_mem: str | None = None
    ghi_chu: str | None = None


class ArchiveRecordOut(ArchiveRecordBase):
    model_config = ConfigDict(from_attributes=True)

    id: int
    source_type: str | None = None
    source_id: int | None = None
    created_at: VNDateTime
    updated_at: VNDateTime
    expiry_status: dict | None = None
    scan_file: DocumentFileOut | None = None


# --- 05. Mượn - Trả ---
class DocumentLoanBase(BaseModel):
    archive_record_id: int | None = None
    ma_vb: str = Field(..., min_length=1)
    ten_vb: str = Field(..., min_length=1)
    nguoi_muon: str = Field(..., min_length=1)
    ngay_muon: date
    han_tra: date
    ngay_tra: date | None = None
    tinh_trang_muon: str = "Bản gốc nguyên vẹn"
    tinh_trang_tra: str = ""
    ky_nhan: str = ""
    ghi_chu: str = ""


class DocumentLoanCreate(DocumentLoanBase):
    pass


class DocumentLoanUpdate(BaseModel):
    ma_vb: str | None = None
    ten_vb: str | None = None
    nguoi_muon: str | None = None
    ngay_muon: date | None = None
    han_tra: date | None = None
    ngay_tra: date | None = None
    tinh_trang_muon: str | None = None
    tinh_trang_tra: str | None = None
    ky_nhan: str | None = None
    ghi_chu: str | None = None


class DocumentLoanOut(DocumentLoanBase):
    model_config = ConfigDict(from_attributes=True)

    id: int
    is_overdue: bool = False
    status_label: str = "Đang mượn"
    signature_file: DocumentFileOut | None = None
    borrower_signature_file: DocumentFileOut | None = None
    created_at: VNDateTime
    updated_at: VNDateTime


# --- 07. Sổ ĐK Đóng dấu ---
class SealRegisterBase(BaseModel):
    ma_vb: str = ""
    ten_vb: str = Field(..., min_length=1)
    trich_yeu: str = Field(..., min_length=1)
    loai_vb: str = "Công văn"
    ngay_dong_dau: date
    loai_dau: str = "Công ty"
    noi_luu_tru: str = "Văn thư"
    nguoi_de_xuat: str = Field(..., min_length=1)
    so_ban: int = Field(default=2, ge=1)
    hchc: str = "Trâm Anh"
    ghi_chu: str = ""


class SealRegisterCreate(SealRegisterBase):
    pass


class SealRegisterUpdate(BaseModel):
    ma_vb: str | None = None
    ten_vb: str | None = None
    trich_yeu: str | None = None
    loai_vb: str | None = None
    ngay_dong_dau: date | None = None
    loai_dau: str | None = None
    noi_luu_tru: str | None = None
    nguoi_de_xuat: str | None = None
    so_ban: int | None = Field(default=None, ge=1)
    hchc: str | None = None
    ghi_chu: str | None = None


class SealRegisterOut(SealRegisterBase):
    model_config = ConfigDict(from_attributes=True)

    id: int
    source_type: str | None = None
    source_id: int | None = None
    scan_file: DocumentFileOut | None = None
    created_at: VNDateTime
    updated_at: VNDateTime


class OverviewAlertOut(BaseModel):
    tab: str
    record_id: int
    badge: str
    level: str
    title: str
    subtitle: str


class OverviewSummaryOut(BaseModel):
    counts: dict[str, int]
    urgent_incoming: int
    expiring_archive: int
    active_loans: int
    alerts: list[OverviewAlertOut]
