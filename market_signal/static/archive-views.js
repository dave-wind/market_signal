(() => {
  'use strict';
  const {put,button,api,table,details,when,pct,link}=UI;
  const scopes={market:'市场',sector:'板块',stock:'个股'};
  const mb=value=>(value/1e6).toFixed(2)+' MB';
  async function annual(ctx,panel){
    const year=ctx.route.query.get('year')||new Date().getFullYear();
    const bar=put(panel,'div',null,'view-toolbar'),control=put(bar,'label','入场年份'),select=put(control,'select');
    for(let value=new Date().getFullYear();value>=2000;value--)select.append(new Option(String(value),String(value)));
    select.value=String(year);select.onchange=()=>ctx.navigate('/history?mode=annual&year='+select.value);
    const run=button('更新全年汇总',()=>ResearchJobs.submit('/v1/research/annual?year='+year,run,'annual:'+year,'全年汇总'),'button');
    run.dataset.job='annual:'+year;run.disabled=ResearchJobs.busy(run.dataset.job);bar.append(run);
    put(panel,'p','只合并真实冻结日验证，不重新调用 AI、不补造过去判断。入场年份决定归属，年末目标在下一年继续到期。','hint');
    const data=await api('/v1/research/annual?year='+year,{signal:ctx.signal,force:ctx.force});if(!ctx.alive())return;
    if(!data){put(panel,'p','该年份尚无已保存汇总，可提交后台任务。','muted');return;}
    const stats=put(panel,'div',null,'metric-grid');
    for(const [title,value] of [['年份',data.year],['已记录 / 应有入场日期',data.recorded_entry_dates+' / '+data.expected_entry_dates],['冻结评级版次',data.frozen_predictions],['日验证来源',data.source_reports.length]]){
      const item=put(stats,'div',null,'panel');put(item,'small',title);put(item,'strong',String(value));
    }
    put(panel,'p','行情截止 '+data.through+' · '+(data.year_closed?'年度已结束，仍需核对到期和缺口':'年度积累中')+' · 汇总于 '+when(data.generated_at),'meta');
    if(data.paper_closes?.length){
      const box=details(panel,'正式收盘模拟信号 · '+data.paper_closes.length+' 批');
      put(box,'p','按原评级逐批跟踪。各期限依次列出已观察、待验证和缺行情的标的数。','hint');
      box.append(table(['收盘日 / 原评级','参考入场日','标的数','1 日诊断','5 日诊断','20 日验证'],[...data.paper_closes].reverse().map(b=>[
        link(b.session+' · '+b.source_revision,'/market?revision='+b.source_revision),b.entry_date,b.targets,
        ...b.horizons.map(h=>h.due_date+' · '+h.observed+' / '+h.pending+' / '+h.missing)])));
    }
    panel.append(table(['模型 / 协议','样本 / 期限','已观察 / 目标','等待 / 缺数','评价收益均值','AI / 基线命中'],data.summaries.map(row=>[
      row.model_version+' / '+row.protocol,(row.cohort==='prospective'?'原协议前瞻':'既有历史')+' · '+scopes[row.scope]+' · '+row.horizon+' 日',
      row.observed+' / '+row.targets,row.pending+' / '+row.missing,pct(row.mean_result_pct,row.scope==='market'?'%':' pp'),
      pct(row.ai_directional_accuracy==null?null:100*row.ai_directional_accuracy)+' / '+pct(row.price_baseline_accuracy==null?null:100*row.price_baseline_accuracy)])));
    const months=details(panel,'按月覆盖 · 不合并不同模型成绩');
    months.append(table(['入场月','日期数','20 日目标','已到期','等待','缺数'],data.months.map(row=>[row.month,row.entry_dates,row.targets,row.observed,row.pending,row.missing])));
    const sources=details(panel,'冻结日验证来源');sources.append(table(['截止日','原协议模型','精确修订','内容摘要'],data.source_reports.map(row=>[
      row.through,row.plan.model_version,String(row.revision),row.sha256.slice(0,16)])));
    data.gaps.forEach(gap=>put(panel,'p',gap,'hint'));
  }
  async function storage(ctx,panel){
    const run=button('生成压缩归档',()=>ResearchJobs.submit('/v1/research/storage/archives',run,'archive','存储归档'),'button');
    run.dataset.job='archive';run.disabled=ResearchJobs.busy('archive');panel.append(run);
    put(panel,'p','每轮最多 2000 个资源版本。重复内容按摘要只保存一次，引用目标随归档保留；源数据库行和真实时间不改写。','hint');
    const data=await api('/v1/research/storage',{signal:ctx.signal,force:ctx.force});if(!ctx.alive())return;
    if(data.can_archive===false){run.disabled=true;run.textContent='已归档至最近完成日';delete run.dataset.job;}
    put(panel,'p','数据库表及索引约 '+mb(data.database_allocated_bytes)+' · 自动归档 '+data.cold_after_days+' 天前的新增资源','meta');
    panel.append(table(['最新结果','保存方式','当前索引大小'],data.latest_results.map(row=>[row.key,row.reference?'引用原始版本':'原有完整快照',row.bytes+' B'])));
    const archive=data.latest_archive;
    if(archive){
      put(panel,'h3','最近压缩归档');
      panel.append(table(['资源版本','唯一内容','原 JSON','压缩后','核验'],[[archive.rows,archive.unique_payloads,mb(archive.raw_bytes),mb(archive.zip_bytes),archive.verified?'摘要已核验':'未核验']]));
      put(panel,'p','截止 '+archive.through+' · 修订 '+archive.first_revision+' 至 '+archive.last_revision+' · '+when(archive.generated_at),'meta');
      const download=link('下载已核验归档','/v1/research/storage/archives/'+archive.revision,'text-link');download.setAttribute('download','');panel.append(download);
      put(panel,'p','SHA-256 '+archive.sha256,'meta');
    }else put(panel,'p','尚无压缩归档。自动任务只处理达到保留期的资源，也可主动归档最近已完成日。','muted');
    if(data.archives?.length){
      const history=details(panel,'归档历史 · 最近 '+data.archives.length+' 包');
      history.append(table(['截止日','修订范围','资源版本','压缩后','核验与下载'],data.archives.map(item=>[
        item.through,item.first_revision+' → '+item.last_revision,item.rows,mb(item.zip_bytes),
        (()=>{const download=link('下载','/v1/research/storage/archives/'+item.revision);download.setAttribute('download','');return download;})()])));
    }
    put(panel,'p',data.policy,'hint');
  }
  async function view(ctx,mode){
    ctx.root.replaceChildren();
    const name=mode==='annual'?'全年冻结结果':'存储去重与归档';ctx.setTitle(name,mode==='annual'?'验证':'运行维护');
    document.getElementById('page-description').textContent=mode==='annual'?'按入场年份检验真实判断，保留原模型和协议。':'引用原始结果，保存可校验的压缩历史。';
    const panel=put(ctx.root,'section',null,'panel');put(panel,'h2',name);
    try{await (mode==='annual'?annual:storage)(ctx,panel);}catch(error){if(ctx.alive()&&error.name!=='AbortError')put(panel,'p',error.message,'job-error');}
  }
  window.ArchiveViews={view};
})();
