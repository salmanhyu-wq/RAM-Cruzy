"""Adversarial verification for External Heavy-Job Lease traffic control in RAM Cruzy."""
import asyncio
from contextlib import AsyncExitStack
import os
from pathlib import Path
import socket
import subprocess
import sys
import threading
import time

import aiohttp
from aiohttp import web

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / '연결'))
import memory_fit
import ram_lease
import splash_gate


def free_port():
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(('127.0.0.1', 0))
        return s.getsockname()[1]


async def start_server(app, stack, port=0):
    runner = web.AppRunner(app, handler_cancellation=True)
    await runner.setup()
    stack.push_async_callback(runner.cleanup)
    site = web.TCPSite(runner, '127.0.0.1', port)
    await site.start()
    return runner.addresses[0][1]


async def run():
    memory_fit.HEARTBEAT_SECONDS = 1.0
    memory_fit.LEASE_MIN_TTL = 0.25
    memory_fit.LEASE_DEFAULT_TTL = 2.0

    llama_calls = []
    splash_calls = []
    llama_started = {}
    llama_release = {}

    async def mock_llama(req):
        body = await req.json()
        tag = body.get('tag', 'llama')
        llama_calls.append(tag)
        if tag in llama_started:
            llama_started[tag].set()
        if tag in llama_release:
            await llama_release[tag].wait()
        return web.json_response({'ok': True, 'tag': tag})

    async def mock_splash(req):
        body = await req.json()
        tag = body.get('tag', 'splash')
        splash_calls.append(tag)
        return web.json_response({'ok': True, 'tag': tag})

    async with AsyncExitStack() as stack:
        llama_app = web.Application()
        llama_app.router.add_post('/v1/chat/completions', mock_llama)
        llama_internal = await start_server(llama_app, stack)

        splash_app = web.Application()
        splash_app.router.add_post('/v1/chat/completions', mock_splash)
        splash_internal = await start_server(splash_app, stack)

        gate_port = free_port()
        llama_public = free_port()
        splash_gate.PORT = gate_port
        splash_gate.UPSTREAM = f'http://127.0.0.1:{splash_internal}'

        app = splash_gate.make_app(sync_profiles=False, comfy_port=None, llama_port=llama_public)
        runner = web.AppRunner(app, handler_cancellation=True)
        await runner.setup()
        stack.push_async_callback(runner.cleanup)
        await web.TCPSite(runner, '127.0.0.1', gate_port).start()
        await web.TCPSite(runner, '127.0.0.1', llama_public).start()

        client = await stack.enter_async_context(aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=15)))
        ctrl = {'X-AIRAM-Control': '1', 'Content-Type': 'application/json'}
        gate_url = f'http://127.0.0.1:{gate_port}'
        llama_url = f'http://127.0.0.1:{llama_public}'
        gb = 1 << 30

        hb = {
            'enabled': True,
            'coordination_version': 1,
            'critical': False,
            'warning': False,
            'ready': True,
            'free_bytes': 12 * gb,
            'reserve_bytes': 6 * gb,
            'llama_auto_wake': True,
            'llama_alias': 'example-llama-test',
            'llama_internal_port': llama_internal,
            'baton_pass_enabled': True,
            'baton_min_hold_seconds': 0.2,
            'llama_holding_ram': True,
            'splash_holding_ram': False,
        }

        async def pulse(**over):
            async with client.post(f'{gate_url}/gate/fit', headers=ctrl, json={**hb, **over}) as r:
                assert r.status == 200
                return await r.json()

        async def post_llama(tag):
            async with client.post(f'{llama_url}/v1/chat/completions', json={
                'model': 'example-llama-test', 'tag': tag, 'messages': [{'role': 'user', 'content': tag}]
            }) as r:
                return r.status, await r.json()

        async def post_splash(tag):
            async with client.post(f'{gate_url}/user/v1/chat/completions', json={
                'model': 'example-splash-test', 'tag': tag, 'messages': [{'role': 'user', 'content': tag}]
            }) as r:
                return r.status, await r.json()

        # ------------------------------------------------------------------
        # L1 & L2: Active llama #1 (360 ATM pattern) -> music lease arrives ->
        #          llama #2 arrives behind music lease (FIFO anti-starvation) ->
        #          #1 finishes -> gate emits lease makeRoom claim with llama
        #          NOT blocked in protected_routes -> app evicts llama ->
        #          music lease granted -> #2 & splash HELD until release!
        # ------------------------------------------------------------------
        await pulse()
        llama_started['l1'] = asyncio.Event()
        llama_release['l1'] = asyncio.Event()
        t_l1 = asyncio.create_task(post_llama('l1'))
        await asyncio.wait_for(llama_started['l1'].wait(), 2)

        t_lease = asyncio.create_task(client.post(
            f'{gate_url}/gate/lease/acquire', headers=ctrl,
            json={'owner': 'music:heartmula', 'kind': 'audio', 'ram_gb': 10, 'pid': os.getpid(), 'wait_seconds': 5, 'ttl_seconds': 5}
        ))
        await asyncio.sleep(0.06)

        # llama #2 arrives AFTER music lease -> MUST wait behind music lease
        llama_started['l2'] = asyncio.Event()
        t_l2 = asyncio.create_task(post_llama('l2'))
        await asyncio.sleep(0.06)
        assert not llama_started['l2'].is_set(), 'FIFO violated: llama #2 jumped ahead of queued music lease!'

        # Finish llama #1 -> gate grants preparing lease & emits eviction claim
        llama_release['l1'].set()
        assert (await t_l1)[0] == 200

        claim = None
        for _ in range(40):
            st = await pulse()
            if st.get('claim') and st['claim'].get('reason') == 'lease':
                claim = st['claim']
                assert claim['provider'] == 'external'
                assert claim['ram_bytes'] == 10 * gb
                assert 'llama' not in st['protected_routes'], f'llama stuck in protected_routes during lease prep: {st["protected_routes"]}'
                assert st['heavy_busy'] is True
                break
            await asyncio.sleep(0.03)
        assert claim is not None, 'Gate did not request makeRoom eviction for music lease when RAM tight!'

        # App finishes reclaiming idle llama-server
        hb['llama_holding_ram'] = False
        hb['free_bytes'] = 50 * gb
        await pulse(result={'id': claim['id'], 'changed': True})

        resp_lease = await asyncio.wait_for(t_lease, 3)
        assert resp_lease.status == 200
        lease_body = await resp_lease.json()
        assert lease_body['granted'] is True and lease_body['evicted'] is True
        lease_id = lease_body['id']

        # While music lease is held, BOTH llama #2 and a new splash request MUST stay blocked!
        t_s1 = asyncio.create_task(post_splash('s1'))
        await asyncio.sleep(0.15)
        assert not llama_started['l2'].is_set(), 'COLLISION: llama #2 ran while music lease was held!'
        assert 's1' not in splash_calls, 'COLLISION: splash ran while music lease was held!'

        # Heartbeat works
        async with client.post(f'{gate_url}/gate/lease/heartbeat', headers=ctrl, json={'id': lease_id, 'ttl_seconds': 5}) as hr:
            assert hr.status == 200 and (await hr.json())['ok'] is True

        # Release lease -> llama #2 and splash both drain cleanly!
        async with client.post(f'{gate_url}/gate/lease/release', headers=ctrl, json={'id': lease_id}) as rr:
            assert rr.status == 200 and (await rr.json())['released'] is True

        assert (await asyncio.wait_for(t_l2, 3))[0] == 200
        # Handle baton handoff for splash if needed
        for _ in range(30):
            if t_s1.done():
                break
            st = await pulse()
            if st.get('baton_claim'):
                hb['llama_holding_ram'] = False
                hb['splash_holding_ram'] = True
                await pulse(baton_result={'id': st['baton_claim']['id'], 'ready': True})
            await asyncio.sleep(0.03)
        assert (await asyncio.wait_for(t_s1, 3))[0] == 200

        # ------------------------------------------------------------------
        # L3: Dead PID auto-reap (process crash never deadlocks the gate!)
        # ------------------------------------------------------------------
        hb['llama_holding_ram'] = False
        hb['splash_holding_ram'] = False
        hb['free_bytes'] = 50 * gb
        await pulse()

        short_proc = subprocess.Popen(['/usr/bin/true'])
        short_proc.wait()
        dead_pid = short_proc.pid

        async with client.post(
            f'{gate_url}/gate/lease/acquire', headers=ctrl,
            json={'owner': 'video:crashed', 'kind': 'video', 'ram_gb': 10, 'pid': dead_pid, 'wait_seconds': 3, 'ttl_seconds': 60}
        ) as r_dead:
            assert r_dead.status == 200
            dead_body = await r_dead.json()
            assert dead_body['granted'] is True

        # Next llama request immediately prunes dead PID lease and succeeds!
        st_after_dead, _ = await asyncio.wait_for(post_llama('after-dead-pid'), 2)
        assert st_after_dead == 200

        # ------------------------------------------------------------------
        # L4: TTL expiry auto-release
        # ------------------------------------------------------------------
        async with client.post(
            f'{gate_url}/gate/lease/acquire', headers=ctrl,
            json={'owner': 'video:ttl', 'kind': 'video', 'ram_gb': 10, 'pid': os.getpid(), 'wait_seconds': 3, 'ttl_seconds': 0.3}
        ) as r_ttl:
            assert r_ttl.status == 200
        t_after_ttl = asyncio.create_task(post_llama('after-ttl'))
        await asyncio.sleep(0.1)
        assert not t_after_ttl.done()
        assert (await asyncio.wait_for(t_after_ttl, 2))[0] == 200

        # ------------------------------------------------------------------
        # L5: ram_lease.py client + nested re-entrancy (no self-deadlock!)
        # ------------------------------------------------------------------
        nested_ok = []
        def run_client():
            with ram_lease.ram_lease('music:outer', kind='audio', ram_gb=8, gate_url=gate_url, ttl_seconds=2) as outer:
                assert outer.get('granted') is True
                with ram_lease.ram_lease('music:inner', kind='audio', ram_gb=8, gate_url=gate_url, ttl_seconds=2) as inner:
                    assert inner.get('inherited') is True
                    nested_ok.append(True)
        th = threading.Thread(target=run_client)
        th.start()
        while th.is_alive():
            await asyncio.sleep(0.05)
        th.join(timeout=5)
        assert nested_ok == [True]

        # ------------------------------------------------------------------
        # L6: App heartbeat dies -> active external lease STILL protects!
        # ------------------------------------------------------------------
        await asyncio.sleep(1.15)  # expire app heartbeat (HEARTBEAT_SECONDS=1.0)
        async with client.post(
            f'{gate_url}/gate/lease/acquire', headers=ctrl,
            json={'owner': 'video:headless', 'kind': 'video', 'ram_gb': 40, 'pid': os.getpid(), 'wait_seconds': 3, 'ttl_seconds': 5}
        ) as r_hl:
            assert r_hl.status == 200
            hl_id = (await r_hl.json())['id']
        llama_started['headless-l'] = asyncio.Event()
        t_hl = asyncio.create_task(post_llama('headless-l'))
        await asyncio.sleep(0.12)
        assert not llama_started['headless-l'].is_set(), 'Headless lease failed to block llama!'
        async with client.post(f'{gate_url}/gate/lease/release', headers=ctrl, json={'id': hl_id}) as rr2:
            assert rr2.status == 200
        assert (await asyncio.wait_for(t_hl, 3))[0] == 200

    print('외부 중량 작업 통행증(Lease) 검증 통과: L1/L2(TOCTOU차단·FIFO·사전회수) · L3(죽은PID자동회수) · L4(TTL만료) · L5(중첩재진입무교착) · L6(앱꺼짐보호)')


if __name__ == '__main__':
    asyncio.run(run())
