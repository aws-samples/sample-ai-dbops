"""Actual DynamoDB module integrity regression. No AWS or network calls."""
from pathlib import Path
import importlib.util, sys, types, unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import patch
ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT))
if 'strands' not in sys.modules:
    m=types.ModuleType('strands');m.tool=lambda f:f;sys.modules['strands']=m
spec=importlib.util.spec_from_file_location('ddb_integrity_actual', ROOT/'tools/dynamodb_diagnostic_tools.py')
d=importlib.util.module_from_spec(spec);spec.loader.exec_module(d)
START=datetime(2026,10,25,tzinfo=timezone.utc);END=START+timedelta(minutes=30)
QUERY=[('cpu','ConsumedReadCapacityUnits',[], 'Sum')]

def result(values=(1,), stamps=None, status='Complete', **extra):
    return dict(Id='q0', StatusCode=status, Values=list(values), Timestamps=([START+timedelta(minutes=i) for i in range(len(values))] if stamps is None else stamps),**extra)
class CW:
    def __init__(self, pages):self.pages=iter(pages);self.calls=0
    def get_metric_data(self, **kwargs):
        self.calls+=1
        out=next(self.pages)
        if isinstance(out,Exception):raise out
        return out
class Pages:
    def __init__(self, pages):self.pages=pages;self.count=0
    def get_paginator(self,name):return self
    def paginate(self,**kwargs):
        for p in self.pages:
            self.count+=1
            if isinstance(p,Exception):raise p
            yield p

def metric(table='table',op='Query'):
 return {'Namespace':d.NAMESPACE,'MetricName':'SystemErrors','Dimensions':[{'Name':'TableName','Value':table},{'Name':'Operation','Value':op}]}

class Integrity(unittest.TestCase):
    def fetch(self,*pages):return d._fetch(CW(pages),QUERY,START,END)['cpu']
    def test_complete_sum(self):
        out=self.fetch({'MetricDataResults':[result([2,3])]})
        self.assertEqual(out['value'],5);self.assertEqual(out['status'],'ok');self.assertEqual(out['covered_seconds'],120)
    def test_missing_is_not_zero(self):
        out=self.fetch({'MetricDataResults':[result([])]});self.assertIsNone(out['value']);self.assertEqual(out['status'],'no_data')
    def test_partial_status_not_healthy(self):
        for status in ('PartialData','Forbidden','InternalError',None):
            with self.subTest(status=status):
                out=self.fetch({'MetricDataResults':[result([3],status=status)]});self.assertEqual(out['status'],'partial');self.assertFalse(out['complete'])
    def test_later_failure_keeps_partial_value(self):
        out=self.fetch({'MetricDataResults':[result([3])],'NextToken':'n'},RuntimeError('secret'))
        self.assertEqual(out['value'],3);self.assertEqual(out['status'],'partial');self.assertNotIn('secret',str(out))
    def test_duplicate_no_double_count(self):
        out=self.fetch({'MetricDataResults':[result([3,8],[START,START])]})
        self.assertEqual(out['value'],3);self.assertIn('DUPLICATE_TIMESTAMP',out['issues'])
    def test_invalid_numerics(self):
        for value in (True,float('nan'),float('inf'),-float('inf'),'2',10**1000):
            with self.subTest(value_type=type(value).__name__):
                out=self.fetch({'MetricDataResults':[result([value])]});self.assertIsNone(out['value']);self.assertEqual(out['status'],'error')
    def test_invalid_and_outside_timestamps(self):
        for stamp in (END,START-timedelta(seconds=1),START.replace(tzinfo=None),'yesterday',None):
            with self.subTest(stamp=stamp):
                out=self.fetch({'MetricDataResults':[result([1],[stamp])]});self.assertIsNone(out['value']);self.assertEqual(out['status'],'error')
    def test_length_mismatch_not_success(self):
        out=self.fetch({'MetricDataResults':[result([1,2],[START])]});self.assertEqual(out['status'],'partial')
    def test_page_repeat_stops(self):
        cw=CW([{'MetricDataResults':[result([1])],'NextToken':'n'}]*30)
        out=d._fetch(cw,QUERY,START,END)['cpu'];self.assertEqual(cw.calls,2);self.assertEqual(out['status'],'partial')
    def test_page_cap_stops(self):
        cw=CW([{'MetricDataResults':[result([1],[START+timedelta(minutes=i)])],'NextToken':str(i)} for i in range(30)])
        out=d._fetch(cw,QUERY,START,END)['cpu'];self.assertEqual(cw.calls,d._MAX_PAGES);self.assertIn('PAGE_CAP',out['issues'])
    def test_unknown_id_is_incomplete(self):
        r=result();r['Id']='foreign'
        out=self.fetch({'MetricDataResults':[r]});self.assertEqual(out['status'],'error')
    def test_overflow_no_nonfinite(self):
        out=self.fetch({'MetricDataResults':[result([1e308,1e308])]});self.assertIsNone(out['value']);self.assertIn('NONFINITE_AGGREGATE',out['issues'])
    def test_duplicate_query_key_rejected_before_api(self):
        out=d._fetch(None,QUERY*2,START,END)['cpu'];self.assertEqual(out['status'],'error')
    def test_discovery_exact_values_and_dedup(self):
        cw=Pages([{'Metrics':[metric(),metric(),metric('other')]}])
        values,meta=d._discover_combos(cw,'SystemErrors',[{'Name':'TableName','Value':'table'}],['TableName','Operation'])
        self.assertEqual(len(values),1);self.assertEqual(meta['status'],'partial');self.assertIn('TARGET_DIMENSION_MISMATCH',meta['issues'])
    def test_discovery_failure_retains_candidates(self):
        cw=Pages([{'Metrics':[metric()],'NextToken':'n'},RuntimeError('secret')])
        values,meta=d._discover_combos(cw,'SystemErrors',[{'Name':'TableName','Value':'table'}],['TableName','Operation'])
        self.assertEqual(len(values),1);self.assertEqual(meta['status'],'partial')
    def test_empty_discovery_pages_bounded(self):
        cw=Pages([{'Metrics':[],'NextToken':str(i)} for i in range(99)])
        values,meta=d._discover_combos(cw,'SystemErrors',[],['TableName','Operation'])
        self.assertEqual(cw.count,d._MAX_PAGES);self.assertEqual(meta['status'],'error')
    def test_discovery_duplicate_dimension_name(self):
        r=metric();r['Dimensions'].append({'Name':'TableName','Value':'table'})
        out=d._list_dimension_combos(Pages([{'Metrics':[r]}]),'SystemErrors',[],['TableName','Operation'])
        self.assertEqual(len(out),0);self.assertIn('DUPLICATE_DIMENSION_NAME',out.issues)
    def test_newline_name_invalid(self):self.assertIsNotNone(d._validate_target(table_name='table\n'))
    def test_flags_not_truthiness(self):
        with patch.object(d,'_get_cw_client',side_effect=AssertionError('API forbidden')),patch.object(d,'_get_ddb_client',side_effect=AssertionError('API forbidden')):
            self.assertEqual(d.list_dynamodb_tables(include_ttl='false')['status'],'invalid_argument')
            self.assertEqual(d.get_dynamodb_table_metrics('table',include_table_context='false')['status'],'invalid_argument')
            self.assertEqual(d.get_dynamodb_account_metrics(include_limits='false')['status'],'invalid_argument')
    def test_summary_never_promotes_child_failure(self):
        self.assertEqual(d._summary_status({'status':'ok','child':{'status':'error'}}),'partial')
        self.assertEqual(d._summary_status({'status':'error'}),'error')
        self.assertEqual(d._summary_status({'status':'ok','child':{'status':'no_data'}}),'partial')
    def test_table_listing_stops_at_sample_cap(self):
        client=Pages([{'TableNames':['aaa','bbb','ccc'],'LastEvaluatedTableName':'ccc'},{'TableNames':['ddd']}])
        with patch.object(d,'_get_ddb_client',return_value=client),patch.object(d,'_describe_table_context',side_effect=lambda n,**k:{'status':'ok','table_name':n}):
            out=d.list_dynamodb_tables(2)
        self.assertEqual(client.count,1);self.assertEqual(out['count'],2);self.assertTrue(out['discovered_count_is_lower_bound']);self.assertEqual(out['status'],'partial')
    def test_ci_missing_state_not_disabled(self):
        client=types.SimpleNamespace(describe_contributor_insights=lambda **k:{})
        with patch.object(d,'_get_ddb_client',return_value=client):out=d.get_dynamodb_contributor_insights('table')
        self.assertEqual(out['status'],'UNKNOWN');self.assertFalse(out['status_known'])
    def test_client_timeout_config(self):
        self.assertEqual(d._AWS_CONFIG.connect_timeout,3);self.assertEqual(d._AWS_CONFIG.read_timeout,8)
        self.assertEqual(d._AWS_CONFIG.retries['total_max_attempts'],2)

class MetadataAndCoverage(unittest.TestCase):
    def context(self, desc, ttl=None):
        client=types.SimpleNamespace(describe_table=lambda **k:{'Table':desc},describe_time_to_live=lambda **k:ttl or {})
        return d._describe_table_context('table',include_ttl=ttl is not None,ddb=client)
    def test_metadata_nonfinite_and_boolean_are_not_numbers(self):
        for value in (True, float('inf'), float('nan'), -1, 1.5, '2', 10**1000):
            with self.subTest(kind=type(value).__name__):
                out=self.context({'TableName':'table','ItemCount':value,'TableSizeBytes':value})
                self.assertEqual(out['status'],'partial');self.assertIsNone(out['item_count']);self.assertIsNone(out['size_mb'])
    def test_metadata_large_integer_preserved_exactly(self):
        value=2**53+1
        out=self.context({'TableName':'table','ItemCount':value})
        self.assertEqual(out['item_count'],value)
    def test_ondemand_unlimited_sentinel_preserved(self):
        out=self.context({'TableName':'table','OnDemandThroughput':{'MaxReadRequestUnits':-1,'MaxWriteRequestUnits':float('nan')}})
        self.assertEqual(out['on_demand_max_read_request_units'],-1)
        self.assertIsNone(out['on_demand_max_write_request_units']);self.assertEqual(out['status'],'partial')
    def test_partial_summary_stays_partial_without_an_ok_child(self):
        self.assertEqual(d._summary_status({'status':'partial','issues':['x']}),'partial')
        self.assertEqual(d._summary_status({'status':'error','issues':['x']}),'error')
    def test_ttl_invalid_type_never_crashes_or_leaks_value(self):
        for state in ([],{},42,'unrecognized'):
            with self.subTest(type=type(state).__name__):
                out=self.context({'TableName':'table'}, {'TimeToLiveDescription':{'TimeToLiveStatus':state}})
                self.assertEqual(out['time_to_live']['status'],'unknown');self.assertIsNone(out['time_to_live']['ttl_status'])
    def test_metadata_zero_preserved(self):
        out=self.context({'TableName':'table','ItemCount':0,'TableSizeBytes':0})
        self.assertEqual(out['item_count'],0);self.assertEqual(out['size_mb'],0)
    def test_malformed_metadata_no_exception(self):
        for desc in ([], {}, {'TableName':'other'}, {'TableName':'table','GlobalSecondaryIndexes':'x'}, {'TableName':'table','ProvisionedThroughput':'x'}):
            with self.subTest(desc=desc):self.assertEqual(self.context(desc)['status'],'error')
    def test_nested_index_invalid_numbers(self):
        out=self.context({'TableName':'table','GlobalSecondaryIndexes':[{'IndexName':'index','IndexSizeBytes':float('inf')}]})
        self.assertEqual(out['status'],'partial');self.assertIsNone(out['global_secondary_indexes'][0]['size_mb'])
    def test_ttl_unknown_propagates_without_dropping_table_metadata(self):
        out=self.context({'TableName':'table','ItemCount':42},{})
        self.assertEqual(out['time_to_live']['status'],'unknown');self.assertEqual(out['status'],'partial');self.assertEqual(out['item_count'],42)
    def test_limits_missing_is_unknown(self):
        out=d._describe_account_limits(types.SimpleNamespace(describe_limits=lambda:{}))
        self.assertEqual(out['status'],'unknown');self.assertIsNone(out['account_max_read_capacity_units'])
    def test_malformed_exception_payload_is_safe(self):
        for response in ({'Error':'sensitive'}, {'Error':{'Code':'secret with spaces'}}, [],None):
            exc=RuntimeError('secret');exc.response=response
            self.assertIsNone(d._aws_error_code(exc))
    def test_coverage_same_count_shift_is_not_equal(self):
        a=d._coverage({START.isoformat():1},60,END)
        b=d._coverage({(START+timedelta(minutes=2)).isoformat():1},60,END)
        self.assertEqual(a[0],b[0]);self.assertNotEqual(a[1],b[1])
    def test_periods_with_same_union_match(self):
        points={(START+timedelta(minutes=i)).isoformat():1 for i in range(5)}
        self.assertEqual(d._coverage(points,60,END),d._coverage({START.isoformat():5},300,END))
    def test_overlapping_intervals_not_double_counted(self):
        points={START.isoformat():1,(START+timedelta(seconds=30)).isoformat():2}
        self.assertEqual(d._coverage(points,60,END)[0],90)
    def test_negative_metric_rejected(self):
        out=d._fetch(CW([{'MetricDataResults':[result([-1])]}]),QUERY,START,END)['cpu']
        self.assertEqual(out['status'],'error');self.assertIsNone(out['value'])
    def test_list_metadata_partial_rows_retained(self):
        client=Pages([{'TableNames':['table']}])
        context={'status':'partial','table_name':'table','item_count':42,'time_to_live':{'status':'error'}}
        with patch.object(d,'_get_ddb_client',return_value=client),patch.object(d,'_describe_table_context',return_value=context):
            out=d.list_dynamodb_tables(include_ttl=True)
        self.assertEqual(out['status'],'partial');self.assertEqual(out['tables'][0]['item_count'],42)

class UsageAndCI(unittest.TestCase):
    def quota(self,name='TableCount',dims=None):
        return {'UsageMetric':{'MetricName':name,'MetricNamespace':'AWS/DynamoDB','MetricStatisticRecommendation':'Maximum','MetricDimensions':dims or {}}}
    def test_quota_later_failure_preserves_source(self):
        out=d._resolve_usage_metric_sources(Pages([{'Quotas':[self.quota()],'NextToken':'n'},RuntimeError('secret')]))
        self.assertEqual(len(out),1);self.assertIn('QUOTA_DISCOVERY_INCOMPLETE:RuntimeError',out.issues)
    def test_quota_source_dedup(self):
        out=d._resolve_usage_metric_sources(Pages([{'Quotas':[self.quota(),self.quota()]}]))
        self.assertEqual(len(out),1)
    def test_quota_cap(self):
        out=d._resolve_usage_metric_sources(Pages([{'Quotas':[self.quota(str(i)) for i in range(100)]}]))
        self.assertEqual(len(out),40);self.assertIn('USAGE_METRIC_CAP',out.issues)
    def test_quota_invalid_dimension_is_not_queried(self):
        out=d._resolve_usage_metric_sources(Pages([{'Quotas':[self.quota(dims={'Resource':True})]}]))
        self.assertEqual(len(out),0);self.assertIn('INVALID_USAGE_METRIC',out.issues)
    def test_listmetrics_keys_include_dimension_names(self):
        a=metric();a['MetricName']='TableCount';a['Dimensions']=[{'Name':'A','Value':'x'}]
        b=metric();b['MetricName']='TableCount';b['Dimensions']=[{'Name':'B','Value':'x'}]
        out=d._list_dimension_combos(Pages([{'Metrics':[a,b,a]}]),'TableCount',[],None)
        self.assertEqual(len(out),2)
    def usage(self, published):
        def combos(_cw, name, *_args):
            return [[]] if name in published else []
        def fetched(_cw, queries, *_args):
            return {q[0]: {'status':'ok','value':1} for q in queries}
        with patch.dict(d.os.environ,{d._USAGE_ENABLE_ENV:'enabled'}), patch.object(d,'_get_cw_client',return_value=object()), patch.object(d,'_get_service_quotas_client',return_value=object()), patch.object(d,'_resolve_usage_metric_sources',return_value=[]), patch.object(d,'_list_dimension_combos',side_effect=combos), patch.object(d,'_fetch',side_effect=fetched):
            return d.get_dynamodb_usage_quota_metrics()
    def test_usage_mixed_publication_is_partial_not_healthy(self):
        out=self.usage({'TableCount'})
        self.assertEqual(out['status'],'partial')
        self.assertEqual(out['cloudwatch_list_metrics']['TableCount']['status'],'ok')
        for name in set(d._USAGE_METRIC_NAMES)-{'TableCount'}:
            self.assertEqual(out['cloudwatch_list_metrics'][name]['status'],'unknown')
            self.assertIn('not established',out['cloudwatch_list_metrics'][name]['absence_interpretation'])
        self.assertEqual(len(out['results']),1)
    def test_usage_all_publication_missing_is_unknown(self):
        out=self.usage(set())
        self.assertEqual(out['status'],'unknown')
        self.assertTrue(all(x['status']=='unknown' for x in out['cloudwatch_list_metrics'].values()))
    def test_usage_all_publication_observed_can_be_ok(self):
        out=self.usage(set(d._USAGE_METRIC_NAMES))
        self.assertEqual(out['status'],'ok')
        self.assertTrue(all(x['absence_interpretation'] is None for x in out['cloudwatch_list_metrics'].values()))
    def ci(self,resp):
        client=types.SimpleNamespace(describe_contributor_insights=lambda **k:resp)
        with patch.object(d,'_get_ddb_client',return_value=client):return d.get_dynamodb_contributor_insights('table')
    def test_ci_target_mismatch_rejected(self):
        out=self.ci({'TableName':'other','ContributorInsightsStatus':'ENABLED'})
        self.assertEqual(out['status'],'UNKNOWN');self.assertNotIn('other',str(out))
    def test_ci_malformed_rules_rejected(self):
        for rules in ('secret',[None],[{}]):
            with self.subTest(rules=rules):self.assertEqual(self.ci({'ContributorInsightsRuleList':rules})['status'],'UNKNOWN')
    def test_ci_malformed_enum_rejected(self):
        out=self.ci({'ContributorInsightsMode':{},'ContributorInsightsStatus':['ENABLED']})
        self.assertEqual(out['status'],'UNKNOWN')
    def test_ci_rule_cap_disclosed(self):
        out=self.ci({'ContributorInsightsStatus':'ENABLED','ContributorInsightsRuleList':['rule'+str(i) for i in range(30)]})
        self.assertEqual(len(out['rules']),20);self.assertTrue(out['rules_truncated']);self.assertEqual(out['collection_status'],'partial')
    def test_ci_error_description_not_exposed(self):
        out=self.ci({'ContributorInsightsStatus':'FAILED','FailureException':{'ExceptionName':'LimitExceededException','ExceptionDescription':'secret'}})
        self.assertNotIn('secret',str(out));self.assertEqual(out['failure_exception']['ExceptionName'],'LimitExceededException')
    def test_no_metric_publication_does_not_prove_feature_absent(self):
        with patch.object(d,'_get_cw_client',return_value=Pages([{'Metrics':[]}])), \
             patch.object(d,'_get_ddb_client',side_effect=RuntimeError('authority unavailable')) as ddb_factory:
            for func in (d.get_dynamodb_stream_metrics,d.get_dynamodb_replication_metrics,d.get_dynamodb_vector_index_metrics):
                with self.subTest(tool=func.__name__):self.assertEqual(func('table')['status'],'unknown')
            self.assertEqual(ddb_factory.call_count,3)


class CauseCoverage(unittest.TestCase):
    def collect(self, shifted=None, missing=None, excessive=False):
        def fetch(_cw, queries, *_args):
            out={}
            for key,name,*rest in queries:
                value=10 if name=='ReadThrottleEvents' else 0
                if name=='ReadKeyRangeThroughputThrottleEvents':value=20 if excessive else 4
                out[key]={'status':'ok','value':value,'coverage_signature': 'shifted' if name==shifted else ('same' if name!=missing else None)}
            return out
        with patch.object(d,'_get_cw_client',return_value=object()), patch.object(d,'_discover_combos',return_value=([],{'status':'unknown'})), patch.object(d,'_fetch',side_effect=fetch):
            return d.get_dynamodb_table_metrics('table',include_table_context=False)['metrics']['ThrottleStatus']['cause_breakdown']
    def test_same_coverage_allows_observed_difference(self):
        out=self.collect();self.assertTrue(out['comparison_complete']);self.assertEqual(out['unattributed'],6)
    def test_shifted_cause_disables_unattributed_claim(self):
        out=self.collect(shifted='ReadKeyRangeThroughputThrottleEvents');self.assertFalse(out['comparison_complete']);self.assertIsNone(out['unattributed']);self.assertEqual(out['observed_difference'],6)
    def test_missing_coverage_token_is_not_alignment(self):
        out=self.collect(missing='WriteThrottleEvents');self.assertFalse(out['coverage_aligned']);self.assertIsNone(out['unattributed'])
    def test_negative_difference_is_not_negative_incident_count(self):
        out=self.collect(excessive=True);self.assertEqual(out['observed_difference'],-10);self.assertIsNone(out['unattributed']);self.assertFalse(out['difference_is_unattributed_count'])

if __name__=='__main__':unittest.main(verbosity=2)

