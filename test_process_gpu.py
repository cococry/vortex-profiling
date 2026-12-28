import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from profile_compare import check_output_events, compare_outputs, workload_statistics
from process_gpu import ProcessGPU


class GPUTimeTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        mock = patch('process_gpu.Path', return_value=self.root / 'fdinfo')
        mock.start()
        self.addCleanup(mock.stop)
        self.info = self.root / 'fdinfo'
        self.info.mkdir()
        self.header = 'drm-driver: amdgpu\ndrm-client-id: 12\ndrm-pdev: '

    def test_clients_and_engines(self):
        for fd, device in enumerate(['a', 'a', 'b']):
            (self.info / str(fd)).write_text(self.header + device + '\ndrm-engine-gfx: 40 ns\n')

        gpu = ProcessGPU(1)
        for fd, device in enumerate(['a', 'a', 'b']):
            (self.info / str(fd)).write_text(self.header + device + '\ndrm-engine-gfx: 50 ns\n'
                                             'drm-engine-capacity-gfx: 2\ndrm-engine-dma: 5 ns\n')

        result = gpu.elapsed()
        self.assertEqual(result['gpu_total_ns'], 30)
        self.assertEqual(result['gpu_engines_ns']['amdgpu/a/gfx'], 10)

    def test_missing_changed_or_regressing_counters(self):
        gpu = ProcessGPU(1)
        self.assertIsNone(gpu.elapsed()['gpu_total_ns'])
        fd = self.info / '1'
        fd.write_text(self.header + 'a\ndrm-engine-gfx: 20 ns\n')
        self.assertIsNone(gpu.elapsed()['gpu_total_ns'])
        gpu = ProcessGPU(1)
        self.assertEqual(gpu.elapsed()['gpu_total_ns'], 0)
        fd.write_text(self.header + 'a\ndrm-engine-gfx: 10 ns\n')
        self.assertIsNone(gpu.elapsed()['gpu_total_ns'])

    def test_mid_run_client_and_counter_checks(self):
        fd = self.info / '1'
        header = self.header + 'a\ndrm-engine-gfx: '
        fd.write_text(header + '10 ns\n')
        gpu = ProcessGPU(1)
        other = self.info / '2'
        other.write_text(header.replace('12', '13') + '1 ns\n')
        gpu.poll()
        other.unlink()
        self.assertIn('clients changed', gpu.elapsed()['gpu_error'])
        gpu = ProcessGPU(1)
        for value in (20, 15):
            fd.write_text(header + f'{value} ns\n')
            gpu.poll()
        self.assertIn('regressed', gpu.elapsed()['gpu_error'])
        fd.write_text(header + '24 ns\n')
        self.assertEqual(gpu.elapsed()['gpu_total_ns'], 14)

    def test_timing_boundaries_and_partial_device(self):
        fd = self.info / '1'
        fd.write_text(self.header + 'a\ndrm-engine-gfx: 40 ns\n')
        with patch('process_gpu.time.monotonic_ns', side_effect=[0, 100, 10**9, 10**9 + 200]):
            result = ProcessGPU(1).elapsed((100, 10**9))
        self.assertEqual(result['gpu_snapshot_ns'], [100, 200])
        self.assertEqual(result['gpu_begin_ns'], 50)
        self.assertEqual(result['gpu_end_ns'], 10**9 + 100)
        self.assertEqual(result['gpu_wall_seconds'], 1.00000005)
        self.assertEqual(result['gpu_clients'][0]['start_ns'], {'gfx': 40})
        with patch('process_gpu.time.monotonic_ns', side_effect=[0, 100, 10**9, 10**9 + 20_000_000]):
            self.assertIn('sampling', ProcessGPU(1).elapsed((100, 10**9))['gpu_error'])
        (self.info / '2').write_text(self.header + 'b\n')
        self.assertIsNone(ProcessGPU(1).elapsed()['gpu_total_ns'])

    def test_bad_units_and_permissions_do_not_fabricate_gpu_time(self):
        (self.info / '1').write_text(self.header + 'a\ndrm-engine-gfx: 20 ms\n')
        self.assertIsNone(ProcessGPU(1).elapsed()['gpu_total_ns'])
        with patch('process_gpu.read_clients', side_effect=PermissionError('restricted')):
            gpu = ProcessGPU(1)
        gpu.poll()
        self.assertEqual(gpu.elapsed(), dict(gpu_total_ns=None, gpu_error='restricted'))

    def test_equal_size_displays_may_be_enumerated_in_either_order(self):
        a = dict(width=800, height=600, scale=1, refresh_mhz=60000)
        b = a | dict(refresh_mhz=144000)
        compare_outputs([a, b], [b, a | dict(refresh_mhz=59951)])
        with self.assertRaises(RuntimeError):
            compare_outputs([a, b], [a, a])

    def test_shared_descriptors_across_processes(self):
        other = self.root / 'other'
        other.mkdir()
        shared = self.header + 'a\ndrm-engine-gfx: '
        for info in (self.info, other):
            (info / '1').write_text(shared + '40 ns\n')
        with patch('process_gpu.Path', side_effect=lambda path: self.info if '/1/' in path else other):
            gpu = ProcessGPU([1, 2])
            (self.info / '1').write_text(shared + '50 ns\n')
            (other / '1').write_text(shared + '55 ns\n')
            (other / '2').write_text(self.header.replace('12', '13') + 'a\ndrm-engine-gfx: 1 ns\n')
            self.assertIsNone(gpu.elapsed()['gpu_total_ns'])
            (other / '2').unlink()
            self.assertEqual(gpu.elapsed()['gpu_total_ns'], 15)

    def test_feedback_window_and_missing_presentations(self):
        path = self.root / 'feedback.log'
        path.write_text('9 presented 8\n10 commit 1\n11 callback 0\n20 presented 19\n')
        feedback = workload_statistics(path, 10, 20)
        self.assertEqual(feedback['callback'], 1)
        self.assertIsNone(feedback['presented'])
        self.assertIsNone(feedback['discarded'])
        with self.assertRaises(RuntimeError):
            workload_statistics(path, 12, 20)
        with path.open('a') as log:
            log.write('21 discarded 0\n22 presented 21\n')
        feedback = workload_statistics(path, 10, 23)
        self.assertEqual(feedback['presented'], 2)
        self.assertEqual(feedback['discarded'], 1)
        self.assertEqual(feedback['presentation_interval_ms'], 2 / 1e6)

    def test_output_changes(self):
        path = self.root / 'output-events.log'
        output = dict(width=800, height=600, scale=1, transform=0, refresh_mhz=60000)
        first = json.dumps(dict(output, id=1)) + '\n'
        path.write_text(first * 2)
        check_output_events(path, [output])
        for change in [dict(removed=True), dict(output, id=2), dict(output, id=1, refresh_mhz=30000)]:
            path.write_text(first + json.dumps(change) + '\n')
            with self.assertRaises(RuntimeError):
                check_output_events(path, [output])
