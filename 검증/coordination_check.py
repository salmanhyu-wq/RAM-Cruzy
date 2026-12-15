"""Exercise the actual loopback bridge with three simulated backends, no model launches."""
import asyncio
from contextlib import AsyncExitStack
import aiohttp
from aiohttp import web
from memory_fit_check import gate, listener, serve, memory_fit


async def run():
    async with AsyncExitStack() as stack:
        calls = []
        finished = asyncio.Event()
        release_video = asyncio.Event()
        started = asyncio.Event()
        async def render(req):
            payload = await req.json()
            calls.append(payload['model'])
            if payload['model'] == 'movie':
                started.set()
                await release_video.wait()
            return web.json_response({'ok': True, 'prompt_id': 'submitted'})
        async def queue(req):
            return web.json_response({'queue_pending': [], 'queue_running': [] if finished.is_set() else [[1, 'job']]})
        async def health(req):
            return web.json_response({'ok': True})
        backend = web.Application()
        backend.router.add_get('/queue', queue)
        backend.router.add_get('/health', health)
        backend.router.add_post('/{path:.*}', render)
        service = await serve(backend, stack)
        ports = {p: service for p in ('mlxServe', 'comfy', 'lmStudio')}
        sockets = [listener(stack) for _ in range(3)]
        gate.PORT, comfy, llama = [sock.getsockname()[1] for sock in sockets]
        gate.UPSTREAM = f'http://127.0.0.1:{service}'
        app = gate.make_app(comfy_port=comfy, llama_port=llama)
        runner = web.AppRunner(app, handler_cancellation=True)
        await runner.setup()
        stack.push_async_callback(runner.cleanup)
        for sock in sockets:
            await web.SockSite(runner, sock).start()
        client = await stack.enter_async_context(aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=9)))
        base = f'http://127.0.0.1:{gate.PORT}'
        header = {'X-AIRAM-Control': '1'}
        async def pulse(**options):
            body = dict(enabled=True, coordination_version=1, ports=ports, llama_internal_port=service, **options)
            async with client.post(base+'/gate/fit', json=body, headers=header) as response:
                assert response.status == 200
                return await response.json()

        async def state():
            async with client.get(base+'/gate/fit', headers=header) as response:
                return await response.json()

        async def wait_for(count):
            async with asyncio.timeout(3):
                while (await state())['coordination_waiting'] != count:
                    await asyncio.sleep(.02)

        async def send(path, name):
            async with client.post(path, json={'model': name, 'messages': [{'role':'user','content':'ignored'}]}) as response:
                assert response.status == 200, (response.status, await response.text())
                return await response.json()

        video = base + '/fit/mlxServe/v1/video/generations'
        chat = f'http://127.0.0.1:{llama}/v1/chat/completions'
        picture = f'http://127.0.0.1:{comfy}/prompt'
        await pulse()
        first = asyncio.create_task(send(video, 'movie'))
        await asyncio.wait_for(started.wait(), 3)
        second = asyncio.create_task(send(picture, 'picture'))
        await wait_for(1)
        third = asyncio.create_task(send(chat, 'text'))
        await wait_for(2)
        assert set((await state())['protected_routes']) >= {'comfy', 'llama', 'mlxServe'}
        async with client.get(base + '/fit/mlxServe/health') as r:
            assert r.status == 200 and calls == ['movie']
        release_video.set()
        await first
        assert (await second)['prompt_id'] == 'submitted'
        await asyncio.sleep(.2)
        assert calls == ['movie','picture'] and not third.done()
        finished.set()
        await third
        assert calls == ['movie','picture','text']

        await pulse(video_busy=True)
        pending = asyncio.create_task(send(base + '/user/v1/chat/completions', 'cancel'))
        await wait_for(1)
        pending.cancel()
        await asyncio.gather(pending, return_exceptions=True)
        await wait_for(0)
        retry = asyncio.create_task(send(base + '/user/v1/chat/completions', 'next'))
        await wait_for(1)
        await pulse()
        await retry
        assert calls == ['movie','picture','text','next']

        gb = 1 << 30
        info = dict(peaks={'mlxServe:known': 12*gb}, free_bytes=10*gb, reserve_bytes=4*gb)
        await pulse(**info)
        task = asyncio.create_task(send(video, 'known'))
        async with asyncio.timeout(3):
            while not (claim := (await pulse(ready=True, **info))['claim']):
                await asyncio.sleep(.02)
        assert claim['reason'] == 'estimate' and 'known' not in calls
        await pulse(result={'id':claim['id'], 'changed':False}, **info)
        await task
        await pulse(loaded_bytes={'mlxServe:known': 10*gb}, **info)
        await send(video,'known')
        assert calls.count('known') == 2
        assert not (await state())['held'] and not (await state())['coordination_waiting']

    # Multiple chats stay parallel, with FIFO handoff once a different request waits.
    fit = memory_fit.MemoryFit(9001, 9002, 9003)
    assert fit.comfy_model_name(b'{"prompt":{"a":{"inputs":{"ckpt_name":"models/Test.safetensors","text":"ignore"}}}}') == 'Test.safetensors'
    assert not fit.comfy_model_name(b'{"prompt":{"a":{"inputs":{"text":"do not store"}}}}')
    fit.update({'enabled':True, 'coordination_version':1})
    order = []
    async def ticket(key):
        async with fit.ordered_turn(key):
            order.append(key)
    async with fit.ordered_turn('llama'):
        await asyncio.wait_for(ticket('llama'), 1)
        waiting = [asyncio.create_task(ticket(key)) for key in ('comfy','llama')]
        await asyncio.sleep(.03)
        assert len(fit.turn_queue) == 2
    await asyncio.gather(*waiting)
    assert order == ['llama','comfy','llama'] and not fit.running_turns and not fit.turn_queue
    print('영상·그림·대화 순서, 접수 뒤 실제 완료, 대기 취소, 상태 조회, 학습 예산, 중복 제출 방지 통과')


if __name__ == '__main__':
    asyncio.run(run())
