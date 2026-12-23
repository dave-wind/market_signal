(() => {
  'use strict';
  const {node,put,api,details,table,link,chip,number,when}=UI;
  const root='/v1/research/agriculture';
  const names={outlook:'NOAA 气候展望',drought:'美国干旱监测',crop:'USDA 作物周报',wasde:'USDA 供需月报'};
  const status={available:'可用',partial:'部分缺失',stale:'已过期',season_ended:'生长季结束',refresh_failed:'更新失败',missing:'暂无资料',
    missing_quality:'待核验',missing_prices:'行情缺口',abstained:'待核实',pending:'待到期',observed:'已观察',disputed:'价格待核',outside_session:'时段不符'};
  const crops={corn:'玉米',soybean:'大豆',soybeans:'大豆',wheat:'小麦','winter wheat':'冬小麦','spring wheat':'春小麦'};
  const stages={condition:'优良率',planted:'播种',emerged:'出苗',silking:'吐丝',blooming:'开花','setting pods':'结荚',headed:'抽穗',harvested:'收获'};
  const qty=(x,unit='')=>x==null?'—':number(x)+unit;
  const change=(x,unit='')=>x==null?'—':(x>0?'+':'')+number(x)+unit;
  const span=w=>w?w.start.slice(5)+' 至 '+w.end.slice(5):'—';
  const category=r=>r?({A:'偏暖',N:'气温正常',B:'偏冷'})[r.temperature]+' · '+({A:'偏湿',N:'降水正常',B:'偏干'})[r.precipitation]:'—';
  const usable=(d,key)=>['available','partial'].includes(d.coverage[key]);
  function conditions(d){
    const entries=Object.entries(d.states);
    const cpc=d.releases.outlook?.data.windows,usdm=d.releases.drought?.data;
    const weather=usable(d,'outlook')?cpc?.['6-10']:null;
    const states=Object.values(weather?.states||{});
    const warmDry=states.filter(r=>r.temperature==='A'&&r.precipitation==='B').length;
    const dry=usable(d,'drought')?Object.values(usdm?.states||{}).filter(r=>r.map_date===usdm.source_date):[];
    const rising=dry.filter(r=>r.d2_week_pp!=null&&r.d2_week_pp>0).length;
    const pairs=dry.filter(r=>r.d2_week_pp!=null).length;
    return {entries,cpc,usdm,weather,states,warmDry,rising,pairs};
  }
  function climate(box,d){
    const {entries,cpc,usdm}=conditions(d);
    if(!cpc&&!usdm?.states)return;
    const panel=details(box,'产区天气与干旱 · '+entries.length+' 个样本州');
    put(panel,'p','NOAA 把气温和降水与常年比较。D2 及以上表示严重或更重的干旱，面积占比按全州计算，无法直接推算多少农田受损。','hint');
    const old=d.releases.outlook?.previous;
    panel.append(table(['样本州','未来 6–10 天 · '+span(cpc?.['6-10']),'未来 8–14 天 · '+span(cpc?.['8-14']),
      '干旱图日期','D2 及以上','较上周'],entries.map(([code,name])=>{
        const row=usdm?.states?.[code];
        return [name,category(cpc?.['6-10'].states[code]),category(cpc?.['8-14'].states[code]),
          row?.map_date,qty(row?.d2,'%'),change(row?.d2_week_pp,' 个百分点')];
      })));
    if(old){
      put(panel,'p','上版 '+when(old.issued_at)+' 发布。两版有效期会滚动，仅比较展望变化。','hint');
      panel.append(table(['州','上版 '+span(old.windows['6-10']),'本版 '+span(cpc?.['6-10'])],entries.map(([k,name])=>[
        name,category(old.windows['6-10'].states[k]),category(cpc?.['6-10'].states[k])])));
    }
  }
  function balance(box,d){
    const supply=d.releases.wasde?.data;
    const progress=d.releases.crop?.data;
    const panel=details(box,'作物进度、单产与库存');
    if(supply?.rows){
      put(panel,'p',supply.source_date.slice(0,7)+' 供需月报 · '+supply.unit,'hint');
      panel.append(table(['作物','市场年度','单产','产量','用量','期末库存','库存修订','库存 / 用量'],Object.entries(supply.rows).map(([k,x])=>[
        crops[k],x.marketing_year,qty(x.yield_bu_acre),qty(x.production_mbu),qty(x.use_mbu),
        qty(x.ending_mbu),change(x.ending_mbu_change),qty(x.stocks_use_pct,'%')])));
    }
    if(progress?.rows){
      put(panel,'p',progress.source_date+' 周报 · '+(progress.season_ended?'本季已结束，仅作历史背景。':'')+progress.unit,'hint');
      panel.append(table(['作物','阶段','周末日期','本次','上周','五年均值','覆盖州数'],progress.rows.map(x=>[
        crops[x.crop],stages[x.stage],x.week,qty(x.progress??x.good_excellent,'%'),qty(x.previous,'%'),qty(x.five_year_average,'%'),x.states])));
    }
    if(!progress?.rows&&!supply?.rows)put(panel,'p','缺少可核对的 USDA 报告。','hint');
  }
  function evidence(box,d,fixed){
    box.replaceChildren();
    const top=put(box,'div',null,'bar');
    put(top,'h2','农业与极端气候');
    top.append(link('用这版资料复核','/history?mode=research&agri='+d.revision,'text-link'));
    const a=put(top,'a',(fixed?'冻结观测':'观测版本')+' #'+d.revision,'text-link');
    a.href=root+'?revision='+d.revision;
    if(!fixed)put(box,'div',null,'agri-latest');
    const phase={last_regular_close:'上次常规收盘',regular:'盘中',pre_market:'盘前'}[d.session]||'时段待核';
    put(box,'p',d.price_day+' 纽约 · '+phase+' · 行情覆盖 '+d.funds_available+'/5 · 采集于 '+when(d.observed_at),'hint');
    const cards=put(box,'div',null,'agri-markets');
    for(const s of ['MOO.US','DBA.US','CORN.US','SOYB.US','WEAT.US']){
      const r=d.markets[s],c=put(cards,'div',null,'agri-fund');
      put(c,'span',s.slice(0,-3)+' · '+r.name);
      const value=put(c,'strong',r.status==='available'?change(r.change_pct,'%'):(status[r.status]||'缺数'));
      value.dataset.dir=r.change_pct>0?'up':r.change_pct<0?'down':'flat';
      put(c,'small',r.status==='available'?qty(r.last,' 美元')+(r.basis==='verified_forward'?' · 复权涨跌':' · 报价'):'不参与判断');
    }
    put(box,'p','MOO 持有全球农业企业股票。其余为农产品期货基金，受换月影响，不能直接代表现货价。','hint');
    const {states,warmDry,weather,rising,pairs}=conditions(d);
    const supply=d.releases.wasde?.data;
    const lines=[
      ['偏暖且偏干',states.length?warmDry+' / '+states.length+' 州':'资料不足','6–10 天 · '+span(weather)],
      ['重旱面积占比上升',pairs?rising+' / '+pairs+' 州':'资料不足','D2 及以上 · 较上周'],
      ['美国期末库存修订',usable(d,'wasde')?Object.entries(supply.rows).map(([k,x])=>crops[k]+change(x.ending_mbu_change)).join('　'):'资料不足',
        (supply?.source_date?.slice(0,7)||'—')+' · 百万蒲式耳']];
    const list=put(box,'div',null,'agri-facts');
    for(const [label,value,note] of lines){
      const el=put(list,'div');put(el,'span',label);put(el,'strong',value);put(el,'small',note);
    }
    const strip=put(box,'div',null,'brief-strip');
    for(const [k,v] of Object.entries(d.coverage)){
      const date=d.releases[k]?.data.source_date;
      chip(strip,names[k]+' · '+(date?date.slice(0,k==='wasde'?7:10)+' · ':'')+(status[v]||v));
    }
    put(box,'p','预报偏暖、少雨，作物就会减产吗？还要看雨水少在哪个生长阶段、作物长势和库存怎么变。过期资料只供回看。','hint');
    climate(box,d);
    balance(box,d);
    const companies=Object.entries(d.markets).filter(([,x])=>x.kind==='company_sample');
    const firms=details(box,'产业链观察 · '+companies.length+' 家公司');
    firms.append(table(['公司','观察环节','股价（美元）','涨跌','报价时间'],companies.map(([s,x])=>[
      link(s,'/stocks/'+s),x.name,qty(x.last),change(x.change_pct,'%'),x.at?when(x.at):'—'])));
    put(firms,'p','这些公司没有按收入占比加权。原料涨价时，饲料和加工企业的成本也可能跟着涨。','hint');
    put(firms,'p','2026 年 10 月 1 日后，CTVA 观察植保，VYLR 观察种子业务。旧观测保留原标签，不能沿用为今天的业务分类。','hint');
    const more=details(box,'原始资料与接收时点');
    const allowed=['www.cpc.ncep.noaa.gov','droughtmonitor.unl.edu','www.usda.gov','esmis.nal.usda.gov'];
    more.append(table(['来源','首次采到本版','归档版本','状态'],Object.keys(names).map(k=>{
      const row=d.releases[k],url=row?.data.url;
      let item=names[k];
      if(url&&url.startsWith('https://')&&allowed.includes(new URL(url).hostname)){
        item=node('a',names[k]);item.href=url;item.target='_blank';item.rel='noopener noreferrer';
      }
      return [item,row?.data.source_date?when(row.observed_at):'—',d.revisions?.[k],status[d.coverage[k]]];
    })));
  }
  function validation(box,report){
    const part=details(box,'农业前瞻验证 · '+report.dates+' 个合格收盘日');
    put(part,'p','仅计实际归档的收盘简报。下一常规收盘起算，1、5 日跟踪，20 日为主。MOO 相对 SPY 用百分点，期货基金按绝对收益率。','hint');
    if(!report.dates){put(part,'p','暂时没有可以验证的收盘判断。历史补录不计入成绩。','hint');return;}
    part.append(table(['代码','模型','20 日到期','待到期','中性','待核实','缺数','动量配对','命中差'],report.summaries.map(x=>[
      x.code,x.model+' · '+x.prompt_version,x.observed,x.pending,x.neutral,x.abstained,x.missing,x.paired,change(x.hit_delta_pp,' 个百分点')])));
    part.append(table(['入场','产品','原判断','1 日','5 日','20 日','原简报'],report.rows.slice(-25).map(r=>[
      r.entry,r.code,r.direction,...r.points.map(p=>p.status==='observed'?change(p.result_pct,r.target==='relative_spy_pp'?' 个百分点':'%'):status[p.status]),
      rawLink('查看 #'+r.revision,'/v1/research/briefings/'+r.revision)])));
    if(report.limited)put(part,'p','仅显示近期 120 份收盘简报。','hint');
  }
  function rawLink(label,href){
    const a=node('a',label);a.href=href;a.target='_blank';a.rel='noopener noreferrer';return a;
  }
  async function mount(ctx,box,revision){
    put(box,'p','正在读取农业与气候资料…','hint');
    const get=p=>api(p,{signal:ctx.signal,force:true});
    let data;
    try{
      data=await get(root+(revision?'?revision='+revision:''));
    }catch(e){
      if(ctx.alive())box.replaceChildren(node('p','农业观测暂不可用，其他主题仍可查看。','hint'));
      return;
    }
    if(!ctx.alive())return;
    evidence(box,data,!!revision);
    if(!revision){
      get('/v1/research/runs?limit=20').then(async jobs=>{
        if(!Array.isArray(jobs)||!ctx.alive())return;
        const j=jobs.find(j=>j.status==='succeeded'&&j.task?.operation==='agriculture_review');
        if(!j)return;
        const r=await get('/v1/analysis-jobs/'+j.id+'/result');
        const el=box.querySelector('.agri-latest');
        if(!ctx.alive()||!el)return;
        const pin=r.packet.revisions.agriculture;
        el.append(link((pin===data.revision?'本版独立研判':'历史独立研判')+' · #'+pin+' · '+when(r.completed_at),
          '/history?mode=research&job='+j.id,'text-link'));
        if(pin===data.revision)put(el,'p',r.judgment.interpretation,'hint');
      }).catch(()=>{});
      try{
        const report=await get(root+'/validation');
        if(ctx.alive())validation(box,report);
      }catch(e){if(ctx.alive())put(box,'p','农业前瞻结果暂不可用。','hint');}
    }
  }
  window.AgriEvidence={mount};
})();
