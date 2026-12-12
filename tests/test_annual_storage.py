from copy import deepcopy
from datetime import date, datetime, timezone
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import MagicMock,patch
from zipfile import ZipFile

from pydantic import BaseModel,TypeAdapter

from market_signal import annual_review as annual,resource_store as store,storage_archive as archives
from market_signal import model_experiments as experiments,research_jobs as jobs,ratings
from market_signal.research_db import _digest,_serialize
from market_signal.macro_commentary import Agent
from test_research_validation import checkpoint,plan
from test_close_updates import board


class Payload(BaseModel):
    generated_at: datetime
    through: date
    value: int


def row(revision,payload):
    encoded=_serialize(payload)
    return revision,datetime(2026,12,4),_digest(encoded),encoded


class AnnualStorageTests(TestCase):
    def test_calendar_covers_empty_annual_years_and_rolls_forward_without_changing_known_sessions(self):
        first=ratings.calendar(datetime(2026,12,4,tzinfo=timezone.utc))
        later=ratings.calendar(datetime(2030,1,2,tzinfo=timezone.utc))
        self.assertLess(first.first_session.year,2000)
        self.assertGreaterEqual(later.last_session.year,2033)
        for day in ('2026-11-25','2026-11-27','2026-12-03'):
            self.assertEqual(first.session_close(day),later.session_close(day))

    def test_reference_checks_both_envelopes_and_exact_target_identity(self):
        raw={'generated_at':'2026-12-04T12:00:00Z','through':'2026-12-03','value':7}
        target=row(10,raw)
        ref=store.ResourceReference(key='report:test',revision=10,sha256=target[2]).model_dump(mode='json')
        cursor=MagicMock();cursor.fetchone.return_value=target
        self.assertEqual(store._read_payload(row(11,ref),Payload,cursor)['value'],7)
        cursor.fetchone.return_value=(10,target[1],'a'*64,target[3])
        with self.assertRaises(store.ResourceUnavailable):store._read_payload(row(11,ref),Payload,cursor)
        cursor.fetchone.return_value=None
        with self.assertRaises(store.ResourceUnavailable):store._read_payload(row(11,ref),Payload,cursor)

    def test_reference_rejects_chains_and_never_rolls_latest_day_back(self):
        new={'generated_at':'2026-12-04T14:00:00Z','through':'2026-12-02','value':1}
        old={**new,'through':'2026-12-03','value':2,'generated_at':'2026-12-04T12:00:00Z'}
        connection=MagicMock();cursor=connection.__enter__.return_value.cursor.return_value.__enter__.return_value
        cursor.fetchone.side_effect=[row(10,new),(1,),row(11,old)]
        with patch.object(store.research_db,'connect_from_env',return_value=connection):
            self.assertEqual(store.publish_reference('latest','canonical',Payload)['value'],2)
        self.assertFalse(any(c.args[0].startswith('INSERT') for c in cursor.execute.call_args_list))
        ref=store.ResourceReference(key='other',revision=5,sha256='a'*64).model_dump(mode='json')
        cursor.fetchone.side_effect=[row(10,ref)]
        with patch.object(store.research_db,'connect_from_env',return_value=connection):
            with self.assertRaises(ValueError):store.publish_reference('latest','canonical',Payload)

    def test_annual_keeps_older_than_180_days_and_original_prospective_cohort(self):
        point=checkpoint()
        earlier=board(data_through=date(2026,2,3),checkpoints=[point])
        newer=board(data_through=date(2026,12,3),checkpoints=[point.model_copy(update={'result_pct':3,'prospective':False})],
                    plan=plan().model_copy(update={'model_version':'us-ratings/4.0'}))
        original=deepcopy(point)
        sources=[({'revision':1,'key':'old','sha256':'a'*64,'plan':earlier.plan.model_dump(mode='json')},earlier),
                 ({'revision':2,'key':'new','sha256':'b'*64,'plan':newer.plan.model_dump(mode='json')},newer)]
        report=annual.aggregate(annual.AnnualRequest(year=2026,through='2026-12-03',watermark=2),sources)
        summary=report.summaries[0]
        self.assertEqual((summary['cohort'],summary['targets'],summary['mean_result_pct']),('prospective',1,3))
        self.assertEqual(report.recorded_entry_dates,1);self.assertFalse(report.year_closed)
        self.assertEqual(point,original)

    def test_annual_deduplicates_targets_and_separates_model_releases(self):
        a=checkpoint();b=a.model_copy(update={'source_revision':99,'available_at':datetime(2026,1,2,tzinfo=timezone.utc)})
        c=a.model_copy(update={'model_version':'us-ratings/2.1','prospective':False,'source_revision':100})
        daily=board(checkpoints=[a,b,c])
        report=annual.aggregate(annual.AnnualRequest(year=2026,through='2026-12-03',watermark=1),
            [({'revision':1,'plan':daily.plan.model_dump(mode='json')},daily)])
        self.assertEqual(len(report.summaries),2)
        self.assertTrue(all(s['targets']==1 for s in report.summaries))

    def test_empty_year_does_not_fabricate_forecasts(self):
        result=annual.aggregate(annual.AnnualRequest(year=2026,through='2026-12-03',watermark=0),[])
        self.assertEqual(result.frozen_predictions,0);self.assertEqual(result.summaries,[])
        self.assertTrue(all(m['targets']==0 for m in result.months))
        oldest=annual.aggregate(annual.AnnualRequest(year=2000,through='2026-12-03',watermark=0),[])
        self.assertGreater(oldest.expected_entry_dates,200);self.assertEqual(oldest.recorded_entry_dates,0)

    @patch('market_signal.macro_commentary.load_agent',return_value=Agent(model='fixture'))
    def test_continuation_is_preregistered_without_changing_parent_or_making_ai_calls(self,_agent):
        parent=experiments.ExperimentPlan(id='original',hypothesis='A preregistered news hypothesis',symbols=['US_MARKET'],
            registered_at='2026-12-03T17:34:00Z',start='2026-12-03',end='2027-03-02',model_version=ratings.VERSION,ai_model='fixture')
        original=experiments.plan_payload(parent);saved={}
        def resource(key,loader,model,ttl):
            if key not in saved:saved[key]=loader()
            return saved[key]
        now=datetime(2026,12,4,16,tzinfo=timezone.utc)
        with patch.object(experiments,'plans',return_value=[parent]),patch.object(experiments,'read_resource',side_effect=resource),patch.object(ratings,'infer') as ai:
            experiments.ensure_continuations(now);experiments.ensure_continuations(now)
        children=[value for key,value in saved.items() if key.startswith(experiments.PREFIX) and value.get('predecessor_id')==parent.id]
        self.assertEqual(len(children),1)
        child=experiments.ExperimentPlan.model_validate(children[0])
        self.assertEqual((parent.evaluation_sessions,child.evaluation_sessions,child.minimum_dates),(60,120,60))
        self.assertEqual(len(ratings.calendar().sessions_in_range(child.start,child.end)),120)
        self.assertEqual(child.start,date(2027,3,3));self.assertEqual(child.predecessor_id,parent.id)
        self.assertEqual(child.predecessor_sha256,experiments.digest(original))
        self.assertEqual(experiments.plan_payload(parent),original);ai.assert_not_called()
        with self.assertRaises(ValueError):experiments.check_plan(child,now)

    @patch('market_signal.macro_commentary.load_agent',return_value=Agent(model='fixture'))
    def test_downtime_does_not_backdate_successor_registration_or_forecasts(self,_agent):
        parent=experiments.ExperimentPlan(id='original',hypothesis='A preregistered news hypothesis',symbols=['US_MARKET'],
            registered_at='2026-12-03T17:34:00Z',start='2026-12-03',end='2027-03-02',model_version=ratings.VERSION,ai_model='fixture')
        values=[]
        def resource(key,loader,model,ttl):value=loader();values.append(value);return value
        now=datetime(2027,4,1,14,tzinfo=timezone.utc)
        with patch.object(experiments,'plans',return_value=[parent]),patch.object(experiments,'read_resource',side_effect=resource):experiments.ensure_continuations(now)
        child=experiments.ExperimentPlan.model_validate(next(value for value in values if value.get('predecessor_id')==parent.id))
        self.assertEqual(child.start,date(2027,4,1));self.assertEqual(child.planned_start,date(2027,3,3))
        self.assertEqual(child.registered_at,now)

    @patch('market_signal.macro_commentary.load_agent',return_value=Agent(model='fixture'))
    def test_first_admission_cannot_date_successor_before_its_parent(self,_agent):
        now=datetime(2026,12,4,16,tzinfo=timezone.utc)
        parent=experiments.ExperimentPlan(id='just-created',hypothesis='A preregistered news hypothesis',symbols=['US_MARKET'],
            registered_at=now.replace(microsecond=400000),start='2026-12-04',end='2027-03-03',model_version=ratings.VERSION,ai_model='fixture')
        saved={}
        def resource(key,loader,model,ttl):
            if key not in saved:saved[key]=loader()
            return saved[key]
        with patch.object(experiments,'plans',return_value=[parent]),patch.object(experiments,'read_resource',side_effect=resource):
            experiments.ensure_continuations(now)
        child=next(p for p in saved.values() if p.get('predecessor_id')==parent.id)
        self.assertGreaterEqual(datetime.fromisoformat(child['registered_at']),parent.registered_at)

    def test_archives_verify_hashes_and_reference_dependencies(self):
        with TemporaryDirectory() as directory:
            path=Path(directory)/'archive.zip'
            payload=_serialize({'public':'fixture'});fingerprint=_digest(payload)
            ref=store.ResourceReference(key='canonical',revision=1,sha256=fingerprint).model_dump(mode='json')
            encoded=_serialize(ref);refsha=_digest(encoded)
            records=[{'revision':2,'key':'latest','sha256':refsha}]
            dependencies=[{'revision':1,'key':'canonical','sha256':fingerprint}]
            with ZipFile(path,'w') as archive:
                archive.writestr('manifest.json',json.dumps({'rows':records,'dependencies':dependencies}))
                archive.writestr('payloads/'+fingerprint+'.json',payload);archive.writestr('payloads/'+refsha+'.json',encoded)
            self.assertEqual(len(archives.verify(path)['rows']),1)
            with ZipFile(path,'w') as archive:
                archive.writestr('manifest.json',json.dumps({'rows':records,'dependencies':[]}))
                archive.writestr('payloads/'+refsha+'.json',encoded)
            with self.assertRaises(store.ResourceUnavailable):archives.verify(path)

    def test_new_jobs_have_separate_discriminated_contracts(self):
        for spec in (annual.AnnualRequest(year=2026,through='2026-12-03',watermark=0),
                     archives.ArchiveRequest(through='2026-12-03',after=0,until=1)):
            self.assertEqual(TypeAdapter(jobs.Task).validate_json(spec.model_dump_json()),spec)
