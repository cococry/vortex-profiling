import argparse
import ctypes
import hashlib
import json
import math
import os
from pathlib import Path
import re
import shutil
import signal
import socket
import struct
import subprocess
import sys
import tempfile
import time
from contextlib import contextmanager

from benchmark import Background, benchmark_report, combined_report, noise, pass_order
from host_display import HostDisplay
from process_cpu import SessionCPU, process_tree
from process_gpu import ProcessGPU


def executable_command(value):
    path = shutil.which(value)
    if path is None:
        raise argparse.ArgumentTypeError(f'not an executable command: {value}')
    return [str(Path(path).absolute())]


class CompositorArgument(argparse.Action):
    def __call__(self, parser, args, value, option_string=None):
        if not args.compositor:
            parser.error('--compositor-arg needs a preceding --compositor')
        args.compositor[-1].append(value)


def arguments(argv=None):
    parser = argparse.ArgumentParser(prog='profile-compare.sh',
                                     usage='%(prog)s [options] --compositor BINARY [-- COMMAND [ARG ...]]')
    parser.add_argument('--build-dir', type=Path, required=True, help=argparse.SUPPRESS)
    parser.add_argument('--output-info', type=Path, required=True, help=argparse.SUPPRESS)
    parser.add_argument('--vortex-scheduler', choices=('SCHED_RR', 'SCHED_OTHER'),
                        default='SCHED_RR', help=argparse.SUPPRESS)
    parser.add_argument('--vortex-arg', metavar='ARG', action='append', default=[],
                        help='One Vortex argument (repeatable), e.g. --vortex-arg=-r --vortex-arg=opengl')
    parser.add_argument('--compositor', metavar='BINARY', action='append', type=executable_command,
                        required=True, help='External compositor executable (repeatable)')
    parser.add_argument('--compositor-arg', metavar='ARG', action=CompositorArgument,
                        help='One argument for the preceding binary, e.g. --compositor-arg=--config')
    parser.add_argument('--seconds', type=float, default=10, help='Seconds per measurement (default: 10)')
    parser.add_argument('--warmup', type=float, default=2, help='Seconds before measurement (default: 2)')
    parser.add_argument('--repeats', type=int, default=4, help='Passes per compositor (default: 4)')
    parser.add_argument('--background-limit', type=float, default=5,
                        help='Flag background activity above this percent of one CPU (default: 5)')
    destination = parser.add_mutually_exclusive_group()
    destination.add_argument('--name', default='compare', help='Results folder prefix before YYYYMMDD-HHMMSS (default: compare)')
    destination.add_argument('--output', type=Path, help='New results directory')
    parser.add_argument('workload', nargs=argparse.REMAINDER, help='Optional workload command after --')
    args = parser.parse_args(argv)
    if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._-]*', args.name):
        parser.error('--name must start with a letter or digit and use only letters, digits, dots, underscores or hyphens')
    args.backend = args.module = None
    for i, arg in enumerate(args.vortex_arg):
        if arg == '--ready-fd':
            parser.error('--ready-fd is managed by profile-compare.sh')
        if arg in ('-b', '--backend', '-bp', '--backend-path'):
            if i + 1 == len(args.vortex_arg) or args.vortex_arg[i + 1].startswith('-'):
                parser.error(f'{arg} needs a value in the next --vortex-arg')
            value = args.vortex_arg[i + 1]
            if arg in ('-b', '--backend'):
                if value not in ('drm', 'wl', 'x11'):
                    parser.error(f'unknown Vortex backend: {value}')
                args.backend = value
            else:
                if not value:
                    parser.error(f'{arg} needs a module path')
                args.module = Path(value).absolute()
                args.vortex_arg[i + 1] = str(args.module)
    if not math.isfinite(args.seconds) or args.seconds < 1 or args.repeats < 1:
        parser.error('seconds and repeats must be at least 1')
    if not math.isfinite(args.warmup) or args.warmup < 0:
        parser.error('warmup must be nonnegative')
    if not 0 < args.background_limit <= 100:
        parser.error('background-limit must be greater than 0 and at most 100')
    if args.workload[:1] == ['--']:
        args.workload.pop(0)
    if args.workload:
        binary = shutil.which(args.workload[0])
        if not binary:
            parser.error(f'workload is not executable: {args.workload[0]}')
        args.workload[0] = str(Path(binary).absolute())
    args.build_dir = args.build_dir.resolve()
    return args


def targets(launcher, external, vortex_args=()):
    commands = {'vortex': [str(launcher), *vortex_args]}
    for command in external:
        name = Path(command[0]).name
        label = name
        number = 1
        while label in commands:
            number += 1
            label = f'{name}-{number}'
        commands[label] = command
    return commands


def backend_hint(env):
    if 'WAYLAND_DISPLAY' in env:
        return 'wl'
    if 'WAYLAND_SOCKET' in env:
        raise RuntimeError('WAYLAND_SOCKET-only sessions have different auto-selection rules; set WAYLAND_DISPLAY')
    return 'x11' if 'DISPLAY' in env else 'drm'


def check_active_vt(tty):
    try:
        active = Path('/sys/class/tty/tty0/active').read_text().strip()
    except (FileNotFoundError, PermissionError):
        return
    if active != tty:
        raise RuntimeError(f'DRM requires {tty} to remain active, found {active}')


def backend_module(executable, backend):
    folder, name = {'x11': ('x11', 'x11'), 'wl': ('wayland', 'wl'), 'drm': ('drm', 'drm')}[backend]
    return executable.parent / 'src/backends' / folder / f'lib{name}-backend.so'


def sha256(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def comparison_inputs(workload):
    root = Path(__file__).parent
    files = [root / name for name in ('profile_compare.py', 'benchmark.py', 'process_cpu.py',
                                      'process_gpu.py', 'host_display.py')]
    files.extend(path for path in (root / 'configs').iterdir() if path.is_file())
    if workload:
        files.append(Path(workload[0]))
    return {str(path): sha256(path) for path in files}


@contextmanager
def vortex_launcher(build, scheduler):
    if scheduler == 'SCHED_OTHER' or 'security.capability' in os.listxattr(build / 'vortex-server'):
        yield build / 'vortex'
        return
    with tempfile.TemporaryDirectory(dir=build) as tmp:
        directory = Path(tmp)
        launcher = directory / 'vortex'
        server = directory / 'vortex-server'
        shutil.copyfile(build / 'vortex', launcher)
        shutil.copyfile(build / 'vortex-server', server)
        launcher.chmod(0o700)
        server.chmod(0o700)
        for name in ('src', 'subprojects'):
            (directory / name).symlink_to(build / name)
        subprocess.run(['sudo', 'setcap', 'cap_sys_nice=ep', str(server)], check=True)
        yield launcher


def scheduling(pid):
    policy = os.sched_getscheduler(pid)
    priority = os.sched_getparam(pid).sched_priority
    status = Path(f'/proc/{pid}/status').read_text()
    effective = int(re.search(r'^CapEff:\s+([0-9a-f]+)', status, re.M)[1], 16)
    policy_id = policy & ~os.SCHED_RESET_ON_FORK
    names = {os.SCHED_OTHER: 'SCHED_OTHER', os.SCHED_FIFO: 'SCHED_FIFO', os.SCHED_RR: 'SCHED_RR',
             os.SCHED_IDLE: 'SCHED_IDLE', os.SCHED_BATCH: 'SCHED_BATCH'}
    return dict(scheduler=names.get(policy_id, str(policy_id)), priority=priority,
                nice=os.getpriority(os.PRIO_PROCESS, pid), affinity=sorted(os.sched_getaffinity(pid)),
                reset_on_fork=bool(policy & os.SCHED_RESET_ON_FORK),
                cap_sys_nice=bool(effective & (1 << 23)))


def verify_scheduling(state, scheduler):
    if scheduler == 'SCHED_OTHER':
        if state['scheduler'] != 'SCHED_OTHER' or state['priority'] != 0:
            raise RuntimeError('Vortex needs SCHED_OTHER and priority 0')
        return
    if (state['scheduler'] != 'SCHED_RR' or
            state['priority'] != os.sched_get_priority_min(os.SCHED_RR) or
            not state['cap_sys_nice']):
        raise RuntimeError('Vortex needs effective CAP_SYS_NICE and minimum SCHED_RR priority')


def cleanup(processes):

    for sig, timeout in [(signal.SIGTERM, 2), (signal.SIGKILL, 1)]:
        for process in reversed(processes):
            try:
                os.killpg(process.pid, sig)
            except ProcessLookupError:
                pass
        for pid in process_tree(os.getpid()).keys() - {os.getpid()}:
            try:
                os.kill(pid, sig)
            except ProcessLookupError:
                pass
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            for process in processes:
                process.poll()
            try:
                while os.waitpid(-1, os.WNOHANG)[0]:
                    pass
            except ChildProcessError:
                return
            time.sleep(.02)


def start(command, log, env, processes, files):
    stream = log.open('w')
    files.append(stream)
    process = subprocess.Popen(command, stdout=stream, stderr=subprocess.STDOUT,
                               env=env, start_new_session=True)
    processes.append(process)
    return process


def wait_until(predicate, compositor, description, timeout=20):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if compositor.poll() is not None:
            raise RuntimeError(f'compositor exited while waiting for {description}')
        result = predicate()
        if result:
            return result
        time.sleep(.05)
    raise RuntimeError(f'timed out waiting for {description}')


def sockets(runtime):
    return {p.name: p.stat().st_ino for p in runtime.iterdir() if p.is_socket()
            and (p.name.startswith('wayland-') or (runtime / (p.name + '.lock')).is_file())}


def output_signature(outputs):
    return sorted((o['width'], o['height'], o['scale'], o.get('transform', 0)) for o in outputs)


def output_key(output):
    return (output['width'], output['height'], output['scale'], output.get('transform', 0),
            output.get('refresh_mhz', 0))


def compare_outputs(reference, actual):
    if output_signature(reference) != output_signature(actual):
        raise RuntimeError('output dimensions/scale/transform differ between runs; use identical host window layouts')
    for before, after in zip(sorted(reference, key=output_key), sorted(actual, key=output_key)):
        a, b = before.get('refresh_mhz', 0), after.get('refresh_mhz', 0)
        if a and b and abs(a - b) > 100:
            raise RuntimeError('output refresh rates differ between runs')


def check_output_events(path, outputs):
    seen = {}
    for line in path.read_text().splitlines():
        event = json.loads(line)
        if event.get('removed'):
            raise RuntimeError('output disconnected during measurement')
        if 'id' not in event:
            raise RuntimeError('outdated output observer, rebuild with Meson')
        previous = seen.setdefault(event['id'], event)
        if previous != event:
            raise RuntimeError('output mode changed during measurement')
    compare_outputs(outputs, list(seen.values()))


def workload_environment(parent, display, workdir):
    env = parent.copy()
    env['WAYLAND_DISPLAY'] = display
    for key in ['DISPLAY', 'WAYLAND_SOCKET']:
        env.pop(key, None)
    for key, value in {'MOZ_ENABLE_WAYLAND': '1', 'GDK_BACKEND': 'wayland',
                       'QT_QPA_PLATFORM': 'wayland', 'SDL_VIDEODRIVER': 'wayland'}.items():
        env.setdefault(key, value)
    env['PROFILE_COMPARE_WORKDIR'] = str(workdir)
    env['XDG_CACHE_HOME'] = str(workdir / 'cache')
    return env


def workload_statistics(path, begin, end):
    events = dict(commit=0, callback=0, presented=0, discarded=0)
    timestamps = []
    for line in path.read_text().splitlines():
        try:
            received, event, stamp = line.split()
            received, stamp = int(received), int(stamp)
        except ValueError as error:
            raise RuntimeError(f'invalid workload feedback: {line!r}') from error
        if begin <= received < end:
            if event not in events:
                raise RuntimeError(f'unexpected workload event: {event}')
            events[event] += 1
            if event == 'presented':
                timestamps.append(stamp)
    if not events['callback'] or not events['commit']:
        raise RuntimeError('the benchmark client made no frame progress during measurement')
    if not timestamps and not events['discarded']:
        events.update(presented=None, discarded=None)
    elif any(a > b for a, b in zip(timestamps, timestamps[1:])):
        raise RuntimeError('presentation timestamps regressed')
    elif len(timestamps) > 1 and timestamps[-1] > timestamps[0]:
        events['presentation_interval_ms'] = (timestamps[-1] - timestamps[0]) / (len(timestamps) - 1) / 1e6
    return events


def acquire(args, kind, repeat, output, reference):
    directory = output / f'{repeat:02d}-{kind}'
    directory.mkdir()
    workdir = directory / 'work'
    (workdir / 'cache').mkdir(parents=True)
    env = os.environ.copy()
    env.setdefault('XCURSOR_THEME', 'Adwaita')
    backend = args.backend
    if backend != 'wl':
        env.pop('WAYLAND_DISPLAY', None)
        env.pop('WAYLAND_SOCKET', None)
    if backend == 'drm':
        env.pop('DISPLAY', None)
    tty = Path(os.ttyname(0)).name if backend == 'drm' else None
    command = args.commands[kind]
    executable = Path(command[0])
    expected = args.hashes[kind]
    if sha256(executable) != expected:
        raise RuntimeError('compositor binary changed during comparison')
    runtime = Path(env['XDG_RUNTIME_DIR'])
    previous = sockets(runtime)
    processes, files = [], []
    host = None
    last_output_probe = 'not queried yet'
    try:
        if tty:
            check_active_vt(tty)
        if backend == 'x11':
            host = HostDisplay()
        compositor_env = env
        if kind == 'vortex' and backend == 'drm':
            compositor_env = env | {'VT_DRM_PREFERRED_MODE': '1'}
        compositor = start(command, directory / 'compositor.log', compositor_env, processes, files)
        def new_socket():
            for name, inode in sockets(runtime).items():
                if previous.get(name) == inode:
                    continue
                try:
                    with socket.socket(socket.AF_UNIX) as probe:
                        probe.connect(str(runtime / name))
                        peer = probe.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize('3i'))
                except (ConnectionRefusedError, FileNotFoundError):
                    continue
                pid = struct.unpack('3i', peer)[0]
                if pid == compositor.pid or pid in process_tree(compositor.pid):
                    return name, pid
            return None
        display, server = wait_until(new_socket, compositor, 'Wayland socket owned by the compositor tree')
        client_env = workload_environment(env, display, workdir)
        def query_outputs():
            nonlocal last_output_probe
            try:
                probe = subprocess.run([str(args.output_info)], env=client_env,
                                       text=True, capture_output=True, timeout=3)
                last_output_probe = f'exit={probe.returncode}, stdout={probe.stdout.strip()!r}, stderr={probe.stderr.strip()!r}'
                if probe.returncode:
                    return None
                data = json.loads(probe.stdout)
            except (subprocess.SubprocessError, ValueError) as error:
                last_output_probe = str(error)
                return None
            if not data:
                return None
            if backend == 'x11' and reference is not None and output_signature(reference) != output_signature(data):
                return None
            return data
        outputs = wait_until(query_outputs, compositor, 'settled output configuration')
        time.sleep(.3)
        outputs = query_outputs() or outputs
        if reference is not None:
            compare_outputs(reference, outputs)
        monitor = start([str(args.output_info), '--watch'], directory / 'output-events.log',
                        client_env, processes, files)
        time.sleep(.1)
        if kind == 'vortex':
            server_path = executable.with_name('vortex-server')
            argv = Path(f'/proc/{server}/cmdline').read_bytes().rstrip(b'\0').split(b'\0')
            if list(map(os.fsdecode, argv)) != [str(server_path), '--ready-fd', '3', *command[1:]]:
                raise RuntimeError('unexpected Vortex server command')
            if sha256(server_path) != args.hashes['vortex-server']:
                raise RuntimeError('Vortex server changed during comparison')
            if sha256(args.module) != args.hashes['vortex-backend']:
                raise RuntimeError('Vortex backend changed during comparison')

        feedback = directory / 'feedback.log'
        workload = None
        if args.workload:
            client_env['PROFILE_COMPARE_FEEDBACK'] = str(feedback)
            workload = start(args.workload, directory / 'workload.log', client_env, processes, files)

        def check_processes():
            if tty:
                check_active_vt(tty)
            if compositor.poll() is not None or monitor.poll() is not None:
                raise RuntimeError('compositor or output observer exited')
            if workload and workload.poll() is not None:
                raise RuntimeError(f'workload exited with status {workload.returncode}, inspect workload.log')

        time.sleep(args.warmup)
        check_processes()
        clock = SessionCPU(compositor.pid, server)
        client_clock = SessionCPU(workload.pid, workload.pid, 'workload') if workload else None
        state = scheduling(server)
        if kind == 'vortex':
            verify_scheduling(state, args.vortex_scheduler)
        print(f"  {kind}: scheduler {state['scheduler']} priority {state['priority']}, "
              f"CAP_SYS_NICE={state['cap_sys_nice']}", flush=True)
        clients = {}
        if client_clock:
            for pid in client_clock.clocks:
                try:
                    clients[pid] = Path(f'/proc/{pid}/exe').readlink().name
                except PermissionError:
                    clients[pid] = Path(f'/proc/{pid}/comm').read_text(errors='replace').rstrip()
        background = Background(clock, client_clock, monitor.pid)
        ticks_start = clock.ticks()
        client_start = client_clock.per_process() if client_clock else {}
        gpu = ProcessGPU(clock.clocks)
        cpu_start, begin, start_span = clock.sample()
        deadline = begin + int(args.seconds * 1e9)
        while time.monotonic_ns() < deadline:
            check_processes()
            if background.poll() and deadline - time.monotonic_ns() > 50_000_000:
                gpu.poll()
                if scheduling(server) != state:
                    raise RuntimeError('server scheduling changed during measurement')
                clock.verify()
                if client_clock:
                    client_clock.verify()
            time.sleep(min(.05, max(0, (deadline - time.monotonic_ns()) / 1e9)))
        cpu_end, end, end_span = clock.sample()
        gpu_result = gpu.elapsed((begin, end))
        client_end = client_clock.per_process() if client_clock else {}
        ticks_end = clock.ticks()
        activity = background.finish()
        cpu_ns = {pid: cpu_end[pid] - start for pid, start in cpu_start.items()}
        client_ns = {pid: client_end[pid] - start for pid, start in client_start.items()}
        activity['workload_cpu_seconds'] = sum(client_ns.values()) / 1e9
        if any(value < 0 for value in (*cpu_ns.values(), *client_ns.values())):
            raise RuntimeError('process CPU clock regressed')
        if scheduling(server) != state:
            raise RuntimeError('server scheduling changed during measurement')
        check_processes()
        clock.verify()
        if client_clock:
            client_clock.verify()
        if host:
            host.check()
        if sha256(executable) != expected:
            raise RuntimeError('compositor binary changed during measurement')
        check_output_events(directory / 'output-events.log', outputs)
        metadata = dict(compositor=kind, repeat=repeat, backend=backend,
                        command=command, workload=args.workload, binary_sha256=expected,
                        outputs=outputs, begin_ns=begin, end_ns=end,
                        target_seconds=args.seconds, warmup_seconds=args.warmup,
                        cpu_snapshot_ns=[start_span, end_span],
                        process_cpu_ticks={pid: ticks_end[pid] - ticks_start[pid] for pid in ticks_start},
                        ticks_per_second=os.sysconf('SC_CLK_TCK'),
                        workload_processes=clients, workload_process_cpu_ns=client_ns,
                        wall_seconds=(end - begin) / 1e9, cpu_seconds=sum(cpu_ns.values()) / 1e9,
                        server_cpu_seconds=cpu_ns[server] / 1e9, process_cpu_ns=cpu_ns,
                        wayland_display=display, server_pid=server,
                        directory=directory.name, **state, **activity, **gpu_result)
        metadata['cpu_percent'] = 100 * metadata['cpu_seconds'] / metadata['wall_seconds']
        if feedback.is_file():
            metadata['feedback'] = workload_statistics(feedback, begin, end)
        if kind == 'vortex':
            metadata['backend_library'] = str(args.module)
            metadata['backend_library_sha256'] = sha256(args.module)
        (directory / 'run.json').write_text(json.dumps(metadata, indent=2) + '\n')
        print(f"  CPU {metadata['cpu_percent']:.2f}% of one core", flush=True)
        return directory, metadata
    except (RuntimeError, OSError, subprocess.SubprocessError) as error:
        path = directory / 'compositor.log'
        tail = '\n'.join(path.read_text(errors='replace').splitlines()[-40:]) if path.exists() else '(no compositor log)'
        details = (f'{kind}, backend={backend}: {error}\n'
                   f'Last output probe: {last_output_probe}\n'
                   f'Compositor log: {path}\n{tail}')
        (directory / 'startup-or-run-error.txt').write_text(details + '\n')
        raise RuntimeError(details) from error
    finally:
        cleanup(processes)
        for stream in files:
            stream.close()
        if host:
            host.close()


def main(argv=None):
    args = arguments(argv)
    if not os.environ.get('XDG_RUNTIME_DIR'):
        raise RuntimeError('XDG_RUNTIME_DIR is required')
    if os.geteuid() == 0 or os.sched_getscheduler(0) != os.SCHED_OTHER:
        raise RuntimeError('run as a regular user under the normal scheduler')
    backend = args.backend = args.backend or backend_hint(os.environ)
    if backend == 'wl' and not os.environ.get('WAYLAND_DISPLAY'):
        raise RuntimeError('the wl backend requires WAYLAND_DISPLAY')
    if backend == 'x11' and not os.environ.get('DISPLAY'):
        raise RuntimeError('the x11 backend requires DISPLAY')
    if args.module and args.vortex_scheduler == 'SCHED_RR':
        raise RuntimeError('Vortex drops real-time privileges for custom backends. Use a -Drealtime=false build.')
    if backend == 'drm':
        if not os.isatty(0) or not re.fullmatch(r'/dev/tty\d+', os.ttyname(0)):
            raise RuntimeError('DRM requires an active physical VT')
        check_active_vt(Path(os.ttyname(0)).name)
    if ctypes.CDLL(None).prctl(36, 1, 0, 0, 0) != 0:
        raise RuntimeError('cannot enable child subreaping for workload cleanup')
    if args.vortex_scheduler == 'SCHED_OTHER' and ctypes.CDLL(None).prctl(38, 1, 0, 0, 0) != 0:
        raise RuntimeError('cannot disable privilege gains for SCHED_OTHER comparison')

    launcher = args.build_dir / 'vortex'
    server = args.build_dir / 'vortex-server'
    args.module = args.module or backend_module(launcher, backend)
    for artifact in (launcher, server, args.module, args.output_info):
        if not artifact.is_file():
            raise RuntimeError(f'missing {artifact}, compile the Meson build first')
    folder = f"{args.name}-{time.strftime('%Y%m%d-%H%M%S')}"
    output = (args.output or args.build_dir / 'results' / folder).resolve()
    output.mkdir(parents=True, exist_ok=False)
    print(f'Backend: {backend}  Results: {output}', flush=True)
    try:
        with vortex_launcher(args.build_dir, args.vortex_scheduler) as launcher:
            args.commands = targets(launcher, args.compositor, args.vortex_arg)
            args.hashes = {kind: sha256(Path(cmd[0])) for kind, cmd in args.commands.items()}
            args.hashes['vortex-server'] = sha256(server)
            args.hashes['vortex-backend'] = sha256(args.module)
            config = dict(build_dir=str(args.build_dir), backend=backend, seconds=args.seconds,
                          vortex_scheduler=args.vortex_scheduler,
                          repeats=args.repeats, warmup=args.warmup, background_limit=args.background_limit,
                          commands=args.commands, workload=args.workload, binary_sha256=args.hashes,
                          input_sha256=comparison_inputs(args.workload), kernel=os.uname().release)
            (output / 'configuration.json').write_text(json.dumps(config, indent=2) + '\n')
            runs, reference = [], None
            for repeat in range(1, args.repeats + 1):
                block = []
                for kind in pass_order(list(args.commands), repeat):
                    print(f'Run {repeat}/{args.repeats}: {kind}', flush=True)
                    directory, result = acquire(args, kind, repeat, output, reference)
                    if reference is None:
                        reference = result['outputs']
                    block.append((directory, result))
                runs.extend(block)
                reasons = noise(block, args.background_limit)
                if reasons:
                    message = f'Pass {repeat} flagged: ' + ', '.join(reasons)
                    (output / f'flagged-{repeat:02d}.txt').write_text(message + '\n')
                    print(message, flush=True)
            benchmark_report(runs, output, args.background_limit)
            if args.output is None:
                combined_report(output, runs, config)
    except BaseException as error:
        (output / 'FAILED.txt').write_text(str(error) + '\n')
        raise
    finally:
        cleanup([])


def interrupted(*_):
    raise KeyboardInterrupt()


if __name__ == '__main__':
    signal.signal(signal.SIGTERM, interrupted)
    try:
        main()
    except (RuntimeError, OSError, subprocess.SubprocessError) as error:
        print(f'profile-compare: {error}', file=sys.stderr)
        sys.exit(1)
    except KeyboardInterrupt:
        print('profile-compare: interrupted; child processes stopped', file=sys.stderr)
        sys.exit(130)
