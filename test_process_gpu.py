import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from profile_compare import check_output_events, workload_statistics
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
