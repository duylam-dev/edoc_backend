import asyncio
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import JSONResponse
from sqlalchemy import inspect, text

from app.api import admin, auth, epayment, excel, files, registers
from app.core.backup_service import run_due_daily_backup
from app.core.config import get_settings
from app.core.database import Base, SessionLocal, engine, get_db
from app.core.ip_whitelist import (
    extract_client_ip,
    get_cached_ip_whitelist_state,
    invalidate_ip_whitelist_cache,
    is_ip_allowed,
    load_ip_whitelist_state,
    record_blocked_ip,
)
from app.core.minio_client import get_minio, sync_storage_from_db
from app.core.redis_client import get_redis
from app.core.seed import seed_initial_data


def _ensure_missing_columns() -> None:
    """Safely add newly introduced columns on pre-existing DB tables."""
    inspector = inspect(engine)
    tables = set(inspector.get_table_names())
    table_migrations = {
        "epayment_vouchers": [
            ("advance_voucher_id", "ALTER TABLE epayment_vouchers ADD COLUMN advance_voucher_id INTEGER NULL"),
            ("is_settled", "ALTER TABLE epayment_vouchers ADD COLUMN is_settled BOOLEAN NOT NULL DEFAULT 0"),
            ("settlement_json", "ALTER TABLE epayment_vouchers ADD COLUMN settlement_json JSON NULL"),
        ],
        "epayment_recurring_items": [
            ("cycle_months", "ALTER TABLE epayment_recurring_items ADD COLUMN cycle_months INTEGER NOT NULL DEFAULT 1"),
            ("start_month", "ALTER TABLE epayment_recurring_items ADD COLUMN start_month VARCHAR(7) NOT NULL DEFAULT ''"),
        ],
        "users": [
            ("must_change_password", "ALTER TABLE users ADD COLUMN must_change_password BOOLEAN NOT NULL DEFAULT 0"),
        ],
    }
    with engine.begin() as conn:
        for table_name, migrations in table_migrations.items():
            if table_name not in tables:
                continue
            cols = {c["name"] for c in inspector.get_columns(table_name)}
            for col_name, ddl in migrations:
                if col_name not in cols:
                    conn.execute(text(ddl))


async def _daily_backup_loop() -> None:
    def _tick() -> None:
        try:
            lock_acquired = bool(
                get_redis().client.set("backup:daily:lock", "1", nx=True, ex=300)
            )
            if not lock_acquired:
                return
        except Exception:
            pass

        db = SessionLocal()
        try:
            run_due_daily_backup(db, get_minio())
        except Exception:
            pass
        finally:
            db.close()

    await asyncio.sleep(10)
    while True:
        await asyncio.to_thread(_tick)
        await asyncio.sleep(60)


@asynccontextmanager
async def lifespan(_: FastAPI):
    # Ensure schema and initial seed exist on startup (safe & idempotent)
    Base.metadata.create_all(bind=engine)
    _ensure_missing_columns()
    db = SessionLocal()
    try:
        seed_initial_data(db)
        sync_storage_from_db(db)
        invalidate_ip_whitelist_cache()
    finally:
        db.close()

    try:
        get_minio().ensure_bucket()
    except Exception:
        # MinIO might not be reachable during unit tests or offline startup
        pass

    backup_task = asyncio.create_task(_daily_backup_loop())
    try:
        yield
    finally:
        backup_task.cancel()
        try:
            await backup_task
        except asyncio.CancelledError:
            pass


settings = get_settings()

app = FastAPI(
    title=settings.APP_NAME,
    version="1.0.0",
    lifespan=lifespan,
)


@app.middleware("http")
async def ip_whitelist_middleware(request: Request, call_next):
    if request.url.path == "/health":
        return await call_next(request)

    state = get_cached_ip_whitelist_state()
    if state is None:
        db_gen = app.dependency_overrides.get(get_db, get_db)()
        try:
            db = next(db_gen)
            state = load_ip_whitelist_state(db)
        finally:
            try:
                next(db_gen)
            except StopIteration:
                pass
            except Exception:
                pass

    if state.enabled:
        client_ip, via_cf = extract_client_ip(request)
        if not is_ip_allowed(client_ip, state, via_cloudflare=via_cf):
            orig_path = (
                request.headers.get("X-Original-URI")
                or request.headers.get("x-original-uri")
                or request.url.path
            )
            record_blocked_ip(
                client_ip,
                orig_path,
                request.method,
                request.headers.get("user-agent", ""),
            )
            return JSONResponse(
                status_code=403,
                content={
                    "detail": (
                        f"Truy cập bị từ chối: IP '{client_ip or 'unknown'}' chưa nằm trong "
                        "danh sách cho phép (IP Whitelist) của hệ thống."
                    ),
                    "client_ip": client_ip,
                },
            )

    return await call_next(request)


app.add_middleware(GZipMiddleware, minimum_size=500)

app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_origin_list,
    allow_origin_regex=settings.CORS_ORIGIN_REGEX or None,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
    max_age=86400,
)

prefix = settings.API_V1_PREFIX


@app.get(f"{prefix}/ip-check")
def check_ip_access(request: Request):
    client_ip, _ = extract_client_ip(request)
    return {"allowed": True, "ip": client_ip}
app.include_router(auth.router, prefix=prefix)
app.include_router(admin.router, prefix=prefix)
app.include_router(registers.router, prefix=prefix)
app.include_router(files.router, prefix=prefix)
app.include_router(excel.router, prefix=prefix)
app.include_router(epayment.router, prefix=prefix)


@app.get("/health")
def health_check():
    mysql_ok = False
    try:
        with engine.connect() as conn:
            conn.execute(text("SELECT 1"))
            mysql_ok = True
    except Exception:
        mysql_ok = False

    redis_ok = get_redis().ping()
    svc = get_minio()
    storage_ok = svc.health_check()

    return {
        "status": "ok" if (mysql_ok and redis_ok and storage_ok) else "degraded",
        "services": {
            "database": mysql_ok,
            "redis": redis_ok,
            "minio": svc.minio.health_check(),
            "gdrive": svc.gdrive.health_check() if svc.gdrive.is_configured else False,
            "storage": storage_ok,
            "storage_backend": svc.backend_name,
        },
    }
