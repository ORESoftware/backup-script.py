#!/usr/bin/env python3
"""Create-only Git history backup. Python 3.9+, Git 2.30+ recommended."""
import argparse, os, pathlib, subprocess, sys, uuid, datetime, json, hashlib
P=pathlib.Path
ENV={k:v for k,v in os.environ.items() if not k.startswith('GIT_')}
ENV.update(GIT_TERMINAL_PROMPT='0',GIT_OPTIONAL_LOCKS='0',GIT_NO_REPLACE_OBJECTS='1',GIT_NO_LAZY_FETCH='1')

def git(repo,*args, data=None, lock_warnings=False):
    p=subprocess.run(['git','-C',str(repo),'-c','gc.auto=0','-c','maintenance.auto=false','-c','push.followTags=false',*args],input=data,stdout=subprocess.PIPE,stderr=subprocess.PIPE,env=ENV)
    if lock_warnings:
        diagnostics=(p.stderr+b'\n'+p.stdout).decode('utf-8','replace')
        problems=[line for line in diagnostics.splitlines() if line.strip() and not line.startswith('Checking ')]
        # Only accept the exact empty reference-lock diagnostic, never general badRefContent.
        if p.returncode == 8 and problems and all(
            line.startswith('error: refs/') and line.rstrip().endswith('.lock: badRefContent:')
            for line in problems
        ):
            print(f'WARNING {repo}: {diagnostics.strip()}',file=sys.stderr,flush=True)
            return p.stdout.decode('utf-8','surrogateescape')
    if p.returncode:
        detail=(p.stderr+b'\n'+p.stdout).decode('utf-8','replace').strip()
        # Push diagnostics can contain credentials in URLs.
        if args[0] in ('push','ls-remote'): detail='remote diagnostics withheld to avoid exposing credentials'
        raise RuntimeError(f'git {args[0]} failed (exit {p.returncode}): {detail}')
    return p.stdout.decode('utf-8','surrogateescape')

def discover(root, external):
    todo=[root]; seen=set(); repos=set()
    while todo:
        p=todo.pop().resolve(); s=p.stat(); key=(s.st_dev,s.st_ino)
        if key in seen or (not external and not p.is_relative_to(root)): continue
        seen.add(key)
        bare=(p/'HEAD').is_file() and (p/'objects').is_dir() and (p/'refs').is_dir()
        if (p/'.git').exists() or bare:
            common=P(git(p,'rev-parse','--path-format=absolute','--git-common-dir').strip()).resolve()
            if common not in repos:
                repos.add(common); yield p,common
            if bare: continue
        with os.scandir(p) as entries:
            for e in entries:
                if e.name!='.git' and e.is_dir(follow_symlinks=True): todo.append(P(e.path))

def plan(repo,common,prefix):
    if git(repo,'rev-parse','--is-shallow-repository').strip()=='true': raise RuntimeError('shallow clone; refusing incomplete backup')
    if (common/'objects/info/alternates').exists(): raise RuntimeError('alternate object store; refusing possible cross-repository disclosure')
    if list((common/'objects/pack').glob('*.promisor')): raise RuntimeError('partial clone; refusing incomplete backup')
    print(f'Checking {repo}',flush=True)
    git(repo,'fsck','--full','--no-dangling','--no-progress',lock_warnings=True)
    objects=dict(line.split() for line in git(repo,'cat-file','--batch-all-objects','--batch-check=%(objectname) %(objecttype)').splitlines())
    refs={}; result={}
    def add(label,oid):
        kind=objects[oid]; namespace='heads' if kind=='commit' else 'tags'
        dest=f'refs/{namespace}/{prefix}/{label}'
        result[dest]=oid
    for line in git(repo,'for-each-ref','--format=%(objectname)%09%(refname)').splitlines():
        oid,ref=line.split('\t',1)
        if ref.startswith(('refs/heads/git-backup/','refs/tags/git-backup/')) or '/git-backup/' in ref: continue
        refs[ref]=oid; add('named/'+ref,oid)
    # Every commit tip is preserved, including stash history and detached worktrees.
    commits={o for o,k in objects.items() if k=='commit'}
    parents=set()
    if commits:
        for line in git(repo,'rev-list','--parents','--stdin',data=('\n'.join(sorted(commits))+'\n').encode()).splitlines(): parents.update(line.split()[1:])
    roots=set(result.values())
    for oid in sorted(commits-parents-roots): add('recovered/'+oid,oid)
    # Preserve exact annotated tag objects, including dangling tags.
    for oid,k in objects.items():
        if k=='tag' and oid not in roots: add('objects/'+oid,oid)
    # Reachability from all commits and tags, including their trees and blobs.
    roots=set(result.values())
    covered=set(roots)
    if roots:
        covered.update(line.split(' ',1)[0] for line in git(repo,'rev-list','--objects','--no-object-names','--stdin',data=('\n'.join(sorted(roots))+'\n').encode()).splitlines())
    for oid in sorted(set(objects)-covered):
        if objects[oid] in ('tree','blob'): add('objects/'+oid,oid)
    return result

def push(repo,url,refs,batch):
    # Explicit URL and refspecs; no named-remote mirror behavior or implicit tags.
    # Restrict transports to ordinary Git destinations (no external remote helpers).
    if not (url.startswith(('https://','ssh://','file://','/')) or (':' in url and '://' not in url and '::' not in url and not url.startswith('-'))): raise RuntimeError('unsupported push URL')
    def remote():
        return {ref:oid for oid,ref in (l.split('\t',1) for l in git(repo,'ls-remote','--refs','--',url).splitlines())}
    before=remote()
    if any(r in before for r in refs): raise RuntimeError('backup namespace already exists')
    items=sorted(refs.items())
    for i in range(0,len(items),batch):
        chunk=items[i:i+batch]
        git(repo,'push','--atomic','--no-follow-tags','--no-verify','--recurse-submodules=no',*[f'--force-with-lease={r}:' for r,o in chunk],'--',url,*[f'{o}:{r}' for r,o in chunk])
    after=remote()
    if any(after.get(r)!=o for r,o in refs.items()): raise RuntimeError('backup verification failed')
    if any(after.get(r)!=o for r,o in before.items()): raise RuntimeError('preexisting remote refs changed during backup; investigate concurrent writers')

def main():
    p=argparse.ArgumentParser(description=__doc__); p.add_argument('root',nargs='?',default='~/codes'); p.add_argument('--execute',action='store_true'); p.add_argument('--remote',action='append'); p.add_argument('--allow-external-symlinks',action='store_true'); p.add_argument('--batch-size',type=int,default=64); p.add_argument('--max-refs',type=int,default=5000); p.add_argument('--manifest-dir',default='~/.git-backup-manifests'); a=p.parse_args()
    if min(a.batch_size,a.max_refs)<1: p.error('limits must be positive')
    root=P(a.root).expanduser().resolve(); run=datetime.datetime.now(datetime.timezone.utc).strftime('%Y%m%dT%H%M%SZ')+'-'+uuid.uuid4().hex; records=[]; errors=0
    d=P(a.manifest_dir).expanduser(); d.mkdir(mode=0o700,parents=True,exist_ok=True); manifest=d/(run+'.jsonl')
    with os.fdopen(os.open(manifest,os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o600),'w') as log:
        def record(**r):
            log.write(json.dumps(r,ensure_ascii=True)+'\n'); log.flush(); os.fsync(log.fileno())
        try:
            for repo,common in discover(root,a.allow_external_symlinks):
                try:
                    names=git(repo,'remote').splitlines(); names=[n for n in names if not a.remote or n in a.remote]
                    if not names: continue
                    prefix='git-backup/'+run+'/'+hashlib.sha256(os.fsencode(common)).hexdigest()[:16]
                    refs=plan(repo,common,prefix)
                    if len(refs)>a.max_refs: raise RuntimeError(f'{len(refs)} refs exceeds safety limit')
                    for name in names:
                        for url in dict.fromkeys(git(repo,'remote','get-url','--push','--all',name).splitlines()):
                            info=dict(repo=str(repo),remote=name,destination=hashlib.sha256(url.encode()).hexdigest(),refs=refs)
                            record(**info,status='planned'); print(f'{repo} [{name}]: {len(refs)} refs',flush=True)
                            if a.execute:
                                try: push(repo,url,refs,a.batch_size); record(**info,status='verified')
                                except Exception as e: errors+=1; record(**info,status='failed',error=str(e)); print(f'ERROR: {e}',file=sys.stderr)
                except Exception as e: errors+=1; record(repo=str(repo),status='failed',error=str(e)); print(f'ERROR {repo}: {e}',file=sys.stderr)
        except KeyboardInterrupt:
            record(status='interrupted'); print(f'Interrupted. Manifest: {manifest}',file=sys.stderr); return 130
        except Exception as e: errors+=1; record(status='scan-failed',error=str(e)); print(f'ERROR: {e}',file=sys.stderr)
    print(f'Manifest: {manifest}'); return bool(errors)
if __name__=='__main__': sys.exit(main())
