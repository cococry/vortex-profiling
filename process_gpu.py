from pathlib import Path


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
            engines[name] = max(engines.get(name, 0), int(parts[0]))


class ProcessGPU:
    def __init__(self, pids):
        self.pids = (pids,) if isinstance(pids, int) else tuple(pids)
        try:
            self.start = self.snapshot()
        except (OSError, ValueError) as error:
            self.error = str(error)
            self.start = None

    def snapshot(self):

        clients = {}
        for pid in self.pids:
            read_clients(pid, clients)
        return clients

    def elapsed(self):
        def unavailable(reason):
            return dict(gpu_total_ns=None, gpu_error=reason)

        if self.start is None:
            return unavailable(self.error)

        try:
            end = self.snapshot()
        except (OSError, ValueError) as error:
            return unavailable(str(error))

        if self.start.keys() != end.keys():
            return unavailable('DRM clients changed during workload')

        totals = {}
        for device, engines in end.items():
            before = self.start[device]
            if before.keys() - engines.keys():
                return unavailable('DRM engine counter disappeared')

            for name, value in engines.items():

                delta = value - before.get(name, 0)
                if delta < 0:
                    return unavailable('DRM engine counter regressed')

                key = '/'.join((*device[:2], name))
                totals[key] = totals.get(key, 0) + delta

        if not totals:
            return unavailable('no DRM engine time counters')

        return dict(gpu_total_ns=sum(totals.values()), gpu_engines_ns=totals)
