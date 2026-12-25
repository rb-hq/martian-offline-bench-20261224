import os,json,threading,http.server,pathlib,time,urllib.request
ROOT=pathlib.Path(__file__).resolve().parent
A='benchmark-'+'0'*32
requests=[]
import sys
sys.path.insert(0,str(ROOT))
from review_proxy import SOURCE_NAMES,native_user_agent,validate,Meter,Handler,NoRedirect
MOCK_UPSTREAM_KEY="synthetic-upstream-only"
class H(http.server.BaseHTTPRequestHandler):
 def log_message(self,*a):pass
 def do_GET(self):
  # Actual Handler does not forward discovery; any request reaching this upstream is a bug.
  self.send_error(400)
 def do_POST(self):
  d=json.loads(self.rfile.read(int(self.headers['Content-Length'])))
  r={'route':self.path,'ua':self.headers.get('User-Agent'),'auth':self.headers.get('Authorization')=='Bearer '+MOCK_UPSTREAM_KEY,'model':d.get('model'),'reasoning':d.get('reasoning'),'max_output_tokens':d.get('max_output_tokens'),'tools':[(t.get('type'),t.get('name')) for t in d.get('tools',[])],'input_types':[(x.get('type'),x.get('role')) for x in d.get('input',[]) if isinstance(x,dict)]}
  
  
  assert validate(self.path,d)==('/v1/responses',65536)
  assert native_user_agent(self.path,self.headers,'copilot-cli')=='copilot-agent-runtime/1.0.129'
  expected={'benchmark_source-'+n for n in SOURCE_NAMES}
  if not requests:expected.add('task')
  assert len(d['tools'])==len(expected) and {t['name'] for t in d['tools']}==expected
  assert r['auth'] and self.headers.get('x-promplate-no-fallback')=='1'
  if not requests:
   task=next(t for t in d['tools'] if t['name']=='task')['parameters']
   assert task['additionalProperties'] is False and task['properties']['agent_type']['enum']==['code-review']
   assert task['properties']['model']['enum']==['benchmark/deepseek-flash']
   assert task['properties']['reasoning_effort']['enum']==['max'] and task['properties']['mode']['enum']==['sync']
  requests.append(r); print('SYNTHETIC_REQUEST',json.dumps({'ordinal':len(requests),'wire_model':r['model'],'wire_effort':r['reasoning']['effort'],'max_output_tokens':r['max_output_tokens'],'forwarded_tools':len(d['tools'])}),flush=True)
  idx=len(requests)
  if idx>4:self.send_error(400);return
  if not (self.path=='/v1/responses' and r['auth'] and r['model']=='deepseek-flash' and r['reasoning'] and r['reasoning'].get('effort')=='max'):
   self.send_response(400);self.end_headers();return
  base={'id':'resp_'+str(idx),'object':'response','created_at':int(time.time()),'status':'in_progress','model':'deepseek-flash','error':None,'incomplete_details':None,'output':[],'parallel_tool_calls':True,'tool_choice':'auto','tools':[],'usage':None}
  self.send_response(200);self.send_header('Content-Type','text/event-stream');self.send_header('x-gateway-trace-id',f'{idx:032x}');self.send_header('x-request-id',f'00000000-0000-4000-8000-{idx:012x}');self.end_headers()
  seq=0
  def event(kind,**fields):
   nonlocal seq
   seq+=1;v={'type':kind,'sequence_number':seq,**fields};self.wfile.write(('event: '+kind+'\ndata: '+json.dumps(v)+'\n\n').encode());self.wfile.flush()
  event('response.created',response=base)
  event('response.in_progress',response=base)
  name=next((n for t,n in r['tools'] if n and 'get_diff' in n),None)
  if idx==1:
   name='task'; args=json.dumps({'name':'review','description':'Review synthetic change','prompt':'Use the read-only benchmark_source get_diff to review the exact change. Return findings.','agent_type':'code-review','model':'benchmark/deepseek-flash','reasoning_effort':'max','mode':'sync'})
  else: args='{}'
  if idx==1 and getattr(self.server,'bad_task',False):
   bad=json.loads(args);bad['agent_type']='general-purpose';args=json.dumps(bad)
  # Pilot-shaped synthetic response: a reasoning summary precedes the single
  # validated native task. Keep the previous mock's tool-only shape as default.
  outputs=[]
  if (idx==1 and os.environ.get('SYNTHETIC_REASONING_TASK')=='1') or os.environ.get('SYNTHETIC_REASONING_TASK')=='all':
   reason={'id':'rs_'+str(idx),'type':'reasoning','status':'in_progress','summary':[]}
   event('response.output_item.added',output_index=0,item=reason)
   event('response.reasoning_summary_part.added',item_id=reason['id'],output_index=0,summary_index=0,part={'type':'summary_text','text':''})
   thought='Synthetic reasoning summary.'
   event('response.reasoning_summary_text.delta',item_id=reason['id'],output_index=0,summary_index=0,delta=thought)
   event('response.reasoning_summary_text.done',item_id=reason['id'],output_index=0,summary_index=0,text=thought)
   summary={'type':'summary_text','text':thought}
   event('response.reasoning_summary_part.done',item_id=reason['id'],output_index=0,summary_index=0,part=summary)
   reason={**reason,'status':'completed','summary':[summary]}
   event('response.output_item.done',output_index=0,item=reason)
   outputs.append(reason)
  index=len(outputs)
  if idx<=2 and name:
   item={'id':'fc_1','type':'function_call','call_id':'call_1','name':name,'arguments':'','status':'in_progress'}
   event('response.output_item.added',output_index=index,item=item)
   event('response.function_call_arguments.delta',item_id='fc_1',output_index=index,delta=args)
   event('response.function_call_arguments.done',item_id='fc_1',output_index=index,arguments=args)
   item={**item,'arguments':args,'status':'completed'};event('response.output_item.done',output_index=index,item=item)
  else:
   text='Synthetic review fixture: code adds 1 instead of 2 in a.py line 1.'
   item={'id':'msg_'+str(idx),'type':'message','role':'assistant','status':'in_progress','content':[]}
   event('response.output_item.added',output_index=index,item=item)
   event('response.content_part.added',item_id=item['id'],output_index=index,content_index=0,part={'type':'output_text','text':'','annotations':[]})
   event('response.output_text.delta',item_id=item['id'],output_index=index,content_index=0,delta=text)
   event('response.output_text.done',item_id=item['id'],output_index=index,content_index=0,text=text)
   part={'type':'output_text','text':text,'annotations':[]}; event('response.content_part.done',item_id=item['id'],output_index=index,content_index=0,part=part)
   item={**item,'status':'completed','content':[part]};event('response.output_item.done',output_index=index,item=item)
  if idx==1 and hasattr(self.server,'entered'):
   self.server.entered.set();assert self.server.release.wait(5)
  event('response.completed',response={**base,'status':'completed','output':outputs+[item],'usage':{'input_tokens':100,'input_tokens_details':{'cached_tokens':0},'output_tokens':30,'output_tokens_details':{'reasoning_tokens':0},'total_tokens':130}})

class TestHandler(Handler):
    def do_GET(self):
        if self.path!='/health':
            self.server.discovery+=1
            print('UNEXPECTED_DISCOVERY',flush=True)
        super().do_GET()
def make_servers(host='127.0.0.1',port=0,meter_path=None):
    if meter_path is not None:os.environ['METER_PATH']=str(meter_path)
    upstream=http.server.ThreadingHTTPServer(('127.0.0.1',0),H)
    proxy=http.server.ThreadingHTTPServer((host,port),TestHandler)
    proxy.discovery=0;proxy.fake=A;proxy.key=MOCK_UPSTREAM_KEY;proxy.origin=f'http://127.0.0.1:{upstream.server_port}'
    proxy.meter=Meter({'harness':'copilot-cli','case':1,'base':'a'*40,'head':'b'*40})
    proxy.opener=urllib.request.build_opener(urllib.request.ProxyHandler({}),NoRedirect())
    threading.Thread(target=upstream.serve_forever,daemon=True).start()
    return proxy,upstream
if __name__=='__main__':
    proxy,upstream=make_servers('0.0.0.0',8080,os.environ['METER_PATH'])
    proxy.serve_forever()
