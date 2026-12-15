"""Exercise the command wrapper, child processes and a disposable loopback relay, never a model."""
import asyncio
from contextlib import AsyncExitStack
import os
from pathlib import Path
import sys
import tempfile

import aiohttp
from memory_fit_check import ROOT, gate, listener, serve

CLIENT = ROOT / "연결" / "ram_lease.py"
WORKER = """import os, sys, time
from pathlib import Path
sys.path.insert(0, str(Path(__file__).parent))
from ram_lease import ram_lease
def record(label):
    with open('events.txt', 'a') as f:
        print(sys.argv[1], label, file=f, flush=True)
with ram_lease('child') as inherited:
    assert inherited['inherited']
    record('start')
    time.sleep(.32)
    record('end')
if sys.argv[1] == 'error':
    sys.exit(7)
"""


async def run():
    async with AsyncExitStack() as stack:
        sock = listener(stack)
        gate.PORT = sock.getsockname()[1]
        await serve(gate.make_app(sync_profiles=False), stack, sock)
        base = f'http://127.0.0.1:{gate.PORT}'
        temp = Path(stack.enter_context(tempfile.TemporaryDirectory(prefix='ram permit ')))
        (temp / 'fixture.py').write_text(WORKER)
        (temp / 'ram_lease.py').write_bytes(CLIENT.read_bytes())
        client = await stack.enter_async_context(aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=8)))

        async def state():
            async with client.get(base+'/gate/lease', headers={'X-AIRAM-Control': '1'}) as reply:
                reply.raise_for_status()
                return await reply.json()

        async def empty():
            async with asyncio.timeout(4):
                while True:
                    result = await state()
                    if not result['leases'] and not result['waiting']:
                        return
                    await asyncio.sleep(.05)

        async def call(*args, **env):
            child = await asyncio.create_subprocess_exec(*args, cwd=temp, env=dict(os.environ, **env))
            async with asyncio.timeout(25):
                return await child.wait()

        cmd = [sys.executable, '-B', str(CLIENT), '--owner', 'fixture', '--wait-seconds', '4',
               '--', sys.executable, '-B', 'fixture.py']
        # Independent clients must serialize even if they start together.
        a, b = await asyncio.gather(*(call(*cmd, owner, AIRAM_GATE_URL=base) for owner in ('a','b')))
        assert (a,b) == (0,0)
        await empty()
        lines = (temp/'events.txt').read_text().splitlines()
        assert lines in (['a start','a end','b start','b end'], ['b start','b end','a start','a end'])
        # A stale environment value cannot grant a turn, and a failed job must return it.
        assert await call(*cmd, 'error', AIRAM_GATE_URL=base, AIRAM_LEASE_HELD='expired') == 7
        await empty()
        assert await call(*cmd, 'next', AIRAM_GATE_URL=base) == 0
        await empty()
        events = (temp/'events.txt').read_text().splitlines()
        assert events[-4:] == ['error start', 'error end', 'next start', 'next end'], events
        # A reachable older endpoint cannot silently launch the actual command.
        from aiohttp import web
        old = await serve(web.Application(), stack)
        assert await call(*cmd, 'unprotected', AIRAM_GATE_URL=f'http://127.0.0.1:{old}') == 75
        assert events == (temp/'events.txt').read_text().splitlines()
        print('만료된 값 재검증·자식의 중복 발급 방지·오류 후 반납·연결 미지원 시 실행 차단 통과')


if __name__ == '__main__':
    asyncio.run(run())
