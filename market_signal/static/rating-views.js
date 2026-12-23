(() => {
  'use strict';
  const {node,put,link,api,button,grade,rating,when,day,pct,details,chip,ledger}=UI;
  const base='/v1/ratings',watch='/v1/research/watchlist';
  const slots={pre:'盘前版',close:'收盘版',query:'按需版'};
  const EXPAND={text:'依据',className:'cmp-row-expand'};
  function ratingUrl(symbol,revision){
    return base+(symbol?'/'+encodeURIComponent(symbol):'')+(revision?'?revision='+revision:'');
  }
  function editionLabel(book){
    if(book.evidence?.news_review)return '公司事件联动版'+(book.evidence.analysis?.mode==='codex'?' · Codex':'');
    const review=book.evidence?.macro_review;
    return (book.evidence?.analysis?.mode==='codex'?'Codex 手动分析 · ':'')+(review?(book.slot!=='query'?slots[book.slot]+' · 经济发布联动':review.origin==='verification'?'联动核验版':'经济发布联动版'):slots[book.slot]);
  }
  function editionInfo(parent,book,symbol='US_MARKET') {
    const review=book.evidence?.macro_review;
    if(review)put(parent,'p','触发 '+when(review.requested_at)+' · '+(review.releases.map(row=>row.name+' '+row.actual+' '+(row.unit||'')+(row.multiplier&&String(row.multiplier)!=='1'?' ×'+row.multiplier:'')).join('；')||'政策预期变化'),'meta');
    if(!book.revision_id)return;
    const links=put(parent,'div',null,'edition-links');
    if(book.history_date)links.append(link('查看本次记录 →','/history?'+new URLSearchParams({
      symbol,date:book.history_date,end:book.history_date,revision:book.revision_id}),'text-link'));
    const handoff=book.evidence?.analysis?.handoff_id;
    const data=put(links,'a',handoff?'冻结模型输入 JSON':'冻结评级 JSON','text-link');
    data.href=handoff?'/v1/research/manual-analysis/'+encodeURIComponent(handoff)+'?compact=true':'/v1/ratings?revision='+book.revision_id;
  }
  function trendComparison(parent,book,card){
    const comparison=book.trend_comparison;if(!comparison)return;
    const labels={opposed:'与趋势反向',aligned:'与趋势同向',neutral:'模型中性',unrated:'资料不足',no_baseline:'趋势无方向或缺数'};
    const describe=item=>{
      const call=comparison.calls[item.id],market=item.scope==='market';
      return labels[call.relation]+' · '+(market?'SPY 前 20 日收益 ':'前 20 日相对 SPY ')+
        pct(call.trailing_20d,market?'%':' 个百分点')+' · 未来 20 日'+UI.label(item);
    };
    if(card){
      if(comparison.calls[card.id])put(parent,'p',describe(card),'meta');
      return;
    }
    const section=put(parent,'section',null,'panel');
    put(section,'h2','本次研判与价格趋势');
    const counts={};
    for(const call of Object.values(comparison.calls))counts[call.relation]=(counts[call.relation]||0)+1;
    put(section,'p',Object.entries(labels).filter(([key])=>counts[key]).map(([key,name])=>name+' '+counts[key]+' 项').join(' · '));
    for(const item of book.cards.filter(c=>comparison.calls[c.id]?.relation==='opposed')){
      const row=put(section,'p');
      if(item.scope==='market')put(row,'strong',item.name);
      else row.append(link(item.name+' · '+item.id,ResearchRouting.stockPath(item.id)+'?revision='+book.revision_id,'text-link'));
      put(row,'span','　'+describe(item));
    }
    put(section,'p','按常规收盘检验 '+comparison.entry_date+' 至 '+comparison.due_date+'。市场看 SPY 涨跌，其余标的看相对 SPY 的表现。','hint');
  }
  function jobButton(ctx,parent,text,key,url,method='POST') {
    const item=button(text,()=>url.startsWith(base)&&method==='POST'
      ?ResearchJobs.submit(url,item,key,text):ctx.run(key,item,()=>api(url,{method}),ctx.route.path,text),'button primary');
    item.dataset.job=key;item.disabled=ctx.busy(key);parent.append(item);return item;
  }
  function watchMacro(ctx,host,parent,auditHost){
    let timer,busy=false;
    const feedback=put(parent,'p','','hint');
    function schedule(){clearTimeout(timer);if(ctx.alive()&&!ctx.signal.aborted)timer=setTimeout(refresh,60000);}
    async function refresh(){
      if(busy||!ctx.alive()||ctx.signal.aborted)return;
      if(document.hidden){schedule();return;}
      busy=true;
      try{
        const [forward,audit]=await Promise.allSettled(['/v1/research/macro-factors','/v1/research/release-linkage'].map(url=>api(url,{signal:ctx.signal,force:true})));if(!ctx.alive())return;
        if(forward.status==='fulfilled'){
          const open=new Set([...host.children].filter(n=>n.tagName==='DETAILS'&&n.open).map(n=>n.children[0].textContent));
          const next=node('div');showMacroFactors(forward.value,next);
          [...next.children].filter(n=>n.tagName==='DETAILS'&&open.has(n.children[0].textContent)).forEach(n=>{n.open=true;});
          host.replaceChildren(...next.children);
        }
        if(audit.status==='fulfilled')showReleaseLinkage(audit.value,auditHost);
        feedback.textContent=forward.status==='rejected'||audit.status==='rejected'?'部分自动核验暂缓，保留上次结果，稍后自动核对。':'';
      }catch(error){if(ctx.alive()&&error.name!=='AbortError')feedback.textContent='宏观更新暂缓，保留上次依据，稍后自动核对。';}
      finally{busy=false;schedule();}
    }
    const visible=()=>{if(!document.hidden)refresh();};
    document.addEventListener('visibilitychange',visible);
    ctx.signal.addEventListener('abort',()=>{clearTimeout(timer);document.removeEventListener('visibilitychange',visible);},{once:true});
    schedule();
  }
  function productKind(book,symbol,card){
    const type=book?.evidence?.product_types?.[symbol];
    if(type==='stock')return '普通股';
    if(card?.scope==='market')return '市场方向 · 以 SPY 为代理';
    if((book?.evidence?.crypto_market?.assets||[]).some(row=>row.proxy===symbol))return '加密主题 ETF · 现货信托代理';
    if(card?.scope==='sector')return '行业 ETF';
    return type?String(type):'待分类';
  }
  function scopeChips(card){
    return card.scope==='market'
      ?[['未来 20 个美股交易日','info'],['评价 SPY 涨跌方向']]
      :[['未来 20 个美股交易日','info'],['评价相对 SPY 的表现']];
  }
  function cardDetail(card){
    const box=node('div');
    put(box,'strong',UI.ratingSentence(card));
    const grid=put(box,'div',null,'reason-grid');
    card.reasons.forEach((reason,index)=>{const item=put(grid,'div',null,'reason');put(item,'span','0'+(index+1),'reason-number');put(item,'p',reason);});
    const falsifier=put(box,'div',null,'falsifier');put(falsifier,'strong',card.grade?'什么情况会改变判断':'什么时候再看');put(falsifier,'p',card.falsifier);
    return [box];
  }
  // Rows keep the comparison columns; the trailing cell toggles the frozen reasons and falsifier in place.
  function comparisonTable(parent,headers,rows,detail){
    const wrap=node('div',null,'tablewrap cmp-table'),table=put(wrap,'table'),head=table.createTHead().insertRow();
    const specs=headers.map(header=>typeof header==='string'?{text:header}:header);
    specs.forEach(spec=>{const cell=put(head,'th',spec.text,spec.className);cell.setAttribute('scope','col');});
    const body=table.createTBody();
    rows.forEach((values,index)=>{
      const row=body.insertRow();
      values.forEach((value,column)=>{
        const cell=row.insertCell();
        if(specs[column]?.className)cell.className=specs[column].className;
        if(value instanceof Node)cell.append(value);else cell.textContent=value==null?'—':value;
      });
      if(!detail)return;
      const detailRow=body.insertRow();detailRow.className='cmp-detail';detailRow.hidden=true;
      const toggle=button('▸',()=>{
        if(!detailRow.hidden){detailRow.hidden=true;toggle.setAttribute('aria-expanded','false');return;}
        if(!detailRow.children.length){const cell=detailRow.insertCell();cell.setAttribute('colspan',String(specs.length));detail(index).forEach(item=>cell.append(item));}
        detailRow.hidden=false;toggle.setAttribute('aria-expanded','true');
      },'row-toggle');
      toggle.setAttribute('aria-expanded','false');toggle.setAttribute('aria-label','展开依据与反证');
      const cell=row.insertCell();cell.className='cmp-row-expand';cell.append(toggle);
    });
    return wrap;
  }
  function priceSummary(parent,book,symbol) {
    const prices=book.evidence?.prices?.[symbol];if(!prices)return;
    put(parent,'p',symbol+' · 研判所用收盘数据 · '+book.source_session,'meta');
    const grid=put(parent,'div',null,'metric-grid');
    [['收盘 · 美元',UI.number(prices.close)],['1 日收益',pct(prices.return_1d)],['20 日收益',pct(prices.return_20d)],['63 日收益',pct(prices.return_63d)],['距 63 日高点',pct(prices.drawdown_63d)]].forEach(([name,value])=>{
      const metric=put(grid,'div');put(metric,'small',name);put(metric,'strong',value);
    });
  }
  function companySummary(parent,book,symbol){
    const source=book.evidence?.fundamentals?.[symbol];if(!source)return;
    const box=details(parent,'公司业务、财务与估值');
    put(box,'p',source.identity?.business_profile||'业务描述暂缺','hint');
    put(box,'p','采集于 '+when(source.observed_at)+' · 原始资源版本 '+source.source_revision+' · '+source.source,'meta');
    const rows=[];
    const periodEnd=value=>{
      if(value==null||value==='')return '';
      const epoch=Number(value);
      if(Number.isFinite(epoch)&&epoch>100000000)return new Date(epoch*(epoch<1000000000000?1000:1)).toLocaleDateString('en-CA',{timeZone:'America/New_York'});
      return String(value);
    };
    for(const [statement,section] of Object.entries(source.financial_report?.list||{})){
      for(const indicator of section.indicators||[]){
        for(const account of indicator.accounts||[]){
          const values=account.values||[];if(!values.length)continue;
          const name=account.name||account.field||indicator.title;
          const percent=account.percent===true||account.percent===1||account.percent==='true';
          const namedCurrency=indicator.currency&&String(name).includes('('+indicator.currency+')');
          const unit=percent?'来源百分数 %':account.unit||account.currency||(namedCurrency?indicator.currency:'来源未明确量纲');
          rows.push([statement+' / '+name,
            values.slice(0,2).map(value=>[value.year?value.year+' 财年':null,value.period,periodEnd(value.fp_end)].filter(Boolean).join(' / ')).join('；'),
            values.slice(0,2).map(value=>value.value==null||value.value===''?'—':value.value).join('；'),unit]);
        }
      }
    }
    box.append(UI.table(['来源财务项目','最近两个来源期间','来源数值','量纲'],rows.slice(0,24)));
    put(box,'p','展示 '+Math.min(rows.length,24)+' / '+rows.length+' 项；财年与自然年可能不同。','meta');
    const valuation=source.valuation?.overview;
    if(valuation?.metrics)box.append(UI.table(['估值项目','来源读数','行业参照','来源日期'],Object.entries(valuation.metrics).map(([key,value])=>[
      key.toUpperCase(),value.metric??'—',value.industry_median??'—',valuation.date||'时间未提供'])));
    if(!rows.length)put(box,'p','暂无可展示的标准财务项目，完整原始响应继续保存在研究库。','muted');
    put(box,'p','数值保留来源倍率与财期，累计期间不自动改作独立季度。'+source.evidence_coverage,'hint');
    (source.gaps||[]).forEach(value=>put(box,'p',value,'hint'));
  }
  function followButton(ctx,parent,symbol,following) {
    const followed=following.some(item=>item.symbol===symbol),key='follow:'+symbol;
    jobButton(ctx,parent,followed?'移出关注':'加入关注',key,watch+'/'+encodeURIComponent(symbol),followed?'DELETE':'PUT').className='button';
  }
  function watchRows(parent,following,book,selected,quotes) {
    if(!following.length){put(parent,'p','关注名单为空，可以在顶部搜索代码。','muted');return;}
    following.forEach(item=>{
      const row=link('',ResearchRouting.stockPath(item.symbol),'watch-row');if(item.symbol===selected)row.setAttribute('aria-current','page');
      const name=put(row,'span',item.name);put(name,'small',item.symbol,'ticker-label');
      name.append(quotes.cell(item.symbol,true));
      const card=book?.cards.find(card=>card.id===item.symbol);row.append(card?grade(card):node('span','待研判','muted'));parent.append(row);
    });
  }
  function ratingMatrix(ctx,book,quotes,fixed){
    const panel=put(ctx.root,'section',null,'panel'),head=put(panel,'div',null,'section-head');
    put(head,'h2','本次评级矩阵');
    const themes=new Set((book.evidence?.crypto_market?.assets||[]).map(row=>row.proxy));
    const group=c=>themes.has(c.id)?'crypto':c.scope, labels={market:'市场',sector:'行业板块',crypto:'加密板块',stock:'关注股'};
    const filter=put(head,'label','范围 '),select=put(filter,'select');
    for(const [key,text] of [['','全部'],...Object.entries(labels).filter(([k])=>k!=='market')])select.append(new Option(text,key));
    const scope=ctx.route.query.get('scope')||'';select.value=scope;
    select.onchange=()=>ctx.navigate(ResearchRouting.withQuery(ctx.route,{scope:select.value||null}),{scroll:false});
    const order=Object.keys(labels);
    const cards=book.cards.filter(c=>!scope||group(c)===scope).sort((a,b)=>
      order.indexOf(group(a))-order.indexOf(group(b))||(b.grade??0)-(a.grade??0)||a.id.localeCompare(b.id));
    put(panel,'p',book.cards.filter(c=>group(c)==='sector').length+' 个行业 ETF · '+themes.size+' 个加密主题 · '+
      book.cards.filter(c=>c.scope==='stock').length+' 只个股 · 发布 '+when(book.published_at),'meta');
    const horizonCells=new Map(),headers=['标的','20 日评级 / 较上份正式版','截至 '+book.source_session+' 的 20 日表现'];
    if(!fixed){headers.push('最新报价','1–5 日趋势');quotes.refreshButton(head);}
    panel.append(comparisonTable(panel,[...headers,EXPAND],cards.map(card=>{
      const market=card.scope==='market',symbol=market?'SPY.US':card.id;
      const path=market?'/history?'+new URLSearchParams({symbol:'US_MARKET',date:book.history_date,end:book.history_date,revision:book.revision_id}):
        ResearchRouting.stockPath(symbol)+'?revision='+book.revision_id;
      const name=link(card.name,path);put(name,'small',labels[group(card)]+' · '+symbol,'ticker-label');
      const verdict=node('div');verdict.append(grade(card));
      const change=card.previous==null?'上期暂无评级':card.grade==null?'本期待补':card.grade===card.previous?'维持':card.previous+' → '+card.grade;
      put(verdict,'small',change,'ticker-label');
      const trailing=book.trend_comparison?.calls?.[card.id]?.trailing_20d;
      const cells=[name,verdict,trailing==null?'—':(market?'SPY ':'相对 SPY ')+pct(trailing,market?'%':' 个百分点')];
      if(!fixed){const short=node('span','—');horizonCells.set(symbol,short);cells.push(quotes.cell(symbol,true),short);}
      return cells;
    }),i=>cardDetail(cards[i])));
    if(!cards.length)put(panel,'p','该版本没有这一组标的。','muted');
    if(themes.size)panel.append(link('查看加密资产与 '+themes.size+' 个主题 ETF →','/crypto?revision='+book.revision_id,'text-link'));
    if(!fixed){
      const more=details(panel,'完整短线观察 · 含半导体样本');
      TurningViews.overview(ctx,put(more,'div'),horizonCells);
    }
  }
  async function sources(ctx){
    ctx.setTitle('宏观与机构','证据');
    document.getElementById('page-description').textContent='查看因子读数、机构公开假设和原始资料。';
    const [factors,catalog]=await Promise.allSettled(['/v1/research/macro-factors','/v1/research/factor-research']
      .map(url=>api(url,{signal:ctx.signal,force:ctx.force})));
    if(!ctx.alive())return;
    ctx.root.replaceChildren();const panel=put(ctx.root,'section',null,'panel');
    put(panel,'h2','当前宏观因子');
    if(factors.value)showMacroFactors(factors.value,panel);else put(panel,'p','宏观因子暂缺。','muted');
    if(catalog.value)showFactorResearch(catalog.value,panel);
    PublicResearch.market(ctx,panel,catalog.value);
  }
  function sessionBoard(ctx,parent){
    const host=put(parent,'section',null,'panel session-board');
    const stamp=v=>v?v.slice(5,16).replace('T',' '):'—';
    const percent=n=>n==null?'—':(n>0?'+':'')+n.toFixed(2)+'%';
    const state={pending:'未开始',active:'进行中',ended:'已结束'};
    let timer;
    async function refresh(){
      if(!ctx.alive()||ctx.signal.aborted)return;
      try{
        if(document.hidden)return;
        const data=await api('/v1/research/session-board',{signal:ctx.signal,force:true});
        if(!ctx.alive()||!data?.slots)return;
        const open=host.querySelector?.('details')?.open;
        host.replaceChildren();
        const head=put(host,'div',null,'section-head');
        put(head,'h2','北京时间 · 美股四时段');
        put(head,'span','美股交易日 '+data.trade_day+' · '+stamp(data.as_of)+' 北京','meta');
        const grid=put(host,'div',null,'session-grid');
        for(const s of data.slots){
          const block=put(grid,'div',null,'session-slot');
          block.dataset.state=s.state;
          const caption=put(block,'div',null,'session-caption');
          put(caption,'strong',s.label);
          put(caption,'span',state[s.state]);
          const same=s.start.slice(0,10)===s.end.slice(0,10);
          put(block,'div',stamp(s.start)+' – '+(same?'':'次日 ')+s.end.slice(11,16),'session-range');
          if(s.state==='pending')continue;
          const spy=s.quotes['SPY.US'];
          put(block,'strong',spy?.valid?'SPY '+percent(spy.pct):'SPY 暂缺','session-price');
          const top=s.quotes[s.leaders[0]];
          put(block,'div',top?top.name+' '+percent(top.pct)+' · 可比 '+s.covered+'/'+s.requested:'暂无可比行业','session-leader');
          put(block,'small',spy?.valid?'成交 '+stamp(spy.at):'等待有效观测');
        }
        const updates=data.updates;
        const active=data.slots.find(s=>s.state==='active');
        const hint=active?'长桥行情每分钟检查':'当前休市或维护，显示上次有效观测';
        put(host,'p',hint+' · 下个时段 '+data.next_phase.label+' '+stamp(data.next_phase.at)+' · 评级启动 '+stamp(updates.pre)+' / '+stamp(updates.close)+' 北京','hint');
        if(data.latest_gap)put(host,'p','分时快照缺口 · '+stamp(data.latest_gap.start)+' 至 '+stamp(data.latest_gap.end)+' 北京，区间内没有连续观测。','hint');
        const coverage=details(host,'比较四个时段的行业与关注股');
        coverage.open=!!open;
        const entries=Object.entries({...data.sectors,...data.stocks});
        coverage.append(UI.table(['研究标的',...data.slots.map(s=>s.label)],entries.map(([sym,name])=>[
          name+' · '+sym,...data.slots.map(s=>{
            const p=s.quotes[sym];
            return p?.valid?percent(p.pct)+' · '+p.at.slice(11,16):s.state==='pending'?'未开始':p?'较早行情':'—';
          })
        ])));
        put(coverage,'p','涨跌相对于各时段来源给出的参考收盘价，不串联相加。已结束时段保留末次有效成交，缺失或过期不参与排名。','hint');
      }catch(e){
        if(ctx.alive()&&e.name!=='AbortError')host.replaceChildren(node('p','四时段行情暂不可用，稍后自动重试。','hint'));
      }finally{
        if(ctx.alive()&&!ctx.signal.aborted)timer=setTimeout(refresh,60000);
      }
    }
    function visible(){if(!document.hidden){clearTimeout(timer);refresh();}}
    document.addEventListener('visibilitychange',visible);
    ctx.signal.addEventListener('abort',()=>{clearTimeout(timer);document.removeEventListener('visibilitychange',visible);},{once:true});
    refresh();
  }
  async function market(ctx) {
    try {
      const fixed=ctx.route.query.has('revision');
      const [saved,forward,audit]=await Promise.allSettled([api(ratingUrl(null,ctx.route.query.get('revision')),{signal:ctx.signal,force:ctx.force}),fixed?null:api('/v1/research/macro-factors',{signal:ctx.signal,force:ctx.force}),fixed?null:api('/v1/research/release-linkage',{signal:ctx.signal,force:ctx.force})]);if(!ctx.alive())return;
      const book=saved.status==='fulfilled'?saved.value:null;
      if(!book&&ctx.route.query.has('revision'))throw saved.reason;
      const quotes=LiveQuotes.create(ctx);
      ctx.root.replaceChildren();
      const times=ledger(ctx.root,[
        fixed?{label:'冻结收盘 · SPY.US',value:UI.number(book.evidence?.prices?.['SPY.US']?.close),note:book.source_session,state:'ok'}:
          {label:'最新报价 · SPY.US',value:'—',note:'正在读取报价…',state:'idle'},
        book?{label:'研判发布',value:when(book.published_at),note:editionLabel(book)+(book.revision_id?' · 记录 '+book.revision_id:''),state:'ok'}
          :{label:'研判发布',value:'尚未生成',note:'当前版本没有已保存的市场研判',state:'missing'},
        book?{label:'资料截止',value:day(book.source_session),note:'研判使用的日线收盘日',state:'ok'}
          :{label:'资料截止',value:'—',note:'等待首次研判',state:'idle'}
      ]);
      if(!fixed){quotes.bind(times.cells[0],'SPY.US');sessionBoard(ctx,ctx.root);SectorDiscovery.market(ctx,ctx.root);}
      const panel=put(ctx.root,'section',null,'panel');
      const head=put(panel,'div',null,'section-head');put(head,'h2','综合研判');
      if(book)put(head,'span','SPY · '+book.horizon+' 个交易日'+(book.trend_comparison?' · '+book.trend_comparison.entry_date+' 至 '+book.trend_comparison.due_date:'')+' · '+book.model_version,'meta');
      if(fixed)head.append(link('查看最新研判','/market','text-link'));
      else jobButton(ctx,head,'重新研判市场','market-rating',base);
      if(book)editionInfo(panel,book);
      const primary=book?.cards.find(card=>card.scope==='market');
      if(primary){
        rating(panel,primary,book.evidence?.factor_research,{chips:scopeChips(primary),subtitle:productKind(book,'SPY.US',primary)});
        RatingHistory.falsifier(ctx,panel,book.revision_id,primary.id);
        trendComparison(panel,book,primary);
        const macro=details(panel,'本次冻结的宏观与价格依据');
        priceSummary(macro,book,'SPY.US');showMacroModel(book.evidence?.macro_assessment,put(macro,'div',null,'macro-model'));
      }else{
        put(panel,'p',book?'本次记录没有市场评级。':'当前版本的 AI 评级尚未生成，可运行首次研判；宏观因子会独立自动更新。','hint');
      }
      if(!fixed)ResearchJobs.mount(ctx.root,'US_MARKET',book?.revision_id);
      if(book)ratingMatrix(ctx,book,quotes,fixed);
      if(book)trendComparison(ctx.root,book);
      const ahead=put(ctx.root,'section',null,'panel');put(ahead,'h2',(fixed?'当次冻结多因子宏观前瞻':'多因子宏观前瞻')+' · 20 个交易日');
      const factorHost=put(ahead,'div'),factors=fixed?book?.evidence?.macro_factors:forward.status==='fulfilled'?forward.value:null;
      const catalog=book?.evidence?.factor_research;
      if(factors)showMacroFactors(factors,factorHost);
      else put(factorHost,'p',fixed?'本次记录未保存多因子快照。':'多因子采集暂未就绪，等待下一次自动刷新。','muted');
      if(!fixed){
        const auditHost=put(ahead,'div');showReleaseLinkage(audit.status==='fulfilled'?audit.value:null,auditHost);
        watchMacro(ctx,factorHost,ahead,auditHost);
      }
      if(fixed&&catalog)showFactorResearch(catalog,ahead);
      else ahead.append(link('查看宏观与机构证据 →','/calendar?view=sources','text-link'));
      const events=details(ctx.root,'本版引用的事件与传导依据');
      if(book&&typeof ResearchEvidenceViews!=='undefined')ResearchEvidenceViews.timeline(ctx,events,book.evidence?.structured_events,'US_MARKET',primary?.event_evidence_ids,book.evidence?.as_of);
      if(!book&&saved.reason?.status!==404)put(ctx.root,'p',saved.reason?.message||'评级数据服务暂不可用','hint');
      if(!fixed)quotes.start();
    } catch(error) {if(ctx.alive()&&error.name!=='AbortError')UI.error(ctx.root,error.message,ctx.reload);}
  }
  async function stocks(ctx) {
    const symbol=ctx.route.symbol;
    const revision=ctx.route.query.get('revision');
    try {
      const following=revision?[]:await api(watch,{signal:ctx.signal,force:ctx.force});
      const saved=await Promise.all(following.map(item=>api(ratingUrl(item.symbol,item.symbol===symbol?revision:null),{signal:ctx.signal,force:ctx.force})
        .catch(error=>{if(error.name==='AbortError'||revision&&item.symbol===symbol)throw error;return null;})));
      if(!ctx.alive())return;
      const book={cards:saved.flatMap(edition=>edition?.cards||[])};
      const quotes=LiveQuotes.create(ctx);
      ctx.root.replaceChildren();
      if(!symbol){
        const editions=saved.filter(Boolean);
        const newest=[...editions].sort((a,b)=>new Date(b.published_at)-new Date(a.published_at))[0];
        const times=ledger(ctx.root,[
          {label:'最新报价 · 取数时间',value:'—',note:'正在读取报价…',state:'idle'},
          newest?{label:'最新研判发布',value:when(newest.published_at),note:editions.length+' 个标的已存评级，行内显示各自版本',state:'ok'}
            :{label:'研判发布',value:'尚无评级',note:'关注标的都没有已保存评级',state:'missing'},
          newest?{label:'资料截止',value:day(newest.source_session),note:'日线收盘日随记录保存，行内显示各自日期',state:'ok'}
            :{label:'资料截止',value:'—',note:'尚无保存的研判记录',state:'idle'}
        ]);
        quotes.bindBatch(times.cells[0]);
        const panel=put(ctx.root,'section',null,'panel watch-overview'),bar=put(panel,'div',null,'watch-toolbar');
        const heading=put(bar,'div',null,'watch-heading');put(heading,'h2','我的关注');put(heading,'span',following.length+' 个标的','meta');
        quotes.refreshButton(bar);
        if(!following.length)put(panel,'p','关注名单为空，可以在顶部搜索代码。','muted');
        else{
          const shortTrends=new Map();
          const rows=following.map(item=>{
            const name=link(item.name,ResearchRouting.stockPath(item.symbol),'watch-symbol');put(name,'small',item.symbol,'ticker-label');
            if(item.automatic_until)put(name,'small',item.sector.replace('.US','')+' 代表股 · 至 '+item.automatic_until,'ticker-label');
            const edition=saved.find(row=>row?.cards.some(card=>card.id===item.symbol));
            const card=edition?.cards.find(card=>card.id===item.symbol),judgment=node('div');
            judgment.append(card?grade(card):node('span','待研判','muted'));
            if(edition)put(judgment,'small',when(edition.published_at)+' · 日线 '+edition.source_session,'watch-rating-time');
            const short=node('span','—');shortTrends.set(item.symbol,short);
            return {values:[name,quotes.cell(item.symbol,true),judgment,short],card};
          });
          const list=comparisonTable(panel,[{text:'标的',className:'name'},{text:'最新行情',className:'quote-col'},{text:'20 日评级 / 生成时间'},{text:'1–5 日趋势'},EXPAND],
            rows.map(row=>row.values),index=>rows[index].card?cardDetail(rows[index].card):[node('p','该标的尚无保存的评级。','muted')]);
          list.className+=' watch-table';panel.append(list);
          TurningViews.overview(ctx,null,shortTrends);
        }
        quotes.start();
        return;
      }
      const times=ledger(ctx.root,[
        {label:(revision?'冻结收盘 · ':'最新报价 · ')+symbol,value:'—',note:revision?'当次研判日线':'正在读取报价…',state:'idle'},
        {label:'研判发布',value:'—',note:'正在读取已保存评级…',state:'idle'},
        {label:'资料截止',value:'—',note:'研判使用的日线收盘日',state:'idle'}
      ]);
      const layout=revision?ctx.root:put(ctx.root,'div',null,'stock-layout');
      if(!revision){
        quotes.bind(times.cells[0],symbol);
        const aside=put(layout,'aside',null,'panel watch-panel');
        put(aside,'h2','我的关注');watchRows(aside,following,book,symbol,quotes);
      }
      const article=put(layout,'section',null,'panel stock-detail');
      put(article,'p','正在读取 '+symbol+' 的已保存评级…','loading');
      let edition;
      try {edition=saved.find(row=>row?.cards.some(card=>card.id===symbol))||await api(ratingUrl(symbol,revision),{signal:ctx.signal,force:ctx.force});}
      catch(error){if(error.status!==404||revision)throw error;}
      if(!ctx.alive())return;
      article.replaceChildren();
      const card=edition?.cards.find(card=>card.id===symbol);
      if(revision&&!card)throw Error('此评级版本没有该标的。');
      ctx.setTitle(card?.name||symbol,symbol);
      if(edition){
        if(revision)UI.setLedger(times.cells[0],{value:UI.number(edition.evidence?.prices?.[symbol]?.close),note:edition.source_session+' · 美元',state:'ok'});
        UI.setLedger(times.cells[1],{value:when(edition.published_at),note:editionLabel(edition)+(edition.revision_id?' · 记录 '+edition.revision_id:''),state:'ok'});
        UI.setLedger(times.cells[2],{value:day(edition.source_session),note:'研判使用的日线收盘日 · '+edition.model_version,state:'ok'});
      }else{
        UI.setLedger(times.cells[1],{value:'尚无评级',note:'读取或生成后显示发布时间',state:'missing'});
        UI.setLedger(times.cells[2],{value:'—',note:'尚无保存的研判记录',state:'idle'});
      }
      const head=put(article,'div',null,'detail-head');
      const chips=put(head,'div',null,'verdict-window');
      chip(chips,productKind(edition,symbol,card),'info');
      const tracked=following.find(x=>x.symbol===symbol&&x.automatic_until);
      if(tracked)chip(chips,tracked.sector.replace('.US','')+' 代表股 · 自动跟踪至 '+tracked.automatic_until,'info');
      chip(chips,card?.scope==='market'?'评价 SPY 涨跌方向':'评价相对 SPY 的表现');
      if(edition?.revision_id)chip(chips,'记录 '+edition.revision_id);
      const actions=put(head,'div',null,'detail-actions');
      if(revision)actions.append(link('查看最新研判',ResearchRouting.stockPath(symbol),'text-link'));
      else if(card?.scope!=='sector')jobButton(ctx,actions,card?'重新研判':'生成首次研判','rating:'+symbol,base+'/'+encodeURIComponent(symbol));
      if(!revision)followButton(ctx,actions,symbol,following);
      const editionBar=put(article,'div',null,'view-toolbar');
      if(edition)editionInfo(editionBar,edition,symbol);else put(editionBar,'p','尚无保存的评级','meta');
      if(!card){
        if(!revision){
          const pair=put(article,'div',null,'horizon-pair'),long=put(pair,'section',null,'turn-card');
          put(long,'p','20 个交易日 · 评级','eyebrow');put(long,'h2','尚无已发布评级');
          TurningViews.mount(ctx,put(pair,'div'),put(article,'div'),symbol);
        }
        quotes.panel(article,symbol);quotes.start();
        const empty=put(article,'div',null,'empty-state');put(empty,'h2','从这只标的开始研究');
        put(empty,'p','生成研判后，评级、宏观依据和价格证据会保存到研究库。','muted');
        ResearchJobs.mount(article,symbol,edition?.revision_id);
        if(window.PublicResearch)PublicResearch.security(ctx,article,symbol);
        article.append(link('查看评级历史 →','/history?symbol='+encodeURIComponent(symbol),'text-link'));return;
      }
      const pair=revision?article:put(article,'div',null,'horizon-pair');
      rating(pair,card,edition.evidence?.factor_research,{chips:scopeChips(card),subtitle:card.scope==='market'?'市场方向':card.scope==='sector'?'板块相对表现':'个股相对表现'});
      RatingHistory.falsifier(ctx,article,edition.revision_id,card.id);
      if(!revision)TurningViews.mount(ctx,put(pair,'div'),put(article,'div'),symbol);
      trendComparison(article,edition,card);
      if(!revision)ResearchJobs.mount(article,symbol,edition.revision_id);
      priceSummary(article,edition,symbol);
      if(!revision){quotes.panel(article,symbol);quotes.start();}
      if(card.scope==='sector'){
        const crypto=(edition.evidence?.crypto_market?.assets||[]).find(row=>row.proxy===symbol);
        put(article,'p',crypto?'加密主题现货信托 · 20 个美股交易日相对 SPY 评级；费用、跟踪差异和休市跳空影响收益。':'行业 ETF 使用板块评级，随市场整刊更新。','hint');
        if(crypto)article.append(link('查看当次加密资产证据 →','/crypto?revision='+edition.revision_id,'text-link'));
      }
      companySummary(article,edition,symbol);
      if(!revision&&window.PublicResearch)PublicResearch.security(ctx,article,symbol);
      if(typeof ResearchEvidenceViews!=='undefined')ResearchEvidenceViews.timeline(ctx,article,edition.evidence?.structured_events,symbol,card.event_evidence_ids,edition.evidence?.as_of);
      const macro=details(article,'当次宏观依据');const host=put(macro,'div',null,'macro-model');showMacroModel(edition.evidence?.macro_assessment,host);
      if(edition.evidence?.macro_factors)showMacroFactors(edition.evidence.macro_factors,details(macro,'当次冻结多因子前瞻'));
      const evidence=details(article,'数据口径与版本');
      put(evidence,'p',edition.evidence?.price_source+' · '+edition.source_session+' · '+edition.model_version);
      if(edition.revision_id)put(evidence,'p','记录编号 '+edition.revision_id+' · 首次入库 '+when(edition.first_seen_at),'meta');
      const inputs=edition.evidence?.macro_input_revisions;
      if(inputs)put(evidence,'p','宏观依据版本 '+(inputs.assessment??'暂缺')+' · 多因子版本 '+(inputs.factors??'暂缺'),'meta');
      put(evidence,'p','本页展示保存时实际使用的证据，最新市场判断可在市场研判中查看。','muted');
    } catch(error) {if(ctx.alive()&&error.name!=='AbortError')UI.error(ctx.root,error.message,ctx.reload);}
  }
  window.RatingViews={market,stocks,sources};
})();
