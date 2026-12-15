import base64
import hashlib
import hmac
import json
from datetime import datetime,date,timedelta,timezone
from types import SimpleNamespace as Obj
from unittest import TestCase
from unittest.mock import MagicMock,patch

from fastapi.testclient import TestClient
from pydantic import ValidationError
import httpx

from market_signal import sector_news as news, sector_digest as digest, sector_schedule as schedule, feishu_push as feishu
from market_signal.api import app

NOW=datetime(2026,12,11,19,tzinfo=timezone.utc)
URL='https://open.feishu.cn/open-apis/bot/v2/hook/'+'a'*36


def fixture():
    now=datetime.now(timezone.utc)
    snap=digest.Snapshot(period='manual',cutoff=now,price_day=now.date(),session='last_regular_close',
        benchmark={'SPY':{'pct':.32},'QQQ':{'pct':-.22},'VIX':{'last':23.72}},industries={},
        topics={'chips':dict(name='半导体',price={'pct':1.3},companies=['AMD.US'])},
        reports=[dict(id='a',title='芯片出口限制新闻',source='原稿',published_at=now.isoformat(),topics=['chips'])],
        macro={},upcoming=[],gaps=[],triggers=[],revisions={'feed':1})
    answer=dict(summary='市场分歧较大，需核对后续数据。',risk='利率变化会改变判断',watch='复核收盘行业强弱',
        bias='分歧',views=[dict(topic='chips',bias='利空',reason='出口政策影响客户订单',affected=['AMD.US'],news_ids=['a'])],
        urgent=False,lead_id='a')
    analysis=digest.Assessment.model_validate(answer)
    return digest.Report(key='fixture',created_at=now,snapshot=snap,input_revision=14,model='fixture',
        prompt_version='test',response_hash=digest.inputs_digest(answer),analysis=analysis)


class SectorTests(TestCase):
    def test_recovery_respects_normal_shutdown_and_restart_budget(self):
        from market_signal import service_watch as watch
        with patch.object(watch.subprocess,'Popen') as spawn,patch.object(watch.time,'sleep'),\
             patch.object(watch,'free',return_value=True),patch.object(watch.time,'time',return_value=1300),\
             patch.dict(watch.os.environ,{'MARKET_SIGNAL_WATCH_RESTARTS':'500,800,1200'}):
            for exit_code in (None,0,0xc000013a,1):watch.recover(exit_code)
            spawn.assert_not_called()
            self.assertEqual(watch.recent_attempts('bad,100,500,1200,1500',1300),[500,1200])

    def test_history_excludes_duplicates_and_unpublished_alerts(self):
        from market_signal.sector_history import measures
        r=fixture()
        data=measures([r,r],r.created_at,['chips'])
        self.assertEqual(data['1']['topics']['chips'],{'利空':1})
        r.snapshot.period='alert'
        self.assertEqual(measures([r],r.created_at,['chips'])['1']['editions'],0)

    def test_reconciled_close_uses_verified_adjacent_basis(self):
        from test_research_v4 import sample
        board=sample()
        x=board.checks['KO.US']
        x.pairs[board.sessions[-2]]=(200,100)
        x.pairs[board.sessions[-1]]=(101,101)
        board.checks['QQQ.US']=board.checks['SPY.US']
        obs={'eq':{'symbols':['KO.US']}}
        with patch.object(digest.research_v4,'checked_board',return_value=(69,board)):
            refs={}
            digest.reconcile_close(board.through,{'QQQ':{},'SPY':{}},{},obs,refs,[])
            self.assertEqual(obs['eq']['pct'],1)
            self.assertEqual(refs['price_quality'],69)
            x.blocked_edges.append(board.through)
            digest.reconcile_close(board.through,{'QQQ':{},'SPY':{}},{},obs,refs,[])
            self.assertIsNone(obs['eq']['pct'])

    def test_summer_winter_short_session_and_weekend(self):
        summer=news.schedule(date(2026,7,8))
        winter=news.schedule(date(2026,12,11))
        half=news.schedule(date(2026,11,27))
        self.assertEqual(summer['pre'].astimezone(timezone.utc).hour,12)
        self.assertEqual(winter['pre'].astimezone(timezone.utc).hour,13)
        self.assertEqual([d.strftime('%H:%M') for d in winter.values()],['08:30','11:30','15:30','16:15'])
        self.assertEqual(half['late'].strftime('%H:%M'),'12:30')
        self.assertEqual(half['close'].strftime('%H:%M'),'13:15')
        self.assertFalse(news.schedule(date(2026,12,25)))
        self.assertEqual(list(news.schedule(date(2026,12,12))),['weekly'])
        self.assertFalse(news.due(half['close']+timedelta(hours=1)))
        self.assertEqual(news.due(winter['mid'])[0],'mid')

    def test_merge_first_seen_no_history_future_or_duplicate(self):
        cfg=news.settings()
        row=dict(title='美国宣布芯片出口限制',time=(NOW-timedelta(minutes=3)).isoformat())
        feed=news.merge(None,cfg,{'chips':[row,row,dict(title='芯片未来',time=(NOW+timedelta(days=1)).isoformat())]},NOW)
        self.assertEqual(len(feed.articles),1)
        self.assertFalse(news.candidates(feed,cfg,NOW,[]))
        self.assertIn('compute',feed.failures)
        later=NOW+timedelta(minutes=2)
        event=dict(title='宣布半导体出口管制',time=(later-timedelta(seconds=10)).isoformat())
        x=news.merge(feed,cfg,{'chips':[row,event]},later)
        self.assertEqual(len(news.candidates(x,cfg,later,[])),1)
        self.assertEqual(x.articles[-1].first_seen,NOW)
        old=schedule.Admission(at=NOW,ids=['other'],topics=['chips'],job_id='test')
        self.assertEqual(news.candidates(x,cfg,later,[old]),[])
        self.assertEqual(news.candidates(x,cfg,later+timedelta(hours=3),[]),[])
        self.assertEqual(news.candidates(x,cfg.model_copy(update={'max_alerts_per_day':0}),later,[]),[])

    def test_alert_transfer_needs_direct_reference(self):
        r=fixture()
        a=r.analysis.model_dump()
        checked=digest.contract(r.snapshot)
        self.assertEqual(checked.model_validate(a).bias,'分歧')
        with self.assertRaises(ValidationError):checked.model_validate({**a,'urgent':True})
        with self.assertRaises(ValidationError):checked.model_validate({**a,'views':a['views']*2})
        for change in [{'news_ids':['bad']},{'news_ids':[]},{'affected':['BAD.US']}]:
            with self.assertRaises(ValidationError):checked.model_validate({**a,'views':[{**a['views'][0],**change}]})
        r.snapshot.period='alert'
        r.snapshot.triggers=['a']
        self.assertTrue(digest.contract(r.snapshot).model_validate({**a,'urgent':True}).urgent)

    def test_same_slot_never_bills_again_and_survives_restart(self):
        cfg=news.settings()
        with patch.object(schedule.briefing_ratings,'edition_ready',return_value=True),patch.object(schedule,'deepseek_agent',return_value=Obj(model='demo')),patch.object(schedule,'enqueue',side_effect=lambda x:x):
            a=schedule.admit_time(cfg,NOW.replace(hour=13,minute=30))
            b=schedule.admit_time(cfg,NOW.replace(hour=13,minute=50))
            self.assertEqual(digest.identity(a),digest.identity(b))
            self.assertNotEqual(digest.identity(a),digest.identity(a.model_copy(update={'period':'mid'})))
        with patch.object(digest,'committed_resource',return_value=(12,None,{})),patch.object(digest,'deepseek_json') as remote:
            self.assertEqual(digest.publish(a,lambda *x:None)[1],12)
            remote.assert_not_called()

    def test_job_generation_validates_model_and_freezes(self):
        r=fixture()
        r.snapshot.rating_changes=digest.briefing_ratings.Panel(model_version='local',baseline='private baseline',rows=[],gaps=[])
        cfg=news.settings()
        now=datetime.now(timezone.utc)
        task=news.BriefTask(period='manual',day=now.date(),bucket='test',deadline=now+timedelta(minutes=5),
            config_digest=news.fingerprint(cfg),engine='demo')
        values={}
        def read(key,model):
            if key not in values:raise digest.ResourceNotFound('not yet')
            return 5,None,values[key]
        def save(key,loader,model,ttl,**kwargs):
            values[key]=model.model_validate(loader()).model_dump(mode='json')
            return values[key]
        with patch.object(digest,'committed_resource',side_effect=read),patch.object(digest,'read_resource',side_effect=save),\
             patch.object(digest,'freeze',return_value=r.snapshot),patch.object(digest,'deepseek_agent',return_value=Obj(model='demo')),\
             patch.object(digest,'deepseek_json',return_value=('demo',r.analysis.model_dump_json())) as remote:
            key,rev=digest.publish(task,lambda *x:None)
            self.assertEqual(values[key]['input_revision'],5)
            self.assertEqual(values[key]['analysis']['lead_id'],'a')
            self.assertEqual(values[key]['snapshot']['rating_changes']['baseline'],'private baseline')
            self.assertNotIn('rating_changes',json.loads(remote.call_args.args[2]))
            digest.publish(task,lambda *x:None)
            remote.assert_called_once()


class FeishuTests(TestCase):
    def test_manual_midday_makeup_keeps_the_real_cutoff_and_separate_identity(self):
        moment=datetime(2026,12,14,17,16,tzinfo=timezone.utc)
        planned=news.schedule(moment.astimezone(news.NY).date())['mid']
        self.assertIsNone(news.due(moment))
        report=fixture()
        report.snapshot.period='mid'
        report.snapshot.cutoff=moment
        report.created_at=moment+timedelta(seconds=6)
        with patch.object(schedule,'deepseek_agent',return_value=Obj(model='fixture')):
            task=schedule.make(news.settings(),'mid','manual-makeup:'+planned.isoformat(),
                               moment+timedelta(minutes=15),moment)
        original=task.model_copy(update={'bucket':planned.isoformat()})
        self.assertNotEqual(digest.identity(task),digest.identity(original))
        self.assertIsNone(original.makeup_for)
        with patch.object(digest,'read',return_value=(555,report)),patch.object(feishu,'receipt',return_value=None),\
             patch('market_signal.research_jobs.result_job',return_value=Obj(task=task)),patch.object(feishu,'transmit') as send:
            body=feishu.push(555,dry_run=True)['payload']['card']
            self.assertIn('盘中补报',body['header']['title']['content'])
            self.assertIn('00:30',body['elements'][0]['text']['content'])
            self.assertIn('01:16:00',body['elements'][0]['text']['content'])
            self.assertNotIn('盘中补报',feishu.card(report,555)['card']['header']['title']['content'])
            send.assert_not_called()

    def test_webhook_ignores_local_app_credentials_and_rejects_other_fields(self):
        config=dict(webhook_url=URL,app_id='app-example',app_secret='unused-example',chat_id='chat-example')
        with patch.dict(feishu.os.environ,{},clear=True),patch.object(feishu,'ROOT') as root:
            source=root.__truediv__.return_value
            source.read_text.return_value=json.dumps(config)
            bot,state=feishu.local_bot()
            self.assertEqual(state,'ready')
            self.assertEqual(bot.webhook_url.get_secret_value(),URL)
            self.assertTrue(set(bot.model_dump()).isdisjoint({'app_id','app_secret','chat_id'}))
            del config['webhook_url']
            source.read_text.return_value=json.dumps(config)
            self.assertEqual(feishu.local_bot()[1],'unconfigured')
            source.read_text.return_value=json.dumps(dict(config,webhook_url=URL,unknown='value'))
            self.assertEqual(feishu.local_bot()[1],'invalid')
            source.read_text.return_value='{"webhook_url": "invalid",}'
            self.assertEqual(feishu.local_bot()[1],'invalid')

    def test_known_signature_and_url_boundary(self):
        bot=feishu.Bot(webhook_url=URL)
        self.assertTrue(bot.ready())
        for value in (URL+'?redirect=x',URL.replace('https','http'),URL.replace('.cn','.cn.test'),'http://127.0.0.1/'):
            self.assertFalse(feishu.Bot(webhook_url=value).ready())
        got=feishu.signed({'n':2},'example',NOW)
        key=(str(int(NOW.timestamp()))+'\nexample').encode()
        self.assertEqual(got['sign'],base64.b64encode(hmac.new(key,b'',hashlib.sha256).digest()).decode())
        self.assertNotIn('example',str(got))

    def test_card_is_self_contained_and_mentions_escaped(self):
        r=fixture()
        r.analysis.summary='<at id=all>大家</at> [点击](https://attacker.invalid) @all'
        content=feishu.card(r,1234)
        raw=json.dumps(content,ensure_ascii=False)
        self.assertLess(len(raw.encode()),feishu.MAX_BYTES)
        self.assertEqual(content['msg_type'],'interactive')
        for token in ['SPY','QQQ','VIX','半导体','风险','下一步','#1234']:self.assertIn(token,raw)
        for token in ['<at','@all','attacker.invalid','127.0.0.1','webhook_url']:self.assertNotIn(token,raw)

    def test_provider_errors_and_unknown_receipts(self):
        bot=feishu.Bot(webhook_url=URL)
        for status,obj,target in [(200,{'code':0},'sent'),(200,{'code':11232},'retry_wait'),
                (200,{'code':19024,'msg':URL},'rejected'),(429,{},'retry_wait'),(500,{},'uncertain'),
                (200,{'code':'0'},'uncertain'),(200,{},'uncertain')]:
            with patch('httpx.Client') as client:
                send=client.return_value.__enter__.return_value.post
                send.return_value=httpx.Response(status,json=obj)
                result=feishu.transmit(bot,{},NOW)
                self.assertEqual(result[0],target)
                self.assertNotIn(URL,str(result))
        with patch('httpx.Client') as client:
            client.return_value.__enter__.return_value.post.side_effect=httpx.ReadTimeout(URL)
            self.assertEqual(feishu.transmit(bot,{},NOW)[0],'uncertain')
        self.assertEqual(feishu.transmit(bot,{'title':'长'*7000},NOW)[0],'blocked')

    def test_repeated_post_uses_single_receipt_and_crash_does_not_resend(self):
        from market_signal import research_jobs
        r=fixture()
        bot=feishu.Bot(webhook_url=URL)
        logs=[]
        def save(key,fn,*args):logs.append(feishu.Delivery.model_validate(fn()))
        db=MagicMock()
        db.cursor.return_value.__enter__.return_value.fetchone.return_value=(1,)
        with patch.object(research_jobs,'database') as database,patch.object(feishu,'read_resource',side_effect=save),\
             patch.object(feishu,'receipt',side_effect=lambda k:logs[-1] if logs else None),\
             patch.object(feishu,'transmit',return_value=('sent','ok')) as send:
            database.return_value.__enter__.return_value=db
            a=feishu.deliver(4,r,bot,{})
            self.assertEqual(feishu.deliver(4,r,bot,{}),a)
            self.assertEqual([x.status for x in logs],['sending','sent'])
            logs.pop()
            self.assertEqual(feishu.deliver(4,r,bot,{})['status'],'uncertain')
            send.assert_called_once()

    def test_read_only_preview_origin_and_injection(self):
        c=TestClient(app)
        path='/v1/research/feishu/push'
        with patch.object(digest,'read',return_value=(4,fixture())),patch.object(feishu,'receipt',return_value=None),\
             patch.object(feishu,'deliver') as push,patch.object(feishu,'local_bot',return_value=(feishu.Bot(),'unconfigured')):
            result=c.post(path,json={'dry_run':True,'revision':4})
            self.assertEqual(result.status_code,200)
            self.assertEqual(c.post(path,json={'webhook_url':URL}).status_code,422)
            self.assertEqual(c.post(path,json={'dry_run':'false'}).status_code,422)
            self.assertEqual(c.post(path,headers={'origin':'https://invalid.test'}).status_code,403)
            self.assertEqual(c.post(path,json={}).status_code,409)
            push.assert_not_called()
