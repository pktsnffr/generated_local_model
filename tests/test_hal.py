"""Integration and resource scheduling checks; no external network or models."""
from contextlib import contextmanager
import io
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import Mock, patch
from urllib import error, request

import halServer as hal
import satellite
import teletype
from tests.test_ollama_protocol import ollama_server, ndjson

ROOT = Path(__file__).resolve().parents[1]


def node(name='node-1', role='Master'):
    return dict(id=name, role=role, model='fixture:latest', devices=[], tools=True)


class Scripted:
    def __init__(self, scripts):
        self.scripts = iter(scripts)
        self.calls = []

    def stream(self, model, messages, context=4096, tools=None):
        self.calls.append((model, messages, tools))
        script = next(self.scripts)
        if isinstance(script, Exception):
            raise script
        yield from script


def answer(text):
    return [{"message": {"content": text}, "done": True}]


def call(name, **kwargs):
    return [{"message": {"content": "", "tool_calls": [{"function": {"name": name, "arguments": kwargs}}]}, "done": True}]


@contextmanager
def service(nodes=None, clients=None, path=None, approval_timeout=1):
    with tempfile.TemporaryDirectory() as temp:
        state = Path(path or temp)
        config = dict(demo=True, mode='fixture', context=4096, nodes=nodes or [node()], approval_timeout=approval_timeout)
        workers = hal.Workers(config, state)
        workers.clients = clients or {'node-1': Scripted([answer('Hello from fixture')])}
        workers.locks = {n['id']: threading.Lock() for n in config['nodes']}
        app = hal.Hal(config, state, workers)
        server = hal.HalHTTP(('127.0.0.1', 0), hal.handler_for(app, hal.ensure_token(state)))
        hal.atomic_json(state / 'connection.json', {'url': f'http://127.0.0.1:{server.server_port}'})
        thread = threading.Thread(target=server.serve_forever, kwargs={'poll_interval': .01}, daemon=True)
        thread.start()
        try:
            yield app, teletype.Client(state), state
        finally:
            server.shutdown()
            server.server_close()
            app.close()
            thread.join(timeout=2)


def until(predicate, timeout=3):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = predicate()
        if value:
            return value
        time.sleep(.01)
    raise AssertionError('Timed out waiting for condition')


def finished(client, jid):
    return until(lambda: (job if (job := client.call('/jobs/' + jid))['state'] not in hal.ACTIVE else None))


class ResourceTests(unittest.TestCase):
    def setUp(self):
        self.resources = dict(cpu_formats=hal.FLOAT_TYPES + hal.BASIC_QUANTS,
                              ram_available_bytes=64*hal.GIB, disk_free_bytes=100*hal.GIB)
        self.gpu = dict(id='GPU-0', index='0', vendor='nvidia', free_bytes=12*hal.GIB, formats=['F16'])
        self.model = dict(size_bytes=4e9, quantization='Q4_K_M', format='gguf')

    def test_quantization_unknown_and_unsupported_are_hidden(self):
        self.assertFalse(hal.model_fits(self.model, self.resources, [self.gpu]))
        self.gpu['formats'].append('Q4_K_M')
        self.assertTrue(hal.model_fits(self.model, self.resources, [self.gpu]))
        self.assertFalse(hal.model_fits(dict(self.model, quantization='UNKNOWN'), self.resources, [self.gpu]))
        self.assertFalse(hal.model_fits(dict(self.model, format='mlx'), self.resources, [self.gpu]))

    def test_memory_context_and_disk_are_reserved(self):
        self.gpu['formats'].append('Q4_K_M')
        self.assertFalse(hal.model_fits(dict(self.model, size_bytes=11*hal.GIB), self.resources, [self.gpu]))
        self.assertFalse(hal.model_fits(self.model, self.resources, [self.gpu], context=100000))
        self.assertFalse(hal.model_fits(self.model, dict(self.resources, disk_free_bytes=100), [self.gpu]))

    def test_spanning_requires_all_cards_support_format(self):
        self.gpu['formats'].append('Q4_K_M')
        other = dict(self.gpu, id='GPU-1', formats=['F16'])
        self.assertFalse(hal.model_fits(self.model, self.resources, [self.gpu, other]))
        other['formats'].append('Q4_K_M')
        self.assertTrue(hal.model_fits(dict(self.model, size_bytes=14*hal.GIB), self.resources, [self.gpu, other]))

    def test_worker_pinning_and_spread(self):
        with tempfile.TemporaryDirectory() as temp:
            n = dict(node(), host='http://127.0.0.1:11500', devices=[self.gpu, dict(self.gpu, id='GPU-1')])
            env = hal.worker_environment(n, temp)
            self.assertEqual(env['CUDA_VISIBLE_DEVICES'], 'GPU-0,GPU-1')
            self.assertEqual(env['OLLAMA_SCHED_SPREAD'], '1')
            self.assertEqual(env['OLLAMA_NO_CLOUD'], '1')
            n['devices'] = []
            self.assertEqual(hal.worker_environment(n, temp)['CUDA_VISIBLE_DEVICES'], '-1')

    def test_nvidia_detection_hides_old_driver(self):
        text = '0, GPU-a, RTX, 24576, 23000, 8.6, 550.90\n1, GPU-b, old, 4096, 4000, 5.2, 550.90\n'
        with tempfile.TemporaryDirectory() as temp, patch.object(hal, 'run_probe', return_value=text):
            found = hal.detect_resources(temp)['gpus']
        nvidia = [g for g in found if g['vendor'] == 'nvidia']
        self.assertIn('Q4_K_M', nvidia[0]['formats'])
        self.assertEqual(nvidia[1]['formats'], [])

    def test_quantization_tags(self):
        for name, expected in [('qwen3:8b-q4_K_M','Q4_K_M'),('gemma4:12b-it-bf16','BF16'),('qwen3:8b-fp16','F16'),('foo:latest','UNKNOWN')]:
            self.assertEqual(hal.quantization(name), expected)

    def test_runtime_stream_persists_tools_and_done(self):
        events = ndjson(*call('web_search', query='example'))
        with ollama_server(responses=[(200, events)]) as server:
            result = list(hal.RuntimeClient(server['host']).stream('alpha', [], tools=[hal.SEARCH_TOOL]))
            self.assertEqual(result[0]['message']['tool_calls'][0]['function']['name'], 'web_search')
            self.assertEqual(server['requests'][0][2]['keep_alive'], -1)

    def test_cpu_runtime_explicitly_disables_gpu(self):
        with ollama_server() as server:
            list(hal.RuntimeClient(server['host'], force_cpu=True).stream('alpha', []))
            self.assertEqual(server['requests'][0][2]['options']['num_gpu'], 0)


class WorkerTests(unittest.TestCase):
    def test_three_cards_are_ranked_by_measured_tokens_and_pulled_when_missing(self):
        with tempfile.TemporaryDirectory() as temp:
            nodes = [dict(node(f'node-{i}'), host=f'http://127.0.0.1:{42000+i}',
                     devices=[dict(id=f'GPU-{i}', index=str(i), vendor='nvidia')],
                     size_bytes=1_000_000, quantization='Q4_K_M') for i in range(1,4)]
            config = dict(nodes=nodes, context=4096, mode='independent')
            fakes = {}
            for i, n in enumerate(nodes, 1):
                fake = Mock()
                fake.list_models.return_value = []
                fake.pull_model.return_value = iter([{'status':'success'}])
                def response(path, payload=None, speed=i):
                    if path == '/api/show':
                        return {'details':{'quantization_level':'Q4_K_M'},'capabilities':['completion','tools']}
                    if path == '/api/generate':
                        return {'eval_count':speed*10, 'eval_duration':1_000_000_000}
                    if path == '/api/ps':
                        return {'models':[{'size_vram':1_000_000}]}
                    return {'version':'fixture'}
                fake.json.side_effect = response
                fakes[n['host']] = fake
            proc = Mock()
            proc.poll.return_value = None
            with patch.object(hal.subprocess,'Popen',return_value=proc) as spawn, \
                 patch.object(hal,'RuntimeClient',side_effect=lambda host, **kw:fakes[host]), \
                 patch.object(hal.os,'killpg'):
                workers = hal.Workers(config,temp)
                workers.start()
                workers.close()
            self.assertEqual([n['role'] for n in nodes], ['Slave-2','Slave-1','Master'])
            self.assertEqual([n['tokens_per_second'] for n in nodes], [10,20,30])
            self.assertEqual(spawn.call_count,3)
            for fake in fakes.values(): fake.pull_model.assert_called_once_with('fixture:latest')
            self.assertEqual(json.loads((Path(temp)/'config.json').read_text())['nodes'][2]['role'],'Master')

    def test_existing_weights_do_not_need_free_disk_for_a_second_download(self):
        resources = dict(cpu_formats=['F16'], ram_available_bytes=64*hal.GIB, disk_free_bytes=1)
        model = dict(quantization='F16',size_bytes=2*hal.GIB)
        self.assertFalse(hal.model_fits(model,resources))
        self.assertTrue(hal.model_fits(model,resources,download_required=False))


class ManifestTests(unittest.TestCase):
    def test_new_family_discovery_tag_sizes_and_partial_failure(self):
        library = '<a href="/library/new-model">new</a><a href="/library/broken">bad</a>'
        tags = '<a href="/library/new-model:2b-q4_K_M">tag 1.4GB - 1.9GB Text</a><a href="/library/new-model:cloud">2GB</a>'
        def fetch(url):
            if '/broken/' in url:
                raise OSError('offline')
            return tags if '/tags' in url else library
        with tempfile.TemporaryDirectory() as temp:
            manifest = hal.Manifest(temp)
            original = len(manifest.read()['models'])
            result = manifest.refresh(fetch=fetch)
            new = next(x for x in result['models'] if x['name'].startswith('new-model'))
            self.assertEqual(new['size_bytes'], 1900000000)
            self.assertEqual(new['quantization'], 'Q4_K_M')
            self.assertEqual(len(result['models']), original + 1)
            self.assertIn('offline', result['errors'][0])
            self.assertFalse(result['complete'])

    def test_default_tag_inspection_reads_metadata_without_weights(self):
        digest = 'sha256:' + 'a'*64
        urls = []
        def fetch(url):
            urls.append(url)
            if '/manifests/' in url:
                return json.dumps({'config':{'digest':digest,'size':120},'layers':[{'size':1000,'digest':'never-fetch-weight'}]})
            return json.dumps({'model_format':'gguf','file_type':'Q8_0'})
        model = hal.inspect_registry_model({'name':'new:latest'},fetch)
        self.assertEqual(model['quantization'],'Q8_0')
        self.assertEqual(model['size_bytes'],1000)
        self.assertEqual(len(urls),2)
        self.assertNotIn('never-fetch-weight',str(urls))

    def test_bad_layout_retains_last_good_manifest(self):
        with tempfile.TemporaryDirectory() as temp:
            manifest = hal.Manifest(temp)
            names = manifest.read()['models']
            result = manifest.refresh(fetch=lambda _: '<html>changed</html>')
            self.assertEqual({x['name'] for x in names}, {x['name'] for x in result['models']})
            self.assertTrue(result['errors'])

    def test_library_pagination(self):
        calls = []
        def fetch(url):
            calls.append(url)
            if '/tags' in url:
                return '<a href="/library/test:1b-q8_0">2GB Text</a>'
            if 'page=2' in url:
                return '<a href="/library/test">test</a>'
            return '<a href="/library/test">test</a><a href="/library?page=2">Next</a>'
        with tempfile.TemporaryDirectory() as temp:
            hal.Manifest(temp).refresh(fetch=fetch)
        self.assertIn('https://ollama.com/library?page=2', calls)


class ServiceTests(unittest.TestCase):
    def test_http_auth_and_browser_origin_are_rejected(self):
        with service() as (_, client, path):
            url = json.loads((path/'connection.json').read_text())['url']
            with self.assertRaises(error.HTTPError):
                request.urlopen(url + '/status')
            token = (path/'token').read_text()
            req = request.Request(url + '/status', headers={'Authorization': 'Bearer '+token, 'Origin':'http://evil.example'})
            with self.assertRaises(error.HTTPError):
                request.urlopen(req)
            self.assertEqual(client.call('/status')['service'], 'halServer')

    def test_history_survives_client_and_server_restarts(self):
        with tempfile.TemporaryDirectory() as temp:
            with service(path=temp) as (_, client, state):
                sid = client.call('/sessions', {'title':'persistent'})['id']
                job = client.call('/jobs', {'session':sid,'prompt':'remember this'})
                self.assertEqual(finished(client, job['id'])['state'], 'completed')
                restored = teletype.Client(state).call('/history?session='+sid)
                self.assertEqual([x['content'] for x in restored], ['remember this','Hello from fixture'])
            with service(path=temp) as (_, client, _):
                self.assertEqual(client.call('/history?session='+sid), restored)

    def test_background_task_and_idempotency(self):
        gate = threading.Event()
        class Slow:
            def stream(self, *a, **kw):
                gate.wait(2)
                yield from answer('background done')
        with service(clients={'node-1':Slow()}) as (_, client, _):
            sid = client.call('/sessions', {})['id']
            body = {'session':sid,'prompt':'work','background':True,'request_id':'same-request'}
            job = client.call('/jobs', body)
            self.assertEqual(client.call('/jobs', body)['id'], job['id'])
            self.assertNotEqual(job['session'], sid)
            self.assertEqual(client.call('/history?session='+sid), [])
            gate.set()
            self.assertEqual(finished(client, job['id'])['result'], 'background done')

    def test_same_session_concurrent_turn_is_rejected(self):
        gate = threading.Event()
        class Slow:
            def stream(self, *a, **kw):
                gate.wait(1)
                yield from answer('done')
        with service(clients={'node-1':Slow()}) as (_, client, _):
            sid = client.call('/sessions', {})['id']
            client.call('/jobs', {'session':sid,'prompt':'first'})
            with self.assertRaises(ValueError):
                client.call('/jobs', {'session':sid,'prompt':'second'})
            gate.set()

    def test_stream_failure_is_recorded_and_replayable(self):
        with service(clients={'node-1':Scripted([hal.OllamaError('runner failed')])}) as (_, client, _):
            sid = client.call('/sessions', {})['id']
            job = client.call('/jobs', {'session':sid,'prompt':'hi'})
            done = finished(client, job['id'])
            self.assertEqual(done['state'], 'failed')
            self.assertIn('runner failed', done['error'])
            self.assertEqual(client.call('/events?job='+job['id'])[-1]['kind'], 'failed')

    def test_web_search_waits_for_permission_then_only_uses_satellite(self):
        client_model = Scripted([call('web_search', query='new models'), answer('sources received')])
        with patch.object(hal, 'satellite_search', return_value={'results':[{'title':'source'}]}) as proxy:
            with service(clients={'node-1':client_model}) as (_, client, _):
                sid = client.call('/sessions', {})['id']
                job = client.call('/jobs', {'session':sid,'prompt':'search'})
                approval = until(lambda: client.call('/status')['approvals'])[0]
                proxy.assert_not_called()
                client.call('/approval', {'id':approval['id'],'decision':'approved'})
                self.assertEqual(finished(client, job['id'])['result'], 'sources received')
                proxy.assert_called_once_with('new models')
                self.assertEqual(client_model.calls[1][1][-1]['role'], 'tool')

    def test_denial_and_expiry_never_contact_satellite(self):
        for decision in ('denied', 'expired'):
            with self.subTest(decision=decision), patch.object(hal, 'satellite_search') as proxy:
                model = Scripted([call('web_search', query='test'), answer('offline answer')])
                with service(clients={'node-1':model}, approval_timeout=.15) as (_, client, _):
                    sid = client.call('/sessions', {})['id']
                    job = client.call('/jobs', {'session':sid,'prompt':'hi'})
                    approval = until(lambda: client.call('/status')['approvals'])[0]
                    if decision == 'denied':
                        client.call('/approval', {'id':approval['id'],'decision':decision})
                    self.assertEqual(finished(client, job['id'])['state'], 'completed')
                    proxy.assert_not_called()

    def test_master_delegates_to_slave_and_keeps_both_logs(self):
        master = Scripted([call('delegate', node='node-2', task='Check arithmetic'), answer('combined answer')])
        slave = Scripted([answer('arithmetic checked')])
        with service(nodes=[node(),node('node-2','Slave-1')], clients={'node-1':master,'node-2':slave}) as (_, client, _):
            sid = client.call('/sessions', {})['id']
            job = client.call('/jobs', {'session':sid,'prompt':'reason'})
            self.assertEqual(finished(client, job['id'])['result'], 'combined answer')
            jobs = client.call('/jobs')
            self.assertEqual(len(jobs), 2)
            child = next(j for j in jobs if j['id'] != job['id'])
            self.assertEqual(child['node'], 'node-2')
            self.assertEqual(child['result'], 'arithmetic checked')
            self.assertNotIn('delegate', str(slave.calls[0][2]))
            self.assertNotIn('tool_calls', str(slave.calls[0][1]))

    def test_queued_master_tasks_do_not_starve_delegation(self):
        gate = threading.Event()
        class Master:
            def __init__(self): self.calls = 0
            def stream(self, *args, **kwargs):
                self.calls += 1
                if self.calls == 1:
                    gate.wait(2)
                    yield from call('delegate',node='node-2',task='independent check')
                else:
                    yield from answer('done')
        with service(nodes=[node(),node('node-2','Slave-1')],
                     clients={'node-1':Master(),'node-2':Scripted([answer('checked')])}) as (_,client,_):
            sid = client.call('/sessions',{})['id']
            jobs = [client.call('/jobs',{'session':sid,'prompt':f'task {i}','background':True}) for i in range(10)]
            gate.set()
            self.assertEqual(finished(client,jobs[0]['id'])['state'],'completed')
            self.assertEqual(finished(client,jobs[-1]['id'])['state'],'completed')

    def test_text_protocol_can_request_tools_without_native_tool_support(self):
        n = dict(node(), tools=False)
        model = Scripted([answer(json.dumps({'tool':'web_search','arguments':{'query':'test'}})),answer('permission declined')])
        with service(nodes=[n], clients={'node-1':model}) as (_, client, _):
            sid = client.call('/sessions', {})['id']
            job = client.call('/jobs', {'session':sid,'prompt':'search'})
            approval = until(lambda: client.call('/status')['approvals'])[0]
            client.call('/approval', {'id':approval['id'],'decision':'denied'})
            self.assertEqual(finished(client, job['id'])['state'], 'completed')
            self.assertEqual(model.calls[1][1][-1]['role'], 'user')

    def test_recent_history_limit(self):
        with service() as (app, client, _):
            sid = app.session()
            for i in range(5): app.db.message(sid, {'role':'user','content':str(i)})
            self.assertEqual([x['content'] for x in client.call('/history?session='+sid+'&limit=2')], ['3','4'])

    def test_real_frontend_process_reconnects_without_inference_request(self):
        with service() as (_, client, state):
            def tty(text):
                return subprocess.run([sys.executable, str(ROOT/'teletype.py'), '--state-dir',str(state)],
                                      input=text, text=True,capture_output=True,timeout=5)
            first = tty('Hello mainframe\n/quit\n')
            self.assertEqual(first.returncode, 0, first.stderr)
            start = time.monotonic()
            second = tty('/quit\n')
            self.assertLess(time.monotonic()-start, 2)
            self.assertIn('Hello mainframe', second.stdout)
            self.assertIn('Hello from fixture', second.stdout)
            self.assertEqual(len(client.call('/jobs')), 1)

    def test_pending_jobs_mark_interrupted_on_restart(self):
        with tempfile.TemporaryDirectory() as temp:
            db = hal.Store(Path(temp)/'hal.sqlite3')
            db.execute("INSERT INTO jobs(id,state) VALUES('old','running')")
            reopened = hal.Store(Path(temp)/'hal.sqlite3')
            self.assertEqual(reopened.rows('SELECT state FROM jobs')[0]['state'], 'interrupted')


class SatelliteTests(unittest.TestCase):
    def test_search_has_no_forwarded_identity_or_arbitrary_url(self):
        body = b'<a class="result__a" href="https://example.org">Example</a><a class="result__snippet">A source</a>'
        response = Mock(status=200)
        response.read.return_value = body
        response.__enter__ = Mock(return_value=response)
        response.__exit__ = Mock(return_value=False)
        opener = Mock()
        opener.open.return_value = response
        with patch.dict('os.environ', {}, clear=True):
            found = satellite.search('test query', opener)
        sent = opener.open.call_args.args[0]
        self.assertEqual(found['egress'], 'satellite')
        self.assertEqual(found['results'][0]['snippet'], 'A source')
        self.assertEqual(parse_host(sent.full_url), 'html.duckduckgo.com')
        self.assertNotIn('Forwarded', str(sent.header_items()))

    def test_ssh_transport_is_batch_strict_and_on_demand(self):
        result = Mock(stdout='{"results": []}')
        with patch.object(hal.subprocess, 'run', return_value=result) as run:
            self.assertEqual(hal.satellite_search('test')['results'], [])
        argv = run.call_args.args[0]
        self.assertIn('gnat@satellite', argv)
        self.assertIn('BatchMode=yes', argv)
        self.assertIn('StrictHostKeyChecking=yes', argv)
        self.assertEqual(json.loads(run.call_args.kwargs['input'])['query'], 'test')

    def test_satellite_rejects_arbitrary_fetch_operation(self):
        proc = subprocess.run([sys.executable,str(ROOT/'satellite.py'),'--stdio'],
                              input='{"operation":"fetch","query":"http://localhost"}',text=True,capture_output=True,timeout=3)
        self.assertEqual(proc.returncode, 1)
        self.assertIn('Only', json.loads(proc.stdout)['error'])

    def test_escape_sequences_removed_from_model_output(self):
        self.assertNotIn('\x1b', teletype.display_text('\x1b]52;clipboard\x07'))
        self.assertEqual(teletype.display_text('hello\nthere'), 'hello\nthere')


def parse_host(url):
    from urllib.parse import urlsplit
    return urlsplit(url).hostname


if __name__ == '__main__':
    unittest.main()
