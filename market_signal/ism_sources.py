"""One canonical ISM series per metric, sourced only from Futu economic events."""
from datetime import date, datetime, timezone
from typing import Literal
from urllib.parse import parse_qs, urlsplit
from zoneinfo import ZoneInfo

import httpx
from pydantic import AwareDatetime, BaseModel

from .futu_quotes import FutuQuotes, QuoteError
from .resource_store import ResourceUnavailable, committed_resource, read_resource

# Verified against the actual Futu calendar event names and detail URLs on 2026-12-03.
CALENDAR_IDS = {'30771942':'129','30771978':'105','30771928':'130','30771968':'106',
                '30771916':'133','30772006':'109','30771940':'131','30771981':'107'}
SOURCE='Futu REST economic-calendar/list'
NY=ZoneInfo('America/New_York')
HK=ZoneInfo('Asia/Hong_Kong')


class CalendarCapture(BaseModel):
    source: Literal['Futu REST economic-calendar/list'] = 'Futu REST economic-calendar/list'
    fetched_at: AwareDatetime
    items: list[dict]
    pages: int
    total: int | None
    returned: int
    complete: Literal[True]


def capture_window(begin,end):
    key='ism-futu-calendar:v1:'+str(begin)+':'+str(end)
    def fetch():
        with httpx.Client(timeout=8) as client:
            raw=FutuQuotes(client).economic_calendar(begin,end)
        return CalendarCapture(fetched_at=datetime.now(timezone.utc),**raw).model_dump(mode='json')
    raw=read_resource(key,fetch,CalendarCapture,300)
    return CalendarCapture.model_validate(raw),committed_resource(key,CalendarCapture)[0]


def event_rows(capture,revision):
    from .macro_assessment import number
    result={code:{} for code in CALENDAR_IDS}
    reverse={value:key for key,value in CALENDAR_IDS.items()}
    for event in capture.items:
        url=urlsplit(event.get('detail_url') or '')
        code=reverse.get((parse_qs(url.query).get('indicatorId') or [''])[0])
        if not code or url.hostname!='news.futunn.com':continue
        if event.get('item_type')!='ECONOMIC_DATA' or event.get('country') not in ('US','United States','美国','美國'):continue
        if 'ISM' not in str(event.get('title','')).upper():continue
        try:stamp=datetime.fromtimestamp(float(event['timestamp']),timezone.utc)
        except (ValueError,TypeError,KeyError,OverflowError,OSError):continue
        published=stamp.astimezone(NY).date()
        # Futu events do not provide a reference month. Record the monthly convention explicitly.
        if published.day>10:continue
        year,month=divmod(published.year*12+published.month-2,12)
        period=date(year,month+1,1).isoformat()
        actual=number(event.get('actual'))
        if actual is not None and not 0<=actual<=100:continue
        row={'period':period,'release_at':stamp.isoformat(),'actual_value':actual,
            'forecast_value':event.get('consensus'),'previous_value':event.get('previous'),'unit':'Index number',
            'source':SOURCE,'source_record_id':event.get('article_id'),'source_url':event.get('detail_url'),
            'source_revision':revision,'period_basis':'ISM previous-month release convention; Futu calendar has no explicit period'}
        key=(period,row['release_at'])
        old=result[code].get(key)
        if old and old['actual_value']!=actual:raise QuoteError('富途同一 ISM 发布出现冲突，未合并')
        result[code][key]=row
    return {code:list(rows.values()) for code,rows in result.items()}


def series(specifications,now,previous=()):
    from .macro_assessment import released_rows
    specs={code:{'code':code,'name':name,'axis':axis,'source':SOURCE,'raw':{'data':[]},'error':None}
           for code,name,axis in specifications}
    for old in previous:
        if old.get('source')==SOURCE and old['code'] in specs:
            specs[old['code']]['raw']['data']=list(old['raw'].get('data',[]))
    today=now.astimezone(HK).date()
    months=[date(today.year,today.month,1)]
    for index,begin in enumerate(months):
        end=date(begin.year,begin.month,min(10,today.day)) if begin.month==today.month and begin.year==today.year else date(begin.year,begin.month,10)
        try:
            captured,revision=capture_window(begin,end)
            for code,rows in event_rows(captured,revision).items():
                if code not in specs:continue
                # Revisions of the same publication replace its current pointer, not add another metric.
                unique={(row['period'],row['release_at']):row for row in specs[code]['raw']['data']}
                unique.update({(row['period'],row['release_at']):row for row in rows})
                specs[code]['raw']['data']=sorted(unique.values(),key=lambda row:row['release_at'])
        except (QuoteError,ResourceUnavailable) as exc:
            for spec in specs.values():spec['error']=str(exc)
        if index==0 and any(not released_rows(spec['raw'],now) for spec in specs.values()):
            year,month=divmod(begin.year*12+begin.month-2,12)
            months.append(date(year,month+1,1))
    return list(specs.values())
