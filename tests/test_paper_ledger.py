from datetime import date,datetime,timedelta,timezone
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

from market_signal import paper_ledger as ledger, ratings
from market_signal.research_stability import PaperBatch,PaperSignal
from market_signal.resource_store import ResourceUnavailable


class LedgerTests(TestCase):
    def setUp(self):
        self.policy=ledger.Policy(activated_at='2026-12-08T15:00:00Z',sector_proxies=['XLK.US'])
        self.entry=date(2026,12,9);self.due=ratings.calendar().session_offset(self.entry,20).date()
        self.batch=PaperBatch(session='2026-12-08',source_revision=12,source_sha256='a'*64,model='fixture',model_version='fixture',
            published_at='2026-12-08T21:19:00Z',ready_at='2026-12-08T21:19:01Z',entry_close=self.entry,evaluation_close=self.due,
            signals=[PaperSignal(signal_id='12:'+('US_MARKET' if t=='market' else s),symbol=s,scope=t,grade=g,benchmark=None if t=='market' else 'SPY.US')
                     for s,t,g in [('SPY.US','market',5),('KO.US','stock',4),('XLK.US','sector',5),('WMT.US','stock',3),('UNKNOWN.US','stock',5)]])
    def receipt(self,when=None):
        return ledger.plan_receipt(self.policy,self.batch,when or self.batch.ready_at,100000,None,{'KO.US':'stock','UNKNOWN.US':'leveraged_etf'})
    def mark(self,day,prior,receipt,prices,block=()):
        prev=ratings.calendar().previous_session(day).date();now=ratings.calendar().session_close(day).to_pydatetime()+timedelta(minutes=16)
        checks={s:SimpleNamespace(pairs={prev:(old,adjold),day:(new,adjnew)},blocked_days=[],blocked_edges=[day] if s in block else [])
                for s,(old,adjold,new,adjnew) in prices.items()}
        audit=SimpleNamespace(through=day,generated_at=now,checks=checks)
        return ledger.mark(self.policy,day,11 if prior else None,prior,15 if receipt else None,receipt,16,audit,now)
    def test_receive_once_in_the_permitted_interval_and_only_supported_longs(self):
        r=self.receipt();self.assertEqual(r.weights,{'KO.US':.2,'XLK.US':.2})
        self.assertEqual(self.receipt(r.cutoff_at).status,'missed')
        self.assertEqual(ledger.confirmed(r.model_dump(),r.cutoff_at.replace(tzinfo=None)).status,'missed')
        with self.assertRaises(ValueError):
            ledger.plan_receipt(self.policy.model_copy(update={'activated_at':self.batch.ready_at+timedelta(seconds=1)}),
                                self.batch,r.cutoff_at,100000,None,{})
    def test_fills_costs_split_consistency_and_missing_prices(self):
        prices={'SPY.US':(100,100,100,100),'KO.US':(100,100,100,100),'XLK.US':(200,200,200,200)}
        r=self.receipt();mark=self.mark(self.entry,None,r,prices)
        self.assertEqual(len(mark.fills),2);self.assertGreater(mark.total_cost_usd,0)
        self.assertAlmostEqual(mark.nav_usd,100000-mark.total_cost_usd)
        next_day=ratings.calendar().next_session(self.entry).date()
        prices['KO.US']=(100,50,50,50)
        held=self.mark(next_day,mark,None,prices)
        self.assertEqual(held.fills,[]);self.assertEqual(held.nav_usd,mark.nav_usd)
        with self.assertRaises(ResourceUnavailable):self.mark(next_day,mark,None,prices,block=['KO.US'])
        empty=self.mark(self.entry,None,self.receipt(r.cutoff_at),prices)
        self.assertEqual((empty.action,empty.cash_usd,empty.fills),('missed',100000,[]))
        exit_mark=self.mark(next_day,mark.model_copy(update={'expires':next_day}),None,prices)
        self.assertEqual(exit_mark.positions_usd,{})
        self.assertEqual({f['side'] for f in exit_mark.fills},{'sell'})
    def test_full_rebalance_never_borrows_to_pay_costs(self):
        names=[f'F{i}.US' for i in range(5)];prices={s:(100,100,100,100) for s in ['SPY.US',*names]}
        r=self.receipt().model_copy(update={'weights':{s:.2 for s in names}})
        d=self.mark(self.entry,None,r,prices)
        self.assertGreaterEqual(d.cash_usd,0);self.assertAlmostEqual(d.nav_usd,100000-d.total_cost_usd)
        self.assertTrue(all(v<=20000 for v in d.positions_usd.values()))

    def test_legacy_entry_replays_exact_sequential_sum_without_tolerating_changes(self):
        from math import fsum, nextafter, inf
        names=[f'F{i}.US' for i in range(8)]
        prices={s:(100,100,100,100) for s in ['SPY.US',*names]}
        prior=self.mark(self.entry,None,None,prices)
        day=ratings.calendar().next_session(prior.day).date()
        receipt=self.receipt().model_copy(update={
            'entry_close':day,'source_revision':ledger.ACCEPTANCE_RATING,
            'weights':{s:1/8 for s in names}})
        current=self.mark(day,prior,receipt,prices).model_copy(update={
            'receipt_revision':ledger.ACCEPTANCE_RECEIPT})
        # Build the historical total independently from the eight identical fills.
        value=current.fills[0]['notional_usd']
        nav=value+value+value+value+value+value+value+value
        modern=fsum(current.positions_usd.values())
        self.assertNotEqual(nav,modern)
        def totals(amount):
            return current.model_copy(update={'nav_usd':amount,
                'max_drawdown_pct':100*(amount/prior.peak_usd-1)})
        original=totals(nav)
        archive={11:prior,21:original}
        def read(key,model,rid=None):
            if model is ledger.RestartProof:raise ledger.ResourceNotFound()
            return rid,None,archive[rid].model_dump(mode='json')
        with patch.object(ledger,'committed_resource',side_effect=read), \
             patch.object(ledger,'close_receipt',return_value=receipt), \
             patch.object(ledger.research_stability,'paper_signals',return_value=self.batch), \
             patch.object(ledger.ratings,'saved_rating',return_value=SimpleNamespace(evidence={})), \
             patch.object(ledger,'plan_receipt',return_value=receipt), \
             patch.object(ledger.price_quality,'read_board',return_value=(16,None,{})), \
             patch.object(ledger.price_quality.Board,'model_validate'), \
             patch.object(ledger,'mark',return_value=totals(modern)):
            def check():
                return ledger.audited_day((ledger.PREFIX+'day:'+str(day),1,21),self.policy,first=True)['status']
            self.assertEqual(check(),'awaiting_restart')
            for field in ('total_cost_usd','max_drawdown_pct','nav_usd'):
                with self.subTest(field=field):
                    archive[21]=original.model_copy(update={field:nextafter(getattr(original,field),-inf)})
                    self.assertEqual(check(),'problem')
            archive[21]=original.model_copy(deep=True)
            archive[21].fills[0]['quantity']+=.01
            self.assertEqual(check(),'problem')

    def test_acceptance_replays_pinned_rebalance_and_requires_restart_proof(self):
        prices={'SPY.US':(100,100,101,101),'KO.US':(100,100,110,110),'XLK.US':(200,200,195,195)}
        prior=self.mark(self.entry,None,self.receipt(),prices)
        cal=ratings.calendar();day=cal.next_session(prior.day).date()
        ready=cal.session_close(prior.day).to_pydatetime()+timedelta(minutes=20)
        batch=self.batch.model_copy(update={'source_revision':22,'session':prior.day,'entry_close':day,
            'published_at':ready,'ready_at':ready,'evaluation_close':cal.session_offset(day,20).date(),
            'signals':[s.model_copy(update={'signal_id':s.signal_id.replace('12:','22:')}) for s in self.batch.signals]})
        types={'KO.US':'stock'}
        receipt=ledger.plan_receipt(self.policy,batch,ready,prior.nav_usd,11,types)
        now=cal.session_close(day).to_pydatetime()+timedelta(minutes=15)
        checks={s:ledger.price_quality.PriceCheck(pairs={prior.day:(a,b),day:(c,d)},missing=[],source_gaps=[],
            duplicates=0,rejected={},findings=[],blocked_days=[],blocked_edges=[],vintage='fixture',changed_days=[])
            for s,(a,b,c,d) in prices.items()}
        audit=ledger.price_quality.Board(through=day,generated_at=now,sessions=[prior.day,day],checks=checks,status='clean')
        row=ledger.mark(self.policy,day,11,prior,15,receipt,16,audit,now)
        proof=ledger.RestartProof(receipt_revision=15,checked_at=now+timedelta(seconds=1))
        archive={11:prior,21:row}
        def read(key,model,rid=None):
            if model is ledger.RestartProof:
                if proof.checked_at<now:raise ledger.ResourceNotFound()
                return 25,None,proof.model_dump(mode='json')
            return rid,None,archive[rid].model_dump(mode='json')
        with patch.object(ledger,'committed_resource',side_effect=read),patch.object(ledger,'close_receipt',return_value=receipt),\
                patch.object(ledger.research_stability,'paper_signals',return_value=batch),\
                patch.object(ledger.ratings,'saved_rating',return_value=SimpleNamespace(evidence={'product_types':types})),\
                patch.object(ledger.price_quality,'read_board',return_value=(16,None,audit.model_dump(mode='json'))):
            link=(ledger.PREFIX+'day:'+str(day),1,21)
            passed=ledger.audited_day(link,self.policy,first=False)
            self.assertEqual((passed['status'],passed['fills']),('passed',len(row.fills)))
            proof.checked_at=now-timedelta(seconds=1)
            self.assertEqual(ledger.audited_day(link,self.policy,first=False)['status'],'awaiting_restart')
            self.assertEqual(ledger.audited_day((link[0],2,21),self.policy,first=False)['status'],'problem')
            archive[21]=row.model_copy(update={'total_cost_usd':0})
            self.assertEqual(ledger.audited_day(link,self.policy,first=False)['status'],'problem')

    def test_restart_does_not_accept_duplicate_or_changed_pins(self):
        day='2026-12-11'
        key=ledger.PREFIX+'day:'+day
        receipt=ledger.PREFIX+'receipt:2026-12-10'
        before=((receipt,13807,'a'*64,'2026-12-10 21:22:07'),(key,14600,'b'*64,'2026-12-11 21:22:07'))
        entry={'status':'awaiting_restart','day':day,'revision':14600}
        with patch.object(ledger,'acceptance_restart_pins',return_value=before),\
                patch.object(ledger,'acceptance_audit',return_value={'entry':entry}),\
                patch.object(ledger,'read_resource') as write:
            ledger.confirm_acceptance_restart(before)
        self.assertEqual(write.call_args.args[0],ledger.PREFIX+'restart:14600')
        self.assertEqual(write.call_args.args[1]()['receipt_revision'],13807)
        with patch.object(ledger,'acceptance_restart_pins',return_value=before+((key,14700,'b'*64,'2026-12-11 21:30:00'),)),\
                patch.object(ledger,'read_resource') as write:
            with self.assertRaises(RuntimeError):ledger.confirm_acceptance_restart(before)
        write.assert_not_called()
