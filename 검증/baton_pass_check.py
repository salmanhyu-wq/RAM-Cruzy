"""End-to-end verification for Baton-Pass mutual exclusion turn-taking between llama (example-llama) and splash (example-splash)."""
import asyncio
from contextlib import AsyncExitStack
from pathlib import Path
import socket
import sys
import time

import aiohttp
from aiohttp import web

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / '연결'))
import memory_fit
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
    assert memory_fit.FIT_GATE_VERSION >= 9

    # Shared events & call logs for mock backends
    llama_calls = []
    splash_calls = []
    splash_releases = []
    llama_started = {}
    llama_release = {}
    splash_started = {}
    splash_release = {}

    async def mock_llama_chat(request):
        body = await request.json()
        tag = body.get('tag', 'llama')
        llama_calls.append((tag, time.monotonic()))
        if tag in llama_started:
            llama_started[tag].set()
        if tag in llama_release:
            await llama_release[tag].wait()
        return web.json_response({'ok': True, 'engine': 'llama', 'tag': tag})

    async def mock_splash_chat(request):
        body = await request.json()
        tag = body.get('tag', 'splash')
        splash_calls.append((tag, time.monotonic()))
        if tag in splash_started:
            splash_started[tag].set()
        if tag in splash_release:
            await splash_release[tag].wait()
        return web.json_response({'ok': True, 'engine': 'splash', 'tag': tag})

    async def mock_splash_release(request):
        splash_releases.append(time.monotonic())
        return web.json_response({'released': True, 'weights': {'released': True}})

    async with AsyncExitStack() as stack:
        llama_app = web.Application()
        llama_app.router.add_post('/v1/chat/completions', mock_llama_chat)
        llama_internal = await start_server(llama_app, stack)

        splash_app = web.Application()
        splash_app.router.add_post('/v1/chat/completions', mock_splash_chat)
        splash_app.router.add_post('/v1/memory/release', mock_splash_release)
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

        hb_state = {
            'enabled': True,
            'critical': False,
            'warning': False,
            'ready': True,
            'llama_auto_wake': True,
            'llama_alias': 'example-llama-test',
            'llama_internal_port': llama_internal,
            'baton_pass_enabled': True,
            'baton_min_hold_seconds': 0.6,
            'llama_holding_ram': False,
            'splash_holding_ram': False,
        }

        async def heartbeat(**overrides):
            payload = {**hb_state, **overrides}
            async with client.post(f'{gate_url}/gate/fit', headers=ctrl, json=payload) as resp:
                assert resp.status == 200
                return await resp.json()

        async def wait_claim(expected_from, expected_to, timeout=4.0):
            deadline = time.monotonic() + timeout
            while time.monotonic() < deadline:
                st = await heartbeat()
                claim = st.get('baton_claim')
                if claim is not None:
                    assert claim['from'] == expected_from and claim['to'] == expected_to, claim
                    assert claim['reason'] == 'baton'
                    assert st.get('llama_wake_claim') is None
                    return claim, st
                await asyncio.sleep(0.03)
            raise AssertionError(f'Timed out waiting for baton_claim {expected_from}->{expected_to}')

        async def post_llama(tag):
            async with client.post(f'{llama_url}/v1/chat/completions', json={
                'model': 'example-llama-test', 'tag': tag, 'messages': [{'role': 'user', 'content': tag}]
            }) as resp:
                return resp.status, await resp.json()

        async def post_splash(tag):
            async with client.post(f'{gate_url}/user/v1/chat/completions', json={
                'model': 'example-splash-test', 'tag': tag, 'messages': [{'role': 'user', 'content': tag}]
            }) as resp:
                return resp.status, await resp.json()

        # Verify /gate reports the installed protocol version
        async with client.get(f'{gate_url}/gate', headers=ctrl) as resp:
            g = await resp.json()
            assert g['controls_version'] == memory_fit.FIT_GATE_VERSION

        # =====================================================================
        # S1: llama working -> splash arrives -> new llama held (anti-starvation)
        #     -> current llama finishes -> baton llama->splash -> splash succeeds
        # =====================================================================
        hb_state['llama_holding_ram'] = True
        hb_state['splash_holding_ram'] = False
        hb_state['baton_min_hold_seconds'] = 0.25
        st = await heartbeat()
        assert st['baton_pass_enabled'] is True
        assert st['baton_owner'] == 'llama'

        llama_started['s1-l1'] = asyncio.Event()
        llama_release['s1-l1'] = asyncio.Event()
        l1_task = asyncio.create_task(post_llama('s1-l1'))
        await asyncio.wait_for(llama_started['s1-l1'].wait(), timeout=2)

        # Wait past min_hold so drain barrier engages immediately when splash arrives
        await asyncio.sleep(0.3)
        s1_task = asyncio.create_task(post_splash('s1-s1'))
        await asyncio.sleep(0.08)

        st = await heartbeat()
        assert st['baton_switching_to'] == 'splash', st
        assert st['baton_claim'] is None, 'Must NOT issue baton_claim while llama is still active'
        assert st['baton_status'] != ''

        # New llama request arrives while drain barrier is active -> MUST be held!
        llama_started['s1-l2'] = asyncio.Event()
        l2_task = asyncio.create_task(post_llama('s1-l2'))
        await asyncio.sleep(0.12)
        assert not llama_started['s1-l2'].is_set(), 'Anti-starvation violated: new llama bypassed drain barrier!'

        # Finish l1 -> baton_claim llama->splash fires immediately
        llama_release['s1-l1'].set()
        assert (await l1_task)[0] == 200
        claim, st = await wait_claim('llama', 'splash')
        assert st['baton_status'] != ''

        # Complete handoff llama->splash
        hb_state['llama_holding_ram'] = False
        hb_state['splash_holding_ram'] = True
        st = await heartbeat(baton_result={'id': claim['id'], 'ready': True})
        assert st['baton_owner'] == 'splash'
        assert st['baton_switching_to'] is None

        # Splash succeeds BEFORE l2!
        status, body = await asyncio.wait_for(s1_task, timeout=3)
        assert status == 200 and body['tag'] == 's1-s1'
        assert not llama_started['s1-l2'].is_set(), 'l2 should still wait for splash->llama handoff'

        # Now splash finished -> l2 triggers splash->llama handoff -> succeeds!
        claim2, _ = await wait_claim('splash', 'llama')
        hb_state['splash_holding_ram'] = False
        hb_state['llama_holding_ram'] = True
        await heartbeat(baton_result={'id': claim2['id'], 'ready': True})
        status, body = await asyncio.wait_for(l2_task, timeout=3)
        assert status == 200 and body['tag'] == 's1-l2'

        # =====================================================================
        # S2: splash working -> llama arrives -> drains splash -> /v1/memory/release
        #     returns 200 even with a new splash queued in drain barrier -> llama succeeds
        # =====================================================================
        hb_state['llama_holding_ram'] = False
        hb_state['splash_holding_ram'] = True
        hb_state['baton_min_hold_seconds'] = 0.2
        await heartbeat()

        splash_started['s2-s1'] = asyncio.Event()
        splash_release['s2-s1'] = asyncio.Event()
        s2_s1_task = asyncio.create_task(post_splash('s2-s1'))
        await asyncio.wait_for(splash_started['s2-s1'].wait(), timeout=2)
        await asyncio.sleep(0.25)

        s2_l1_task = asyncio.create_task(post_llama('s2-l1'))
        await asyncio.sleep(0.08)
        st = await heartbeat()
        assert st['baton_switching_to'] == 'llama', st
        assert st['baton_claim'] is None

        # Queue a new splash request while drain barrier is active
        splash_started['s2-s2'] = asyncio.Event()
        s2_s2_task = asyncio.create_task(post_splash('s2-s2'))
        await asyncio.sleep(0.08)
        assert not splash_started['s2-s2'].is_set(), 'New splash request must wait behind drain barrier'

        # Finish s2-s1 -> claim splash->llama fires -> /v1/memory/release MUST return 200 (no 409 deadlock!)
        splash_release['s2-s1'].set()
        assert (await s2_s1_task)[0] == 200
        claim, _ = await wait_claim('splash', 'llama')

        async with client.post(f'{gate_url}/v1/memory/release', json={}) as rel_resp:
            assert rel_resp.status == 200, f'Expected 200 from /v1/memory/release, got {rel_resp.status} (self.jobs deadlock!)'

        hb_state['splash_holding_ram'] = False
        hb_state['llama_holding_ram'] = True
        await heartbeat(baton_result={'id': claim['id'], 'ready': True})
        status, body = await asyncio.wait_for(s2_l1_task, timeout=3)
        assert status == 200 and body['tag'] == 's2-l1'

        # Clean up s2-s2 by completing llama->splash handoff
        claim_back, _ = await wait_claim('llama', 'splash')
        hb_state['llama_holding_ram'] = False
        hb_state['splash_holding_ram'] = True
        await heartbeat(baton_result={'id': claim_back['id'], 'ready': True})
        assert (await asyncio.wait_for(s2_s2_task, timeout=3))[0] == 200

        # =====================================================================
        # S3: llama sleeping on 18080 (port listening, llama_holding_ram=False)
        #     while splash holds RAM -> llama POST triggers baton splash->llama
        #     BEFORE forwarding to 18080!
        # =====================================================================
        hb_state['llama_holding_ram'] = False
        hb_state['splash_holding_ram'] = True
        hb_state['baton_min_hold_seconds'] = 60.0
        await heartbeat()

        llama_started['s3-sleep'] = asyncio.Event()
        s3_task = asyncio.create_task(post_llama('s3-sleep'))
        claim, _ = await wait_claim('splash', 'llama')
        await asyncio.sleep(0.08)
        assert not llama_started['s3-sleep'].is_set(), 'CRITICAL: llama POST reached 18080 BEFORE splash RAM was released!'

        hb_state['splash_holding_ram'] = False
        hb_state['llama_holding_ram'] = True
        await heartbeat(baton_result={'id': claim['id'], 'ready': True})
        status, body = await asyncio.wait_for(s3_task, timeout=3)
        assert status == 200 and body['tag'] == 's3-sleep'

        # =====================================================================
        # S4: Idle instant handoff (other holds RAM, 0 active jobs, min_hold=60s
        #     -> switches immediately without waiting min_hold!)
        # =====================================================================
        hb_state['llama_holding_ram'] = True
        hb_state['splash_holding_ram'] = False
        hb_state['baton_min_hold_seconds'] = 60.0
        await heartbeat()

        t0 = time.monotonic()
        s4_task = asyncio.create_task(post_splash('s4-instant'))
        claim, _ = await wait_claim('llama', 'splash', timeout=1.5)
        elapsed = time.monotonic() - t0
        assert elapsed < 0.5, f'Idle instant handoff waited too long: {elapsed:.2f}s'
        hb_state['llama_holding_ram'] = False
        hb_state['splash_holding_ram'] = True
        await heartbeat(baton_result={'id': claim['id'], 'ready': True})
        assert (await asyncio.wait_for(s4_task, timeout=3))[0] == 200

        # =====================================================================
        # S5: Anti-ping-pong burst (active owner holds until min_hold=0.6s or idle)
        # =====================================================================
        hb_state['llama_holding_ram'] = False
        hb_state['splash_holding_ram'] = True
        hb_state['baton_min_hold_seconds'] = 0.6
        await heartbeat()
        # Switch to llama first so baton_owner_since is freshly set to now
        s5_prime = asyncio.create_task(post_llama('s5-prime'))
        c_prime, _ = await wait_claim('splash', 'llama')
        hb_state['splash_holding_ram'] = False
        hb_state['llama_holding_ram'] = True
        await heartbeat(baton_result={'id': c_prime['id'], 'ready': True})
        assert (await asyncio.wait_for(s5_prime, timeout=3))[0] == 200

        # Immediately start active llama work within min_hold window
        llama_started['s5-hold'] = asyncio.Event()
        llama_release['s5-hold'] = asyncio.Event()
        s5_hold_task = asyncio.create_task(post_llama('s5-hold'))
        await asyncio.wait_for(llama_started['s5-hold'].wait(), timeout=2)

        # Splash arrives right away while elapsed < 0.6s
        t_req = time.monotonic()
        s5_splash_task = asyncio.create_task(post_splash('s5-splash'))
        await asyncio.sleep(0.2)
        st = await heartbeat()
        assert st['baton_switching_to'] is None, f'Anti-ping-pong failed: flipped before min_hold! {st}'
        assert st['baton_claim'] is None

        # A second llama request within min_hold window is STILL allowed to run
        s5_l2_status, _ = await asyncio.wait_for(post_llama('s5-l2-in-window'), timeout=2)
        assert s5_l2_status == 200

        # Wait until min_hold (0.6s) elapses -> NOW drain barrier engages!
        while time.monotonic() - t_req < 0.72:
            await asyncio.sleep(0.05)
        st = await heartbeat()
        assert st['baton_switching_to'] == 'splash', f'Expected drain barrier after min_hold expired, got {st}'

        # Release s5-hold -> handoff completes -> splash succeeds!
        llama_release['s5-hold'].set()
        assert (await s5_hold_task)[0] == 200
        claim, _ = await wait_claim('llama', 'splash')
        hb_state['llama_holding_ram'] = False
        hb_state['splash_holding_ram'] = True
        await heartbeat(baton_result={'id': claim['id'], 'ready': True})
        assert (await asyncio.wait_for(s5_splash_task, timeout=3))[0] == 200

        # =====================================================================
        # Bonus: Client cancel mid-drain cleans up baton_switching_to cleanly
        # =====================================================================
        splash_started['cancel-s1'] = asyncio.Event()
        splash_release['cancel-s1'] = asyncio.Event()
        hb_state['baton_min_hold_seconds'] = 0.0
        await heartbeat()
        cs1 = asyncio.create_task(post_splash('cancel-s1'))
        await asyncio.wait_for(splash_started['cancel-s1'].wait(), timeout=2)
        cl1 = asyncio.create_task(post_llama('cancel-l1'))
        await asyncio.sleep(0.08)
        assert (await heartbeat())['baton_switching_to'] == 'llama'
        cl1.cancel()
        await asyncio.gather(cl1, return_exceptions=True)
        await asyncio.sleep(0.1)
        assert (await heartbeat())['baton_switching_to'] is None, 'Cancelled waiter leaked baton_switching_to!'
        splash_release['cancel-s1'].set()
        assert (await cs1)[0] == 200

        # =====================================================================
        # Bonus 2: Handoff failure (ready=False) exits cleanly with no retry storm
        # =====================================================================
        hb_state['llama_holding_ram'] = False
        hb_state['splash_holding_ram'] = True
        hb_state['baton_min_hold_seconds'] = 0.0
        await heartbeat()
        fail_task = asyncio.create_task(post_llama('fail-handoff'))
        c_fail, _ = await wait_claim('splash', 'llama')
        await heartbeat(baton_result={'id': c_fail['id'], 'ready': False})
        st_fail, body_fail = await asyncio.wait_for(fail_task, timeout=2.5)
        assert st_fail == 200 and body_fail['tag'] == 'fail-handoff'
        assert (await heartbeat())['baton_claim'] is None

        # =====================================================================
        # S6: App heartbeat dies mid-wait AND before request -> zero deadlock!
        # =====================================================================
        hb_state['llama_holding_ram'] = False
        hb_state['splash_holding_ram'] = True
        hb_state['baton_min_hold_seconds'] = 0.0
        await heartbeat()

        # Start llama request that triggers baton_claim, then STOP sending heartbeats (app dies!)
        s6_mid_task = asyncio.create_task(post_llama('s6-app-dies-mid-wait'))
        _, _ = await wait_claim('splash', 'llama')
        # Simulate app crash: send NO more heartbeats and wait for HEARTBEAT_SECONDS (1.0s) to expire
        status, body = await asyncio.wait_for(s6_mid_task, timeout=3.5)
        assert status == 200 and body['tag'] == 's6-app-dies-mid-wait'

        # Now app is already dead -> subsequent requests on BOTH sides pass straight through with zero blocking
        t_dead = time.monotonic()
        st_l, _ = await asyncio.wait_for(post_llama('s6-after-dead-llama'), timeout=2)
        st_s, _ = await asyncio.wait_for(post_splash('s6-after-dead-splash'), timeout=2)
        assert st_l == 200 and st_s == 200
        assert time.monotonic() - t_dead < 1.0

    print('큰 모델 자동 교대 검증 통과: S1(기아방지) · S2(스플래시 드레인+409무교착) · S3(절전 선교대) · S4(유휴 즉시교대) · S5(핑퐁방지) · 취소/실패정리 · S6(앱종료 무중단)')


if __name__ == '__main__':
    asyncio.run(run())
