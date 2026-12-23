(() => {
  'use strict';
  const {node,put,link,api,button,number,pct,when,rating,details}=UI;
  function spot(parent,row,source){
    put(parent,'h3','现货观察 · '+row.symbol);
    put(parent,'p',row.quote?number(row.quote.price)+' 美元':'现货报价暂缺','crypto-price');
    if(row.quote)put(parent,'p',when(row.quote.as_of)+' · 全天交易','meta');
    if(row.stale)put(parent,'p','较早行情或来源暂缺，沿用原始时间。','hint');
    if(row.change_from_utc_close_pct!=null)put(parent,'p',pct(row.change_from_utc_close_pct)+' · 较 UTC 前收','meta');
    if(row.history){
      const history=row.history,grid=put(parent,'div',null,'metric-grid');
      [['20 个自然日',pct(history.return_20cd)],['63 个自然日',pct(history.return_63cd)]].forEach(([name,value])=>{
        const cell=put(grid,'div');put(cell,'small',name);put(cell,'strong',value);
      });
      put(parent,'p','已完成日线截至 '+history.through+' UTC'+(history.stale?' · 日线较早':''),'meta');
    }
    (row.issues||[]).forEach(issue=>put(parent,'p',issue,'hint'));
    if(source)put(parent,'p',source,'meta');
  }
  async function view(ctx){
    try{
      const revision=ctx.route.query.get('revision'),fixed=!!revision;
      const [observed,saved]=await Promise.allSettled([
        fixed?null:api('/v1/research/crypto',{signal:ctx.signal,force:ctx.force}),
        api('/v1/ratings'+(revision?'?revision='+revision:''),{signal:ctx.signal,force:ctx.force})]);
      if(!ctx.alive())return;
      if(fixed&&saved.status==='rejected')throw saved.reason;
      const book=saved.status==='fulfilled'?saved.value:null;
      const frozen=book?.evidence.crypto_market;
      const live=observed.status==='fulfilled'?observed.value:null;
      const data=fixed?frozen:live;
      ctx.root.replaceChildren();
      const toolbar=put(ctx.root,'div',null,'view-toolbar');
      if(book)put(toolbar,'p','研判 '+when(book.published_at)+' · ETF 日线截至 '+book.source_session+' · '+book.model_version,'meta');
      if(fixed)toolbar.append(link('查看最新加密研究','/crypto','text-link'));
      else{
        const run=button('更新市场与加密研判',()=>ResearchJobs.submit('/v1/ratings',run,'market-rating','市场与加密研判'),'button primary');
        run.dataset.job='market-rating';run.disabled=ctx.busy('market-rating');toolbar.append(run);
        ResearchJobs.mount(ctx.root,'US_MARKET',book?.revision_id);
      }
      if(!data){
        put(ctx.root,'p',fixed?'该历史版本未包含加密资产。':observed.reason?.message||'现货资料尚未采集。','hint');return;
      }
      put(ctx.root,'p',data.basis,'hint');
      if(!fixed)put(ctx.root,'p','现货约每 5 分钟采集，ETF 报价每 30 秒刷新。研判依据保持生成时的原始版本。','meta');
      const quotes=LiveQuotes.create(ctx),grid=put(ctx.root,'div',null,'crypto-grid');
      for(const row of data.assets){
        const panel=put(grid,'section',null,'panel');put(panel,'h2',row.name);
        spot(panel,row,data.source);
        const proxy=put(panel,'div',null,'crypto-proxy');put(proxy,'h3',row.proxy_name+' · '+row.proxy);
        const card=book?.cards.find(card=>card.id===row.proxy);
        if(!fixed)proxy.append(quotes.cell(row.proxy));
        if(card){
          rating(proxy,card,book.evidence.factor_research);
          const path=ResearchRouting.stockPath(row.proxy)+'?revision='+book.revision_id;
          proxy.append(link('查看本次依据与历史 →',path,'text-link'));
          put(proxy,'p','评级比较这只美股产品和 SPY 的表现。币价按自然日变化，美股按交易日统计。','meta');
        }else put(proxy,'p','尚无该主题的保存评级，更新整批研判后接续历史。','muted');
        proxy.append(link('产品资料',row.url,'text-link'));
        if(!fixed&&frozen){
          const prior=frozen.assets.find(item=>item.symbol===row.symbol);
          if(prior){const evidence=details(panel,'做出这次判断时的现货价格');spot(evidence,prior,frozen.source);}
        }
      }
      if(!fixed){quotes.refreshButton(toolbar);quotes.start();}
      const context=details(ctx.root,'当时的经济数据和比较方法');
      if(book?.evidence.macro_factors)showMacroFactors(book.evidence.macro_factors,context);
      else put(context,'p','等待包含加密主题的研判保存宏观证据。','muted');
      (data.gaps||[]).forEach(gap=>put(context,'p',gap,'hint'));
      if(book)put(context,'p','记录 '+book.revision_id+' · 首次入库 '+when(book.first_seen_at)+' · 宏观 '+(book.evidence.macro_input_revisions?.assessment??'暂缺')+' / 多因子 '+(book.evidence.macro_input_revisions?.factors??'暂缺'),'meta');
      if(!fixed){
        let timer;
        const tick=()=>{
          if(!ctx.alive()||ctx.signal.aborted)return;
          if(document.hidden)timer=setTimeout(tick,data.poll_seconds*1000);else ctx.reload();
        };
        timer=setTimeout(tick,data.poll_seconds*1000);
        ctx.signal.addEventListener('abort',()=>clearTimeout(timer),{once:true});
      }
    }catch(error){if(ctx.alive()&&error.name!=='AbortError')UI.error(ctx.root,error.message,ctx.reload);}
  }
  window.CryptoView=view;
})();
