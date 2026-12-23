(() => {
  'use strict';
  const {node,put,link,button,api,when,invalidate}=UI;
  const active=new Set(['queued','running','retry_wait','waiting_manual']);
  const names={queued:'已排队',running:'执行中',retry_wait:'等待重试',waiting_manual:'等待 Codex 接管',succeeded:'已完成',failed:'未完成'};
  const records=new Map(),submitting=new Set(),submitted=new Set();
  let options,timer,polling=false,online=false,first=true;
  const replay=job=>job.task?.kind==='history_replay';
  const macroReview=job=>job.task?.kind==='macro-review';
  const validation=job=>job.task?.kind==='validation';
  const researchNames={'rating-backfill':'历史补录','sector-brief':'美股综合简报','research-run':'联合研判','event-study':'事件研究','experiment':'模型对照','minute-coverage':'分钟覆盖核验','turning-points':'短线趋势采集'};
  const research=job=>job.task?.kind in researchNames;
  const maintenance=job=>['annual','archive'].includes(job.task?.kind);
  const taskName=job=>macroReview(job)?(job.task.origin==='verification'?'经济发布联动核验':'经济发布联动复评'):maintenance(job)?(job.task.kind==='annual'?'全年汇总':'存储归档'):research(job)?researchNames[job.task.kind]:validation(job)?'模型验证':replay(job)?job.symbol+'历史重算':(job.scope==='market'?'美股市场':job.symbol)+'研判';
  const targetPath=job=>job.task?.kind==='rating-backfill'?'/history?mode=backfill&date='+job.task.day:job.task?.kind==='sector-brief'?'/history?mode=briefings&job='+job.id:job.task?.kind==='research-run'?'/history?mode=research&job='+job.id:job.task?.kind==='turning-points'?'/market':maintenance(job)?'/history?mode='+(job.task.kind==='annual'?'annual&year='+job.task.year:'storage'):research(job)?'/history?mode='+(job.task.kind==='experiment'?'experiments':'events'):validation(job)?'/history?mode=validation':replay(job)?'/history?'+new URLSearchParams({mode:'replay',symbol:job.symbol,replay_days:job.task.days,end:job.task.end}):(job.scope==='market'?'/market':ResearchRouting.stockPath(job.symbol))+(job.status==='succeeded'&&job.result_revision?'?revision='+job.result_revision:'');
  const jobKey=job=>job.task?.kind==='rating-backfill'?'backfill:'+job.task.day+':'+job.task.period:maintenance(job)?(job.task.kind==='annual'?'annual:'+job.task.year:'archive'):research(job)?'research:'+job.task.kind+(job.task.experiment_id?':'+job.task.experiment_id:''):validation(job)?'validation':replay(job)?'replay:'+job.symbol:job.scope==='market'?'market-rating':'rating:'+job.symbol;
  const latest=(symbol,revision)=>[...records.values()].filter(job=>job.symbol===symbol&&(!job.task||macroReview(job)||job.task.kind==='news-review')&&
    (!revision||job.status!=='succeeded'||job.result_revision===Number(revision))).sort((a,b)=>new Date(b.created_at)-new Date(a.created_at))[0];
  function busy(key){return submitting.has(key)||[...records.values()].some(job=>jobKey(job)===key&&active.has(job.status));}
  function setPanelOpen(open){
    document.getElementById('job-panel').hidden=!open;
    document.getElementById('toggle-jobs').setAttribute('aria-expanded',String(open));
  }
  function completed(job){
    if(research(job)||maintenance(job))invalidate('/v1/research/');else if(validation(job)){invalidate('/v1/research/validation');invalidate('/v1/ratings/daily-review');}
    else if(replay(job))invalidate('/v1/research/rating-replays');else{invalidate('/v1/ratings');invalidate('/v1/research/rating-history');}
    options.complete(job);
  }
  function display(host,job,compact=false) {
    host.replaceChildren();host.dataset.state=job.status;
    const title=put(host,'div',null,'bar');
    put(title,'strong',(macroReview(job)?taskName(job):maintenance(job)?taskName(job):research(job)?researchNames[job.task.kind]:validation(job)?'模型验证':job.scope==='market'?'美股市场':job.symbol)+(replay(job)?' · 历史重算':'')+' · '+names[job.status]);
    if(!compact)title.append(link('打开研究 →',targetPath(job),'text-link'));
    put(host,'p',job.message,'job-message');
    if(job.status==='waiting_manual')put(host,'p',job.result_key?.startsWith('codex-claim/')?'等待绑定会话领取，领取时冻结当前收盘依据。':'资料已冻结，等待绑定 Codex 会话校验回传。','hint');
    if(active.has(job.status)&&job.status!=='waiting_manual'){
      const progress=put(host,'progress');progress.max=100;progress.value=job.progress;progress.setAttribute('aria-label','研判执行阶段');
      if(!online)put(host,'p','执行器心跳暂缺，任务已保存在数据库，正在等待恢复。','job-warning');
    }
    const automatic=job.task?.kind==='rating-backfill'&&job.task.automatic;
    const attempts=automatic?'自动补录 · 已尝试 '+job.attempt+' 次':'第 '+job.attempt+'/'+job.max_attempts+' 次';
    put(host,'small','任务 '+job.id.slice(0,8)+' · '+attempts+' · '+when(job.updated_at),'job-meta');
    if(automatic&&job.status==='retry_wait')put(host,'p','下次尝试 '+when(job.next_attempt_at),'hint');
    if(job.error_message&&(job.status==='failed'||job.status==='retry_wait'))put(host,'p',job.error_message,'job-error');
    if(!job.task&&job.scope==='market'&&job.error_code==='manual_expired')
      host.append(link('查看历史补录 →','/history?mode=backfill&date='+job.request_day,'text-link'));
    else if(job.status==='failed')host.append(button('重试研判',event=>submit('/v1/analysis-jobs/'+job.id+'/retry',event?.currentTarget,null,'重试研判')));
  }
  function render(){
    const items=[...records.values()].sort((a,b)=>(active.has(b.status)-active.has(a.status))||(new Date(b.created_at)-new Date(a.created_at)));
    const count=items.filter(job=>active.has(job.status)).length;
    const toggle=document.getElementById('toggle-jobs');toggle.textContent='研判任务'+(count?' · '+count+' 进行中':'');
    const worker=document.getElementById('job-worker');worker.textContent=online?'执行器在线 · 任务与结果持久保存在数据库':'执行器心跳暂缺 · 已提交任务会保留';
    const list=document.getElementById('job-list');list.replaceChildren();
    if(!items.length)put(list,'p','暂无研判任务。浏览已有评级不会提交新任务。','muted');
    items.slice(0,12).forEach(job=>display(put(list,'article',null,'job-item'),job));
    if(items.length>12)put(list,'p','显示最近 '+Math.min(12,items.length)+' / '+items.length+' 项，优先展示进行中的任务；标的页可查看对应任务。','hint');
    document.querySelectorAll('[data-job-target]').forEach(host=>{
      const job=latest(host.dataset.jobTarget,host.dataset.jobRevision);host.hidden=!job;if(job)display(host,job,true);
    });
    document.querySelectorAll('[data-job]').forEach(control=>{
      if(control.dataset.job.startsWith('annual:')||control.dataset.job.startsWith('rating:')||control.dataset.job.startsWith('replay:')||control.dataset.job.startsWith('research:')||['market-rating','validation','archive'].includes(control.dataset.job)){
        control.disabled=busy(control.dataset.job);
        control.dataset.label=control.dataset.label||control.textContent;
        control.textContent=control.disabled?'研判进行中':control.dataset.label;
      }
    });
  }
  async function refresh(){
    if(polling)return;polling=true;
    try{
      const board=await api('/v1/analysis-jobs?limit=50',{force:true});online=board.worker_online;
      for(const job of board.jobs){
        const old=records.get(job.id);records.set(job.id,job);
        const arrived=!old&&(macroReview(job)||validation(job)||['annual','news-review'].includes(job.task?.kind));
        if((!first||submitted.has(job.id))&&(active.has(old?.status)||arrived)&&!active.has(job.status)){
          if(job.status==='succeeded')completed(job);
          const destination=new URL(targetPath(job),location.href);
          const viewing=location.pathname===destination.pathname&&new URLSearchParams(location.search).get('mode')===destination.searchParams.get('mode');
          if(job.status==='failed'||submitted.has(job.id)||viewing||!job.task||macroReview(job))
            options.announce(taskName(job)+(job.status==='succeeded'?'已完成。':'未完成，请查看任务原因。'),targetPath(job));
        }
      }
      const visible=new Set(board.jobs.map(job=>job.id));
      for(const [id,job] of records)if(!active.has(job.status)&&!visible.has(id)){records.delete(id);submitted.delete(id);}
      first=false;render();
      if(board.analysis)document.getElementById('job-worker').textContent+=' · 分析方式：'+(board.analysis.mode==='codex'?'当前 Codex 手动分析':'DeepSeek API')+(board.analysis.restart_required?'（配置已改，等待重启生效）':'');
    }catch(error){document.getElementById('job-worker').textContent='任务状态暂时无法读取，稍后自动重试。';}
    finally{
      polling=false;clearTimeout(timer);
      timer=setTimeout(refresh,[...records.values()].some(job=>active.has(job.status))?2000:10000);
    }
  }
  async function submit(url,control,key,label,body){
    if(key&&busy(key))return;
    if(key)submitting.add(key);if(control)control.disabled=true;
    options.announce('正在提交'+label+'任务…');
    try{
      const response=await api(url,{method:'POST',body});
      const job=url==='/v1/research/analyze'?response.job:response;
      if(!job?.id)throw Error('未收到有效任务编号。');
      records.set(job.id,job);submitted.add(job.id);
      if(job.status==='succeeded'){completed(job);options.announce(taskName(job)+'已完成，已复用保存结果。',targetPath(job));}
      else if(job.status==='failed')options.announce(taskName(job)+'已有未完成记录，请查看原因后重试。',targetPath(job));
      else options.announce('任务已保存，后台执行中。可以切页或刷新后查看进度。',targetPath(job));
      setPanelOpen(job.status!=='succeeded');
      render();await refresh();
      return job;
    }catch(error){options.announce('任务未能提交。'+error.message);}
    finally{if(key)submitting.delete(key);if(control)control.disabled=key?busy(key):false;render();}
  }
  function mount(parent,symbol,revision){
    const host=put(parent,'div',null,'job-status');host.dataset.jobTarget=symbol;
    if(revision)host.dataset.jobRevision=revision;
    const job=latest(symbol,revision);host.hidden=!job;if(job)display(host,job,true);
  }
  function start(callbacks){
    options=callbacks;
    const toggle=document.getElementById('toggle-jobs');
    toggle.addEventListener('click',()=>setPanelOpen(document.getElementById('job-panel').hidden));
    refresh();
  }
  window.ResearchJobs={start,submit,mount,busy,refresh,targetPath,closePanel:()=>setPanelOpen(false)};
})();
