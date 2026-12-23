(() => {
  'use strict';
  const {put,node,api,button,table}=UI;
  const sessions={full:'常规交易',half:'半日市',closed:'交易所休市',weekend:'周末休市',unknown:'开闭市待核实'};
  const states={scheduled:'待公布',published:'已公布',awaiting_value:'等待数据'};
  function select(parent,title,values,value,change) {
    const label=put(parent,'label',title),control=put(label,'select');
    values.forEach(([key,text])=>control.append(new Option(text,key)));
    control.value=value;control.onchange=()=>change(control.value);return control;
  }
  function releaseAnalysis(host,event){
    const open=[...host.children].some(child=>child.tagName==='DETAILS'&&child.open);
    host.replaceChildren();
    const analysis=event.analysis||{label:states[event.status],tone:'unknown'};
    const badge=put(host,'strong',analysis.label,'release-impact');badge.dataset.tone=analysis.tone;
    if(analysis.comparison){
      const {basis,delta}=analysis.comparison;
      put(host,'small','较'+basis+' '+(delta>0?'+':'')+delta.toLocaleString('zh-CN',{maximumFractionDigits:6}),'release-comparison');
    }
    if(!analysis.explanation&&!analysis.watch)return;
    const detail=UI.details(host,'解读与应对');detail.open=open;
    if(analysis.explanation)put(detail,'p',analysis.explanation);
    if(analysis.watch)put(detail,'p','接下来看　'+analysis.watch);
    if(analysis.basis_note)put(detail,'p',analysis.basis_note,'hint');
    const linkage=analysis.linkage;
    if(linkage){
      if(linkage.meeting_date){
        const periods=[...new Set((linkage.source_records||[]).map(x=>x.period))];
        put(detail,'p','纽约会议 '+linkage.meeting_date+' · 原始报告期 '+periods.join('、'),'meta');
        const refs=put(detail,'div',null,'edition-links');
        for(const v of linkage.source_records||[]){const a=put(refs,'a','事实 '+v.fact_id+' · '+v.period,'text-link');a.href='/v1/research/facts/by-id?ids='+v.fact_id;}
      }
      if(linkage.status==='expired')put(detail,'p','接管已过期 · 该次任务未发布评级。','meta');
      if(linkage.source_disagreement)put(detail,'p','不同来源给出的数字或单位不一致，核对前先不下结论。','job-warning');
      const lag=linkage.delays_seconds||{},seconds=n=>n==null?'—':Math.round(n)+' 秒';
      put(detail,'p','跨来源首次取得 '+seconds(lag.release_to_observation)+' · 首次取得至请求 '+seconds(lag.observation_to_request)+
        ' · 派发至接管 '+seconds(lag.dispatch_to_claim)+' · 接管至入库 '+seconds(lag.claim_to_commit),'meta');
    }
    const first=analysis.first_actual;
    if(first){
      const seconds=(new Date(first.seen_at)-new Date(event.timestamp))/1000;
      put(detail,'p',(first.historical_import?'历史收录':'该来源首次实见')+' '+first.value+' · '+UI.when(first.seen_at)+
        (!first.historical_import&&seconds>=0?' · 公布后 '+Math.round(seconds)+' 秒取得':''),'meta');
      const revised=analysis.revision;
      if(revised)put(detail,'p','修订为 '+revised.value+' · 较首次 '+(revised.delta>0?'+':'')+revised.delta+' · '+UI.when(revised.seen_at),'meta');
      for(const used of analysis.adoptions||[]){
        const record='/history?'+new URLSearchParams({symbol:'US_MARKET',date:used.history_date,end:used.history_date,revision:used.revision_id});
        detail.append(UI.link('采用 '+used.actual+' 的评级 '+used.revision_id+' · '+UI.when(used.published_at),record,'text-link'));
      }
      if(!analysis.adoptions?.length)put(detail,'p','尚无已核验的采用记录。','meta');
    }
    const reaction=analysis.reaction;
    if(reaction){
      for(const minutes of [15,60]){
        const row=reaction.windows.find(w=>w.symbol==='SPY.US'&&w.minutes===minutes);
        put(detail,'p','SPY 发布后 '+minutes+' 分钟 · '+(row?.status==='observed'&&row.return_pct!=null?UI.pct(row.return_pct):'窗口待核验'),'meta');
      }
      if(reaction.series_count>1)put(detail,'p','同刻发布多项数据，反应按事件组核验。','hint');
      detail.append(UI.link('查看市场反应 →','/history?'+new URLSearchParams({mode:'events',event:reaction.event_key,revision:reaction.revision}),'text-link'));
    }
  }
  function fillRow(cells,event){
    cells.time.replaceChildren();put(cells.time,'span',event.time_et.slice(11,16)+' 纽约');
    put(cells.time,'small',event.time_cn.slice(5,16).replace('T',' ')+' 北京','ticker-label');
    cells.title.replaceChildren();put(cells.title,'span',event.series_label||event.title);
    if(event.importance===3)put(cells.title,'span',' ★★★','importance');
    put(cells.title,'small',event.period,'ticker-label');
    cells.actual.replaceChildren();put(cells.actual,'strong',event.actual??'—');
    put(cells.actual,'small',[event.unit,event.multiplier&&event.multiplier!=='1'?'×'+event.multiplier:null].filter(Boolean).join(' '),'ticker-label');
    cells.estimate.textContent=event.estimate??'—';cells.previous.textContent=event.previous??'—';
    const signature=JSON.stringify(event.analysis||event.status);
    if(signature!==cells.signature){releaseAnalysis(cells.analysis,event);cells.signature=signature;}
  }
  window.CalendarView=async ctx => {
    if(ctx.route.query.get('view')==='sources')return RatingViews.sources(ctx);
    const query=ctx.route.query,weeks=query.get('weeks')||'2',start=query.get('start'),category=query.get('category')||'',high=query.get('high')==='1';
    const change=changes=>ctx.navigate(ResearchRouting.withQuery(ctx.route,changes),{scroll:false});
    try {
      const params=new URLSearchParams({weeks});if(start)params.set('start',start);
      const url='/v1/calendar?'+params;
      const data=await api(url,{signal:ctx.signal,force:ctx.force});if(!ctx.alive())return;
      const rows=new Map(),matches=event=>(!category||event.category===category)&&(!high||event.importance===3);
      ctx.root.replaceChildren();
      const toolbar=put(ctx.root,'div',null,'calendar-toolbar');
      const period=put(toolbar,'div',null,'button-group');
      const shift=offset=>{const date=new Date(data.start+'T12:00:00Z');date.setUTCDate(date.getUTCDate()+offset*7);change({start:date.toISOString().slice(0,10)});};
      period.append(button('← 上一周',()=>shift(-1)),button('本周',()=>change({start:null})),button('下一周 →',()=>shift(1)));
      const filters=put(toolbar,'div',null,'calendar-filters');
      select(filters,'范围',[['1','一周'],['2','两周']],weeks,value=>change({weeks:value}));
      select(filters,'经济类别',[['','全部'],...Object.entries(data.categories||{})],category,value=>change({category:value}));
      const label=put(filters,'label',null,'check-label'),check=put(label,'input');check.type='checkbox';check.checked=high;label.append(document.createTextNode('仅看三星'));check.onchange=()=>change({high:check.checked?'1':null});
      const status=put(ctx.root,'div',null,'view-toolbar');put(status,'strong',data.start+' — '+data.end);put(status,'span','纽约 / 北京双时区','meta');
      let shown=0;
      data.days.forEach(day=>{
        const events=day.events.filter(matches);shown+=events.length;
        const releases=(day.official_releases||[]).filter(event=>!category||event.category===category);
        if((category||high)&&!events.length&&!releases.length)return;
        const box=put(ctx.root,'article',null,'panel calendar-day'),head=put(box,'div',null,'bar');
        const weekday=new Intl.DateTimeFormat('zh-CN',{weekday:'long',timeZone:'UTC'}).format(new Date(day.date+'T12:00:00Z'));
        put(head,'h2',day.date+' · '+weekday);put(head,'span',sessions[day.session]+(day.closes_at?' · '+day.closes_at.slice(11,16)+' 纽约收盘':''),'meta');
        releases.forEach(release=>{const row=put(box,'p',null,'official-release');put(row,'small',(release.time_et||'时间待定')+' 纽约 · '+release.agency+' 官方日程');
          const link=put(row,'a',release.title);try{const url=new URL(release.url);if(['http:','https:'].includes(url.protocol)){link.href=url.href;link.target='_blank';link.rel='noopener noreferrer';}}catch{}
        });
        if(events.length)box.append(table(['发布时间','指标 / 报告期','公布','来源预期','前值','公布解读'],events.map(event=>{
          const cells={time:node('div'),title:node('div'),actual:node('div'),estimate:node('span'),previous:node('span'),analysis:node('div',null,'release-analysis')};
          rows.set(event.id,cells);fillRow(cells,event);
          return [cells.time,cells.title,cells.actual,cells.estimate,cells.previous,cells.analysis];
        })));
        else put(box,'p','当日暂无匹配的经济指标记录。','muted');
      });
      const count=put(status,'span',shown+' / '+data.count+' 条指标','meta');
      if(!shown&&(category||high)){const empty=put(ctx.root,'div',null,'empty-state');put(empty,'h2','当前筛选没有经济指标');empty.append(button('清除筛选',()=>change({category:null,high:null})));}
      const checked=put(ctx.root,'p','数据核对于 '+UI.when(data.as_of)+' · 每分钟核对更新','hint');
      const gaps=UI.details(ctx.root,'数据覆盖与缺口'),gapTitle=gaps.children[0];
      function coverage(issues){gaps.hidden=!issues.length;gaps.replaceChildren(gapTitle);issues.forEach(issue=>put(gaps,'p',issue));}
      coverage(data.issues);
      if(data.analysis_method){
        const method=UI.details(ctx.root,'这些数据怎么看');
        put(method,'p','先看实际公布值和预期相差多少，再看股市和债市的反应。经济走强有利于企业盈利，也可能让降息来得更晚。','hint');
        for(const source of data.analysis_method.references)method.append(UI.link(source.title,source.url,'method-source'));
      }
      let timer,busy=false,lastAsOf=data.as_of;
      const refreshButton=button('刷新日历',()=>refresh(),'button');status.append(refreshButton);
      function schedule(){clearTimeout(timer);if(ctx.alive()&&!ctx.signal.aborted)timer=setTimeout(refresh,60000);}
      async function refresh(){
        if(busy||!ctx.alive()||ctx.signal.aborted)return;
        if(document.hidden){schedule();return;}
        busy=true;refreshButton.disabled=true;
        try{
          const next=await api(url,{signal:ctx.signal,force:true});if(!ctx.alive())return;
          const events=next.days.flatMap(day=>day.events).filter(matches);
          if(events.length!==rows.size||events.some(event=>!rows.has(event.id))){ctx.reload();return;}
          events.forEach(event=>fillRow(rows.get(event.id),event));
          count.textContent=events.length+' / '+next.count+' 条指标';coverage(next.issues);
          lastAsOf=next.as_of;checked.textContent='数据核对于 '+UI.when(lastAsOf)+' · 每分钟核对更新';
        }catch(error){
          if(ctx.alive()&&error.name!=='AbortError')checked.textContent='更新暂缓 · 上次核对 '+UI.when(lastAsOf);
        }finally{busy=false;refreshButton.disabled=false;schedule();}
      }
      const visible=()=>{if(!document.hidden)refresh();};
      document.addEventListener('visibilitychange',visible);
      ctx.signal.addEventListener('abort',()=>{clearTimeout(timer);document.removeEventListener('visibilitychange',visible);},{once:true});
      schedule();
    }catch(error){if(ctx.alive()&&error.name!=='AbortError')UI.error(ctx.root,error.message,ctx.reload);}
  };
})();
