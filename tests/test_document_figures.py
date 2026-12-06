"""Embedded figures, labels, limits and vision handoff using real Office packages."""
import base64
import io
import json
from pathlib import Path
import sys
import tempfile
from types import ModuleType,SimpleNamespace
import unittest
from unittest.mock import Mock,patch
from xml.etree import ElementTree as ET
import zipfile

from PIL import Image
import attachments
from server_config import defaults
from tests.test_hal import service,node,Scripted,answer,call,finished,ROOT
from tests.test_uploads_routing import ready

REL='http://schemas.openxmlformats.org/package/2006/relationships'
R='http://schemas.openxmlformats.org/officeDocument/2006/relationships'
W='http://schemas.openxmlformats.org/wordprocessingml/2006/main'
A='http://schemas.openxmlformats.org/drawingml/2006/main'
P='http://schemas.openxmlformats.org/presentationml/2006/main'


def png(index=0):
    out=io.BytesIO();Image.new('RGB',(20,20),(index*31%256,index*67%256,index*97%256)).save(out,format='PNG')
    return out.getvalue()


def office_package(kind='docx',count=2,external=False,vector=False,reorder=False):
    """Minimal OPC package with document/slide-ordered internal image relationships."""
    parts={}
    if kind=='docx':
        pictures=''.join(f'<w:p><w:r><w:drawing><a:blip r:{"link" if external else "embed"}="img{i}"/></w:drawing></w:r></w:p>' for i in range(1,count+1))
        parts['word/document.xml']=f'<w:document xmlns:w="{W}" xmlns:a="{A}" xmlns:r="{R}"><w:body><w:p><w:r><w:t>Architecture overview</w:t></w:r></w:p>{pictures}</w:body></w:document>'
        links=[]
        for i in range(1,count+1):
            target='https://example.invalid/private.png' if external else f'media/image{i}.{"svg" if vector else "png"}'
            mode=' TargetMode="External"' if external else ''
            links.append(f'<Relationship Id="img{i}" Type="{R}/image" Target="{target}"{mode}/>')
            if not external:parts[f'word/{target}']=b'<svg/>' if vector else png(i)
        parts['word/_rels/document.xml.rels']=f'<Relationships xmlns="{REL}">{"".join(links)}</Relationships>'
    else:
        order=list(range(1,count+1));order=order[::-1] if reorder else order
        ids=''.join(f'<p:sldId id="{255+i}" r:id="s{i}"/>' for i in order)
        parts['ppt/presentation.xml']=f'<p:presentation xmlns:p="{P}" xmlns:r="{R}"><p:sldIdLst>{ids}</p:sldIdLst></p:presentation>'
        links=''.join(f'<Relationship Id="s{i}" Type="{R}/slide" Target="slides/slide{i}.xml"/>' for i in range(1,count+1))
        parts['ppt/_rels/presentation.xml.rels']=f'<Relationships xmlns="{REL}">{links}</Relationships>'
        for i in range(1,count+1):
            parts[f'ppt/slides/slide{i}.xml']=f'<p:sld xmlns:p="{P}" xmlns:a="{A}" xmlns:r="{R}"><p:cSld><p:spTree><p:pic><p:nvPicPr><p:cNvPr id="2" name="Architecture {i}"/></p:nvPicPr><p:blipFill><a:blip r:embed="image"/></p:blipFill></p:pic><a:p><a:r><a:t>Source slide {i}</a:t></a:r></a:p></p:spTree></p:cSld></p:sld>'
            parts[f'ppt/slides/_rels/slide{i}.xml.rels']=f'<Relationships xmlns="{REL}"><Relationship Id="image" Type="{R}/image" Target="../media/image{i}.png"/></Relationships>'
            parts[f'ppt/media/image{i}.png']=png(i)
    out=io.BytesIO()
    with zipfile.ZipFile(out,'w',compression=zipfile.ZIP_DEFLATED) as package:
        for name,value in parts.items():package.writestr(name,value)
    return out.getvalue()


class FigureExtractionTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup)
        self.path=Path(self.temp.name)/'document.docx';self.options=defaults()['uploads']

    def parse(self,data):
        self.path.write_bytes(data)
        with patch.object(attachments,'docling_convert',side_effect=ValueError('not installed')):
            return attachments.preprocess(self.path,self.options)

    def test_word_figures_survive_without_docling_using_bounded_text_fallback(self):
        result=self.parse(office_package())
        self.assertEqual(result['parser'],'office_xml');self.assertIn('Architecture overview',result['text'])
        self.assertEqual(len(result['metadata']['figures']),2)
        for index,figure in enumerate(result['metadata']['figures'],1):
            self.assertIn(f'picture {index}',figure['label'])
            self.assertNotIn('path',figure)
            with Image.open(self.path.parent/(figure['key']+'.png')) as image:
                self.assertEqual(image.getpixel((0,0)),(index*31%256,index*67%256,index*97%256))

    def test_slide_order_comes_from_presentation_relationships(self):
        self.path=self.path.with_suffix('.pptx')
        result=self.parse(office_package('pptx',reorder=True))
        self.assertLess(result['text'].index('Source slide 2'),result['text'].index('Source slide 1'))
        figures=result['metadata']['figures']
        self.assertEqual([f['slide'] for f in figures],[1,2])
        self.assertIn('Architecture 2',figures[0]['label'])

    def test_figure_count_and_pixel_limits_are_reported(self):
        self.options['document_max_images']=2
        result=self.parse(office_package(count=6))
        self.assertEqual(len(result['metadata']['figures']),2)
        self.assertEqual(result['metadata']['document_images']['omitted'],4)
        self.assertTrue(any('omitted' in w for w in result['warnings']))
        self.options['max_image_pixels']=10
        result=self.parse(office_package())
        self.assertEqual(result['metadata']['figures'],[])
        self.assertTrue(any('pixel' in w for w in result['warnings']))

    def test_disabled_extraction_keeps_text_and_does_not_publish_figures(self):
        self.options['document_images']=False
        result=self.parse(office_package(count=6))
        self.assertEqual(result['metadata']['figures'],[])
        self.assertIn('Architecture overview',result['text'])
        self.assertEqual(list(self.path.parent.glob('figure-*.png')),[])

    def test_external_and_vector_images_are_explicitly_omitted(self):
        with patch('urllib.request.urlopen') as network:
            result=self.parse(office_package(external=True))
            self.assertEqual(result['metadata']['figures'],[])
            self.assertTrue(any('External' in w for w in result['warnings']))
            network.assert_not_called()
        result=self.parse(office_package(vector=True))
        self.assertEqual(result['metadata']['figures'],[])
        self.assertTrue(any('Vector' in w for w in result['warnings']))

    def test_xml_entities_are_rejected_and_no_archive_paths_are_extracted(self):
        out=io.BytesIO()
        with zipfile.ZipFile(out,'w') as package:
            package.writestr('word/document.xml','<!DOCTYPE doc [<!ENTITY external SYSTEM "file:///private">]><doc/>')
            package.writestr('../../not-created','malicious payload')
        self.path.write_bytes(out.getvalue())
        with self.assertRaisesRegex(ValueError,'declarations'):attachments.preprocess(self.path,self.options)
        self.assertFalse((self.path.parent/'not-created').exists())

    def test_normalized_images_respect_byte_budget_and_transparency(self):
        self.options['document_image_budget_bytes']=1024
        collector=attachments.FigureCollector(self.path,self.options)
        collector.add(Image.new('RGBA',(16,16),(255,0,0,0)),'Transparent figure')
        collector.add(Image.new('RGB',(16,16),'blue'),'Later figure')
        self.assertLessEqual(collector.bytes,1024)
        with Image.open(self.path.parent/'figure-0001.png') as image:self.assertEqual(image.getpixel((0,0)),(255,255,255))
        self.assertEqual(collector.omitted,1)

    def test_docling_pdf_adapter_exports_page_labeled_pictures_without_duplicate_base64(self):
        image=Image.new('RGB',(30,20),'green')
        picture=SimpleNamespace(prov=[SimpleNamespace(page_no=3)],get_image=lambda doc:image,
            caption_text=lambda doc:'Processing architecture')
        document=Mock();document.pictures=[picture];document.export_to_markdown.return_value='Architecture in figure 1.'
        document.model_dump.return_value={'pictures':[{'caption':'Processing architecture'}]}
        converter=Mock();converter.convert.return_value=SimpleNamespace(document=document,status=SimpleNamespace(value='success'))
        factory=Mock(return_value=converter)
        modules={name:ModuleType(name) for name in ('docling','docling.document_converter','docling.datamodel',
            'docling.datamodel.base_models','docling.datamodel.pipeline_options','docling.datamodel.accelerator_options')}
        modules['docling.document_converter'].DocumentConverter=factory
        modules['docling.document_converter'].PdfFormatOption=lambda **kw:kw
        modules['docling.document_converter'].ImageFormatOption=lambda **kw:kw
        modules['docling.datamodel.base_models'].InputFormat=SimpleNamespace(PDF='pdf',IMAGE='image')
        modules['docling.datamodel.pipeline_options'].PdfPipelineOptions=lambda:SimpleNamespace()
        modules['docling.datamodel.accelerator_options'].AcceleratorOptions=lambda **kw:kw
        modules['docling.datamodel.accelerator_options'].AcceleratorDevice=SimpleNamespace(CPU='cpu')
        self.path=self.path.with_suffix('.pdf');self.path.write_bytes(b'%PDF fixture')
        with patch.dict(sys.modules,modules):result=attachments.preprocess(self.path,self.options)
        figure=result['metadata']['figures'][0]
        self.assertEqual(figure['page'],3);self.assertIn('Processing architecture',figure['label'])
        self.assertTrue((self.path.parent/(figure['key']+'.png')).is_file())
        pipeline=factory.call_args.kwargs['format_options']['pdf']['pipeline_options']
        self.assertTrue(pipeline.generate_page_images);self.assertTrue(pipeline.generate_picture_images)
        self.assertFalse(pipeline.enable_remote_services)
        self.assertIn('pages',document.model_dump.call_args.kwargs['exclude'])

    def test_full_word_and_powerpoint_packages_created_by_independent_libraries(self):
        try:
            from docx import Document
            from pptx import Presentation
        except ImportError:self.skipTest('Optional independent Office fixture libraries are unavailable')
        document=Document();document.add_heading('System architecture',1);document.add_picture(io.BytesIO(png(1)))
        document.add_paragraph('Figure one: the processing queue.');document.save(self.path)
        with patch.object(attachments,'docling_convert',side_effect=ValueError('not installed')):
            result=attachments.preprocess(self.path,self.options)
        self.assertEqual(len(result['metadata']['figures']),1);self.assertIn('processing queue',result['text'])
        slides=Presentation();slide=slides.slides.add_slide(slides.slide_layouts[6])
        slide.shapes.add_picture(io.BytesIO(png(2)),0,0)
        self.path=self.path.with_suffix('.pptx');slides.save(self.path)
        with patch.object(attachments,'docling_convert',side_effect=ValueError('not installed')):
            result=attachments.preprocess(self.path,self.options)
        self.assertEqual(result['metadata']['figures'][0]['slide'],1)

    def test_docling_office_adapter_explicitly_disables_remote_and_local_fetch(self):
        document=Mock();document.export_to_markdown.return_value='Office content';document.model_dump.return_value={}
        converter=Mock();converter.convert.return_value=SimpleNamespace(document=document,status=SimpleNamespace(value='success'))
        factory=Mock(return_value=converter)
        names=('docling','docling.document_converter','docling.datamodel','docling.datamodel.backend_options',
            'docling.datamodel.base_models','docling.datamodel.pipeline_options','docling.datamodel.accelerator_options')
        modules={name:ModuleType(name) for name in names};formats=modules['docling.document_converter']
        formats.DocumentConverter=factory
        for name in ('PdfFormatOption','ImageFormatOption','WordFormatOption'):setattr(formats,name,lambda **kw:kw)
        modules['docling.datamodel.backend_options'].MsWordBackendOptions=lambda **kw:SimpleNamespace(**kw)
        modules['docling.datamodel.base_models'].InputFormat=SimpleNamespace(PDF='pdf',IMAGE='image',DOCX='docx')
        modules['docling.datamodel.pipeline_options'].PdfPipelineOptions=lambda:SimpleNamespace()
        modules['docling.datamodel.accelerator_options'].AcceleratorOptions=lambda **kw:kw
        modules['docling.datamodel.accelerator_options'].AcceleratorDevice=SimpleNamespace(CPU='cpu')
        with patch.dict(sys.modules,modules):attachments.docling_convert(self.path,self.options)
        controls=factory.call_args.kwargs['format_options']['docx']['backend_options']
        self.assertFalse(controls.enable_remote_fetch);self.assertFalse(controls.enable_local_fetch)


class FigureWorkflowTests(unittest.TestCase):
    def test_model_reads_manifest_then_inspects_a_later_word_figure_on_vision_worker(self):
        chat=Scripted([]);eyes=Scripted([answer('Observed the first four figures.'),answer('Figure six shows a queue.')])
        nodes=[dict(node(),vision=False),dict(node('eyes','Slave-1'),vision=True)]
        with service(nodes=nodes,clients={'node-1':chat,'eyes':eyes}) as (app,client,_):
            sid=client.call('/sessions',{})['id']
            file=client.call('/uploads',{'session':sid,'name':'architecture.docx','data':base64.b64encode(office_package(count=6)).decode()})
            row=ready(client,sid)[0];self.assertEqual(row['state'],'ready',row['error'])
            target=file['id']+':figure-0006'
            chat.scripts=iter([call('read_attachments',query='picture 6',attachment_ids=[file['id']]),
                call('inspect_images',question='Explain picture six.',attachment_ids=[file['id']],image_refs=[target]),
                answer('The diagram shows a queue.')])
            job=client.call('/jobs',{'session':sid,'prompt':'Review the sixth architecture diagram.'})
            self.assertEqual(finished(client,job['id'])['state'],'completed')
            self.assertEqual(len(eyes.calls[0][1][-1]['images']),4)
            self.assertEqual(len(eyes.calls[1][1][-1]['images']),1)
            self.assertIn(target,eyes.calls[1][1][-1]['content'])
            self.assertIn('picture 6',eyes.calls[1][1][-1]['content'])
            manifest=json.loads(next(m['content'] for m in chat.calls[1][1] if m['role']=='tool'))
            self.assertTrue(any(item['ref']==target for item in manifest['visual_inputs']))
            self.assertEqual(client.call('/sessions')[0]['node'],'node-1')
            self.assertNotIn(str(app.attachments.root),json.dumps(row))

    def test_vision_capable_primary_receives_document_figures_in_named_order(self):
        model=Scripted([answer('I see the supplied diagrams.')])
        with service(nodes=[dict(node(),vision=True)],clients={'node-1':model}) as (_,client,_):
            sid=client.call('/sessions',{})['id']
            client.call('/uploads',{'session':sid,'name':'slides.pptx','data':base64.b64encode(office_package('pptx')).decode()})
            ready(client,sid)
            job=client.call('/jobs',{'session':sid,'prompt':'Compare the slides.'})
            self.assertEqual(finished(client,job['id'])['state'],'completed')
            prompt=model.calls[0][1][-1]
            self.assertEqual(len(prompt['images']),2)
            self.assertIn('Slide 1',prompt['content'])

    def test_figure_paths_persist_and_background_references_belong_to_the_child_snapshot(self):
        with tempfile.TemporaryDirectory() as temp:
            with service(path=temp,nodes=[dict(node(),vision=True)],clients={'node-1':Scripted([answer('Child result')])}) as (app,client,_):
                sid=client.call('/sessions',{})['id']
                file=client.call('/uploads',{'session':sid,'name':'architecture.docx','data':base64.b64encode(office_package()).decode()})
                ready(client,sid)
                job=client.call('/jobs',{'session':sid,'prompt':'Review diagrams.','background':True})
                done=finished(client,job['id']);self.assertEqual(done['state'],'completed')
                child=json.loads(done['attachment_ids'])[0]
                self.assertNotEqual(child,file['id'])
                items=app.attachments.visual_items([child]);self.assertTrue(all(i['ref'].startswith(child+':') for i in items))
                client.call('/uploads/detach',{'session':sid,'id':file['id']})
                self.assertEqual(len(app.attachments.visual_items([child])),2)
            with service(path=temp) as (app,_,_):
                self.assertEqual(len(app.attachments.visual_items([child])),2)
                self.assertTrue(all(Path(item['path']).exists() for item in app.attachments.visual_items([child])))

    def test_unknown_or_other_attachment_image_refs_are_rejected_before_image_loading(self):
        with service() as (app,client,_):
            sid=client.call('/sessions',{})['id']
            file=client.call('/uploads',{'session':sid,'name':'architecture.docx','data':base64.b64encode(office_package()).decode()})
            ready(client,sid)
            for refs in ([file['id']+':../source.docx'],['b'*32+':figure-0001'],[],[file['id']+':figure-0001']*2):
                with self.assertRaises(ValueError):app.attachments.visual_selection([file['id']],refs)

    def test_changed_figure_bytes_fail_integrity_validation(self):
        with service() as (app,client,_):
            sid=client.call('/sessions',{})['id']
            file=client.call('/uploads',{'session':sid,'name':'architecture.docx','data':base64.b64encode(office_package()).decode()})
            ready(client,sid)
            selected,_=app.attachments.visual_selection([file['id']])
            Path(selected[0]['path']).write_bytes(png(7))
            with self.assertRaisesRegex(ValueError,'figure changed'):app.attachments.image_data(selected)


if __name__=='__main__':unittest.main()
