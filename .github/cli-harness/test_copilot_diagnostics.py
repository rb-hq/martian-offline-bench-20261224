import contextlib, io, json, os, pathlib, subprocess, sys, tempfile, unittest
from unittest.mock import patch
from copilot_runner import Receipt, InvalidReview
ROOT=pathlib.Path(__file__).parent
class SafeDiagnostics(unittest.TestCase):
    def test_wrong_model_category_has_no_observed_value(self):
        with self.assertRaises(InvalidReview) as ctx:
            Receipt().event({"type":"model.call_start","id":"opaque-id","data":{"model":"hidden-secret-value"}})
        self.assertEqual(ctx.exception.category,"wrong-model")
        self.assertNotIn("hidden",str(ctx.exception))
    def test_synthetic_shape_has_only_booleans(self):
        out=io.StringIO()
        with patch.dict(os.environ,{'SYNTHETIC_COPILOT_SHAPE':'1'}),contextlib.redirect_stdout(out):
            with self.assertRaises(InvalidReview):
                Receipt().event({'type':'assistant.message','id':'secret-event-id','data':{'model':'secret-model','serverTools':{'provider':'secret-provider'},'apiCallId':'secret-call','content':'secret-prompt','toolRequests':[{'secret-key':'secret-value'}],'reasoningText':'secret-reasoning'}})
        line=out.getvalue().strip()
        self.assertTrue(line.startswith('SYNTHETIC_ASSISTANT_SHAPE '))
        self.assertNotIn('secret',line)
        self.assertTrue(all(type(v) is bool for v in json.loads(line.split(' ',1)[1]).values()))
    def test_missing_receipt(self):
        with self.assertRaises(InvalidReview) as ctx:
            Receipt().finish({})
        self.assertEqual(ctx.exception.category,"missing-native-receipt")
    def test_missing_config_real_process(self):
        p=subprocess.run([sys.executable,str(ROOT/"copilot_runner.py")],env={"PATH":os.environ["PATH"]},capture_output=True,text=True)
        self.assertEqual(p.returncode,1)
        self.assertEqual(p.stderr.strip(),"copilot native review incomplete: missing-environment")
    def test_untrusted_json_exception_not_echoed(self):
        with tempfile.TemporaryDirectory() as d:
            p=pathlib.Path(d);(p/"case").mkdir()
            (p/"diff").touch();(p/"prompt").write_text("review")
            (p/"catalog").write_text("{secret-value")
            env={"PATH":os.environ["PATH"],"BASE_SHA":"a"*40,"HEAD_SHA":"b"*40,"CASE_DIR":str(p/"case"),"CASE_DIFF_FILE":str(p/"diff"),"PROMPT_FILE":str(p/"prompt"),"OUTPUT_FILE":str(p/"result"),"BENCHMARK_BASE_URL":"http://127.0.0.1:8080/v1","BENCHMARK_FAKE_TOKEN":"benchmark-"+"a"*32,"BENCHMARK_MODEL_CATALOG":str(p/"catalog")}
            process=subprocess.run([sys.executable,str(ROOT/"copilot_runner.py")],env=env,capture_output=True,text=True)
            self.assertEqual(process.returncode,1)
            self.assertEqual(process.stderr.strip(),"copilot native review incomplete: malformed-or-unavailable-receipt")
            self.assertNotIn("secret-value",process.stderr)
if __name__=="__main__":unittest.main()
