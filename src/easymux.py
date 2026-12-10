#!/usr/bin/env python3
"""Persistent terminal workspaces powered by an isolated tmux server."""

import argparse
import contextlib
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import sys

WORDS = ('one', 'two', 'three', 'four', 'five', 'six', 'seven', 'eight', 'nine')
AGENTS = {
    'claude': ('claude',),
    'codex': ('codex',),
    'antigravity': ('agy', 'antigravity'),
}
STATUS_LEFT = '[#S | #{pane_current_command} @ #{b:pane_current_path}] '
LIST_FORMAT = (
    '#{session_name}\t#{session_windows}\t#{session_attached}'
    '\t#{@easymux_panes} panes'
    '\t#{pane_current_command} @ #{pane_current_path}'
    '\t#{?@easymux_command,#{@easymux_command},#{@easymux_agent}}'
)
VERSION = '1.0.0'


class EasyMuxError(Exception):
    pass


def resolve_agent(agent):
    candidates = AGENTS[agent]
    for candidate in candidates:
        executable = shutil.which(candidate)
        if executable:
            return executable
    label = agent if candidates == (agent,) else f'{agent} ({candidates[0]})'
    raise EasyMuxError(f'{label} is not on PATH. Install and sign in to {agent} first'
                       ' (inside WSL on Windows).')


def parser():
    p = argparse.ArgumentParser(description=__doc__,
                                epilog='New workspaces default to one pane. Use --nona for a 3x3 grid.')
    p.add_argument('--version', action='version', version='easymux ' + VERSION)
    workspace = p.add_mutually_exclusive_group()
    for word in WORDS:
        workspace.add_argument('--' + word, dest='workspace', action='store_const', const=word)
    layout = p.add_mutually_exclusive_group()
    layout.add_argument('--duo', dest='panes', action='store_const', const=2,
                        help='two terminals side by side')
    layout.add_argument('--trio', dest='panes', action='store_const', const=3,
                        help='three terminals side by side')
    layout.add_argument('--nona', dest='panes', action='store_const', const=9,
                        help='nine terminals in a 3x3 grid')
    agent = p.add_mutually_exclusive_group()
    for name in ('claude', 'codex'):
        agent.add_argument('--' + name, dest='agent', action='store_const', const=name,
                           help='start ' + name + ' in every pane of a new workspace')
    agent.add_argument('--antigravity', '--agy', dest='agent', action='store_const',
                       const='antigravity',
                       help='start antigravity (agy) in every pane of a new workspace')
    agent.add_argument('-c', '--command', metavar='COMMAND',
                       help='run a shell command in every pane of a new workspace')
    actions = p.add_mutually_exclusive_group()
    actions.add_argument('--list', action='store_true', help='list EasyMux sessions')
    actions.add_argument('--kill', nargs='?', const='', metavar='WORKSPACE',
                         help='kill a workspace by number, word, or session name; defaults to current/selected/one')
    actions.add_argument('--killall', action='store_true', help='kill all EasyMux sessions')
    p.add_argument('--detach', action='store_true', help='create/resume without attaching')
    return p


def session_name(value):
    value = value.removeprefix('easymux-')
    if value in [str(n) for n in range(1, 10)]:
        value = WORDS[int(value) - 1]
    if value not in WORDS:
        raise EasyMuxError('Workspace must be 1–9, one–nine, or easymux-one–easymux-nine.')
    return 'easymux-' + value


def attachment_environment():
    """Check the client's terminfo without changing the caller's environment."""
    env = os.environ.copy()
    term = env.get('TERM', '')
    if not term or term in ('dumb', 'unknown'):
        raise EasyMuxError('An interactive terminal with a valid TERM is required. '
                           'For SSH commands, request a terminal with ssh -t.')
    infocmp = shutil.which('infocmp')
    if not infocmp:
        return env  # Let tmux validate when the optional inspection tool is absent.

    def available(value):
        return subprocess.run([infocmp, '-1', value], env=env,
                              capture_output=True).returncode == 0

    if available(term):
        return env
    if term == 'xterm-kitty' and available('xterm-256color'):
        env['TERM'] = 'xterm-256color'
        print('easymux: xterm-kitty terminfo is missing; using xterm-256color for this '
              'attachment. For full Kitty support, connect using kitten ssh.', file=sys.stderr)
        return env
    raise EasyMuxError(f'Terminfo for {term!r} is missing on this host. '
                       'Install your client terminal\'s terminfo on the host '
                       '(for Kitty, connect using kitten ssh), then retry.')


class Tmux:
    def __init__(self):
        self.env = os.environ.copy()
        self.executable = shutil.which('tmux')
        if not self.executable:
            raise EasyMuxError('tmux is missing. Run the installer with --install-deps.')
        self.socket = os.environ.get('EASYMUX_SOCKET', 'easymux')
        if not re.fullmatch(r'[a-zA-Z0-9_-]+', self.socket):
            raise EasyMuxError('EASYMUX_SOCKET may contain only letters, numbers, underscores, and hyphens.')
        self.command = [self.executable, '-L', self.socket, '-f', '/dev/null']
        version = self.run('-V').stdout.strip()
        match = re.search(r'tmux (\d+)\.(\d+)', version)
        if not match or tuple(map(int, match.groups())) < (3, 1):
            raise EasyMuxError('EasyMux requires tmux 3.1 or later. Upgrade tmux, then retry.')

    def run(self, *args, check=True):
        result = subprocess.run(self.command + list(args), env=self.env,
                                text=True, capture_output=True)
        if check and result.returncode:
            raise EasyMuxError(result.stderr.strip() or 'tmux command failed.')
        return result

    def sessions(self):
        result = self.run('list-sessions', '-F', '#{session_name}', check=False)
        if result.returncode:
            message = result.stderr.lower()
            if (message.startswith('no server running') or
                    ('error connecting to ' in message and 'no such file or directory' in message)):
                return []
            raise EasyMuxError(result.stderr.strip() or 'Unable to list tmux sessions.')
        return result.stdout.splitlines()

    def inside(self):
        """Whether this process runs in a pane of this server, not just with its TMUX inherited."""
        tmux, pane = os.environ.get('TMUX'), os.environ.get('TMUX_PANE')
        if not tmux or not pane:
            return False
        result = self.run('display-message', '-p', '-t', pane, '#{socket_path}\t#{pane_tty}', check=False)
        if result.returncode:
            return False
        socket, _, tty = result.stdout.rstrip('\n').partition('\t')
        if socket != tmux.rsplit(',', 2)[0]:
            return False
        # Editors such as Zed hand the environment of the shell that launched them to their
        # own terminals, so TMUX can name a live pane that is not this terminal.
        terminals = {os.ttyname(fd) for fd in (0, 1, 2) if os.isatty(fd)}
        return not terminals or tty in terminals

    def foreign_server(self):
        """Whether TMUX names a running tmux server other than this one."""
        value = os.environ.get('TMUX')
        if not value:
            return False
        path = value.rsplit(',', 2)[0]
        ours = self.run('display-message', '-p', '#{socket_path}', check=False)
        if ours.returncode == 0 and ours.stdout.strip() == path:
            return False
        return subprocess.run([self.executable, '-S', path, 'list-sessions'], env=self.env,
                              capture_output=True).returncode == 0

    def current(self):
        if not self.inside() or not os.environ.get('TMUX_PANE'):
            return None
        return self.run('display-message', '-p', '-t', os.environ['TMUX_PANE'],
                        '#{session_name}').stdout.strip()

    @contextlib.contextmanager
    def locked(self):
        import fcntl
        state = Path(os.environ.get('XDG_STATE_HOME', str(Path.home() / '.local/state'))) / 'easymux'
        state.mkdir(parents=True, exist_ok=True, mode=0o700)
        with (state / (self.socket + '.lock')).open('a') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            yield

    def create(self, name, count, agent, custom_command=None):
        executable = resolve_agent(agent) if agent else None
        shell = os.environ.get('SHELL', '/bin/sh')
        if not os.path.isfile(shell) or not os.access(shell, os.X_OK):
            shell = '/bin/sh'
        # Invoke via sh so startup commands also work with fish as the user's shell.
        # Enable job control (-m) when launching a startup program so tmux's
        # #{pane_current_command} tracks the program rather than the wrapper shell.
        command = 'exec ' + shlex.quote(shell) + ' -l'
        if executable:
            command = shlex.quote(executable) + '; ' + command
            launch = 'exec /bin/sh -m -c ' + shlex.quote(command)
        elif custom_command is not None:
            # A separate shell keeps exit, exec, and comments in the custom command
            # from bypassing the login shell that follows it.
            command = '/bin/sh -m -c ' + shlex.quote(custom_command) + '; ' + command
            launch = 'exec /bin/sh -m -c ' + shlex.quote(command)
        else:
            launch = 'exec /bin/sh -c ' + shlex.quote(command)
        size = shutil.get_terminal_size((180, 54))
        cwd = os.getcwd()
        env = ['-e', 'PATH=' + os.environ.get('PATH', os.defpath), '-e', 'SHELL=' + shell]
        # Generous initial dimensions allow creation even from a small terminal.
        first = self.run('new-session', '-d', '-P', '-F', '#{pane_id}', '-s', name,
                         '-n', 'workspace', '-x', str(max(size.columns, 90)),
                         '-y', str(max(size.lines - 1, 30)), '-c', cwd, *env,
                         'exec sleep 86400').stdout.strip()
        try:
            self.run('set-option', '-t', name, 'mouse', 'on')
            self.run('set-option', '-t', name, 'default-shell', shell)
            self.run('set-option', '-t', name, '@easymux_panes', str(count))
            self.run('set-option', '-t', name, '@easymux_agent',
                     agent or ('custom' if custom_command is not None else 'shell'))
            if custom_command is not None:
                self.run('set-option', '-t', name, '@easymux_command', custom_command)
            self.run('set-option', '-t', name, 'status-left', STATUS_LEFT)
            self.run('set-option', '-t', name, 'status-left-length', '60')
            self.run('set-option', '-t', name, 'status-interval', '2')
            self.run('set-option', '-t', name, 'status-right', 'Mouse: select/resize | C-b d: detach')
            self.run('set-option', '-t', name, 'status-right-length', '50')
            self.run('set-window-option', '-t', name, 'pane-active-border-style', 'fg=cyan')
            self.run('set-window-option', '-t', name, 'automatic-rename', 'off')

            def split(pane, direction, percent):
                return self.run('split-window', '-d', '-P', '-F', '#{pane_id}',
                                '-t', pane, direction, '-p', str(percent), '-c', cwd,
                                *env, 'exec sleep 86400').stdout.strip()

            if count == 1:
                panes = [first]
            elif count == 2:
                panes = [first, split(first, '-h', 50)]
            else:
                second = split(first, '-h', 66)
                columns = [first, second, split(second, '-h', 50)]
                panes = list(columns)
                if count == 9:
                    # Split each column into thirds: exactly 3x3 at every aspect ratio.
                    for column in columns:
                        middle = split(column, '-v', 66)
                        panes.extend([middle, split(middle, '-v', 50)])
            for pane in panes:
                self.run('respawn-pane', '-k', '-t', pane, '-c', cwd, *env, launch)
            self.run('select-pane', '-t', first)
        except BaseException:
            self.run('kill-session', '-t', '=' + name, check=False)
            raise

    def attach(self, name, env=None):
        if self.inside():
            self.run('switch-client', '-t', '=' + name)
        else:
            os.execve(self.executable, self.command + ['attach-session', '-t', '=' + name],
                      env if env is not None else os.environ.copy())


def main(argv=None):
    p = parser()
    args = p.parse_args(argv)
    if args.command is not None and not args.command.strip():
        p.error('-c/--command requires a non-empty command')
    management = args.list or args.kill is not None or args.killall
    if management and (args.agent or args.command is not None or args.panes or args.detach):
        p.error('session management cannot be combined with layout, agent, command, or --detach flags')
    if (args.list or args.killall) and args.workspace:
        p.error('--list and --killall apply to every workspace; omit the workspace flag')
    if args.kill and args.workspace:
        p.error('use either --kill WORKSPACE or --WORKSPACE --kill')
    try:
        if os.name == 'nt':
            raise EasyMuxError('Run install.ps1 to install the Windows launcher using WSL.')
        tmux = Tmux()
        attach_env = None
        name = session_name(args.workspace or 'one')
        with tmux.locked():
            sessions = tmux.sessions()
            if args.list:
                if not sessions:
                    print('No EasyMux sessions.')
                else:
                    print('SESSION\tWINDOWS\tCLIENTS\tLAYOUT\tTAG\tCOMMAND')
                    print(tmux.run('list-sessions', '-F', LIST_FORMAT).stdout, end='')
                return 0
            if args.killall:
                if sessions:
                    tmux.run('kill-server')
                print('Killed all EasyMux sessions.' if sessions else 'No EasyMux sessions.')
                return 0
            if args.kill is not None:
                name = (session_name(args.kill) if args.kill else
                        name if args.workspace else tmux.current() or name)
                if name not in sessions:
                    raise EasyMuxError(f'No session named {name}. Use --list to see sessions.')
                tmux.run('kill-session', '-t', '=' + name)
                print('Killed ' + name + '.')
                return 0
            if not args.detach:
                if not sys.stdin.isatty() or not sys.stdout.isatty():
                    raise EasyMuxError('Open easymux in an interactive terminal, or use --detach.')
                if not tmux.inside():
                    if tmux.foreign_server():
                        raise EasyMuxError('Detach from your other tmux server first (Ctrl-b d), '
                                           'then run easymux.')
                    # Any TMUX left here is stale or inherited, and would make tmux refuse to attach.
                    attach_env = attachment_environment()
                    attach_env.pop('TMUX', None)
                    attach_env.pop('TMUX_PANE', None)
                    tmux.env = attach_env
            if name in sessions:
                for requested, key in [(args.panes, '@easymux_panes'), (args.agent, '@easymux_agent'),
                                       (args.command, '@easymux_command')]:
                    if requested is not None:
                        existing = tmux.run('show-options', '-qv', '-t', name, key).stdout.removesuffix('\n')
                        if str(requested) != existing:
                            raise EasyMuxError(f'{name} already exists with different settings. '
                                               'Choose another workspace, or kill it before recreating it.')
            else:
                tmux.create(name, args.panes or 1, args.agent, args.command)
        if args.detach:
            print(name)
        else:
            tmux.attach(name, attach_env)
        return 0
    except (EasyMuxError, OSError) as error:
        print('easymux: ' + str(error), file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130


if __name__ == '__main__':
    sys.exit(main())
