"""Installer consent and startup integration; never downloads or runs installers."""
from contextlib import contextmanager, redirect_stdout, redirect_stderr
import io
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import Mock, patch

import halServer as hal
import ollama_setup as install


@contextmanager
def interactive(system='Windows', answers=('yes',)):
    with patch.object(install.platform,'system',return_value=system), \
         patch.object(install.sys,'stdin',Mock(isatty=Mock(return_value=True))), \
         patch('builtins.input',side_effect=answers) as ask, \
         redirect_stdout(io.StringIO()) as output:
        yield ask,output


def resources():
    return dict(gpus=[],cpu_formats=['F16'],ram_available_bytes=16*hal.GIB,
                disk_free_bytes=100*hal.GIB,ollama=None)


def config():
    return dict(mode='cpu',port=8765,context=4096,nodes=[dict(id='node-1',role='Master',devices=[],
        host='http://127.0.0.1:11500',model='fixture:f16',quantization='F16',size_bytes=1000000)])


class InstallerTests(unittest.TestCase):
    def test_existing_binary_skips_prompt_and_installer(self):
        with patch.object(install,'find_ollama',return_value='/fixture/ollama'), \
             patch('builtins.input') as ask,patch.object(install.subprocess,'run') as run, \
             patch.dict(os.environ,{'PATH':'/fixture'}):
            self.assertEqual(install.ensure_ollama(),'/fixture/ollama')
            ask.assert_not_called();run.assert_not_called()

    def test_yes_runs_requested_powershell_command_then_rechecks(self):
        with interactive(answers=(' YeS ',)) as (ask,output), \
             patch.object(install,'find_ollama',side_effect=[None,'/fixture/ollama.exe']) as find, \
             patch.object(install.shutil,'which',return_value='/fixture/powershell.exe'), \
             patch.object(install.subprocess,'run') as run,patch.dict(os.environ,{'PATH':'/fixture'}):
            self.assertEqual(install.ensure_ollama(),'/fixture/ollama.exe')
            argv=run.call_args.args[0]
            self.assertEqual(argv[:3],['/fixture/powershell.exe','-NoProfile','-Command'])
            self.assertTrue(argv[3].endswith('irm https://ollama.com/install.ps1 | iex'))
            self.assertIn("$ErrorActionPreference = 'Stop'",argv[3])
            self.assertTrue(run.call_args.kwargs['check'])
            self.assertEqual(find.call_count,2)
            self.assertIn('[y/N]',ask.call_args.args[0])
            self.assertIn(install.WINDOWS_INSTALL,output.getvalue())

    def test_no_blank_eof_and_interrupt_never_run_installer(self):
        for value in ('no','N','',EOFError(),KeyboardInterrupt()):
            with self.subTest(value=type(value).__name__ if isinstance(value,BaseException) else value), \
                 interactive(answers=(value,)),patch.object(install,'find_ollama',return_value=None), \
                 patch.object(install.subprocess,'run') as run:
                expected=KeyboardInterrupt if isinstance(value,KeyboardInterrupt) else ValueError
                with self.assertRaises(expected):install.ensure_ollama()
                run.assert_not_called()

    def test_invalid_answer_is_not_consent(self):
        with interactive(answers=('maybe','sure','no')) as (ask,_), \
             patch.object(install,'find_ollama',return_value=None),patch.object(install.subprocess,'run') as run:
            with self.assertRaisesRegex(ValueError,'declined'):install.ensure_ollama()
            self.assertEqual(ask.call_count,3);run.assert_not_called()

    def test_noninteractive_start_never_reads_input_or_runs_installer(self):
        with patch.object(install.platform,'system',return_value='Windows'), \
             patch.object(install,'find_ollama',return_value=None), \
             patch.object(install.sys,'stdin',Mock(isatty=Mock(return_value=False))), \
             patch('builtins.input') as ask,patch.object(install.subprocess,'run') as run:
            with self.assertRaisesRegex(ValueError,'interactive terminal'):install.ensure_ollama()
            ask.assert_not_called();run.assert_not_called()

    def test_failure_timeout_and_missing_binary_report_failure(self):
        cases=[(subprocess.CalledProcessError(1,['powershell']),'failed'),
               (subprocess.TimeoutExpired(['powershell'],900),'timed out'),(None,'not found')]
        for failure,message in cases:
            with self.subTest(message=message),interactive(), \
                 patch.object(install,'find_ollama',return_value=None), \
                 patch.object(install.shutil,'which',return_value='/fixture/powershell.exe'), \
                 patch.object(install.subprocess,'run',side_effect=failure):
                with self.assertRaisesRegex(ValueError,message):install.ensure_ollama()

    def test_missing_powershell_is_actionable(self):
        with interactive(),patch.object(install,'find_ollama',return_value=None), \
             patch.object(install.shutil,'which',return_value=None),patch.object(install.subprocess,'run') as run:
            with self.assertRaisesRegex(ValueError,'PowerShell was not found'):install.ensure_ollama()
            run.assert_not_called()

    def test_powershell_core_is_a_supported_fallback(self):
        with interactive(),patch.object(install,'find_ollama',side_effect=[None,'/fixture/ollama.exe']), \
             patch.object(install.shutil,'which',side_effect=lambda name:'/fixture/pwsh.exe' if name=='pwsh.exe' else None), \
             patch.object(install.subprocess,'run') as run,patch.dict(os.environ,{'PATH':'/fixture'}):
            install.ensure_ollama()
            self.assertEqual(run.call_args.args[0][0],'/fixture/pwsh.exe')

    def test_linux_and_macos_use_platform_installer_after_consent(self):
        for system in ('Linux','Darwin'):
            with self.subTest(system=system),interactive(system), \
                 patch.object(install,'find_ollama',side_effect=[None,'/fixture/ollama']), \
                 patch.object(install.shutil,'which',side_effect=lambda name:'/fixture/'+name), \
                 patch.object(install.subprocess,'run') as run,patch.dict(os.environ,{'PATH':'/fixture'}):
                install.ensure_ollama()
                self.assertEqual(run.call_args.args[0],['/fixture/sh','-c',install.POSIX_INSTALL])

    def test_missing_shell_dependencies_do_not_spawn_installer(self):
        with interactive('Linux'),patch.object(install,'find_ollama',return_value=None), \
             patch.object(install.shutil,'which',return_value=None),patch.object(install.subprocess,'run') as run:
            with self.assertRaisesRegex(ValueError,'sh and curl'):install.ensure_ollama()
            run.assert_not_called()

    def test_windows_installation_is_discovered_without_parent_path_refresh(self):
        with tempfile.TemporaryDirectory() as temp,interactive() as (_,output), \
             patch.dict(os.environ,{'LOCALAPPDATA':temp,'PATH':'/fixture','OLLAMA_INSTALL_DIR':''}), \
             patch.object(install.shutil,'which',side_effect=lambda name:'/fixture/powershell.exe' if name=='powershell.exe' else None):
            binary=Path(temp)/'Programs'/'Ollama'/'ollama.exe'
            def installed(*args,**kwargs):
                binary.parent.mkdir(parents=True);binary.write_bytes(b'fixture executable')
            with patch.object(install.subprocess,'run',side_effect=installed):
                self.assertEqual(install.ensure_ollama(),str(binary.resolve()))
            self.assertIn(str(binary.parent),os.environ['PATH'].split(os.pathsep))
            self.assertIn('Ollama found:',output.getvalue())

    def test_existing_custom_windows_directory_needs_no_install(self):
        with tempfile.TemporaryDirectory() as temp,interactive() as (ask,_), \
             patch.dict(os.environ,{'OLLAMA_INSTALL_DIR':temp,'LOCALAPPDATA':'','PATH':'/fixture'}), \
             patch.object(install.shutil,'which',return_value=None),patch.object(install.subprocess,'run') as run:
            binary=Path(temp)/'ollama.exe';binary.write_bytes(b'fixture executable')
            self.assertEqual(install.ensure_ollama(),str(binary.resolve()))
            ask.assert_not_called();run.assert_not_called()


class StartupTests(unittest.TestCase):
    def test_setup_checks_installation_before_resource_and_model_choices(self):
        with tempfile.TemporaryDirectory() as temp, \
             patch.object(hal,'local_api',side_effect=OSError('not running')), \
             patch.object(hal,'ensure_ollama',return_value='/fixture/ollama') as ensure, \
             patch.object(hal,'detect_resources',return_value=resources()), \
             patch.object(hal.Manifest,'read',return_value={'models':[dict(name='fixture:f16',size_bytes=1000000,quantization='F16')]}), \
             patch('builtins.input',side_effect=['n','1','1','0']),redirect_stdout(io.StringIO()):
            args=Mock(gpu_profile=None,context_length=4096,worker_port=11500,port=8765)
            result=hal.setup(args,Path(temp))
            ensure.assert_called_once()
            self.assertEqual(result['resources']['ollama'],'/fixture/ollama')

    def test_start_checks_installation_before_foreground_server(self):
        with tempfile.TemporaryDirectory() as temp, \
             patch.object(hal,'local_api',side_effect=OSError('not running')), \
             patch.object(hal,'ensure_ollama',return_value='/fixture/ollama') as ensure, \
             patch.object(hal,'detect_resources',return_value=resources()),patch.object(hal,'serve') as serve:
            Path(temp,'config.json').write_text(json.dumps(config()))
            self.assertEqual(hal.main(['start','--foreground','--state-dir',temp]),0)
            ensure.assert_called_once()
            self.assertEqual(serve.call_args.args[0]['resources']['ollama'],'/fixture/ollama')

    def test_decline_stops_start_before_any_worker_or_daemon(self):
        with tempfile.TemporaryDirectory() as temp, \
             patch.object(hal,'local_api',side_effect=OSError('not running')), \
             patch.object(hal,'ensure_ollama',side_effect=ValueError('installation declined')), \
             patch.object(hal.subprocess,'Popen') as spawn,patch.object(hal,'serve') as serve,redirect_stderr(io.StringIO()) as error:
            Path(temp,'config.json').write_text(json.dumps(config()))
            self.assertEqual(hal.main(['start','--state-dir',temp]),1)
            spawn.assert_not_called();serve.assert_not_called()
            self.assertIn('installation declined',error.getvalue())

    def test_background_launcher_checks_and_saves_binary_before_detaching(self):
        with tempfile.TemporaryDirectory() as temp, \
             patch.object(hal,'local_api',side_effect=OSError('not running')), \
             patch.object(hal,'ensure_ollama',return_value='/fixture/ollama') as ensure, \
             patch.object(hal,'detect_resources',return_value=resources()), \
             patch.object(hal.subprocess,'Popen') as spawn,redirect_stdout(io.StringIO()):
            Path(temp,'config.json').write_text(json.dumps(config()))
            def detached(*args,**kwargs):
                ensure.assert_called_once()
                self.assertEqual(json.loads(Path(temp,'config.json').read_text())['resources']['ollama'],'/fixture/ollama')
                self.assertEqual(kwargs['stdin'],subprocess.DEVNULL)
                return Mock(pid=123)
            spawn.side_effect=detached
            self.assertEqual(hal.main(['start','--state-dir',temp]),0)
            spawn.assert_called_once()

    def test_explicit_and_saved_demo_skip_installation(self):
        for explicit in (True,False):
            with self.subTest(explicit=explicit),tempfile.TemporaryDirectory() as temp, \
                 patch.object(hal,'local_api',side_effect=OSError('not running')), \
                 patch.object(hal,'ensure_ollama') as ensure, \
                 patch.object(hal,'detect_resources',return_value=resources()),patch.object(hal,'serve'):
                saved=config();saved['demo']=True;Path(temp,'config.json').write_text(json.dumps(saved))
                argv=['start','--foreground','--state-dir',temp]+(['--demo'] if explicit else [])
                self.assertEqual(hal.main(argv),0);ensure.assert_not_called()

    def test_running_service_skips_installation_prompt(self):
        with tempfile.TemporaryDirectory() as temp,patch.object(hal,'local_api',return_value={'service':'halServer'}), \
             patch.object(hal,'ensure_ollama') as ensure,redirect_stdout(io.StringIO()):
            self.assertEqual(hal.main(['start','--state-dir',temp]),0)
            ensure.assert_not_called()


if __name__=='__main__':unittest.main()
