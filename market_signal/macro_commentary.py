"""On-demand interpretation of a specific committed, public-data snapshot."""
from datetime import datetime, timezone
from hashlib import sha256
import json
import os
from contextvars import ContextVar
from contextlib import contextmanager
from time import monotonic
from typing import Literal
from time import sleep

import httpx
from pydantic import AwareDatetime, BaseModel, Field, SecretStr

from .macro_regime import KEY, Regime, recent
from .market_context import ROOT
from .model_output import PLAIN_ZH
from .decision_input import DecisionInput, market_input
from .resource_store import ResourceUnavailable, latest_resource, read_resource

CALL_LOG = ContextVar('research_model_call_log', default=None)


@contextmanager
def capture_calls():
    calls=[]
    token=CALL_LOG.set(calls)
    try:
        yield calls
    finally:
        CALL_LOG.reset(token)


class Agent(BaseModel):
    model: str = Field(min_length=1)
    api_key: SecretStr = SecretStr('')
    base_url: str = ''


def load_agent():
    from .analysis_control import settings, version
    from . import ratings
    mode=settings().mode
    if ratings.VERSION!=version(mode):raise ResourceUnavailable('分析配置已变更，请重启服务后继续。')
    if mode=='codex':return Agent(model='codex-current')
    return deepseek_agent()


def deepseek_agent():
    try:
        if 'DEEPSEEK_API_KEY' in os.environ:
            key=os.environ['DEEPSEEK_API_KEY'].strip()
            if not key:raise ValueError()
            return Agent(model=os.getenv('MARKET_SIGNAL_DEEPSEEK_MODEL','deepseek-flash'),
                         api_key=SecretStr(key),base_url='https://api.deepseek.com')
        return Agent.model_validate_json((ROOT/'config/agent.json').read_bytes())
    except (OSError,ValueError):raise ResourceUnavailable('DeepSeek 本机配置缺失或无效。') from None


def chat_json(agent, instructions, packet, max_tokens, *, temperature=None):
    from .analysis_control import settings, ManualAnalysisRequired
    if settings().mode!='deepseek':
        raise ManualAnalysisRequired('当前为 Codex 手动分析，等待当前会话接管；后台 API 调用已关闭。')
    return deepseek_json(agent,instructions,packet,max_tokens,temperature=temperature)


def deepseek_json(agent, instructions, packet, max_tokens, *, temperature=None):
    """Provider transport. The rating and sector-brief callers have separate explicit modes."""
    if not agent.api_key.get_secret_value():
        raise ResourceUnavailable('DeepSeek 未配置，不能生成本次模型研判')
    started=monotonic()
    if agent.base_url.rstrip("/") != "https://api.deepseek.com":
        raise ResourceUnavailable("请配置 DeepSeek 官方 API 地址。")
    payload={"model":agent.model,"messages":[{"role":"system","content":instructions},{"role":"user","content":packet}],
             "response_format":{"type":"json_object"},"thinking":{"type":"disabled"},"max_tokens":max_tokens,
             **({"temperature":temperature} if temperature is not None else {})}
    for attempt in range(2):
        try:
            response = httpx.post(agent.base_url.rstrip("/") + "/chat/completions",
                headers={"Authorization": "Bearer " + agent.api_key.get_secret_value()},
                json=payload,timeout=httpx.Timeout(60, connect=10),follow_redirects=False)
        except httpx.HTTPError as exc:
            if attempt:
                raise ResourceUnavailable(f"DeepSeek 网络连接失败（{type(exc).__name__}）。") from None
            sleep(2)
            continue
        if response.status_code in {429,502,503,504} and not attempt:
            sleep(2)
            continue
        break
    if response.status_code != 200:
        raise ResourceUnavailable(f"DeepSeek 返回 HTTP {response.status_code}。")
    try:
        data=response.json()
        choice=data["choices"][0]
    except (ValueError,KeyError,IndexError,TypeError):
        raise ResourceUnavailable("DeepSeek 返回了无法校验的响应。") from None
    if choice.get("finish_reason") != "stop":
        raise ResourceUnavailable("DeepSeek 未返回完整解读。")
    if CALL_LOG.get() is not None:
        CALL_LOG.get().append({'model':data['model'],'usage':data.get('usage',{}),
            'elapsed_seconds':monotonic()-started,'max_tokens':max_tokens,
            'prompt_sha256':sha256(instructions.encode()).hexdigest(),'input_sha256':sha256(packet.encode()).hexdigest()})
    return data["model"], choice["message"]["content"]


class Claim(BaseModel):
    interpretation: str = Field(min_length=1, max_length=500)
    evidence_ids: list[str] = Field(min_length=1, max_length=8)
    falsifier: str = Field(min_length=1, max_length=300)


class Explanation(BaseModel):
    market_state: Literal["risk_off","risk_on","mixed","insufficient_data"]
    relative_view: Literal["weakness","strength","inconclusive","not_applicable"]
    research_signal: Literal["watch_rebound","watch_pullback","wait","insufficient_data"]
    claims: list[Claim] = Field(min_length=1, max_length=3)


class ModelNote(Explanation):
    scope: Literal["US_market","US_security"]
    symbol: str | None
    model: str
    input_as_of: AwareDatetime
    generated_at: AwareDatetime
    input_sha256: str
    probability_up: None = None


def interpret(expected_time):
    snapshot = latest_resource(KEY, Regime)
    if datetime.fromisoformat(snapshot["as_of"]) != expected_time:
        raise ResourceUnavailable("页面已有更新，请刷新快照后重新解读。")
    return judge(market_input(snapshot))


def judge(snapshot):
    from .analysis_control import settings, ManualAnalysisRequired
    if settings().mode=='codex':raise ManualAnalysisRequired('当前使用 Codex 手动分析，请通过重新研判准备接管资料。')
    if not snapshot["readings"] or not recent(snapshot["as_of"], datetime.now(timezone.utc), 420):
        raise ResourceUnavailable("缺少近期采集的有效快照。")
    try:
        agent = load_agent()
    except (OSError, ValueError):
        raise ResourceUnavailable("DeepSeek 本机配置缺失或无效。") from None
    packet = json.dumps(snapshot, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    digest = sha256(packet.encode()).hexdigest()
    prompt = ("用中文解读这份有截止时间的公开宏观快照。仅使用给出的有效指标。区分统计期、新闻转述和行情，"
              "说明驱动可能性及如何推翻，禁止推断交易胜率、仓位和指令。缺失项保留未知。历史频率只描述样本，可引用 history.conditional 和 history.baseline。"
              "由你综合证据，market_state 从 risk_off/risk_on/mixed/insufficient_data 选择，"
              "scope 为 US_market 时，判断整个美股市场，relative_view 必须为 not_applicable；US_security 时判断 symbol 并从 weakness/strength/inconclusive 选择 relative_view。"
              "research_signal 从 watch_rebound/watch_pullback/wait/insufficient_data 选择。相对强弱必须引用 symbol 本身和 SPY 或 peer 的同步读数。"
              "若有相关系数和 QQQ 下跌日统计，说明这只股票实际有无相对防御性。区分相对抗跌、绝对上涨与负相关。"
              "产品分类未核实时保留限制，每日杠杆基金须考虑路径依赖。历史样本频率不能当成本次上涨概率。"
              "遵循四期报告提炼的方法：区分时区、报告时点与数据发布日期；核查科技与行业是否同向；"
              "价格变动不能证明资金净流，技术日周评分与 CNN 不可混用。PCE 同时段还有其他数据，不能据此断言因果。"
              '只输出 JSON {"market_state":"...","relative_view":"...","research_signal":"...","claims":[{"interpretation":"一句话推断","evidence_ids":["引用输入 readings 的 id"],'
              '"falsifier":"一项可观察的反证"}]}，最多三条。')

    ids = {r["id"] for r in snapshot["readings"]}
    if snapshot.get("history"):
        ids.update("history."+field for field in snapshot["history"])
    prompt += '\n'+PLAIN_ZH+'说清楚经济数据如何影响企业盈利、借款成本或市场预期，只讨论有依据的影响。'
    prompt += " evidence_ids 只能逐字选自：" + ", ".join(sorted(ids))

    def complete(instructions):
        try:
            model_name, content = chat_json(agent, instructions, packet, 1500)
            note = Explanation.model_validate_json(content)
            if any(set(c.evidence_ids) - ids for c in note.claims):
                raise ResourceUnavailable("模型引用了快照之外的指标，解读未采纳。")
            cited = {k for c in note.claims for k in c.evidence_ids}
            symbol = snapshot.get("symbol")
            if bool(symbol) == (note.relative_view == "not_applicable"):
                raise ResourceUnavailable("模型输出的判断范围与请求不符。")
            if note.relative_view in {"weakness", "strength"}:
                peers = cited.intersection({"SPY.US", snapshot["peer"], "QQQ.US"}) - {symbol}
                if symbol not in cited or not peers:
                    raise ResourceUnavailable("模型对个股的相对判断缺少对照证据。")
                times = {r["id"]:datetime.fromisoformat(r["as_of"]) for r in snapshot["readings"]}
                if not any(abs((times[k]-times[symbol]).total_seconds()) <= 60 for k in peers):
                    raise ResourceUnavailable("个股和对照行情时间未对齐。")
            return ModelNote(**note.model_dump(), scope=snapshot["scope"],symbol=symbol,model=model_name, input_as_of=snapshot["as_of"],
                             generated_at=datetime.now(timezone.utc), input_sha256=digest).model_dump(mode="json")
        except httpx.HTTPError as exc:
            raise ResourceUnavailable(f"DeepSeek 网络连接失败（{type(exc).__name__}）。") from None
        except (ValueError, KeyError, IndexError, TypeError):
            raise ResourceUnavailable("DeepSeek 返回内容未通过研究解读格式校验。") from None

    def request():
        read_resource("macro-ai-packet:"+digest, lambda: snapshot, DecisionInput, None)
        try:
            return complete(prompt)
        except ResourceUnavailable as exc:
            if str(exc) not in {"模型引用了快照之外的指标，解读未采纳。", "模型输出的判断范围与请求不符。",
                                "模型对个股的相对判断缺少对照证据。", "DeepSeek 返回内容未通过研究解读格式校验。"}:
                raise
            return complete(prompt + " 请重新生成，修正校验问题：" + str(exc))
    key = sha256((agent.model + ":" + digest).encode()).hexdigest()
    return read_resource("deepseek-macro:v3:" + key, request, ModelNote, None)


DECISION_KEY = "macro-ai-decision:market:v2"


class DecisionRun(BaseModel):
    status: Literal["available","unavailable"]
    checked_at: AwareDatetime
    refresh_after: AwareDatetime
    input_as_of: AwareDatetime
    judgement: ModelNote | None
    issue: str | None
    session: str | None = None
    input_version: str | None = None
