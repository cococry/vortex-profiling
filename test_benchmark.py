from collections import Counter
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from benchmark import Background, background_processes, benchmark_report, noise, pass_order


class BenchmarkTest(unittest.TestCase):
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
