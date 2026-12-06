"""Exact table results over real CSV/XLSX snapshots and the model tool loop."""
import base64
from contextlib import redirect_stdout
from decimal import ROUND_UP,localcontext
import io
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock,patch
from xml.etree import ElementTree as ET
import zipfile

from openpyxl import Workbook,load_workbook
from server_config import defaults,validate_uploads
from table_analysis import analyze,validate_query
import attachments
from tests.test_hal import service,node,Scripted,answer,call,finished,ROOT
from tests.test_uploads_routing import ready

ID='a'*32


class AnalysisTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup)
        self.path=Path(self.temp.name)/'data.csv';self.options=defaults()['uploads']

    def run_table(self,text,operation='describe',**query):
        self.path.write_text(text)
        return analyze(self.path,dict(attachment_id=ID,operation=operation,**query),self.options)

    def test_describe_disambiguates_headers_and_reports_missing_and_mixed_cells(self):
        result=self.run_table('Value,Value,Value__2,\n0.1,7,8,code\n0.2,,9,other\n\n')
        self.assertEqual(result['columns'],['Value','Value__2','Value__2__2','column_4'])
        self.assertEqual(result['summary'][0]['sum'],'0.3')
        self.assertEqual(result['summary'][1]['missing'],1)
        self.assertEqual(result['summary'][3]['nonnumeric'],2)
        self.assertEqual(result['counts']['rows_matched'],2)
        self.assertEqual(result['counts']['blank_rows'],1)

    def test_grouped_decimal_metrics_are_exact_and_sorted_numerically(self):
        result=self.run_table('Region,Amount\nWest,0.1\nEast,2\nWest,0.2\n','aggregate',group_by=['Region'],
            metrics=[{'op':'sum','column':'Amount','as':'total'},{'op':'mean','column':'Amount','as':'average'},
                     {'op':'min','column':'Amount','as':'low'},{'op':'max','column':'Amount','as':'high'},
                     {'op':'count','as':'n'}],sort=[{'column':'total','direction':'desc'}])
        self.assertEqual(result['rows'],[['East','2','2','2','2',1],['West','0.3','0.15','0.1','0.2',2]])
        self.assertFalse(result['formula_evaluation'])
        result=self.run_table('Amount\n100000000000000000000\n0.1\n-100000000000000000000\n',
            'aggregate',metrics=[{'op':'sum','column':'Amount'}])
        self.assertEqual(result['rows'],[['0.1']])

    def test_filters_distinguish_literal_identifiers_from_numeric_conditions(self):
        text='Code,Amount,Region\n001,2,West\n1,10,West\n2,,East\n3,5,West\n'
        result=self.run_table(text,'select',filters=[{'column':'Code','op':'eq','value':'001'}])
        self.assertEqual(result['rows'],[['001','2','West']])
        result=self.run_table(text,'select',columns=['Code','Amount'],filters=[{'column':'Region','op':'in','value':['West']},
            {'column':'Amount','op':'gte','value':5}],sort=[{'column':'Amount','direction':'desc'}])
        self.assertEqual(result['rows'],[['1','10'],['3','5']])
        result=self.run_table(text,'select',filters=[{'column':'Amount','op':'is_empty'}])
        self.assertEqual(result['rows'][0][0],'2')

    def test_top_rows_are_bounded_but_scan_counts_cover_the_entire_source(self):
        text='Value\n'+'\n'.join(str(i) for i in range(3000))+'\n'
        result=self.run_table(text,'select',limit=3,sort=[{'column':'Value','direction':'desc'}])
        self.assertEqual(result['rows'],[['2999'],['2998'],['2997']])
        self.assertEqual(result['counts']['rows_matched'],3000)
        self.assertEqual(result['source_rows'],[3001,3000,2999])
        self.assertTrue(result['preview_truncated'])

    def test_descending_sort_keeps_missing_values_last_and_ties_stable(self):
        result=self.run_table('Name,Value\nA,2\nB,10\nC,\nD,2\n','select',sort=[{'column':'Value','direction':'desc'}])
        self.assertEqual([r[0] for r in result['rows']],['B','A','D','C'])

    def test_nonnumeric_values_require_explicit_skip_and_never_become_zero(self):
        with self.assertRaisesRegex(ValueError,'nonnumeric'):
            self.run_table('Value\n0.1\nunknown\n','aggregate',metrics=[{'op':'sum','column':'Value'}])
        result=self.run_table('Value\n0.1\nunknown\n','aggregate',metrics=[{'op':'sum','column':'Value'}],on_invalid='skip')
        self.assertEqual(result['rows'],[['0.1']])
        self.assertEqual(result['metric_quality']['sum_Value']['excluded_nonnumeric'],1)
        result=self.run_table('Value\nunknown\n','aggregate',metrics=[{'op':'sum','column':'Value'}],on_invalid='skip')
        self.assertEqual(result['rows'],[[None]])

    def test_multiple_metrics_preserve_independent_counts_and_quality_per_column(self):
        result=self.run_table('Group,Value,Other\nA,0.1,2\nA,0.2,4\nA,unknown,\nA,,6\n','aggregate',
            group_by=['Group'],on_invalid='skip',metrics=[{'op':'count','as':'rows'},
                {'op':'count','column':'Value','as':'present'},
                *[{'op':op,'column':'Value'} for op in ('sum','mean','min','max')],
                {'op':'sum','column':'Other','as':'other_sum'},{'op':'count','column':'Other','as':'other_present'}])
        self.assertEqual(result['rows'],[['A',4,3,'0.3','0.15','0.1','0.2','12',3]])
        for op in ('sum','mean','min','max'):
            self.assertEqual(result['metric_quality'][op+'_Value'],{'missing':1,'excluded_nonnumeric':1,'uncached_formulas':0})
        self.assertEqual(result['metric_quality']['other_sum'],{'missing':1,'excluded_nonnumeric':0,'uncached_formulas':0})

    def test_delimiter_header_and_empty_aggregate_are_explicit(self):
        result=self.run_table('Report\nRegion;Value\nWest;4\n','aggregate',header_row=2,delimiter=';',
            metrics=[{'op':'count'},{'op':'sum','column':'Value'}])
        self.assertEqual(result['rows'],[[1,'4']])
        result=self.run_table('Value\n','aggregate',metrics=[{'op':'count'},{'op':'sum','column':'Value'}])
        self.assertEqual(result['rows'],[[0,None]])

    def test_limits_error_instead_of_returning_partial_totals(self):
        self.options['table_max_rows']=2
        with self.assertRaisesRegex(ValueError,'row limit'):
            self.run_table('Value\n1\n2\n3\n','aggregate',metrics=[{'op':'sum','column':'Value'}])
        self.options['table_max_rows']=100;self.options['table_max_groups']=1
        with self.assertRaisesRegex(ValueError,'Group limit'):
            self.run_table('Region,Value\nWest,1\nEast,2\n','aggregate',group_by=['Region'])
        with self.assertRaisesRegex(ValueError,'beyond'):
            self.run_table('One\n1,2\n')

    def test_query_is_closed_data_and_does_not_accept_expressions_or_paths(self):
        base={'attachment_id':ID,'operation':'select'}
        for extra in ({'sql':'SELECT * FROM data'},{'python':'print(1)'},{'path':'/private'},
                      {'filters':[{'column':'x','op':'eval','value':'1'}]},
                      {'filters':[{'column':'x','op':'eq','value':10**120}]},
                      {'sort':[{'column':'x','direction':'random'}]}, {'limit':True},
                      {'export':'../private.xlsx'},{'columns':['x','x']}):
            with self.subTest(extra=extra),self.assertRaises(ValueError):validate_query(dict(base,**extra))
        result=self.run_table('Value\n=__import__("os")\n','select')
        self.assertTrue(result['rows'][0][0].startswith('='))

    def test_export_keeps_all_computed_rows_separate_from_the_bounded_preview(self):
        result=self.run_table('Region,Value\nA,1\nB,2\nC,3\n','aggregate',group_by=['Region'],
            metrics=[{'op':'sum','column':'Value'}],limit=1,export='totals.xlsx')
        self.assertEqual(len(result['rows']),1);self.assertEqual(len(result['_export']['rows']),3)
        self.assertEqual(result['result_rows'],3)

    def test_multiline_headers_are_normalized_and_wide_tables_can_be_browsed(self):
        result=self.run_table('"Revenue\nUSD",Region,Count\n2,West,1\n',column_offset=1,limit=1)
        self.assertEqual(result['header']['columns'][0],'Revenue USD')
        self.assertEqual(result['columns'],['Region']);self.assertEqual(result['total_columns'],3)
        self.assertTrue(result['columns_truncated'])

    def test_nonterminating_mean_has_fixed_rounding_independent_of_caller_context(self):
        with localcontext() as context:
            context.rounding=ROUND_UP
            result=self.run_table('Value\n0\n0\n1\n','aggregate',metrics=[{'op':'mean','column':'Value'}])
        self.assertEqual(result['rows'],[['0.'+'3'*34]])

    def workbook(self,cached=False):
        self.path=Path(self.temp.name)/'data.xlsx';book=Workbook();sheet=book.active;sheet.title='Sales'
        sheet.append(['Name','Value']);sheet.append(['actual',2]);sheet.append(['formula','=2*3'])
        sheet.append(['literal','=NOT_A_FORMULA']);sheet['B4'].data_type='s';book.save(self.path);book.close()
        if cached:
            with zipfile.ZipFile(self.path) as source:parts={name:source.read(name) for name in source.namelist()}
            root=ET.fromstring(parts['xl/worksheets/sheet1.xml']);ns={'m':'http://schemas.openxmlformats.org/spreadsheetml/2006/main'}
            root.find('.//m:c[@r="B3"]/m:v',ns).text='6'
            parts['xl/worksheets/sheet1.xml']=ET.tostring(root)
            with zipfile.ZipFile(self.path,'w') as out:
                for name,data in parts.items():out.writestr(name,data)

    def test_xlsx_sheet_formula_cache_and_literal_strings_are_distinguished(self):
        self.workbook()
        result=analyze(self.path,{'attachment_id':ID,'operation':'describe'},self.options)
        self.assertEqual(result['source']['sheets'],['Sales'])
        self.assertEqual(result['counts']['formula_cells'],1)
        self.assertEqual(result['counts']['uncached_formula_cells'],1)
        with self.assertRaisesRegex(ValueError,'cached'):
            analyze(self.path,dict(attachment_id=ID,operation='aggregate',metrics=[{'op':'sum','column':'Value'}]),self.options)
        self.workbook(cached=True)
        result=analyze(self.path,dict(attachment_id=ID,operation='aggregate',filters=[{'column':'Name','op':'ne','value':'literal'}],
            metrics=[{'op':'sum','column':'Value'}]),self.options)
        self.assertEqual(result['rows'],[['8']]);self.assertEqual(result['counts']['uncached_formula_cells'],0)
        with self.assertRaisesRegex(ValueError,'Unknown worksheet'):
            analyze(self.path,dict(attachment_id=ID,operation='describe',sheet='missing'),self.options)

    def test_uncached_formula_filters_fail_or_report_explicit_skipped_rows(self):
        self.workbook()
        query=dict(attachment_id=ID,operation='select',filters=[{'column':'Value','op':'gte','value':1}])
        with self.assertRaisesRegex(ValueError,'uncached'):analyze(self.path,query,self.options)
        result=analyze(self.path,dict(query,on_invalid='skip'),self.options)
        self.assertEqual(result['rows'],[['actual',2]])
        self.assertEqual(result['counts']['rows_skipped_for_unknown_filters_or_groups'],1)
        with self.assertRaisesRegex(ValueError,'uncached formula'):
            analyze(self.path,dict(attachment_id=ID,operation='aggregate',metrics=[{'op':'count','column':'Value'}]),self.options)

    def test_text_preprocessing_does_not_label_literal_equals_strings_as_formulas(self):
        self.workbook()
        text,_=attachments.workbook_text(self.path,200000)
        self.assertIn('[formula: =2*3;',text)
        self.assertIn('literal | =NOT_A_FORMULA',text)
        self.assertNotIn('[formula: =NOT_A_FORMULA',text)

    def test_formula_headers_require_cached_labels_instead_of_using_formula_code(self):
        self.workbook();book=load_workbook(self.path);book['Sales']['A1']='="Name"';book.save(self.path);book.close()
        query=dict(attachment_id=ID,operation='describe')
        with self.assertRaisesRegex(ValueError,'Header formula'):analyze(self.path,query,self.options)
        with zipfile.ZipFile(self.path) as source:parts={name:source.read(name) for name in source.namelist()}
        root=ET.fromstring(parts['xl/worksheets/sheet1.xml']);ns={'m':'http://schemas.openxmlformats.org/spreadsheetml/2006/main'}
        cell=root.find('.//m:c[@r="A1"]',ns);cell.set('t','str');cell.find('m:v',ns).text='Name'
        parts['xl/worksheets/sheet1.xml']=ET.tostring(root)
        with zipfile.ZipFile(self.path,'w') as out:
            for name,data in parts.items():out.writestr(name,data)
        self.assertEqual(analyze(self.path,query,self.options)['columns'][0],'Name')


class AnalysisWorkflowTests(unittest.TestCase):
    def test_json_tool_protocol_keeps_the_exact_result_in_model_context(self):
        model=Scripted([])
        with service(nodes=[dict(node(),tools=False)],clients={'node-1':model}) as (_,client,_):
            sid=client.call('/sessions',{})['id'];file=client.call('/uploads',{'session':sid,'name':'data.csv','data':base64.b64encode(b'Value\n0.1\n0.2').decode()})
            ready(client,sid)
            query=dict(attachment_id=file['id'],operation='aggregate',metrics=[{'op':'sum','column':'Value'}])
            model.scripts=iter([answer(json.dumps({'tool':'analyze_table','arguments':query})),answer('The sum is 0.3.')])
            job=client.call('/jobs',{'session':sid,'prompt':'Calculate the sum.'})
            self.assertEqual(finished(client,job['id'])['state'],'completed')
            self.assertIn('[["0.3"]]',model.calls[1][1][-1]['content'])

    def test_real_tool_worker_computes_beyond_text_preview_and_exports_verified_xlsx(self):
        model=Scripted([])
        with service(clients={'node-1':model}) as (app,client,state):
            sid=client.call('/sessions',{})['id'];raw=('Region,Amount\n'+'West,0.1\n'*1500).encode()
            file=client.call('/uploads',{'session':sid,'name':'sales.csv','data':base64.b64encode(raw).decode()})
            self.assertTrue(ready(client,sid)[0]['metadata']['truncated'])
            query=dict(attachment_id=file['id'],operation='aggregate',group_by=['Region'],
                metrics=[{'op':'sum','column':'Amount','as':'total'}],export='totals.xlsx')
            model.scripts=iter([call('analyze_table',**query),answer('The computed total is 150.')])
            proc=subprocess.run([sys.executable,str(ROOT/'teletype.py'),'--state-dir',str(state)],
                input='Calculate the total by region and save a workbook.\n/quit\n',text=True,capture_output=True,timeout=10)
            self.assertEqual(proc.returncode,0,proc.stderr);self.assertIn('FILE>',proc.stdout)
            result=json.loads(next(m['content'] for m in model.calls[1][1] if m['role']=='tool'))
            self.assertEqual(result['rows'],[['West','150']]);self.assertEqual(result['counts']['rows_matched'],1500)
            self.assertEqual(result['source']['sha256'],file['metadata']['sha256'])
            book=load_workbook(next((state/'downloads').glob('*.xlsx')),read_only=True,data_only=True)
            try:self.assertEqual(book['Analysis']['B2'].value,150)
            finally:book.close()
            self.assertEqual(len(app.db.rows("SELECT * FROM events WHERE kind='table_result'")),1)
            self.assertEqual(list(app.attachments.root.glob('analysis-*')),[])

    def test_analysis_cannot_read_another_session_or_later_snapshot(self):
        with service() as (app,client,_):
            sid=client.call('/sessions',{})['id'];other=client.call('/sessions',{})['id']
            job=client.call('/jobs',{'session':sid,'prompt':'Hello'});finished(client,job['id'])
            file=client.call('/uploads',{'session':other,'name':'private.csv','data':base64.b64encode(b'x\n1').decode()})
            ready(client,other)
            with self.assertRaises(ValueError):app.harness.analyze_table(app,job['id'],sid,dict(attachment_id=file['id'],operation='describe'))
            with self.assertRaises(ValueError):app.attachments.analyze(file['id'],sid,dict(attachment_id=file['id'],operation='describe'))

    def test_analysis_timeout_kills_worker_and_releases_cpu_slot(self):
        with service() as (app,client,_):
            sid=client.call('/sessions',{})['id'];file=client.call('/uploads',{'session':sid,'name':'data.csv','data':base64.b64encode(b'x\n1').decode()})
            ready(client,sid);app.attachments.options['analysis_timeout_seconds']=.05
            process=Mock();process.poll.return_value=None
            with patch.object(attachments.subprocess,'Popen',return_value=process),self.assertRaisesRegex(ValueError,'timed out'):
                app.attachments.analyze(file['id'],sid,dict(attachment_id=file['id'],operation='describe'))
            process.kill.assert_called_once();process.wait.assert_called_once()
            self.assertTrue(app.attachments.analysis_lock.acquire(blocking=False));app.attachments.analysis_lock.release()
            self.assertEqual(list(app.attachments.root.glob('analysis-*')),[])

    def test_tampered_private_snapshot_is_not_reported_as_the_original_source(self):
        with service() as (app,client,_):
            sid=client.call('/sessions',{})['id'];file=client.call('/uploads',{'session':sid,'name':'data.csv','data':base64.b64encode(b'x\n1').decode()})
            ready(client,sid)
            path=Path(app.db.rows('SELECT path FROM attachments WHERE id=?',(file['id'],))[0]['path'])
            path.write_text('x\n999')
            with self.assertRaisesRegex(ValueError,'snapshot changed'):
                app.attachments.analyze(file['id'],sid,dict(attachment_id=file['id'],operation='describe'))

    def test_existing_configuration_inherits_bounded_analysis_and_diagram_defaults(self):
        value=defaults()['uploads']
        for key in ('table_max_rows','table_max_groups','analysis_timeout_seconds','document_images',
                    'document_max_images','document_image_budget_bytes','document_image_scale'):value.pop(key)
        validated=validate_uploads(value)
        self.assertEqual(validated['table_max_rows'],100000);self.assertTrue(validated['document_images'])
        for change in ({'table_max_rows':True},{'table_max_groups':0},{'analysis_timeout_seconds':9999},
                       {'document_max_images':1000},{'document_image_scale':float('nan')}):
            with self.assertRaises(ValueError):validate_uploads(dict(validated,**change))


if __name__=='__main__':unittest.main()
