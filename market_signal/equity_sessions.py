"""US equity observation sessions; official regular closes remain XNYS closes."""
from datetime import datetime,time,timedelta
from functools import lru_cache
from zoneinfo import ZoneInfo

NY=ZoneInfo('America/New_York')
MINUTE=timedelta(minutes=1)
EXTENDED_START=datetime(2026,12,6,21,tzinfo=NY)
VERSION='us-equity-sessions/1.0'


@lru_cache(maxsize=32768)
def session(opened):
    from .ratings import calendar
    local=opened.astimezone(NY);cal=calendar()
    # Historical ATS observations retain their old 20:00 boundary. The new
    # consolidated session resumes at 21:00, including Sunday before Monday.
    roll=time(21) if local.date()>=EXTENDED_START.date() else time(20)
    day=local.date()+timedelta(days=1) if local.time()>=roll else local.date()
    if not cal.is_session(day):return None
    if local.time()>=roll or local.time()<time(4):return day,'overnight'
    opening=cal.session_open(day).to_pydatetime();closing=cal.session_close(day).to_pydatetime()
    if opening<=local<closing:return day,'regular'
    if time(4)<=local.time() and local<opening:return day,'pre'
    if closing<=local<closing+timedelta(hours=4):return day,'post'
    return None


def session_at(opened):
    found=session(opened)
    return found[1] if found else None


def trading_day(opened):
    found=session(opened)
    return found[0] if found else None


def overnight_regime(opened):
    return 'exchange_23h' if opened>=EXTENDED_START else 'legacy_overnight'


def price_days(start,end):
    """Calendar-date archives needed for all completed closes in a minute window."""
    first=(start-MINUTE).astimezone(NY).date();last=(end-MINUTE).astimezone(NY).date()
    return [first+timedelta(days=i) for i in range((last-first).days+1)]
