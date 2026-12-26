import json
import os
from pathlib import Path
import statistics
import time

from process_cpu import ProcessCPU


def pass_order(targets, number):
    n = len(targets)
    order = [0]
    for i in range(1, n):
        order.append((i + 1) // 2 if i % 2 else -(i // 2))
    if n % 2 and (number - 1) // n % 2:
        order.reverse()
    return [targets[(i + number - 1) % n] for i in order]


def machine_state():
    paths = ('class/power_supply/*/online', 'devices/system/cpu/cpufreq/policy*/scaling_governor',
             'devices/system/cpu/cpufreq/policy*/scaling_max_freq',
             'devices/system/cpu/cpu*/thermal_throttle/core_throttle_count',
             'devices/system/cpu/online')
    state = {}
    for pattern in paths:
        for path in Path('/sys').glob(pattern):
            try:
                state[str(path)] = path.read_text().strip()
            except OSError:
                continue
    return state


def busy_seconds():

    with open('/proc/stat') as stream:
        fields = stream.readline().split()
    return sum(int(fields[i]) for i in (1, 2, 3, 6, 7, 8)) / os.sysconf('SC_CLK_TCK')


def process_ticks(excluded):
    snapshot = {}
    for path in Path('/proc').glob('[0-9]*/stat'):
        pid = int(path.parent.name)
        if pid in excluded:
            continue
        try:
            name, fields = path.read_text(errors='replace').rsplit(')', 1)
        except (OSError, ValueError):
            continue
        fields = fields.split()
        snapshot[pid, int(fields[19])] = (name.partition('(')[2], int(fields[11]) + int(fields[12]))
    return snapshot


def background_processes(start, end, seconds):
    rate = os.sysconf('SC_CLK_TCK')
    tasks = []
    for key in start.keys() & end.keys():
        name, ticks = end[key]
        used = ticks - start[key][1]
        if used > 0:
            tasks.append(dict(pid=key[0], name=name, cpu_percent=100 * used / rate / seconds))
    return sorted(tasks, key=lambda task: -task['cpu_percent'])[:10]


class Background:
    def __init__(self, compositor, workload, monitor):
        self.compositor = compositor
        self.workload = workload
        self.monitor = ProcessCPU(monitor)
        self.state = machine_state()
        self.excluded = {os.getpid(), monitor, *compositor.clocks}
        if workload:
            self.excluded.update(workload.clocks)
        self.tasks = process_ticks(self.excluded)
        self.start = self.previous = self.snapshot()
        self.peak = 0

    def snapshot(self):
        return (time.monotonic(), busy_seconds(), self.compositor.read() / 1e9,
                self.workload.read() / 1e9 if self.workload else 0,
                self.monitor.read() / 1e9, time.process_time())

    @staticmethod
    def excess(start, end):
        wall, busy, *known = (b - a for a, b in zip(start, end))
        return max(0, 100 * (busy - sum(known)) / wall)

    def poll(self):
        if time.monotonic() - self.previous[0] >= 1:
            sample = self.snapshot()
            self.peak = max(self.peak, self.excess(self.previous, sample))
            self.previous = sample

    def finish(self):
        end = self.snapshot()
        if end[0] - self.previous[0] >= 0.95:
            self.peak = max(self.peak, self.excess(self.previous, end))
        tasks = background_processes(self.tasks, process_ticks(self.excluded), end[0] - self.start[0])
        state = machine_state()
        return dict(background_percent=self.excess(self.start, end), background_peak_percent=self.peak,
                    background_processes=tasks, workload_cpu_seconds=end[3] - self.start[3],
                    machine_start=self.state, machine_end=state)


def noise(runs, limit):
    reasons = []
    initial = runs[0][1]['machine_start']
    for _, run in runs:
        name = run['compositor']
        if run['background_percent'] > limit or run['background_peak_percent'] > 4 * limit:
            message = (f"{name} background CPU {run['background_percent']:.1f}% "
                       f"(peak {run['background_peak_percent']:.1f}%)")
            tasks = run.get('background_processes', [])
            if tasks:
                task = tasks[0]
                message += f" [top visible process {task['name']} {task['cpu_percent']:.1f}%]"
            reasons.append(message)
        if run['machine_start'] != initial or run['machine_end'] != initial:
            reasons.append(f'{name} power, CPU settings or throttle count changed')
    return reasons


def benchmark_report(runs, output, limit=5):
    groups = {}
    for _, run in runs:
        groups.setdefault(run['compositor'], []).append(run)
    passes = len(groups['vortex'])
    flagged = {}
    for i in range(passes):
        block = [(None, group[i]) for group in groups.values()]
        reasons = noise(block, limit)
        if reasons:
            flagged[i + 1] = reasons
    clean = [i for i in range(passes) if i + 1 not in flagged]
    issues = []
    baseline = groups['vortex'][0]
    for name, group in groups.items():
        for run in group:
            if run['machine_start'] != baseline['machine_start']:
                issues.append(f"{name} pass {run['repeat']} used different power or CPU settings")
            if (run.get('scheduler'), run.get('priority')) != (baseline.get('scheduler'), baseline.get('priority')):
                issues.append(f"{name} pass {run['repeat']} used a different scheduling policy or priority")

    measured = all(run.get('feedback') for _, run in runs)
    if measured:
        for name, group in groups.items():
            for run in group:
                f = run['feedback']
                if not f['presented'] or f['discarded'] or abs(f['commit'] - f['presented']) > 1:
                    issues.append(f"{name} pass {run['repeat']} has missing or discarded presentations")
        for i in range(passes):
            rates = [group[i]['feedback']['presented'] / group[i]['wall_seconds']
                     for group in groups.values() if group[i]['feedback']['presented']]
            if rates and max(rates) > min(rates) * 1.01:
                issues.append(f'pass {i + 1} presentation rates differ by more than 1%')
    elif any(run.get('workload') for _, run in runs):
        issues.append('The workload did not report complete presentation feedback.')

    observations = []
    baseline_cpu = [100 * r['cpu_seconds'] / r['wall_seconds'] for r in groups['vortex']]
    for name, group in groups.items():
        cpu = [100 * r['cpu_seconds'] / r['wall_seconds'] for r in group]
        server = [100 * r.get('server_cpu_seconds', r['cpu_seconds']) / r['wall_seconds'] for r in group]
        gpu = [r['gpu_total_ns'] / 1e6 / r['wall_seconds'] for r in group if r.get('gpu_total_ns') is not None]
        changes = [100 * (value / base - 1) for value, base in zip(cpu, baseline_cpu) if base > 0]
        observations.append(dict(compositor=name, cpu_percent=statistics.median(cpu),
                                 server_cpu_percent=statistics.median(server),
                                 gpu_ms_per_second=statistics.median(gpu) if len(gpu) == passes else None,
                                 cpu_change_percent=statistics.median(changes) if changes else None,
                                 cpu_percent_by_pass=cpu))

    rows = []
    if not issues and len(clean) >= 2:
        if measured:
            costs = {name: [1000 * r['cpu_seconds'] / r['feedback']['presented'] for r in group]
                     for name, group in groups.items()}
        else:
            costs = {row['compositor']: row['cpu_percent_by_pass'] for row in observations}
        for name, values in costs.items():
            selected = [values[i] for i in clean]
            paired = [100 * (values[i] / costs['vortex'][i] - 1) for i in clean if costs['vortex'][i]]
            row = dict(compositor=name, median=statistics.median(selected), minimum=min(selected),
                       maximum=max(selected), vs_vortex_percent=statistics.median(paired) if paired else None,
                       faster_passes=sum(x < 0 for x in paired), slower_passes=sum(x > 0 for x in paired),
                       paired_percent=paired)
            if measured:
                row['median_ms'] = row['median']
            rows.append(row)
        rows.sort(key=lambda row: row['median'])

    unit = 'CPU ms per presentation' if measured else 'CPU % of one core'
    result = dict(passes=passes, clean_passes=[i + 1 for i in clean], flagged_passes=flagged,
                  issues=issues, results=rows, observations=observations, unit=unit,
                  order=[r['compositor'] for _, r in runs],
                  max_background_percent=max(r['background_percent'] for _, r in runs),
                  max_background_peak_percent=max(r['background_peak_percent'] for _, r in runs))
    (output / 'benchmark.json').write_text(json.dumps(result, indent=2) + '\n')
    lines = [f'{passes} passes, {len(clean)} clean, {len(flagged)} flagged.',
             f"Highest background CPU average {result['max_background_percent']:.1f}%, "
             f"highest one-second peak {result['max_background_peak_percent']:.1f}%.", '',
             'Median observations across all passes', '',
             '| Compositor | CPU % | Server CPU % | DRM engine ms/s | Paired CPU change vs Vortex |',
             '| --- | ---: | ---: | ---: | ---: |']
    for row in observations:
        gpu = row['gpu_ms_per_second']
        gpu_text = f'{gpu:.3f}' if gpu is not None else 'n/a'
        change = row['cpu_change_percent']
        change_text = f'{change:+.1f}%' if change is not None else 'n/a'
        lines.append(f"| {row['compositor']} | {row['cpu_percent']:.3f} | "
                     f"{row['server_cpu_percent']:.3f} | {gpu_text} | {change_text} |")
    if issues:
        lines.extend(['', 'No ranking', *issues])
    elif not rows:
        lines.extend(['', 'Fewer than two clean passes. Observations are unranked.'])
    else:
        lines.extend(['', f'Clean passes only, {unit}', '',
                      '| Compositor | Median | Range | Median paired change vs Vortex |', '| --- | ---: | ---: | ---: |'])
        for row in rows:
            change = row['vs_vortex_percent']
            change_text = f'{change:+.1f}%' if change is not None else 'n/a'
            lines.append(f"| {row['compositor']} | {row['median']:.3f} | "
                         f"{row['minimum']:.3f}–{row['maximum']:.3f} | {change_text} |")
    text = '\n'.join(lines) + '\n'
    (output / 'benchmark.md').write_text(text)
    print(text, flush=True)
