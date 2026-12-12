from datetime import date, datetime, timedelta, timezone
from unittest import TestCase

from market_signal import probability_research as research
from market_signal.market_state import STATES
from market_signal.ratings import calendar


def forecast(origin, **updates):
    values = dict(model_version='market-state/1.0', issued_at=calendar().session_close(origin)+timedelta(minutes=1),
        origin=origin, due=calendar().session_offset(origin,5).date(), training_through=origin,
        input_sha256='a'*64, source_revision=1, probabilities=dict(zip(STATES,[.7,.1,.1,.1])),
        unconditional={s:.25 for s in STATES}, current_state='risk_on')
    return research.Forecast(**{**values, **updates})


class ProbabilityTests(TestCase):
    def test_missing_prices_or_issue_after_target_prevents_scoring(self):
        cal = calendar()
        days = list(cal.sessions_in_range('2026-10-01','2026-12-02').date)
        closes = {day:100+i for i,day in enumerate(days)}
        f = forecast(date(2026,11,16))
        rows, missing, pending = research.resolve([('1',f)], closes, date(2026,12,2))
        self.assertEqual(len(rows),1)
        self.assertEqual(rows[0][2],'risk_on')
        del closes[date(2026,11,18)]
        self.assertEqual(research.resolve([('1',f)], closes, date(2026,12,2))[1],1)
        f.issued_at = cal.session_close(f.due)+timedelta(seconds=1)
        self.assertEqual(research.resolve([('1',f)], closes, date(2026,12,2))[1],1)

    def test_calibrator_cannot_use_later_outcomes(self):
        plan = research.CalibrationPlan(activated_at='2026-01-01T00:00:00Z', model_version='market-state/1.0',
            calibration_end='2026-06-01', evaluation_end='2026-12-01', minimum_dates=1)
        early, late = forecast(date(2026,5,1)), forecast(date(2026,7,1))
        rows = [('early',early,'risk_on'),('late',late,'risk_off')]
        fitted = research.fit_calibrator(rows,plan)
        self.assertEqual(fitted.training_ids,['early'])
        self.assertEqual(fitted.temperature,.5)
        rows[-1] = ('late',late,'risk_on')
        self.assertEqual(research.fit_calibrator(rows,plan).temperature,fitted.temperature)

    def test_reliability_brier_and_logloss_use_defined_four_state_target(self):
        f = forecast(date(2026,5,1))
        rows = [('one',f,'risk_on')]
        score = research.scores(rows,lambda row:row.probabilities)
        self.assertAlmostEqual(score['brier'],.12)
        self.assertEqual(len(research.reliability(rows)),4)
        scaled = research.temperature_scale(f.probabilities,1)
        self.assertAlmostEqual(scaled['risk_on'],.7)
