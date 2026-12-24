#!/usr/bin/env python3
"""Pinned Copilot CLI native code-review, using only isolated BYOK and read-only MCP."""
import json,os,pathlib,re,selectors,signal,subprocess,tempfile,time
VERSION='1.0.129'
MODEL='deepseek-flash'
SELECTED='benchmark/deepseek-flash'
SOURCE={'benchmark_source-'+name for name in ('get_diff','read_file','list_files','search')}
DELEGATE={'agent_type':'code-review','model':SELECTED,'reasoning_effort':'max','mode':'sync'}
def valid_task(args):
    if not isinstance(args,dict) or set(args)!=set(DELEGATE)|{'name','description','prompt'} or any(args[k]!=v for k,v in DELEGATE.items()):return False
    return all(isinstance(args[k],str) and args[k].strip() and len(args[k].encode())<=bound for k,bound in {'name':120,'description':300,'prompt':256*1024}.items())
MAX_SECONDS=2400
MAX_LINE=4*1024*1024
MAX_OUTPUT=256*1024
MAX_EVENTS=8000

def required(name):
    value=os.environ.get(name)
    if not value:raise ValueError('missing environment')
    return value

class Receipt:
    def __init__(self):
        self.agent=None
        self.configured=False
        self.completed=False
        self.task=None
        self.task_done=False
        self.calls=set()
        self.started=0
        self.byok=0
        self.agent_calls=0
        self.source_done=False
        self.tools={}
        self.final=None
        self.result=False
        self.events=set()
    def event(self,e):
        if not isinstance(e,dict):raise ValueError('invalid event')
        kind=e.get('type'); d=e.get('data',{}); agent=e.get('agentId')
        if not isinstance(d,dict) or self.result:raise ValueError('invalid event ordering')
        if kind!='result':
            ident=e.get('id')
            if not isinstance(ident,str) or ident in self.events:raise ValueError('duplicate event')
            self.events.add(ident)
        if agent is not None and kind!='subagent.started' and agent!=self.agent:raise ValueError('unexpected agent')
        if kind=='model.call_start':
            if d.get('model')!=MODEL:raise ValueError('wrong model')
            self.started+=1
        if kind=='model.call_final_result':
            if d.get('model')!=MODEL or d.get('isByok') is not True or d.get('result')!='success':raise ValueError('non-BYOK or failed call')
            self.byok+=1
            if agent:self.agent_calls+=1
        if kind=='assistant.message':
            if d.get('model')!=MODEL or d.get('serverTools',{}).get('provider')!='openai-responses':raise ValueError('wrong provider')
            call=d.get('apiCallId')
            if not isinstance(call,str) or not call or call in self.calls:raise ValueError('duplicate model call')
            self.calls.add(call)
            for t in d.get('toolRequests',[]):
                n=t.get('name')
                if n not in SOURCE|{'task'}:raise ValueError('unexpected tool')
                if n=='task' and (agent or self.task or not valid_task(t.get('arguments'))):raise ValueError('unexpected delegation')
            if self.completed and not agent and not d.get('toolRequests'):
                self.final=d.get('content')
        if kind=='tool.execution_start':
            n=d.get('toolName'); key=(agent,d.get('toolCallId'))
            if n not in SOURCE|{'task'} or key in self.tools or not isinstance(key[1],str):raise ValueError('unexpected tool')
            if n=='task':
                if agent or self.task or not valid_task(d.get('arguments')):raise ValueError('unexpected delegation')
                self.task=key[1]
            self.tools[key]=n
        if kind=='tool.execution_complete':
            key=(agent,d.get('toolCallId'))
            n=self.tools.pop(key,None)
            if not n or d.get('success') is not True:raise ValueError('failed tool')
            if n=='task':
                if not self.completed:raise ValueError('task not completed')
                self.task_done=True
            elif agent and n=='benchmark_source-get_diff':self.source_done=True
        if kind=='subagent.started':
            if self.agent or not isinstance(agent,str) or d.get('agentName')!='code-review' or d.get('model')!=SELECTED or d.get('toolCallId')!=self.task or d.get('executionMode')!='sync':raise ValueError('unexpected native agent')
            self.agent=agent
        if kind=='subagent.configured':
            if self.configured or d.get('model')!=SELECTED or d.get('reasoningEffort')!='max':raise ValueError('wrong agent configuration')
            self.configured=True
        if kind=='subagent.completed':
            if self.completed or d.get('agentName')!='code-review' or d.get('model')!=SELECTED or d.get('toolCallId')!=self.task or d.get('firstDispatchedModel')!=MODEL or not self.configured or not self.source_done or not self.agent_calls:raise ValueError('unverified native review')
            self.completed=True
        if kind in ('session.error','error','subagent.failed','subagent.aborted','assistant.turn_failed'):raise ValueError('failed session')
        if kind=='result':
            u=e.get('usage',{})
            if e.get('exitCode')!=0 or u.get('premiumRequests')!=0 or u.get('codeChanges')!={'linesAdded':0,'linesRemoved':0,'filesModified':[]}:raise ValueError('unexpected session result')
            self.result=True
    def finish(self,usage):
        if not (self.result and self.completed and self.configured and self.task_done and self.source_done and not self.tools and self.started==self.byok==len(self.calls) and self.agent_calls>0):
            raise ValueError('missing native receipt')
        if not isinstance(self.final,str) or not self.final.strip() or len(self.final.encode())>MAX_OUTPUT:raise ValueError('missing final review')
        if usage.get('totalPremiumRequestCost')!=0 or usage.get('totalNanoAiu')!=0 or usage.get('codeChanges',{}).get('filesModifiedCount')!=0 or usage.get('currentModel')!=MODEL:raise ValueError('invalid usage')
        metrics=usage.get('modelMetrics',{})
        if set(metrics)!={MODEL} or metrics[MODEL]['requests']['count']!=self.byok:raise ValueError('unmatched usage')
        agents=usage.get('agentMetrics',{})
        if set(agents)!={'main','code-review'} or agents['code-review']['invocationCount']!=1 or agents['code-review']['modelMetrics'][MODEL]['requests']['count']!=self.agent_calls:raise ValueError('unmatched agent usage')
        if any(set(a['modelMetrics'])!={MODEL} for a in agents.values()):raise ValueError('mixed models')
        if agents['main']['modelMetrics'][MODEL]['requests']['count']+self.agent_calls!=self.byok:raise ValueError('duplicate usage')
        u=metrics[MODEL]['usage']
        keys={'input_tokens':'inputTokens','cached_input_tokens':'cacheReadTokens','output_tokens':'outputTokens'}
        out={k:u[v] for k,v in keys.items()}
        if any(type(n) is not int or n<0 for n in out.values()):raise ValueError('invalid usage')
        return self.final,out,{'agent':'code-review','completed':True,'byok_requests':self.byok}

def monitor(cmd,env,cwd,usage_file):
    receipt=Receipt()
    with subprocess.Popen(cmd,cwd=cwd,env=env,stdin=subprocess.DEVNULL,stdout=subprocess.PIPE,stderr=subprocess.DEVNULL,start_new_session=True,bufsize=0) as proc:
        try:
            end=time.monotonic()+MAX_SECONDS
            with selectors.DefaultSelector() as selector:
                selector.register(proc.stdout,selectors.EVENT_READ); pending=b''; n=0
                while True:
                    remaining=end-time.monotonic()
                    if remaining<=0 or not selector.select(remaining):raise ValueError('review timeout')
                    chunk=os.read(proc.stdout.fileno(),65536)
                    if not chunk:
                        if pending:raise ValueError('partial event')
                        break
                    pending+=chunk
                    while b'\n' in pending:
                        line,pending=pending.split(b'\n',1);n+=1
                        if n>MAX_EVENTS or len(line)>MAX_LINE:raise ValueError('event bound')
                        receipt.event(json.loads(line))
                    if len(pending)>MAX_LINE:raise ValueError('event bound')
            if proc.wait(timeout=max(1,end-time.monotonic()))!=0:raise ValueError('failed CLI')
            if not usage_file.is_file() or usage_file.stat().st_size>MAX_OUTPUT:raise ValueError('missing usage')
            return receipt.finish(json.loads(usage_file.read_text()))
        finally:
            if proc.poll() is None:os.killpg(proc.pid,signal.SIGKILL);proc.wait()

def context_limits(path):
    # Codex 0.180.0 ModelInfo::resolved_context_window and usable_context_window:
    # context_window.or(max_context_window), and 95% default if omitted.
    entries=[m for m in json.loads(path.read_text())['models'] if m.get('slug')==MODEL]
    if len(entries)!=1:raise ValueError('invalid catalog')
    entry=entries[0];total=entry.get('context_window')
    if total is None:total=entry.get('max_context_window')
    fraction=entry.get('effective_context_window_percent',95)
    cap=65536
    if type(total) is not int or not cap<total<=4294967295 or type(fraction) is not int or not 0<fraction<=100:raise ValueError('invalid catalog limits')
    # Copilot declares separate prompt and total limits; never exceed the
    # source catalog's usable input window or the remaining context after output.
    prompt=min(total*fraction//100,total-cap)
    if prompt<=0:raise ValueError('invalid context headroom')
    return prompt,total,cap

def main():
    base,head=required('BASE_SHA'),required('HEAD_SHA')
    if not all(re.fullmatch('[0-9a-f]{40}',v) for v in (base,head)) or os.environ.get('MODEL',MODEL)!=MODEL:raise ValueError('invalid case')
    case=pathlib.Path(required('CASE_DIR')).resolve(strict=True);diff=pathlib.Path(required('CASE_DIFF_FILE')).resolve(strict=True)
    prompt=pathlib.Path(required('PROMPT_FILE')).read_text()
    if not prompt or len(prompt.encode())>MAX_OUTPUT:raise ValueError('invalid prompt')
    output=pathlib.Path(required('OUTPUT_FILE'))
    if output.exists():raise ValueError('existing result')
    proxy,fake=required('BENCHMARK_BASE_URL'),required('BENCHMARK_FAKE_TOKEN')
    if not re.fullmatch('benchmark-[0-9a-f]{32,64}',fake) or not re.fullmatch(r'http://(?:review-proxy|127\.0\.0\.1):[0-9]+/v1',proxy):raise ValueError('invalid isolated proxy')
    max_prompt,total,cap=context_limits(pathlib.Path(required('BENCHMARK_MODEL_CATALOG')))
    with tempfile.TemporaryDirectory(prefix='copilot-review-') as td:
        tmp=pathlib.Path(td);home=tmp/'home';home.mkdir(mode=0o700)
        provider={'providers':[{'name':'benchmark','type':'openai','baseUrl':proxy,'wireApi':'responses','transport':'http','apiKey':fake}],'models':[{'id':MODEL,'provider':'benchmark','maxPromptTokens':max_prompt,'maxContextWindowTokens':total,'maxOutputTokens':cap,'capabilities':{'supports':{'tool_calls':True,'streaming':True,'reasoning_effort':['max']}}}]}
        config=home/'providers.json';config.write_text(json.dumps(provider));config.chmod(0o600)
        server=pathlib.Path(__file__).with_name('source_mcp.py').resolve(strict=True)
        mcp=home/'mcp.json';mcp.write_text(json.dumps({'mcpServers':{'benchmark_source':{'command':'python3','args':[str(server)],'tools':['get_diff','read_file','list_files','search']}}}))
        env={'HOME':str(home),'COPILOT_HOME':str(home),'COPILOT_PROVIDERS_CONFIG':str(config),'COPILOT_OFFLINE':'true','XDG_CONFIG_HOME':str(home),'XDG_CACHE_HOME':str(home),'XDG_DATA_HOME':str(home),'PATH':os.environ['PATH'],'LANG':'C.UTF-8','CASE_DIR':str(case),'CASE_DIFF_FILE':str(diff),'GIT_CONFIG_NOSYSTEM':'1','GIT_CONFIG_GLOBAL':'/dev/null'}
        version=subprocess.check_output(['copilot','--version'],env=env,cwd=tmp,stderr=subprocess.DEVNULL,timeout=30).decode().splitlines()
        if not version or version[0]!='GitHub Copilot CLI '+VERSION+'.':raise ValueError('unexpected version')
        usage_file=tmp/'usage.json'
        # The same task prompt is preserved verbatim; the native review command and explicit delegation are harness-specific.
        instruction='/review Delegate exactly once to the built-in code-review agent using model benchmark/deepseek-flash, reasoning_effort max, mode sync. Give it the full review task below, and use its findings for the final review. The only data tools are benchmark_source.\n\n'+prompt
        cmd=['copilot','--no-auto-update','--disable-client-telemetry','--disable-builtin-mcps','--disable-mcp-server=computer-use','--no-custom-instructions','--no-ask-user','--model='+SELECTED,'--reasoning-effort=max','--output-format=json','--additional-mcp-config=@'+str(mcp),'--allow-tool=benchmark_source','--allow-tool=task','--available-tools='+','.join(sorted(SOURCE|{'task'})),'--usage-output-file='+str(usage_file),'-p',instruction]
        final,usage,native=monitor(cmd,env,tmp,usage_file)
        if fake in final:raise ValueError('token in result')
        with output.open('x') as f:json.dump({'tool':'copilot-cli','head':head,'base':base,'model':MODEL,'review_text':final,'cli_version':VERSION,'cli_effort':'max','requested_effort':'ultra','native_review':native,'usage':usage},f,ensure_ascii=False);f.write('\n')
    print('completed native Copilot CLI review')

if __name__=='__main__':
    try:main()
    except (ValueError,KeyError,TypeError,AttributeError,OSError,subprocess.SubprocessError):
        raise SystemExit('copilot native review incomplete') from None
