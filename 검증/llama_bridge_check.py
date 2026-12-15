"""Verify llama.cpp bridge inside splash_gate: auto-wake when app ON, direct pass-through when app OFF."""
from unittest.mock import patch
import asyncio
from pathlib import Path
import socket
import sys

import aiohttp
from aiohttp import web

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / '연결'))
import memory_fit
import splash_gate


def free_port():
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(('127.0.0.1', 0))
        return s.getsockname()[1]


async def run():
    gate_port = free_port()
    llama_public = free_port()
    llama_internal = free_port()

    splash_gate.PORT = gate_port
    memory_fit.HEARTBEAT_SECONDS = 1.0

    with patch.dict(memory_fit.DEFAULT_PORTS, {'mlxStudio': llama_public}):
        app = splash_gate.make_app(sync_profiles=False, comfy_port=None, llama_port=llama_public)
    runner = web.AppRunner(app)
    await runner.setup()

    site_gate = web.TCPSite(runner, '127.0.0.1', gate_port)
    site_llama = web.TCPSite(runner, '127.0.0.1', llama_public)
    await site_gate.start()
    await site_llama.start()

    mock_runner = None
    try:
        async with aiohttp.ClientSession() as client:
            ctrl_headers = {'X-AIRAM-Control': '1', 'Content-Type': 'application/json'}

            # 1. App heartbeat ON with llama_auto_wake=True
            async with client.post(f'http://127.0.0.1:{gate_port}/gate/fit', headers=ctrl_headers, json={
                'enabled': True, 'critical': False, 'warning': False, 'ready': True,
                'llama_auto_wake': True, 'llama_alias': 'example-llama-test', 'llama_internal_port': llama_internal,
            }) as resp:
                assert resp.status == 200
                state = await resp.json()
                assert state['llama_port'] == llama_public
                assert state['llama_internal_port'] == llama_internal
                assert state['llama_auto_wake'] is True

            # 2. GET /v1/models while upstream stopped -> synthetic 200 without waking
            async with client.get(f'http://127.0.0.1:{llama_public}/v1/models') as resp:
                assert resp.status == 200
                data = await resp.json()
                assert data['data'][0]['id'] == 'example-llama-test'

            async with client.get(f'http://127.0.0.1:{gate_port}/fit/mlxStudio/v1/models') as resp:
                assert resp.status == 503, 'MLX Studio 주소에서 llama.cpp 모델을 노출하면 안 됩니다'

            # 3. POST /v1/chat/completions while stopped -> held until app claims and starts upstream
            async def send_chat():
                async with client.post(f'http://127.0.0.1:{llama_public}/v1/chat/completions', json={
                    'model': 'example-llama-test', 'messages': [{'role': 'user', 'content': '안녕'}]
                }) as resp:
                    return resp.status, await resp.json()

            chat_task = asyncio.create_task(send_chat())
            await asyncio.sleep(0.15)

            # App polls /gate/fit and receives llama_wake_claim
            async with client.post(f'http://127.0.0.1:{gate_port}/gate/fit', headers=ctrl_headers, json={
                'enabled': True, 'critical': False, 'warning': False, 'ready': True,
                'llama_auto_wake': True, 'llama_alias': 'example-llama-test', 'llama_internal_port': llama_internal,
            }) as resp:
                state = await resp.json()
                claim = state.get('llama_wake_claim')
                assert claim is not None and claim['reason'] == 'wake'
                assert state['llama_pending_wake'] == 1

            # Start mock llama-server on llama_internal
            mock_app = web.Application()
            async def mock_chat(req):
                body = await req.json()
                return web.json_response({'ok': True, 'model': body.get('model'), 'via': 'mock-llama'})
            mock_app.router.add_post('/v1/chat/completions', mock_chat)
            mock_runner = web.AppRunner(mock_app)
            await mock_runner.setup()
            await web.TCPSite(mock_runner, '127.0.0.1', llama_internal).start()

            # App reports wake ready -> held POST immediately completes!
            async with client.post(f'http://127.0.0.1:{gate_port}/gate/fit', headers=ctrl_headers, json={
                'enabled': True, 'critical': False, 'warning': False, 'ready': True,
                'llama_auto_wake': True, 'llama_alias': 'example-llama-test', 'llama_internal_port': llama_internal,
                'llama_wake_result': {'id': claim['id'], 'ready': True},
            }) as resp:
                assert resp.status == 200

            status, payload = await asyncio.wait_for(chat_task, timeout=5)
            assert status == 200 and payload['ok'] is True and payload['via'] == 'mock-llama'

            # 4. App OFF (wait > HEARTBEAT_SECONDS) -> direct pass-through still succeeds!
            await asyncio.sleep(1.2)
            async with client.post(f'http://127.0.0.1:{llama_public}/v1/chat/completions', json={
                'model': 'example-llama-test', 'messages': [{'role': 'user', 'content': '앱꺼짐직통'}]
            }) as resp:
                assert resp.status == 200
                payload = await resp.json()
                assert payload['ok'] is True

            # 5. App OFF and upstream down -> clean 503 immediately (no hanging)
            await mock_runner.cleanup()
            mock_runner = None
            async with client.post(f'http://127.0.0.1:{llama_public}/v1/chat/completions', json={
                'model': 'example-llama-test', 'messages': [{'role': 'user', 'content': '서버꺼짐'}]
            }) as resp:
                assert resp.status == 503

        print('라마 브리지 검증 통과: 자동 깨우기(앱 켜짐) · 무중단 직통 전달(앱 꺼짐) · 오프라인 503 확인')
    finally:
        if mock_runner is not None:
            await mock_runner.cleanup()
        await runner.cleanup()


if __name__ == '__main__':
    asyncio.run(run())
