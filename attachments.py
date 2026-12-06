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
import posixpath
import re
import shlex
import subprocess
import sys
import tempfile
import time
import threading
import uuid
import zipfile
from xml.etree import ElementTree as ET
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


class FigureCollector:
    """Normalize private raster copies without extracting archive paths or links."""
    def __init__(self,path,options):
        self.folder=Path(path).parent;self.options=options
        self.items=[];self.warnings=[];self.bytes=0;self.omitted=0

    def warning(self,text):
        if text not in self.warnings and len(self.warnings)<12:self.warnings.append(text)

    def add(self,image,label,**location):
        if len(self.items)>=self.options.get('document_max_images',12):
            self.omitted+=1;return
        remaining=self.options.get('document_image_budget_bytes',16777216)-self.bytes
        if remaining<1024:
            self.omitted+=1;self.warning('Document figure byte budget reached');return
        from PIL import Image,ImageOps
        if image.width*image.height>self.options['max_image_pixels']:
            self.omitted+=1;self.warning('A document figure exceeds the pixel limit');return
        normalized=ImageOps.exif_transpose(image)
        if 'A' in normalized.getbands() or normalized.mode=='P' and 'transparency' in normalized.info:
            rgba=normalized.convert('RGBA')
            background=Image.new('RGBA',rgba.size,'white');background.alpha_composite(rgba)
            normalized=background.convert('RGB')
        else:normalized=normalized.convert('RGB')
        normalized.thumbnail((self.options['max_image_side'],self.options['max_image_side']))
        while True:
            data=io.BytesIO();normalized.save(data,format='PNG');raw=data.getvalue()
            if len(raw)<=min(4*1024**2,remaining):break
            if min(normalized.size)<128:
                self.omitted+=1;self.warning('A figure could not fit the normalized image budget');return
            normalized.thumbnail((max(1,int(normalized.width*.75)),max(1,int(normalized.height*.75))))
        # Repeated artwork on different pages/slides keeps separate provenance.
        key=f'figure-{len(self.items)+1:04d}';target=self.folder/(key+'.png')
        target.write_bytes(raw);os.chmod(target,0o600);self.bytes+=len(raw)
        self.items.append(dict(key=key,label=str(label)[:240],width=normalized.width,height=normalized.height,
                               sha256=hashlib.sha256(raw).hexdigest(),size_bytes=len(raw),
                               **{k:v for k,v in location.items() if v is not None}))

    def metadata(self):
        if self.omitted:self.warning(f'{self.omitted} document figures omitted by extraction limits')
        return dict(figures=self.items,document_images={'extracted':len(self.items),'omitted':self.omitted,'bytes':self.bytes})


def office_content(path,options):
    """Read referenced Word/PPT raster figures and a basic local text fallback."""
    path=Path(path);collector=FigureCollector(path,options);texts=[]
    relationship_ns='http://schemas.openxmlformats.org/package/2006/relationships'
    r='{http://schemas.openxmlformats.org/officeDocument/2006/relationships}'
    a='{http://schemas.openxmlformats.org/drawingml/2006/main}'
    w='{http://schemas.openxmlformats.org/wordprocessingml/2006/main}'
    with zipfile.ZipFile(path) as archive:
        archive_names=set(archive.namelist())
        def xml(name):
            info=archive.getinfo(name)
            if info.file_size>8*1024**2:raise ValueError('Office XML part exceeds 8 MiB')
            raw=archive.read(info)
            if b'<!DOCTYPE' in raw.upper() or b'<!ENTITY' in raw.upper():raise ValueError('Office XML declarations are unsupported')
            return ET.fromstring(raw)
        def relationships(part):
            name=posixpath.join(posixpath.dirname(part),'_rels',posixpath.basename(part)+'.rels')
            if name not in archive_names:return {}
            return {item.attrib.get('Id'):item.attrib for item in xml(name).findall('{'+relationship_ns+'}Relationship')}
        def target(part,rel):
            value=rel.get('Target','')
            if rel.get('TargetMode','').lower()=='external' or urlsplit(value).scheme or '\\' in value:
                collector.warning('External/linked document images were not fetched');return None
            name=posixpath.normpath(value.lstrip('/') if value.startswith('/') else posixpath.join(posixpath.dirname(part),value))
            if name.startswith('../') or name not in archive_names:return None
            return name
        def pictures(part,root,label,**location):
            links=relationships(part)
            parents={child:parent for parent in root.iter() for child in parent}
            for index,blip in enumerate(root.iter(a+'blip'),1):
                if not options.get('document_images',True):break
                rel=links.get(blip.attrib.get(r+'embed') or blip.attrib.get(r+'link'),{})
                name=target(part,rel)
                if not name:continue
                if Path(name).suffix.lower() not in IMAGES:
                    collector.omitted+=1;collector.warning('Vector or unsupported Office images need a rendered PDF/PNG');continue
                if len(collector.items)>=options.get('document_max_images',12):
                    collector.omitted+=1;continue
                try:
                    from PIL import Image
                    with Image.open(io.BytesIO(archive.read(name))) as image:
                        container=blip;stop=w+'p' if part.startswith('word/') else '{http://schemas.openxmlformats.org/presentationml/2006/main}pic'
                        while container in parents and container.tag!=stop:container=parents[container]
                        description=next((node.attrib.get('descr') or node.attrib.get('title') or node.attrib.get('name')
                            for node in container.iter() if node.tag.split('}')[-1] in ('docPr','cNvPr')
                            and (node.attrib.get('descr') or node.attrib.get('title') or node.attrib.get('name'))),'')
                        collector.add(image,f'{label}, picture {index}'+(': '+description if description else ''),**location)
                except (OSError,ValueError,Image.DecompressionBombError) as exc:
                    collector.omitted+=1;collector.warning('An embedded image could not be decoded: '+str(exc)[:150])
            if options.get('document_images',True) and any('chart' in item.attrib.get('uri','').lower() or 'diagram' in item.attrib.get('uri','').lower()
                    for item in root.iter(a+'graphicData')):
                collector.warning('Native Office charts/SmartArt require a rendered PDF/PNG; only embedded raster pictures were extracted')
        if path.suffix.lower()=='.docx':
            part='word/document.xml';document=xml(part)
            for paragraph in document.iter(w+'p'):
                texts.append(''.join(node.text or '' if node.tag==w+'t' else '\t' if node.tag==w+'tab' else '\n' if node.tag==w+'br' else ''
                    for node in paragraph.iter()))
            pictures(part,document,'Word body')
        else:
            presentation='ppt/presentation.xml';root=xml(presentation);links=relationships(presentation)
            slide_ids=root.findall('.//{http://schemas.openxmlformats.org/presentationml/2006/main}sldId')
            for index,slide_id in enumerate(slide_ids,1):
                part=target(presentation,links.get(slide_id.attrib.get(r+'id'),{}))
                if not part or not re.fullmatch(r'ppt/slides/slide[0-9]+\.xml',part):continue
                slide=xml(part);texts.append(f'# Slide {index}')
                texts.extend(node.text or '' for node in slide.iter(a+'t'))
                pictures(part,slide,f'Slide {index}',slide=index)
    return '\n'.join(texts),collector.metadata(),collector.warnings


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
    figures=Path(path).suffix.lower()=='.pdf' and options.get('document_images',True)
    if figures:
        pipeline.generate_page_images=True;pipeline.generate_picture_images=True
        pipeline.images_scale=options.get('document_image_scale',1.0)
    formats={InputFormat.PDF:PdfFormatOption(pipeline_options=pipeline),
             InputFormat.IMAGE:ImageFormatOption(pipeline_options=pipeline)}
    if Path(path).suffix.lower() in ('.docx','.pptx','.xlsx'):
        # Linked resources must not turn document parsing into a network/local-file
        # fetch. Older SDKs without these controls use our native fallback instead.
        try:
            from docling.datamodel import backend_options
            from docling import document_converter
            kind,backend,format_name={'.docx':('DOCX','MsWordBackendOptions','WordFormatOption'),
                '.pptx':('PPTX','MsPowerpointBackendOptions','PowerpointFormatOption'),
                '.xlsx':('XLSX','MsExcelBackendOptions','ExcelFormatOption')}[Path(path).suffix.lower()]
            controls=getattr(backend_options,backend)(enable_remote_fetch=False,enable_local_fetch=False)
            if not hasattr(controls,'enable_remote_fetch') or not hasattr(controls,'enable_local_fetch'):
                raise ValueError('Offline Office controls unavailable')
            formats[getattr(InputFormat,kind)]=getattr(document_converter,format_name)(backend_options=controls)
        except (ImportError,AttributeError,ValueError) as exc:
            raise ValueError('Installed Docling lacks offline Office resource controls; native reader required') from exc
    converter=DocumentConverter(format_options=formats)
    result=converter.convert(path,max_num_pages=100,max_file_size=options['max_file_bytes'])
    if getattr(getattr(result,'status',None),'value','success') not in ('success','partial_success'):
        raise ValueError('Docling could not convert this document')
    text=result.document.export_to_markdown()
    # Image copies are normalized separately. Avoid persisting page-sized base64
    # images again inside the structured Docling export.
    structure=result.document.model_dump(mode='json',exclude={
        'pages':{'__all__':{'image'}},'pictures':{'__all__':{'image'}},'tables':{'__all__':{'image'}}})
    if figures:
        collector=FigureCollector(path,options)
        pictures=getattr(result.document,'pictures',[])
        for index,picture in enumerate(pictures if isinstance(pictures,list) else [],1):
            try:
                provenance=getattr(picture,'prov',[])
                page=provenance[0].page_no if provenance else None
                image=picture.get_image(result.document)
                if image is None:
                    collector.omitted+=1;collector.warning('A PDF figure had no exported image');continue
                caption=picture.caption_text(result.document) if callable(getattr(picture,'caption_text',None)) else ''
                collector.add(image,f'Page {page}, figure {index}: {caption}' if page else f'PDF figure {index}: {caption}',page=page)
            except Exception as exc:
                collector.omitted+=1;collector.warning('PDF figure extraction failed: '+str(exc)[:150])
        structure['_hal_images']=collector.metadata();structure['_hal_image_warnings']=collector.warnings
    return text,structure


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
                               formulas[sheet.title].iter_rows(max_row=rows,max_col=columns,values_only=False)):
                if not any(cell.value is not None for cell in raw): continue
                cells=[]
                for value,formula in zip(row,raw):
                    text='' if value is None else str(value)
                    if formula.data_type=='f':
                        text=(text+' ' if text else '')+'[formula: '+str(formula.value)+'; cached value only]'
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
        fallback=None
        if suffix in ('.docx','.pptx'):
            fallback,images,warnings=office_content(path,options)
            result['metadata'].update(images);result['warnings'].extend(warnings)
        try:
            result['text'],structure=docling_convert(path,options)
            result['parser']='docling';result['metadata']['docling']=structure
            result['metadata'].update(structure.pop('_hal_images',{}))
            result['warnings'].extend(structure.pop('_hal_image_warnings',[]))
        except Exception as exc:
            if suffix=='.xlsx':
                result['text'],result['metadata']=workbook_text(path,limit)
                result['parser']='openpyxl';result['warnings'].append('Docling unavailable; used spreadsheet reader: '+str(exc)[:300])
            elif fallback is not None:
                result['text']=fallback;result['parser']='office_xml'
                result['warnings'].append('Docling unavailable; basic Office text used without full layout: '+str(exc)[:300])
            else:raise ValueError(str(exc)) from exc
    else: raise ValueError('Unsupported attachment type')
    result['truncated']=bool(result['metadata'].get('truncated')) or len(result['text'])>limit
    result['text']=result['text'][:limit]
    return result


class AttachmentStore:
    def __init__(self,state_dir,db):
        self.root=Path(state_dir)/'attachments';self.root.mkdir(parents=True,exist_ok=True,mode=0o700)
        self.options=settings(state_dir);self.db=db;self.pool=ThreadPoolExecutor(max_workers=1)
        self.stop=threading.Event();self.analysis_lock=threading.Lock()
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
            value=self._worker({'path':str(source),'options':self.options},source.parent,
                               '--convert',self.options['conversion_timeout_seconds'],'Document preprocessing')
            if not isinstance(value.get('text'),str): raise ValueError('Invalid preprocessing response')
            old=json.loads(self.db.rows('SELECT metadata FROM attachments WHERE id=?',(identifier,))[0]['metadata'])
            public_metadata=dict(value['metadata'])
            if public_metadata.pop('docling',None) is not None: public_metadata['structure_available']=True
            figures=public_metadata.get('figures',[])
            if not isinstance(figures,list) or len(figures)>self.options['document_max_images']:
                raise ValueError('Invalid document figure manifest')
            for figure in figures:
                key=figure.get('key') if isinstance(figure,dict) else None
                if not isinstance(key,str) or not re.fullmatch(r'figure-[0-9]{4}',key):raise ValueError('Invalid document figure key')
                target=source.parent/(key+'.png')
                if target.is_symlink() or not target.is_file():raise ValueError('Document figure is missing')
            old.update(public_metadata,parser=value['parser'],warnings=value['warnings'],truncated=value['truncated'])
            private_json(source.with_name('parsed.json'),value)
            self.db.execute("UPDATE attachments SET state='ready',text=?,metadata=?,image=? WHERE path=?",
                            (value['text'],json.dumps(old),value.get('image'),str(source)))
        except Exception as exc:
            self.db.execute("UPDATE attachments SET state='failed',error=? WHERE path=?",(str(exc)[:1000],str(source)))

    def _worker(self,payload,folder,mode,timeout,label):
        request_file=folder/'request.json';result_file=folder/'result.json'
        private_json(request_file,payload)
        env=os.environ.copy()
        if not self.options['allow_model_downloads']:
            env.update(HF_HUB_OFFLINE='1',HF_DATASETS_OFFLINE='1',TRANSFORMERS_OFFLINE='1')
        with (folder/'worker.log').open('w') as log:
            os.chmod(log.name,0o600)
            process=subprocess.Popen([sys.executable,str(Path(__file__).resolve()),mode,str(request_file),'--result',str(result_file)],
                                     stdin=subprocess.DEVNULL,stdout=log,stderr=log,env=env)
            deadline=time.monotonic()+timeout
            while process.poll() is None:
                if self.stop.wait(.1) or time.monotonic()>deadline:
                    process.kill();process.wait();raise ValueError(label+' cancelled or timed out')
        if not result_file.exists():raise ValueError(label+' failed; inspect '+str(folder/'worker.log'))
        if result_file.stat().st_size>64*1024**2:raise ValueError(label+' response exceeds 64 MiB')
        value=json.loads(result_file.read_text())
        if not isinstance(value,dict):raise ValueError('Invalid '+label+' response')
        if value.get('error'):raise ValueError(value['error'])
        return value

    def analyze(self,identifier,session,query):
        from table_analysis import validate_query
        validate_query(query)
        if query['attachment_id']!=identifier:raise ValueError('Table query attachment does not match its snapshot')
        rows=self.db.rows('SELECT name,path,state,metadata FROM attachments WHERE id=? AND session=?',(identifier,session))
        if not rows or rows[0]['state']!='ready':raise ValueError('Choose a ready table attachment from this conversation')
        row=rows[0];source=Path(row['path'])
        if source.suffix.lower() not in ('.csv','.tsv','.xlsx'):raise ValueError('Analysis needs a CSV, TSV or XLSX attachment')
        digest=hashlib.sha256()
        if source.is_symlink():raise ValueError('Invalid stored table snapshot')
        if source.stat().st_size>self.options['max_file_bytes']:raise ValueError('Stored table exceeds the upload byte limit')
        with source.open('rb') as stream:
            for block in iter(lambda:stream.read(65536),b''):digest.update(block)
        source_hash=json.loads(row['metadata']).get('sha256')
        if source_hash and digest.hexdigest()!=source_hash:raise ValueError('Stored table snapshot changed; upload the file again')
        deadline=time.monotonic()+self.options['analysis_timeout_seconds']
        while not self.analysis_lock.acquire(timeout=.1):
            if self.stop.is_set():raise ValueError('Server stopping')
            if time.monotonic()>deadline:raise ValueError('Table analysis queue timed out')
        try:
            if self.stop.is_set():raise ValueError('Server stopping')
            with tempfile.TemporaryDirectory(prefix='analysis-',dir=self.root) as folder:
                result=self._worker({'path':str(source),'query':query,'options':self.options},Path(folder),
                    '--analyze',max(.01,deadline-time.monotonic()),'Table analysis')
            result['attachment_id']=identifier
            result['source'].update(name=row['name'],sha256=digest.hexdigest())
            return result
        finally:self.analysis_lock.release()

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
            f"SELECT id,name,text,image,path,metadata FROM attachments WHERE state='ready' AND id IN ({marks})",tuple(identifiers))}
        rows=[found[identifier] for identifier in identifiers if identifier in found]
        images=[];notes=[]
        all_visual=self._visual_rows(identifiers,found)
        visual,omitted=all_visual[:4],all_visual[4:]
        if vision:
            images=self.image_data(visual)
            if visual:notes.append('Visual input order: '+'; '.join(f'{i+1}: {item["name"][:55]} [{item["ref"]}]' for i,item in enumerate(visual)))
            if omitted:notes.append(f'{len(omitted)} visual inputs omitted; inspect_images can select their image_refs.')
        elif visual:
            notes.append('Image/figure pixels are available to vision stages; this text evidence contains extracted text only.')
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
        found={item['attachment_id'] for item in self.visual_items(identifiers)}
        return [identifier for identifier in identifiers if identifier in found]

    def visual_items(self,identifiers):
        if not identifiers:return []
        marks=','.join('?' for _ in identifiers)
        rows={row['id']:row for row in self.db.rows(
            f"SELECT id,name,image,path,metadata FROM attachments WHERE state='ready' AND id IN ({marks})",tuple(identifiers))}
        return self._visual_rows(identifiers,rows)

    @staticmethod
    def _visual_rows(identifiers,rows):
        items=[]
        for identifier in identifiers:
            row=rows.get(identifier)
            if not row:continue
            metadata=json.loads(row['metadata'])
            if row['image']:
                items.append(dict(ref=identifier+':image',attachment_id=identifier,name=row['name'],label='Uploaded image',path=row['image']))
            for figure in metadata.get('figures',[]):
                key=figure.get('key','')
                if not re.fullmatch(r'figure-[0-9]{4}',key):raise ValueError('Invalid stored figure reference')
                label=str(figure.get('label',key))
                items.append(dict(figure,ref=identifier+':'+key,attachment_id=identifier,name=row['name'][:120]+' / '+label,
                    path=str(Path(row['path']).parent/(key+'.png'))))
        return items

    def visual_selection(self,identifiers,image_refs=None):
        items=self.visual_items(identifiers);by_ref={item['ref']:item for item in items}
        if image_refs is not None:
            if (not isinstance(image_refs,list) or not 1<=len(image_refs)<=4 or any(not isinstance(r,str) or r not in by_ref for r in image_refs)
                    or len(set(image_refs))!=len(image_refs)):raise ValueError('Choose 1–4 image_refs from this turn\'s figure inventory')
            selected=[by_ref[r] for r in image_refs]
        else:selected=items[:4]
        refs={item['ref'] for item in selected}
        return selected,[item['ref'] for item in items if item['ref'] not in refs]

    @staticmethod
    def image_data(items):
        encoded=[]
        for item in items:
            path=Path(item['path'])
            if path.is_symlink() or path.stat().st_size>16*1024**2:raise ValueError('Invalid stored visual input')
            data=path.read_bytes()
            if item.get('sha256') and hashlib.sha256(data).hexdigest()!=item['sha256']:
                raise ValueError('Stored document figure changed; upload the document again')
            encoded.append(base64.b64encode(data).decode())
        return encoded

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
    parser=argparse.ArgumentParser()
    modes=parser.add_mutually_exclusive_group(required=True)
    modes.add_argument('--convert',type=Path);modes.add_argument('--analyze',type=Path)
    parser.add_argument('--result',type=Path,required=True)
    args=parser.parse_args()
    try:
        request=json.loads((args.convert or args.analyze).read_text())
        if args.convert:value=preprocess(request['path'],request['options'])
        else:
            from table_analysis import analyze
            value=analyze(request['path'],request['query'],request['options'])
    except Exception as exc:value={'error':str(exc)[:1000]}
    private_json(args.result,value)


if __name__=='__main__': main()
