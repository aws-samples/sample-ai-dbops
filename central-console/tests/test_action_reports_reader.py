"""Local report reader only; no AWS/DB or actions."""
from pathlib import Path
import json,sys,tempfile,unittest,os
ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT))
from dbops_console.action_reports import ActionReports,SCHEMA,MAX_BYTES
from dbops_console.errors import ConsoleError
FAKE_PARAM_PW="never-show"
FAKE_AWS_KEY_ID="AKIA"+"1234567890ABCDEF"

class ReaderTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory(dir=os.environ.get("DBOPS_TEST_TMP"));self.addCleanup(self.tmp.cleanup)
        self.root=Path(self.tmp.name);self.reader=ActionReports(self.root);self.id="a"*32
    def put(self,**fields):
        doc={"schema":SCHEMA,"report_id":self.id,"engine":"mysql","status":"authorized","complete":False,"verification":{"performed":False},**fields}
        (self.root/(self.id+".json")).write_text(json.dumps(doc),encoding="utf-8");return doc
    def test_unconnected_is_503_not_empty(self):
        with self.assertRaises(ConsoleError) as c:ActionReports().list()
        self.assertEqual(c.exception.status,503)
    def test_missing_folder_is_503(self):
        with self.assertRaises(ConsoleError) as c:ActionReports(self.root/"absent").list()
        self.assertEqual(c.exception.status,503)
    def test_empty_connected_is_explicit(self):
        result=self.reader.list();self.assertEqual(result["items"],[]);self.assertEqual(result["source"]["state"],"configured");self.assertFalse(result["source"]["runtime_verified"])
    def test_report_readback(self):
        self.put();r=self.reader.read(self.id)["report"];self.assertEqual(r["status"],"authorized");self.assertFalse(r["verification"]["performed"])
        self.assertEqual(self.reader.list()["items"][0]["report_id"],self.id)
    def test_traversal_and_absent(self):
        for bad in ("../secret","a"*33,"a/b","%2e%2e"):
            with self.assertRaises(ConsoleError) as c:self.reader.read(bad)
            self.assertEqual(c.exception.status,400)
        with self.assertRaises(ConsoleError) as c:self.reader.read("b"*32)
        self.assertEqual(c.exception.status,404)
    def test_size_and_schema(self):
        self.put(schema="wrong")
        self.assertEqual(self.reader.list()["unreadable"],1)
        (self.root/(self.id+".json")).write_bytes(b" "*(MAX_BYTES+1))
        with self.assertRaises(ConsoleError):self.reader.read(self.id)
    def test_secret_and_nonfinite(self):
        self.put(params={"password":FAKE_PARAM_PW, "note":"password=hidden https://name:secret@host "+FAKE_AWS_KEY_ID},result={"metric":float("nan")})
        text=json.dumps(self.reader.read(self.id),allow_nan=False)
        for secret in (FAKE_PARAM_PW,"hidden","name:secret",FAKE_AWS_KEY_ID):self.assertNotIn(secret,text)
    def test_wrong_filename_id(self):
        self.put(report_id="b"*32)
        with self.assertRaises(ConsoleError):self.reader.read(self.id)

if __name__=="__main__":unittest.main(verbosity=2)
