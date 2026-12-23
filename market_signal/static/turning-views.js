(() => {
  'use strict';
  const {node,put,table,details,link,when,pct,number,api}=UI;
  const url='/v1/research/turning-points';
  const phase={pre:'盘前',regular:'盘中',post:'盘后',overnight:'夜盘'};
  const states={up:'偏强',down:'偏弱',range:'震荡',mixed:'方向分歧',insufficient:'证据不足'};
  const scenarios={strengthening:'趋势转强',weakening:'趋势走弱',rebound:'短期反弹观察',pullback:'短期回落观察',
    up_watch:'短线偏强，确认不足',down_watch:'短线偏弱，确认不足',range:'短期震荡',mixed:'方向分歧',insufficient:'证据不足'};
  const progress={started:'首次预警',tracking:'跟踪中',invalidated:'已失效',expired:'已到期',none:'未触发'};
  const outcomes={pending:'待确认',hit:'已提前提示',false_alert:'误报',unscorable:'缺少核验价格',duplicate:'重复提示',miss:'漏报',unobservable:'覆盖不足'};
  const prices={awaiting_entry:'等待首个后续价格',missing_entry:'后续价格缺失',awaiting_close:'待收盘',
    missing_prices:'核验价格缺失',no_entry_before_close:'收盘前没有后续价格'};
  const fraction=v=>v==null?'—':number(100*v)+'%';
  const side=d=>d==='up'?'向上':d==='down'?'向下':'';
  const lead=m=>m==null?'—':number(m/60)+' 小时';
  function archive(parent,rid,label){
    if(!rid)return;
    const a=put(parent,'a',label,'text-link');a.href=url+'/windows/'+rid;a.target='_blank';a.rel='noopener';
  }
  function poll(ctx,reader){
    let timer;
    const refresh=async()=>{
      try{if(!document.hidden&&ctx.alive())await reader();}
      finally{if(ctx.alive()&&!ctx.signal.aborted)timer=setTimeout(refresh,60000);}
    };
    ctx.signal.addEventListener('abort',()=>clearTimeout(timer),{once:true});
    refresh();
  }
  function warning(parent,title,w,origin){
    const box=put(parent,'div',null,'turn-warning');
    put(box,'strong',title+' · '+side(w?.direction)+(progress[w?.state]||'未触发'));
    if(!origin)return;
    put(box,'p','首次发布 '+when(origin.published_at)+' · '+(phase[origin.phase]||''));
    put(box,'small','到期 '+when(w.expires_at),'meta');
    const original=origin.call;
    for(const reason of original.reasons||[])put(box,'p',reason,'meta');
    const originalRule=title==='价格拐点'?original.absolute_warning?.falsifier:original.falsifier;
    if(originalRule)put(box,'p','失效条件 · '+originalRule,'hint');
    const initial=title==='价格拐点'?original.absolute_warning:original;
    if(initial?.confirmation_frequency!=null)put(box,'p','同条件历史确认频率 '+fraction(initial.confirmation_frequency)+' · '+initial.training_revisions.length+' 次已到期预警','meta');
    archive(box,origin.revision,'打开首次发布的证据');
  }
  function signal(host,d){
    const l=d.latest;
    put(host,'p','1–5 个交易日 · 趋势与拐点','eyebrow');
    if(!l){put(host,'h2',d.issue||'等待首个已完成窗口');return;}
    const c=l.call;
    put(host,'h2',scenarios[l.scenario]||states[c.trend]);
    put(host,'p',(l.stale?'上次记录 · ':'')+(phase[l.phase]||'')+' · 窗口结束 '+when(l.end),'meta');
    put(host,'p','价格方向 '+states[c.trend]+'　相对 '+c.benchmark+' '+states[c.relative_trend]);
    if(d.validation?.first_observed_at)put(host,'small','首次趋势记录 '+when(d.validation.first_observed_at),'meta');
    if(c.reasons?.length)put(host,'p',c.reasons[0],'meta');
    if(c.phase_history?.length)put(host,'p',c.phase_history.map(r=>phase[r.phase]+' '+pct(r.absolute_pct)).join(' → '),'meta');
    if(l.macro?.outlook)put(host,'p','宏观 · '+l.macro.outlook,'meta');
    warning(host,'价格拐点',c.absolute_warning,d.first_alert);
    warning(host,'相对强弱拐点',c,d.first_relative_alert);
    for(const [axis,first] of Object.entries(d.first_issued||{})){
      if(first&&first.revision!==(axis==='absolute'?d.first_alert:d.first_relative_alert)?.revision)
        archive(put(host,'p',null,'meta'),first.revision,(axis==='absolute'?'价格':'相对强弱')+'首次留档 '+when(first.published_at));
    }
    if(l.stale)put(host,'p','当前时段尚待新的有效窗口。','hint');
  }
  function evidence(host,d){
    const l=d.latest;if(!l)return;
    const c=l.call,f=c.factors,m=l.macro;
    const section=details(host,'本次依据、宏观背景与失效条件');
    put(section,'p','实际发布 '+when(l.published_at)+' · 参考收盘 '+l.reference_day+' · '+d.model_version,'meta');
    (c.reasons||[]).forEach(r=>put(section,'p',r));
    if(c.phase_history?.length){
      put(section,'h3','最近四个交易时段');
      section.append(table(['时段','截至（纽约）','标的涨跌','行业涨跌','市场涨跌','标的相对参照'],
        c.phase_history.map(r=>[phase[r.phase],when(r.end),pct(r.absolute_pct),pct(r.sector_pct),pct(r.market_pct),pct(r.relative_pp,' 个百分点')])));
      put(section,'p','各段从该时段首根成交线的开盘价算起。缺少边界成交时留空。','hint');
    }
    if(f.volume_ratio!=null)put(section,'p','同期成交量 '+number(f.volume_ratio)+' 倍 · 对照过去同一时刻的 '+f.controls+' 期 · 价格冲量标准分 '+number(f.absolute_z)+' · 相对冲量标准分 '+number(f.relative_z),'meta');
    if(f.absolute_score!=null)put(section,'p','价格方向分 '+number(f.absolute_score)+'，相对方向分 '+number(f.relative_score)+'。下一有效窗口低于 +0.25 会撤销偏强判断，高于 −0.25 会撤销偏弱判断。中间区域只有在累计变化和同刻冲量也较小时才判震荡。','hint');
    put(section,'p','价格方向按波动调整后的累计涨跌 45%、同刻冲量 25%、同业涨跌广度 20%、共同宏观背景 10% 加权。各项限幅至 ±1，缺项时按可用权重重新归一。拐点还要求此前五日方向相反，并得到当期动量、行业和至少六成有效同业支持。','hint');
    put(section,'p',d.group.basis+' 有效同业 '+(c.eligible_peers||[]).length+'/'+c.peer_total+' 家。','hint');
    put(section,'p','哪些变化会推翻股价转向的判断　'+(c.absolute_warning?.falsifier||'这个时段的资料还不够。'));
    put(section,'p','哪些变化会推翻相对强弱的判断　'+(c.falsifier||'这个时段的资料还不够。'));
    (c.gaps||[]).forEach(g=>put(section,'p',g==='缺行情的同业已从广度分母中剔除'?'部分同行缺少报价，计算涨跌家数时已排除。':g,'hint'));
    Object.entries(c.peer_gaps||{}).forEach(([s,reason])=>put(section,'p',s+' · '+reason,'meta'));
    put(section,'h3','当时可见的宏观背景');
    put(section,'p',m?.outlook||'宏观读数暂缺');
    if(m?.as_of)put(section,'p',when(m.as_of)+' · 宏观规则分 '+number(m.score)+' · '+(m.status==='partial'?'部分因子可用':m.score==null?'缺少可用分值':'已登记'),'meta');
    if(m?.factors?.length)section.append(table(['因子','观测','规则贡献'],m.factors.map(i=>[i.name,number(i.value)+' '+(i.unit||''),number(i.contribution)])));
    (m?.releases||[]).forEach(r=>put(section,'p',r.name+' · '+r.period+' · 公布 '+number(r.actual)+' '+(r.unit||'')+' · 发布前预期 '+number(r.pre_release_forecast)+' · '+when(r.available_at),'meta'));
    (m?.upcoming||[]).forEach(r=>put(section,'p','待发布 · '+r.name+' · '+when(r.release_at),'meta'));
    (l.events||[]).forEach(e=>put(section,'p','事件线索 · '+e.title+' · 首次可见 '+when(e.available_at),'meta'));
    if(l.event_issue)put(section,'p',l.event_issue,'hint');
    archive(section,l.revision,'打开本窗口原始证据');
    const changes=d.validation?.trend_changes;
    if(changes?.length){
      const history=details(host,'趋势判断时间线');
      history.append(table(['实际发布时间','时段','1–5 日价格判断','相对 '+c.benchmark],changes.map(r=>{
        const stamp=node('span');archive(stamp,r.revision,when(r.published));
        return [stamp,phase[r.phase],scenarios[r.scenario],states[r.relative_trend]];
      })));
    }
  }
  function metrics(section,title,h,relative=false){
    if(!h?.statistics)return;
    const s=h.statistics;put(section,'h3',title);
    put(section,'p','首次预警 '+s.alerts+' 次 · 完整到期 '+s.matured+' 次 · 命中 '+s.hits+' 次 · 误报 '+s.false_alerts+' 次 · 漏报 '+s.missed+' 次');
    put(section,'p','误报占到期可核预警 '+fraction(s.false_alarm_share)+' · 漏报占可观测转折 '+fraction(s.miss_rate)+' · 提前时间中位数 '+lead(s.median_lead_minutes),'meta');
    put(section,'p','待确认 '+s.pending+' · 已提前确认但未满五日 '+s.early_hits+' · 无法核验的预警 '+s.unscorable+' · 覆盖不足的转折 '+s.unobservable_events,'meta');
    if(s.matured)put(section,'p','历史确认频率 '+fraction(s.confirmation_rate)+' · Beta(1,1) 平滑 '+fraction(s.confirmation_rate_beta11)+
      (s.confirmation_rate_block95?' · 五日分块 95% 区间 '+s.confirmation_rate_block95.map(fraction).join(' 至 '):' · 独立交易日不足以估计分块区间'),'meta');
    if(h.calibration?.scored)put(section,'p','按宏观状态逐期核验 '+h.calibration.scored+' 次 · Brier '+number(h.calibration.brier)+' · 合并样本基准 '+number(h.calibration.pooled_brier),'meta');
    if(h.alerts?.length)section.append(table(['首次发布时间','预警','核验','提前',relative?'第 1 / 5 日相对收益':'第 1 / 5 日价格收益'],h.alerts.map(a=>{
      const cell=node('div');archive(cell,a.revision,when(a.at));
      const moves=[1,5].map(i=>{const r=a.returns?.[i];return r?.status==='observed'?(relative?pct(r.excess_pp,' 个百分点'):pct(r.absolute_pct)):prices[r?.status]||'待核验';});
      return [cell,side(a.side),outcomes[a.status]||a.status,lead(a.lead_minutes),moves.join(' / ')];
    })));
    if(h.confirmations?.length)section.append(table(['独立确认日','方向','结果','可用窗口 / 应有'],h.confirmations.map(e=>[e.day,side(e.side),outcomes[e.status]||e.status,e.covered+' / '+e.expected])));
  }
  function resultTable(section,d){
    const v=d.validation;
    if(!v){put(section,'p',d.validation_issue||'尚无可核验记录。');return;}
    put(section,'p','趋势验证期 '+v.from_day+' 至 '+v.through+'。提前量从首次实际发布到独立收盘确认，按自然时间计算。盘中持续更新窗口，日线在收盘核验后计入结果。');
    metrics(section,'价格拐点',v.absolute_warnings);metrics(section,'相对强弱拐点',v,true);
    if(v.coverage)section.append(table(['时段','实际归档','可判趋势','应有窗口'],Object.entries(v.coverage).map(([p,x])=>[phase[p],x.observed,x.usable,x.expected])));
    const rows=[];
    for(const h of [1,5]){const c=v.outcomes?.[h]?.counts||{};
      const pair=k=>(c[k+'_hits']||0)+' / '+(c[k+'_rated']||0);
      rows.push([h+' 日',pair('absolute'),pair('absolute_persistence'),pair('relative'),pair('persistence'),pair('sector_only'),pair('close_only')]);}
    section.append(table(['到期','价格命中 / 判断','价格延续基准','相对命中 / 判断','相对延续基准','行业基准','相对突破基准'],rows));
    if(v.scenario_outcomes?.length)section.append(table(['当时判断','第 1 日价格结果','第 5 日价格结果','批次','解释版本'],
      v.scenario_outcomes.map(x=>[scenarios[x.scenario],states[x.day1],states[x.day5],x.samples,x.version])));
    put(section,'p','每天每时段取首次有效判断。用发布后首个同步成交窗口作价格起点。震荡要求期间各次常规收盘都在 ±0.5 × 冻结的 20 日波动 × √交易日数以内。独立拐点要求价格或相对价格在此前反向走势后首次突破前五个收盘的区间。漏报只计前五日窗口覆盖达八成的转折。','hint');
  }
  function verification(host,d,ctx){
    const section=details(host,'真实数据验证 · 提前量、误报与漏报');
    const label=put(section,'label','查看截至交易日 '),input=put(label,'input');
    input.type='date';input.max=d.validation?.through||d.checked_at.slice(0,10);
    const results=put(section,'div');resultTable(results,d);
    let request=0;
    input.onchange=async()=>{
      const token=++request;
      try{
        const selected=input.value?await api(url+'/'+encodeURIComponent(d.symbol)+'?through='+input.value,{signal:ctx.signal}):d;
        if(!ctx.alive()||token!==request)return;
        results.replaceChildren();resultTable(results,selected);
      }catch(e){if(ctx.alive()&&token===request&&e.name!=='AbortError')results.textContent='所选日期的验证暂不可用。';}
    };
  }
  function mount(ctx,host,extra,symbol){
    host.hidden=true;let key='';
    poll(ctx,async()=>{
      try{
        const d=await api(url+'/'+encodeURIComponent(symbol),{force:true,signal:ctx.signal});
        if(!ctx.alive()||!d?.supported)return;
        const stamp=JSON.stringify([d.latest?.revision,d.latest?.stale,d.validation?.audit_revision,d.validation?.coverage,d.issue]);
        if(key===stamp)return;key=stamp;
        const open=[...(extra.querySelectorAll?.('details')||[])].map(x=>x.open);
        host.hidden=false;host.className='turn-card';host.parentElement?.classList.add('has-short-trend');
        const selected=extra.querySelector?.('input[type=date]')?.value;
        host.replaceChildren();extra.replaceChildren();signal(host,d);evidence(extra,d);verification(extra,d,ctx);
        if(selected){const date=extra.querySelector('input[type=date]');date.value=selected;date.onchange();}
        [...(extra.querySelectorAll?.('details')||[])].forEach((x,i)=>{x.open=Boolean(open[i]);});
      }catch(e){if(ctx.alive()&&e.name!=='AbortError'){key='';host.hidden=false;host.replaceChildren(node('p','短线趋势暂时无法读取，正在等待刷新。','hint'));}}
    });
  }
  function overview(ctx,host,cells){
    poll(ctx,async()=>{
      try{
        const d=await api(url,{force:true,signal:ctx.signal});if(!ctx.alive()||!d?.groups)return;
        const subjects=d.groups.flatMap(g=>[g.proxy,...g.targets].map(s=>({s,g,c:g.calls?.[s]})));
        if(cells){for(const [s,cell] of cells){
          const c=subjects.find(x=>x.s===s)?.c;cell.textContent=c?(d.stale?'上次 · ':'')+scenarios[c.scenario]:'—';
          if(c&&d.published_at)put(cell,'small',when(d.published_at),'ticker-label');
        }if(!host)return;}
        host.replaceChildren();put(host,'h2','板块短线趋势与拐点');
        put(host,'p',(d.stale?'上次窗口 · ':'')+(phase[d.phase]||'等待首个窗口')+(d.published_at?' · 发布 '+when(d.published_at):'')+' · '+d.groups.length+' 个板块','meta');
        host.append(table(['跟踪标的','1–5 日价格趋势','相对强弱','价格拐点','相对拐点'],subjects.map(({s,g,c})=>
          [link((s===g.proxy?g.name:s.replace('.US',''))+' · '+s,ResearchRouting.stockPath(s)),
           c?scenarios[c.scenario]:'待采集',states[c?.relative_trend]||'—',c?side(c.direction)+progress[c.state]:'—',c?side(c.relative_direction)+progress[c.relative_state]:'—'])));
      }catch(e){if(ctx.alive()&&e.name!=='AbortError'&&!cells)host.textContent='板块趋势暂时无法读取。';}
    });
  }
  window.TurningViews={mount,overview};
})();
