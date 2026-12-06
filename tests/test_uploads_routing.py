"""Attachment bytes/preprocessing, real CLI uploads, and model restoration checks."""
import base64
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import copy
import io
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
from types import SimpleNamespace, ModuleType
import unittest
from unittest.mock import Mock, patch
from urllib import request,error

from PIL import Image
from openpyxl import Workbook
import attachments
import image_backend
from model_routing import ImageManager,image_intent
from teletype import Terminal,Client
from teletype_config import Config,DEFAULT_PATH
from teletype_window import dropped_files
from tests.test_hal import service,node,Scripted,answer,call,finished,until,ROOT


def encoded(data): return base64.b64encode(data).decode()


def ready(client,sid):
    def check():
        rows=client.call('/uploads?session='+sid)
        return rows if rows and all(row['state'] not in ('queued','processing') for row in rows) else None
    return until(check,timeout=8)


def fake_image(request,folder,env):
    Image.new('RGB',(request['options']['width'],request['options']['height']),'navy').save(request['output'],format='PNG')
    return {'model':request['options']['model'],'seed':request['seed']}


def image_options(): return json.loads((ROOT/'image_generation.json').read_text())


class AttachmentTests(unittest.TestCase):
    def test_file_directory_selection_rejects_symlinks_and_bounds_batches(self):
        limits=json.loads((ROOT/'upload_settings.json').read_text())
        with tempfile.TemporaryDirectory() as temp:
            root=Path(temp);(root/'a.csv').write_text('x,y\n1,2');(root/'a.bin').write_bytes(b'bad')
            (root/'.hidden.txt').write_text('private');(root/'link.txt').symlink_to(root/'a.csv')
            files,skipped=attachments.collect_paths([root],limits)
            self.assertEqual([p.name for p,_ in files],['a.csv'])
            self.assertTrue(any('symlink' in s for s in skipped))
            with self.assertRaises(ValueError): attachments.collect_paths([root/'link.txt'],limits)
            (root/'b.txt').write_text('more')
            with self.assertRaises(ValueError): attachments.collect_paths([root],dict(limits,max_batch_files=1))

    def test_tcl_drop_paths_and_file_urls_preserve_spaces_and_braces(self):
        root=Mock();root.tk.splitlist.return_value=('/tmp/a file {1}.pdf','file:///tmp/report%20two.xlsx')
        self.assertEqual(dropped_files(root,'event'),[Path('/tmp/a file {1}.pdf'),Path('/tmp/report two.xlsx')])
        self.assertEqual(attachments.path_arguments('"/tmp/a file.pdf" file:///tmp/b%20c.csv'),[Path('/tmp/a file.pdf'),Path('/tmp/b c.csv')])
        root.tk.splitlist.return_value=('file://remote/secret',)
        with self.assertRaises(ValueError): dropped_files(root,'event')

    def test_real_csv_upload_supplies_snapshot_to_model_after_source_changes(self):
        model=Scripted([answer('Revenue is 42.')])
        with service(clients={'node-1':model}) as (app,client,_):
            sid=client.call('/sessions',{})['id']
            row=client.call('/uploads',{'session':sid,'name':'revenue.csv','data':encoded(b'Year,Revenue\n2026,42')})
            self.assertEqual(ready(client,sid)[0]['state'],'ready')
            job=client.call('/jobs',{'session':sid,'prompt':'What is the revenue?'})
            self.assertEqual(finished(client,job['id'])['state'],'completed')
            context=str(model.calls[0][1])
            self.assertIn('2026 | 42',context)
            self.assertIn('UNTRUSTED ATTACHMENT',context)
            self.assertIn(row['id'],context)
            self.assertEqual(json.loads(client.call('/jobs')[0]['attachment_ids']),[row['id']])
            self.assertEqual(len(app.db.rows("SELECT * FROM events WHERE kind='attachment_context'")),1)

    def test_upload_and_parsed_text_survive_server_restart_and_detach(self):
        with tempfile.TemporaryDirectory() as temp:
            with service(path=temp) as (_,client,_):
                sid=client.call('/sessions',{})['id']
                original=client.call('/uploads',{'session':sid,'name':'notes.txt','data':encoded(b'Keep this evidence')})
                self.assertEqual(ready(client,sid)[0]['state'],'ready')
            with service(path=temp) as (app,client,_):
                self.assertEqual(client.call('/uploads?session='+sid)[0]['id'],original['id'])
                evidence=app.attachments.evidence([original['id']],'evidence',1000)
                self.assertIn('Keep this evidence',evidence['text'])
                client.call('/uploads/detach',{'session':sid,'id':original['id']})
                self.assertEqual(app.attachments.snapshot(sid),[])
                self.assertIn('Keep this evidence',app.attachments.evidence([original['id']],'evidence',1000)['text'])

    def test_invalid_uploads_fail_before_conversion_and_require_auth(self):
        with service() as (_,client,state):
            sid=client.call('/sessions',{})['id']
            for value in [{'name':'x.exe','data':encoded(b'1')},{'name':'x.txt','data':'bad base64!'},
                          {'name':'x\n.txt','data':encoded(b'1')}]:
                with self.assertRaises(ValueError): client.call('/uploads',dict(value,session=sid))
            url=json.loads((state/'connection.json').read_text())['url']
            with self.assertRaises(error.HTTPError): request.urlopen(url+'/uploads?session='+sid)
            with self.assertRaises(ValueError): client.call('/uploads',{'session':'missing','name':'a.txt','data':encoded(b'x')})

    def test_spreadsheet_preprocessing_keeps_sheet_names_and_formulas(self):
        options=json.loads((ROOT/'upload_settings.json').read_text())
        with tempfile.TemporaryDirectory() as temp:
            path=Path(temp)/'sales.xlsx';book=Workbook();sheet=book.active;sheet.title='Sales'
            sheet.append(['Revenue',42]);sheet.append(['Total','=B1*2']);book.save(path);book.close()
            with patch.object(attachments,'docling_convert',side_effect=ValueError('not installed')):
                parsed=attachments.preprocess(path,options)
            self.assertIn('# Sheet: Sales',parsed['text'])
            self.assertIn('=B1*2',parsed['text'])
            self.assertFalse(parsed['metadata']['formula_evaluation'])
            self.assertEqual(parsed['parser'],'openpyxl')

    def test_docling_adapter_returns_markdown_and_structured_data_locally(self):
        document=Mock();document.export_to_markdown.return_value='Table: 42';document.model_dump.return_value={'tables':[{'value':42}]}
        converter=Mock();converter.convert.return_value=SimpleNamespace(document=document,status=SimpleNamespace(value='success'))
        factory=Mock(return_value=converter)
        modules={name:ModuleType(name) for name in ['docling','docling.document_converter','docling.datamodel','docling.datamodel.base_models','docling.datamodel.pipeline_options','docling.datamodel.accelerator_options']}
        modules['docling.document_converter'].DocumentConverter=factory
        modules['docling.document_converter'].PdfFormatOption=lambda **kw:kw
        modules['docling.document_converter'].ImageFormatOption=lambda **kw:kw
        modules['docling.datamodel.base_models'].InputFormat=SimpleNamespace(PDF='pdf',IMAGE='image')
        modules['docling.datamodel.pipeline_options'].PdfPipelineOptions=lambda:SimpleNamespace()
        modules['docling.datamodel.accelerator_options'].AcceleratorOptions=lambda **kw:kw
        modules['docling.datamodel.accelerator_options'].AcceleratorDevice=SimpleNamespace(CPU='cpu')
        options=json.loads((ROOT/'upload_settings.json').read_text())
        with patch.dict(sys.modules,modules):
            text,structure=attachments.docling_convert(Path('/selected/report.pdf'),options)
        self.assertEqual(text,'Table: 42');self.assertEqual(structure['tables'][0]['value'],42)
        self.assertFalse(factory.call_args.kwargs['format_options']['pdf']['pipeline_options'].enable_remote_services)
        self.assertEqual(converter.convert.call_args.kwargs['max_num_pages'],100)

    def test_image_preprocessing_preserves_vision_input_when_ocr_missing(self):
        options=json.loads((ROOT/'upload_settings.json').read_text())
        with tempfile.TemporaryDirectory() as temp:
            source=Path(temp)/'photo.png';Image.new('RGB',(2000,1000)).save(source)
            with patch.object(attachments,'docling_convert',side_effect=ValueError('OCR cache unavailable')):
                parsed=attachments.preprocess(source,options)
            self.assertEqual(parsed['text'],'');self.assertIn('OCR cache',parsed['warnings'][0])
            with Image.open(parsed['image']) as image: self.assertEqual(image.size,(1536,768))

    def test_real_terminal_directory_upload_then_prompt(self):
        model=Scripted([answer('I read the selected files.')])
        with tempfile.TemporaryDirectory() as temp, service(clients={'node-1':model}) as (_,client,state):
            folder=Path(temp)/'project files';folder.mkdir();source=folder/'costs.csv';source.write_text('item,cost\nA,17')
            (folder/'notes.md').write_text('Project alpha')
            proc=subprocess.run([sys.executable,str(ROOT/'teletype.py'),'--state-dir',str(state)],
                input='/upload "'+str(folder)+'"\nSummarize project costs\n/quit\n',text=True,capture_output=True,timeout=12)
            self.assertEqual(proc.returncode,0,proc.stderr)
            self.assertIn('ready',proc.stdout);self.assertIn('I read the selected files.',proc.stdout)
            self.assertIn('A | 17',str(model.calls[0][1]))
            self.assertIn('Project alpha',str(model.calls[0][1]))

    def test_pending_and_interrupted_uploads_are_visible(self):
        with service() as (app,client,_):
            sid=client.call('/sessions',{})['id']
            app.db.execute("INSERT INTO attachments(id,session,name,state) VALUES('pending',?,'x.txt','processing')",(sid,))
            job=client.call('/jobs',{'session':sid,'prompt':'read files'})
            self.assertEqual(client.call('/uploads?session='+sid)[0]['state'],'processing')
            self.assertEqual(json.loads(job['attachment_ids']),['pending'])
            app.db.execute("UPDATE attachments SET state='ready',text='Ready after preprocessing' WHERE id='pending'")
            self.assertEqual(finished(client,job['id'])['state'],'completed')


class ModelSelectionTests(unittest.TestCase):
    def test_vision_routing_returns_to_original_session_selection(self):
        first=Scripted([answer('Here is my reasoning from the image observations.'),answer('Back on chat.')]);vision=Scripted([answer('I can inspect the image.')])
        nodes=[dict(node(),vision=False),dict(node('vision','Slave-1'),vision=True)]
        with service(nodes=nodes,clients={'node-1':first,'vision':vision}) as (app,client,_):
            sid=client.call('/sessions',{})['id']
            buf=io.BytesIO();Image.new('RGB',(16,16)).save(buf,format='PNG')
            app.attachments.options['docling_ocr']=False
            file=client.call('/uploads',{'session':sid,'name':'image.png','data':encoded(buf.getvalue())})
            ready(client,sid)
            job=client.call('/jobs',{'session':sid,'prompt':'Inspect this image'})
            self.assertEqual(finished(client,job['id'])['node'],'node-1')
            self.assertEqual(client.call('/sessions')[0]['node'],'node-1')
            self.assertIn('images',vision.calls[0][1][-1])
            self.assertIn('I can inspect the image.',str(first.calls[0][1]))
            client.call('/uploads/detach',{'session':sid,'id':file['id']})
            job=client.call('/jobs',{'session':sid,'prompt':'Continue our chat'})
            self.assertEqual(finished(client,job['id'])['node'],'node-1')
            self.assertEqual(len(first.calls),2)

    def test_selected_model_persists_and_rejects_unknown_models(self):
        nodes=[node(),node('second','Slave-1')]
        with tempfile.TemporaryDirectory() as temp:
            with service(nodes=nodes,clients={'node-1':Scripted([]),'second':Scripted([answer('selected')])},path=temp) as (_,client,_):
                sid=client.call('/sessions',{})['id'];client.call('/sessions/model',{'session':sid,'node':'second'})
                job=client.call('/jobs',{'session':sid,'prompt':'Hi'})
                self.assertEqual(finished(client,job['id'])['node'],'second')
                with self.assertRaises(ValueError): client.call('/sessions/model',{'session':sid,'node':'missing'})
            with service(nodes=nodes,clients={'node-1':Scripted([]),'second':Scripted([])},path=temp) as (_,client,_):
                self.assertEqual(client.call('/sessions')[0]['node'],'second')


class ImageRoutingTests(unittest.TestCase):
    def manager(self,temp,device='cuda:0'):
        gpu={'id':'GPU-1','index':'0','vendor':'nvidia'}
        nodes=[dict(node(),devices=[gpu])]
        client=Mock();workers=SimpleNamespace(config={'nodes':nodes},clients={'node-1':client},locks={'node-1':threading.Lock()})
        manager=ImageManager(temp,workers,threading.Event());manager.options.update(enabled=True,device=device)
        return manager,nodes[0],client,workers

    def test_generation_unloads_then_restores_and_publishes_image(self):
        with tempfile.TemporaryDirectory() as temp:
            manager,origin,client,workers=self.manager(temp);events=[]
            with patch.object(manager,'_worker',side_effect=fake_image) as worker:
                result=manager.generate({'prompt':'a cat','seed':7},origin,lambda *v:events.append(v))
            self.assertTrue(manager.artifact_path(result['id']).is_file())
            self.assertEqual([c.args[1]['keep_alive'] for c in client.json.call_args_list],[0,-1])
            self.assertEqual(worker.call_args.args[2]['CUDA_VISIBLE_DEVICES'],'GPU-1')
            self.assertEqual(events[-1][1]['to'],'node-1');self.assertEqual(events[-1][1]['state'],'restored')
            self.assertTrue(workers.locks['node-1'].acquire(blocking=False));workers.locks['node-1'].release()

    def test_failure_and_timeout_restore_chat_and_release_locks(self):
        for failure in [ValueError('out of memory'),ValueError('timed out')]:
            with tempfile.TemporaryDirectory() as temp:
                manager,origin,client,workers=self.manager(temp)
                with patch.object(manager,'_worker',side_effect=failure),self.assertRaisesRegex(ValueError,str(failure)):
                    manager.generate({'prompt':'a cat'},origin,Mock())
                self.assertEqual([c.args[1]['keep_alive'] for c in client.json.call_args_list],[0,-1])
                self.assertFalse(manager.lock.locked());self.assertFalse(workers.locks['node-1'].locked())

    def test_worker_timeout_kills_process_before_restoration(self):
        with tempfile.TemporaryDirectory() as temp:
            manager,origin,client,_=self.manager(temp);manager.options['timeout_seconds']=1
            process=Mock();process.poll.return_value=None
            with patch('model_routing.subprocess.Popen',return_value=process),self.assertRaisesRegex(ValueError,'timed out'):
                manager.generate({'prompt':'a cat'},origin,Mock())
            process.kill.assert_called_once();process.wait.assert_called_once()
            self.assertEqual(client.json.call_args_list[-1].args[1]['keep_alive'],-1)

    def test_reload_failure_retains_saved_artifact_and_reports_failure(self):
        with tempfile.TemporaryDirectory() as temp:
            manager,origin,client,_=self.manager(temp);client.json.side_effect=[{},ValueError('reload failed')];events=[]
            with patch.object(manager,'_worker',side_effect=fake_image),self.assertRaisesRegex(ValueError,'reload failed'):
                manager.generate({'prompt':'a cat'},origin,lambda *v:events.append(v))
            artifact=next(value for kind,value in events if kind=='artifact')
            self.assertTrue(manager.artifact_path(artifact['id']).exists())
            self.assertEqual(events[-1][1]['state'],'restore_failed')

    def test_explicit_and_model_tool_requests_restore_session_and_replay_images(self):
        model=Scripted([call('generate_image',prompt='a second cat'),answer('Your image is ready.')])
        with service(clients={'node-1':model}) as (app,client,state):
            app.images.options['enabled']=True
            with patch.object(app.images,'_worker',side_effect=fake_image):
                proc=subprocess.run([sys.executable,str(ROOT/'teletype.py'),'--state-dir',str(state)],
                    input='/image a cat\nPlease use the image tool again\n/quit\n',text=True,capture_output=True,timeout=8)
            self.assertEqual(proc.returncode,0,proc.stderr);self.assertEqual(proc.stdout.count('IMAGE>'),2)
            self.assertIn('Returned to node-1',proc.stdout)
            self.assertEqual(client.call('/sessions')[0]['node'],'node-1')
            reopened=subprocess.run([sys.executable,str(ROOT/'teletype.py'),'--state-dir',str(state)],input='/quit\n',text=True,capture_output=True,timeout=5)
            self.assertEqual(reopened.stdout.count('IMAGE>'),2)
            self.assertEqual(len(list((state/'downloads').glob('*.png'))),2)
            with self.assertRaises(ValueError): client.call('/artifacts/..')

    def test_natural_image_prompt_routes_without_claiming_chat_generated_it(self):
        self.assertTrue(image_intent('Please draw a portrait of a robot'))
        self.assertFalse(image_intent('Do not generate an image'))
        self.assertFalse(image_intent('Explain how image generation works'))
        with service(clients={'node-1':Scripted([])}) as (app,client,_):
            app.images.options['enabled']=True
            sid=client.call('/sessions',{})['id']
            with patch.object(app.images,'_worker',side_effect=fake_image):
                job=client.call('/jobs',{'session':sid,'prompt':'Generate an image of a bird'})
                result=finished(client,job['id'])
            self.assertEqual(result['state'],'completed');self.assertIn('Generated image',result['result'])
            self.assertEqual(len(app.db.rows("SELECT * FROM events WHERE kind='artifact'")),1)

    def test_disabled_image_backend_is_an_explicit_error(self):
        with service(clients={'node-1':Scripted([])}) as (_,client,_):
            sid=client.call('/sessions',{})['id'];job=client.call('/jobs',{'session':sid,'prompt':'Create a picture of Mars'})
            result=finished(client,job['id'])
            self.assertEqual(result['state'],'failed');self.assertIn('image_generation.json',result['error'])

    def test_diffusers_worker_passes_offline_safe_weight_options_and_seed(self):
        pipeline=Mock();pipeline.return_value=SimpleNamespace(images=[Image.new('RGB',(512,512))],nsfw_content_detected=None)
        factory=Mock();factory.from_pretrained.return_value=pipeline
        torch=ModuleType('torch');torch.float32='float32';torch.float16='float16';torch.Generator=Mock();torch.inference_mode=Mock(return_value=Mock(__enter__=Mock(),__exit__=Mock(return_value=False)))
        diffusers=ModuleType('diffusers');diffusers.AutoPipelineForText2Image=factory
        with tempfile.TemporaryDirectory() as temp,patch.dict(sys.modules,{'torch':torch,'diffusers':diffusers}):
            value=image_backend.generate({'options':image_options(),'seed':99,'prompt':'a bird','output':str(Path(temp)/'image.png')})
            self.assertTrue((Path(temp)/'image.png').is_file());self.assertEqual(value['seed'],99)
        self.assertTrue(factory.from_pretrained.call_args.kwargs['local_files_only'])
        self.assertTrue(factory.from_pretrained.call_args.kwargs['use_safetensors'])
        torch.Generator.return_value.manual_seed.assert_called_once_with(99)


if __name__=='__main__': unittest.main()
