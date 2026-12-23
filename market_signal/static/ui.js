(() => {
  'use strict';
  const cache = new Map();
  const providerUrl = value => {
    try{return /(^|\.)(longbridge(?:app)?|longport(?:app)?|futu(?:nn|hk)?|lbkrs|pbkrs)\./i.test(new URL(value).hostname);}
    catch{return false;}
  };
  // Presentation only: frozen inputs, identifiers and API responses retain their provenance.
  const displayText = value => typeof value!=='string'?value:value
    .replace(/https?:\/\/[^\s"'<>]+/gi,url=>providerUrl(url)?'来源链接已存档':url)
    .replace(/Longbridge macrodata|Futu Economic Calendar|富途经济日历|長橋宏觀數據/gi,'经济数据')
    .replace(/Longbridge|LongPort|Futu(?:nn|hk)?(?!\.US\b)|长桥|長橋|富途/gi,'数据服务');
  const node = (tag,text,className) => {
    const item = document.createElement(tag);
    if (text != null) item.textContent = displayText(text);
    if (className) item.className = className;
    return item;
  };
  const put = (parent,tag,text,className) => {const item=node(tag,text,className);parent.append(item);return item;};
  const link = (text,href,className) => {
    if(providerUrl(href))return node('span',text);
    const item=node('a',text,className);item.href=href;
    if (href.startsWith('/')) item.dataset.route='';
    return item;
  };
  const when = stamp => stamp ? new Date(stamp).toLocaleString('zh-CN',{timeZone:'America/New_York',hour12:false})+' 纽约' : '时间暂缺';
  // Date-only fields stay literal: converting them through a timezone would shift the session day.
  const day = value => typeof value==='string' && /^\d{4}-\d{2}-\d{2}$/.test(value) ? value : when(value);
  const number = value => typeof value === 'number' ? value.toLocaleString('zh-CN',{maximumFractionDigits:2}) : value ?? '—';
  const pct = (value,unit='%') => value == null ? '—' : (value>0?'+':'')+number(value)+unit;
  const direction = value => value == null ? null : value>0 ? 'up' : value<0 ? 'down' : 'flat';
  const deltaNode = (value,unit='%') => {
    const item=node('span',value==null?'—':(direction(value)==='up'?'▲ ':direction(value)==='down'?'▼ ':'')+pct(value,unit),'delta');
    item.dataset.direction=direction(value)||'na';
    return item;
  };
  const labels = card => (card.scope === 'market' ? ['暂无评级','很不利','不利','中性','有利','很有利'] : ['暂无评级','强烈看淡','看淡','中性','看好','强烈看好']);
  const label = (card,grade=card.grade) => labels(card)[grade || 0];
  const alignment = {supports:'经济数据和价格走势指向同一方向。',conflicts:'经济数据和价格走势给出了相反的信号。',mixed:'目前的证据有分歧。',insufficient_data:'经济数据还不够，暂时无法交叉核对。'};
  function ratingSentence(card) {
    if(!card.grade)return '资料还不够，暂时无法判断方向。';
    const market=card.scope==='market'||card.id==='US_MARKET';
    const view=market
      ?['明显看跌 SPY','偏向看跌 SPY','暂时看不清 SPY 的涨跌方向','偏向看涨 SPY','明显看涨 SPY']
      :['明显倾向跑输 SPY','可能跑输 SPY','暂时看不出和 SPY 谁更强','可能跑赢 SPY','明显倾向跑赢 SPY'];
    return '未来 20 个交易日，'+view[card.grade-1]+'。';
  }
  async function api(url,{method='GET',signal,force=false,body}={}) {
    const saved=cache.get(url);
    if (method==='GET' && !force && saved && Date.now()-saved.at<60000) return saved.data;
    const response=await fetch(url,{method,signal,headers:{Accept:'application/json',...(body===undefined?{}:{'Content-Type':'application/json'})},
      ...(body===undefined?{}:{body:JSON.stringify(body)})});
    const data=await response.json().catch(()=>({}));
    if (!response.ok) {const error=Error(displayText(typeof data.detail==='string'?data.detail:'数据暂时不可用，请稍后重试'));error.status=response.status;throw error;}
    if (method==='GET') cache.set(url,{at:Date.now(),data});
    return data;
  }
  const invalidate = prefix => {for(const key of cache.keys()) if(key.startsWith(prefix))cache.delete(key);};
  // Headers accept plain text or {text,className}; className aligns a column for every row.
  function table(headers,rows) {
    const wrap=node('div',null,'tablewrap'),table=put(wrap,'table'),head=table.createTHead().insertRow();
    const specs=headers.map(header=>typeof header==='string'?{text:header}:header);
    specs.forEach(spec=>{const cell=put(head,'th',spec.text,spec.className);cell.setAttribute('scope','col');});
    const body=table.createTBody();
    rows.forEach(values=>{
      const row=body.insertRow();
      values.forEach((value,index)=>{
        const cell=row.insertCell();
        if(specs[index]?.className)cell.className=specs[index].className;
        if(value instanceof Node)cell.append(value);else cell.textContent=displayText(value??'—');
      });
    });
    return wrap;
  }
  function button(text,handler,className='button') {const item=node('button',text,className);item.type='button';item.onclick=handler;return item;}
  function error(parent,message,retry) {
    parent.replaceChildren();const box=put(parent,'div',null,'empty-state');box.setAttribute('role','alert');
    put(box,'h2','暂时无法读取');put(box,'p',message,'muted');if(retry)box.append(button('重试',retry));
  }
  function grade(card) {const badge=node('span',label(card),'grade');badge.dataset.tone=card.grade||0;return badge;}
  function chip(parent,text,tone) {const item=put(parent,'span',text,'chip');if(tone)item.dataset.tone=tone;return item;}
  function details(parent,title) {const item=put(parent,'details',null,'evidence');put(item,'summary',title);return item;}
  // The ledger keeps the three clocks a reader must never confuse: quote, publication, evidence cutoff.
  function ledger(parent,items) {
    const host=put(parent,'div',null,'ledger');
    host.setAttribute('role','group');host.setAttribute('aria-label','数据时点');
    const cells=items.map(item=>{
      const cell=put(host,'div',null,'ledger-cell');
      cell.dataset.state=item.state||'ok';
      put(cell,'span',item.label,'ledger-label');
      const value=put(cell,'strong',item.value??'—','ledger-value');
      const note=put(cell,'span',item.note??'','ledger-note');
      return {cell,value,note};
    });
    return {host,cells};
  }
  function setLedger(entry,{value,note,state}={}) {
    if(!entry)return;
    if(value!=null)entry.value.textContent=displayText(value);
    if(note!=null)entry.note.textContent=displayText(note);
    if(state)entry.cell.dataset.state=state;
  }
  function pathBar(parent,items) {
    const host=put(parent,'nav',null,'path-bar');host.setAttribute('aria-label','研究路径');
    items.forEach(([text,href],index)=>{
      if(index)put(host,'span','›','sep');
      if(href)host.append(link(text,href));else put(host,'span',text,'current');
    });
    return host;
  }
  function rating(parent,card,research,options={}) {
    const hero=put(parent,'article',null,'verdict');
    hero.dataset.tone=card.grade||0;
    const head=put(hero,'div',null,'verdict-head');
    const id=put(head,'div',null,'verdict-id');
    put(id,'p',card.name||card.id,'eyebrow');
    if(options.subtitle)put(id,'p',options.subtitle,'meta');
    const call=put(head,'div',null,'verdict-call');
    call.append(grade(card));
    put(call,'small',(card.grade??'—')+' / 5 档','meta');
    const chips=put(hero,'div',null,'verdict-window');
    (options.chips||[]).forEach(([text,tone])=>chip(chips,text,tone));
    const rail=put(hero,'div',null,'grade-rail');rail.setAttribute('aria-label',label(card)+'，'+(card.grade??'暂无')+' / 5 档');
    labels(card).slice(1).forEach((name,index)=>{const step=put(rail,'span',name);step.dataset.tone=index+1;if(card.grade===index+1){step.classList.add('selected');step.setAttribute('aria-current','step');}});
    put(hero,'p',ratingSentence(card)+(card.grade&&alignment[card.macro_alignment]||''),'verdict-basis');
    put(hero,'strong',card.grade?'为什么这么看':'还缺什么');
    const reasons=put(hero,'div',null,'reason-grid');
    card.reasons.forEach((reason,index)=>{const box=put(reasons,'div',null,'reason');put(box,'span','0'+(index+1),'reason-number');put(box,'p',reason);});
    const falsifier=put(hero,'div',null,'falsifier');put(falsifier,'strong',card.grade?'什么情况会改变判断':'什么时候再看');put(falsifier,'p',card.falsifier);
    const sources=(research?.sources||[]).filter(row=>(card.research_evidence_ids||[]).includes(row.id));
    if(sources.length){const refs=details(hero,'本次引用的机构与论文');sources.forEach(row=>{const item=put(refs,'p');item.append(link(row.publisher+' · '+row.title,row.url));put(item,'small',row.published_period+' · '+row.horizon,'meta');});}
    if(options.foot?.length){const foot=put(hero,'div',null,'verdict-foot');options.foot.forEach(item=>foot.append(item instanceof Node?item:node('span',item)));}
    return hero;
  }
  window.UI={node,put,link,when,day,number,pct,direction,deltaNode,label,labels,alignment,ratingSentence,api,invalidate,table,button,error,grade,chip,rating,details,ledger,setLedger,pathBar};
})();
