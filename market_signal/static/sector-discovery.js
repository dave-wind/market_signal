(() => {
  'use strict';
  const {node,put,link,button,details,table,pct,number,api,when}=UI;
  const url='/v1/research/sector-discovery';
  const short=s=>s.replace(/\.US$/,'');
  const pp=v=>pct(v,' 个百分点');
  const representative=r=>r.stocks.find(s=>s.symbol===r.leaders[0]);
  const path=s=>ResearchRouting.stockPath(s);
  function curve(parent,row,range){
    function add(host,tag,attrs){
      const el=document.createElementNS('http://www.w3.org/2000/svg',tag);
      for(const [key,value] of Object.entries(attrs))el.setAttribute(key,value);
      host.append(el);return el;
    }
    const svg=add(parent,'svg',{viewBox:'0 0 240 50',role:'img',
      'aria-label':row.name+'近 20 个交易日相对 SPY 的累计涨跌幅差，虚线为零'});
    const y=v=>45-40*(v-range.lo)/(range.hi-range.lo);
    const line=row.path.map((v,i)=>(i?'L':'M')+(3+232*i/(row.path.length-1))+' '+y(v)).join(' ');
    add(svg,'path',{d:'M3 '+y(0)+' H237',stroke:'#a8b8b0','stroke-dasharray':'3 4',fill:'none'});
    add(svg,'path',{d:line,fill:'none',stroke:'currentColor','stroke-width':2,'stroke-linejoin':'round'});
    add(svg,'circle',{cx:235,cy:y(row.path.at(-1)),r:3,fill:'currentColor'});
  }
  function detail(host,r,d){
    host.replaceChildren();
    const head=put(host,'div',null,'bar');
    put(head,'h3',r.name+' · '+short(r.symbol)+'　'+r.stage);
    head.append(link('查看板块评级 →',path(r.symbol),'text-link'));
    put(host,'p',r.reason);
    const op=r.rating,m=r.metrics;
    if(op){
      const streak=op.streak?' · 同模型连续看好 '+op.streak+' 个交易日，自 '+op.since+' 起':'';
      put(host,'p',op.day+' 评级 '+(op.grade?op.grade+' 档':'资料不足')+streak+(r.rating_recent?'':' · 评级较早，暂不确认'),'meta');
      if(op.reasons?.length){
        const report=details(host,'原评级为什么这样看 · #'+op.revision);
        op.reasons.forEach(reason=>put(report,'p',reason));
        if(op.falsifier)put(report,'p','什么会改变判断　'+op.falsifier,'hint');
      }
    }
    if(!m)return;
    put(host,'p','近 5 日 '+pct(m.r5)+'，相对 SPY '+pp(m.vs5)+'。近 20 日 '+pct(m.r20)+'，相对 SPY '+pp(m.vs20)+'。');
    put(host,'p','收盘 '+number(m.close)+' 美元 · 10 日均线 '+number(m.ma10)+' 美元 · 离均线 '+pct(m.gap),'meta');
    if(r.signal)put(host,'p','盘中核对 · '+when(r.signal.end)+' · 相对 SPY '+pp(r.signal.excess)+(r.signal.turn?' · 向上拐点待收盘确认':''),'hint');
    const s=representative(r);
    if(s){
      const bar=put(host,'div',null,'sd-rep');
      bar.append(link('代表股　'+s.name+' · '+short(s.symbol)+' →',path(s.symbol),'text-link'));
      put(bar,'strong',s.stage+(s.tracked?' · 已自动关注':''));
      if(s.signal?.turn)put(host,'p','代表股盘中出现向上拐点，收盘后还要再确认。');
      put(host,'p','近 20 日相对板块 '+pp(s.metrics.vs20)+'，近 5 日相对板块 '+pp(s.metrics.vs5)+'。距 10 日线 '+pct(s.metrics.gap)+'。');
      put(host,'p','等回踩时，看收盘能否从 10 日线下方重新回到线上，且当日上涨并跑赢板块。这里只筛选研究对象。','hint');
    }else put(host,'p','没有通过筛选的代表股。','hint');
    const total=r.disclosed||r.sample;
    const list=details(host,'展开筛选明细 · '+r.covered+'/'+total+' 个代码可比');
    put(list,'p',r.source+' '+(r.report_date||'')+' · '+r.above+' 个样本近 5 日上涨且站上 10 日线。按代码统计，不能代表整个行业。','hint');
    if(r.disclosed>r.sample)put(list,'p',(r.disclosed-r.sample)+' 项缺少可核验的代码或证券类别，已排除。','job-warning');
    if(r.missing.length)put(list,'p','日线缺失或有争议 · '+r.missing.join('、'),'job-warning');
    if(r.stocks.length)list.append(table(['样本','披露权重','20 日较板块','5 日较板块','距 10 日线','状态'],r.stocks.map(x=>[
      link(short(x.symbol),path(x.symbol)),x.weight==null?'—':number(100*x.weight)+'%',pp(x.metrics.vs20),pp(x.metrics.vs5),pct(x.metrics.gap),x.stage])));
    put(list,'small','收盘价和均线按前复权计算 · 核验 #'+d.revisions.prices+(d.revisions.extra_prices?' · 补充 #'+d.revisions.extra_prices:'')+' · '+d.version,'meta');
  }
  function render(parent,d,state){
    parent.replaceChildren();
    const bar=put(parent,'div',null,'bar');
    put(bar,'h2','板块前三');
    const picker=put(bar,'select');picker.setAttribute('aria-label','展开其他板块');
    const opt=put(picker,'option','查看全部 '+d.rows.length+' 个板块');opt.value='';
    for(const r of d.rows){const o=put(picker,'option',r.name+' · '+short(r.symbol));o.value=r.symbol;}
    put(parent,'p','截至 '+d.through+' 美股收盘 · 曲线显示近 20 日比 SPY 多涨或少涨多少个百分点，虚线为零。','meta');
    const top=d.top.map(s=>d.rows.find(r=>r.symbol===s)).filter(Boolean);
    const box=put(parent,'div',null,'sd-grid');
    const selected=put(parent,'div',null,'sd-detail');
    const buttons=[];
    function select(key){
      state.key=key;
      picker.value=key;
      for(const [s,b] of buttons)b.setAttribute('aria-expanded',String(s===key));
      const row=d.rows.find(x=>x.symbol===key);
      selected.hidden=!row;
      if(row)detail(selected,row,d);
    }
    picker.onchange=()=>select(picker.value);
    const paths=top.flatMap(r=>r.path);
    const range={lo:Math.min(0,...paths),hi:Math.max(0.1,...paths)};
    if(!top.length)put(box,'p','目前没有板块同时满足价格强度和样本覆盖条件。','hint');
    top.forEach((r,i)=>{
      const b=button('',()=>select(state.key===r.symbol?'':r.symbol),'sd-card');
      b.setAttribute('aria-label','展开'+r.name+'代表股与筛选依据');
      buttons.push([r.symbol,b]);box.append(b);
      const title=put(b,'span',null,'sd-title');
      put(title,'b','0'+(i+1));put(title,'strong',r.name);put(title,'span',short(r.symbol),'meta');
      put(b,'strong',pp(r.metrics.vs20),'sd-num');
      curve(b,r,range);
      const op=r.rating;
      put(b,'span',r.stage+' · '+(op&&op.grade?op.day.slice(5)+' 评级 '+op.grade+' 档':'暂无评级'),'sd-state');
      const s=representative(r);
      put(b,'span',s?short(s.symbol)+' · '+s.stage:'暂缺代表股','sd-symbol');
    });
    select(state.key||'');
    const turns=d.rows.filter(r=>r.signal?.turn||['turn','reclaim'].includes(r.state));
    if(turns.length){
      const line=put(parent,'div',null,'sd-turns');
      put(line,'span','单独观察反转');
      for(const r of turns.slice(0,3))line.append(button(r.name+(r.signal?.turn?' · 盘中':' · 收盘'),()=>select(r.symbol),'text-link'));
    }
    const foot=put(parent,'div',null,'bar');
    const rules=details(foot,'为什么入选');
    put(rules,'p','过去 5 日和 20 日均上涨、跑赢 SPY，且收盘高于 10 日均线。至少 3 个样本、覆盖率不低于 60%，其中至少一半近 5 日上涨并站上均线。按 20 日领先幅度排序，最多三个。');
    put(rules,'p','代表股优先选两个周期都跑赢板块和 SPY 的股票，再按披露权重排序。高出 10 日线 5% 时提示等回踩。评级也连续两天看好且身份已核实，才有资格自动关注。模型评级与价格排名分开。');
    foot.append(link('验证筛选效果 →','/history?mode=validation','text-link'));
  }
  function market(ctx,parent){
    const panel=put(parent,'section',null,'panel sd-panel'),state={key:''};
    panel.hidden=true;
    let timer,last;
    async function refresh(){
      try{
        const d=await api(url,{signal:ctx.signal,force:true});
        if(!ctx.alive()||!d?.rows)return;
        const key=JSON.stringify([d.through,d.revisions,d.rows.map(r=>[r.rating?.revision,r.tracked,r.leaders])]);
        if(last!==key){render(panel,d,state);last=key;}
        panel.hidden=false;
      }catch(e){
        if(!ctx.alive())return;
        last=null;panel.hidden=false;
        panel.replaceChildren(node('h2','板块前三'),node('p','正在等待最新收盘数据核验，暂不排名。','hint'));
      }finally{
        if(ctx.alive()&&!ctx.signal.aborted)timer=setTimeout(refresh,60000);
      }
    }
    ctx.signal.addEventListener('abort',()=>clearTimeout(timer),{once:true});
    refresh();
  }
  async function validation(ctx,parent){
    const host=put(parent,'div',null,'sd-validation');
    try{
      const data=await api(url+'/validation',{signal:ctx.signal,force:true});
      if(!ctx.alive()||!data?.ranking)return;
      const rank=data.ranking;
      put(host,'h3','板块下钻选对了吗？');
      const tally=x=>x.total?x.positive+' / '+x.total:'等到期';
      const grid=put(host,'div',null,'sd-tests');
      for(const [name,rec] of [['前三跑赢 SPY',rank],['关注板块跑赢 SPY',data.sector],['代表股跑赢板块',data.stock],['等回踩表现更好',data.wait]]){
        const item=put(grid,'div');put(item,'small',name,'meta');put(item,'strong',tally(rec));
      }
      put(host,'p',rank.days?'已走完 '+rank.days+' 个观察日的 20 日考察期。前三等权相对全部可比行业平均 '+pp(rank.excess_all)+'。':
        (rank.first_due?'第一批要等到 '+rank.first_due+' 收盘后才能核对 20 日结果。':'暂无已到期的前三记录。'),'hint');
      put(host,'p','按首次登记后第一个正常收盘价起算。没等到回踩而错过上涨 '+data.missed+' 次。只看价格变化，不计费用。窗口会重叠，暂不能认定有预测优势。','hint');
      if(rank.records?.length){
        const log=details(host,'当时选的前三 · '+rank.records.length+' 份记录');
        log.append(table(['登记时间','当时排名','起算 → 到期','相对全部可比行业'],rank.records.map(x=>[
          when(x.recorded_at),x.top.map(short).join(' / ')||'当日空缺',x.entry?x.entry+' → '+x.due:'—',
          x.status==='observed'?pp(x.excess_all):({missing:'缺价',pending:'待到期',empty:'—'})[x.status]])));
      }
      if(!data.rows.length)return;
      const detail=details(host,'逐笔跟踪 · '+data.rows.length+' 次');
      const result=(r,h)=>{const s=r.results[h];return s.values?pp(s.values.stock_excess):s.status==='missing'?'缺价':'待到期';};
      detail.append(table(['板块 / 代表股','起算 → 到期','1 日较板块','5 日较板块','20 日较板块','等回踩'],data.rows.map(r=>[
        link(r.sector_name+' · '+short(r.symbol),path(r.symbol)),r.entry+' → '+r.due,result(r,1),result(r,5),result(r,20),
        r.wait_day||({missing:'缺记录',pending:'观察中',no_trigger:'未出现'})[r.wait_state]])));
    }catch(e){if(ctx.alive())put(host,'p','板块下钻验证暂时无法读取。','hint');}
  }
  window.SectorDiscovery={market,validation};
})();
