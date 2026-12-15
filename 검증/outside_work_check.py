"""Use a real macOS child process, a disposable relay and an in-memory fake model."""
import asyncio
from contextlib import AsyncExitStack
import os
from pathlib import Path
import sys
import tempfile

import aiohttp
from aiohttp import web
from memory_fit_check import gate, listener, serve


async def run(binary):
    async with AsyncExitStack() as stack:
        received = []

        async def render(req):
            received.append((await req.json())['model'])
            return web.json_response({'ok': True})

        backend = web.Application()
        backend.router.add_post('/v1/images/generations', render)
        service = await serve(backend, stack)
        sock = listener(stack)
        gate.PORT = sock.getsockname()[1]
        gate.UPSTREAM = f'http://127.0.0.1:{service}'
        await serve(gate.make_app(sync_profiles=False), stack, sock)
        base = f'http://127.0.0.1:{gate.PORT}'
        client = await stack.enter_async_context(aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=12)))

        async def state():
            async with client.get(base+'/gate/fit', headers={'X-AIRAM-Control': '1'}) as response:
                response.raise_for_status()
                return await response.json()

        async def send():
            async with client.post(base+'/fit/mlxServe/v1/images/generations', json={'model': 'test'}) as response:
                response.raise_for_status()
                assert await response.json() == {'ok': True}

        async def close(process):
            if not process.stdin.is_closing():
                process.stdin.close()
            await process.wait()

        async def spawn(*args, **options):
            process = await asyncio.create_subprocess_exec(
                *args, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, **options)
            stack.push_async_callback(close, process)
            return process

        async def expect(process, marker):
            async with asyncio.timeout(10):
                while line := await process.stdout.readline():
                    if line.strip() == marker:
                        return
            raise AssertionError((marker, 'early exit', await process.wait()))

        # A local module takes precedence. -S avoids importing installed AI packages.
        folder = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        package = folder / 'mlx_lm'
        package.mkdir()
        (package / '__init__.py').write_text('')
        (package / 'convert.py').write_text('print("waiting", flush=True)\ninput()\n')
        worker = await spawn(sys.executable, '-B', '-S', '-m', 'mlx_lm.convert',
                             cwd=folder, env={'PATH': os.defpath})
        await expect(worker, b'waiting')
        check = await spawn(str(binary), '-port.splash', str(gate.PORT), '-port.mlxServe', str(service),
                            '-port.comfy', str(service),
                            '-RAMCruzyLanguage', os.environ.get('AIRAM_TEST_LANGUAGE', 'ko'), env=dict(os.environ, AIRAM_TEST_WORKER=str(worker.pid)))
        await expect(check, b'DETECTED')
        assert (await state())['heavy_busy']
        request = asyncio.create_task(send())
        async with asyncio.timeout(4):
            while (await state())['coordination_waiting'] != 1:
                await asyncio.sleep(.03)
        check.stdin.write(b'queue\n')
        await expect(check, b'HELD')
        assert worker.returncode is None and not received and not request.done()
        worker.stdin.write(b'finish\n')
        assert await worker.wait() == 0
        check.stdin.write(b'done\n')
        await expect(check, b'RELEASED')
        await request
        final = await state()
        assert received == ['test'] and not final['heavy_busy'] and not final['coordination_waiting']
        print('별도 실행한 시험 명령 감지 → 중계 대기 → 종료 후 한 번만 실행 통과')
        check.stdin.write(b'burst\n')
        await expect(check, b'BURST')
        assert (await state())['heavy_busy']
        waiting = asyncio.create_task(send())
        async with asyncio.timeout(4):
            while (await state())['coordination_waiting'] != 1:
                await asyncio.sleep(.03)
        assert received == ['test'] and not waiting.done()
        check.stdin.write(b'resume\n')
        await expect(check, b'RESUMED')
        await waiting
        assert await check.wait() == 0
        final = await state()
        assert received == ['test', 'test'] and not final['heavy_busy'] and not final['coordination_waiting']
        print('미등록 앱 램 급증 → 새 요청 대기 → 급증 종료 후 한 번만 실행 통과')


if __name__ == '__main__':
    asyncio.run(run(Path(sys.argv[1]).resolve(strict=True)))
