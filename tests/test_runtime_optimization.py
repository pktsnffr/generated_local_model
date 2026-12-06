"""Bound hot-path work without changing evidence, stream replay or file safety."""
import base64
from contextlib import contextmanager
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

import attachments
from openpyxl import Workbook
from halServer import Store, TokenBuffer
from Harness import Harness
from tests.test_hal import service, Scripted, answer, finished, until
from tests.test_uploads_routing import ready


@contextmanager
def query_log(database):
    original=database.rows;queries=[]
    def read(sql,params=()):
        queries.append(sql)
        return original(sql,params)
    with patch.object(database,'rows',side_effect=read): yield queries


class AttachmentHotPathTests(unittest.TestCase):
    def test_background_snapshot_keeps_order_scope_and_immutable_attachment_data(self):
        with service() as (app,client,_):
            source=app.session();other=app.session();messages=[]
            with app.db.connection() as database:
                for i in range(100):
                    for role in ('user','assistant'):
                        message={'role':role,'content':f'{i}: {role} content'};messages.append(message)
                        database.execute('INSERT INTO messages(session,role,payload) VALUES(?,?,?)',(source,role,json.dumps(message)))
                database.execute('INSERT INTO messages(session,role,payload) VALUES(?,?,?)',
                    (source,'tool',json.dumps({'role':'tool','content':'private intermediate result'})))
                for identifier,session in [('a'*32,source),('b'*32,other)]:
                    database.execute("INSERT INTO attachments(id,session,name,state,text,metadata,path) VALUES(?,?,?,'ready',?,?,?)",
                        (identifier,session,'report.txt','Report evidence '*10000,'{"sha256":"fixture"}','/private/snapshot/'+identifier))
            job=client.call('/jobs',{'session':source,'prompt':'Review the prior conversation.','background':True})
            self.assertEqual(finished(client,job['id'])['state'],'completed')
            history=app.db.history(job['session'])
            self.assertEqual(history[:len(messages)],messages)
            self.assertEqual(len(history),len(messages)+2)
            self.assertTrue(all('private intermediate' not in m['content'] for m in history))
            clone=app.attachments.list(job['session']);self.assertEqual(len(clone),1)
            self.assertNotEqual(clone[0]['id'],'a'*32);self.assertEqual(clone[0]['metadata']['sha256'],'fixture')
            app.db.execute("UPDATE attachments SET active=0 WHERE id=?",('a'*32,))
            evidence=app.attachments.evidence([clone[0]['id']],'Report',1000)
            self.assertIn('Report evidence',evidence['text'])
            self.assertEqual(len(app.db.history(other)),0)

    def test_metadata_batch_has_one_query_no_document_bodies_and_preserves_order(self):
        with service() as (app,_,_):
            sid=app.session();other=app.session()
            for identifier,name,session in [('a','one.txt',sid),('b','two.txt',sid),('secret','private.txt',other)]:
                app.db.execute("INSERT INTO attachments(id,session,name,state,text) VALUES(?,?,?,'ready',?)",
                               (identifier,session,name,'Large document body. '*10000))
            with query_log(app.db) as queries:
                rows=app.attachments.get_many(['b','a'],sid)
            self.assertEqual(len(queries),1)
            self.assertEqual([row['id'] for row in rows],['b','a'])
            self.assertTrue(all('text' not in row and 'path' not in row for row in rows))
            self.assertNotIn('SELECT *',queries[0])
            with self.assertRaises(ValueError): app.attachments.get_many(['secret'],sid)

    def test_evidence_and_image_lookups_are_batched_for_large_directories(self):
        with service() as (app,_,_):
            sid=app.session();identifiers=[]
            for i in range(32):
                identifier=f'{i:032x}';identifiers.append(identifier)
                text='Generic project detail. '*500
                if i==31: text+='\nThe target budget is 73.'
                app.db.execute("INSERT INTO attachments(id,session,name,state,text) VALUES(?,?,?,'ready',?)",
                               (identifier,sid,f'file-{i}.txt',text))
            with query_log(app.db) as queries:
                evidence=app.attachments.evidence(identifiers,'target budget',2000)
            self.assertEqual(len(queries),1)
            self.assertIn('target budget is 73',evidence['text'])
            self.assertLessEqual(len(evidence['text']),2000)
            app.db.execute("UPDATE attachments SET image='/not-opened-by-this-query' WHERE id=?",(identifiers[-1],))
            with query_log(app.db) as queries:
                self.assertEqual(app.attachments.image_ids(identifiers),[identifiers[-1]])
            self.assertEqual(len(queries),1)
            app.db.execute("UPDATE attachments SET state='failed' WHERE id=?",(identifiers[-1],))
            self.assertFalse(app.attachments.has_images(identifiers))

    def test_source_upload_is_read_as_evidence_without_execution(self):
        model=Scripted([answer('The script writes a marker file.')])
        with service(clients={'node-1':model}) as (_,client,_),tempfile.TemporaryDirectory() as temp:
            marker=Path(temp)/'must-not-be-created'
            source=f'from pathlib import Path\nPath({str(marker)!r}).write_text("executed")\n'
            sid=client.call('/sessions',{})['id']
            client.call('/uploads',{'session':sid,'name':'example.py','data':base64.b64encode(source.encode()).decode()})
            self.assertEqual(ready(client,sid)[0]['state'],'ready')
            job=client.call('/jobs',{'session':sid,'prompt':'Explain the marker file behavior in example.py'})
            self.assertEqual(finished(client,job['id'])['state'],'completed')
            self.assertIn('write_text',str(model.calls[0][1]))
            self.assertFalse(marker.exists())

    def test_extensionless_build_files_use_text_reader(self):
        with service() as (_,client,_),tempfile.TemporaryDirectory() as temp:
            folder=Path(temp);docker=folder/'Dockerfile';docker.write_text('FROM python:3.12\nRUN echo example')
            make=folder/'Makefile';make.write_text('test:\n\tpython -m unittest')
            files,_=attachments.collect_paths([folder],dict(max_file_bytes=10000,max_batch_files=10,max_batch_bytes=100000))
            self.assertEqual({path.name for path,_ in files},{'Dockerfile','Makefile'})
            sid=client.call('/sessions',{})['id']
            for path in (docker,make):
                client.call('/uploads',{'session':sid,'name':path.name,'data':base64.b64encode(path.read_bytes()).decode()})
            rows=ready(client,sid)
            self.assertTrue(all(row['state']=='ready' and row['metadata']['parser']=='text' for row in rows))

    def test_small_spreadsheet_does_not_expand_into_empty_grid(self):
        with tempfile.TemporaryDirectory() as temp:
            path=Path(temp)/'small.xlsx';workbook=Workbook();sheet=workbook.active
            sheet.append(['Revenue',42]);sheet.append(['Total','=B1*2']);workbook.save(path);workbook.close()
            text,metadata=attachments.workbook_text(path,200000)
            self.assertLess(len(text),200)
            self.assertEqual(len(text.splitlines()),3)
            self.assertIn('=B1*2',text)
            self.assertFalse(metadata['truncated'])

    def test_tabular_row_and_column_limits_remain_visible_after_preprocessing(self):
        with tempfile.TemporaryDirectory() as temp:
            path=Path(temp)/'wide.csv';path.write_text(','.join(str(i) for i in range(101)))
            options=attachments.settings(temp)
            result=attachments.preprocess(path,options)
            self.assertTrue(result['truncated'])
            path.write_text('value\n'+'1\n'*1001)
            result=attachments.preprocess(path,options)
            self.assertTrue(result['truncated'])

    def test_spreadsheet_native_default_avoids_docling_and_explicit_option_remains(self):
        with tempfile.TemporaryDirectory() as temp:
            path=Path(temp)/'budget.xlsx';workbook=Workbook();workbook.active.append(['Revenue',42])
            workbook.save(path);workbook.close();options=attachments.settings(temp)
            with patch.object(attachments,'docling_convert') as docling:
                result=attachments.preprocess(path,options)
                self.assertEqual(result['parser'],'openpyxl')
                self.assertIn('Revenue | 42',result['text'])
                docling.assert_not_called()
            with patch.object(attachments,'docling_convert',return_value=('Structured workbook',{'tables':[]})) as docling:
                result=attachments.preprocess(path,dict(options,spreadsheet_parser='docling'))
                self.assertEqual(result['parser'],'docling')
                self.assertEqual(result['metadata']['docling'],{'tables':[]})
                docling.assert_called_once()

    def test_spreadsheet_declared_dimension_limits_are_reported(self):
        with tempfile.TemporaryDirectory() as temp:
            path=Path(temp)/'tall.xlsx';workbook=Workbook();sheet=workbook.active
            for i in range(1001): sheet.append([i])
            workbook.save(path);workbook.close()
            result=attachments.preprocess(path,attachments.settings(temp))
            self.assertTrue(result['truncated'])


class ContextHistoryTests(unittest.TestCase):
    def test_old_transcript_is_not_deserialized_to_build_recent_context(self):
        with tempfile.TemporaryDirectory() as temp:
            db=Store(Path(temp)/'chat.db')
            with db.connection() as connection:
                for i in range(1000):
                    for role in ('user','assistant'):
                        value={'role':role,'content':f'old turn {i} '+'x'*1000}
                        connection.execute('INSERT INTO messages(session,role,payload) VALUES(?,?,?)',('main',role,json.dumps(value)))
            latest=[{'role':'user','content':'Current task'},
                    {'role':'assistant','content':'','tool_calls':[{'function':{'name':'web_search','arguments':{'query':'docs'}}}]},
                    {'role':'tool','tool_name':'web_search','content':'{"sources": []}'}]
            for value in latest: db.message('main',value)
            original=json.loads
            with patch('halServer.json.loads',wraps=original) as decode:
                result=db.context_history('main',1000)
            self.assertEqual(result,latest)
            self.assertEqual(decode.call_count,3)
            self.assertEqual(len(db.history('main')),2003)

    def test_oversized_latest_turn_is_retained_for_harness_compaction(self):
        with tempfile.TemporaryDirectory() as temp:
            db=Store(Path(temp)/'chat.db')
            db.message('main',{'role':'user','content':'Earlier turn'})
            latest=[{'role':'user','content':'Latest task'},
                    {'role':'assistant','content':'','tool_calls':[{'function':{'name':'web_crawl','arguments':{'url':'https://example.org'}}}]},
                    {'role':'tool','content':json.dumps({'sources':[{'text':'x'*10000}]})}]
            for value in latest: db.message('main',value)
            self.assertEqual(db.context_history('main',100),latest)

    def test_query_plans_use_session_and_job_indexes(self):
        with tempfile.TemporaryDirectory() as temp:
            db=Store(Path(temp)/'chat.db')
            statements=[("SELECT payload FROM messages WHERE session=? ORDER BY id DESC",('main',)),
                        ("SELECT payload FROM events WHERE job=? AND kind='vision_result' ORDER BY id DESC LIMIT 1",('job',)),
                        ("SELECT * FROM events WHERE job=? AND id>? ORDER BY id LIMIT 500",('job',0))]
            for statement,args in statements:
                plan=' '.join(str(row['detail']) for row in db.rows('EXPLAIN QUERY PLAN '+statement,args))
                self.assertIn('USING INDEX',plan)
                self.assertNotIn('SCAN ',plan)


class StreamBatchTests(unittest.TestCase):
    def test_fast_burst_coalesces_transactions_and_preserves_exact_replay(self):
        db=Mock();buffer=TokenBuffer(db,'job',clock=lambda:0,max_chars=256)
        chunks=['abcdef']*1000
        for chunk in chunks: buffer.write(chunk)
        buffer.flush()
        values=[call.args[2] for call in db.event.call_args_list]
        self.assertEqual(values[0],chunks[0])
        self.assertEqual(''.join(values),''.join(chunks))
        self.assertLess(len(values),30)
        self.assertTrue(all(call.args[:2]==('job','token') for call in db.event.call_args_list))

    def test_stream_progress_flushes_after_interval(self):
        db=Mock();clock=Mock(return_value=0);buffer=TokenBuffer(db,'job',clock=clock)
        buffer.write('first');clock.return_value=.01;buffer.write(' second')
        self.assertEqual(db.event.call_count,1)
        clock.return_value=.06;buffer.write(' third')
        self.assertEqual(db.event.call_args.args[2],' second third')

    def test_stream_failure_flushes_pending_text_before_failed_event(self):
        class Broken:
            def stream(self,*args,**kwargs):
                yield {'message':{'content':'Partial '}}
                yield {'message':{'content':'answer'}}
                raise ValueError('fixture stream failed')
        with service(clients={'node-1':Broken()}) as (app,client,_):
            sid=client.call('/sessions',{})['id']
            job=client.call('/jobs',{'session':sid,'prompt':'Hello'})
            self.assertEqual(finished(client,job['id'])['state'],'failed')
            until(lambda:app.db.rows("SELECT id FROM events WHERE job=? AND kind='failed'",(job['id'],)))
            events=app.db.rows('SELECT kind,payload FROM events WHERE job=? ORDER BY id',(job['id'],))
            self.assertEqual(''.join(json.loads(row['payload']) for row in events if row['kind']=='token'),'Partial answer')
            self.assertEqual(events[-1]['kind'],'failed')


class ContextShapingTests(unittest.TestCase):
    def test_bulk_compaction_preserves_source_labels_navigation_and_original_data(self):
        for body in ('Documented fact. '*700,'文書の事実。'*1200,'Quoted "text"\n'*700):
            original={'untrusted_source_data':True,'sources':[dict(source_id=f'S{i}',url=f'https://docs.example/{i}',
                text=body,title='Docs',links=['https://docs.example/install']) for i in range(5)]}
            result=Harness.compact(original,3000)
            self.assertLessEqual(len(json.dumps(result)),3000)
            self.assertEqual([s['source_id'] for s in result['sources']],['S0','S1','S2','S3','S4'])
            self.assertTrue(all(s['links']==['https://docs.example/install'] for s in result['sources']))
            self.assertTrue(all(s['text']==body for s in original['sources']))

    def test_bulk_table_compaction_preserves_whole_numbers_row_alignment_and_counts(self):
        value='12345678901234567890.00000000000000000001'
        original={'untrusted_table_data':True,'operation':'select','columns':['Value'],'rows':[[value] for _ in range(100)],
            'source_rows':list(range(2,102)),'counts':{'rows_matched':100}}
        result=Harness.compact(original,1000)
        self.assertLessEqual(len(json.dumps(result)),1000)
        self.assertEqual(result['counts'],{'rows_matched':100})
        self.assertTrue(result['preview_truncated']);self.assertTrue(result['rows'])
        self.assertTrue(all(row==[value] for row in result['rows']))
        self.assertEqual(result['source_rows'],list(range(2,len(result['rows'])+2)))
        self.assertEqual(len(original['rows']),100)


if __name__=='__main__': unittest.main()
