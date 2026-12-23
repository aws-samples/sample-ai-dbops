"""Actual SDK wrapper -> bounded JSONL -> reader tests; no real AWS calls."""
from pathlib import Path
from datetime import datetime, timezone, timedelta
import copy, importlib.util, json, os, sys, tempfile, types, unittest
from unittest.mock import Mock, patch
ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT))
if "strands" not in sys.modules:
    stub=types.ModuleType("strands");stub.tool=lambda f:f;sys.modules["strands"]=stub
from tools import dynamodb_sdk_evidence as s

# 기록되면 안 되는 가짜 응답 값(테스트 픽스처)
ITEM_VALUE = "never log"
KEY_VALUE = "private-key"
ITEM_FIELD_VALUE = "secret"
EXTRA_FIELD_VALUE = "password"
spec=importlib.util.spec_from_file_location("ddb_sdk_actual",ROOT/"tools/dynamodb_diagnostic_tools.py")
d=importlib.util.module_from_spec(spec);spec.loader.exec_module(d)
ARN="arn:aws:dynamodb:ap-northeast-2:123456789012:table/table"
class SDKError(Exception):
    def __init__(self,response):self.response=response;super().__init__("secret error text")

def response(count=5,scanned=100,retries=2):
    return {"Count":count,"ScannedCount":scanned,"Items":[{"secret":ITEM_VALUE}],
            "LastEvaluatedKey":{"secret":KEY_VALUE},"ResponseMetadata":{"RetryAttempts":retries},
            "ConsumedCapacity":{"TableName":"table","CapacityUnits":8.5,"ReadCapacityUnits":8.5}}

class SDKFixture(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory(prefix="ddb-sdk-");self.addCleanup(self.tmp.cleanup)
        self.root=Path(self.tmp.name)
        self.env=patch.dict(os.environ,{"DBOPS_DDB_SDK_EVIDENCE":"enabled","DBOPS_DDB_SDK_EVIDENCE_DIR":str(self.root),"DBOPS_DDB_SDK_TABLE_ARN":ARN})
        self.env.start();self.addCleanup(self.env.stop)
        self.sink=s.EvidenceSink("evidence.jsonl")
    def produce(self,res=None,error=None,operation="query",**kwargs):
        fn=Mock(return_value=response() if res is None else res,side_effect=error)
        client=types.SimpleNamespace(**{operation:fn})
        out=s.instrument_read(client,operation,ARN,self.sink,TableName=ARN,**kwargs)
        return out,fn
    def read(self):return d.get_dynamodb_sdk_evidence("table","evidence.jsonl")
    def raw(self):return json.loads((self.root/"evidence.jsonl").read_text())
    def write(self,rows):
        (self.root/"evidence.jsonl").write_text("".join(json.dumps(r)+"\n" for r in rows),encoding="utf8")

class Producer(SDKFixture):
    def test_actual_end_to_end_page_and_retry(self):
        res,fn=self.produce();out=self.read();self.assertEqual(fn.call_count,1)
        self.assertEqual(out["status"],"ok");r=out["rows"][0]
        self.assertEqual(r["page_filter_discard_fraction"],.95)
        self.assertEqual(r["retry_attempts"],2);self.assertEqual(r["consumed_capacity"]["CapacityUnits"],8.5)
        self.assertEqual(r["decision"],"RETRY_OBSERVED_CAUSE_UNKNOWN")
        self.assertFalse(out["complete"]);self.assertFalse(out["execution_supported"])
    def test_preserves_result_identity_and_arguments(self):
        res=response();out,fn=self.produce(res,KeyConditionExpression="secret",ReturnConsumedCapacity="INDEXES")
        self.assertIs(out,res);fn.assert_called_once_with(TableName=ARN,KeyConditionExpression="secret",ReturnConsumedCapacity="INDEXES")
    def test_does_not_inject_capacity_request(self):
        _,fn=self.produce();self.assertNotIn("ReturnConsumedCapacity",fn.call_args.kwargs)
    def test_raw_items_keys_expressions_not_recorded(self):
        self.produce(KeyConditionExpression="secret-expression");text=(self.root/"evidence.jsonl").read_text()
        for secret in ("secret", "private-key", "Items", "LastEvaluatedKey", "Expression"):
            with self.subTest(secret=secret):self.assertNotIn(secret,text)
    def test_disabled_wrapper_delegates_unchanged_no_file(self):
        with patch.dict(os.environ,{"DBOPS_DDB_SDK_EVIDENCE":"disabled"}):
            out,fn=self.produce();self.assertEqual(fn.call_count,1)
        self.assertFalse((self.root/"evidence.jsonl").exists())
    def test_disabled_reader_does_not_read(self):
        with patch.dict(os.environ,{"DBOPS_DDB_SDK_EVIDENCE":"disabled"}),patch.object(s,"_safe_path",side_effect=AssertionError):
            self.assertEqual(self.read()["status"],"disabled")
    def test_write_methods_rejected_before_client(self):
        with self.assertRaises(ValueError):s.instrument_read(object(),"delete_item",ARN,self.sink,TableName="table")
    def test_wrong_request_target_rejected_before_call(self):
        fn=Mock()
        with self.assertRaises(ValueError):s.instrument_read(types.SimpleNamespace(query=fn),"query",ARN,self.sink,TableName="other")
        fn.assert_not_called()
    def test_original_exception_preserved(self):
        error=SDKError({"Error":{"Code":"ThrottlingException","Message":"secret"},"ResponseMetadata":{"RetryAttempts":3},"ThrottlingReasons":[{"reason":"IndexReadKeyRangeThroughputExceeded","resource":ARN+"/index/index"}]})
        with self.assertRaises(SDKError) as ctx:self.produce(error=error,IndexName="index")
        self.assertIs(ctx.exception,error);r=self.read()["rows"][0]
        self.assertEqual(r["decision"],"THROTTLE_TARGET_IDENTIFIED");self.assertEqual(r["throttling_reasons"][0]["resource"],ARN+"/index/index")
        self.assertNotIn("secret",(self.root/"evidence.jsonl").read_text())
    def test_sink_failure_does_not_replace_result(self):
        with patch.object(self.sink,"emit",side_effect=OSError):
            res=response();out,_=self.produce(res);self.assertIs(out,res)
        self.assertEqual(self.sink.last_status,"DROPPED")
    def test_no_automatic_pagination(self):
        _,fn=self.produce();fn.assert_called_once();self.assertTrue(self.read()["rows"][0]["page_has_more"])
    def test_missing_numeric_evidence_is_not_zero(self):
        self.produce({"Items":[]});r=self.read()["rows"][0]
        self.assertIsNone(r["retry_attempts"]);self.assertIsNone(r["page_filter_discard_fraction"]);self.assertIsNone(r["consumed_capacity"])
    def test_bad_target_throttle_not_emitted(self):
        error=SDKError({"Error":{"Code":"ThrottlingException"},"ThrottlingReasons":[{"reason":"TableReadKeyRangeThroughputExceeded","resource":ARN.replace("123456789012","999999999999")}]})
        with self.assertRaises(SDKError):self.produce(error=error)
        self.assertEqual(self.sink.last_status,"DROPPED");self.assertFalse((self.root/"evidence.jsonl").exists())

class ReaderGuards(SDKFixture):
    def test_filename_traversal_absolute_ads_rejected(self):
        for filename in ("../bad.jsonl","C:/bad.jsonl","x.jsonl:stream","a/b.jsonl", "\\server\\share",""):
            with self.subTest(filename=filename):self.assertEqual(d.get_dynamodb_sdk_evidence("table",filename)["status"],"error")
    def test_window_type_bounds(self):
        for window in (True,0,1441,1.2,"30"):
            with self.subTest(window=window):self.assertEqual(d.get_dynamodb_sdk_evidence("table","evidence.jsonl",window)["status"],"invalid_input")
    def test_missing_root_config_refuses(self):
        os.environ.pop("DBOPS_DDB_SDK_EVIDENCE_DIR");self.assertEqual(self.read()["status"],"error")
    def test_missing_target_config_refuses(self):
        os.environ.pop("DBOPS_DDB_SDK_TABLE_ARN");self.assertEqual(self.read()["status"],"error")
    def test_other_account_same_name_refuses(self):
        self.produce();r=self.raw();r["table_arn"]=ARN.replace("123456789012","999999999999");self.write([r])
        out=self.read();self.assertEqual(out["status"],"partial");self.assertEqual(out["rows"],[])
    def test_unknown_fields_rejected_not_echoed(self):
        self.produce();r=self.raw();r["raw_items"]="secret";self.write([r]);out=self.read()
        self.assertEqual(out["rows"],[]);self.assertNotIn("secret",json.dumps(out))
    def test_future_stale_naive_timestamps_refuse(self):
        self.produce();base=self.raw()
        for stamp in ((datetime.now(timezone.utc)+timedelta(days=1)).isoformat(),(datetime.now(timezone.utc)-timedelta(days=1)).isoformat(),"2026-10-25T00:00:00"):
            with self.subTest(stamp=stamp):
                r=copy.deepcopy(base);r["started_at_utc"]=r["ended_at_utc"]=stamp;self.write([r]);self.assertEqual(self.read()["rows"],[])
    def test_malformed_numeric_refuse(self):
        self.produce();base=self.raw()
        for val in (True,-1,float("nan"),float("inf"),"2",1.5):
            with self.subTest(val=val):
                r=copy.deepcopy(base);r["retry_attempts"]=val;self.write([r]);self.assertEqual(self.read()["rows"],[])
    def test_count_greater_than_scanned_refuses(self):
        self.produce();r=self.raw();r["returned_count"]=101;self.write([r]);self.assertEqual(self.read()["rows"],[])
    def test_incomplete_last_record_refuses(self):
        self.produce();p=self.root/"evidence.jsonl";p.write_text(p.read_text().rstrip());self.assertEqual(self.read()["status"],"error")
    def test_duplicate_json_keys_refuse(self):
        self.produce();p=self.root/"evidence.jsonl";text=p.read_text();p.write_text(text.replace('{','{"schema":"evil",',1));self.assertEqual(self.read()["rows"],[])
    def test_active_lock_refuses(self):
        self.produce();(self.root/"evidence.lock").touch();self.assertEqual(self.read()["status"],"error")
    def test_file_size_cap_refuses(self):
        (self.root/"evidence.jsonl").write_bytes(b"x"*(s.MAX_BYTES+1));self.assertEqual(self.read()["status"],"error")
    def test_record_count_cap_refuses(self):
        with patch.object(s,"MAX_RECORDS",2):
            self.produce();r=self.raw();self.write([r,r,r]);self.assertEqual(self.read()["status"],"error")
    def test_row_cap_partial_and_ineligible(self):
        self.produce();r=self.raw();self.write([r]*51);out=self.read()
        self.assertEqual(out["status"],"partial");self.assertEqual(len(out["rows"]),50)
        self.assertTrue(all(not r["decision_eligible"] for r in out["rows"]))
    def test_bad_line_keeps_valid_rows_but_blocks_decision(self):
        self.produce();p=self.root/"evidence.jsonl";p.write_text(p.read_text()+"not-json\n");out=self.read()
        self.assertEqual(len(out["rows"]),1);self.assertFalse(out["rows"][0]["decision_eligible"])
    def test_producer_drops_preserved(self):
        self.sink.dropped=3;self.produce();out=self.read();self.assertIn("PRODUCER_DROPPED_RECORDS",out["issues"])
    def test_file_full_does_not_rotate_or_modify(self):
        self.produce();p=self.root/"evidence.jsonl";before=p.read_bytes()
        with patch.object(s,"MAX_BYTES",len(before)):
            self.produce();self.assertEqual(p.read_bytes(),before);self.assertEqual(self.sink.last_status,"DROPPED")
    def test_safe_transport_preserves_diagnostic_fields(self):
        from tools.diagnostic_observation import safe_payload
        self.produce();safe,info=safe_payload(self.read());self.assertEqual(safe["rows"][0]["retry_attempts"],2)
        self.assertEqual(safe["rows"][0]["page_filter_discard_fraction"],.95);self.assertFalse(info["truncated"])
    def test_same_server_metrics_different_page_costs_distinguished(self):
        self.produce(response(scanned=5));a=self.read()["rows"][0];(self.root/"evidence.jsonl").unlink()
        self.produce(response(scanned=100));b=self.read()["rows"][0]
        self.assertEqual(a["returned_count"],b["returned_count"]);self.assertNotEqual(a["page_filter_discard_fraction"],b["page_filter_discard_fraction"])
    def test_missing_scanned_field_refuses_efficiency(self):
        res=response();res.pop("ScannedCount");self.produce(res);self.assertIsNone(self.read()["rows"][0]["page_filter_discard_fraction"])
    def test_zero_real_evidence_preserved(self):
        self.produce(response(0,0,0));r=self.read()["rows"][0];self.assertEqual(r["returned_count"],0);self.assertFalse(r["retry_observed"]);self.assertIsNone(r["page_filter_discard_fraction"])
    def test_non_regular_directory_refuses(self):
        (self.root/"evidence.jsonl").mkdir();self.assertEqual(self.read()["status"],"error")

class RegistrySDK(SDKFixture):
    def test_registered_dispatch_reads_actual_file(self):
        from diagnostics.registry import load_registry
        self.produce()
        out=load_registry().call("dynamodb.get_dynamodb_sdk_evidence",{"table_name":"table","evidence_file":"evidence.jsonl"},allow_opt_in=True,importer=lambda name:d)
        self.assertEqual(out["status"],"ok")
        self.assertEqual(out["rows"][0]["retry_attempts"],2)
    def test_registry_requires_optin_before_loading(self):
        from diagnostics.registry import load_registry,OptInRequired
        importer=Mock(side_effect=AssertionError)
        with self.assertRaises(OptInRequired):
            load_registry().call("dynamodb.get_dynamodb_sdk_evidence",{"table_name":"table","evidence_file":"evidence.jsonl"},importer=importer)
        importer.assert_not_called()
    def test_registry_rejects_evidence_paths_before_loading(self):
        from diagnostics.registry import load_registry,ArgumentError
        importer=Mock(side_effect=AssertionError)
        for path in ("../evidence.jsonl","C:/evidence.jsonl","file.jsonl:secret"):
            with self.subTest(path=path),self.assertRaises(ArgumentError):
                load_registry().call("dynamodb.get_dynamodb_sdk_evidence",{"table_name":"table","evidence_file":path},allow_opt_in=True,importer=importer)
        importer.assert_not_called()

class AdversarialFiles(SDKFixture):
    def test_hardlink_refused(self):
        self.produce();p=self.root/"evidence.jsonl"
        os.link(p,self.root/"second.jsonl")
        self.assertEqual(self.read()["status"],"error")
    def test_reader_file_changed_during_read_refuses(self):
        self.produce()
        with patch.object(s,"_identity",side_effect=[("a",),("b",)]):
            out=self.read();self.assertEqual(out["status"],"error");self.assertEqual(out["rows"],[])
    def test_root_reparse_rejected(self):
        self.produce();old=Path.lstat
        def result(path,*args,**kwargs):
            st=old(path,*args,**kwargs)
            if path==self.root:
                return types.SimpleNamespace(st_mode=st.st_mode,st_file_attributes=0x400)
            return st
        with patch.object(Path,"lstat",result):self.assertEqual(self.read()["status"],"error")
    def test_write_throttle_cannot_be_attributed_to_read(self):
        self.produce();r=self.raw();r.update(outcome="error",error_code="ThrottlingException",throttling_reasons=[{"reason":"TableWriteProvisionedThroughputExceeded","resource":ARN}]);self.write([r])
        self.assertEqual(self.read()["rows"],[])
    def test_other_index_throttle_cannot_be_attributed_to_request(self):
        self.produce(IndexName="index");r=self.raw();r.update(outcome="error",error_code="ThrottlingException",throttling_reasons=[{"reason":"IndexReadKeyRangeThroughputExceeded","resource":ARN+"/index/other"}]);self.write([r])
        self.assertEqual(self.read()["rows"],[])
    def test_bare_table_name_cannot_assert_account_identity(self):
        fn=Mock()
        with self.assertRaises(ValueError):s.instrument_read(types.SimpleNamespace(query=fn),"query",ARN,self.sink,TableName="table")
        fn.assert_not_called()
    def test_deep_json_refuses_without_unhandled_exception(self):
        (self.root/"evidence.jsonl").write_text("["*1200+"0"+"]"*1200+"\n")
        out=self.read();self.assertEqual(out["status"],"partial");self.assertEqual(out["rows"],[])
    def test_get_item_supported_without_fake_counts(self):
        self.produce({"Item":{"password":ITEM_FIELD_VALUE},"ResponseMetadata":{"RetryAttempts":0}},operation="get_item")
        r=self.read()["rows"][0];self.assertEqual(r["operation"],"GetItem");self.assertIsNone(r["page_filter_discard_fraction"])
        self.assertIsNone(r["page_has_more"])
    def test_scan_supported(self):
        self.produce(operation="scan");self.assertEqual(self.read()["rows"][0]["operation"],"Scan")
    def test_arbitrary_capacity_description_not_echoed(self):
        self.produce();r=self.raw();r["consumed_capacity"]["semantics"]="password=secret";self.write([r])
        self.assertNotIn("secret",json.dumps(self.read()))
    def test_sink_rejects_extra_raw_fields(self):
        self.produce();r=self.raw();r["secret"]=EXTRA_FIELD_VALUE;self.assertFalse(self.sink.emit(r))
        self.assertNotIn("password",(self.root/"evidence.jsonl").read_text())
    def test_missing_index_kind_reason_refuses(self):
        self.produce();r=self.raw();r.update(outcome="error",error_code="ThrottlingException",throttling_reasons=[{"reason":"IndexReadKeyRangeThroughputExceeded","resource":ARN}]);self.write([r])
        self.assertEqual(self.read()["rows"],[])
    def test_success_record_with_throttle_reason_refuses(self):
        self.produce();r=self.raw();r["throttling_reasons"]=[{"reason":"TableReadKeyRangeThroughputExceeded","resource":ARN}];self.write([r])
        self.assertEqual(self.read()["rows"],[])
    def test_sink_lock_contention_does_not_delete_other_lock(self):
        (self.root/"evidence.lock").write_text("owner")
        self.produce();self.assertEqual(self.sink.last_status,"LOCK_CONTENDED_OR_STALE")
        self.assertEqual(self.sink.dropped,1)
        self.assertFalse((self.root/"evidence.jsonl").exists())
        self.assertEqual((self.root/"evidence.lock").read_text(),"owner")
    def test_missing_diagnostic_fields_cannot_fix_retry_policy(self):
        self.produce({"Items":[]});r=self.read()["rows"][0]
        self.assertEqual(r["decision"],"NO_CAUSE_ESTABLISHED");self.assertIsNone(r["retry_observed"])

if __name__=="__main__":unittest.main(verbosity=2)
