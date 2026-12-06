"""Optional Tk terminal window: JSON font and colors apply live on the UI thread."""
import queue
import threading


def apply_style(root,output,entry,settings):
    font=(settings['font']['family'],settings['font']['size'],settings['font']['weight'])
    colors=settings['colors']
    root.title(settings['window']['title'])
    root.geometry(f"{settings['window']['width']}x{settings['window']['height']}")
    for widget in (output,entry):
        widget.configure(font=font,background=colors['background'],foreground=colors['foreground'],
                         insertbackground=colors['accent'])


def run_window(client,session,config):
    import tkinter as tk
    from tkinter.scrolledtext import ScrolledText
    from teletype import Terminal
    from teletype_config import printable
    try:
        root=tk.Tk()
    except tk.TclError as exc:
        raise ValueError("Cannot open a native terminal window; check the desktop display or run without --window") from exc
    output=ScrolledText(root,wrap='word',state='disabled')
    output.pack(fill='both',expand=True)
    entry=tk.Entry(root)
    entry.pack(fill='x')
    events,lines=queue.Queue(),queue.Queue()
    class WindowTerminal(Terminal):
        def say(self,text='',end='\n'):
            events.put(('output',printable(text,self.config.snapshot())+end))
        def read_line(self):
            self.say(self.config.snapshot()['prompt'],end='')
            line=lines.get()
            if line is None: raise EOFError
            return line
        def config_event(self,event):
            super().config_event(event)
            if event['ok']: events.put(('style',event['config']))
    terminal=WindowTerminal(client,session,config)
    apply_style(root,output,entry,config.snapshot())
    def submit(_=None):
        text=entry.get()
        entry.delete(0,'end')
        terminal.say(text)
        lines.put(text)
    entry.bind('<Return>',submit)
    entry.focus_set()
    def close():
        terminal.closed.set()
        lines.put(None)
        root.destroy()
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
            elif kind=='finished':
                entry.configure(state='disabled')
            else:
                output.configure(state='normal')
                output.insert('end',data)
                output.see('end')
                output.configure(state='disabled')
        if not terminal.closed.is_set(): root.after(50,pump)
    root.after(50,pump)
    root.mainloop()
    return 0
