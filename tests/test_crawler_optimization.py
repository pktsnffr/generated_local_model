"""Bounded crawler reuse, documentation fidelity and transport recovery."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import io
import json
from pathlib import Path
import socket
import tempfile
import threading
import time
import unittest
from unittest.mock import Mock, patch
from urllib.parse import urlsplit

import crawler_transport as transport
import satellite
from tests.test_crawler_harness import pages


@contextmanager
def counted_http(module=satellite, content_type='text/html', status=200):
    """Exercise URL validation/download paths without using an external network."""
    requests=[]
    class Response:
        def __init__(self,path):
            self.status=status
            self.body=io.BytesIO(b'User-agent: *\nAllow: /\n' if path=='/robots.txt' else b'<main>A documentation page.</main>')
        def getheaders(self):return [('Content-Type',content_type)]
        def read1(self,size):return self.body.read(size)
    class Connection:
        sock=None
        def __init__(self,*args,**kwargs):pass
        def request(self,method,path,headers):self.path=path;requests.append(path)
        def getresponse(self):return Response(self.path)
        def close(self):pass
    with patch.object(module.socket,'getaddrinfo',return_value=[
            (socket.AF_INET,socket.SOCK_STREAM,socket.IPPROTO_TCP,'',('8.8.8.8',80))]) as dns, \
         patch.object(module.http.client,'HTTPConnection',Connection):
        yield requests,dns


def run_document_requests(module=satellite,count=3):
    rpc=module.RPC({'token':'fixture-secret'})
    with counted_http(module) as (requests,dns):
        for i in range(count):
            result=rpc.handle(dict(version=1,request_id='request-'+str(i),token='fixture-secret',
                operation='crawl',params={'urls':['http://docs.example/guide']}))
            if not result['ok']:raise AssertionError(result)
    return {'http_requests':len(requests),'robots_requests':requests.count('/robots.txt'),
            'dns_resolutions':dns.call_count}


class CrawlerOptimizationTests(unittest.TestCase):
    def test_same_origin_rpc_reads_reuse_robots_and_resolve_each_page_once(self):
        self.assertEqual(run_document_requests(),dict(http_requests=4,robots_requests=1,dns_resolutions=3))

    def test_real_http_robots_cache_is_shared_across_rpc_calls(self):
        rpc=satellite.RPC({'token':'fixture-secret'})
        with pages() as requests:
            for i,path in enumerate(('/article','/next','/article')):
                result=rpc.handle(dict(version=1,request_id='request-'+str(i),token='fixture-secret',
                    operation='crawl',params={'urls':['http://fixture.example'+path]}))
                self.assertTrue(result['ok']);self.assertTrue(result['data']['sources'])
        self.assertEqual([path for path,_ in requests].count('/robots.txt'),1)
        self.assertEqual(len(requests),4)

    def test_robots_cache_expires_and_has_a_fixed_entry_bound(self):
        clock=[0.];cache=satellite.RobotsCache(ttl=10,max_entries=2,clock=lambda:clock[0])
        calls=[]
        def load(origin):calls.append(origin);return None
        deadline=time.monotonic()+2
        for origin in ('a','a','b','c','c'):
            self.assertIsNone(cache.get(origin,lambda:load(origin),deadline))
        self.assertEqual(calls,['a','b','c'])
        self.assertLessEqual(len(cache.entries),2)
        clock[0]=11
        cache.get('c',lambda:load('c'),deadline)
        self.assertEqual(calls,['a','b','c','c'])

    def test_simultaneous_origin_reads_fetch_robots_once(self):
        cache=satellite.RobotsCache();entered=threading.Event();release=threading.Event();loads=[]
        def load():
            loads.append(True);entered.set();release.wait(2);return None
        with ThreadPoolExecutor(max_workers=4) as pool:
            tasks=[pool.submit(cache.get,'https://docs.example',load,time.monotonic()+3) for _ in range(4)]
            self.assertTrue(entered.wait(1));release.set()
            self.assertEqual([task.result() for task in tasks],[None]*4)
        self.assertEqual(len(loads),1)

    def test_resolved_addresses_cannot_be_reused_for_another_origin(self):
        checked=(urlsplit('http://docs.example/start'),'8.8.8.8',80)
        with self.assertRaisesRegex(ValueError,'does not match'):
            satellite.download('http://different.example/start',time.monotonic()+1,resolved=checked)

    def test_documentation_structure_and_code_indentation_are_preserved(self):
        doc=satellite.Document('https://docs.example/')
        doc.feed('<main><h1>Install</h1><p>Use <b>these</b> steps.</p>'
                 '<pre>if ready:\n    run()\n    save()\n</pre>'
                 '<table><tr><th>Model</th><th>Speed</th></tr><tr><td>A</td><td>42</td></tr></table>'
                 '<a href="/guide#install">Install</a><a href="/guide#config">Config</a></main>')
        self.assertIn('Use these steps.',doc.text())
        self.assertIn('if ready:\n    run()\n    save()',doc.text())
        self.assertIn('Install\n',doc.text())
        self.assertIn('Model\tSpeed',doc.text());self.assertIn('A\t42',doc.text())
        self.assertEqual(doc.links,['https://docs.example/guide'])

    def test_void_html_elements_do_not_swallow_search_results(self):
        for close in ('>','/>'):
            with self.subTest(close=close):
                doc=satellite.SearchHTML()
                doc.feed('<a class="result__a" href="https://docs.example/"><img src="x"'+close+'Docs<br'+close+'Guide</a>'
                         '<a class="result__snippet">An installation guide.</a>')
                self.assertEqual(len(doc.results),1)
                self.assertIn('Docs',doc.results[0]['title'])
                self.assertIn('installation',doc.results[0]['snippet'])

    def test_unsupported_or_error_responses_do_not_read_the_body(self):
        response=Mock(status=200);response.getheaders.return_value=[('Content-Type','application/pdf')]
        connection=Mock();connection.getresponse.return_value=response
        with patch.object(satellite,'public_address',return_value=(urlsplit('http://docs.example'),'8.8.8.8',80)), \
             patch.object(satellite.http.client,'HTTPConnection',return_value=connection):
            result=satellite.download('http://docs.example',time.monotonic()+1,content_types={'text/html'})
        self.assertEqual(result[2],b'');response.read1.assert_not_called();connection.close.assert_called_once()

    def test_search_obeys_crawl_deadline_while_reading_chunks(self):
        clock=[0.]
        class Response:
            status=200
            def __enter__(self):return self
            def __exit__(self,*args):pass
            def read(self,size):raise AssertionError('Use bounded chunks')
            def read1(self,size):clock[0]=2;return b'partial search body'
        opener=Mock();opener.open.return_value=Response()
        with patch.object(satellite.time,'monotonic',side_effect=lambda:clock[0]):
            with self.assertRaisesRegex(ValueError,'deadline'):
                satellite.search('documentation',opener,deadline=1)
        self.assertEqual(opener.open.call_args.kwargs['timeout'],1)

    def test_deadline_reports_pages_that_were_not_attempted(self):
        clock=[0.]
        class Slow(satellite.Crawler):
            def page(self,url,source_id,max_chars,deadline):
                clock[0]=46
                return {'url':url,'text':'One source','source_id':source_id}
        with patch.object(satellite.time,'monotonic',side_effect=lambda:clock[0]):
            result=Slow().crawl({'urls':['https://docs.example/a','https://docs.example/b']})
        self.assertEqual(len(result['sources']),1)
        self.assertEqual(result['errors'][0]['url'],'https://docs.example/b')
        self.assertIn('deadline',result['errors'][0]['error'])


class TransportOptimizationTests(unittest.TestCase):
    def test_atomic_json_writers_do_not_share_temporary_names(self):
        with tempfile.TemporaryDirectory() as temp:
            path=Path(temp)/'settings.json';values=[{'writer':i,'text':'é'*(i+1)} for i in range(40)]
            with ThreadPoolExecutor(max_workers=8) as pool:
                list(pool.map(lambda value:transport.private_json(path,value),values))
            self.assertIn(json.loads(path.read_text()),values)
            self.assertEqual(list(Path(temp).glob('*.tmp')),[])
            self.assertTrue(path.read_text().endswith('\n'))

    def test_failed_json_encoding_preserves_the_previous_file(self):
        with tempfile.TemporaryDirectory() as temp:
            path=Path(temp)/'settings.json';transport.private_json(path,{'valid':True})
            with self.assertRaises(TypeError):transport.private_json(path,{'invalid':object()})
            self.assertEqual(json.loads(path.read_text()),{'valid':True})
            self.assertEqual(list(Path(temp).glob('*.tmp')),[])

    def test_transport_failure_invalidates_status_without_repeating_the_crawl(self):
        with tempfile.TemporaryDirectory() as temp:
            manager=transport.SatelliteManager({'endpoint':'tcp://satellite:5557','timeout_seconds':1},temp,threading.Event())
            old=Mock();old.request.side_effect=transport.CrawlerCommunicationError('connection lost')
            manager.client=old;manager.state='ready'
            with self.assertRaisesRegex(ValueError,'connection lost'):manager.crawl({'query':'docs'})
            self.assertEqual(manager.state,'unavailable');old.request.assert_called_once()
            recovered=Mock();recovered.request.return_value={'sources':[]}
            with patch.object(manager,'ensure',return_value=recovered) as ensure:
                self.assertEqual(manager.crawl({'query':'docs'}),{'sources':[]})
                ensure.assert_called_once();recovered.request.assert_called_once()

    def test_ordinary_crawl_failure_does_not_mark_healthy_transport_unavailable(self):
        with tempfile.TemporaryDirectory() as temp:
            manager=transport.SatelliteManager({'endpoint':'tcp://satellite:5557','timeout_seconds':1},temp,threading.Event())
            manager.client=Mock();manager.client.request.side_effect=ValueError('provider refused the request');manager.state='ready'
            with self.assertRaisesRegex(ValueError,'provider refused'):manager.crawl({'query':'docs'})
            self.assertEqual(manager.state,'ready')


if __name__=='__main__':unittest.main()
