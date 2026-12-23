(() => {
  'use strict';
  const {node,link,invalidate}=UI;
  const R=ResearchRouting,root=document.getElementById('view'),notice=document.getElementById('app-notice');
  const pages={
    market:['市场研判','研判','大盘看 SPY 涨跌。板块和个股看能否跑赢 SPY，即使跑赢也可能下跌。'],
    stocks:['标的研究','关注与研究','搜股票代码，看评级为什么变了，也可以调整关注名单。'],
    crypto:['加密资产','宏观与数字资产','先看比特币和以太坊的现货价格，再看对应的美股产品能否跑赢 SPY。'],
    calendar:['经济日历','证据','数据公布前市场怎么想？公布后差了多少，股市和债市怎么走？'],
    review:['逐版表现跟踪','验证','将存档判断与之后的真实行情逐项对照。'],
    history:['评级历史','研判 / 日期与版本','按日查看市场、板块与个股实际发布的观点。']
  };
  let current,controller,revision=0;
  const jobs=new Set();
  function announce(text,path){notice.replaceChildren(node('span',text));if(path)notice.append(link('查看 →',path));notice.hidden=false;}
  function navigate(path,{replace=false,scroll=true}={}) {
    let route;
    try {route=R.resolve(path);}catch(error){announce(error.message);return;}
    ResearchJobs.closePanel();
    if(!replace&&current?.path===route.path){render({force:true,scroll});return;}
    history[replace?'replaceState':'pushState']({research:true},'',route.path);
    render({scroll});
  }
  async function run(key,item,work,path,label) {
    if(jobs.has(key))return;
    jobs.add(key);item.disabled=true;announce(label+'正在处理，可以继续浏览其他页面。');
    try {
      await work();invalidate('/v1/ratings');invalidate('/v1/research/watchlist');
      jobs.delete(key);announce(label+'已完成。',path);
      if(current?.path===path)render({force:true,scroll:false});
    } catch(error){announce(label+'未完成。'+error.message,path);}
    finally {jobs.delete(key);document.querySelectorAll('[data-job]').forEach(button=>{button.disabled=jobs.has(button.dataset.job)||ResearchJobs.busy(button.dataset.job);});}
  }
  function render({force=false,scroll=false}={}) {
    const previousScroll=window.scrollY;
    controller?.abort();controller=new AbortController();const generation=++revision;
    let route;
    try {route=R.resolve(location.href);}catch(error){UI.error(root,error.message,()=>navigate('/market'));return;}
    current=route;
    if(location.pathname+location.search!==route.path)history.replaceState({research:true},'',route.path);
    const [title,crumb,description]=pages[route.section];
    const setTitle=(name,subtitle) => {
      if(generation!==revision)return;
      document.getElementById('page-title').textContent=name;
      document.getElementById('breadcrumb').textContent=subtitle||crumb;
      document.title=name+' · 市场研究';
    };
    setTitle(route.symbol||title,route.symbol?'标的研究 / '+route.symbol:crumb);
    document.getElementById('page-description').textContent=route.symbol
      ?'先读冻结判断与反证，再读当时依据；报价独立刷新，不改变已保存的研判。':description;
    const nav=R.navigation(route),secondary=document.getElementById('section-nav');
    secondary.replaceChildren(...nav.items.map(([path,label])=>{
      const item=link(label,path);if(path===nav.active)item.setAttribute('aria-current','page');return item;
    }));
    secondary.hidden=!nav.items.length;
    document.querySelectorAll('#main-nav a').forEach(anchor=>{
      if(anchor.dataset.section===nav.workspace)anchor.setAttribute('aria-current','page');else anchor.removeAttribute('aria-current');
    });
    root.replaceChildren(node('p','正在读取已保存数据…','loading'));root.setAttribute('aria-busy','true');
    const context={root,route,force,signal:controller.signal,alive:()=>generation===revision,
      navigate,reload:()=>render({force:true,scroll:false}),run,busy:key=>jobs.has(key)||ResearchJobs.busy(key),setTitle};
    const view=route.section==='crypto'?CryptoView:route.section==='calendar'?CalendarView:route.section==='review'?ReviewView:route.section==='history'?RatingHistory.view:RatingViews[route.section];
    Promise.resolve(view(context)).finally(()=>{
      if(generation===revision){root.setAttribute('aria-busy','false');if(!scroll)window.scrollTo({top:previousScroll,behavior:'instant'});}
    });
    if(scroll){window.scrollTo({top:0,behavior:'instant'});document.getElementById('page-title').focus({preventScroll:true});}
  }
  document.addEventListener('click',event=>{
    const anchor=event.target.closest('a[data-route]');
    if(!R.intercept(event,anchor,location.origin))return;
    event.preventDefault();navigate(anchor.pathname+anchor.search);
  });
  document.getElementById('global-search').addEventListener('submit',event=>{
    event.preventDefault();const input=document.getElementById('ticker');
    try {const path=R.stockPath(input.value);input.value=R.symbol(input.value);navigate(path);}
    catch(error){announce(error.message);input.focus();}
  });
  window.addEventListener('popstate',()=>render({scroll:false}));
  ResearchJobs.start({announce,complete:job=>{
    if(current?.query.get('mode')==='backfill'||job.task?.kind==='rating-backfill'){
      if(current?.query.get('mode')==='backfill'&&job.task?.kind==='rating-backfill')render({force:true,scroll:false});
      return;
    }
    if(current?.query.get('mode')==='briefings'){
      if(job.task?.kind==='sector-brief'&&(!current.query.get('job')||current.query.get('job')===job.id))render({force:true,scroll:false});
      return;
    }
    if(job.task?.kind==='sector-brief')return;
    if(job.task?.kind==='research-run'){
      if(current?.query.get('job')===job.id)render({force:true,scroll:false});
      return;
    }
    if(current?.query.get('mode')==='research')return;
    if(job.task?.kind==='turning-points')return;
    if(job.task?.kind==='macro-review'){
      if(!current?.query.has('revision')&&['market','stocks','crypto','history'].includes(current?.section))render({force:true,scroll:false});
      return;
    }
    if(job.task?.kind==='news-review'){
      if(!current?.query.has('revision')&&((current?.section==='stocks'&&(!current.symbol||current.symbol===job.symbol))||current?.section==='history'))render({force:true,scroll:false});
      return;
    }
    if(job.task){
      if(current?.section!=='history')return;
      const mode=current.query.get('mode');
      if((mode==='annual'||mode==='validation')&&mode!==job.task.kind)return;
      if(mode==='annual'&&Number(current.query.get('year')||new Date().getFullYear())!==job.task.year)return;
      render({force:true,scroll:false});return;
    }
    if(job.scope==='market'&&current?.section==='crypto'){
      const result=ResearchJobs.targetPath(job),query=new URL(result,location.origin).search;
      navigate('/crypto'+query,{replace:true,scroll:false});
    }else if((job.scope==='market'&&current?.section==='market')||
       (job.scope==='stock'&&current?.section==='stocks'&&current.symbol===job.symbol)){
      navigate(ResearchJobs.targetPath(job),{replace:true,scroll:false});
    }else if(current?.section==='history'||current?.section==='stocks'&&(!current.symbol||job.scope==='market'&&!current.query.has('revision')))render({force:true,scroll:false});
  }});
  history.replaceState({research:true},'',location.href);render();
})();
