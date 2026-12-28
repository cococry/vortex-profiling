from pathlib import Path
import time


def read_clients(pid, clients):
    for entry in Path(f'/proc/{pid}/fdinfo').iterdir():
        try:
            lines = entry.read_bytes().splitlines()
        except FileNotFoundError:
            continue

        fields = {}
        for line in lines:
            if line.startswith(b'drm-'):
                key, _, value = line.decode(errors='replace').partition(':')
                fields[key] = value.strip()

        if 'drm-driver' not in fields:
            continue

        client = fields.get('drm-client-id', '')
        if not client.isdecimal():
            raise ValueError('missing DRM client ID')

        device = (fields['drm-driver'], fields.get('drm-pdev', ''), client)

        engines = clients.setdefault(device, {})
        for key, value in fields.items():
            if not key.startswith('drm-engine-') or key.startswith('drm-engine-capacity-'):
                continue

            parts = value.split()
            if len(parts) != 2 or parts[1] != 'ns' or not parts[0].isdecimal():
                raise ValueError(f'invalid {key} counter')

            name = key.removeprefix('drm-engine-')
            if not name:
                raise ValueError('missing DRM engine name')
            engines[name] = max(engines.get(name, 0), int(parts[0]))


class ProcessGPU:
    def __init__(self, pids):
        self.pids = (pids,) if isinstance(pids, int) else tuple(pids)
        self.error = None
        try:
            self.start, self.begin_ns, self.start_span = self.snapshot()
            self.high_water = {key: engines.copy() for key, engines in self.start.items()}
        except (OSError, ValueError) as error:
            self.error = str(error)

    def snapshot(self):
        begin = time.monotonic_ns()
        clients = {}
        for pid in self.pids:
            read_clients(pid, clients)
        end = time.monotonic_ns()
        return clients, (begin + end) // 2, end - begin

    def poll(self):
        if self.error is None:
            try:
                clients, _, _ = self.snapshot()
                if clients.keys() != self.start.keys():
                    self.error = 'DRM clients changed during workload'
                    return
                for key, engines in clients.items():
                    highest = self.high_water[key]
                    for name, value in engines.items():
                        highest[name] = max(highest.get(name, 0), value)
            except (OSError, ValueError) as error:
                self.error = str(error)

    def elapsed(self, window=None):
        def unavailable(reason):
            return dict(gpu_total_ns=None, gpu_error=reason)

        if self.error is not None:
            return unavailable(self.error)

        try:
            end, end_ns, end_span = self.snapshot()
        except (OSError, ValueError) as error:
            return unavailable(str(error))

        if self.start.keys() != end.keys():
            return unavailable('DRM clients changed during workload')
        duration = end_ns - self.begin_ns
        if duration <= 0:
            return unavailable('invalid GPU sampling interval')
        if window:
            begin, end_cpu = window
            tolerance = min((end_cpu - begin) // 200, 10_000_000)
            if max(self.start_span, end_span, abs(self.begin_ns - begin),
                   abs(end_ns - end_cpu)) > tolerance:
                return unavailable('DRM sampling too far from CPU measurement boundaries')

        totals, counters = {}, []
        for device, engines in end.items():
            before = self.start[device]
            if self.high_water[device].keys() - engines.keys():
                return unavailable('DRM engine counter disappeared')

            counters.append(dict(driver=device[0], device=device[1], client=device[2],
                                 start_ns=before, end_ns=engines))
            for name, value in engines.items():
                delta = value - before.get(name, 0)
                if value < self.high_water[device].get(name, 0):
                    return unavailable('DRM engine counter regressed')

                key = '/'.join((*device[:2], name))
                totals[key] = totals.get(key, 0) + delta

        if not totals:
            return unavailable('no DRM engine time counters')
        devices = {key[:2] for key in end}
        if devices != {key[:2] for key, engines in end.items() if engines}:
            return unavailable('missing DRM engine time on one or more devices')

        return dict(gpu_total_ns=sum(totals.values()), gpu_engines_ns=totals,
                    gpu_begin_ns=self.begin_ns, gpu_end_ns=end_ns,
                    gpu_wall_seconds=duration / 1e9,
                    gpu_snapshot_ns=[self.start_span, end_span], gpu_clients=counters)
