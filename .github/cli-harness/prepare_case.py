#!/usr/bin/env python3
"""Prepare only the immutable public base/head pair; no repository hooks or scripts."""
import json,os,pathlib,re,subprocess,sys
HERE=pathlib.Path(__file__).resolve().parent
REPO='https://github.com/rb-hq/martian-offline-bench-20261224.git'
def main():
    n=sys.argv[1];root=pathlib.Path(sys.argv[2]).resolve()
    if not re.fullmatch(r'(?:[1-9]|[1-4][0-9]|50)',n):raise SystemExit('invalid case number')
    row=json.loads((HERE/'cli-cases.json').read_text())[n]
    case=row['case'];assert re.fullmatch(r'case-[0-9]{3}',case)
    assert re.fullmatch(r'[a-f0-9]{40}',row['head']) and re.fullmatch(r'[a-f0-9]{40}',row['base'])
    root.mkdir(parents=True,exist_ok=False)
    work=root/'case';work.mkdir()
    meta=root/'case-meta';meta.mkdir()
    env={k:v for k,v in os.environ.items() if not k.startswith('GIT_') and k not in ('GH_TOKEN','GITHUB_TOKEN','CODEX_CONFIG','MODEL_CATALOG','ANTHROPIC_API_KEY','OPENAI_API_KEY')}
    env.update({'GIT_CONFIG_NOSYSTEM':'1','GIT_CONFIG_GLOBAL':'/dev/null','GIT_LFS_SKIP_SMUDGE':'1','GIT_TERMINAL_PROMPT':'0'})
    def git(*args,**kwargs):return subprocess.run(['git','-c','core.hooksPath=/dev/null','-c','submodule.recurse=false','-C',str(work),*args],env=env,check=True,**kwargs)
    git('init','-q')
    git('fetch','--quiet','--no-tags','--depth=1',REPO,f'refs/heads/{case}-head:refs/case/head',f'refs/heads/{case}-base:refs/case/base')
    for k in ('head','base'):
        got=git('rev-parse',f'refs/case/{k}',capture_output=True,text=True).stdout.strip()
        if got!=row[k]:raise SystemExit('immutable ref mismatch')
    git('checkout','--quiet','--detach',row['head'])
    with (meta/'diff.patch').open('wb') as f:
        git('diff','--no-ext-diff','--no-textconv',row['base'],row['head'],'--',stdout=f)
    if (meta/'diff.patch').stat().st_size>32*1024*1024:raise SystemExit('diff exceeds controlled case limit')
    (meta/'metadata.json').write_text(json.dumps({'pr':int(n),'case':case,'base':row['base'],'head':row['head'],'title':row['title'],'body':row['body']},ensure_ascii=False)+'\n')
    print(json.dumps({'pr':int(n),'case':case,'head':row['head'],'base':row['base'],'diff_bytes':(meta/'diff.patch').stat().st_size}))
if __name__=='__main__':main()
