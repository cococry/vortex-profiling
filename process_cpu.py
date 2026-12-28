import ctypes
import os
from pathlib import Path
import time


def process_tree(root):
    children = {}
    processes = {}
    for path in Path('/proc').glob('[0-9]*/stat'):
        try:
            fields = path.read_text(errors='replace').rsplit(')', 1)[1].split()
        except (FileNotFoundError, ProcessLookupError, PermissionError):
            continue
        pid = int(path.parent.name)
        if fields[0] == 'Z':
            continue
        children.setdefault(int(fields[1]), []).append(pid)
        processes[pid] = (int(fields[19]), int(fields[13]), int(fields[14]))

    tree = {}
    pending = [root]
    while pending:
        pid = pending.pop()
        if pid in processes and pid not in tree:
            tree[pid] = processes[pid]
            pending.extend(children.get(pid, ()))
    return tree


class ProcessCPU:
    def __init__(self, pid):
        libc = ctypes.CDLL(None)
        libc.clock_getcpuclockid.argtypes = [ctypes.c_int, ctypes.POINTER(ctypes.c_int)]
        clock = ctypes.c_int()
        error = libc.clock_getcpuclockid(pid, ctypes.byref(clock))
        if error:
            raise OSError(error, 'cannot read process CPU clock')
        self.clock = clock.value
        self.resolution = time.clock_getres(self.clock)

    def read(self):
        return time.clock_gettime_ns(self.clock)


class SessionCPU:
    def __init__(self, root, server, label='compositor'):
        self.root = root
        self.label = label
        self.tree = process_tree(root)
        if server not in self.tree:
            raise RuntimeError('Wayland server left the compositor process tree')
        self.clocks = {pid: ProcessCPU(pid) for pid in self.tree}
        self.resolution = max(clock.resolution for clock in self.clocks.values())

    def read(self):
        return sum(clock.read() for clock in self.clocks.values())

    def per_process(self):
        return {pid: clock.read() for pid, clock in self.clocks.items()}

    def sample(self):
        begin = time.monotonic_ns()
        clocks = self.per_process()
        end = time.monotonic_ns()
        return clocks, (begin + end) // 2, end - begin

    def ticks(self):
        result = {}
        for pid in self.clocks:
            data = Path(f'/proc/{pid}/stat').read_text(errors='replace')
            fields = data.rsplit(')', 1)[1].split()
            result[pid] = int(fields[11]) + int(fields[12])
        return result

    def verify(self):
        if process_tree(self.root) != self.tree:
            raise RuntimeError(f'{self.label} processes changed during measurement')
