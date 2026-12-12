from datetime import date, datetime, timedelta, timezone
from unittest import TestCase
from unittest.mock import patch

from market_signal import model_experiments as experiments, ratings, resource_store


class ExperimentScoringTests(TestCase):
    def setUp(self):
        self.start = date(2026, 6, 1)
        self.stamp = datetime(2026, 6, 1, 14, tzinfo=timezone.utc)
        self.plan = experiments.ExperimentPlan(id='paired-test', hypothesis='Frozen public data comparison',
            comparison='public', protocol=experiments.PUBLIC_PROTOCOL, symbols=[ratings.MARKET],
            registered_at=self.stamp-timedelta(days=2), start=self.start, end=date(2026, 8, 25),
            model_version=ratings.VERSION, ai_model='fixture')
        days = list(ratings.calendar().sessions_in_range(self.start, '2026-07-15').date)
        self.through = days[20]
        self.prices = {'SPY.US': {day: 100+i for i, day in enumerate(days)}}

    def attempt(self, revision, stamp, c, d, seen=None):
        arms=[]
        for name, grade in [('C', c), ('D', d)]:
            edition=None
            if grade is not None:
                card=ratings.Rated(id=ratings.MARKET, name='市场', scope='market', grade=grade,
                    previous=None, reasons=['冻结测试'], falsifier='到期方向相反')
                edition=ratings.Edition(model_version=ratings.VERSION, model='fixture', slot='query',
                    published_at=stamp, source_session=self.start, horizon=20, cards=[card], evidence={})
            arms.append(experiments.ExperimentArm(arm=name, status='complete' if edition else 'failed', edition=edition))
        run=experiments.ExperimentRun(experiment_id=self.plan.id,plan_sha256=experiments.digest(experiments.plan_payload(self.plan)),
            input=experiments.FrozenInput(cutoff=stamp-timedelta(minutes=1), targets={ratings.MARKET:'市场'}, evidence={}, sha256=str(revision)),
            generated_at=stamp, common_entry=self.start, arms=arms)
        return revision, seen or stamp, run

    def score(self, runs, through=None):
        with patch.object(experiments,'plans',return_value=[self.plan]), patch.object(experiments,'_resources',return_value=runs), \
             patch.object(experiments,'continuation_policy',return_value=None), patch.object(resource_store,'save_report',side_effect=lambda _,report,model,**kw:report):
            return experiments.evaluate(through or self.through,self.prices)['summaries'][0]

    def test_two_incomplete_runs_cannot_manufacture_one_paired_forecast(self):
        runs=[self.attempt(1,self.stamp,4,None),self.attempt(2,self.stamp+timedelta(hours=1),None,2)]
        pair=self.score(runs)['pairs']['D-C']
        self.assertEqual(pair['dates'],0)
        self.assertIsNone(pair['accuracy_difference'])

    def test_latest_neutral_supersedes_earlier_direction(self):
        runs=[self.attempt(1,self.stamp,2,4),self.attempt(2,self.stamp+timedelta(hours=1),3,4)]
        pair=self.score(runs)['pairs']['D-C']
        self.assertEqual(pair['dates'],0)
        self.assertEqual(pair['neutral_targets'],1)

    def test_same_input_directional_forecast_scores_once(self):
        rows=[self.attempt(2,self.stamp,2,4),self.attempt(1,self.stamp,4,2)]
        pair=self.score(rows)['pairs']['D-C']
        self.assertEqual((pair['dates'],pair['accuracy_difference']),(1,1))

    def test_save_after_close_moves_whole_pair_to_next_entry(self):
        after_close=self.stamp.replace(hour=21)
        pair=self.score([self.attempt(1,self.stamp,2,4,seen=after_close)])['pairs']['D-C']
        self.assertEqual((pair['dates'],pair['awaiting_targets']),(0,1))

    def test_neutral_only_reduces_date_capacity_after_entry_close(self):
        run=self.attempt(1,self.stamp,3,3)
        total=len(ratings.calendar().sessions_in_range(self.plan.start,self.plan.end))
        early=self.score([run],ratings.calendar().previous_session(self.start).date())['pairs']['D-C']
        closed=self.score([run],self.start)['pairs']['D-C']
        self.assertEqual((early['max_possible_dates'],closed['max_possible_dates']),(total,total-1))

    def test_late_commits_and_mismatched_registrations_are_excluded(self):
        first=self.attempt(1,self.stamp,2,4)
        first[2].plan_sha256='other-plan'
        late=self.attempt(2,self.stamp,2,4,seen=datetime(2026,8,25,21,tzinfo=timezone.utc))
        early_input=self.attempt(3,self.stamp,2,4)
        early_input[2].input.cutoff=self.plan.registered_at-timedelta(seconds=1)
        result=self.score([first,late,early_input])
        self.assertEqual((result['excluded_runs'],result['pairs']['D-C']['dates']),(3,0))

    def test_retired_protocol_only_retains_possible_dates_already_predicted(self):
        self.plan.protocol='retired'
        pair=self.score([self.attempt(1,self.stamp,2,4)],self.start)['pairs']['D-C']
        self.assertEqual((pair['max_possible_dates'],pair['awaiting_targets']),(1,1))

    def test_adjacent_dates_do_not_give_weight_to_the_larger_symbol_set(self):
        self.plan.symbols.append('QQQ.US')
        first=self.attempt(1,self.stamp,2,4)
        first[2].input.targets['QQQ.US']='ETF'
        for arm in first[2].arms:
            arm.edition.cards.append(arm.edition.cards[0].model_copy(update={'id':'QQQ.US','scope':'sector','grade':4}))
        second=self.attempt(2,self.stamp+timedelta(days=1),4,2)
        self.prices['QQQ.US']={d:100+2*i for i,d in enumerate(self.prices['SPY.US'])}
        pair=self.score([first,second],max(self.prices['SPY.US']))['pairs']['D-C']
        self.assertEqual((pair['dates'],pair['accuracy_difference'],pair['incomplete_targets']),(2,-.25,1))
