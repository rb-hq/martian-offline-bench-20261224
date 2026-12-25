#!/usr/bin/env python3
"""Prepare only the verified immutable base/head and original PR merge-base; never execute repository code."""
import hashlib,json,os,pathlib,re,subprocess,sys
from case_identity import METHOD,case_row,patch_bytes
REPO='https://github.com/rb-hq/martian-offline-bench-20261224.git'

def diff_counts(raw):
    # -z makes renames and unusual paths unambiguous; binary counts are zero.
    entries=iter(raw.split(b'\0'));files=add=delete=0
    for record in entries:
        if not record:continue
        plus,minus,path=record.split(b'\t',2)
        if not path:
            if not next(entries,None) or not next(entries,None):raise ValueError('invalid rename numstat')
        files+=1
        if plus==minus==b'-':continue
        add+=int(plus);delete+=int(minus)
    return files,add,delete

def prepare(n,root,repo=REPO):
    row=case_row(n)
    case=row['case'];assert re.fullmatch(r'case-[0-9]{3}',case)
    root.mkdir(parents=True,exist_ok=False)
    work=root/'case';work.mkdir()
    meta=root/'case-meta';meta.mkdir()
    env={k:v for k,v in os.environ.items() if not k.startswith('GIT_') and k not in ('GH_TOKEN','GITHUB_TOKEN','CODEX_CONFIG','MODEL_CATALOG','ANTHROPIC_API_KEY','OPENAI_API_KEY')}
    env.update({'GIT_CONFIG_NOSYSTEM':'1','GIT_CONFIG_GLOBAL':'/dev/null','GIT_LFS_SKIP_SMUDGE':'1','GIT_TERMINAL_PROMPT':'0'})
    def git(*args,**kwargs):return subprocess.run(['git','-c','core.hooksPath=/dev/null','-c','submodule.recurse=false','-C',str(work),*args],env=env,check=True,**kwargs)
    git('init','-q')
    git('fetch','--quiet','--no-tags','--depth=1',repo,f'refs/heads/{case}-head:refs/case/head',f'refs/heads/{case}-base:refs/case/base')
    for k in ('head','base'):
        got=git('rev-parse',f'refs/case/{k}',capture_output=True,text=True).stdout.strip()
        if got!=row[k]:raise SystemExit('immutable ref mismatch')
    # The trusted manifest is independently verified from the exact public PR
    # comparisons. Shallow tips cannot compute merge-base locally; fetch only
    # the verified additional commit, not the unrelated full ancestry.
    diff_base=row['merge_base']
    if diff_base!=row['base']:
        git('fetch','--quiet','--no-tags','--depth=1',repo,f'{diff_base}:refs/case/merge-base')
        if git('rev-parse','refs/case/merge-base',capture_output=True,text=True).stdout.strip()!=diff_base:
            raise SystemExit('immutable merge-base mismatch')
    git('checkout','--quiet','--detach',row['head'])
    diff_args=('diff','--no-ext-diff','--no-textconv')
    if diff_base!=row['base']:
        # Git auto-abbreviation depends on the fetched object database size.
        # Only corrected cases use full index hashes; keep historical ancestor bytes.
        diff_args+=('--full-index',)
    with (meta/'diff.patch').open('wb') as f:
        git(*diff_args,diff_base,row['head'],'--',stdout=f)
    raw=patch_bytes(meta/'diff.patch')
    counts=diff_counts(git(*diff_args,'--numstat','-z',diff_base,row['head'],'--',capture_output=True).stdout)
    if counts!=(row['files'],row['additions'],row['deletions']):raise SystemExit('canonical PR diff counts mismatch')
    proof={'method':METHOD,'base':row['base'],'head':row['head'],'diff_base':diff_base,'patch_sha256':hashlib.sha256(raw).hexdigest()}
    (meta/'diff_identity.json').write_text(json.dumps(proof)+'\n')
    # Preserve the existing prompt bytes and original PR identity.
    (meta/'metadata.json').write_text(json.dumps({'pr':int(n),'case':case,'base':row['base'],'head':row['head'],'title':row['title'],'body':row['body']},ensure_ascii=False)+'\n')
    print(json.dumps({'pr':int(n),'case':case,'head':row['head'],'base':row['base'],'diff_base':diff_base,'diff_bytes':len(raw),'patch_sha256':proof['patch_sha256'],'files':counts[0],'additions':counts[1],'deletions':counts[2]}))
    return proof
def main():
    prepare(sys.argv[1],pathlib.Path(sys.argv[2]).resolve())
if __name__=='__main__':main()
