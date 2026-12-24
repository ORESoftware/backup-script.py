#!/usr/bin/env python3
"""Targeted backup retry; dry-run by default. Explicit owner allowlist for writes."""
import argparse, concurrent.futures, hashlib, json, os, pathlib, re, subprocess, sys
P=pathlib.Path
def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('report')
    p.add_argument('--root',default='~/codes')
    p.add_argument('--backup-script',default='~/.local/bin/git-backup-recursive')
    p.add_argument('--allow-owner',action='append',default=[])
    p.add_argument('--execute',action='store_true')
    p.add_argument('--workers',type=int,default=4)
    a=p.parse_args()
    if not 1<=a.workers<=16: p.error('workers must be 1..16')
    if a.execute and not a.allow_owner: p.error('--execute requires explicit --allow-owner')
    root=P(a.root).expanduser().resolve()
    script=P(a.backup_script).expanduser().resolve()
    report=json.loads(P(a.report).expanduser().read_text())
    if P(report['root']).resolve()!=root: p.error('report root mismatch')
    env={k:v for k,v in os.environ.items() if not k.startswith('GIT_')}
    env.update(GIT_TERMINAL_PROMPT='0',GIT_OPTIONAL_LOCKS='0')
    def git(repo,*args):
        r=subprocess.run(['git','-C',str(repo),*args],env=env,capture_output=True,text=True,timeout=60)
        if r.returncode: raise RuntimeError('git '+args[0]+' failed')
        return r.stdout.splitlines()
    def owner(url):
        m=re.fullmatch(r'(?:https://github\.com/|git@github\.com:|ssh://git@github\.com/)([A-Za-z0-9-]+)/[A-Za-z0-9_.-]+',url)
        return m.group(1).lower() if m else None
    allowed={x.lower() for x in a.allow_owner}
    jobs=set(); blocked=0
    for r in report['results']:
        if r['status'] not in ('FAILED','INCOMPLETE'): continue
        try:
            repo=P(r['repo']).resolve(); name=r['remote']
            if not repo.is_relative_to(root) or not isinstance(name,str) or name.startswith('-'): raise RuntimeError('invalid target')
            urls=git(repo,'remote','get-url','--push','--all',name)
            if len(urls)!=1: raise RuntimeError('multiple push URLs require manual review')
            url=urls[0]
            if hashlib.sha256(url.encode()).hexdigest()!=r['destination']: raise RuntimeError('destination changed')
            if name.lower()=='upstream': raise RuntimeError('upstream requires manual review')
            org=owner(url)
            if not org: raise RuntimeError('nonstandard GitHub URL requires manual review')
            if org not in allowed: raise RuntimeError('owner not explicitly approved: '+org)
            jobs.add((str(repo),name,r['destination']))
            print('READY',repo,name,flush=True)
        except Exception as e:
            blocked+=1; print('REVIEW',r.get('repo'),r.get('remote'),str(e),flush=True)
    for issue in report['issues']:
        blocked+=1
        print('REVIEW_PREPLAN',issue.get('repo'),issue.get('status'),flush=True)
    print(f'{len(jobs)} eligible targets; {blocked} require review; execute={a.execute}',flush=True)
    if not a.execute: return 0
    # Use the existing backup implementation, but only its single-repository plan/push
    # functions: invoking its CLI would recursively include nested repositories.
    import importlib.machinery, importlib.util
    loader=importlib.machinery.SourceFileLoader('backup_engine',str(script))
    spec=importlib.util.spec_from_loader(loader.name,loader)
    engine=importlib.util.module_from_spec(spec); loader.exec_module(engine)
    def run(job):
        repo,name,digest=job
        try:
            urls=git(repo,'remote','get-url','--push','--all',name)
            if len(urls)!=1 or hashlib.sha256(urls[0].encode()).hexdigest()!=digest or owner(urls[0]) not in allowed: raise RuntimeError('destination changed')
            url=urls[0]
            common=P(engine.git(repo,'rev-parse','--path-format=absolute','--git-common-dir').strip()).resolve()
            refs=engine.plan(P(repo),common,'git-backup/v2')
            if len(refs)>5000: raise RuntimeError('ref safety limit exceeded')
            # Require original missing tips to still be available in the current plan
            # or already protected remotely; never silently declare old plans repaired.
            original=set()
            for r in report['results']:
                if r.get('repo')==repo and r.get('remote')==name and r.get('destination')==digest:
                    original.update(r.get('missing',[]))
            for oid in original:
                if not re.fullmatch(r'(?:[0-9a-f]{40}|[0-9a-f]{64})',oid): raise RuntimeError('invalid object ID')
                kind=engine.git(repo,'cat-file','-t',oid).strip()
                if kind not in ('commit','tag','tree','blob'): raise RuntimeError('unsupported object')
                refs['refs/'+('heads' if kind=='commit' else 'tags')+'/git-backup/v2/'+oid]=oid
            if len(refs)>5000: raise RuntimeError('ref safety limit exceeded')
            with engine.LOCK: lock=engine.DEST_LOCKS.setdefault(url,engine.threading.Lock())
            with lock: n=engine.push(repo,url,refs,128,5)
            print('REPAIRED',repo,name,n,flush=True); return True
        except Exception:
            print('FAILED_RETRY',repo,name,flush=True); return False
    with concurrent.futures.ThreadPoolExecutor(max_workers=a.workers) as pool:
        outcomes=list(pool.map(run,sorted(jobs)))
    print(f'repaired={sum(outcomes)} failed={len(outcomes)-sum(outcomes)} review={blocked}')
    return int(not all(outcomes) or blocked>0)
if __name__=='__main__': sys.exit(main())
