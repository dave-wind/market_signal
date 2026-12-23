((root,factory)=>{
  const views=factory(typeof UI==='undefined'?null:UI);
  if(typeof module==='object'&&module.exports)module.exports=views;else root.RatingHistory=views;
})(typeof window==='undefined'?globalThis:window,ui=>{
  'use strict';
  const {node,put,link,button,api,when,label,labels,grade,rating,details,ledger}=ui||{};
  const endpoint='/v1/research/rating-history';
  const slots={pre:'盘前版',close:'收盘版',query:'按需版'};
  const ruleStates={triggered:'反证已触发',not_triggered:'未触发',waiting:'等待后续观测',awaiting_report:'等待收盘核验',
    missing_data:'资料缺失',insufficient_window:'原评级窗口不足',text_only:'保留原文，条件未量化'};
  function falsifier(ctx,parent,revision,symbol){
    if(!revision)return;
    const box=details(parent,'自动核验这条反证'),body=put(box,'div');let loaded=false;
    box.addEventListener('toggle',async()=>{
      if(!box.open||loaded)return;loaded=true;
      try{
        const path='/v1/research/falsifiers/'+revision,params=new URLSearchParams({symbol});
        const result=await api(path+'?'+params,{signal:ctx.signal,force:ctx.force});if(!ctx.alive())return;
        body.replaceChildren();const row=result.checks[0];if(!row)return;
        const live=row.release_check,failedGate=live?.conditions.some(c=>c.status==='not_triggered');
        put(body,'strong',failedGate?'反证未触发 · 公布门槛不满足':ruleStates[row.status]||row.status);
        put(body,'p','行情截至 '+result.through+' · '+(row.cohort==='prospective'?'协议启用后发布':row.cohort==='historical'?'历史原文回看':'原文已保存'),'meta');
        if(row.registration_revision)put(body,'p','冻结规则版本 '+row.registration_revision+(row.registered_at?' · 登记于 '+when(row.registered_at):''),'meta');
        if(row.rule){
          for(const g of row.rule.gates)put(body,'p',g.series+' · '+({above:'高于',below:'低于',all_below:'同期各日均低于',all_above:'同期各日均高于',recover:'现货收复冻结的 UTC 前收',cross_above:'向上越过',cross_below:'向下越过',surprise_above:'实际减事前预期大于'})[g.op]+' '+g.threshold+' '+g.unit);
          put(body,'p',row.rule.symbol+' · '+row.rule.sessions+' 个交易日 · '+(row.rule.benchmarks.length?'相对 '+row.rule.benchmarks.join('、'):'绝对收益')+' · '+(row.rule.op==='above'?'严格高于 ':'严格低于 ')+(row.rule.threshold??0)+' '+row.rule.unit);
          if(row.due)put(body,'p','参考收盘 '+row.entry+' · 结果收盘 '+row.due,'meta');
          for(const v of row.returns||[])put(body,'p',(v.benchmark||'绝对收益')+'　'+ui.pct(v.value,row.rule.unit));
        }
        if(live)for(const c of live.conditions)put(body,'p','公布条件'+({met:'已满足',not_triggered:'未满足',missing_data:'缺依据'})[c.status]+' · 首次实际 '+(c.observation.value??'—')+' · 事实 '+c.observation.fact_id+' · 本机可见 '+when(c.observation.available_at)+' · '+(live.cohort==='historical'?'历史原文回看':'前瞻跟踪'),'meta');
        if(row.cohort||live){if(row.in_report!==false||live)params.set('report_revision',result.report_revision);if(live)params.set('release_revision',result.release_revision);const a=put(body,'a','本次核验依据 JSON');a.href=path+'?'+params;}
      }catch(e){if(ctx.alive()&&e.name!=='AbortError'){loaded=false;body.textContent=e.message;}}
    });
  }
  function historyPath(symbol,day,changes={}) {
    const query=new URLSearchParams({symbol,...changes});if(day)query.set('date',day);
    return '/history?'+query;
  }
  function geometry(index,value,count){return {x:88+index*616/Math.max(1,count-1),y:190-(value-1)*42.5};}
  function stepPaths(points){
    const paths=[];let previous=null,path='';
    points.forEach((point,index)=>{
      if(point.status!=='rated'||!Number.isInteger(point.grade)){if(path)paths.push(path);path='';previous=null;return;}
      const current=geometry(index,point.grade,points.length);
      if(previous&&previous.model===point.model_version)path+=' H'+current.x+' V'+current.y;
      else{if(path)paths.push(path);path='M'+current.x+','+current.y;}
      previous={...current,model:point.model_version};
    });
    if(path)paths.push(path);return paths;
  }
  function svgNode(parent,tag,attrs,text){
    const item=document.createElementNS('http://www.w3.org/2000/svg',tag);
    for(const [key,value] of Object.entries(attrs))item.setAttribute(key,String(value));
    if(text!=null)item.textContent=text;parent.append(item);return item;
  }
  function chart(parent,series,select,selectedDate){
    const scroll=put(parent,'div',null,'history-chart-scroll'),host=put(scroll,'div',null,'history-chart');
    const svg=svgNode(host,'svg',{viewBox:'0 0 720 230',role:'img','aria-label':series.name+'每日评级，缺失日期断开，模型换版断开'});
    for(let value=1;value<=5;value++){
      const y=geometry(0,value,1).y;
      svgNode(svg,'line',{x1:88,x2:704,y1:y,y2:y,class:'history-grid'});
      svgNode(svg,'text',{x:76,y:y+4,'text-anchor':'end',class:'history-axis'},labels(series)[value]);
    }
    for(const path of stepPaths(series.points))svgNode(svg,'path',{d:path,class:'history-step'});
    const stride=Math.max(1,Math.ceil(series.points.length/5));
    series.points.forEach((point,index)=>{
      const position=geometry(index,point.grade||1,series.points.length);
      if(index===0||index===series.points.length-1||index%stride===0)svgNode(svg,'text',{x:position.x,y:218,'text-anchor':'middle',class:'history-axis'},point.date.slice(5));
      if(point.status!=='rated')return;
      const control=button('',()=>select(point.date),'history-point');
      control.style.left=position.x/720*100+'%';control.style.top=position.y/230*100+'%';
      control.dataset.tone=point.grade;control.title=point.date+' · '+label(series,point.grade)+' · '+point.model_version;
      control.setAttribute('aria-label',control.title);
      if(point.date===selectedDate)control.setAttribute('aria-pressed','true');
      if(point.model_changed)control.classList.add('model-change');
      host.append(control);
    });
    if(!series.rated_days)put(parent,'p','当前范围尚无可绘制的评级档位，已有记录的资料不足状态仍可查看。','hint');
  }
  function legend(parent,scope='stock'){
    const box=put(parent,'div',null,'history-legend');
    for(let value=1;value<=5;value++){const item=put(box,'span',value+' '+label({scope},value));item.dataset.tone=value;}
    put(box,'span','— 无记录');put(box,'span','? 资料不足');
  }
  function subnav(parent,active){
    if(!['/history?mode=experiments','/history?mode=probabilities','/history?mode=replay'].includes(active))return;
    const bar=put(parent,'nav',null,'path-bar');bar.setAttribute('aria-label','实验工具');
    for(const [mode,text] of [['experiments','配对实验'],['probabilities','状态概率校准'],['replay','历史重算']]){
      const path='/history?mode='+mode,item=link(text,path);if(path===active)item.setAttribute('aria-current','page');bar.append(item);
    }
  }
  async function schedule(parent,ctx){
    const host=put(parent,'section',null,'panel');
    const bj=stamp=>stamp?new Date(stamp).toLocaleString('zh-CN',{timeZone:'Asia/Shanghai',hour12:false})+' 北京':'时间暂缺';
    try{
      const state=await api('/v1/research/rating-schedule',{signal:ctx.signal,force:ctx.force});if(!ctx.alive())return;
      const bar=put(host,'div',null,'bar');
      put(bar,'strong','每日自动研究 · '+(state.worker_online?'执行器在线':'等待执行器恢复'));
      if(state.trading_day){
        const trigger=button('更新今日研判',async()=>{
          const job=await ResearchJobs.submit('/v1/ratings?daily=true',trigger,'today-rating','今日研判');
          if(job&&job.status!=='succeeded'&&ctx.alive())ctx.reload();
        },'button');
        trigger.disabled=ResearchJobs.busy('today-rating');bar.append(trigger);
      }
      bar.append(link('超时补录 →','/history?mode=backfill','button'));
      put(host,'p','开盘后缺少今日研判时自动补做。常规收盘后 15 分钟开始正式收盘研判。','hint');
      if(state.analysis?.mode==='codex')put(host,'p','Codex 模式：自动准备并派发到绑定会话，校验回传后保存；应用未接通时保留等待状态，不回退其他模型。','hint');
      if(state.analysis?.mode==='deepseek')put(host,'p','DeepSeek API 模式：由后台执行，完成后写入每日评级矩阵。','hint');
      const names={waiting:'等待窗口',due:'等待入队',missed:'已错过窗口',queued:'已排队',running:'执行中',retry_wait:'等待重试',waiting_manual:'等待 Codex 接管',succeeded:'已保存',failed:'未完成'};
      const today=state.day_research;
      if(today){
        const line=put(host,'p',today.status==='succeeded'?'今日研判已保存 · '+bj(today.rating_published_at):'今日研判 · '+(names[today.status]||today.status));
        line.append(node('span',' · '),link(today.status==='succeeded'?'查看今日研判 →':'查看研判进度 →','/market'+(today.status==='succeeded'?'?revision='+today.result_revision:''),'text-link'));
      }
      put(host,'p',state.windows.length?state.windows.map(row=>(row.slot==='pre'?'盘前参考':slots[row.slot])+'：'+(row.slot==='pre'&&row.status==='missed'?'未生成':names[row.status]||row.status)).join(' · '):'纽约今日休市');
      put(host,'small','下次定时窗口 '+bj(state.next_run_at)+' · '+when(state.next_run_at)+' · 矩阵按纽约交易日期归档','meta');
      state.windows.filter(row=>row.error).forEach(row=>put(host,'p',slots[row.slot]+'：'+row.error,'job-error'));
    }catch(error){if(ctx.alive()&&error.name!=='AbortError')put(host,'p','自动研究状态暂不可用：'+error.message,'muted');}
  }
  function qualityLink(parent,day,revision,title){
    const ref=put(parent,'a',title+' · 版本 '+revision+'（JSON）');
    ref.href='/v1/research/price-quality?through='+encodeURIComponent(day)+'&revision='+revision;
  }
  function priceQuality(panel,ctx){
    const box=details(panel,'日线复权核验'),body=put(box,'div');
    let loaded=false;
    box.addEventListener('toggle',async()=>{
      if(!box.open||loaded)return;
      loaded=true;
      try{
        const {report,revision}=await api('/v1/research/price-quality',{signal:ctx.signal,force:ctx.force});
        if(!ctx.alive())return;
        body.replaceChildren();
        if(!report){put(body,'p','后台尚未保存日线核验。','muted');return;}
        const checks=Object.entries(report.checks),paired=checks.reduce((sum,[,r])=>sum+Object.keys(r.pairs).length,0);
        const comparable=checks.filter(([,r])=>r.vintage!=='insufficient_overlap').length;
        const status={clean:'覆盖完整',review:'有待复核项目',incomplete:'部分数据待补取'};
        const result={confirmed:'相符',unexplained:'因子变化待查',mismatch:'与公司行动不符',unverified:'资料不足'};
        const kind={dividend:'除息',split:'拆并股',factor:'复权因子'};
        const vintages={unchanged:'重叠价格一致',uniform_rebase:'等比例重定基',insufficient_overlap:'待积累对照',raw_revision:'原始价格有修订',return_revision:'收益路径有修订'};
        put(body,'p','截至 '+report.through+' 纽约常规收盘 · '+status[report.status]+' · 核验版本 '+revision,'meta');
        put(body,'p',checks.length+' 个标的 × '+report.sessions.length+' 个交易日，已配对 '+paired+' / '+(checks.length*report.sessions.length)+' 组未复权与前复权收盘价。','hint');
        put(body,'p','采集于 '+when(report.generated_at)+'，其中 '+comparable+' 个标的可与历史版本对照。后台在常规收盘 15 分钟后开始核验，缺项半小时后重试，重启会逐日补核。','hint');
        if(report.full_checked_at)put(body,'p','最近全量复核 '+when(report.full_checked_at)+' · 持续运行时每 6 小时复核行情修订。','meta');
        qualityLink(body,report.through,revision,'逐日收盘价与复权因子');
        body.append(ui.table(['标的','已配对','公司行动 / 因子变化','历史版本对照','数据缺口 / 隔离'],checks.map(([symbol,r])=>[
          symbol,Object.keys(r.pairs).length+' / '+report.sessions.length,
          r.findings.map(f=>f.day+' '+(kind[f.kind]||'组合行动')+' · '+result[f.result]).join('，')||'无待核对变动',
          vintages[r.vintage]+(r.changed_days.length?' · '+r.changed_days.join('，'):''),
          [r.source_gaps.length?'资料缺口 '+r.source_gaps.length:null,r.missing.length?'缺少配对 '+r.missing.length:null,
            Object.keys(r.rejected).length?'异常记录 '+Object.keys(r.rejected).length:null,r.blocked_days.length?'隔离收盘 '+r.blocked_days.length:null,
            r.blocked_edges.length?'隔离收益 '+r.blocked_edges.length:null,r.duplicates?'重复已合并 '+r.duplicates:null].filter(Boolean).join('，')||'—'])));
      }catch(error){
        if(ctx.alive()&&error.name!=='AbortError'){body.replaceChildren();put(body,'p','日线核验暂不可用，重新展开可重试。','muted');}
        loaded=false;
      }
    });
  }
  function showAcceptance(host,data){
    host.replaceChildren();
    if(!data)return;
    const status={tracking:'跟踪中',long_run:'已达标，进入长期运行',settings_changed:'当前执行配置与冻结口径不同'};
    put(host,'h3','稳定验收');
    put(host,'p',status[data.status]+' · '+data.model_version+' / '+data.model+' · 自 '+data.start+' 纽约交易日开始','meta');
    const w=data.delivery;
    put(host,'p','正式收盘 · '+w.on_time+' 次按时 / '+w.completed+' 个已结束窗口 · 门槛 '+w.required+' / '+w.length+
      (w.end?' · '+w.start+' 至 '+w.end:'')+(w.status==='passed'?' · 达标':' · 继续累计'));
    for(const [key,label] of [['entry','13801 首次建仓'],['rebalance','后续调仓']]){
      const p=data.paper[key],line=put(host,'p',label+' · ');
      const states={pending:'待实际成交账页',awaiting_restart:'成交与净值已复算，待重启复核',
        passed:'成交、净值与重启去重已核对',problem:'待处理'};
      line.append(node('span',states[p.status]));
      if(p.day){
        put(line,'span',' · '+p.day+' · '+p.fills+' 笔 · 净值 '+ui.number(p.nav_usd)+' 美元 · ');
        put(line,'a','账页 '+p.revision).href='/v1/research/paper-ledger?day='+p.day;
      }
      if(p.detail)put(line,'span',' · '+p.detail);
    }
    const states={pending:'待验证',awaiting_daily:'待日验证入库',incomplete:'到期结果不完整',
      awaiting_annual:'待全年汇总对账',passed:'已核对日验证和全年汇总'};
    host.append(link('9094 的全年汇总','/history?mode=annual&year=2026','text-link'));
    host.append(ui.table(['期限','到期收盘','已观察 / 目标','状态'],data.validation.map(h=>[
      h.horizon+' 日',h.due_date,h.observed+' / '+h.targets,states[h.status]])));
  }
  async function closeStability(parent,ctx){
    const host=put(parent,'section',null,'macro-model');
    put(host,'h3','模拟盘信号稳定性');
    try{
      const endpoint='/v1/research/stability?track_acceptance=true';
      const data=await api(endpoint,{signal:ctx.signal,force:ctx.force});if(!ctx.alive())return;
      const acceptance=put(host,'section',null,'window-audit');
      acceptance.id='stability-acceptance';
      showAcceptance(acceptance,data.acceptance);
      let timer;
      const refresh=async()=>{
        try{
          if(!document.hidden){
            const saved=await api(endpoint,{signal:ctx.signal,force:true});
            if(ctx.alive())showAcceptance(acceptance,saved.acceptance);
          }
        }catch(error){
          if(ctx.alive()&&error.name!=='AbortError')acceptance.textContent='稳定验收暂时无法刷新。';
        }
        finally{if(ctx.alive()&&!ctx.signal.aborted)timer=setTimeout(refresh,60000);}
      };
      timer=setTimeout(refresh,60000);
      ctx.signal.addEventListener('abort',()=>clearTimeout(timer),{once:true});
      const n=data.windows.length,ratio=n?'（'+(100*data.delivered/n).toFixed(1)+'%）':'';
      put(host,'p','按时交付 '+data.delivered+' / '+n+' 个收盘窗口'+ratio+' · 交付耗时中位数 '+
        (data.median_delay_minutes==null?'—':ui.number(data.median_delay_minutes)+' 分钟'));
      put(host,'p','从首个可追溯的正式收盘任务起，取最近 20 个已结束的纽约交易日窗口，截至 '+data.through+'。耗时从常规收盘后 15 分钟起算。','hint');
      const open=data.open_window;
      if(open){
        const line=put(host,'p',open.session+' 收盘窗口 · ');
        if(open.status==='delivered')line.append(link('评级 '+open.revision,'/market?revision='+open.revision),
          node('span',' 已就绪 · '+open.rated+' / '+open.targets+' 个标的有评级'));
        else line.append(node('span',open.status==='failed'?'执行失败':'等待交付'));
        line.append(node('span',' · 纽约午夜计入完整窗口统计'));
      }
      const rate=(count,total)=>total?count+' / '+total+'（'+(100*count/total).toFixed(1)+'%）':'暂无可比评级';
      host.append(ui.table(['模型','可比交易日对','评级档位保持','多空方向翻转'],data.grade_stability.map(r=>[
        [r.model_version,r.model,r.model_version===data.active_model?'当前版本':null].filter(Boolean).join(' · '),r.adjacent_day_pairs,
        rate(r.unchanged_grades,r.comparable_grades),rate(r.direction_reversals,r.comparable_grades)])));
      put(host,'p','比较连续两个交易日的同一标的，要求评级版本和已记录模型名相同。Codex 的会话别名只支持版本级观察。由看好转看淡或由看淡转看好计入翻转。','hint');
      const detail=details(host,'逐日交付与模拟信号');
      const states={delivered:'按时交付',late:'逾期交付',failed:'执行失败',missing_job:'缺任务',unverified:'未核实窗口内交付'};
      const windows=open?[...data.windows,open]:data.windows;
       detail.append(ui.table(['交易日','窗口结果','实际就绪','排队 / 等待接管 / 接管至入库','有评级 / 冻结标的','冻结依据','模拟输入','一日验证'],[...windows].reverse().map(w=>{
        let manifest=null;
        if(w.status==='delivered'){
          manifest=node('a','查看信号 JSON');
          manifest.href='/v1/research/paper-signals/'+w.session;
        }
        const status=w===open&&['missing_job','unverified'].includes(w.status)?'等待交付':states[w.status];
        const timing=[w.queue_seconds,w.handoff_wait_seconds,w.analysis_to_commit_seconds].map(v=>v==null?'—':Math.round(v)+' 秒').join(' / ');
         const h=w.one_day;
         const coverage=h?h.due_date+' · '+h.observed+' 已观察 / '+h.pending+' 待验证 / '+h.missing+' 缺数':
           w.status==='delivered'&&w.rated?'待日验证收录':'—';
        return [w.session,w.error_code?status+' · '+w.error_code:status,w.ready_at?when(w.ready_at):'—',timing,w.revision?w.rated+' / '+w.targets:'—',
           w.revision?link(String(w.revision),'/market?revision='+w.revision):'—',manifest,coverage];
      })));
      if(data.validation_through)put(detail,'p','一日验证取自同一收盘评级的冻结日验证，截至 '+data.validation_through+'。用于观察到期覆盖。','hint');
    }catch(error){if(ctx.alive()&&error.name!=='AbortError')put(host,'p','暂时无法读取收盘交付记录。','muted');}
  }
  async function validationView(ctx){
    ctx.setTitle('到期结果','验证');
    document.getElementById('page-description').textContent='核对正式信号交付、到期表现和价格基线。';
    ctx.root.replaceChildren();
    const panel=put(ctx.root,'section',null,'panel'),bar=put(panel,'div',null,'bar');
    put(bar,'h2','模型验证');
    bar.append(link('正式收盘与按需版对照','/history?mode=research','text-link'));
    const run=button('更新验证',()=>ResearchJobs.submit('/v1/research/validation',run,'validation','模型验证'),'button');
    run.dataset.job='validation';run.disabled=ResearchJobs.busy('validation');bar.append(run);
    put(panel,'p','每天收盘后，把当时的判断和实际走势对一遍。第 1、5 天先看进展，第 20 个交易日再看方向对不对。','hint');
    const market=put(panel,'div');
    SectorDiscovery.validation(ctx,panel);
    closeStability(panel,ctx);
    paperLedger(panel,ctx);
    priceQuality(panel,ctx);
    try{
      const data=await api('/v1/research/validation',{signal:ctx.signal,force:ctx.force});if(!ctx.alive())return;
      if(data.market_direction?.length){
        put(market,'h3','大盘方向看对了吗？');
        data.market_direction.forEach((line,i)=>put(market,'p',line,i===data.market_direction.length-1?'hint':''));
        put(market,'small','只看 '+data.plan.model_version+' 的正式收盘评级。下方统计还包括其他场次、板块和个股。','meta');
      }
      if(data.falsifier_audit){
        const audit=data.falsifier_audit,box=details(panel,'评级反证核验 · '+audit.through),counts={};
        for(const r of audit.checks){const group=r.cohort==='prospective'?'协议启用后发布':'历史原文回看';counts[group]??={};counts[group][r.status]=(counts[group][r.status]||0)+1;}
        put(box,'p',audit.protocol.basis,'hint');
        box.append(link('查看 4.1 反证回看、价格复核与风险跟踪','/history?mode=research'));
        box.append(ui.table(['样本','状态','条数'],Object.entries(counts).flatMap(([g,states])=>Object.entries(states).map(([k,n])=>[g,ruleStates[k]||k,n]))));
        for(const r of audit.checks.filter(r=>r.status==='triggered').slice(-8).reverse())
          box.append(link(r.symbol+' · 记录 '+r.source_revision,r.symbol==='US_MARKET'?'/market?revision='+r.source_revision:ResearchRouting.stockPath(r.symbol)+'?revision='+r.source_revision,'text-link'));
      }
      const prospective=data.summaries.filter(row=>row.cohort==='prospective'&&row.model_version===data.plan.model_version);
      const counts=horizon=>prospective.filter(row=>row.horizon===horizon).reduce((total,row)=>({observed:total.observed+row.observed,targets:total.targets==null||row.targets==null?null:total.targets+row.targets}),{observed:0,targets:0});
      const primary=counts(20),oneDay=counts(1);
      const stats=put(panel,'div',null,'metric-grid');
      for(const [title,value,detail] of [
        ['已保存的研判',data.frozen_editions,'覆盖 '+data.covered_symbols+' 个标的'],
        ['已核对 20 日结果',primary.observed+' / '+(primary.targets??'—'),'同一天同一标的只计一次'],
        ['已核对次日表现',oneDay.observed+' / '+(oneDay.targets??'—'),'每天收盘后更新'],
        ['模型比简单趋势更准吗','还不能确定','样本足够后，还要用新数据检验']]){
        const box=put(stats,'div',null,'panel');put(box,'span',title,'meta');put(box,'h3',value);put(box,'small',detail,'hint');
      }
      put(panel,'p',data.plan.model_version+' · 协议 '+data.plan.schema_version+' · 启用 '+when(data.plan.activated_at)+' · 行情截止 '+data.data_through,'meta');
      const revision=data.paper_closes?.[data.data_through];
      if(revision){
        const points=data.checkpoints.filter(r=>r.source_revision===revision&&r.horizon===1);
        const line=put(panel,'p','本次收盘登记 · ');
        line.append(link('评级 '+revision,'/market?revision='+revision));
        if(points.length)line.append(node('span',' · '+points.filter(p=>p.status==='awaiting_entry').length+' 条待入场 · 参考收盘 '+points[0].entry_date+' · 一日诊断到期 '+points[0].due_date));
      }
      if(data.price_quality_revision)qualityLink(panel,data.data_through,data.price_quality_revision,'本次验证引用的日线核验资料');
      if(data.prices_complete===false)put(panel,'p','部分收盘价暂缺，后台每 15 分钟补取，本日最多四轮；缺失结果不计分。','hint');
      const scopes={market:'市场',sector:'板块',stock:'个股'},cohorts={prospective:'协议启用后',historical:'既有历史'},statuses={
        diagnostic_only:'过程观察',insufficient_samples:'样本不足',no_clear_improvement:'未见明确改善',candidate_for_independent_test:'候选，需独立检验'};
      const percent=value=>value==null?'—':(100*value).toFixed(1)+'%';
      if(data.trend_disagreements){
        const prospective=data.trend_disagreements.filter(r=>r.prospective);
        const due=prospective.reduce((n,r)=>n+r.due,0),verified=prospective.reduce((n,r)=>n+r.verified,0);
        put(panel,'p','已登记模型的 20 日到期核验覆盖 · '+(due?verified+' / '+due+'（'+percent(verified/due)+'）':'尚无到期目标')+' · 行情截至 '+data.data_through,'meta');
        const box=details(panel,'模型与价格趋势反向时，谁判断正确');
        const rows=prospective.filter(r=>r.opposed);
        if(rows.length)box.append(ui.table(['模型 / 范围','反向 / 可比','模型对 / 趋势对','已判定日期数','等待 / 持平 / 缺价','最近反向评级'],rows.map(r=>[
          r.model_version+' · '+scopes[r.scope],r.opposed+' / '+r.comparable,r.model_wins+' / '+r.trend_wins,r.scored_dates,
          r.pending+' / '+r.flat+' / '+r.missing,link(r.latest_symbol,(r.latest_symbol==='US_MARKET'?'/market':ResearchRouting.stockPath(r.latest_symbol))+'?revision='+r.latest_revision)])));
        else put(box,'p','截至本次收盘验证，尚无已登记的反向配对。','muted');
        put(box,'p','只列有反向判断的前瞻样本，按原模型、标的、入场日去重。到期实际收益决定哪方判断正确，持平与缺价单列。','hint');
      }
      panel.append(ui.table(['模型 / 样本','范围 / 期限','已观察 / 日期数','AI / 价格基线命中','配对差异 95% 区间','同日排序 IC','证据状态'],data.summaries.map(row=>[
        row.model_version+' · '+cohorts[row.cohort],scopes[row.scope]+' · '+row.horizon+' 日',row.observed+' / '+row.entry_dates,
        percent(row.ai_directional_accuracy)+' / '+percent(row.price_baseline_accuracy),
        row.difference_ci95?row.difference_ci95.map(value=>(100*value).toFixed(1)).join(' 至 ')+' 个百分点':'—',ui.number(row.mean_rank_ic),statuses[row.evidence_status]])));
      put(panel,'p','20 日方向命中只统计 AI 与基线均有明确方向的配对样本。相同标的、入场日与模型去重；按日期做 20 日区块重采样。评级不是上涨概率。','hint');
      const macro=details(panel,'宏观条件下的表现 · 描述性关联');
      const names={core_pce_yoy_surprise:'核心 PCE 同比与预期之差',core_pce_mom_surprise:'核心 PCE 环比与预期之差',core_cpi_yoy_surprise:'核心 CPI 与预期之差',
        nonfarm_surprise:'非农与预期之差',unemployment_surprise:'失业率与预期之差',demand:'ISM 景气',orders:'ISM 新订单',employment:'ISM 就业',input_prices:'ISM 价格',rates:'美债利率',macro_alignment:'AI 宏观一致性'};
      const states={above_forecast:'高于预期',below_forecast:'低于预期',at_forecast:'符合预期',both_above_50:'均高于 50',both_below_50:'均低于 50',mixed_or_neutral:'分歧 / 中性',both_rising:'共同上行',both_falling:'共同下行',supports:'同向',conflicts:'冲突',mixed:'分歧'};
      const groups=data.condition_groups.filter(row=>row.horizon===20&&names[row.condition]&&!row.state.includes('unavailable'));
      macro.append(ui.table(['模型 / 样本','范围','冻结宏观条件','样本 / 日期数','20 日目标均值'],groups.map(row=>[
        row.model_version+' · '+cohorts[row.cohort],scopes[row.scope],names[row.condition]+' · '+(states[row.state]||row.state),row.observations+' / '+row.entry_dates,ui.pct(row.mean_result_pct,row.scope==='market'?'%':' 个百分点')])));
      if(!groups.length)put(macro,'p','尚无到期的 20 日条件分组。','muted');
      put(macro,'p','同一天的结果可能出现在多个分组里。它们只能说明哪些情况经常一起出现，无法证明因果。','hint');
      const recent=details(panel,'近期前瞻检查点');
      const checkpoints=data.checkpoints.filter(row=>row.prospective).slice(-60).reverse();
      const labels={awaiting_entry:'待入场基准',awaiting_outcome:'待到期',missing_data:'缺行情',diagnostic:'过程观察',supported:'方向获支持',contradicted:'方向未获支持',flat:'持平',neutral:'中性观察'};
      recent.append(ui.table(['标的 / 档位','入场日 / 期限','到期日','目标表现','检查状态','原始评级'],checkpoints.map(row=>[
        row.symbol+' · '+row.grade,row.entry_date+' / '+row.horizon+' 日',row.due_date,ui.pct(row.result_pct,row.scope==='market'?'%':' 个百分点'),labels[row.status],
        row.source_revision?link(String(row.source_revision),(row.symbol==='US_MARKET'?'/market':ResearchRouting.stockPath(row.symbol))+'?revision='+row.source_revision):'—'])));
      data.gaps.forEach(gap=>put(panel,'p',gap,'hint'));
    }catch(error){if(ctx.alive()&&error.name!=='AbortError')put(panel,'p','验证数据暂不可用：'+error.message+'。后台任务完成后刷新查看。','muted');}
  }

  function paperLedger(panel,ctx){
    const box=details(panel,'本地模拟组合'),body=put(box,'div');let loaded=false;
    box.addEventListener('toggle',async()=>{
      if(!box.open||loaded)return;loaded=true;
      try{
        const endpoint='/v1/research/paper-ledger',state=await api(endpoint,{signal:ctx.signal,force:true});
        if(!ctx.alive())return;
        body.replaceChildren();
        if(!state.policy){put(body,'p','本机尚未登记模拟组合协议。');return;}
        const p=state.policy;
        put(body,'p','这里模拟买卖个股和行业 ETF。SPY 用来比较同期表现，大盘评级本身不会触发买卖。');
        put(body,'p','研究模拟 · 初始 '+ui.number(p.initial_usd)+' 美元 · 登记于 '+when(p.activated_at),'meta');
        put(body,'p',p.rules);
        put(body,'p','再平衡单标的目标上限 '+(p.max_target_weight*100)+'% · 单边滑点 '+p.slippage_bp+' bp · 佣金 '+p.commission_bp+' bp · 收盘前 '+p.cutoff_minutes+' 分钟截止接收','hint');
        if(state.receipt){
          const r=state.receipt,n=Object.keys(r.weights||{}).length;
          const status=r.status!=='on_time'?'错过参考入场':
            !state.latest||state.latest.day<r.entry_close?'待执行':'已核算';
          const row=put(body,'p',null,'meta');
          row.append(link('评级 '+r.source_revision,'/market?revision='+r.source_revision),
            node('span',' · '+status+' · '+r.signal_ids.length+' 条信号 / '+n+' 个组合标的 · 参考收盘 '+r.entry_close));
          put(body,'p','接收时间 '+when(r.received_at),'hint');
        }
        if(state.gap)put(body,'p',state.gap.day+' · '+state.gap.reason,'job-warning');
        if(!state.latest){put(body,'p','等待登记后的首个实际收盘，净值和成交尚未生成。');return;}
        const date=put(put(body,'label','查看交易日 '),'input'),out=put(body,'div');date.type='date';date.value=state.latest.day;date.max=date.value;
        const precise=(value,digits)=>typeof value==='number'?value.toLocaleString('zh-CN',{maximumFractionDigits:digits}):'—';
        const render=d=>{
          out.replaceChildren();
          if(p.initial_usd>0&&Number.isFinite(d.nav_usd)&&Number.isFinite(d.benchmark_usd)){
            const gap=(d.nav_usd-d.benchmark_usd)/p.initial_usd*100;
            const comparison=Math.abs(gap)<0.005?'和同期 SPY 基本持平':(gap>0?'跑赢':'跑输')+'同期 SPY '+ui.number(Math.abs(gap))+' 个百分点';
            put(out,'p','截至 '+d.day+'，模拟组合扣费后累计收益 '+ui.pct(100*(d.nav_usd/p.initial_usd-1))+'，'+comparison+'。');
          }
          out.append(ui.table(['日期','模拟净值 · 美元','同期 SPY · 美元','扣费后超额','最大回撤','当日双边换手','累计成本 · 美元'],[[
            d.day,ui.number(d.nav_usd),ui.number(d.benchmark_usd),ui.pct((d.nav_usd-d.benchmark_usd)/p.initial_usd*100,' 个百分点'),ui.pct(d.max_drawdown_pct),ui.pct(d.turnover_pct),ui.number(d.total_cost_usd)]]));
          const audit=put(out,'p','现金 '+ui.number(d.cash_usd)+' 美元 · '+Object.keys(d.positions_usd).length+' 个模拟持有标的 · ','meta');
          put(audit,'a','行情核验 '+d.price_revision).href='/v1/research/price-quality?through='+d.day+'&revision='+d.price_revision;
          put(audit,'span',' · ');
          put(audit,'a','当日账页 JSON').href=endpoint+'?day='+d.day;
          if(d.fills.length){
            if(d.active_rating)put(out,'p',null,'meta').append(link('成交依据评级 '+d.active_rating,'/market?revision='+d.active_rating));
            out.append(ui.table(['标的','模拟方向','未复权收盘价','假设成交价','数量','佣金 / 滑点 · 美元'],d.fills.map(f=>[
              f.symbol,f.side==='buy'?'买入':'卖出',precise(f.reference_close,6),precise(f.simulated_price,6),
              precise(f.quantity,6),precise(f.commission_usd,4)+' / '+precise(f.slippage_usd,4)])));
          }
        };
        render(state.latest);
        date.onchange=async()=>{const value=date.value;if(!value)return;try{const d=await api(endpoint+'?day='+value,{signal:ctx.signal});if(ctx.alive()&&date.value===value)render(d);}
          catch(e){if(ctx.alive()&&date.value===value)out.textContent=e.message;}};
      }catch(e){if(ctx.alive()&&e.name!=='AbortError'){loaded=false;body.textContent=e.message;}}
    });
  }
  const backfillPath='/history?mode=backfill', backfillApi='/v1/research/rating-backfills';
  const historicalTime=value=>new Date(value).toLocaleString('zh-CN',{timeZone:'Asia/Shanghai',month:'2-digit',day:'2-digit',hour:'2-digit',minute:'2-digit',second:'2-digit',hour12:false});

  function backfillMatrix(ctx,reports){
    const panel=put(ctx.root,'section',null,'panel');
    put(panel,'h2','补录对照 · 未来 20 个交易日');
    put(panel,'p','大盘看 SPY 涨跌，其他标的看能否跑赢 SPY。点开评级就能看到原因和需要留意的变化。','hint');
    const cards=new Map();
    for(const entry of reports)for(const c of entry.report.cards){
      if(!cards.has(c.id))cards.set(c.id,{name:c.name,entries:{}});
      cards.get(c.id).entries[entry.period]=c;
    }
    const grid=put(panel,'div',null,'backfill-grid');
    const main=put(grid,'div',null,'backfill-list'),detail=put(grid,'section',null,'backfill-detail');
    const controls=[];
    function select(entry,c,control){
      for(const b of controls)b.setAttribute('aria-pressed',String(b===control));
      detail.replaceChildren();
      const {report,job}=entry;
      put(detail,'p',entry.label+' · 事后补录 #'+job.result_revision,'eyebrow');
      const title=put(detail,'div',null,'bar');put(title,'h2',c.name);title.append(grade(c));
      put(detail,'p',ui.ratingSentence(c)+(c.grade&&ui.alignment[c.macro_alignment]||''),'hint');
      for(const reason of c.reasons)put(detail,'p',reason,'backfill-reason');
      put(detail,'strong','什么情况会改变判断');
      put(detail,'p',c.falsifier,'backfill-reason');
      const audit=report.audit,code=c.id==='US_MARKET'?'SPY.US':c.id;
      const numbers=entry.verification?.observations?.[code];
      if(numbers){
        put(detail,'strong',audit.through+' · '+code+' 核验值');
        const cells=[['未复权 / 前复权收盘',numbers.raw_close+' / '+numbers.forward_close],
          ['20 / 63 日收益',ui.pct(numbers.return_20d)+' / '+ui.pct(numbers.return_63d)],
          ['距 63 日高点',ui.pct(numbers.drawdown_63d)]];
        const quote=numbers.quote;
        if(quote)cells.push([quote.session==='pre_market'?'冻结盘前报价':'冻结时段报价',ui.pct(quote.change_pct)+' · '+when(quote.as_of)]);
        detail.append(ui.table(['历史指标','当时数据'],cells));
        if(numbers.company_as_of)put(detail,'p','公司数据采集于 '+when(numbers.company_as_of),'meta');
      }
      put(detail,'p','日线截至 '+audit.through+' · 原始核验 #'+audit.revision+' · '+audit.checked+' 个代码 × '+audit.sessions+' 个交易日','meta');
      const quality=put(detail,'a','查看原日线核验 JSON','text-link');
      quality.href='/v1/research/price-quality?through='+audit.through+'&revision='+audit.revision;
      const refs=details(detail,'证据与版本');
      put(refs,'p','冻结于 '+historicalTime(report.frozen_at)+' · 生成于 '+historicalTime(report.generated_at)+' 北京时间','meta');
      put(refs,'p',report.source_version+' · '+report.model,'meta');
      for(const id of [...c.macro_evidence_ids,...c.event_evidence_ids,...c.research_evidence_ids])put(refs,'p',id,'meta');
      const raw=put(refs,'a','查看原始冻结包 #'+entry.source_revision,'text-link');
      raw.href='/v1/research/manual-analysis/'+report.task.source_job_id+'?compact=true';
      if(control&&window.innerWidth<=800)detail.scrollIntoView?.({block:'start'});
    }
    const order=s=>s==='US_MARKET'?0:s.startsWith('XL')?1:2;
    const rows=[...cards].sort(([a],[b])=>order(a)-order(b)||a.localeCompare(b)).map(([s,record])=>{
      const name=node('strong',record.name);put(name,'small',s,'ticker-label');
      return [name,...reports.map(entry=>{
        const c=record.entries[entry.period];if(!c)return '—';
        const cell=button(c.grade??'?',()=>select(entry,c,cell),'history-cell');
        cell.dataset.tone=c.grade??0;
        cell.setAttribute('aria-label',record.name+' '+entry.label+' '+label(c));
        controls.push(cell);return cell;
      })];
    });
    main.append(ui.table(['研究标的',...reports.map(x=>x.label)],rows));
    const last=reports.at(-1),market=last.report.cards.find(c=>c.id==='US_MARKET');
    select(last,market||last.report.cards[0],null);
    controls[reports.length-1]?.setAttribute('aria-pressed','true');
  }

  async function backfillView(ctx){
    const states={missing:'无超时冻结包',published:'已有正式研判',pending:'原任务或窗口尚未结束',available:'可补录',
      queued:'已排队',running:'补录中',retry_wait:'等待重试',succeeded:'已补录',failed:'补录未完成'};
    ctx.setTitle('超时补录','研判 / 日期与版本');
    document.getElementById('page-description').textContent='补录只用当时已经拿到的资料。结果按实际完成时间保存，不计入正式评级、成绩单或模拟组合。';
    const day=ctx.route.query.get('date');
    try{
      const data=await api(backfillApi+(day?'?day='+encodeURIComponent(day):''),{signal:ctx.signal,force:true});
      if(!ctx.alive())return;
      ctx.root.replaceChildren();
      const panel=put(ctx.root,'section',null,'panel'),head=put(panel,'div',null,'bar');
      put(head,'h2','选择纽约交易日');head.append(link('返回真实评级 →','/history','text-link'));
      const bar=put(panel,'div',null,'history-controls');
      const input=put(bar,'input');input.type='date';input.value=data.day;input.setAttribute('aria-label','补录交易日');
      const jump=day=>ctx.navigate(backfillPath+'&date='+day,{scroll:false});
      input.onchange=()=>{if(input.value)jump(input.value);};
      if(data.recent.length)selection(bar,'有超时记录',[['','选择日期'],...data.recent.map(d=>[d,d])],data.day,v=>{if(v)jump(v);});
      bar.append(button('刷新进度',ctx.reload));
      const ready=data.items.filter(x=>x.state==='available');
      async function submit(entry,btn){
        return ResearchJobs.submit(backfillApi+'?day='+data.day+'&period='+entry.period,btn,'backfill:'+data.day+':'+entry.period,entry.label+'补录');
      }
      const controls=[];
      if(ready.length>1){
        const all=button('补录全部缺失场次',async()=>{
          controls.forEach(b=>b.disabled=true);
          for(const entry of ready)await submit(entry,null);
          if(ctx.alive())ctx.reload();
        },'button primary');
        bar.append(all);controls.push(all);
      }
      if(data.automatic_since)put(panel,'p','自动补录自 '+historicalTime(data.automatic_since)+' 北京时间起生效。断网后自动重试，过了资料保存当天的北京午夜，只存档，不推送。','hint');
      put(panel,'p','每场使用首份超时冻结包，由本机 Codex 分批处理，可能消耗模型额度。日线按原核验版本复算，后续核验只供对照。','hint');
      const strip=put(panel,'div',null,'backfill-strip');
      for(const entry of data.items){
        const {state,job,report}=entry,box=put(strip,'div',null,'backfill-slot');
        const row=put(box,'div',null,'bar');
        put(row,'strong',entry.label);ui.chip(row,states[state],state==='succeeded'?'ok':'');
        if(job?.task?.automatic)put(box,'small','自动补录'+(state==='retry_wait'?' · 下次尝试 '+historicalTime(job.next_attempt_at)+' 北京':''),'meta');
        if(entry.source_revision)put(box,'small','原包 #'+entry.source_revision+(report?' · 补录 #'+job.result_revision:''),'meta');
        if(['available','failed'].includes(state)){
          const btn=button((state==='failed'?'重试':'补录')+entry.label,async()=>{
            controls.forEach(b=>b.disabled=true);
            await submit(entry,btn);if(ctx.alive())ctx.reload();
          });
          controls.push(btn);box.append(btn);
        }
        if(job&&['queued','running','retry_wait'].includes(state))put(box,'p',job.message,'hint');
        if(job?.error_message&&['failed','retry_wait'].includes(state))put(box,'p',job.error_message,'job-error');
        if(report){
          const a=report.audit;
          put(box,'p','原包 '+historicalTime(report.frozen_at)+' 北京\n补录 '+historicalTime(report.generated_at)+' 北京','backfill-clock');
          put(box,'p',a.through+' · 日线复算 '+a.checked+' 个代码 × '+a.sessions+' 日','hint');
          const check=entry.verification;
          const originalReview=check?.original_review??a.review;
          if(originalReview.length)put(box,'p','原包需复核 '+originalReview.join('、'),'job-warning');
          if(check?.status==='matched')put(box,'p','与同日最新核验 #'+check.revision+' 一致','backfill-good');
          if(check?.status==='unavailable')put(box,'p',check.message,'job-warning');
          if(check?.changed?.length)put(box,'p','后续日线有修订，补录仍用原包 · '+check.changed.join('、'),'job-warning');
          if(check?.review?.length)put(box,'p','最新日线需复核 · '+check.review.join('、'),'job-warning');
          for(const [s,counts] of Object.entries(check?.duplicates||{}))
            put(box,'p',s+' 同值重复已去重 · 原核验 '+counts[0]+' 条，最新 '+counts[1]+' 条','meta');
          if(a.gaps.length)put(box,'p',a.gaps.join(' · '),'job-warning');
        }
      }
      const reports=data.items.filter(x=>x.report);
      if(reports.length)backfillMatrix(ctx,reports);
      if(data.items.some(x=>['queued','running','retry_wait'].includes(x.state))){
        const timer=setTimeout(()=>{if(ctx.alive())ctx.reload();},12000);
        ctx.signal.addEventListener('abort',()=>clearTimeout(timer),{once:true});
      }
    }catch(error){if(ctx.alive()&&error.name!=='AbortError')ui.error(ctx.root,error.message,()=>ctx.navigate(backfillPath));}
  }

  async function replayView(ctx){
    const query=ctx.route.query,symbol=query.get('symbol')||'US_MARKET',days=query.get('replay_days')||'7';
    const change=values=>ctx.navigate(ResearchRouting.withQuery(ctx.route,{...values,mode:'replay'}),{scroll:false});
    ctx.root.replaceChildren();subnav(ctx.root,'/history?mode=replay');
    const panel=put(ctx.root,'section',null,'panel');put(panel,'h2','AI 历史重算');
    put(panel,'p','没有真实历史评级时，用历史日线和当时已入库的宏观证据逐日重算。结果独立保存，不补写“当时的预测”，不计入正式成绩单。','hint');
    const controls=put(panel,'div',null,'history-controls');
    selection(controls,'回看',[['7','7 个交易日'],['20','20 个交易日']],days,value=>change({replay_days:value}));
    const form=put(controls,'form'),input=put(form,'input');input.value=symbol;input.placeholder='US_MARKET 或 US.NVDA';input.setAttribute('aria-label','历史重算标的');
    const submit=put(form,'button','查看已存重算');submit.type='submit';
    form.onsubmit=event=>{event.preventDefault();try{const value=input.value.trim().toUpperCase();change({symbol:value==='US_MARKET'?value:ResearchRouting.symbol(value)});}catch(error){input.setCustomValidity(error.message);input.reportValidity();}};
    input.oninput=()=>input.setCustomValidity('');
    const params=new URLSearchParams({symbol,days});if(query.get('end'))params.set('end',query.get('end'));
    const generate=button('后台重算 '+days+' 个交易日',()=>ResearchJobs.submit('/v1/research/rating-replays?'+params,generate,'replay:'+symbol,'历史重算'),'button primary');
    panel.append(link('用原始冻结包补录超时场次 →',backfillPath,'text-link'));
    generate.dataset.job='replay:'+symbol;generate.disabled=ResearchJobs.busy(generate.dataset.job);panel.append(generate);
    put(panel,'p','每个有效交易日请求一次 AI，可能产生模型费用；默认只处理当前标的。未指定截止日时取最近已收盘的交易日。','hint');
    try{
      const mode=await api('/v1/research/rating-schedule',{signal:ctx.signal}).catch(()=>null);
      if(mode?.analysis?.mode==='codex'){
        generate.hidden=true;
        put(panel,'p','当前 Codex 模式可查看已有重算。7 日和 20 日批量重算仅支持 API 模式，超时场次请使用上方的冻结包补录。','hint');
      }
      const run=await api('/v1/research/rating-replays?'+params,{signal:ctx.signal,force:ctx.force});if(!ctx.alive())return;
      if(!run){put(panel,'p','此范围尚无已完成重算。','muted');return;}
      put(panel,'p',run.request.symbol+' · '+run.points[0].date+' 至 '+run.request.end+' · 重算于 '+when(run.generated_at)+' · '+run.model_version,'meta');
      const series={name:run.request.symbol,scope:run.request.symbol==='US_MARKET'?'market':'stock',rated_days:run.points.filter(point=>point.grade!=null).length,
        points:run.points.map(point=>({...point,status:point.grade==null?'unrated':'rated',model_version:run.model_version}))};
      legend(panel,series.scope);chart(panel,series,day=>change({date:day}),query.get('date'));
      const coverage={archived_macro_and_price:'历史宏观＋价格',price_only:'仅价格，宏观缺失',missing_prices:'日线不足'};
      panel.append(ui.table(['历史日期','重算档位','证据覆盖'],run.points.map(point=>[
        button(point.date,()=>change({date:point.date}),'text-link'),
        point.grade==null?'—':point.grade+' · '+label(series,point.grade),coverage[point.coverage]])));
      const point=run.points.find(item=>item.date===query.get('date'))||run.points.at(-1),detail=details(panel,point.date+' · 重算依据');
      point.reasons.forEach(reason=>put(detail,'p',reason));put(detail,'p','什么情况会改变判断　'+point.falsifier,'hint');
      const limits=details(panel,'重算边界与数据版本');run.limitations.forEach(value=>put(limits,'p',value,'hint'));
      put(limits,'p','日线存档版本 '+run.price_revision+'；所选日宏观版本 '+(point.macro_revision??'缺失'),'meta');
    }catch(error){if(ctx.alive()&&error.name!=='AbortError')put(panel,'p',error.message,'job-error');}
  }
  function matrix(parent,data,ctx){
    const wrap=put(parent,'div',null,'tablewrap history-matrix'),table=put(wrap,'table'),head=table.createTHead().insertRow();
    put(head,'th','研究标的');
    const dates=data.series[0]?.points||[];
    dates.forEach(point=>{const cell=put(head,'th',point.date.slice(5));if(!point.trading_day)cell.className='closed-day';});
    const body=table.createTBody();
    let category;
    const groups={market:'市场',sector:'行业板块',crypto:'加密板块',stock:'关注与个股'};
    data.series.forEach(series=>{
      const next=series.category||series.scope;
      if(next!==category){
        category=next;
        const row=body.insertRow();row.className='history-group';
        const heading=put(row,'th',groups[category]);heading.setAttribute('scope','rowgroup');
        const rest=row.insertCell();rest.setAttribute('colspan',dates.length);rest.setAttribute('aria-hidden','true');
      }
      const row=body.insertRow(),name=row.insertCell();
      name.append(link(series.name,historyPath(series.symbol,null,Object.fromEntries(ctx.route.query))));put(name,'small',series.symbol,'ticker-label');
      series.points.forEach(point=>{
        const cell=row.insertCell();
        if(point.status==='missing'){
          if(point.trading_day&&series.symbol==='US_MARKET'){
            const gap=link('—',backfillPath+'&date='+point.date,'history-missing');
            gap.title='查看 '+point.date+' 可补录场次';gap.setAttribute('aria-label',gap.title);cell.append(gap);
          }else put(cell,'span','—','history-missing');return;
        }
        const control=button(point.grade??'?',()=>ctx.navigate(ResearchRouting.withQuery(ctx.route,{symbol:series.symbol,date:point.date,end:data.end,revision:null}),{scroll:false}),'history-cell');
        control.dataset.tone=point.grade??0;control.title=point.date+' · '+label(series,point.grade)+' · '+point.model_version;
        control.setAttribute('aria-label',series.name+' '+control.title);cell.append(control);
      });
    });
    wrap.scrollLeft=wrap.scrollWidth;
  }
  function selection(parent,title,values,value,change){
    const label=put(parent,'label',title),select=put(label,'select');values.forEach(([key,text])=>select.append(new Option(text,key)));
    select.value=value;select.onchange=()=>change(select.value);return select;
  }
  async function dayDetail(ctx,parent,symbol,day,model){
    const host=put(parent,'section',null,'panel history-detail');put(host,'p','读取 '+day+' 的原始研究记录…','muted');
    try{
      const params=model?'?'+new URLSearchParams({model_version:model}):'';
      const data=await api(endpoint+'/'+encodeURIComponent(symbol)+'/'+day+params,{signal:ctx.signal,force:ctx.force});if(!ctx.alive())return;
      host.replaceChildren();put(host,'h2',day+' · 历史研判');
      if(!data.records.length){put(host,'p','这一天没有已存研判。没有用后来的行情补造观点。','muted');return;}
      const requested=ctx.route.query.get('revision');
      const selected=requested?data.records.find(record=>String(record.revision_id)===requested):data.records[0];
      if(!selected){put(host,'p','指定记录不属于该日期或模型，请核对链接中的日期与记录编号。','job-error');return;}
      const toolbar=put(host,'div',null,'view-toolbar');
      selection(toolbar,'当日记录',data.records.map(record=>[String(record.revision_id),when(record.available_at)+' · '+slots[record.slot]+' · '+record.model_version]),String(selected.revision_id),
        value=>ctx.navigate(ResearchRouting.withQuery(ctx.route,{revision:value}),{scroll:false}));
      toolbar.append(link(symbol==='US_MARKET'?'返回最新市场研判 →':'返回该标的最新研判 →',symbol==='US_MARKET'?'/market':ResearchRouting.stockPath(symbol),'text-link'));
      ledger(host,[
        {label:'研判发布',value:when(selected.published_at),note:slots[selected.slot]+' · '+selected.model_version+' · 记录 '+selected.revision_id,state:'ok'},
        {label:'首次入库',value:when(selected.first_seen_at),note:'本机首次取得该版本的时间',state:'ok'},
        {label:'资料截止',value:selected.source_session,note:'该版研判使用的日线收盘日',state:'ok'}
      ]);
      put(host,'p','本页只显示该版本的冻结判断与依据，不叠加当前行情。','hint');
      rating(host,selected.card);
      falsifier(ctx,host,selected.revision_id,symbol);
      const evidence=details(host,'查看当时使用的证据');let loaded=false;
      evidence.addEventListener('toggle',async()=>{
        if(!evidence.open||loaded)return;loaded=true;
        const body=put(evidence,'div');put(body,'p','正在核对原始版本…','muted');
        try{
          const book=await api(endpoint+'/revisions/'+selected.revision_id+'/'+encodeURIComponent(symbol),{signal:ctx.signal});if(!ctx.alive())return;
          body.replaceChildren();put(body,'p','历史原始版本 · '+book.model_version+' · '+when(book.published_at),'hint');
          const prices=book.evidence.prices?.[symbol==='US_MARKET'?'SPY.US':symbol];
          if(prices)body.append(ui.table(['当时价格依据','数值'],[['收盘',prices.close],['20 日收益',ui.pct(prices.return_20d)],['63 日收益',ui.pct(prices.return_63d)],['距 63 日高点',ui.pct(prices.drawdown_63d)]]));
          const macro=put(body,'div',null,'macro-model');showMacroModel(book.evidence.macro_assessment,macro);
          ResearchEvidenceViews.timeline(ctx,body,book.evidence.structured_events,symbol,selected.card.event_evidence_ids,book.evidence.as_of);
        }catch(error){if(ctx.alive()&&error.name!=='AbortError'){loaded=false;body.replaceChildren();put(body,'p',error.message,'muted');}}
      });
      put(host,'p',data.records.length+' 条实际存档 · 默认显示当日最后一条；保留其他日内版本。','hint');
    }catch(error){if(ctx.alive()&&error.name!=='AbortError')ui.error(host,error.message,ctx.reload);}
  }
  async function view(ctx){
    if(ctx.route.query.get('mode')==='briefings')return Briefings.view(ctx);
    if(ctx.route.query.get('mode')==='research')return ResearchRuns.view(ctx);
    if(['annual','storage'].includes(ctx.route.query.get('mode')))return ArchiveViews.view(ctx,ctx.route.query.get('mode'));
    if(['events','probabilities','experiments'].includes(ctx.route.query.get('mode')))return ResearchEvidenceViews.view(ctx,ctx.route.query.get('mode'));
    if(ctx.route.query.get('mode')==='validation')return validationView(ctx);
    if(ctx.route.query.get('mode')==='backfill')return backfillView(ctx);
    if(ctx.route.query.get('mode')==='replay')return replayView(ctx);
    const query=ctx.route.query,days=query.get('days')||'30',model=query.get('model')||'',scope=query.get('scope')||'',symbol=query.get('symbol');
    const change=values=>ctx.navigate(ResearchRouting.withQuery(ctx.route,values),{scroll:false});
    try{
      const params=new URLSearchParams({days});
      if(model)params.set('model_version',model);if(scope)params.set('scope',scope);if(symbol)params.set('symbol',symbol);if(query.get('end'))params.set('end',query.get('end'));
      const data=await api(endpoint+'?'+params,{signal:ctx.signal,force:ctx.force});if(!ctx.alive())return;
      ctx.root.replaceChildren();
      await schedule(ctx.root,ctx);if(!ctx.alive())return;
      const controls=put(ctx.root,'div',null,'history-controls');
      selection(controls,'范围',[['7','7 天'],['30','30 天'],['90','90 天'],['180','180 天']],days,value=>change({days:value,date:null,revision:null}));
      selection(controls,'模型',[['','当时模型（保留换版）'],...data.models.map(value=>[value,value])],model,value=>change({model:value,date:null,revision:null}));
      if(!symbol)selection(controls,'对象',[['','全部'],['market','市场'],['sector','行业板块'],['crypto','加密板块'],['stock','个股']],scope,value=>change({scope:value}));
      const form=put(controls,'form',null,'history-search'),input=put(form,'input');input.placeholder='输入代码，或 US_MARKET';input.value=symbol||'';input.setAttribute('aria-label','研究历史标的');
      const submit=put(form,'button','查看');submit.type='submit';
      form.onsubmit=event=>{event.preventDefault();let value=input.value.trim().toUpperCase();try{value=value==='US_MARKET'?value:ResearchRouting.symbol(value);change({symbol:value,scope:null,date:null,revision:null});}catch(error){input.setCustomValidity(error.message);input.reportValidity();}};
      input.oninput=()=>input.setCustomValidity('');
      put(ctx.root,'p',data.start+' 至 '+data.end+' · 纽约首次可见日期 · 每日最后一条记录 · '+data.series.length+' 个已记录标的','meta');
      if(data.pending_revisions||data.index_issues)put(ctx.root,'p',data.pending_revisions+' 份存档待同步，'+data.index_issues+' 份未纳入索引。','hint');
      if(!data.series.length){const empty=put(ctx.root,'div',null,'empty-state');put(empty,'h2','当前范围没有真实研究记录');put(empty,'p','首次研判之后的记录会持续积累，没有记录的日期保持为空。','muted');empty.append(link('查看全部已记录标的','/history'));return;}
      if(!symbol){
        const panel=put(ctx.root,'section',null,'panel');const bar=put(panel,'div',null,'bar');put(bar,'h2','每日评级矩阵');put(bar,'span','点击有记录的日期查看依据','meta');
        legend(panel);matrix(panel,data,ctx);
        if(data.series.some(row=>row.category==='crypto'))put(panel,'p','加密板块以 IBIT、ETHA 现货信托为代理，沿用 20 个美股交易日相对 SPY 的评级与验证；接入前的日期留空。','hint');
        put(panel,'p','市场评价绝对环境，板块与个股评价相对 SPY 的表现；档位不表示上涨概率。','hint');
      }else{
        const series=data.series[0],panel=put(ctx.root,'section',null,'panel');
        const bar=put(panel,'div',null,'bar');put(bar,'h2',series.name+' · '+series.symbol);bar.append(link('全部标的',ResearchRouting.withQuery(ctx.route,{symbol:null,date:null,revision:null})));
        legend(panel,series.scope);
        const selectedDay=query.get('date')||[...series.points].reverse().find(point=>point.status!=='missing')?.date;
        chart(panel,series,day=>change({date:day,end:data.end,revision:null}),selectedDay);
        const chosenPoint=series.points.find(point=>point.date===selectedDay);
        if(chosenPoint?.model_changed)put(panel,'p','所选日期发生模型换版，保留原版观点，不计算跨版本调档幅度。','hint');
        else if(chosenPoint?.grade_change!=null)put(panel,'p','较 '+chosenPoint.previous_date+' 上次记录，'+
          (chosenPoint.grade_change===0?'评级维持':chosenPoint.grade_change>0?'上调 '+chosenPoint.grade_change+' 档':'下调 '+Math.abs(chosenPoint.grade_change)+' 档'),'hint');
        put(panel,'p',series.recorded_days+' 天有研究记录 · '+series.rated_days+' 天有评级 · 缺失与模型换版处断开 · 档位不表示上涨概率','hint');
        const dates=put(panel,'div',null,'history-days');
        series.points.filter(point=>point.status!=='missing').reverse().forEach(point=>{
          const control=button(point.date+' · '+label(series,point.grade)+(point.model_changed?' · 换版':''),()=>change({date:point.date,end:data.end,revision:null}),'history-day');
          if(point.date===selectedDay)control.setAttribute('aria-pressed','true');dates.append(control);
        });
        if(selectedDay)await dayDetail(ctx,ctx.root,symbol,selectedDay,model);
      }
      if(ctx.alive())put(ctx.root,'p','同一天保留盘前、收盘和按需记录。旧模型观点按原版展示，跨模型不计算调档幅度；表现验证继续使用原有冻结口径。','hint');
    }catch(error){if(ctx.alive()&&error.name!=='AbortError')ui.error(ctx.root,error.message,ctx.reload);}
  }
  return {view,subnav,stepPaths,falsifier};
});
