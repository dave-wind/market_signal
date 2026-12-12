from datetime import date, datetime, timedelta, timezone
from unittest import TestCase
from unittest.mock import MagicMock, patch

from fastapi.testclient import TestClient

from market_signal import ratings, research_stability as stability
from market_signal.api import app
from market_signal.validation_models import Checkpoint, StudyPlan, ValidationBoard, ValidationSettings


def close_rows(day, revision, version, grades, seconds=60):
    start = ratings.calendar().session_close(day).to_pydatetime()+timedelta(minutes=15)
    return [dict(request_day=day, status='succeeded', resource_revision=revision, payload_sha256='a'*64,
                 published_at=start, ready_at=start+timedelta(seconds=seconds),
                 model_version=version, model_name='fixture-model', symbol=symbol, grade=grade) for symbol,grade in grades.items()]


class ResearchStabilityTests(TestCase):
    def test_acceptance_waits_for_full_window_and_latches_first_qualifying_window(self):
        days=ratings.calendar().sessions_in_range('2026-12-11','2027-02-01').date
        def window(day,status='delivered',engine=stability.ACCEPTANCE_ENGINE):
            return stability.CloseWindow(session=day,status=status,model_version=stability.ACCEPTANCE_MODEL,model=engine)
        rows=[window(day) for day in days]
        rows[0]=window(days[0],'missing_job')
        rows[1]=window(days[1],engine='deepseek-flash')
        self.assertEqual(stability.delivery_acceptance(rows[:19])['status'],'collecting')
        self.assertEqual(stability.delivery_acceptance(rows[:20])['on_time'],18)
        first=stability.delivery_acceptance(rows[:21])
        self.assertEqual((first['status'],first['on_time'],first['start']),('passed',19,days[1]))
        self.assertEqual(stability.delivery_acceptance(rows[:21]+[window(day,'failed') for day in days[21:]]),first)

    def test_acceptance_9094_requires_maturity_and_matching_annual_source(self):
        stamp=datetime(2027,1,9,tzinfo=timezone.utc)
        start=date(2026,12,9)
        cal=ratings.calendar()
        points=[Checkpoint(source_revision=9094,source_sha256=stability.ACCEPTANCE_VALIDATION_SHA,
            model_version='us-ratings/3.3.0',symbol=f'TEST{i}.US',scope='stock',grade=3,published_at=stamp,
            available_at=stamp,entry_date=start,horizon=h,due_date=cal.session_offset(start,h).date(),
            status='diagnostic',prospective=True,result_pct=0,ai_direction=0,macro_conditions={})
            for h in (1,5,20) for i in range(17)]
        report=ValidationBoard(generated_at=stamp,data_through=date(2027,1,8),paper_closes={date(2026,12,8):9094},
            plan=StudyPlan(model_version=ratings.VERSION,activated_at=stamp,settings=ValidationSettings()),frozen_editions=1,
            covered_symbols=17,source_price_revisions={},summaries=[],condition_groups=[],gaps=[],checkpoints=points)
        from market_signal.validation_models import PaperHorizon
        horizons=[PaperHorizon.from_checkpoints(points[i:i+17]).model_dump(mode='json') for i in (0,17,34)]
        annual={'paper_closes':[dict(source_revision=9094,source_sha256=stability.ACCEPTANCE_VALIDATION_SHA,
            protocol='validation-protocol/1.0',targets=17,horizons=horizons)]}
        checks=lambda day: [r['status'] for r in stability.validation_acceptance(report,annual,day)]
        self.assertEqual(checks(date(2026,12,10)),['passed','pending','pending'])
        self.assertEqual(checks(date(2027,1,8)),['passed','passed','passed'])
        horizons[-1]['observed']=16
        self.assertEqual(checks(date(2027,1,8))[-1],'awaiting_annual')
        points[-1].result_pct=None
        self.assertEqual(checks(date(2027,1,8))[-1],'incomplete')

    def test_long_run_requires_all_three_gates_under_frozen_settings(self):
        now=datetime(2026,12,11,16,tzinfo=timezone.utc)
        board=stability.summarize([],{},date(2026,12,10),now)
        board.active_model=stability.ACCEPTANCE_MODEL
        paper={'entry':{'status':'passed'},'rebalance':{'status':'awaiting_restart'}}
        from market_signal import analysis_control
        config=analysis_control.Settings(mode='codex')
        with patch.object(stability,'delivery_acceptance',return_value={'status':'passed'}),\
                patch.object(stability,'validation_acceptance',return_value=[{'status':'passed'}]*3),\
                patch('market_signal.annual_review.latest',return_value={}),\
                patch('market_signal.paper_ledger.acceptance_audit',return_value=paper),\
                patch.object(analysis_control,'settings',return_value=config):
            self.assertEqual(stability.acceptance(board,None)['status'],'tracking')
            paper['rebalance']['status']='passed'
            self.assertEqual(stability.acceptance(board,None)['status'],'long_run')
            config.mode='deepseek'
            self.assertEqual(stability.acceptance(board,None)['status'],'settings_changed')

    def test_one_day_coverage_uses_the_original_delivered_revision_and_digest(self):
        day=date(2026,12,8)
        now=datetime(2026,12,11,15,tzinfo=timezone.utc)
        rows=close_rows(day,42,ratings.VERSION,{ratings.MARKET:4,'AAPL.US':4,'KO.US':4})
        board=stability.summarize([day],{day:rows},day,now)
        point=Checkpoint(source_revision=42,source_sha256='a'*64,model_version=ratings.VERSION,
            symbol=ratings.MARKET,scope='market',grade=4,published_at=rows[0]['published_at'],
            available_at=rows[0]['ready_at'],entry_date=date(2026,12,9),horizon=1,due_date=date(2026,12,10),
            status='diagnostic',prospective=True,result_pct=0,ai_direction=1,macro_conditions={})
        report=ValidationBoard(generated_at=now,data_through=date(2026,12,10),paper_closes={day:42},
            plan=StudyPlan(model_version=ratings.VERSION,activated_at=now,settings=ValidationSettings()),
            frozen_editions=1,covered_symbols=3,source_price_revisions={},summaries=[],condition_groups=[],gaps=[],
            checkpoints=[point,
                point.model_copy(update={'symbol':'AAPL.US','status':'awaiting_outcome','result_pct':None}),
                point.model_copy(update={'symbol':'KO.US','status':'missing_data','result_pct':None}),
                point.model_copy(update={'horizon':5}),
                point.model_copy(update={'source_revision':43}),point.model_copy(update={'source_sha256':'b'*64})])
        client=TestClient(app)
        with patch.object(stability,'latest',return_value=board),\
                patch('market_signal.research_validation.latest',return_value=report.model_dump(mode='json')):
            data=client.get('/v1/research/stability').json()
        self.assertEqual(data['delivered'],1)
        self.assertEqual(data['validation_through'],'2026-12-10')
        self.assertEqual(data['windows'][0]['one_day'],dict(horizon=1,due_date='2026-12-10',observed=1,pending=1,missing=1))

    def test_selects_first_verified_delivery_on_real_early_close_excludes_late_and_future(self):
        day=date(2026,11,27)
        rows=close_rows(day,11,'first',{ratings.MARKET:3,'XLP.US':None})
        later=close_rows(day,22,'second',{ratings.MARKET:4},90)
        now=rows[0]['ready_at']
        window,grades=stability.select_close(day,later+rows+rows,now)
        self.assertEqual((window.revision,window.ready_at.hour,window.delay_minutes),(11,18,1))
        self.assertEqual((window.targets,window.rated,grades['XLP.US']),(2,1,None))
        self.assertEqual(stability.select_close(day,later+rows,now+timedelta(days=1))[0].revision,11)
        late=[dict(rows[0],ready_at=datetime(2026,11,28,5,tzinfo=timezone.utc))]
        self.assertEqual(stability.select_close(day,late,now+timedelta(days=1))[0].status,'late')
        for invalid in ([dict(rows[0],published_at=rows[0]['published_at']-timedelta(seconds=1))],[rows[1]],later):
            as_of=now if invalid is later else now+timedelta(days=1)
            self.assertEqual(stability.select_close(day,invalid,as_of)[0].status,'unverified')

    def test_delivery_counts_days_and_churn_skips_gaps_version_changes_and_unrated(self):
        cal=ratings.calendar()
        days=list(cal.sessions_in_range('2026-11-30','2026-12-07').date)
        first={ratings.MARKET:4,'A.US':4,'B.US':2,'C.US':3,'D.US':None}
        second={ratings.MARKET:4,'A.US':2,'B.US':3,'C.US':3,'D.US':5}
        records={days[0]:close_rows(days[0],11,'v1',first),
                 days[1]:close_rows(days[1],12,'v1',second),days[3]:close_rows(days[3],14,'v1',first),
                 days[4]:close_rows(days[4],15,'v2',second),
                 days[5]:[dict(status='failed',symbol=None)]}
        board=stability.summarize(days,records,days[-1],datetime(2026,12,8,12,tzinfo=timezone.utc))
        self.assertEqual((len(board.windows),board.delivered,board.median_delay_minutes),(6,4,1))
        self.assertEqual([w.status for w in board.windows if not w.revision],['missing_job','failed'])
        model=next(row for row in board.grade_stability if row.model_version=='v1')
        self.assertEqual((model.adjacent_day_pairs,model.comparable_grades,model.unchanged_grades,model.direction_reversals),(1,4,2,1))
        self.assertEqual(next(row for row in board.grade_stability if row.model_version=='v2').comparable_grades,0)

    def test_switching_engine_within_one_rating_version_breaks_the_adjacent_pair(self):
        day1,day2=date(2026,12,3),date(2026,12,4)
        rows1=close_rows(day1,11,'v1',{ratings.MARKET:5})
        rows2=close_rows(day2,12,'v1',{ratings.MARKET:1})
        rows2[0]['model_name']='different-model'
        board=stability.summarize([day1,day2],{day1:rows1,day2:rows2},day2,datetime(2026,12,5,tzinfo=timezone.utc))
        groups={r.model:r.comparable_grades for r in board.grade_stability if r.model_version=='v1'}
        self.assertEqual(groups,{'fixture-model':0,'different-model':0})

    def test_rolls_window_only_after_new_york_midnight_and_never_counts_before_first_job(self):
        connection=MagicMock()
        cursor=connection.__enter__.return_value.cursor.return_value.__enter__.return_value
        cursor.fetchone.return_value={'first_day':date(2026,11,25)}
        with patch.object(stability,'database',return_value=connection),patch.object(stability,'_rows',return_value={}):
            at_close=stability.latest(datetime(2026,11,27,20,tzinfo=timezone.utc))
            self.assertEqual([w.session for w in at_close.windows],[date(2026,11,25)])
            self.assertEqual(at_close.open_window.session,date(2026,11,27))
            self.assertIsNone(stability.latest(datetime(2026,11,27,18,14,tzinfo=timezone.utc)).open_window)
            saturday=stability.latest(datetime(2026,11,28,5,tzinfo=timezone.utc))
            self.assertEqual([w.session for w in saturday.windows],[date(2026,11,25),date(2026,11,27)])
            self.assertIsNone(saturday.open_window)
            self.assertIsNone(saturday.median_delay_minutes)
            cursor.fetchone.return_value={'first_day':date(2025,1,2)}
            self.assertEqual(len(stability.latest(datetime(2026,11,28,5,tzinfo=timezone.utc)).windows),20)

    def test_paper_manifest_is_repeatable_pinned_and_does_not_fill_a_missing_session(self):
        day=date(2026,12,4)
        rows=close_rows(day,42,ratings.VERSION,{ratings.MARKET:4,'NVDA.US':2})
        book=ratings.PublishedEdition(model_version=ratings.VERSION,model='fixture',slot='close',
            published_at=rows[0]['published_at'],source_session=day,horizon=20,evidence={},revision_id=42,
            resource_key='rating/example/close',first_seen_at=rows[0]['ready_at'],history_date=day,
            cards=[ratings.Rated(id=r['symbol'],scope='market' if r['symbol']==ratings.MARKET else 'stock',
                grade=r['grade'],name=r['symbol'],previous=None,reasons=['冻结依据'],falsifier='反证') for r in rows])
        client=TestClient(app)
        with patch.object(stability,'database'),patch.object(stability,'_rows',return_value={day:rows}),\
             patch.object(ratings,'saved_rating',return_value=book) as read,patch.object(ratings,'publish') as publish:
            path='/v1/research/paper-signals/'
            first=client.get(path+str(day));self.assertEqual(first.status_code,200)
            body=first.json()
            self.assertEqual(client.get(path+str(day)).json(),body)
            self.assertEqual((body['source_revision'],body['source_sha256'],body['entry_close'],body['evaluation_close']),
                             (42,'a'*64,'2026-12-07','2027-01-06'))
            self.assertEqual([(r['signal_id'],r['symbol'],r['benchmark']) for r in body['signals']],
                             [('42:US_MARKET','SPY.US',None),('42:NVDA.US','NVDA.US','SPY.US')])
            self.assertEqual([r['scope'] for r in body['signals']],['market','stock'])
            self.assertEqual(body['model'],book.model)
            self.assertEqual(client.get(path+'2026-12-07').status_code,404)
            self.assertEqual(client.get(path+'0001-01-01').status_code,404)
            for row in rows:
                row['ready_at']=datetime(2026,12,5,5,tzinfo=timezone.utc)
            self.assertEqual(client.get(path+str(day)).status_code,404)
            self.assertEqual(read.call_count,2);read.assert_called_with(revision=42);publish.assert_not_called()

    def test_delivered_open_window_moves_into_statistics_once_at_new_york_midnight(self):
        day=date(2026,12,8)
        rows=close_rows(day,42,ratings.VERSION,{ratings.MARKET:3,'AAPL.US':4})
        midnight=datetime(2026,12,9,5,tzinfo=timezone.utc)
        connection=MagicMock()
        cursor=connection.__enter__.return_value.cursor.return_value.__enter__.return_value
        cursor.fetchone.return_value={'first_day':day}
        with patch.object(stability,'database',return_value=connection),patch.object(stability,'_rows',return_value={day:rows}):
            before=stability.latest(midnight-timedelta(microseconds=1))
            after=stability.latest(midnight)
        self.assertEqual((before.delivered,before.windows,before.open_window.revision),(0,[],42))
        self.assertEqual((after.delivered,after.windows,after.open_window),(1,[before.open_window],None))
