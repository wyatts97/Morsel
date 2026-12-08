from datetime import date, datetime

from . import config

try:
    from zoneinfo import ZoneInfo

    _TZ = ZoneInfo(config.TIMEZONE) if config.TIMEZONE else None
except Exception:  # missing tzdata or bad name: fall back to server local time
    _TZ = None


def now() -> datetime:
    return datetime.now(_TZ) if _TZ else datetime.now()


def today() -> date:
    return now().date()


def default_meal(at: datetime | None = None) -> str:
    h = (at or now()).hour + (at or now()).minute / 60
    if 4 <= h < 10.5:
        return "breakfast"
    if 11 <= h < 15:
        return "lunch"
    if 17 <= h < 21.5:
        return "dinner"
    return "snack"
