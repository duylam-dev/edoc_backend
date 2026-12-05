from datetime import date, datetime

from sqlalchemy import (
    JSON,
    BigInteger,
    Boolean,
    Date,
    DateTime,
    ForeignKey,
    Integer,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.core.database import Base
from app.core.timezone import vn_now


class EPaymentVendor(Base):
    """Danh bạ Nhà cung cấp & Tài khoản ngân hàng (ePayment)."""

    __tablename__ = "epayment_vendors"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    name: Mapped[str] = mapped_column(String(255), nullable=False, index=True)
    account: Mapped[str] = mapped_column(String(120), default="", nullable=False)
    bank: Mapped[str] = mapped_column(String(180), default="", nullable=False)
    branch: Mapped[str] = mapped_column(String(180), default="", nullable=False)
    note: Mapped[str] = mapped_column(String(500), default="", nullable=False)
    created_by: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=vn_now)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=vn_now, onupdate=vn_now
    )

    accounts: Mapped[list["EPaymentVendorAccount"]] = relationship(
        "EPaymentVendorAccount",
        back_populates="vendor",
        cascade="all, delete-orphan",
        order_by="desc(EPaymentVendorAccount.is_default), EPaymentVendorAccount.id",
    )


class EPaymentVendorAccount(Base):
    """Danh sách số tài khoản ngân hàng gắn với một Nhà cung cấp (1 mặc định + nhiều phụ)."""

    __tablename__ = "epayment_vendor_accounts"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    vendor_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("epayment_vendors.id", ondelete="CASCADE"), nullable=False, index=True
    )
    account: Mapped[str] = mapped_column(String(120), nullable=False)
    bank: Mapped[str] = mapped_column(String(180), default="", nullable=False)
    branch: Mapped[str] = mapped_column(String(180), default="", nullable=False)
    note: Mapped[str] = mapped_column(String(300), default="", nullable=False)
    is_default: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=vn_now)

    vendor: Mapped["EPaymentVendor"] = relationship("EPaymentVendor", back_populates="accounts")


class EPaymentRecurringItem(Base):
    """Đầu mục chi phí thanh toán định kỳ hàng tháng (12+ đầu mục)."""

    __tablename__ = "epayment_recurring_items"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    name: Mapped[str] = mapped_column(String(255), nullable=False, index=True)
    budget_code: Mapped[str] = mapped_column(String(50), default="", nullable=False)
    vendor: Mapped[str] = mapped_column(String(255), default="", nullable=False)
    due_day: Mapped[int | None] = mapped_column(Integer, nullable=True)
    cycle_months: Mapped[int] = mapped_column(Integer, default=1, nullable=False)
    start_month: Mapped[str] = mapped_column(String(7), default="", nullable=False)
    default_amount: Mapped[int] = mapped_column(BigInteger, default=0, nullable=False)
    sort_order: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    created_by: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=vn_now)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=vn_now, onupdate=vn_now
    )


class EPaymentMonthlyLog(Base):
    """Nhật ký thực hiện & số tiền theo từng kỳ tháng YYYY-MM của mỗi đầu mục."""

    __tablename__ = "epayment_monthly_logs"
    __table_args__ = (
        UniqueConstraint("recurring_item_id", "month_key", name="uq_epay_recurring_month"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    recurring_item_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("epayment_recurring_items.id", ondelete="CASCADE"), nullable=False, index=True
    )
    month_key: Mapped[str] = mapped_column(String(7), nullable=False, index=True)
    done: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    amount: Mapped[int] = mapped_column(BigInteger, default=0, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=vn_now, onupdate=vn_now
    )


class EPaymentVoucher(Base):
    """Phiếu Đề nghị thanh toán / Đề nghị tạm ứng / Thanh toán tạm ứng."""

    __tablename__ = "epayment_vouchers"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    voucher_type: Mapped[str] = mapped_column(String(40), default="ĐNTT", nullable=False, index=True)
    ma_ct: Mapped[str] = mapped_column(String(100), default="", nullable=False, index=True)
    code: Mapped[str] = mapped_column(String(100), default="", nullable=False, index=True)
    voucher_date: Mapped[date] = mapped_column(Date, nullable=False, index=True)
    period_month: Mapped[str] = mapped_column(String(7), default="", nullable=False)
    department: Mapped[str] = mapped_column(String(150), default="Phòng HCHC", nullable=False)
    unit_name: Mapped[str] = mapped_column(String(100), default="MEDDENTAL", nullable=False)
    pay_method: Mapped[str] = mapped_column(String(40), default="Chuyển khoản", nullable=False)

    vendor: Mapped[str] = mapped_column(String(255), default="", nullable=False, index=True)
    bank_acc: Mapped[str] = mapped_column(String(120), default="", nullable=False)
    cmnd: Mapped[str] = mapped_column(String(60), default="", nullable=False)
    bank_name: Mapped[str] = mapped_column(String(180), default="", nullable=False)
    bank_branch: Mapped[str] = mapped_column(String(180), default="", nullable=False)
    attached_docs: Mapped[str] = mapped_column(String(500), default="", nullable=False)

    description: Mapped[str] = mapped_column(Text, default="", nullable=False)
    items_json: Mapped[list] = mapped_column(JSON, default=list, nullable=False)
    amount: Mapped[int] = mapped_column(BigInteger, default=0, nullable=False)
    advance_paid: Mapped[int] = mapped_column(BigInteger, default=0, nullable=False)

    recurring_item_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("epayment_recurring_items.id", ondelete="SET NULL"), nullable=True
    )
    advance_voucher_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("epayment_vouchers.id", ondelete="SET NULL"), nullable=True, index=True
    )
    is_settled: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    settlement_json: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    status: Mapped[str] = mapped_column(String(40), default="Chờ duyệt", nullable=False, index=True)
    approvals_json: Mapped[dict] = mapped_column(JSON, default=dict, nullable=False)

    created_by: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=vn_now)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=vn_now, onupdate=vn_now
    )
