#!/usr/bin/env python3
"""Read-only remote backup verifier. Fast mode checks recorded plans, not new local objects."""
import argparse, concurrent.futures, hashlib, json, os, pathlib, subprocess, sys, time
P=pathlib.Path
ENV={k:v for k,v in os.environ.items() if not k.startswith('GIT_')}
ENV.update(GIT_TERMINAL_PROMPT='0',GIT_OPTIONAL_LOCKS='0',GIT_NO_LAZY_FETCH='1',GIT_NO_REPLACE_OBJECTS='1')
def git(repo,*args):
    p=subprocess.run(['git','-C',str(repo),*args],stdout=subprocess.PIPE,stderr=subprocess.PIPE,env=ENV,timeout=90)
    if p.returncode: raise RuntimeError('git '+args[0]+' failed (exit '+str(p.returncode)+')')
    return p.stdout.decode('utf-8','surrogateescape').splitlines()
def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('root',nargs='?',default='~/codes')
    p.add_argument('--fast',action='store_true',help='verify recorded plans (default)')
    p.add_argument('--workers',type=int,default=24)
    p.add_argument('--manifest-dir',default='~/.git-backup-manifests')
    p.add_argument('--manifest',action='append',help='specific JSONL manifest; repeatable')
    p.add_argument('--report',default='~/git-backup-verification.json')
    a=p.parse_args()
    if a.workers<1: p.error('workers must be positive')
    root=P(a.root).expanduser().resolve()
    paths=[P(x).expanduser() for x in a.manifest] if a.manifest else sorted(P(a.manifest_dir).expanduser().glob('*.jsonl'))
    if not paths: p.error('no manifests found')
    plans={}; issues=[]; runs=[]
    for path in paths:
        summary=None; interrupted=False
        with path.open() as f:
            for i,line in enumerate(f,1):
                try: r=json.loads(line)
                except ValueError:
                    issues.append(dict(status='INVALID_MANIFEST',file=str(path),line=i)); continue
                status=r.get('status')
                if status=='summary': summary=r
                if status in ('interrupted','scan-failed'): interrupted=True
                if not r.get('repo'): continue
                repo=P(r['repo'])
                if not repo.is_relative_to(root): continue
                if status=='failed' and not r.get('destination'):
                    issues.append(dict(status='UNPLANNED_FAILURE',repo=str(repo)))
                if status!='planned': continue
                if r.get('partial'): 
                    issues.append(dict(status='PARTIAL_PLAN',repo=str(repo))); continue
                key=(str(repo),r['remote'],r['destination'])
                plans.setdefault(key,set()).update(r['refs'].values())
        runs.append(dict(file=str(path),summary=summary,interrupted=interrupted))
    groups={}; results=[]
    for (repo,name,digest),expected in plans.items():
        row=dict(repo=repo,remote=name,destination=digest,expected=len(expected))
        try:
            urls=git(repo,'remote','get-url','--push','--all',name)
            url=next((u for u in urls if hashlib.sha256(u.encode()).hexdigest()==digest),None)
            if url is None: raise RuntimeError('recorded destination no longer configured')
            if not (url.startswith(('https://','ssh://','file://','/')) or (':' in url and '://' not in url and '::' not in url and not url.startswith('-'))): raise RuntimeError('unsupported transport')
            groups.setdefault(url,[]).append((row,expected))
        except Exception as e:
            results.append(dict(row,status='FAILED',error=str(e)))
    def check(url,items):
        try:
            for attempt in range(3):
                try: lines=git(items[0][0]['repo'],'ls-remote','--refs','--',url); break
                except (RuntimeError,subprocess.TimeoutExpired):
                    if attempt==2: raise
                    time.sleep(2**attempt)
            protected=set()
            for line in lines:
                oid,ref=line.split('\t',1)
                if ref.startswith(('refs/heads/git-backup/','refs/tags/git-backup/')): protected.add(oid)
            return [dict(row,status='VERIFIED' if expected<=protected else 'INCOMPLETE',missing=sorted(expected-protected)) for row,expected in items]
        except Exception:
            return [dict(row,status='FAILED',error='remote query failed; inspect authentication or connectivity') for row,_ in items]
    print(f'{len(plans)} recorded destinations; {len(groups)} unique remote URLs',flush=True)
    with concurrent.futures.ThreadPoolExecutor(max_workers=a.workers) as pool:
        fs=[pool.submit(check,url,items) for url,items in groups.items()]
        for f in concurrent.futures.as_completed(fs):
            for row in f.result():
                results.append(row)
                print(row['status'],row['repo'],'['+row['remote']+']', 'missing='+str(len(row.get('missing',[]))),flush=True)
    counts={k:sum(r['status']==k for r in results) for k in ('VERIFIED','INCOMPLETE','FAILED')}
    report=dict(mode='recorded-plans-only',root=str(root),counts=counts,issues=issues,runs=runs,results=results)
    out=P(a.report).expanduser()
    fd=os.open(out,os.O_WRONLY|os.O_CREAT|os.O_TRUNC,0o600)
    with os.fdopen(fd,'w') as f: json.dump(report,f,indent=2)
    print(json.dumps(counts),f'issues={len(issues)} report={out}')
    print('Scope: recorded plans only; does not prove discovery completeness, current local coverage, or remote object integrity.')
    return int(not plans or bool(counts['INCOMPLETE'] or counts['FAILED'] or issues or any(r['interrupted'] or not r['summary'] for r in runs)))
if __name__=='__main__': sys.exit(main())
