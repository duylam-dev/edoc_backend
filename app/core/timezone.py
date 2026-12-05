from datetime import date, datetime, timedelta, timezone

VN_TZ = timezone(timedelta(hours=7), name="Asia/Ho_Chi_Minh")


def vn_now() -> datetime:
    """Return current datetime in Vietnam timezone (UTC+7)."""
    return datetime.now(VN_TZ)


def vn_today() -> date:
    """Return current calendar date in Vietnam timezone (UTC+7)."""
    return vn_now().date()


def ensure_vn_tz(dt: datetime | None) -> datetime | None:
    """Attach UTC+7 if datetime from MySQL is naive, or convert to UTC+7."""
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=VN_TZ)
    return dt.astimezone(VN_TZ)
