"""Resource-bounded process execution for the Verus verifier."""
from __future__ import annotations

import math
import os
import selectors
import signal
import subprocess
import time
from pathlib import Path
from typing import Any, Dict, Optional, Sequence


def run_process(cmd: Sequence[str], input_text: str = '', cwd: Optional[Path] = None,
                timeout: float = 10, memory_mb: int = 512,
                output_limit: int = 1048576) -> Dict[str, Any]:
    """Run argv directly and cap wall time, address space and captured output."""
    started = time.monotonic()
    command = [str(arg) for arg in cmd]
    timeout = max(0.05, float(timeout))
    output_limit = max(1, int(output_limit))

    def limits() -> None:
        if os.name == 'posix':
            import resource
            if memory_mb > 0:
                bound = int(memory_mb) * 1024 * 1024
                resource.setrlimit(resource.RLIMIT_AS, (bound, bound))
            cpu = max(1, math.ceil(timeout) + 1)
            resource.setrlimit(resource.RLIMIT_CPU, (cpu, cpu + 1))

    try:
        proc = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, cwd=str(cwd) if cwd else None,
                                start_new_session=(os.name == 'posix'),
                                preexec_fn=limits if os.name == 'posix' else None)
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        return {'status': 'unavailable', 'command': command, 'stdout': '', 'stderr': str(exc),
                'returncode': None, 'duration_seconds': round(time.monotonic() - started, 6)}

    def kill_group() -> None:
        try:
            if os.name == 'posix':
                os.killpg(proc.pid, signal.SIGKILL)
            else:
                proc.kill()
        except ProcessLookupError:
            pass

    payload = input_text.encode('utf-8')
    position = 0
    captures = {'stdout': bytearray(), 'stderr': bytearray()}
    captured = 0
    status = None
    selector = selectors.DefaultSelector()
    for name, stream in [('stdout', proc.stdout), ('stderr', proc.stderr)]:
        os.set_blocking(stream.fileno(), False)
        selector.register(stream, selectors.EVENT_READ, name)
    if payload:
        os.set_blocking(proc.stdin.fileno(), False)
        selector.register(proc.stdin, selectors.EVENT_WRITE, 'stdin')
    else:
        proc.stdin.close()
    try:
        while selector.get_map():
            remaining = timeout - (time.monotonic() - started)
            if remaining <= 0:
                status = 'timeout'
                kill_group()
                break
            for event, _ in selector.select(min(0.1, remaining)):
                stream = event.fileobj
                name = event.data
                if name == 'stdin':
                    try:
                        sent = os.write(stream.fileno(), payload[position:position + 65536])
                        position += sent
                    except BrokenPipeError:
                        position = len(payload)
                    except BlockingIOError:
                        continue
                    if position >= len(payload):
                        selector.unregister(stream)
                        stream.close()
                    continue
                try:
                    chunk = os.read(stream.fileno(), 65536)
                except BlockingIOError:
                    continue
                if not chunk:
                    selector.unregister(stream)
                    stream.close()
                    continue
                available = max(0, output_limit - captured)
                captures[name].extend(chunk[:available])
                captured += len(chunk)
                if captured > output_limit:
                    status = 'output_limit'
                    kill_group()
                    break
            if status:
                break
        remaining = max(0.01, timeout - (time.monotonic() - started))
        try:
            proc.wait(timeout=remaining)
        except subprocess.TimeoutExpired:
            status = status or 'timeout'
            kill_group()
            proc.wait(timeout=5)
    finally:
        selector.close()
        if proc.poll() is None:
            kill_group()
            proc.wait(timeout=5)
        # Also stop any grandchildren that inherited our pipes/process group.
        kill_group()
        for stream in (proc.stdin, proc.stdout, proc.stderr):
            if stream and not stream.closed:
                stream.close()
    result = {
        'status': status or ('ok' if proc.returncode == 0 else 'runtime_error'),
        'command': command,
        'stdout': captures['stdout'].decode('utf-8', errors='replace'),
        'stderr': captures['stderr'].decode('utf-8', errors='replace'),
        'returncode': proc.returncode,
        'duration_seconds': round(time.monotonic() - started, 6),
        'timed_out': status == 'timeout',
        'output_truncated': status == 'output_limit',
    }
    return result
