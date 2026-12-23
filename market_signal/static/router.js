/* URL state shared by native links, client navigation and the browser history. */
((root, factory) => {
  const routing = factory();
  if (typeof module === 'object' && module.exports) module.exports = routing;
  else root.ResearchRouting = routing;
})(typeof window === 'undefined' ? globalThis : window, () => {
  'use strict';
  function symbol(text) {
    let value = String(text || '').trim().toUpperCase();
    if (value.length > 32) throw Error('请输入美股代码，如 US.NVDA、NVDA.US 或 BRK.B');
    if (value.startsWith('US.')) value = value.slice(3);
    else if (value.endsWith('.US')) value = value.slice(0, -3);
    if (!/^[A-Z][A-Z0-9-]{0,14}(?:\.[A-Z])?$/.test(value)) throw Error('请输入美股代码，如 US.NVDA、NVDA.US 或 BRK.B');
    return value + '.US';
  }
  const stockPath = value => '/stocks/' + encodeURIComponent(symbol(value));
  function resolve(input) {
    const url = new URL(input, 'http://localhost');
    let path = url.pathname.replace(/\/$/, '') || '/';
    if (['/', '/macro', '/context'].includes(path)) path = '/market';
    if (path === '/signals') path = url.searchParams.get('symbol') ? stockPath(url.searchParams.get('symbol')) : '/stocks';
    const match = path.match(/^\/stocks\/([^/]+)$/);
    const query = new URLSearchParams();
    if((match||path==='/market'||path==='/crypto')&&url.searchParams.has('revision')){
      const value=url.searchParams.get('revision');
      if(!/^[1-9]\d*$/.test(value)||!Number.isSafeInteger(Number(value)))throw Error('评级记录版本无效');
      query.set('revision',value);
    }
    if (match) {
      const ticker = symbol(decodeURIComponent(match[1]));
      return {section:'stocks', symbol:ticker, path:stockPath(ticker)+(query.size?'?'+query:''), query};
    }
    const section = path.slice(1);
    if (!['market','stocks','crypto','calendar','review','history'].includes(section)) throw Error('没有这个页面');
    if (section === 'calendar') {
      if(url.searchParams.get('view')==='sources')query.set('view','sources');
      for (const key of ['start','weeks','category','high']) if (url.searchParams.has(key)) query.set(key,url.searchParams.get(key));
      if (query.has('weeks') && !['1','2'].includes(query.get('weeks'))) query.delete('weeks');
      if (query.has('high') && query.get('high') !== '1') query.delete('high');
      if (query.has('start') && !/^\d{4}-\d{2}-\d{2}$/.test(query.get('start'))) query.delete('start');
    }
    if(section==='market'&&['sector','crypto','stock'].includes(url.searchParams.get('scope')))query.set('scope',url.searchParams.get('scope'));
    if (section === 'review' && url.searchParams.has('edition')) query.set('edition',url.searchParams.get('edition'));
    if(section==='history'){
      if(url.searchParams.get('mode')==='research'&&/^[1-9]\d*$/.test(url.searchParams.get('agri')))query.set('agri',url.searchParams.get('agri'));
      for(const key of ['symbol','date','revision','days','end','model','scope','mode','replay_days','event','year'])if(url.searchParams.has(key))query.set(key,url.searchParams.get(key));
      if(query.has('symbol'))query.set('symbol',query.get('symbol').toUpperCase()==='US_MARKET'?'US_MARKET':symbol(query.get('symbol')));
      if(query.has('days')&&!['7','30','90','180'].includes(query.get('days')))query.delete('days');
      if(query.has('mode')&&!['backfill','replay','validation','events','probabilities','experiments','annual','storage','research','briefings'].includes(query.get('mode')))query.delete('mode');
      if(query.has('year')&&!/^20\d{2}$/.test(query.get('year')))query.delete('year');
      if(['research','briefings'].includes(query.get('mode'))&&/^[a-f0-9]{32}$/.test(url.searchParams.get('job')))query.set('job',url.searchParams.get('job'));
      if(query.has('replay_days')&&!['7','20'].includes(query.get('replay_days')))query.delete('replay_days');
    }
    return {section, symbol:null, path:'/'+section+(query.size?'?'+query:''), query};
  }
  function withQuery(route, changes) {
    const query = new URLSearchParams(route.query);
    for (const [key,value] of Object.entries(changes)) {
      if (value == null || value === '' || value === false) query.delete(key);
      else query.set(key,String(value));
    }
    return '/'+route.section+(query.size?'?'+query:'');
  }
  function intercept(event, anchor, origin) {
    return !!anchor && !event.defaultPrevented && event.button === 0 && !event.ctrlKey && !event.metaKey && !event.shiftKey && !event.altKey &&
      !anchor.hasAttribute('download') && (!anchor.target || anchor.target === '_self') && new URL(anchor.href,origin).origin === origin;
  }
  const workspaces={
    market:[['/market','本次研判'],['/stocks','我的关注'],['/history','日期与版本'],['/history?mode=research','联合研判'],['/history?mode=briefings','板块情报']],
    evidence:[['/calendar','发布时间线'],['/history?mode=events','事件与分钟反应'],['/calendar?view=sources','宏观与机构']],
    validation:[['/history?mode=validation','到期结果'],['/review','逐版跟踪'],['/history?mode=annual','全年汇总'],['/history?mode=experiments','模型对照']]
  };
  function navigation(route){
    const mode=route.query.get('mode');
    if(mode==='storage')return {workspace:null,items:[],active:null};
    const workspace=['backfill','research','briefings'].includes(mode)?'market':route.section==='calendar'||mode==='events'?'evidence':
      route.section==='review'||(route.section==='history'&&mode)?'validation':'market';
    const active=mode==='backfill'?'/history':['probabilities','replay'].includes(mode)?'/history?mode=experiments':
      route.section==='crypto'?'/market':route.section==='calendar'&&route.query.has('view')?'/calendar?view=sources':'/'+route.section+(mode?'?mode='+mode:'');
    return {workspace,items:workspaces[workspace],active};
  }
  return {symbol, stockPath, resolve, withQuery, intercept, navigation};
});
