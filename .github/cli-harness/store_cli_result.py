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
    if h not in ('raw-codex','claude-code') or not re.fullmatch(r'(?:[1-9]|[1-4][0-9]|50)',n):raise ValueError('invalid scope')
    case=json.loads((HERE/'cli-cases.json').read_text())[n]
    return case, f'heads/cli-reviews/{h}/pr-{int(n):03d}'
def blob(path):
    b=path.read_bytes();sha=hashlib.sha1(('blob '+str(len(b))+'\0').encode()+b).hexdigest()
    made=gh('git/blobs','POST',{'encoding':'base64','content':base64.b64encode(b).decode()})
    if made['sha']!=sha:raise ValueError('blob identity mismatch')
    return sha
def valid_result(h,row,res,meter):
    if res.get('tool')!=h or res.get('head')!=row['head'] or res.get('base')!=row['base'] or res.get('model')!='deepseek-flash':raise ValueError('unmatched output identity')
    if not isinstance(res.get('review_text'),str) or not res['review_text'].strip() or len(res['review_text'].encode())>256*1024:raise ValueError('missing or oversized actual review')
    if type(meter.get('requests')) is not int or not 0<meter['requests']<=128 or meter.get('requested_model')!='deepseek-flash':raise ValueError('missing trusted proxy receipt')
    if not meter.get('requested_efforts') or set(meter['requested_efforts'])-{'max','ultra'}:raise ValueError('unverified request effort')
    if meter.get('response_model_observed')!=['deepseek-flash']:raise ValueError('unverified response-facing model')
    if meter.get('status')!=200:raise ValueError('last reviewer request failed')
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
    entries=[{'path':name,'mode':'100644','type':'blob','sha':blob(p)} for name,p in [('result.json',result),('meter.json',meter_file)]]
    tree=gh('git/trees','POST',{'tree':entries})['sha']
    commit=gh('git/commits','POST',{'message':f'record {h} benchmark PR {n}','tree':tree,'parents':[],'author':{'name':'github-actions[bot]','email':'41898282+github-actions[bot]@users.noreply.github.com'}})['sha']
    if gh('git/ref/'+ref,return_missing=True):raise ValueError('checkpoint changed before publication')
    created=gh('git/refs','POST',{'ref':'refs/'+ref,'sha':commit})
    if created['ref']!='refs/'+ref or created['object']['sha']!=commit:raise ValueError('checkpoint creation receipt mismatch')
    verify_published_ref(ref,commit)
    print(json.dumps({'pr':int(n),'harness':h,'checkpoint':commit,'result_blob':entries[0]['sha'],'meter_blob':entries[1]['sha']}))
if __name__=='__main__':main()
