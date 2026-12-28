import json
import os
from pathlib import Path
import statistics
import tempfile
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
        self.next_poll = self.start[0] + 1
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
        if time.monotonic() >= self.next_poll:
            sample = self.snapshot()
            self.peak = max(self.peak, self.excess(self.previous, sample))
            self.previous = sample
            self.next_poll = max(self.next_poll + 1, sample[0] + .95)
            return True
        return False

    def finish(self):
        end = self.snapshot()
        if end[0] - self.previous[0] >= 0.95:
            self.peak = max(self.peak, self.excess(self.previous, end))
        tasks = background_processes(self.tasks, process_ticks(self.excluded), end[0] - self.start[0])
        state = machine_state()
        return dict(background_percent=self.excess(self.start, end), background_peak_percent=self.peak,
                    background_processes=tasks,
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
        if 'target_seconds' in run and abs(run['wall_seconds'] / run['target_seconds'] - 1) > .01:
            reasons.append(f'{name} measurement duration off by more than 1%')
        if max(run.get('cpu_snapshot_ns', [0])) > min(run.get('wall_seconds', 1) * 5e6, 10e6):
            reasons.append(f'{name} process CPU snapshot took too long')
        if 'process_cpu_ticks' in run:
            hz = run['ticks_per_second']
            margin = 2 / hz + sum(run.get('gpu_snapshot_ns', [])) / 1e9
            for pid, ticks in run['process_cpu_ticks'].items():
                if abs(ticks / hz - run['process_cpu_ns'][pid] / 1e9) > margin:
                    reasons.append(f'{name} PID {pid} CPU clock disagrees with /proc ticks')
    return reasons


def gpu_rate(run):
    if run.get('gpu_total_ns') is None:
        return None
    return run['gpu_total_ns'] / 1e6 / run.get('gpu_wall_seconds', run['wall_seconds'])


def paired_change(values, baseline):
    if None in values or not all(baseline):
        return None
    return statistics.median(100 * (value / base - 1) for value, base in zip(values, baseline))


def workload_activity(run):
    counts = {}
    for pid, name in run.get('workload_processes', {}).items():
        counts.setdefault(name, [0, 0])
        counts[name][0] += int(run['workload_process_cpu_ns'][pid] > 0)
        counts[name][1] += 1
    return counts


def summarize(runs, limit):
    groups = {}
    for _, run in runs:
        groups.setdefault(run['compositor'], []).append(run)
    passes = len(groups['vortex'])
    for group in groups.values():
        group.sort(key=lambda r: r['repeat'])
        if [r['repeat'] for r in group] != list(range(1, passes + 1)):
            raise RuntimeError('missing or duplicate compositor pass')
    flagged = {}
    for i in range(passes):
        block = [(None, group[i]) for group in groups.values()]
        reasons = noise(block, limit)
        if reasons:
            flagged[i + 1] = reasons
    clean = [i for i in range(passes) if i + 1 not in flagged]
    issues = []
    baseline = groups['vortex'][0]
    policy = ('scheduler', 'priority', 'nice', 'affinity')
    for name, group in groups.items():
        for run in group:
            if run['machine_start'] != baseline['machine_start']:
                issues.append(f"{name} pass {run['repeat']} used different power or CPU settings")
            if any(run.get(key) != baseline.get(key) for key in policy):
                issues.append(f"{name} pass {run['repeat']} used a different scheduling policy, priority or affinity")
    if any(workload_activity(run) != workload_activity(baseline) for _, run in runs):
        issues.append('The count of workload processes or the number using CPU time differed between runs.')
    if any(not mode.get('refresh_mhz') for _, run in runs for mode in run.get('outputs', [])):
        issues.append('Output refresh rate could not be verified.')

    measured = all(run.get('feedback') for _, run in runs)
    if measured:
        for name, group in groups.items():
            for run in group:
                f = run['feedback']
                if (not f['presented'] or f['discarded'] or abs(f['commit'] - f['presented']) > 1 or
                        abs(f['commit'] - f.get('callback', f['commit'])) > 1):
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
    baseline_gpu = [gpu_rate(r) for r in groups['vortex']]
    gpu_devices = {tuple(sorted({key.rsplit('/', 1)[0] for key in r.get('gpu_engines_ns', {})}))
                   for _, r in runs if r.get('gpu_total_ns') is not None}
    same_gpu = len(gpu_devices) <= 1
    if not same_gpu:
        issues.append('The compositors used different DRM devices.')
    for name, group in groups.items():
        cpu = [100 * r['cpu_seconds'] / r['wall_seconds'] for r in group]
        server = [100 * r.get('server_cpu_seconds', r['cpu_seconds']) / r['wall_seconds'] for r in group]
        gpu = [gpu_rate(r) for r in group]
        complete = None not in gpu and same_gpu
        observations.append(dict(compositor=name, cpu_percent=statistics.median(cpu),
                                 cpu_seconds=statistics.median(r['cpu_seconds'] for r in group),
                                 server_cpu_percent=statistics.median(server),
                                 gpu_total_ns=statistics.median(r['gpu_total_ns'] for r in group) if complete else None,
                                 gpu_ms_per_second=statistics.median(gpu) if complete else None,
                                 gpu_ms_per_second_by_pass=gpu,
                                 gpu_change_percent=paired_change(gpu, baseline_gpu) if complete else None,
                                 cpu_change_percent=paired_change(cpu, baseline_cpu),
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
    return dict(passes=passes, clean_passes=[i + 1 for i in clean], flagged_passes=flagged,
                issues=issues, results=rows, observations=observations, unit=unit,
                same_gpu=same_gpu, background_limit=limit,
                order=[r['compositor'] for _, r in runs],
                max_background_percent=max(r['background_percent'] for _, r in runs),
                max_background_peak_percent=max(r['background_peak_percent'] for _, r in runs))


def benchmark_report(runs, output, limit=5):
    result = summarize(runs, limit)
    (output / 'benchmark.json').write_text(json.dumps(result, indent=2) + '\n')
    summary = overview(result)
    details = run_details(runs, result)
    (output / 'benchmark.md').write_text('\n'.join(summary + details) + '\n')
    print('\n'.join(summary), flush=True)
    print(f"All runs: {output / 'benchmark.md'}", flush=True)


def batch_conditions(runs):
    fields = ('binary_sha256', 'outputs', 'machine_start', 'scheduler', 'priority',
              'nice', 'affinity', 'workload', 'backend')
    return {(r['repeat'], r['compositor']): tuple(r.get(key) for key in fields)
            for _, r in runs}


def comparison_key(config):
    commands = config['commands']
    return config | {'commands': commands | {'vortex': commands['vortex'][1:]}}


def combined_report(output, runs, config, previous=None):
    batches = []
    conditions = batch_conditions(runs)
    limit = config['background_limit']
    if previous is None:
        previous = output.parent.glob(output.name.rsplit('-', 1)[0] + '-??????')
    for folder in sorted(previous):
        if (folder >= output or folder.is_symlink() or (folder / 'FAILED.txt').exists()
                or not (folder / 'benchmark.md').is_file()):
            continue
        try:
            old = json.loads((folder / 'configuration.json').read_text())
            if comparison_key(old) != comparison_key(config):
                continue
            batch = [(p.parent, json.loads(p.read_text())) for p in folder.glob('*/run.json')]
            if len(batch) != len(runs) or batch_conditions(batch) != conditions:
                continue
            batch.sort(key=lambda pair: pair[1]['begin_ns'])
            saved = json.loads((folder / 'benchmark.json').read_text())
            saved['flagged_passes'] = {int(k): v for k, v in saved['flagged_passes'].items()}
            if summarize(batch, limit) != saved:
                continue
        except (OSError, ValueError, TypeError, KeyError, RuntimeError, ArithmeticError, AttributeError):
            continue
        batches.append((folder, batch))
    batches.append((output, runs))

    combined = []
    index = ['## Included comparisons', '',
             '| Original report | Passes here | Measurements |',
             '| --- | ---: | ---: |']
    for i, (folder, batch) in enumerate(batches):
        offset = i * config['repeats']
        index.append(f"| [{folder.name}]({folder.name}/benchmark.md) | "
                     f"{offset + 1}–{offset + config['repeats']} | {len(batch)} |")
        for directory, run in batch:
            combined.append((directory, run | dict(repeat=offset + run['repeat'],
                                                    directory=f'{folder.name}/{directory.name}')))
    result = summarize(combined, limit)
    lines = overview(result)
    noun = 'comparison' if len(batches) == 1 else 'comparisons'
    lines[2:2] = [f'**{len(combined)} measurements from {len(batches)} {noun}.** '
                  'Pass numbers run consecutively across the reports below.', '']
    lines.extend(['', *index, *run_details(combined, result)])
    target = output.parent / 'benchmark.md'
    with tempfile.NamedTemporaryFile(mode='w', dir=target.parent, delete=False) as tmp:
        tmp.write('\n'.join(lines) + '\n')
    os.replace(tmp.name, target)
    print(f"Combined report: {target}", flush=True)


def number(value, digits=3):
    return 'n/a' if value is None else f'{value:.{digits}f}'


def change(value):
    return 'n/a' if value is None else f'{value:+.1f}%'


def gpu_ms(run):
    return run['gpu_total_ns'] / 1e6 if run.get('gpu_total_ns') is not None else None


def spread(values):
    if None in values:
        return 'n/a'
    return f'{min(values):.3f}–{max(values):.3f}'


def overview(result):
    passes = result['passes']
    flagged = len(result['flagged_passes'])
    lines = ['# Compositor comparison', '',
             f"{passes} passes, {passes - flagged} clean, {flagged} flagged. "
             f"Highest background CPU average {result['max_background_percent']:.1f}%, "
             f"highest one-second peak {result['max_background_peak_percent']:.1f}%.", '',
             '## Median observations across all passes', '',
             '| Compositor | CPU % | CPU ms | Server CPU % | GPU ms | GPU ms/s | CPU vs Vortex | GPU vs Vortex |',
             '| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |']
    for row in result['observations']:
        lines.append(f"| {row['compositor']} | {row['cpu_percent']:.3f} | {1000 * row['cpu_seconds']:.3f} | "
                     f"{row['server_cpu_percent']:.3f} | {number(gpu_ms(row))} | {number(row['gpu_ms_per_second'])} | "
                     f"{change(row['cpu_change_percent'])} | {change(row['gpu_change_percent'])} |")
    lines.extend(['', 'CPU % uses one logical CPU as 100%. CPU and GPU times cover the compositor process tree. '
                  'GPU time sums DRM engine counters, which can overlap. '
                  'Changes are median paired differences in CPU % and GPU ms/s.'])
    if result['issues'] or not result['results']:
        lines.extend(['', '**Observations are unranked.**', ''])
        lines.extend(f'- {issue}' for issue in result['issues'])
        if passes - flagged < 2:
            lines.append('- Fewer than two clean passes.')
    else:
        lines.extend(['', f"## Clean passes only, {result['unit']}", '',
                      '| Compositor | Median | Range | Median paired change vs Vortex |', '| --- | ---: | ---: | ---: |'])
        for row in result['results']:
            lines.append(f"| {row['compositor']} | {row['median']:.3f} | "
                         f"{row['minimum']:.3f}–{row['maximum']:.3f} | {change(row['vs_vortex_percent'])} |")
    return lines


def run_details(runs, result):
    first = runs[0][1]
    lines = ['', '## Repeatability across all passes', '',
             '| Compositor | CPU % range | GPU ms/s range | GPU samples |',
             '| --- | ---: | ---: | ---: |']
    for row in result['observations']:
        gpu = row['gpu_ms_per_second_by_pass']
        lines.append(f"| {row['compositor']} | {spread(row['cpu_percent_by_pass'])} | "
                     f"{spread(gpu) if result['same_gpu'] else 'n/a'} | {len(gpu) - gpu.count(None)}/{len(gpu)} |")
    lines.extend(['', '## Runs in measurement order', ''])
    if 'target_seconds' in first:
        lines.extend([f"{first['backend'].upper()} backend. Each run requested {first['target_seconds']:g} s "
                      f"after {first['warmup_seconds']:g} s of warm-up.", ''])
    if first.get('outputs'):
        outputs = ', '.join(f"{o['width']}×{o['height']} at scale {o['scale']} "
                            f"(transform {o.get('transform', 0)})" for o in first['outputs'])
        devices = sorted({key.rsplit('/', 1)[0] for _, r in runs for key in r.get('gpu_engines_ns', {})})
        lines.extend([f"Outputs were {outputs}. DRM counters came from {', '.join(devices)}."
                      if devices else f"Outputs were {outputs}.", ''])
    lines.extend(['Times in ms retain nanosecond precision. Each run links to its raw counters. '
                  'GPU ms/s uses the actual GPU sample interval. A missing sample makes the corresponding '
                  'all-pass GPU median unavailable.', '',
                  '| Pass | Compositor | Wall s | CPU ms | CPU % | Server ms | GPU ms | GPU ms/s |',
                  '| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: |'])
    errors = []
    for _, run in runs:
        name = run['compositor']
        label = f"[{name}]({run['directory']}/run.json)" if 'directory' in run else name
        wall, cpu = run['wall_seconds'], run['cpu_seconds']
        status = 'flagged' if run['repeat'] in result['flagged_passes'] else 'clean'
        lines.append(f"| {run['repeat']} {status} | {label} | {wall:.9f} | {1000 * cpu:.6f} | "
                     f"{100 * cpu / wall:.6f} | {1000 * run.get('server_cpu_seconds', cpu):.6f} | "
                     f"{number(gpu_ms(run), 6)} | {number(gpu_rate(run), 6)} |")
        if run.get('gpu_error'):
            errors.append(f"- Pass {run['repeat']}, {name} — {run['gpu_error']}")
    if errors:
        lines.extend(['', '### Missing GPU samples', '', *errors])
        if any(run.get('cap_sys_nice') and 'Errno 13' in run.get('gpu_error', '') for _, run in runs):
            lines.extend(['', 'File capabilities can restrict access to DRM counters. '
                          'For a normal-scheduler comparison, use the existing `-Drealtime=false` build option.'])
    limit = result['background_limit']
    lines.extend(['', '## Conditions and workload', '',
                  f'Background CPU above {limit:g}% on average or {4 * limit:g}% in a one-second sample '
                  'flags the whole pass. Workload CPU is excluded from compositor time.', '',
                  '| Pass | Compositor | Scheduler / priority | Output Hz | Workload ms | Background % | Peak % |',
                  '| --- | --- | --- | ---: | ---: | ---: | ---: |'])
    activities = {}
    for _, run in runs:
        hz = ', '.join(number(o['refresh_mhz'] / 1000) if o.get('refresh_mhz') else 'n/a'
                       for o in run.get('outputs', [])) or 'n/a'
        work = 1000 * run['workload_cpu_seconds'] if run.get('workload') and 'workload_cpu_seconds' in run else None
        lines.append(f"| {run['repeat']} | {run['compositor']} | {run.get('scheduler', 'n/a')} / "
                     f"{run.get('priority', 'n/a')} | {hz} | {number(work, 6)} | "
                     f"{run['background_percent']:.2f} | {run['background_peak_percent']:.2f} |")
        counts = workload_activity(run)
        if counts:
            text = ', '.join(f'{name} {used}/{total}' for name, (used, total) in sorted(counts.items()))
            activities.setdefault(text, {}).setdefault(run['compositor'], []).append(str(run['repeat']))
    if activities:
        lines.extend(['', '### Workload processes using CPU time', '',
                      'Counts show processes with a positive CPU delta over all processes of each name. '
                      'An idle process may be waiting for a frame callback.', ''])
        for text, groups in activities.items():
            labels = ', '.join(f"{name} ({', '.join(passes)})" for name, passes in groups.items())
            lines.append(f'- {labels} — {text}')
    if any(run.get('feedback') for _, run in runs):
        lines.extend(['', '### Presentation feedback', '',
                      '| Pass | Compositor | Commits | Callbacks | Presented | Discarded | CPU ms/presentation | GPU ms/presentation |',
                      '| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: |'])
        for _, run in runs:
            f = run.get('feedback', {})
            counts = ' | '.join(number(f.get(k), 0) for k in ('commit', 'callback', 'presented', 'discarded'))
            n = f.get('presented')
            cpu = run['cpu_seconds'] * 1000 / n if n else None
            gpu = gpu_ms(run) / n if n and gpu_ms(run) is not None else None
            lines.append(f"| {run['repeat']} | {run['compositor']} | {counts} | {number(cpu, 6)} | {number(gpu, 6)} |")
    for repeat, reasons in result['flagged_passes'].items():
        lines.extend(['', f'### Pass {repeat} flags', '', *(f'- {reason}' for reason in reasons)])
    return lines
