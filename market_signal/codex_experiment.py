"""Isolated, text-only Codex inference for preregistered experiments."""
import asyncio
from datetime import datetime, timezone
from hashlib import sha256
import json
import os
import shutil
import tempfile
from time import monotonic

from .analysis_control import settings
from .resource_store import ResourceUnavailable


class CodexConnectionError(ResourceUnavailable):
    """The local session or its model transport did not complete the request."""


async def _session(bound, model, instructions, packet, receipts):
    cli=shutil.which('codex')
    if not cli:raise ResourceUnavailable('本机未找到 Codex。')
    needed={'PATH','HOME','USERPROFILE','HOMEDRIVE','HOMEPATH','SYSTEMROOT','WINDIR','COMSPEC','TEMP','TMP','TMPDIR',
            'APPDATA','LOCALAPPDATA','CODEX_HOME','HTTP_PROXY','HTTPS_PROXY','ALL_PROXY','NO_PROXY','SSL_CERT_FILE','SSL_CERT_DIR'}
    env={k:v for k,v in os.environ.items() if k.upper() in needed}
    flags=[arg for feature in ('apps','plugins','hooks','memories','shell_tool','unified_exec','browser_use','multi_agent')
           for arg in ('--disable',feature)]
    with tempfile.TemporaryDirectory(prefix='market-research-') as directory:
        proc=await asyncio.create_subprocess_exec(cli,'app-server','--stdio',*flags,'-c','web_search="disabled"',
            '-c','forced_login_method="chatgpt"','-c','mcp_servers={}',cwd=directory,env=env,
            stdin=asyncio.subprocess.PIPE,stdout=asyncio.subprocess.PIPE,stderr=asyncio.subprocess.DEVNULL,
            limit=8*1024*1024,creationflags=0x08000000 if os.name=='nt' else 0)
        sequence=0
        async def send(message):
            proc.stdin.write(json.dumps(message,ensure_ascii=False).encode()+b'\n')
            await proc.stdin.drain()
        async def receive():
            line=await proc.stdout.readline()
            if not line:raise CodexConnectionError('本机 Codex 连接已结束。')
            event=json.loads(line)
            if 'method' in event and 'id' in event:raise ResourceUnavailable('实验不接受外部工具或交互请求。')
            if event.get('method')=='model/rerouted':raise ResourceUnavailable('实验引擎已切换。')
            if event.get('method') in ('item/started','item/completed'):
                if event['params']['item']['type'] not in ('userMessage','agentMessage','reasoning'):
                    raise ResourceUnavailable('隔离实验出现非文本操作。')
            return event
        async def rpc(method,params):
            nonlocal sequence
            sequence+=1
            await send({'id':sequence,'method':method,'params':params})
            while True:
                msg=await receive()
                if msg.get('id')==sequence:
                    if 'error' in msg:
                        if method in ('thread/start','turn/start'):
                            raise CodexConnectionError('本机 Codex 未能启动模型请求。')
                        raise ResourceUnavailable('本机 Codex 未完成 '+method+'。')
                    return msg['result']
        try:
            await rpc('initialize',{'clientInfo':{'name':'market-research','version':'1.0'},'capabilities':{'experimentalApi':True}})
            await send({'method':'initialized'})
            account=await rpc('account/read',{'refreshToken':False})
            if (account.get('account') or {}).get('type') not in ('chatgpt','chatgptAuthTokens'):
                raise ResourceUnavailable('实验需要已登录的本机 Codex 会话。')
            if model is None:
                info=await rpc('thread/read',{'threadId':bound,'includeTurns':False})
                chosen=info['thread'].get('model')
                if not chosen:raise ResourceUnavailable('无法核实绑定会话的模型。')
                return chosen

            founded=await rpc('thread/start',{'model':model,'modelProvider':'openai','allowProviderModelFallback':False,
                'ephemeral':True,'cwd':directory,'approvalPolicy':'never','sandbox':'read-only',
                'environments':[],'runtimeWorkspaceRoots':[],'selectedCapabilityRoots':[],
                'baseInstructions':'只根据本次提供的冻结数据进行金融研究。只输出符合契约的 JSON。禁止访问文件、网络、账户和任何工具。'})
            thread=founded['thread']; identity=thread['id']
            if (not thread.get('ephemeral') or thread.get('parentThreadId') or thread.get('forkedFromId') or
                    founded.get('model')!=model or founded.get('modelProvider')!='openai'):
                raise ResourceUnavailable('无法核实隔离会话或登记模型。')
            started=monotonic(); began=datetime.now(timezone.utc).isoformat()
            result=await rpc('turn/start',{'threadId':identity,'model':model,'effort':'medium','environments':[],
                'input':[{'type':'text','text':instructions+'\n冻结数据 JSON\n'+packet}]})
            turn=result['turn']['id'];answer=None
            while True:
                msg=await receive();method=msg.get('method');data=msg.get('params',{})
                if data.get('threadId')!=identity:continue
                if method=='item/completed' and data.get('turnId')==turn:
                    item=data['item']
                    if item['type']=='agentMessage':answer=item['text']
                if method=='turn/completed' and data['turn']['id']==turn:
                    if data['turn']['status']!='completed':
                        raise CodexConnectionError('隔离实验请求中断。')
                    if not answer:
                        raise ResourceUnavailable('隔离实验未返回完整答案。')
                    receipts.append({'model':model,'provider':'openai','thread_id':identity,'turn_id':turn,'ephemeral':True,
                        'effort':'medium','started_at':began,'elapsed_seconds':monotonic()-started,
                        'prompt_sha256':sha256(instructions.encode()).hexdigest(),'input_sha256':sha256(packet.encode()).hexdigest()})
                    return model,answer
        finally:
            if proc.returncode is None:
                proc.kill()
            await proc.wait()


def _run(model=None,instructions='',packet='',receipts=None):
    cfg=settings()
    if cfg.mode!='codex' or not cfg.codex_thread:raise ResourceUnavailable('当前未绑定 Codex 研究会话。')
    try:
        return asyncio.run(asyncio.wait_for(_session(str(cfg.codex_thread),model,instructions,packet,receipts),
                                            timeout=260 if model else 20))
    except OSError as exc:
        raise CodexConnectionError('本机 Codex 连接中断或超时（'+type(exc).__name__+'）。') from None
    except (ValueError,KeyError) as exc:
        raise ResourceUnavailable('本机 Codex 实验连接或响应无效（'+type(exc).__name__+'）。') from None


def bound_model():
    return _run()


def request_for(receipts):
    def request(agent,instructions,packet,max_tokens,**kwargs):
        return _run(agent.model,instructions,packet,receipts)
    return request
