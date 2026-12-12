"""Two explicit analysis modes. Codex is a human-driven handoff, never a remote API."""
from typing import Literal
import os
from uuid import UUID

from pydantic import BaseModel, ConfigDict

from .market_context import ROOT
from .resource_store import ResourceUnavailable


def vendor_environment():
    """Public-data tools and Codex handoffs do not need the web service's secrets."""
    sensitive=('MARKET_SIGNAL_DB_', 'MARKET_SIGNAL_FEISHU_', 'LONGBRIDGE_APP_', 'LONGPORT_APP_',
               'FUTU_', 'DEEPSEEK_', 'MARKET_SIGNAL_DEEPSEEK_', 'OPENAI_API_KEY')
    names={'LONGBRIDGE_ACCESS_TOKEN','LONGPORT_ACCESS_TOKEN','WEREAD_API_KEY','MARKET_SIGNAL_CREDENTIAL_KEY'}
    return {k:v for k,v in os.environ.items() if k.upper() not in names and not k.upper().startswith(sensitive)}


class Settings(BaseModel):
    model_config=ConfigDict(extra='forbid')
    mode: Literal['codex','deepseek'] = 'codex'
    codex_thread: UUID | None = None


class ManualAnalysisRequired(ResourceUnavailable):
    pass


def settings():
    try:
        mode=os.getenv('MARKET_SIGNAL_ANALYSIS_MODE')
        if mode=='deepseek':return Settings(mode='deepseek')
        path=ROOT/'config/analysis.json'
        current=Settings.model_validate_json(path.read_bytes()) if path.exists() else Settings()
        return Settings(mode=mode,codex_thread=current.codex_thread) if mode is not None else current
    except (OSError,ValueError):
        raise ResourceUnavailable('分析模式配置无效，请检查 config/analysis.json。') from None


def version(mode=None):
    return 'us-ratings/3.4.0' if (mode or settings().mode)=='codex' else 'us-ratings/3.2.4'


def status():
    from . import ratings
    config=settings();mode=config.mode
    return {'mode':mode,'options':[{'id':'codex','label':'当前 Codex 手动分析'},
                                  {'id':'deepseek','label':'DeepSeek API'}],
            'api_enabled':mode=='deepseek','codex_bound':config.codex_thread is not None,'model_version':ratings.VERSION,
            'restart_required':ratings.VERSION!=version(mode)}


def require_codex():
    from . import ratings
    if settings().mode!='codex':raise ValueError('当前配置使用 DeepSeek API，请先切换分析模式。')
    if ratings.VERSION!=version('codex'):raise ResourceUnavailable('分析配置已变更，请重启服务后接管。')
