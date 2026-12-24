#!/usr/bin/env python3
"""Content-addressed checkpoint publication unit tests; no network or credentials."""
import base64,contextlib,copy,hashlib,io,json,pathlib,subprocess,tempfile,unittest
from datetime import datetime,timezone
from unittest.mock import patch
import store_cli_result as s

def git_hash(kind,data):
    return subprocess.check_output(['git','hash-object','-t',kind,'--stdin'],input=data).decode().strip()

class API:
    def __init__(self):
        self.objects={};self.ref={};self.calls=[];self.fail={}
    def inject(self,path,method,mode):
        self.fail.setdefault((path,method),[]).append(mode)
    def __call__(self,path,method='GET',data=None,return_missing=False,timeout=60):
        self.calls.append((path,method,copy.deepcopy(data)))
        modes=self.fail.get((path,method),[])
        mode=modes.pop(0) if modes else None
        if mode=='denied':raise s.CheckpointAPIError(False,403,'http')
        if mode=='transient':raise s.CheckpointAPIError(True,503,'http')
        if path.startswith('git/ref/') and method=='GET':
            value=self.ref.get(path[8:]);return copy.deepcopy(value)
        if path=='git/refs' and method=='POST':
            ref=data['ref'];key=ref[5:]
            if key in self.ref:raise s.CheckpointAPIError(False,422,'http')
            result={'ref':ref,'object':{'sha':data['sha'],'type':'commit'}}
            self.ref[key]=result
        elif method=='GET':
            result=self.objects.get(path)
            return copy.deepcopy(result)
        elif path=='git/blobs':
            raw=base64.b64decode(data['content']);kind='blob';sha=git_hash(kind,raw)
            result={'sha':sha};self.objects['git/blobs/'+sha]={**result,'encoding':'base64','content':data['content']}
        elif path=='git/trees':
            raw=b''.join(b'100644 '+e['path'].encode()+b'\0'+bytes.fromhex(e['sha']) for e in sorted(data['tree'],key=lambda e:e['path']))
            sha=git_hash('tree',raw);result={'sha':sha};self.objects['git/trees/'+sha]={**result,'tree':data['tree'],'truncated':False}
        elif path=='git/commits':
            def person(w):
                d=datetime.fromisoformat(w['date'].replace('Z','+00:00'))
                return f"{w['name']} <{w['email']}> {int(d.timestamp())} +0000"
            raw=f"tree {data['tree']}\nauthor {person(data['author'])}\ncommitter {person(data['committer'])}\n\n{data['message']}".encode()
            sha=git_hash('commit',raw);result={'sha':sha};self.objects['git/commits/'+sha]={**result,'tree':{'sha':data['tree']},'parents':[],'message':data['message'],'author':data['author'],'committer':data['committer']}
        else:raise AssertionError(path)
        if mode=='lost':raise s.CheckpointAPIError(True,502,'http')
        if mode=='denied_after':raise s.CheckpointAPIError(False,403,'http')
        if mode=='mismatch':return {'sha':'0'*40}
        return copy.deepcopy(result)

class Test(unittest.TestCase):
    def setUp(self):
        self.api=API();self.output=io.StringIO()
        self.patches=[patch.object(s,'gh',self.api),patch.object(s.time,'sleep'),contextlib.redirect_stdout(self.output)]
        for p in self.patches:p.__enter__()
    def tearDown(self):
        for p in reversed(self.patches):p.__exit__(None,None,None)
    def posts(self,path):
        return [d for p,m,d in self.api.calls if p==path and m=='POST']
    def fixture(self):
        with tempfile.TemporaryDirectory() as d:
            p=pathlib.Path(d)
            for n,b in [('result.json',b'{"review_text":"synthetic"}\n'),('meter.json',b'{"requests":4}\n')]:
                (p/n).write_bytes(b)
            entries=[{'path':n,'mode':'100644','type':'blob','sha':s.blob(p/n)} for n in ('result.json','meter.json')]
        tree=s.tree_object(entries)
        return entries,tree
    def test_objects_and_exact_ref(self):
        entries,tree=self.fixture()
        now=datetime(2026,12,24,22,17,21,tzinfo=timezone.utc)
        commit=s.commit_object('raw-codex','6',tree,now)
        ref='heads/cli-reviews-strict/raw-codex/pr-006'
        s.publish_ref(ref,commit)
        self.assertEqual(self.api.ref[ref]['object']['sha'],commit)
        self.assertEqual(s.commit_object('raw-codex','6',tree,now),commit)
        self.assertEqual(len(self.posts('git/commits')),1)
        s.publish_ref(ref,commit);self.assertEqual(len(self.posts('git/refs')),1)
        log=self.output.getvalue();self.assertNotIn('synthetic',log);self.assertIn(commit,log);self.assertIn(tree,log)
    def test_lost_blob_tree_and_commit_responses(self):
        self.api.inject('git/blobs','POST','lost')
        self.api.inject('git/trees','POST','lost')
        self.api.inject('git/commits','POST','lost')
        _,tree=self.fixture();commit=s.commit_object('raw-codex','6',tree)
        self.assertEqual(len(self.posts('git/blobs')),2)
        self.assertEqual(len(self.posts('git/trees')),1)
        self.assertEqual(len(self.posts('git/commits')),1)
        self.assertIn('git/commits/'+commit,self.api.objects)
    def test_commit_503_retries_same_payload(self):
        _,tree=self.fixture();self.api.inject('git/commits','POST','transient')
        commit=s.commit_object('raw-codex','6',tree)
        calls=self.posts('git/commits');self.assertEqual(len(calls),2);self.assertEqual(calls[0],calls[1])
        self.assertEqual(calls[0]['author'],calls[0]['committer'])
        self.assertIn('git/commits/'+commit,self.api.objects)
    def test_lost_ref_response(self):
        _,tree=self.fixture();commit=s.commit_object('raw-codex','6',tree)
        ref='heads/cli-reviews-strict/raw-codex/pr-006'
        self.api.inject('git/refs','POST','lost');s.publish_ref(ref,commit)
        self.assertEqual(len(self.posts('git/refs')),1);self.assertEqual(self.api.ref[ref]['object']['sha'],commit)
    def test_ref_503_retries_exact_target(self):
        _,tree=self.fixture();commit=s.commit_object('raw-codex','6',tree)
        ref='heads/cli-reviews-strict/raw-codex/pr-006'
        self.api.inject('git/refs','POST','transient');s.publish_ref(ref,commit)
        calls=self.posts('git/refs');self.assertEqual(len(calls),2);self.assertEqual(calls[0],calls[1])
    def test_conflicting_ref_never_overwritten(self):
        ref='heads/cli-reviews-strict/raw-codex/pr-006'
        self.api.ref[ref]={'ref':'refs/'+ref,'object':{'sha':'a'*40,'type':'commit'}}
        with self.assertRaises(ValueError):s.publish_ref(ref,'b'*40)
        self.assertEqual(self.posts('git/refs'),[])
    def test_permission_denial_never_retried(self):
        _,tree=self.fixture();self.api.inject('git/commits','POST','denied')
        with self.assertRaises(s.CheckpointAPIError):s.commit_object('raw-codex','6',tree)
        self.assertEqual(len(self.posts('git/commits')),1)
        self.assertIn('"status": 403',self.output.getvalue())
        self.api.inject('git/refs','POST','denied')
        with self.assertRaises(s.CheckpointAPIError):s.publish_ref('heads/cli-reviews-strict/raw-codex/pr-006','b'*40)
        self.assertEqual(len(self.posts('git/refs')),1)
    def test_denied_commit_never_retried_even_if_object_exists(self):
        _,tree=self.fixture();self.api.inject('git/commits','POST','denied_after')
        with self.assertRaises(s.CheckpointAPIError):s.commit_object('raw-codex','6',tree)
        self.assertEqual(len(self.posts('git/commits')),1)
    def test_recovery_readback_content_mismatch_stops(self):
        _,tree=self.fixture();now=datetime(2026,12,24,22,17,21,tzinfo=timezone.utc)
        commit=s.commit_object('raw-codex','6',tree,now)
        self.api.objects['git/commits/'+commit]['tree']['sha']='0'*40
        with self.assertRaises(ValueError):s.commit_object('raw-codex','6',tree,now)
        self.assertEqual(len(self.posts('git/commits')),1)
    def test_mismatch_returned_hash_stops(self):
        _,tree=self.fixture();self.api.inject('git/commits','POST','mismatch')
        with self.assertRaises(ValueError):s.commit_object('raw-codex','6',tree)
        self.assertEqual(len(self.posts('git/commits')),1);self.assertEqual(len(self.posts('git/refs')),0)
    def test_bounded_exhaustion_logs_recoverable_sha(self):
        _,tree=self.fixture()
        for _ in s.RETRY_DELAYS:self.api.inject('git/commits','POST','transient')
        with self.assertRaises(s.CheckpointAPIError):s.commit_object('raw-codex','6',tree)
        self.assertEqual(len(self.posts('git/commits')),len(s.RETRY_DELAYS))
        plans=[json.loads(l) for l in self.output.getvalue().splitlines() if '"commit-plan"' in l]
        self.assertEqual(len(plans),1);self.assertEqual(plans[0]['tree'],tree)
        self.assertRegex(plans[0]['commit'],r'^[a-f0-9]{40}$')
        self.assertEqual(len(self.posts('git/refs')),0)
    def test_initial_ref_read_transient_can_recover_without_write(self):
        ref='heads/cli-reviews-strict/raw-codex/pr-006'
        self.api.inject('git/ref/'+ref,'GET','transient')
        self.assertIsNone(s.read_existing_ref(ref))
        self.assertEqual(self.posts('git/refs'),[])
    def test_queued_transient_read_does_not_write_until_readback(self):
        _,tree=self.fixture();now=datetime(2026,12,24,22,17,21,tzinfo=timezone.utc)
        commit=s.commit_object('raw-codex','6',tree,now)
        self.api.inject('git/commits/'+commit,'GET','transient')
        self.assertEqual(s.commit_object('raw-codex','6',tree,now),commit)
        self.assertEqual(len(self.posts('git/commits')),1)
class StatusTests(unittest.TestCase):
    def invoke(self,code,headers='',body='{}',method='POST',stderr=None):
        out=f'HTTP/2.0 {code} Status\n{headers}\n\n{body}'
        err=stderr if stderr is not None else (f'gh: redacted (HTTP {code})' if code>=400 else '')
        with patch.object(s.subprocess,'run',return_value=subprocess.CompletedProcess([],int(code>=400),out,err)):
            return s.gh('git/commits',method,return_missing=(method=='GET'))
    def failure(self,code,headers='',stderr=None):
        with self.assertRaises(s.CheckpointAPIError) as error:self.invoke(code,headers,stderr=stderr)
        return error.exception
    def test_header_aware_rate_limits(self):
        err=self.failure(403,'X-RateLimit-Remaining: 5');self.assertEqual((err.category,err.retryable),('http',False))
        err=self.failure(403,'Retry-After: 5');self.assertEqual((err.category,err.retryable,err.retry_after),('rate-limit',True,5))
        err=self.failure(429,'Retry-After: 999');self.assertEqual((err.category,err.retryable),('rate-limit',False))
        err=self.failure(429);self.assertEqual((err.category,err.retryable,err.retry_after),('rate-limit',True,60))
        with patch.object(s.time,'time',return_value=1000):
            err=self.failure(403,'X-RateLimit-Remaining: 0\nX-RateLimit-Reset: 1020')
            self.assertEqual((err.category,err.retry_after),('rate-limit',20))
        err=self.failure(403,'Retry-After: 2\nRetry-After: 3')
        self.assertEqual((err.category,err.retryable),('rate-limit',False))
    def test_success_json_and_mismatched_status(self):
        self.assertEqual(self.invoke(201,'Content-Type: application/json','{"sha":"x"}'),{'sha':'x'})
        self.assertIsNone(self.invoke(404,method='GET'))
        err=self.failure(403,stderr='gh: denied (HTTP 500)')
        self.assertFalse(err.retryable)
    def test_deadline_refuses_additional_wait(self):
        with patch.object(s,'publication_deadline',100),patch.object(s.time,'monotonic',return_value=95):
            with self.assertRaises(s.CheckpointAPIError):s.pause(5)
            self.assertEqual(s.object_timeout(),5)
if __name__=='__main__':unittest.main()
