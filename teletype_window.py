"""Optional Tk terminal: file pickers, drag/drop, previews and live JSON appearance."""
from collections import deque
from pathlib import Path
import queue
import threading
from urllib.parse import unquote,urlsplit


def apply_style(root,output,entry,settings):
    font=(settings['font']['family'],settings['font']['size'],settings['font']['weight'])
    colors=settings['colors']
    root.title(settings['window']['title'])
    root.geometry(f"{settings['window']['width']}x{settings['window']['height']}")
    for widget in (output,entry):
        widget.configure(font=font,background=colors['background'],foreground=colors['foreground'],
                         insertbackground=colors['accent'])


def dropped_files(root,data):
    """TkDnD provides a Tcl list, not a shell command (including paths with braces)."""
    paths=[]
    for value in root.tk.splitlist(data):
        if value.startswith('file://'):
            parsed=urlsplit(value)
            if parsed.netloc not in ('','localhost'): raise ValueError('Remote file URLs are unsupported')
            value=unquote(parsed.path)
            import os,re
            if os.name=='nt' and re.match(r'^/[A-Za-z]:',value): value=value[1:]
        paths.append(Path(value).expanduser())
    return paths


def run_window(client,session,config):
    import tkinter as tk
    from tkinter import filedialog
    from tkinter.scrolledtext import ScrolledText
    from teletype import Terminal
    from teletype_config import printable
    try:
        from tkinterdnd2 import TkinterDnD,DND_FILES
        root_class=TkinterDnD.Tk
    except ImportError:
        root_class=tk.Tk;DND_FILES=None
    try: root=root_class()
    except tk.TclError as exc:
        raise ValueError('Cannot open a native terminal window; check the desktop display or run without --window') from exc
    toolbar=tk.Frame(root);toolbar.pack(fill='x')
    output=ScrolledText(root,wrap='word',state='disabled');output.pack(fill='both',expand=True)
    entry=tk.Entry(root);entry.pack(fill='x')
    events,lines=queue.Queue(),queue.Queue();previews=deque(maxlen=16)
    class WindowTerminal(Terminal):
        def say(self,text='',end='\n'):
            events.put(('output',printable(text,self.config.snapshot())+end))
        def read_line(self):
            while not self.closed.is_set():
                self.say(self.config.snapshot()['prompt'],end='')
                line=lines.get()
                if line is None: raise EOFError
                if isinstance(line,tuple) and line[0]=='upload':
                    try:
                        self.upload(line[1])
                        if len(line)>2 and line[2]: return line[2]
                    except (ValueError,OSError) as exc: self.say('Upload error: '+str(exc))
                    continue
                return line
            raise EOFError
        def config_event(self,event):
            super().config_event(event)
            if event['ok']: events.put(('style',event['config']))
        def artifact(self,value):
            local=super().artifact(value)
            if local and self.config.snapshot()['attachments']['preview_images']:
                events.put(('image',local))
            return local
        def select_upload(self,value):
            self.say('\n'+value['message'])
            result=queue.Queue(maxsize=1)
            events.put(('select_upload',(value,result)))
            while not self.closed.is_set():
                try: return result.get(timeout=.2)
                except queue.Empty: pass
            return None
    terminal=WindowTerminal(client,session,config)
    apply_style(root,output,entry,config.snapshot())
    def queue_files(paths):
        if paths:
            # A composed prompt and a drop/picker selection travel through the same queue.
            prompt=entry.get().strip();entry.delete(0,'end')
            if prompt: terminal.say(prompt)
            lines.put(('upload',tuple(Path(path) for path in paths),prompt))
    tk.Button(toolbar,text='Upload files',command=lambda:queue_files(filedialog.askopenfilenames(parent=root))).pack(side='left')
    tk.Button(toolbar,text='Upload directory',command=lambda:queue_files([folder] if (folder:=filedialog.askdirectory(parent=root)) else [])).pack(side='left')
    tk.Label(toolbar,text='Drop files here' if DND_FILES else 'Install tkinterdnd2 for drag-and-drop; upload buttons are available').pack(side='left')
    def drop(event):
        if not config.snapshot()['attachments']['drag_and_drop']: return 'refuse_drop'
        try: queue_files(dropped_files(root,event.data))
        except ValueError as exc: terminal.say('Upload error: '+str(exc));return 'refuse_drop'
        return 'copy'
    if DND_FILES:
        for widget in (root,output,entry):
            widget.drop_target_register(DND_FILES);widget.dnd_bind('<<Drop>>',drop)
    def submit(_=None):
        text=entry.get();entry.delete(0,'end');terminal.say(text);lines.put(text)
    entry.bind('<Return>',submit);entry.focus_set()
    def close(): terminal.closed.set();lines.put(None);root.destroy()
    root.protocol('WM_DELETE_WINDOW',close)
    def work():
        try: terminal.run()
        except Exception as exc: events.put(('output','Error: '+str(exc)+'\n'))
        finally: events.put(('finished',None))
    threading.Thread(target=work,daemon=True).start()
    def pump():
        while not events.empty():
            kind,data=events.get_nowait()
            if kind=='style': apply_style(root,output,entry,data)
            elif kind=='select_upload':
                value,result=data
                if value['kind']=='directory':
                    folder=filedialog.askdirectory(parent=root,title=value['message'])
                    selected=[folder] if folder else []
                else:
                    types=[('Images','*.png *.jpg *.jpeg *.webp *.tif *.tiff *.bmp')] if value['kind']=='image' else [('Documents','*.pdf *.docx *.pptx *.xlsx *.csv *.tsv *.txt *.md *.json')] if value['kind']=='document' else [('Supported files','*.png *.jpg *.jpeg *.webp *.tif *.tiff *.bmp *.pdf *.docx *.pptx *.xlsx *.csv *.tsv *.txt *.md *.json')]
                    selected=filedialog.askopenfilenames(parent=root,title=value['message'],filetypes=types)
                result.put([Path(path) for path in selected])
            elif kind=='finished': entry.configure(state='disabled')
            elif kind=='image':
                try:
                    from PIL import Image,ImageTk
                    with Image.open(data) as image:
                        if image.width*image.height>1024**2: raise ValueError('Preview pixel limit exceeded')
                        image.thumbnail((640,640));preview=ImageTk.PhotoImage(image.copy(),master=root)
                    previews.append(preview)
                    output.configure(state='normal');output.image_create('end',image=preview);output.insert('end','\n');output.see('end');output.configure(state='disabled')
                except Exception as exc: terminal.say('Image saved; preview unavailable: '+str(exc))
            else:
                output.configure(state='normal');output.insert('end',data);output.see('end');output.configure(state='disabled')
        if not terminal.closed.is_set(): root.after(50,pump)
    root.after(50,pump);root.mainloop()
    return 0
