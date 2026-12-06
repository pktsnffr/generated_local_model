"""Ordinary prompts through research, upload selection, preprocessing and reasoning."""
import base64
import io
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch

from PIL import Image
import satellite
from Harness import validate_settings
from tests.test_hal import service,node,Scripted,answer,call,until,finished,ROOT
from tests.test_crawler_harness import pages,rpc_server,record,defaults
from tests.test_uploads_routing import ready,fake_image


def upload(client,sid,name,data):
    return client.call('/uploads',dict(session=sid,name=name,data=base64.b64encode(data).decode()))


def pending(client):
    return until(lambda:client.call('/status').get('upload_requests'))[0]


def terminal(state,text):
    return subprocess.run([sys.executable,str(ROOT/'teletype.py'),'--state-dir',str(state)],
        input=text,text=True,capture_output=True,timeout=12)


class ResearchWorkflowTests(unittest.TestCase):
    def test_ordinary_software_prompt_searches_follows_links_and_answers_over_real_zmq(self):
        model=Scripted([call('web_search',query='PhysicsKit software official documentation'),
            call('web_crawl',url='http://fixture.example/next'),
            answer('PhysicsKit documentation reports another measured fact [S1](http://fixture.example/next).')])
        with pages() as requests, rpc_server() as (crawler,_,_), \
             patch.object(satellite,'search',return_value={'results':[{'url':'http://fixture.example/article','title':'PhysicsKit docs'}]}), \
             service(clients={'node-1':model}) as (app,client,state):
            app.harness.settings['web_permission']='allow'
            app.harness.remote.client=crawler;app.harness.remote.state='ready'
            proc=terminal(state,'Summarize the documentation for PhysicsKit, which you may not know.\n/quit\n')
            self.assertEqual(proc.returncode,0,proc.stderr)
            self.assertIn('another measured fact',proc.stdout)
            first=json.loads(next(m['content'] for m in model.calls[1][1] if m['role']=='tool'))
            self.assertIn('http://fixture.example/next',first['sources'][0]['links'])
            last=[json.loads(m['content']) for m in model.calls[2][1] if m['role']=='tool'][-1]
            self.assertIn('Another measured fact.',last['sources'][0]['text'])
            self.assertIn('/next',[p for p,_ in requests])
            self.assertIsNone(client.call('/jobs')[0]['web_request'])
            self.assertEqual(len(app.db.rows("SELECT * FROM events WHERE kind='web_result'")),2)

    def test_research_permission_covers_followups_but_not_the_next_turn(self):
        model=Scripted([call('web_search',query='package docs'),call('web_crawl',url='http://fixture.example/next'),
            answer('Summary.'),call('web_search',query='another topic'),answer('Another summary.')])
        with service(clients={'node-1':model}) as (app,client,_), \
             patch.object(app.harness.remote,'crawl',return_value={'sources':[record()],'errors':[]}) as crawl:
            sid=client.call('/sessions',{})['id']
            first=client.call('/jobs',dict(session=sid,prompt='Summarize package documentation'))
            approval=until(lambda:client.call('/status')['approvals'])[0]
            client.call('/approval',{'id':approval['id'],'decision':'approved'})
            self.assertEqual(finished(client,first['id'])['state'],'completed')
            self.assertEqual(crawl.call_count,2)
            self.assertEqual(len(app.db.rows('SELECT * FROM approvals')),1)
            second=client.call('/jobs',dict(session=sid,prompt='What changed in another package?'))
            approval2=until(lambda:client.call('/status')['approvals'])[0]
            self.assertNotEqual(approval['id'],approval2['id'])
            client.call('/approval',{'id':approval2['id'],'decision':'denied'})
            self.assertEqual(finished(client,second['id'])['state'],'completed')
            self.assertEqual(crawl.call_count,2)

    def test_local_prompt_stays_local_and_deny_policy_removes_web_tools(self):
        model=Scripted([answer('A short poem.'),call('web_search',query='not permitted'),answer('Web access is disabled.')])
        with service(clients={'node-1':model}) as (app,client,_),patch.object(app.harness.remote,'crawl') as crawl:
            sid=client.call('/sessions',{})['id']
            self.assertEqual(finished(client,client.call('/jobs',dict(session=sid,prompt='Write a short poem'))['id'])['state'],'completed')
            app.harness.settings['web_permission']='deny'
            self.assertEqual(finished(client,client.call('/jobs',dict(session=sid,prompt='Summarize new package docs'))['id'])['state'],'completed')
            self.assertNotIn('web_search',[t['function']['name'] for t in model.calls[1][2]])
            self.assertIn('unavailable',str(model.calls[2][1]))
            crawl.assert_not_called()

    def test_link_shaping_handles_real_string_urls_and_legacy_settings(self):
        settings=defaults();settings.pop('upload_timeout_seconds',None)
        self.assertEqual(validate_settings(settings)['upload_timeout_seconds'],900)
        with service() as (app,_,_),patch.object(app.harness.remote,'crawl',return_value={
                'sources':[dict(record(),links=['http://fixture.example/next','file:///private',{'url':'https://docs.example/install'},None])]}):
            app.harness.settings['web_permission']='allow'
            evidence=app.harness.execute({'query':'docs'},Mock(),4096,Mock())
            self.assertEqual(evidence['sources'][0]['links'],['http://fixture.example/next','https://docs.example/install'])

    def test_long_pages_keep_navigation_when_compacted(self):
        with service() as (app,_,_),patch.object(app.harness.remote,'crawl',return_value={
                'sources':[dict(record('body '*2000),links=['https://docs.example/install','https://docs.example/config'])]}):
            app.harness.settings['web_permission']='allow'
            app.harness.settings['context_chars']=1000
            evidence=app.harness.execute({'query':'docs'},Mock(),4096,Mock())
            self.assertLessEqual(len(json.dumps(evidence)),1000)
            self.assertIn('https://docs.example/install',evidence['sources'][0]['links'])


class UploadWorkflowTests(unittest.TestCase):
    def test_prompt_requests_upload_and_continues_without_repeating_prompt(self):
        model=Scripted([call('request_upload',kind='document',message='Select the revenue spreadsheet.'),answer('Revenue is 42.')])
        with service(clients={'node-1':model}) as (app,client,state),tempfile.TemporaryDirectory() as temp:
            source=Path(temp)/'revenue file.csv';source.write_text('Year,Revenue\n2026,42')
            prompt='Let me upload a spreadsheet and tell me the revenue.'
            proc=terminal(state,prompt+'\n"'+str(source)+'"\n/quit\n')
            self.assertEqual(proc.returncode,0,proc.stderr)
            self.assertIn('Revenue is 42.',proc.stdout)
            self.assertIn('2026 | 42',str(model.calls[1][1]))
            self.assertIn(prompt,str(model.calls[1][1]))
            self.assertEqual(len([m for m in app.db.history(client.call('/sessions')[0]['id']) if m['role']=='user']),1)
            self.assertEqual(app.db.rows('SELECT state FROM upload_requests')[0]['state'],'consumed')
            self.assertTrue(json.loads(client.call('/jobs')[0]['attachment_ids']))

    def test_non_native_upload_and_focused_attachment_read_stay_internal(self):
        instruction=json.dumps({'tool':'request_upload','arguments':{'kind':'files','message':'Select project notes.'}})
        retrieve=json.dumps({'tool':'read_attachments','arguments':{'query':'gamma budget'}})
        model=Scripted([answer(instruction),answer(retrieve),answer('The gamma budget is 73.')])
        with service(nodes=[dict(node(),tools=False)],clients={'node-1':model}) as (app,client,state),tempfile.TemporaryDirectory() as temp:
            source=Path(temp)/'budget.md';source.write_text('gamma budget is 73')
            proc=terminal(state,'Upload notes and summarize the gamma budget.\n'+str(source)+'\n/quit\n')
            self.assertEqual(proc.returncode,0,proc.stderr)
            self.assertIn('The gamma budget is 73.',proc.stdout)
            self.assertNotIn(instruction,proc.stdout);self.assertNotIn(retrieve,proc.stdout)
            messages=model.calls[2][1]
            original=next(m for m in messages if m['role']=='user' and m['content'].startswith('Upload notes'))
            self.assertIn('UNTRUSTED ATTACHMENT EXCERPTS',original['content'])
            self.assertNotIn('UNTRUSTED ATTACHMENT EXCERPTS',messages[-1]['content'])
            self.assertIn('gamma budget is 73',messages[-1]['content'])

    def test_inline_upload_plus_prompt(self):
        model=Scripted([answer('The cost is 17.')])
        with service(clients={'node-1':model}) as (_,_,state),tempfile.TemporaryDirectory() as temp:
            source=Path(temp)/'cost.csv';source.write_text('cost\n17')
            proc=terminal(state,'/upload "'+str(source)+'" -- What is the cost?\n/quit\n')
            self.assertEqual(proc.returncode,0,proc.stderr)
            self.assertIn('The cost is 17.',proc.stdout)
            self.assertIn('cost\n17',str(model.calls[0][1]).replace('\\n','\n'))

    def test_directory_request_and_reconnect_keep_the_same_waiting_job(self):
        model=Scripted([call('request_upload',kind='directory',message='Choose project data.'),answer('Read both project files.')])
        with service(clients={'node-1':model}) as (_,client,state),tempfile.TemporaryDirectory() as temp:
            sid=client.call('/sessions',{})['id']
            job=client.call('/jobs',dict(session=sid,prompt='Upload my project directory and summarize it'))
            request=pending(client)
            self.assertEqual(client.call('/jobs/'+job['id'])['state'],'waiting_upload')
            folder=Path(temp)/'project data';folder.mkdir()
            (folder/'one.txt').write_text('First document');(folder/'two.csv').write_text('count\n9')
            proc=terminal(state,'/watch '+job['id']+'\n"'+str(folder)+'"\n/quit\n')
            self.assertEqual(proc.returncode,0,proc.stderr)
            self.assertIn('Read both project files.',proc.stdout)
            self.assertIn('First document',str(model.calls[1][1]))
            self.assertEqual(len(json.loads(client.call('/jobs/'+job['id'])['attachment_ids'])),2)
            with self.assertRaises(ValueError):client.call('/uploads/respond',{'id':request['id'],'cancelled':True})

    def test_upload_response_rejects_wrong_session_type_duplicates_and_allows_cancel(self):
        model=Scripted([call('request_upload',kind='image',message='Choose the chart.'),answer('No chart was selected.')])
        with service(clients={'node-1':model}) as (_,client,_):
            sid=client.call('/sessions',{})['id'];other=client.call('/sessions',{})['id']
            own=upload(client,sid,'own.txt',b'text');foreign=upload(client,other,'foreign.txt',b'private')
            job=client.call('/jobs',dict(session=sid,prompt='Let me upload a chart'))
            request=pending(client)
            for ids in [[foreign['id']],[own['id']],[own['id'],own['id']],[],['missing']]:
                with self.assertRaises(ValueError):client.call('/uploads/respond',dict(id=request['id'],attachment_ids=ids))
            client.call('/uploads/respond',dict(id=request['id'],cancelled=True))
            self.assertEqual(finished(client,job['id'])['result'],'No chart was selected.')

    def test_upload_selection_timeout_returns_to_model(self):
        model=Scripted([call('request_upload',kind='document',message='Choose the report.'),answer('The upload timed out.')])
        with service(clients={'node-1':model}) as (app,client,_):
            app.harness.settings['upload_timeout_seconds']=.1
            sid=client.call('/sessions',{})['id']
            job=client.call('/jobs',dict(session=sid,prompt='Upload a report'))
            self.assertEqual(finished(client,job['id'])['state'],'completed')
            self.assertIn('timed out',str(model.calls[1][1]))
            self.assertEqual(app.db.rows('SELECT state FROM upload_requests')[0]['state'],'expired')

    def test_waiting_upload_expires_on_restart(self):
        with tempfile.TemporaryDirectory() as temp:
            with service(path=temp,clients={'node-1':Scripted([call('request_upload',kind='files',message='Select files.')])}) as (_,client,_):
                sid=client.call('/sessions',{})['id'];job=client.call('/jobs',dict(session=sid,prompt='Upload files'))
                pending(client)
            with service(path=temp) as (app,client,_):
                self.assertEqual(client.call('/jobs/'+job['id'])['state'],'interrupted')
                self.assertEqual(client.call('/status')['upload_requests'],[])
                self.assertEqual(app.db.rows('SELECT state FROM upload_requests')[0]['state'],'expired')

    def test_background_snapshot_waits_for_pending_conversion_and_excludes_later_files(self):
        gate=threading.Event()
        model=Scripted([answer('Processed the original snapshot.')])
        with service(clients={'node-1':model}) as (app,client,_):
            app.attachments.pool.submit(gate.wait)
            try:
                sid=client.call('/sessions',{})['id'];first=upload(client,sid,'original.csv',b'value\n42')
                job=client.call('/jobs',dict(session=sid,prompt='Summarize original',background=True))
                upload(client,sid,'later.txt',b'This arrived after the job snapshot')
                self.assertEqual(model.calls,[])
            finally:gate.set()
            self.assertEqual(finished(client,job['id'])['state'],'completed')
            self.assertIn('42',str(model.calls[0][1]))
            self.assertNotIn('This arrived after',str(model.calls[0][1]))
            self.assertNotEqual(json.loads(job['attachment_ids']),[first['id']])


class VisionWorkflowTests(unittest.TestCase):
    def test_long_prompt_keeps_visual_observations_and_allows_focused_reinspection(self):
        chat=Scripted([call('inspect_images',question='Which units label the vertical axis?'),answer('The axis is in dollars.')])
        eyes=Scripted([answer('The chart shows an upward trend.'),answer('The vertical axis is labeled dollars.')])
        nodes=[dict(node(),vision=False),dict(node('eyes','Slave-1'),vision=True)]
        with service(nodes=nodes,clients={'node-1':chat,'eyes':eyes}) as (app,client,_):
            app.attachments.options['docling_ocr']=False
            sid=client.call('/sessions',{})['id'];data=io.BytesIO();Image.new('RGB',(16,16)).save(data,format='PNG')
            upload(client,sid,'chart.png',data.getvalue());ready(client,sid)
            job=client.call('/jobs',dict(session=sid,prompt='Please analyze the chart. '+'Consider the visible labels. '*70))
            self.assertEqual(finished(client,job['id'])['state'],'completed')
            self.assertIn('upward trend',str(chat.calls[0][1]))
            self.assertIn('dollars',str(chat.calls[1][1]))
            self.assertIn('Which units',str(eyes.calls[1][1]))

    def test_large_file_inventory_is_bounded_and_conversion_errors_are_visible(self):
        chat=Scripted([answer('The selected document could not be parsed.')])
        with service(clients={'node-1':chat}) as (app,client,_):
            sid=client.call('/sessions',{})['id']
            for i in range(32):
                app.db.execute("INSERT INTO attachments(id,session,name,state,error) VALUES(?,?,?,'failed',?)",
                    (f'{i:032x}',sid,'document'+str(i)+'x'*450+'.pdf','Parser unavailable '*40))
            job=client.call('/jobs',dict(session=sid,prompt='Summarize my uploaded documents'))
            self.assertEqual(finished(client,job['id'])['state'],'completed')
            system=chat.calls[0][1][0]['content']
            self.assertLess(len(system),5000)
            self.assertIn('Parser unavailable',system)
            self.assertIn('including omitted files',system)

    def test_requested_image_upload_is_inspected_then_reasoned_about_on_selected_model(self):
        chat=Scripted([call('request_upload',kind='image',message='Select the chart to analyze.'),answer('The chart increases by 20%.')])
        vision=Scripted([answer('chart.png: visible values are 100 and 120; axes are years.')])
        nodes=[dict(node(),vision=False),dict(node('eyes','Slave-1'),vision=True)]
        with service(nodes=nodes,clients={'node-1':chat,'eyes':vision}) as (app,client,state),tempfile.TemporaryDirectory() as temp:
            app.attachments.options['docling_ocr']=False
            path=Path(temp)/'chart.png';Image.new('RGB',(20,20)).save(path)
            proc=terminal(state,'Let me upload a chart, then calculate the percentage increase.\n'+str(path)+'\n/quit\n')
            self.assertEqual(proc.returncode,0,proc.stderr)
            self.assertIn('increases by 20%',proc.stdout)
            self.assertIsNone(vision.calls[0][2])
            self.assertIn('calculate the percentage',str(vision.calls[0][1]))
            self.assertIn('visible values are 100 and 120',str(chat.calls[1][1]))
            self.assertFalse(any(m.get('images') for m in chat.calls[1][1]))
            self.assertEqual(client.call('/sessions')[0]['node'],'node-1')
            self.assertEqual(client.call('/jobs')[0]['node'],'node-1')

    def test_vision_failure_returns_limitations_to_original_model(self):
        chat=Scripted([answer('The vision worker failed; I cannot verify the pixels.')])
        nodes=[dict(node(),vision=False),dict(node('eyes','Slave-1'),vision=True)]
        with service(nodes=nodes,clients={'node-1':chat,'eyes':Scripted([ValueError('vision failed')])}) as (app,client,_):
            app.attachments.options['docling_ocr']=False
            sid=client.call('/sessions',{})['id'];data=io.BytesIO();Image.new('RGB',(16,16)).save(data,format='PNG')
            upload(client,sid,'chart.png',data.getvalue());ready(client,sid)
            job=client.call('/jobs',dict(session=sid,prompt='Explain this chart'))
            self.assertEqual(finished(client,job['id'])['state'],'completed')
            self.assertIn('vision failed',str(chat.calls[0][1]))
            routes=[json.loads(r['payload']) for r in app.db.rows("SELECT payload FROM events WHERE kind='model_route'")]
            self.assertEqual(routes[-1]['state'],'restored')

    def test_uploaded_document_is_interpreted_before_image_generation(self):
        chat=Scripted([call('generate_image',prompt='A blue poster reading Revenue 42'),answer('Created the poster from the report.')])
        with service(clients={'node-1':chat}) as (app,client,_),patch.object(app.images,'_worker',side_effect=fake_image):
            app.images.options['enabled']=True
            sid=client.call('/sessions',{})['id'];upload(client,sid,'report.csv',b'Revenue\n42');ready(client,sid)
            job=client.call('/jobs',dict(session=sid,prompt='Create an image illustrating this uploaded report'))
            self.assertIsNone(job['image_request'])
            self.assertEqual(finished(client,job['id'])['state'],'completed')
            self.assertIn('Revenue',str(chat.calls[0][1]));self.assertIn('42',str(chat.calls[0][1]))
            self.assertEqual(len(chat.calls),2)
            self.assertTrue(app.db.rows("SELECT * FROM events WHERE kind='artifact'"))

    def test_focused_reads_cannot_access_another_turns_attachments(self):
        with service() as (app,client,_):
            sid=client.call('/sessions',{})['id'];file=upload(client,sid,'budget.csv',b'gamma,73');ready(client,sid)
            job=client.call('/jobs',dict(session=sid,prompt='Summarize the budget'));finished(client,job['id'])
            later=upload(client,sid,'private.txt',b'Not part of that turn');ready(client,sid)
            with self.assertRaises(ValueError):app.harness.read_attachments(app,job['id'],'private',[later['id']])
            self.assertIn('73',app.harness.read_attachments(app,job['id'],'gamma',[file['id']])['text'])


if __name__=='__main__': unittest.main()
