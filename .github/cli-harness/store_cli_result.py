#!/usr/bin/env python3
"""Publish public benchmark receipts only, to unique per-case Git refs."""
import hashlib,base64,json,pathlib,re,subprocess,sys,time
REPO='rb-hq/martian-offline-bench-20261224'
HERE=pathlib.Path(__file__).resolve().parent
class CheckpointAPIError(RuntimeError):
    def __init__(self,retryable=False):
        self.retryable=retryable
        super().__init__('GitHub benchmark checkpoint API failed')
def gh(path,method='GET',data=None,return_missing=False,timeout=60):
    cmd=['gh','api','-X',method,f'repos/{REPO}/{path}']
    if data is not None:cmd+=['--input','-']
    try:
        r=subprocess.run(cmd,input=json.dumps(data) if data is not None else None,text=True,capture_output=True,timeout=timeout)
    except subprocess.TimeoutExpired:
        raise CheckpointAPIError(retryable=(method=='GET')) from None
    if r.returncode:
        status=re.search(r'\(HTTP ([1-5][0-9]{2})\)\s*$',r.stderr)
        if return_missing and status and status[1]=='404':return None
        if status:
            code=int(status[1])
            retryable=code in (404,429) or 500<=code<600
        else:
            retryable=bool(re.search(r'connection (?:refused|reset|timed out)|i/o timeout|TLS handshake timeout|temporary failure in name resolution|no such host|unexpected EOF|context deadline exceeded',r.stderr,re.I))
        raise CheckpointAPIError(retryable=(method=='GET' and retryable))
    return json.loads(r.stdout)
def scope(h,n):
    if h not in ('raw-codex','claude-code','copilot-cli') or not re.fullmatch(r'(?:[1-9]|[1-4][0-9]|50)',n):raise ValueError('invalid scope')
    case=json.loads((HERE/'cli-cases.json').read_text())[n]
    return {**case, 'case':int(n)}, f'heads/cli-reviews-strict/{h}/pr-{int(n):03d}'
def blob(path):
    b=path.read_bytes();sha=hashlib.sha1(('blob '+str(len(b))+'\0').encode()+b).hexdigest()
    made=gh('git/blobs','POST',{'encoding':'base64','content':base64.b64encode(b).decode()})
    if made['sha']!=sha:raise ValueError('blob identity mismatch')
    return sha
def valid_result(h,row,res,meter):
    allowed = {'requests','input_tokens_or_conservative_bound','output_tokens_or_conservative_bound','last_usage_known','status','requested_model','requested_efforts','response_model_observed','forwarded_tool_counts','upstream_stopped','attestation_version','attestation_status','count_token_requests','inference_attestations','case_identity','strict_routing'}
    if set(meter) != allowed: raise ValueError('unexpected public meter fields')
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
def verify_published_ref(ref,commit):
    # The ref creation is non-idempotent. Only retry the exact GET readback.
    delays=(0,0.5,1,2,4,8)
    for delay in delays:
        if delay:time.sleep(delay)
        try:
            actual=gh('git/ref/'+ref,timeout=15)['object']['sha']
        except CheckpointAPIError as exc:
            if not exc.retryable:raise
            continue
        if actual!=commit:raise ValueError('checkpoint readback mismatch')
        return
    raise CheckpointAPIError()
def public_result(h,res):
    sanitized={k:res[k] for k in ('tool','head','base','model','review_text')}
    if h=='copilot-cli':
        for k in ('native_review','cli_version','cli_effort','requested_effort'):sanitized[k]=res[k]
    return sanitized
def main():
    op,h,n=sys.argv[1:4];row,ref=scope(h,n)
    existing=gh('git/ref/'+ref,return_missing=True)
    if op=='check':
        if existing:raise SystemExit('existing case checkpoint; no repeat')
        print('no existing case checkpoint');return
    if op!='save':raise ValueError('invalid operation')
    if existing:raise SystemExit('existing checkpoint; refusing overwrite')
    result=pathlib.Path(sys.argv[4]);meter_file=pathlib.Path(sys.argv[5])
    assert result.is_file() and meter_file.is_file()
    res=json.loads(result.read_text());meter=json.loads(meter_file.read_text());valid_result(h,row,res,meter)
    # Publish the validated minimal result, not arbitrary CLI metadata.
    import tempfile
    sanitized=public_result(h,res)
    with tempfile.TemporaryDirectory() as tmp:
        entries=[]
        for name,value in [('result.json',sanitized),('meter.json',meter)]:
            public=pathlib.Path(tmp)/name
            public.write_text(json.dumps(value,ensure_ascii=False)+'\n')
            entries.append({'path':name,'mode':'100644','type':'blob','sha':blob(public)})
    tree=gh('git/trees','POST',{'tree':entries})['sha']
    commit=gh('git/commits','POST',{'message':f'record {h} benchmark PR {n}','tree':tree,'parents':[],'author':{'name':'github-actions[bot]','email':'41898282+github-actions[bot]@users.noreply.github.com'}})['sha']
    if gh('git/ref/'+ref,return_missing=True):raise ValueError('checkpoint changed before publication')
    created=gh('git/refs','POST',{'ref':'refs/'+ref,'sha':commit})
    if created['ref']!='refs/'+ref or created['object']['sha']!=commit:raise ValueError('checkpoint creation receipt mismatch')
    verify_published_ref(ref,commit)
    print(json.dumps({'pr':int(n),'harness':h,'checkpoint':commit,'result_blob':entries[0]['sha'],'meter_blob':entries[1]['sha']}))
if __name__=='__main__':main()
