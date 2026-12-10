import contextlib
import importlib.util
import io
import os
from pathlib import Path
import shutil
import select
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
CLI = ROOT / 'src/easymux.py'
spec = importlib.util.spec_from_file_location('easymux', CLI)
easymux = importlib.util.module_from_spec(spec)
spec.loader.exec_module(easymux)


class Arguments(unittest.TestCase):
    def test_workspace_aliases(self):
        for number, word in enumerate(easymux.WORDS, 1):
            for alias in (str(number), word, 'easymux-' + word):
                self.assertEqual(easymux.session_name(alias), 'easymux-' + word)
        for invalid in ('0', '10', 'easymux-', '*', 'one;kill-server', 'other'):
            with self.assertRaises(easymux.EasyMuxError):
                easymux.session_name(invalid)

    def test_conflicting_options(self):
        for args in (['--one', '--nine'], ['--duo', '--trio'], ['--claude', '--codex'],
                     ['--claude', '--antigravity'], ['--codex', '--agy'],
                     ['--duo', '--nona'], ['--trio', '--nona'], ['--list', '--nona'],
                     ['--list', '--killall'], ['--kill', '--codex'], ['--kill', '--antigravity'],
                     ['--list', '--one'], ['--kill', 'two', '--one'], ['--killall', '--detach'],
                     ['--unknown']):
            with self.subTest(args=args), contextlib.redirect_stderr(io.StringIO()):
                with self.assertRaises(SystemExit) as error:
                    easymux.main(args)
                self.assertEqual(error.exception.code, 2)

    def test_invalid_custom_command_options(self):
        cases = [('-c',), ('-c', ''), ('-c', ' \n ')]
        cases += [('-c', 'echo hello', flag) for flag in
                  ('--claude', '--codex', '--antigravity', '--agy', '--list', '--kill', '--killall')]
        for args in cases:
            with self.subTest(args=args), contextlib.redirect_stderr(io.StringIO()):
                with self.assertRaises(SystemExit) as error:
                    easymux.main(args)
                self.assertEqual(error.exception.code, 2)

    def test_resolve_agent_prefers_agy_and_falls_back_to_antigravity(self):
        with patch.object(shutil, 'which', side_effect=lambda name: '/usr/bin/' + name if name == 'agy' else None):
            self.assertEqual(easymux.resolve_agent('antigravity'), '/usr/bin/agy')
        with patch.object(shutil, 'which', side_effect=lambda name: '/usr/bin/' + name if name == 'antigravity' else None):
            self.assertEqual(easymux.resolve_agent('antigravity'), '/usr/bin/antigravity')
        with patch.object(shutil, 'which', return_value=None):
            with self.assertRaisesRegex(easymux.EasyMuxError, r'antigravity \(agy\) is not on PATH'):
                easymux.resolve_agent('antigravity')

    def test_missing_tmux_is_actionable(self):
        with patch.object(shutil, 'which', return_value=None):
            with self.assertRaisesRegex(easymux.EasyMuxError, 'install-deps'):
                easymux.Tmux()

    def test_failed_creation_removes_partial_workspace(self):
        version = subprocess.CompletedProcess([], 0, 'tmux 3.1c\n', '')
        with patch.object(shutil, 'which', return_value='/usr/bin/tmux'), \
                patch.object(subprocess, 'run', return_value=version):
            tmux = easymux.Tmux()
        result = subprocess.CompletedProcess([], 0, '%0\n', '')
        with patch.object(tmux, 'run', side_effect=[result, easymux.EasyMuxError('failure'), result]) as run:
            with self.assertRaisesRegex(easymux.EasyMuxError, 'failure'):
                tmux.create('easymux-one', 9, None)
            self.assertEqual(run.call_args.args, ('kill-session', '-t', '=easymux-one'))


class TerminalEnvironment(unittest.TestCase):
    def test_known_terminal_is_preserved(self):
        with patch.dict(os.environ, TERM='xterm-kitty'), \
                patch.object(shutil, 'which', return_value='/usr/bin/infocmp'), \
                patch.object(subprocess, 'run', return_value=subprocess.CompletedProcess([], 0)):
            self.assertEqual(easymux.attachment_environment()['TERM'], 'xterm-kitty')

    def test_missing_kitty_falls_back_without_changing_environment(self):
        with patch.dict(os.environ, TERM='xterm-kitty'), \
                patch.object(shutil, 'which', return_value='/usr/bin/infocmp'), \
                patch.object(subprocess, 'run', side_effect=[subprocess.CompletedProcess([], 1),
                                                            subprocess.CompletedProcess([], 0)]), \
                contextlib.redirect_stderr(io.StringIO()) as stderr:
            self.assertEqual(easymux.attachment_environment()['TERM'], 'xterm-256color')
            self.assertEqual(os.environ['TERM'], 'xterm-kitty')
            self.assertIn('kitten ssh', stderr.getvalue())

    def test_missing_descriptions_fail_with_guidance(self):
        for term in ('xterm-kitty', 'unrecognized-terminal'):
            with self.subTest(term=term), patch.dict(os.environ, TERM=term), \
                    patch.object(shutil, 'which', return_value='/usr/bin/infocmp'), \
                    patch.object(subprocess, 'run', return_value=subprocess.CompletedProcess([], 1)):
                with self.assertRaisesRegex(easymux.EasyMuxError, 'Install.*terminfo'):
                    easymux.attachment_environment()

    def test_invalid_terminal_is_rejected(self):
        for term in ('', 'dumb', 'unknown'):
            with self.subTest(term=term), patch.dict(os.environ, TERM=term):
                with self.assertRaisesRegex(easymux.EasyMuxError, 'ssh -t'):
                    easymux.attachment_environment()


@unittest.skipUnless(shutil.which('tmux'), 'tmux is required for integration tests')
class Workspaces(unittest.TestCase):
    def setUp(self):
        # Keep Unix socket paths short enough on macOS as well as Linux.
        self.temp = tempfile.TemporaryDirectory(prefix='em-', dir='/tmp')
        self.addCleanup(self.temp.cleanup)
        self.directory = Path(self.temp.name).resolve()
        self.env = dict(os.environ, HOME=str(self.directory), SHELL='/bin/sh',
                        XDG_STATE_HOME=str(self.directory / 'state'), TMUX_TMPDIR=self.temp.name,
                        EASYMUX_SOCKET='easymux-test', TERM='xterm-256color')
        self.env.pop('TMUX', None)
        self.env.pop('TMUX_PANE', None)
        self.addCleanup(lambda: self.tmux('kill-server', check=False))

    def cli(self, *args, check=True):
        result = subprocess.run([sys.executable, str(CLI), *args], env=self.env, cwd=self.directory,
                                stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=20)
        if check:
            self.assertEqual(result.returncode, 0, result.stderr)
        return result

    def tmux(self, *args, check=True, socket='easymux-test'):
        result = subprocess.run(['tmux', '-L', socket, '-f', '/dev/null', *args],
                                env=self.env, capture_output=True, text=True, timeout=10)
        if check:
            self.assertEqual(result.returncode, 0, result.stderr)
        return result

    def panes(self, workspace='one'):
        return self.tmux('list-panes', '-t', 'easymux-' + workspace, '-F',
                         '#{pane_id} #{pane_left} #{pane_top} #{pane_width} #{pane_height}').stdout.splitlines()

    def test_grid_mouse_directory_and_resume(self):
        self.cli('--nona', '--detach')
        original = self.panes()
        self.assertEqual(len(original), 9)
        positions = [tuple(map(int, line.split()[1:3])) for line in original]
        self.assertEqual(len(set(x for x, y in positions)), 3)
        self.assertEqual(len(set(y for x, y in positions)), 3)
        self.assertEqual(len(set(positions)), 9)
        self.assertEqual(self.tmux('show-options', '-v', '-t', 'easymux-one', 'mouse').stdout.strip(), 'on')
        paths = self.tmux('list-panes', '-t', 'easymux-one', '-F', '#{pane_current_path}').stdout.splitlines()
        self.assertEqual(paths, [str(self.directory)] * 9)
        first = original[0].split()[0]
        self.tmux('resize-pane', '-t', first, '-R', '2')
        resized = self.panes()
        self.cli('--one', '--detach')
        self.assertEqual(self.panes(), resized)
        self.assertIn('easymux-one', self.cli('--list').stdout)

    def test_duo_trio_and_all_workspace_names(self):
        for number, word in enumerate(easymux.WORDS):
            layout, count = ('--duo', 2) if number % 2 == 0 else ('--trio', 3)
            self.cli('--' + word, layout, '--detach')
            panes = self.panes(word)
            self.assertEqual(len(panes), count)
            self.assertEqual(len({p.split()[2] for p in panes}), 1)
        self.assertEqual(len(self.cli('--list').stdout.splitlines()), 10)

    def test_exact_kill_and_isolated_killall(self):
        self.tmux('new-session', '-d', '-s', 'unrelated', socket='other-test')
        self.addCleanup(lambda: self.tmux('kill-server', socket='other-test', check=False))
        self.cli('--one', '--duo', '--detach')
        self.cli('--two', '--trio', '--detach')
        self.cli('--kill', '1')
        listing = self.cli('--list').stdout
        self.assertNotIn('easymux-one', listing)
        self.assertIn('easymux-two', listing)
        self.cli('--killall')
        self.assertIn('No EasyMux sessions', self.cli('--list').stdout)
        self.tmux('has-session', '-t', '=unrelated', socket='other-test')
        self.cli('--killall')
        self.assertNotEqual(self.cli('--kill', 'two', check=False).returncode, 0)

    def test_selected_and_current_workspace_kill(self):
        self.cli('--two', '--duo', '--detach')
        self.cli('--three', '--duo', '--detach')
        self.cli('--two', '--kill')
        pane = self.panes('three')[0].split()[0]
        socket = self.tmux('display-message', '-p', '#{socket_path}').stdout.strip()
        self.env.update(TMUX=socket + ',123,0', TMUX_PANE=pane)
        self.cli('--kill')
        self.assertIn('No EasyMux sessions', self.cli('--list').stdout)

    def test_incompatible_resume_preserves_processes(self):
        self.cli('--duo', '--detach')
        original = self.panes()
        for layout in ('--trio', '--nona'):
            result = self.cli(layout, '--detach', check=False)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn('already exists', result.stderr)
            self.assertEqual(self.panes(), original)

    def test_noninteractive_attach_does_not_create_workspace(self):
        result = self.cli(check=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('interactive terminal', result.stderr)
        self.assertIn('No EasyMux sessions', self.cli('--list').stdout)

    def test_interactive_mouse_focus_resize_and_detach(self):
        self.interactive_mouse_focus_resize_and_detach()

    def test_interactive_missing_kitty_mouse_focus_resize_and_detach(self):
        if not shutil.which('infocmp'):
            self.skipTest('infocmp is required to check terminal descriptions')
        probe = subprocess.run(['infocmp', 'xterm-kitty'], env=self.env, capture_output=True)
        if probe.returncode == 0:
            self.skipTest('Host already has Kitty terminfo')
        self.interactive_mouse_focus_resize_and_detach(term='xterm-kitty')

    def test_interactive_attach_ignores_tmux_of_stopped_server(self):
        self.interactive_mouse_focus_resize_and_detach(
            TMUX=str(self.directory / 'stopped') + ',1,0', TMUX_PANE='%0')

    def test_interactive_attach_ignores_tmux_inherited_from_another_terminal(self):
        # An editor launched from an EasyMux pane passes that pane's TMUX to its own terminals.
        self.cli('--two', '--detach')
        socket = self.tmux('display-message', '-p', '#{socket_path}').stdout.strip()
        pane = self.panes('two')[0].split()[0]
        self.interactive_mouse_focus_resize_and_detach(TMUX=socket + ',1,0', TMUX_PANE=pane)

    def test_interactive_attach_from_another_tmux_server_is_refused(self):
        import pty

        self.tmux('new-session', '-d', '-s', 'unrelated', socket='other-test')
        self.addCleanup(lambda: self.tmux('kill-server', socket='other-test', check=False))
        socket = self.tmux('display-message', '-p', '#{socket_path}', socket='other-test').stdout.strip()
        child_env = dict(self.env, TMUX=socket + ',1,0', TMUX_PANE='%0')
        pid, terminal = pty.fork()
        if pid == 0:
            os.chdir(self.directory)
            os.execve(sys.executable, [sys.executable, str(CLI), '--one'], child_env)
        output = b''
        try:
            while select.select([terminal], [], [], 10)[0]:
                try:
                    chunk = os.read(terminal, 65536)
                except OSError:
                    break
                if not chunk:
                    break
                output += chunk
        finally:
            if os.waitpid(pid, os.WNOHANG)[0] == 0:
                os.kill(pid, signal.SIGKILL)
                os.waitpid(pid, 0)
            os.close(terminal)
        self.assertIn(b'Detach from your other tmux server', output)
        self.assertIn('No EasyMux sessions', self.cli('--list').stdout)

    def interactive_mouse_focus_resize_and_detach(self, term=None, **environment):
        import fcntl
        import pty
        import struct
        import termios

        child_env = dict(self.env, **environment)
        if term:
            child_env['TERM'] = term
        pid, terminal = pty.fork()
        if pid == 0:
            os.chdir(self.directory)
            os.execve(sys.executable, [sys.executable, str(CLI), '--nona'], child_env)
        try:
            fcntl.ioctl(terminal, termios.TIOCSWINSZ, struct.pack('HHHH', 36, 120, 0, 0))

            def wait_for(predicate):
                deadline = time.monotonic() + 5
                while time.monotonic() < deadline:
                    if select.select([terminal], [], [], 0.05)[0]:
                        os.read(terminal, 65536)
                    if predicate():
                        return
                self.fail('Interactive terminal did not reach expected state.')

            wait_for(lambda: '1' in self.tmux('list-sessions', '-F', '#{session_attached}',
                                              check=False).stdout)
            panes = self.panes()
            right_top = next(line.split() for line in panes
                             if int(line.split()[1]) > 50 and line.split()[2] == '0')
            pane, left, top, width, height = right_top
            x, y = int(left) + 3, int(top) + 3
            os.write(terminal, f'\x1b[<0;{x};{y}M\x1b[<0;{x};{y}m'.encode())
            wait_for(lambda: self.tmux('display-message', '-p', '-t', 'easymux-one',
                                       '#{pane_id}').stdout.strip() == pane)
            # Drag the border to the left of the focused pane three cells right.
            x = int(left)
            os.write(terminal, f'\x1b[<0;{x};{y}M\x1b[<32;{x + 3};{y}M'
                              f'\x1b[<0;{x + 3};{y}m'.encode())
            wait_for(lambda: self.panes() != panes)
            os.write(terminal, b'\x02d')
            wait_for(lambda: set(self.tmux('list-sessions', '-F', '#{session_attached}').stdout.split()) == {'0'})
            self.assertEqual(len(self.panes()), 9)
        finally:
            if os.waitpid(pid, os.WNOHANG)[0] == 0:
                os.kill(pid, signal.SIGKILL)
                os.waitpid(pid, 0)
            os.close(terminal)

    def test_parallel_creation_reuses_complete_workspace(self):
        command = [sys.executable, str(CLI), '--detach']
        processes = [subprocess.Popen(command, env=self.env, cwd=self.directory,
                                      stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
                     for _ in range(2)]
        results = [process.communicate(timeout=20) for process in processes]
        for process, (stdout, stderr) in zip(processes, results):
            self.assertEqual(process.returncode, 0, stderr)
            self.assertEqual(stdout.strip(), 'easymux-one')
        self.assertEqual(len(self.panes()), 1)

    def test_agents_run_in_every_pane_and_exit_to_shell(self):
        bin_dir = self.directory / "tools with ' spaces"
        bin_dir.mkdir()
        self.env['PATH'] = str(bin_dir) + os.pathsep + self.env['PATH']
        cases = [('claude', 'claude', 'one', (), 1), ('codex', 'codex', 'two', (), 1),
                 ('antigravity', 'agy', 'three', (), 1), ('agy', 'agy', 'four', ('--duo',), 2),
                 ('claude', 'claude', 'five', ('--nona',), 9), ('codex', 'codex', 'six', ('--nona',), 9),
                 ('antigravity', 'agy', 'seven', ('--nona',), 9)]
        for flag, binary, workspace, layout, count in cases:
            marker = self.directory / (workspace + '.log')
            self.env['EASYMUX_TEST_LOG'] = str(marker)
            fake = bin_dir / binary
            fake.write_text('#!/bin/sh\nprintf "started\\n" >> "$EASYMUX_TEST_LOG"\n')
            fake.chmod(0o755)
            # tmux retains its server environment, so update the log for subsequent workspaces.
            if workspace != 'one':
                self.tmux('set-environment', '-g', 'EASYMUX_TEST_LOG', str(marker))
            self.cli('--' + workspace, '--' + flag, *layout, '--detach')
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline:
                if marker.exists() and len(marker.read_text().splitlines()) == count:
                    break
                time.sleep(0.05)
            self.assertTrue(marker.exists())
            self.assertEqual(len(marker.read_text().splitlines()), count)
            self.assertEqual(len(self.panes(workspace)), count)
            dead = self.tmux('list-panes', '-t', 'easymux-' + workspace, '-F', '#{pane_dead}').stdout.splitlines()
            self.assertEqual(dead, ['0'] * count)
        # --antigravity and --agy share the same canonical agent setting when resuming.
        self.cli('--three', '--agy', '--detach')
        self.cli('--four', '--antigravity', '--detach')

    def test_session_auto_tag_in_list_and_status_bar(self):
        alpha = self.directory / 'project-alpha'
        beta = self.directory / 'project-beta'
        alpha.mkdir()
        beta.mkdir()
        result = subprocess.run([sys.executable, str(CLI), '--one', '-c', 'sleep 30', '--detach'],
                                env=self.env, cwd=alpha, capture_output=True, text=True, timeout=20)
        self.assertEqual(result.returncode, 0, result.stderr)

        deadline = time.monotonic() + 5
        listing = ''
        while time.monotonic() < deadline:
            listing = self.cli('--list').stdout
            if f'sleep @ {alpha}' in listing:
                break
            time.sleep(0.05)
        self.assertIn('SESSION\tWINDOWS\tCLIENTS\tLAYOUT\tTAG\tCOMMAND', listing)
        self.assertIn(f'sleep @ {alpha}', listing)

        status_left = self.tmux('show-options', '-qv', '-t', 'easymux-one', 'status-left').stdout.rstrip('\n')
        self.assertEqual(status_left, easymux.STATUS_LEFT)
        rendered = self.tmux('display-message', '-p', '-t', 'easymux-one', status_left).stdout.rstrip('\n')
        self.assertEqual(rendered, '[easymux-one | sleep @ project-alpha] ')

        # Switching directory and launching a program inside a shell session updates both tags.
        self.cli('--two', '--detach')
        pane = self.panes('two')[0].split()[0]
        self.tmux('send-keys', '-t', pane, f'cd {beta} && sleep 30', 'Enter')
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            listing = self.cli('--list').stdout
            rendered = self.tmux('display-message', '-p', '-t', 'easymux-two', status_left).stdout.rstrip('\n')
            if f'sleep @ {beta}' in listing and rendered == '[easymux-two | sleep @ project-beta] ':
                break
            time.sleep(0.05)
        self.assertIn(f'sleep @ {beta}', listing)
        self.assertEqual(rendered, '[easymux-two | sleep @ project-beta] ')

    def test_custom_command_runs_in_every_pane_and_resumes(self):
        command = " printf '%s\\n' \"quoted ' argument\" | cat >> 'custom log'; exit 7 # done\n"
        self.cli('--duo', '-c', command, '--detach')
        marker = self.directory / 'custom log'
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            if marker.exists() and len(marker.read_text().splitlines()) == 2:
                break
            time.sleep(0.05)
        self.assertEqual(marker.read_text().splitlines(), ["quoted ' argument"] * 2)
        original = self.panes()
        self.assertEqual(len(original), 2)
        self.assertIn(command, self.cli('--list').stdout)
        self.cli('--detach')
        self.cli('--command', command, '--detach')
        for flags in [('-c', 'echo different'), ('--codex',), ('--claude',), ('--antigravity',)]:
            result = self.cli(*flags, '--detach', check=False)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn('already exists', result.stderr)
        self.assertEqual(self.panes(), original)
        # Each pane must accept shell input after the command exits unsuccessfully.
        for pane in original:
            self.tmux('send-keys', '-t', pane.split()[0],
                      "printf 'shell ready\\n' >> 'shell log'", 'Enter')
        shell_marker = self.directory / 'shell log'
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            if shell_marker.exists() and len(shell_marker.read_text().splitlines()) == 2:
                break
            time.sleep(0.05)
        self.assertEqual(shell_marker.read_text().splitlines(), ['shell ready'] * 2)
        self.assertEqual(marker.read_text().splitlines(), ["quoted ' argument"] * 2)

    def test_custom_command_cannot_replace_existing_shell(self):
        self.cli('--detach')
        original = self.panes()
        result = self.cli('-c', 'echo hello', '--detach', check=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('already exists', result.stderr)
        self.assertEqual(self.panes(), original)


class Installer(unittest.TestCase):
    def test_install_is_repeatable_with_spaces_in_home(self):
        with tempfile.TemporaryDirectory(prefix='easymux home ') as temp:
            home = Path(temp)
            bin_dir = home / 'test-bin'
            bin_dir.mkdir()
            tmux = bin_dir / 'tmux'
            tmux.write_text('#!/bin/sh\nexit 0\n')
            tmux.chmod(0o755)
            env = dict(os.environ, HOME=temp, PATH=str(bin_dir) + os.pathsep + os.environ['PATH'],
                       SHELL='/bin/bash', ZDOTDIR=str(home / 'zsh'))
            profile = home / '.profile'
            profile.write_text('# existing user config\nexport KEEP_ME=yes\n')
            for _ in range(2):
                result = subprocess.run(['bash', str(ROOT / 'install.sh')], env=env,
                                        capture_output=True, text=True, timeout=20)
                self.assertEqual(result.returncode, 0, result.stderr)
            installed = home / '.local/bin/easymux'
            self.assertTrue(os.access(installed, os.X_OK))
            result = subprocess.run([str(installed), '--version'], env=env,
                                    capture_output=True, text=True, timeout=10)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn(easymux.VERSION, result.stdout)
            self.assertEqual(profile.read_text().count('# easymux:'), 1)
            self.assertIn('KEEP_ME=yes', profile.read_text())
            self.assertTrue((home / 'zsh/.zshrc').exists())


if __name__ == '__main__':
    unittest.main()
