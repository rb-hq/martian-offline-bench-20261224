"""Actual CLI against production Handler and fixed synthetic upstream, no secrets."""
import json,os,pathlib,subprocess,tempfile,threading,time
from test_copilot_mock_server import make_servers,requests,A
from store_cli_result import valid_result
ROOT=pathlib.Path(__file__).resolve().parent
def main():
    with tempfile.TemporaryDirectory(prefix='copilot-synthetic-') as td:
        p=pathlib.Path(td);case=p/'case';case.mkdir()
        (case/'a.py').write_text('x = 1\n')
        (p/'diff.patch').write_text('diff --git a/a.py b/a.py\n--- a/a.py\n+++ b/a.py\n@@ -1 +1 @@\n-x = 2\n+x = 1\n')
        (p/'catalog.json').write_text(json.dumps({'models':[{'slug':'deepseek-flash','context_window':193536}]}))
        (p/'prompt.txt').write_text('Review the exact synthetic change using the same immutable tools.')
        proxy,upstream=make_servers(meter_path=p/'meter.json')
        threading.Thread(target=proxy.serve_forever,daemon=True).start()
        try:
            env={'PATH':os.environ['PATH'],'CASE_DIR':str(case),'CASE_DIFF_FILE':str(p/'diff.patch'),'BASE_SHA':'a'*40,'HEAD_SHA':'b'*40,'MODEL':'deepseek-flash','PROMPT_FILE':str(p/'prompt.txt'),'OUTPUT_FILE':str(p/'result.json'),'BENCHMARK_BASE_URL':f'http://127.0.0.1:{proxy.server_port}/v1','BENCHMARK_FAKE_TOKEN':A,'BENCHMARK_MODEL_CATALOG':str(p/'catalog.json')}
            subprocess.run(['python3',str(ROOT/'copilot_runner.py')],env=env,stdin=subprocess.DEVNULL,check=True,timeout=90)
            for _ in range(30):
                if not proxy.meter.active and (p/'meter.json').exists():break
                time.sleep(.05)
            result=json.loads((p/'result.json').read_text());meter=json.loads((p/'meter.json').read_text())
            valid_result('copilot-cli',{'case':1,'base':'a'*40,'head':'b'*40},result,meter)
            assert proxy.discovery==0 and len(requests)==4 and meter['forwarded_tool_counts']==[4,5] and len(meter['inference_attestations'])==4
            print('SYNTHETIC_HANDLER_PASS',json.dumps({'requests':meter['requests'],'forwarded_tool_counts':meter['forwarded_tool_counts'],'strict':meter['strict_routing'],'attested':len(meter['inference_attestations']),'native_review':result['native_review']}),flush=True)
        finally:
            proxy.shutdown();upstream.shutdown();proxy.server_close();upstream.server_close()
if __name__=='__main__':main()
