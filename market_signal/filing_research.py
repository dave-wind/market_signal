"""Issuer disclosures and bounded, versioned excerpts from explicitly selected documents."""
from datetime import date, datetime, timedelta, timezone
from hashlib import sha256
from html import unescape
from html.parser import HTMLParser
from io import BytesIO
import json
import re
from urllib.parse import urlsplit

import httpx
from pydantic import BaseModel, Field
from pypdf.errors import PyPdfError

from . import factor_research
from .public_finance import CN, NY, PREFIX, normalize_symbol, request, source_issue
from .resource_store import ResourceNotFound, committed_resource, read_resource
from .study import context_provider

SEC = 'https://www.sec.gov'
HKEX = 'https://www1.hkexnews.hk'
CNINFO = 'https://www.cninfo.com.cn'
ISSUER_HOSTS = {'www.sec.gov','www1.hkexnews.hk','www.hkexnews.hk','static.cninfo.com.cn'}
LIMIT = 12


class Document(BaseModel):
    id: str
    title: str
    url: str
    day: date
    published_at: datetime | None = None
    period: str | None = None
    form: str | None = None
    channel_id: str | None = None


class Index(BaseModel):
    publisher: str
    documents: list[Document] = Field(max_length=LIMIT)
    issuer: str = ''
    issue: str | None = None


def safe_link(url, hosts):
    parts = urlsplit(url)
    if parts.scheme != 'https' or parts.hostname not in hosts or parts.username or parts.password or parts.port not in (None,443):
        raise ValueError('unexpected_document_host')
    return url


def document(url, title, day, **extra):
    safe_link(url,ISSUER_HOSTS)
    clean = unescape(re.sub(r'<[^>]+>','',str(title))).strip()
    return Document(id=sha256(url.encode()).hexdigest()[:24],url=url,title=clean[:350],day=day,**extra)


def public_issuer_index(symbol):
    return context_provider().issuer_filings(symbol)


def sec_index(symbol):
    code = symbol.removesuffix('.US')
    supplied = []
    try:
        supplied = public_issuer_index(symbol)
    except (OSError,RuntimeError,ValueError):
        pass
    links, candidates = {}, []
    for row in supplied:
        urls = row.get('file_urls') or []
        if not urls:
            continue
        match = re.match(r'^https://www\.sec\.gov/Archives/edgar/data/(\d{1,10})/',urls[0])
        if match:
            candidates.append(int(match[1]))
            links[urls[0]] = row
    if not candidates:
        tickers = json.loads(request(SEC+'/files/company_tickers.json'))
        candidates = [int(r['cik_str']) for r in tickers.values() if r['ticker'].upper()==code.replace('.','-')]
    for cik in list(dict.fromkeys(candidates))[:3]:
        try:
            info = json.loads(request(f'https://data.sec.gov/submissions/CIK{cik:010d}.json'))
        except (httpx.HTTPError,ValueError):
            continue
        if int(info['cik']) != cik or code.replace('.','-') not in [t.upper().replace('.','-') for t in info.get('tickers',[])]:
            continue
        recent = info['filings']['recent']
        dates = recent['filingDate']
        today = datetime.now(NY).date()
        docs = []
        # Include financial statements and current reports before ownership forms in the limited index.
        indices = sorted(range(min(100,len(dates))),key=lambda i: recent['form'][i] not in
                         ('10-Q','10-K','8-K','6-K','20-F','40-F','10-Q/A','10-K/A','NT 10-Q','NT 10-K','13F-HR','13F-HR/A'))
        for i in indices:
            day = date.fromisoformat(dates[i])
            if day>today:
                continue
            accession = recent['accessionNumber'][i].replace('-','')
            name = recent['primaryDocument'][i]
            if not re.fullmatch(r'\d{18}',accession) or not re.fullmatch(r'[\w./-]+',name) or '..' in name:
                continue
            url = f'{SEC}/Archives/edgar/data/{cik}/{accession}/{name}'
            stamp = (recent.get('acceptanceDateTime') or [None]*len(dates))[i]
            accepted = datetime.fromisoformat(stamp) if stamp else None
            if accepted and (accepted.utcoffset() is None or accepted>datetime.now(timezone.utc)):
                continue
            docs.append(document(url,recent['primaryDocDescription'][i] or recent['form'][i],day,
                        published_at=accepted, form=recent['form'][i],period=recent['reportDate'][i] or None,
                        channel_id=links.get(url,{}).get('id')))
            if len(docs)==LIMIT:
                break
        return Index(publisher='SEC EDGAR',issuer=info['name'],documents=docs)
    docs = []
    for url,row in links.items():
        stamp = datetime.fromisoformat(row['publish_at'])
        if stamp.utcoffset() is not None and stamp<=datetime.now(timezone.utc):
            docs.append(document(url,row['title'],stamp.astimezone(NY).date(),published_at=stamp,channel_id=row['id']))
    return Index(publisher='公开公告目录 · SEC 原文',documents=docs[:LIMIT],issue='发行人提交目录未核实，显示已取得的原始公告链接。')


def hk_index(code):
    search = request(HKEX+'/search/prefix.do',params={'callback':'callback','lang':'ZH','type':'A','market':'SEHK','name':code}).decode()
    match = re.fullmatch(r'\s*callback\((.*)\);?\s*',search,re.S)
    rows = json.loads(match[1] if match else search)['stockInfo']
    stock = next((r for r in rows if str(r['code']) == code),None)
    if not stock:
        return Index(publisher='香港交易所披露易',documents=[])
    end = datetime.now(CN).date()
    args = {'market':'SEHK','stockId':stock['stockId'],'category':0,'documentType':-1,'lang':'ZH','rowRange':LIMIT,
            'fromDate':(end-timedelta(days=365)).strftime('%Y%m%d'),'toDate':end.strftime('%Y%m%d'),
            'sortDir':0,'sortByOptions':'DateTime','searchType':0,'t1code':-2,'t2Gcode':-2,'title':''}
    body = json.loads(request(HKEX+'/search/titleSearchServlet.do',params=args))['result']
    docs=[]
    for r in (json.loads(body) if isinstance(body,str) else body)[:LIMIT]:
        if not str(r.get('FILE_LINK','')).startswith('/') or not r.get('DATE_TIME'):
            continue
        stamp = datetime.strptime(r['DATE_TIME'].strip(),'%d/%m/%Y %H:%M').replace(tzinfo=CN)
        if stamp <= datetime.now(CN):
            docs.append(document(HKEX+r['FILE_LINK'],r['TITLE'],stamp.date(),published_at=stamp))
    return Index(publisher='香港交易所披露易',issuer=stock['name'],documents=docs)


def cn_index(code, market):
    head={'Referer':CNINFO+'/'}
    rows=json.loads(request(CNINFO+'/new/information/topSearch/query',data={'keyWord':code,'maxNum':10},headers=head))
    issuer=next((r for r in rows if r.get('code')==code and r.get('orgId')),None)
    if not issuer:
        return Index(publisher='巨潮资讯',documents=[])
    end=datetime.now(CN).date()
    params={'stock':code+','+issuer['orgId'],'column':{'SZ':'szse','SH':'sse','BJ':'bj'}[market],'plate':market.lower(),
            'tabName':'fulltext','pageSize':LIMIT,'pageNum':1,'seDate':f'{end-timedelta(days=365)}~{end}','isHLtitle':'false',
            'category':'','searchkey':'','secid':'','sortName':'','sortType':''}
    found=json.loads(request(CNINFO+'/new/hisAnnouncement/query',data=params,headers=head))
    docs=[]
    for r in (found.get('announcements') or [])[:LIMIT]:
        if str(r.get('secCode',''))!=code or not r.get('adjunctUrl'):
            continue
        day=datetime.fromtimestamp(int(r['announcementTime'])/1000,CN).date()
        if day<=end:
            docs.append(document('https://static.cninfo.com.cn/'+r['adjunctUrl'].lstrip('/'),r['announcementTitle'],day))
    return Index(publisher='巨潮资讯',issuer=issuer.get('zwjc',''),documents=docs)


def subject(text):
    manager=re.fullmatch(r'CIK[: ](\d{1,10})',text.strip().upper())
    if manager and int(manager[1])>0:
        return 'CIK:'+manager[1].zfill(10)
    return normalize_symbol(text)


def manager_index(cik):
    info=json.loads(request('https://data.sec.gov/submissions/CIK'+cik+'.json'))
    if int(info['cik']) != int(cik):
        raise ValueError('manager_mismatch')
    rows=info['filings']['recent']
    docs=[]
    for i,form in enumerate(rows['form']):
        if form not in ('13F-HR','13F-HR/A','13F-NT','13F-NT/A'):
            continue
        day=date.fromisoformat(rows['filingDate'][i])
        if day>datetime.now(NY).date():
            continue
        accession=rows['accessionNumber'][i]
        if not re.fullmatch(r'\d{10}-\d{2}-\d{6}',accession):
            continue
        url=f"{SEC}/Archives/edgar/data/{int(cik)}/{accession.replace('-','')}/{accession}-index.htm"
        docs.append(document(url,info['name']+' · '+form,day,period=rows['reportDate'][i] or None,form=form))
        if len(docs)==LIMIT:
            break
    return Index(publisher='SEC 13F 管理人披露目录',issuer=info['name'],documents=docs)


def index(symbol):
    symbol=subject(symbol)
    code,market=(symbol[4:],'CIK') if symbol.startswith('CIK:') else symbol.rsplit('.',1)
    def load():
        if market=='CIK':
            return manager_index(code).model_dump(mode='json')
        result=sec_index(symbol) if market=='US' else hk_index(code) if market=='HK' else cn_index(code,market)
        return result.model_dump(mode='json')
    key=PREFIX+'filings:'+symbol
    try:
        read_resource(key,load,Index,3600)
        revision,checked,result=committed_resource(key,Index)
    except (httpx.HTTPError,ValueError,TypeError,KeyError,IndexError,OSError,RuntimeError) as exc:
        try:
            revision,checked,result=committed_resource(key,Index)
        except ResourceNotFound:
            return {'publisher':{'US':'SEC EDGAR','HK':'香港交易所披露易','CIK':'SEC 13F'}.get(market,'巨潮资讯'),'documents':[],
                    'issue':source_issue(exc),'revision':None}
        result={**result,'issue':'保留上次目录 · '+source_issue(exc)}
    return {**result,'revision':revision,'checked_at':checked.isoformat()}


class Paragraphs(HTMLParser):
    def __init__(self):
        super().__init__()
        self.lines, self.words, self.hidden = [], [], 0

    def flush(self):
        text=' '.join(''.join(self.words).split())
        if text:
            self.lines.append(text)
        self.words=[]

    def handle_starttag(self,tag,attrs):
        if tag in ('script','style','noscript','ix:hidden','head'):
            self.hidden+=1
        if tag in ('p','div','tr','h1','h2','h3','h4','br','li'):
            self.flush()
        if tag in ('td','th'):
            self.words.append(' ')

    def handle_endtag(self,tag):
        if tag in ('script','style','noscript','ix:hidden','head'):
            self.hidden=max(0,self.hidden-1)
        if tag in ('p','div','tr','h1','h2','h3','h4','li'):
            self.flush()

    def handle_data(self,data):
        if not self.hidden:
            self.words.append(data)


class Extract(BaseModel):
    sha256: str
    unit: str
    parts: list[str]
    limited: bool
    method: str


def extract(raw):
    if raw.startswith(b'%PDF-'):
        from pypdf import PdfReader
        reader=PdfReader(BytesIO(raw))
        total=len(reader.pages)
        units=(reader.pages[i].extract_text() or '' for i in range(min(100,total)))
        unit,method='页','PDF'
    else:
        if re.search(rb'<title[^>]*>[^<]*(?:access denied|just a moment|request rate threshold exceeded|page not found)',raw[:16000],re.I):
            raise ValueError('document_access_page')
        parser=Paragraphs()
        parser.feed(raw.decode('utf-8-sig',errors='replace'))
        parser.flush()
        units=iter(parser.lines)
        total=len(parser.lines)
        unit,method='段','HTML'
    parts=[]
    remaining=240_000
    limited=False
    for raw_text in units:
        text=' '.join(raw_text.split())
        parts.append(text[:remaining])
        remaining-=len(text)
        if remaining<=0 or len(parts)>=1600:
            limited=True
            break
    if not any(parts):
        raise ValueError('document_has_no_text')
    return Extract(sha256=sha256(raw).hexdigest(),unit=unit,parts=parts,limited=limited or len(parts)<total,method=method)


def find_passages(pages, query):
    query=' '.join(query.split())
    found=[]
    for i,part in enumerate(pages['parts'],1):
        match=re.search(re.escape(query),part,re.I) if query else None
        if not part or (query and not match):
            continue
        start=max(0,match.start()-65) if match else 0
        found.append({'position':i,'text':part[start:start+200]})
        if len(found)>=4:
            break
    return found


def passages(*, identity, query='', symbol=None, revision=None, text_revision=None):
    if symbol:
        if revision is None:
            raise ValueError('需要原始公告目录版本')
        saved=committed_resource(PREFIX+'filings:'+subject(symbol),Index,revision)[2]
        item=next((r for r in saved['documents'] if r['id']==identity),None)
        hosts=ISSUER_HOSTS
    else:
        saved=committed_resource(factor_research.KEY,factor_research.ResearchCatalog,revision)[2]
        item=next((r for r in saved['sources'] if r['id']==identity),None)
        hosts={urlsplit(item['url']).hostname} if item else set()
    if not item:
        raise LookupError('该版本没有此文档')
    url=safe_link(item['url'],hosts)
    key=PREFIX+'text:'+sha256(url.encode()).hexdigest()
    def load():
        try:
            return extract(request(url,limit=12_000_000)).model_dump()
        except httpx.HTTPError:
            if not symbol or not item.get('channel_id') or urlsplit(url).hostname!='www.sec.gov':
                raise
            text = context_provider().filing_text(symbol,item['channel_id'])
            body, sep, origin = text.rstrip().rpartition('\nSource: ')
            if not sep or origin.strip()!=url:
                raise ValueError('filing_text_identity')
            raw=body.encode('utf-8')
            parsed=extract(raw)
            parsed.method='公告分发文本 · 已核对原文地址'
            return parsed.model_dump()
    try:
        if text_revision is None:
            read_resource(key,load,Extract,86400)
        rev,checked,parsed=committed_resource(key,Extract,text_revision)
        issue=None
    except (OSError,ValueError,RuntimeError,PyPdfError,httpx.HTTPError) as exc:
        if text_revision is not None:
            raise
        try:
            rev,checked,parsed=committed_resource(key,Extract)
        except ResourceNotFound:
            return {'url':url,'title':item['title'],'status':'unavailable','issue':source_issue(exc),'hits':[]}
        issue='保留上次原文 · '+source_issue(exc)
    return {'url':url,'title':item['title'],'status':'last_known' if issue else 'verified','issue':issue,
            'revision':rev,'sha256':parsed['sha256'],'checked_at':checked.isoformat(),'unit':parsed['unit'],
            'method':parsed['method'],'limited':parsed['limited'],'hits':find_passages(parsed,query)}


def policy_document(code, at):
    day=at.astimezone(NY).date()
    fed='https://www.federalreserve.gov'
    if code=='statement':
        url=f'{fed}/newsevents/pressreleases/monetary{day:%Y%m%d}a.htm'
        title,keyword='Federal Reserve issues FOMC statement','the target range'
    elif code=='press_conference':
        url=f'{fed}/mediacenter/files/FOMCpresconf{day:%Y%m%d}.pdf'
        title,keyword='press conference','monetary policy'
    else:
        raise ValueError('unknown_policy_document')
    def read():
        original=extract(request(url,limit=12_000_000))
        label=f'{day:%B} {day.day}, {day.year}'.lower()
        if code=='statement':
            identified=any(title.lower()==part.lower() and
                           any(label==line.lower() for line in original.parts[max(0,i-3):i+4])
                           for i,part in enumerate(original.parts))
        else:
            heading=original.parts[0].lower()
            identified=label in heading and title in heading and 'transcript' in heading
        if not identified:
            raise ValueError('policy_document_identity')
        if (code=='press_conference')!=(original.method=='PDF'):
            raise ValueError('policy_document_format')
        return original.model_dump()
    key=PREFIX+'text:'+sha256(url.encode()).hexdigest()
    read_resource(key,read,Extract,None)
    rev,seen,doc=committed_resource(key,Extract)
    matches=find_passages(doc,keyword) or find_passages(doc,title)
    return {'url':url,'revision':rev,'sha256':doc['sha256'],'seen_at':seen.isoformat(),
            'unit':doc['unit'],'passage':matches[0] if matches else None}
