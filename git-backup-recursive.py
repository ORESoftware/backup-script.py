#!/usr/bin/env python3
"""Create-only Git history backup. Python 3.9+, Git 2.30+ recommended."""
import argparse, os, pathlib, subprocess, sys, uuid, datetime, json, hashlib
import concurrent.futures, threading, time, random, re
P=pathlib.Path
STOP=threading.Event()
LOCK=threading.Lock()
DEST_LOCKS={}
class TransientError(RuntimeError): pass
ENV={k:v for k,v in os.environ.items() if not k.startswith('GIT_')}
ENV.update(GIT_TERMINAL_PROMPT='0',GIT_OPTIONAL_LOCKS='0',GIT_NO_REPLACE_OBJECTS='1',GIT_NO_LAZY_FETCH='1')

def git(repo,*args, data=None, lock_warnings=False):
    if STOP.is_set(): raise RuntimeError('interrupted')
    p=subprocess.run(['git','-C',str(repo),'-c','gc.auto=0','-c','maintenance.auto=false','-c','push.followTags=false',*args],input=data,stdout=subprocess.PIPE,stderr=subprocess.PIPE,env=ENV,timeout=180 if args[0] in ('push','ls-remote') else None)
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
        if args[0] in ('push','ls-remote'):
            low=detail.lower()
            if any(x in low for x in ('authentication failed','permission denied','could not read username','repository not found','403','401')):
                detail='authentication, repository access or permission failure'
            elif any(x in low for x in ('timed out','connection reset','could not resolve host','remote end hung up','early eof','502','503','504','429','connection refused')):
                raise TransientError('transient remote/network failure')
            else: detail='remote rejected operation or unknown failure (raw diagnostics withheld)'
        raise RuntimeError(f'git {args[0]} failed (exit {p.returncode}): {detail}')
    return p.stdout.decode('utf-8','surrogateescape')

def discover(root, external):
    todo=[root]; seen=set(); repos=set(); scanned=0; last=time.monotonic()
    print(f'Scanning {root} for Git repositories...',flush=True)
    while todo and not STOP.is_set():
        candidate=todo.pop()
        try:
            p=candidate.resolve(); st=p.stat(); key=(st.st_dev,st.st_ino)
            if key in seen or (not external and not p.is_relative_to(root)): continue
            seen.add(key); scanned+=1
            bare=(p/'HEAD').is_file() and (p/'objects').is_dir() and (p/'refs').is_dir()
            if (p/'.git').exists() or bare:
                try:
                    common=P(git(p,'rev-parse','--path-format=absolute','--git-common-dir').strip()).resolve()
                    if common not in repos:
                        repos.add(common); yield p,common
                except (OSError,RuntimeError) as e:
                    print(f'WARNING discovery {p}: {e}',flush=True)
                if bare: continue
            with os.scandir(p) as entries:
                for e in entries:
                    if e.name=='.git': continue
                    try:
                        if e.is_dir(follow_symlinks=True): todo.append(P(e.path))
                    except OSError as exc:
                        print(f'WARNING skipping entry {e.path}: {exc}',flush=True)
        except (OSError,RuntimeError) as e:
            if candidate==root: raise
            print(f'WARNING skipping directory {candidate}: {e}',flush=True)
        if time.monotonic()-last>=5:
            print(f'SCAN {scanned} directories; {len(repos)} repositories discovered; {len(todo)} pending',flush=True)
            last=time.monotonic()
    print(f'SCAN complete: {scanned} directories; {len(repos)} repositories discovered',flush=True)

def plan(repo,common,prefix,salvage=False):
    if git(repo,'rev-parse','--is-shallow-repository').strip()=='true': raise RuntimeError('shallow clone; refusing incomplete backup')
    if (common/'objects/info/alternates').exists(): raise RuntimeError('alternate object store; refusing possible cross-repository disclosure')
    if list((common/'objects/pack').glob('*.promisor')): raise RuntimeError('partial clone; refusing incomplete backup')
    print(f'Checking {repo}',flush=True)
    try:
        git(repo,'fsck','--full','--no-dangling','--no-progress',lock_warnings=True)
    except RuntimeError:
        if not salvage: raise
        print(f'WARNING {repo}: integrity failure; attempting partial recovery',flush=True)
    objects=dict(line.split() for line in git(repo,'cat-file','--batch-all-objects','--batch-check=%(objectname) %(objecttype)').splitlines())
    refs={}; result={}
    if salvage:
        # Validate each candidate closure independently; never claim a complete backup.
        for oid,kind in objects.items():
            if kind not in ('commit','tag','tree','blob'): continue
            try:
                git(repo,'rev-list','--objects','--missing=error',oid)
            except RuntimeError: continue
            result[f'refs/{"heads" if kind=="commit" else "tags"}/{prefix}/{oid}']=oid
        return result
    def add(label,oid):
        kind=objects[oid]; namespace='heads' if kind=='commit' else 'tags'
        dest=f'refs/{namespace}/{prefix}/{oid}'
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

def push(repo,url,refs,batch,retries):
    # Explicit URL and refspecs; no named-remote mirror behavior or implicit tags.
    # Restrict transports to ordinary Git destinations (no external remote helpers).
    if not (url.startswith(('https://','ssh://','file://','/')) or (':' in url and '://' not in url and '::' not in url and not url.startswith('-'))): raise RuntimeError('unsupported push URL')
    def remote():
        return {ref:oid for oid,ref in (l.split('\t',1) for l in git(repo,'ls-remote','--refs','--',url).splitlines())}
    def retry(fn):
        for attempt in range(retries+1):
            if STOP.is_set(): raise RuntimeError('interrupted')
            try: return fn()
            except (TransientError,subprocess.TimeoutExpired):
                if attempt==retries: raise RuntimeError('network retries exhausted')
                print(f'WARNING {repo}: retry {attempt+1}/{retries}',flush=True)
                if STOP.wait(min(60,2**(attempt+1))+random.random()): raise RuntimeError('interrupted')
    before=retry(remote)
    if any(r in before and before[r]!=o for r,o in refs.items()): raise RuntimeError('backup namespace collision')
    protected={o for r,o in before.items() if r.startswith(('refs/heads/git-backup/','refs/tags/git-backup/'))}
    items=sorted((r,o) for r,o in refs.items() if o not in protected)
    for i in range(0,len(items),batch):
        chunk=items[i:i+batch]
        def send():
            current=remote()
            if any(r in current and current[r]!=o for r,o in chunk): raise RuntimeError('backup namespace collision')
            pending=[(r,o) for r,o in chunk if current.get(r)!=o]
            if pending:
                git(repo,'push','--atomic','--no-follow-tags','--no-verify','--recurse-submodules=no',*[f'--force-with-lease={r}:' for r,o in pending],'--',url,*[f'{o}:{r}' for r,o in pending])
        retry(send)
    after=retry(remote)
    protected_after={o for r,o in after.items() if r.startswith(('refs/heads/git-backup/','refs/tags/git-backup/'))}
    if not set(refs.values()) <= protected_after: raise RuntimeError('backup verification failed')
    if any(after.get(r)!=o for r,o in before.items()): raise RuntimeError('preexisting remote refs changed during backup; investigate concurrent writers')

    return len(items)

def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('root',nargs='?',default='~/codes')
    p.add_argument('--execute',action='store_true')
    p.add_argument('--remote',action='append')
    p.add_argument('--allow-external-symlinks',action='store_true')
    p.add_argument('--batch-size',type=int,default=128)
    p.add_argument('--max-refs',type=int,default=5000)
    p.add_argument('--manifest-dir',default='~/.git-backup-manifests')
    p.add_argument('--workers',type=int,default=8)
    p.add_argument('--retries',type=int,default=5)
    p.add_argument('--salvage',action='store_true')
    a=p.parse_args()
    if a.salvage and a.execute: p.error('salvage is diagnostic-only pending object closure validation')
    if min(a.batch_size,a.max_refs,a.workers)<1 or a.retries<0: p.error('invalid limits')
    root=P(a.root).expanduser().resolve()
    run=datetime.datetime.now(datetime.timezone.utc).strftime('%Y%m%dT%H%M%SZ')+'-'+uuid.uuid4().hex
    d=P(a.manifest_dir).expanduser(); d.mkdir(mode=0o700,parents=True,exist_ok=True)
    manifest=d/(run+'.jsonl')
    counts=dict(completed=0,failed=0,verified=0,skipped=0,planned=0,new_refs=0,protected_tips=0)
    with os.fdopen(os.open(manifest,os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o600),'w') as log:
        def record(**r):
            with LOCK:
                log.write(json.dumps(r,ensure_ascii=True)+'\n'); log.flush(); os.fsync(log.fileno())
        def bump(key,n=1):
            with LOCK: counts[key]+=n
        def worker(repo,common):
            try:
                names=[n for n in git(repo,'remote').splitlines() if not a.remote or n in a.remote]
                if not names:
                    print(f'SKIPPED {repo}: no matching remotes',flush=True); return
                refs=plan(repo,common,'git-backup/v2',a.salvage)
                if len(refs)>a.max_refs: raise RuntimeError('ref safety limit exceeded')
                for name in names:
                    for url in dict.fromkeys(git(repo,'remote','get-url','--push','--all',name).splitlines()):
                        info=dict(repo=str(repo),remote=name,destination=hashlib.sha256(url.encode()).hexdigest(),refs=refs,partial=a.salvage)
                        record(**info,status='planned'); bump('planned')
                        if not a.execute:
                            print(f'PLANNED {repo} [{name}]: {len(refs)} refs',flush=True); continue
                        try:
                            with LOCK: lock=DEST_LOCKS.setdefault(url,threading.Lock())
                            with lock: n=push(repo,url,refs,a.batch_size,a.retries)
                            bump('verified'); bump('new_refs',n); bump('protected_tips',len(set(refs.values())))
                            if not n: bump('skipped')
                            record(**info,status='verified',new_refs=n)
                            print(f'{"WARNING partial" if a.salvage else ("SUCCESS" if n else "SKIPPED")} {repo} [{name}]: {n} new refs',flush=True)
                        except Exception as e:
                            bump('failed'); record(**info,status='failed',error=str(e)); print(f'FAILED {repo} [{name}]: {e}',flush=True)
            except Exception as e:
                bump('failed'); record(repo=str(repo),status='failed',error=str(e)); print(f'FAILED {repo}: {e}',flush=True)
            finally:
                bump('completed')
                with LOCK: print(f'PROGRESS {counts["completed"]}/{total} repositories; {counts["verified"]} verified destinations; {counts["failed"]} failures',flush=True)
        try:
            repos=list(discover(root,a.allow_external_symlinks)); total=len(repos)
            print(f'Discovered {total} repositories; workers={a.workers}',flush=True)
            pool=concurrent.futures.ThreadPoolExecutor(max_workers=a.workers)
            try:
                futures=[pool.submit(worker,*r) for r in repos]
                for f in concurrent.futures.as_completed(futures): f.result()
            except KeyboardInterrupt:
                STOP.set()
                for f in futures: f.cancel()
                record(status='interrupted')
            finally: pool.shutdown(wait=True,cancel_futures=True)
        except KeyboardInterrupt:
            STOP.set(); record(status='interrupted')
        except Exception as e:
            bump('failed'); record(status='scan-failed',error=str(e)); print(f'FAILED scan: {e}',flush=True)
        record(status='summary',**counts)
    print(json.dumps(counts,indent=2)); print(f'Manifest: {manifest}')
    return 130 if STOP.is_set() else int(bool(counts['failed']) or a.salvage)
if __name__=='__main__': sys.exit(main())
