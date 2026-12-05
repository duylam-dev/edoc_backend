import base64
import calendar
from datetime import date
import hashlib
from io import BytesIO
import uuid

from fastapi import APIRouter, Body, Depends, File, HTTPException, Query, Request, UploadFile, status
from fastapi.responses import StreamingResponse
import openpyxl
from sqlalchemy import exists, func, or_, select, text
from sqlalchemy.orm import Session, selectinload

from app.core.database import get_db
from app.core.deps import get_client_ip, require_permissions, user_has_permission, write_audit_log
from app.core.minio_client import (
    MinioStorageService,
    delete_file_object,
    get_minio,
    upload_file_object,
)
from app.core.timezone import vn_today
from app.models.auth import User
from app.models.documents import DocumentFile
from app.models.epayment import (
    EPaymentMonthlyLog,
    EPaymentRecurringItem,
    EPaymentVendor,
    EPaymentVendorAccount,
    EPaymentVoucher,
)
from app.schemas.documents import DocumentFileOut, PaginatedResponse
from app.schemas.epayment import (
    EPaymentApprovals,
    EPaymentDueStatus,
    EPaymentRecurringIn,
    EPaymentRecurringListOut,
    EPaymentRecurringMonthlyPatch,
    EPaymentRecurringRowOut,
    EPaymentSettlementIn,
    EPaymentSummaryOut,
    EPaymentVendorAccountIn,
    EPaymentVendorAccountOut,
    EPaymentVendorIn,
    EPaymentVendorOut,
    EPaymentVoucherIn,
    EPaymentVoucherLineItem,
    EPaymentVoucherOut,
)
from app.services.business_rules import parse_flexible_date, sanitize_filename

router = APIRouter(prefix="/epayment", tags=["ePayment"])


def _current_month_key() -> str:
    today = vn_today()
    return f"{today.year:04d}-{today.month:02d}"


def _parse_ym_index(month_key: str) -> int | None:
    clean = (month_key or "").strip()
    if len(clean) != 7 or "-" not in clean:
        return None
    try:
        year_s, month_s = clean.split("-", 1)
        year, month = int(year_s), int(month_s)
        if not (1 <= month <= 12):
            return None
        return year * 12 + (month - 1)
    except ValueError:
        return None


def _item_cycle_months(item: EPaymentRecurringItem) -> int:
    raw = getattr(item, "cycle_months", 1)
    if raw is None:
        return 1
    return 0 if int(raw) == 0 else max(1, int(raw))


def _is_month_in_cycle(month_key: str, item: EPaymentRecurringItem) -> bool:
    cycle = _item_cycle_months(item)
    anchor_str = (getattr(item, "start_month", "") or "").strip()
    if not anchor_str and getattr(item, "created_at", None):
        anchor_str = item.created_at.strftime("%Y-%m")
    if cycle == 0:
        return not anchor_str or month_key == anchor_str
    if cycle <= 1:
        return True
    target_idx = _parse_ym_index(month_key)
    if target_idx is None:
        return True
    anchor_idx = _parse_ym_index(anchor_str)
    if anchor_idx is None:
        return True
    if target_idx < anchor_idx:
        return False
    return (target_idx - anchor_idx) % cycle == 0


def _calc_due_status(
    month_key: str,
    due_day: int | None,
    is_done: bool,
    in_cycle: bool = True,
    cycle_months: int = 1,
) -> EPaymentDueStatus:
    if is_done:
        return EPaymentDueStatus(label="Đã hoàn thành", level="success")
    if not in_cycle:
        label = (
            "Không lặp lại"
            if cycle_months == 0
            else f"Ngoài kỳ ({cycle_months} tháng/lần)"
        )
        return EPaymentDueStatus(
            label=label,
            level="neutral",
            is_alert=False,
        )
    if not due_day:
        return EPaymentDueStatus(label="Chưa đặt hạn", level="neutral")

    try:
        year_s, month_s = month_key.split("-")
        year, month = int(year_s), int(month_s)
        max_day = calendar.monthrange(year, month)[1]
        due_date = date(year, month, min(max(1, due_day), max_day))
    except Exception:
        return EPaymentDueStatus(label="Chưa đặt hạn", level="neutral")

    diff_days = (due_date - vn_today()).days
    if diff_days < 0:
        return EPaymentDueStatus(label=f"Quá hạn {abs(diff_days)} ngày", level="danger", is_alert=True)
    if diff_days == 0:
        return EPaymentDueStatus(label="Đến hạn hôm nay", level="warning", is_alert=True)
    if diff_days <= 5:
        return EPaymentDueStatus(label=f"Sắp đến hạn ({diff_days} ngày)", level="warning", is_alert=True)
    return EPaymentDueStatus(label="Chưa đến hạn", level="info")


def _load_files_list_map(
    db: Session, entity_type: str, entity_ids: list[int]
) -> dict[int, list[DocumentFile]]:
    if not entity_ids:
        return {}
    rows = db.scalars(
        select(DocumentFile)
        .where(
            DocumentFile.entity_type == entity_type,
            DocumentFile.entity_id.in_(entity_ids),
        )
        .order_by(DocumentFile.id.asc())
    ).all()
    grouped: dict[int, list[DocumentFile]] = {}
    for row in rows:
        grouped.setdefault(row.entity_id, []).append(row)
    return grouped


def _load_files_map(db: Session, entity_type: str, entity_ids: list[int]) -> dict[int, DocumentFile]:
    return {
        entity_id: files[-1]
        for entity_id, files in _load_files_list_map(db, entity_type, entity_ids).items()
        if files
    }


def _cleanup_entity_files(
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


def _get_or_create_monthly_log(
    db: Session, item: EPaymentRecurringItem, month_key: str
) -> EPaymentMonthlyLog:
    log = db.scalar(
        select(EPaymentMonthlyLog).where(
            EPaymentMonthlyLog.recurring_item_id == item.id,
            EPaymentMonthlyLog.month_key == month_key,
        )
    )
    if not log:
        log = EPaymentMonthlyLog(
            recurring_item_id=item.id,
            month_key=month_key,
            done=False,
            amount=int(item.default_amount or 0),
        )
        db.add(log)
        db.flush()
    return log


def _voucher_ref_label(v: EPaymentVoucher) -> str:
    return v.ma_ct.strip() or v.code.strip() or f"Phiếu #{v.id}"


def _load_voucher_links_map(
    db: Session, vouchers: list[EPaymentVoucher]
) -> tuple[dict[int, EPaymentVoucher], dict[int, EPaymentVoucher]]:
    adv_ids = {v.advance_voucher_id for v in vouchers if v.advance_voucher_id}
    adv_map: dict[int, EPaymentVoucher] = {}
    if adv_ids:
        adv_rows = db.scalars(
            select(EPaymentVoucher).where(EPaymentVoucher.id.in_(adv_ids))
        ).all()
        adv_map = {a.id: a for a in adv_rows}

    t_ids = [v.id for v in vouchers if v.voucher_type == "Tạm ứng"]
    settlement_map: dict[int, EPaymentVoucher] = {}
    if t_ids:
        settlement_rows = db.scalars(
            select(EPaymentVoucher)
            .where(EPaymentVoucher.advance_voucher_id.in_(t_ids))
            .order_by(EPaymentVoucher.id.desc())
        ).all()
        for s in settlement_rows:
            if s.advance_voucher_id and s.advance_voucher_id not in settlement_map:
                settlement_map[s.advance_voucher_id] = s
    return adv_map, settlement_map


def _serialize_voucher(
    v: EPaymentVoucher,
    scan_files: list[DocumentFile] | None,
    adv_voucher: EPaymentVoucher | None = None,
    settlement_voucher: EPaymentVoucher | None = None,
    settlement_scan_files: list[DocumentFile] | None = None,
) -> EPaymentVoucherOut:
    raw_items = v.items_json if isinstance(v.items_json, list) else []
    items = [
        EPaymentVoucherLineItem(
            desc=str(it.get("desc", "")),
            unit=str(it.get("unit", "Tháng")),
            qty=float(it.get("qty", 1) or 1),
            price=int(it.get("price", 0) or 0),
            total=int(it.get("total", 0) or 0),
            invoice_no=str(it.get("invoice_no", it.get("invoiceNo", ""))),
            budget_code=str(it.get("budget_code", it.get("budgetCode", ""))),
        )
        for it in raw_items
        if isinstance(it, dict)
    ]
    raw_app = v.approvals_json if isinstance(v.approvals_json, dict) else {}
    approvals = EPaymentApprovals(
        creator=str(raw_app.get("creator", "")),
        manager=str(raw_app.get("manager", "")),
        accountant=str(raw_app.get("accountant", "")),
        chief_acc=str(raw_app.get("chief_acc", raw_app.get("chiefAcc", ""))),
        ceo=str(raw_app.get("ceo", "")),
    )
    settlement_data = v.settlement_json if isinstance(v.settlement_json, dict) else None
    settlement_date = (
        settlement_voucher.voucher_date
        if settlement_voucher
        else (
            parse_flexible_date(str(settlement_data.get("voucher_date", "")))
            if settlement_data and settlement_data.get("voucher_date")
            else None
        )
    )
    scan_list = [DocumentFileOut.model_validate(f) for f in (scan_files or [])]
    settlement_list = [DocumentFileOut.model_validate(f) for f in (settlement_scan_files or [])]
    return EPaymentVoucherOut(
        id=v.id,
        voucher_type=v.voucher_type,
        ma_ct=v.ma_ct,
        code=v.code,
        voucher_date=v.voucher_date,
        period_month=v.period_month,
        department=v.department,
        unit_name=v.unit_name,
        pay_method=v.pay_method,
        vendor=v.vendor,
        bank_acc=v.bank_acc,
        cmnd=v.cmnd,
        bank_name=v.bank_name,
        bank_branch=v.bank_branch,
        attached_docs=v.attached_docs,
        description=v.description,
        items=items,
        amount=int(v.amount or 0),
        advance_paid=int(v.advance_paid or 0),
        recurring_item_id=v.recurring_item_id,
        advance_voucher_id=v.advance_voucher_id,
        advance_voucher_ref=_voucher_ref_label(adv_voucher) if adv_voucher else "",
        advance_voucher_date=adv_voucher.voucher_date if adv_voucher else None,
        is_settled=bool(v.is_settled or settlement_voucher is not None),
        settlement_voucher_id=settlement_voucher.id if settlement_voucher else None,
        settlement_voucher_ref=_voucher_ref_label(settlement_voucher)
        if settlement_voucher
        else "",
        settlement_voucher_date=settlement_date,
        settlement_data=settlement_data,
        status=v.status,
        approvals=approvals,
        scan_file=scan_list[-1] if scan_list else None,
        scan_files=scan_list,
        settlement_scan_file=settlement_list[-1] if settlement_list else None,
        settlement_scan_files=settlement_list,
        created_at=v.created_at,
    )


def _serialize_single_voucher(db: Session, voucher: EPaymentVoucher) -> EPaymentVoucherOut:
    scan_files = _load_files_list_map(db, "epayment_voucher", [voucher.id]).get(voucher.id, [])
    settlement_scan_files = _load_files_list_map(
        db, "epayment_voucher_settlement", [voucher.id]
    ).get(voucher.id, [])
    adv_map, settlement_map = _load_voucher_links_map(db, [voucher])
    return _serialize_voucher(
        voucher,
        scan_files,
        adv_map.get(voucher.advance_voucher_id) if voucher.advance_voucher_id else None,
        settlement_map.get(voucher.id),
        settlement_scan_files,
    )


def _excel_stream(wb: openpyxl.Workbook, filename: str) -> StreamingResponse:
    buf = BytesIO()
    wb.save(buf)
    buf.seek(0)
    return StreamingResponse(
        buf,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


# -----------------------------------------------------------------------------
# 1. Summary & Autocomplete
# -----------------------------------------------------------------------------
@router.get("/summary", response_model=EPaymentSummaryOut)
def get_epayment_summary(
    month: str | None = Query(default=None, pattern=r"^\d{4}-\d{2}$"),
    db: Session = Depends(get_db),
    _: User = Depends(require_permissions("epayment:read")),
):
    month_key = month or _current_month_key()
    items = db.scalars(select(EPaymentRecurringItem)).all()
    logs = db.scalars(
        select(EPaymentMonthlyLog).where(EPaymentMonthlyLog.month_key == month_key)
    ).all()
    log_map = {log.recurring_item_id: log for log in logs}

    done_count = 0
    due_items_count = 0
    total_amount = 0
    for item in items:
        in_cycle = _is_month_in_cycle(month_key, item)
        log = log_map.get(item.id)
        if in_cycle or (log and log.done):
            due_items_count += 1
        if log:
            if log.done:
                done_count += 1
            total_amount += int(log.amount or 0)
        elif in_cycle:
            total_amount += int(item.default_amount or 0)

    agg = db.execute(
        text(
            "SELECT "
            "(SELECT COUNT(*) FROM epayment_vouchers) AS vt, "
            "(SELECT COUNT(*) FROM epayment_vouchers WHERE status = 'Chờ duyệt') AS vp, "
            "(SELECT COUNT(*) FROM epayment_vendors) AS vd"
        )
    ).mappings().one()
    vouchers_total = int(agg["vt"] or 0)
    vouchers_pending = int(agg["vp"] or 0)
    vendors_total = int(agg["vd"] or 0)

    return EPaymentSummaryOut(
        month_key=month_key,
        recurring_total=due_items_count,
        recurring_done=done_count,
        recurring_pending=max(0, due_items_count - done_count),
        recurring_month_amount=total_amount,
        vouchers_total=vouchers_total,
        vouchers_pending=vouchers_pending,
        vendors_total=vendors_total,
    )


@router.get("/autocomplete")
def get_epayment_autocomplete(
    db: Session = Depends(get_db),
    _: User = Depends(require_permissions("epayment:read")),
):
    vouchers = db.scalars(
        select(EPaymentVoucher).order_by(EPaymentVoucher.id.desc()).limit(200)
    ).all()
    vendors = db.scalars(select(EPaymentVendor).order_by(EPaymentVendor.id.desc()).limit(200)).all()

    def _collect(vals: list[str], defaults: list[str] | None = None) -> list[str]:
        seen: set[str] = set()
        out: list[str] = []
        for val in (defaults or []) + vals:
            clean = (val or "").strip()
            if clean and clean.lower() not in seen:
                seen.add(clean.lower())
                out.append(clean)
        return out[:30]

    creators = []
    managers = []
    accountants = []
    chief_accountants = []
    ceos = []
    for v in vouchers:
        app = v.approvals_json if isinstance(v.approvals_json, dict) else {}
        creators.append(str(app.get("creator", "")))
        managers.append(str(app.get("manager", "")))
        accountants.append(str(app.get("accountant", "")))
        chief_accountants.append(str(app.get("chief_acc", app.get("chiefAcc", ""))))
        ceos.append(str(app.get("ceo", "")))

    return {
        "descriptions": _collect([v.description for v in vouchers]),
        "departments": _collect([v.department for v in vouchers], ["Phòng HCHC", "HCHC"]),
        "bank_accounts": _collect(
            [v.bank_acc for v in vouchers]
            + [ven.account for ven in vendors]
            + [acc.account for ven in vendors for acc in ven.accounts]
        ),
        "bank_names": _collect(
            [v.bank_name for v in vouchers]
            + [ven.bank for ven in vendors]
            + [acc.bank for ven in vendors for acc in ven.accounts]
        ),
        "bank_branches": _collect(
            [v.bank_branch for v in vouchers]
            + [ven.branch for ven in vendors]
            + [acc.branch for ven in vendors for acc in ven.accounts]
        ),
        "creators": _collect(creators, ["Nguyễn Ngọc Trâm Anh"]),
        "managers": _collect(managers, ["Nguyễn Văn Đại"]),
        "accountants": _collect(accountants, ["Nguyễn Thị Ngọc Anh"]),
        "chief_accountants": _collect(chief_accountants),
        "ceos": _collect(ceos, ["Trần Phương Bình"]),
    }


# -----------------------------------------------------------------------------
# 2. Recurring Items (Đầu mục định kỳ hàng tháng)
# -----------------------------------------------------------------------------
def _build_recurring_row(
    item: EPaymentRecurringItem,
    month_key: str,
    log: EPaymentMonthlyLog | None,
    scan_file: DocumentFile | None,
) -> EPaymentRecurringRowOut:
    cycle_months = _item_cycle_months(item)
    in_cycle = _is_month_in_cycle(month_key, item)
    is_done = bool(log.done) if log else False
    amount = (
        int(log.amount)
        if log
        else (int(item.default_amount or 0) if in_cycle else 0)
    )
    return EPaymentRecurringRowOut(
        id=item.id,
        name=item.name,
        budget_code=item.budget_code,
        vendor=item.vendor,
        due_day=item.due_day,
        cycle_months=cycle_months,
        start_month=getattr(item, "start_month", "") or "",
        in_cycle=in_cycle,
        default_amount=int(item.default_amount or 0),
        sort_order=item.sort_order,
        month_key=month_key,
        log_id=log.id if log else None,
        done=is_done,
        amount=amount,
        due_status=_calc_due_status(
            month_key, item.due_day, is_done, in_cycle=in_cycle, cycle_months=cycle_months
        ),
        scan_file=DocumentFileOut.model_validate(scan_file) if scan_file else None,
    )


@router.get("/recurring", response_model=EPaymentRecurringListOut)
def list_recurring_items(
    month: str | None = Query(default=None, pattern=r"^\d{4}-\d{2}$"),
    q: str | None = None,
    db: Session = Depends(get_db),
    _: User = Depends(require_permissions("epayment:read")),
):
    month_key = month or _current_month_key()
    stmt = select(EPaymentRecurringItem).order_by(
        EPaymentRecurringItem.sort_order.asc(), EPaymentRecurringItem.id.asc()
    )
    items = db.scalars(stmt).all()
    if q and q.strip():
        kw = q.strip().lower()
        items = [
            it
            for it in items
            if kw in it.name.lower()
            or kw in (it.budget_code or "").lower()
            or kw in (it.vendor or "").lower()
        ]

    logs = db.scalars(
        select(EPaymentMonthlyLog).where(EPaymentMonthlyLog.month_key == month_key)
    ).all()
    log_map = {log.recurring_item_id: log for log in logs}
    files_map = _load_files_map(
        db, "epayment_recurring_log", [log.id for log in logs]
    )

    out_items: list[EPaymentRecurringRowOut] = []
    done_count = 0
    total_amount = 0

    for it in items:
        log = log_map.get(it.id)
        scan_file = files_map.get(log.id) if log else None
        row = _build_recurring_row(it, month_key, log, scan_file)
        if row.done:
            done_count += 1
        total_amount += row.amount
        out_items.append(row)

    return EPaymentRecurringListOut(
        month_key=month_key,
        items=out_items,
        done_count=done_count,
        total_count=len(out_items),
        total_amount=total_amount,
    )


def _validate_recurring_vendor(db: Session, raw_vendor: str, allow_existing: str = "") -> str:
    vendor_name = raw_vendor.strip()
    if not vendor_name:
        return ""
    if allow_existing and vendor_name == allow_existing.strip():
        return vendor_name
    target_low = vendor_name.lower()
    matched = next(
        (
            v
            for v in db.scalars(select(EPaymentVendor)).all()
            if v.name.strip().lower() == target_low
        ),
        None,
    )
    if not matched:
        raise HTTPException(
            status_code=400,
            detail="Vui lòng chọn Nhà cung cấp thuộc Danh bạ Nhà cung cấp",
        )
    return matched.name


def _normalize_recurring_cycle(
    cycle_months: int | None, raw_start_month: str, fallback_month: str
) -> tuple[int, str]:
    if cycle_months is None:
        cycle = 1
    elif int(cycle_months) == 0:
        cycle = 0
    else:
        cycle = max(1, min(36, int(cycle_months)))
    clean_start = (raw_start_month or "").strip()
    if clean_start and _parse_ym_index(clean_start) is not None:
        return cycle, clean_start
    if cycle != 1:
        return cycle, fallback_month
    return 1, ""


@router.post("/recurring", response_model=EPaymentRecurringRowOut, status_code=201)
def create_recurring_item(
    payload: EPaymentRecurringIn,
    request: Request,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permissions("epayment:write")),
):
    vendor_name = _validate_recurring_vendor(db, payload.vendor)
    month_key = payload.month_key or _current_month_key()
    cycle_months, start_month = _normalize_recurring_cycle(
        payload.cycle_months, payload.start_month, month_key
    )
    max_order = db.scalar(select(func.max(EPaymentRecurringItem.sort_order))) or 0
    item = EPaymentRecurringItem(
        name=payload.name.strip(),
        budget_code=payload.budget_code.strip().upper(),
        vendor=vendor_name,
        due_day=payload.due_day,
        cycle_months=cycle_months,
        start_month=start_month,
        default_amount=payload.default_amount,
        sort_order=int(max_order) + 1,
        created_by=current_user.id,
    )
    db.add(item)
    db.flush()

    log = _get_or_create_monthly_log(db, item, month_key)
    log.amount = payload.default_amount if _is_month_in_cycle(month_key, item) else 0

    write_audit_log(
        db,
        current_user,
        "CREATE",
        "epayment_recurring",
        item.id,
        {"name": item.name, "budget_code": item.budget_code, "cycle_months": cycle_months},
        get_client_ip(request),
    )
    db.commit()
    db.refresh(item)
    db.refresh(log)

    return _build_recurring_row(item, month_key, log, None)


@router.put("/recurring/{item_id}", response_model=EPaymentRecurringRowOut)
def update_recurring_item(
    item_id: int,
    payload: EPaymentRecurringIn,
    request: Request,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permissions("epayment:write")),
):
    item = db.get(EPaymentRecurringItem, item_id)
    if not item:
        raise HTTPException(status_code=404, detail="Không tìm thấy đầu mục định kỳ")

    month_key = payload.month_key or _current_month_key()
    cycle_months, start_month = _normalize_recurring_cycle(
        payload.cycle_months, payload.start_month, month_key
    )

    item.name = payload.name.strip()
    item.budget_code = payload.budget_code.strip().upper()
    item.vendor = _validate_recurring_vendor(db, payload.vendor, allow_existing=item.vendor)
    item.due_day = payload.due_day
    item.cycle_months = cycle_months
    item.start_month = start_month
    item.default_amount = payload.default_amount

    log = _get_or_create_monthly_log(db, item, month_key)
    log.amount = payload.default_amount if _is_month_in_cycle(month_key, item) else 0

    write_audit_log(
        db,
        current_user,
        "UPDATE",
        "epayment_recurring",
        item.id,
        {"name": item.name, "budget_code": item.budget_code, "cycle_months": cycle_months},
        get_client_ip(request),
    )
    db.commit()
    db.refresh(item)
    db.refresh(log)

    scan_file = _load_files_map(db, "epayment_recurring_log", [log.id]).get(log.id)
    return _build_recurring_row(item, month_key, log, scan_file)


@router.patch("/recurring/{item_id}/monthly")
def patch_recurring_monthly(
    item_id: int,
    payload: EPaymentRecurringMonthlyPatch,
    request: Request,
    month: str | None = Query(default=None, pattern=r"^\d{4}-\d{2}$"),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permissions("epayment:write")),
):
    item = db.get(EPaymentRecurringItem, item_id)
    if not item:
        raise HTTPException(status_code=404, detail="Không tìm thấy đầu mục định kỳ")

    month_key = month or _current_month_key()
    log = _get_or_create_monthly_log(db, item, month_key)
    if payload.done is not None:
        log.done = payload.done
    if payload.amount is not None:
        log.amount = payload.amount

    write_audit_log(
        db,
        current_user,
        "UPDATE",
        "epayment_recurring_log",
        log.id,
        {"item_id": item.id, "month": month_key, "done": log.done, "amount": log.amount},
        get_client_ip(request),
    )
    db.commit()
    return {"log_id": log.id, "done": log.done, "amount": log.amount}


@router.post("/recurring/{item_id}/monthly/ensure")
def ensure_recurring_monthly_log(
    item_id: int,
    month: str | None = Query(default=None, pattern=r"^\d{4}-\d{2}$"),
    db: Session = Depends(get_db),
    _: User = Depends(require_permissions("epayment:write")),
):
    item = db.get(EPaymentRecurringItem, item_id)
    if not item:
        raise HTTPException(status_code=404, detail="Không tìm thấy đầu mục định kỳ")
    month_key = month or _current_month_key()
    log = _get_or_create_monthly_log(db, item, month_key)
    db.commit()
    return {"log_id": log.id}


@router.delete("/recurring/{item_id}")
def delete_recurring_item(
    item_id: int,
    request: Request,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permissions("epayment:delete")),
    minio_svc: MinioStorageService = Depends(get_minio),
):
    item = db.get(EPaymentRecurringItem, item_id)
    if not item:
        raise HTTPException(status_code=404, detail="Không tìm thấy đầu mục định kỳ")

    log_ids = db.scalars(
        select(EPaymentMonthlyLog.id).where(EPaymentMonthlyLog.recurring_item_id == item_id)
    ).all()
    for lid in log_ids:
        _cleanup_entity_files(db, minio_svc, "epayment_recurring_log", lid)

    write_audit_log(
        db,
        current_user,
        "DELETE",
        "epayment_recurring",
        item_id,
        {"name": item.name},
        get_client_ip(request),
    )
    db.delete(item)
    db.commit()
    return {"message": "Đã xóa đầu mục định kỳ"}


@router.get("/recurring/excel-template")
def download_recurring_excel_template(
    db: Session = Depends(get_db),
    _: User = Depends(require_permissions("epayment:read")),
):
    items = db.scalars(
        select(EPaymentRecurringItem).order_by(
            EPaymentRecurringItem.sort_order.asc(), EPaymentRecurringItem.id.asc()
        )
    ).all()
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "DinhKy_12DauMuc"
    ws.append(
        [
            "Danh mục chi phí",
            "Mã ngân sách",
            "Nhà cung cấp",
            "Ngày đến hạn (1-31)",
            "Số tiền dự kiến",
            "Chu kỳ (tháng)",
            "Tháng bắt đầu (YYYY-MM)",
        ]
    )
    for it in items:
        ws.append(
            [
                it.name,
                it.budget_code or "",
                it.vendor or "",
                it.due_day if it.due_day else "",
                int(it.default_amount) if it.default_amount else "",
                _item_cycle_months(it),
                getattr(it, "start_month", "") or "",
            ]
        )
    for col, w in zip(["A", "B", "C", "D", "E", "F", "G"], [24, 16, 35, 22, 20, 16, 22]):
        ws.column_dimensions[col].width = w
    return _excel_stream(wb, "Mau_Import_12_Dau_Muc_Dinh_Ky.xlsx")


@router.post("/recurring/import-excel")
async def import_recurring_excel(
    request: Request,
    month: str | None = Query(default=None, pattern=r"^\d{4}-\d{2}$"),
    file: UploadFile = File(...),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permissions("epayment:write")),
):
    raw = await file.read()
    try:
        wb = openpyxl.load_workbook(BytesIO(raw), data_only=True)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"Không thể đọc file Excel: {exc}")

    ws = wb.active
    rows_iter = ws.iter_rows(values_only=True)
    headers_row = next(rows_iter, None)
    if not headers_row:
        raise HTTPException(status_code=400, detail="File Excel không có dòng tiêu đề")

    headers = [str(h).strip() if h is not None else "" for h in headers_row]
    month_key = month or _current_month_key()
    updated = 0
    max_order = int(db.scalar(select(func.max(EPaymentRecurringItem.sort_order))) or 0)

    for row in rows_iter:
        if all(c is None or str(c).strip() == "" for c in row):
            continue
        rec = {headers[i]: (row[i] if i < len(row) else "") for i in range(len(headers)) if headers[i]}
        cat_name = str(
            rec.get("Danh mục chi phí") or rec.get("Danh mục") or rec.get("Tên đầu mục") or ""
        ).strip()
        if not cat_name:
            continue

        budget_code = str(
            rec.get("Mã ngân sách") or rec.get("Mã NS") or rec.get("Budget Code") or ""
        ).strip().upper()
        vendor = str(rec.get("Nhà cung cấp") or rec.get("Đơn vị") or "").strip()
        raw_due = rec.get("Ngày đến hạn (1-31)") or rec.get("Ngày đến hạn")
        try:
            due_day = int(float(raw_due)) if raw_due not in (None, "") else None
            if due_day is not None and not (1 <= due_day <= 31):
                due_day = None
        except (TypeError, ValueError):
            due_day = None
        raw_amt = rec.get("Số tiền dự kiến") or rec.get("Số tiền") or 0
        try:
            amount = max(0, int(float(raw_amt)))
        except (TypeError, ValueError):
            amount = 0
        raw_cycle = rec.get("Chu kỳ (tháng)") if rec.get("Chu kỳ (tháng)") not in (None, "") else rec.get("Chu kỳ")
        try:
            cycle_months = max(0, min(36, int(float(raw_cycle)))) if raw_cycle not in (None, "") else 1
        except (TypeError, ValueError):
            cycle_months = 1
        raw_start = str(rec.get("Tháng bắt đầu (YYYY-MM)") or rec.get("Tháng bắt đầu") or "").strip()
        cycle_months, start_month = _normalize_recurring_cycle(cycle_months, raw_start, month_key)

        existing = db.scalar(
            select(EPaymentRecurringItem).where(
                func.lower(EPaymentRecurringItem.name) == cat_name.lower()
            )
        )
        if existing:
            if budget_code:
                existing.budget_code = budget_code
            if vendor:
                existing.vendor = vendor
            if due_day is not None:
                existing.due_day = due_day
            if "Chu kỳ (tháng)" in rec or "Chu kỳ" in rec:
                existing.cycle_months = cycle_months
                existing.start_month = start_month
            if amount > 0:
                existing.default_amount = amount
            log = _get_or_create_monthly_log(db, existing, month_key)
            if amount > 0:
                log.amount = amount
        else:
            max_order += 1
            new_item = EPaymentRecurringItem(
                name=cat_name,
                budget_code=budget_code,
                vendor=vendor,
                due_day=due_day,
                cycle_months=cycle_months,
                start_month=start_month,
                default_amount=amount,
                sort_order=max_order,
                created_by=current_user.id,
            )
            db.add(new_item)
            db.flush()
            log = _get_or_create_monthly_log(db, new_item, month_key)
            log.amount = amount
        updated += 1

    write_audit_log(
        db,
        current_user,
        "EXCEL_IMPORT",
        "epayment_recurring",
        "",
        {"filename": file.filename, "count": updated},
        get_client_ip(request),
    )
    db.commit()
    return {"imported": updated}


# -----------------------------------------------------------------------------
# 3. Vendors & Multi Bank Accounts (Danh bạ Nhà cung cấp & nhiều STK)
# -----------------------------------------------------------------------------
def _ensure_vendor_accounts_synced(db: Session, vendor: EPaymentVendor) -> None:
    """Keep 1 default bank account per vendor and mirror it onto vendor.account/bank/branch."""
    if not vendor.accounts and (vendor.account.strip() or vendor.bank.strip()):
        acc = EPaymentVendorAccount(
            vendor_id=vendor.id,
            account=vendor.account.strip(),
            bank=vendor.bank.strip(),
            branch=vendor.branch.strip(),
            note="",
            is_default=True,
        )
        vendor.accounts.append(acc)
        db.flush()

    if not vendor.accounts:
        vendor.account = ""
        vendor.bank = ""
        vendor.branch = ""
        return

    default_acc = next((a for a in vendor.accounts if a.is_default), None) or vendor.accounts[0]
    for a in vendor.accounts:
        a.is_default = a is default_acc

    vendor.account = default_acc.account
    vendor.bank = default_acc.bank
    vendor.branch = default_acc.branch


def _replace_vendor_accounts(
    db: Session, vendor: EPaymentVendor, accounts_in: list[EPaymentVendorAccountIn]
) -> None:
    cleaned = [a for a in accounts_in if a.account.strip()]
    vendor.accounts.clear()
    db.flush()
    default_idx = next((idx for idx, a in enumerate(cleaned) if a.is_default), 0 if cleaned else -1)
    for idx, a in enumerate(cleaned):
        vendor.accounts.append(
            EPaymentVendorAccount(
                vendor_id=vendor.id,
                account=a.account.strip(),
                bank=a.bank.strip(),
                branch=a.branch.strip(),
                note=a.note.strip(),
                is_default=(idx == default_idx),
            )
        )
    db.flush()
    _ensure_vendor_accounts_synced(db, vendor)


def _add_or_update_vendor_account(
    db: Session,
    vendor: EPaymentVendor,
    account: str,
    bank: str,
    branch: str,
    note: str = "",
    make_default: bool = False,
) -> EPaymentVendorAccount | None:
    acc_num = account.strip()
    if not acc_num:
        return None
    _ensure_vendor_accounts_synced(db, vendor)

    existing = next((a for a in vendor.accounts if a.account.lower() == acc_num.lower()), None)
    if existing:
        if bank.strip():
            existing.bank = bank.strip()
        if branch.strip():
            existing.branch = branch.strip()
        if note.strip():
            existing.note = note.strip()
        if make_default:
            for a in vendor.accounts:
                a.is_default = a is existing
        target = existing
    else:
        should_default = make_default or len(vendor.accounts) == 0
        if should_default:
            for a in vendor.accounts:
                a.is_default = False
        target = EPaymentVendorAccount(
            vendor_id=vendor.id,
            account=acc_num,
            bank=bank.strip(),
            branch=branch.strip(),
            note=note.strip(),
            is_default=should_default,
        )
        vendor.accounts.append(target)
        db.flush()

    _ensure_vendor_accounts_synced(db, vendor)
    return target


def _serialize_vendor(db: Session, vendor: EPaymentVendor) -> EPaymentVendorOut:
    changed = not vendor.accounts and bool(vendor.account.strip() or vendor.bank.strip())
    _ensure_vendor_accounts_synced(db, vendor)
    if changed:
        db.commit()
    ordered = sorted(vendor.accounts, key=lambda a: (not a.is_default, a.id or 0))
    return EPaymentVendorOut(
        id=vendor.id,
        name=vendor.name,
        account=vendor.account,
        bank=vendor.bank,
        branch=vendor.branch,
        note=vendor.note,
        accounts=[EPaymentVendorAccountOut.model_validate(a) for a in ordered],
        created_at=vendor.created_at,
    )


@router.get("/vendors/all", response_model=list[EPaymentVendorOut])
def list_all_vendors(
    db: Session = Depends(get_db),
    _: User = Depends(require_permissions("epayment:read")),
):
    rows = db.scalars(
        select(EPaymentVendor)
        .options(selectinload(EPaymentVendor.accounts))
        .order_by(EPaymentVendor.id.desc())
    ).all()
    return [_serialize_vendor(db, r) for r in rows]


@router.get("/vendors", response_model=PaginatedResponse[EPaymentVendorOut])
def list_vendors(
    q: str | None = None,
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=25, ge=1, le=200),
    db: Session = Depends(get_db),
    _: User = Depends(require_permissions("epayment:read")),
):
    stmt = select(EPaymentVendor).order_by(EPaymentVendor.id.desc())
    if q and q.strip():
        like = f"%{q.strip()}%"
        stmt = stmt.where(
            or_(
                EPaymentVendor.name.ilike(like),
                EPaymentVendor.account.ilike(like),
                EPaymentVendor.bank.ilike(like),
                EPaymentVendor.branch.ilike(like),
                EPaymentVendor.note.ilike(like),
                exists(
                    select(EPaymentVendorAccount.id).where(
                        EPaymentVendorAccount.vendor_id == EPaymentVendor.id,
                        or_(
                            EPaymentVendorAccount.account.ilike(like),
                            EPaymentVendorAccount.bank.ilike(like),
                            EPaymentVendorAccount.branch.ilike(like),
                            EPaymentVendorAccount.note.ilike(like),
                        ),
                    )
                ),
            )
        )
    rows = db.scalars(
        stmt.options(selectinload(EPaymentVendor.accounts))
        .offset((page - 1) * page_size)
        .limit(page_size)
    ).all()
    if page == 1 and len(rows) < page_size:
        total = len(rows)
    else:
        total = int(db.scalar(select(func.count()).select_from(stmt.subquery())) or 0)
    return PaginatedResponse(
        items=[_serialize_vendor(db, r) for r in rows],
        total=total,
        page=page,
        page_size=page_size,
    )


@router.post("/vendors", response_model=EPaymentVendorOut, status_code=201)
def create_vendor(
    payload: EPaymentVendorIn,
    request: Request,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permissions("epayment:write")),
):
    vendor = EPaymentVendor(
        name=payload.name.strip(),
        account=payload.account.strip(),
        bank=payload.bank.strip(),
        branch=payload.branch.strip(),
        note=payload.note.strip(),
        created_by=current_user.id,
    )
    db.add(vendor)
    db.flush()
    if payload.accounts is not None:
        _replace_vendor_accounts(db, vendor, payload.accounts)
    else:
        _ensure_vendor_accounts_synced(db, vendor)

    write_audit_log(
        db,
        current_user,
        "CREATE",
        "epayment_vendor",
        vendor.id,
        {"name": vendor.name, "account": vendor.account, "accounts_count": len(vendor.accounts)},
        get_client_ip(request),
    )
    db.commit()
    db.refresh(vendor)
    return _serialize_vendor(db, vendor)


@router.put("/vendors/{vendor_id}", response_model=EPaymentVendorOut)
def update_vendor(
    vendor_id: int,
    payload: EPaymentVendorIn,
    request: Request,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permissions("epayment:write")),
):
    vendor = db.get(EPaymentVendor, vendor_id)
    if not vendor:
        raise HTTPException(status_code=404, detail="Không tìm thấy Nhà cung cấp")

    vendor.name = payload.name.strip()
    vendor.note = payload.note.strip()
    if payload.accounts is not None:
        _replace_vendor_accounts(db, vendor, payload.accounts)
    else:
        _ensure_vendor_accounts_synced(db, vendor)
        if payload.account.strip():
            default_acc = next((a for a in vendor.accounts if a.is_default), None)
            if default_acc:
                default_acc.account = payload.account.strip()
                default_acc.bank = payload.bank.strip()
                default_acc.branch = payload.branch.strip()
                _ensure_vendor_accounts_synced(db, vendor)
            else:
                _add_or_update_vendor_account(
                    db,
                    vendor,
                    payload.account,
                    payload.bank,
                    payload.branch,
                    make_default=True,
                )

    write_audit_log(
        db,
        current_user,
        "UPDATE",
        "epayment_vendor",
        vendor.id,
        {"name": vendor.name, "account": vendor.account, "accounts_count": len(vendor.accounts)},
        get_client_ip(request),
    )
    db.commit()
    db.refresh(vendor)
    return _serialize_vendor(db, vendor)


@router.post("/vendors/{vendor_id}/accounts", response_model=EPaymentVendorOut, status_code=201)
def add_vendor_account(
    vendor_id: int,
    payload: EPaymentVendorAccountIn,
    request: Request,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permissions("epayment:write")),
):
    vendor = db.get(EPaymentVendor, vendor_id)
    if not vendor:
        raise HTTPException(status_code=404, detail="Không tìm thấy Nhà cung cấp")

    _add_or_update_vendor_account(
        db,
        vendor,
        payload.account,
        payload.bank,
        payload.branch,
        note=payload.note,
        make_default=payload.is_default,
    )
    write_audit_log(
        db,
        current_user,
        "UPDATE",
        "epayment_vendor",
        vendor.id,
        {"added_account": payload.account.strip(), "is_default": payload.is_default},
        get_client_ip(request),
    )
    db.commit()
    db.refresh(vendor)
    return _serialize_vendor(db, vendor)


@router.post(
    "/vendors/{vendor_id}/accounts/{account_id}/set-default",
    response_model=EPaymentVendorOut,
)
def set_default_vendor_account(
    vendor_id: int,
    account_id: int,
    request: Request,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permissions("epayment:write")),
):
    vendor = db.get(EPaymentVendor, vendor_id)
    if not vendor:
        raise HTTPException(status_code=404, detail="Không tìm thấy Nhà cung cấp")
    target = next((a for a in vendor.accounts if a.id == account_id), None)
    if not target:
        raise HTTPException(status_code=404, detail="Không tìm thấy số tài khoản")

    for a in vendor.accounts:
        a.is_default = a.id == account_id
    _ensure_vendor_accounts_synced(db, vendor)

    write_audit_log(
        db,
        current_user,
        "UPDATE",
        "epayment_vendor",
        vendor.id,
        {"default_account": target.account},
        get_client_ip(request),
    )
    db.commit()
    db.refresh(vendor)
    return _serialize_vendor(db, vendor)


@router.delete("/vendors/{vendor_id}/accounts/{account_id}", response_model=EPaymentVendorOut)
def delete_vendor_account(
    vendor_id: int,
    account_id: int,
    request: Request,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permissions("epayment:write")),
):
    vendor = db.get(EPaymentVendor, vendor_id)
    if not vendor:
        raise HTTPException(status_code=404, detail="Không tìm thấy Nhà cung cấp")
    target = next((a for a in vendor.accounts if a.id == account_id), None)
    if not target:
        raise HTTPException(status_code=404, detail="Không tìm thấy số tài khoản")

    removed_acc = target.account
    vendor.accounts.remove(target)
    db.flush()
    _ensure_vendor_accounts_synced(db, vendor)

    write_audit_log(
        db,
        current_user,
        "UPDATE",
        "epayment_vendor",
        vendor.id,
        {"removed_account": removed_acc},
        get_client_ip(request),
    )
    db.commit()
    db.refresh(vendor)
    return _serialize_vendor(db, vendor)


@router.delete("/vendors/{vendor_id}")
def delete_vendor(
    vendor_id: int,
    request: Request,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permissions("epayment:delete")),
):
    vendor = db.get(EPaymentVendor, vendor_id)
    if not vendor:
        raise HTTPException(status_code=404, detail="Không tìm thấy Nhà cung cấp")
    write_audit_log(
        db,
        current_user,
        "DELETE",
        "epayment_vendor",
        vendor_id,
        {"name": vendor.name},
        get_client_ip(request),
    )
    db.delete(vendor)
    db.commit()
    return {"message": "Đã xóa Nhà cung cấp"}


@router.get("/vendors/excel-template")
def download_vendors_excel_template(
    _: User = Depends(require_permissions("epayment:read")),
):
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "DanhBa_NCC"
    ws.append(["Tên Nhà cung cấp", "Số tài khoản", "Ngân hàng & Chi nhánh", "Ghi chú / MST"])
    for col, w in zip(["A", "B", "C", "D"], [35, 22, 32, 25]):
        ws.column_dimensions[col].width = w
    return _excel_stream(wb, "Mau_Import_Nha_Cung_Cap.xlsx")


@router.post("/vendors/import-excel")
async def import_vendors_excel(
    request: Request,
    file: UploadFile = File(...),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permissions("epayment:write")),
):
    raw = await file.read()
    try:
        wb = openpyxl.load_workbook(BytesIO(raw), data_only=True)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"Không thể đọc file Excel: {exc}")

    ws = wb.active
    rows_iter = ws.iter_rows(values_only=True)
    headers_row = next(rows_iter, None)
    if not headers_row:
        raise HTTPException(status_code=400, detail="File Excel không có dòng tiêu đề")

    headers = [str(h).strip() if h is not None else "" for h in headers_row]
    count = 0
    for row in rows_iter:
        if all(c is None or str(c).strip() == "" for c in row):
            continue
        rec = {headers[i]: (row[i] if i < len(row) else "") for i in range(len(headers)) if headers[i]}
        name = str(
            rec.get("Tên Nhà cung cấp") or rec.get("Nhà cung cấp") or rec.get("Tên") or ""
        ).strip()
        if not name:
            continue
        account = str(rec.get("Số tài khoản") or rec.get("STK") or "").strip()
        bank = str(rec.get("Ngân hàng & Chi nhánh") or rec.get("Ngân hàng") or "").strip()
        branch = str(rec.get("Chi nhánh") or "").strip()
        note = str(rec.get("Ghi chú / MST") or rec.get("Ghi chú") or "").strip()

        existing = db.scalar(
            select(EPaymentVendor).where(func.lower(EPaymentVendor.name) == name.lower())
        )
        if existing:
            if note:
                existing.note = note
            if account:
                _add_or_update_vendor_account(db, existing, account, bank, branch)
        else:
            vendor = EPaymentVendor(
                name=name,
                account=account,
                bank=bank,
                branch=branch,
                note=note,
                created_by=current_user.id,
            )
            db.add(vendor)
            db.flush()
            _ensure_vendor_accounts_synced(db, vendor)
        count += 1

    write_audit_log(
        db,
        current_user,
        "EXCEL_IMPORT",
        "epayment_vendor",
        "",
        {"filename": file.filename, "count": count},
        get_client_ip(request),
    )
    db.commit()
    return {"imported": count}


# -----------------------------------------------------------------------------
# 4. Vouchers (Phiếu ĐNTT / Tạm ứng / Thanh toán tạm ứng)
# -----------------------------------------------------------------------------
def _normalize_line_items_list(
    raw_items: list[EPaymentVoucherLineItem], fallback_desc: str
) -> tuple[list[dict], int]:
    normalized: list[dict] = []
    grand_total = 0
    for row in raw_items:
        qty = float(row.qty or 1)
        price = int(row.price or 0)
        line_total = round(qty * price)
        grand_total += line_total
        normalized.append(
            {
                "desc": (row.desc or fallback_desc).strip(),
                "unit": (row.unit or "Tháng").strip(),
                "qty": qty,
                "price": price,
                "total": line_total,
                "invoice_no": (row.invoice_no or "").strip(),
                "budget_code": (row.budget_code or "").strip().upper(),
            }
        )
    return normalized, grand_total


def _normalize_voucher_items(payload: EPaymentVoucherIn) -> tuple[list[dict], int]:
    return _normalize_line_items_list(payload.items, payload.description)


def _upsert_vendor_from_voucher(
    db: Session, payload: EPaymentVoucherIn, user_id: int
) -> None:
    vendor_name = payload.vendor.strip()
    if not payload.update_vendor_bank or not vendor_name or payload.voucher_type == "ĐNTT tạm ứng":
        return
    existing = db.scalar(
        select(EPaymentVendor).where(func.lower(EPaymentVendor.name) == vendor_name.lower())
    )
    if existing:
        if payload.bank_acc.strip():
            _add_or_update_vendor_account(
                db,
                existing,
                payload.bank_acc,
                payload.bank_name,
                payload.bank_branch,
            )
    else:
        vendor = EPaymentVendor(
            name=vendor_name,
            account=payload.bank_acc.strip(),
            bank=payload.bank_name.strip(),
            branch=payload.bank_branch.strip(),
            note="",
            created_by=user_id,
        )
        db.add(vendor)
        db.flush()
        _ensure_vendor_accounts_synced(db, vendor)


@router.get("/vouchers", response_model=PaginatedResponse[EPaymentVoucherOut])
def list_vouchers(
    q: str | None = None,
    voucher_type: str | None = None,
    status_filter: str | None = None,
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=25, ge=1, le=200),
    db: Session = Depends(get_db),
    _: User = Depends(require_permissions("epayment:read")),
):
    stmt = select(EPaymentVoucher).order_by(EPaymentVoucher.id.desc())
    if q and q.strip():
        q_clean = q.strip()
        if q_clean.startswith("#") and q_clean[1:].isdigit():
            stmt = stmt.where(EPaymentVoucher.id == int(q_clean[1:]))
        else:
            like = f"%{q_clean}%"
            stmt = stmt.where(
                or_(
                    EPaymentVoucher.description.ilike(like),
                    EPaymentVoucher.vendor.ilike(like),
                    EPaymentVoucher.code.ilike(like),
                    EPaymentVoucher.ma_ct.ilike(like),
                    EPaymentVoucher.bank_acc.ilike(like),
                )
            )
    if voucher_type:
        stmt = stmt.where(EPaymentVoucher.voucher_type == voucher_type)
    if status_filter:
        stmt = stmt.where(EPaymentVoucher.status == status_filter)

    rows = db.scalars(stmt.offset((page - 1) * page_size).limit(page_size)).all()
    if page == 1 and len(rows) < page_size:
        total = len(rows)
    else:
        total = int(db.scalar(select(func.count()).select_from(stmt.subquery())) or 0)
    row_ids = [r.id for r in rows]
    files_map: dict[int, list[DocumentFile]] = {}
    settlement_files_map: dict[int, list[DocumentFile]] = {}
    if row_ids:
        all_v_files = db.scalars(
            select(DocumentFile)
            .where(
                DocumentFile.entity_type.in_(["epayment_voucher", "epayment_voucher_settlement"]),
                DocumentFile.entity_id.in_(row_ids),
            )
            .order_by(DocumentFile.id.asc())
        ).all()
        for f in all_v_files:
            target_map = (
                files_map if f.entity_type == "epayment_voucher" else settlement_files_map
            )
            target_map.setdefault(f.entity_id, []).append(f)
    adv_map, settlement_map = _load_voucher_links_map(db, rows)

    return PaginatedResponse(
        items=[
            _serialize_voucher(
                r,
                files_map.get(r.id, []),
                adv_map.get(r.advance_voucher_id) if r.advance_voucher_id else None,
                settlement_map.get(r.id),
                settlement_files_map.get(r.id, []),
            )
            for r in rows
        ],
        total=total,
        page=page,
        page_size=page_size,
    )


@router.post("/vouchers", response_model=EPaymentVoucherOut, status_code=201)
def create_voucher(
    payload: EPaymentVoucherIn,
    request: Request,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permissions("epayment:write")),
):
    items, amount = _normalize_voucher_items(payload)
    if amount <= 0:
        raise HTTPException(
            status_code=400, detail="Vui lòng nhập ít nhất 1 dòng có Thành tiền > 0"
        )

    period_month = payload.period_month.strip() or payload.voucher_date.strftime("%Y-%m")
    rec_item = (
        db.get(EPaymentRecurringItem, payload.recurring_item_id)
        if payload.recurring_item_id
        else None
    )
    adv_voucher = (
        db.get(EPaymentVoucher, payload.advance_voucher_id)
        if payload.advance_voucher_id
        else None
    )

    voucher = EPaymentVoucher(
        voucher_type=payload.voucher_type,
        ma_ct=payload.ma_ct.strip(),
        code=payload.code.strip(),
        voucher_date=payload.voucher_date,
        period_month=period_month,
        department=payload.department.strip() or "Phòng HCHC",
        unit_name=payload.unit_name.strip() or "MEDDENTAL",
        pay_method=payload.pay_method.strip() or "Chuyển khoản",
        vendor=payload.vendor.strip(),
        bank_acc=payload.bank_acc.strip(),
        cmnd=payload.cmnd.strip(),
        bank_name=payload.bank_name.strip(),
        bank_branch=payload.bank_branch.strip(),
        attached_docs=payload.attached_docs.strip(),
        description=payload.description.strip(),
        items_json=items,
        amount=amount,
        advance_paid=payload.advance_paid,
        recurring_item_id=rec_item.id if rec_item else None,
        advance_voucher_id=adv_voucher.id if adv_voucher else None,
        status="Chờ duyệt",
        approvals_json=payload.approvals.model_dump(),
        created_by=current_user.id,
    )
    db.add(voucher)
    db.flush()

    _upsert_vendor_from_voucher(db, payload, current_user.id)

    if rec_item:
        month_key = payload.voucher_date.strftime("%Y-%m")
        log = _get_or_create_monthly_log(db, rec_item, month_key)
        log.amount = amount

    write_audit_log(
        db,
        current_user,
        "CREATE",
        "epayment_voucher",
        voucher.id,
        {
            "voucher_type": voucher.voucher_type,
            "code": voucher.code or voucher.ma_ct,
            "amount": voucher.amount,
        },
        get_client_ip(request),
    )
    db.commit()
    db.refresh(voucher)
    return _serialize_single_voucher(db, voucher)


@router.put("/vouchers/{voucher_id}", response_model=EPaymentVoucherOut)
def update_voucher(
    voucher_id: int,
    payload: EPaymentVoucherIn,
    request: Request,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permissions("epayment:write")),
):
    voucher = db.get(EPaymentVoucher, voucher_id)
    if not voucher:
        raise HTTPException(status_code=404, detail="Không tìm thấy phiếu đề nghị")

    items, amount = _normalize_voucher_items(payload)
    if amount <= 0:
        raise HTTPException(
            status_code=400, detail="Vui lòng nhập ít nhất 1 dòng có Thành tiền > 0"
        )

    period_month = payload.period_month.strip() or payload.voucher_date.strftime("%Y-%m")
    rec_item = (
        db.get(EPaymentRecurringItem, payload.recurring_item_id)
        if payload.recurring_item_id
        else None
    )

    voucher.voucher_type = payload.voucher_type
    voucher.ma_ct = payload.ma_ct.strip()
    voucher.code = payload.code.strip()
    voucher.voucher_date = payload.voucher_date
    voucher.period_month = period_month
    voucher.department = payload.department.strip() or "Phòng HCHC"
    voucher.unit_name = payload.unit_name.strip() or "MEDDENTAL"
    voucher.pay_method = payload.pay_method.strip() or "Chuyển khoản"
    voucher.vendor = payload.vendor.strip()
    voucher.bank_acc = payload.bank_acc.strip()
    voucher.cmnd = payload.cmnd.strip()
    voucher.bank_name = payload.bank_name.strip()
    voucher.bank_branch = payload.bank_branch.strip()
    voucher.attached_docs = payload.attached_docs.strip()
    voucher.description = payload.description.strip()
    voucher.items_json = items
    voucher.amount = amount
    voucher.advance_paid = payload.advance_paid
    voucher.recurring_item_id = rec_item.id if rec_item else None
    if payload.advance_voucher_id is not None:
        adv_voucher = db.get(EPaymentVoucher, payload.advance_voucher_id)
        voucher.advance_voucher_id = adv_voucher.id if adv_voucher else None
    voucher.approvals_json = payload.approvals.model_dump()

    _upsert_vendor_from_voucher(db, payload, current_user.id)

    write_audit_log(
        db,
        current_user,
        "UPDATE",
        "epayment_voucher",
        voucher.id,
        {"code": voucher.code or voucher.ma_ct, "amount": voucher.amount},
        get_client_ip(request),
    )
    db.commit()
    db.refresh(voucher)
    return _serialize_single_voucher(db, voucher)


@router.put("/vouchers/{voucher_id}/settlement", response_model=EPaymentVoucherOut)
def save_advance_settlement(
    voucher_id: int,
    payload: EPaymentSettlementIn,
    request: Request,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permissions("epayment:write")),
):
    """Lưu thông tin & trạng thái hoàn ứng ngay trên phiếu Tạm ứng (không tạo record mới)."""
    voucher = db.get(EPaymentVoucher, voucher_id)
    if not voucher:
        raise HTTPException(status_code=404, detail="Không tìm thấy phiếu tạm ứng")

    if payload.is_settled:
        has_scan = db.scalar(
            select(DocumentFile.id).where(
                DocumentFile.entity_type == "epayment_voucher_settlement",
                DocumentFile.entity_id == voucher_id,
            )
        )
        if not has_scan:
            raise HTTPException(
                status_code=400,
                detail="Vui lòng tải file scan chứng từ hoàn ứng lên trước khi hoàn ứng",
            )

    desc = payload.description.strip() or voucher.description
    if payload.items:
        items, amount = _normalize_line_items_list(payload.items, desc)
    else:
        existing_items = voucher.items_json if isinstance(voucher.items_json, list) else []
        items = existing_items
        amount = int(voucher.amount or 0)

    existing_data = voucher.settlement_json if isinstance(voucher.settlement_json, dict) else {}
    v_date = payload.voucher_date or voucher.voucher_date
    p_month = payload.period_month.strip() or v_date.strftime("%Y-%m")
    approvals = (
        payload.approvals.model_dump()
        if payload.approvals is not None
        else (existing_data.get("approvals") or voucher.approvals_json or {})
    )

    voucher.settlement_json = {
        "voucher_date": v_date.isoformat(),
        "period_month": p_month,
        "department": payload.department.strip() or voucher.department or "Phòng HCHC",
        "unit_name": payload.unit_name.strip() or voucher.unit_name or "MEDDENTAL",
        "pay_method": payload.pay_method.strip() or voucher.pay_method or "Chuyển khoản",
        "vendor": (
            payload.vendor.strip()
            if payload.vendor is not None
            else str(existing_data.get("vendor") if existing_data.get("vendor") is not None else voucher.vendor or "")
        ),
        "bank_acc": (
            payload.bank_acc.strip()
            if payload.bank_acc is not None
            else str(existing_data.get("bank_acc") if existing_data.get("bank_acc") is not None else voucher.bank_acc or "")
        ),
        "cmnd": (
            payload.cmnd.strip()
            if payload.cmnd is not None
            else str(existing_data.get("cmnd") if existing_data.get("cmnd") is not None else voucher.cmnd or "")
        ),
        "bank_name": (
            payload.bank_name.strip()
            if payload.bank_name is not None
            else str(existing_data.get("bank_name") if existing_data.get("bank_name") is not None else voucher.bank_name or "")
        ),
        "bank_branch": (
            payload.bank_branch.strip()
            if payload.bank_branch is not None
            else str(existing_data.get("bank_branch") if existing_data.get("bank_branch") is not None else voucher.bank_branch or "")
        ),
        "attached_docs": (
            payload.attached_docs.strip()
            if payload.attached_docs is not None
            else str(
                existing_data.get("attached_docs")
                if existing_data.get("attached_docs") is not None
                else voucher.attached_docs or ""
            )
        ),
        "description": desc,
        "items": items,
        "amount": amount,
        "advance_paid": payload.advance_paid if payload.advance_paid > 0 else int(voucher.amount or 0),
        "approvals": approvals,
    }
    voucher.is_settled = payload.is_settled

    write_audit_log(
        db,
        current_user,
        "UPDATE_SETTLEMENT",
        "epayment_voucher",
        voucher.id,
        {"is_settled": voucher.is_settled, "settlement_amount": amount},
        get_client_ip(request),
    )
    db.commit()
    db.refresh(voucher)
    return _serialize_single_voucher(db, voucher)


@router.post("/vouchers/{voucher_id}/cycle-status", response_model=EPaymentVoucherOut)
def cycle_voucher_status(
    voucher_id: int,
    request: Request,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permissions("epayment:approve")),
):
    voucher = db.get(EPaymentVoucher, voucher_id)
    if not voucher:
        raise HTTPException(status_code=404, detail="Không tìm thấy phiếu đề nghị")

    order = ["Chờ duyệt", "Đã duyệt", "Đã chi"]
    cur_idx = order.index(voucher.status) if voucher.status in order else 0
    voucher.status = order[(cur_idx + 1) % len(order)]

    if voucher.status == "Đã chi" and voucher.recurring_item_id:
        rec_item = db.get(EPaymentRecurringItem, voucher.recurring_item_id)
        if rec_item:
            month_key = voucher.voucher_date.strftime("%Y-%m")
            log = _get_or_create_monthly_log(db, rec_item, month_key)
            log.done = True

    write_audit_log(
        db,
        current_user,
        "UPDATE",
        "epayment_voucher",
        voucher.id,
        {"status": voucher.status},
        get_client_ip(request),
    )
    db.commit()
    db.refresh(voucher)
    return _serialize_single_voucher(db, voucher)


@router.delete("/vouchers/{voucher_id}")
def delete_voucher(
    voucher_id: int,
    request: Request,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permissions("epayment:delete")),
    minio_svc: MinioStorageService = Depends(get_minio),
):
    voucher = db.get(EPaymentVoucher, voucher_id)
    if not voucher:
        raise HTTPException(status_code=404, detail="Không tìm thấy phiếu đề nghị")

    _cleanup_entity_files(db, minio_svc, "epayment_voucher", voucher_id)
    _cleanup_entity_files(db, minio_svc, "epayment_voucher_settlement", voucher_id)
    write_audit_log(
        db,
        current_user,
        "DELETE",
        "epayment_voucher",
        voucher_id,
        {"code": voucher.code or voucher.ma_ct, "amount": voucher.amount},
        get_client_ip(request),
    )
    db.delete(voucher)
    db.commit()
    return {"message": "Đã xóa phiếu đề nghị"}


@router.get("/vouchers/export-excel")
def export_vouchers_excel(
    db: Session = Depends(get_db),
    _: User = Depends(require_permissions("epayment:read")),
):
    vouchers = db.scalars(select(EPaymentVoucher).order_by(EPaymentVoucher.id.desc())).all()
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "DanhSach_Phieu_ePayment"
    ws.append(
        [
            "STT",
            "Mã CT",
            "Số phiếu",
            "Ngày lập",
            "Loại phiếu",
            "Nhà cung cấp / Thụ hưởng",
            "Số tài khoản",
            "Ngân hàng",
            "Nội dung thanh toán",
            "Số tiền (VNĐ)",
            "Trạng thái duyệt",
            "Người lập",
            "Quản lý khoa/phòng",
            "Kế toán thanh toán",
            "Kế toán trưởng",
            "Tổng giám đốc",
        ]
    )
    for idx, v in enumerate(vouchers, start=1):
        app = v.approvals_json if isinstance(v.approvals_json, dict) else {}
        ws.append(
            [
                idx,
                v.ma_ct,
                v.code,
                v.voucher_date.isoformat(),
                v.voucher_type,
                v.vendor,
                v.bank_acc,
                v.bank_name,
                v.description,
                int(v.amount or 0),
                v.status,
                app.get("creator", ""),
                app.get("manager", ""),
                app.get("accountant", ""),
                app.get("chief_acc", app.get("chiefAcc", "")),
                app.get("ceo", ""),
            ]
        )
    for col, w in zip(
        ["A", "B", "C", "D", "E", "F", "G", "H", "I", "J", "K"],
        [6, 16, 16, 12, 18, 28, 18, 22, 36, 16, 14],
    ):
        ws.column_dimensions[col].width = w
    return _excel_stream(wb, f"Danh_Sach_ePayment_{vn_today().isoformat()}.xlsx")


# -----------------------------------------------------------------------------
# 5. JSON Backup & Restore (tương thích file JSON từ ePayment standalone HTML)
# -----------------------------------------------------------------------------
@router.get("/backup-json")
def export_backup_json(
    db: Session = Depends(get_db),
    _: User = Depends(require_permissions("epayment:read")),
):
    items = db.scalars(
        select(EPaymentRecurringItem).order_by(
            EPaymentRecurringItem.sort_order.asc(), EPaymentRecurringItem.id.asc()
        )
    ).all()
    logs = db.scalars(select(EPaymentMonthlyLog)).all()
    vendors = db.scalars(select(EPaymentVendor).order_by(EPaymentVendor.id.asc())).all()
    vouchers = db.scalars(select(EPaymentVoucher).order_by(EPaymentVoucher.id.asc())).all()

    monthly_logs: dict[str, dict] = {}
    for lg in logs:
        monthly_logs.setdefault(lg.month_key, {})[f"rec_{lg.recurring_item_id}"] = {
            "done": lg.done,
            "amount": int(lg.amount or 0),
        }

    return {
        "recurringItems": [
            {
                "id": f"rec_{it.id}",
                "name": it.name,
                "budgetCode": it.budget_code,
                "vendor": it.vendor,
                "dueDay": it.due_day or "",
                "cycleMonths": _item_cycle_months(it),
                "startMonth": getattr(it, "start_month", "") or "",
                "defaultAmount": int(it.default_amount or 0),
            }
            for it in items
        ],
        "monthlyLogs": monthly_logs,
        "vendors": [
            {
                "name": v.name,
                "account": v.account,
                "bank": v.bank,
                "branch": v.branch,
                "note": v.note,
                "accounts": [
                    {
                        "account": a.account,
                        "bank": a.bank,
                        "branch": a.branch,
                        "note": a.note,
                        "is_default": a.is_default,
                    }
                    for a in v.accounts
                ],
            }
            for v in vendors
        ],
        "vouchers": [
            {
                "type": v.voucher_type,
                "maCT": v.ma_ct,
                "code": v.code,
                "date": v.voucher_date.isoformat(),
                "periodMonth": v.period_month,
                "department": v.department,
                "unitName": v.unit_name,
                "payMethod": v.pay_method,
                "vendor": v.vendor,
                "bankAcc": v.bank_acc,
                "cmnd": v.cmnd,
                "bankName": v.bank_name,
                "bankBranch": v.bank_branch,
                "attachedDocs": v.attached_docs,
                "desc": v.description,
                "items": v.items_json,
                "amount": int(v.amount or 0),
                "advancePaid": int(v.advance_paid or 0),
                "categoryId": f"rec_{v.recurring_item_id}" if v.recurring_item_id else "",
                "status": v.status,
                "approvals": v.approvals_json,
            }
            for v in vouchers
        ],
    }


def _store_base64_scan(
    db: Session,
    minio_svc: MinioStorageService,
    user: User,
    entity_type: str,
    entity_id: int,
    scan_name: str,
    scan_data: str,
) -> None:
    if not scan_data or not scan_data.startswith("data:") or "," not in scan_data:
        return
    try:
        header, b64_body = scan_data.split(",", 1)
        mime = header[5:].split(";", 1)[0] or "application/octet-stream"
        content = base64.b64decode(b64_body)
    except Exception:
        return

    orig_name = (scan_name or "scan.pdf")[:255]
    object_key = f"{vn_today().year}/{entity_type}/{entity_id}/{uuid.uuid4().hex}_{sanitize_filename(orig_name)}"
    try:
        stored_key = upload_file_object(minio_svc, object_key, content, content_type=mime)
    except Exception:
        return

    db.add(
        DocumentFile(
            entity_type=entity_type,
            entity_id=entity_id,
            bucket=minio_svc.bucket,
            object_key=stored_key,
            original_filename=orig_name,
            mime_type=mime[:150],
            size_bytes=len(content),
            sha256=hashlib.sha256(content).hexdigest(),
            uploaded_by=user.id,
        )
    )


@router.post("/restore-json")
def restore_backup_json(
    request: Request,
    payload: dict = Body(...),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permissions("epayment:write")),
    minio_svc: MinioStorageService = Depends(get_minio),
):
    rec_items_in = payload.get("recurringItems")
    if not isinstance(rec_items_in, list):
        raise HTTPException(status_code=400, detail="File JSON sao lưu không hợp lệ")

    legacy_id_map: dict[str, EPaymentRecurringItem] = {}
    max_order = int(db.scalar(select(func.max(EPaymentRecurringItem.sort_order))) or 0)
    imported_counts = {"recurring": 0, "vendors": 0, "vouchers": 0}

    for ven in payload.get("vendors") or []:
        if not isinstance(ven, dict):
            continue
        name = str(ven.get("name", "")).strip()
        if not name:
            continue
        existing_v = db.scalar(
            select(EPaymentVendor).where(func.lower(EPaymentVendor.name) == name.lower())
        )
        if not existing_v:
            existing_v = EPaymentVendor(
                name=name,
                account=str(ven.get("account", "")).strip(),
                bank=str(ven.get("bank", "")).strip(),
                branch=str(ven.get("branch", "")).strip(),
                note=str(ven.get("note", "")).strip(),
                created_by=current_user.id,
            )
            db.add(existing_v)
            db.flush()
        elif ven.get("note"):
            existing_v.note = str(ven.get("note", existing_v.note)).strip()

        raw_accs = ven.get("accounts")
        if isinstance(raw_accs, list) and raw_accs:
            for a in raw_accs:
                if isinstance(a, dict) and str(a.get("account", "")).strip():
                    _add_or_update_vendor_account(
                        db,
                        existing_v,
                        str(a.get("account", "")),
                        str(a.get("bank", "")),
                        str(a.get("branch", "")),
                        note=str(a.get("note", "")),
                        make_default=bool(a.get("is_default", False)),
                    )
        else:
            _add_or_update_vendor_account(
                db,
                existing_v,
                str(ven.get("account", "")),
                str(ven.get("bank", "")),
                str(ven.get("branch", "")),
            )
        imported_counts["vendors"] += 1

    for raw_it in rec_items_in:
        if not isinstance(raw_it, dict):
            continue
        name = str(raw_it.get("name", "")).strip()
        if not name:
            continue
        raw_due = raw_it.get("dueDay")
        try:
            due_day = int(raw_due) if raw_due not in (None, "") else None
            if due_day is not None and not (1 <= due_day <= 31):
                due_day = None
        except (TypeError, ValueError):
            due_day = None

        item = db.scalar(
            select(EPaymentRecurringItem).where(
                func.lower(EPaymentRecurringItem.name) == name.lower()
            )
        )
        cycle_months, start_month = _normalize_recurring_cycle(
            raw_it.get("cycleMonths"),
            str(raw_it.get("startMonth", "")),
            _current_month_key(),
        )
        if item:
            item.budget_code = str(raw_it.get("budgetCode", item.budget_code)).strip().upper()
            item.vendor = str(raw_it.get("vendor", item.vendor)).strip()
            if due_day is not None:
                item.due_day = due_day
            if "cycleMonths" in raw_it:
                item.cycle_months = cycle_months
                item.start_month = start_month
            item.default_amount = int(raw_it.get("defaultAmount") or item.default_amount or 0)
        else:
            max_order += 1
            item = EPaymentRecurringItem(
                name=name,
                budget_code=str(raw_it.get("budgetCode", "")).strip().upper(),
                vendor=str(raw_it.get("vendor", "")).strip(),
                due_day=due_day,
                cycle_months=cycle_months,
                start_month=start_month,
                default_amount=int(raw_it.get("defaultAmount") or 0),
                sort_order=max_order,
                created_by=current_user.id,
            )
            db.add(item)
            db.flush()
        legacy_key = str(raw_it.get("id", ""))
        if legacy_key:
            legacy_id_map[legacy_key] = item
        imported_counts["recurring"] += 1

    monthly_logs = payload.get("monthlyLogs") or {}
    if isinstance(monthly_logs, dict):
        for month_key, items_dict in monthly_logs.items():
            if not isinstance(items_dict, dict) or len(str(month_key)) != 7:
                continue
            for legacy_id, entry in items_dict.items():
                item = legacy_id_map.get(str(legacy_id))
                if not item or not isinstance(entry, dict):
                    continue
                log = _get_or_create_monthly_log(db, item, str(month_key))
                log.done = bool(entry.get("done", False))
                log.amount = int(entry.get("amount") or 0)
                if entry.get("scanData") and user_has_permission(current_user, "files:upload"):
                    _store_base64_scan(
                        db,
                        minio_svc,
                        current_user,
                        "epayment_recurring_log",
                        log.id,
                        str(entry.get("scanName", "scan.pdf")),
                        str(entry.get("scanData")),
                    )

    for raw_v in payload.get("vouchers") or []:
        if not isinstance(raw_v, dict):
            continue
        desc = str(raw_v.get("desc", "")).strip()
        if not desc:
            continue
        v_date = parse_flexible_date(raw_v.get("date")) or vn_today()
        cat_item = legacy_id_map.get(str(raw_v.get("categoryId", "")))
        items = raw_v.get("items") if isinstance(raw_v.get("items"), list) else []
        amount = int(raw_v.get("amount") or 0)
        approvals = raw_v.get("approvals") if isinstance(raw_v.get("approvals"), dict) else {}

        voucher = EPaymentVoucher(
            voucher_type=str(raw_v.get("type", "ĐNTT")),
            ma_ct=str(raw_v.get("maCT", "")),
            code=str(raw_v.get("code", "")),
            voucher_date=v_date,
            period_month=str(raw_v.get("periodMonth") or v_date.strftime("%Y-%m")),
            department=str(raw_v.get("department") or "Phòng HCHC"),
            unit_name=str(raw_v.get("unitName") or "MEDDENTAL"),
            pay_method=str(raw_v.get("payMethod") or "Chuyển khoản"),
            vendor=str(raw_v.get("vendor", "")),
            bank_acc=str(raw_v.get("bankAcc", "")),
            cmnd=str(raw_v.get("cmnd", "")),
            bank_name=str(raw_v.get("bankName", "")),
            bank_branch=str(raw_v.get("bankBranch", "")),
            attached_docs=str(raw_v.get("attachedDocs", "")),
            description=desc,
            items_json=items,
            amount=amount,
            advance_paid=int(raw_v.get("advancePaid") or 0),
            recurring_item_id=cat_item.id if cat_item else None,
            status=str(raw_v.get("status") or "Chờ duyệt"),
            approvals_json=approvals,
            created_by=current_user.id,
        )
        db.add(voucher)
        db.flush()
        if raw_v.get("scanData") and user_has_permission(current_user, "files:upload"):
            _store_base64_scan(
                db,
                minio_svc,
                current_user,
                "epayment_voucher",
                voucher.id,
                str(raw_v.get("scanName", "scan.pdf")),
                str(raw_v.get("scanData")),
            )
        imported_counts["vouchers"] += 1

    write_audit_log(
        db,
        current_user,
        "EPAYMENT_RESTORE_JSON",
        "epayment",
        "",
        imported_counts,
        get_client_ip(request),
    )
    db.commit()
    return {"message": "Đã khôi phục dữ liệu ePayment vào MySQL thành công!", **imported_counts}
