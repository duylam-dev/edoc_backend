from datetime import date
import hashlib
from urllib.parse import quote
import uuid

from fastapi import APIRouter, Depends, File, HTTPException, Request, UploadFile, status
from fastapi.responses import StreamingResponse
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.config import get_settings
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
    get_file_object,
    get_minio,
    upload_file_object,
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
from app.models.epayment import EPaymentMonthlyLog, EPaymentRecurringItem, EPaymentVoucher
from app.schemas.documents import DocumentFileOut
from app.services.business_rules import SECRET_LEVELS, sanitize_filename

router = APIRouter(prefix="/files", tags=["Files (MinIO)"])

ENTITY_MODELS = {
    "vb_den": IncomingDocument,
    "vb_di": OutgoingDocument,
    "vb_noi_bo": InternalDocument,
    "luu_tru": ArchiveRecord,
    "muon_tra": DocumentLoan,
    "muon_tra_borrower": DocumentLoan,
    "dong_dau": SealRegister,
    "user_signature": User,
    "epayment_recurring_log": EPaymentMonthlyLog,
    "epayment_voucher": EPaymentVoucher,
    "epayment_voucher_settlement": EPaymentVoucher,
}

EPAYMENT_FILE_TYPES = (
    "epayment_recurring_log",
    "epayment_voucher",
    "epayment_voucher_settlement",
)

ALLOWED_EXTENSIONS = {
    ".pdf",
    ".png",
    ".jpg",
    ".jpeg",
    ".webp",
    ".svg",
    ".doc",
    ".docx",
    ".xls",
    ".xlsx",
    ".p7s",
    ".sig",
    ".xml",
}


def _get_entity_or_404(db: Session, entity_type: str, entity_id: int):
    model = ENTITY_MODELS.get(entity_type)
    if not model:
        raise HTTPException(status_code=400, detail="Loại hồ sơ đính kèm không hợp lệ")
    record = db.get(model, entity_id)
    if not record:
        raise HTTPException(status_code=404, detail="Không tìm thấy bản ghi hồ sơ")
    return record


@router.post("/{entity_type}/{entity_id}", response_model=DocumentFileOut)
async def upload_scan_file(
    entity_type: str,
    entity_id: int,
    request: Request,
    append: bool = False,
    file: UploadFile = File(...),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
    minio_svc: MinioStorageService = Depends(get_minio),
    redis_svc: RedisService = Depends(get_redis),
):
    if entity_type == "user_signature":
        if entity_id != current_user.id and not user_has_permission(current_user, "users:manage"):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Bạn chỉ được tải chữ ký số cho tài khoản của chính mình",
            )
    elif entity_type in ("muon_tra", "muon_tra_borrower"):
        can_sign = user_has_permission(current_user, "muon_tra:sign") or (
            user_has_permission(current_user, "files:upload")
            and user_has_permission(current_user, "muon_tra:write")
        )
        if not can_sign:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Bạn không có quyền tải chữ ký lên phiếu Mượn - Trả",
            )
    elif entity_type in EPAYMENT_FILE_TYPES:
        if not user_has_permission(current_user, "files:upload") or not user_has_permission(
            current_user, "epayment:write"
        ):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Bạn không có quyền tải chứng từ ePayment lên MinIO",
            )
    else:
        if not user_has_permission(current_user, "files:upload") or not user_has_permission(
            current_user, f"{entity_type}:write"
        ):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=f"Bạn không có quyền sửa/tải file lên sổ {entity_type}",
            )

    record = _get_entity_or_404(db, entity_type, entity_id)
    muc_do = getattr(record, "muc_do", None)
    if muc_do in SECRET_LEVELS and not user_has_permission(current_user, "secret:read"):
        raise HTTPException(status_code=403, detail="Không có quyền thao tác với văn bản Mật")

    orig_name = file.filename or "scan.pdf"
    ext = "." + orig_name.rsplit(".", 1)[-1].lower() if "." in orig_name else ""
    if ext not in ALLOWED_EXTENSIONS:
        raise HTTPException(
            status_code=400,
            detail=f"Định dạng file không hỗ trợ ({ext}). Chỉ chấp nhận: {', '.join(sorted(ALLOWED_EXTENSIONS))}",
        )

    content = await file.read()
    settings = get_settings()
    max_bytes = settings.MAX_UPLOAD_SIZE_MB * 1024 * 1024
    if len(content) > max_bytes:
        raise HTTPException(
            status_code=413,
            detail=f"Dung lượng file vượt quá giới hạn {settings.MAX_UPLOAD_SIZE_MB} MB",
        )

    safe_name = sanitize_filename(orig_name)
    object_key = f"{vn_today().year}/{entity_type}/{entity_id}/{uuid.uuid4().hex}_{safe_name}"
    sha256 = hashlib.sha256(content).hexdigest()
    mime_type = file.content_type or "application/octet-stream"

    try:
        stored_key = upload_file_object(minio_svc, object_key, content, content_type=mime_type)
    except Exception as exc:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail=f"Không thể lưu file lên kho lưu trữ: {exc}",
        )

    # Unless append=True, remove previous file(s) so 1 record has 1 active scan file
    if not append:
        old_files = db.scalars(
            select(DocumentFile).where(
                DocumentFile.entity_type == entity_type, DocumentFile.entity_id == entity_id
            )
        ).all()
        for old in old_files:
            delete_file_object(minio_svc, old)
            db.delete(old)

    doc_file = DocumentFile(
        entity_type=entity_type,
        entity_id=entity_id,
        bucket=minio_svc.bucket,
        object_key=stored_key,
        original_filename=orig_name[:255],
        mime_type=mime_type[:150],
        size_bytes=len(content),
        sha256=sha256,
        uploaded_by=current_user.id,
    )
    db.add(doc_file)

    if entity_type == "luu_tru":
        record.ban_mem = orig_name[:255]
    elif entity_type in ("muon_tra", "muon_tra_borrower"):
        if entity_type == "muon_tra" and not record.ky_nhan:
            record.ky_nhan = current_user.full_name[:150]
    elif entity_type not in ("user_signature", "dong_dau", *EPAYMENT_FILE_TYPES):
        record.file_mem = orig_name[:255]

    if entity_type == "epayment_voucher" and record.recurring_item_id:
        month_key = record.voucher_date.strftime("%Y-%m")
        log = db.scalar(
            select(EPaymentMonthlyLog).where(
                EPaymentMonthlyLog.recurring_item_id == record.recurring_item_id,
                EPaymentMonthlyLog.month_key == month_key,
            )
        )
        if not log:
            rec_item = db.get(EPaymentRecurringItem, record.recurring_item_id)
            log = EPaymentMonthlyLog(
                recurring_item_id=record.recurring_item_id,
                month_key=month_key,
                done=False,
                amount=int(record.amount or (rec_item.default_amount if rec_item else 0) or 0),
            )
            db.add(log)
            db.flush()
        has_log_scan = db.scalar(
            select(DocumentFile.id).where(
                DocumentFile.entity_type == "epayment_recurring_log",
                DocumentFile.entity_id == log.id,
            )
        )
        if not has_log_scan:
            log_obj_key = (
                f"{vn_today().year}/epayment_recurring_log/{log.id}/{uuid.uuid4().hex}_{safe_name}"
            )
            try:
                stored_log_key = copy_file_object(minio_svc, doc_file, log_obj_key)
                db.add(
                    DocumentFile(
                        entity_type="epayment_recurring_log",
                        entity_id=log.id,
                        bucket=minio_svc.bucket,
                        object_key=stored_log_key,
                        original_filename=orig_name[:255],
                        mime_type=mime_type[:150],
                        size_bytes=len(content),
                        sha256=sha256,
                        uploaded_by=current_user.id,
                    )
                )
            except Exception:
                pass

    db.flush()
    write_audit_log(
        db,
        current_user,
        "FILE_UPLOAD",
        entity_type,
        entity_id,
        {"filename": orig_name, "object_key": stored_key, "size": len(content)},
        get_client_ip(request),
    )
    db.commit()
    db.refresh(doc_file)
    redis_svc.delete_pattern("overview:summary:*")
    return DocumentFileOut.model_validate(doc_file)


@router.get("/me/signature", response_model=DocumentFileOut | None)
def get_my_signature(
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    doc_file = db.scalar(
        select(DocumentFile)
        .where(
            DocumentFile.entity_type == "user_signature",
            DocumentFile.entity_id == current_user.id,
        )
        .order_by(DocumentFile.id.desc())
    )
    if not doc_file:
        return None
    return DocumentFileOut.model_validate(doc_file)


@router.get("/{file_id}/download")
def download_scan_file(
    file_id: int,
    request: Request,
    inline: bool = True,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permissions("files:download")),
    minio_svc: MinioStorageService = Depends(get_minio),
):
    doc_file = db.get(DocumentFile, file_id)
    if not doc_file:
        raise HTTPException(status_code=404, detail="Không tìm thấy file scan")

    record = _get_entity_or_404(db, doc_file.entity_type, doc_file.entity_id)
    if doc_file.entity_type in EPAYMENT_FILE_TYPES:
        if not user_has_permission(current_user, "epayment:read"):
            raise HTTPException(status_code=403, detail="Bạn không có quyền xem chứng từ ePayment")
    muc_do = getattr(record, "muc_do", None)
    if muc_do in SECRET_LEVELS and not user_has_permission(current_user, "secret:read"):
        raise HTTPException(
            status_code=403,
            detail="Bạn không có quyền xem hoặc tải văn bản Mật / Khẩn - Mật",
        )

    try:
        obj = get_file_object(minio_svc, doc_file)
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"Không thể đọc file từ kho lưu trữ: {exc}")

    if muc_do in SECRET_LEVELS:
        write_audit_log(
            db,
            current_user,
            "SECRET_FILE_ACCESS",
            doc_file.entity_type,
            doc_file.entity_id,
            {"file_id": file_id, "filename": doc_file.original_filename},
            get_client_ip(request),
        )
        db.commit()

    def iter_stream():
        try:
            for chunk in obj.stream(64 * 1024):
                yield chunk
        finally:
            obj.close()
            obj.release_conn()

    disposition = "inline" if inline else "attachment"
    encoded_name = quote(doc_file.original_filename)
    headers = {
        "Content-Disposition": f"{disposition}; filename*=UTF-8''{encoded_name}",
    }
    return StreamingResponse(
        iter_stream(),
        media_type=doc_file.mime_type or "application/octet-stream",
        headers=headers,
    )


@router.delete("/{file_id}")
def delete_scan_file(
    file_id: int,
    request: Request,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permissions("files:upload")),
    minio_svc: MinioStorageService = Depends(get_minio),
):
    doc_file = db.get(DocumentFile, file_id)
    if not doc_file:
        raise HTTPException(status_code=404, detail="Không tìm thấy file scan")

    required_write = (
        "epayment:write"
        if doc_file.entity_type in EPAYMENT_FILE_TYPES
        else f"{doc_file.entity_type}:write"
    )
    if not user_has_permission(current_user, required_write):
        raise HTTPException(status_code=403, detail="Bạn không có quyền xóa file đính kèm")

    delete_file_object(minio_svc, doc_file)
    if doc_file.entity_type == "epayment_voucher_settlement":
        remaining = db.scalar(
            select(DocumentFile.id).where(
                DocumentFile.entity_type == "epayment_voucher_settlement",
                DocumentFile.entity_id == doc_file.entity_id,
                DocumentFile.id != doc_file.id,
            )
        )
        if not remaining:
            voucher = db.get(EPaymentVoucher, doc_file.entity_id)
            if voucher and voucher.is_settled:
                voucher.is_settled = False
    write_audit_log(
        db,
        current_user,
        "FILE_DELETE",
        doc_file.entity_type,
        doc_file.entity_id,
        {"filename": doc_file.original_filename},
        get_client_ip(request),
    )
    db.delete(doc_file)
    db.commit()
    return {"message": "Đã xóa file scan khỏi MinIO"}
