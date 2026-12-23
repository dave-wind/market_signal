(() => {
  'use strict';
  const {put,api,table,pct,when,label,details}=UI;
  const slots={pre:'盘前版',close:'收盘版',query:'按需版'};
  const states={full:'全日',half:'半日市',closed:'休市',awaiting_close:'尚未收盘'};
  const progress={awaiting_entry:'等待收盘基准',awaiting_outcome:'等待后续交易日',in_progress:'阶段表现',matured:'20 日已到期'};
  window.ReviewView=async ctx => {
    try {
      const [report,score]=await Promise.all([
        api('/v1/ratings/daily-review',{signal:ctx.signal,force:ctx.force}),
        api('/v1/ratings/scorecard',{signal:ctx.signal,force:ctx.force})
      ]);if(!ctx.alive())return;
      ctx.root.replaceChildren();
      const stats=put(ctx.root,'div',null,'metric-grid panel');
      [['已到期核验',score.evaluated],['等待 20 日',score.pending],['缺少价格',score.missing],['日线截止',report.data_through]].forEach(([name,value])=>{const cell=put(stats,'div');put(cell,'small',name);put(cell,'strong',String(value));});
      const panel=put(ctx.root,'section',null,'panel');put(panel,'h2','当时怎么看，后来怎么走');
      const row=put(panel,'div',null,'view-toolbar'),control=put(row,'label','评级版次'),select=put(control,'select');
      const editions=[...report.editions].sort((a,b)=>new Date(b.published_at)-new Date(a.published_at));
      editions.forEach(edition=>select.append(new Option(when(edition.published_at)+' · '+slots[edition.slot]+' · '+edition.model_version,String(edition.revision_id))));
      const requested=ctx.route.query.get('edition');
      const chosen=editions.find(edition=>String(edition.revision_id)===requested)||editions[0];
      if(requested&&!editions.some(edition=>String(edition.revision_id)===requested))put(panel,'p','指定版次已不在当前复核范围，显示最近存档。','hint');
      if(chosen){
        select.value=String(chosen.revision_id);
        select.onchange=()=>ctx.navigate(ResearchRouting.withQuery(ctx.route,{edition:select.value}),{scroll:false});
        put(panel,'p',report.entry_basis+'。看大盘时，比对 SPY 实际涨跌。看板块和个股时，计算它们跑赢或跑输 SPY 多少个百分点。','muted');
        if(chosen.same_key_revisions>1)put(panel,'p','同日同版有多次存档，验证固定使用首次保存的评级。','hint');
        panel.append(table(['标的','当时评级','基准日','交易日数','价格收益','评价收益','状态'],chosen.cards.map(card=>{
          const last=card.path.at(-1),shown=last&&last.elapsed_sessions>0;
          return [card.name,label(card),card.entry_date,last?.elapsed_sessions??'—',shown?pct(last.absolute_return_pct):'—',shown?pct(last.result_pct,card.scope==='market'?'%':' 个百分点'):'—',progress[card.status]];
        })));
      } else put(panel,'p','当前范围内暂无存档判断。','muted');
      const prices=details(ctx.root,'逐日日线对照 · '+report.sessions+' 个交易日');
      const tickers=['SPY.US','QQQ.US','NVDA.US','WMT.US','KO.US'];
      prices.append(table(['交易日','时段',...tickers],report.days.map(day=>[day.date,states[day.session],...tickers.map(symbol=>pct(day.daily_returns_pct[symbol]))])));
      const grouped=details(ctx.root,'20 日评级分档统计');
      if(score.groups.length)grouped.append(table(['范围','评级','到期样本','平均评价收益'],score.groups.map(group=>[
        {market:'市场',sector:'板块',stock:'个股'}[group.scope],label(group),group.n,pct(group.mean_pct,group.scope==='market'?'%':' 个百分点')])));
      else put(grouped,'p','暂未积累到完整的 20 个交易日到期样本。','muted');
      put(ctx.root,'p','短期涨跌还会变化。等满 20 个交易日，再看不同评级最终表现如何。','hint');
    }catch(error){if(ctx.alive()&&error.name!=='AbortError')UI.error(ctx.root,error.message,ctx.reload);}
  };
})();
