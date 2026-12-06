"""Reconnect caches, artifact integrity and bounded, ordered terminal rendering."""
from collections import Counter
import hashlib
import io
import json
import os
from pathlib import Path
import queue
import tempfile
import unittest
from unittest.mock import Mock, patch
from urllib.error import HTTPError

from PIL import Image
from teletype import (Client, Terminal, append_window_text, artifact_filename,
                      drain_render_events, is_image_artifact, upload_filetypes,
                      submit_composer, take_composer)
from teletype_config import Config, DEFAULT_PATH, printable, validate


def response(data):
    return io.BytesIO(data)


def connection(state,port=1234,token='secret'):
    (state/'connection.json').write_text(json.dumps({'url':f'http://127.0.0.1:{port}'}))
    (state/'token').write_text(token)


class ConnectionTests(unittest.TestCase):
    def test_printable_preserves_visible_text_and_layout_without_terminal_controls(self):
        controls=''.join(chr(i) for i in (*range(9),*range(11,32),*range(127,160)))
        self.assertEqual(printable('Café\t図\n'+controls,{'symbols':{'unicode':True}}),'Café\t図\n')
        self.assertEqual(printable('Café\t図\n'+controls,{'symbols':{'unicode':False}}),'Cafe\t?\n')

    def test_unchanged_credentials_are_read_once_and_atomic_restart_is_detected(self):
        with tempfile.TemporaryDirectory() as temp:
            state=Path(temp);connection(state);client=Client(state)
            client.opener.open=Mock(side_effect=lambda *a,**k:response(b'{}'))
            original=Path.read_text;reads=[]
            def read(path,*args,**kwargs):
                reads.append(path.name)
                return original(path,*args,**kwargs)
            with patch.object(Path,'read_text',read):
                for _ in range(20):client.call('/status')
                self.assertEqual(Counter(reads),Counter({'connection.json':1,'token':1}))
                old=(state/'connection.json').stat()
                replacement=state/'replacement.json'
                replacement.write_text(json.dumps({'url':'http://127.0.0.1:5678'}))
                os.utime(replacement,ns=(old.st_atime_ns,old.st_mtime_ns))
                replacement.replace(state/'connection.json')
                (state/'token').write_text('newkey')
                client.call('/status')
                self.assertEqual(Counter(reads),Counter({'connection.json':2,'token':2}))
                req=client.opener.open.call_args.args[0]
                self.assertIn(':5678/status',req.full_url)
                self.assertEqual(req.headers['Authorization'],'Bearer newkey')

    def test_token_rotation_during_request_retries_once(self):
        with tempfile.TemporaryDirectory() as temp:
            state=Path(temp);connection(state);client=Client(state);requests=[]
            def request(req,**kwargs):
                requests.append(req)
                if len(requests)==1:
                    (state/'token').write_text('rotated')
                    raise HTTPError(req.full_url,401,'Unauthorized',{},response(b'{}'))
                return response(b'{"ready":true}')
            client.opener.open=Mock(side_effect=request)
            self.assertTrue(client.call('/status')['ready'])
            self.assertEqual(len(requests),2)
            self.assertEqual(requests[1].headers['Authorization'],'Bearer rotated')

    def test_non_loopback_connection_is_rejected_before_request(self):
        with tempfile.TemporaryDirectory() as temp:
            state=Path(temp);connection(state);client=Client(state)
            (state/'connection.json').write_text('{"url":"https://outside.example"}')
            client.opener.open=Mock()
            with self.assertRaisesRegex(ValueError,'loopback'):client.call('/status')
            client.opener.open.assert_not_called()


class ArtifactDownloadTests(unittest.TestCase):
    def test_file_cache_checks_digest_and_replaces_modified_copy(self):
        body=b'project,revenue\nalpha,42\n'
        metadata={'size_bytes':len(body),'sha256':hashlib.sha256(body).hexdigest()}
        with tempfile.TemporaryDirectory() as temp:
            state=Path(temp);client=Client(state);target=state/'report.csv'
            client._open=Mock(side_effect=lambda *a,**k:response(body))
            path='/artifacts/'+'a'*32
            client.download(path,target,metadata)
            client.download(path,target,metadata)
            self.assertEqual(client._open.call_count,1)
            target.write_bytes(b'x'*len(body))
            client.download(path,target,metadata)
            self.assertEqual(client._open.call_count,2)
            self.assertEqual(target.read_bytes(),body)

    def test_wrong_download_digest_does_not_replace_existing_file(self):
        with tempfile.TemporaryDirectory() as temp:
            target=Path(temp)/'report.txt';target.write_bytes(b'previous')
            client=Client(Path(temp));client._open=Mock(return_value=response(b'incorrect'))
            with self.assertRaisesRegex(ValueError,'digest'):
                client.download('/artifacts/'+'a'*32,target,{'size_bytes':9,'sha256':'0'*64})
            self.assertEqual(target.read_bytes(),b'previous')
            self.assertEqual(list(Path(temp).glob('*.tmp')),[])

    def test_legacy_png_cache_preserves_two_argument_download(self):
        image=io.BytesIO();Image.new('RGB',(2,2)).save(image,format='PNG');body=image.getvalue()
        with tempfile.TemporaryDirectory() as temp:
            client=Client(Path(temp));client._open=Mock(side_effect=lambda *a,**k:response(body))
            target=Path(temp)/'generated.png'
            client.download('/artifacts/'+'a'*32,target)
            client.download('/artifacts/'+'a'*32,target)
            self.assertEqual(client._open.call_count,1)

    def test_symlinks_and_invalid_descriptors_are_rejected(self):
        with tempfile.TemporaryDirectory() as temp:
            client=Client(Path(temp));client._open=Mock()
            target=Path(temp)/'target';target.write_text('private')
            link=Path(temp)/'link';link.symlink_to(target)
            with self.assertRaisesRegex(ValueError,'symlink'):client.download('/artifacts/'+'a'*32,link)
            for descriptor in [{'size_bytes':1},{'size_bytes':17*1024**2,'sha256':'0'*64},
                               {'size_bytes':1,'sha256':'invalid'}]:
                with self.assertRaises(ValueError):client.download('/artifacts/'+'a'*32,Path(temp)/'new',descriptor)
            client._open.assert_not_called()

    def test_file_artifact_name_and_output_are_separate_from_image_preview(self):
        with tempfile.TemporaryDirectory() as temp:
            client=Mock(state_dir=Path(temp));client.download.side_effect=lambda path,target,metadata:target
            terminal=Terminal(client,config=Config());terminal.say=Mock()
            descriptor={'id':'a'*32,'name':'budget.xlsx','kind':'file','mime_type':'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'}
            local=terminal.artifact(descriptor)
            self.assertEqual(local.name,'a'*32+'-budget.xlsx')
            self.assertTrue(terminal.say.call_args.args[0].startswith('FILE>'))
            self.assertFalse(is_image_artifact(descriptor))
            self.assertTrue(is_image_artifact({'name':'generated.png'}))
            for bad in ['../private.txt','folder/file.csv','folder\\file.csv','bad\nname.txt']:
                with self.assertRaises(ValueError):terminal.artifact(dict(descriptor,id='b'*32,name=bad))
            name=artifact_filename('a'*32,'報'*150+'.xlsx')
            self.assertLessEqual(len(name.encode('utf-8')),250)
            self.assertTrue(name.endswith('.xlsx'))

    def test_download_failure_can_be_retried_without_losing_the_terminal(self):
        with tempfile.TemporaryDirectory() as temp:
            client=Mock(state_dir=Path(temp));client.download.side_effect=OSError('connection interrupted')
            terminal=Terminal(client,config=Config());terminal.say=Mock()
            value={'id':'a'*32,'name':'report.docx','kind':'file'}
            self.assertIsNone(terminal.artifact(value))
            self.assertNotIn(value['id'],terminal.artifacts_seen)
            self.assertIn('/history retries',terminal.say.call_args.args[0])
            client.download.side_effect=lambda path,target,metadata:target
            self.assertIsNotNone(terminal.artifact(value))


class RenderingTests(unittest.TestCase):
    def test_multiline_composer_sends_one_prompt_and_shift_enter_keeps_editing(self):
        entry=Mock();entry.get.return_value='Review this function:\n    return 42\n'
        lines=queue.Queue();echo=Mock()
        self.assertIsNone(submit_composer(entry,lines,echo,Mock(state=1)))
        entry.get.assert_not_called();self.assertTrue(lines.empty())
        for modifier in (0,4):
            self.assertEqual(submit_composer(entry,lines,echo,Mock(state=modifier)),'break')
            self.assertEqual(lines.get_nowait(),'Review this function:\n    return 42\n')
        entry.get.assert_called_with('1.0','end-1c')
        entry.delete.assert_called_with('1.0','end')
        entry.get.return_value=' \n\n '
        self.assertEqual(submit_composer(entry,lines,echo,Mock(state=0)),'break')
        self.assertTrue(lines.empty())

    def test_picker_composition_preserves_multiline_prompt_and_config_paths_are_visible(self):
        entry=Mock();entry.get.return_value='Compare these documents:\nFocus on costs.'
        self.assertEqual(take_composer(entry),'Compare these documents:\nFocus on costs.')
        client=Mock();client.call.return_value={'configuration':{'server':'/state/server.json'}}
        terminal=Terminal(client,config=Config());terminal.say=Mock()
        terminal.command('/config show')
        output=[c.args[0] for c in terminal.say.call_args_list]
        self.assertIn('Server settings: /state/server.json',output)
        self.assertEqual(json.loads(output[1])['font']['family'],terminal.config.setting('font','family'))

    def test_render_batch_coalesces_text_keeps_control_order_and_yields_to_ui(self):
        events=queue.Queue()
        for item in [('output','a'),('output','b'),('style',{'font':'new'}),('output','c')]:events.put(item)
        self.assertEqual(drain_render_events(events),[('output','ab'),('style',{'font':'new'}),('output','c')])
        for _ in range(1000):events.put(('output','x'))
        self.assertEqual(drain_render_events(events),[('output','x'*256)])
        self.assertEqual(events.qsize(),744)

    def test_streaming_preserves_scrolled_position(self):
        widget=Mock();widget.yview.return_value=(.1,.4)
        append_window_text(widget,'new paragraph')
        widget.see.assert_not_called()
        widget.configure.assert_any_call(state='normal')
        widget.configure.assert_any_call(state='disabled')
        widget.yview.return_value=(.8,1.0)
        append_window_text(widget,'follow this text')
        widget.see.assert_called_once_with('end')

    def test_fast_config_render_uses_current_valid_settings_and_readable_key_errors(self):
        with tempfile.TemporaryDirectory() as temp:
            path=Path(temp)/'theme.json';path.write_text(DEFAULT_PATH.read_text());cfg=Config(path)
            settings=cfg.snapshot();settings['symbols']['unicode']=False;path.write_text(json.dumps(settings))
            self.assertTrue(cfg.check()['ok'])
            self.assertEqual(cfg.render('caf\u00e9\x1b'),'cafe')
            copy=cfg.setting('font');copy['size']=72
            self.assertNotEqual(cfg.setting('font','size'),72)
            settings['unknown_option']=True
            with self.assertRaisesRegex(ValueError,'unknown_option'):validate(settings)
        self.assertIn('*.md',upload_filetypes()[0][1])
        self.assertIn('*.py',upload_filetypes()[0][1])
        self.assertIn('Dockerfile',upload_filetypes()[0][1])
        self.assertNotIn('*.md',upload_filetypes('image')[0][1])

    def test_watch_batches_adjacent_tokens_without_reordering_progress(self):
        records=[]
        for text in ('a'*100,'b'*100):
            if records:records.append({'id':101,'kind':'web_status','payload':'{"state":"crawling"}'})
            records.extend({'id':len(records)+i+1,'kind':'token','payload':json.dumps(ch)} for i,ch in enumerate(text))
        records.append({'id':999,'kind':'completed','payload':'"done"'})
        client=Mock();client.call.return_value=records
        terminal=Terminal(client,config=Config());terminal.say=Mock()
        terminal.watch('job')
        chunks=[call.args[0] for call in terminal.say.call_args_list if call.kwargs.get('end')=='']
        self.assertEqual(chunks[1:],['a'*100,'b'*100])
        client.call.assert_called_once()

    def test_watch_polls_job_and_status_less_often_than_event_stream(self):
        clock=[0.0];counts=Counter()
        class Stop:
            def is_set(self):return False
            def wait(self,seconds):clock[0]+=seconds;return False
        client=Mock()
        def call(path,*args,**kwargs):
            if path.startswith('/events'):
                counts['events']+=1
                if counts['events']>20:return [{'id':21,'kind':'completed','payload':'"done"'}]
                return [{'id':counts['events'],'kind':'token','payload':'"t"'}]
            if path.startswith('/jobs/'):
                counts['jobs']+=1;return {'state':'running'}
            if path=='/status':
                counts['status']+=1;return {'approvals':[],'upload_requests':[]}
            raise AssertionError(path)
        client.call.side_effect=call
        terminal=Terminal(client,config=Config());terminal.closed=Stop();terminal.say=Mock()
        with patch('teletype.time.monotonic',side_effect=lambda:clock[0]):terminal.watch('job')
        self.assertEqual(counts['events'],21)
        self.assertLessEqual(counts['jobs'],5);self.assertLessEqual(counts['status'],5)

    def test_watch_drains_full_event_batches_without_sleep_or_state_roundtrip(self):
        client=Mock();client.call.side_effect=[
            [{'id':i,'kind':'token','payload':'"t"'} for i in range(500)],
            [{'id':501,'kind':'completed','payload':'"done"'}]]
        terminal=Terminal(client,config=Config());terminal.say=Mock();terminal.closed=Mock()
        terminal.closed.is_set.return_value=False
        terminal.watch('job')
        self.assertEqual(client.call.call_count,2)
        terminal.closed.wait.assert_not_called()


if __name__=='__main__':unittest.main()
