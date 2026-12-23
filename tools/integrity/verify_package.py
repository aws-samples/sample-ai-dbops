#!/usr/bin/env python3
"""Read-only package integrity check; no AWS/DB commands."""
import hashlib
import json
from pathlib import Path, PurePosixPath
import sys

def verify(root):
    data=json.loads((root/'MANIFEST.json').read_text(encoding='utf-8'))
    errors=[]
    for name,expected in data['files'].items():
        p=PurePosixPath(name)
        if p.is_absolute() or '..' in p.parts or '\\' in name:
            errors.append(name+': unsafe path');continue
        f=root.joinpath(*p.parts)
        if not f.is_file() or f.is_symlink(): errors.append(name+': missing or symlink');continue
        raw=f.read_bytes()
        if hashlib.sha256(raw).hexdigest()!=expected['sha256'] or len(raw)!=expected['bytes']:
            errors.append(name+': mismatch')
    # runs/ is user-created after deployment. Do not hash or export its logs here.
    actual={p.relative_to(root).as_posix() for p in root.rglob('*') if p.is_file()
            and 'runs' not in p.relative_to(root).parts and '__pycache__' not in p.parts and p.name!='MANIFEST.json'}
    errors += ['unexpected file: '+n for n in sorted(actual-set(data['files']))]
    print(json.dumps({'ok':not errors,'files':len(data['files']),'errors':errors},ensure_ascii=False,indent=2))
    return 1 if errors else 0

if __name__=='__main__': sys.exit(verify(Path(__file__).resolve().parents[1]))
