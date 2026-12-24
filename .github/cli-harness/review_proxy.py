#!/usr/bin/env python3
"""Trusted benchmark-only DS transport. Agent gets only a fake key.
No request/response content, credentials or tool text are logged.
"""
import json, os, pathlib, re, threading, time, tomllib, urllib.error, urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit

MODEL = 'deepseek-flash'
MAX_REQUESTS = 64
MAX_INPUT = 20_000_000
MAX_OUTPUT = 512_000
MAX_BODY = 8 * 1024 * 1024
MAX_SECONDS = 40 * 60
MAX_PER_REQUEST_OUTPUT = 65_536
ALLOWED = {'/v1/messages', '/v1/messages/count_tokens', '/v1/responses'}
FORWARD_HEADERS = {'anthropic-version', 'anthropic-beta', 'openai-beta', 'accept'}
SAFE_EFFORT = {'max', 'ultra'}
class Reject(Exception): pass

def config():
    data = tomllib.loads(os.environ['CODEX_CONFIG'])
    provider = data['model_providers'][data['model_provider']]
    base = urlsplit(provider['base_url'])
    if base.scheme != 'https' or base.hostname != 'api.promplate.dev' or base.port not in (None, 443) or base.username or base.password or base.query or base.fragment or base.path.rstrip('/') != '/v1':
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
def filter_tools(route,data):
    if route=='/v1/messages/count_tokens':return 0
    tools=data.get('tools')
    if not isinstance(tools,list) or any(not isinstance(t,dict) for t in tools):raise Reject('missing common tools')
    if route=='/v1/messages':
        names=[t.get('name') for t in tools]
        expected={'mcp__benchmark_source__'+x for x in SOURCE_NAMES}
        if len(names)!=len(expected) or set(names)!=expected or any(not isinstance(t.get('input_schema'),dict) for t in tools):raise Reject('unexpected Messages tool surface')
        return 4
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

class Meter:
    def __init__(self):
        self.lock=threading.Lock(); self.started=time.monotonic(); self.requests=0; self.input=0;self.output=0;self.active=False;self.models=set();self.efforts=set();self.tool_counts=set()
    def begin(self,cap,effort=None,tool_count=None):
        with self.lock:
            if self.active or self.requests>=MAX_REQUESTS or self.input>=MAX_INPUT or self.output+cap>MAX_OUTPUT or time.monotonic()-self.started>=MAX_SECONDS: raise Reject('benchmark request/time/token budget reached')
            self.requests+=1;self.active=True
            if effort in SAFE_EFFORT:self.efforts.add(effort)
            if tool_count is not None:self.tool_counts.add(tool_count)
            return self.requests
    def finish(self,observed,route,wire_size,cap,status):
        with self.lock:
            # Fail closed for unknown accounting: charge a conservative request-size
            # proxy and full allowed output, not zero. count_tokens is non-inference.
            if route!='/v1/messages/count_tokens':
                self.input += observed.get('input',wire_size)
                self.output += observed.get('output',cap)
            self.active=False
            if observed.get('served_model')==MODEL:self.models.add(MODEL)
            elif observed.get('served_model'):self.models.add('unexpected-or-provider-alias')
            row={'requests':self.requests,'input_tokens_or_conservative_bound':self.input,'output_tokens_or_conservative_bound':self.output,'last_usage_known':('input' in observed and 'output'in observed),'status':status,'requested_model':MODEL,'requested_efforts':sorted(self.efforts),'response_model_observed':sorted(self.models),'forwarded_tool_counts':sorted(self.tool_counts)}
            path=os.environ.get('METER_PATH')
            if path:
                p=pathlib.Path(path);t=p.with_suffix('.tmp');t.write_text(json.dumps(row)+'\n');t.replace(p)
            print(json.dumps(row),flush=True)

def observe(doc, totals):
    if not isinstance(doc,dict): return
    for obj in (doc,doc.get('response'),doc.get('message')):
        if not isinstance(obj,dict):continue
        if isinstance(obj.get('model'),str):totals['served_model']=obj['model']
        usage=obj.get('usage')
        if not isinstance(usage,dict):continue
        for target,field in [('input','input_tokens'),('output','output_tokens')]:
            n=usage.get(field)
            if type(n) is int and n>=0:
                # Anthropic input_tokens excludes cache-read/creation. Responses input_tokens includes them.
                if target=='input' and 'cache_read_input_tokens' in usage:
                    n+=sum(usage.get(k,0) for k in ('cache_read_input_tokens','cache_creation_input_tokens') if type(usage.get(k,0)) is int)
                totals[target]=max(totals.get(target,0),n)

class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self,*args,**kwargs):return None

class Handler(BaseHTTPRequestHandler):
    protocol_version='HTTP/1.0'
    def log_message(self,*args): pass
    def do_GET(self):
        if self.path=='/health':
            self.send_response(200);self.end_headers();self.wfile.write(b'ok')
        else:self.send_error(404)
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
            count=filter_tools(route,data)
            if route=='/v1/responses' and not data.get('max_output_tokens'):
                data['max_output_tokens']=cap
            wire=json.dumps(data,separators=(',',':')).encode()
            effort=data.get('reasoning',{}).get('effort') if route=='/v1/responses' else data.get('output_config',{}).get('effort')
            self.server.meter.begin(cap,effort,count)
        except (ValueError,Reject,TypeError,AttributeError):
            self.send_error(400,'benchmark request not allowed');return
        totals={};status=599
        try:
            h={'Content-Type':'application/json'}
            if route.startswith('/v1/messages'):h['x-api-key']=self.server.key
            else:h['Authorization']='Bearer '+self.server.key
            for k,v in self.headers.items():
                if k.lower() in FORWARD_HEADERS: h[k]=v
            req=urllib.request.Request(self.server.origin+self.path,data=wire,headers=h,method='POST')
            try: resp=self.server.opener.open(req,timeout=120)
            except urllib.error.HTTPError as exc:
                # Do not relay potentially sensitive error headers/bodies or retry.
                status=exc.code
                self.send_error(502,'upstream returned HTTP '+str(status));return
            with resp:
                status=resp.status
                self.send_response(status);ctype=resp.headers.get('Content-Type','application/json');self.send_header('Content-Type',ctype);self.end_headers()
                if 'text/event-stream' in ctype:
                    # Read SSE lines rather than waiting for entire response.
                    for line in resp:
                        if time.monotonic()-self.server.meter.started>=MAX_SECONDS:break
                        if line.startswith(b'data:'):
                            try:observe(json.loads(line[5:].strip()),totals)
                            except (ValueError,TypeError):pass
                        self.wfile.write(line);self.wfile.flush()
                else:
                    raw=resp.read(MAX_BODY+1)
                    if len(raw)>MAX_BODY:raise Reject('response body limit')
                    try:observe(json.loads(raw),totals)
                    except (ValueError,TypeError):pass
                    self.wfile.write(raw)
        except (OSError,Reject,TimeoutError,urllib.error.URLError):
            # Connection may have admitted a model request: no automatic retry.
            pass
        finally:
            self.server.meter.finish(totals,route,n,cap,status)

def main():
    origin,key=config()
    fake=os.environ.get('BENCHMARK_FAKE_TOKEN','')
    if not re.fullmatch(r'benchmark-[0-9a-f]{32,64}',fake):raise Reject('invalid isolated client token')
    server=ThreadingHTTPServer(('0.0.0.0',8080),Handler)
    server.origin=origin;server.key=key;server.fake=fake;server.meter=Meter()
    server.opener=urllib.request.build_opener(NoRedirect())
    server.serve_forever()
if __name__=='__main__':
    main()
