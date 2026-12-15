#!/usr/bin/env python3
"""Zero-dependency RAM Cruzy traffic-control lease client for heavy local AI scripts.

Usage as Python context manager:
    from ram_lease import ram_lease
    with ram_lease('music:heartmula', kind='audio', ram_gb=10):
        ...

Usage as CLI wrapper:
    python3 ram_lease.py --owner music:ace --kind audio --ram-gb 14 -- <cmd...>
"""
from __future__ import annotations

import argparse
import atexit
from contextlib import contextmanager, ExitStack
import fcntl
from pathlib import Path
import signal
from urllib.parse import urlsplit
import json
import os
import subprocess
import sys
import threading
import time
from urllib import error, request

DEFAULT_GATE_URL = os.environ.get('AIRAM_GATE_URL', 'http://127.0.0.1:8002').rstrip('/')
LEASE_ENV_KEY = 'AIRAM_LEASE_HELD'


def _post_json(url: str, payload: dict, timeout: float) -> tuple[int, dict]:
    data = json.dumps(payload).encode('utf-8')
    req = request.Request(
        url,
        data=data,
        headers={'Content-Type': 'application/json', 'X-AIRAM-Control': '1'},
        method='POST',
    )
    try:
        with request.urlopen(req, timeout=timeout) as resp:
            body = resp.read().decode('utf-8', errors='replace')
            return resp.status, json.loads(body) if body else {}
    except error.HTTPError as exc:
        body = exc.read().decode('utf-8', errors='replace')
        try:
            parsed = json.loads(body) if body else {}
        except ValueError:
            parsed = {'raw': body}
        return exc.code, parsed


# A context in another thread is a separate job, not a child of the current one.
_process_turn = threading.RLock()
_local = threading.local()


def _folder(gate: str) -> Path:
    url = urlsplit(gate)
    if url.scheme != 'http' or url.hostname not in ('127.0.0.1', 'localhost', '::1') or not url.port:
        raise RuntimeError('이 Mac의 램크루지 주소를 확인해 주세요.')
    directory = Path.home() / 'Library/Application Support/AI 램 관리/automatic-leases' / str(url.port)
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    if directory.is_symlink() or directory.stat().st_uid != os.getuid():
        raise RuntimeError('작업 대기 폴더를 확인할 수 없어요.')
    return directory


def _open_lock(path):
    return os.fdopen(os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600), 'r+b')


@contextmanager
def _waiting(directory):
    # A waiting Python runner already has a PID. Do not let the app count that
    # PID as an active render and block the very ticket it is waiting for.
    path = directory / f'waiting-{os.getpid()}'
    with _open_lock(path) as marker:
        fcntl.flock(marker, fcntl.LOCK_EX)
        try:
            yield
        finally:
            path.unlink(missing_ok=True)


def _inherited(gate, token):
    if not token:
        return False
    req = request.Request(f'{gate}/gate/lease', headers={'X-AIRAM-Control': '1'})
    with request.urlopen(req, timeout=3) as response:
        current = json.load(response)
    return any(item.get('id') == token and not item.get('preparing') and item.get('ttl_remaining', 0) > 0
               for item in current.get('leases', []))


def _acquire(gate, owner, kind, ram_gb, deadline, ttl, on_status):
    notified = False
    retries = 0
    while True:
        remaining = max(0.0, deadline - time.monotonic())
        # Stay in the same FIFO slot during long renders. A fresh request every
        # 45 seconds would let later requests repeatedly jump ahead.
        wait = min(1800.0, remaining)
        payload = dict(owner=owner, kind=kind, ram_gb=float(ram_gb), pid=os.getpid(),
                       wait_seconds=wait, ttl_seconds=ttl)
        try:
            status, body = _post_json(f'{gate}/gate/lease/acquire', payload, timeout=wait + 40.0)
        except (error.URLError, TimeoutError, OSError, ValueError) as exc:
            # A dropped acknowledgement may mean the gate issued the ticket.
            # Never run unprotected or repeat a command after an ambiguous reply.
            if not isinstance(exc, error.URLError) or not isinstance(exc.reason, ConnectionRefusedError) or retries >= 3 or remaining < 1:
                raise RuntimeError('램크루지에 연결할 수 없어 작업을 시작하지 않았어요.') from exc
            retries += 1
            time.sleep(1)
            continue
        if status == 200 and body.get('granted') is True and isinstance(body.get('id'), str) and body['id']:
            return body
        if status != 503:
            raise RuntimeError('작업 차례를 확인하지 못해 시작하지 않았어요. 램크루지 연결을 확인해 주세요.')
        if time.monotonic() >= deadline:
            raise RuntimeError('다른 작업을 기다리는 시간이 지나 시작하지 않았어요.')
        if not notified:
            notified = True
            message = '앞선 AI 작업이 끝나길 기다리고 있어요.'
            print(message, file=sys.stderr, flush=True)
            if callable(on_status):
                on_status(message)
        time.sleep(min(1, max(0, deadline - time.monotonic())))


@contextmanager
def ram_lease(owner: str, *, kind: str = 'other', ram_gb: float = 0.0,
              wait_seconds: float = 1800.0, ttl_seconds: float = 90.0,
              gate_url: str = DEFAULT_GATE_URL, on_status=None):
    """Queue before loading weights. Verify inheritance and release in all exit paths."""
    gate = gate_url.rstrip('/')
    directory = _folder(gate)
    deadline = time.monotonic() + max(0.0, float(wait_seconds))
    if not _process_turn.acquire(timeout=max(0, float(wait_seconds))):
        raise RuntimeError('앞선 작업이 끝나지 않아 시작하지 않았어요.')
    with ExitStack() as cleanup:
        cleanup.callback(_process_turn.release)
        previous = os.environ.get(LEASE_ENV_KEY)
        if _inherited(gate, previous):
            yield {'granted': True, 'inherited': True, 'id': previous}
            return

        with _waiting(directory):
            info = _acquire(gate, owner, kind, ram_gb, deadline, float(ttl_seconds), on_status)
            token = info['id']
            stopped = threading.Event()
            lost = threading.Event()
            release_lock = threading.Lock()

            def release_once():
                with release_lock:
                    if stopped.is_set():
                        return
                    stopped.set()
                try:
                    _post_json(f'{gate}/gate/lease/release', {'id': token}, timeout=3.0)
                except (OSError, ValueError):
                    pass  # The gate also reclaims dead owners and expired tickets.

            def renew():
                interval = max(.1, min(30.0, float(info.get('ttl_seconds', ttl_seconds)) / 3))
                while not stopped.wait(interval):
                    try:
                        status, _ = _post_json(f'{gate}/gate/lease/heartbeat', {'id': token}, timeout=5.0)
                        if status == 404:
                            lost.set()
                            return
                    except (OSError, ValueError):
                        pass

            atexit.register(release_once)
            cleanup.callback(atexit.unregister, release_once)
            cleanup.callback(release_once)
            threading.Thread(target=renew, name='ram-lease-hb', daemon=True).start()
            # If an earlier owner is still computing after a service restart, or
            # the app detected a direct job, a second worker must not start yet.
            lock = cleanup.enter_context(_open_lock(directory / 'running'))
            while True:
                try:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if lost.is_set() or time.monotonic() >= deadline:
                        raise RuntimeError('먼저 시작한 작업이 있어 실행하지 않았어요.')
                    time.sleep(.15)
            if lost.is_set() or not _inherited(gate, token):
                raise RuntimeError('작업 차례가 만료돼 시작하지 않았어요.')
        os.environ[LEASE_ENV_KEY] = token
        _local.fd = lock.fileno()
        try:
            yield info
        finally:
            del _local.fd
            if previous is None:
                os.environ.pop(LEASE_ENV_KEY, None)
            else:
                os.environ[LEASE_ENV_KEY] = previous


def _run(cmd):
    # Keep the lease until the actual child has exited, even on UI cancellation.
    child = None
    pending = None

    def cancel(signum, frame):
        nonlocal pending
        pending = signum
        if child is not None and child.poll() is None:
            child.send_signal(signum)

    saved = {sig: signal.signal(sig, cancel) for sig in (signal.SIGTERM, signal.SIGINT)}
    try:
        # Keep the local permit in the direct child too. If the supervisor dies,
        # a new connected worker will still wait for this child to finish.
        fd = getattr(_local, 'fd', None)
        child = subprocess.Popen(cmd, pass_fds=() if fd is None else (fd,))
        if pending is not None:
            child.send_signal(pending)
        return child.wait()
    finally:
        for sig, handler in saved.items():
            signal.signal(sig, handler)


def main() -> int:
    parser = argparse.ArgumentParser(description='Run a heavy local AI command under a RAM Cruzy lease.')
    parser.add_argument('--owner', required=True, help='Job label, e.g. music:heartmula or video:ltx')
    parser.add_argument('--kind', choices=('video', 'audio', 'image', 'other'), default='other')
    parser.add_argument('--ram-gb', type=float, default=12.0)
    parser.add_argument('--wait-seconds', type=float, default=1800.0)
    parser.add_argument('--ttl-seconds', type=float, default=90.0)
    parser.add_argument('--gate-url', default=DEFAULT_GATE_URL)
    parser.add_argument('command', nargs=argparse.REMAINDER)
    args = parser.parse_args()
    cmd = list(args.command)
    if cmd and cmd[0] == '--':
        cmd = cmd[1:]
    if not cmd:
        parser.error('실행할 명령을 -- 뒤에 지정해 주세요.')
    os.environ['AIRAM_GATE_URL'] = args.gate_url

    def leave_queue(signum, frame):
        raise SystemExit(128 + signum)

    signal.signal(signal.SIGTERM, leave_queue)
    with ram_lease(
        args.owner,
        kind=args.kind,
        ram_gb=args.ram_gb,
        wait_seconds=args.wait_seconds,
        ttl_seconds=args.ttl_seconds,
        gate_url=args.gate_url,
    ):
        return _run(cmd)


if __name__ == '__main__':
    try:
        raise SystemExit(main())
    except (RuntimeError, OSError, ValueError) as exc:
        print(str(exc), file=sys.stderr, flush=True)
        raise SystemExit(75) from None
