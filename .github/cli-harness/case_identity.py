#!/usr/bin/env python3
"""Trusted immutable PR comparison identity, independent of reviewer output."""
import hashlib,json,pathlib,re
HERE=pathlib.Path(__file__).resolve().parent
METHOD='git-merge-base-three-dot-v1'
SHA=re.compile(r'[0-9a-f]{40}')
MAX_DIFF_BYTES=2*1024*1024  # source_mcp.MAX_FILE
MAX_DIFF_LINE=159968       # source_mcp.MAX_RESULT minus numbered-line prefix

def case_row(n):
    if not isinstance(n,str) or not re.fullmatch(r'(?:[1-9]|[1-4][0-9]|50)',n):raise ValueError('invalid case number')
    original=json.loads((HERE/'cli-cases.json').read_text())[n]
    canonical=json.loads((HERE/'cli-diff-identities.json').read_text())[n]
    if set(canonical)!={'base','head','merge_base','behind','files','additions','deletions','source_pr'}:raise ValueError('invalid diff manifest')
    if any(not isinstance(canonical[k],str) or not SHA.fullmatch(canonical[k]) for k in ('base','head','merge_base')) or any(original[k]!=canonical[k] for k in ('base','head')):raise ValueError('unmatched immutable pair')
    if any(type(canonical[k]) is not int or canonical[k]<0 for k in ('behind','files','additions','deletions')):raise ValueError('invalid diff counts')
    if (canonical['behind']==0)!=(canonical['merge_base']==canonical['base']):raise ValueError('unmatched ancestry')
    if canonical['behind'] and not isinstance(canonical['source_pr'],str):raise ValueError('missing verified original PR')
    return {**original,**canonical}

def validate_diff_identity(row,value):
    expected={'method':METHOD,'base':row['base'],'head':row['head'],'diff_base':row['merge_base']}
    if not isinstance(value,dict) or set(value)!=set(expected)|{'patch_sha256'} or any(value[k]!=v for k,v in expected.items()):
        raise ValueError('unmatched canonical diff identity')
    digest=value['patch_sha256']
    if not isinstance(digest,str) or not re.fullmatch(r'[0-9a-f]{64}',digest):raise ValueError('invalid patch digest')
    return value

def patch_bytes(path):
    if path.is_symlink() or not path.is_file() or path.stat().st_size>MAX_DIFF_BYTES:raise ValueError('diff exceeds readable case limit')
    raw=path.read_bytes()
    if len(raw)>MAX_DIFF_BYTES or b'\0' in raw:raise ValueError('invalid readable case diff')
    text=raw.decode('utf-8')
    if any(len(line)>MAX_DIFF_LINE for line in text.splitlines()):raise ValueError('diff contains unreadable oversized line')
    return raw

def verify_prepared_diff(row,meta):
    identity=meta/'diff_identity.json'
    if identity.is_symlink() or not identity.is_file() or identity.stat().st_size>4096:raise ValueError('invalid diff receipt file')
    proof=validate_diff_identity(row,json.loads(identity.read_text()))
    if hashlib.sha256(patch_bytes(meta/'diff.patch')).hexdigest()!=proof['patch_sha256']:raise ValueError('prepared patch digest mismatch')
    return proof
