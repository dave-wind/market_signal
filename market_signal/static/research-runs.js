(() => {
  'use strict';
  const {node,put,link,when,api,table,button,chip,ledger,pct,number,details}=UI;
  const url='/v1/research/';
  const labels={strength:'股价涨跌有多少跟着大盘和行业走？还有多少来自公司自身？',price_check:'对照原价和前复权价，检查分红、拆股等因素对涨跌幅的影响。',
    agriculture_review:'只读取指定版本的天气、作物、供需和农业行情。可从板块情报选择农业观测版本。',
    thesis_review:'用当时的资料解释股价为什么这样走，看看哪些变化会推翻原判断。参考收盘后才完成的分析只供回看。',
    news_impact:'从冻结新闻、市场和行业证据独立研判，不向模型提供原答案。',
    market_evidence:'选择标的获取一份新快照，或填写已有数据版本直接复用。导入与自动采集分别归档。仅研究，不访问券商账户。',
    transmission:'按原评级当时的证据，核对经济发布、公司事件、盈利预期与同行强弱。',
    change_review:'比较同一个标的、同一段时间的两份判断，看看分歧在哪。',portfolio_review:'用收盘时核对过的价格，看看哪些标的给模拟组合带来的风险最大。',
    market_risk:'比较波动和回撤，核对跨市场交易日。',sector_selection:'11 个行业保留 6 个原方向，另外 5 个中性。与同覆盖的价格基准配对。'};
  const pp=x=>pct(x,' 个百分点');
  function field(parent,title,choices,value,type='text'){
    const host=put(parent,'label',null,'v4-field');
    put(host,'span',title);
    const el=put(host,choices?'select':'input');
    if(choices)for(const [v,t] of Object.entries(choices)){const o=put(el,'option',t);o.value=v;}
    else{el.type=type;if(type==='number')el.min='1';}
    if(value!=null)el.value=value;
    return el;
  }
  function showPacket(host,packet){
    const op=packet.question.operation,f=packet.facts;
    const bar=put(host,'div',null,'bar');
    put(bar,'h3','冻结事实 · '+packet.through);
    chip(bar,packet.model_version);
    if(packet.gaps.length)put(host,'p','资料不足　'+packet.gaps.join('、'),'job-warning');
    else if(op==='strength'||op==='transmission')ledger(host,[
      {label:packet.question.symbol+' 绝对收益',value:pct(f.stock_pct),note:f.start&&f.end?f.start+' 至 '+f.end:'截至 '+packet.through+' 的 20 个交易日'},
      {label:'相对 SPY',value:pp(f.stock_minus_spy_pp),note:f.peer+' 相对 SPY '+pp(f.peer_minus_spy_pp)},
      {label:'相对 '+f.peer,value:pp(f.stock_minus_peer_pp),note:'同业参照与市场分别计量'}]);
    else if(op==='price_check'){
      ledger(host,[{label:'原价收益',value:pct(f.raw_pct)},{label:'前复权收益',value:pct(f.forward_pct)},
        {label:'口径差',value:pp(f.difference_pp),note:f.sign_changed?'方向不同':'方向一致'}]);
      if(f.actions.length)host.append(table(['交易日','类型','观察因子','核验'],f.actions.map(a=>[a.day,a.kind,a.observed_factor,a.result])));
      if(f.source_gaps.length)put(host,'p',f.source_gaps.join('、'),'job-warning');
    }else if(op==='market_risk'){
      ledger(host,[{label:'近 20 日实现波动率',value:number(f.realized_annual_vol_pct['20'])+'%',note:'年化口径'},
        {label:'20 日最大收盘回撤',value:number(f.trailing_max_drawdown_20_pct)+'%'},
        {label:'跨资产确认',value:f.cross_session||'资料不足',note:f.same_day_confirmed?'同日可用':'缺少当日确认，旧数据只作背景'}]);
      if(f.volatility_model?.status==='research_only'){
        const v=f.volatility_model;
        put(host,'p','研究模型估计未来 20 日年化波动率 '+number(v.annualized_volatility_pct)+'% · 训练标签截止 '+v.training_last_label+'，只供研究。','hint');
      }
      if(f.current_risk)put(host,'p','当日标普指数 '+pct(f.current_risk.spx_change_pct)+'，VIX '+pct(f.current_risk.vix_change_points,' 点')+' · '+when(f.current_risk.collected_at),'hint');
      if(f.control?.brier){
        const b=f.control.brier;
        put(host,'p','五日状态历史检验 · '+f.control.forecasts+' 次，Brier 误差越低越好。','hint');
        host.append(table(['无条件频率','状态转移','保留已知 15 日'],[[b.unconditional,b.transition,b.known_15]]));
      }
    }else if(op==='portfolio_review'){
      put(host,'p','模拟目标 · '+f.samples+' 日样本，组合贝塔 '+number(f.beta_spy)+'，年化波动率 '+number(f.annual_vol_pct)+'%。','hint');
      host.append(table(['同业分组','包含标的','目标占比','方差贡献'],Object.entries(f.groups).map(([s,r])=>[s,r.symbols.join('、'),number(r.weight*100)+'%',number(r.risk*100)+'%'])));
    }else if(op==='market_evidence'){
      const x=f.observations, q=x.quote, c=x.capital, o=x.options, m=x.metrics;
      const src={terminal_api:'本机行情接口',sdk_hmac:'OpenAPI 直连',codex:'Codex 导入',external_api:'外部接口导入',offline_file:'离线文件'};
      put(host,'p',f.symbol+' · 数据版本 #'+packet.revisions.market+' · '+(src[f.source]||f.source)+' · 采集于 '+when(f.observed_at),'hint');
      ledger(host,[
        {label:'报价与涨跌',value:q?number(q.last)+' / '+pct(q.change_pct):'暂无数据',note:q?when(q.at)+' · '+(q.fresh_at_capture?'采集时有效':'采集时已过期'):''},
        {label:'分类成交净额占比',value:pct(c?.net_to_classified_pct),note:c?when(c.at):'暂缺'},
        {label:'认沽 / 认购成交比',value:number(o?.volume?.put_call??o?.volume_pc),note:o?o.day+' · 前 '+(o.volume?.prior_samples??o.prior_samples)+' 日中位数 '+number(o.volume?.own_median??o.prior_median):'暂缺'}]);
      const rows=[];
      if(o){
        rows.push(['期权成交量',number(o.calls)+' 认购 / '+number(o.puts)+' 认沽','成交量比 '+number(o.volume?.put_call??o.volume_pc)+' · 同口径中位数 '+number(o.volume?.own_median??o.prior_median)]);
        rows.push(['未平仓量',number(o.call_open_interest)+' 认购 / '+number(o.put_open_interest)+' 认沽','未平仓量比 '+number(o.open_interest?.put_call??o.open_interest_pc)+' · 同口径中位数 '+number(o.open_interest?.own_median)]);
        if(o.volume&&o.open_interest){
          rows.push(['期权成交合计',number(o.volume.total),'历史中位数 '+number(o.volume.total_median)]);
          rows.push(['未平仓合计',number(o.open_interest.total),'历史中位数 '+number(o.open_interest.total_median)]);
        }
      }
      if(c)rows.push(['成交净额',number(c.total_net)+' '+(c.unit==='USD'?'美元':'报价币种'),'按成交分类，不代表机构仓位']);
      if(m)rows.push(['估值和活跃度','市盈率 '+number(m.pe_ttm_ratio)+' / 市净率 '+number(m.pb_ratio),'换手率 '+pct(m.turnover_rate)+' · 量比 '+number(m.volume_ratio)]);
      if(x.ticks)rows.push(['逐笔样本',x.ticks.count+' 笔 · 均价 '+number(x.ticks.vwap),when(x.ticks.through)+' · '+x.ticks.session]);
      if(x.depth)rows.push(['买卖一档',number(x.depth.bid)+' / '+number(x.depth.ask),'价差 '+number(x.depth.spread_bps)+' bp · 无源时钟']);
      if(x.option_chain)rows.push(['期权链',x.option_chain.expiry+' · '+x.option_chain.listed+' 个合约','核验样本 '+x.option_chain.sample]);
      if(x.option_quote)rows.push(['样本期权报价',number(x.option_quote.last),when(x.option_quote.at)]);
      if(rows.length)host.append(table(['指标','观测','说明'],rows));
      const fields={capital:'成交分布',option_days:'期权统计',option_quote:'合约报价',depth:'盘口',ticks:'逐笔',quote:'报价',metrics:'估值',option_chain:'期权链'};
      const missing=Object.entries(f.limitations).map(([k,v])=>(fields[k]||k)+' · '+({no_data:'暂无有效读数',longbridge_permission:'行情权限不足',not_submitted:'导入未提供'}[v]||v));
      if(missing.length)put(host,'p',missing.join('　'),'job-warning');
    }else if(op==='news_impact'){
      host.append(table(['来源','标题','发布时间'],f.news.map(r=>[r.source,r.title,when(r.published_at)])));
    }else if(op==='agriculture_review'){
      put(host,'p','农业观测 #'+packet.question.data_revision+' · '+when(f.as_of)+' · '+f.basis,'hint');
      host.append(table(['市场代理','名称','涨跌','20 日目标口径'],Object.entries(f.markets)
        .filter(([,x])=>x.kind!=='company_sample').map(([k,x])=>[k,x.name,pct(x.change_pct),
          k==='MOO.US'?pp(x.trailing_target_20d):pct(x.trailing_target_20d)])));
      if(f.limitations.length)put(host,'p',f.limitations.join(' · '),'hint');
    }else if(op==='thesis_review'){
      put(host,'p',f.symbol+' · '+f.original.grade+' 档 · '+f.entry+' 至 '+f.due);
      put(host,'p','当时说什么情况会改变判断　'+f.original.falsifier);
      put(host,'p',f.basis,'hint');
      host.append(table(['冻结编号','可用时点','事实'],Object.entries(f.evidence).map(([k,r])=>[
        k.length>24?k.slice(0,12)+'…':k,when(r.observed_at||r.available_at),r.title||r.detail||r.value])));
    }else if(op==='change_review'){
      ledger(host,[{label:'原评级',value:f.before_grade??'未评级',note:'#'+packet.question.before},
        {label:'后续评级',value:f.after_grade??'未评级',note:'#'+packet.question.after},
        {label:'同一窗口收益',value:f.outcome_pct==null?(f.evaluation==='pending'?'待到期':'缺资料'):packet.question.symbol==='US_MARKET'?pct(f.outcome_pct):pp(f.outcome_pct),note:f.entry+' 至 '+f.due}]);
      if(f.before_evidence&&f.after_evidence){
        const m=packet.question.symbol==='US_MARKET';
        host.append(table(['版本','日线截止','金融条件','20 日动量','同步盘中相对 SPY'],
          [[packet.question.before,f.before_evidence],[packet.question.after,f.after_evidence]].map(([id,x])=>[
            '#'+id,x.session,x.cross_session,m?pct(x.momentum):pp(x.momentum),
            x.intraday_relative_pp==null?'—':x.intraday_relative_pp.toFixed(4)+' 个百分点 · '+when(x.intraday_at)])));
        put(host,'p',f.basis+(f.gain_pp==null?'':' 方向得分差 '+pp(f.gain_pp)),'hint');
      }
    }else if(op==='sector_selection'){
      host.append(table(['行业','代码','20 日相对 SPY'],Object.entries(f.sectors).sort((a,b)=>b[1].excess_20d_pp-a[1].excess_20d_pp)
        .map(([s,x])=>[x.name,s,pp(x.excess_20d_pp)])));
    }
    if(op==='transmission'&&!packet.gaps.length){
      put(host,'p','冻结至 '+when(f.cutoff)+' · 可追溯预期差 '+f.macro.surprises.length+' 条，相关公司事件 '+f.events.length+' 条。','hint');
      if(f.earnings.length)host.append(table(['财期','币种','本次每股盈利预期','上次预期','修订'],f.earnings.map(e=>[e.period,e.currency,e.estimate_eps_gaap,e.prior_edition_estimate_eps_gaap,e.estimate_delta])));
      if(f.events.length)host.append(table(['可见时间','事件','影响渠道'],f.events.map(e=>[when(e.available_at),e.title,e.exposures.map(x=>x.explanation).join(' / ')])));
      if(f.limitations.length)put(host,'p',f.limitations.join(' · '),'job-warning');
    }
    if(f.price_corrections)put(host,'p','含原价或收益修订　'+Object.keys(f.price_corrections).join('、'),'job-warning');
    const part=details(host,'查看版本、全部数据与请求摘要');
    put(part,'pre',JSON.stringify({request_id:packet.request_id,revisions:packet.revisions,facts:f},null,2),'v4-json');
  }
  const states={future:'尚未开始',awaiting_task:'等待准入',awaiting_close:'等待正式交付',awaiting_validation:'等待验证报告',
    no_official:'未见正式交付',blocked_data:'证据不足',unknown:'原因未知',failed:'任务失败',expired:'已过截止',
    submitted:'已提交，截止时未见结果',waiting_manual:'等待接管',queued:'排队中',retry_wait:'等待重试',running:'执行中',duplicate:'重复提交',
    late:'迟交',missing_targets:'行业不全',baseline_mismatch:'基准不符',window_mismatch:'窗口不符',
    pending:'待到期',observed:'已计分',missing_prices:'缺少行情',missing_price:'缺少行情',missing_quality:'缺少核验',
    disputed_close:'收盘有争议',disputed_edge:'跨日收益有争议',unrated:'未评级',exploratory:'探索性记录',
    triggered:'已触发',not_triggered:'未触发',qualitative:'定性反证'};
  const conditionText=c=>c.symbol+' 自参考收盘起 '+c.sessions+' 日相对 '+c.benchmark+
    (c.operator==='lt'?' 严格低于 ':' 严格高于 ')+c.threshold+' 个百分点';
  const fraction=(n,d)=>d?n+' / '+d:'暂无合格日期';
  function calendarPanel(panel,s){
    const rows=s.opportunities;
    if(!rows?.length)return;
    ledger(panel,[
      {label:'按时答卷 / 已过截止',value:fraction(s.delivered_dates,s.deadline_dates),note:'首个结果日 '+rows[0].due},
      {label:'已计分 / 应到期',value:fraction(s.dates,s.due_dates),note:'最后结果日 '+rows.at(-1).due},
      {label:'名单不同 / 相同',value:s.different_dates+' / '+s.same_dates,note:'分歧日平均差 '+pp(s.different_gain_pp)}]);
    const detail=details(panel,'全部 '+rows.length+' 个信号日与资料缺口');
    put(detail,'p','登记 #'+s.registration_revision+' · '+Object.entries(s.counts).map(([k,v])=>(states[k]||k)+' '+v).join('　'),'hint');
    const select=field(detail,'显示范围',{recent:'已开始和接下来五个日期',issues:'仅看缺口',all:'所有日期'},'recent');
    const list=put(detail,'div');
    function draw(){
      let left=5;
      const subset=rows.filter(r=>select.value==='all'||(select.value==='issues'?
        !['future','observed','pending','awaiting_close','awaiting_task','awaiting_validation'].includes(r.status):
        r.status!=='future'||left-- > 0));
      list.replaceChildren();
      if(!subset.length){put(list,'p','此范围内没有记录。','hint');return;}
      list.append(table(['信号日','入场','到期','进度','换入 / 换出','方向得分差'],subset.map(r=>[
        r.job_id?link(r.day,'/history?mode=research&job='+r.job_id):r.day,r.entry,r.due,
        (states[r.status]||r.status)+(r.reasons?' · '+r.reasons.join('、'):''),
        r.added?.length?r.added.join('、')+' / '+r.dropped.join('、'):r.overlap===s.plan.keep?'相同':'—',pp(r.gain_pp)])));
    }
    select.addEventListener('change',draw);draw();
    const notes={insufficient:'有效日期不足',degenerate:'块长覆盖全部样本，无法估计',sensitivity_only:'完整块少于三个，仅供敏感性参考',available:'探索区间'};
    detail.append(table(['区块','完整块数','95% 区间（百分点）','解释'],Object.entries(s.intervals).map(([k,r])=>[
      k+' 日',r.full_blocks,r.interval?r.interval.join(' 至 '):'—',notes[r.status]])));
  }
  function showDiagnostics(panel,d){
    const m=d.macro,r=d.risk;
    const total=key=>d.official.reduce((n,x)=>n+x[key],0);
    const old=d.official.flatMap(x=>x.historical.map(y=>({...y,revision:x.source_revision})));
    const bar=put(panel,'div',null,'bar');
    put(bar,'h2','研究复核 · 4.1');
    const a=put(bar,'a','冻结依据 JSON','text-link');
    a.href=url+'validation/diagnostics?revision='+d.validation_revision;
    put(panel,'p','验证 #'+d.validation_revision+' · 截至 '+d.through+' · 独立复核，原协议成绩保留。','hint');
    ledger(panel,[
      {label:'原反证可执行 / 已检查',value:total('compiled')+' / '+total('checked'),note:old.length+' 条旧原文可追加历史核验'},
      {label:'宏观事前预期 / 记录',value:m?m.pre_release+' / '+m.records:'—',note:m?m.eligible_instants+' 个合格发布时点':'缺少正式收盘资料'},
      {label:'波动率预测已到期',value:r.model.observed+' 日',note:'已冻结 '+r.rows.length+' 份预测'}]);
    if(old.length){
      const f=details(panel,'反证回看 · 原登记不变');
      f.append(table(['原评级','可核验条件','结果日','复核状态'],old.map(x=>[
        link('#'+x.revision,'/stocks/'+x.symbol+'?revision='+x.revision),conditionText(x.condition),x.window.due,states[x.status]||x.status])));
    }
    if(d.theses?.length){
      const b=details(panel,'独立反证答卷');
      b.append(table(['对象','参考版本','类别','结果'],d.theses.map(x=>[
        link(x.symbol,'/history?mode=research&job='+x.job_id),x.source_revision,
        ({historical:'历史回看',duplicate:'重复提交',prospective_review:'前瞻复核'})[x.cohort],states[x.status]||x.status])));
    }
    if(m){
      const box=details(panel,'宏观可见时间 · '+m.nonzero_instants+' 个时点有非零预期差');
      put(box,'p','正式版 #'+m.source_revision+' · 公布后 15 分钟内具备资料 '+m.within_15m+' 条，60 分钟内 '+m.within_60m+' 条。仅说明数据可用时点。','hint');
      box.append(table(['指标','公布','事前预期','实际值首见延迟','可用延迟'],m.rows.map(x=>[
        x.name,when(x.release_at),x.pre_release?'有':'无',x.observed_seconds==null?'—':number(x.observed_seconds/60)+' 分钟',
        x.usable_seconds==null?'—':number(x.usable_seconds/60)+' 分钟'])));
    }
    if(d.earnings?.rows?.length){
      const box=details(panel,'同财季每股盈利预期 · '+d.earnings.day);
      put(box,'p','按财季排序，列出尚无实际值的最早候选季度。披露状态待核实。只比较同一财期、币种和可核对的每股口径，单位为原币每股。','hint');
      const status={no_snapshot:'缺快照',unknown_period:'财期待核',rollover:'财期或币种不符',uncertain_basis:'口径待核',no_estimate:'缺估计值'};
      const delta=w=>w.status==='compared'?w.delta:status[w.status]||'—';
      box.append(table(['公司','财期','币种','本次估计','一日变化','五日变化','二十日变化'],
        d.earnings.rows.map(x=>[x.symbol,x.period,x.currency,x.estimate,...['1','5','20'].map(n=>delta(x.windows[n]))])));
    }
    for(const pair of d.pairs){
      const title=({macro:'宏观',news:'新闻',public:'公开资料'})[pair.comparison]||pair.comparison;
      const box=details(panel,title+'配对 · 转中性 '+(pair.changes.to_neutral||0)+' 项');
      const delta=x=>x?.accuracy_difference==null?'—':pp(100*x.accuracy_difference);
      put(box,'p',pair.id+' · 原命中差 '+delta(pair.registered)+'，核验价格后 '+delta(pair.verified)+'。方向得分另含中性，按日期等权。','hint');
      const scopes={market:'大盘',sector:'板块',stock:'个股',unrated:'未评级'};
      box.append(table(['范围','已观察 / 全部','计分日','方向得分差','避免损失 / 错过方向'],Object.entries(pair.scopes).map(([k,x])=>[
        scopes[k]||k,x.observed+' / '+x.targets,x.dates,pp(x.gain_pp),x.avoided+' / '+x.missed])));
      box.append(table(['入场','标的','C → D','到期','状态','得分差'],pair.rows.slice(-25).map(x=>[
        x.entry,x.symbol,(x.c??'—')+' → '+(x.d??'—'),x.due,states[x.window.status]||x.window.status,pp(x.gain_pp)])));
    }
    const risk=details(panel,'未来 20 日波动率与回撤预警');
    put(risk,'p','按同一批已核验收盘比较。此前至少 '+r.minimum+' 个预测日才启用各自历史第 80 百分位预警。回撤门槛 '+r.drawdown_threshold_pct+'%。','hint');
    if(!r.rows.length)put(risk,'p','等待首份当日预测，停机日不回填。','hint');
    else{
      risk.append(table(['方法','平均绝对误差','低估日','平均低估量','每百日误报','漏报 / 首次越线日'],[['预测模型',r.model],['过去 20 日',r.baseline],['VIX 预警',r.vix]].map(([n,x])=>[
        n,number(x.mae),n==='VIX 预警'?'—':fraction(x.undercount,x.observed),number(x.shortfall),number(x.false_per_100),fraction(x.missed_crossing_dates,x.first_crossing_dates)])));
      const signal=x=>({unavailable:'无预警资料',missed:'未提前识别',before_peak:'峰值前',before_crossing:'越线前'})[x.status]+(x.first?' · 提前 '+x.lead_sessions+' 日':'');
      if(r.episodes.length)risk.append(table(['回撤前高','首次越线','预测模型','过去 20 日','VIX'],r.episodes.map(x=>[
        x.peak,x.crossing,signal(x.model_pct),signal(x.baseline_pct),signal(x.vix_close)])));
      risk.append(table(['信号日','预测年化波动','基准','实际','最大回撤','状态'],r.rows.slice(-20).map(x=>[
        x.day,number(x.model_pct),number(x.baseline_pct),number(x.realized_pct),number(x.drawdown_pct),states[x.status]||x.status])));
    }
  }
  function scorePanel(root,data){
    const panel=put(root,'section',null,'panel');
    put(panel,'h2','同一入场日，哪一版参与验证');
    const c=data.cohorts;
    put(panel,'p',c.model_version+' · 截至 '+data.through+' · 仅计 20 日前瞻样本。不同口径有重合，不能相加。','hint');
    panel.append(table(['版本范围','条目','动量同向','反向','中性','已观察','配对日','日等权命中增量'],
      [['正式收盘',c.official],['日内最后可见',c.latest],['其他发布去重',c.other_editions]].map(([title,x])=>[title,x.targets,x.momentum_same,x.momentum_opposite,x.neutral,x.observed,x.paired_dates,pp(x.paired_delta_pp)])));
    if(c.grade_changes.length){
      put(panel,'p','有 '+c.substituted+' 项使用了后续版本，其中 '+c.grade_changes.length+' 项发生改档。','hint');
      panel.append(table(['参考入场','对象','正式版','后续版'],c.grade_changes.slice(-15).map(x=>[x.entry,x.symbol,
        link('#'+x.official+' · '+x.official_grade+' 档','/history?symbol='+x.symbol+'&revision='+x.official),
        link('#'+x.latest+' · '+x.latest_grade+' 档','/history?symbol='+x.symbol+'&revision='+x.latest)])));
    }
    const s=data.shadow;
    put(panel,'h3','行业同覆盖实验');
    put(panel,'p',s.status==='unregistered'?'尚未登记。历史计算与前瞻实验分别保存。':
      '观察窗口 '+s.window.join(' 至 ')+'，已配对 '+s.dates+' 日，平均差 '+pp(s.gain_pp)+'。不计入正式盘成绩。','hint');
    calendarPanel(panel,s);
    if(s.rows.length)panel.append(table(['收盘日','入场','到期','状态','增量'],s.rows.slice(-12).map(x=>[
      link(x.day,'/history?mode=research&job='+x.job_id),x.entry,x.due,x.status,pp(x.gain_pp)])));
    const box=put(root,'section',null,'panel'),head=put(box,'div',null,'bar'),out=put(box,'div');
    put(head,'h2','模拟调仓方式比较');
    put(out,'p','按原始回执、冻结行情与相同费率重放，不修改模拟账本。','hint');
    const compare=button('复算三种方式',async()=>{
      compare.disabled=true;
      try{
        const b=await api(url+'paper-comparison',{force:true});
        out.replaceChildren();
        const names={original:'原账本',staggered:'20 份轮换',band:'2 个百分点容差'};
        out.append(table(['方案','模拟净值（美元）','现金（美元）','累计费用','最大回撤','相对 SPY','同投入比例差'],
          Object.entries(b.results).map(([k,x])=>[names[k],number(x.nav_usd),number(x.cash_usd),number(x.cost_usd),x.max_drawdown_pct.toFixed(3)+'%',pp(x.excess_spy_pp),pp(x.excess_matched_pp)])));
        put(out,'p','同投入比例差使用上一收盘的非现金占比配置 SPY，其余现金按零收益计。','hint');
        put(out,'p','截至 '+b.through+'，合资格回执 '+b.receipts+' 份。轮换方案已运行 '+b.ramp_days+'/20 个起步交易日，各方案现金和风险敞口不同。','hint');
      }catch(e){out.replaceChildren(node('p',e.message,'job-warning'));}
      finally{compare.disabled=false;}
    });
    head.append(compare);
  }
  function composer(ctx,cap,scores){
    const panel=put(ctx.root,'section',null,'panel');
    const bar=put(panel,'div',null,'bar');
    put(bar,'h2','研究问题');
    chip(bar,cap.model_version);
    const fields=put(panel,'div',null,'v4-fields');
    const agri=ctx.route.query.get('agri');
    const op=field(fields,'功能',cap.operations,agri?'agriculture_review':'strength');
    const inputs=put(fields,'div',null,'v4-params');
    const help=put(panel,'p',null,'hint');
    const controls=put(panel,'div',null,'bar');
    const result=put(panel,'div',null,'v4-preview');
    result.setAttribute('aria-live','polite');
    let params={},seq=0;
    const reset=()=>{seq++;result.replaceChildren();};
    function configure(){
      reset();params={};inputs.replaceChildren();
      const key=op.value,changes=scores?.cohorts.grade_changes||[],last=changes.at(-1);
      help.textContent=labels[key];
      if(key==='strength'||key==='transmission')params.symbol=field(inputs,'关注股',Object.fromEntries(Object.keys(cap.peers).map(k=>[k,k])),'KO.US');
      if(key==='price_check'||key==='change_review')params.symbol=field(inputs,'代码',null,key==='price_check'?'SPY.US':last?.symbol);
      if(key==='strength'||key==='price_check')params.horizon=field(inputs,'交易日窗口',key==='strength'?{5:5,20:20,63:63}:{1:1,5:5,20:20,63:63},20);
      if(['strength','price_check','market_risk'].includes(key)){
        params.through=field(inputs,'交易日（留空取最近收盘）',null,null,'date');
        params.price_revision=field(inputs,'价格版本（可选）',null,null,'number');
      }
      if(key==='portfolio_review')params.session=field(inputs,'信号收盘日',null,scores?.through,'date');
      if(key==='news_impact')params.brief_revision=field(inputs,'综合简报版本',null,null,'number');
      if(key==='market_evidence'){
        params.instrument=field(inputs,'代码及市场',null,'NVDA.US');
        params.derivatives=field(inputs,'期权权限核对',{off:'不额外核对',on:'抽查一张美股期权'},'off');
        params.data_revision=field(inputs,'复用数据版本（可选）',null,null,'number');
      }
      if(key==='thesis_review')params.symbol=field(inputs,'普通股或行业 ETF',null,'AAPL.US');
      if(key==='agriculture_review')params.data_revision=field(inputs,'农业观测版本',null,agri,'number');
      if(['sector_selection','transmission','thesis_review'].includes(key))params.source_revision=field(inputs,'正式收盘评级版本',null,Object.values(scores?.cohorts.close_revisions||{}).at(-1),'number');
      if(key==='change_review'){
        params.before=field(inputs,'原评级版本',null,last?.official,'number');
        params.after=field(inputs,'后续评级版本',null,last?.latest,'number');
      }
    }
    op.addEventListener('change',configure);inputs.addEventListener('input',reset);configure();
    const calc=button('计算并核对证据',async()=>{
      reset();
      const n=seq,q={operation:op.value};
      for(const [k,input] of Object.entries(params)){
        if(!input.value)continue;
        q[k]=input.type==='number'||k==='horizon'?Number(input.value):input.value.trim();
      }
      if(q.symbol&&q.symbol!=='US_MARKET'){q.symbol=q.symbol.toUpperCase();if(!q.symbol.endsWith('.US'))q.symbol+='.US';}
      calc.disabled=true;
      try{
        const body={question:q};
        if(q.operation==='market_evidence'){
          if(!q.data_revision){
            body.market={symbol:(q.instrument||'').toUpperCase(),derivatives:q.derivatives==='on'};
            delete body.question;
          }
          delete q.instrument;delete q.derivatives;
        }
        const {packet,provider}=await api(url+'analyze',{method:'POST',body,signal:ctx.signal});
        if(!ctx.alive()||n!==seq)return;
        showPacket(result,packet);
        if(packet.status==='blocked_data')return;
        const action=button('提交模型研判 · '+(provider==='codex'?'Codex':'DeepSeek'),async()=>{
          const job=await ResearchJobs.submit(url+'analyze',action,null,cap.operations[q.operation],
            {action:'run',question:packet.question,expected_id:packet.request_id});
          if(job&&ctx.alive()&&seq===n)ctx.navigate('/history?mode=research&job='+job.id);
        },'button primary');
        result.append(action);
      }catch(e){if(n===seq&&ctx.alive())put(result,'p',e.message,'job-warning');}
      finally{calc.disabled=false;}
    },'button primary');
    controls.append(calc);
    put(controls,'span','计算后核对资料，再交由配置的模型分析。','hint');
  }
  async function view(ctx){
    ctx.setTitle('联合研判','研判 / 固定研究功能');
    document.getElementById('page-description').textContent='先核对数据，再看模型怎么解释、还有哪些可能。这里的分析单独保存，不会改动正式收盘评级。';
    const id=ctx.route.query.get('job');
    const load=path=>api('/v1/'+path,{signal:ctx.signal,force:true});
    try{
      const [cap,scores,history,rechecks]=await Promise.all([load('research/capabilities'),load('research/validation/cohorts').catch(()=>null),
        load('research/runs?limit=12').catch(()=>null),load('research/price-rechecks').catch(()=>null)]);
      if(!ctx.alive())return;
      ctx.root.replaceChildren();
      if(id){
        const panel=put(ctx.root,'section',null,'panel');
        panel.append(link('← 新建研究','/history?mode=research'));
        const job=await load('analysis-jobs/'+id);
        if(job.task?.kind!=='research-run')throw Error('这不是联合研判任务。');
        put(panel,'h2',cap.operations[job.task.operation]+' · '+job.task.provider);
        put(panel,'p',job.error_message||job.message,'hint');
        if(job.status==='succeeded'){
          const r=await load('analysis-jobs/'+id+'/result'),j=r.judgment;
          put(panel,'p',r.engine+' · '+when(r.completed_at),'muted');
          for(const [title,body] of [['怎么看',j.interpretation],['还有一种可能',j.alternative],['什么情况会改变判断',j.falsifier]]){
            put(panel,'h3',title);put(panel,'p',body);
          }
          if(j.choices)panel.append(table(['行业','原判断','理由','什么会改变判断'],j.choices.map(x=>[x.symbol,x.keep?'保留':'中性',x.reason,x.falsifier])));
          if(j.fact_ids){
            put(panel,'p','已反映部分　'+j.already_reflected);
            put(panel,'p',j.condition?conditionText(j.condition):'定性反证　'+j.qualitative_reason);
            put(panel,'p','事实编号　'+j.fact_ids.join('、'),'hint');
          }
          put(panel,'p','引用　'+j.evidence_ids.join('、'),'hint');
          showPacket(panel,r.packet);
        }else panel.append(button('刷新进度',ctx.reload));
      }else composer(ctx,cap,scores);
      if(scores){
        const diagnostics=put(ctx.root,'section',null,'panel');
        put(diagnostics,'p','正在读取冻结验证与反证记录…','hint');
        load('research/validation/diagnostics?revision='+scores.validation_revision).then(data=>{
          if(!ctx.alive())return;
          diagnostics.replaceChildren();
          showDiagnostics(diagnostics,data);
        }).catch(e=>{if(ctx.alive())UI.error(diagnostics,'复核暂不可用　'+e.message,ctx.reload);});
        scorePanel(ctx.root,scores);
      }
      else put(ctx.root,'p','暂时无法读取验证数据，仍可使用独立的研究功能。','hint');
      if(history?.length){
        const runs=put(ctx.root,'section',null,'panel');
        put(runs,'h2','近期联合研判');
        runs.append(table(['研究任务','模型','提交时间','进度'],history.map(x=>[
          link(cap.operations[x.task.operation]+(x.symbol==='US_MARKET'?'':' · '+x.symbol),'/history?mode=research&job='+x.id),
          x.task.engine,when(x.created_at),x.error_message||x.message])));
      }
      if(rechecks){
        const checks=put(ctx.root,'section',null,'panel');
        put(checks,'h2','原价与复权历史复核');
        put(checks,'p',(rechecks.cadence==='monthly'?'月度':'周度')+' · '+rechecks.sessions+' 个交易日 · 待查 '+rechecks.pending.length+' 个标的。','hint');
        if(rechecks.rows.length)checks.append(table(['代码','复核至','状态','修订日','缺口','隔离段'],rechecks.rows.map(r=>[
          r.symbol,r.through,r.status,r.changed_days.length,r.missing,r.blocked_edges.length])));
      }
    }catch(e){if(ctx.alive())UI.error(ctx.root,e.message,ctx.reload);}
  }
  window.ResearchRuns={view};
})();
