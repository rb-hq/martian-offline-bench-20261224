#!/usr/bin/env python3
"""Offline policy tests. Run alongside the separate pinned CLI synthetic smoke."""
import copy,email.message,hashlib,json,pathlib,sys,unittest,io,threading,time,http.client,tempfile,os
from copilot_runner import Receipt,SELECTED,SOURCE,context_limits
from review_proxy import filter_tools,native_user_agent,validate,Reject,CopilotStreamGuard,copilot_frames,Meter,MAX_BODY
from store_cli_result import valid_result,public_result
HERE=pathlib.Path(__file__).parent
def events():
    return [json.loads(x) for x in (HERE/'synthetic-events.jsonl').read_text().splitlines()]
def usage():return json.loads((HERE/'synthetic-usage.json').read_text())
def replay(rows=None,u=None):
    r=Receipt()
    for e in rows or events():r.event(e)
    return r.finish(u or usage())
def modify(kind,field,value):
    rows=events()
    next(e for e in rows if e['type']==kind)['data'][field]=value
    return rows
class Policy(unittest.TestCase):
    def test_catalog_limits(self):
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            path=pathlib.Path(d)/'catalog.json'
            path.write_text(json.dumps({'models':[{'slug':'deepseek-flash','context_window':193536}]}))
            self.assertEqual(context_limits(path),(128000,193536,65536))
            path.write_text(json.dumps({'models':[{'slug':'deepseek-flash','max_context_window':1000000,'effective_context_window_percent':90}]}))
            self.assertEqual(context_limits(path),(900000,1000000,65536))
            path.write_text(json.dumps({'models':[{'slug':'wrong','context_window':193536}]}))
            with self.assertRaises(ValueError):context_limits(path)
    def test_native(self):
        final,u,n=replay()
        self.assertEqual(n,{'agent':'code-review','completed':True,'byok_requests':4})
        self.assertEqual(u['input_tokens'],400)
    def test_missing_complete(self):
        with self.assertRaises(ValueError):replay([x for x in events() if x['type']!='subagent.completed'])
    def test_wrong_provider(self):
        with self.assertRaises(ValueError):replay(modify('assistant.message','serverTools',{'provider':'anthropic'}))
    def test_wrong_model(self):
        with self.assertRaises(ValueError):replay(modify('model.call_start','model','gpt-x'))
    def test_non_byok(self):
        with self.assertRaises(ValueError):replay(modify('model.call_final_result','isByok',False))
    def test_duplicate_call(self):
        r=events();all_messages=[x for x in r if x['type']=='assistant.message'];all_messages[-1]['data']['apiCallId']=all_messages[0]['data']['apiCallId']
        with self.assertRaises(ValueError):replay(r)
    def test_failed_call(self):
        with self.assertRaises(ValueError):replay(modify('model.call_final_result','result','failure'))
    def test_failed_tool(self):
        with self.assertRaises(ValueError):replay(modify('tool.execution_complete','success',False))
    def test_wrong_agent(self):
        with self.assertRaises(ValueError):replay(modify('subagent.started','agentName','general-purpose'))
    def test_missing_diff(self):
        r=[x for x in events() if not (x['type'].startswith('tool.execution_') and x.get('agentId'))]
        with self.assertRaises(ValueError):replay(r)
    def test_usage_model_mismatch(self):
        u=usage();u['modelMetrics']['gpt-x']=copy.deepcopy(u['modelMetrics']['deepseek-flash'])
        with self.assertRaises(ValueError):replay(u=u)
    def test_proxy_scope(self):
        headers=email.message.Message();headers['User-Agent']='copilot-agent-runtime/1.0.129'
        self.assertEqual(native_user_agent('/v1/responses',headers,'copilot-cli'),'copilot-agent-runtime/1.0.129')
        for h,route in [('raw-codex','/v1/responses'),('copilot-cli','/v1/messages')]:
            with self.assertRaises(Reject):native_user_agent(route,headers,h)
        body={'model':'deepseek-flash','reasoning':{'effort':'max'},'max_output_tokens':65536,'tools':[{'type':'function','name':n,'parameters':{}} for n in SOURCE]+[{'type':'function','name':'task','parameters':{'properties':{k:{} for k in ('agent_type','model','reasoning_effort','mode','name','description','prompt')}}}]}
        self.assertEqual(validate('/v1/responses',body),('/v1/responses',65536))
        with self.assertRaises(Reject):filter_tools('/v1/responses',copy.deepcopy(body),'raw-codex')
        self.assertEqual(filter_tools('/v1/responses',body,'copilot-cli'),5)
        self.assertEqual(body['tools'][-1]['parameters']['properties']['agent_type']['enum'],['code-review'])
        bad=copy.deepcopy(body);bad['tools'].append({'type':'function','name':'shell','parameters':{}})
        with self.assertRaises(Reject):filter_tools('/v1/responses',bad,'copilot-cli')
        bad=copy.deepcopy(body);bad['input']=[{'type':'function_call','name':'task','arguments':'{"agent_type":"explore"}'}]
        with self.assertRaises(Reject):filter_tools('/v1/responses',bad,'copilot-cli')
        bad=copy.deepcopy(body);bad['model']='other'
        with self.assertRaises(Reject):validate('/v1/responses',bad)
    def test_strict_delegation_output(self):
        args={'agent_type':'code-review','model':SELECTED,'reasoning_effort':'max','mode':'sync','name':'review','description':'Review change','prompt':'Read exact diff'}
        def stream(value=args,call='call1',name='task'):
            raw=json.dumps(value);item={'id':'fc1','type':'function_call','name':name,'call_id':call,'arguments':raw}
            return [
                {'type':'response.output_item.added','item':{**item,'arguments':''}},
                {'type':'response.function_call_arguments.delta','item_id':'fc1','delta':raw},
                {'type':'response.function_call_arguments.done','item_id':'fc1','arguments':raw},
                {'type':'response.output_item.done','item':item},
                {'type':'response.completed','response':{'status':'completed','output':[item]}},
            ]
        meter=Meter();guard=CopilotStreamGuard(meter,SOURCE|{'task'})
        rows=stream()
        for d in rows[:-1]:self.assertEqual(guard.accept(d,b'frame'),b'')
        self.assertFalse(meter.copilot_task_called)
        self.assertEqual(guard.accept(rows[-1],b'frame'),b'frame'*5)
        self.assertTrue(meter.copilot_task_called)
        self.assertEqual(meter.copilot_task_receipt,('call1',args))
        for bad_rows in [
            stream({**args,'agent_type':'general-purpose'}),
            stream({**args,'context_tier':'long_context'}),
            stream({**args,'mode':'background'}),
            stream(name='shell'),
            [rows[2],rows[3],rows[4]], # argument completion without validated item
            [rows[0],rows[1],{**rows[2],'arguments':json.dumps({**args,'prompt':'changed'})}],
            [*rows[:-1],{'type':'response.completed','response':{'status':'completed','output':[{**rows[3]['item'],'arguments':json.dumps({**args,'prompt':'changed'})}]}}],
            [rows[0],rows[0]],
            [*rows[:-1],{'type':'response.completed','response':{'status':'completed','output':[rows[3]['item'],rows[3]['item']]}}],
            [{'type':'response.created','response':{'output':[rows[3]['item']]}}],
        ]:
            g=CopilotStreamGuard(Meter(),SOURCE|{'task'})
            with self.assertRaises(Reject):
                for d in bad_rows:self.assertEqual(g.accept(d,b'frame'),b'')
            self.assertFalse(g.meter.copilot_task_called)
        # Any additional delegation across streams is rejected, even if the ID and arguments match.
        for call in ['call1','call2']:
            again=CopilotStreamGuard(meter,SOURCE|{'task'})
            with self.assertRaises(Reject):
                for d in stream(call=call):self.assertEqual(again.accept(d,b'frame'),b'')
        # After delegation the actual request contains only data tools; task output is forbidden.
        with self.assertRaises(Reject):CopilotStreamGuard(meter,SOURCE).accept(rows[0],b'frame')
        # Altering argument text or historical call ID is rejected before admission.
        body={'tools':[{'type':'function','name':n,'parameters':{}} for n in SOURCE|{'task'}]}
        for item in [{**rows[3]['item'],'call_id':'other'},{**rows[3]['item'],'arguments':json.dumps({**args,'prompt':'changed'})}]:
            with self.assertRaises(Reject):filter_tools('/v1/responses',{**body,'input':[item]},'copilot-cli',meter)
    def test_sse_frame_bounds(self):
        with self.assertRaises(Reject):list(copilot_frames(io.BytesIO(b'data: {}')))
        with self.assertRaises(Reject):list(copilot_frames(io.BytesIO(b'data: {}\ndata: {}\n\n')))
        with self.assertRaises(Reject):list(copilot_frames(io.BytesIO(b'x'*(MAX_BODY+1))))
        g=CopilotStreamGuard(Meter(),SOURCE)
        item={'id':'fc','call_id':'call','name':'benchmark_source-get_diff','type':'function_call','arguments':''}
        self.assertEqual(g.accept({'type':'response.output_item.added','item':item},b'frame'),b'')
        with self.assertRaises(Reject):g.accept({'type':'response.function_call_arguments.delta','item_id':'fc','delta':'{}'},b'x'*MAX_BODY)
    def test_sse_envelope_discriminator(self):
        import io
        from review_proxy import copilot_frames
        good=b'event: response.output_text.delta\ndata: {"type":"response.output_text.delta"}\n\n'
        self.assertEqual(next(copilot_frames(io.BytesIO(good)))[1],{"type":"response.output_text.delta"})
        self.assertEqual(next(copilot_frames(io.BytesIO(b': keepalive\n\n')))[1],None)
        for raw in (b'event: response.function_call_arguments.done\ndata: {"type":"response.output_text.delta"}\n\n',
                    b'event: response.output_text.delta\nevent: response.function_call_arguments.done\ndata: {"type":"response.output_text.delta"}\n\n',
                    b'event: response.function_call_arguments.done\n\n',
                    b'event: response.output_text.delta\ndata: [DONE]\n\n',
                    b'event: response.output_text.delta\ndata: {"type":"response.output_text.delta"}\ndata: {}\n\n',
                    b'event: response.output_text.delta\ndata: {"type":"response.output_text.delta"}\nid: anything\n\n'):
            with self.subTest(raw=raw),self.assertRaises(Reject):list(copilot_frames(io.BytesIO(raw)))
    def test_actual_handler_does_not_forward_unsafe_arguments(self):
        from test_copilot_mock_server import make_servers,requests,A
        with tempfile.TemporaryDirectory() as td:
            proxy,upstream=make_servers(meter_path=pathlib.Path(td)/'meter.json')
            requests.clear();upstream.bad_task=True
            threading.Thread(target=proxy.serve_forever,daemon=True).start()
            body={'model':'deepseek-flash','reasoning':{'effort':'max'},'max_output_tokens':65536,'tools':[{'type':'function','name':n,'parameters':{}} for n in SOURCE]+[{'type':'function','name':'task','parameters':{'properties':{k:{} for k in ('agent_type','model','reasoning_effort','mode','name','description','prompt')}}}]}
            def request():
                c=http.client.HTTPConnection('127.0.0.1',proxy.server_port,timeout=5)
                c.request('POST','/v1/responses',json.dumps(body),{'Authorization':'Bearer '+A,'User-Agent':'copilot-agent-runtime/1.0.129','Content-Type':'application/json'})
                r=c.getresponse();out=(r.status,r.read());c.close();return out
            try:
                status,out=request();self.assertEqual(status,200)
                self.assertIn(b'response.created',out)
                for blocked in (b'function_call',b'general-purpose',b'response.output_item',b'response.completed'):
                    self.assertNotIn(blocked,out)
                self.assertTrue(proxy.meter.stopped)
                self.assertFalse(proxy.meter.copilot_task_called)
                self.assertEqual(request()[0],400)
                self.assertEqual(len(requests),1)
            finally:
                proxy.shutdown();upstream.shutdown();proxy.server_close();upstream.server_close()
                os.environ.pop('METER_PATH',None);requests.clear()
    def test_queued_handler_filters_after_first_lease(self):
        from test_copilot_mock_server import make_servers,requests,A
        with tempfile.TemporaryDirectory() as td:
            proxy,upstream=make_servers(meter_path=pathlib.Path(td)/'meter.json')
            upstream.entered=threading.Event();upstream.release=threading.Event();requests.clear()
            threading.Thread(target=proxy.serve_forever,daemon=True).start()
            body={'model':'deepseek-flash','reasoning':{'effort':'max'},'max_output_tokens':65536,'tools':[{'type':'function','name':n,'parameters':{}} for n in SOURCE]+[{'type':'function','name':'task','parameters':{'properties':{k:{} for k in ('agent_type','model','reasoning_effort','mode','name','description','prompt')}}}]}
            results=[];errors=[]
            def request():
                try:
                    c=http.client.HTTPConnection('127.0.0.1',proxy.server_port,timeout=10)
                    c.request('POST','/v1/responses',json.dumps(body),{'Authorization':'Bearer '+A,'User-Agent':'copilot-agent-runtime/1.0.129','Content-Type':'application/json'})
                    r=c.getresponse();results.append((r.status,r.read()));c.close()
                except Exception as e:errors.append(e)
            first=threading.Thread(target=request);second=threading.Thread(target=request)
            try:
                first.start();self.assertTrue(upstream.entered.wait(5));second.start()
                end=time.monotonic()+3
                while time.monotonic()<end:
                    with proxy.meter.lock:
                        if proxy.meter.lock._waiters:break
                    time.sleep(.01)
                with proxy.meter.lock:self.assertTrue(proxy.meter.lock._waiters)
                self.assertEqual(len(requests),1)
                self.assertFalse(proxy.meter.copilot_task_called)
                upstream.release.set();first.join(10);second.join(10)
                self.assertFalse(errors);self.assertEqual(len(results),2)
                self.assertEqual([x[0] for x in results],[200,200])
                self.assertEqual([len(x['tools']) for x in requests],[5,4])
                self.assertTrue(proxy.meter.copilot_task_called)
            finally:
                upstream.release.set();proxy.shutdown();upstream.shutdown();proxy.server_close();upstream.server_close()
                first.join(10)
                if second.ident is not None:second.join(10)
                os.environ.pop('METER_PATH',None)
                requests.clear()
    def test_result_storage(self):
        row={'case':1,'head':'b'*40,'base':'a'*40};final,u,n=replay()
        result={'tool':'copilot-cli','head':row['head'],'base':row['base'],'model':'deepseek-flash','review_text':final,'cli_version':'1.0.129','cli_effort':'max','requested_effort':'ultra','native_review':n,'usage':u}
        meter={'requests':4,'input_tokens_or_conservative_bound':400,'output_tokens_or_conservative_bound':120,'last_usage_known':True,'status':200,'requested_model':'deepseek-flash','requested_efforts':['max'],'response_model_observed':['deepseek-flash'],'forwarded_tool_counts':[4,5],'upstream_stopped':False,'attestation_version':1,'attestation_status':'awaiting-wallet-verification','count_token_requests':0,'inference_attestations':[{'request':i,'route':'/v1/responses','status':200,'response_model_observed':['deepseek-flash'],'trace_sha256':hashlib.sha256(str(i).encode()).hexdigest(),'charge_sha256':None} for i in range(1,5)],'case_identity':{'harness':'copilot-cli',**row},'strict_routing':True}
        valid_result('copilot-cli',row,result,meter)
        published=public_result('copilot-cli',result)
        valid_result('copilot-cli',row,published,meter)
        self.assertEqual(set(published),{'tool','head','base','model','review_text','native_review','cli_version','cli_effort','requested_effort'})
        self.assertEqual(set(public_result('raw-codex',result)),{'tool','head','base','model','review_text'})
        for key,value in [('native_review',{'agent':'code-review','completed':False,'byok_requests':4}),('native_review',{'agent':'code-review','completed':True,'byok_requests':3}),('cli_effort','high')]:
            bad=copy.deepcopy(result);bad[key]=value
            with self.assertRaises(ValueError):valid_result('copilot-cli',row,bad,meter)
        bad=copy.deepcopy(meter);bad['inference_attestations'][1]['trace_sha256']=bad['inference_attestations'][0]['trace_sha256']
        with self.assertRaises(ValueError):valid_result('copilot-cli',row,result,bad)
        bad=copy.deepcopy(meter);bad['strict_routing']=False
        with self.assertRaises(ValueError):valid_result('copilot-cli',row,result,bad)
if __name__=='__main__':unittest.main()
