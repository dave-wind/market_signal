from datetime import datetime,timezone
from unittest import TestCase
from unittest.mock import Mock,patch
from market_signal import company_evidence


class CompanyEvidenceTests(TestCase):
    def test_inference_is_bounded_without_losing_native_units_or_original_archive(self):
        native={'report':'qf','list':{'CF':{'indicators':[{'currency':'USD','unit':'millions','accounts':[{
            'field':'cash_oper','values':[{'period':str(i),'value':i} for i in range(8)]}]}]}}}
        provider=Mock()
        provider.company_financials.return_value=native
        provider.valuation.return_value={'overview':{'metrics':{'pe':{'metric':'20'}},'aichat_data':{'text':'HEADLINE_LEAK'}},
            'symbols':{'OTHER.US':{}},'history':{'metrics':{'pe':{'list':[{'timestamp':i,'value':i} for i in range(100)]}}}}
        archived={}
        def persist(key,load,*args,**kwargs):
            value=load();archived.update(value);return value
        with patch.object(company_evidence,'read_resource',side_effect=persist),patch.object(company_evidence,'committed_resource',return_value=(42,None,{})):
            result=company_evidence.current('NVDA.US',provider,{'kind':'stock'})
        account=result['financial_report']['list']['CF']['indicators'][0]['accounts'][0]
        self.assertEqual(len(account['values']),4)
        self.assertEqual(len(archived['financial_report']['list']['CF']['indicators'][0]['accounts'][0]['values']),8)
        self.assertNotIn('HEADLINE_LEAK',str(result))
        self.assertEqual(result['financial_report']['list']['CF']['indicators'][0]['unit'],'millions')
        self.assertEqual(len(result['valuation']['history']['metrics']['pe']['list']),8)
        self.assertEqual(result['source_revision'],42)
