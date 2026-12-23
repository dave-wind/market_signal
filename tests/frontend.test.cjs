const test=require('node:test');
const assert=require('node:assert/strict');
const fs=require('node:fs');
const path=require('node:path');
const vm=require('node:vm');
const R=require('../market_signal/static/router.js');
const HistoryChart=require('../market_signal/static/rating-history.js');

test('pinned verdict leads with its cited event, including market events outside the recent company list',async()=>{
  const cited='d'.repeat(64),earlier='2026-12-02T13:00:00Z';
  const issuer={...card('NVDA.US'),event_evidence_ids:[cited]},b=edition([issuer]);
  const event=(key,title,subject,id)=>({key,title,category:subject==='US_MARKET'?'macro':'product',information:'new_fact',
    subjects:[subject],available_at:earlier,extracted_at:earlier,exposures:[],uncertainties:[],fact_ids:[id],
    claims:[{fact_id:id,quote:'原文引证',interpretation:'待核对'}],falsifier:'后续修订'});
  b.evidence.as_of=earlier;b.evidence.structured_events=[...Array.from({length:7},(_,i)=>event(String(i).repeat(64),'其他新闻'+i,'NVDA.US',i+1)),
    event(cited,'实际引用的宏观发布','US_MARKET',87)];
  const app=harness('/stocks/NVDA.US?revision=42',url=>url==='/v1/ratings/NVDA.US?revision=42'?b:undefined);await settle();
  const view=app.view();assert.match(view,/本次评级引用的事件/);assert.ok(view.indexOf('实际引用的宏观发布')<view.indexOf('其他新闻0'));
  assert.ok(app.controls().some(a=>a.href?.includes(cited+'/versions?')&&new URL(a.href).searchParams.get('as_of')===earlier));
  assert.ok(app.calls.every(c=>c.method==='GET'));
});

test('original falsifier shows a checked release gate without treating future returns as observed',async()=>{
  const b=edition([card('KO.US')]);
  const app=harness('/stocks/KO.US?revision=42',url=>url==='/v1/ratings/KO.US?revision=42'?b:
    url.startsWith('/v1/research/falsifiers/42')?{report_revision:70,release_revision:72,through:'2026-12-09',checks:[{
      status:'not_triggered',cohort:'historical',rule:{gates:[],symbol:'KO.US',sessions:5,benchmarks:['SPY.US'],op:'above'},
      release_check:{cohort:'historical',conditions:[{status:'not_triggered',observation:{value:2.9,fact_id:1165,available_at:'2026-12-10T13:58:00Z'}}]}}]}:undefined);
  await settle();assert.ok(!app.calls.some(c=>c.url.includes('/falsifiers/')));
  const panel=app.controls().find(e=>e.tagName==='DETAILS'&&e.children[0].textContent==='自动核验这条反证');
  panel.open=true;await panel.events.toggle();
  assert.match(app.view(),/反证未触发 · 公布门槛不满足/);assert.match(app.view(),/首次实际 2.9 · 事实 1165/);
  const ref=app.controls().find(a=>a.tagName==='A'&&a.textContent==='本次核验依据 JSON');
  assert.equal(new URL(ref.href).searchParams.get('release_revision'),'72');
  assert.equal(new URL(ref.href).searchParams.get('report_revision'),'70');
  assert.ok(app.calls.every(c=>c.method==='GET'));
});

test('paper ledger opens read-only and distinguishes registration from a real mark',async()=>{
  const app=harness('/history?mode=validation',url=>url==='/v1/research/paper-ledger'?{policy:{initial_usd:100000,
    activated_at:'2026-12-10T16:54:56Z',rules:'登记后的正式收盘信号',max_target_weight:.2,slippage_bp:5,commission_bp:1,cutoff_minutes:15},latest:null,receipt:null,gap:null}:undefined);
  await settle();const panel=app.controls().find(e=>e.tagName==='DETAILS'&&e.children[0].textContent==='本地模拟组合');
  panel.open=true;await panel.events.toggle();
  assert.match(app.view(),/100,000 美元/);assert.match(app.view(),/等待登记后的首个实际收盘/);
  assert.ok(app.calls.every(c=>c.method==='GET'));
});

test('a received portfolio batch stays pending before its reference close',async()=>{
  const app=harness('/history?mode=validation',url=>url==='/v1/research/paper-ledger'?{policy:{initial_usd:100000,
    activated_at:'2026-12-10T16:54:56Z',max_target_weight:.2,slippage_bp:5,commission_bp:1,cutoff_minutes:15},
    latest:{day:'2026-12-10',nav_usd:100000,benchmark_usd:100000,cash_usd:100000,positions_usd:{},fills:[]},
    receipt:{status:'on_time',source_revision:13801,received_at:'2026-12-10T21:22:07Z',entry_close:'2026-12-11',
      signal_ids:['13801:AAPL.US','13801:US_MARKET'],weights:{'AAPL.US':.2}},gap:null}:undefined);
  await settle();const panel=app.controls().find(e=>e.tagName==='DETAILS'&&e.children[0].textContent==='本地模拟组合');
  panel.open=true;await panel.events.toggle();
  assert.match(panel.textContent,/评级 13801 · 待执行 · 2 条信号 \/ 1 个组合标的 · 参考收盘 2026-12-11/);
  assert.doesNotMatch(panel.textContent,/假设成交价|已核算/);
  assert.ok(app.calls.every(c=>c.method==='GET'));
});

test('a simulated fill shows the unadjusted close and its exact archived inputs',async()=>{
  const app=harness('/history?mode=validation',url=>url==='/v1/research/paper-ledger'?{
    policy:{initial_usd:100000,activated_at:'2026-12-10T16:54:56Z',max_target_weight:.2,slippage_bp:5,commission_bp:1,cutoff_minutes:15},
    latest:{day:'2026-12-11',active_rating:13801,price_revision:42,nav_usd:99940,benchmark_usd:100100,
      cash_usd:0,positions_usd:{'XLP.US':12492.5},fills:[{symbol:'XLP.US',side:'buy',reference_close:89.91,
        simulated_price:89.954955,quantity:138.9445,commission_usd:1.2499,slippage_usd:6.2463}]},
    receipt:null,gap:null}:undefined);
  await settle();const panel=app.controls().find(e=>e.tagName==='DETAILS'&&e.children[0].textContent==='本地模拟组合');
  panel.open=true;await panel.events.toggle();
  assert.match(panel.textContent,/未复权收盘价/);assert.match(panel.textContent,/89\.91.*89\.954955/);
  assert.match(panel.textContent,/1\.2499 \/ 6\.2463/);
  const price=app.controls().find(n=>n.href?.endsWith('/v1/research/price-quality?through=2026-12-11&revision=42'));
  assert.ok(price);assert.equal('route' in price.dataset,false);
  assert.ok(app.controls().some(n=>n.href?.endsWith('/market?revision=13801')));
});

test('the history page only requests a daily rating when the user clicks',async()=>{
  const pending={...job(),scope:'market',symbol:'US_MARKET',status:'waiting_manual',message:'等待当前 Codex 接管'};
  let requested=false;
  const app=harness('/history',(url,opts)=>{
    if(url==='/v1/ratings?daily=true'){
      assert.equal(opts.method,'POST');requested=true;return pending;
    }
    if(url==='/v1/research/rating-schedule')return {trading_day:true,worker_online:true,windows:[],
      next_run_at:'2026-12-11T21:15:00Z',day_research:requested?pending:null};
    if(url.startsWith('/v1/research/rating-history?'))return {start:'2026-12-05',end:'2026-12-11',models:[],series:[]};
    if(url.startsWith('/v1/analysis-jobs?'))return {worker_online:true,jobs:requested?[pending]:[]};
  });
  await settle();assert.equal(requested,false);
  const trigger=app.controls().find(e=>e.tagName==='BUTTON'&&e.textContent==='更新今日研判');
  assert.ok(trigger);await trigger.onclick();await settle();
  assert.match(app.view(),/今日研判 · 等待 Codex 接管/);
  assert.equal(app.calls.filter(c=>c.url==='/v1/ratings?daily=true'&&c.method==='POST').length,1);
});

test('three workspaces keep old dates, editions, source pages and maintenance reachable',()=>{
  for(const [url,area] of [['/market?revision=42','market'],['/crypto?revision=42','market'],['/stocks/KO.US','market'],
    ['/history?symbol=KO.US&date=2026-12-09&revision=42','market'],['/calendar?view=sources','evidence'],
    ['/history?mode=events&event=abc&revision=42','evidence'],['/review?edition=42','validation'],
    ['/history?mode=probabilities','validation'],['/history?mode=replay','validation'],['/history?mode=storage',null]]){
    const r=R.resolve(url),original=new URL(url,'http://localhost');assert.equal(R.navigation(r).workspace,area);
    assert.equal(r.path.split('?')[0],original.pathname);assert.deepEqual(Object.fromEntries(r.query),Object.fromEntries(original.searchParams));
  }
});

test('matrix filters retain the original revision and historical views fetch no live quote',async()=>{
  const m=card('US_MARKET','market'),theme=card('IBIT.US','sector'),stock=card('KO.US'),b=edition([stock,theme,m]);
  b.evidence.crypto_market={assets:[{proxy:'IBIT.US'}]};b.evidence.analysis={handoff_id:'a'.repeat(32)};
  const app=harness('/market?revision=42',url=>url==='/v1/ratings?revision=42'?b:undefined);await settle();
  const choose=app.controls().find(el=>el.tagName==='SELECT'&&el.parentElement.textContent.includes('加密板块'));
  choose.value='crypto';choose.onchange();await settle();
  assert.equal(app.context.location.search,'?revision=42&scope=crypto');
  assert.ok(app.controls().some(a=>a.href==='http://localhost/stocks/IBIT.US?revision=42'));
  assert.ok(!app.controls().some(a=>a.href==='http://localhost/stocks/KO.US?revision=42'));
  assert.ok(app.controls().some(a=>a.href?.endsWith('a'.repeat(32)+'?compact=true')));
  assert.ok(app.calls.every(c=>c.method==='GET'&&!c.url.includes('/quotes?')&&!c.url.includes('turning-points')));
});

test('release details link the exact adopted fact to its original history revision',async()=>{
  const data=releaseCalendar('57.4'),event=data.days[0].events[0];
  event.timestamp='2026-11-30T14:45:00Z';
  event.analysis.first_actual={value:57.4,seen_at:'2026-11-30T14:46:30Z',historical_import:false};
  event.analysis.adoptions=[{actual:57.4,revision_id:91,history_date:'2026-11-30',published_at:'2026-11-30T14:55:00Z'}];
  const app=harness('/calendar',url=>url.startsWith('/v1/calendar?')?data:undefined);await settle();
  assert.match(app.view(),/公布后 90 秒取得/);
  assert.ok(app.controls().some(a=>a.href?.endsWith('/history?symbol=US_MARKET&date=2026-11-30&end=2026-11-30&revision=91')));
});

test('daily close audit is read only, lazy, and distinguishes corporate actions and missing comparisons',async()=>{
  const row={pairs:{'2026-12-01':[93.98,93.98]},vintage:'insufficient_overlap',changed_days:[],missing:[],duplicates:1,
    source_gaps:[],blocked_edges:[],blocked_days:[],rejected:{},findings:[{day:'2026-12-01',kind:'dividend',result:'confirmed'}]};
  const endpoint='/v1/research/price-quality';
  const app=harness('/history?mode=validation',url=>url===endpoint?{revision:23,report:{
    through:'2026-12-01',status:'clean',sessions:['2026-12-01'],checks:{'KO.US':row}}}:undefined);
  await settle();
  assert.equal(app.calls.some(c=>c.url===endpoint),false);
  const panel=app.controls().find(n=>n.tagName==='DETAILS'&&n.children[0]?.textContent==='日线复权核验');
  panel.open=true;await panel.events.toggle();await panel.events.toggle();
  assert.match(app.view(),/已配对 1 \/ 1/);assert.match(app.view(),/除息 · 相符/);
  assert.match(app.view(),/待积累对照/);assert.match(app.view(),/重复已合并 1/);
  assert.doesNotMatch(app.view(),/longbridge|longport|futu/i);
  assert.deepEqual(app.calls.filter(c=>c.url===endpoint).map(c=>c.method),['GET']);
});

function macroFactors(){return {schema_version:'macro-factors/1.0',as_of:'2026-12-05T01:00:00Z',checked_at:'2026-12-05T01:01:00Z',stale:false,
  outlook:'订单领先改善，就业与成本存在分歧，未来20日等待发布确认',dimensions:{growth:{name:'增长领先信号',score:.2,factor_ids:['mf.orders']}},
  factors:[{id:'mf.orders',name:'订单前瞻',role:'leading',value:.2,unit:'规则尺度',observed_at:'2026-12-04T15:00:00Z',detail:'订单合组',source_ids:['42']}],
  scenarios:[{name:'改善',condition:'核心通胀低于已保存预期',judgment:'环境改善',falsifier:'贴现率压力增加'}],
  upcoming:[{name:'FOMC记者会',release_at:'2026-12-09T19:30:00Z',status:'scheduled'}],
  release_quality:[{name:'非农',period:'2026-11',actual:-6,first_actual:-6,unit:'人',multiplier:'1000',pre_release_forecast:90,revision_delta:0,forecast_fact_id:8}],
  protocol:{score_meaning:'环境倾向，非上涨概率',minimum_coverage:'4/5且含增长通胀'},gaps:[]};}

test('forward macro research remains visible before the first AI edition and never submits work',async()=>{
  const factor=macroFactors(),original=JSON.stringify(factor);
  const app=harness('/market',url=>url==='/v1/ratings'?{status:404,detail:'未生成'}:url==='/v1/research/macro-factors'?factor:undefined);
  await settle();
  assert.match(app.view(),/多因子宏观前瞻/);assert.match(app.view(),/订单领先改善/);
  assert.match(app.view(),/未来20日/);assert.match(app.view(),/人 ×1000/);
  assert.match(app.view(),/尚未生成/);assert.equal(JSON.stringify(factor),original);
  assert.equal(app.calls.every(call=>call.method==='GET'),true);
});

test('stale macro research is marked and institutions remain source-linked opinions',async()=>{
  const factor={...macroFactors(),stale:true};
  const source={id:'research.institution',publisher:'机构样本',kind:'institutional_view',published_period:'2026-12',title:'年度观点',
    url:'https://example.com/outlook',factor_views:{inflation:'能源通胀缓和但服务黏性仍在'},application:'核验下一次通胀',horizon:'2027年度',status:'current_view'};
  const research={institution_count:1,imported_at:'2026-12-05T01:00:00Z',scope:'公开观点样本',sources:[source],
    interpretation:'不按机构数量投票',maintenance:'到期归入历史'};
  const app=harness('/calendar?view=sources',url=>url==='/v1/research/macro-factors'?factor:url==='/v1/research/factor-research'?research:undefined);
  await settle();assert.match(app.view(),/超过三分钟/);assert.match(app.view(),/机构如何看待因子/);
  assert.match(app.view(),/能源通胀缓和但服务黏性仍在/);assert.match(app.view(),/2027年度/);
  assert.equal(app.controls().some(item=>item.tagName==='A'&&item.href==='https://example.com/outlook'),true);
  assert.equal(app.calls.every(call=>call.method==='GET'),true);
});

test('rating research citations resolve only supplied source IDs',async()=>{
  const research={sources:[{id:'research.paper',publisher:'论文作者',title:'原始论文',url:'https://example.com/paper',published_period:'2020-01',horizon:'历史研究'}]};
  const app=harness('/market',url=>url==='/v1/ratings'?{...edition([{...card('US_MARKET','market'),research_evidence_ids:['research.paper']}]),evidence:{factor_research:research}}:undefined);
  await settle();assert.match(app.view(),/本次引用的机构与论文/);assert.match(app.view(),/论文作者/);
  assert.equal(app.controls().some(item=>item.tagName==='A'&&item.href==='https://example.com/paper'),true);
});

test('canonical links retain the symbol and only the relevant page state',()=>{
  assert.equal(R.stockPath('us.nvda'),'/stocks/NVDA.US');
  assert.equal(R.stockPath('BRK.B'),'/stocks/BRK.B.US');
  assert.equal(R.resolve('/signals?symbol=US.WMT').path,'/stocks/WMT.US');
  assert.equal(R.resolve('/context').path,'/market');
  assert.equal(R.resolve('/stocks/US.NVDA').path,'/stocks/NVDA.US');
  const route=R.resolve('/calendar?weeks=1&category=inflation&high=1&unrelated=x');
  assert.equal(R.resolve(R.withQuery(route,{start:'2026-12-07'})).query.get('category'),'inflation');
  assert.equal(route.query.has('unrelated'),false);
  assert.throws(()=>R.stockPath('<script>'));
  assert.throws(()=>R.resolve('/v1/ratings'));
  assert.equal(R.resolve('/history?mode=annual&year=2025').path,'/history?mode=annual&year=2025');
  assert.equal(R.resolve('/history?mode=storage').path,'/history?mode=storage');
});

test('native new-tab, external and download link behavior is retained',()=>{
  const link={href:'http://localhost/stocks/NVDA.US',target:'',hasAttribute:()=>false};
  assert.equal(R.intercept({button:0},link,'http://localhost'),true);
  for(const flag of ['ctrlKey','metaKey','shiftKey','altKey','defaultPrevented'])assert.equal(R.intercept({button:0,[flag]:true},link,'http://localhost'),false);
  assert.equal(R.intercept({button:1},link,'http://localhost'),false);
  assert.equal(R.intercept({button:0},{...link,target:'_blank'},'http://localhost'),false);
  assert.equal(R.intercept({button:0},{...link,hasAttribute:()=>true},'http://localhost'),false);
  assert.equal(R.intercept({button:0},{...link,href:'https://example.com/'},'http://localhost'),false);
});

// A small DOM adapter runs the shipped scripts and events without a browser or network.
class Element {
  constructor(tag){this.tagName=tag.toUpperCase();this.children=[];this.attributes={};this.dataset={};this.events={};this.className='';this._text='';this.value='';this.style={setProperty(){}};this.classList={add:name=>{this.className+=' '+name;}};}
  set textContent(value){this._text=String(value??'');this.children=[];}
  get textContent(){return this._text+this.children.map(child=>child.textContent).join('');}
  append(...children){for(const child of children){child.parentElement=this;this.children.push(child);}}
  replaceChildren(...children){this._text='';this.children=[];this.append(...children);}
  setAttribute(key,value){this.attributes[key]=String(value);}
  getAttribute(key){return this.attributes[key];}
  hasAttribute(key){return key in this.attributes;}
  removeAttribute(key){delete this.attributes[key];}
  addEventListener(name,callback){this.events[name]=callback;}
  focus(){this.focused=true;}
  setCustomValidity(message){this.validityMessage=message;}
  reportValidity(){return !this.validityMessage;}
  get href(){return this._href;}
  set href(value){this._href=new URL(value,'http://localhost').href;}
  get pathname(){return new URL(this.href).pathname;}
  get search(){return new URL(this.href).search;}
  closest(){return this.tagName==='A'&&'route' in this.dataset?this:this.parentElement?.closest()||null;}
  createTHead(){const item=new Element('thead');this.append(item);return item;}
  createTBody(){const item=new Element('tbody');this.append(item);return item;}
  insertRow(){const item=new Element('tr');this.append(item);return item;}
  insertCell(){const item=new Element('td');this.append(item);return item;}
}
const descendants=element=>[element,...element.children.flatMap(descendants)];

test('short trend shows independent price and relative alerts, original receipt and four phases alongside the grade',async()=>{
  const stamp='2026-12-10T14:05:01Z',rule='行业与至少六成同业反向',warning={state:'tracking',direction:'up',falsifier:rule,expires_at:'2026-12-16T21:00:00Z'};
  const call={trend:'up',relative_trend:'range',state:'none',absolute_warning:warning,benchmark:'SOXX.US',factors:{},peer_total:4,
    reasons:['盘前窗口成交确认'],phase_history:['regular','post','overnight','pre'].map(phase=>({phase,end:stamp,absolute_pct:1,sector_pct:.5,market_pct:.2,relative_pp:.5}))};
  const data={supported:true,symbol:'NVDA.US',checked_at:stamp,group:{basis:'登记行业样本'},first_alert:{revision:123,published_at:stamp,phase:'post',call},
    latest:{revision:124,end:stamp,phase:'pre',published_at:stamp,scenario:'rebound',reference_day:'2026-12-09',macro:{outlook:'通胀与就业出现分歧'},call}};
  const extension=url=>url==='/v1/research/turning-points/NVDA.US'?data:undefined;
  const app=harness('/stocks/NVDA.US',extension);await settle();
  assert.match(app.view(),/短期反弹观察/);assert.match(app.view(),/最近四个交易时段/);
  assert.match(app.view(),/价格拐点 · 向上跟踪中/);assert.match(app.view(),/相对强弱拐点 · 未触发/);
  assert.match(app.view(),/通胀与就业出现分歧/);assert.match(app.view(),/行业与至少六成同业反向/);
  const evidence=app.controls().find(el=>el.tagName==='A'&&el.pathname==='/v1/research/turning-points/windows/123');
  assert.ok(evidence);assert.equal(evidence.dataset.route,undefined);
  const fixed=harness('/stocks/NVDA.US?revision=42',extension);await settle();
  assert.equal(fixed.calls.some(c=>c.url.includes('turning-points')),false);
  assert.equal(app.calls.some(c=>c.method!=='GET'),false);
});

test('a sector with no 20-day publication still has its independent short trend',async()=>{
  const stamp='2026-12-10T14:05:01Z';
  const app=harness('/stocks/SOXX.US',url=>url==='/v1/research/turning-points/SOXX.US'?{
    supported:true,symbol:'SOXX.US',checked_at:stamp,group:{basis:'行业样本'},latest:{revision:44,scenario:'range',phase:'post',published_at:stamp,end:stamp,
      call:{trend:'range',relative_trend:'mixed',benchmark:'SPY.US',factors:{},peer_total:5}}}:undefined);
  await settle();assert.match(app.view(),/尚无已发布评级/);assert.match(app.view(),/短期震荡/);assert.match(app.view(),/相对 SPY.US 方向分歧/);
});

const settle=async()=>{for(let i=0;i<12;i++)await new Promise(setImmediate);};
const deferred=()=>{let resolve;const promise=new Promise(done=>{resolve=done;});return {promise,resolve};};
function card(id,scope='stock'){return {id,name:id,scope,grade:3,previous:2,macro_alignment:'mixed',reasons:['经济依据','价格依据'],falsifier:'观测条件变化'};}
function edition(cards){return {cards,slot:'query',published_at:'2026-12-02T14:00:00Z',source_session:'2026-12-01',model_version:'us-ratings/2.1',
  revision_id:42,first_seen_at:'2026-12-02T14:00:01Z',history_date:'2026-12-02',evidence:{macro_assessment:null,prices:{},price_source:'样本日线'}};}

function cryptoSample(){return {basis:'现货按 UTC 自然日，ETF 按 20 个美股交易日相对 SPY',source:'公开现货行情',poll_seconds:300,gaps:['未接入净申赎'],assets:[
  {symbol:'BTC-USD',name:'比特币',proxy:'IBIT.US',proxy_name:'比特币现货信托',url:'https://example.com/ibit',stale:false,issues:[],
   quote:{price:50000,as_of:'2026-12-02T14:00:00Z'},history:{through:'2026-12-01',return_20cd:-20,return_63cd:-40,stale:false}},
  {symbol:'ETH-USD',name:'以太坊',proxy:'ETHA.US',proxy_name:'以太坊现货信托',url:'https://example.com/etha',stale:true,issues:['来源暂缺'],
   quote:{price:1500,as_of:'2026-12-01T14:00:00Z'},history:null}]};}

test('crypto uses stored spot dates, exact rating links and a separate trade-day evaluation',async()=>{
  const sample=cryptoSample(),book=edition([card('IBIT.US','sector'),card('ETHA.US','sector')]);book.evidence.crypto_market=sample;
  const app=harness('/crypto',url=>url==='/v1/research/crypto'?sample:url==='/v1/ratings'?book:undefined);await settle();
  assert.match(app.view(),/比特币/);assert.match(app.view(),/50,000 美元/);assert.match(app.view(),/UTC 自然日/);
  assert.match(app.view(),/20 个美股交易日相对 SPY/);assert.match(app.view(),/来源暂缺/);
  assert.equal(app.controls().filter(n=>n.tagName==='A'&&n.textContent==='查看本次依据与历史 →').map(n=>n.search).every(s=>s==='?revision=42'),true);
  assert.equal(app.calls.every(c=>c.method==='GET'),true);
  assert.equal(app.calls.some(c=>c.url.startsWith('/v1/research/quotes?')),true);
  assert.equal(R.resolve('/crypto?revision=42').path,'/crypto?revision=42');
});

test('historical crypto retains its frozen observations and never presents live quotes as evidence',async()=>{
  const frozen=cryptoSample(),live=cryptoSample(),book=edition([card('IBIT.US','sector')]);
  live.assets[0].quote.price=99999;book.evidence.crypto_market=frozen;
  const app=harness('/crypto?revision=42',url=>url==='/v1/research/crypto'?live:url==='/v1/ratings?revision=42'?book:undefined);await settle();
  assert.match(app.view(),/50,000 美元/);assert.doesNotMatch(app.view(),/99,999/);
  assert.equal(app.calls.some(c=>c.url.startsWith('/v1/research/quotes?')),false);
  const old=harness('/crypto?revision=41',url=>url==='/v1/research/crypto'?live:undefined);await settle();
  assert.match(old.view(),/该历史版本未包含加密资产/);
});

test('crypto themes do not increase the standard industry count',async()=>{
  const book=edition([card('US_MARKET','market'),card('XLK.US','sector'),card('IBIT.US','sector'),card('ETHA.US','sector')]);book.evidence.crypto_market=cryptoSample();
  const app=harness('/market',url=>url==='/v1/ratings'?book:undefined);await settle();
  assert.match(app.view(),/1 个行业 ETF/);assert.match(app.view(),/查看加密资产与 2 个主题 ETF/);
  const link=app.controls().find(n=>n.tagName==='A'&&n.pathname==='/crypto');assert.equal(link.search,'?revision=42');
});

test('daily matrix groups crypto, keeps unrecorded dates blank, and opens the actual evidence',async()=>{
  const row={symbol:'IBIT.US',name:'比特币板块',scope:'sector',category:'crypto',recorded_days:1,rated_days:1,
    points:[{date:'2026-12-01',status:'missing',trading_day:true},{date:'2026-12-02',status:'rated',trading_day:true,grade:2,revision_id:42,model_version:'sample'}]};
  const data={start:'2026-12-01',end:'2026-12-02',models:['sample'],series:[row]};
  const app=harness('/history?scope=crypto',url=>url.startsWith('/v1/research/rating-history?')?data:undefined);await settle();
  assert.match(app.view(),/每日评级矩阵/);assert.match(app.view(),/加密板块/);assert.match(app.view(),/比特币板块/);
  assert.equal(app.controls().filter(n=>n.className==='history-cell').length,1);
  assert.equal(app.controls().filter(n=>n.className==='history-missing').length,1);
  const group=app.controls().find(n=>n.className==='history-group');
  assert.equal(group.children[0].hasAttribute('colspan'),false);
  assert.equal(group.children[1].getAttribute('colspan'),'2');
  assert.ok(app.controls().find(n=>n.tagName==='OPTION'&&n.value==='crypto'));
  app.controls().find(n=>n.className==='history-cell').onclick();await settle();
  assert.equal(new URLSearchParams(app.context.location.search).get('symbol'),'IBIT.US');
  assert.equal(new URLSearchParams(app.context.location.search).get('date'),'2026-12-02');
  assert.equal(app.calls.every(c=>c.method==='GET'),true);
});

test('a manually completed market job refreshes the crypto page to the exact result',async()=>{
  let finished=false,submitted=false;
  const data=cryptoSample();
  const state=()=>({...job(finished?'succeeded':'queued'),scope:'market',symbol:null,result_revision:finished?99:null});
  const app=harness('/crypto',(url,options)=>{
    if(url==='/v1/research/crypto')return data;
    if(url==='/v1/ratings'&&options.method==='POST'){submitted=true;return state();}
    if(url.startsWith('/v1/analysis-jobs?'))return {worker_online:true,jobs:submitted?[state()]:[]};
  });await settle();
  app.controls().find(n=>n.tagName==='BUTTON'&&n.textContent==='更新市场与加密研判').onclick();await settle();
  finished=true;await app.context.ResearchJobs.refresh();await settle();
  assert.equal(app.context.location.pathname,'/crypto');assert.equal(app.context.location.search,'?revision=99');
  assert.equal(app.calls.filter(c=>c.method==='POST').length,1);
});
function job(status='queued'){return {id:'a'.repeat(32),symbol:'NVDA.US',scope:'stock',status,stage:status==='succeeded'?'done':status==='failed'?'failed':'queued',progress:status==='succeeded'?100:0,
  attempt:1,max_attempts:3,created_at:'2026-12-02T14:00:00Z',updated_at:'2026-12-02T14:01:00Z',result_revision:status==='succeeded'?42:null,message:'任务阶段',error_message:status==='failed'?'测试来源暂不可用':null};}
function harness(initial='/market',override){
  const ids={};
  for(const id of ['view','app-notice','page-title','breadcrumb','page-description','main-nav','section-nav','global-search','ticker','toggle-jobs','job-panel','job-worker','job-list'])ids[id]=new Element('div');
  ids['job-panel'].hidden=true;
  for(const [section,path] of [['market','/market'],['evidence','/calendar'],['validation','/history?mode=validation']]){
    const anchor=new Element('a');anchor.href=path;anchor.dataset.route='';anchor.dataset.section=section;ids['main-nav'].append(anchor);
  }
  const document={title:'',events:{},createElement:tag=>new Element(tag),createElementNS:(ns,tag)=>new Element(tag),createTextNode:text=>{const item=new Element('text');item.textContent=text;return item;},getElementById:id=>ids[id],
    addEventListener(name,callback){this.events[name]=callback;},removeEventListener(name,callback){if(this.events[name]===callback)delete this.events[name];},
    querySelectorAll(selector){return selector==='#main-nav a'?ids['main-nav'].children:Object.values(ids).flatMap(descendants).filter(item=>(selector==='[data-job-target]'?'jobTarget':'job') in item.dataset);}};
  let location=new URL(initial,'http://localhost'),index=0;
  const stack=[{path:location.href,state:{}}],events={},calls=[],timers=new Map();
  let nextTimer=0;
  const all=edition([card('US_MARKET','market'),card('XLK.US','sector'),card('NVDA.US'),card('WMT.US'),card('KO.US')]);
  const following=['NVDA.US','WMT.US','KO.US'].map(symbol=>({symbol,name:symbol}));
  const cal={start:'2026-11-30',end:'2026-12-13',as_of:'2026-12-02T14:00:00Z',days:[],count:0,issues:[],categories:{inflation:'通胀',employment:'就业'}};
  function fixture(url){
    if(url.startsWith('/v1/research/quotes?'))return {max_age_seconds:180,quotes:new URL(url,'http://localhost').searchParams.getAll('symbols')
      .map(symbol=>({symbol,last_price:101,prev_close:100,change_pct:1,as_of:'2026-12-02T14:00:00Z',session:'regular'}))};
    if(url.startsWith('/v1/research/rating-replays'))return null;
    if(url==='/v1/research/minute-coverage')return {phase:'awaiting_launch',starts_at:'2026-12-07T02:00:00Z',next_check_at:'2026-12-07T02:15:00Z',stale:false,report:null};
    if(url==='/v1/research/rating-schedule')return {worker_online:true,targets:'市场、板块和关注股',windows:[{slot:'pre',status:'succeeded'}],next_run_at:'2026-12-02T21:15:00Z'};
    if(url.startsWith('/v1/analysis-jobs?'))return {worker_online:true,jobs:[]};
    if(url.startsWith('/v1/research/rating-history')){
      const prefix='/v1/research/rating-history',parsed=new URL(url,'http://localhost');
      if(parsed.pathname.includes('/revisions/'))return edition([card(parsed.pathname.split('/').at(-1))]);
      if(parsed.pathname!==prefix){
        const parts=parsed.pathname.split('/'),symbol=parts.at(-2),day=parts.at(-1);
        return {symbol,date:day,records:[{revision_id:day==='2026-12-01'?41:42,date:day,published_at:day+'T14:00:00Z',first_seen_at:day+'T14:01:00Z',available_at:day+'T14:01:00Z',source_session:'2026-11-30',slot:'query',model_version:'us-ratings/2.1',card:card(symbol)}]};
      }
      const symbols=parsed.searchParams.has('symbol')?[parsed.searchParams.get('symbol')]:['US_MARKET','XLK.US','NVDA.US'];
      return {start:'2026-11-30',end:'2026-12-02',models:['us-ratings/2.1'],source_revisions:2,pending_revisions:0,index_issues:0,
        series:symbols.map(symbol=>({symbol,name:symbol,scope:symbol==='US_MARKET'?'market':symbol==='XLK.US'?'sector':'stock',recorded_days:2,rated_days:2,
          points:[{date:'2026-11-30',trading_day:true,status:'missing'},...[1,2].map((value,index)=>({date:'2026-12-0'+value,status:'rated',grade:3+index,model_version:'us-ratings/2.1',revision_id:41+index,model_changed:false}))]}))};
    }
    if(new URL(url,'http://localhost').pathname==='/v1/ratings')return all;
    if(url==='/v1/research/watchlist')return following;
    if(url.startsWith('/v1/calendar?'))return cal;
    if(url==='/v1/ratings/scorecard')return {evaluated:0,pending:15,missing:0,groups:[]};
    if(url==='/v1/ratings/daily-review')return {data_through:'2026-12-01',entry_basis:'样本基准',sessions:5,days:[],editions:[1,2].map(revision_id=>({revision_id,published_at:'2026-12-0'+revision_id+'T14:00:00Z',slot:'query',model_version:'sample',same_key_revisions:1,cards:[]}))};
    const found=all.cards.find(item=>new URL(url,'http://localhost').pathname==='/v1/ratings/'+item.id);
    return found?edition([found]):{status:404,detail:'尚无保存的评级'};
  }
  const context={document,Node:Element,URL,URLSearchParams,AbortController,console,scrollY:0,
    setTimeout:(callback,delay)=>{const id=++nextTimer;timers.set(id,{callback,delay});return id;},clearTimeout:id=>timers.delete(id),
    Option:function(text,value){const item=new Element('option');item.textContent=text;item.value=value;return item;},
    addEventListener:(name,callback)=>{events[name]=callback;},scrollTo:({top})=>{context.scrollY=top;},
    fetch:async(url,options={})=>{calls.push({url,method:options.method||'GET',signal:options.signal});
      const value=await (override?.(url,options)??fixture(url));const status=typeof value?.status==='number'?value.status:200;return {ok:status<400,status,json:async()=>value};},
    history:{replaceState(state,unused,url){location=new URL(url,location);stack[index]={path:location.href,state};},
      pushState(state,unused,url){location=new URL(url,location);stack.splice(++index);stack.push({path:location.href,state});},
      back(){if(index){location=new URL(stack[--index].path);events.popstate({state:stack[index].state});}},
      forward(){if(index+1<stack.length){location=new URL(stack[++index].path);events.popstate({state:stack[index].state});}}}}
  ;Object.defineProperty(context,'location',{get:()=>location});context.window=context;
  vm.createContext(context);
  for(const file of ['ui.js','router.js','jobs.js','research-runs.js','agriculture.js','briefings.js','macro-assessment.js','research-evidence.js','public-research.js','archive-views.js','sector-discovery.js','rating-history.js','live-quotes.js','turning-views.js','rating-views.js','crypto.js','calendar.js','review.js','app.js'])vm.runInContext(fs.readFileSync(path.join(__dirname,'../market_signal/static',file),'utf8'),context,{filename:file});
  function click(target){const anchor=typeof target==='string'?new Element('a'):target;if(typeof target==='string'){anchor.href=target;anchor.dataset.route='';}document.events.click({target:anchor,button:0,preventDefault(){this.defaultPrevented=true;}});}
  return {context,ids,calls,timers,click,document,view:()=>ids.view.textContent,controls:()=>descendants(ids.view)};
}

test('scheduled preview renders native rating tables and color labels without sending',async()=>{
  const native={tag:'table',columns:[{name:'symbol',display_name:'研究标的'},{name:'grade',display_name:'前 → 现'},
    {name:'move',display_name:'变化'}],rows:[
      {symbol:'XLE · 能源',grade:'4 → 2',move:[{text:'↓ 降2档',color:'red'}]},
      {symbol:'AAPL · 苹果',grade:'3 → 3',move:'沿用'}]};
  const app=harness('/history?mode=briefings',url=>{
    if(url==='/v1/research/briefings')return {enabled:true,webhook:'ready',topics:{},upcoming:[],
      jobs:[{revision:22,label:'盘中追踪',created_at:'2026-12-11T16:30:00Z'}]};
    if(url==='/v1/research/briefings/22')return {revision:22,report:{snapshot:{reports:[]},analysis:{views:[]}},
      preview:{expired:true,payload:{card:{header:{title:{content:'盘中追踪'}},elements:[native]}}}};
    if(url==='/v1/research/sector-news')return {headlines:{},history:Object.fromEntries([1,7,30].map(k=>[k,{topics:{},editions:0}]))};
  });
  await settle();
  for(const x of [/XLE · 能源/,/4 → 2/,/↓ 降2档/,/AAPL · 苹果/,/沿用/])assert.match(app.view(),x);
  assert.ok(app.controls().some(e=>e.className==='brief-grade'&&e.dataset.color==='red'));
  assert.ok(app.calls.every(x=>x.method==='GET'));
});

test('scheduled preview plots the frozen step series with no additional request',async()=>{
  const native={tag:'chart',chart_spec:{xField:'发布',yField:'档位',seriesField:'标的',data:{values:[
    {'发布':'昨天','档位':3,'标的':'房地产'},{'发布':'今天','档位':4,'标的':'房地产'},
    {'发布':'昨天','档位':4,'标的':'苹果'},{'发布':'今天','档位':3,'标的':'苹果'}]}}};
  const app=harness('/history?mode=briefings',url=>{
    if(url==='/v1/research/briefings')return {enabled:true,webhook:'ready',topics:{},upcoming:[],
      jobs:[{revision:22,label:'盘中追踪',created_at:'2026-12-11T16:30:00Z'}]};
    if(url==='/v1/research/briefings/22')return {revision:22,report:{snapshot:{reports:[]},analysis:{views:[]}},
      preview:{expired:true,payload:{card:{header:{title:{content:'盘中追踪'}},elements:[native]}}}};
    if(url==='/v1/research/sector-news')return {headlines:{},history:Object.fromEntries([1,7,30].map(k=>[k,{topics:{},editions:0}]))};
  });
  let option;
  app.context.echarts={init:()=>({setOption(x){option=x;},resize(){},dispose(){}})};
  await settle();
  assert.equal(option.series.length,2);
  assert.equal(option.series[0].step,'end');
  assert.equal(option.series[0].data.join(','),'3,4');
  assert.equal(option.series[1].data.join(','),'4,3');
  assert.ok(app.calls.every(x=>x.method==='GET'));
});

test('briefing preview explains a duplicate slot without offering a second send',async()=>{
  const app=harness('/history?mode=briefings',url=>{
    if(url==='/v1/research/briefings')return {enabled:true,webhook:'ready',topics:{},upcoming:[],
      jobs:[{revision:22,label:'盘中补报',created_at:'2026-12-11T16:30:00Z'}]};
    if(url==='/v1/research/briefings/22')return {revision:22,report:{snapshot:{reports:[]},analysis:{views:[]}},
      preview:{expired:false,configuration:'ready',receipt:{status:'blocked',detail:'slot_already_sent',at:'2026-12-11T16:35:00Z'},
        payload:{card:{header:{title:{content:'盘中补报'}},elements:[]}}}};
    if(url==='/v1/research/sector-news')return {headlines:{},history:Object.fromEntries([1,7,30].map(k=>[k,{topics:{},editions:0}]))};
  });
  await settle();
  assert.match(app.view(),/同一场次已有简报送达/);
  assert.ok(app.controls().find(el=>el.textContent==='推送到飞书').disabled);
  assert.ok(app.calls.every(x=>x.method==='GET'));
});

test('briefings show the group poll and fallback without a send action',async()=>{
  const app=harness('/history?mode=briefings',url=>{
    if(url==='/v1/research/briefings')return {enabled:true,webhook:'ready',app_fallback:true,topics:{},upcoming:[],jobs:[],
      dave:{interval_seconds:10,state:'ok',checked_at:'2026-12-13T16:00:00Z',answered:2}};
    if(url==='/v1/research/sector-news')return {headlines:{},history:Object.fromEntries([1,7,30].map(k=>[k,{topics:{},editions:0}]))};
  });
  await settle();
  for(const x of [/Dave 群问答/,/轮询正常/,/应用补发已配置/,/每 10 秒检查一次/,/本轮已答 2 条/])assert.match(app.view(),x);
  assert.ok(app.calls.every(x=>x.method==='GET'));
});

test('agriculture dashboard separates crop proxies, missing sources and empty future results',async()=>{
  const markets=Object.fromEntries(['MOO','DBA','SOYB','CORN','WEAT'].map(k=>[k+'.US',{
    status:k==='WEAT'?'missing':'available',name:k,last:10,change_pct:-.5,basis:'quote'}]));
  const app=harness('/history?mode=briefings',url=>{
    if(url==='/v1/research/briefings')return {enabled:true,topics:{agriculture:'农业与极端气候'},upcoming:[],jobs:[]};
    if(url==='/v1/research/agriculture')return {markets,revision:12,price_day:'2026-12-11',session:'last_regular_close',
      funds_available:4,observed_at:'2026-12-11T23:00:00Z',states:{},releases:{},coverage:{outlook:'missing',crop:'season_ended'}};
    if(url==='/v1/research/agriculture/validation')return {dates:0};
    if(url==='/v1/research/sector-news')return {headlines:{},history:Object.fromEntries([1,7,30].map(k=>[k,{topics:{},editions:0}]))};
  });
  await settle();
  for(const x of [/农业与极端气候/,/行情覆盖 4\/5/,/不参与判断/,/生长季结束/,/暂时没有可以验证的收盘判断/])assert.match(app.view(),x);
  assert.ok(app.calls.every(x=>x.method==='GET'));
});

test('web research previews and submits the same version with the server-selected provider',async()=>{
  const requests=[],id='b'.repeat(32);
  const question={operation:'strength',symbol:'KO.US',horizon:20};
  const packet={question,model_version:'research/4.0.0',through:'2026-12-11',
    facts:{start:'2026-11-12',end:'2026-12-11',peer:'XLP.US',stock_pct:-2.81,stock_minus_spy_pp:4.03,stock_minus_peer_pp:-.86,peer_minus_spy_pp:4.89},
    revisions:{price:12},gaps:[],request_id:'a'.repeat(64),status:'awaiting_model'};
  const job={id,status:'queued',message:'等待执行器',created_at:'2026-12-11T21:10:00Z',
    task:{kind:'research-run',operation:'strength',provider:'deepseek'}};
  const app=harness('/history?mode=research',(url,opts)=>{
    if(url==='/v1/research/capabilities')return {model_version:packet.model_version,operations:{strength:'个股与行业归因'},peers:{'KO.US':'XLP.US'}};
    if(url==='/v1/research/validation/cohorts'||url==='/v1/research/price-rechecks')return {status:404};
    if(url.startsWith('/v1/research/runs'))return [];
    if(url==='/v1/analysis-jobs/'+id)return job;
    if(url==='/v1/research/analyze'){
      const body=JSON.parse(opts.body);requests.push(body);
      return {packet,provider:'deepseek',job:body.action==='run'?job:null};
    }
  });
  await settle();
  await app.controls().find(x=>x.textContent==='计算并核对证据').onclick();
  assert.deepEqual(requests,[{question}]);
  assert.match(app.view(),/提交模型研判 · DeepSeek/);
  await app.controls().find(x=>x.textContent==='提交模型研判 · DeepSeek').onclick();
  assert.deepEqual(requests[1],{action:'run',question,expected_id:packet.request_id});
  assert.equal(requests.length,2);
  assert.equal(app.context.location.search,'?mode=research&job='+id);
});

test('4.1 shows enrollment dates, inactive risk, neutral diagnostics and historical thresholds separately',async()=>{
  const label={targets:38,neutral:11,observed:0,paired_dates:0,paired_delta_pp:null};
  const app=harness('/history?mode=research',(url)=>{
    if(url==='/v1/research/capabilities')return {model_version:'research/4.0.0',operations:{strength:'归因'},peers:{'KO.US':'KO'}};
    if(url.startsWith('/v1/research/runs'))return [];
    if(url==='/v1/research/price-rechecks')return {status:404};
    if(url==='/v1/research/validation/cohorts')return {through:'2026-12-11',validation_revision:16911,
      cohorts:{model_version:'us-ratings/3.4.0',latest:label,official:label,other_editions:label,grade_changes:[]},
      shadow:{status:'monitoring',registration_revision:16728,plan:{keep:6},window:['2026-12-14','2027-06-07'],rows:[],
        opportunities:[{day:'2026-12-14',entry:'2026-12-15',due:'2027-01-14',status:'future'}],
        intervals:{'60':{status:'degenerate',full_blocks:1,interval:null}},counts:{future:1},dates:0,
        delivered_dates:0,deadline_dates:0,due_dates:0,different_dates:0,same_dates:0}};
    if(url==='/v1/research/validation/diagnostics?revision=16911')return {
      validation_revision:16911,through:'2026-12-11',official:[{source_revision:15631,compiled:2,checked:19,
        historical:[{symbol:'AAPL.US',condition:{symbol:'AAPL.US',benchmark:'SPY.US',sessions:5,operator:'lt',threshold:'-2'},
          window:{due:'2026-12-21'},status:'pending'}]}],
      macro:{pre_release:4,records:24,eligible_instants:3,nonzero_instants:1,source_revision:15631,within_15m:0,within_60m:2,rows:[]},
      risk:{rows:[],model:{observed:0},minimum:60,drawdown_threshold_pct:5},
      pairs:[{id:'test',comparison:'macro',changes:{to_neutral:2},verified:{},scopes:{},rows:[]}]};
  });
  await settle();
  for(const pattern of [/原登记不变/,/严格低于 -2 个百分点/,/转中性 2 项/,/无法估计/,/等待首份当日预测/,/2027-01-14/])assert.match(app.view(),pattern);
  assert.equal(app.calls.some(c=>c.method==='POST'),false);
});

test('current stock quotes refresh independently of the saved rating and retain source time on failure',async()=>{
  let value=123.456,failed=false;
  const saved=edition([card('NVDA.US')]);saved.evidence.prices={'NVDA.US':{close:90,return_1d:-2}};
  const original=JSON.stringify(saved),stamp=new Date().toISOString();
  const app=harness('/stocks/NVDA.US',url=>{
    if(url==='/v1/ratings/NVDA.US')return saved;
    if(url.startsWith('/v1/research/quotes?')){
      if(failed)throw Error('network failure');
      return {max_age_seconds:180,quotes:new URL(url,'http://localhost').searchParams.getAll('symbols')
        .map(symbol=>({symbol,last_price:value,prev_close:100,change_pct:0,session:'regular',as_of:stamp}))};
    }
  });await settle();
  const reads=()=>app.calls.filter(c=>c.url.startsWith('/v1/research/quotes?'));
  assert.equal(new URL(reads()[0].url,'http://localhost').searchParams.getAll('symbols').filter(s=>s==='NVDA.US').length,1);
  assert.match(app.view(),/123.456/);assert.match(app.view(),/0% · 较前收/);
  assert.match(app.view(),/研判所用收盘数据 · 2026-12-01/);
  const before=app.controls().filter(n=>n.className==='quote-time').map(n=>n.textContent);
  value=124;await app.controls().find(n=>n.tagName==='BUTTON'&&n.textContent==='刷新报价').onclick();
  assert.match(app.view(),/124.00/);assert.equal(reads().length,2);
  failed=true;await app.controls().find(n=>n.tagName==='BUTTON'&&n.textContent==='刷新报价').onclick();
  assert.match(app.view(),/124.00/);assert.match(app.view(),/报价更新失败/);
  assert.deepEqual(app.controls().filter(n=>n.className==='quote-time').map(n=>n.textContent),before);
  assert.equal(JSON.stringify(saved),original);assert.equal(app.calls.every(c=>c.method==='GET'),true);
});

test('quotes cover sector rows, sector detail, watchlist and a symbol without a saved rating',async()=>{
  for(const route of ['/market','/stocks/XLK.US','/stocks','/stocks/AAPL.US']){
    const app=harness(route);await settle();
    const codes=app.controls().filter(n=>n.dataset.quoteSymbol).map(n=>n.dataset.quoteSymbol);
    for(const symbol of route==='/market'?['SPY.US','XLK.US']:route.endsWith('XLK.US')?['XLK.US','NVDA.US','WMT.US','KO.US']:
        route.endsWith('AAPL.US')?['AAPL.US']:['NVDA.US','WMT.US','KO.US'])assert.ok(codes.includes(symbol),route+' '+symbol);
    assert.match(app.view(),/101.00/);assert.match(app.view(),/较早行情/);
    assert.equal(app.calls.every(c=>c.method==='GET'),true);
  }
});

test('quotes update on the timer and on return to the tab, and stop when navigating away',async()=>{
  const app=harness('/stocks/NVDA.US');await settle();
  const reads=()=>app.calls.filter(c=>c.url.startsWith('/v1/research/quotes?')).length;
  const next=()=>[...app.timers.values()].find(t=>t.delay===30000).callback;
  assert.equal(reads(),1);
  await next()();assert.equal(reads(),2);
  assert.equal([...app.timers.values()].filter(t=>t.delay===30000).length,1);
  app.document.hidden=true;
  await next()();assert.equal(reads(),2);
  app.document.hidden=false;app.document.events.visibilitychange();await settle();assert.equal(reads(),3);
  const quoteVisibility=app.document.events.visibilitychange;
  const pending=next();
  app.click('/calendar');await settle();
  await pending();assert.equal(reads(),3);
  assert.equal([...app.timers.values()].some(t=>t.delay===30000),false);
  assert.notEqual(app.document.events.visibilitychange,quoteVisibility);
});

function releaseCalendar(actual=null){
  return {start:'2026-11-30',end:'2026-12-13',as_of:'2026-12-01T15:00:00Z',count:1,issues:[],categories:{manufacturing:'制造业'},
    days:[{date:'2026-11-30',session:'full',closes_at:'2026-11-30T16:00:00-05:00',events:[{id:'pmi',title:'芝加哥 PMI',category:'manufacturing',importance:3,
      time_et:'2026-11-30T09:45:00-05:00',time_cn:'2026-11-30T22:45:00+08:00',period:'2026-11',unit:'指数',actual,estimate:'55.1',previous:'55.3',
      status:actual==null?'awaiting_value':'published',analysis:{tone:actual==null?'unknown':'mixed',label:actual==null?'等待实际值':'增长利好，利率扰动',
        comparison:actual==null?null:{basis:'来源预期',delta:2.3},explanation:'增长与贴现率共同传导',watch:'观察 SPY 和两年期收益率',
        basis_note:'公布前预期缺档，来源预期用于描述性对照',reaction:actual==null?null:{event_key:'e'.repeat(64),revision:77,series_count:2,
          windows:[{symbol:'SPY.US',minutes:15,status:'observed',return_pct:0}]}}}]}]};
}

test('published calendar rows expose conditional impact, missing forecast provenance and actual reaction windows',async()=>{
  const app=harness('/calendar?start=2026-11-30',url=>url.startsWith('/v1/calendar?')?releaseCalendar('57.4'):undefined);
  await settle();
  for(const text of ['增长利好，利率扰动','较来源预期 +2.3','接下来看','公布前预期缺档','SPY 发布后 15 分钟 · 0%','60 分钟 · 窗口待核验'])assert.ok(app.view().includes(text),text);
  assert.ok(app.controls().some(n=>n.tagName==='A'&&n.href.includes('revision=77')&&n.href.includes('mode=events')));
  assert.equal(app.calls.every(c=>c.method==='GET'),true);
});

test('calendar actuals update automatically while preserving an open explanation and the selected week',async()=>{
  let actual=null,fail=false;
  const app=harness('/calendar?start=2026-11-30',(url)=>url.startsWith('/v1/calendar?')?
    fail?{status:503,detail:'calendar unavailable'}:releaseCalendar(actual):undefined);
  await settle();assert.match(app.view(),/等待实际值/);
  const explanation=app.controls().find(n=>n.tagName==='DETAILS'&&n.children[0]?.textContent==='解读与应对');explanation.open=true;
  const next=()=>[...app.timers.values()].find(t=>t.delay===60000).callback;
  actual='57.4';await next()();await settle();
  assert.match(app.view(),/增长利好，利率扰动/);assert.match(app.view(),/57.4/);assert.equal(explanation.parentElement.children.find(n=>n.tagName==='DETAILS').open,true);
  assert.equal(app.context.location.search,'?start=2026-11-30');
  assert.equal([...app.timers.values()].filter(t=>t.delay===60000).length,1);
  fail=true;await next()();await settle();assert.match(app.view(),/更新暂缓/);assert.match(app.view(),/57.4/);
  const pending=next();app.click('/stocks');await settle();const reads=app.calls.filter(c=>c.url.startsWith('/v1/calendar?')).length;
  await pending();assert.equal(app.calls.filter(c=>c.url.startsWith('/v1/calendar?')).length,reads);
  assert.equal([...app.timers.values()].some(t=>t.callback===pending),false);
  assert.equal(app.calls.every(c=>c.method==='GET'),true);
});

test('large quote lists use bounded batches and keep a failed batch local',async()=>{
  const following=Array.from({length:45},(_,i)=>({symbol:'TEST'+i+'.US',name:'公司 '+i}));
  const app=harness('/stocks',url=>{
    if(url==='/v1/research/watchlist')return following;
    if(url.startsWith('/v1/research/quotes?')){
      const codes=new URL(url,'http://localhost').searchParams.getAll('symbols');
      if(codes.includes('TEST0.US'))return {status:503,detail:'本批行情暂缺'};
      return {quotes:codes.map(symbol=>({symbol,last_price:11,as_of:new Date().toISOString(),session:'regular'}))};
    }
  });await settle();
  const reads=app.calls.filter(c=>c.url.startsWith('/v1/research/quotes?'));
  assert.deepEqual(reads.map(c=>new URL(c.url,'http://localhost').searchParams.getAll('symbols').length),[40,5]);
  assert.match(app.view(),/报价更新失败/);
  assert.match(app.controls().find(n=>n.dataset.quoteSymbol==='TEST44.US').textContent,/11.00/);
  assert.equal(app.controls().filter(n=>n.dataset.quoteSymbol).length,45);
  assert.equal(app.calls.every(c=>c.method==='GET'),true);
});

test('public market observations are read on expansion with release period and retrieval status',async()=>{
  const sample={sources:{etf:{status:'reviewed',issue:'HTTP 403',refresh_overdue:true,checked_at:'2026-12-02T16:00:00Z',data:{title:'ETF 净发行',url:'https://www.ici.org',basis:'行业口径',
    rows:[{label:'债券 ETF',period:'2026-11-24',value:25,unit:'百万美元',components:{}}]}}},expected:1,checks:[]};
  const app=harness('/calendar?view=sources',url=>url==='/v1/research/public-market'?sample:undefined);
  await settle();
  assert.equal(app.calls.some(c=>c.url==='/v1/research/public-market'),false);
  const panel=app.controls().find(node=>node.tagName==='DETAILS'&&node.children[0]?.textContent==='公开宏观数据与机构配置');
  panel.open=true;await panel.events.toggle();
  assert.match(app.view(),/2026-11-24/);assert.match(app.view(),/已核验存档/);
  assert.match(app.view(),/后台核验已延期/);
  assert.match(app.view(),/HTTP 403/);assert.equal(app.calls.every(c=>c.method==='GET'),true);
});

test('macro comparison shows two vintages and labels bundled minute reactions and missing windows',async()=>{
  const iso='2026-11-10T13:30:00Z',obs=(value,id)=>({value,fact_id:id,unit:'%',multiplier:'1',seen_at:iso});
  const item={name:'核心 CPI 同比',release_at:iso,frozen_at:iso,question:'通胀条件',status:'已公布',views:[],catalog_revision:6,
    reconciliation:{verdict:'支持',frozen:obs(2.9,1),last_forecast:obs(3.2,2),actual:obs(3,3),frozen_difference:.1,last_difference:-.2,
      reaction:{title:'两项通胀数据',clock_at:iso,series_count:2,windows:[{symbol:'SPY.US',minutes:15,status:'observed',
        return_pct:0,confounded_by:['同刻发布的另一项资料'],revision:32}]}}};
  const app=harness('/calendar?view=sources',url=>url==='/v1/research/public-market'?{sources:{},expected:0,checks:[item]}:undefined);
  await settle();
  const panel=app.controls().find(n=>n.tagName==='DETAILS'&&n.children[0]?.textContent==='公开宏观数据与机构配置');
  panel.open=true;await panel.events.toggle();
  for(const value of ['公布前最后同源预期','公布值减去事先记录的预期 0.1','公布值减去同一来源的最后预期 -0.2','同时公布 2 项','同刻发布的另一项资料','窗口暂缺'])assert.ok(app.view().includes(value));
  assert.equal(app.calls.every(c=>c.method==='GET'),true);
});

test('company evidence expands once and keeps missing earnings and industry observations separate',async()=>{
  const path='/v1/research/company-review/NVDA.US',metric={estimate:2.8659,actual:null,difference:null,seen_at:'2026-11-25T14:00:00Z',revision:99};
  const r={revision:4,through:'2026-12-04',classification:null,proxy:null,price_revisions:{'SPY.US':45},returns:[{sessions:20,stock_market:5}],
    earnings:{issues:[],quarters:[{period:'Q4 2027',issuer:null,metrics:{revenue:{estimate:null},eps:metric},first_frozen_eps:null,prior_guidance:null}]}};
  const app=harness('/stocks/NVDA.US',url=>url===path?r:undefined);
  await settle();assert.equal(app.calls.some(c=>c.url===path),false);
  const panel=app.controls().find(n=>n.tagName==='DETAILS'&&n.children[0]?.textContent==='行业对照与财报验证');
  panel.open=true;await panel.events.toggle();await panel.events.toggle();
  for(const value of ['仅展示大盘对照','Q4 2027','2.8659','缺事前存档','GAAP 稀释每股收益'])assert.ok(app.view().includes(value));
  assert.equal(app.calls.filter(c=>c.url===path).length,1);assert.equal(app.calls.every(c=>c.method==='GET'),true);
});

test('cross-market security lookup preserves source time and exact filing directory revision',async()=>{
  const item={id:'a'.repeat(24),day:'2026-12-04',title:'发行人公告',url:'https://www1.hkexnews.hk/report.pdf'};
  const app=harness('/stocks/NVDA.US',url=>url==='/v1/research/public-security/00700.HK'?{symbol:'00700.HK',quotes:{},holders:null,
    filings:{publisher:'香港交易所披露易',revision:17,documents:[item]}}:url.startsWith('/v1/research/source-text/')?
    {title:item.title,url:item.url,status:'verified',method:'PDF',unit:'页',revision:21,sha256:'d'.repeat(64),hits:[{position:3,text:'现金流'}]}:undefined);
  await settle();
  const query=app.controls().find(n=>n.tagName==='INPUT'&&n.attributes['aria-label']==='证券代码或管理人 CIK');
  query.value='00700.HK';await query.parentElement.events.submit({preventDefault(){}});
  assert.match(app.view(),/香港交易所披露易/);
  const word=app.controls().find(n=>n.tagName==='INPUT'&&n.attributes['aria-label']==='原文关键词');
  word.value='现金流';await word.parentElement.events.submit({preventDefault(){}});
  assert.match(app.view(),/第 3 页/);
  assert.ok(app.calls.some(c=>c.url.includes('revision=17')&&c.url.includes('symbol=00700.HK')));
});

test('event research retains its URL and submits only explicit background work',async()=>{
  const report={generated_at:'2026-12-03T22:00:00Z',through:'2026-12-03',events:[],windows:[],quality:{release_versions:12,with_pre_release_forecast:0,news_pending:0,covered_price_symbols:3},release_surprises:[],gaps:[],interpretation:'条件关联'};
  const app=harness('/history?mode=events', (url,options)=>url==='/v1/research/events'?(options.method==='POST'?{...job(),task:{kind:'event-study'},scope:'market',symbol:'US_MARKET'}:report):undefined);
  await settle();assert.equal(app.context.location.search,'?mode=events');assert.match(app.view(),/发布版本/);
  assert.equal(app.calls.some(call=>call.method==='POST'),false);
  app.controls().find(item=>item.tagName==='BUTTON'&&item.textContent==='更新事件研究').onclick();await settle();
  assert.equal(app.calls.filter(call=>call.method==='POST').length,1);
  assert.match(app.ids['job-list'].textContent,/事件研究/);
});

test('probability calibration shows pending evidence without issuing a model request',async()=>{
  const data={calibration_status:'等待独立校准段到期',issued:2,matured:0,pending:2,missing:0,origin_dates:1,
    plan:{calibration_end:'2027-03-01',evaluation_end:'2027-06-01',model_version:'market-state/1.0'},scores:{raw:{samples:0,brier:null,log_loss:null}},reliability:[],limitations:['不是上涨概率']};
  const app=harness('/history?mode=probabilities',url=>url==='/v1/research/probabilities'?data:undefined);
  await settle();assert.match(app.view(),/等待独立校准段到期/);assert.match(app.view(),/可靠性曲线/);
  assert.equal(app.calls.some(call=>call.method!=='GET'),false);
});

test('minute event evidence reads saved windows and pins source revisions without research calls',async()=>{
  const key='a'.repeat(64),options=[];
  const event={key,title:'就业数据事件包',category:'macro',information:'new_fact',subjects:['US_MARKET'],fact_ids:[1],
    available_at:'2026-12-03T14:00:00Z',extracted_at:'2026-12-03T14:00:00Z',claims:[],exposures:[],uncertainties:[],falsifier:'核对后续修订',model:'bundle'};
  const row={event_key:key,symbol:'SPY.US',basis:'reported_release',clock_at:'2026-12-02T13:30:00Z',aligned_at:'2026-12-02T13:30:00Z',
    phase:'after',horizon_minutes:60,start_at:'2026-12-02T13:30:00Z',end_at:'2026-12-02T14:30:00Z',status:'observed',absolute_pct:.5,excess_pp:0,confounded_by:[],control_samples:6,difference_from_controls_pp:.2};
  const report={generated_at:'2026-12-03T22:00:00Z',through:'2026-12-03',events:[event],windows:[],quality:{},release_surprises:[],gaps:[],interpretation:'条件关联',
    minute_study:{model_version:'minute-event/1.0',as_of:'2026-12-03T22:00:00Z',quality:{observed_windows:1},windows:[row],groups:[],gaps:['部分窗口分钟不连续'],
      protocol:{cohort:'descriptive_development'},protocol_sha256:'f'.repeat(64),interpretation:'不是因果或可交易优势',coverage:[{symbol:'SPY.US',day:'2026-12-02',resource_revision:77,
        confirmed_bars:1000,source_rows:1000,first_open:'2026-12-02T08:20:00Z',last_open:'2026-12-03T00:59:00Z',sessions:['pre','regular','post'],source_limit_reached:true}]}};
  const app=harness('/history?mode=events&event='+key+'&revision=82',url=>url==='/v1/research/events?revision=82'?report:undefined);
  app.context.echarts={init:()=>({setOption:option=>options.push(option),resize(){},dispose(){}})};
  await settle();assert.match(app.view(),/分钟级市场反应/);assert.match(app.view(),/分钟不连续/);assert.match(app.view(),/按交易日合并事件/);
  assert.equal(options.length,1); // Missing daily outcomes do not produce an empty chart.
  assert.equal(options[0].series[0].data[3],.5);
  assert.equal(options[0].tooltip.valueFormatter(.1817822833),'+0.18%');
  assert.ok(app.controls().some(item=>item.tagName==='A'&&item.href.includes('/v1/research/minute-prices?')&&item.href.includes('revision=77')&&item.target==='_blank'));
  assert.equal(app.calls.some(call=>call.url==='/v1/research/events'),false);
  assert.equal(app.calls.some(call=>call.method!=='GET'),false);
});

test('registered experiment view preserves failures and never starts a run on read',async()=>{
  const data={plans:[{id:'news-test',hypothesis:'新闻增量实验',symbols:['US_MARKET'],start:'2026-12-04',end:'2027-03-01',model_version:'us-ratings/3.0',target:'20 日',exclusions:'缺失不补造',promotion_rule:'等待独立确认',registered_at:'2026-12-03T22:00:00Z',ai_model:'test',protocol:'paired-news/1.0'}],
    summaries:[{id:'news-test',status:'collecting',pairs:{'D-C':{dates:0,accuracy_difference:null,ci95:null}}}],
    runs:[{id:'news-test',generated_at:'2026-12-03T22:00:00Z',arms:[{arm:'C',status:'failed',training_dates:0,calls:[],elapsed_seconds:1}]}],limitations:[]};
  const app=harness('/history?mode=experiments',url=>url==='/v1/research/experiments'?data:undefined);
  await settle();assert.match(app.view(),/news-test/);assert.match(app.view(),/failed/);assert.match(app.view(),/前瞻积累中/);
  assert.equal(app.calls.some(call=>call.method!=='GET'),false);
});

test('paired cohort shows original admission window, valid dates and why targets were excluded',async()=>{
  const data={through:'2026-12-04',scoring_version:'paired-score/1.1',continuation_policy:{evaluation_sessions:120,version:'1.1'},
    plans:[{id:'public-test',symbols:['US_MARKET'],comparison:'public',evaluation_sessions:60,minimum_dates:60}],
    summaries:[{id:'public-test',status:'collecting',entry_dates:1,pairs:{'D-C':{dates:0,max_possible_dates:59,
      directional_dates:0,neutral_targets:1,incomplete_targets:0,awaiting_targets:0,missing_prices:0,flat_targets:0}}}],runs:[]};
  const app=harness('/history?mode=experiments',url=>url==='/v1/research/experiments'?data:undefined);
  await settle();assert.match(app.view(),/新登记接续期为 120/);assert.match(app.view(),/本期 60 个交易日/);
  assert.match(app.view(),/有效配对 0 \/ 60 日/);assert.match(app.view(),/至少一组中性 1/);
  assert.match(app.view(),/不足以达到预设门槛/);assert.equal(app.calls.every(c=>c.method==='GET'),true);
});

test('navigation and symbol search read saved ratings without generating AI requests',async()=>{
  const app=harness();await settle();
  assert.match(app.view(),/综合研判/);
  assert.deepEqual(app.calls.filter(call=>!call.url.startsWith('/v1/research/quotes?')).map(call=>call.url),['/v1/analysis-jobs?limit=50','/v1/ratings','/v1/research/macro-factors','/v1/research/release-linkage','/v1/research/session-board','/v1/research/sector-discovery','/v1/research/turning-points']);
  const quoteUrl=app.calls.find(call=>call.url.startsWith('/v1/research/quotes?')).url;
  assert.deepEqual(new Set(new URL(quoteUrl,'http://localhost').searchParams.getAll('symbols')),new Set(['SPY.US','XLK.US','NVDA.US','WMT.US','KO.US']));
  app.click('/stocks/NVDA.US');await settle();
  assert.equal(app.context.location.pathname,'/stocks/NVDA.US');
  assert.equal(app.ids['main-nav'].children[0].getAttribute('aria-current'),'page');
  assert.match(app.view(),/什么情况会改变判断/);
  app.context.history.back();await settle();
  assert.equal(app.context.location.pathname,'/market');
  app.context.history.forward();await settle();
  assert.equal(app.context.location.pathname,'/stocks/NVDA.US');
  app.ids.ticker.value='us.wmt';app.ids['global-search'].events.submit({preventDefault(){}});await settle();
  assert.equal(app.context.location.pathname,'/stocks/WMT.US');
  assert.equal(app.calls.some(call=>call.method!=='GET'),false);
});

test('calendar filters round-trip through the URL, history and a direct refresh',async()=>{
  const app=harness('/calendar?weeks=1&category=inflation&high=1');await settle();
  let selects=app.controls().filter(item=>item.tagName==='SELECT');
  assert.equal(selects[0].value,'1');assert.equal(selects[1].value,'inflation');
  assert.equal(app.controls().find(item=>item.type==='checkbox').checked,true);
  selects[1].value='employment';selects[1].onchange();await settle();
  assert.equal(app.context.location.search,'?weeks=1&category=employment&high=1');
  app.context.history.back();await settle();
  selects=app.controls().filter(item=>item.tagName==='SELECT');assert.equal(selects[1].value,'inflation');
  const refreshed=harness(app.context.location.href);await settle();
  assert.equal(refreshed.controls().filter(item=>item.tagName==='SELECT')[1].value,'inflation');
});

test('a late symbol response cannot overwrite a page reached in the meantime',async()=>{
  const pending=deferred();
  const app=harness('/market',url=>url==='/v1/ratings/AAPL.US'?pending.promise:undefined);await settle();
  app.click('/stocks/AAPL.US');await settle();
  const request=app.calls.find(call=>call.url==='/v1/ratings/AAPL.US');assert.ok(request);
  app.click('/calendar');await settle();assert.equal(request.signal.aborted,true);
  pending.resolve(edition([card('AAPL.US')]));await settle();
  assert.equal(app.ids['page-title'].textContent,'经济日历');assert.match(app.view(),/双时区/);assert.doesNotMatch(app.view(),/AAPL/);
});

test('an accepted durable job is polled across navigation without redirecting on completion',async()=>{
  let state=null;
  const app=harness('/stocks/NVDA.US',(url,options)=>{
    if(options.method==='POST'){state='queued';return job(state);}
    if(url.startsWith('/v1/analysis-jobs?'))return {worker_online:true,jobs:state?[job(state)]:[]};
  });await settle();
  const generate=app.controls().find(item=>item.tagName==='BUTTON'&&item.textContent==='重新研判');
  generate.onclick();await settle();assert.equal(generate.disabled,true,app.ids['app-notice'].textContent);
  assert.match(app.ids['app-notice'].textContent,/任务已保存/);
  app.click('/calendar');await settle();state='succeeded';await app.context.ResearchJobs.refresh();await settle();
  assert.equal(app.context.location.pathname,'/calendar');assert.match(app.ids['app-notice'].textContent,/已完成/);
  assert.equal(app.calls.filter(call=>call.method==='POST').length,1);
});

test('viewing a completed rating on the same page closes tasks and reveals freshly saved results',async()=>{
  let state=null;
  const app=harness('/stocks/NVDA.US',(url,options)=>{
    if(options.method==='POST'){state='queued';return job(state);}
    if(url.startsWith('/v1/analysis-jobs?'))return {worker_online:true,jobs:state?[job(state)]:[]};
    if(url.startsWith('/v1/ratings/NVDA.US'))return edition([{...card('NVDA.US'),reasons:[state==='succeeded'?'本次新研判':'原有研判']}]);
  });await settle();
  app.controls().find(item=>item.tagName==='BUTTON'&&item.textContent==='重新研判').onclick();await settle();
  assert.equal(app.ids['job-panel'].hidden,false);
  state='succeeded';await app.context.ResearchJobs.refresh();await settle();
  const reads=app.calls.filter(c=>c.url.startsWith('/v1/ratings/NVDA.US')).length;
  app.context.scrollY=700;
  app.click(app.ids['app-notice'].children.find(n=>n.tagName==='A'));await settle();
  assert.equal(app.ids['job-panel'].hidden,true);
  assert.equal(app.ids['toggle-jobs'].getAttribute('aria-expanded'),'false');
  assert.equal(app.context.scrollY,0);assert.equal(app.ids['page-title'].focused,true);
  assert.match(app.view(),/本次新研判/);
  assert.equal(app.calls.filter(c=>c.url.startsWith('/v1/ratings/NVDA.US')).length,reads+1);
  assert.equal(app.calls.filter(c=>c.method==='POST').length,1);
});

test('a rerun displays its exact revision, time and evidence even after a later result is available',async()=>{
  let state=null,later=false;
  const fresh={...edition([{...card('NVDA.US'),grade:4,reasons:['本次冻结依据']}]),revision_id:43,published_at:'2026-12-02T14:10:00Z',
    evidence:{prices:{'NVDA.US':{close:123.45}},price_source:'常规前复权'}};
  const run=()=>({...job(state),result_revision:state==='succeeded'?43:null});
  const app=harness('/stocks/NVDA.US',(url,options)=>{
    if(options.method==='POST'){state='queued';return run();}
    if(url.startsWith('/v1/analysis-jobs?'))return {worker_online:true,jobs:state?[run(),...(later?[{...job('succeeded'),id:'b'.repeat(32),result_revision:44,created_at:'2026-12-02T14:15:00Z'}]:[])]:[]};
    if(url==='/v1/ratings/NVDA.US?revision=43')return fresh;
    if(url==='/v1/ratings/NVDA.US')return later?{...fresh,revision_id:44,cards:[{...card('NVDA.US'),grade:2,reasons:['后来一份依据']}]}:edition([card('NVDA.US')]);
  });await settle();
  app.controls().find(n=>n.textContent==='重新研判'&&n.tagName==='BUTTON').onclick();await settle();
  state='succeeded';await app.context.ResearchJobs.refresh();await settle();
  assert.equal(app.context.location.search,'?revision=43');
  assert.match(app.view(),/本次冻结依据/);assert.match(app.view(),/123.45/);assert.match(app.view(),/9:10:00/);
  later=true;await app.context.ResearchJobs.refresh();await settle();
  app.click(app.ids['app-notice'].children.find(n=>n.tagName==='A'));await settle();
  assert.match(app.view(),/本次冻结依据/);assert.doesNotMatch(app.view(),/后来一份依据/);
  assert.doesNotMatch(app.view(),/任务 bbbbbbbb/);
  const source=app.controls().find(n=>n.tagName==='A'&&n.textContent==='查看本次记录 →');
  assert.equal(new URL(source.href).search,'?symbol=NVDA.US&date=2026-12-02&end=2026-12-02&revision=43');
  assert.equal(app.calls.filter(c=>c.method==='POST').length,1);
});

test('fixed rating links retain their version and unavailable versions remain explicit',async()=>{
  assert.equal(R.resolve('/stocks/US.NVDA?revision=43').path,'/stocks/NVDA.US?revision=43');
  assert.equal(R.resolve('/market?revision=43').query.get('revision'),'43');
  assert.throws(()=>R.resolve('/stocks/NVDA.US?revision=bad'),/版本无效/);
  const app=harness('/stocks/NVDA.US?revision=999',url=>url==='/v1/ratings/NVDA.US?revision=999'?{status:404,detail:'指定记录不存在'}:undefined);
  await settle();
  assert.match(app.view(),/指定记录不存在/);assert.doesNotMatch(app.view(),/什么情况会改变判断/);
  assert.equal(app.calls.some(c=>c.url==='/v1/ratings/NVDA.US'),false);
  assert.equal(app.calls.every(c=>c.method==='GET'),true);
});

function macroJob(status='queued'){
  return {...job(status),scope:'market',symbol:'US_MARKET',result_revision:status==='succeeded'?77:null,
    task:{kind:'macro-review',requested_at:'2026-12-02T14:09:00Z',release_fact_ids:[31]}};
}
function linkedEdition(symbol){
  const result={...edition(symbol?[card(symbol,symbol==='XLK.US'?'sector':'stock')]:[card('US_MARKET','market'),card('XLK.US','sector'),card('NVDA.US')]),
    revision_id:77,published_at:'2026-12-02T14:10:00Z'};
  result.cards.forEach(card=>card.reasons=['本次公布后的新依据']);
  result.evidence.macro_input_revisions={assessment:19,factors:20};
  result.evidence.macro_review={requested_at:'2026-12-02T14:09:00Z',releases:[{name:'非农就业',actual:76,unit:'人',multiplier:'1000'}]};
  return result;
}

test('automatic macro reviews update market, sectors and watched stocks together without leaving the current page',async()=>{
  for(const route of ['/market','/stocks','/stocks/NVDA.US','/stocks/XLK.US']){
    let state='queued';
    const app=harness(route,url=>{
      if(url.startsWith('/v1/analysis-jobs?'))return {worker_online:true,jobs:[macroJob(state)]};
      if(state==='succeeded'&&url.startsWith('/v1/ratings'))return linkedEdition(url.split('/')[3]);
    });await settle();
    const before=app.calls.filter(c=>c.url.startsWith('/v1/ratings')).length;
    state='succeeded';await app.context.ResearchJobs.refresh();await settle();
    assert.equal(app.context.location.pathname,route);assert.equal(app.context.location.search,'');
    assert.ok(app.calls.filter(c=>c.url.startsWith('/v1/ratings')).length>before,route);
    assert.match(app.ids['app-notice'].textContent,/经济发布联动复评已完成/);
    if(route!=='/stocks'){
      assert.match(app.view(),/本次公布后的新依据/);assert.match(app.view(),/经济发布联动版/);
      assert.match(app.view(),/76 人 ×1000/);
      const history=app.controls().find(n=>n.tagName==='A'&&n.textContent==='查看本次记录 →');
      assert.equal(new URL(history.href).searchParams.get('revision'),'77');
    }
    assert.equal(app.calls.every(c=>c.method==='GET'),true);
  }
});

test('a quick macro review completed between polls is still picked up by an open stock page',async()=>{
  let done=false;
  const app=harness('/stocks/NVDA.US',url=>{
    if(url.startsWith('/v1/analysis-jobs?'))return {worker_online:true,jobs:done?[macroJob('succeeded')]:[]};
    if(done&&url==='/v1/ratings/NVDA.US')return linkedEdition('NVDA.US');
  });await settle();done=true;await app.context.ResearchJobs.refresh();await settle();
  assert.match(app.view(),/本次公布后的新依据/);assert.match(app.view(),/版本 19 · 多因子版本 20/);
});

test('automatic macro review never replaces an explicitly pinned historical stock result',async()=>{
  let state='queued';
  const app=harness('/stocks/NVDA.US?revision=42',url=>
    url.startsWith('/v1/analysis-jobs?')?{worker_online:true,jobs:[macroJob(state)]}:undefined);
  await settle();const reads=app.calls.length;
  state='succeeded';await app.context.ResearchJobs.refresh();await settle();
  assert.equal(app.context.location.search,'?revision=42');assert.match(app.view(),/经济依据/);
  assert.doesNotMatch(app.view(),/本次公布后的新依据/);
  assert.equal(app.calls.slice(reads).some(c=>c.url.startsWith('/v1/ratings')),false);
  assert.ok(app.ids['app-notice'].children.some(n=>n.tagName==='A'&&n.href.endsWith('/market?revision=77')));
});

test('a pinned market record reads its frozen macro inputs instead of current factors',async()=>{
  const book=linkedEdition();book.evidence.macro_factors={...macroFactors(),outlook:'当次冻结的宏观依据'};
  const app=harness('/market?revision=77',url=>url==='/v1/ratings?revision=77'?book:
    url==='/v1/research/macro-factors'?{...macroFactors(),outlook:'后来更新的宏观依据'}:undefined);
  await settle();
  assert.match(app.view(),/当次冻结的宏观依据/);assert.doesNotMatch(app.view(),/后来更新的宏观依据/);
  assert.equal(app.calls.some(c=>c.url==='/v1/research/macro-factors'),false);
  assert.equal([...app.timers.values()].some(t=>t.delay===60000),false);
});

test('live macro conditions refresh while ratings await their own review and open evidence stays open',async()=>{
  let updated=false,failed=false;
  const app=harness('/market',url=>{
    if(url==='/v1/research/macro-factors'){
      if(failed)throw Error('source failure');
      return {...macroFactors(),outlook:updated?'本次发布后宏观条件已更新':'原宏观条件',
        review_status:updated?{state:'daily_limit',used:2}:undefined};
    }
  });await settle();
  const detail=app.controls().find(n=>n.tagName==='DETAILS'&&n.children[0]?.textContent==='领先、同步、确认信号与发布质量');
  detail.open=true;updated=true;
  await [...app.timers.values()].find(t=>t.delay===60000).callback();await settle();
  assert.match(app.view(),/本次发布后宏观条件已更新/);assert.match(app.view(),/今日额外复评已达上限/);
  assert.ok(app.controls().find(n=>n.tagName==='DETAILS'&&n.children[0]?.textContent==='领先、同步、确认信号与发布质量').open);
  assert.match(app.view(),/经济依据/);
  failed=true;await [...app.timers.values()].find(t=>t.delay===60000).callback();await settle();
  assert.match(app.view(),/部分自动核验暂缓/);assert.match(app.view(),/本次发布后宏观条件已更新/);
  const next=[...app.timers.values()].find(t=>t.delay===60000).callback;
  app.click('/stocks/NVDA.US');await settle();const reads=app.calls.length;
  await next();await settle();assert.equal(app.calls.length,reads);
  assert.equal(app.calls.every(c=>c.method==='GET'),true);
});

test('automatic release audit refreshes read only, retains open state and links to the verified edition',async()=>{
  let verified=false;
  const app=harness('/market',url=>url==='/v1/research/release-linkage'?{
    checked_at:'2026-12-04T21:20:00Z',stale:false,next_release:{name:'核心 CPI',release_at:'2026-12-10T13:30:00Z'},
    limits:{day:'2026-12-04',used:2,limit:2},close:{status:'succeeded',starts_at:'2026-12-04T21:15:00Z'},issues:[],
    releases:[{name:'核心 PCE',period:'2026-11',actual:2.6,unit:'%',status:verified?'verified':'daily_limit',revision_id:verified?88:undefined}],
    publications:verified?[{slot:'close',published_at:'2026-12-04T21:18:00Z',cards_verified:17,revision_id:88,history_date:'2026-12-04'}]:[]
  }:undefined);await settle();
  assert.match(app.view(),/核心 CPI/);assert.match(app.view(),/2\/2/);assert.match(app.view(),/今日额外复评额度已用完/);
  const panel=app.controls().find(n=>n.tagName==='DETAILS'&&n.children[0]?.textContent==='经济发布后的自动联动核验');
  panel.open=true;verified=true;
  await [...app.timers.values()].find(t=>t.delay===60000).callback();await settle();
  assert.match(app.view(),/17 项评级、依据与历史一致/);assert.match(app.view(),/收盘版已保存/);
  assert.ok(app.controls().find(n=>n.tagName==='DETAILS'&&n.children[0]?.textContent==='经济发布后的自动联动核验').open);
  assert.ok(app.controls().some(n=>n.tagName==='A'&&n.href==='http://localhost/market?revision=88'));
  assert.equal(app.calls.every(c=>c.method==='GET'),true);
  app.click('/market?revision=88');await settle();
  assert.equal(app.calls.filter(c=>c.url==='/v1/research/release-linkage').length,2);
});

test('Codex handoffs stay pending and update the same stock page only after validated success',async()=>{
  let done=false;
  const task={...job('running'),status:'waiting_manual',scope:'stock',message:'等待当前 Codex 手动接管'};
  const app=harness('/stocks/NVDA.US',url=>url.startsWith('/v1/analysis-jobs?')?{
    worker_online:true,analysis:{mode:'codex'},jobs:[done?{...task,status:'succeeded',progress:100,result_revision:99}:task]
  }:url.startsWith('/v1/ratings/NVDA.US')&&done?{...edition([card('NVDA.US')]),revision_id:99,evidence:{analysis:{mode:'codex'},prices:{},price_source:'常规日线'}}:undefined);
  await settle();assert.match(app.view(),/等待 Codex 接管/);assert.match(app.view(),/资料已冻结/);
  assert.equal(app.controls().find(n=>n.tagName==='BUTTON'&&n.dataset.job==='rating:NVDA.US').disabled,true);
  done=true;await [...app.timers.values()].find(t=>t.delay===2000).callback();await settle();
  assert.match(app.view(),/Codex 手动分析/);assert.match(app.view(),/按需版/);
  assert.ok(app.controls().some(n=>n.tagName==='A'&&n.href.includes('revision=99')));
});

test('a release-linked formal edition retains its close label and exact history link',async()=>{
  const book={...edition([card('US_MARKET','market')]),slot:'close'};
  book.evidence.macro_review={origin:'automatic',requested_at:'2026-12-04T21:15:00Z',releases:[{name:'核心 PCE',actual:2.6,unit:'%'}]};
  const app=harness('/market?revision=42',url=>url==='/v1/ratings?revision=42'?book:undefined);await settle();
  assert.match(app.view(),/收盘版 · 经济发布联动/);assert.match(app.view(),/核心 PCE 2.6 %/);
  assert.equal(app.calls.some(c=>c.url==='/v1/research/release-linkage'),false);
});

test('an explicit historical version cannot silently show another record from that day',async()=>{
  const app=harness('/history?symbol=NVDA.US&date=2026-12-02&revision=999');await settle();
  assert.match(app.view(),/指定记录不属于该日期或模型/);
  assert.doesNotMatch(app.view(),/当日记录/);
  assert.equal(app.calls.every(c=>c.method==='GET'),true);
});

test('opening a job result across pages closes tasks and keeps browser history usable',async()=>{
  const app=harness('/calendar',url=>url.startsWith('/v1/analysis-jobs?')?{worker_online:true,jobs:[job('succeeded')]}:undefined);
  await settle();
  app.ids['toggle-jobs'].events.click();
  const result=descendants(app.ids['job-list']).find(n=>n.tagName==='A'&&n.textContent==='打开研究 →');
  app.click(result);await settle();
  assert.equal(app.context.location.pathname,'/stocks/NVDA.US');
  assert.equal(app.ids['job-panel'].hidden,true);
  assert.equal(app.ids['toggle-jobs'].getAttribute('aria-expanded'),'false');
  assert.equal(app.ids['page-title'].focused,true);
  app.context.history.back();await settle();
  assert.equal(app.context.location.pathname,'/calendar');
  assert.equal(app.calls.some(c=>c.method!=='GET'),false);
});

test('reusing a saved rating keeps its completed result visible without opening the task panel',async()=>{
  const app=harness('/stocks/NVDA.US',(url,options)=>options.method==='POST'?job('succeeded'):undefined);
  await settle();
  app.ids['job-panel'].hidden=true;
  app.controls().find(item=>item.tagName==='BUTTON'&&item.textContent==='重新研判').onclick();await settle();
  assert.match(app.ids['app-notice'].textContent,/已复用保存结果/);
  assert.equal(app.ids['job-panel'].hidden,true);
  assert.equal(app.calls.filter(c=>c.method==='POST').length,1);
});

test('a refreshed page restores running jobs and failure reasons from the database',async()=>{
  const running=harness('/stocks/NVDA.US',url=>url.startsWith('/v1/analysis-jobs?')?{worker_online:true,jobs:[job('running')]}:undefined);await settle();
  assert.match(running.view(),/执行中/);
  assert.equal(running.controls().find(item=>item.tagName==='BUTTON'&&item.dataset.job==='rating:NVDA.US').disabled,true);
  const failed=harness('/stocks/NVDA.US',url=>url.startsWith('/v1/analysis-jobs?')?{worker_online:true,jobs:[job('failed')]}:undefined);await settle();
  assert.match(failed.view(),/测试来源暂不可用/);
  assert.ok(failed.controls().find(item=>item.tagName==='BUTTON'&&item.textContent==='重试研判'));
});

test('completed event tasks are described by task kind and reused without a running notice',async()=>{
  let state='running';
  const eventJob=()=>({...job(state),task:{kind:'event-study'},scope:'market',symbol:'US_MARKET'});
  const report={generated_at:'2026-12-03T22:00:00Z',through:'2026-12-03',events:[],windows:[],quality:{},release_surprises:[],gaps:[],interpretation:'条件关联'};
  const app=harness('/history?mode=events',(url,options)=>url.startsWith('/v1/analysis-jobs?')?{worker_online:true,jobs:[eventJob()]}:url==='/v1/research/events'?(options.method==='POST'?eventJob():report):undefined);
  await settle();state='succeeded';await app.context.ResearchJobs.refresh();await settle();
  assert.match(app.ids['app-notice'].textContent,/事件研究已完成/);assert.doesNotMatch(app.ids['app-notice'].textContent,/美股市场/);
  app.controls().find(item=>item.tagName==='BUTTON'&&item.textContent==='更新事件研究').onclick();await settle();
  assert.match(app.ids['app-notice'].textContent,/事件研究已完成，已复用保存结果/);
  assert.doesNotMatch(app.ids['app-notice'].textContent,/后台执行中/);
  assert.equal(app.calls.filter(call=>call.method==='POST').length,1);
});

test('an unresearched symbol has an explicit first-generation action and no implicit write',async()=>{
  const app=harness('/stocks/AAPL.US');await settle();
  assert.match(app.view(),/生成首次研判/);assert.equal(app.calls.some(call=>call.method!=='GET'),false);
});

test('history review selects the newest revision and preserves an explicit chosen revision',async()=>{
  const app=harness('/review');await settle();
  let select=app.controls().find(item=>item.tagName==='SELECT');assert.equal(select.value,'2');
  select.value='1';select.onchange();await settle();
  assert.equal(app.context.location.search,'?edition=1');
  const refreshed=harness('/review?edition=1');await settle();
  select=refreshed.controls().find(item=>item.tagName==='SELECT');assert.equal(select.value,'1');
});

test('ordinal history never draws through missing dates or model changes',()=>{
  const point=(grade,model='v1')=>({status:'rated',grade,model_version:model});
  const paths=HistoryChart.stepPaths([point(3),point(4),{status:'missing'},point(2),point(5,'v2')]);
  assert.equal(paths.length,3);
  assert.match(paths[0],/ H/);assert.doesNotMatch(paths[1],/ H/);assert.doesNotMatch(paths[2],/ H/);
});

test('daily history selection persists date and model through navigation and refresh',async()=>{
  const app=harness('/history?symbol=US.NVDA&days=30&model=us-ratings%2F2.1');await settle();
  assert.match(app.view(),/历史研判/);assert.match(app.view(),/2026-12-02/);
  const older=app.controls().find(item=>item.tagName==='BUTTON'&&item.textContent.startsWith('2026-12-01 ·'));
  older.onclick();await settle();
  const query=app.context.location.search;
  assert.equal(new URLSearchParams(query).get('date'),'2026-12-01');
  assert.equal(new URLSearchParams(query).get('end'),'2026-12-02');
  assert.equal(new URLSearchParams(query).get('model'),'us-ratings/2.1');
  const refreshed=harness('/history'+query);await settle();assert.match(refreshed.view(),/2026-12-01 · 历史研判/);
  app.context.history.back();await settle();assert.match(app.view(),/2026-12-02 · 历史研判/);
  assert.equal(app.calls.some(call=>call.method!=='GET'),false);
});

test('history matrix drills into the actual source date without starting a new analysis',async()=>{
  const app=harness('/history');await settle();assert.match(app.view(),/每日评级矩阵/);
  const cell=app.controls().find(item=>item.className==='history-cell');cell.onclick();await settle();
  assert.equal(new URLSearchParams(app.context.location.search).get('symbol'),'US_MARKET');
  assert.equal(new URLSearchParams(app.context.location.search).get('date'),'2026-12-01');
  assert.match(app.view(),/历史研判/);assert.equal(app.calls.some(call=>call.method!=='GET'),false);
});

test('actual history shows automatic scheduling without initiating research',async()=>{
  const app=harness('/history');await settle();
  assert.match(app.view(),/每日自动研究/);assert.match(app.view(),/盘前参考：已保存/);
  assert.equal(app.calls.some(call=>call.method!=='GET'),false);
  assert.ok(app.ids['section-nav'].children.some(item=>item.textContent==='日期与版本'));
});

test('Codex daily scheduling explains automatic dispatch and waits for a validated return',async()=>{
  const app=harness('/history',url=>url==='/v1/research/rating-schedule'?{
    worker_online:true,targets:'市场、板块和关注股',analysis:{mode:'codex',codex_bound:true},
    windows:[{slot:'close',status:'waiting_manual'}],next_run_at:'2026-12-03T13:30:00Z'}:undefined);
  await settle();assert.match(app.view(),/自动准备并派发到绑定会话/);
  assert.match(app.view(),/收盘版：等待 Codex 接管/);assert.match(app.view(),/校验回传后保存/);
  assert.equal(app.calls.every(call=>call.method==='GET'),true);
});

test('a missed premarket window links to the actual current-day result without starting research',async()=>{
  const app=harness('/history',url=>url==='/v1/research/rating-schedule'?{
    worker_online:true,targets:'市场、板块和关注股',windows:[{slot:'pre',status:'missed'},{slot:'close',status:'waiting'}],
    day_research:{job_id:'a'.repeat(32),slot:'query',status:'succeeded',result_revision:8083,rating_published_at:'2026-12-08T15:58:21Z'},
    next_run_at:'2026-12-08T21:15:00Z'}:undefined);
  await settle();assert.match(app.view(),/今日研判已保存/);assert.match(app.view(),/盘前参考：未生成/);
  assert.match(app.view(),/开盘后缺少今日研判时自动补做/);
  app.click('/market?revision=8083');await settle();
  assert.equal(app.context.location.search,'?revision=8083');
  assert.equal(app.calls.every(call=>call.method==='GET'),true);
});

test('historical replay is explicit, durable and separate from current ratings',async()=>{
  let state=null;
  const replayJob=()=>({...job(state),task:{kind:'history_replay',symbol:'NVDA.US',days:20,end:'2026-12-01'}});
  const app=harness('/history?mode=replay&symbol=US.NVDA&replay_days=20',(url,options)=>{
    if(url.startsWith('/v1/analysis-jobs?'))return {worker_online:true,jobs:state?[replayJob()]:[]};
    if(options.method==='POST'){state='queued';return replayJob();}
  });await settle();
  assert.match(app.view(),/AI 历史重算/);assert.match(app.view(),/不计入正式成绩单/);
  assert.equal(app.calls.some(call=>call.method!=='GET'),false);
  const run=app.controls().find(item=>item.tagName==='BUTTON'&&item.textContent==='后台重算 20 个交易日');
  run.onclick();await settle();assert.equal(run.disabled,true);
  assert.equal(app.calls.filter(call=>call.method==='POST').length,1);
  assert.ok(app.calls.some(call=>call.url==='/v1/research/rating-replays?symbol=NVDA.US&days=20'&&call.method==='POST'));
  app.click('/calendar');await settle();state='succeeded';await app.context.ResearchJobs.refresh();await settle();
  assert.equal(app.context.location.pathname,'/calendar');
  assert.equal(app.calls.some(call=>call.url==='/v1/ratings/NVDA.US'),false);
  const refresh=harness('/history?mode=replay&symbol=NVDA.US&replay_days=20');await settle();
  assert.equal(refresh.controls().find(item=>item.tagName==='SELECT').value,'20');
});

test('saved replay shows coverage and navigates historical dates without new model calls',async()=>{
  const dates=['2026-11-23','2026-11-24','2026-11-25','2026-11-27','2026-11-30','2026-12-01','2026-12-02'];
  const run={request:{symbol:'NVDA.US',days:7,end:'2026-12-02'},generated_at:'2026-12-03T00:00:00Z',model_version:'rating-replay/1.0',
    price_revision:88,limitations:['仅用于事后研究'],points:dates.map((date,index)=>({date,grade:index===0?null:3,
      coverage:index===0?'missing_prices':index===6?'archived_macro_and_price':'price_only',macro_revision:index===6?31:null,
      reasons:['测试宏观覆盖','测试价格依据'],falsifier:'证据变化'}))};
  const app=harness('/history?mode=replay&symbol=NVDA.US&replay_days=7&end=2026-12-02',url=>
    url.startsWith('/v1/research/rating-replays?')?run:undefined);await settle();
  assert.match(app.view(),/仅价格，宏观缺失/);assert.match(app.view(),/历史宏观＋价格/);
  const missing=app.controls().find(item=>item.tagName==='BUTTON'&&item.textContent==='2026-11-23');missing.onclick();await settle();
  assert.equal(new URLSearchParams(app.context.location.search).get('date'),'2026-11-23');
  assert.match(app.view(),/2026-11-23 · 重算依据/);
  assert.equal(app.calls.some(call=>call.method!=='GET'),false);
});

test('ISM pending releases keep last period and forecasts visibly separate',async()=>{
  const book=edition([card('US_MARKET','market')]);
  book.evidence.macro_assessment={conditions:{manufacturing:'55.4 扩张',services:'54.5 上期',inflation:'PCE',policy:'目标利率',
      ism_prices:'制造业70.2，投入价格仍上涨'},indicators:[{code:'30771978',name:'ISM 服务业 PMI',value:54.5,
      previous:54.9,forecast:54.8,period:'2026-10-01',release_at:'2026-11-04T15:00:00Z',unit:'Index'}],
    pending_releases:[{code:'30771978',name:'ISM 服务业 PMI',period:'2026-11-01',release_at:'2026-12-03T15:00:00Z',
      forecast:54.5,status:'awaiting_source_actual'}],gaps:[],market_state:null};
  const app=harness('/market',url=>url==='/v1/ratings'?book:undefined);await settle();
  assert.match(app.view(),/ISM 数据待补/);assert.match(app.view(),/54.5（旧期）/);
  assert.match(app.view(),/本期预期 54.5/);assert.match(app.view(),/2026-10/);assert.match(app.view(),/2026-11/);
  assert.equal(app.calls.some(call=>call.method!=='GET'),false);
});

test('model validation is a read-only view and updates through an isolated durable task',async()=>{
  let state=null;
  const validationJob=()=>({...job(state),symbol:'US_MARKET',scope:'market',task:{kind:'validation',through:'2026-12-02'}});
  const report={plan:{model_version:'us-ratings/2.2',schema_version:'validation-protocol/1.0',activated_at:'2026-12-03T16:00:00Z'},
    data_through:'2026-12-02',frozen_editions:18,covered_symbols:15,prices_complete:false,
    market_direction:['还没有一笔走完 20 个交易日。'],
    checkpoints:Array.from({length:18},()=>({model_version:'us-ratings/2.2',horizon:20,prospective:true})),summaries:[{
      model_version:'us-ratings/2.2',cohort:'prospective',scope:'stock',horizon:20,targets:16,observed:0,entry_dates:0,
      ai_directional_accuracy:null,price_baseline_accuracy:null,difference_ci95:null,evidence_status:'insufficient_samples'},
      {model_version:'us-ratings/2.2',cohort:'prospective',scope:'stock',horizon:1,targets:16,observed:3,entry_dates:1,
      ai_directional_accuracy:null,price_baseline_accuracy:null,difference_ci95:null,evidence_status:'diagnostic_only'}],
    condition_groups:[],gaps:['当前协议尚无到期的 20 日前瞻样本']};
  const app=harness('/history?mode=validation',(url,options)=>{
    if(url.startsWith('/v1/analysis-jobs?'))return {worker_online:true,jobs:state?[validationJob()]:[]};
    if(url==='/v1/research/validation'){
      if(options.method==='POST'){state='queued';return validationJob();}
      return report;
    }
  });await settle();
  assert.equal(new URLSearchParams(app.context.location.search).get('mode'),'validation');
  assert.match(app.view(),/大盘方向看对了吗/);assert.match(app.view(),/还没有一笔走完 20 个交易日/);
  assert.match(app.view(),/还不能确定/);assert.match(app.view(),/样本不足/);
  assert.match(app.view(),/已核对 20 日结果0 \/ 16/);assert.match(app.view(),/已核对次日表现3 \/ 16/);
  assert.match(app.view(),/每 15 分钟补取/);assert.doesNotMatch(app.view(),/0 \/ 18/);
  assert.equal(app.calls.some(call=>call.method!=='GET'),false);
  const run=app.controls().find(item=>item.tagName==='BUTTON'&&item.textContent==='更新验证');run.onclick();await settle();
  assert.equal(run.disabled,true);
  app.click('/stocks/NVDA.US');await settle();state='succeeded';await app.context.ResearchJobs.refresh();await settle();
  assert.equal(app.context.location.pathname,'/stocks/NVDA.US');
  assert.equal(app.calls.filter(call=>call.method==='POST').length,1);
  app.click('/history?mode=validation');await settle();
  assert.match(app.view(),/当前协议尚无到期的 20 日前瞻样本/);
});

test('frozen trend disagreements open the exact research version across the market and stock views',async()=>{
  const market=card('US_MARKET','market'),stock={...card('TSLA.US'),grade:2};
  const book={...edition([market,stock]),trend_comparison:{entry_date:'2026-12-08',due_date:'2027-01-07',
    calls:{US_MARKET:{relation:'neutral',trailing_20d:-1},'TSLA.US':{relation:'opposed',trailing_20d:4.676}}}};
  const app=harness('/market?revision=42',url=>url==='/v1/ratings?revision=42'?book:
    url==='/v1/ratings/TSLA.US?revision=42'?{...book,cards:[stock]}:undefined);
  await settle();
  assert.match(app.view(),/与趋势反向 1 项/);assert.match(app.view(),/模型中性 1 项/);
  assert.match(app.view(),/2026-12-08 至 2027-01-07/);
  const asset=app.controls().find(n=>n.href==='http://localhost/stocks/TSLA.US?revision=42');assert.ok(asset);
  app.click(asset);await settle();
  assert.match(app.view(),/前 20 日相对 SPY \+4.68 个百分点 · 未来 20 日看淡/);
  assert.ok(app.calls.every(c=>c.method==='GET'));
});

test('frozen rating links keep the later pending job in the live view',async()=>{
  const book=edition([card('US_MARKET','market'),card('NVDA.US')]);
  book.evidence.crypto_market=cryptoSample();
  const jobs=['US_MARKET','NVDA.US'].map((symbol,index)=>({...job(),id:String(index).repeat(32),symbol,
    scope:index?'stock':'market',status:'waiting_manual',message:'另一轮研判等待接管'}));
  const app=harness('/market?revision=42',url=>url.startsWith('/v1/analysis-jobs?')?{worker_online:true,jobs}:
    url==='/v1/ratings?revision=42'||url==='/v1/ratings/NVDA.US?revision=42'||url==='/v1/ratings'?book:undefined);
  await settle();
  for(const path of ['/market?revision=42','/stocks/NVDA.US?revision=42','/crypto?revision=42']){
    app.click(path);await settle();
    assert.doesNotMatch(app.view(),/另一轮研判等待接管|研判进行中/);
    assert.match(app.view(),/查看最新/);
  }
  app.click('/market');await settle();
  assert.match(app.view(),/另一轮研判等待接管/);
});

test('sector links retain the displayed book revision after a newer result becomes available',async()=>{
  const sector={...card('XLK.US','sector'),name:'信息技术',grade:2};
  const old={...edition([card('US_MARKET','market'),sector]),revision_id:42};
  const newer={...old,revision_id:99,cards:[{...sector,grade:4}]};
  const app=harness('/market?revision=42',url=>url==='/v1/ratings?revision=42'?old:
    url==='/v1/ratings/XLK.US?revision=42'?{...old,cards:[sector]}:url==='/v1/ratings/XLK.US'?newer:undefined);
  await settle();
  const links=app.controls().filter(n=>n.href==='http://localhost/stocks/XLK.US?revision=42');
  assert.equal(links.length,1);
  app.click(links[0]);await settle();
  assert.equal(app.context.location.search,'?revision=42');
  assert.match(app.view(),/看淡/);
  assert.equal(app.calls.some(c=>c.url==='/v1/ratings/XLK.US'),false);
  assert.ok(app.calls.every(c=>c.method==='GET'));
});

test('stability reports actual denominators, points to paper inputs, and leaves immature outcomes pending',async()=>{
  const stability={active_model:'current',through:'2026-12-07',validation_through:'2026-12-07',delivered:1,median_delay_minutes:1.5,
    acceptance:{status:'tracking',model_version:'us-ratings/3.4.0',model:'codex-current',start:'2026-12-11',
      delivery:{status:'collecting',on_time:0,completed:0,required:19,length:20,start:'2026-12-11'},
      paper:{entry:{status:'pending'},rebalance:{status:'pending'}},validation:[
        {horizon:1,due_date:'2026-12-10',observed:17,targets:17,status:'passed'},
        {horizon:5,due_date:'2026-12-16',observed:0,targets:17,status:'pending'},
        {horizon:20,due_date:'2027-01-08',observed:0,targets:17,status:'pending'}]},
    open_window:{session:'2026-12-08',status:'delivered',revision:99,ready_at:'2026-12-08T21:20:00Z',rated:17,targets:17},
    grade_stability:[{model_version:'current',adjacent_day_pairs:0,comparable_grades:0,unchanged_grades:0,direction_reversals:0}],
    windows:[{session:'2026-12-04',status:'delivered',revision:42,ready_at:'2026-12-04T21:16:30Z',rated:2,targets:3,
      one_day:{due_date:'2026-12-07',observed:2,pending:0,missing:0}},
      {session:'2026-12-07',status:'failed'}]};
  const report={plan:{model_version:'current',schema_version:'v1'},data_through:'2026-12-07',summaries:[],checkpoints:[],
    trend_disagreements:[{prospective:true,model_version:'previous',scope:'stock',due:0,verified:0,opposed:1,comparable:2,model_wins:0,
      trend_wins:0,scored_dates:0,pending:1,flat:0,missing:0,latest_symbol:'TSLA.US',latest_revision:42}],condition_groups:[],gaps:[]};
  const app=harness('/history?mode=validation',url=>url==='/v1/research/stability?track_acceptance=true'?stability:url==='/v1/research/validation'?report:undefined);
  await settle();
  assert.match(app.view(),/按时交付 1 \/ 2 个收盘窗口（50.0%）/);assert.match(app.view(),/暂无可比评级/);
  assert.match(app.view(),/评级 99 已就绪 · 17 \/ 17 个标的有评级/);
  assert.match(app.view(),/2026-12-07 · 2 已观察 \/ 0 待验证 \/ 0 缺数/);
  assert.match(app.view(),/待日验证收录/);
  assert.match(app.view(),/正式收盘 · 0 次按时 \/ 0 个已结束窗口 · 门槛 19 \/ 20/);
  assert.match(app.view(),/13801 首次建仓 · 待实际成交账页/);
  assert.match(app.view(),/20 日2027-01-080 \/ 17待验证/);
  assert.match(app.view(),/20 日到期核验覆盖 · 尚无到期目标/);assert.match(app.view(),/执行失败/);
  assert.ok(app.controls().some(n=>n.href==='http://localhost/stocks/TSLA.US?revision=42'));
  const manifests=app.controls().filter(n=>n.href?.includes('/v1/research/paper-signals/'));
  assert.equal(manifests.length,2);assert.equal('route' in manifests[0].dataset,false);
  assert.ok(app.calls.every(c=>c.method==='GET'&&!c.url.includes('/paper-signals/')));
});

test('annual frozen results retain year state and only submit an explicit summary job',async()=>{
  const data={year:2026,through:'2026-12-03',year_closed:false,generated_at:'2026-12-04T15:00:00Z',
    paper_closes:[{session:'2026-12-03',source_revision:42,entry_date:'2026-12-04',targets:17,
      horizons:[{horizon:1,due_date:'2026-12-07',observed:0,pending:17,missing:0}]}],
    recorded_entry_dates:4,expected_entry_dates:230,frozen_predictions:17,source_reports:[],summaries:[],months:[],gaps:['未运行和未到期不补造']};
  const app=harness('/history?mode=annual&year=2026',(url,options)=>url.startsWith('/v1/research/annual?')?
    (options.method==='POST'?{...job(),task:{kind:'annual',year:2026},scope:'market',symbol:'US_MARKET'}:data):undefined);
  await settle();assert.match(app.view(),/全年冻结结果/);assert.match(app.view(),/4 \/ 230/);
  assert.match(app.view(),/2026-12-07 · 0 \/ 17 \/ 0/);
  assert.ok(app.controls().some(n=>n.href==='http://localhost/market?revision=42'));
  assert.equal(app.calls.some(call=>call.method!=='GET'),false);
  app.controls().find(item=>item.tagName==='BUTTON'&&item.textContent==='更新全年汇总').onclick();await settle();
  assert.equal(app.calls.filter(call=>call.method==='POST').length,1);assert.match(app.ids['job-list'].textContent,/全年汇总/);
  assert.equal(app.context.location.search,'?mode=annual&year=2026');
});

test('open validation and annual views ignore unrelated finishes and notice results between polls',async()=>{
  for(const mode of ['validation','annual']){
    const current=mode==='annual'?'/history?mode=annual&year=2026':'/history?mode=validation';
    const url=mode==='annual'?'/v1/research/annual?year=2026':'/v1/research/validation';
    let jobs=[{...job('running'),task:{kind:'minute-coverage'}}];
    const app=harness(current,(path)=>path.startsWith('/v1/analysis-jobs?')?{worker_online:true,jobs}:undefined);
    await settle();
    const reads=()=>app.calls.filter(c=>c.url===url&&c.method==='GET').length;
    const initial=reads();assert.ok(initial>0);
    jobs=[{...jobs[0],status:'succeeded'}];await app.context.ResearchJobs.refresh();await settle();
    assert.equal(reads(),initial);
    jobs=[{...job('succeeded'),id:'b'.repeat(32),task:{kind:mode,year:2026}},...jobs];
    await app.context.ResearchJobs.refresh();await settle();
    assert.equal(reads(),initial+1);
    await app.context.ResearchJobs.refresh();await settle();assert.equal(reads(),initial+1);
  }
});

test('storage view presents exact archive download and does not archive on read',async()=>{
  const data={database_allocated_bytes:120000000,cold_after_days:30,can_archive:false,latest_results:[{key:'event-study:latest',bytes:200,reference:true}],
    latest_archive:{rows:2000,unique_payloads:1500,raw_bytes:60000000,zip_bytes:6000000,verified:true,through:'2026-12-03',
      first_revision:1,last_revision:2100,generated_at:'2026-12-04T15:00:00Z',revision:3000,sha256:'a'.repeat(64)},policy:'原数据库行保留'};
  const app=harness('/history?mode=storage',url=>url==='/v1/research/storage'?data:undefined);await settle();
  assert.match(app.view(),/存储去重与归档/);assert.match(app.view(),/摘要已核验/);assert.match(app.view(),/引用原始版本/);
  assert.equal(app.calls.some(call=>call.method!=='GET'),false);
  assert.equal(app.controls().find(item=>item.tagName==='BUTTON'&&item.textContent==='已归档至最近完成日').disabled,true);
  const download=app.controls().find(item=>item.tagName==='A'&&item.textContent==='下载已核验归档');
  assert.equal(new URL(download.href).pathname,'/v1/research/storage/archives/3000');assert.equal(download.hasAttribute('download'),true);
});

test('future continuation retains its predecessor and stays unavailable before its registered start',async()=>{
  const plan={id:'next-fixture',hypothesis:'Same frozen input news comparison',symbols:['US_MARKET'],start:'2027-03-03',end:'2027-05-26',
    model_version:'us-ratings/3.1',registered_at:'2026-12-04T16:00:00Z',ai_model:'fixture',protocol:'paired-news/1.1',
    predecessor_id:'original',planned_start:'2027-03-03',continuation_protocol:'experiment-continuation/1.0',target:'20 日',exclusions:'缺数保留',promotion_rule:'只作候选'};
  const app=harness('/history?mode=experiments',url=>url==='/v1/research/experiments'?{plans:[plan],summaries:[{id:plan.id,status:'scheduled',can_run:false,pairs:{}}],runs:[],limitations:[],gaps:[],
    continuation_policy:{version:'experiment-continuation/1.0',evaluation_sessions:60,interpretation:'不自动调参'}}:undefined);await settle();
  assert.match(app.view(),/接续 original/);assert.match(app.view(),/已登记，等待预测期/);
  assert.equal(app.controls().find(item=>item.tagName==='BUTTON'&&item.textContent==='等待预测期').disabled,true);
  assert.equal(app.calls.some(call=>call.method!=='GET'),false);
});

test('saved ratings and evidence use neutral source text while original input stays intact',async()=>{
  const book=edition([card('US_MARKET','market')]);
  book.cards[0].reasons=['Longbridge 常规收盘','富途经济日历，等待实际值'];
  book.evidence.macro_assessment={conditions:{manufacturing:'55.4 扩张',services:'54.5',inflation:'PCE',policy:'目标利率'},
    indicators:[{code:'30771942',name:'ISM 制造业 PMI',value:55.4,period:'2026-11-01',
      release_at:'2026-12-01T15:00:00Z',source:'Futu Economic Calendar'}],gaps:['长桥价格缺一日'],
    policy_expectations:{status:'available',meeting_date:'2026-12-09',fetched_at:'2026-12-04T15:00:00Z',
      outcomes:[{target_range:'4.00-4.25%',probability_pct:94.9}]}};
  const original=JSON.stringify(book),app=harness('/market',url=>url==='/v1/ratings'?book:undefined);
  await settle();assert.doesNotMatch(app.view(),/longbridge|futu|长桥|富途/i);
  assert.match(app.view(),/CME FedWatch 转引数据/);assert.match(app.view(),/94.9%/);assert.match(app.view(),/2026-11/);
  assert.equal(JSON.stringify(book),original);
  const cells=app.context.UI.table(['来源'],[['Longbridge macrodata',42,'FUTU.US']]);
  assert.doesNotMatch(cells.textContent,/longbridge/i);assert.match(cells.textContent,/42FUTU.US/);
  assert.equal(app.calls.some(call=>call.method!=='GET'),false);
});

test('expanded source records hide provider brands and links while preserving primary evidence links',async()=>{
  const key='a'.repeat(64),event={key,title:'经济发布',category:'macro',information:'new_fact',subjects:['US_MARKET'],
    fact_ids:[1,2,3],available_at:'2026-12-03T14:00:00Z',extracted_at:'2026-12-03T14:00:00Z',claims:[],exposures:[],
    uncertainties:['富途原始预期待核验'],falsifier:'核对后续修订',model:'bundle'};
  const report={generated_at:'2026-12-03T22:00:00Z',through:'2026-12-03',events:[event],windows:[],
    quality:{},release_surprises:[],gaps:[],interpretation:'条件关联'};
  const records=[{source:'Longbridge macrodata',data:{title:'长桥资料',url:'https://longbridge.com/news/123'}},
    {source:'SEC',data:{title:'正式公告',url:'https://www.sec.gov/Archives/example'}},
    {source:'Futu',data:{value:55.4,source:'富途',reference:'https://www.futunn.com/calendar'}}]
    .map(fact=>({fact,version:1,first_seen_at:'2026-12-03T14:00:00Z'}));
  const original=JSON.stringify(records),app=harness('/history?mode=events&event='+key,url=>
    url==='/v1/research/events'?report:url.startsWith('/v1/research/facts/by-id?')?records:undefined);
  await settle();
  const source=app.controls().find(item=>item.tagName==='DETAILS'&&item.textContent.includes('来源与待确认事项'));
  source.open=true;await source.events.toggle();await settle();
  assert.doesNotMatch(app.view(),/longbridge|futu|长桥|富途/i);assert.match(app.view(),/55.4/);
  assert.ok(app.controls().some(item=>item.tagName==='A'&&item.href==='https://www.sec.gov/Archives/example'));
  assert.equal(app.controls().some(item=>item.tagName==='A'&&/longbridge|futu/i.test(item.href)),false);
  assert.equal(JSON.stringify(records),original);assert.equal(app.calls.some(call=>call.method!=='GET'),false);
});

test('data service errors are neutral in page and task notices',async()=>{
  const app=harness('/market',url=>['/v1/ratings','/test-submit'].includes(url)?{status:503,detail:'Longbridge 与 Futu 暂时不可用'}:undefined);
  await settle();assert.match(app.view(),/数据服务/);assert.doesNotMatch(app.view(),/longbridge|futu/i);
  app.context.ResearchJobs.submit('/test-submit',null,'test','测试');await settle();
  assert.match(app.ids['app-notice'].textContent,/数据服务/);assert.doesNotMatch(app.ids['app-notice'].textContent,/longbridge|futu/i);
});

test('overnight observations show their trade date and paginated coverage separately from the civil date',async()=>{
  const key='a'.repeat(64),event={key,title:'夜间经济事件',category:'macro',information:'new_fact',subjects:['US_MARKET'],
    fact_ids:[],available_at:'2026-12-07T04:30:00Z',extracted_at:'2026-12-07T04:30:00Z',claims:[],exposures:[],uncertainties:[],falsifier:'核对后续',model:'fixture'};
  const row={event_key:key,symbol:'SPY.US',basis:'local_availability',clock_at:'2026-12-07T04:30:00Z',aligned_at:'2026-12-07T04:30:00Z',
    phase:'after',horizon_minutes:60,start_at:'2026-12-07T04:30:00Z',end_at:'2026-12-07T05:30:00Z',trade_date:'2026-12-07',
    sessions:['overnight'],overnight_regime:'exchange_23h',status:'observed',absolute_pct:.2,excess_pp:0,confounded_by:[],control_samples:0};
  const report={generated_at:'2026-12-07T06:00:00Z',through:'2026-12-04',events:[event],windows:[],quality:{},release_surprises:[],gaps:[],interpretation:'诊断',
    minute_study:{model_version:'minute-event/1.4',as_of:'2026-12-07T06:00:00Z',quality:{observed_windows:1},windows:[row],groups:[],gaps:[],protocol:{},interpretation:'按时段研究',
      coverage:[{symbol:'SPY.US',day:'2026-12-06',resource_revision:77,source_rows:2000,confirmed_bars:1380,traded_bars:1380,
        first_open:'2026-12-07T02:00:00Z',last_open:'2026-12-07T04:59:00Z',sessions:['overnight'],source_limit_reached:false,source_pages:2}]}};
  const app=harness('/history?mode=events&event='+key,url=>url==='/v1/research/events'?report:undefined);
  app.context.echarts={init:()=>({setOption(){},resize(){},dispose(){}})};await settle();
  assert.match(app.view(),/交易日 \/ 时段/);assert.match(app.view(),/2026-12-07 \/ 夜盘/);
  assert.match(app.view(),/2026-12-06 \/ 事件窗口/);assert.match(app.view(),/2 页；缺口逐窗核验/);
  assert.match(app.view(),/夜盘 · 新交易所夜盘/);assert.match(app.view(),/旧夜盘与新交易所夜盘分开汇总和匹配对照/);
  assert.match(app.view(),/每天和重要数据发布后更新经济判断/);assert.equal(app.calls.some(call=>call.method!=='GET'),false);
});

test('prelaunch coverage explicitly waits for real observations and never submits a task on read',async()=>{
  const report={generated_at:'2026-12-05T00:00:00Z',through:'2026-12-04',events:[],windows:[],quality:{},release_surprises:[],gaps:[],interpretation:'历史研究'};
  const app=harness('/history?mode=events',url=>url==='/v1/research/events'?report:undefined);await settle();
  assert.match(app.view(),/分钟行情覆盖核验/);assert.match(app.view(),/等待新时段开市/);assert.match(app.view(),/12\/7 10:00 北京/);
  assert.match(app.view(),/尚无新时段实盘结果/);assert.match(app.view(),/不调用 AI/);assert.equal(app.calls.some(c=>c.method!=='GET'),false);
});

test('coverage shows archived cross-midnight sources, gaps and maintenance exclusions without model scores',async()=>{
  const report={generated_at:'2026-12-08T02:47:00Z',through:'2026-12-07',events:[],windows:[],quality:{},release_surprises:[],gaps:[],interpretation:'历史研究'};
  const coverage={phase:'maintenance',starts_at:'2026-12-07T02:00:00Z',next_check_at:'2026-12-08T02:00:00Z',stale:true,
    report:{as_of:'2026-12-08T01:45:00Z',audited_through:null,remaining_closed_days:1,
      days:[{through:'2026-12-07',as_of:'2026-12-08T01:45:00Z',attempts:2,final:false,rows:[{symbol:'SPY.US',covered:1379,expected:1380,traded:1300,zero_volume:79,missing:1,wrong_session:0,status:'gaps',
        sources:[{day:'2026-12-06',revision:77},{day:'2026-12-07',revision:78}]}]}],
      maintenance:[{day:'2026-12-07',symbol:'SPY.US',checked_through:'2026-12-08T01:45:00Z',finished:false,excluded_records:45,excluded_traded:12,
        unavailable:false,source:{day:'2026-12-07',revision:78}}]}};
  const app=harness('/history?mode=events',url=>url==='/v1/research/events'?report:url==='/v1/research/minute-coverage'?coverage:undefined);await settle();
  assert.match(app.view(),/1379 \/ 1380/);assert.match(app.view(),/1300 \/ 79/);assert.match(app.view(),/存在缺口 \/ 2/);
  assert.match(app.view(),/维护窗口记录隔离/);assert.match(app.view(),/45 \/ 12/);assert.match(app.view(),/覆盖核验已延迟/);
  assert.match(app.view(),/已核验不等于全部通过/);assert.equal(app.calls.some(c=>c.method!=='GET'),false);
  assert.match(app.view(),/尚未完成首个交易日核验/);assert.doesNotMatch(app.view(),/尚未结束首个交易日/);
  const links=app.controls().filter(c=>c.tagName==='A').map(c=>c.href);
  assert.ok(links.some(h=>h.includes('day=2026-12-06')&&h.includes('revision=77')));
  assert.ok(links.some(h=>h.includes('day=2026-12-07')&&h.includes('revision=78')));
});

test('restored coverage jobs retain their task name and open the event history',async()=>{
  const current={...job('running'),scope:'market',symbol:'US_MARKET',model_version:'minute-coverage/1.0',task:{kind:'minute-coverage',through:'2026-12-04',bucket:'2026-12-07T02:15'}};
  const app=harness('/market',url=>url.startsWith('/v1/analysis-jobs?')?{worker_online:true,jobs:[current]}:undefined);await settle();
  assert.match(app.ids['job-list'].textContent,/分钟覆盖核验 · 执行中/);
  const links=descendants(app.ids['job-list']).filter(c=>c.tagName==='A');assert.ok(links.some(c=>c.href.endsWith('/history?mode=events')));
  assert.equal(app.calls.some(c=>c.method!=='GET'),false);
});

test('market shows Beijing session date rollover and same-session leaders, never on pinned reports',async()=>{
  const board={trade_day:'2026-12-14',as_of:'2026-12-15T00:30:00+08:00',interval_seconds:60,
    updates:{pre:'2026-12-14T21:30:00+08:00',close:'2026-12-15T05:15:00+08:00'},next_phase:{label:'盘后',at:'2026-12-15T05:00:00+08:00'},
    sectors:{'XLK.US':'信息技术'},stocks:{},slots:[
      {label:'夜盘',state:'ended',start:'2026-12-14T09:00:00+08:00',end:'2026-12-14T17:00:00+08:00',quotes:{},leaders:[]},
      {label:'盘中',state:'active',start:'2026-12-14T22:30:00+08:00',end:'2026-12-15T05:00:00+08:00',
       quotes:{'SPY.US':{pct:.5,at:'2026-12-15T00:29:00+08:00',valid:true},'XLK.US':{name:'信息技术',pct:1.23,at:'2026-12-15T00:29:00+08:00',valid:true}},
       leaders:['XLK.US'],requested:11,covered:1}]};
  const app=harness('/market',url=>url==='/v1/research/session-board'?board:undefined);
  await settle();
  for(const x of ['北京时间 · 美股四时段','美股交易日 2026-12-14','次日 05:00','信息技术 +1.23%','可比 1/11','12-15 05:15'])assert.ok(app.view().includes(x),x);
  const pinned=harness('/market?revision=42');await settle();
  assert.equal(pinned.calls.some(c=>c.url.includes('session-board')),false);
  assert.doesNotMatch(pinned.view(),/北京时间 · 美股四时段/);
});

test('historical backfill page is read-only until submission and shows only retrospective results',async()=>{
  const day='2026-12-22',url='/history?mode=backfill&date='+day,base='/v1/research/rating-backfills?day='+day;
  let state='available';
  const task={kind:'rating-backfill',day,period:'close',source_revision:123,source_job_id:'b'.repeat(32)};
  const run=()=>({...job(state),task,symbol:'US_MARKET',scope:'market'});
  const report={task,frozen_at:'2026-12-22T21:17:00Z',generated_at:'2026-12-23T06:02:00Z',
    source_version:'us-ratings/3.4.0',model:'test',audit:{through:day,revision:15,review:[],checked:21,sessions:64,gaps:['跨资产数据缺失']},
    cards:[{id:'US_MARKET',scope:'market',name:'美股市场',grade:3,reasons:['收盘样本','原始依据'],falsifier:'验证条件',macro_evidence_ids:[],event_evidence_ids:[],research_evidence_ids:[]}]};
  const app=harness(url,(path,options)=>{
    if(path.startsWith('/v1/analysis-jobs?'))return {worker_online:true,jobs:state==='available'?[]:[run()]};
    if(options.method==='POST'){state='queued';return run();}
    if(path===base)return {day,recent:[day],items:[
      {period:'pre',label:'盘前',state:'published'},
      {period:'query',label:'按需',state:'missing'},
      {period:'close',label:'收盘',source_revision:123,state,job:state==='available'?null:run(),
        report:state==='succeeded'?report:null,verification:{status:'matched',revision:18,observations:{'SPY.US':{raw_close:700,forward_close:699}}}}]};
  });
  await settle();
  assert.match(app.view(),/已有正式研判/);assert.match(app.view(),/无超时冻结包/);
  assert.equal(app.calls.some(x=>x.method==='POST'),false);
  const button=app.controls().find(x=>x.textContent==='补录收盘');
  await button.onclick();await settle();assert.equal(app.calls.filter(x=>x.method==='POST'&&x.url===base+'&period=close').length,1);
  assert.equal(app.context.ResearchJobs.targetPath(run()),url);
  state='succeeded';await app.context.ResearchJobs.refresh();await settle();
  for(const check of [/已补录/,/跨资产数据缺失/,/原始依据/,/验证条件/,/700 \/ 699/,/同日最新核验/])assert.match(app.view(),check);
  assert.equal(app.calls.filter(x=>x.method==='POST').length,1);
  assert.equal(app.context.location.pathname,'/history');
});

test('automatic backfill shows persistence and next attempt in Beijing time without a second submission',async()=>{
  const day='2026-12-22',task={kind:'rating-backfill',day,period:'close',automatic:true};
  const pending={...job('retry_wait'),task,next_attempt_at:'2026-12-23T08:07:03Z',message:'等待重试'};
  const app=harness('/history?mode=backfill&date='+day,path=>{
    if(path.startsWith('/v1/analysis-jobs?'))return {worker_online:true,jobs:[pending]};
    if(path.startsWith('/v1/research/rating-backfills?'))return {day,recent:[day],automatic_since:'2026-12-21T20:17:00Z',
      items:[{period:'close',label:'收盘',state:'retry_wait',job:pending,source_revision:123}]};
  });
  await settle();
  assert.match(app.view(),/自动补录自/);
  assert.match(app.view(),/下次尝试 .*16:07:03 北京/);
  assert.equal(app.controls().some(x=>x.textContent==='补录收盘'),false);
  assert.equal(app.calls.some(x=>x.method==='POST'),false);
});

test('reader summaries distinguish SPY direction from relative grades, neutral and missing data',async()=>{
  const app=harness('/market');await settle();
  const sentence=app.context.UI.ratingSentence;
  assert.match(sentence({scope:'market',grade:4}),/偏向看涨 SPY/);
  assert.match(sentence({scope:'sector',grade:4}),/可能跑赢 SPY/);
  assert.match(sentence({scope:'stock',grade:2}),/可能跑输 SPY/);
  assert.doesNotMatch(sentence({scope:'market',grade:3}),/看涨|看跌/);
  assert.match(sentence({scope:'stock',grade:null}),/资料还不够/);
});

test('sector leaders expand to one representative and a pinned page never reads live discovery',async()=>{
  const m={vs20:11.34,vs5:1.79,r5:7.96,r20:12.55,close:116.23,ma10:111.12,gap:4.6};
  const data={version:'test',as_of:'2026-12-23T10:01:00Z',through:'2026-12-22',top:['XLC.US'],revisions:{prices:5},
    rows:[{symbol:'XLC.US',name:'通信服务',stage:'右侧走强',metrics:m,path:[0,1,7,11.34],
      rating:{day:'2026-12-21',grade:4,streak:9,since:'2026-12-09'},rating_recent:true,reason:'收盘对比',leaders:['META.US'],
      missing:[],covered:5,above:4,sample:5,disclosed:5,stocks:[{symbol:'META.US',name:'Meta',stage:'领先，等回踩',metrics:m,weight:.21}]}]};
  const url='/v1/research/sector-discovery';
  const a=harness('/market',u=>u===url?data:undefined);await settle();
  assert.match(a.view(),/板块前三/);assert.match(a.view(),/META · 领先，等回踩/);
  const toggle=a.controls().find(e=>e.getAttribute('aria-label')==='展开通信服务代表股与筛选依据');
  toggle.onclick();assert.match(a.view(),/同模型连续看好 9 个交易日/);
  assert.ok(a.controls().find(n=>n.href?.endsWith('/stocks/META.US')));
  assert.ok(a.calls.every(c=>c.method==='GET'));
  const frozen=harness('/market?revision=42');await settle();
  assert.equal(frozen.calls.some(c=>c.url.includes('sector-discovery')),false);
});

test('sector scorecard keeps pending observations separate from finalized comparisons',async()=>{
  const pending={positive:0,total:0};
  const report={ranking:{...pending,days:0,first_due:'2027-01-25'},sector:pending,stock:pending,wait:pending,missed:0,rows:[]};
  const a=harness('/history?mode=validation',u=>u==='/v1/research/sector-discovery/validation'?report:undefined);
  await settle();
  assert.match(a.view(),/板块下钻选对了吗/);
  assert.match(a.view(),/第一批要等到 2027-01-25/);
  assert.match(a.view(),/代表股跑赢板块等到期/);
  assert.ok(a.calls.every(c=>c.method==='GET'));
});
