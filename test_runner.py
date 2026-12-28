import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from profile_compare import arguments, check_active_vt, main, targets, verify_scheduling, vortex_launcher
from process_cpu import SessionCPU


class RunnerTest(unittest.TestCase):
    @patch('profile_compare.cleanup')
    @patch('profile_compare.ctypes.CDLL')
    @patch('profile_compare.os.geteuid', return_value=1000)
    @patch('profile_compare.os.sched_getscheduler', return_value=os.SCHED_OTHER)
    @patch('builtins.print')
    def test_runner_automatically_publishes_matching_comparisons(self, output, scheduler, uid, libc, cleanup):
        libc.return_value.prctl.return_value = 0

        def acquire(args, kind, repeat, root, reference):
            folder = root / f'{repeat:02d}-{kind}'
            folder.mkdir()
            run = dict(compositor=kind, repeat=repeat, directory=folder.name, outputs=[],
                       begin_ns=repeat * 10 + (kind != 'vortex'), wall_seconds=args.seconds,
                       cpu_seconds=.1, gpu_total_ns=None, gpu_error='no counters', machine_start={},
                       machine_end={}, background_percent=8, background_peak_percent=9)
            (folder / 'run.json').write_text(json.dumps(run))
            return folder, run

        with tempfile.TemporaryDirectory() as tmp, patch('profile_compare.acquire', side_effect=acquire), \
                patch.dict(os.environ, {'XDG_RUNTIME_DIR': tmp, 'DISPLAY': ':0', 'PATH': os.defpath}, clear=True):
            build = Path(tmp)
            for name in ('vortex', 'vortex-server', 'src/backends/x11/libx11-backend.so', 'probe'):
                path = build / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.touch()
            command = ['--build-dir', tmp, '--output-info', str(build / 'probe'),
                       '--vortex-scheduler', 'SCHED_OTHER', '--compositor', '/bin/true', '--repeats', '1']
            results = build / 'results'
            stable = results / 'benchmark.md'

            def invoke(stamp, *extra, name=None):
                if name:
                    extra += ('--name', name)
                with patch('profile_compare.time.strftime', return_value=stamp):
                    main(command + list(extra))
                return results / f"{name or 'compare'}-{stamp}"

            first = invoke('20261228-100000')
            self.assertEqual(stable.read_text().count('/run.json)'), 2)
            failed = invoke('20261228-100100')
            (failed / 'FAILED.txt').touch()
            damaged = invoke('20261228-100200')
            (damaged / '01-vortex/run.json').write_text('{')
            invoke('20261228-100300', '--seconds', '20')
            self.assertEqual(stable.read_text().count('/run.json)'), 2)
            latest = invoke('20261228-100400')
            combined = stable.read_text()
            self.assertIn('4 measurements from 2 comparisons', combined)
            self.assertIn('2 passes, 0 clean, 2 flagged', combined)
            self.assertEqual(combined.count('/run.json)'), 4)
            for folder in (first, latest):
                self.assertIn(f'{folder.name}/01-vortex/run.json', combined)
                self.assertEqual((folder / 'benchmark.md').read_text().count('/run.json)'), 2)
            main(command + ['--output', str(build / 'custom')])
            self.assertTrue((build / 'custom/benchmark.md').is_file())
            self.assertEqual(stable.read_text(), combined)
            invoke('20261229-100000')
            self.assertEqual(stable.read_text().count('/run.json)'), 2)

            module = build / 'custom backend.so'
            module.write_bytes(b'custom module')
            custom = invoke('20261229-100100', '--vortex-arg=-b', '--vortex-arg=x11',
                            '--vortex-arg=-bp', f'--vortex-arg={module}')
            config = json.loads((custom / 'configuration.json').read_text())
            self.assertEqual(config['commands']['vortex'], [str(build / 'vortex'), '-b', 'x11', '-bp', str(module)])
            self.assertNotEqual(config['binary_sha256']['vortex-backend'],
                                json.loads((first / 'configuration.json').read_text())['binary_sha256']['vortex-backend'])
            self.assertEqual(stable.read_text().count('/run.json)'), 2)

            named = invoke('20261229-100200', name='opengl-renderer')
            self.assertTrue((results / 'opengl-renderer-20261229-100200/benchmark.md').is_file())
            self.assertEqual(stable.read_text().count('/run.json)'), 2)
            invoke('20261229-100300', name='opengl-renderer')
            self.assertEqual(stable.read_text().count('/run.json)'), 4)
            self.assertIn(f'{named.name}/benchmark.md', stable.read_text())

    def test_inactive_vt_cannot_supply_a_drm_measurement(self):
        with patch.object(Path, 'read_text', return_value='tty3\n'):
            check_active_vt('tty3')
            with self.assertRaises(RuntimeError):
                check_active_vt('tty2')
        with patch.object(Path, 'read_text', side_effect=FileNotFoundError):
            check_active_vt('tty3')

    def test_child_cpu_clock_matches_own_measurement_and_excludes_parent(self):
        program = (
            '\n'
            'import sys, time\n'
            'print("ready", flush=True)\n'
            'input()\n'
            'start = time.process_time_ns()\n'
            'while time.process_time_ns() - start < 50_000_000:\n'
            '    pass\n'
            'print(time.process_time_ns() - start, flush=True)\n'
            'sys.stdin.readline()\n'
        )
        with subprocess.Popen([sys.executable, '-c', program], stdin=subprocess.PIPE,
                              stdout=subprocess.PIPE, text=True) as child:
            try:
                self.assertEqual(child.stdout.readline().strip(), 'ready')
                clock = SessionCPU(child.pid, child.pid)
                self.assertEqual(set(clock.clocks), {child.pid})
                first, begin, _ = clock.sample()
                ticks = clock.ticks()
                child.stdin.write('\n')
                child.stdin.flush()
                reported = int(child.stdout.readline())
                last, end, _ = clock.sample()
                clock.verify()
                elapsed = last[child.pid] - first[child.pid]
                self.assertGreater(end, begin)
                self.assertAlmostEqual(elapsed, reported, delta=2_000_000)
                tick_ns = 1e9 / os.sysconf('SC_CLK_TCK')
                used = clock.ticks()[child.pid] - ticks[child.pid]
                self.assertAlmostEqual(elapsed, used * tick_ns, delta=2 * tick_ns)
            finally:
                child.stdin.close()

    def test_external_arguments_and_workload_are_separate(self):
        args = arguments([
            '--build-dir', '.', '--output-info', 'probe',
            '--vortex-arg=-r', '--vortex-arg=opengl',
            '--compositor', '/bin/true', '--compositor-arg=--config',
            '--compositor-arg=path with spaces',
            '--compositor', '/bin/true', '--compositor-arg=-c', '--compositor-arg=command text',
            '--vortex-arg=--output-scale', '--vortex-arg=1',
            '--', '/bin/true', '--config', 'client argument',
        ])
        commands = targets(Path('vortex'), args.compositor, args.vortex_arg)
        self.assertEqual(commands['vortex'], ['vortex', '-r', 'opengl', '--output-scale', '1'])
        self.assertEqual(commands['true'], ['/bin/true', '--config', 'path with spaces'])
        self.assertEqual(commands['true-2'], ['/bin/true', '-c', 'command text'])
        self.assertEqual(args.workload, ['/bin/true', '--config', 'client argument'])

    def test_long_backend_arguments(self):
        args = arguments(['--build-dir', '.', '--output-info', 'probe', '--compositor', '/bin/true',
                          '--vortex-arg=--backend', '--vortex-arg=wl',
                          '--vortex-arg=--backend-path', '--vortex-arg=./module.so'])
        self.assertEqual(args.backend, 'wl')
        self.assertEqual(args.module, Path.cwd() / 'module.so')
        self.assertEqual(targets(Path('vortex'), args.compositor, args.vortex_arg)['vortex'],
                         ['vortex', '--backend', 'wl', '--backend-path', str(args.module)])

    def test_scheduler_must_be_effective(self):
        state = dict(scheduler='SCHED_RR', priority=os.sched_get_priority_min(os.SCHED_RR),
                     cap_sys_nice=True)
        verify_scheduling(state, 'SCHED_RR')
        for change in (dict(scheduler='SCHED_OTHER'), dict(priority=0), dict(cap_sys_nice=False)):
            with self.assertRaises(RuntimeError):
                verify_scheduling(state | change, 'SCHED_RR')

    def test_normal_scheduler_uses_build_without_capability_grant(self):
        args = arguments(['--build-dir', '.', '--output-info', 'probe',
                          '--vortex-scheduler', 'SCHED_OTHER', '--compositor', '/bin/true'])
        state = dict(scheduler='SCHED_OTHER', priority=0, cap_sys_nice=False)
        verify_scheduling(state, args.vortex_scheduler)
        with self.assertRaises(RuntimeError):
            verify_scheduling(state | dict(scheduler='SCHED_RR', priority=1), args.vortex_scheduler)
        with patch('profile_compare.subprocess.run') as setcap:
            with vortex_launcher(args.build_dir, args.vortex_scheduler) as launcher:
                self.assertEqual(launcher, args.build_dir / 'vortex')
            setcap.assert_not_called()

    def test_temporary_server_uses_current_build_and_is_removed(self):
        with tempfile.TemporaryDirectory() as tmp:
            build = Path(tmp)
            for name in ('vortex', 'vortex-server'):
                (build / name).write_bytes(name.encode())
            with patch('profile_compare.subprocess.run') as setcap:
                with vortex_launcher(build, 'SCHED_RR') as launcher:
                    server = launcher.with_name('vortex-server')
                    self.assertEqual(server.read_bytes(), (build / 'vortex-server').read_bytes())
                    setcap.assert_called_once_with(['sudo', 'setcap', 'cap_sys_nice=ep', str(server)], check=True)
                    self.assertEqual((launcher.parent / 'src').readlink(), build / 'src')
                self.assertFalse(server.exists())
            self.assertTrue((build / 'vortex-server').exists())
