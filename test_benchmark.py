from collections import Counter
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from benchmark import Background, background_processes, benchmark_report, noise, pass_order


class BenchmarkTest(unittest.TestCase):
    def sample_runs(self):
        return [(None, dict(compositor=name, repeat=n, wall_seconds=10, cpu_seconds=.123456789,
                            machine_start={}, machine_end={}, background_percent=1,
                            background_peak_percent=2, gpu_total_ns=ns, gpu_wall_seconds=10.002,
                            gpu_engines_ns={'driver/device/gfx': ns}, directory=f'{n:02d}-{name}'))
                for n in (1, 2) for name, ns in [('vortex', 100020000), ('other', 150030000)]]

    def report(self, runs):
        with tempfile.TemporaryDirectory() as tmp, patch('builtins.print'):
            path = Path(tmp)
            benchmark_report(runs, path)
            return json.loads((path / 'benchmark.json').read_text()), (path / 'benchmark.md').read_text()

    def test_exact_run_report_and_independent_gpu_window(self):
        runs = self.sample_runs()
        runs[0][1]['background_percent'] = 7
        data, md = self.report(runs)
        row = data['observations'][1]
        self.assertAlmostEqual(row['cpu_percent'], 1.23456789)
        self.assertAlmostEqual(row['gpu_ms_per_second'], 15)
        self.assertAlmostEqual(row['gpu_change_percent'], 50)
        self.assertIn('123.456789 | 1.234568', md)
        self.assertIn('150.030000 | 15.000000', md)
        self.assertIn('1 flagged | [other]', md)
        self.assertIn('vortex background CPU 7.0%', md)
        for _, run in runs:
            self.assertEqual(md.count(run['directory'] + '/run.json'), 1)

    def test_missing_gpu_or_different_device_keeps_cpu_and_raw_observations(self):
        runs = self.sample_runs()
        runs[0][1].update(gpu_total_ns=None, gpu_error='missing counter')
        data, md = self.report(runs)
        self.assertIsNone(data['observations'][0]['gpu_ms_per_second'])
        self.assertIsNone(data['observations'][1]['gpu_change_percent'])
        self.assertIn('missing counter', md)
        self.assertIn('n/a', md)
        self.assertIn('100.020000', md)
        self.assertEqual(len(data['results']), 2)
        runs[1][1]['gpu_engines_ns'] = {'driver/other/gfx': 150030000}
        data, md = self.report(runs)
        self.assertFalse(data['same_gpu'])
        self.assertIn('different DRM devices', md)
        self.assertEqual(data['results'], [])
        self.assertIsNone(data['observations'][1]['gpu_ms_per_second'])

    def test_pair_by_pass_and_reject_duplicate_or_missing_runs(self):
        runs = self.sample_runs()
        runs[2][1]['cpu_seconds'] *= 2
        runs[3][1]['cpu_seconds'] *= 2
        data, _ = self.report([runs[i] for i in [0, 3, 2, 1]])
        self.assertEqual(data['observations'][1]['cpu_change_percent'], 0)
        for invalid in (runs[:-1], runs + [runs[1]]):
            with self.assertRaises(RuntimeError):
                self.report(invalid)

    def test_differing_workload_progress_or_cpu_affinity_blocks_ranking(self):
        runs = self.sample_runs()
        for _, run in runs:
            run.update(workload_processes={1: 'client', 2: 'client'}, workload_process_cpu_ns={1: 1, 2: 1})
        runs[1][1]['workload_process_cpu_ns'][1] = 0
        data, md = self.report(runs)
        self.assertEqual(data['results'], [])
        self.assertIn('client 1/2', md)
        runs = self.sample_runs()
        runs[2][1]['affinity'] = [1]
        self.assertEqual(self.report(runs)[0]['results'], [])

    def test_clock_cross_check_and_overshoot_flag_whole_pass(self):
        runs = self.sample_runs()
        runs[1][1].update(process_cpu_ticks={1: 15}, ticks_per_second=100,
                          process_cpu_ns={1: 123456789})
        runs[2][1].update(target_seconds=9)
        data, _ = self.report(runs)
        self.assertEqual(data['clean_passes'], [])
        self.assertIn('/proc ticks', data['flagged_passes']['1'][0])
        self.assertIn('duration', data['flagged_passes']['2'][0])

    def test_unmeasured_workload_and_mismatched_policy(self):
        runs = []
        for repeat in (1, 2):
            for name, cpu in [('vortex', 1), ('external', 2)]:
                runs.append((None, dict(compositor=name, repeat=repeat, cpu_seconds=cpu, wall_seconds=10,
                                        machine_start={}, machine_end={}, background_percent=1,
                                        background_peak_percent=2, scheduler='SCHED_RR', priority=1,
                                        workload=['client'])))
        with tempfile.TemporaryDirectory() as tmp, patch('builtins.print'):
            path = Path(tmp)
            benchmark_report(runs, path)
            report = json.loads((path / 'benchmark.json').read_text())
            self.assertEqual(report['results'], [])
            self.assertEqual(report['observations'][1]['cpu_change_percent'], 100)
            for _, run in runs:
                run['workload'] = []
            benchmark_report(runs, path)
            self.assertEqual(len(json.loads((path / 'benchmark.json').read_text())['results']), 2)
            runs[1][1]['scheduler'] = 'SCHED_OTHER'
            benchmark_report(runs, path)
            self.assertEqual(json.loads((path / 'benchmark.json').read_text())['results'], [])

    def test_ten_passes_balance_position_and_predecessor(self):
        names = ['vortex', 'one', 'two', 'three', 'external']
        orders = [pass_order(names, n) for n in range(1, 11)]
        for column in zip(*orders):
            self.assertEqual(Counter(column), {name: 2 for name in names})
        pairs = Counter(pair for order in orders for pair in zip(order, order[1:]))
        self.assertEqual(pairs, {(a, b): 2 for a in names for b in names if a != b})

    def test_host_activity_excludes_target_workload_and_observers(self):
        start = (0, 0, 0, 0, 0, 0)
        end = (10, 3.9, 2, 1, 0.1, 0.2)
        self.assertAlmostEqual(Background.excess(start, end), 6)
        self.assertEqual(Background.excess(start, (10, 3, 2, 1, 0.1, 0.2)), 0)

    def test_process_attribution_ignores_reused_pids(self):
        start = {(1, 90): ('background', 10), (2, 10): ('old', 20)}
        end = {(1, 90): ('background', 40), (2, 30): ('new', 100)}
        with patch('benchmark.os.sysconf', return_value=100):
            self.assertEqual(background_processes(start, end, 10),
                             [dict(pid=1, name='background', cpu_percent=3)])

    def test_noise_flags_whole_pass(self):
        run = dict(compositor='vortex', background_percent=2, background_peak_percent=8,
                   machine_start={'AC': '1'}, machine_end={'AC': '1'})
        self.assertEqual(noise([(None, run)], 5), [])
        for change in (dict(background_percent=6), dict(background_peak_percent=21),
                       dict(machine_end={'AC': '0'}), dict(machine_start={'AC': '0'}, machine_end={'AC': '0'})):
            self.assertTrue(noise([(None, run), (None, run | change)], 5))

    def test_paired_results_and_incomparable_work(self):
        runs = []
        for repeat, (vortex, external) in enumerate([(1, 2), (3, 1.5), (2, 1.6)], 1):
            for name, cpu in [('vortex', vortex), ('external', external)]:
                runs.append((None, dict(compositor=name, repeat=repeat, cpu_seconds=cpu, wall_seconds=10,
                                        machine_start={}, machine_end={}, background_percent=1, background_peak_percent=2,
                                        feedback=dict(presented=600, commit=600, discarded=0))))
        with tempfile.TemporaryDirectory() as tmp, patch('builtins.print'):
            path = Path(tmp)
            benchmark_report(runs, path)
            result = json.loads((path / 'benchmark.json').read_text())
            external = result['results'][0]
            self.assertEqual(external['compositor'], 'external')
            self.assertEqual(external['faster_passes'], 2)
            self.assertEqual(external['slower_passes'], 1)
            self.assertAlmostEqual(external['vs_vortex_percent'], -20)
            runs[0][1]['background_percent'] = 30
            benchmark_report(runs, path)
            result = json.loads((path / 'benchmark.json').read_text())
            self.assertEqual(result['clean_passes'], [2, 3])
            self.assertEqual(result['results'][0]['faster_passes'], 2)
            self.assertEqual(len(result['observations'][0]['cpu_percent_by_pass']), 3)
            runs[2][1]['background_percent'] = 31
            benchmark_report(runs, path)
            result = json.loads((path / 'benchmark.json').read_text())
            self.assertEqual(result['results'], [])
            self.assertEqual(len(result['observations']), 2)
            self.assertIn('unranked', (path / 'benchmark.md').read_text())
            for change in (dict(presented=None), dict(discarded=1), dict(presented=500, commit=500)):
                runs[0][1]['feedback'] = dict(presented=600, commit=600, discarded=0) | change
                benchmark_report(runs, path)
                self.assertEqual(json.loads((path / 'benchmark.json').read_text())['results'], [])
