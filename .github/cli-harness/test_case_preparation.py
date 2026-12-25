#!/usr/bin/env python3
"""Synthetic Git divergence, immutable comparison and proof-binding tests."""
import copy,hashlib,json,pathlib,subprocess,tempfile,unittest
from unittest.mock import patch
import prepare_case
from case_identity import METHOD,case_row,patch_bytes,verify_prepared_diff,validate_diff_identity
from store_cli_result import scope,valid_result
AFFECTED={21,24,29,34,35,40,42,44,45}

def git(repo,*args):
    return subprocess.check_output(['git','-C',str(repo),'-c','user.name=Synthetic','-c','user.email=fixture@example.invalid','-c','core.hooksPath=/dev/null',*args],stderr=subprocess.DEVNULL)
def commit(repo,message):
    git(repo,'add','.');git(repo,'commit','-qm',message);return git(repo,'rev-parse','HEAD').decode().strip()
def fixture(root):
    repo=root/'upstream';repo.mkdir();git(repo,'init','-q')
    (repo/'source.py').write_text('original\n')
    common=commit(repo,'base')
    git(repo,'checkout','-qb','case-001-head')
    (repo/'source.py').write_text('corrected\n')
    head=commit(repo,'narrow change')
    git(repo,'checkout','-qb','case-001-base',common)
    (repo/'unrelated.txt').write_text('unrelated newer main\n')
    base=commit(repo,'advance base')
    git(repo,'branch','case-002-base',common);git(repo,'branch','case-002-head',head)
    return repo,common,base,head
def row(case,common,base,head,behind):
    return {'case':case,'title':'synthetic','body':'','base':base,'head':head,'merge_base':common,'behind':behind,'files':1,'additions':1,'deletions':1,'source_pr':'https://github.com/example/repo/pull/1'}
class Policy(unittest.TestCase):
    def test_all_50_and_namespace(self):
        for n in range(1,51):
            r=case_row(str(n))
            for h in ('raw-codex','claude-code','copilot-cli'):
                scoped,ref=scope(h,str(n))
                self.assertEqual(scoped['base'],r['base'])
                self.assertEqual(scoped['head'],r['head'])
                self.assertEqual(scoped['merge_base'],r['merge_base'])
                self.assertEqual(scoped['case'],n)
                expected='cli-reviews-strict-corrected' if n in AFFECTED else 'cli-reviews-strict'
                self.assertEqual(ref,f'heads/{expected}/{h}/pr-{n:03d}')
            self.assertEqual(r['behind']>0,n in AFFECTED)
        exact=case_row('40')
        self.assertEqual((exact['files'],exact['additions'],exact['deletions']),(3,128,10))
        self.assertEqual(exact['merge_base'],'74618671bff8114fcec8fe77c6260c9a2bc2864a')
    def test_actual_diverged_fetch_and_ancestor_control(self):
        with tempfile.TemporaryDirectory() as d:
            root=pathlib.Path(d);repo,common,base,head=fixture(root)
            canonical=git(repo,'diff','--no-ext-diff','--no-textconv','--full-index',common,head,'--')
            self.assertEqual(git(repo,'-c','core.abbrev=7','diff','--full-index',common,head,'--'),git(repo,'-c','core.abbrev=12','diff','--full-index',common,head,'--'))
            historical=git(repo,'diff','--no-ext-diff','--no-textconv',common,head,'--')
            wrong=git(repo,'diff','--no-ext-diff','--no-textconv',base,head,'--')
            self.assertNotEqual(wrong,canonical);self.assertIn(b'unrelated.txt',wrong);self.assertNotIn(b'unrelated.txt',canonical)
            r=row('case-001',common,base,head,1)
            with patch.object(prepare_case,'case_row',return_value=r):
                proof=prepare_case.prepare('1',root/'diverged',repo.as_uri())
            meta=root/'diverged'/'case-meta';self.assertEqual((meta/'diff.patch').read_bytes(),canonical)
            self.assertEqual(proof,{'method':METHOD,'base':base,'head':head,'diff_base':common,'patch_sha256':hashlib.sha256(canonical).hexdigest()})
            self.assertEqual(verify_prepared_diff(r,meta),proof)
            self.assertEqual(git(root/'diverged'/'case','rev-parse','HEAD').decode().strip(),head)
            self.assertEqual(json.loads((meta/'metadata.json').read_text())['base'],base)
            (meta/'diff.patch').write_bytes(canonical+b'\n')
            with self.assertRaises(ValueError):verify_prepared_diff(r,meta)
            anc=row('case-002',common,common,head,0)
            with patch.object(prepare_case,'case_row',return_value=anc):
                proof2=prepare_case.prepare('2',root/'ancestor',repo.as_uri())
            self.assertEqual((root/'ancestor'/'case-meta'/'diff.patch').read_bytes(),historical)
            self.assertEqual(proof2['patch_sha256'],hashlib.sha256(historical).hexdigest())
            self.assertNotEqual(proof2['patch_sha256'],proof['patch_sha256'])
            bad={**r,'additions':2}
            with patch.object(prepare_case,'case_row',return_value=bad):
                with self.assertRaisesRegex(SystemExit,'counts mismatch'):prepare_case.prepare('1',root/'bad',repo.as_uri())
            self.assertFalse((root/'bad'/'case-meta'/'diff_identity.json').exists())
    def test_proof_scope_and_readable_bounds(self):
        r=case_row('40')
        p={'method':METHOD,'base':r['base'],'head':r['head'],'diff_base':r['merge_base'],'patch_sha256':'a'*64}
        self.assertEqual(validate_diff_identity(r,p),p)
        for bad in ({**p,'diff_base':r['base']},{**p,'patch_sha256':'x'},{**p,'method':'tip-to-tip'},{**p,'head':'a'*40}):
            with self.assertRaises(ValueError):validate_diff_identity(r,bad)
        with tempfile.TemporaryDirectory() as d:
            path=pathlib.Path(d)/'diff'
            for raw in (b'a'*(2*1024*1024+1),b'\0',b'\xff',b'a'*160000):
                path.write_bytes(raw)
                with self.assertRaises(ValueError):patch_bytes(path)
    def test_pub_receipt_corrected_and_new_copilot_require_proof(self):
        for n in (1,40):
            for h in ('raw-codex','copilot-cli'):
                r,_=scope(h,str(n));proof={'method':METHOD,'base':r['base'],'head':r['head'],'diff_base':r['merge_base'],'patch_sha256':'a'*64}
                count=2 if h=='copilot-cli' else 1
                meter={'requests':count,'input_tokens_or_conservative_bound':1,'output_tokens_or_conservative_bound':1,'last_usage_known':True,'status':200,'requested_model':'deepseek-flash','requested_efforts':['max'],'response_model_observed':['deepseek-flash'],'forwarded_tool_counts':[4,5] if h=='copilot-cli' else [4],'upstream_stopped':False,'attestation_version':1,'attestation_status':'awaiting-wallet-verification','count_token_requests':0,'inference_attestations':[{'request':i,'route':'/v1/responses','status':200,'response_model_observed':['deepseek-flash'],'trace_sha256':hashlib.sha256(str(i).encode()).hexdigest(),'charge_sha256':None} for i in range(1,count+1)],'case_identity':{'harness':h,'case':n,'base':r['base'],'head':r['head']},'strict_routing':True,'diff_identity':proof}
                result={'tool':h,'base':r['base'],'head':r['head'],'model':'deepseek-flash','review_text':'synthetic review'}
                if h=='copilot-cli':result.update(cli_version='1.0.129',cli_effort='max',requested_effort='ultra',native_review={'agent':'code-review','completed':True,'byok_requests':2})
                valid_result(h,r,result,meter)
                legacy={k:v for k,v in meter.items() if k!='diff_identity'}
                if n==1 and h=='raw-codex':valid_result(h,r,result,legacy)
                else:
                    with self.assertRaisesRegex(ValueError,'missing canonical diff proof'):valid_result(h,r,result,legacy)
                bad=copy.deepcopy(meter);bad['diff_identity']['diff_base']='f'*40
                with self.assertRaises(ValueError):valid_result(h,r,result,bad)
if __name__=='__main__':unittest.main()
