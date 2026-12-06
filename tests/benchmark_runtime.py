"""Compare local overhead against a git revision; no models or internet needed.

Run from the repository: python tests/benchmark_runtime.py --baseline-ref main
Each version runs in a fresh Python process to avoid cross-version import caches.
Timings describe these synthetic probes, not model throughput or live web latency.
"""
import argparse
from contextlib import contextmanager
import json
from pathlib import Path
import statistics
import subprocess
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
from urllib.parse import urlsplit


def elapsed(function, repeats=3):
    samples=[]
    for _ in range(repeats):
        start=time.perf_counter();value=function();samples.append((time.perf_counter()-start)*1000)
    return value,round(statistics.median(samples),3)


def probes(root):
    sys.path.insert(0,str(root))
    import halServer as hal
    import satellite
    import teletype_config
    results={}
    with tempfile.TemporaryDirectory() as temp:
        database=hal.Store(Path(temp)/'benchmark.sqlite3')
        chunks=['token ']*1000
        def log():
            database.execute('DELETE FROM events')
            if hasattr(hal,'TokenBuffer'):
                buffer=hal.TokenBuffer(database,'stream',clock=lambda:0)
                for chunk in chunks:buffer.write(chunk)
                buffer.flush()
            else:
                for chunk in chunks:database.event('stream','token',chunk)
            rows=database.rows("SELECT payload FROM events WHERE job='stream' ORDER BY id")
            assert ''.join(json.loads(r['payload']) for r in rows)==''.join(chunks)
            return len(rows)
        transactions,milliseconds=elapsed(log,1)
        results['token_logging']={'chunks':len(chunks),'transactions':transactions,'ms':milliseconds}
        messages=[]
        for i in range(2000):
            messages.extend([{'role':'user','content':str(i)+'x'*1000},{'role':'assistant','content':'y'*1000}])
        messages.extend([{'role':'user','content':'Latest question'},
            {'role':'assistant','content':'','tool_calls':[{'function':{'name':'lookup','arguments':{}}}]},
            {'role':'tool','tool_name':'lookup','content':'{"result":"one"}'},
            {'role':'assistant','content':'','tool_calls':[{'function':{'name':'lookup','arguments':{}}}]},
            {'role':'tool','tool_name':'lookup','content':'{"result":"two"}'}])
        with database.connection() as connection:
            connection.executemany('INSERT INTO messages(session,role,payload) VALUES(?,?,?)',
                [('history',m['role'],json.dumps(m)) for m in messages])
        def history():
            return database.context_history('history',2000) if hasattr(database,'context_history') else database.history('history')
        selected,milliseconds=elapsed(history)
        results['history_context']={'stored_messages':len(messages),'loaded_messages':len(selected),'ms':milliseconds}
    with tempfile.TemporaryDirectory() as temp:
        node=dict(id='node-1',model='fixture',role='Master',devices=[],tools=True,vision=False)
        config=dict(demo=True,mode='benchmark',context=4096,nodes=[node])
        workers=SimpleNamespace(config=config,clients={},locks={'node-1':threading.Lock()})
        app=hal.Hal(config,temp,workers)
        try:
            sid=app.session();app.db.message(sid,{'role':'user','content':'Find the target budget'})
            text=('project target budget notes '*8000)[:196000]
            with app.db.connection() as connection:
                connection.executemany("INSERT INTO attachments(id,session,name,state,text) VALUES(?,?,?,'ready',?)",
                    [(f'{i:032x}',sid,f'document-{i}.txt',text) for i in range(32)])
            original_rows,original_connection=app.db.rows,app.db.connection
            counts={'selects':0,'attachment_chars':0}
            def read(sql,params=()):
                rows=original_rows(sql,params)
                if 'attachments' in sql.lower():counts['attachment_chars']+=sum(len(r.get('text','')) for r in rows)
                return rows
            @contextmanager
            def traced():
                with original_connection() as connection:
                    def trace(sql):
                        if sql.lstrip().upper().startswith('SELECT'):counts['selects']+=1
                    connection.set_trace_callback(trace)
                    yield connection
            app.db.rows,app.db.connection=read,traced
            def context():
                counts.update(selects=0,attachment_chars=0)
                return app.context(node,sid)
            _,milliseconds=elapsed(context)
            results['attachment_context']=dict(counts,files=32,ms=milliseconds)
        finally:app.close()
    config=teletype_config.Config(root/'teletype.json')
    def render():
        for _ in range(100000):
            if hasattr(config,'render'):config.render('token ')
            else:teletype_config.printable('token ',config.snapshot())
    _,milliseconds=elapsed(render,1)
    results['client_formatting']={'chunks':100000,'ms':milliseconds}
    counts={'http_fetches':0,'robots_fetches':0,'dns_lookups':0}
    def address(url):
        counts['dns_lookups']+=1
        return urlsplit(url),'93.184.216.34',80
    def download(url,deadline,limit=satellite.MAX_BODY,resolved=None,**kwargs):
        if resolved is None:address(url)
        counts['http_fetches']+=1
        if url.endswith('/robots.txt'):
            counts['robots_fetches']+=1
            return 200,{'content-type':'text/plain'},b'User-agent: *\nAllow: /\n',False
        return 200,{'content-type':'text/html'},b'<title>Docs</title><p>Documented fact.</p>',False
    satellite.public_address,satellite.download=address,download
    rpc=satellite.RPC({'token':'benchmark'})
    for i in range(3):
        response=rpc.handle(dict(version=1,request_id=f'benchmark-{i:03}',token='benchmark',operation='crawl',
            params={'urls':[f'http://docs.example/page-{i}'],'max_pages':1}))
        assert response['ok'],response
    results['same_origin_crawls']=dict(counts,requests=3)
    return results


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--baseline-ref',default='main')
    parser.add_argument('--worker',type=Path,help=argparse.SUPPRESS)
    args=parser.parse_args()
    if args.worker:
        print(json.dumps(probes(args.worker.resolve())))
        return
    root=Path(__file__).resolve().parents[1]
    def run(path):
        output=subprocess.check_output([sys.executable,str(Path(__file__).resolve()),'--worker',str(path)],cwd=root)
        return json.loads(output)
    with tempfile.TemporaryDirectory() as temp:
        baseline=Path(temp)
        files=subprocess.check_output(['git','ls-tree','-r','--name-only',args.baseline_ref],cwd=root).decode().splitlines()
        for name in files:
            if '/' not in name and Path(name).suffix in ('.py','.json'):
                (baseline/name).write_bytes(subprocess.check_output(['git','show',args.baseline_ref+':'+name],cwd=root))
        result={'python':sys.version.split()[0],
            'baseline_commit':subprocess.check_output(['git','rev-parse',args.baseline_ref],cwd=root).decode().strip(),
            'note':'Synthetic local overhead, no inference or internet. Times vary by machine.',
            'before':run(baseline),'after':run(root)}
    print(json.dumps(result,indent=2))


if __name__=='__main__':main()
