import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from profile_compare import arguments, targets, verify_scheduling, vortex_launcher


class RunnerTest(unittest.TestCase):
    def test_external_arguments_and_workload_are_separate(self):
        args = arguments([
            '--build-dir', '.', '--output-info', 'probe',
            '--compositor', '/bin/true', '--compositor-arg=--config',
            '--compositor-arg=path with spaces',
            '--compositor', '/bin/true', '--compositor-arg=-c', '--compositor-arg=command text',
            '--', '/bin/true', '--config', 'client argument',
        ])
        commands = targets(Path('vortex'), 'drm', args.compositor)
        self.assertEqual(commands['true'], ['/bin/true', '--config', 'path with spaces'])
        self.assertEqual(commands['true-2'], ['/bin/true', '-c', 'command text'])
        self.assertEqual(args.workload, ['/bin/true', '--config', 'client argument'])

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
