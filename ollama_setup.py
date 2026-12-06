"""Find Ollama and offer its official installer from an interactive launcher."""
import os
from pathlib import Path
import platform
import shutil
import subprocess
import sys

WINDOWS_INSTALL = 'irm https://ollama.com/install.ps1 | iex'
POSIX_INSTALL = 'curl -fsSL https://ollama.com/install.sh | sh'
DOWNLOAD_URL = 'https://ollama.com/download'


def find_ollama():
    found = shutil.which('ollama')
    if found:
        return str(Path(found).resolve())
    # An installer running in PowerShell cannot update its Python parent's PATH.
    # Also recognize a previous Windows installation in the documented location.
    if platform.system() == 'Windows':
        folders = []
        if os.environ.get('OLLAMA_INSTALL_DIR'):
            folders.append(Path(os.environ['OLLAMA_INSTALL_DIR']).expanduser())
        if os.environ.get('LOCALAPPDATA'):
            folders.append(Path(os.environ['LOCALAPPDATA']) / 'Programs' / 'Ollama')
        for folder in folders:
            executable = folder / 'ollama.exe'
            if executable.is_file():
                return str(executable.resolve())
    return None


def _available(executable):
    folder = str(Path(executable).parent)
    entries = os.environ.get('PATH', '').split(os.pathsep)
    if os.path.normcase(folder) not in {os.path.normcase(p) for p in entries}:
        os.environ['PATH'] = folder + os.pathsep + os.environ.get('PATH', '')
    return executable


def ensure_ollama():
    """No downloads unless the current terminal user explicitly answers yes."""
    executable = find_ollama()
    if executable:
        return _available(executable)
    system = platform.system()
    if system == 'Windows':
        command = WINDOWS_INSTALL
    elif system in ('Linux', 'Darwin'):
        command = POSIX_INSTALL
    else:
        raise ValueError('Ollama is not installed. Install it from ' + DOWNLOAD_URL)
    if not sys.stdin or not sys.stdin.isatty():
        raise ValueError('Ollama is not installed. Run setup/start in an interactive terminal to approve installation, '
                         'or install it manually: ' + command + ' (see ' + DOWNLOAD_URL + ')')
    print('Ollama is not installed. Official installation command:\n  ' + command, flush=True)
    while True:
        try:
            answer = input('Run the official Ollama installation script now? [y/N]: ').strip().lower()
        except EOFError:
            answer = 'no'
        if answer in ('y', 'yes'):
            break
        if answer in ('', 'n', 'no'):
            raise ValueError('Ollama installation declined; server was not started. Install it from ' + DOWNLOAD_URL)
        print('Please answer yes or no.')
    if system == 'Windows':
        powershell = shutil.which('powershell.exe') or shutil.which('pwsh.exe')
        if not powershell:
            raise ValueError('PowerShell was not found. Run this command in PowerShell: ' + command)
        argv = [powershell, '-NoProfile', '-Command', "$ErrorActionPreference = 'Stop'; " + command]
    else:
        shell, curl = shutil.which('sh'), shutil.which('curl')
        if not shell or not curl:
            raise ValueError('The official installer needs sh and curl. Install Ollama manually: ' + DOWNLOAD_URL)
        argv = [shell, '-c', command]
    try:
        subprocess.run(argv, check=True, timeout=900)
    except subprocess.TimeoutExpired as exc:
        raise ValueError('Ollama installation timed out. Check the installation before retrying setup/start.') from exc
    except (OSError, subprocess.CalledProcessError) as exc:
        raise ValueError('Ollama installation failed; server was not started. Retry manually: ' + command) from exc
    executable = find_ollama()
    if not executable:
        raise ValueError('Installer finished but Ollama was not found. Open a new terminal or add its install directory '
                         'to PATH, then retry setup/start. See ' + DOWNLOAD_URL)
    print('Ollama found: ' + executable, flush=True)
    return _available(executable)
