from datetime import date, datetime, timedelta
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from market_signal import equity_sessions as sessions, turning_monitor as monitor, turning_points as model, turning_validation as validation
from market_signal.ratings import calendar


def ny(day, hour, minute=0):
    return datetime.fromisoformat(day).replace(hour=hour,minute=minute,tzinfo=sessions.NY)


def reading(**values):
    return model.Call(symbol='AAA.US',sector='SEC.US',market='SPY.US',benchmark='SEC.US',
                      cohort='cohort',kind='stock',**values)


class TurningPoints(unittest.TestCase):
    def test_full_sessions_early_close_maintenance_and_sunday_roll(self):
        d=date(2026,12,10)
        for hour,minute,phase in [(1,15,'overnight'),(6,15,'pre'),(11,15,'regular'),(18,15,'post')]:
            end=ny(str(d),hour,minute)
            self.assertIn(end,validation.slots(d))
            self.assertEqual(sessions.session_at(end-model.INTERVAL),phase)
            self.assertIsNotNone(monitor.request(end+monitor.LAG,d))
        self.assertIsNone(monitor.request(ny('2026-12-09',20,31),d))
        sunday=ny('2026-12-06',21,15)
        self.assertEqual(sessions.trading_day(sunday),date(2026,12,7))
        self.assertEqual(validation.following_bar(ny('2026-12-04',20,1)),sunday)
        self.assertNotIn(ny('2026-11-27',17,15),validation.slots(date(2026,11,27)))

    def test_real_clock_controls_never_use_future_and_new_overnight_ignores_legacy(self):
        end=ny('2026-12-10',1,15)
        sample={}
        for day in ('2026-12-04','2026-12-07','2026-12-08','2026-12-09','2026-12-10','2026-12-11'):
            ts=ny(day,1)
            sample[ts]=model.Bar(start=ts,open=100,close=101,volume=10,phase='overnight')
        for phase,(start,finish) in model.phase_windows(end).items():
            for t in (start,finish-model.INTERVAL):
                sample.setdefault(t,model.Bar(start=t,open=100,close=102,volume=20,phase=phase))
        tape=model.select_tape(sample,end,end+model.LAG,'digest',calendar())
        self.assertEqual(len(tape.controls),3)
        self.assertEqual(set(tape.phase_moves),{'pre','regular','post','overnight'})
        self.assertTrue(all(x.end<=end for x in tape.phase_moves.values()))
        self.assertTrue(all(x.change is not None for x in tape.phase_moves.values()))
        self.assertIsNone(model.select_tape(sample,end,end-model.LAG,'digest',calendar()).current)

    def test_generic_second_sector_and_no_self_breadth(self):
        group=model.Sector(name='通用行业',proxy='SEC.US',market='SPY.US',
                           members=['AAA.US','BBB.US','CCC.US','DDD.US'],targets=['AAA.US'],macro_exposure=1,basis='fixture')
        days=list(calendar().sessions_in_range('2026-10-30','2026-12-09').date)[-21:]
        last=ny('2026-12-10',9)
        legs=['AAA.US','BBB.US','CCC.US','DDD.US','SEC.US','SPY.US']
        checks,tapes={},{}
        for j,symbol in enumerate(legs):
            values=[100+(.2*i if symbol=='SPY.US' else -.4*i)+(i%3)*(.1+.04*j) for i in range(21)]
            checks[symbol]=SimpleNamespace(pairs={d:(v,v) for d,v in zip(days,values)},blocked_days=[],blocked_edges=[])
            px=values[-1]*(1+.01*(5-j))
            current=model.Bar(start=last-model.INTERVAL,open=px/(1+.002*(6-j)),close=px,volume=260,phase='pre')
            controls=[model.Bar(start=last-timedelta(days=i),open=100,close=100+(i-2)*(.07+.03*j),volume=90+i,phase='pre') for i in (1,2,3,4)]
            tapes[symbol]=model.Tape(current=current,controls=controls,received_at=last)
        call=model.assess(group,'AAA.US',tapes,checks,days,model.Macro(score=.3))
        self.assertEqual((call.trend,call.absolute_warning.candidate,call.scenario),('up','up','rebound'))
        self.assertEqual(set(call.eligible_peers),{'BBB.US','CCC.US','DDD.US'})
        gap=model.assess(group,'AAA.US',tapes,checks,days,model.Macro(),excluded=['BBB.US','CCC.US'])
        self.assertEqual(gap.trend,'insufficient')
        self.assertIsNone(gap.candidate)
        self.assertEqual(model.classify(.08,.1,.25),'range')
        self.assertEqual(model.classify(.08,.1,2),'mixed')
        self.assertEqual(model.classify(-.6,-1,-1),'down')

    def test_first_warning_is_immutable_across_repeats_and_missing_inputs(self):
        end=ny('2026-12-10',9)
        expires=ny('2026-12-16',16)
        first=reading(trend='up',relative_trend='up',candidate='up',absolute_warning=model.Warning(candidate='up'))
        model.advance(first,None,end,end+model.LAG,expires)
        gap=reading()
        model.advance(gap,first,end+model.INTERVAL,end+model.INTERVAL+model.LAG,expires)
        self.assertEqual((gap.absolute_warning.state,gap.origin,gap.direction),('tracking',end,'up'))
        f=dict(relative_pp=-1,bar_relative_pp=-1,sector_pp=1,underperform_share=0,
               absolute_pct=1,bar_absolute_pct=1,sector_pct=2,down_share=0)
        last=reading(trend='up',relative_trend='down',factors=f)
        model.advance(last,gap,end+2*model.INTERVAL,end+2*model.INTERVAL+model.LAG,expires)
        self.assertEqual((last.state,last.absolute_warning.state),('invalidated','tracking'))
        later=reading()
        model.advance(later,last,expires,expires+model.LAG,expires)
        self.assertEqual(later.absolute_warning.state,'expired')

    def test_real_receipt_controls_entry_and_holiday_fifth_close(self):
        cal=calendar();issue=ny('2026-12-10',15,46)
        origin=dict(published=issue,call=reading(factors={'absolute_vol_pct':1,'relative_vol_pp':1}))
        self.assertEqual(validation.price_outcome(origin,1,{},SimpleNamespace(through=issue.date()),issue)['status'],'no_entry_before_close')
        self.assertEqual(monitor.due_days(ny('2026-12-23',18)),(date(2026,12,24),date(2026,12,31)))
        issue=ny('2026-12-10',8,51);origin['published']=issue
        first=ny('2026-12-10',9)
        self.assertEqual(validation.price_outcome(origin,5,{},None,first)['status'],'awaiting_entry')
        self.assertEqual(validation.price_outcome(origin,5,{},None,first+timedelta(hours=1))['status'],'missing_entry')
        days=list(cal.sessions_in_range('2026-12-10','2026-12-16').date)
        def price_check(values):
            return SimpleNamespace(pairs={d:(v,v) for d,v in zip(days,values)},blocked_days=[],blocked_edges=[],findings=[])
        symbols=['AAA.US','SEC.US','SPY.US']
        audit=SimpleNamespace(through=days[-1],checks={s:price_check(([100,105,98,100,100.1] if s=='AAA.US' else [100]*5)) for s in symbols})
        b=model.Bar(start=first-model.INTERVAL,open=100,close=100,volume=10,phase='pre')
        w=SimpleNamespace(tape={s:SimpleNamespace(current=b,source_hash='hash') for s in symbols})
        result=validation.price_outcome(origin,5,{first:(5,first+model.LAG,w)},audit,ny('2026-12-16',17))
        self.assertEqual((result['status'],result['absolute_state'],result['entry_at']),('observed','mixed',first))
        audit.checks['AAA.US'].blocked_edges=[days[1]]
        self.assertEqual(validation.price_outcome(origin,5,{first:(5,first+model.LAG,w)},audit,ny('2026-12-16',17))['status'],'missing_prices')

    def test_misses_require_full_enrollment_and_eligible_no_alert_observations(self):
        cal=calendar()
        start=date(2026,12,1);through=date(2026,12,10)
        days=list(cal.sessions_in_range(start,through).date)
        ends=[(d,t) for d in days for t in validation.slots(d)]
        none=reading(trend='range',relative_trend='range')
        def sample(i,d,t,call):
            return dict(day=d,end=t,published=t+timedelta(minutes=2),call=call,revision=i,phase=sessions.session_at(t-model.INTERVAL))
        samples=[sample(i,d,t,none) for i,(d,t) in enumerate(ends)]
        truth={d:(cal.session_close(d).to_pydatetime(),'up' if d==through else None) for d in days}
        def stats(rows):return validation.confirmation_metrics(rows,truth,rows[0]['published'],start,through,cal)
        self.assertEqual(stats(samples)[0]['missed'],1)
        sparse=[s for s in samples if s['day']==through and s['phase']=='pre'][:2]
        self.assertEqual((stats(sparse)[0]['missed'],stats(sparse)[0]['unobservable_events']),(0,1))
        s=next(s for s in samples if s['day']==days[-2] and s['phase']=='regular')
        s['call']=reading(state='started',direction='up',trend='up',relative_trend='up')
        a,alerts,_=stats(samples)
        self.assertEqual((a['events_caught'],a['early_hits'],a['false_alerts'],a['matured']),(1,1,0,0))
        self.assertGreater(alerts[0]['lead_minutes'],0)
        self.assertIsNone(a['false_alarm_share'])
        s['call']=reading(state='started',direction='down',trend='down',relative_trend='down')
        self.assertEqual(stats(samples)[0]['missed'],1)

    def test_false_alerts_duplicates_and_recorded_calibration(self):
        cal=calendar();start=date(2026,12,1);through=date(2026,12,10);at=ny(str(start),10)
        daily={d:(cal.session_close(d).to_pydatetime(),None) for d in cal.sessions_in_range(start,through).date}
        initial=reading(state='started',direction='up',confirmation_frequency=.7,pooled_frequency=.6)
        tracking=reading(state='tracking',direction='up')
        samples=[dict(day=start,end=at,published=at+timedelta(minutes=i+1),revision=i+1,call=c,phase='regular') for i,c in enumerate((initial,tracking))]
        stats,alerts,_=validation.confirmation_metrics(samples,daily,at,start,through,cal)
        self.assertEqual((stats['alerts'],stats['false_alerts'],stats['false_alarm_share']),(1,1,1))
        self.assertAlmostEqual(validation.walk_forward_alerts(alerts,through)['brier'],.49)
        daily.pop(start)
        stats,_,_=validation.confirmation_metrics(samples,daily,at,start,through,cal)
        self.assertEqual((stats['unscorable'],stats['false_alerts']),(1,0))
        self.assertIsNone(validation.block_interval([(start,True)]*100))

    def test_independent_close_turn_needs_opposite_setup_and_is_first_in_run(self):
        cal=calendar()
        days=list(cal.sessions_in_range('2026-11-16','2026-12-08').date)
        values=[120-i for i in range(len(days))]
        values[-3:]=[128,129,130]
        def check(xs):
            return SimpleNamespace(pairs={d:(x,x) for d,x in zip(days,xs)},blocked_days=[],blocked_edges=[])
        audit=SimpleNamespace(sessions=days,checks={'A.US':check(values),'B.US':check([100]*len(days))})
        for bench in (None,'B.US'):
            truth=validation.independent_turns(audit,'A.US',bench,cal)
            self.assertEqual([d for d,(_,side) in truth.items() if side=='up'],[days[-3]])
            self.assertEqual(truth[days[-3]][0],cal.session_close(days[-3]).to_pydatetime())

    def test_stale_macro_keeps_dated_releases_without_directional_weight(self):
        at=ny('2026-12-10',9);older=at-timedelta(minutes=5)
        raw=dict(as_of=older.isoformat(),status='partial',state_score=.8,outlook='分歧',factors=[],
                 release_quality=[dict(name='通胀',actual=2.9,available_at=older.isoformat()),
                                  dict(name='尚未公开',actual=3.1,available_at=(at+model.LAG).isoformat())],upcoming=[])
        with patch.object(monitor,'resources_at',return_value={monitor.macro_factors.KEY:(50,older,raw)}):
            outcome=monitor.macro_at(at)
        self.assertEqual((outcome.status,outcome.score,[r['name'] for r in outcome.releases]),('stale',None,['通胀']))

    def test_no_retroactive_publication(self):
        end=ny('2026-12-08',11)
        archive=monitor._build(None,end,monitor.plan(),lambda *args:None)
        self.assertEqual(archive.calls,{})
        self.assertIn('过期',archive.issue)
        self.assertIsNone(archive.probability_up)
