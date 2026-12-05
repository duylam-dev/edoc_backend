from datetime import date
from pydantic import BaseModel, ConfigDict, Field

from app.schemas.documents import DocumentFileOut, VNDateTime


class EPaymentDueStatus(BaseModel):
    label: str
    level: str
    is_alert: bool = False


class EPaymentVendorAccountIn(BaseModel):
    id: int | None = None
    account: str = Field(..., min_length=1, max_length=120)
    bank: str = Field(default="", max_length=180)
    branch: str = Field(default="", max_length=180)
    note: str = Field(default="", max_length=300)
    is_default: bool = False


class EPaymentVendorAccountOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    vendor_id: int
    account: str
    bank: str
    branch: str
    note: str
    is_default: bool


class EPaymentVendorIn(BaseModel):
    name: str = Field(..., min_length=1, max_length=255)
    account: str = Field(default="", max_length=120)
    bank: str = Field(default="", max_length=180)
    branch: str = Field(default="", max_length=180)
    note: str = Field(default="", max_length=500)
    accounts: list[EPaymentVendorAccountIn] | None = None


class EPaymentVendorOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    name: str
    account: str
    bank: str
    branch: str
    note: str
    accounts: list[EPaymentVendorAccountOut] = Field(default_factory=list)
    created_at: VNDateTime | None = None


class EPaymentRecurringIn(BaseModel):
    name: str = Field(..., min_length=1, max_length=255)
    budget_code: str = Field(default="", max_length=50)
    vendor: str = Field(default="", max_length=255)
    due_day: int | None = Field(default=None, ge=1, le=31)
    cycle_months: int = Field(default=1, ge=0, le=36)
    start_month: str = Field(default="", max_length=7)
    default_amount: int = Field(default=0, ge=0)
    month_key: str | None = Field(default=None, pattern=r"^\d{4}-\d{2}$")


class EPaymentRecurringMonthlyPatch(BaseModel):
    done: bool | None = None
    amount: int | None = Field(default=None, ge=0)


class EPaymentRecurringRowOut(BaseModel):
    id: int
    name: str
    budget_code: str
    vendor: str
    due_day: int | None
    cycle_months: int = 1
    start_month: str = ""
    in_cycle: bool = True
    default_amount: int
    sort_order: int
    month_key: str
    log_id: int | None = None
    done: bool = False
    amount: int = 0
    due_status: EPaymentDueStatus
    scan_file: DocumentFileOut | None = None


class EPaymentRecurringListOut(BaseModel):
    month_key: str
    items: list[EPaymentRecurringRowOut]
    done_count: int
    total_count: int
    total_amount: int


class EPaymentVoucherLineItem(BaseModel):
    desc: str = ""
    unit: str = "Tháng"
    qty: float = 1
    price: int = 0
    total: int = 0
    invoice_no: str = ""
    budget_code: str = ""


class EPaymentApprovals(BaseModel):
    creator: str = ""
    manager: str = ""
    accountant: str = ""
    chief_acc: str = ""
    ceo: str = ""


class EPaymentVoucherIn(BaseModel):
    voucher_type: str = Field(default="ĐNTT", max_length=40)
    ma_ct: str = Field(default="", max_length=100)
    code: str = Field(default="", max_length=100)
    voucher_date: date
    period_month: str = Field(default="", max_length=7)
    department: str = Field(default="Phòng HCHC", max_length=150)
    unit_name: str = Field(default="MEDDENTAL", max_length=100)
    pay_method: str = Field(default="Chuyển khoản", max_length=40)

    vendor: str = Field(default="", max_length=255)
    bank_acc: str = Field(default="", max_length=120)
    cmnd: str = Field(default="", max_length=60)
    bank_name: str = Field(default="", max_length=180)
    bank_branch: str = Field(default="", max_length=180)
    attached_docs: str = Field(default="", max_length=500)

    description: str = Field(..., min_length=1)
    items: list[EPaymentVoucherLineItem] = Field(default_factory=list)
    advance_paid: int = Field(default=0, ge=0)
    recurring_item_id: int | None = None
    advance_voucher_id: int | None = None
    approvals: EPaymentApprovals = Field(default_factory=EPaymentApprovals)
    update_vendor_bank: bool = True


class EPaymentSettlementIn(BaseModel):
    voucher_date: date | None = None
    period_month: str = Field(default="", max_length=7)
    department: str = Field(default="", max_length=150)
    unit_name: str = Field(default="", max_length=100)
    pay_method: str = Field(default="Chuyển khoản", max_length=40)
    vendor: str | None = Field(default=None, max_length=255)
    bank_acc: str | None = Field(default=None, max_length=120)
    cmnd: str | None = Field(default=None, max_length=60)
    bank_name: str | None = Field(default=None, max_length=180)
    bank_branch: str | None = Field(default=None, max_length=180)
    attached_docs: str | None = Field(default=None, max_length=500)
    description: str = ""
    items: list[EPaymentVoucherLineItem] = Field(default_factory=list)
    advance_paid: int = Field(default=0, ge=0)
    approvals: EPaymentApprovals | None = None
    is_settled: bool = True


class EPaymentVoucherOut(BaseModel):
    id: int
    voucher_type: str
    ma_ct: str
    code: str
    voucher_date: date
    period_month: str
    department: str
    unit_name: str
    pay_method: str

    vendor: str
    bank_acc: str
    cmnd: str
    bank_name: str
    bank_branch: str
    attached_docs: str

    description: str
    items: list[EPaymentVoucherLineItem]
    amount: int
    advance_paid: int
    recurring_item_id: int | None
    advance_voucher_id: int | None = None
    advance_voucher_ref: str = ""
    advance_voucher_date: date | None = None
    is_settled: bool = False
    settlement_voucher_id: int | None = None
    settlement_voucher_ref: str = ""
    settlement_voucher_date: date | None = None
    settlement_data: dict | None = None
    status: str
    approvals: EPaymentApprovals
    scan_file: DocumentFileOut | None = None
    scan_files: list[DocumentFileOut] = Field(default_factory=list)
    settlement_scan_file: DocumentFileOut | None = None
    settlement_scan_files: list[DocumentFileOut] = Field(default_factory=list)
    created_at: VNDateTime | None = None


class EPaymentSummaryOut(BaseModel):
    month_key: str
    recurring_total: int
    recurring_done: int
    recurring_pending: int
    recurring_month_amount: int
    vouchers_total: int
    vouchers_pending: int
    vendors_total: int
