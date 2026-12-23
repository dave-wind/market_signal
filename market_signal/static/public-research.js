(() => {
  'use strict';
  const {put,node,link,details,table,when,number,api}=UI;
  const status={observed:'已读到来源',reviewed:'已核验存档',last_known:'上次可得',unavailable:'暂缺'};
  function form(parent,label,placeholder,value,submitText,run){
    const f=put(parent,'form',null,'bar'),field=put(f,'input');
    field.setAttribute('aria-label',label);field.placeholder=placeholder;field.value=value||'';field.maxLength=100;
    const send=put(f,'button',submitText,'button');send.type='submit';
    f.addEventListener('submit',async e=>{
      e.preventDefault();if(send.disabled)return;send.disabled=true;
      try{await run(field.value.trim());}finally{send.disabled=false;}
    });
    return field;
  }
  function listing(parent,sources,symbol=''){
    const fields=[];
    for(const [key,snapshot] of Object.entries(sources||{})){
      const d=snapshot.data;
      const delayed=snapshot.refresh_overdue?'后台核验已延期 · 上次核验 '+when(snapshot.checked_at):null;
      if(!d){fields.push([key,'—','—','—',[snapshot.issue||'待收录',delayed].filter(Boolean).join(' · ')]);continue;}
      const prefix=d.title||key;
      for(const v of d.rows){
        const name=node('div',v.label);const source=put(name,'small',null,'ticker-label');source.append(link(prefix,d.url));
        const amount=node('div',number(v.value)+' '+(v.unit==='价格'?'来源原币（币种待核）':v.unit));
        for(const [part,value] of Object.entries(v.components||{}))put(amount,'small',part+' '+number(value),'ticker-label');
        const basis=node('div',status[snapshot.status]||'待核验');
        put(basis,'small',d.basis,'ticker-label');
        if(d.published_on)put(basis,'small','原文发布日期 '+d.published_on,'ticker-label');
        if(snapshot.issue)put(basis,'small',snapshot.issue,'ticker-label');
        if(delayed)put(basis,'small',delayed,'ticker-label');
        if(snapshot.available_at)put(basis,'small','本机首次取得此版本 '+when(snapshot.available_at),'ticker-label');
        let stamp=v.period;
        if(v.observed_at)stamp=/\.(HK|SH|SZ|BJ)$/.test(symbol)
          ?new Date(v.observed_at).toLocaleString('zh-CN',{timeZone:'Asia/Shanghai',hour12:false})+' UTC+8':when(v.observed_at);
        fields.push([name,amount,v.previous==null?'—':number(v.previous),stamp,basis]);
      }
    }
    if(fields.length)parent.append(table(['观测','读数','前值','来源时间或统计期','覆盖与口径'],fields));
  }
  async function showText(ctx,host,item,symbol,revision,query){
    host.replaceChildren();put(host,'p','正在核对原文…','meta');
    const params=new URLSearchParams({q:query});if(symbol)params.set('symbol',symbol);if(revision)params.set('revision',revision);
    try{
      const out=await api('/v1/research/source-text/'+encodeURIComponent(item.id)+'?'+params,{signal:ctx.signal});
      if(!ctx.alive())return;
      host.replaceChildren();host.append(link(out.title,out.url));
      if(!out.hits?.length)put(host,'p',out.status==='unavailable'?'原文暂时无法读取 · '+out.issue:'已读范围内没有匹配段落。','hint');
      for(const hit of out.hits||[])put(host,'p','第 '+hit.position+' '+out.unit+' · '+hit.text);
      if(out.revision)put(host,'small',out.method+' · 原文版本 '+out.revision+' · 摘要 '+out.sha256.slice(0,12)+(out.limited?' · 检索范围受限':'')+(out.method==='PDF'?' · 图表和公式请看原件':''),'meta');
      if(out.status==='last_known')put(host,'p',out.issue,'hint');
    }catch(err){if(ctx.alive())host.replaceChildren(node('p',err.message,'hint'));}
  }
  function documentSearch(ctx,parent,items,symbol,revision){
    if(!items?.length)return;
    const select=put(parent,'select');select.setAttribute('aria-label','选择原始文档');
    for(const item of items){const option=put(select,'option',(item.day||item.published_period||'')+' · '+(item.form?item.form+' · ':'')+item.title);option.value=item.id;}
    const actions=put(parent,'div'),output=put(parent,'div');output.setAttribute('aria-live','polite');
    form(actions,'原文关键词','输入关键词或留空预览','','核对原文',query=>{
      const item=items.find(r=>r.id===select.value)||items[0];
      return showText(ctx,output,item,symbol,revision,query);
    });
  }
  function security(ctx,parent,symbol=''){
    if(symbol)companyReview(ctx,parent,symbol);
    const section=details(parent,symbol?'公开行情、股东与原始公告':'跨市场证券与管理人披露');
    const controls=put(section,'div'),out=put(section,'div');out.setAttribute('aria-live','polite');
    form(controls,'证券代码或管理人 CIK','例如 NVDA.US、00700.HK、600519.SH 或 CIK:1067983',symbol,'查资料',async text=>{
      if(!text)return;
      out.replaceChildren(node('p','正在读取公开资料…','meta'));
      try{
        const data=await api('/v1/research/public-security/'+encodeURIComponent(text),{signal:ctx.signal,force:ctx.force});
        if(!ctx.alive())return;
        out.replaceChildren();put(out,'h3',data.symbol+' · '+(data.filings?.issuer||'公开资料'));
        listing(out,data.quotes,data.symbol);
        if(data.financials)listing(details(out,'年度财报指标'),{'年报':data.financials});
        if(data.holders){const h=details(out,'公开股东及各自报告日');listing(h,{'股东样本':data.holders});}
        const ix=data.filings;
        if(ix){put(out,'h4',ix.publisher+' · '+ix.documents.length+' 份');
          if(ix.issue)put(out,'p',ix.issue,'hint');
          if(ix.documents.length){
            out.append(table(['披露日','表格 / 文件','报告期'],ix.documents.map(d=>[d.day,link((d.form?d.form+' · ':'')+d.title,d.url),d.period||'—'])));
            documentSearch(ctx,out,ix.documents,data.symbol,ix.revision);
          }
        }
      }catch(err){if(ctx.alive())out.replaceChildren(node('p',err.message,'hint'));}
    });
  }
  const exact = v => v==null?'—':v.toLocaleString('zh-CN',{maximumFractionDigits:6});
  function earningsQuarter(parent,q){
    const company=q.issuer;
    const area=details(parent,q.period+' · '+(company?'已核首份公告':'等待核实首份公告'));
    const amounts=[['营收（美元）','revenue'],['GAAP 稀释每股收益（美元／股）','eps']];
    area.append(table(['项目','披露前共识','公司实际','实际减预期','共识取得时间'],amounts.map(([label,key])=>{
      const m=q.metrics[key];
      return [label,exact(m.estimate),exact(m.actual),exact(m.difference),m.revision?when(m.seen_at)+' · 版本 '+m.revision:'缺事前存档'];
    })));
    const early=q.first_frozen_eps;
    if(early)put(area,'p','首份评级存档的 EPS 预期 '+exact(early.eps)+' 美元／股 · '+when(early.seen_at)+' · 版本 '+early.revision,'meta');
    if(company){
      const original=put(area,'p');original.append(link('公司首份业绩公告',company.url));
      put(original,'span',' · 发布于 '+company.published_on+' · 财季截至 '+company.quarter_end+
          ' · 营收第 '+company.paragraphs.revenue+' 段，每股收益第 '+company.paragraphs.eps+' 段');
      put(area,'small','本机取得 '+when(company.observed_at)+' · 公告版本 '+company.revision,'meta');
    }
    for(const [label,g,source] of [['上次公告给本季的指引',q.prior_guidance,q.prior_guidance],
                                  ['本次公告给下季的指引',company?.guidance,company]]){
      if(!g){if(company)put(area,'p',label+'待核。','meta');continue;}
      const p=put(area,'p',label+' · '+g.period+' 营收 '+exact(g.revenue/1e9)+' 十亿美元，上下浮动 '+g.band_pct+'% · ');
      p.append(link(source.published_on+' 公告第 '+g.paragraph+' 段',source.url));
    }
    if(q.guidance_difference!=null)put(area,'p','实际营收减管理层上次指引中值 '+exact(q.guidance_difference/1e9)+' 十亿美元。');
  }
  function companyReview(ctx,parent,symbol){
    const panel=details(parent,'行业对照与财报验证'),body=put(panel,'div');let loaded=false;
    panel.addEventListener('toggle',async()=>{
      if(!panel.open||loaded)return;loaded=true;
      try{
        const r=await api('/v1/research/company-review/'+encodeURIComponent(symbol),{signal:ctx.signal,force:ctx.force});
        if(!ctx.alive())return;
        body.replaceChildren();
        if(!r.revision){put(body,'p','尚无该标的的行业对照存档。','meta');return;}
        const c=r.classification;
        put(body,'p','截至 '+r.through+' 常规收盘 · 前复权收益之差（百分点）');
        if(r.proxy){
          const p=put(body,'p',c.industry+' · '+r.proxy+' · ');p.append(link('基准基金投资范围',r.methodology_url));
        }else put(body,'p','行业基准待核，仅展示大盘对照。','meta');
        if(c){
          put(body,'small','行业资料取得于 '+when(c.observed_at)+' · 分类版本 '+c.revision,'meta');
          if(c.business)put(details(body,'公司主营资料'),'p',c.business);
        }
        const header=['交易日','个股相对 SPY'];
        if(r.proxy)header.push('个股相对 '+r.proxy,'行业相对 SPY');
        body.append(table(header,r.returns.map(row=>{
          const cells=[row.sessions,exact(row.stock_market)];
          return r.proxy?cells.concat(exact(row.stock_industry),exact(row.industry_market)):cells;
        })));
        put(body,'small','研究版本 '+r.revision+' · 核验于 '+when(r.checked_at),'meta');
        put(body,'small','收盘数据版本 '+Object.entries(r.price_revisions).map(([t,n])=>t+' #'+n).join('、'),'meta');
        if(r.costs){
          const cost=r.costs;put(body,'h4','采购成本与毛利率');
          const rows=cost.surveys.map(s=>[s.name,s.period,exact(s.value),'采购价格扩散指数']);
          rows.push(...cost.margins.map(m=>['公司毛利率',m.period,exact(m.value)+'%','财务资料版本 '+cost.financial_revision]));
          if(rows.length)body.append(table(['观测','统计期','数值','口径'],rows));
          if(!cost.surveys.length||!cost.margins.length)put(body,'p','采购价格或公司毛利率资料暂缺。','hint');
          if(cost.macro_revision)put(body,'small','宏观资料版本 '+cost.macro_revision+' · 观测于 '+when(cost.macro_seen_at),'meta');
          put(body,'p','采购价格指数高于 50 表示报告涨价的企业多于报告降价的企业。若采购涨价持续且公司无法通过提价抵消，后续毛利率应承压。比较下一份财报时，还需核对产品组合与季节性。');
        }
        if(r.earnings){
          put(body,'h4','逐季财报对账');
          put(body,'small','公告仅有发布日期时，共识截至纽约前一日结束。','meta');
          r.earnings.quarters.forEach(q=>earningsQuarter(body,q));
        }
        [...(r.issues||[]),...(r.earnings?.issues||[])].forEach(m=>put(body,'p',m,'hint'));
      }catch(err){loaded=false;if(ctx.alive())body.replaceChildren(node('p',err.message,'hint'));}
    });
  }
  function releaseComparison(card,c){
    const r=c.reconciliation;
    put(card,'p','对冻结研究条件的判定 · '+r.verdict);
    if(r.disputed)put(card,'p','不同资料对实际值的记录存在分歧。','hint');
    else if(r.actual&&r.frozen&&r.frozen_difference==null)put(card,'p','实际值与冻结记录的来源、单位或倍率尚未对齐。','hint');
    const observations=[['冻结时预期',r.frozen],[r.forecast_final===false?'最新同源预期（公布前可修订）':'公布前最后同源预期',r.last_forecast],['本机首次观测实际值',r.actual]];
    card.append(table(['观测','数值','单位与倍率','取得时间与事实版本'],observations.map(([label,o])=>
      [label,exact(o?.value),o?[o.unit,o.multiplier==null?null:'×'+o.multiplier].filter(Boolean).join(' '):'—',
       o?when(o.seen_at)+' · #'+o.fact_id:'待取得'])));
    if(r.actual){
      const unit=['%','百分比'].includes(r.actual.unit)?' 个百分点':r.actual.unit||'';
      const diff=v=>v==null?'—':exact(v)+unit;
      put(card,'p','公布值减去事先记录的预期 '+diff(r.frozen_difference)+' · 公布值减去同一来源的最后预期 '+diff(r.last_difference));
    }
    const reaction=r.reaction;
    put(card,'h4','发布后 15 与 60 分钟市场反应');
    if(!reaction){put(card,'p','等待同一发布事件及对应分钟行情。','meta');return;}
    put(card,'p',reaction.title+' · '+when(reaction.clock_at)+(reaction.series_count>1?' · 同时公布 '+reaction.series_count+' 项，价格反应反映整组消息。':''));
    if(reaction.revision)card.append(link('查看该次事件研究及历史对照','/history?'+new URLSearchParams({
      mode:'events',event:reaction.event_key,revision:reaction.revision})));
    const rows=[];
    for(const symbol of ['SPY.US','QQQ.US','TLT.US','UUP.US']){
      for(const m of [15,60]){
        const w=reaction.windows.find(row=>row.symbol===symbol&&row.minutes===m);
        const problem=w?.confounded_by.length?'重叠事件 · '+w.confounded_by.join('、'):w?.reason||'';
        rows.push([symbol,'+'+m, w?.status==='observed'?exact(w.return_pct)+'%':'—',
          problem||(w?.status==='observed'?'已核对':'窗口暂缺'),w?.revision?'#'+w.revision:'—']);
      }
    }
    card.append(table(['代理','分钟','涨跌幅','覆盖与混杂','研究版本'],rows));
  }
  function market(ctx,parent,catalog){
    const panel=details(parent,'公开宏观数据与机构配置');
    const body=put(panel,'div'),cases=put(panel,'div');let loaded=false;
    panel.addEventListener('toggle',async()=>{
      if(!panel.open||loaded)return;loaded=true;
      try{
        const data=await api('/v1/research/public-market',{signal:ctx.signal,force:ctx.force});
        if(!ctx.alive())return;
        const count=Object.values(data.sources).filter(s=>s.data?.rows?.length).length;
        put(body,'p',count+' / '+data.expected+' 组有可查读数，各行保留自身统计期。','meta');listing(body,data.sources);
        if(data.checks?.length){
          put(cases,'h3','发布前已冻结的机构假设检验');
          put(cases,'p','每次公布检验本系统事前写下的条件。机构原文中的预测保留各自期限。','meta');
          for(const c of data.checks.slice(-12)){
            const card=details(cases,c.name+' · '+when(c.release_at)+' · '+c.status);
            put(card,'p',c.question);put(card,'small','研究问题冻结于 '+when(c.frozen_at)+' · 机构资料版本 '+c.catalog_revision,'meta');
            for(const v of c.views){const p=put(card,'p');p.append(link(v.publisher,v.url));put(p,'span',' · '+v.view+'（'+v.horizon+'）');if(v.locator)put(p,'small',v.locator,'ticker-label');}
            const result=c.outcome;
            if(result?.url){
              card.append(link('会议官方原文',result.url));
              if(result.passage)put(card,'p','第 '+result.passage.position+' '+result.unit+' · '+result.passage.text);
              put(card,'small','本机取得 '+when(result.seen_at)+' · 原文版本 '+result.revision,'meta');
            }else if(c.reconciliation){
              releaseComparison(card,c);
            }else if(result){
              const delta=result.surprise;
              const direction=delta==null?'缺事前预期':delta>0?'高于事前预期':delta<0?'低于事前预期':'符合事前预期';
              const unit=result.unit||'来源单位待核';
              put(card,'p',direction+' · 首次观测 '+result.first_actual+' · 同源事前预期 '+(result.pre_release_forecast??'待补')+' · 差值 '+(delta??'待补'));
              put(card,'small','来源单位 '+unit+(result.multiplier?' · 倍率 '+result.multiplier:''),'meta');
            }
          }
        }
      }catch(err){loaded=false;if(ctx.alive())body.replaceChildren(node('p',err.message,'hint'));}
    });
    security(ctx,parent);
    if(catalog?.sources?.length)documentSearch(ctx,details(parent,'机构研报与论文原文核对'),catalog.sources,null,catalog.revision);
  }
  window.PublicResearch={market,security};
})();
