"""Read-only topic history, derived from completed briefings. No invented backfill."""
from collections import Counter
from datetime import datetime,timedelta,timezone
from . import sector_digest as digest,sector_news as news
from .resource_store import _read_payload,ResourceNotFound,committed_resource


def measures(reports,now,keys):
    periods={}
    for total in (1,7,30):
        by_topic={k:Counter() for k in keys}
        seen=set()
        count=0
        first=None
        for r in reports:
            if not now-timedelta(days=total)<=r.created_at<=now:continue
            if r.snapshot.period=='alert' and not r.analysis.urgent:continue
            # A human-requested refresh and a scheduled edition can carry the identical input.
            key=(r.snapshot.price_day,r.snapshot.session,tuple(sorted(i['id'] for i in r.snapshot.reports)),
                 r.snapshot.benchmark['SPY']['pct'],r.snapshot.benchmark['QQQ']['pct'],
                 r.snapshot.revisions.get('agriculture'))
            if key in seen:continue
            seen.add(key)
            count+=1
            first=min(first,r.created_at) if first else r.created_at
            for row in r.analysis.views:
                if row.topic in by_topic:by_topic[row.topic][row.bias]+=1
        periods[str(total)]={'editions':count,'first':first,'topics':{k:dict(v) for k,v in by_topic.items()}}
    return periods


def dashboard():
    from .research_jobs import database
    now=datetime.now(timezone.utc)
    cfg=news.settings()
    ids=[t.id for t in cfg.topics]
    with database() as conn,conn.cursor() as cur:
        cur.execute("SELECT id,checked_at_utc,payload_sha256,payload_json FROM msr_v1_resource "
                    "WHERE resource_key LIKE %s AND first_seen_at_utc>=%s ORDER BY id DESC LIMIT 501",
                    (digest.OUTPUT+'%',(now-timedelta(days=30)).replace(tzinfo=None)))
        data=cur.fetchall()
        reports=[digest.Report.model_validate(_read_payload(r,digest.Report,cur)) for r in data[:500]]
    try:feed=news.Feed.model_validate(committed_resource(news.FEED,news.Feed)[2])
    except ResourceNotFound:feed=None
    articles={k:[] for k in ids}
    if feed:
        for r in feed.articles:
            if not now-timedelta(hours=24)<=r.published_at<=now:continue
            for k in r.topics:
                if k in articles and len(articles[k])<6:articles[k].append(r)
    return dict(as_of=now,history=measures(reports,now,ids),limited=len(data)>500,headlines=articles)
