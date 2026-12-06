"""Bounded declarative CSV/XLSX analysis. No expressions, SQL or code evaluation."""
from contextlib import contextmanager
import csv
from datetime import date, datetime, time
from decimal import Decimal, InvalidOperation, ROUND_HALF_EVEN, localcontext
from functools import cmp_to_key
import heapq
import json
import math
from pathlib import Path
import re

TABLE_TOOL={'type':'function','function':{'name':'analyze_table','description':
    'Compute verified results from an uploaded CSV/TSV/XLSX. Use describe to discover columns/sheets, '
    'select for filtered/sorted rows, aggregate for grouped metrics. filters=[{column,op,value?}] are ANDed; '
    'ops eq/ne/gt/gte/lt/lte/contains/in/is_empty/not_empty. '
    'metrics=[{op:sum|mean|min|max|count,column?,as?}]; group_by=[column]; sort=[{column,direction:asc|desc}]. '
    'Use exact returned decimal strings in your answer. Missing formula caches are reported, never evaluated. '
    'Optional export filename (.xlsx/.csv/.json) creates a file from the complete computed result.',
    'parameters':{'type':'object','properties':{
        'attachment_id':{'type':'string'},'operation':{'type':'string','enum':['describe','select','aggregate']},
        'sheet':{'type':'string'},'header_row':{'type':'integer'},'delimiter':{'type':'string'},
        'column_offset':{'type':'integer','description':'Describe: skip this many columns to browse a wide table; limit controls columns per page.'},
        'columns':{'type':'array','items':{'type':'string'}},'filters':{'type':'array','items':{'type':'object'}},
        'group_by':{'type':'array','items':{'type':'string'}},'metrics':{'type':'array','items':{'type':'object'}},
        'sort':{'type':'array','items':{'type':'object'}},'limit':{'type':'integer'},
        'on_invalid':{'type':'string','enum':['error','skip']},'export':{'type':'string'}},
        'required':['attachment_id','operation'],'additionalProperties':False}}}

TABLE_INSTRUCTIONS='''Use analyze_table for arithmetic, filtering, summaries and grouped totals
on uploaded CSV/TSV/XLSX files instead of calculating from bounded text excerpts.
First describe unfamiliar columns/sheets, then compute. Report excluded/missing
values and formula-cache limitations. This tool reads the original stored snapshot;
its preview is bounded but its counts cover the complete scanned table. Request
export when the user wants a computed spreadsheet or data file. Never invent results.
'''

OPS={'sum','mean','min','max','count'}
FILTERS={'eq','ne','gt','gte','lt','lte','contains','in','is_empty','not_empty'}
NUMBER=re.compile(r'^[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?$')


def _label(value):
    if (not isinstance(value,str) or not 1<=len(value)<=200
            or any(ord(c)<32 for c in value)):
        raise ValueError('Column names and metric aliases must be 1–200 characters without controls')
    return value


def _columns(value,maximum):
    if not isinstance(value,list) or not 1<=len(value)<=maximum:
        raise ValueError('Invalid column list')
    result=[_label(v) for v in value]
    if len(set(result))!=len(result):raise ValueError('Duplicate selected/grouping columns')
    return result


def validate_query(value):
    keys={'attachment_id','operation','sheet','header_row','delimiter','column_offset','columns','filters',
          'group_by','metrics','sort','limit','on_invalid','export'}
    if not isinstance(value,dict) or set(value)-keys or not {'attachment_id','operation'}<=set(value):
        raise ValueError('Provide attachment_id, operation and only supported table options')
    try: raw=json.dumps(value,allow_nan=False)
    except (ValueError,TypeError,RecursionError) as exc:raise ValueError('Invalid table query JSON') from exc
    if len(raw.encode())>65536:raise ValueError('Table query exceeds 64 KiB')
    if not isinstance(value['attachment_id'],str) or not re.fullmatch(r'[0-9a-f]{32}',value['attachment_id']):
        raise ValueError('Choose an attachment ID from the current turn')
    if value['operation'] not in ('describe','select','aggregate'):raise ValueError('Unknown table operation')
    for key,low,high,default in [('header_row',1,1000,1),('limit',1,100,20),('column_offset',0,99,0)]:
        n=value.get(key,default)
        if type(n) is not int or not low<=n<=high:raise ValueError(f'{key} must be {low}–{high}')
    if 'sheet' in value and (not isinstance(value['sheet'],str) or not 1<=len(value['sheet'])<=31):
        raise ValueError('sheet must be an XLSX worksheet name')
    if value.get('delimiter',',') not in (',','\t',';','|'):raise ValueError('Unsupported delimiter')
    if value.get('on_invalid','error') not in ('error','skip'):raise ValueError('on_invalid must be error or skip')
    for key,maximum in [('columns',100),('group_by',4)]:
        if key in value:_columns(value[key],maximum)
    filters=value.get('filters',[])
    if not isinstance(filters,list) or len(filters)>12:raise ValueError('Use at most 12 filters')
    for item in filters:
        if not isinstance(item,dict) or set(item)-{'column','op','value'} or not {'column','op'}<=set(item):
            raise ValueError('Each filter needs column, op and optional value')
        _label(item['column']);op=item['op']
        if not isinstance(op,str) or op not in FILTERS:raise ValueError('Unknown filter operator')
        if op in ('is_empty','not_empty'):
            if 'value' in item:raise ValueError('Empty checks do not take a value')
        else:
            if 'value' not in item:raise ValueError('Filter needs a value')
            values=item['value'] if op=='in' else [item['value']]
            if not isinstance(values,list) or len(values)>100 or any(type(v) not in (str,int,float,bool,type(None)) for v in values):
                raise ValueError('Filter values must be scalars (at most 100 for in)')
            if any(type(v) in (int,float) and _number(v) is None for v in values):
                raise ValueError('Numeric filter value exceeds supported precision/range')
            if op in ('gt','gte','lt','lte') and type(item['value']) not in (str,int,float):
                raise ValueError('Ordered filters need a number or text value')
            if op=='contains' and not isinstance(item['value'],str):raise ValueError('contains needs a text value')
    metrics=value.get('metrics',[])
    if not isinstance(metrics,list) or len(metrics)>16:raise ValueError('Use at most 16 metrics')
    for item in metrics:
        if not isinstance(item,dict) or set(item)-{'op','column','as'} or 'op' not in item:
            raise ValueError('Each metric needs op, optional column and optional as')
        if not isinstance(item['op'],str) or item['op'] not in OPS:raise ValueError('Unknown metric operator')
        if item['op']!='count' and 'column' not in item:raise ValueError('Numeric metrics need a column')
        for key in ('column','as'):
            if key in item:_label(item[key])
    sort=value.get('sort',[])
    if not isinstance(sort,list) or len(sort)>4:raise ValueError('Use at most four sort columns')
    for item in sort:
        if (not isinstance(item,dict) or set(item)-{'column','direction'} or 'column' not in item
                or item.get('direction','asc') not in ('asc','desc')):raise ValueError('Invalid sort option')
        _label(item['column'])
    if value['operation']!='aggregate' and ('metrics' in value or 'group_by' in value):
        raise ValueError('metrics/group_by apply to aggregate only')
    if value['operation']=='aggregate' and 'columns' in value:raise ValueError('Use group_by/metrics for aggregate columns')
    if value['operation']=='describe' and (sort or 'export' in value):raise ValueError('Use select/aggregate to sort or export rows')
    if 'column_offset' in value and value['operation']!='describe':raise ValueError('column_offset applies only to describe')
    if 'export' in value:
        name=value['export']
        if not isinstance(name,str) or not 1<=len(name)<=160 or '/' in name or '\\' in name or Path(name).suffix.lower() not in ('.csv','.json','.xlsx'):
            raise ValueError('Export must be a plain .csv, .json or .xlsx filename')
        from artifacts import _name
        _name(name)
    return value


def _blank(value):
    return value is None or isinstance(value,str) and not value.strip()


def _number(value,digits=50,maximum_exponent=100,minimum_exponent=-100):
    if isinstance(value,bool) or value is None:return None
    text=str(value).strip()
    if len(text)>digits+110 or not NUMBER.fullmatch(text):return None
    try: number=Decimal(text)
    except InvalidOperation:return None
    if not number.is_finite() or len(number.as_tuple().digits)>digits or not minimum_exponent<=number.adjusted()<=maximum_exponent:
        return None
    return number


def _scalar(value):
    if isinstance(value,(datetime,date,time)):return value.isoformat()
    if type(value) is float and not math.isfinite(value):raise ValueError('Non-finite spreadsheet cell')
    if value is None or type(value) in (str,int,float,bool):return value
    raise ValueError('Unsupported spreadsheet cell type')


def _headers(values):
    result=[];seen=set();original=[]
    for i,value in enumerate(values):
        label='' if value is None else str(_scalar(value))
        base=' '.join(label.split()) or f'column_{i+1}'
        _label(base);name=base;counter=2
        while name in seen:
            name=base[:190]+'__'+str(counter);counter+=1
        seen.add(name);result.append(name);original.append(label)
    return result,original


@contextmanager
def _table(path,query,options):
    """One streaming view of original values plus formula/cache provenance."""
    suffix=path.suffix.lower();header=query.get('header_row',1);maximum=options.get('table_max_rows',100000)
    if suffix in ('.csv','.tsv'):
        if 'sheet' in query:raise ValueError('sheet applies only to XLSX files')
        # A giant field is not useful context and should not consume parser memory.
        csv.field_size_limit(262144)
        with path.open(encoding='utf-8-sig',newline='') as source:
            reader=csv.reader(source,delimiter=query.get('delimiter','\t' if suffix=='.tsv' else ','))
            try:
                for _ in range(header):names=next(reader)
            except StopIteration:raise ValueError('Header row is outside the table') from None
            def rows():
                for index,row in enumerate(reader,header+1):
                    yield index,row,set(),set()
            yield names,{'sheet':None,'sheets':[],'delimiter':reader.dialect.delimiter},rows()
    elif suffix=='.xlsx':
        if 'delimiter' in query:raise ValueError('delimiter applies only to CSV/TSV files')
        from attachments import office_limits
        from openpyxl import load_workbook
        office_limits(path)
        values=load_workbook(path,read_only=True,data_only=True,keep_links=False)
        formulas=None
        try:
            formulas=load_workbook(path,read_only=True,data_only=False,keep_links=False)
            sheet=query.get('sheet',values.sheetnames[0])
            if sheet not in values.sheetnames:raise ValueError('Unknown worksheet; available: '+', '.join(values.sheetnames))
            data=values[sheet];raw=formulas[sheet]
            if (data.max_column or 0)>100:raise ValueError('Table exceeds the 100-column limit')
            if (data.max_row or 0)>header+maximum:raise ValueError('Worksheet dimensions exceed the analysis row limit')
            header_cells=next(raw.iter_rows(min_row=header,max_row=header,values_only=False),())
            header_values=next(data.iter_rows(min_row=header,max_row=header,values_only=True),())
            names=[]
            for index,cell in enumerate(header_cells):
                cached=header_values[index] if index<len(header_values) else None
                if cell.data_type=='f' and cached is None:raise ValueError('Header formula has no cached value')
                names.append(cached if cell.data_type=='f' else cell.value)
            # Write-only workbooks may omit dimensions and trailing header cells.
            names=list(names)
            while names and names[-1] is None:names.pop()
            def rows():
                stream=data.iter_rows(min_row=header+1,values_only=True)
                originals=raw.iter_rows(min_row=header+1,values_only=False)
                for index,(row,cells) in enumerate(zip(stream,originals),header+1):
                    formula={i for i,c in enumerate(cells) if c.data_type=='f'}
                    missing={i for i in formula if i>=len(row) or row[i] is None}
                    yield index,list(row),formula,missing
            yield names,{'sheet':sheet,'sheets':values.sheetnames,'delimiter':None},rows()
        finally:
            values.close()
            if formulas is not None:formulas.close()
    else:raise ValueError('Table analysis supports CSV, TSV and XLSX snapshots')


def _compare(left,right):
    if _blank(left) or _blank(right):return (not _blank(right))-(not _blank(left))
    a,b=_number(left,256,106,-160),_number(right,256,106,-160)
    if a is not None and b is not None:return (a>b)-(a<b)
    if (a is None)!=(b is None):return 1 if a is None else -1
    a,b=str(left),str(right)
    return (a>b)-(a<b)


def _matches(value,item):
    op=item['op'];wanted=item.get('value')
    if op=='is_empty':return _blank(value)
    if op=='not_empty':return not _blank(value)
    def equal(other):
        if other is None:return _blank(value)
        if type(other) in (int,float):return _number(value)==_number(other)
        if isinstance(other,bool):return type(value) is bool and value==other
        return value is not None and str(value)==other
    if op=='eq':return equal(wanted)
    if op=='ne':return not equal(wanted)
    if op=='in':return any(equal(v) for v in wanted)
    if op=='contains':return value is not None and str(wanted) in str(value)
    if _blank(value):return False
    if type(wanted) in (int,float):
        a,b=_number(value),_number(wanted)
        if a is None or b is None:return False
    else:a,b=str(value),str(wanted)
    return {'gt':a>b,'gte':a>=b,'lt':a<b,'lte':a<=b}[op]


def _decimal_text(value):
    if value==0:return '0'
    return format(value,'f').rstrip('0').rstrip('.') if value.as_tuple().exponent<0 else format(value,'f')


class Metric:
    def __init__(self):
        self.present=self.count=self.missing=self.invalid=self.uncached=0
        self.total=Decimal(0);self.minimum=self.maximum=None

    def add(self,value,uncached=False,strict=False,numeric=True):
        if uncached:self.uncached+=1
        if _blank(value):
            self.missing+=1
            if uncached and strict:raise ValueError('An uncached formula has no cached value; recalculate the workbook or use on_invalid=skip')
            return
        self.present+=1
        if not numeric:return
        number=_number(value)
        if number is None:
            self.invalid+=1
            if strict:raise ValueError('Numeric metric encountered a nonnumeric/out-of-range value; inspect the table or use on_invalid=skip')
            return
        self.count+=1;self.total+=number
        self.minimum=number if self.minimum is None else min(self.minimum,number)
        self.maximum=number if self.maximum is None else max(self.maximum,number)

    def result(self,op):
        if op=='count':return self.present
        if not self.count:return None
        if op=='mean':
            with localcontext() as context:
                context.prec=34;context.rounding=ROUND_HALF_EVEN
                return _decimal_text(self.total/Decimal(self.count))
        return _decimal_text({'sum':self.total,'min':self.minimum,'max':self.maximum}[op])


def analyze(path,query,options):
    """Return a bounded preview and optional full export rows, never a partial total."""
    validate_query(query);path=Path(path)
    if path.stat().st_size>options['max_file_bytes']:raise ValueError('Table source exceeds the upload byte limit')
    with localcontext() as context:
        # Input bounds (50 digits, adjusted exponent +/-100, <=1M rows) make sums
        # exact at this precision. Only nonterminating means round to 34 digits.
        context.prec=256;context.rounding=ROUND_HALF_EVEN
        with _table(path,query,options) as (labels,source,stream):
            if not 1<=len(labels)<=100:raise ValueError('Table needs a header with 1–100 columns')
            columns,original=_headers(labels);indexes={name:i for i,name in enumerate(columns)}
            required=query.get('columns',columns)+query.get('group_by',[])
            required+=[f['column'] for f in query.get('filters',[])]+[m['column'] for m in query.get('metrics',[]) if 'column' in m]
            if any(name not in indexes for name in required):raise ValueError('Unknown column; use describe to inspect exact names: '+', '.join(columns))
            operation=query['operation'];limit=query.get('limit',20);export=query.get('export')
            groups=query.get('group_by',[]);specs=query.get('metrics') or [{'op':'count','as':'rows'}]
            metric_columns=dict.fromkeys(s.get('column') for s in specs)
            numeric_columns={s['column'] for s in specs if s['op']!='count'}
            aliases=[s.get('as',s['op']+('_'+s['column'] if 'column' in s else '')) for s in specs]
            if len(set(groups+aliases))!=len(groups+aliases):raise ValueError('Metric aliases must be unique and differ from grouping columns')
            output_columns=groups+aliases if operation=='aggregate' else query.get('columns',columns)
            if operation=='describe':output_columns=output_columns[query.get('column_offset',0):][:limit]
            sorts=query.get('sort',[])
            if any(s['column'] not in output_columns for s in sorts):raise ValueError('Sort columns must be in the result')
            def compare_rows(left,right):
                for s in sorts:
                    index=output_columns.index(s['column']);a,b=left[1][index],right[1][index]
                    if _blank(a) or _blank(b):value=_compare(a,b)
                    else:value=_compare(a,b)*(-1 if s.get('direction','asc')=='desc' else 1)
                    if value:return value
                return left[0]-right[0]
            totals={'rows_scanned':0,'rows_matched':0,'blank_rows':0,'formula_cells':0,'uncached_formula_cells':0,'rows_skipped_for_unknown_filters_or_groups':0}
            summaries={name:Metric() for name in output_columns} if operation=='describe' else {}
            states={};selected=[];export_cells=0
            filters=query.get('filters',[]);strict=query.get('on_invalid','error')=='error'
            def candidates():
                nonlocal export_cells
                for number,row,formula,uncached in stream:
                    if len(row)>len(columns) and any(not _blank(v) for v in row[len(columns):]):
                        raise ValueError(f'Row {number} has values beyond its header columns')
                    row=[_scalar(v) for v in row[:len(columns)]]+[None]*max(0,len(columns)-len(row))
                    totals['rows_scanned']+=1
                    if totals['rows_scanned']>options.get('table_max_rows',100000):raise ValueError('Table exceeds analysis row limit; narrow the source file')
                    if all(_blank(v) for v in row) and not formula:
                        totals['blank_rows']+=1;continue
                    totals['formula_cells']+=len(formula);totals['uncached_formula_cells']+=len(uncached)
                    unknown=any(indexes[f['column']] in uncached for f in filters) or any(indexes[c] in uncached for c in groups)
                    if unknown:
                        if strict:raise ValueError('Cannot filter/group on an uncached formula; recalculate or use on_invalid=skip')
                        totals['rows_skipped_for_unknown_filters_or_groups']+=1;continue
                    if not all(_matches(row[indexes[f['column']]],f) for f in filters):continue
                    totals['rows_matched']+=1
                    if operation=='describe':
                        for name,state in summaries.items():state.add(row[indexes[name]],indexes[name] in uncached)
                    elif operation=='aggregate':
                        key=tuple(None if _blank(row[indexes[c]]) else row[indexes[c]] for c in groups)
                        # Preserve type identity (True and 1 are different source values).
                        identity=tuple((type(v).__name__,v) for v in key)
                        if identity not in states:
                            if len(states)>=options.get('table_max_groups',1000):raise ValueError('Group limit exceeded; narrow filters or grouping columns')
                            states[identity]=(key,{column:Metric() for column in metric_columns})
                        # Sum/mean/min/max/count of the same column share one scan
                        # and one decimal parse. Count-only columns need no parse.
                        for column,state in states[identity][1].items():
                            index=indexes[column] if column is not None else None
                            state.add(1 if index is None else row[index],index in uncached,strict,column in numeric_columns)
                    else:
                        values=[row[indexes[c]] for c in output_columns]
                        if export:
                            export_cells+=len(values)
                            if export_cells+len(output_columns)>50000:raise ValueError('Export exceeds artifact cell limit; narrow filters or columns')
                        yield number,values
            if operation=='select':
                if export:selected=list(candidates())
                elif sorts:selected=heapq.nsmallest(limit,candidates(),key=cmp_to_key(compare_rows))
                else:
                    for value in candidates():
                        if len(selected)<limit:selected.append(value)
                if sorts:selected.sort(key=cmp_to_key(compare_rows))
            else:
                for _ in candidates():pass
            result={'untrusted_table_data':True,'operation':operation,'columns':output_columns,
                'header':{'row':query.get('header_row',1),'columns':columns,'original_labels':original},
                'source':source,'counts':totals,'formula_evaluation':False,'numeric_results':'decimal strings; exact sums, means rounded to 34 significant digits'}
            if operation=='describe':
                result['total_columns']=len(columns);result['column_offset']=query.get('column_offset',0)
                result['columns_truncated']=len(output_columns)<len(columns)
                result['summary']=[dict(column=name,missing=state.missing,numeric=state.count,
                    nonnumeric=state.invalid,uncached_formulas=state.uncached,
                    sum=state.result('sum'),min=state.result('min'),max=state.result('max')) for name,state in summaries.items()]
            else:
                if operation=='aggregate':
                    for number,(key,data) in enumerate(states.values()):
                        selected.append((number,list(key)+[data[s.get('column')].result(s['op']) for s in specs]))
                    if not selected and not groups:selected=[(0,[Metric().result(s['op']) for s in specs])]
                    if sorts:selected.sort(key=cmp_to_key(compare_rows))
                    result['metric_quality']={alias:{'missing':sum(d[s['column']].missing for _,d in states.values()),
                        'excluded_nonnumeric':sum(d[s['column']].invalid for _,d in states.values()),
                        'uncached_formulas':sum(d[s['column']].uncached for _,d in states.values())}
                        for s,alias in zip(specs,aliases) if s['op']!='count'}
                result['rows']=[row for _,row in selected[:limit]]
                result['source_rows']=[number for number,_ in selected[:limit]] if operation=='select' else []
                result['result_rows']=totals['rows_matched'] if operation=='select' else len(selected)
                result['preview_truncated']=result['result_rows']>limit
                if export:result['_export']={'name':export,'columns':output_columns,'rows':[row for _,row in selected]}
            return result
