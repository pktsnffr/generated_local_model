"""Isolated local Diffusers worker. No hosted image service or arbitrary code tool."""
import argparse
import json
import os
from pathlib import Path

from crawler_transport import private_json


def generate(request):
    try:
        import torch
        from diffusers import AutoPipelineForText2Image
    except ImportError as exc:
        raise ValueError('Install requirements-images.txt in the server Python environment') from exc
    options=request['options'];device=options['device']
    dtype=torch.float32 if device=='cpu' else torch.float16
    pipeline=AutoPipelineForText2Image.from_pretrained(options['model'],torch_dtype=dtype,
                 use_safetensors=True,local_files_only=not options['allow_downloads'])
    pipeline.to(device)
    generator=torch.Generator(device='cpu').manual_seed(request['seed'])
    with torch.inference_mode():
        result=pipeline(prompt=request['prompt'],width=options['width'],height=options['height'],
                        num_inference_steps=options['steps'],guidance_scale=options['guidance_scale'],generator=generator)
    if any(getattr(result,'nsfw_content_detected',None) or []):
        raise ValueError('The image pipeline declined this output')
    output=Path(request['output']);result.images[0].save(output,format='PNG');os.chmod(output,0o600)
    return {'model':options['model'],'seed':request['seed'],'width':options['width'],'height':options['height']}


def main():
    parser=argparse.ArgumentParser();parser.add_argument('--request',type=Path,required=True);parser.add_argument('--response',type=Path,required=True)
    args=parser.parse_args()
    try: response=generate(json.loads(args.request.read_text()))
    except Exception as exc: response={'error':str(exc)[:1500]}
    private_json(args.response,response)


if __name__=='__main__': main()
