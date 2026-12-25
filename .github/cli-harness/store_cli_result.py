#!/usr/bin/env python3
"""Publish public benchmark receipts only, to unique per-case Git refs."""
import hashlib,base64,json,pathlib,re,subprocess,sys,time
from datetime import datetime,timezone
from email.utils import parsedate_to_datetime
from math import ceil
REPO='rb-hq/martian-offline-bench-20261224'
HERE=pathlib.Path(__file__).resolve().parent
MAX_RETRY_AFTER=60
class CheckpointAPIError(RuntimeError):
    def __init__(self,retryable=False,status=None,category='api',retry_after=None):
        self.retryable=retryable
        self.status=status
        self.category=category
        self.retry_after=retry_after
        super().__init__('GitHub benchmark checkpoint API failed')
def response_headers(stdout):
    # gh --include emits an HTTP status line and headers before the body.
    # Retain only the few rate-limit fields, never log arbitrary headers/body.
    prefix,sep,body=stdout.replace('\r\n','\n').partition('\n\n')
    lines=prefix.splitlines()
    status=re.fullmatch(r'HTTP/\S+ ([1-5][0-9]{2})(?: .*)?',lines[0]) if lines else None
    if not sep or not status:return None,{},stdout
    headers={}
    for line in lines[1:]:
        key,colon,value=line.partition(':')
        key=key.lower()
        if colon and key in {'retry-after','x-ratelimit-remaining','x-ratelimit-reset'}:
            if key in headers:headers[key]=None
            else:headers[key]=value.strip()
    return int(status[1]),headers,body
def rate_limit_error(code,headers):
    remaining=headers.get('x-ratelimit-remaining')
    limited=code==429 or (code==403 and ('retry-after' in headers or remaining=='0'))
    if not limited:return None
    delay=None;valid=True
    try:
        if 'retry-after' in headers:
            raw=headers['retry-after']
            if not isinstance(raw,str):raise ValueError
            if re.fullmatch(r'[0-9]{1,10}',raw):delay=int(raw)
            else:
                parsed=parsedate_to_datetime(raw)
                if parsed.tzinfo is None:raise ValueError
                delay=max(0,ceil(parsed.timestamp()-time.time()))
        elif remaining=='0':
            raw=headers.get('x-ratelimit-reset')
            if not isinstance(raw,str) or not re.fullmatch(r'[0-9]{1,12}',raw):raise ValueError
            delay=max(0,ceil(int(raw)-time.time()))
        else:
            # GitHub advises waiting at least one minute for unspecified
            # secondary rate limits. The publication-wide deadline still applies.
            delay=60
    except (ValueError,TypeError,OverflowError):valid=False
    if not valid or delay is None or delay>MAX_RETRY_AFTER:
        return CheckpointAPIError(False,code,'rate-limit')
    return CheckpointAPIError(True,code,'rate-limit',delay)
def gh(path,method='GET',data=None,return_missing=False,timeout=60):
    cmd=['gh','api','--include','-X',method,f'repos/{REPO}/{path}']
    if data is not None:cmd+=['--input','-']
    try:
        r=subprocess.run(cmd,input=json.dumps(data) if data is not None else None,text=True,capture_output=True,timeout=timeout)
    except subprocess.TimeoutExpired:
        raise CheckpointAPIError(retryable=True,category='timeout') from None
    header_status,headers,body=response_headers(r.stdout)
    if r.returncode:
        status=re.search(r'\(HTTP ([1-5][0-9]{2})\)\s*$',r.stderr)
        stderr_status=int(status[1]) if status else None
        if header_status is not None and stderr_status is not None and header_status!=stderr_status:
            raise CheckpointAPIError(False,category='response')
        code=header_status if header_status is not None else stderr_status
        if return_missing and code==404:return None
        if code is not None:
            limited=rate_limit_error(code,headers)
            if limited is not None:raise limited
            retryable=500<=code<600 or (method=='GET' and code==404)
            raise CheckpointAPIError(retryable,code,'http')
        retryable=bool(re.search(r'connection (?:refused|reset|timed out)|i/o timeout|TLS handshake timeout|temporary failure in name resolution|no such host|unexpected EOF|context deadline exceeded',r.stderr,re.I))
        raise CheckpointAPIError(retryable,category='transport' if retryable else 'api')
    if header_status is None or not 200<=header_status<300:
        raise CheckpointAPIError(False,header_status,'response')
    try:return json.loads(body)
    except ValueError:
        # A successful transport with malformed JSON is ambiguous, not proof of
        # non-application. The caller may reconcile the exact expected object.
        raise CheckpointAPIError(True,category='response') from None
def scope(h,n):
    if h not in ('raw-codex','claude-code','copilot-cli') or not re.fullmatch(r'(?:[1-9]|[1-4][0-9]|50)',n):raise ValueError('invalid scope')
    from case_identity import case_row
    case=case_row(n)
    namespace='cli-reviews-strict-corrected' if case['behind'] else 'cli-reviews-strict'
    return {**case, 'case':int(n)}, f'heads/{namespace}/{h}/pr-{int(n):03d}'
OBJECT_TIMEOUT=15
PUBLICATION_SECONDS=300
publication_deadline=None
def object_timeout():
    if publication_deadline is None:return OBJECT_TIMEOUT
    remaining=publication_deadline-time.monotonic()
    if remaining<=0:raise CheckpointAPIError(False,category='deadline')
    return min(OBJECT_TIMEOUT,remaining)
def pause(seconds):
    if publication_deadline is not None and time.monotonic()+seconds>=publication_deadline:
        raise CheckpointAPIError(False,category='deadline')
    if seconds:time.sleep(seconds)
RETRY_DELAYS=(0,0.5,1,2)
BOT_NAME='github-actions[bot]'
BOT_EMAIL='41898282+github-actions[bot]@users.noreply.github.com'
HEX_SHA=re.compile(r'[0-9a-f]{40}')
def object_id(kind,body):
    return hashlib.sha1(kind.encode()+b' '+str(len(body)).encode()+b'\0'+body).hexdigest()
def safe_failure(stage,exc):
    # Record only known category and status, never the raw response or credentials.
    print(json.dumps({'checkpoint_stage':stage,'status':exc.status,'category':exc.category,'retry_after_seconds':exc.retry_after}),flush=True)
def wait_retry(exc):
    if exc.retry_after is not None:pause(exc.retry_after)
def no_readback(exc):
    return exc.status in (401,403) and exc.category!='rate-limit' or exc.category=='rate-limit' and not exc.retryable
def verify_object_data(kind,obj,data):
    # Verify returned representation as well as the content-derived object SHA.
    # GitHub may wrap base64 lines and normalize date/message presentation.
    try:
        if kind=='blobs':
            if obj.get('encoding')!='base64' or base64.b64decode(obj['content'].replace('\r','').replace('\n',''),validate=True)!=base64.b64decode(data['content'],validate=True):
                raise ValueError
        elif kind=='trees':
            keys=('path','mode','type','sha')
            if obj.get('truncated') is True or sorted(tuple(e[k] for k in keys) for e in obj['tree'])!=sorted(tuple(e[k] for k in keys) for e in data['tree']):
                raise ValueError
        elif kind=='commits':
            if obj['tree']['sha']!=data['tree'] or obj['parents']!=[] or obj['message'].rstrip('\n')!=data['message'].rstrip('\n'):
                raise ValueError
            for label in ('author','committer'):
                actual=obj[label];expected=data[label]
                if any(actual[k]!=expected[k] for k in ('name','email')) or datetime.fromisoformat(actual['date'].replace('Z','+00:00'))!=datetime.fromisoformat(expected['date'].replace('Z','+00:00')):
                    raise ValueError
        else:raise ValueError
    except (ValueError,KeyError,TypeError,AttributeError) as exc:
        raise ValueError('checkpoint object content mismatch') from None
def read_object(kind,sha,data):
    obj=gh('git/'+kind+'/'+sha,return_missing=True,timeout=object_timeout())
    if obj is not None:
        if not isinstance(obj,dict) or obj.get('sha')!=sha:
            raise ValueError('checkpoint object identity mismatch')
        verify_object_data(kind,obj,data)
    return obj
def write_object(kind,sha,data):
    if not HEX_SHA.fullmatch(sha):raise ValueError('invalid checkpoint object SHA')
    print(json.dumps({'checkpoint_stage':'planned-'+kind,'sha':sha}),flush=True)
    last=None
    for delay in RETRY_DELAYS:
        pause(delay)
        try:
            if read_object(kind,sha,data) is not None:return sha
        except CheckpointAPIError as exc:
            safe_failure('read-'+kind,exc);last=exc
            if not exc.retryable:raise
            wait_retry(exc)
            continue
        try:
            result=gh('git/'+kind,'POST',data,timeout=object_timeout())
            if not isinstance(result,dict) or result.get('sha')!=sha:raise ValueError('checkpoint object identity mismatch')
            return sha
        except CheckpointAPIError as exc:
            safe_failure('create-'+kind,exc);last=exc
            if no_readback(exc):raise
            wait_retry(exc)
            # Lost response may already have materialized the content-addressed
            # object. GET the exact expected hash; only transient failures allow
            # the same deterministic POST, never a new object identity.
            try:
                if read_object(kind,sha,data) is not None:return sha
            except CheckpointAPIError as read_error:
                safe_failure('read-'+kind,read_error)
                if not read_error.retryable:raise
                wait_retry(read_error)
            if not exc.retryable:raise
    if last is not None:raise last
    raise CheckpointAPIError()
def blob(path):
    b=path.read_bytes()
    return write_object('blobs',object_id('blob',b),{'encoding':'base64','content':base64.b64encode(b).decode()})
def tree_object(entries):
    if len(entries)!=2 or {e.get('path') for e in entries}!={'meter.json','result.json'}:
        raise ValueError('invalid checkpoint tree')
    raw=b''
    for e in sorted(entries,key=lambda item:item['path']):
        if e.get('mode')!='100644' or e.get('type')!='blob' or not HEX_SHA.fullmatch(e.get('sha','')):
            raise ValueError('invalid checkpoint tree entry')
        raw+=b'100644 '+e['path'].encode()+b'\0'+bytes.fromhex(e['sha'])
    return write_object('trees',object_id('tree',raw),{'tree':entries})
def commit_object(h,n,tree,now=None):
    if not HEX_SHA.fullmatch(tree):raise ValueError('invalid tree SHA')
    date=(now or datetime.now(timezone.utc)).astimezone(timezone.utc).replace(microsecond=0)
    timestamp=int(date.timestamp());iso=date.isoformat().replace('+00:00','Z')
    person={'name':BOT_NAME,'email':BOT_EMAIL,'date':iso}
    message=f'record {h} benchmark PR {n}\n'
    who=f'{BOT_NAME} <{BOT_EMAIL}> {timestamp} +0000'
    body=f'tree {tree}\nauthor {who}\ncommitter {who}\n\n{message}'.encode()
    sha=object_id('commit',body)
    print(json.dumps({'checkpoint_stage':'commit-plan','tree':tree,'commit':sha,'date':iso}),flush=True)
    return write_object('commits',sha,{'message':message,'tree':tree,'parents':[],'author':person,'committer':person})
def valid_result(h,row,res,meter):
    allowed = {'requests','input_tokens_or_conservative_bound','output_tokens_or_conservative_bound','last_usage_known','status','requested_model','requested_efforts','response_model_observed','forwarded_tool_counts','upstream_stopped','attestation_version','attestation_status','count_token_requests','inference_attestations','case_identity','strict_routing'}
    if set(meter)-{'diff_identity'} != allowed: raise ValueError('unexpected public meter fields')
    if 'diff_identity' in meter:
        from case_identity import validate_diff_identity
        validate_diff_identity(row,meter['diff_identity'])
    elif 'merge_base' in row and (h=='copilot-cli' or row['merge_base']!=row['base']):
        raise ValueError('missing canonical diff proof')
    if set(res) - {'tool','head','base','model','review_text','cli_version','status','response_facing_model','requested_effort','cli_effort','effort_evidence','usage','native_review'}: raise ValueError('unexpected public result fields')
    expected = {'harness':h,'case':row['case'],'head':row['head'],'base':row['base']}
    if not isinstance(meter['case_identity'],dict) or type(meter['case_identity'].get('case')) is not int or meter['case_identity'] != expected or meter['strict_routing'] is not True: raise ValueError('unmatched meter identity')
    for key in ('input_tokens_or_conservative_bound','output_tokens_or_conservative_bound'):
        if type(meter[key]) is not int or meter[key]<0: raise ValueError('invalid usage bound')
    if type(meter['last_usage_known']) is not bool or not isinstance(meter['forwarded_tool_counts'],list) or any(type(v) is not int or v<0 for v in meter['forwarded_tool_counts']): raise ValueError('invalid meter metadata')
    if res.get('tool')!=h or res.get('head')!=row['head'] or res.get('base')!=row['base'] or res.get('model')!='deepseek-flash':raise ValueError('unmatched output identity')
    if not isinstance(res.get('review_text'),str) or not res['review_text'].strip() or len(res['review_text'].encode())>256*1024:raise ValueError('missing or oversized actual review')
    if type(meter.get('requests')) is not int or not 0<meter['requests']<=128 or meter.get('requested_model')!='deepseek-flash':raise ValueError('missing trusted proxy receipt')
    if not meter.get('requested_efforts') or set(meter['requested_efforts'])-{'max','ultra'}:raise ValueError('unverified request effort')
    if meter.get('response_model_observed')!=['deepseek-flash']:raise ValueError('unverified response-facing model')
    if meter.get('status')!=200 or meter.get('upstream_stopped') is not False:raise ValueError('reviewer request failed or stopped')
    if h=='copilot-cli':
        nr=res.get('native_review')
        if (res.get('cli_version')!='1.0.129' or res.get('cli_effort')!='max' or res.get('requested_effort')!='ultra'
            or not isinstance(nr,dict) or set(nr)!={'agent','completed','byok_requests'}
            or nr.get('agent')!='code-review' or nr.get('completed') is not True
            or type(nr.get('byok_requests')) is not int or nr['byok_requests']!=meter['requests']
            or nr['byok_requests']<2 or meter['forwarded_tool_counts']!=[4,5]):
            raise ValueError('unverified native Copilot review')
    elif 'native_review' in res:raise ValueError('unexpected native review evidence')
    # Versioned capture is required for new checkpoints. A legacy checkpoint
    # remains historical; do not retroactively claim it has wallet evidence.
    if meter.get('attestation_version')!=1 or meter.get('attestation_status')!='awaiting-wallet-verification':raise ValueError('missing trace digest receipt')
    count=meter.get('count_token_requests');records=meter.get('inference_attestations')
    if type(count) is not int or not 0<=count<meter['requests'] or not isinstance(records,list) or len(records)!=meter['requests']-count:raise ValueError('incomplete inference attestations')
    seen={'trace_sha256':set(),'charge_sha256':set()};previous=0
    for record in records:
        if not isinstance(record,dict) or set(record)!={'request','route','status','response_model_observed','trace_sha256','charge_sha256'}:raise ValueError('invalid attestation record')
        ordinal=record['request']
        if type(ordinal) is not int or not previous<ordinal<=meter['requests'] or record['route'] != ('/v1/messages' if h=='claude-code' else '/v1/responses') or record['status']!=200 or record['response_model_observed']!=['deepseek-flash']:raise ValueError('unverified inference attestation')
        previous=ordinal
        if not (record['trace_sha256'] or record['charge_sha256']):raise ValueError('missing inference identifier digest')
        for field,values in seen.items():
            value=record[field]
            if value is not None and (not isinstance(value,str) or not re.fullmatch(r'[0-9a-f]{64}',value) or value in values):raise ValueError('invalid or duplicate identifier digest')
            if value is not None:values.add(value)
    # Digest collection alone is NOT proof of actual serving model. The
    # operator must reconcile every inference against owned settled ledger
    # metadata before ranking this checkpoint as a same-model result.
def read_ref(ref,commit):
    record=gh('git/ref/'+ref,return_missing=True,timeout=object_timeout())
    if record is None:return False
    if not isinstance(record,dict) or record.get('ref')!='refs/'+ref or record.get('object',{}).get('sha')!=commit or record.get('object',{}).get('type')!='commit':raise ValueError('checkpoint ref conflicts with expected commit')
    return True
def verify_published_ref(ref,commit):
    for delay in (0,0.5,1,2,4,8):
        pause(delay)
        try:
            if read_ref(ref,commit):return
        except CheckpointAPIError as exc:
            safe_failure('read-ref',exc)
            if not exc.retryable:raise
            wait_retry(exc)
    raise CheckpointAPIError()
def publish_ref(ref,commit):
    print(json.dumps({'checkpoint_stage':'ref-plan','ref':ref,'commit':commit}),flush=True)
    last=None
    for delay in RETRY_DELAYS:
        pause(delay)
        try:
            if read_ref(ref,commit):return
        except CheckpointAPIError as exc:
            safe_failure('read-ref',exc);last=exc
            if not exc.retryable:raise
            wait_retry(exc)
            continue
        try:
            created=gh('git/refs','POST',{'ref':'refs/'+ref,'sha':commit},timeout=object_timeout())
            if created.get('ref')!='refs/'+ref or created.get('object',{}).get('sha')!=commit:
                raise ValueError('checkpoint creation receipt mismatch')
            verify_published_ref(ref,commit)
            return
        except CheckpointAPIError as exc:
            safe_failure('create-ref',exc);last=exc
            if no_readback(exc):raise
            wait_retry(exc)
            # Ref creation cannot overwrite. Reconcile the exact commit first;
            # a different commit is never overwritten, and policy errors are not retried.
            try:
                if read_ref(ref,commit):return
            except CheckpointAPIError as read_error:
                safe_failure('read-ref',read_error)
                if not read_error.retryable:raise
                wait_retry(read_error)
            if not exc.retryable:raise
    if last is not None:raise last
    raise CheckpointAPIError()
def read_existing_ref(ref):
    last=None
    for delay in RETRY_DELAYS:
        pause(delay)
        try:
            obj=gh('git/ref/'+ref,return_missing=True,timeout=object_timeout())
            if obj is not None and (not isinstance(obj,dict) or obj.get('ref')!='refs/'+ref):
                raise ValueError('invalid existing checkpoint ref')
            return obj
        except CheckpointAPIError as exc:
            safe_failure('read-existing-ref',exc);last=exc
            if not exc.retryable:raise
            wait_retry(exc)
    raise last or CheckpointAPIError()
def public_result(h,res):
    sanitized={k:res[k] for k in ('tool','head','base','model','review_text')}
    if h=='copilot-cli':
        for k in ('native_review','cli_version','cli_effort','requested_effort'):sanitized[k]=res[k]
    return sanitized
def main():
    op,h,n=sys.argv[1:4];row,ref=scope(h,n)
    global publication_deadline
    if op=='save':publication_deadline=time.monotonic()+PUBLICATION_SECONDS
    existing=read_existing_ref(ref)
    if op=='check':
        if existing:raise SystemExit('existing case checkpoint; no repeat')
        print('no existing case checkpoint');return
    if op!='save':raise ValueError('invalid operation')
    if existing:raise SystemExit('existing checkpoint; refusing overwrite')
    result=pathlib.Path(sys.argv[4]);meter_file=pathlib.Path(sys.argv[5])
    assert result.is_file() and meter_file.is_file()
    res=json.loads(result.read_text());meter=json.loads(meter_file.read_text());valid_result(h,row,res,meter)
    # This directory is generated by trusted preparation and mounted read-only
    # in both reviewer and proxy. Verify the actual diff before publishing.
    from case_identity import verify_prepared_diff
    proof=verify_prepared_diff(row,pathlib.Path(sys.argv[6]))
    if meter.get('diff_identity')!=proof:raise ValueError('meter does not bind prepared patch')
    # Publish the validated minimal result, not arbitrary CLI metadata.
    import tempfile
    sanitized=public_result(h,res)
    with tempfile.TemporaryDirectory() as tmp:
        entries=[]
        for name,value in [('result.json',sanitized),('meter.json',meter)]:
            public=pathlib.Path(tmp)/name
            public.write_text(json.dumps(value,ensure_ascii=False)+'\n')
            entries.append({'path':name,'mode':'100644','type':'blob','sha':blob(public)})
    tree=tree_object(entries)
    commit=commit_object(h,n,tree)
    publish_ref(ref,commit)
    print(json.dumps({'pr':int(n),'harness':h,'checkpoint':commit,'result_blob':entries[0]['sha'],'meter_blob':entries[1]['sha']}))
if __name__=='__main__':main()
