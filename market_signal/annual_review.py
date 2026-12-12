"""Annual aggregation of frozen daily validations; never refetches or reruns predictions."""
from collections import defaultdict
from datetime import date, datetime, timezone
from typing import Literal

from pydantic import Field
from pymysql.cursors import SSCursor

from .event_models import Contract
from . import ratings, research_validation as validation
from .market_context import NY
from .research_db import connect_from_env, _digest
from .resource_store import ResourceUnavailable, read_resource, latest_resource, publish_reference
from .validation_models import PaperHorizon, ValidationBoard

VERSION='annual-review/1.3'


class AnnualRequest(Contract):
    kind: Literal['annual'] = 'annual'
    year: int = Field(ge=2000,le=2098)
    through: date
    watermark: int = Field(ge=0)


class AnnualPaperClose(Contract):
    session: date
    source_revision: int
    source_sha256: str
    protocol: str
    entry_date: date
    targets: int
    horizons: list[PaperHorizon]


class AnnualBoard(Contract):
    schema_version: str = VERSION
    generated_at: datetime
    year: int
    through: date
    source_watermark: int | None = None
    period_start: date
    period_end: date
    year_closed: bool
    expected_entry_dates: int
    recorded_entry_dates: int
    frozen_predictions: int
    paper_closes: list[AnnualPaperClose] = Field(default_factory=list)
    source_reports: list[dict]
    summaries: list[dict]
    months: list[dict]
    gaps: list[str]
    probability_up: None = None
    validated_predictive_edge: bool = False


def request(year=None):
    year=year or datetime.now(NY).year
    if not 2000<=year<=datetime.now(NY).year:raise ValueError('年度必须是当前或已过去的年份')
    # Observe the upstream completion before selecting its source horizon.
    through=min(validation.latest_closed(),date.fromisoformat(validation.latest()['data_through']))
    with connect_from_env() as conn,conn.cursor() as cur:
        cur.execute("SELECT COALESCE(MAX(id),0) FROM msr_v1_resource WHERE resource_key LIKE 'research-validation/%'")
        watermark=cur.fetchone()[0]
    return AnnualRequest(year=year,through=through,watermark=watermark)


def resource_key(spec):return f'{VERSION}/{spec.year}/{spec.through}/{spec.watermark}'


def frozen_reports(spec):
    """Stream the last implementation/revision for each protocol/model/day."""
    with connect_from_env() as conn,conn.cursor(SSCursor) as cur:
        cur.execute("SELECT id,resource_key,payload_sha256,payload_json,first_seen_at_utc FROM msr_v1_resource WHERE id IN "
            "(SELECT MAX(id) FROM msr_v1_resource WHERE resource_key LIKE 'research-validation/%%' AND id<=%s "
            "GROUP BY SUBSTRING_INDEX(resource_key,'/',-5)) ORDER BY id",(spec.watermark,))
        for rid,key,fingerprint,payload,seen in cur:
            if _digest(payload)!=fingerprint:raise ResourceUnavailable('逐日验证档案摘要不符')
            report=ValidationBoard.model_validate_json(payload)
            if report.data_through<=spec.through and (report.data_through.year>=spec.year or
                    any(row.entry_date.year==spec.year for row in report.checkpoints)):
                yield {'revision':rid,'key':key,'sha256':fingerprint,'first_seen_at':seen.replace(tzinfo=timezone.utc).isoformat(),
                       'through':str(report.data_through),'plan':report.plan.model_dump(mode='json')},report


def aggregate(spec,reports):
    selected={};prospective=set();sources=[];plans={};close_days={}
    for source,report in reports:
        sources.append(source)
        protocol=report.plan.settings.model_dump_json()
        plans[protocol]=report.plan
        close_days.update({(protocol,revision):day for day,revision in report.paper_closes.items()})
        for row in report.checkpoints:
            if row.entry_date.year!=spec.year:continue
            key=(protocol,row.source_revision,row.symbol,row.horizon)
            # A later model's daily report can update an outcome, but cannot erase the
            # original model's genuinely registered prospective eligibility.
            if row.prospective and (row.model_version==report.plan.model_version or row.registration_revision is not None):prospective.add(key)
            priority=(report.data_through,report.generated_at,source['revision'])
            if key not in selected or priority>selected[key][0]:selected[key]=(priority,row,source['revision'])
    grouped=defaultdict(list)
    batches=defaultdict(lambda:defaultdict(list))
    for key,(_,row,_) in selected.items():
        grouped[key[0]].append(row.model_copy(update={'prospective':key in prospective}))
        if key[:2] in close_days:
            batches[key[:2]][row.horizon].append(row)
    paper=[]
    for (protocol,revision),horizons in sorted(batches.items(),key=lambda item:(close_days[item[0]],item[0])):
        rows=next(iter(horizons.values()))
        paper.append(AnnualPaperClose(session=close_days[protocol,revision],source_revision=revision,
            source_sha256=rows[0].source_sha256,protocol=plans[protocol].schema_version,entry_date=rows[0].entry_date,
            targets=len(rows),horizons=[PaperHorizon.from_checkpoints(points) for _,points in sorted(horizons.items())]))
    summaries=[];unique=[]
    for protocol,rows in grouped.items():
        unique.extend(validation.daily_unique(rows))
        for summary in validation.summarize(rows,plans[protocol]):
            values=[r for r in validation.daily_unique(rows) if r.model_version==summary.model_version and
                    ('prospective' if r.prospective else 'historical')==summary.cohort and r.scope==summary.scope and r.horizon==summary.horizon]
            summaries.append({**summary.model_dump(mode='json'),'protocol':plans[protocol].schema_version,
                'settings_sha256':_digest(protocol),'pending':sum(r.status.startswith('awaiting') for r in values),
                'missing':sum(r.status=='missing_data' for r in values)})
    cal=ratings.calendar();end=min(spec.through,date(spec.year,12,31));start=date(spec.year,1,1)
    expected=len(cal.sessions_in_range(start,end)) if end>=start else 0
    primary=[r for r in unique if r.horizon==20]
    months=[]
    for month in range(1,13):
        rows=[r for r in primary if r.entry_date.month==month]
        months.append({'month':f'{spec.year}-{month:02}','entry_dates':len({r.entry_date for r in rows if r.entry_date<=end}),
            'targets':len(rows),'observed':sum(r.result_pct is not None for r in rows),
            'pending':sum(r.status.startswith('awaiting') for r in rows),'missing':sum(r.status=='missing_data' for r in rows)})
    return AnnualBoard(generated_at=datetime.now(timezone.utc),year=spec.year,through=spec.through,
        source_watermark=spec.watermark,
        period_start=start,period_end=date(spec.year,12,31),year_closed=spec.through>=date(spec.year,12,31),
        expected_entry_dates=expected,recorded_entry_dates=len({r.entry_date for r in primary if r.entry_date<=end}),
        frozen_predictions=len({key[1] for key in selected}),paper_closes=paper,source_reports=sources,summaries=summaries,months=months,
        gaps=['只汇总真实冻结日验证；未运行、未到期和缺失不补造，不重新调用 AI 或获取行情。',
              '按入场年份归属；年末未到期目标会在下一年继续更新。不同模型、协议和历史／前瞻样本分别统计。',
              '各日结果保留各自获取时的复权版本；同日标的和重叠窗口不是独立样本。'])


def publish(spec,*,progress=None):
    if spec.through>validation.latest_closed():raise ValueError('不能汇总未收盘结果')
    notify=progress or (lambda *args:None)
    def build():
        notify('validation',30,'汇总冻结日验证，不重新生成预测')
        return aggregate(spec,frozen_reports(spec)).model_dump(mode='json')
    raw=read_resource(resource_key(spec),build,AnnualBoard,None)
    publish_reference('annual-review:latest:'+str(spec.year),resource_key(spec),AnnualBoard)
    return raw


def latest(year=None):return latest_resource('annual-review:latest:'+str(year or datetime.now(NY).year),AnnualBoard)
