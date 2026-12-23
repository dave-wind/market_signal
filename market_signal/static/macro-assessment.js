(() => {
const put=UI.put;
function macroTable(parent, headers, rows) {
  const wrap=put(parent,'div','');wrap.className='tablewrap';
  const table=put(wrap,'table',''),head=put(table,'tr','');
  headers.forEach(value=>put(head,'th',value));
  rows.forEach(values=>{
    const row=put(table,'tr','');
    values.forEach(value=>put(row,'td',value));
  });
}
function showMacroModel(model, box) {
  box.replaceChildren();
  if(!model){put(box,'p','本版宏观条件暂缺。');return;}
  if(model.as_of)put(box,'p','本次宏观依据更新于 '+UI.when(model.as_of)+(model.revision_id?' · 版本 '+model.revision_id:''),'meta');
  const financial=model.financial_conditions;
  const labels={risk_on:'短中期同向走强',pullback:'中期走强、短期回落',recovery:'中期走弱、短期修复',risk_off:'短中期同向走弱'};
  put(box,'p',financial?.summary || '跨资产观测暂缺，宏观发布仍可单独核对。');
  const dates='经济发布按各自公布时间；跨资产日终 '+(financial?.session_date || '暂缺')+
    '；价格状态 '+(model.market_state?.through || '暂缺');
  put(box,'p',dates).className='meta';
  const channels=put(box,'div','');channels.className='macro-channels';
  const descriptions=[
    ['经济增长','制造业 '+model.conditions.manufacturing+'；服务业 '+model.conditions.services],
    ['通胀与能源',model.conditions.inflation+'。'+(financial?.channels.energy || '能源观测暂缺')],
    ['利率与金融条件',(financial?.channels.rates || '国债观测暂缺')+'。'+model.conditions.policy],
    ['风险偏好与对照',financial?.channels.risk_appetite || '指数与 VIX 观测暂缺']
  ];
  descriptions.forEach(([name,text])=>{
    const cell=put(channels,'article','');cell.className='macro-channel';
    put(cell,'h3',name);put(cell,'p',text);
  });
  if(model.market_state)put(box,'p','价格反馈 · '+labels[model.market_state.state]+
    (model.market_state.changed?'，五日前为 '+labels[model.market_state.previous_5d_state]:''));
  const ismCodes=new Set(['30771942','30771978','30771928','30771968','30771916','30772006','30771940','30771981']);
  const ism=model.indicators.filter(row=>ismCodes.has(row.code));
  const waiting=(model.pending_releases||[]).filter(row=>ismCodes.has(row.code));
  const late=waiting.filter(row=>row.status==='awaiting_source_actual');
  if(late.length)put(box,'p','ISM 数据待补：'+late.map(row=>row.name+' '+row.period.slice(0,7)).join('；')+'。下表保留旧期读数，不能视为本期公布值。').className='job-warning';
  if(ism.length||waiting.length){
    const panel=put(box,'details','');panel.className='macro-evidence';
    put(panel,'summary','ISM 景气、订单、就业与成本 · 本版 '+ism.length+'/8 项');
    const byCode=new Map(ism.map(row=>[row.code,row]));
    const order=['30771942','30771978','30771928','30771968','30771916','30772006','30771940','30771981'];
    macroTable(panel,['ISM 指标（指数点）','实际','前值','预期','统计期','公布时间（纽约）','来源'],order.filter(code=>byCode.has(code)||waiting.some(item=>item.code===code)).map(code=>{
      const row=byCode.get(code),pending=waiting.find(item=>item.code===code);
      if(!row)return [pending?.name||code,'待补','—',pending?.forecast??'—',pending?.period.slice(0,7)||'—','—','—'];
      return [row.name,row.value+(pending?'（旧期）':''),row.previous??'—',row.forecast??'—',row.period.slice(0,7),
        new Date(row.release_at).toLocaleString('zh-CN',{timeZone:'America/New_York',hour12:false}),row.source||'经济日历'];
    }));
    ['ism_orders','ism_employment','ism_prices'].forEach(key=>{if(model.conditions[key])put(panel,'p',model.conditions[key]);});
    waiting.forEach(row=>put(panel,'p',row.name+' '+row.period.slice(0,7)+' · '+
      (row.status==='awaiting_source_actual'?'已到公布时刻，来源实际值暂缺':'待公布')+' · 本期预期 '+(row.forecast??'—')+' · '+
      new Date(row.release_at).toLocaleString('zh-CN',{timeZone:'America/New_York',hour12:false})).className='hint');
    put(panel,'p','50 是调查扩散指数的分界。价格分项高于 50 仍表示投入成本上涨；数值回落表示涨价广度减弱。制造业与服务业、不同统计期分别看，不把分项累加为上涨概率。').className='hint';
  }
  const evidence=put(box,'details','');evidence.className='macro-evidence';
  put(evidence,'summary','查看数据与统计依据');
  const policy=model.policy_expectations;
  if(policy?.status==='available'){
    put(evidence,'h3','FOMC '+policy.meeting_date+' · 目标利率区间分布');
    macroTable(evidence,['目标区间','概率'],policy.outcomes.map(row=>[row.target_range,row.probability_pct+'%']));
    put(evidence,'p','CME FedWatch 转引数据 · 取数于 '+new Date(policy.fetched_at).toLocaleString('zh-CN',{timeZone:'America/New_York',hour12:false})+
      '（纽约）；源更新时间未提供。区间概率与股票涨跌概率分别理解。').className='hint';
  }
  if(financial?.metrics.length) {
    const change=value=>value.change==null?'—':(value.change>0?'+':'')+value.change.toFixed(2)+' '+value.change_unit;
    macroTable(evidence,['日终指标','收盘','较前收'],financial.metrics.map(r=>[
      r.name,r.value+' '+r.unit,change(r)]));
    put(evidence,'p','黄金为现货，美元兑离岸人民币为双边汇率。原油保留期货主连口径。');
    if(financial.curve_10y_minus_2y_bp!=null)put(evidence,'p','10 年减 2 年利差 '+financial.curve_10y_minus_2y_bp.toFixed(2)+
      ' bp；当日变化 '+(financial.curve_change_bp?.toFixed(2)??'—')+' bp。');
    if(financial.semiconductor_relative_pp!=null)put(evidence,'p','半导体指数相对标普 '+financial.semiconductor_relative_pp.toFixed(2)+' 个百分点。');
  }
  macroTable(evidence,['经济发布','实际','预期','预期差','公布日期（纽约）'],model.indicators.filter(row=>!ismCodes.has(row.code)).map(r=>[
    r.name,r.value+' '+r.unit+(r.multiplier&&r.multiplier!=='1'?' ×'+r.multiplier:''),r.forecast??'—',r.surprise??'—',
    new Date(r.release_at).toLocaleDateString('zh-CN',{timeZone:'America/New_York'})]));
  const state=model.market_state;
  if(state) {
    const stats=put(evidence,'details','');put(stats,'summary','模型检验与状态概率');
    macroTable(stats,['五个交易日后的状态','条件估计','95% 区间'],state.next_5d_state.map(p=>[
      labels[p.state],(100*p.probability).toFixed(1)+'%',p.credible95.map(v=>(100*v).toFixed(1)+'%').join('–')]));
    const v=state.walk_forward;
    put(stats,'p','当前状态 '+state.conditional_transitions+' 个历史转移样本，逐步重放 '+v.forecasts+
      ' 次。Brier '+v.multiclass_brier+'，无条件基线 '+v.unconditional_brier+'；越低越好。部署后的预测继续验证。');
  }
  if(model.gaps.length) {
    const gaps=put(evidence,'details','');put(gaps,'summary','数据覆盖');
    const list=put(gaps,'ul','');model.gaps.forEach(g=>put(list,'li',g));
  }
  put(evidence,'p','经济发布与跨资产数据使用各自的来源时间。评级分档与历史状态概率分别评估。','hint');
}
window.showMacroModel=showMacroModel;
window.showReleaseLinkage=function(board,host){
  const open=host.children[0]?.open;
  host.replaceChildren();
  const panel=UI.details(host,'经济发布后的自动联动核验');if(open)panel.open=true;
  if(!board){put(panel,'p','自动核验尚未就绪，等待后台首次对账。','hint');return;}
  if(board.stale)put(panel,'p','后台核验已延迟，下列为最近保存的结果。','job-warning');
  put(panel,'p','后台每 30 秒核对 · 最近核验 '+UI.when(board.checked_at),'meta');
  if(board.next_release)put(panel,'p','下一次核心数据：'+board.next_release.name+' · '+UI.when(board.next_release.release_at));
  const labels={scheduled:'待公布',awaiting_actual:'已到时刻，等待实际值',awaiting_trigger:'等待触发核对',awaiting_result:'等待评级采用',
    queued:'已排队',running:'研判中',retry_wait:'等待重试',waiting_manual:'等待 Codex 接管',close_waiting_manual:'收盘版等待 Codex 接管',failed:'研判失败',expired:'接管已过期',source_disagreement:'来源分歧待核',verifying:'评级已保存，正在对账',verified:'评级与历史核验通过',
    cooldown:'冷却中',daily_limit:'今日额外复评额度已用完',awaiting_close:'等待收盘后 15 分钟',close_queued:'收盘版已排队',close_running:'收盘版研判中',close_retry_wait:'收盘版等待重试',
    up_to_date:'当前无需额外复评',waiting:'等待收盘窗口',due:'收盘版待提交',succeeded:'收盘版已保存',non_trading_day:'非交易日'};
  put(panel,'p','纽约 '+(board.limits.day||'—')+' · 额外复评 '+board.limits.used+'/'+board.limits.limit+' · 至少间隔 1 小时；盘前与收盘版独立执行。','hint');
  put(panel,'p','收盘更新：'+(labels[board.close.status]||board.close.status)+(board.close.starts_at?' · '+UI.when(board.close.starts_at):''),'meta');
  if(board.releases.length)macroTable(panel,['发布 / 统计期','实际值','自动处理','公布至首次取得 / 至评级入库','对应记录'],board.releases.map(row=>[
    row.name+' / '+(row.meeting_date?row.meeting_date+' 纽约会议':row.period),(row.actual??'—')+' '+(row.unit||''),
    (labels[row.status]||row.status)+(row.next_at?' · '+UI.when(row.next_at):'')+(row.issue?' · '+row.issue:''),
    [row.delays_seconds?.release_to_observation,row.delays_seconds?.release_to_commit].map(n=>n==null?'—':Math.round(n)+' 秒').join(' / '),
    row.revision_id?'版本 '+row.revision_id+' · '+UI.when(row.published_at):['expired','failed'].includes(row.status)?'未发布':'等待保存'
  ]));
  const latest=[...board.publications].sort((a,b)=>new Date(b.published_at)-new Date(a.published_at))[0];
  if(latest){
    const label=latest.origin==='verification'?'既有发布联动核验版':({close:'收盘版',pre:'盘前版',query:'按需版'}[latest.slot]||latest.slot);
    put(panel,'p','最近已核验：'+label+' · '+UI.when(latest.published_at)+' · '+latest.cards_verified+' 项评级、依据与历史一致。');
    panel.append(UI.link('查看已核验版本 →','/market?revision='+latest.revision_id),document.createTextNode('　'),
      UI.link('对应历史 →','/history?'+new URLSearchParams({symbol:'US_MARKET',date:latest.history_date,end:latest.history_date,revision:latest.revision_id})));
  }
  board.issues.forEach(text=>put(panel,'p',text,'job-warning'));
};
window.showMacroFactors=function(model,box){
  if(model.stale)put(box,'p','超过三分钟没有核对到新数据。下面是上次的判断。','job-warning');
  put(box,'p',model.outlook,'forward-outlook');
  put(box,'p','研判更新 '+UI.when(model.as_of)+' · 上次检查 '+UI.when(model.checked_at||model.as_of)+' · '+model.schema_version,'meta');
  const review=model.review_status;
  if(review&&['queued','cooldown','daily_limit','awaiting_result','awaiting_close','close_queued','close_running','close_retry_wait','close_waiting_manual'].includes(review.state))put(box,'p',{
    queued:'已提交市场、板块与关注股联动复评，进度见研判任务。',
    cooldown:'新信息已纳入宏观条件，额外复评等待 '+UI.when(review.next_at)+' 后执行。',
    daily_limit:'新信息已纳入宏观条件，今日额外复评已达上限；后续盘前与收盘评级继续更新。',
    awaiting_result:'任务已提交。等新评级出来，再核对它是否用到了这次公布的数据。',
    awaiting_close:'新信息将在收盘后 15 分钟的正式评级中核对。',
    close_queued:'收盘版已排队，统一采用最新可用的经济发布。',
    close_running:'收盘版正在研判，完成后自动核验评级与历史。',
    close_retry_wait:'收盘版等待自动重试，待核验的发布继续保留。',
    close_waiting_manual:'收盘资料已冻结，等待 Codex 接管，待核验的发布继续保留。'
  }[review.state],'hint');
  const signal=value=>value==null?'依据不足':value>.15?'支持':value<-.15?'压力':'分歧 / 中性';
  macroTable(box,['维度','环境倾向','有效因子组'],['growth','inflation','policy','financial','risk'].map(key=>model.dimensions[key]).filter(Boolean).map(row=>[row.name,signal(row.score),row.factor_ids.length]));
  const scenarios=UI.details(box,'接下来可能出现哪些情况');
  macroTable(scenarios,['情形','如果出现这些变化','可能有什么影响','什么会改变判断'],model.scenarios.map(row=>[row.name,row.condition,row.judgment,row.falsifier]));
  if(model.upcoming.length){
    const next=UI.details(box,'下一次数据发布和美联储议程');
    macroTable(next,['事件','时间','状态 / 来源预期'],model.upcoming.map(row=>[row.name,UI.when(row.release_at),
      ({scheduled:'待公布',awaiting_actual:'已到公布时间，还没拿到数值',awaiting_verified_content:'等待核验实际内容'}[row.status]||row.status)+
      (row.latest_source_forecast!=null?' · 预期 '+row.latest_source_forecast:'')]));
  }
  const inputs=UI.details(box,'领先、同步、确认信号与发布质量');
  const roles={leading:'领先',coincident:'同步',confirmation:'确认'};
  macroTable(inputs,['因子组','角色','数值 / 单位','观测时间','解释与证据'],model.factors.map(row=>[
    row.name,roles[row.role],row.value+' '+row.unit,UI.when(row.observed_at),row.detail+' · '+row.source_ids.join(', ')]));
  macroTable(inputs,['发布 / 统计期','实际 / 本机首次','公布前已存预期','修订 / 质量'],model.release_quality.slice(0,12).map(row=>[
    row.name+' / '+row.period,(row.actual??'—')+' / '+(row.first_actual??'—')+' '+(row.unit||'来源量纲未核')+
      (row.multiplier&&String(row.multiplier)!=='1'?' ×'+row.multiplier:''),row.pre_release_forecast??'未留存',
    (row.revision_delta??'—')+(row.source_disagreement?' · 跨源分歧':'')+(row.forecast_fact_id?' · 预期版本 '+row.forecast_fact_id:'')]));
  put(inputs,'p',model.protocol.score_meaning+'。最低覆盖：'+model.protocol.minimum_coverage+'。','hint');
  model.gaps.forEach(value=>put(inputs,'p',value,'hint'));
  put(box,'p','领先信号用于条件研判，市场价格用于确认；准确度通过固定配对实验持续验证。','hint');
};
window.showFactorResearch=function(catalog,box){
  const panel=UI.details(box,'机构如何看待因子 · '+catalog.institution_count+' 家公开研究样本');
  put(panel,'p',catalog.scope+'。收录于 '+UI.when(catalog.imported_at),'meta');
  const labels={growth:'增长与需求',inflation:'通胀与成本',policy:'政策预期',financial:'金融条件',risk:'风险与拥挤假设'};
  for(const [key,name] of Object.entries(labels)){
    const rows=catalog.sources.filter(row=>row.kind==='institutional_view'&&row.factor_views[key]);
    const group=UI.details(panel,name+' · 机构假设对照');
    group.append(UI.table(['机构 / 日期','公开观点','应用与反证','期限 / 状态'],rows.map(row=>[
      UI.link(row.publisher+' · '+row.published_period,row.url),row.factor_views[key],row.application,
      row.horizon+(row.status==='archived_view'?' · 已归历史':'')])));
  }
  const papers=UI.details(panel,'论文依据与相互竞争的解释');
  for(const row of catalog.sources.filter(row=>row.kind==='paper')){
    const article=put(papers,'article');article.append(UI.link(row.title,row.url));
    put(article,'p',row.authors+' · '+row.edition,'meta');
    put(article,'p',row.application);put(article,'p',row.limitation,'hint');
  }
  put(panel,'p',catalog.interpretation,'hint');put(panel,'p',catalog.maintenance,'hint');
};
})();
