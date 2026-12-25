import io,json,os,types,unittest,email.message
from unittest.mock import patch
from review_proxy import CopilotStreamGuard,Meter,copilot_frames,SOURCE_NAMES
from test_copilot_mock_server import H,requests,MOCK_UPSTREAM_KEY
class SyntheticReasoning(unittest.TestCase):
    def test_reasoning_then_task_framing(self):
        # Exercise the actual synthetic server's response generator without a socket.
        d={'model':'deepseek-flash','reasoning':{'effort':'max'},'max_output_tokens':65536,'tools':[{'type':'function','name':'benchmark_source-'+n,'parameters':{}} for n in SOURCE_NAMES]+[{'type':'function','name':'task','parameters':{'additionalProperties':False,'properties':{k:{'enum':[v]} for k,v in {'agent_type':'code-review','model':'benchmark/deepseek-flash','reasoning_effort':'max','mode':'sync'}.items()}}}],'input':[]}
        payload=json.dumps(d).encode()
        stub=H.__new__(H)
        stub.path='/v1/responses'
        stub.rfile=io.BytesIO(payload);stub.wfile=io.BytesIO()
        values={'Content-Length':str(len(payload)),'User-Agent':'copilot-agent-runtime/1.0.129','Authorization':'Bearer '+MOCK_UPSTREAM_KEY,'x-promplate-no-fallback':'1'}
        stub.headers=email.message.Message()
        for k,v in values.items():stub.headers[k]=v
        stub.send_response=lambda x:self.assertEqual(x,200)
        stub.send_header=lambda *_:None;stub.end_headers=lambda:None;stub.server=types.SimpleNamespace()
        requests.clear()
        with patch.dict(os.environ,{'SYNTHETIC_REASONING_TASK':'1'}):
            stub.do_POST()
        raw=stub.wfile.getvalue()
        meter=Meter()
        guard=CopilotStreamGuard(meter,[t['name'] for t in d['tools']])
        forwarded=b''
        docs=[]
        for frame,doc in copilot_frames(io.BytesIO(raw)):
            docs.append(doc)
            out=guard.accept(doc,frame)
            if doc['type'].startswith('response.function_call_arguments'):
                self.assertEqual(out,b'')
            forwarded+=out
        self.assertTrue(guard.completed)
        self.assertTrue(meter.copilot_task_called)
        self.assertEqual(raw,forwarded)
        self.assertEqual([it['type'] for it in docs[-1]['response']['output']],['reasoning','function_call'])
        self.assertEqual(docs[-1]['response']['output'][0]['summary'][0]['type'],'summary_text')
        self.assertEqual(docs[-1]['response']['output'][1]['name'],'task')
        self.assertEqual([x['output_index'] for x in docs if x['type']=='response.output_item.added'],[0,1])
if __name__=='__main__':unittest.main()
