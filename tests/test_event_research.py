from datetime import datetime, date, timedelta, timezone
from unittest import TestCase
from unittest.mock import patch
from types import SimpleNamespace
from pydantic import ValidationError

from market_signal.event_models import FactVersion, Event, EventExtraction, ExtractionBatch, EventClaim,Exposure
from market_signal import event_research as research, event_store as store
from market_signal import news_batches, research_jobs as jobs, ratings
from market_signal.event_models import NewsReview
from market_signal.ratings import calendar
from market_signal.resource_store import ResourceUnavailable


def version(identity=1, *, collected='2026-11-25T14:00:00Z', title='Company raises full-year revenue guidance'):
    fact = research.article_fact({'title': title, 'source': 'issuer', 'published_at': '2026-11-25T13:00:00Z',
                                 'url': 'https://example.com/news/1?utm_source=test'}, 'NVDA.US', datetime.fromisoformat(collected))
    return FactVersion(id=identity, version=1, sha256=store.digest({}), first_seen_at=fact.collected_at,
                       available_at=fact.available_at, fact=fact)


class EventResearchTests(TestCase):
    def test_calendar_indicator_prefix_is_resolved_and_future_forecast_is_archived(self):
        collected=[]
        data={'days':[{'events':[{'id':'NFP-event','series_id':'ind:30771890','timestamp':'2090-01-01T13:30:00Z',
            'period':'2089-12','actual':None,'estimate':'90','previous':'100','unit':'人','multiplier':'1000'}]}]}
        with patch.object(store,'save_fact',side_effect=lambda value:collected.append(value)):
            research.archive_calendar(data)
        self.assertEqual(collected[0].subject,'30771890')
        self.assertEqual(collected[0].data['forecast_value'],'90')
        self.assertIsNone(collected[0].published_at)
    def test_news_keys_ignore_tracking_but_preserve_source_and_symbol_relationships(self):
        a = version().fact
        b = research.article_fact({**a.data, 'url': 'https://example.com/news/1?utm_campaign=x', 'published_at': a.published_at.isoformat()}, 'NVDA.US', a.collected_at)
        self.assertEqual(a.key, b.key)
        self.assertEqual(a.available_at, a.collected_at)
        self.assertNotEqual(a.key, research.article_fact({**a.data, 'published_at': a.published_at.isoformat()}, 'AMD.US', a.collected_at).key)

    def test_repeated_headline_does_not_erase_known_body_or_create_a_false_retraction(self):
        headline=version().fact
        detailed=headline.model_copy(deep=True)
        detailed.data.update(body='Full issuer statement names NVIDIA and reports facts',verified_entities=['NVDA.US'])
        merged=store.retain_known_detail(headline,detailed)
        self.assertEqual(merged.data,detailed.data)
        corrected=headline.model_copy(deep=True)
        corrected.data['title']='Correction: issuer withdraws guidance'
        self.assertNotIn('body',store.retain_known_detail(corrected,detailed).data)

    def test_forecast_captured_after_publication_never_becomes_a_pre_release_expectation(self):
        spec = {'code': 'CPI', 'name': 'CPI'}
        release = datetime.fromisoformat('2026-11-25T13:30:00Z')
        raw = {'period': '2026-10-01', 'release_at': release.isoformat(), 'forecast_value': '3', 'actual_value': '4'}
        before = research.release_fact(spec, raw, release-timedelta(minutes=1))
        self.assertIsNone(before.data['actual_value'])
        early = version().model_copy(update={'fact': before, 'available_at': before.available_at})
        after = research.release_fact(spec, raw, release+timedelta(minutes=1))
        late = early.model_copy(update={'id': 2, 'fact': after, 'available_at': after.available_at})
        self.assertEqual(research.pre_release_forecast([early, late], release).id, 1)
        self.assertIsNone(research.pre_release_forecast([late], release))

    def test_simultaneous_macro_releases_are_one_package(self):
        now = datetime.fromisoformat('2026-11-25T14:00:00Z')
        rows = []
        for i, code in enumerate(['NFP', 'UNRATE']):
            fact = research.release_fact({'code': code, 'name': code}, {'period': '2026-10-01',
                'release_at': '2026-11-25T13:30:00Z', 'actual_value': '1'}, now)
            rows.append(version(i+1).model_copy(update={'fact': fact, 'available_at': fact.available_at}))
        result = research.macro_events(rows, now)
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0].fact_ids, [1, 2])

    def test_extraction_rejects_fabricated_quotes_and_unproven_direct_relationships(self):
        source = version()
        extraction = EventExtraction(identity='NVDA guidance 2026-11-25', category='earnings', title='Guidance',
            fact_ids=[1], information='new_fact', horizon='medium',
            claims=[EventClaim(fact_id=1, quote='raises full-year revenue guidance', interpretation='收入预期可能改善')],
            uncertainties=['未核验全文'], falsifier='发行人更正指引')
        now = datetime.now(timezone.utc)
        result = research.validate_extraction(ExtractionBatch(events=[extraction]), [source], [], now)
        self.assertEqual(result[0].coverage, 'title_only')
        self.assertIsNone(result[0].occurred_at)
        extraction.exposures=[Exposure(subject='NVDA.US',relationship='direct',channel='revenue',direction='unknown',explanation='来源检索不证明影响',fact_ids=[1])]
        with self.assertRaises(ResourceUnavailable):
            research.validate_extraction(ExtractionBatch(events=[extraction]),[source],[],now)
        extraction.exposures=[]
        extraction.claims[0].quote = 'Revenue will double tomorrow'
        with self.assertRaises(ResourceUnavailable):
            research.validate_extraction(ExtractionBatch(events=[extraction]), [source], [], now)

    def test_news_revision_retains_identity_and_requires_a_quote_for_every_new_version(self):
        now=datetime.now(timezone.utc);old=version(11);new=version(12,title='Correction: issuer withdraws guidance')
        def extract(v,info):
            return EventExtraction(identity='发行人指引',category='earnings',title='公司修订指引',fact_ids=[v.id],
                information=info,horizon='medium',claims=[EventClaim(fact_id=v.id,quote=v.fact.data['title'],interpretation='按披露核对')],
                uncertainties=['后续盈利待确认'],falsifier='下一次正式披露有变化')
        original=research.validate_extraction(ExtractionBatch(events=[extract(old,'new_fact')]),[old],[],now)[0]
        changed=extract(new,'withdrawal')
        updates=research.validate_extraction(ExtractionBatch(events=[changed]),[new],[original],now,
            bindings={new.id:original.key},obsolete={old.id},complete_quotes=True)
        self.assertEqual((updates[0].key,updates[0].fact_ids,updates[0].information),(original.key,[12],'withdrawal'))
        self.assertEqual(original.fact_ids,[11])
        changed.fact_ids.append(11)
        with self.assertRaisesRegex(ResourceUnavailable,'逐字引文'):
            research.validate_extraction(ExtractionBatch(events=[changed]),[old,new],[],now,complete_quotes=True)

    def test_daily_windows_distinguish_release_reaction_from_post_available_outcomes(self):
        cal = calendar()
        days = list(cal.sessions_in_range('2025-01-02', '2026-12-02').date)
        closes = {'SPY.US': {day: 100+i*.1 for i, day in enumerate(days)}}
        event = Event(key='a'*64, category='macro', title='Release', identity='Release', subjects=['US_MARKET'], fact_ids=[1],
            occurred_at='2026-11-25T22:00:00Z', available_at='2026-11-25T22:01:00Z', extracted_at='2026-11-25T22:02:00Z',
            information='new_fact', horizon='short', coverage='release_values', falsifier='反向反应')
        rows = research.event_windows([event], closes, date(2026,12,2))
        public = next(row for row in rows if row.basis=='public_release' and row.horizon==1)
        local = next(row for row in rows if row.basis=='local_availability' and row.horizon==1)
        self.assertEqual(public.anchor_session, date(2026,11,27))
        self.assertEqual(public.base_session, date(2026,11,25))
        self.assertEqual(local.base_session, date(2026,11,27))
        self.assertEqual(local.end_session, date(2026,11,30))
        self.assertEqual(public.status, 'observed')
        del closes['SPY.US'][date(2026,11,30)]
        rows = research.event_windows([event], closes, date(2026,12,2))
        self.assertEqual(next(row for row in rows if row.basis=='local_availability' and row.horizon==1).status, 'missing_data')

    def test_news_trigger_pins_input_and_requires_actual_trigger_citation(self):
        now=datetime.now(timezone.utc);key='a'*64
        e=Event(key=key,category='earnings',title='事件原文',identity='公司公告',subjects=['NVDA.US'],fact_ids=[3],
            available_at=now,extracted_at=now,information='new_fact',horizon='short',coverage='body',falsifier='更正')
        revised=e.model_copy(update={'fact_ids':[4],'information':'correction'})
        cause=NewsReview(symbol='NVDA.US',requested_at=now,events={key:[3]})
        with patch.object(store,'events',side_effect=[[e],[revised]]):
            current,meta=news_batches.review_inputs(cause,now+timedelta(seconds=5))
        self.assertEqual(meta['events'],{key:[3]});self.assertEqual(meta['adopted'],{key:[4]})
        self.assertNotEqual(meta['adopted_sha256'][key],meta['original_sha256'][key])
        evidence={'news_review':meta,'structured_events':[current[0].model_dump(mode='json')]}
        verdict={'cards':[{'id':'NVDA.US','grade':3,'reasons':['针对更正的判断'],'falsifier':'后续再次更正','research_evidence_ids':[]}]}
        model=ratings.batch_contract({'NVDA.US':'英伟达'},evidence)
        with self.assertRaisesRegex(ValidationError,'触发事件'):model.model_validate(verdict)
        verdict['cards'][0]['event_evidence_ids']=[key]
        self.assertEqual(model.model_validate(verdict).cards[0].event_evidence_ids,[key])
        with patch.object(jobs,'_admit',return_value='job') as submit:
            jobs.enqueue_news(cause);first_key=submit.call_args.args[3]
            jobs.enqueue_news(cause);self.assertEqual(first_key,submit.call_args.args[3])
            self.assertTrue(submit.call_args.kwargs['deduplicate'])
            jobs.enqueue_news(cause.model_copy(update={'events':{key:[4]}}));self.assertNotEqual(first_key,submit.call_args.args[3])
        old=SimpleNamespace(id=3,available_at=now-timedelta(days=3),fact=SimpleNamespace(historical_import=False,published_at=now-timedelta(hours=8),updated_at=None))
        with patch.object(store,'facts',return_value=[old]),patch.object(jobs,'enqueue_news') as enqueue:
            research.trigger_research([e],[SimpleNamespace(symbol='NVDA.US')]);enqueue.assert_not_called()
