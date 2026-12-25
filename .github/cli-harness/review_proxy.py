#!/usr/bin/env python3
"""Trusted benchmark-only DS transport. Agent gets only a fake key.
No request/response content, credentials or tool text are logged.
"""
import hashlib, json, os, pathlib, re, threading, time, tomllib, urllib.error, urllib.request
from enum import Enum
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit

MODEL = 'deepseek-flash'
MAX_REQUESTS = 128
MAX_INPUT = 20_000_000
MAX_OUTPUT = 512_000
MAX_BODY = 8 * 1024 * 1024
MAX_SECONDS = 40 * 60
MAX_ADMISSION_WAIT = 120
MAX_PER_REQUEST_OUTPUT = 65_536
ALLOWED = {'/v1/messages', '/v1/messages/count_tokens', '/v1/responses'}
FORWARD_HEADERS = {'anthropic-version', 'anthropic-beta', 'openai-beta', 'accept'}
SAFE_EFFORT = {'max', 'ultra'}
COUNT_TOKENS = '/v1/messages/count_tokens'
ATTESTATION_VERSION = 1

def identifier_digest(headers, name, pattern):
    # Record only a nonreversible digest of a single strictly shaped opaque identifier.
    # Never publish the original header or any arbitrary header value.
    values = headers.get_all(name, [])
    if len(values) != 1 or not re.fullmatch(pattern, values[0]):
        return None
    return hashlib.sha256(values[0].encode('ascii')).hexdigest()

def response_identifiers(headers):
    return {
        'trace_sha256': identifier_digest(headers, 'x-gateway-trace-id', r'[0-9a-f]{32}'),
        'charge_sha256': identifier_digest(headers, 'x-request-id', r'[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}'),
    }
class Reject(Exception): pass
class UpstreamStopped(Reject): pass

class BudgetReason(Enum):
    ACTIVE = 'active_request'
    REQUEST = 'request_limit'
    INPUT = 'input_limit'
    OUTPUT = 'output_limit'
    TIME = 'time_limit'

class BudgetRejected(Reject):
    def __init__(self,reason):
        self.reason=reason
        super().__init__('benchmark '+reason.value+' reached')

def config():
    data = tomllib.loads(os.environ['CODEX_CONFIG'])
    provider = data['model_providers'][data['model_provider']]
    base = urlsplit(provider['base_url'])
    if base.scheme != 'https' or base.hostname != 'api.promplate.dev' or base.port not in (None, 443) or base.username or base.password or base.query or base.fragment or base.path not in ('', '/v1'):
        raise Reject('unexpected trusted provider endpoint')
    if data.get('model') != MODEL or data.get('model_reasoning_effort') not in SAFE_EFFORT:
        raise Reject('review configuration does not match expected DS model and tier')
    token = provider['experimental_bearer_token']
    if not isinstance(token, str) or not token:
        raise Reject('missing dedicated benchmark key')
    return 'https://api.promplate.dev', token

def validate(path, body):
    route=urlsplit(path)
    if route.path not in ALLOWED or route.netloc or route.fragment or route.query not in ('','beta=true'):
        raise Reject('unsupported endpoint')
    if body.get('model') != MODEL:
        raise Reject('model is not the controlled reviewer')
    if route.path == '/v1/messages/count_tokens':
        return route.path, 0
    effort = body.get('reasoning', {}).get('effort') if route.path == '/v1/responses' else body.get('output_config', {}).get('effort')
    if effort!='max':
        raise Reject('reviewer wire effort must be max')
    cap = body.get('max_output_tokens' if route.path == '/v1/responses' else 'max_tokens')
    if cap is None: cap=MAX_PER_REQUEST_OUTPUT
    if type(cap) is not int or not 0<cap<=MAX_PER_REQUEST_OUTPUT:
        raise Reject('invalid output limit')
    return route.path,cap


SOURCE_NAMES={'get_diff','list_files','read_file','search'}
ANCILLARY_FUNCTIONS={'list_mcp_resources','list_mcp_resource_templates','read_mcp_resource','view_image'}
ANCILLARY_NAMESPACES={'message_user':{'request_user_input'},'goals':{'create_goal','get_goal','update_goal'}}
COPILOT_TASK_FIXED={'agent_type':'code-review','model':'benchmark/deepseek-flash','reasoning_effort':'max','mode':'sync'}
def validate_copilot_task(args):
    if not isinstance(args,dict) or set(args)!=set(COPILOT_TASK_FIXED)|{'name','description','prompt'} or any(args[k]!=v for k,v in COPILOT_TASK_FIXED.items()):
        raise Reject('unsupported Copilot delegation')
    for key,bound in {'name':120,'description':300,'prompt':256*1024}.items():
        value=args[key]
        if not isinstance(value,str) or not value.strip() or len(value.encode())>bound:
            raise Reject('invalid Copilot delegation argument')
class CopilotStreamGuard:
    """Buffer every frame from the first proposed function through terminal validation."""
    def __init__(self,meter,tools):
        self.meter=meter;self.tools=set(tools);self.calls={};self.call_ids=set();self.pending=bytearray();self.completed=False
    def _item(self,item,adding):
        if not isinstance(item,dict):raise Reject('invalid Copilot output item')
        kind=item.get('type')
        if kind in ('message','reasoning'):return
        if kind!='function_call':raise Reject('unexpected Copilot output tool type')
        ident=item.get('id');call=item.get('call_id');name=item.get('name');args=item.get('arguments')
        if not all(isinstance(v,str) and v for v in (ident,call,name)) or not isinstance(args,str) or name not in self.tools:
            raise Reject('unexpected Copilot output tool')
        if adding:
            if ident in self.calls or call in self.call_ids:raise Reject('duplicate Copilot output call')
            self.call_ids.add(call)
            self.calls[ident]={'call':call,'name':name,'args':args,'delta':False,'done':False,'item_done':False}
            if len(args.encode())>MAX_BODY:raise Reject('oversized Copilot arguments')
            return
        c=self.calls.get(ident)
        if not c or c['call']!=call or c['name']!=name or not c['done'] or c['args']!=args:raise Reject('mismatched Copilot function snapshot')
        if c['item_done']:raise Reject('duplicate Copilot function item done')
        c['item_done']=True
    def accept(self,doc,frame):
        if not isinstance(doc,dict) or self.completed:raise Reject('invalid Copilot stream ordering')
        kind=doc.get('type')
        if kind in ('response.created','response.in_progress'):
            output=doc.get('response',{}).get('output',[])
            if output!=[]:raise Reject('unexpected Copilot nonterminal output snapshot')
        elif kind=='response.output_item.added':self._item(doc.get('item'),True)
        elif kind in ('response.function_call_arguments.delta','response.function_call_arguments.done'):
            c=self.calls.get(doc.get('item_id'))
            if not c or c['done']:raise Reject('unexpected Copilot function arguments')
            if kind.endswith('.delta'):
                delta=doc.get('delta')
                if not isinstance(delta,str):raise Reject('invalid Copilot argument delta')
                c['args']+=delta;c['delta']=True
                if len(c['args'].encode())>MAX_BODY:raise Reject('oversized Copilot arguments')
            else:
                args=doc.get('arguments')
                if not isinstance(args,str) or (c['args'] and c['args']!=args) or len(args.encode())>MAX_BODY:raise Reject('mismatched Copilot arguments')
                value=json.loads(args)
                if not isinstance(value,dict):raise Reject('invalid Copilot arguments')
                if c['name']=='task':validate_copilot_task(value)
                c['args']=args;c['done']=True
        elif kind=='response.output_item.done':self._item(doc.get('item'),False)
        elif kind=='response.completed':
            response=doc.get('response',{})
            if response.get('status')!='completed':raise Reject('invalid Copilot terminal status')
            items=response.get('output')
            if not isinstance(items,list):raise Reject('invalid Copilot terminal output')
            seen=set()
            for item in items:
                if not isinstance(item,dict):raise Reject('invalid Copilot output item')
                if item.get('type') in ('message','reasoning'):continue
                if item.get('type')!='function_call':raise Reject('unexpected Copilot terminal tool type')
                ident=item.get('id');c=self.calls.get(ident)
                if ident in seen or not c or not c['done'] or not c['item_done'] or any(item.get(k)!=c[v] for k,v in (('call_id','call'),('name','name'),('arguments','args'))):
                    raise Reject('duplicate or mismatched Copilot terminal call')
                seen.add(ident)
            if seen!=set(self.calls):raise Reject('unfinished Copilot function call')
            delegation=sum(c['name']=='task' for c in self.calls.values())
            if delegation>1 or (delegation and self.meter.copilot_task_called):raise Reject('duplicate Copilot delegation')
            if delegation:
                task=next(c for c in self.calls.values() if c['name']=='task')
                self.meter.copilot_task_called=True
                self.meter.copilot_task_receipt=(task['call'],json.loads(task['args']))
            self.completed=True
        elif kind in ('response.content_part.added','response.content_part.done','response.reasoning_summary_part.added','response.reasoning_summary_part.done'):
            part=doc.get('part')
            if not isinstance(part,dict) or part.get('type') not in ('output_text','refusal','reasoning_text','summary_text'):raise Reject('unsupported Copilot content part')
        elif kind in ('error','response.failed','response.incomplete'):raise Reject('failed Copilot stream')
        elif kind not in {'response.content_part.added','response.content_part.done','response.output_text.delta','response.output_text.done','response.refusal.delta','response.refusal.done','response.reasoning_summary_part.added','response.reasoning_summary_part.done','response.reasoning_summary_text.delta','response.reasoning_summary_text.done','response.reasoning_text.delta','response.reasoning_text.done'}:
            raise Reject('unsupported Copilot stream event')
        if self.calls:
            if len(self.pending)+len(frame)>MAX_BODY:raise Reject('Copilot frame buffer exceeded')
            self.pending.extend(frame)
            if not self.completed:return b''
            result=bytes(self.pending);self.pending.clear();return result
        return frame

def copilot_frames(resp):
    frame=bytearray()
    # readline(size) bounds each physical line, not just the eventual assembled frame.
    while True:
        line=resp.readline(MAX_BODY+1)
        if not line:
            if frame:raise Reject('partial Copilot SSE frame')
            return
        if len(frame)+len(line)>MAX_BODY:raise Reject('Copilot SSE frame exceeded')
        frame.extend(line)
        if line not in (b'\n',b'\r\n'):continue
        raw=bytes(frame);frame.clear()
        # Validate the SSE envelope as well as its JSON. A client can dispatch
        # by the event field; do not forward a second, conflicting discriminator.
        data=[];events=[]
        for field_line in raw.splitlines():
            if not field_line or field_line.startswith(b':'):continue
            field,sep,value=field_line.partition(b':')
            if value.startswith(b' '):value=value[1:]
            if field==b'data':data.append(value)
            elif field==b'event':events.append(value)
            else:raise Reject('unsupported Copilot SSE field')
        if len(events)>1:raise Reject('duplicate Copilot SSE event')
        if not data:
            if events:raise Reject('Copilot SSE event without data')
            yield raw,None;continue
        if data==[b'[DONE]']:
            if events:raise Reject('unexpected Copilot DONE event field')
            yield raw,'done';continue
        if len(data)!=1:raise Reject('unexpected Copilot SSE data framing')
        doc=json.loads(data[0])
        if not isinstance(doc,dict) or not isinstance(doc.get('type'),str):raise Reject('invalid Copilot SSE event type')
        if events and events[0]!=doc['type'].encode('utf-8'):raise Reject('mismatched Copilot SSE event type')
        yield raw,doc



def filter_tools(route,data,harness=None,meter=None):
    if route=='/v1/messages/count_tokens':return 0
    tools=data.get('tools')
    if not isinstance(tools,list) or any(not isinstance(t,dict) for t in tools):raise Reject('missing common tools')
    if route=='/v1/messages':
        names=[t.get('name') for t in tools]
        expected={'mcp__benchmark_source__'+x for x in SOURCE_NAMES}
        if len(names)!=len(expected) or set(names)!=expected or any(not isinstance(t.get('input_schema'),dict) for t in tools):raise Reject('unexpected Messages tool surface')
        return 4
    if harness=='copilot-cli':
        expected={'benchmark_source-'+x for x in SOURCE_NAMES}|{'task'}
        names=[t.get('name') for t in tools]
        if route!='/v1/responses' or len(names)!=len(expected) or set(names)!=expected or any(t.get('type')!='function' or not isinstance(t.get('parameters'),dict) for t in tools):
            raise Reject('unexpected Copilot tool surface')
        delegated=meter is not None and meter.copilot_task_called
        for t in tools:
            if t['name']=='task' and not delegated:
                p=t['parameters']
                # Only narrow the native orchestration capability; the same four source tools remain unchanged.
                fields=p.get('properties',{})
                for key,value in COPILOT_TASK_FIXED.items():
                    if key not in fields or not isinstance(fields[key],dict):raise Reject('unexpected Copilot task schema')
                    fields[key]['enum']=[value]
                for key,bound in {'name':120,'description':300,'prompt':256*1024}.items():
                    if key not in fields:raise Reject('unexpected Copilot task schema')
                    fields[key]['maxLength']=bound
                allowed=set(COPILOT_TASK_FIXED)|{'name','description','prompt'}
                p['properties']={k:v for k,v in fields.items() if k in allowed}
                p['required']=sorted(allowed);p['additionalProperties']=False
        task_count=0
        for item in data.get('input',[]):
            if isinstance(item,dict) and item.get('type')=='function_call' and item.get('name')=='task':
                args=json.loads(item['arguments'])
                validate_copilot_task(args);task_count+=1
                if meter is not None and meter.copilot_task_receipt!=(item.get('call_id'),args):raise Reject('mismatched prior Copilot delegation')
                if task_count>1:raise Reject('duplicate Copilot delegation')
        if delegated:
            data['tools']=[t for t in tools if t['name']!='task']
            return 4
        return 5
    source=[]
    for t in tools:
        name=t.get('name');kind=t.get('type')
        if kind=='namespace':
            children=t.get('tools')
            if not isinstance(children,list) or any(not isinstance(c,dict) or c.get('type')!='function' for c in children):raise Reject('unexpected namespace shape')
            names=[c.get('name') for c in children]
            if name=='mcp__benchmark_source':
                if len(names)!=len(SOURCE_NAMES) or set(names)!=SOURCE_NAMES:raise Reject('unexpected common namespace')
                source.append(t)
            elif name in ANCILLARY_NAMESPACES:
                if len(names)!=len(ANCILLARY_NAMESPACES[name]) or set(names)!=ANCILLARY_NAMESPACES[name]:raise Reject('unexpected ancillary namespace')
            else:raise Reject('unknown namespace')
        elif kind=='function' and name in ANCILLARY_FUNCTIONS:
            continue
        else:raise Reject('unknown Responses tool')
    if len(source)!=1:raise Reject('missing/duplicate common source namespace')
    # Drop only known irrelevant CLI-native tools; preserve the protocol's namespace.
    data['tools']=source
    return 4

# Match the actual pinned clients, without rewriting their identity.
CODEX_USER_AGENT=re.compile(r"codex_exec/0\.180\.0 \((?:Debian|Mac OS|Linux) [0-9]+(?:\.[0-9]+){0,3}; (?:x86_64|aarch64|arm64|amd64)\) unknown \(codex_exec; 0\.180\.0\)")
CLAUDE_USER_AGENT=re.compile(r"claude-cli/2\.1\.358 \(external, sdk-cli\)")

COPILOT_USER_AGENT=re.compile(r'copilot-agent-runtime/1\.0\.129')

def native_user_agent(route,headers,harness=None):
    values=headers.get_all("User-Agent",[])
    if harness=='copilot-cli':
        if route!='/v1/responses':raise Reject('unsupported Copilot route')
        pattern=COPILOT_USER_AGENT
    else:
        pattern=CODEX_USER_AGENT if route=="/v1/responses" else CLAUDE_USER_AGENT
        if harness is not None and (harness=='claude-code')!=(route!='/v1/responses'):
            raise Reject('unexpected harness route')
    if len(values)!=1 or not pattern.fullmatch(values[0]):
        raise Reject('missing or unexpected native harness user agent')
    return values[0]

class Meter:
    def __init__(self, identity=None, diff_identity=None):
        self.identity=identity;self.diff_identity=diff_identity
        self.lock=threading.Condition(); self.started=time.monotonic(); self.requests=0; self.input=0;self.output=0;self.active=False;self.models=set();self.efforts=set();self.tool_counts=set();self.stopped=False;self.count_token_requests=0;self.attestations=[];self.copilot_task_called=False;self.copilot_task_receipt=None
    def begin(self,cap,effort=None,tool_count=None,prepare=None):
        deadline=min(self.started+MAX_SECONDS,time.monotonic()+MAX_ADMISSION_WAIT)
        with self.lock:
            # A client can act on a flushed terminal event before the previous
            # handler drains EOF and persists the meter. Wait for that lease,
            # never for permission to run concurrently.
            waited=False
            while self.active and not self.stopped:
                remaining=deadline-time.monotonic()
                if remaining<=0:
                    raise BudgetRejected(BudgetReason.TIME if time.monotonic()-self.started>=MAX_SECONDS else BudgetReason.ACTIVE)
                waited=True
                self.lock.wait(remaining)
            if self.stopped:raise UpstreamStopped("upstream failed; case stopped")
            if waited and time.monotonic()>=deadline:
                raise BudgetRejected(BudgetReason.TIME if time.monotonic()-self.started>=MAX_SECONDS else BudgetReason.ACTIVE)
            if self.requests>=MAX_REQUESTS:raise BudgetRejected(BudgetReason.REQUEST)
            if self.input>=MAX_INPUT:raise BudgetRejected(BudgetReason.INPUT)
            if self.output+cap>MAX_OUTPUT:raise BudgetRejected(BudgetReason.OUTPUT)
            if time.monotonic()-self.started>=MAX_SECONDS:raise BudgetRejected(BudgetReason.TIME)
            if prepare is not None:
                tool_count=prepare()
                if time.monotonic()-self.started>=MAX_SECONDS:raise BudgetRejected(BudgetReason.TIME)
            self.requests+=1;self.active=True
            if effort in SAFE_EFFORT:self.efforts.add(effort)
            if tool_count is not None:self.tool_counts.add(tool_count)
            return self.requests
    def finish(self,observed,route,wire_size,cap,status):
        try:
            with self.lock:
                # Fail closed for unknown accounting: charge a conservative request-size
                # proxy and full allowed output, not zero. count_tokens is non-inference.
                if status<200 or status>=300 or observed.get("transport_incomplete"):self.stopped=True
                if route == COUNT_TOKENS:
                    self.count_token_requests += 1
                else:
                    self.input += observed.get('input',wire_size)
                    self.output += observed.get('output',cap)
                    models = []
                    if observed.get('expected_model_seen'): models.append(MODEL)
                    if observed.get('unexpected_model_seen'): models.append('unexpected-or-provider-alias')
                    if not models: models.append('unreported-model')
                    self.models.update(models)
                    identifiers = observed.get('identifiers', {})
                    record = {'request': self.requests, 'route': route, 'status': status,
                              'response_model_observed': models,
                              'trace_sha256': identifiers.get('trace_sha256'),
                              'charge_sha256': identifiers.get('charge_sha256')}
                    # No new lease may be admitted after an ambiguous response label,
                    # missing attestation or reused identifier. Finish accounting for
                    # the already-admitted response first. Never infer actual model
                    # from the client-facing label; wallet reconciliation happens offline.
                    duplicate = any(record[field] is not None and prior[field] == record[field]
                                    for prior in self.attestations
                                    for field in ('trace_sha256', 'charge_sha256'))
                    if models != [MODEL] or not (record['trace_sha256'] or record['charge_sha256']) or duplicate:
                        self.stopped = True
                    self.attestations.append(record)
                row={'requests':self.requests,'input_tokens_or_conservative_bound':self.input,'output_tokens_or_conservative_bound':self.output,'last_usage_known':('input' in observed and 'output'in observed),'status':status,'requested_model':MODEL,'requested_efforts':sorted(self.efforts),'response_model_observed':sorted(self.models),'forwarded_tool_counts':sorted(self.tool_counts),'upstream_stopped':self.stopped,
                     'case_identity':self.identity,'strict_routing':True,'attestation_version':ATTESTATION_VERSION,'attestation_status':'awaiting-wallet-verification',
                     'count_token_requests':self.count_token_requests,'inference_attestations':list(self.attestations)}
                if self.diff_identity is not None:row['diff_identity']=self.diff_identity
                if 'error_category' in observed:row['upstream_error_category']=observed['error_category']
            # Publish without holding the condition lock: waiters can enforce
            # their deadline, but the active lease still excludes admission.
            path=os.environ.get('METER_PATH')
            if path:
                p=pathlib.Path(path);t=p.with_suffix('.tmp');t.write_text(json.dumps(row)+'\n');t.replace(p)
            # The cumulative list is written to the receipt once. Log one digest
            # record per inference rather than quadratically repeating the list.
            summary = {k:v for k,v in row.items() if k != 'inference_attestations'}
            if route != COUNT_TOKENS:
                summary['last_inference_attestation'] = row['inference_attestations'][-1]
            print(json.dumps(summary),flush=True)
        except Exception:
            with self.lock:self.stopped=True
            raise
        finally:
            # A new lease is admitted only after accounting and receipt publication.
            with self.lock:
                self.active=False
                self.lock.notify_all()


def observe(doc, totals):
    if not isinstance(doc,dict): return
    for obj in (doc,doc.get('response'),doc.get('message')):
        if not isinstance(obj,dict):continue
        if isinstance(obj.get('model'),str) and obj['model']:
            # Stickiness matters: a later terminal snapshot can echo the requested
            # model after a different model appeared in an earlier event.
            totals['expected_model_seen' if obj['model']==MODEL else 'unexpected_model_seen']=True
        usage=obj.get('usage')
        if not isinstance(usage,dict):continue
        for target,field in [('input','input_tokens'),('output','output_tokens')]:
            n=usage.get(field)
            if type(n) is int and n>=0:
                # Anthropic input_tokens excludes cache-read/creation. Responses input_tokens includes them.
                if target=='input' and 'cache_read_input_tokens' in usage:
                    n+=sum(usage.get(k,0) for k in ('cache_read_input_tokens','cache_creation_input_tokens') if type(usage.get(k,0)) is int)
                totals[target]=max(totals.get(target,0),n)

SAFE_ERROR_TYPES={
    'invalid_request_error','authentication_error','permission_error',
    'permission_denied','forbidden','invalid_api_key','rate_limit_error',
    'rate_limit_exceeded','not_found_error','overloaded_error','api_error',
    'insufficient_quota','unsupported_model','model_not_found',
}

def classify_http_error(exc):
    # Only enumerated categories leave the boundary; body text/header values do not.
    if exc.headers.get('cf-mitigated','').lower()=='challenge':
        return 'cloudflare-challenge'
    ctype=exc.headers.get('Content-Type','').split(';',1)[0].lower()
    if ctype=='text/html':return 'html-error'
    if ctype!='application/json' and not ctype.endswith('+json'):return 'non-json-error'
    try:
        raw=exc.read(32769)
        if len(raw)>32768:return 'oversized-json-error'
        obj=json.loads(raw)
        error=obj.get('error',{}) if isinstance(obj,dict) else {}
        if isinstance(error,dict):
            for field in ('code','type'):
                v=error.get(field)
                if isinstance(v,str) and v in SAFE_ERROR_TYPES:return 'json-'+v
        return 'json-error'
    except (OSError,ValueError,TypeError):return 'unreadable-json-error'

class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self,*args,**kwargs):return None

def admit_copilot(meter,cap,effort,route,data):
    wire=None
    def prepare():
        nonlocal wire
        count=filter_tools(route,data,'copilot-cli',meter)
        wire=json.dumps(data,separators=(',',':')).encode()
        return count
    meter.begin(cap,effort,prepare=prepare)
    return wire

class Handler(BaseHTTPRequestHandler):
    protocol_version='HTTP/1.0'
    def log_message(self,*args): pass
    def do_GET(self):
        if self.path=='/health':
            self.send_response(200);self.end_headers();self.wfile.write(b'ok')
        else:self.send_error(404)
    def send_protocol_error(self,route,status,message):
        if status==401:kind='authentication_error'
        elif status==403:kind='permission_error'
        elif status==429:kind='rate_limit_error'
        elif 400<=status<500:kind='invalid_request_error'
        else:kind='api_error'
        error={'type':kind,'message':message}
        payload={'type':'error','error':error} if route.startswith('/v1/messages') else {'error':error}
        raw=json.dumps(payload,separators=(',',':')).encode()
        self.send_response(status);self.send_header('Content-Type','application/json');self.send_header('Content-Length',str(len(raw)));self.end_headers();self.wfile.write(raw)
    def do_POST(self):
        if self.headers.get('Authorization')!='Bearer '+self.server.fake and self.headers.get('x-api-key')!=self.server.fake:
            self.send_error(403,'benchmark proxy token refused');return
        try:
            n=int(self.headers.get('Content-Length','0'))
            if not 0<n<=MAX_BODY:raise Reject('request body limit')
            wire=self.rfile.read(n)
            if len(wire)!=n:raise Reject('partial body')
            data=json.loads(wire)
            if not isinstance(data,dict):raise Reject('invalid JSON')
            route,cap=validate(self.path,data)
            harness=self.server.meter.identity['harness']
            user_agent=native_user_agent(route,self.headers,harness)
            if route=='/v1/responses' and not data.get('max_output_tokens'):
                data['max_output_tokens']=cap
            effort=data.get('reasoning',{}).get('effort') if route=='/v1/responses' else data.get('output_config',{}).get('effort')
            if harness=='copilot-cli':
                wire=admit_copilot(self.server.meter,cap,effort,route,data)
            else:
                count=filter_tools(route,data,harness,self.server.meter)
                wire=json.dumps(data,separators=(',',':')).encode()
                self.server.meter.begin(cap,effort,count)
        except UpstreamStopped:
            self.send_protocol_error(route,400,'benchmark case stopped after an upstream error');return
        except BudgetRejected as exc:
            # A fixed reason only: no arguments, request contents, usage or credentials.
            print(json.dumps({'budget_rejection':exc.reason.value}),flush=True)
            self.send_protocol_error(route,400,str(exc));return
        except (ValueError,Reject,TypeError,AttributeError,KeyError):
            self.send_error(400,'benchmark request not allowed');return
        totals={};status=599
        try:
            h={'Content-Type':'application/json','User-Agent':user_agent}
            if route.startswith('/v1/messages'):h['x-api-key']=self.server.key
            else:h['Authorization']='Bearer '+self.server.key
            for k,v in self.headers.items():
                if k.lower() in FORWARD_HEADERS: h[k]=v
            if route != COUNT_TOKENS: h['x-promplate-no-fallback']='1'
            req=urllib.request.Request(self.server.origin+self.path,data=wire,headers=h,method='POST')
            try: resp=self.server.opener.open(req,timeout=120)
            except urllib.error.HTTPError as exc:
                # Preserve terminal status, but never relay raw provider data.
                status=exc.code
                try:
                    totals['error_category']=classify_http_error(exc)
                finally:
                    exc.close()
                self.send_protocol_error(route,status if 400<=status<600 else 502,'upstream returned HTTP '+str(status));return
            with resp:
                status=resp.status
                if route != COUNT_TOKENS:
                    totals['identifiers']=response_identifiers(resp.headers)
                self.send_response(status);ctype=resp.headers.get('Content-Type','application/json');self.send_header('Content-Type',ctype);self.end_headers()
                if 'text/event-stream' in ctype:
                    # Read SSE lines rather than waiting for entire response.
                    # A successful HTTP status is not proof of a completed stream.
                    terminal={'/v1/responses':'response.completed','/v1/messages':'message_stop'}.get(route)
                    completed=False
                    if harness=='copilot-cli':
                        guard=CopilotStreamGuard(self.server.meter,[t['name'] for t in data['tools']])
                        try:
                            for frame,doc in copilot_frames(resp):
                                if time.monotonic()-self.server.meter.started>=MAX_SECONDS:raise Reject('Copilot deadline')
                                if doc=='done':
                                    if not guard.completed:raise Reject('premature Copilot DONE')
                                    forwarded=frame
                                elif doc is None:
                                    # Don't leak unvalidated function-associated frames while buffering.
                                    if guard.calls and not guard.completed:
                                        if len(guard.pending)+len(frame)>MAX_BODY:raise Reject('Copilot frame buffer exceeded')
                                        guard.pending.extend(frame);forwarded=b''
                                    else:forwarded=frame
                                else:
                                    observe(doc,totals)
                                    forwarded=guard.accept(doc,frame)
                                if forwarded:self.wfile.write(forwarded);self.wfile.flush()
                            completed=guard.completed
                        except (ValueError,TypeError,KeyError,AttributeError):raise Reject('invalid Copilot stream') from None
                    else:
                        for line in resp:
                            if time.monotonic()-self.server.meter.started>=MAX_SECONDS:
                                totals['transport_incomplete']=True
                                break
                            if line.startswith(b'data:'):
                                try:
                                    doc=json.loads(line[5:].strip())
                                    observe(doc,totals)
                                    if isinstance(doc,dict):
                                        event=doc.get('type')
                                        if terminal is not None and event==terminal:completed=True
                                        if event in ('error','response.failed','response.incomplete'):
                                            totals['transport_incomplete']=True
                                except (ValueError,TypeError,KeyError,AttributeError):pass
                            self.wfile.write(line);self.wfile.flush()
                    if not completed or time.monotonic()-self.server.meter.started>=MAX_SECONDS:
                        totals['transport_incomplete']=True
                else:
                    raw=resp.read(MAX_BODY+1)
                    if len(raw)>MAX_BODY:raise Reject('response body limit')
                    if harness=='copilot-cli':raise Reject('Copilot requires streaming')
                    try:observe(json.loads(raw),totals)
                    except (ValueError,TypeError):pass
                    self.wfile.write(raw)
        except (OSError,Reject,TimeoutError,urllib.error.URLError):
            # Connection may have admitted a model request: do not allow later calls.
            totals['transport_incomplete']=True
        finally:
            self.server.meter.finish(totals,route,n,cap,status)

def main():
    origin,key=config()
    fake=os.environ.get('BENCHMARK_FAKE_TOKEN','')
    if not re.fullmatch(r'benchmark-[0-9a-f]{32,64}',fake):raise Reject('invalid isolated client token')
    server=ThreadingHTTPServer(('0.0.0.0',8080),Handler)
    # Harness/case comes from the workflow, never from the agent request.
    from store_cli_result import scope
    import sys
    harness, case = sys.argv[1:3]
    row, _ = scope(harness, case)
    identity = {'harness':harness,'case':int(case),'head':row['head'],'base':row['base']}
    if not all(re.fullmatch(r'[0-9a-f]{40}', identity[k]) for k in ('head','base')):
        raise Reject('invalid immutable case refs')
    from case_identity import validate_diff_identity
    proof=validate_diff_identity(row,json.loads(pathlib.Path(os.environ['DIFF_IDENTITY_PATH']).read_text()))
    server.origin=origin;server.key=key;server.fake=fake;server.meter=Meter(identity,proof)
    server.opener=urllib.request.build_opener(urllib.request.ProxyHandler({}),NoRedirect())
    server.serve_forever()
if __name__=='__main__':
    main()
