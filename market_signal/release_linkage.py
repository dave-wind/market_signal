"""Automatic release-to-rating reconciliation on the existing worker clock."""
from collections import Counter
from datetime import datetime, timedelta, timezone
from hashlib import sha256
import json

from pydantic import AwareDatetime, BaseModel, Field

from . import ratings, rating_history, research_jobs as jobs
from .event_research import release_identity, release_fingerprint, matches_release, stamp
from .resource_store import committed_resource, read_resource, update_on_change, ResourceUnavailable, ResourceNotFound

VERSION='release-linkage/1.0'
KEY=VERSION+':latest'


class Proof(BaseModel):
    checked_at: AwareDatetime
    job_id: str
    revision_id: int
    model_version: str
    origin: str
    slot: str
    published_at: AwareDatetime
    first_seen_at: AwareDatetime
    history_date: str
    source_session: str
    scopes: dict[str,int]
    cards_verified: int
    macro_input_revisions: dict
    releases: list[dict]
    release_marks: dict[str,str]
    cited_codes: dict[str,list[str] | None]
    policy_mark: str | None = None
    checks: list[str]


class Board(BaseModel):
    schema_version: str = VERSION
    activated_at: AwareDatetime
    as_of: AwareDatetime
    next_release: dict | None = None
    releases: list[dict] = Field(default_factory=list)
    publications: list[dict] = Field(default_factory=list)
    limits: dict = Field(default_factory=dict)
    close: dict = Field(default_factory=dict)
    issues: list[str] = Field(default_factory=list)


def require(condition,message):
    if not condition:raise ResourceUnavailable('联动核验：'+message)


def verify(job_id):
    job=jobs.get_job(job_id)
    require(job.status=='succeeded' and (not job.task or job.task.kind=='macro-review'),'评级任务尚未成功')
    book=ratings.PublishedEdition.model_validate(jobs.result(job_id))
    evidence=book.evidence
    macro=evidence.get('macro_assessment') or {}
    factors=evidence.get('macro_factors') or {}
    review=evidence.get('macro_review') or {}
    references=evidence.get('macro_input_revisions') or {}
    require(bool(macro.get('revision_id') and factors.get('revision_id')),'本版未保存完整宏观引用')
    require(references=={'assessment':macro['revision_id'],'factors':factors['revision_id']} and
            factors['assessment_revision']==references['assessment'],'宏观与多因子版本不对应')
    if review:
        require(references=={'assessment':review['executed_assessment_revision'],'factors':review['executed_factor_revision']},'执行版本与触发记录不对应')
        require(stamp(review['requested_at'])<=book.published_at,'触发时间晚于评级')
    if job.task:
        require(review.get('release_fact_ids')==job.task.release_fact_ids,'任务触发事实不对应')
    clocks=[stamp(value) for value in (macro['as_of'],factors['as_of'],evidence['as_of'])]
    require(all(clocks) and clocks==sorted(clocks) and clocks[-1]<=book.published_at<=book.first_seen_at,'评级、依据或入库时间不一致')
    observed={r['code']:r for r in macro['indicators']}
    for row in review.get('releases',[]):
        item=observed.get(row['code'],{})
        require(item.get('fact_id')==row['fact_id'] and item.get('value')==row['actual'] and
                stamp(row['release_at'])<=book.published_at,'触发实际值与宏观依据不对应')
    targets=evidence.get('universe',{}).get('targets')
    require(not targets or set(targets)=={card.id for card in book.cards},'实际覆盖与输入名单不一致')
    ratings.validate_citations(ratings.Batch(cards=book.cards),evidence)
    for card in book.cards:
        records=rating_history.day_records(card.id,book.history_date).records
        saved=next((r for r in records if r.revision_id==book.revision_id),None)
        if saved is None:
            rating_history.archive_revision(book.revision_id)
            saved=next((r for r in rating_history.day_records(card.id,book.history_date).records if r.revision_id==book.revision_id),None)
        require(saved is not None and saved.card==card and saved.published_at==book.published_at and
                saved.first_seen_at==book.first_seen_at and saved.source_session==book.source_session,card.id+'历史记录不对应')
        source=rating_history.source_edition(book.revision_id,card.id)
        require(source.cards==[card] and source.evidence==evidence and source.resource_key==book.resource_key,card.id+'原始证据不对应')
    marks={release_identity(r):release_fingerprint(r) for r in factors.get('release_quality',[])
           if r.get('actual') is not None and observed.get(r['code'],{}).get('fact_id')==r['fact_id']}
    factor_codes={f['id']:{r['code'] for r in f.get('observations',[]) if r.get('code')} for f in factors.get('factors',[])}
    citations={card.id:sorted(set(card.macro_evidence_ids).intersection(observed) |
        set().union(*(factor_codes.get(key,set()) for key in card.macro_evidence_ids))) if card.grade is not None else None for card in book.cards}
    from .macro_factors import policy_marker
    policy=policy_marker(factors) if all(card.grade is None or 'mf.policy' in card.macro_evidence_ids for card in book.cards) else None
    return Proof(checked_at=datetime.now(timezone.utc),job_id=job_id,revision_id=book.revision_id,
        model_version=book.model_version,origin=review.get('origin','scheduled' if book.slot!='query' else 'query'),
        slot=book.slot,published_at=book.published_at,first_seen_at=book.first_seen_at,
        history_date=str(book.history_date),source_session=str(book.source_session),scopes=dict(Counter(c.scope for c in book.cards)),
        cards_verified=len(book.cards),macro_input_revisions=references,releases=review.get('releases',[]),
        release_marks=marks,cited_codes=citations,policy_mark=policy,
        checks=['coherent_macro_versions','real_observation_clocks','trigger_citations','same_batch_publication','history_time_card_and_evidence']).model_dump(mode='json')


def proof(job):
    return read_resource(VERSION+':proof:'+job.id+':'+str(job.result_revision),lambda:verify(job.id),Proof,None)


def adoptions(fact_ids):
    """First verified publication for each exact release vintage, including older calendar weeks."""
    if not fact_ids:return {}
    with jobs.database() as conn,conn.cursor() as cur:
        cur.execute("SELECT payload_sha256,payload_json FROM msr_v1_resource WHERE resource_key LIKE %s "
                    "AND JSON_OVERLAPS(JSON_EXTRACT(payload_json,'$.releases[*].fact_id'),%s) ORDER BY id",
                    (VERSION+':proof:%',json.dumps(sorted(fact_ids))))
        result={}
        for checksum,payload in cur.fetchall():
            if sha256(payload.encode()).hexdigest()!=checksum:raise ResourceUnavailable('发布核验摘要不符。')
            proof=Proof.model_validate_json(payload)
            for row in proof.releases:
                fact=row.get('fact_id')
                if fact in fact_ids and (fact not in result or proof.first_seen_at<result[fact]['first_seen_at']):
                    result[fact]={'revision_id':proof.revision_id,'published_at':proof.published_at,
                                  'first_seen_at':proof.first_seen_at,'history_date':proof.history_date,
                                  'fact_id':fact,'actual':row.get('actual'),'cards':proof.cards_verified}
    return result


def covers(value,rows,policy=None):
    if not rows:return policy is not None and value.get('policy_mark')==policy
    codes={r['code'] for r in rows}
    return bool(value.get('cited_codes')) and all(matches_release(value.get('release_marks',{}),r) for r in rows) and all(
        cited is None or codes.intersection(cited) for cited in value.get('cited_codes',{}).values())


def covering_publication(rows,policy=None):
    try:
        latest=ratings.saved_rating()
        job=jobs.result_job(latest.revision_id)
        if job:
            value=proof(job)
            if covers(value,rows,policy):return value
    except (ResourceUnavailable,LookupError,ValueError,KeyError,TypeError):pass
    return None


def latest():
    try:
        revision,checked,raw=committed_resource(KEY,Board)
        return {**raw,'revision_id':revision,'checked_at':checked.isoformat(),
                'stale':not timedelta()<=datetime.now(timezone.utc)-checked<=timedelta(minutes=3)}
    except ResourceNotFound:return None


def update_timing(case,jobs_now,publications):
    """Keep reported acquisition, acceptance and publication clocks separate. Old missing receipts stay missing."""
    from .manual_analysis import PREFIX, Dispatch
    identity=case.get('job_id')
    if identity and (case.get('timed_job')!=identity or case.get('timed_status')!=case['status'] or
                     case.get('timed_facts')!=case.get('known_fact_ids',[]) or
                     case['status']=='waiting_manual'):
        job=next((j for j in jobs_now if j.id==identity),None)
        if job is None:
            try:job=jobs.get_job(identity)
            except (LookupError,ResourceUnavailable):job=None
        if job:
            created=getattr(job,'created_at',None)
            case.update(timed_job=identity,timed_status=case['status'],timed_facts=list(case.get('known_fact_ids',[])),
                        queued_at=created.isoformat() if created else None,dispatched_at=None,accepted_at=None,requested_at=None,
                        first_requested_at=None,attempt_count=0)
            task=getattr(job,'task',None)
            if getattr(task,'requested_at',None):case['requested_at']=task.requested_at.isoformat()
            facts=case.get('known_fact_ids') or []
            if facts:
                try:
                    with jobs.database() as conn,conn.cursor() as cur:
                        cur.execute("SELECT job_id,create_time,JSON_UNQUOTE(JSON_EXTRACT(task_json,'$.requested_at')) "
                            "FROM msr_v1_analysis_job WHERE JSON_UNQUOTE(JSON_EXTRACT(task_json,'$.kind'))='macro-review' "
                            "AND JSON_OVERLAPS(JSON_EXTRACT(task_json,'$.release_fact_ids'),%s) ORDER BY create_time,job_id",(json.dumps(facts),))
                        attempts=cur.fetchall()
                    if attempts:
                        case['first_requested_at']=attempts[0][2];case['attempt_count']=len(attempts)
                except ResourceUnavailable:pass
            for suffix,field,status in [('dispatch','dispatched_at','queued'),('accepted','accepted_at','accepted')]:
                try:receipt=committed_resource(PREFIX+suffix+':'+identity,Dispatch)[2]
                except ResourceUnavailable:continue
                if receipt.get('status')==status:case[field]=receipt['at']
    proof=publications.get(identity,{})
    if proof.get('first_seen_at') and case.get('revision_id')==proof.get('revision_id'):case['first_seen_at']=proof['first_seen_at']
    def seconds(start,end):
        a,b=stamp(start),stamp(end)
        return round((b-a).total_seconds(),3) if a and b and b>=a else None
    first=None if case.get('historical_import') else case.get('first_observed_at') or case.get('first_actual_seen_at')
    case['delays_seconds']={
        'release_to_observation':seconds(case.get('release_at'),first),
        'observation_to_request':seconds(first,case.get('first_requested_at') or case.get('requested_at')),
        'queue_to_dispatch':seconds(case.get('queued_at'),case.get('dispatched_at')),
        'dispatch_to_claim':seconds(case.get('dispatched_at'),case.get('accepted_at')),
        'claim_to_commit':seconds(case.get('accepted_at'),case.get('first_seen_at')),
        'release_to_commit':seconds(case.get('release_at'),case.get('first_seen_at'))}


def tick(now=None):
    from . import macro_factors as mf, rating_schedule
    now=now or datetime.now(timezone.utc)
    factors=mf.latest()
    if not factors['stale']:mf.trigger_review(factors,now)
    _,_,trigger=committed_resource('macro-trigger:'+ratings.VERSION,mf.TriggerState)
    jobs_now=[j for j in jobs.board(50).jobs if j.scope=='market' and j.model_version==ratings.VERSION and
              (not j.task or j.task.kind=='macro-review')]
    # A busy event queue must not hide the last rating or a watched long-running request.
    try:
        publisher=jobs.result_job(ratings.saved_rating().revision_id)
        if publisher and publisher.id not in {j.id for j in jobs_now}:jobs_now.append(publisher)
    except (ResourceUnavailable,LookupError):pass
    def update(prior):
        state=Board.model_validate(prior) if prior else Board(activated_at=now,as_of=now)
        issues=['宏观采集已延迟，等待最新实际值与触发核对'] if factors['stale'] else []
        publications={p['job_id']:p for p in state.publications}
        candidates=[j for j in jobs_now if j.status=='succeeded' and j.id not in publications and
                    (j.finished_at>=state.activated_at or not publications)]
        for job in candidates[:2]:
            try:
                value=proof(job)
                publications[job.id]={k:v for k,v in value.items() if k not in ('release_marks','cited_codes','releases','checks')}
            except (ResourceUnavailable,LookupError,ValueError,KeyError,TypeError) as error:
                issues.append(str(error)[:240])
        state.publications=sorted(publications.values(),key=lambda p:stamp(p['published_at']))[-12:]
        cases={}
        for prior_case in sorted(state.releases,key=lambda r:(r.get('fact_id') or 0,r.get('status')=='verified')):
            key=release_identity(prior_case);earlier=cases.get(key,{})
            cases[key]={**prior_case,'key':key,'registered_at':min(earlier.get('registered_at',prior_case['registered_at']),prior_case['registered_at']),
                        'known_fact_ids':sorted(set(earlier.get('known_fact_ids',[])+prior_case['known_fact_ids']))}
        future=[r for r in factors.get('upcoming',[]) if r.get('code') and stamp(r['release_at']) and stamp(r['release_at'])>now]
        next_release=min(future,key=lambda r:stamp(r['release_at'])) if future else None
        if next_release:
            key=release_identity(next_release)
            cases.setdefault(key,dict(key=key,registered_at=now.isoformat(),known_fact_ids=[],
                **{k:next_release.get(k) for k in ('code','name','period','release_at')}))
        for row in factors.get('release_quality',[]):
            key=release_identity(row)
            if key not in cases and (row.get('historical_import') or not stamp(row.get('available_at')) or
                                      stamp(row['available_at'])<=state.activated_at):continue
            if row.get('actual') is not None and stamp(row.get('first_actual_seen_at')) and stamp(row['available_at'])<=now:
                case=cases.setdefault(key,dict(key=key,registered_at=state.activated_at.isoformat(),known_fact_ids=[]))
                case.update({k:row.get(k) for k in ('code','name','period','release_at','actual','unit','multiplier','first_actual_seen_at',
                    'pre_release_forecast','forecast_seen_at','first_actual','revision_delta','forecast_status','first_observed_at',
                    'first_observed_fact_id','source_records','meeting_date','historical_import','source_disagreement')})
                marker=release_fingerprint(row)
                if case.get('marker') not in (marker,release_fingerprint(row,legacy=True),release_fingerprint(row,previous_format=True)):
                    for field in ('revision_id','published_at','first_seen_at','job_id','slot','issue','next_at','timed_job',
                                  'timed_status','queued_at','requested_at','accepted_at','dispatched_at'):case.pop(field,None)
                    case['status']='awaiting_trigger'
                case['fact_id']=row['fact_id'];case['marker']=marker
                case['known_fact_ids']=list(dict.fromkeys(case['known_fact_ids']+[row['fact_id']]))[-24:]
        for case in cases.values():
            if case.get('source_disagreement'):
                case['status']='source_disagreement';continue
            if case.get('status')=='verified':continue
            if case.get('fact_id') is None:
                case['status']='scheduled' if stamp(case['release_at'])>now else 'awaiting_actual'
                continue
            row=next((r for r in factors.get('release_quality',[]) if release_identity(r)==case['key'] and r.get('actual') is not None),None)
            if row is None:continue
            covered=covering_publication([row])
            # Simultaneous releases share one shock and one set of citations.
            if not covered:
                siblings=[r for r in factors.get('release_quality',[]) if r.get('actual') is not None and stamp(r['release_at'])==stamp(case['release_at'])]
                covered=covering_publication(siblings)
            if covered:
                case.update(status='verified',job_id=covered['job_id'],revision_id=covered['revision_id'],
                            published_at=covered['published_at'],first_seen_at=covered.get('first_seen_at'),slot=covered['slot'])
                case.pop('issue',None);case.pop('next_at',None)
                continue
            active=[j for j in jobs_now if j.task and j.task.kind=='macro-review' and
                    set(j.task.release_fact_ids).intersection(case['known_fact_ids']) and
                    (j.status in jobs.ACTIVE or case['fact_id'] in j.task.release_fact_ids)]
            job=max(active,key=lambda j:j.created_at) if active else None
            if not job and case.get('job_id'):
                try:job=jobs.get_job(case['job_id'])
                except (LookupError,ResourceUnavailable):pass
            if job:
                case['job_id']=job.id
                case['status']='verifying' if job.status=='succeeded' else 'expired' if job.status=='failed' and getattr(job,'error_code',None)=='manual_expired' else job.status
                if job.error_message:case['issue']=job.error_message
                else:case.pop('issue',None)
            elif case['fact_id'] in trigger.get('pending',[]):
                case.update(status=trigger['status'],next_at=trigger.get('next_at'))
            else:case['status']='awaiting_trigger'
        state.releases=sorted(cases.values(),key=lambda r:stamp(r['release_at']),reverse=True)[:12]
        for case in state.releases:
            update_timing(case,jobs_now,publications)
        state.next_release=next_release
        state.limits={k:trigger.get(k) for k in ('day','used','status','next_at')};state.limits['limit']=2
        state.close=rating_schedule.close_status(now)
        if state.close.get('error'):issues.append('收盘评级未完成：'+state.close['error'])
        state.issues=list(dict.fromkeys(issues))
        raw=state.model_dump(mode='json')
        if prior and {k:v for k,v in raw.items() if k!='as_of'}=={k:v for k,v in prior.items() if k!='as_of'}:return prior
        return {**raw,'as_of':now.isoformat()}
    result=update_on_change(KEY,update,Board,0,lambda _:False,source_as_of=lambda row:stamp(row['as_of']))
    from . import falsifiers
    try:
        if factors['stale']:falsifiers.register_issued(falsifiers.register(),now)
        else:falsifiers.update_releases(factors.get('release_quality',[]),now)
    except ResourceUnavailable:
        import logging
        logging.getLogger(__name__).warning('Release condition evaluation deferred')
    return result
