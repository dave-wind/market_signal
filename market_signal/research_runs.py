"""V4 model jobs share the worker, receipt clocks and immutable store with the existing research service."""
from datetime import datetime, timedelta, timezone

from . import research_v4 as v4, research_jobs as jobs
from .analysis_control import settings
from .macro_commentary import load_agent, chat_json
from .model_output import json_instructions, validated_json
from .resource_store import ResourceNotFound, ResourceUnavailable, committed_resource, read_resource
from .research_db import _serialize

INPUT = v4.VERSION + '/input/'
OUTPUT = v4.VERSION + '/result/'


def history(limit=20):
    """Recent v4 jobs only. The immutable outcome remains addressable by job ID."""
    from pymysql.cursors import DictCursor
    with jobs.database() as conn, conn.cursor(DictCursor) as cur:
        cur.execute("SELECT * FROM msr_v1_analysis_job WHERE model_version=%s AND "
                    "JSON_UNQUOTE(JSON_EXTRACT(task_json,'$.kind'))='research-run' "
                    "ORDER BY create_time DESC,job_id DESC LIMIT %s",(v4.VERSION,limit))
        return [jobs._job(row) for row in cur.fetchall()]


def submit_question(question, expected_id=None):
    return submit_packet(v4.prepare(question),expected_id)


def submit_packet(packet,expected_id=None):
    """Internal use only. The public API accepts typed questions, never arbitrary model prompts."""
    if packet.status!='awaiting_model':
        raise ValueError('资料不足，未启动模型任务。'+'、'.join(packet.gaps[:4]))
    if expected_id and expected_id!=packet.request_id:
        raise ValueError('证据已更新，请重新核对输入后再提交')
    engine=load_agent().model
    key=INPUT+packet.request_id
    read_resource(key,lambda:packet.model_dump(mode='json'),v4.Packet,None)
    revision,_,raw=committed_resource(key,v4.Packet)
    if v4.Packet.model_validate(raw)!=packet:
        raise ResourceUnavailable('输入摘要与现有冻结版本冲突')
    task=v4.Task(operation=packet.question.operation,request_id=packet.request_id,
                 packet_revision=revision,provider=settings().mode,engine=engine)
    return enqueue(task,packet)


def enqueue(task,packet=None,retry_of=None):
    packet=packet or read_packet(task)
    if not matches(task):raise ValueError('执行方式或版本已改变，请另行请求')
    symbol=packet.facts['symbol'] if task.operation=='market_evidence' else getattr(packet.question,'symbol',jobs.ratings.MARKET)
    return jobs._admit(symbol,'query',v4.VERSION,v4.digest(task.model_dump(mode='json')),
                       task=task,retry_of=retry_of)


def matches(task):
    return settings().mode==task.provider and load_agent().model==task.engine


def read_packet(task):
    raw=committed_resource(INPUT+task.request_id,v4.Packet,task.packet_revision)[2]
    packet=v4.Packet.model_validate(raw)
    payload=packet.model_dump(mode='json',exclude={'request_id','probability_up','validated_predictive_edge'})
    if (packet.model_version!=v4.VERSION or packet.status!='awaiting_model' or packet.gaps or
        packet.question.operation!=task.operation or v4.digest(payload)!=packet.request_id or packet.request_id!=task.request_id):
        raise ResourceUnavailable('研究资料版本、操作或内容校验失败')
    return packet


def request(packet):
    model=v4.answer_type(packet.question.operation)
    return dict(id=packet.request_id,prompt=json_instructions(packet.prompt,model),max_tokens=4000,
                packet=dict(question=packet.question.model_dump(mode='json'),through=str(packet.through),
                            revisions=packet.revisions,evidence={'facts':packet.facts}))


def result(job):
    key=OUTPUT+job.id
    revision,_,raw=committed_resource(key,v4.Result,job.result_revision if job.status=='succeeded' else None)
    record=v4.Result.model_validate(raw)
    if (record.job_id!=job.id or record.model_version!=job.model_version or record.provider!=job.task.provider or
        record.packet.request_id!=job.task.request_id or record.packet_revision!=job.task.packet_revision or
        record.response_sha256!=v4.digest(record.judgment.model_dump(mode='json')) or
        (job.status=='succeeded' and job.result_key!=key)):
        raise ResourceUnavailable('结果与原研究任务或输入不一致')
    return revision,record


def publish(job,packet,answer,engine,deadline=None):
    checked=v4.validate_answer(packet,answer)
    signature=v4.digest(checked.model_dump(mode='json'))
    def build():
        now=datetime.now(timezone.utc)
        if deadline and now>=deadline:raise ValueError('接管资料已经过期')
        if not matches(job.task):raise ValueError('研判执行方式已经改变')
        return v4.Result(model_version=job.model_version,job_id=job.id,packet_revision=job.task.packet_revision,
                         packet=packet,provider=job.task.provider,engine=engine,completed_at=now,
                         response_sha256=signature,judgment=checked).model_dump(mode='json')
    read_resource(OUTPUT+job.id,build,v4.Result,None)
    revision,saved=result(job)
    if saved.response_sha256!=signature or saved.packet!=packet:raise ValueError('同一任务已经保存不同答复，禁止覆盖')
    return revision,saved


def execute(claim):
    from .manual_analysis import Handoff, PREFIX
    job=claim.job
    if job.model_version!=v4.VERSION or not matches(job.task):
        jobs.fail(claim,'model_version_changed','研究版本或模型配置已更新，原任务未改用其他模型。')
        return
    packet=read_packet(job.task)
    try:revision,_=result(job)
    except ResourceNotFound:pass
    else:
        jobs.succeed(claim,OUTPUT+job.id,revision)
        return
    req=request(packet)
    if job.task.provider=='codex':
        def build():
            now=datetime.now(timezone.utc)
            return Handoff(id=job.id,created_at=now,expires_at=now+timedelta(minutes=15),
                    model_version=v4.VERSION,targets={job.symbol:v4.NAMES[job.task.operation]},
                    evidence=req['packet']['evidence'],previous={},requests=[req]).model_dump(mode='json')
        key=PREFIX+job.id
        read_resource(key,build,Handoff,None)
        revision,_,_=committed_resource(key,Handoff)
        jobs.wait_manual(claim,key,revision)
        return
    jobs.progress(claim,'ai',45,'按固定契约调用已配置的分析模型')
    engine,answer=validated_json(chat_json,load_agent(),packet.prompt,_serialize(req['packet']),
                                 v4.answer_type(job.task.operation),req['max_tokens'],'四版研究')
    jobs.progress(claim,'validation',85,'校验证据与目标范围')
    revision,_=publish(job,packet,answer.model_dump(mode='json'),engine)
    jobs.succeed(claim,OUTPUT+job.id,revision)


def submit_manual(job,handoff,submission):
    if (job.task.provider!='codex' or job.model_version!=v4.VERSION or handoff.model_version!=v4.VERSION
            or job.id!=handoff.id or len(submission.responses)!=1):
        raise ValueError('执行方式、任务或响应数量与冻结契约不符')
    packet=read_packet(job.task)
    supplied=submission.responses[0]
    if supplied.request_id!=packet.request_id or handoff.requests!=[request(packet)]:
        raise ValueError('提交的回答不属于本次冻结请求')
    answer=v4.validate_answer(packet,supplied.result)
    if job.status=='succeeded':
        _,saved=result(job)
        if saved.judgment!=answer:raise ValueError('任务已完成，不能用新答复覆盖')
        return saved.model_dump(mode='json')
    if job.status!='waiting_manual' or datetime.now(timezone.utc)>=handoff.expires_at:
        raise ValueError('原接管窗口已过期或任务状态不符')
    from .manual_analysis import Dispatch, PREFIX
    try:_,_,accepted=committed_resource(PREFIX+'accepted:'+job.id,Dispatch)
    except ResourceNotFound as exc:raise ValueError('请先领取本次冻结研究任务') from exc
    if accepted['status']!='accepted' or not handoff.created_at<=datetime.fromisoformat(accepted['at'])<handoff.expires_at:
        raise ValueError('模型接管时间超出本次请求窗口')
    revision,saved=publish(job,packet,supplied.result,'codex-current',handoff.expires_at)
    jobs.complete_manual(job.id,OUTPUT+job.id,revision)
    return saved.model_dump(mode='json')


def recover(job,handoff):
    try:revision,record=result(job)
    except ResourceNotFound:return False
    if not handoff.created_at<=record.completed_at<handoff.expires_at or record.packet!=read_packet(job.task):
        raise ResourceUnavailable('研究结果时钟或输入不匹配')
    jobs.complete_manual(job.id,OUTPUT+job.id,revision)
    return True
