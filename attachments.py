"""Private attachment snapshots and bounded local document preprocessing."""
import argparse
import base64
import csv
import hashlib
import heapq
import io
import json
import os
from pathlib import Path
import re
import shlex
import subprocess
import sys
import threading
import uuid
import zipfile
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import unquote, urlsplit

from server_config import section, write_json as private_json

IMAGES={'.png','.jpg','.jpeg','.webp','.tif','.tiff','.bmp'}
DOCUMENTS={'.pdf','.docx','.pptx','.xlsx'}
SOURCE={'.py','.pyi','.ipynb','.js','.jsx','.mjs','.cjs','.ts','.tsx','.c','.cc','.cpp','.cxx',
        '.h','.hh','.hpp','.rs','.go','.java','.cs','.sh','.bash','.zsh','.ps1','.sql','.html',
        '.htm','.css','.scss','.xml','.yaml','.yml','.toml','.ini','.cfg','.conf','.r','.rb',
        '.php','.swift','.kt','.kts','.scala','.lua','.pl','.bat','.cmd','.dockerfile'}
TEXT={'.txt','.md','.csv','.tsv','.json'}|SOURCE
SUPPORTED=IMAGES|DOCUMENTS|TEXT
PUBLIC_FIELDS='id,session,name,state,error,metadata,active'
SOURCE_NAMES={'dockerfile','makefile','justfile','gemfile','rakefile','procfile'}


def upload_suffix(name):
    basename=Path(str(name).replace('\\','/')).name
    return '.txt' if basename.lower() in SOURCE_NAMES else Path(basename).suffix.lower()


def settings(state_dir):
    return section(state_dir,'uploads')


def path_arguments(text):
    """Shell-quoted paths and the file:// URLs emitted by desktop drag-and-drop."""
    parts=shlex.split(text,posix=os.name!='nt')
    result=[]
    for part in parts:
        part=part.strip('"') if os.name=='nt' else part
        if part.startswith('file://'):
            parsed=urlsplit(part)
            if parsed.netloc not in ('','localhost'): raise ValueError('Remote file URLs are not supported')
            part=unquote(parsed.path)
            if os.name=='nt' and re.match(r'^/[A-Za-z]:',part): part=part[1:]
        result.append(Path(part).expanduser())
    return result


def collect_paths(paths,limits):
    found,skipped,seen=[],[],set()
    total=scanned=0
    def add(path,label):
        nonlocal total,scanned
        scanned+=1
        if scanned>4096: raise ValueError('Directory is too large; select a smaller directory')
        if path.is_symlink():
            skipped.append(label+' (symlink)');return
        if not path.is_file() or upload_suffix(path.name) not in SUPPORTED:
            skipped.append(label+' (unsupported)');return
        resolved=path.resolve()
        if resolved in seen: return
        size=path.stat().st_size
        if size>limits['max_file_bytes']: raise ValueError('File exceeds upload limit: '+label)
        total+=size
        if len(found)>=limits['max_batch_files'] or total>limits['max_batch_bytes']:
            raise ValueError('Upload batch is too large; select fewer files')
        seen.add(resolved);found.append((resolved,label))
    for value in paths:
        path=Path(value).expanduser()
        if path.is_symlink(): raise ValueError('Symlink upload roots are not supported')
        if not path.exists(): raise ValueError('Path does not exist: '+str(path))
        if path.is_dir():
            for root,dirs,names in os.walk(path,followlinks=False):
                dirs[:]=sorted(d for d in dirs if not d.startswith('.') and not (Path(root)/d).is_symlink())
                scanned+=len(dirs)
                if scanned>4096: raise ValueError('Directory is too large; select a smaller directory')
                for name in sorted(names):
                    if not name.startswith('.'):
                        item=Path(root)/name;add(item,str(Path(path.name)/item.relative_to(path)))
        else: add(path,path.name)
    return found,skipped[:100]


def office_limits(path):
    with zipfile.ZipFile(path) as archive:
        entries=archive.infolist()
        if len(entries)>5000 or sum(x.file_size for x in entries)>100*1024**2:
            raise ValueError('Office archive exceeds decompressed size/entry limits')
        if any(x.flag_bits & 1 for x in entries): raise ValueError('Encrypted Office documents are unsupported')


def docling_convert(path,options):
    try:
        from docling.document_converter import DocumentConverter, PdfFormatOption, ImageFormatOption
        from docling.datamodel.base_models import InputFormat
        from docling.datamodel.pipeline_options import PdfPipelineOptions
        from docling.datamodel.accelerator_options import AcceleratorOptions, AcceleratorDevice
    except ImportError as exc:
        raise ValueError('Docling is not installed. Install requirements-documents.txt; prefetch models with docling-tools models download') from exc
    pipeline=PdfPipelineOptions()
    pipeline.do_ocr=options['docling_ocr']
    pipeline.do_table_structure=True
    pipeline.enable_remote_services=False
    pipeline.accelerator_options=AcceleratorOptions(device=AcceleratorDevice.CPU)
    if options['docling_artifacts_path']:
        pipeline.artifacts_path=Path(options['docling_artifacts_path']).expanduser()
    converter=DocumentConverter(format_options={InputFormat.PDF:PdfFormatOption(pipeline_options=pipeline),
                                               InputFormat.IMAGE:ImageFormatOption(pipeline_options=pipeline)})
    result=converter.convert(path,max_num_pages=100,max_file_size=options['max_file_bytes'])
    if getattr(getattr(result,'status',None),'value','success') not in ('success','partial_success'):
        raise ValueError('Docling could not convert this document')
    return result.document.export_to_markdown(),result.document.model_dump(mode='json')


def workbook_text(path,limit):
    try: from openpyxl import load_workbook
    except ImportError as exc: raise ValueError('Install openpyxl or requirements-documents.txt for spreadsheets') from exc
    values=load_workbook(path,read_only=True,data_only=True,keep_links=False)
    formulas=load_workbook(path,read_only=True,data_only=False,keep_links=False)
    parts=[];count=0;truncated=False
    try:
        for sheet in values:
            parts.append('# Sheet: '+sheet.title)
            rows=min(sheet.max_row or 1000,1000);columns=min(sheet.max_column or 100,100)
            truncated=truncated or (sheet.max_row or 0)>1000 or (sheet.max_column or 0)>100
            for row,raw in zip(sheet.iter_rows(max_row=rows,max_col=columns,values_only=True),
                               formulas[sheet.title].iter_rows(max_row=rows,max_col=columns,values_only=True)):
                if not any(value is not None for value in raw): continue
                cells=[]
                for value,formula in zip(row,raw):
                    text='' if value is None else str(value)
                    if isinstance(formula,str) and formula.startswith('='):
                        text=(text+' ' if text else '')+'[formula: '+formula+'; cached value only]'
                    cells.append(text.replace('\n',' '))
                line=' | '.join(cells);parts.append(line);count+=len(line)
                if count>=limit: return '\n'.join(parts),{'truncated':True,'formula_evaluation':False}
        return '\n'.join(parts),{'formula_evaluation':False,'truncated':truncated}
    finally: values.close();formulas.close()


def preprocess(path,options):
    path=Path(path);suffix=path.suffix.lower();limit=options['max_text_chars']
    result={'text':'','parser':'','metadata':{},'warnings':[],'image':None}
    if suffix in {'.docx','.pptx','.xlsx'}: office_limits(path)
    if suffix in IMAGES:
        from PIL import Image,ImageOps
        Image.MAX_IMAGE_PIXELS=options['max_image_pixels']
        with Image.open(path) as image:
            if image.width*image.height>options['max_image_pixels']: raise ValueError('Image pixel limit exceeded')
            image=ImageOps.exif_transpose(image).convert('RGB')
            result['metadata']={'width':image.width,'height':image.height}
            image.thumbnail((options['max_image_side'],options['max_image_side']))
            normalized=path.with_name('vision.png');image.save(normalized,format='PNG')
            os.chmod(normalized,0o600);result['image']=str(normalized)
        result['parser']='image'
        if options['docling_ocr']:
            try:
                result['text'],structure=docling_convert(path,options)
                result['parser']='docling';result['metadata']['docling']=structure
            except Exception as exc: result['warnings'].append('OCR unavailable: '+str(exc)[:500])
    elif suffix in {'.csv','.tsv'}:
        rows=[]
        with path.open(encoding='utf-8-sig',newline='') as stream:
            reader=csv.reader(stream,delimiter='\t' if suffix=='.tsv' else ',')
            count=0
            for i,row in enumerate(reader):
                if i>=1000: result['metadata']['truncated']=True;break
                if len(row)>100: result['metadata']['truncated']=True
                line=' | '.join(str(v).replace('\n',' ') for v in row[:100]);rows.append(line);count+=len(line)
                if count>=limit: result['metadata']['truncated']=True;break
        result['text']='\n'.join(rows);result['parser']='csv'
    elif suffix in TEXT:
        # Source/configuration uploads are evidence only: never import, execute,
        # evaluate templates, or run notebook cells on the model host.
        text=path.read_text(encoding='utf-8-sig')
        result['text']=json.dumps(json.loads(text),indent=2,ensure_ascii=False) if suffix=='.json' else text
        result['parser']='text'
    elif suffix=='.xlsx' and options.get('spreadsheet_parser','openpyxl')=='openpyxl':
        # Workbooks already contain structured cells; avoid starting OCR/layout
        # models for ordinary tabular questions and preserve cached/formula text.
        result['text'],result['metadata']=workbook_text(path,limit)
        result['parser']='openpyxl'
    elif suffix in DOCUMENTS:
        try:
            result['text'],structure=docling_convert(path,options)
            result['parser']='docling';result['metadata']['docling']=structure
        except Exception as exc:
            if suffix!='.xlsx': raise ValueError(str(exc)) from exc
            result['text'],result['metadata']=workbook_text(path,limit)
            result['parser']='openpyxl';result['warnings'].append('Docling unavailable; used spreadsheet reader: '+str(exc)[:300])
    else: raise ValueError('Unsupported attachment type')
    result['truncated']=bool(result['metadata'].get('truncated')) or len(result['text'])>limit
    result['text']=result['text'][:limit]
    return result


class AttachmentStore:
    def __init__(self,state_dir,db):
        self.root=Path(state_dir)/'attachments';self.root.mkdir(parents=True,exist_ok=True,mode=0o700)
        self.options=settings(state_dir);self.db=db;self.pool=ThreadPoolExecutor(max_workers=1)
        self.stop=threading.Event()
        self.db.execute('''CREATE TABLE IF NOT EXISTS attachments(id TEXT PRIMARY KEY,session TEXT,name TEXT,state TEXT,
            error TEXT DEFAULT '',text TEXT DEFAULT '',metadata TEXT DEFAULT '{}',image TEXT,path TEXT,active INTEGER DEFAULT 1)''')
        self.db.execute('CREATE INDEX IF NOT EXISTS attachments_session_active ON attachments(session,active)')
        self.db.execute('CREATE INDEX IF NOT EXISTS attachments_path ON attachments(path)')
        self.db.execute("UPDATE attachments SET state='failed',error='Preprocessing interrupted by server restart; re-upload to retry' WHERE state IN ('queued','processing')")

    def receive(self,session,name,data):
        if not self.db.rows('SELECT id FROM sessions WHERE id=?',(session,)): raise ValueError('Unknown session')
        if not isinstance(name,str) or not 1<=len(name)<=500 or any(ord(c)<32 for c in name): raise ValueError('Invalid attachment name')
        suffix=upload_suffix(name)
        if suffix not in SUPPORTED: raise ValueError('Unsupported file type: '+suffix)
        if not isinstance(data,str) or len(data)>self.options['max_file_bytes']*4//3+4: raise ValueError('File exceeds upload limit')
        try: raw=base64.b64decode(data,validate=True)
        except ValueError as exc: raise ValueError('Invalid base64 upload') from exc
        if len(raw)>self.options['max_file_bytes']: raise ValueError('File exceeds upload limit')
        with self.db.connection() as database:
            if database.execute('SELECT COUNT(*) FROM attachments WHERE session=? AND active=1',(session,)).fetchone()[0]>=self.options['max_batch_files']:
                raise ValueError('Conversation attachment limit reached; detach older files')
            identifier=uuid.uuid4().hex;folder=self.root/identifier;folder.mkdir(mode=0o700)
            source=folder/('source'+suffix);source.write_bytes(raw);os.chmod(source,0o600)
            metadata={'size_bytes':len(raw),'sha256':hashlib.sha256(raw).hexdigest()}
            database.execute("INSERT INTO attachments(id,session,name,state,path,metadata) VALUES(?,?,?,'queued',?,?)",
                             (identifier,session,name,str(source),json.dumps(metadata)))
        self.pool.submit(self._process,identifier,source)
        return self.get(identifier,session)

    def _process(self,identifier,source):
        try:
            if self.stop.is_set(): raise ValueError('Server stopping')
            self.db.execute("UPDATE attachments SET state='processing' WHERE path=?",(str(source),))
            request_file=source.with_name('request.json');result_file=source.with_name('result.json')
            private_json(request_file,{'path':str(source),'options':self.options})
            env=os.environ.copy()
            if not self.options['allow_model_downloads']:
                env.update(HF_HUB_OFFLINE='1',HF_DATASETS_OFFLINE='1',TRANSFORMERS_OFFLINE='1')
            with source.with_name('conversion.log').open('w') as log:
                process=subprocess.Popen([sys.executable,str(Path(__file__).resolve()),'--convert',str(request_file),'--result',str(result_file)],
                                         stdin=subprocess.DEVNULL,stdout=log,stderr=log,env=env)
                import time
                deadline=time.monotonic()+self.options['conversion_timeout_seconds']
                while process.poll() is None:
                    if self.stop.wait(.1) or time.monotonic()>deadline:
                        process.kill();process.wait();raise ValueError('Document preprocessing cancelled or timed out')
            if not result_file.exists(): raise ValueError('Preprocessing failed; inspect conversion.log in the attachment directory')
            value=json.loads(result_file.read_text())
            if value.get('error'): raise ValueError(value['error'])
            if not isinstance(value.get('text'),str): raise ValueError('Invalid preprocessing response')
            old=json.loads(self.db.rows('SELECT metadata FROM attachments WHERE id=?',(identifier,))[0]['metadata'])
            public_metadata=dict(value['metadata'])
            if public_metadata.pop('docling',None) is not None: public_metadata['structure_available']=True
            old.update(public_metadata,parser=value['parser'],warnings=value['warnings'],truncated=value['truncated'])
            private_json(source.with_name('parsed.json'),value)
            self.db.execute("UPDATE attachments SET state='ready',text=?,metadata=?,image=? WHERE path=?",
                            (value['text'],json.dumps(old),value.get('image'),str(source)))
        except Exception as exc:
            self.db.execute("UPDATE attachments SET state='failed',error=? WHERE path=?",(str(exc)[:1000],str(source)))

    def get(self,identifier,session):
        return self.get_many([identifier],session)[0]

    def get_many(self,identifiers,session):
        """Fetch metadata without copying full extracted documents into each poll."""
        if not identifiers: return []
        marks=','.join('?' for _ in identifiers)
        rows=self.db.rows(f'SELECT {PUBLIC_FIELDS} FROM attachments WHERE session=? AND id IN ({marks})',
                          (session,*identifiers))
        found={row['id']:self.public(row) for row in rows}
        if any(identifier not in found for identifier in identifiers): raise ValueError('Unknown attachment')
        return [found[identifier] for identifier in identifiers]

    @staticmethod
    def public(row):
        return {k:json.loads(v) if k=='metadata' else v for k,v in row.items() if k not in ('path','image','text')}

    def list(self,session):
        return [self.public(row) for row in self.db.rows(f'SELECT {PUBLIC_FIELDS} FROM attachments WHERE session=? ORDER BY rowid',(session,))]

    def snapshot(self,session,include_pending=False):
        rows=self.db.rows('SELECT id,state FROM attachments WHERE session=? AND active=1 ORDER BY rowid',(session,))
        if not include_pending and any(r['state'] in ('queued','processing') for r in rows): raise ValueError('Attachments are still preprocessing; wait for /files to show ready')
        return [r['id'] for r in rows if r['state']=='ready' or include_pending]

    def evidence(self,identifiers,prompt,budget,vision=False):
        if not identifiers: return {'text':'','images':[]}
        words=set(re.findall(r'\w{3,}',prompt.lower()))
        marks=','.join('?' for _ in identifiers)
        found={row['id']:row for row in self.db.rows(
            f"SELECT id,name,text,image FROM attachments WHERE state='ready' AND id IN ({marks})",tuple(identifiers))}
        rows=[found[identifier] for identifier in identifiers if identifier in found]
        images=[];notes=[]
        for row in rows:
            if row['image']:
                if vision and len(images)<4: images.append(base64.b64encode(Path(row['image']).read_bytes()).decode())
                elif not vision: notes.append(row['name']+': using extracted text only; this model cannot see the image.')
                else: notes.append(row['name']+': image omitted from the four-image vision limit.')
        def candidates():
            for row in rows:
                name=row['name'].lower()
                name_score=sum(10 for word in words if word in name)
                for start in range(0,len(row['text']),1400):
                    chunk=row['text'][start:start+1400];lower=chunk.lower()
                    score=name_score+sum(lower.count(word) for word in words)
                    yield (score,-start//1400,row['name'],row['id'],chunk)
        # At most one short tail per file can be selected; every other complete
        # chunk consumes 1,400 characters. Keep only enough ranked chunks to fill
        # the context rather than sorting/copying all text from a large directory.
        count=len(rows)+max(1,(budget+1399)//1400)
        ranked=heapq.nlargest(count,candidates(),key=lambda item:(item[0],item[1]))
        selected=[];used=0
        for _,_,name,identifier,chunk in ranked:
            heading=f'\n[File {identifier}: {name}]\n'
            if used+len(heading)>=budget: break
            text=(heading+chunk[:budget-used-len(heading)])
            selected.append(text);used+=len(text)
            if used>=budget: break
        return {'text':('\n'.join(notes[:4])[:500]+''.join(selected))[:budget],'images':images}

    def has_images(self,identifiers):
        return bool(self.image_ids(identifiers))

    def image_ids(self,identifiers):
        if not identifiers: return []
        marks=','.join('?' for _ in identifiers)
        found={row['id'] for row in self.db.rows(
            f"SELECT id FROM attachments WHERE state='ready' AND image IS NOT NULL AND id IN ({marks})",tuple(identifiers))}
        return [identifier for identifier in identifiers if identifier in found]

    def clone(self,identifiers,session):
        # Rows refer to immutable stored snapshots, so task branches need no byte copies.
        result=[]
        for identifier in identifiers:
            # Copy state under the same lock as conversion updates, including the
            # transition from processing to ready for a pending background snapshot.
            with self.db.connection() as database:
                row=database.execute('SELECT * FROM attachments WHERE id=?',(identifier,)).fetchone()
                if row:
                    new=uuid.uuid4().hex
                    database.execute('INSERT INTO attachments(id,session,name,state,error,text,metadata,image,path,active) VALUES(?,?,?,?,?,?,?,?,?,1)',
                                     (new,session,row['name'],row['state'],row['error'],row['text'],row['metadata'],row['image'],row['path']))
                    result.append(new)
        return result

    def close(self):
        self.stop.set();self.pool.shutdown(wait=True,cancel_futures=True)


def main():
    parser=argparse.ArgumentParser();parser.add_argument('--convert',type=Path,required=True);parser.add_argument('--result',type=Path,required=True)
    args=parser.parse_args()
    try:
        request=json.loads(args.convert.read_text());value=preprocess(request['path'],request['options'])
    except Exception as exc: value={'error':str(exc)[:1000]}
    private_json(args.result,value)


if __name__=='__main__': main()
