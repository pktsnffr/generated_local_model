"""Validated appearance settings and a watcher that retains the last valid edit."""
import copy
import hashlib
import json
from pathlib import Path
import re
import threading
import unicodedata

from server_config import _shape, _text, _integer, _boolean

DEFAULT_PATH = Path(__file__).with_name('teletype.json')


def validate(value):
    expected={'font','colors','symbols','window','prompt','banner','show_banner','show_task_notifications',
              'history_messages','monitor_seconds','config_check_seconds','attachments'}
    if isinstance(value,dict):
        value=copy.deepcopy(value)
        value.setdefault('attachments',{'drag_and_drop':True,'preview_images':True,'download_dir':None})
    _shape(value,expected,'Teletype configuration')
    for key,keys in [('font',{'family','size','weight'}),('colors',{'background','foreground','accent'}),
                     ('symbols',{'enabled','unicode'}),('window',{'title','width','height'})]:
        _shape(value[key],keys,key)
    for label,s,limit in [('font.family',value['font']['family'],100),('window.title',value['window']['title'],120),
                          ('prompt',value['prompt'],80),('banner',value['banner'],120)]:
        _text(s,1,limit,label)
    for label,n,low,high in [('font.size',value['font']['size'],6,72),('window.width',value['window']['width'],320,3840),
                      ('window.height',value['window']['height'],240,2160),('history_messages',value['history_messages'],1,1000)]:
        _integer(n,low,high,label)
    if value['font']['weight'] not in ('normal','bold'): raise ValueError('Invalid font weight')
    for color in value['colors'].values():
        if not isinstance(color,str) or not re.fullmatch('#[0-9a-fA-F]{6}',color): raise ValueError('Colors must be #RRGGBB')
    for flag in [value['show_banner'],value['show_task_notifications'],*value['symbols'].values()]:
        _boolean(flag,'Teletype toggle')
    for key,low,high in [('monitor_seconds',.1,60),('config_check_seconds',.05,10)]:
        if type(value[key]) not in (int,float) or not low<=value[key]<=high:
            raise ValueError('Invalid polling interval: '+key)
    attachment=value['attachments']
    _shape(attachment,{'drag_and_drop','preview_images','download_dir'},'attachments')
    for key in ('drag_and_drop','preview_images'):_boolean(attachment[key],'attachments.'+key)
    if attachment['download_dir'] is not None:
        _text(attachment['download_dir'],1,4096,'attachments.download_dir')
    return value


class Config:
    def __init__(self,path=DEFAULT_PATH):
        self.path=Path(path).expanduser().resolve()
        self.lock=threading.Lock()
        self.signature=None
        self.error=''
        raw=self._read()
        self.value=validate(json.loads(raw))
        self.signature=hashlib.sha256(raw).hexdigest()

    def _read(self):
        with self.path.open('rb') as f: raw=f.read(65537)
        if len(raw)>65536: raise ValueError('Configuration exceeds 64 KiB')
        return raw

    def snapshot(self):
        with self.lock: return copy.deepcopy(self.value)

    def setting(self,*keys):
        """Read a small setting without copying unrelated fonts/window options."""
        with self.lock:
            value=self.value
            for key in keys: value=value[key]
            return copy.deepcopy(value)

    def render(self,text):
        with self.lock: unicode_enabled=self.value['symbols']['unicode']
        return printable(text,{'symbols':{'unicode':unicode_enabled}})

    def check(self):
        try:
            raw=self._read()
            signature=hashlib.sha256(raw).hexdigest()
        except (OSError,ValueError) as exc:
            signature=str(exc)
            raw=None
        if signature==self.signature: return None
        self.signature=signature
        try:
            if raw is None: raise ValueError(signature)
            updated=validate(json.loads(raw))
        except (ValueError,TypeError) as exc:
            self.error=str(exc)
            return {'ok':False,'error':self.error}
        with self.lock: self.value=updated
        self.error=''
        return {'ok':True,'config':updated}

    def watch(self,stop,callback):
        while not stop.wait(self.setting('config_check_seconds')):
            event=self.check()
            if event: callback(event)


def printable(text, settings):
    text=re.sub(r'[\x00-\x08\x0b-\x1f\x7f-\x9f]','',str(text))
    if not settings['symbols']['unicode']:
        normalized=unicodedata.normalize('NFKD',text)
        text=''.join(c for c in normalized if not unicodedata.combining(c)).encode('ascii',errors='replace').decode()
    return text
