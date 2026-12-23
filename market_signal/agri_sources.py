"""Bounded, public U.S. agriculture releases. Keep dates and native units separate."""
from datetime import date, datetime, timedelta
import csv
import html
import io
import re
from urllib.parse import urlencode

import httpx

from .market_context import NY

CPC = 'https://www.cpc.ncep.noaa.gov/products/predictions/610day/fxus06.html'
USDM = 'https://usdmdataservices.unl.edu/api/StateStatistics/GetDroughtSeverityStatisticsByAreaPercent'
CROP = 'https://esmis.nal.usda.gov/publication/crop-progress'
WASDE = 'https://www.usda.gov/about-usda/general-information/staff-offices/office-chief-economist/commodity-markets/wasde-report'
STATES = {
    'IA': ('IOWA', '19', '艾奥瓦'), 'IL': ('ILLINOIS', '17', '伊利诺伊'),
    'NE': ('NEBRASKA', '31', '内布拉斯加'), 'KS': ('KANSAS', '20', '堪萨斯'),
    'ND': ('N DAKOTA', '38', '北达科他'),
}
MONTHS = 'jan feb mar apr may jun jul aug sep oct nov dec'.split()
OUTLOOK_DATES = re.compile(
    r'OUTLOOK FOR\s+(?P<first_month>[A-Z]+)\s+(?P<first_day>\d{1,2})(?:,?\s+(?P<first_year>\d{4}))?'
    r'\s*-\s*(?:(?P<last_month>[A-Z]+)\s+)?(?P<last_day>\d{1,2}),?\s+(?P<last_year>\d{4})\b'
)


def month(name):
    return MONTHS.index(name[:3].lower())+1


def require(condition):
    if not condition:
        raise ValueError('unexpected agricultural source format or date')


def fetch(url):
    # URLs originate only in this module, including validated release paths. No user-supplied URL.
    with httpx.stream('GET', url, timeout=8, follow_redirects=False,
                      headers={'Accept':'text/csv' if url.startswith(USDM) else '*/*'}) as response:
        response.raise_for_status()
        data = bytearray()
        for chunk in response.iter_bytes(65536):
            require(len(data)+len(chunk) <= 1500000)
            data.extend(chunk)
    return bytes(data).decode('utf-8-sig', errors='replace')


def parse_outlook(raw, now):
    text = html.unescape(re.sub(r'<[^>]+>', ' ', raw)).upper()
    issued = re.search(r'(\d{1,2})(\d{2}) (AM|PM) (E[SD]T) [A-Z]{3} ([A-Z]+) (\d{1,2}) (\d{4})',text)
    require(issued)
    hour = int(issued[1])%12 + (12 if issued[3]=='PM' else 0)
    published = datetime(int(issued[7]),month(issued[5]),int(issued[6]),hour,int(issued[2]),tzinfo=NY)
    require(published.tzname()==issued[4] and published<=now)
    panels = {}
    for start, end in ((6,10),(8,14)):
        key = f'{start}-{end}'
        block = text.partition(key+' DAY OUTLOOK TABLE')[2].split('DAY OUTLOOK TABLE')[0][:1850]
        dates = OUTLOOK_DATES.search(block)
        require(dates)
        first, last = [published.date()+timedelta(days=n) for n in (start,end)]
        # CPC may omit the start year or the repeated month. Check each endpoint independently.
        require(date(int(dates['first_year'] or first.year), month(dates['first_month']),
                     int(dates['first_day'])) == first)
        require(date(int(dates['last_year']), month(dates['last_month'] or dates['first_month']),
                     int(dates['last_day'])) == last)
        states = {}
        for code,(label,_,_) in STATES.items():
            cells = re.findall(r'\b'+label+r'\s+([ABN])\s+([ABN])\b',block)
            if len(cells)==1:
                states[code] = dict(temperature=cells[0][0],precipitation=cells[0][1])
        require(states)
        panels[key] = dict(start=str(first),end=str(last),states=states)
    return dict(source_date=str(published.date()),issued_at=published.isoformat(),url=CPC,
                windows=panels,unit='A 偏高或偏多，N 接近常年，B 偏低或偏少。展望类别不表示灾情。')


def drought_query(code, today):
    fmt = '%m/%d/%Y'
    return USDM+'?'+urlencode(dict(aoi=STATES[code][1],startdate=(today-timedelta(days=22)).strftime(fmt),
                                    enddate=today.strftime(fmt),statisticsType=1))


def parse_drought(raw, code, today):
    rows = {}
    for item in csv.DictReader(io.StringIO(raw)):
        d = datetime.strptime(item['MapDate'],'%Y%m%d').date()
        require(item['StateAbbreviation']==code and item['StatisticFormatID']=='1' and d<=today)
        shares = [float(item['D'+str(i)]) for i in range(5)]
        require(all(0<=v<=100 for v in shares) and shares==sorted(shares,reverse=True))
        require(abs(float(item['None'])+shares[0]-100)<.1 and d not in rows)
        rows[d]=shares
    require(rows)
    d=max(rows)
    previous=rows.get(d-timedelta(days=7))
    return dict(map_date=str(d),d1=rows[d][1],d2=rows[d][2],d3=rows[d][3],
                d2_week_pp=round(rows[d][2]-previous[2],2) if previous else None)


def drought(now):
    today=now.astimezone(NY).date()
    states,missing={},[]
    for code in STATES:
        try:
            url=drought_query(code,today)
            states[code]=dict(**parse_drought(fetch(url),code,today),url=url)
        except SOURCE_ERRORS:
            missing.append(code)
    require(states)
    return dict(source_date=max(x['map_date'] for x in states.values()),states=states,missing=missing,
                unit='各州全境累计面积百分比，D2 及以上含 D3、D4。未按农田或产量加权。',
                url='https://droughtmonitor.unl.edu/DmData/DataTables.aspx')


def crop_link(page):
    match=re.search(r'href=["\'](?:https://esmis\.nal\.usda\.gov)?(/sites/default/release-files/\d+/prog\d{4}\.txt)["\']',page)
    require(match)
    return 'https://esmis.nal.usda.gov'+match[1]


def percentages(text, size):
    cells=text.split()
    require(len(cells)==size and all(re.fullmatch(r'-|\d{1,3}',v) for v in cells))
    values=[int(x) if x!='-' else 0 for x in cells]
    require(max(values)<=100)
    return values


def parse_crop(raw, url, now):
    release=re.search(r'Released\s+([A-Za-z]+) (\d{1,2}), (\d{4}), by the National Agricultural Statistics Service',raw)
    require(release)
    pub=date(int(release[3]),month(release[1]),int(release[2]))
    require(pub<=now.astimezone(NY).date())
    ended=bool(re.search(r'last weekly Crop Progress report\s+issued for the \d{4} season',raw,re.I))
    rows=[]
    tokens=r'(Corn|Soybeans?|Winter Wheat|Spring Wheat) (Condition|Planted|Emerged|Silking|Blooming|Setting Pods|Headed|Harvested) - Selected States'
    for title in re.finditer('^'+tokens,raw,re.M|re.I):
        block=raw[title.end():].split(' - Selected States')[0][:4300]
        summary=re.search(r'(?m)^(\d+) States\s*\.*:\s*([^\n]+)',block)
        if not summary:continue
        row=dict(crop=title[1].lower(),stage=title[2].lower(),states=int(summary[1]))
        if row['stage']=='condition':
            dt=re.search(r'Week Ending ([A-Za-z]+) (\d+), (\d{4})',block[:120])
            if not dt or not re.search(r'Good\s*:\s*Excellent',block):continue
            week=date(int(dt[3]),month(dt[1]),int(dt[2]))
            values=percentages(summary[2],5)
            require(sum(values)==100)
            old=re.search(r'(?m)^Previous week\s*\.*:\s*([^\n]+)',block)
            prior=percentages(old[1],5) if old else []
            row.update(good_excellent=sum(values[3:]),previous=sum(prior[3:]) if sum(prior)==100 else None)
        else:
            header=block[:800]
            cols=re.search(r'(?im)^\s*State\s*:\s*([A-Za-z]+\s+\d+,?)\s*:\s*([A-Za-z]+\s+\d+,?)\s*:\s*([A-Za-z]+)\s+(\d+),?\s*:\s*\d{4}-\d{4}\s+:\s*\d{4}\s*:\s*\d{4}\s*:\s*(\d{4})\s*:\s*Average',header)
            if not cols:continue
            week=date(int(cols[5]),month(cols[3]),int(cols[4]))
            _,prev,value,average=percentages(summary[2],4)
            row.update(progress=value,previous=prev,five_year_average=average)
        require(0<=(pub-week).days<=7)
        rows.append(dict(**row,week=str(week)))
    require(rows)
    return dict(source_date=str(pub),url=url,season_ended=ended,rows=rows,
                unit='USDA 所列州的进度或优良率，百分比。未列作物留空。')


def wasde_link(page, now):
    found=re.search(r'<h3[^>]*>([A-Za-z]+)\s+(\d{4}) WASDE Report[^<]*?</h3>',page,re.I)
    require(found)
    stamp=date(int(found[2]),month(found[1]),1)
    require(stamp<=now.astimezone(NY).date())
    released=re.search(r'(\d{1,2}):(\d{2})\s*(AM|PM)\s+ET,\s*([A-Za-z]+)\s+(\d{1,2})',found[0],re.I)
    if released:
        hour=int(released[1])%12+(12 if released[3].upper()=='PM' else 0)
        issue=datetime(stamp.year,month(released[4]),int(released[5]),hour,int(released[2]),tzinfo=NY)
        require(issue<=now and issue.month==stamp.month)
        stamp=issue.date()
    path=stamp.strftime('/oce/commodity/wasde/wasde%m%y.txt')
    require(path in page[found.end():found.end()+1800])
    return 'https://www.usda.gov'+path,stamp


def parse_wasde(raw, url, stamp):
    raw=raw.replace('\r\n','\n').replace('\r','\n')
    header=re.search(r'WASDE\s*-\s*(\d+)\s*-\s*\d+\s+([A-Za-z]+)\s+(\d{4})',raw)
    require(header and (month(header[2]),int(header[3]))==(stamp.month,stamp.year))
    rows={}
    for crop,title,marker in [
        ('corn','U.S. Feed Grain and Corn Supply and Use','CORN'),
        ('soybeans','U.S. Soybeans and Products Supply and Use (Domestic Measure)','SOYBEANS'),
        ('wheat','U.S. Wheat Supply and Use','')]:
        page=raw.partition(title)[2].split('WASDE -')[0]
        years=re.findall(r'(\d{4}/\d{2})',page[:340])
        if not years or not re.search(r'\b'+stamp.strftime('%b')+r'\.?\s*$',page[:380],re.M|re.I):
            continue
        data=re.split(r'(?m)^ *'+marker+r' *$',page,maxsplit=1)[-1] if marker else page
        if marker and data==page:continue
        data=data.split('Avg.FarmPrice')[0]
        if not re.search(r'(?m)^\s*Million Bushels\s*$',data):continue
        same=len(years)>=2 and years[-1]==years[-2]
        values={}
        for name,label in [('yield_bu_acre','Yield per Harvested Acre'),('production_mbu','Production'),
                           ('use_mbu','Use, Total'),('ending_mbu','Ending Stocks')]:
            line=re.search('(?m)^ *'+label+r'(?: +\d+/)? +([\d., ]+)$',data)
            if not line:continue
            nums=[float(x.replace(',','')) for x in line[1].split()]
            if len(nums)!=len(years) or min(nums)<0:continue
            values[name]=nums[-1]
            if same:values[name+'_change']=round(nums[-1]-nums[-2],4)
        if 'ending_mbu' not in values or not values.get('use_mbu'):continue
        rows[crop]=dict(marketing_year=years[-1],same_year_comparison=same,**values,
                        stocks_use_pct=round(100*values['ending_mbu']/values['use_mbu'],2))
    require(rows)
    return dict(source_date=str(stamp),report_month=stamp.strftime('%Y-%m'),edition=header[1],url=url,rows=rows,
                unit='美国。年月按报告月份，单产为蒲式耳/英亩，产量、用量、期末库存为百万蒲式耳。变化为同一市场年度两列预测之差。')


SOURCE_ERRORS=(ValueError,KeyError,TypeError,IndexError,httpx.HTTPError,OSError,csv.Error)


def collect(key,now):
    if key=='outlook':return parse_outlook(fetch(CPC),now)
    if key=='drought':return drought(now)
    if key=='crop':
        url=crop_link(fetch(CROP))
        return parse_crop(fetch(url),url,now)
    if key=='wasde':
        url,stamp=wasde_link(fetch(WASDE),now)
        return parse_wasde(fetch(url),url,stamp)
    raise ValueError('Unknown agriculture source')
