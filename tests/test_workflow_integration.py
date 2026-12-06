"""Integrated artifact, context reuse, concurrent wait and configuration workflows."""
import base64
from contextlib import redirect_stdout, redirect_stderr
import io
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
from urllib import request, error
import zipfile

from PIL import Image
from openpyxl import load_workbook
import halServer as hal
from server_config import defaults
from tests.test_hal import service,node,Scripted,answer,call,until,finished,ROOT
from tests.test_uploads_routing import ready


def tty(state,text):
    return subprocess.run([sys.executable,str(ROOT/'teletype.py'),'--state-dir',str(state)],
        input=text,text=True,capture_output=True,timeout=12)


class ArtifactWorkflowTests(unittest.TestCase):
    def test_upload_generates_word_and_workbook_downloads_and_replays_from_cache(self):
        model=Scripted([call('create_artifact',name='report.docx',document={'title':'Revenue report',
            'blocks':[{'type':'paragraph','text':'Revenue is 42.'}]}),
            call('create_artifact',name='budget.xlsx',sheets=[{'name':'Revenue','rows':[['Year','Revenue'],[2026,42]]}]),
            answer('Created the report and spreadsheet.')])
        with service(clients={'node-1':model}) as (app,client,state),tempfile.TemporaryDirectory() as temp:
            source=Path(temp)/'sales.csv';source.write_text('Year,Revenue\n2026,42')
            proc=tty(state,f'/upload "{source}" -- Generate a Word report and workbook from the sales data.\n/quit\n')
            self.assertEqual(proc.returncode,0,proc.stderr)
            self.assertEqual(proc.stdout.count('FILE>'),2)
            self.assertIn('2026 | 42',str(model.calls[0][1]))
            document=next((state/'downloads').glob('*.docx'))
            with zipfile.ZipFile(document) as package:
                self.assertIn('Revenue is 42.',package.read('word/document.xml').decode())
            workbook=load_workbook(next((state/'downloads').glob('*.xlsx')),read_only=True,data_only=True)
            try:self.assertEqual(workbook['Revenue']['B2'].value,42)
            finally:workbook.close()
            history=app.db.history(client.call('/sessions')[0]['id'])
            artifacts=[value for message in history for value in message.get('artifacts',[])]
            self.assertEqual(len(artifacts),2)
            url=json.loads((state/'connection.json').read_text())['url']
            with self.assertRaises(error.HTTPError):request.urlopen(url+artifacts[0]['url'])
            with patch.object(app.artifacts,'resolve',side_effect=AssertionError('Should use verified local cache')) as remote:
                reopened=tty(state,'/quit\n')
                self.assertEqual(reopened.returncode,0,reopened.stderr)
                self.assertEqual(reopened.stdout.count('FILE>'),2)
                remote.assert_not_called()

    def test_non_native_model_creates_source_without_executing_it(self):
        instruction=json.dumps({'tool':'create_artifact','arguments':{'name':'analysis.py','text':'print("example")\n'}})
        model=Scripted([answer(instruction),answer('Saved analysis.py.')])
        with service(nodes=[dict(node(),tools=False)],clients={'node-1':model}) as (_,_,state):
            proc=tty(state,'Create a downloadable Python example.\n/quit\n')
            self.assertEqual(proc.returncode,0,proc.stderr)
            self.assertIn('FILE>',proc.stdout);self.assertNotIn(instruction,proc.stdout)
            self.assertEqual(next((state/'downloads').glob('*.py')).read_text(),'print("example")\n')
            self.assertIn('blocks',model.calls[0][1][0]['content'])


class ContextReuseTests(unittest.TestCase):
    def test_tool_rounds_reuse_prompt_excerpts_but_focused_query_gets_its_own_evidence(self):
        model=Scripted([call('read_attachments',query='revenue'),answer('Revenue is 42.')])
        with service(clients={'node-1':model}) as (app,client,_):
            sid=client.call('/sessions',{})['id']
            client.call('/uploads',{'session':sid,'name':'sales.csv','data':base64.b64encode(b'revenue\n42').decode()})
            ready(client,sid)
            with patch.object(app.attachments,'evidence',wraps=app.attachments.evidence) as evidence:
                job=client.call('/jobs',{'session':sid,'prompt':'What does the sales file show?'})
                self.assertEqual(finished(client,job['id'])['state'],'completed')
                self.assertEqual(evidence.call_count,2)
                self.assertEqual({c.args[1] for c in evidence.call_args_list},{'revenue','What does the sales file show?'})

    def test_identical_image_question_reuses_observations_without_switching_again(self):
        question='Explain this image.'
        chat=Scripted([call('inspect_images',question=question),answer('The image contains a blue square.')])
        eyes=Scripted([answer('The supplied image contains a blue square.')])
        nodes=[dict(node(),vision=False),dict(node('eyes','Slave-1'),vision=True)]
        with service(nodes=nodes,clients={'node-1':chat,'eyes':eyes}) as (app,client,_):
            app.attachments.options['docling_ocr']=False
            sid=client.call('/sessions',{})['id'];data=io.BytesIO();Image.new('RGB',(16,16),'blue').save(data,format='PNG')
            client.call('/uploads',{'session':sid,'name':'square.png','data':base64.b64encode(data.getvalue()).decode()})
            ready(client,sid)
            job=client.call('/jobs',{'session':sid,'prompt':question})
            self.assertEqual(finished(client,job['id'])['state'],'completed')
            self.assertEqual(len(eyes.calls),1)
            events=client.call('/events?job='+job['id'])
            reports=[json.loads(e['payload']) for e in events if e['kind']=='vision_result']
            self.assertEqual(len(reports),2);self.assertTrue(reports[-1]['cache_hit'])
            self.assertEqual(len([e for e in events if e['kind']=='model_route']),2)

    def test_batched_page_requests_have_unique_ids_across_research_rounds(self):
        model=Scripted([call('web_crawl',urls=['https://docs.example/start','https://docs.example/config']),
            call('web_crawl',url='https://docs.example/install'),answer('Summary with sources.')])
        with service(clients={'node-1':model}) as (app,client,_):
            app.harness.settings['web_permission']='allow'
            def crawl(params):
                return {'sources':[dict(source_id=f'S{i+1}',title='Docs',url=url,text='Documented facts.',fetched_at='2026-12-06T00:00:00Z')
                    for i,url in enumerate(params['urls'])]}
            with patch.object(app.harness.remote,'crawl',side_effect=crawl) as remote:
                sid=client.call('/sessions',{})['id'];job=client.call('/jobs',{'session':sid,'prompt':'Compare software documentation pages.'})
                self.assertEqual(finished(client,job['id'])['state'],'completed')
                self.assertEqual(len(remote.call_args_list[0].args[0]['urls']),2)
            records=[json.loads(m['content']) for m in model.calls[-1][1] if m['role']=='tool']
            identifiers=[s['source_id'] for result in records for s in result['sources']]
            self.assertEqual(len(identifiers),len(set(identifiers)))
            self.assertTrue(any('.R2.' in value for value in identifiers))


class SchedulingTests(unittest.TestCase):
    def test_status_lists_newest_jobs_even_when_creation_timestamps_match(self):
        with service() as (app,client,_):
            with app.db.connection() as database:
                database.executemany("INSERT INTO jobs(id,node,created,state) VALUES(?,'node-1','same second','completed')",
                    [(f'job-{i}',) for i in range(25)])
            rows=client.call('/status')['jobs']
            self.assertEqual(len(rows),20)
            self.assertEqual([rows[0]['id'],rows[-1]['id']],['job-24','job-5'])

    def test_upload_wait_does_not_block_another_conversation_on_the_same_model(self):
        model=Scripted([call('request_upload',kind='document',message='Choose a report.'),
            answer('Other conversation completed.'),answer('Upload cancelled.')])
        with service(clients={'node-1':model}) as (_,client,_):
            first=client.call('/sessions',{})['id'];other=client.call('/sessions',{})['id']
            waiting=client.call('/jobs',{'session':first,'prompt':'Let me upload a report.'})
            upload=until(lambda:client.call('/status')['upload_requests'])[0]
            try:
                job=client.call('/jobs',{'session':other,'prompt':'Answer a separate question.'})
                self.assertEqual(finished(client,job['id'])['result'],'Other conversation completed.')
            finally:client.call('/uploads/respond',{'id':upload['id'],'cancelled':True})
            self.assertEqual(finished(client,waiting['id'])['result'],'Upload cancelled.')

    def test_permission_wait_does_not_block_another_conversation(self):
        model=Scripted([call('web_search',query='software docs'),answer('Independent answer.'),answer('Working offline.')])
        with service(clients={'node-1':model}) as (_,client,_):
            first=client.call('/sessions',{})['id'];other=client.call('/sessions',{})['id']
            waiting=client.call('/jobs',{'session':first,'prompt':'Research new software docs.'})
            approval=until(lambda:client.call('/status')['approvals'])[0]
            try:
                job=client.call('/jobs',{'session':other,'prompt':'Write a short greeting.'})
                self.assertEqual(finished(client,job['id'])['result'],'Independent answer.')
            finally:client.call('/approval',{'id':approval['id'],'decision':'denied'})
            self.assertEqual(finished(client,waiting['id'])['result'],'Working offline.')


class ConfigurationCliTests(unittest.TestCase):
    def test_exact_file_check_and_format_run_without_ollama_or_changing_values(self):
        with tempfile.TemporaryDirectory() as temp,patch.object(hal,'ensure_ollama') as install:
            path=Path(temp)/'settings.json';value=defaults();path.write_text(json.dumps(value,separators=(',',':')))
            args=['--state-dir',temp,'--config-file',str(path)]
            with redirect_stdout(io.StringIO()):
                self.assertEqual(hal.main(['config-check',*args]),0)
                self.assertEqual(hal.main(['config-format',*args]),0)
            self.assertEqual(json.loads(path.read_text()),value)
            self.assertIn('\n  "schema_version"',path.read_text())
            install.assert_not_called()
            path.write_text('{broken')
            with redirect_stderr(io.StringIO()):self.assertEqual(hal.main(['config-format',*args]),1)
            self.assertEqual(path.read_text(),'{broken')


if __name__=='__main__':unittest.main()
