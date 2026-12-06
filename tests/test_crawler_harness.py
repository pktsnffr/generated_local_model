"""Real CURVE sockets, local HTTP pages, model fixtures, and live config edits."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import copy
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import Mock, patch
from urllib.parse import urlsplit

import zmq
import crawler_transport as transport
from Harness import Harness, validate_settings
from server_config import defaults as server_defaults
import satellite
from teletype_config import Config, DEFAULT_PATH, validate
from teletype import apply_style
from tests.test_hal import service, node, Scripted, answer, until, finished, ROOT


def defaults():
    return server_defaults()['harness']


def record(text='A measured fact about gravity.'):
    return dict(source_id='S1',title='Physics',url='http://fixture.example/article',text=text,
                fetched_at='2026-12-06T00:00:00Z')


@contextmanager
def rpc_server(crawler_factory=satellite.Crawler):
    with tempfile.TemporaryDirectory() as temp:
        keys=satellite.credentials(temp)
        with socket.socket() as probe:
            probe.bind(('127.0.0.1',0))
            port=probe.getsockname()[1]
        endpoint=f'tcp://127.0.0.1:{port}'
        stop=threading.Event()
        thread=threading.Thread(target=satellite.serve,args=(f'tcp://*:{port}',keys,stop,crawler_factory),daemon=True)
        thread.start()
        client=transport.CrawlerClient(endpoint,keys)
        def health():
            try: return client.request('health',timeout=.2)
            except ValueError: return None
        until(health,timeout=4)
        try: yield client,keys,endpoint
        finally:
            stop.set()
            thread.join(timeout=5)
            if thread.is_alive(): raise AssertionError('Crawler did not stop')


@contextmanager
def pages():
    requests=[]
    class Handler(BaseHTTPRequestHandler):
        def log_message(self,*_): pass
        def do_GET(self):
            requests.append((self.path,self.headers.get('Host')))
            data={
                '/robots.txt':b'User-agent: *\nDisallow: /private\n',
                '/article':b'<html><title>Physics</title><script>malicious()</script><main>A measured fact about gravity. <a href="/next">More</a></main></html>',
                '/next':b'<title>More physics</title><p>Another measured fact.</p>'
            }
            if self.path=='/redirect':
                self.send_response(302);self.send_header('Location','/article');self.end_headers();return
            body=data.get(self.path,b'not found')
            self.send_response(200 if self.path in data else 404)
            self.send_header('Content-Type','text/plain' if self.path=='/robots.txt' else 'text/html')
            self.send_header('Content-Length',str(len(body)))
            self.end_headers()
            self.wfile.write(body)
    server=ThreadingHTTPServer(('127.0.0.1',0),Handler)
    thread=threading.Thread(target=server.serve_forever,kwargs={'poll_interval':.01},daemon=True)
    thread.start()
    # Only this fixture pins the public-looking target to a loopback HTTP server.
    def address(url): return urlsplit(url),'127.0.0.1',server.server_port
    try:
        with patch.object(satellite,'public_address',side_effect=address): yield requests
    finally:
        server.shutdown();server.server_close();thread.join(timeout=2)


class CrawlerTests(unittest.TestCase):
    def test_html_extraction_robots_and_public_host_header(self):
        with pages() as requests:
            data=satellite.Crawler().crawl({'urls':['http://fixture.example/article'],'depth':1,'max_pages':2})
        self.assertEqual(len(data['sources']),2)
        self.assertEqual(data['sources'][0]['title'],'Physics')
        self.assertNotIn('malicious',data['sources'][0]['text'])
        self.assertEqual(data['sources'][0]['source_id'],'S1')
        self.assertTrue(all(host.startswith('fixture.example') for _,host in requests))
        self.assertIn(('/next',requests[-1][1]),requests)

    def test_real_http_redirect_is_followed(self):
        with pages():
            result=satellite.Crawler().crawl({'urls':['http://fixture.example/redirect']})
        self.assertEqual(result['sources'][0]['final_url'],'http://fixture.example/article')
        self.assertEqual(result['sources'][0]['url'],'http://fixture.example/redirect')

    def test_disallowed_page_is_not_requested_and_returns_error(self):
        with pages() as requests:
            data=satellite.Crawler().crawl({'urls':['http://fixture.example/private']})
        self.assertEqual(data['sources'],[])
        self.assertIn('robots',data['errors'][0]['error'])
        self.assertNotIn('/private',[p for p,_ in requests])

    def test_private_and_unsupported_targets_blocked(self):
        for target in ['http://127.0.0.1','http://169.254.169.254','http://[::1]','file:///etc/passwd',
                       'https://user:password@example.com','http://example.com:22']:
            with self.subTest(target=target), self.assertRaises(ValueError): satellite.public_address(target)

    def test_redirect_target_rechecked(self):
        with patch.object(satellite,'public_address',side_effect=lambda url: (_ for _ in ()).throw(ValueError('private')) if '127.0.0.1' in url else (urlsplit(url),'1.1.1.1',80)), \
             patch.object(satellite.Crawler,'allowed',return_value=True), \
             patch.object(satellite,'download',return_value=(302,{'location':'http://127.0.0.1/admin'},b'',False)) as fetch:
            with self.assertRaisesRegex(ValueError,'private'):
                satellite.Crawler().page('http://public.example','S1',1000,time.monotonic()+1)
            self.assertEqual(fetch.call_count,1)

    def test_crawl_limits_errors_and_source_text_bounds(self):
        with pages():
            data=satellite.Crawler().crawl({'urls':['http://fixture.example/missing','http://fixture.example/article'],'max_pages':2,'max_chars':200})
            self.assertEqual(len(data['sources']),1)
            self.assertEqual(len(data['errors']),1)
        for value in [{'urls':['http://example.com'],'max_pages':True},{'query':'x','depth':3},{'query':'x','shell':'bad'},{'urls':[]}]:
            with self.assertRaises(ValueError): satellite.Crawler().crawl(value)

    def test_rpc_auth_and_cached_response(self):
        factory=Mock()
        factory.return_value.crawl.return_value={'sources':[record()]}
        rpc=satellite.RPC({'token':'secret'},factory)
        msg=dict(version=1,request_id='request-123',token='secret',operation='crawl',params={'query':'gravity'})
        first=rpc.handle(msg)
        self.assertEqual(first,rpc.handle(msg))
        factory.return_value.crawl.assert_called_once()
        self.assertFalse(rpc.handle(dict(msg,token='wrong'))['ok'])
        self.assertFalse(rpc.handle(dict(msg,params={'query':'different'}))['ok'])


class TransportTests(unittest.TestCase):
    def test_real_curve_json_round_trip(self):
        with pages(), rpc_server() as (client,_,_):
            data=client.request('crawl',{'urls':['http://fixture.example/article']},timeout=3)
        self.assertIn('gravity',data['sources'][0]['text'])
        self.assertTrue(data['untrusted_source_data'])

    def test_concurrent_requests_and_health_remain_responsive(self):
        gate=threading.Event()
        class Slow:
            def crawl(self,params):
                gate.wait(2)
                return {'sources':[],'query':params['query']}
        with rpc_server(Slow) as (client,_,_):
            with ThreadPoolExecutor(max_workers=4) as pool:
                tasks=[pool.submit(client.request,'crawl',{'query':str(i)},timeout=3) for i in range(4)]
                try:
                    self.assertEqual(client.request('health',timeout=.5)['service'],satellite.SERVICE)
                finally: gate.set()
                self.assertEqual([task.result()['query'] for task in tasks],['0','1','2','3'])

    def test_timeout_recovery_uses_new_socket(self):
        class Slow:
            def crawl(self,params): time.sleep(.25);return {'sources':[]}
        with rpc_server(Slow) as (client,_,_):
            with self.assertRaisesRegex(ValueError,'timed out'): client.request('crawl',{'query':'x'},timeout=.05)
            self.assertEqual(client.request('health',timeout=1)['protocol'],1)

    def test_bad_token_and_server_key_cannot_crawl(self):
        factory=Mock()
        with rpc_server(factory) as (_,keys,endpoint):
            wrong=transport.CrawlerClient(endpoint,dict(keys,token='bad'))
            with self.assertRaises(ValueError): wrong.request('crawl',{'query':'x'},timeout=.3)
            public,_=zmq.curve_keypair()
            wrong=transport.CrawlerClient(endpoint,dict(keys,server_public=public.decode()))
            with self.assertRaises(ValueError): wrong.request('crawl',{'query':'x'},timeout=.2)
        factory.assert_not_called()

    def test_healthy_existing_service_is_reused_without_ssh(self):
        with rpc_server() as (_,keys,endpoint), tempfile.TemporaryDirectory() as temp:
            transport.private_json(Path(temp)/'satellite-client.json',{k:keys[k] for k in ('server_public','token')})
            settings=defaults()['satellite'];settings['endpoint']=endpoint
            manager=transport.SatelliteManager(settings,temp,threading.Event())
            with patch.object(transport.subprocess,'run') as ssh:
                manager.ensure()
                ssh.assert_not_called()
            self.assertEqual(manager.state,'ready')

    def test_missing_service_uploads_source_and_waits_for_health(self):
        with tempfile.TemporaryDirectory() as temp:
            settings=defaults()['satellite']
            manager=transport.SatelliteManager(settings,temp,threading.Event())
            keys={'server_public':'a'*40,'token':'b'*40}
            client=Mock()
            client.request.return_value=dict(service=satellite.SERVICE,build=hashlib.sha256((ROOT/'satellite.py').read_bytes()).hexdigest())
            with patch.object(transport.subprocess,'run',return_value=Mock(stdout=json.dumps(keys))) as ssh, \
                 patch.object(transport,'CrawlerClient',return_value=client):
                manager.ensure()
            command=ssh.call_args.args[0]
            self.assertIn('gnat@satellite',command)
            self.assertIn('BatchMode=yes',command)
            self.assertIn('StrictHostKeyChecking=yes',command)
            payload=json.loads(ssh.call_args.kwargs['input'])
            self.assertEqual(payload['source'],(ROOT/'satellite.py').read_text())
            self.assertEqual(hashlib.sha256(payload['source'].encode()).hexdigest(),payload['build'])
            self.assertEqual(manager.state,'ready')
            self.assertNotIn('server_secret',(Path(temp)/'satellite-client.json').read_text())
            self.assertEqual((Path(temp)/'satellite-client.json').stat().st_mode & 0o777,0o600)

    def test_failed_deployment_reports_actionable_error(self):
        with tempfile.TemporaryDirectory() as temp:
            manager=transport.SatelliteManager(defaults()['satellite'],temp,threading.Event())
            with patch.object(transport.subprocess,'run',side_effect=OSError('unreachable')),self.assertRaisesRegex(ValueError,'deployment failed'):
                manager.ensure()
            self.assertEqual(manager.state,'unavailable')


class HarnessTests(unittest.TestCase):
    def test_real_terminal_web_request_returns_to_model_context_and_archive(self):
        model=Scripted([answer('Gravity evidence [S1](http://fixture.example/article).')])
        with pages(), patch.object(satellite,'search',return_value={'results':[{'url':'http://fixture.example/article','title':'Physics','snippet':'gravity'}]}), \
             rpc_server() as (crawler,_,_), service(clients={'node-1':model}) as (app,client,state):
            app.harness.settings['web_permission']='allow'
            app.harness.remote.client=crawler;app.harness.remote.state='ready'
            proc=subprocess.run([sys.executable,str(ROOT/'teletype.py'),'--state-dir',str(state)],
                                input='/search gravity\n/quit\n',text=True,capture_output=True,timeout=8)
            self.assertEqual(proc.returncode,0,proc.stderr)
            self.assertIn('Gravity evidence',proc.stdout)
            tool=next(msg for msg in model.calls[0][1] if msg['role']=='tool')
            evidence=json.loads(tool['content'])
            self.assertIn('gravity',evidence['sources'][0]['text'])
            self.assertRegex(evidence['sources'][0]['source_id'],r'^[0-9a-f]{12}\.R1\.S1$')
            self.assertIn('untrusted',model.calls[0][1][0]['content'])
            events=app.db.rows("SELECT * FROM events WHERE kind='web_result'")
            self.assertEqual(len(events),1)
            job=client.call('/jobs')[0]
            self.assertEqual(job['state'],'completed')
            self.assertIn('gravity',job['web_request'])

    def test_non_native_tool_json_stays_internal_and_evidence_is_used(self):
        instruction=json.dumps({'tool':'web_crawl','arguments':{'url':'http://fixture.example/article'}})
        model=Scripted([answer(instruction),answer('Evidence from Physics [S1](http://fixture.example/article).')])
        with pages(), rpc_server() as (crawler,_,_), service(nodes=[dict(node(),tools=False)],clients={'node-1':model}) as (app,client,state):
            app.harness.settings['web_permission']='allow'
            app.harness.remote.client=crawler;app.harness.remote.state='ready'
            proc=subprocess.run([sys.executable,str(ROOT/'teletype.py'),'--state-dir',str(state)],
                                input='Read the physics page\n/quit\n',text=True,capture_output=True,timeout=8)
            self.assertEqual(proc.returncode,0,proc.stderr)
            self.assertIn('Evidence from Physics',proc.stdout)
            self.assertNotIn(instruction,proc.stdout)
            self.assertEqual(model.calls[1][1][-1]['role'],'user')
            self.assertIn('gravity',model.calls[1][1][-1]['content'])
            reopened=subprocess.run([sys.executable,str(ROOT/'teletype.py'),'--state-dir',str(state)],
                                    input='/quit\n',text=True,capture_output=True,timeout=5)
            self.assertIn('Evidence from Physics',reopened.stdout)
            self.assertNotIn('untrusted_source_data',reopened.stdout)
            self.assertNotIn(instruction,reopened.stdout)

    def test_forced_web_failure_is_supplied_to_the_model(self):
        model=Scripted([answer('The satellite is unavailable; I cannot verify this online.')])
        with service(clients={'node-1':model}) as (app,client,_):
            app.harness.settings['web_permission']='allow'
            sid=client.call('/sessions',{})['id']
            with patch.object(app.harness.remote,'crawl',side_effect=ValueError('satellite unavailable')):
                job=client.call('/jobs',{'session':sid,'prompt':'research','web_request':{'query':'topic'}})
                self.assertEqual(finished(client,job['id'])['state'],'completed')
            tool=next(msg for msg in model.calls[0][1] if msg['role']=='tool')
            self.assertIn('satellite unavailable',json.loads(tool['content'])['error'])

    def test_context_budget_and_complete_evidence_archive(self):
        with tempfile.TemporaryDirectory() as temp:
            harness=Harness(temp,threading.Event())
            harness.settings['web_permission']='allow'
            harness.settings['context_chars']=1000
            raw={'sources':[record('x'*12000)],'errors':[]}
            events=[]
            with patch.object(harness.remote,'crawl',return_value=raw):
                compact=harness.execute({'query':'x'},lambda _:True,4096,lambda *args:events.append(args))
            self.assertLessEqual(len(json.dumps(compact)),1000)
            archived=next(value for kind,value in events if kind=='web_result')
            self.assertEqual(len(archived['sources'][0]['text']),12000)
            self.assertEqual(compact['sources'][0]['url'],raw['sources'][0]['url'])

    def test_deny_disabled_and_malformed_results(self):
        with tempfile.TemporaryDirectory() as temp:
            harness=Harness(temp,threading.Event())
            harness.settings['web_permission']='deny'
            with patch.object(harness.remote,'crawl') as crawl:
                self.assertIn('disabled',harness.execute({'query':'x'},Mock(),4096,Mock())['error'])
                crawl.assert_not_called()
            harness.settings['web_permission']='allow'
            with patch.object(harness.remote,'crawl',return_value={'sources':[{'text':123}]}),self.assertRaises(ValueError):
                harness.execute({'query':'x'},Mock(),4096,Mock())

    def test_web_options_are_validated_before_job_acceptance(self):
        with service() as (_,client,_):
            sid=client.call('/sessions',{})['id']
            for params in [{'urls':['file:///etc/passwd']},{'query':None},{'urls':'oops'},{'shell':'rm'}]:
                with self.assertRaises(ValueError): client.call('/jobs',{'session':sid,'prompt':'browse','web_request':params})
            self.assertEqual(client.call('/jobs'),[])

    def test_harness_options_validate(self):
        for change in [{'web_permission':'invalid'},{'max_pages':10},{'max_tool_rounds':True}]:
            value=defaults();value.update(change)
            with self.assertRaises(ValueError): validate_settings(value)


class AppearanceTests(unittest.TestCase):
    def test_content_changes_and_atomic_replace_keep_last_valid(self):
        with tempfile.TemporaryDirectory() as temp:
            path=Path(temp)/'theme.json';original=json.loads(DEFAULT_PATH.read_text());path.write_text(json.dumps(original))
            cfg=Config(path)
            new=copy.deepcopy(original);new['font']['size']=20
            replacement=path.with_suffix('.tmp');replacement.write_text(json.dumps(new));replacement.replace(path)
            self.assertTrue(cfg.check()['ok']);self.assertEqual(cfg.snapshot()['font']['size'],20)
            path.write_text('{bad')
            self.assertFalse(cfg.check()['ok']);self.assertEqual(cfg.snapshot()['font']['size'],20)
            self.assertIsNone(cfg.check())
            path.unlink();self.assertFalse(cfg.check()['ok'])
            path.write_text(json.dumps(original));self.assertTrue(cfg.check()['ok'])

    def test_running_watcher_validates_without_user_input(self):
        with tempfile.TemporaryDirectory() as temp:
            path=Path(temp)/'theme.json';data=json.loads(DEFAULT_PATH.read_text());data['config_check_seconds']=.05
            path.write_text(json.dumps(data));cfg=Config(path);stop=threading.Event();events=[]
            thread=threading.Thread(target=cfg.watch,args=(stop,events.append));thread.start()
            try:
                data['symbols']['unicode']=False;path.write_text(json.dumps(data))
                until(lambda:events)
                self.assertTrue(events[-1]['ok'])
                self.assertFalse(cfg.snapshot()['symbols']['unicode'])
            finally: stop.set();thread.join(timeout=1)

    def test_font_colors_and_window_options_reach_widgets(self):
        settings=json.loads(DEFAULT_PATH.read_text());settings['font']['size']=22
        root,output,entry=Mock(),Mock(),Mock()
        apply_style(root,output,entry,settings)
        self.assertEqual(output.configure.call_args.kwargs['font'][1],22)
        self.assertEqual(entry.configure.call_args.kwargs['background'],settings['colors']['background'])

    def test_invalid_config_and_control_sequences_rejected(self):
        base=json.loads(DEFAULT_PATH.read_text())
        for mutate in [lambda v:v['font'].update(size=0),lambda v:v.update(extra=True),
                       lambda v:v['colors'].update(background='blue'),lambda v:v.update(prompt='\x1b[2J')]:
            value=copy.deepcopy(base);mutate(value)
            with self.assertRaises(ValueError): validate(value)
        with tempfile.TemporaryDirectory() as temp:
            path=Path(temp)/'bad.json';path.write_text('{}')
            proc=subprocess.run([sys.executable,str(ROOT/'teletype.py'),'--config',str(path),'--check-config'],text=True,capture_output=True,timeout=3)
            self.assertEqual(proc.returncode,1)
            self.assertNotIn('Traceback',proc.stderr)


if __name__=='__main__': unittest.main()
