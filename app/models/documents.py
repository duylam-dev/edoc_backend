from datetime import date, datetime

from sqlalchemy import Date, DateTime, ForeignKey, Integer, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base
from app.core.timezone import vn_now


class IncomingDocument(Base):
    """01_VB_DEN - Văn bản đến."""

    __tablename__ = "incoming_documents"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    so_den: Mapped[str] = mapped_column(String(80), nullable=False, index=True)
    ngay_nhan: Mapped[date | None] = mapped_column(Date, nullable=True, index=True)
    so_ky_hieu: Mapped[str] = mapped_column(String(120), nullable=False, index=True)
    ngay_vb: Mapped[date | None] = mapped_column(Date, nullable=True)
    noi_gui: Mapped[str] = mapped_column(String(255), nullable=False)
    trich_yeu: Mapped[str] = mapped_column(Text, nullable=False)
    co_so: Mapped[str] = mapped_column(String(80), default="HO", nullable=False, index=True)
    nguoi_xu_ly: Mapped[str] = mapped_column(String(150), default="", nullable=False)
    han_xu_ly: Mapped[date | None] = mapped_column(Date, nullable=True, index=True)
    ngay_chuyen: Mapped[date | None] = mapped_column(Date, nullable=True)
    check_xu_ly: Mapped[str] = mapped_column(
        String(50), default="Chưa xử lý", nullable=False, index=True
    )
    muc_do: Mapped[str] = mapped_column(String(40), default="Thường", nullable=False, index=True)
    ban_giay: Mapped[str] = mapped_column(String(60), default="Có", nullable=False)
    file_mem: Mapped[str] = mapped_column(String(255), default="", nullable=False)
    hop_so: Mapped[str] = mapped_column(String(100), default="", nullable=False, index=True)
    vi_tri_luu: Mapped[str] = mapped_column(String(150), default="", nullable=False)
    ghi_chu: Mapped[str] = mapped_column(Text, default="", nullable=False)
    created_by: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=vn_now)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=vn_now, onupdate=vn_now
    )


class OutgoingDocument(Base):
    """02_VB_DI - Văn bản đi."""

    __tablename__ = "outgoing_documents"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    so_vb: Mapped[str] = mapped_column(String(80), nullable=False, index=True)
    ngay_vb: Mapped[date | None] = mapped_column(Date, nullable=True, index=True)
    ky_hieu: Mapped[str] = mapped_column(String(120), nullable=False, index=True)
    loai_vb: Mapped[str] = mapped_column(String(80), default="Công văn", nullable=False, index=True)
    trich_yeu: Mapped[str] = mapped_column(Text, nullable=False)
    nguoi_ky: Mapped[str] = mapped_column(String(150), default="", nullable=False)
    noi_nhan: Mapped[str] = mapped_column(String(255), nullable=False)
    ngay_phat_hanh: Mapped[date | None] = mapped_column(Date, nullable=True)
    muc_do: Mapped[str] = mapped_column(String(40), default="Thường", nullable=False, index=True)
    ban_goc_hchc: Mapped[str] = mapped_column(String(30), default="Có", nullable=False)
    ban_nguoi_soan: Mapped[str] = mapped_column(String(30), default="Có", nullable=False)
    file_mem: Mapped[str] = mapped_column(String(255), default="", nullable=False)
    hop_so: Mapped[str] = mapped_column(String(100), default="", nullable=False, index=True)
    vi_tri_luu: Mapped[str] = mapped_column(String(150), default="", nullable=False)
    ghi_chu: Mapped[str] = mapped_column(Text, default="", nullable=False)
    created_by: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=vn_now)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=vn_now, onupdate=vn_now
    )


class InternalDocument(Base):
    """03_VB_NOI_BO - Văn bản nội bộ."""

    __tablename__ = "internal_documents"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    so_vb: Mapped[str] = mapped_column(String(80), nullable=False, index=True)
    ngay_vb: Mapped[date | None] = mapped_column(Date, nullable=True, index=True)
    loai_vb: Mapped[str] = mapped_column(String(80), default="Thông báo", nullable=False, index=True)
    trich_yeu: Mapped[str] = mapped_column(Text, nullable=False)
    nguoi_ky: Mapped[str] = mapped_column(String(150), default="", nullable=False)
    noi_nhan: Mapped[str] = mapped_column(String(255), default="Toàn hệ thống", nullable=False)
    phat_hanh: Mapped[str] = mapped_column(String(60), default="Đã phát hành", nullable=False)
    thoi_han_luu: Mapped[str] = mapped_column(String(50), default="Vĩnh viễn", nullable=False)
    muc_do: Mapped[str] = mapped_column(String(40), default="Thường", nullable=False, index=True)
    ban_goc_hchc: Mapped[str] = mapped_column(String(30), default="Có", nullable=False)
    ban_nguoi_soan: Mapped[str] = mapped_column(String(30), default="Có", nullable=False)
    file_mem: Mapped[str] = mapped_column(String(255), default="", nullable=False)
    hop_so: Mapped[str] = mapped_column(String(100), default="", nullable=False, index=True)
    vi_tri_luu: Mapped[str] = mapped_column(String(150), default="", nullable=False)
    ghi_chu: Mapped[str] = mapped_column(Text, default="", nullable=False)
    created_by: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=vn_now)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=vn_now, onupdate=vn_now
    )


class ArchiveRecord(Base):
    """04_LUU_TRU - Kho lưu trữ hồ sơ."""

    __tablename__ = "archive_records"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    nam: Mapped[int] = mapped_column(Integer, default=2026, nullable=False, index=True)
    so_ky_hieu: Mapped[str] = mapped_column(String(120), nullable=False, index=True)
    phan_loai: Mapped[str] = mapped_column(String(80), default="Công văn", nullable=False, index=True)
    ten_trich_yeu: Mapped[str] = mapped_column(Text, nullable=False)
    ncc_doi_tac: Mapped[str] = mapped_column(String(255), default="", nullable=False)
    so_luong: Mapped[int] = mapped_column(Integer, default=1, nullable=False)
    thoi_han_luu: Mapped[str] = mapped_column(String(50), default="5 năm", nullable=False, index=True)
    ngay_bat_dau: Mapped[date | None] = mapped_column(Date, nullable=True, index=True)
    so_to: Mapped[int] = mapped_column(Integer, default=1, nullable=False)
    hop_so: Mapped[str] = mapped_column(String(100), nullable=False, index=True)
    vi_tri_luu: Mapped[str] = mapped_column(String(150), default="", nullable=False)
    ban_mem: Mapped[str] = mapped_column(String(255), default="", nullable=False)
    ghi_chu: Mapped[str] = mapped_column(Text, default="", nullable=False)
    source_type: Mapped[str | None] = mapped_column(String(30), nullable=True)
    source_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    created_by: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=vn_now)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=vn_now, onupdate=vn_now
    )


class DocumentLoan(Base):
    """05_MUON_TRA - Sổ theo dõi mượn trả hồ sơ."""

    __tablename__ = "document_loans"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    archive_record_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("archive_records.id", ondelete="SET NULL"), nullable=True
    )
    ma_vb: Mapped[str] = mapped_column(String(120), nullable=False, index=True)
    ten_vb: Mapped[str] = mapped_column(Text, nullable=False)
    nguoi_muon: Mapped[str] = mapped_column(String(200), nullable=False)
    ngay_muon: Mapped[date] = mapped_column(Date, nullable=False, index=True)
    han_tra: Mapped[date] = mapped_column(Date, nullable=False, index=True)
    ngay_tra: Mapped[date | None] = mapped_column(Date, nullable=True, index=True)
    tinh_trang_muon: Mapped[str] = mapped_column(
        String(200), default="Bản gốc nguyên vẹn", nullable=False
    )
    tinh_trang_tra: Mapped[str] = mapped_column(String(200), default="", nullable=False)
    ky_nhan: Mapped[str] = mapped_column(String(150), default="", nullable=False)
    ghi_chu: Mapped[str] = mapped_column(Text, default="", nullable=False)
    created_by: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=vn_now)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=vn_now, onupdate=vn_now
    )


class SealRegister(Base):
    """07_SO_DANG_KY_DONG_DAU - Sổ đăng ký đóng dấu."""

    __tablename__ = "seal_registers"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    ma_vb: Mapped[str] = mapped_column(String(120), default="", nullable=False, index=True)
    ten_vb: Mapped[str] = mapped_column(String(255), nullable=False)
    trich_yeu: Mapped[str] = mapped_column(Text, nullable=False)
    loai_vb: Mapped[str] = mapped_column(String(80), default="Công văn", nullable=False)
    ngay_dong_dau: Mapped[date] = mapped_column(Date, nullable=False, index=True)
    loai_dau: Mapped[str] = mapped_column(String(60), default="Công ty", nullable=False, index=True)
    noi_luu_tru: Mapped[str] = mapped_column(
        String(80), default="Văn thư", nullable=False, index=True
    )
    nguoi_de_xuat: Mapped[str] = mapped_column(String(150), nullable=False)
    so_ban: Mapped[int] = mapped_column(Integer, default=2, nullable=False)
    hchc: Mapped[str] = mapped_column(String(120), default="Trâm Anh", nullable=False)
    ghi_chu: Mapped[str] = mapped_column(Text, default="", nullable=False)
    source_type: Mapped[str | None] = mapped_column(String(30), nullable=True)
    source_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    created_by: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=vn_now)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=vn_now, onupdate=vn_now
    )


class DocumentFile(Base):
    """Metadata for scan files stored in MinIO."""

    __tablename__ = "document_files"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    entity_type: Mapped[str] = mapped_column(String(30), nullable=False, index=True)
    entity_id: Mapped[int] = mapped_column(Integer, nullable=False, index=True)
    bucket: Mapped[str] = mapped_column(String(120), nullable=False)
    object_key: Mapped[str] = mapped_column(String(500), nullable=False, unique=True)
    original_filename: Mapped[str] = mapped_column(String(255), nullable=False)
    mime_type: Mapped[str] = mapped_column(
        String(150), default="application/octet-stream", nullable=False
    )
    size_bytes: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    sha256: Mapped[str] = mapped_column(String(64), default="", nullable=False)
    uploaded_by: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=vn_now)
