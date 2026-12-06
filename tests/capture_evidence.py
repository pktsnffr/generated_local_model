#!/usr/bin/env python3
"""Run actual detached server + PTY clients; screenshot their executed transcripts.

The runtime stays dependency-free. This optional evidence helper uses Pillow to rasterize captured terminal output.
It does not claim to capture a native desktop or real GPU inference.
"""
import fcntl
import json
import os
from pathlib import Path
import pty
import select
import socket
import struct
import subprocess
import sys
import tempfile
import termios
import time

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import teletype

OUT = ROOT / 'docs/test-evidence'


class PTY:
    def __init__(self, argv):
        self.master, slave = pty.openpty()
        fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack('HHHH', 40, 120, 0, 0))
        self.proc = subprocess.Popen(argv, stdin=slave, stdout=slave, stderr=slave, cwd=ROOT,
                                     env=dict(os.environ, PYTHONUNBUFFERED='1', TERM='xterm-256color'))
        os.close(slave)
        self.data = ''

    def read(self, duration=.05):
        deadline = time.monotonic() + duration
        while time.monotonic() < deadline:
            readable, _, _ = select.select([self.master], [], [], min(.05, max(0, deadline-time.monotonic())))
            if readable:
                try:
                    part = os.read(self.master, 65536)
                    if not part: break
                    self.data += part.decode('utf-8', errors='replace').replace('\r', '')
                except OSError:
                    break

    def until(self, text, start=0, timeout=8):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            self.read()
            if text in self.data[start:]: return
        raise AssertionError(f'Missing {text!r}: {self.data}')

    def send(self, text, expected='TTY> '):
        start = len(self.data)
        os.write(self.master, (text+'\n').encode())
        self.until(expected, start)

    def finish(self):
        self.proc.wait(timeout=5)
        self.read(.1)
        os.close(self.master)
        assert self.proc.returncode == 0, self.data
        return self.data


def capture_png(name, title, transcript):
    # Rasterize the actual captured PTY bytes. This is a transcript capture,
    # not a fabricated native desktop or a claimed physical-GPU test.
    from PIL import Image, ImageDraw, ImageFont
    import textwrap
    font = ImageFont.truetype("DejaVuSansMono.ttf", 16)
    small = ImageFont.truetype("DejaVuSansMono.ttf", 13)
    lines = []
    for line in transcript.splitlines():
        lines.extend(textwrap.wrap(line, width=128, replace_whitespace=False, drop_whitespace=False) or [""])
    width, height = 1360, 115 + len(lines)*24
    canvas = Image.new("RGB", (width,height), "#101814")
    draw = ImageDraw.Draw(canvas)
    draw.rectangle((0,0,width,48), fill="#203128")
    draw.text((28,14),title,font=font,fill="#daf2d7")
    draw.text((28,64),"Captured PTY output | real service + terminal | DEMO inference fixture | no GPU inference",font=small,fill="#efce91")
    for i,line in enumerate(lines):
        draw.text((28,96+i*24),line,font=font,fill="#bce8bc")
    canvas.save(OUT/(name+".png"))


def main():
    OUT.mkdir(parents=True,exist_ok=True)
    checks = subprocess.run([sys.executable,'-m','unittest','discover','-s','tests','-v'],cwd=ROOT,text=True,capture_output=True,timeout=30)
    (OUT/'unittest.txt').write_text(checks.stdout+checks.stderr)
    assert checks.returncode == 0, checks.stdout+checks.stderr
    with tempfile.TemporaryDirectory(prefix='hal-evidence-') as temp:
        state = Path(temp)
        with socket.socket() as sock:
            sock.bind(('127.0.0.1',0))
            port = sock.getsockname()[1]
        launch_cmd = [sys.executable, 'halServer.py','start','--demo','--state-dir',temp,'--port',str(port)]
        launch = PTY(launch_cmd)
        launch_text = launch.finish()
        client = teletype.Client(state)
        try:
            deadline = time.monotonic()+10
            while True:
                try:
                    status = client.call('/status')
                    break
                except ValueError:
                    if time.monotonic()>deadline: raise
                    time.sleep(.05)
            original_pid = json.loads((state/'connection.json').read_text())['pid']
            terminal = PTY([sys.executable,'teletype.py','--state-dir',temp])
            terminal.until('TTY> ')
            terminal.send('Remember this conversation across terminal restarts.')
            terminal.send('/task Produce an independent second-pass review.')
            active_at_disconnect = client.call('/jobs')[0]['state']
            terminal.send('/quit',expected='DISCONNECTED')
            first = terminal.finish()
            started = time.monotonic()
            reopened = PTY([sys.executable,'teletype.py','--state-dir',temp])
            reopened.until('TTY> ')
            reconnect_ms = round((time.monotonic()-started)*1000,1)
            assert 'Remember this conversation across terminal restarts.' in reopened.data
            assert 'Message received' in reopened.data
            deadline = time.monotonic()+8
            while any(j['state'] in ('queued','running','waiting_approval') for j in client.call('/jobs')):
                assert time.monotonic()<deadline
                time.sleep(.05)
            reopened.send('/jobs')
            reopened.send('/quit',expected='DISCONNECTED')
            second = reopened.finish()
            assert original_pid == json.loads((state/'connection.json').read_text())['pid']
            assert len(client.call('/jobs')) == 2
            status_run = PTY([sys.executable,'halServer.py','status','--state-dir',temp])
            server_output = status_run.finish()
            server_text = ('$ python3 halServer.py start --demo --state-dir TEMP\n'+launch_text+
                           '\n$ cat TEMP/server.log\n'+(state/'server.log').read_text()+
                           '\n$ python3 halServer.py status --state-dir TEMP\n'+server_output+
                           '\n$ python3 -m unittest discover -s tests -v\n'+checks.stderr[checks.stderr.rfind('----------------------------------------------------------------------'):])
            tty_text = '$ python3 teletype.py --state-dir TEMP\n'+first+'\n$ python3 teletype.py --state-dir TEMP   # reopen\n'+second
            # Normalize the unpredictable temporary directory for legibility; actual
            # timing, IDs, process outputs and results remain untouched.
            server_text = '\n'.join(x.rstrip() for x in server_text.replace(temp,'TEMP').splitlines())+'\n'
            tty_text = '\n'.join(x.rstrip() for x in tty_text.replace(temp,'TEMP').splitlines())+'\n'
            (OUT/'server.txt').write_text(server_text)
            (OUT/'teletype.txt').write_text(tty_text)
            capture_png('server','halServer — detached service and API verification',server_text)
            capture_png('teletype','Teletype — chat, background work, disconnect and reconnect',tty_text)
            report = dict(passed=True, inference='deterministic DEMO fixture; no model weights or GPU',
                          detached_service=True, terminal_reconnect_ms=reconnect_ms,
                          background_state_at_terminal_disconnect=active_at_disconnect,
                          background_completed_after_disconnect=True, same_server_pid_after_reconnect=True,
                          retained_jobs=2, available_ollama=False, satellite_egress_tested=False)
            (OUT/'results.json').write_text(json.dumps(report,indent=2)+'\n')
            print(json.dumps(report,indent=2))
        finally:
            try:
                client.call('/shutdown',{})
            except ValueError:
                pass
            deadline = time.monotonic()+10
            while (state/'connection.json').exists() and time.monotonic()<deadline:
                time.sleep(.05)


if __name__ == '__main__':
    main()
