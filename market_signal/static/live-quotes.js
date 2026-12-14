(() => {
  'use strict';
  const {node,put,button,api,pct,setLedger}=UI;
  const when=v=>v?new Date(v).toLocaleString('zh-CN',{timeZone:'Asia/Shanghai',hour12:false})+' 北京':'时间暂缺';
  const sessions={regular:'常规交易',pre_market:'盘前交易',post_market:'盘后交易',overnight:'夜盘交易'};
  const traded={Suspend:'停牌',Halted:'暂停交易'};
  const arrows={up:'▲ ',down:'▼ ',flat:'平盘 '};
  const price=value=>value.toLocaleString('zh-CN',{minimumFractionDigits:2,maximumFractionDigits:4});
  function create(ctx){
    const slots=new Map(),quotes=new Map(),controls=[],bindings=[],fetchedHosts=[];
    let timer,busy=false,started=false,maxAge=180,fetchedAt=null,lastError=null,batchEntry=null;
    function age(quote){return quote?.as_of?(Date.now()-new Date(quote.as_of).getTime())/1000:null;}
    function warningFor(quote){
      if(!quote)return '';
      if(quote.issue)return quote.issue;
      if(!quote.as_of)return '报价时间暂缺';
      const seconds=age(quote);
      if(seconds<0)return '报价时间异常';
      return seconds>maxAge?'较早行情':'';
    }
    function ledgerState(quote){
      if(!quote)return 'idle';
      if(quote.last_price==null)return 'missing';
      if(quote.issue)return 'failed';
      const seconds=age(quote);
      if(seconds==null)return 'missing';
      if(seconds<0)return 'failed';
      return seconds>maxAge?'stale':'ok';
    }
    function drawLedger(binding){
      const quote=quotes.get(binding.symbol),state=ledgerState(quote);
      const note=state==='ok'||state==='stale'
        ? [sessions[quote.session],state==='stale'?'较早行情':'每 30 秒刷新'].filter(Boolean).join(' · ')
        : state==='failed'?'报价更新失败，保留上次报价':state==='missing'?(quote.issue||'暂无可用报价'):'正在读取报价…';
      setLedger(binding.entry,{value:quote?.last_price!=null?price(quote.last_price)+' 美元':'—',
        note:[quote?.as_of&&when(quote.as_of),note].filter(Boolean).join(' · '),state});
    }
    function drawBatch(){
      if(!batchEntry)return;
      const count=slots.size;
      setLedger(batchEntry,{value:fetchedAt?when(fetchedAt):'—',
        note:lastError?'报价更新失败，保留上次报价':fetchedAt?count+' 个标的 · 每 30 秒刷新':'正在读取报价…',
        state:lastError?'failed':fetchedAt?'ok':'idle'});
    }
    function draw(symbol){
      const quote=quotes.get(symbol);
      for(const host of slots.get(symbol)||[]){
        host.replaceChildren();
        const amount=put(host,'strong',quote?.last_price==null?'—':price(quote.last_price),'quote-price');
        if(quote?.last_price!=null)put(amount,'span',' 美元','quote-currency');
        if(quote?.change_pct!=null){
          const change=put(host,'span',arrows[quote.change_pct>0?'up':quote.change_pct<0?'down':'flat']+pct(quote.change_pct)+' · 较前收','quote-change');
          change.dataset.direction=quote.change_pct>0?'up':quote.change_pct<0?'down':'flat';
          if(quote.prev_close!=null)change.title='前收 '+quote.prev_close+' 美元';
        }
        if(!quote){put(host,'small','正在读取报价…','meta');continue;}
        put(host,'small',[sessions[quote.session],when(quote.as_of)].filter(Boolean).join(' · '),'quote-time');
        if(quote.trade_status&&quote.trade_status!=='Normal')put(host,'small','交易状态 '+(traded[quote.trade_status]||quote.trade_status),'hint');
        const warning=warningFor(quote);
        if(warning)put(host,'small',warning,'quote-warning');
      }
      for(const binding of bindings)if(binding.symbol===symbol)drawLedger(binding);
    }
    function cell(symbol,compact=false){
      const host=node('div',null,'live-price'+(compact?' quote-compact':''));
      host.dataset.quoteSymbol=symbol;
      if(!slots.has(symbol))slots.set(symbol,[]);
      slots.get(symbol).push(host);draw(symbol);
      return host;
    }
    function bind(entry,symbol){if(!slots.has(symbol))slots.set(symbol,[]);bindings.push({entry,symbol});draw(symbol);}
    function bindBatch(entry){batchEntry=entry;drawBatch();}
    function fetchedLabel(){
      const text=fetchedAt?'本次取数 '+when(fetchedAt)+(lastError?' · 刷新失败':''):'正在读取报价…';
      fetchedHosts.forEach(host=>{host.textContent=text;});
    }
    function refreshButton(parent){
      const group=put(parent,'div',null,'quote-controls');
      const item=button('刷新报价',()=>refresh(),'button');
      item.setAttribute('aria-label','刷新本页全部报价');
      controls.push(item);group.append(item);
      const host=put(group,'small','','quote-fetched');fetchedHosts.push(host);fetchedLabel();
      put(group,'small','每 30 秒更新','meta');
      return group;
    }
    function panel(parent,symbol){
      const host=put(parent,'section',null,'live-quote');
      const bar=put(host,'div',null,'bar');
      put(bar,'h2','最新报价 · '+symbol);refreshButton(bar);
      host.append(cell(symbol));
      return host;
    }
    function schedule(){
      clearTimeout(timer);
      if(ctx.alive()&&!ctx.signal.aborted)timer=setTimeout(refresh,30000);
    }
    async function refresh(){
      if(busy||!ctx.alive()||ctx.signal.aborted)return;
      if(document.hidden){schedule();return;}
      clearTimeout(timer);busy=true;
      controls.forEach(item=>{item.disabled=true;item.textContent='正在刷新…';});
      const symbols=[...slots.keys()];
      let failures=0;
      try{
        for(let offset=0;offset<symbols.length;offset+=40){
          const batch=symbols.slice(offset,offset+40);
          let board,error;
          try{
            const query=new URLSearchParams();batch.forEach(symbol=>query.append('symbols',symbol));
            board=await api('/v1/research/quotes?'+query,{signal:ctx.signal,force:true});
          }catch(failure){
            if(failure.name==='AbortError')return;
            error='报价更新失败，请稍后刷新';failures++;
          }
          if(!ctx.alive()||ctx.signal.aborted)return;
          if(board?.fetched_at)fetchedAt=board.fetched_at;
          maxAge=board?.max_age_seconds??maxAge;
          const rows=new Map((board?.quotes||[]).map(row=>[row.symbol,row]));
          for(const symbol of batch){
            const row=rows.get(symbol);
            const cached=quotes.get(symbol);
            const value=row?.last_price!=null?row:{...cached,issue:row?.issue||error||(cached?'本次响应未包含该标的':'暂无可用报价')};
            quotes.set(symbol,value);draw(symbol);
          }
        }
        lastError=failures?'报价更新失败，保留上次报价':null;
      }finally{
        busy=false;
        controls.forEach(item=>{item.disabled=false;item.textContent='刷新报价';});
        fetchedLabel();drawBatch();
        schedule();
      }
    }
    function visible(){if(!document.hidden)refresh();}
    function start(){
      if(started)return;
      started=true;document.addEventListener('visibilitychange',visible);
      ctx.signal.addEventListener('abort',()=>{
        clearTimeout(timer);document.removeEventListener('visibilitychange',visible);
      },{once:true});
      refresh();
    }
    return {cell,panel,refreshButton,bind,bindBatch,start};
  }
  window.LiveQuotes={create};
})();
