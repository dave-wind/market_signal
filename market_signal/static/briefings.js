(() => {
  'use strict';
  const {node,put,link,button,api,chip,table,details,when}=UI;
  const base='/v1/research/briefings', path='/history?mode=briefings';
  const statuses={sent:'飞书已送达',sending:'发送中',rejected:'飞书拒绝',retry_wait:'等待重试',uncertain:'送达待核实',blocked:'未发送',
    queued:'排队中',running:'生成中',succeeded:'已生成',failed:'生成失败'};
  const bj=value=>new Date(value).toLocaleString('zh-CN',{timeZone:'Asia/Shanghai',month:'numeric',day:'numeric',hour:'2-digit',minute:'2-digit',hour12:false});
  const jobPath=job=>path+'&job='+job.job_id;

  function inline(host,content){
    // Only render the two patterns emitted by our card builder. Model text stays text.
    const re=/\*\*([^*]+)\*\*|\[([^\]]+)\]\((https:\/\/longbridge\.com\/(?:[a-zA-Z-]+\/)?news\/\d+)\)/g;
    let prev=0;
    for(const m of content.matchAll(re)){
      host.append(document.createTextNode(content.slice(prev,m.index)));
      if(m[1])put(host,'strong',m[1]);
      else{
        const a=put(host,'a',m[2]);a.href=m[3];a.target='_blank';a.rel='noopener noreferrer';
      }
      prev=m.index+m[0].length;
    }
    host.append(document.createTextNode(content.slice(prev)));
  }
  function ratingChart(ctx,body,spec){
    const {values}=spec.data;
    const dates=[...new Set(values.map(v=>v[spec.xField]))];
    const names=[...new Set(values.map(v=>v[spec.seriesField]))];
    const series=names.map(name=>{
      const points=new Map(values.filter(v=>v[spec.seriesField]===name).map(v=>[v[spec.xField],v[spec.yField]]));
      return {name,type:'line',step:'end',symbol:'circle',symbolSize:6,lineStyle:{width:2.5},data:dates.map(t=>points.get(t)??null)};
    });
    ResearchEvidenceViews.chart(ctx,body,{
      animation:false,color:spec.color,grid:{top:12,bottom:60,left:24,right:22},
      tooltip:{trigger:'axis',renderMode:'richText'},
      legend:{bottom:0,icon:'roundRect',itemHeight:7,itemWidth:13,textStyle:{fontSize:11}},
      xAxis:{type:'category',boundaryGap:false,data:dates,axisLabel:{hideOverlap:true,fontSize:10}},
      yAxis:{type:'value',min:1,max:5,interval:1,splitLine:{lineStyle:{color:'#e6ecef'}}},series
    },names.join('、')+'评级变化，按北京时间发布顺序');
  }
  function draw(host,payload,ctx){
    const card=payload.card,box=put(host,'article',null,'brief-card');
    box.setAttribute('aria-label','飞书消息预览');
    const header=put(box,'header',card.header.title.content);
    header.dataset.color=card.header.template;
    const body=put(box,'div',null,'brief-body');
    for(const x of card.elements){
      if(x.tag==='hr')put(body,'hr');
      else if(x.tag==='chart')ratingChart(ctx,body,x.chart_spec);
      else if(x.tag==='table'){
        const rows=x.rows.map(row=>x.columns.map(col=>{
          const value=row[col.name];
          if(!Array.isArray(value))return value;
          const tag=node('strong',value.map(v=>v.text).join(' · '),'brief-grade');
          tag.dataset.color=value[0]?.color;
          return tag;
        }));
        body.append(table(x.columns.map(col=>col.display_name),rows));
      }
      else if(x.tag==='note')put(body,'small',x.elements[0].content);
      else if(x.tag==='div'){
        const p=put(body,'p');
        inline(p,x.text.content);
        if(/^\*\*[↑↓⇅…—]/.test(x.text.content))p.className='brief-line';
      }
    }
  }
  function delivery(receipt,expired=false){
    if(!receipt)return '尚未发送';
    const reason={slot_already_sent:'同一场次已有简报送达，已跳过这份',
      slot_unconfirmed:'同一场次的送达情况待核实，暂停补发',expired:'已过发送时间',
      interrupted:'发送过程中断，请先核对群消息',retry_after_expiry:'下次重试将超过发送时间，已停止'};
    const route=receipt.channel==='app'?' · 应用机器人补发':'';
    const retry=receipt.status==='retry_wait';
    const status=retry&&expired?'已过发送时间，停止重试':statuses[receipt.status]||receipt.status;
    const next=retry&&!expired&&receipt.retry_at?' · 下次尝试 '+bj(receipt.retry_at):'';
    return status+route+' · '+bj(receipt.at)+next+(receipt.detail==='ok'?'':' · '+(reason[receipt.detail]||receipt.detail));
  }
  const cannotSend=r=>['sent','uncertain','sending'].includes(r?.status)||
    ['slot_already_sent','slot_unconfirmed','expired','retry_after_expiry'].includes(r?.detail)||
    (r?.status==='retry_wait'&&Date.parse(r.retry_at)>Date.now());
  async function view(ctx){
    ctx.setTitle('板块情报','研判 / 美股与主题情报');
    document.getElementById('page-description').textContent='跟踪美股大盘、行业分化与主题催化，预览和推送同一份冻结简报。';
    const load=p=>api(p,{signal:ctx.signal,force:true});
    try{
      const board=await load(base);
      if(!ctx.alive())return;
      const wanted=ctx.route.query.get('job');
      let current=wanted?board.jobs.find(x=>x.job_id===wanted):board.jobs.find(x=>x.revision);
      if(wanted&&!current){
        const job=await load('/v1/analysis-jobs/'+wanted);
        if(job.task?.kind!=='sector-brief')throw Error('任务类型与简报不符');
        current={job_id:job.id,status:job.status,revision:job.status==='succeeded'?job.result_revision:null,error_code:job.error_code};
      }
      const saved=current?.revision?await load(base+'/'+current.revision):null;
      if(!ctx.alive())return;
      ctx.root.replaceChildren();
      const head=put(ctx.root,'div',null,'bar');
      const strip=put(head,'div',null,'brief-strip');
      chip(strip,board.enabled?'监测已启用':'监测已停用');
      chip(strip,board.webhook==='ready'?'飞书已配置':'飞书待配置');
      if(board.app_fallback)chip(strip,'应用补发已配置');
      chip(strip,'DeepSeek · '+Object.keys(board.topics).length+' 个主题');
      const actions=put(head,'div',null,'brief-strip');
      actions.append(button('刷新',ctx.reload));
      const create=button('生成综合研判',async()=>{
        const job=await ResearchJobs.submit(base,create,null,'综合研判');
        if(job&&ctx.alive())ctx.navigate(path+'&job='+job.id);
      },'button primary');
      create.disabled=!board.enabled;actions.append(create);
      const agriculturePin=saved?.report?.snapshot?.revisions?.agriculture;
      if((!wanted&&board.topics.agriculture)||(wanted&&agriculturePin)){
        const box=put(ctx.root,'section',null,'panel agri-panel');
        AgriEvidence.mount(ctx,box,wanted?agriculturePin:null);
      }
      const grid=put(ctx.root,'div',null,'brief-grid');
      const main=put(grid,'div',null,'brief-main'),side=put(grid,'aside',null,'brief-side');
      if(saved){
        const r=saved.report,p=saved.preview;
        const bar=put(main,'div',null,'bar');
        put(bar,'h2','飞书卡片预览');
        if(board.topics.agriculture&&!r.snapshot.topics?.agriculture)
          put(main,'p','这份历史简报生成时尚未纳入农业专题，保留原始内容。','hint');
        const send=button('推送到飞书',async()=>{
          send.disabled=true;
          try{
            const response=await api('/v1/research/feishu/push',{method:'POST',body:{revision:saved.revision}});
            note.textContent=delivery(response);
            send.disabled=cannotSend(response);
            if(response.status==='sent')send.textContent='已推送';
          }catch(e){note.textContent=e.message;send.disabled=false;}
        },'button');
        send.disabled=p.expired||p.configuration!=='ready'||cannotSend(p.receipt);
        if(p.receipt?.status==='sent')send.textContent='已推送';
        else if(p.expired)send.textContent='已过推送窗口';
        bar.append(send);draw(main,p.payload,ctx);
        const note=put(main,'p',delivery(p.receipt,p.expired)+'　·　时间为北京时区','hint');
        note.setAttribute('role','status');
        const ref=details(main,'这份简报用了哪些消息 · #'+saved.revision);
        const cited=new Set(r.analysis.views.flatMap(x=>x.news_ids));
        ref.append(table(['时间','来源','标题'],r.snapshot.reports.filter(x=>cited.has(x.id)).map(x=>[bj(x.published_at),x.source,x.title])));
        put(ref,'p','本次输入版本 '+r.input_revision+' · '+r.model+' · '+r.prompt_version,'hint');
        if(r.snapshot.reports.length){
          const review=button('用原始资料再分析一次',async()=>{
            const job=await ResearchJobs.submit('/v1/research/runs',review,null,'消息复核',{operation:'news_impact',brief_revision:saved.revision});
            if(job&&ctx.alive())ctx.navigate('/history?mode=research&job='+job.id);
          });ref.append(review);
        }
      }else{
        const empty=put(main,'section',null,'panel');
        put(empty,'h2',current?statuses[current.status]:'尚无综合研判');
        put(empty,'p',current?.error_code||'等待定时任务或手动生成一份简报。','hint');
        if(current?.status==='failed'){
          const retry=button('重新生成',async()=>{
            const job=await ResearchJobs.submit('/v1/analysis-jobs/'+current.job_id+'/retry',retry,null,'重试');
            if(job&&ctx.alive())ctx.navigate(path+'&job='+job.id);
          });empty.append(retry);
        }
      }
      const timing=put(side,'section',null,'panel');
      put(timing,'h2','下次推送');
      put(timing,'p',(board.auto_push?'自动投递已启用':'仅生成简报')+' · 北京时间','hint');
      for(const item of board.upcoming){
        const row=put(timing,'div',null,'brief-split');
        put(row,'span',item.label);put(row,'strong',bj(item.at));
      }
      if(board.dave && board.dave.state!=='disabled'){
        const info=board.dave;
        const chat=put(side,'section',null,'panel');
        put(chat,'h2','Dave 群问答');
        put(chat,'p','在群里选择 @dave 查看菜单，或直接提问。例如“苹果和特斯拉谁更强？”');
        if(info.gpt_enabled)put(chat,'p','GPT 研究解读已启用 · 同一提问人可继续追问，闲置一小时后清空。','hint');
        const state={ok:'轮询正常',starting:'等待首次检查',missing_group_scope:'缺少群消息权限',missing_app:'应用配置不完整',stale:'轮询已超时'};
        put(chat,'p',(state[info.state]||'检查异常 · '+info.state)+(info.checked_at?' · '+bj(info.checked_at)+' 北京':''),'hint');
        if(info.interval_seconds)put(chat,'p','每 '+info.interval_seconds+' 秒检查一次 · 本轮已答 '+info.answered+' 条','hint');
        if(info.last_answered_at)put(chat,'p','最近回复 '+bj(info.last_answered_at)+' 北京'+(info.last_answer_mode==='gpt'?' · GPT 解读':info.last_answer_mode==='local'?' · 本机查询':''),'hint');
      }
      const scan=put(side,'section',null,'panel');
      put(scan,'h2','新闻覆盖');
      if(board.scan){
        put(scan,'p','最近检查 '+bj(board.scan.scanned_at)+' 北京 · 目标间隔 '+board.scan_seconds+' 秒','hint');
        if(board.scan.stale)put(scan,'p','扫描数据已过期','job-warning');
        for(const [key,name] of Object.entries(board.topics)){
          const row=put(scan,'div',null,'brief-split');
          const count=board.scan.counts[key];
          put(row,'span',name);put(row,'strong',count==null?'来源暂缺':count+' 条命中'+(board.scan.failures.includes(key)?' · 覆盖不全':''));
        }
        put(scan,'p','命中数按单轮搜索统计，跨主题可重复。','hint');
      }else put(scan,'p','等待首轮采集','hint');
      const topics=put(ctx.root,'section',null,'panel');
      put(topics,'h2','主题跟踪');
      put(topics,'p','这里统计简报提到利好和利空的次数。用同一批资料写的简报只算一次，次数不能用来推算上涨概率。','hint');
      try{
        const status=await load('/v1/research/sector-news');
        if(!ctx.alive())return;
        const periods=['1','7','30'];
        const score=(k,p)=>{
          const x=status.history[p].topics[k]||{};
          return Object.keys(x).length?'利好 '+(x.利好||0)+' · 利空 '+(x.利空||0)+' · 其他 '+((x.分歧||0)+(x.中性||0)+(x.待核实||0)):'—';
        };
        topics.append(table(['主题',...periods.map(p=>(p==='1'?'24 小时':p+' 天')+' · '+status.history[p].editions+' 份')],
          Object.entries(board.topics).map(([k,name])=>[name,...periods.map(p=>score(k,p))])));
        if(status.limited)put(topics,'p','仅覆盖最近 500 份简报','hint');
        for(const [k,name] of Object.entries(board.topics)){
          const rows=status.headlines[k]||[];
          const area=details(topics,name+' · 24 小时内近期线索 '+rows.length+' 条');
          if(rows.length)area.append(table(['发布时间（北京）','来源','消息标题'],rows.map(x=>[bj(x.published_at),x.source,x.title])));
          else put(area,'p','当前没有匹配的已保存标题。','hint');
        }
      }catch(e){put(topics,'p','暂时无法读取主题记录。','hint');}
      const archive=put(side,'section',null,'panel');
      put(archive,'h2','近期记录');
      for(const job of board.jobs.slice(0,10)){
        const row=put(archive,'div',null,'brief-split');
        row.append(link(job.label+' · '+bj(job.created_at),jobPath(job)));
        put(row,'span',statuses[job.delivery?.status||job.status]||job.status,'hint');
      }
    }catch(e){if(ctx.alive()&&e.name!=='AbortError')UI.error(ctx.root,e.message,ctx.reload);}
  }
  window.Briefings={view};
})();
