"""One application boundary for Web, command-line clients and local analysts."""
from typing import Literal
from pydantic import Field,model_validator
from . import analysis_control, longbridge_gateway, market_evidence, research_runs, research_v4
from .evidence_contract import Contract
from .research_jobs import Job
from .resource_store import ResourceUnavailable


class AnalysisRequest(Contract):
    action: Literal['preview','run']='preview'
    market: market_evidence.Query | None=None
    external: market_evidence.Upload | None=None
    question: research_v4.Question | None=None
    expected_id: research_v4.Digest | None=None
    dispatch: bool=Field(default=True,strict=True)

    @model_validator(mode='after')
    def check_inputs(self):
        if sum(v is not None for v in (self.market,self.external,self.question))!=1:
            raise ValueError('请选择且仅选择一种研究输入')
        if self.expected_id and self.action!='run':
            raise ValueError('仅提交研判时需要核对原请求摘要')
        return self


class AnalysisResponse(Contract):
    packet: research_v4.Packet
    provider: Literal['deepseek','codex']
    job: Job|None=None


def runtime():
    """Configuration summary only. Never expose user identity, client identifiers or credentials."""
    from .macro_commentary import deepseek_agent
    from .futu_quotes import FutuQuotes, QuoteError
    import httpx
    control=analysis_control.status()
    try:
        agent=deepseek_agent()
        model_ready=bool(agent.api_key.get_secret_value()) and agent.base_url.rstrip('/')=='https://api.deepseek.com'
    except ResourceUnavailable:
        model_ready=False
    try:
        with httpx.Client(trust_env=False) as client:FutuQuotes(client)
        futu_configured=True
    except QuoteError:
        futu_configured=False
    return dict(provider=control['mode'],requires_codex=control['mode']=='codex',
                restart_required=control['restart_required'],longbridge=longbridge_gateway.status(),
                futu_configured=futu_configured,deepseek_configured=model_ready,
                account_access=False,scope='configuration_only')


def analyze(request:AnalysisRequest):
    q=request.question
    if request.market is not None:
        revision,_,_=market_evidence.snapshot(request.market)
        q=research_v4.MarketEvidence(operation='market_evidence',data_revision=revision)
    elif request.external is not None:
        revision,_,_=market_evidence.ingest(request.external)
        q=research_v4.MarketEvidence(operation='market_evidence',data_revision=revision)
    packet=research_v4.prepare(q)
    if request.action=='preview':
        return AnalysisResponse(packet=packet,provider=analysis_control.settings().mode)
    job=research_runs.submit_packet(packet,request.expected_id)
    if request.dispatch and job.task.provider=='codex' and job.status in ('queued','running','waiting_manual','retry_wait'):
        from .manual_analysis import request_dispatch
        request_dispatch(job.id)
    return AnalysisResponse(packet=packet,provider=job.task.provider,job=job)
