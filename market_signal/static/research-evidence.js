(() => {
  'use strict';
  const {put,link,api,button,table,when,pct,number,details}=UI;
  const categories={macro:'经济发布',earnings:'财报与指引',policy:'政策与监管',product:'订单与产品',financing:'融资与并购',legal:'诉讼',supply_chain:'供应链',other:'其他事件'};
  const information={new_fact:'新信息',reprint:'转载',commentary:'评论',rumor:'传闻',correction:'修正',withdrawal:'撤回',unknown:'待核验'};
  const stateNames={risk_on:'短中期走强',pullback:'中期走强、短期回落',recovery:'中期走弱、短期修复',risk_off:'短中期走弱'};
  const channels={revenue:'收入',margin:'利润率',capex:'资本开支',financing:'融资成本',risk_premium:'风险溢价',growth:'增长',inflation:'通胀',policy:'政策'};
  const directions={positive:'正向',negative:'负向',mixed:'分歧',unknown:'未知'};
  let chartLibrary;
  function loadCharts(){
    if(window.echarts)return Promise.resolve(window.echarts);
    if(!chartLibrary)chartLibrary=new Promise((resolve,reject)=>{
      const script=document.createElement('script');script.src='/assets/echarts-6.1.0.min.js';
      script.onload=()=>resolve(window.echarts);script.onerror=()=>{chartLibrary=null;reject(Error('图形暂不可用，表格仍可查看'));};document.head.append(script);
    });return chartLibrary;
  }
  async function chart(ctx,parent,option,label){
    const host=put(parent,'div',null,'research-chart');host.setAttribute('role','img');host.setAttribute('aria-label',label);
    try{
      const library=await loadCharts();if(!ctx.alive())return;
      const instance=library.init(host);instance.setOption(option);
      const resize=()=>instance.resize();window.addEventListener('resize',resize,{signal:ctx.signal});
      ctx.signal.addEventListener('abort',()=>instance.dispose(),{once:true});
    }catch(error){if(ctx.alive())put(host,'p',error.message,'muted');}
  }
  function eventCard(ctx,parent,event,cutoff=null){
    const item=put(parent,'article',null,'event-card'),bar=put(item,'div',null,'bar');
    put(bar,'strong',event.title);put(bar,'span',(categories[event.category]||event.category)+' · '+(information[event.information]||event.information),'meta');
    put(item,'p',event.subjects.join(' · ')+' · 本机可见 '+when(event.available_at),'meta');
    if(event.superseded_fact_ids?.length)put(item,'p','已有新版文稿待重新提取，当前解释暂不作为评级依据。','job-warning');
    if(event.archival_only)put(item,'p','旧版本审计留档，后续评级采用当前有效的文稿。','hint');
    if(event.occurred_at)put(item,'p','事件时点 '+when(event.occurred_at),'meta');
    event.claims.forEach(claim=>{
      const quote=put(item,'blockquote',claim.quote);
      const ref=put(quote,'a','事实 '+claim.fact_id,'text-link');ref.href='/v1/research/facts/by-id?ids='+claim.fact_id;
      put(item,'p','解释：'+claim.interpretation);
    });
    if(event.exposures.length)item.append(table(['影响对象','关系 / 渠道','方向与传导'],event.exposures.map(row=>[
      row.subject,(row.relationship==='direct'?'直接':'推断')+' / '+(channels[row.channel]||row.channel),(directions[row.direction]||row.direction)+' · '+row.explanation])));
    put(item,'p','重新评估条件：'+event.falsifier,'hint');
    const source=details(item,'来源与待确认事项 · '+event.fact_ids.length+' 条事实版本');
    const versions=put(source,'a','事件历史版本 JSON','text-link');
    versions.href='/v1/research/events/'+encodeURIComponent(event.key)+'/versions'+(cutoff?'?'+new URLSearchParams({as_of:cutoff}):'');
    event.uncertainties.forEach(value=>put(source,'p',value,'hint'));
    put(source,'p','提取 '+when(event.extracted_at)+' · '+event.extraction_version+' · '+event.model,'meta');
    let loaded=false;
    source.addEventListener('toggle',async()=>{
      if(!source.open||loaded)return;loaded=true;
      try{
        const rows=await api('/v1/research/facts/by-id?'+event.fact_ids.map(id=>'ids='+id).join('&'),{signal:ctx.signal});if(!ctx.alive())return;
        for(const row of rows){
          const line=put(source,'div',null,'fact-source');put(line,'strong','事实 '+row.id+' · '+row.fact.source+' · v'+row.version);
          put(line,'p','发布 '+when(row.fact.published_at)+' · 本版本首次采集 '+when(row.first_seen_at),'meta');
          if(row.fact.data.url){const anchor=link(row.fact.data.title||'查看原文',row.fact.data.url);anchor.target='_blank';anchor.rel='noopener noreferrer';line.append(anchor);}
          else put(line,'p',JSON.stringify(row.fact.data));
          if(row.fact.historical_import)put(line,'p','现在获取的历史资料','hint');
        }
      }catch(error){if(ctx.alive()){loaded=false;put(source,'p',error.message,'muted');}}
    });
  }
  function timeline(ctx,parent,events,symbol,cited=[],cutoff=null){
    const ids=new Set(cited),all=events||[],used=all.filter(e=>ids.has(e.key));
    const related=all.filter(e=>!ids.has(e.key)&&(e.subjects.includes(symbol)||(symbol==='US_MARKET'&&e.category==='macro')));
    if(!ids.size&&!related.length)return;
    const panel=put(parent,'section',null,'panel'),bar=put(panel,'div',null,'bar');put(bar,'h2','事件与传导依据');
    if(ids.size)put(panel,'h3','本次评级引用的事件');
    used.forEach(e=>eventCard(ctx,panel,e,cutoff));
    if(used.length<ids.size)put(panel,'p','部分引用缺少当时的事件档案。','hint');
    if(related.length){
      const rest=details(panel,'其他已冻结的相关事件 · 最近 '+Math.min(5,related.length)+' 项');
      related.slice(0,5).forEach(e=>eventCard(ctx,rest,e,cutoff));
    }
  }
  async function minuteWindows(ctx,panel,study,eventKey){
    if(!study){put(panel,'p','分钟研究将在下一次事件任务中计算。','muted');return;}
    const box=put(panel,'section',null,'panel');put(box,'h3','分钟级市场反应');
    put(box,'p',study.model_version+' · 计算截止 '+when(study.as_of)+' · '+study.quality.observed_windows+' 个实际连续窗口','meta');
    const bases={reported_release:'供应商发布时点',source_publication:'来源首发时点',local_availability:'本机可用时点'};
    const sessions={pre:'盘前',regular:'常规',post:'盘后',overnight:'夜盘'};
    const phases=values=>(values||[]).map(value=>sessions[value]||value).join(' / ')||'—';
    const regimes={legacy_overnight:'旧夜盘',exchange_23h:'新交易所夜盘'};
    const windowSessions=row=>phases(row.sessions)+(regimes[row.overnight_regime]?' · '+regimes[row.overnight_regime]:'');
    const reasons={crosses_new_york_date:'跨纽约日期（旧协议）',crosses_session_break:'经过维护或休市时段',crosses_trade_date:'跨交易日',market_closed:'休市',unfinished_window:'窗口未完成',price_day_unavailable:'该自然日存档未取得',missing_consecutive_minutes:'分钟不连续',no_trades_in_window:'含无成交分钟',inconsistent_trade_session:'交易时段不一致'};
    const rows=study.windows.filter(row=>row.event_key===eventKey);
    for(const basis of [...new Set(rows.map(row=>row.basis))]){
      const values=rows.filter(row=>row.basis===basis),first=values[0];
      put(box,'p',bases[basis]+' '+when(first.clock_at)+' → 采用已完成收盘价 '+when(first.aligned_at)+' · '+(basis==='local_availability'?'真实本机存档时间':'来源标注，未经独立秒级核验'),'hint');
      const observed=values.filter(row=>row.status==='observed');
      if(observed.length)await chart(ctx,box,{tooltip:{trigger:'axis',valueFormatter:value=>pct(value)},legend:{type:'scroll'},
        xAxis:{type:'category',data:['前 60 分钟','前 15 分钟','后 15 分钟','后 60 分钟']},yAxis:{name:'窗口绝对收益 %'},
        series:[...new Set(observed.map(row=>row.symbol))].map(symbol=>({type:'bar',name:symbol,data:[['before',60],['before',15],['after',15],['after',60]].map(([phase,horizon])=>
          observed.find(row=>row.symbol===symbol&&row.phase===phase&&row.horizon_minutes===horizon)?.absolute_pct??null)}))},bases[basis]+'前后各独立窗口的绝对收益，非累计价格轨迹');
    }
    if(!rows.length)put(box,'p','此事件未进入本轮分钟预算；日级结果和原始事实仍可查看。','muted');
    const responses=details(box,'分钟窗口明细 · '+rows.length);
    responses.append(table(['对象 / 窗口','交易日 / 时段','依据 / 实际起止','绝对 / 相对 SPY','较对照 / 数量','状态 / 混杂'],rows.map(row=>[
      row.symbol+' / '+(row.phase==='before'?'前 ':'后 ')+row.horizon_minutes+' 分钟',(row.trade_date||'原报告未标记')+' / '+windowSessions(row),bases[row.basis]+' / '+when(row.start_at)+' → '+when(row.end_at),
      pct(row.absolute_pct)+' / '+pct(row.excess_pp,' pp'),pct(row.difference_from_controls_pp,' pp')+' / '+(row.control_samples||0),({observed:'已观察',awaiting_outcome:'待到期',missing_data:'缺数据'}[row.status])+
        (row.reason?' · '+(reasons[row.reason]||row.reason):'')+' / '+row.confounded_by.length])));
    const coverage=details(box,'实际分钟行情覆盖 · '+study.coverage.length+' 个标的日');
    const sourceLink=row=>{
      const anchor=link(row.symbol+' / '+row.day+' / '+(row.role==='matched_control'?'历史对照':'事件窗口'),'/v1/research/minute-prices?'+new URLSearchParams({symbol:row.symbol,day:row.day,...(row.resource_revision?{revision:row.resource_revision}:{})}));
      anchor.target='_blank';anchor.rel='noopener noreferrer';return anchor;
    };
    coverage.append(table(['标的 / 纽约自然日','有效成交分钟 / 已完成 / 坏点','首根至末根开盘时间','时段 / 采集边界'],study.coverage.map(row=>[
      sourceLink(row),(row.traded_bars??'—')+' / '+row.confirmed_bars+' / '+(row.invalid_bars||0),when(row.first_open)+' → '+when(row.last_open),phases(row.sessions)+' / '+(row.source_limit_reached?'存在截断或达到分页预算':(row.source_pages||1)+' 页；缺口逐窗核验')])));
    put(coverage,'p','窗口使用不复权分钟收盘价；只有目标和 SPY 每一分钟都有有效成交、时段一致才计算。零成交延续价不算即时反应，坏点只影响经过该点的窗口。点击标的日可核对精确存档版本。','hint');
    const grouped=details(box,'按事件日汇总与历史对照');
    grouped.append(table(['类别 / 对象 / 后窗口','时点依据','事件日 / 事件包 / 排除混杂','平均反应 / 描述性区间','较对照 / 有效事件日'],(study.groups||[]).map(row=>[
      (categories[row.category]||row.category)+' / '+row.symbol+' / '+row.horizon_minutes+' 分钟'+(row.primary?' · 主要窗口':'')+' / '+(row.return_basis==='relative_spy'?'相对 SPY':'绝对收益')+' / '+windowSessions(row),bases[row.basis],
      row.event_days+' / '+row.event_bundles+' / '+row.excluded_confounded_windows,pct(row.mean_return_pct)+' / '+(row.descriptive_ci95?row.descriptive_ci95.map(value=>number(value)).join(' ～ ')+'%':'等待至少 20 个事件日'),
      pct(row.mean_control_difference_pp,' pp')+' / '+row.controlled_days])));
    put(grouped,'p','对照只使用已存的前 20 个交易日、相同纽约时刻与时段，按实际时点之前 60 分钟的 SPY 趋势和波动匹配；所有对照结果早于事件。至少 5 个有效对照才给出差值。新报告按交易日合并事件、各时段分别统计，夜盘不进入主要窗口；旧夜盘与新交易所夜盘分开汇总和匹配对照，样本不足保留空值；旧报告保留原协议。区间采用 5 个事件日的移动块重采样。此处均为开发性描述，多窗口不是独立样本，也不用于模型晋级。','hint');
    const protocol=details(grouped,'冻结计算协议与核验哈希');put(protocol,'pre',JSON.stringify(study.protocol,null,2));put(protocol,'p',study.protocol_sha256||'—','meta');
    study.gaps.forEach(value=>put(box,'p',value,'hint'));put(box,'p',study.interpretation,'hint');
  }
  async function minuteCoverage(ctx,panel){
    const box=put(panel,'section',null,'panel');box.id='minute-coverage';put(box,'h3','分钟行情覆盖核验');
    let state;
    try{state=await api('/v1/research/minute-coverage',{signal:ctx.signal,force:ctx.force});}
    catch(error){if(ctx.alive())put(box,'p','覆盖核验记录暂时无法读取，事件研究仍可查看。','hint');return;}
    if(!ctx.alive())return;
    const phases={awaiting_launch:'等待新时段开市',closed:'休市',maintenance:'维护窗口',overnight:'夜盘',pre:'盘前',regular:'常规',post:'盘后'};
    const localWhen=value=>new Intl.DateTimeFormat('zh-CN',{timeZone:'Asia/Shanghai',year:'numeric',month:'numeric',day:'numeric',hour:'2-digit',minute:'2-digit',hour12:false}).format(new Date(value))+' 北京';
    put(box,'p',phases[state.phase]||state.phase,'meta');
    put(box,'p','生效 '+localWhen(state.starts_at)+'；自动核验四个宏观 ETF 代理的实际分钟记录，不代表全市场覆盖，不调用 AI。','hint');
    if(state.next_check_at)put(box,'p','预计下次核验 '+localWhen(state.next_check_at),'meta');
    if(state.stale)put(box,'p','覆盖核验已延迟；保留上次结果，等待后台任务恢复。','hint');
    const report=state.report;
    if(!report){put(box,'p',state.phase==='awaiting_launch'?'尚无新时段实盘结果；开市后自动记录，不用历史测试替代。':'等待首轮实际采集，尚无覆盖结论。','muted');return;}
    put(box,'p','覆盖截止 '+when(report.as_of)+' · 已核验至 '+(report.audited_through||'尚未完成首个交易日核验')+' · 待补核 '+report.remaining_closed_days+' 个已结束交易日','meta');
    const prices=(symbol,sources)=>{
      const cell=UI.node('span');
      sources.forEach((item,index)=>{if(index)cell.append(UI.node('span',' · '));cell.append(link(item.day+' / '+(item.revision?'v'+item.revision:'缺版本'),'/v1/research/minute-prices?'+new URLSearchParams({symbol,day:item.day,...(item.revision?{revision:item.revision}:{})})));});
      return cell;
    };
    const coverage=details(box,'交易日覆盖与存档版本');
    const labels={collecting:'采集中',complete:'记录完整',gaps:'存在缺口',unavailable:'档案不可用'};
    coverage.append(table(['交易日 / 对象','已覆盖 / 应有分钟','有成交 / 零成交','缺失 / 时段不符','核验状态 / 次数','精确存档'],report.days.flatMap(day=>day.rows.map(row=>[
      day.through+' / '+row.symbol+' · 截至 '+when(day.as_of),row.covered+' / '+row.expected,row.traded+' / '+row.zero_volume,row.missing+' / '+row.wrong_session,
      labels[row.status]+' / '+day.attempts+(day.final?' · 已存检查点':''),prices(row.symbol,row.sources)]))));
    if(!report.days.length)put(coverage,'p','等待开市后首批已完成分钟，保留两分钟来源结算缓冲。','muted');
    put(coverage,'p','跨午夜按交易日核验，两个纽约自然日档案分别引用；零成交记录计入数据覆盖，但不计入事件反应。已结束交易日最多检查三轮，仍缺数则保存缺口并继续补核后续日期；已核验不等于全部通过。','hint');
    if(report.maintenance.length){
      const closed=details(box,'维护窗口记录隔离');
      closed.append(table(['纽约自然日 / 对象','隔离记录 / 有成交','检查截止 / 状态','精确存档'],report.maintenance.map(row=>[
        row.day+' / '+row.symbol,row.excluded_records+' / '+row.excluded_traded,when(row.checked_through)+' / '+(row.unavailable?'档案不可用':row.finished?'维护窗口已结束':'仍在维护窗口'),prices(row.symbol,row.source?[row.source]:[])])));
      put(closed,'p','20:00—21:00 的记录单独展示并隔离，可能来自其他交易场所；不拼接到新时段事件收益，也不据此声称行情供应商出错。','hint');
    }
  }
  async function events(ctx,panel){
    const refresh=button('更新事件研究',()=>ResearchJobs.submit('/v1/research/events',refresh,'research:event-study','事件研究'));
    refresh.dataset.job='research:event-study';panel.append(refresh);
    put(panel,'p','宏观状态按日和重要发布更新；15／60 分钟窗口跟踪市场反应，时段分别核验，不按分钟重复生成长期判断。来源标注时间与本机可用时间分开，修正与撤回保留版本。','hint');
    await minuteCoverage(ctx,panel);if(!ctx.alive())return;
    const revision=ctx.route.query.get('event')&&ctx.route.query.get('revision');
    const data=await api('/v1/research/events'+(revision?'?revision='+encodeURIComponent(revision):''),{signal:ctx.signal,force:ctx.force});if(!ctx.alive())return;
    put(panel,'p','计算于 '+when(data.generated_at)+' · 日线截止 '+data.through+' · '+data.events.length+' 个事件','meta');
    if(data.news_batch?.status==='committed')put(panel,'p','本轮 '+data.news_batch.model+' 提取 '+data.news_batch.fact_ids.length+' 条文稿，归入 '+data.news_batch.events+' 个事件版本 · 批次 '+data.news_batch.revision,'meta');
    const metrics=put(panel,'div',null,'metric-grid');
    for(const [key,title] of [['release_versions','发布版本'],['with_pre_release_forecast','有发布前预期'],['news_pending','待提取文稿'],['covered_price_symbols','行情覆盖代码']]){const box=put(metrics,'div');put(box,'small',title);put(box,'strong',number(data.quality[key]));}
    const filter=put(panel,'form',null,'history-controls'),input=put(filter,'input');input.placeholder='筛选代码，如 NVDA.US';input.value=ctx.route.query.get('symbol')||'';
    const submit=put(filter,'button','筛选');submit.type='submit';filter.onsubmit=event=>{event.preventDefault();const query=new URLSearchParams({mode:'events'});if(input.value.trim())query.set('symbol',input.value.trim().toUpperCase());ctx.navigate('/history?'+query,{scroll:false});};
    const symbol=input.value,visible=data.events.filter(event=>!symbol||event.subjects.includes(symbol));
    const visibleKeys=new Set(visible.map(event=>event.key));
    const responses=details(panel,'事件窗口与历史对照');
    const choices=visible;
    const requested=ctx.route.query.get('event');
    const selected=requested?choices.find(event=>event.key===requested):choices[0];
    if(requested&&!selected)put(panel,'p','该版本未收录所选事件。','hint');
    const windows=data.windows.filter(row=>visibleKeys.has(row.event_key)&&row.event_key===selected?.key);
    if(selected){
      const label=put(panel,'label','事件反应 '),select=put(label,'select');choices.forEach(event=>select.append(new Option(event.title,event.key)));select.value=selected.key;
      select.onchange=()=>ctx.navigate(ResearchRouting.withQuery(ctx.route,{event:select.value}),{scroll:false});
      const points=windows.filter(row=>row.event_key===selected.key&&row.status==='observed');
      const combinations=[...new Set(points.map(row=>row.symbol+'|'+row.basis))];
      if(points.length)await chart(ctx,panel,{tooltip:{trigger:'axis',valueFormatter:value=>pct(value)},legend:{type:'scroll'},xAxis:{type:'category',data:['1 日','5 日','20 日']},yAxis:{name:'绝对价格收益 %'},
        series:combinations.map(key=>{const [symbol,basis]=key.split('|');return {type:'bar',name:symbol+' · '+(basis==='public_release'?'发布反应':'本机可见后'),
          data:[1,5,20].map(horizon=>points.find(row=>row.symbol===symbol&&row.basis===basis&&row.horizon===horizon)?.absolute_pct??null)};})},'事件之后一、五、二十个交易日的绝对收益');
      else put(panel,'p','此事件暂未形成完整日级结果；可先查看分钟窗口。','muted');
    }
    if(selected)await minuteWindows(ctx,panel,data.minute_study,selected.key);
    responses.append(table(['对象 / 期限','窗口起止 / 依据','绝对 / 相对 SPY','较历史对照 / 数量','状态 / 混杂'],windows.slice(0,240).map(row=>[
      row.symbol+' / '+row.horizon+' 日',row.base_session+' → '+row.end_session+' / '+(row.basis==='public_release'?'发布反应':'本机可见后'),
      pct(row.absolute_pct)+' / '+pct(row.excess_pp,' pp'),pct(row.difference_from_controls_pp,' pp')+' / '+row.control_samples,
      ({observed:'已观察',awaiting_outcome:'待到期',missing_data:'缺行情'}[row.status])+' / '+row.confounded_by.length])));
    put(responses,'p','对照按事件前的趋势、波动筛选，全部对照结果早于目标事件。发布反应窗口包含前收盘以来的价格变化，无法隔离盘中其他消息。','hint');
    const surprises=details(panel,'预期差与时间质量');
    surprises.append(table(['发布 / 来源','实际值','发布前预期','预期差','预期存档时间'],data.release_surprises.map(row=>[
      row.name+' / '+row.source,row.actual,row.forecast,row.surprise,row.forecast_saved_at?when(row.forecast_saved_at):'缺发布前快照'])));
    if(!visible.length)put(panel,'p','此范围尚无已存事件。','muted');
    visible.forEach(event=>eventCard(ctx,panel,event,data.generated_at));
    data.gaps.forEach(value=>put(panel,'p',value,'hint'));put(panel,'p',data.interpretation,'hint');
  }
  async function probabilities(ctx,panel){
    put(panel,'p','每次实际发出的五日状态概率形成独立档案。目标到期后统一评分；校准段与验证段按时间隔离。','hint');
    const data=await api('/v1/research/probabilities',{signal:ctx.signal,force:ctx.force});if(!ctx.alive())return;
    put(panel,'h3',data.calibration_status);
    put(panel,'p','已发出 '+data.issued+' · 已到期 '+data.matured+' · 待到期 '+data.pending+' · 缺数据 '+data.missing+' · '+data.origin_dates+' 个起始日期','meta');
    put(panel,'p','校准段截至 '+data.plan.calibration_end+'；独立评估截至 '+data.plan.evaluation_end+' · '+data.plan.model_version,'hint');
    panel.append(table(['模型 / 对照','样本','Brier · 越低越好','Log loss · 越低越好'],Object.entries(data.scores).map(([name,row])=>[name,row.samples,number(row.brier),number(row.log_loss)])));
    if(data.reliability.length){
      await chart(ctx,panel,{tooltip:{trigger:'item'},legend:{type:'scroll'},xAxis:{name:'预测概率',min:0,max:1},yAxis:{name:'实际频率',min:0,max:1},
        series:[{type:'line',name:'理想校准',data:[[0,0],[1,1]],lineStyle:{type:'dashed'},symbol:'none'},...Object.entries(stateNames).map(([state,name])=>({type:'scatter',name,
          data:data.reliability.filter(row=>row.state===state).map(row=>[row.predicted,row.observed,row.samples]),symbolSize:value=>Math.min(28,7+Math.sqrt(value[2])*2)}))]},'四种价格状态的预测概率与实际频率');
      panel.append(table(['目标状态','平均预测概率','实际频率','样本数','描述性区间'],data.reliability.map(row=>[stateNames[row.state],pct(row.predicted*100),pct(row.observed*100),row.samples,row.descriptive_wilson95.map(value=>(100*value).toFixed(1)).join('—')+'%'])));
    }else put(panel,'p','真实概率档案已开始积累，到期后显示可靠性曲线。','muted');
    data.limitations.forEach(value=>put(panel,'p',value,'hint'));
  }
  async function experiments(ctx,panel){
    put(panel,'p','C 与 D 使用同一模型，各期分别检验新闻、领先多因子或公开宏观及配置证据的增量。主要指标为配对后的 20 日方向命中率差。','hint');
    const [report,engine]=await Promise.allSettled(['/v1/research/experiments','/v1/research/analysis-mode'].map(url=>api(url,{signal:ctx.signal,force:ctx.force})));
    if(!ctx.alive())return;
    const data=report.value,isolated=engine.value?.mode==='codex';
    if(report.status==='rejected')put(panel,'p',report.reason.message,'muted');
    const statuses={scheduled:'已登记，等待预测期',awaiting_outcomes:'预测期已结束，等待目标到期',collecting:'前瞻积累中',insufficient_samples:'样本不足',candidate_for_independent_confirmation:'独立确认候选',no_clear_improvement:'未见明确改善',version_retired:'版本已结束，保留原始尝试',protocol_retired:'输入协议已升级，旧尝试保留为开发记录'};
    if(data?.continuation_policy)put(panel,'p','新登记接续期为 '+data.continuation_policy.evaluation_sessions+' 个交易日 · '+data.continuation_policy.version,'hint');
    if(data?.scoring_version)put(panel,'p','结果行情截至 '+data.through+' 的常规收盘 · '+data.scoring_version,'meta');
    const summaries=new Map((data?.summaries||[]).map(row=>[row.id,row]));
    const retired=plan=>['version_retired','protocol_retired'].includes(summaries.get(plan.id)?.status);
    let archive;
    const ordered=[...(data?.plans||[])].sort((a,b)=>(retired(a)?2:summaries.get(a.id)?.status==='scheduled'?1:0)-(retired(b)?2:summaries.get(b.id)?.status==='scheduled'?1:0));
    for(const plan of ordered){
      const summary=summaries.get(plan.id);
      if(retired(plan)&&!archive)archive=details(panel,'历史模型与已结束的实验');
      const box=put(retired(plan)?archive:panel,'article',null,'event-card'),bar=put(box,'div',null,'bar');put(bar,'h3',plan.id);
      const run=button('运行本实验',()=>ResearchJobs.submit('/v1/research/experiments/'+plan.id+'/runs',run,'research:experiment:'+plan.id,'模型对照'));
      run.dataset.job='research:experiment:'+plan.id;bar.append(run);
      put(box,'p',plan.hypothesis);put(box,'p',plan.symbols.join(' · ')+' · '+plan.start+' 至 '+plan.end+' · '+plan.model_version,'meta');
      const comparisons={public:'公开资料对照。C 使用现有宏观证据，D 再加入当时已保存的公开宏观、净发行与分类仓位。',macro:'宏观对照：C 原始宏观资料，D 同样资料加入领先多因子；两组均去除公司新闻。',news:'新闻对照：C AI 综合判断，D 加入结构化新闻；BF 在统计模型中加入盈利特征。'};
      put(box,'p',comparisons[plan.comparison||'news'],'hint');
      if(plan.predecessor_id)put(box,'p','接续 '+plan.predecessor_id+' · 原计划起点 '+plan.planned_start+' · '+plan.continuation_protocol,'meta');
      if(summary&&(summary.can_run===false||['version_retired','protocol_retired'].includes(summary.status))){run.disabled=true;run.textContent=summary.status==='scheduled'?'等待预测期':'预测期已结束';delete run.dataset.job;}
      if(summary){
        put(box,'strong',statuses[summary.status]||summary.status);
        const primary=summary.pairs['D-C'];
        if(primary?.max_possible_dates!=null){
          put(box,'p','本期 '+plan.evaluation_sessions+' 个交易日 · D-C 有效配对 '+primary.dates+' / '+plan.minimum_dates+' 日 · 本期最多可达 '+primary.max_possible_dates+' 日','meta');
          const counts=details(box,'配对样本构成');
          put(counts,'p','已冻结 '+summary.entry_dates+' 个入组日，两组均给出方向 '+primary.directional_dates+' 日。');
          put(counts,'p','按标的计数 · 至少一组中性 '+primary.neutral_targets+' · 输出缺失 '+primary.incomplete_targets+' · 等待到期 '+primary.awaiting_targets+' · 行情缺失 '+primary.missing_prices+' · 零收益 '+primary.flat_targets);
          if(summary.superseded_runs||summary.excluded_runs)put(counts,'p','同日已替代 '+summary.superseded_runs+' 次 · 窗口或协议不符 '+summary.excluded_runs+' 次');
          if(primary.max_possible_dates<plan.minimum_dates)put(counts,'p','本期剩余交易日已不足以达到预设门槛。');
        }
        box.append(table(['配对比较','有效日期','命中率差','日期区块 95% 区间'],Object.entries(summary.pairs).map(([key,row])=>[
          key,row.dates,pct(row.accuracy_difference==null?null:100*row.accuracy_difference,' pp'),row.ci95?row.ci95.map(value=>(100*value).toFixed(1)).join(' 至 ')+' pp':'等待到期样本'])));
        const matched=primary?.matched_momentum;
        if(matched){
          const pp=x=>x==null?'—':pct(100*x,' 个百分点');
          put(box,'p','三组同覆盖 · '+matched.dates+' 个到期日期 · 对照组较动量 '+pp(matched.control_lift)+
            ' · 候选组较动量 '+pp(matched.candidate_lift)+' · 增益倍数 '+(matched.gain_multiple==null?'待有效样本和稳定分母':number(matched.gain_multiple)+' 倍'),'meta');
          if(matched.tenfold_gap_ci95)put(box,'p','候选增益减十倍对照增益的日期区块区间 '+matched.tenfold_gap_ci95.map(pp).join(' 至 '),'hint');
        }
      }
      const protocol=details(box,'冻结协议与晋级条件');put(protocol,'p',plan.target);put(protocol,'p',plan.exclusions);put(protocol,'p',plan.promotion_rule);put(protocol,'p','登记于 '+when(plan.registered_at)+' · '+plan.ai_model+' · '+plan.protocol,'meta');
      const latest=data.runs?.find(r=>r.id===plan.id&&r.grades);
      if(latest){
        put(box,'h4','最近一次冻结预测');
        put(box,'p','记录 '+latest.revision_id+' · '+when(latest.generated_at)+' · 入场参考 '+latest.entry_date+' · 到期 '+latest.due_date,'meta');
        box.append(table(['标的','动量基线 A','对照资料 C',plan.comparison==='news'?'加入结构化新闻 D':'加入多因子 D'],Object.entries(latest.grades).map(([symbol,g])=>[symbol,g.A??'—',g.C??'—',g.D??'—'])));
      }
    }
    if(data?.runs.length){const runs=details(panel,'各组执行、覆盖与计算成本');runs.append(table(['实验 / 时间','组别','状态 / 训练日期','AI 调用数 / 秒','配对资格'],data.runs.flatMap(run=>run.arms.map(arm=>[
      run.id+' / '+when(run.generated_at),arm.arm,arm.status+' / '+arm.training_dates,arm.calls.length+' / '+number(arm.elapsed_seconds),
      ({verified:'独立上下文已核验',exploratory:'探索样本',incomplete:'输出未全',registered:'按原协议'})[run.eligibility]||'按原协议']))));}
    const create=details(panel,'登记新的独立实验'),form=put(create,'form',null,'experiment-form');
    const field=(title,value)=>{const label=put(form,'label',title),input=put(label,'input');input.value=value;input.required=true;return input;};
    const id=field('实验编号',''),hypothesis=field('预先规定的假设',''),symbols=field('固定标的，最多五个，用逗号分隔','US_MARKET,XLK.US,XLP.US,NVDA.US,KO.US');
    const comparison=put(put(form,'label','比较资料'),'select');
    const choices=[['macro','结构化宏观因子'],['news','结构化新闻']];if(!isolated)choices.push(['public','公开配置资料']);
    for(const [value,title] of choices)comparison.append(new Option(title,value));
    if(isolated)put(create,'p','登记时固定绑定会话的模型。服务运行时按交易日使用两个独立的临时上下文。','hint');
    const submit=put(form,'button','冻结并登记');submit.type='submit';
    const message=put(create,'p',null,'hint');form.onsubmit=async event=>{event.preventDefault();submit.disabled=true;
      try{await api('/v1/research/experiments',{method:'POST',body:{id:id.value,hypothesis:hypothesis.value,comparison:comparison.value,symbols:symbols.value.split(',').map(value=>value.trim()).filter(Boolean)}});UI.invalidate('/v1/research/experiments');message.textContent='已登记。执行器按日运行，结果会持续保存。';}
      catch(error){message.textContent=error.message;}finally{submit.disabled=false;}};
    (data?.limitations||[]).forEach(value=>put(panel,'p',value,'hint'));
    (data?.gaps||[]).forEach(value=>put(panel,'p',value,'hint'));
  }
  async function view(ctx,mode){
    ctx.root.replaceChildren();RatingHistory.subnav(ctx.root,'/history?mode='+mode);
    const names={events:'事件研究',probabilities:'概率校准',experiments:'模型对照'};
    ctx.setTitle(names[mode],mode==='events'?'证据':'验证 / 实验');
    document.getElementById('page-description').textContent={events:'核对事件、来源与时间，比较公布前后的市场反应。',probabilities:'跟踪真实预测、到期结果与独立校准。',experiments:'在固定目标与输入时点下比较不同研究方法。'}[mode];
    const panel=put(ctx.root,'section',null,'panel');put(panel,'h2',names[mode]);
    try{await ({events,probabilities,experiments}[mode])(ctx,panel);}
    catch(error){if(ctx.alive()&&error.name!=='AbortError')put(panel,'p','尚无可用研究结果：'+error.message+'。已排队任务完成后可刷新查看。','muted');}
  }
  window.ResearchEvidenceViews={view,timeline,chart};
})();
