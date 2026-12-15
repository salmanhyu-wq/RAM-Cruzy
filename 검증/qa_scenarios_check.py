"""Stress-test the local queue without connecting to a live model."""
import asyncio
from contextlib import AsyncExitStack
from pathlib import Path
import re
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


async def start_mock(app, stack, port=0):
    runner = web.AppRunner(app, handler_cancellation=True)
    await runner.setup()
    stack.push_async_callback(runner.cleanup)
    site = web.TCPSite(runner, '127.0.0.1', port)
    await site.start()
    return runner, runner.addresses[0][1]


async def run_adversarial_e2e():
    failures = []
    memory_fit.HEARTBEAT_SECONDS = 0.8
    assert memory_fit.FIT_GATE_VERSION >= 9, f'Expected FIT_GATE_VERSION>=9, got {memory_fit.FIT_GATE_VERSION}'

    async with AsyncExitStack() as stack:
        # Shared mock state
        state = {
            'llama_active': 0,
            'splash_active': 0,
            'llama_ram': False,
            'splash_ram': False,
            'overlaps': [],
            'oom_violations': [],
            'llama_delay': 0.05,
            'splash_delay': 0.05,
            'llama_started': {},
            'llama_release': {},
            'splash_started': {},
            'splash_release': {},
            'splash_release_calls': 0,
        }

        async def mock_llama_chat(request):
            body = await request.json()
            tag = body.get('tag', 'l')
            if state['splash_active'] > 0:
                state['overlaps'].append(f'llama:{tag} started while splash_active={state["splash_active"]}')
            if state['splash_ram']:
                state['oom_violations'].append(f'llama:{tag} started while splash_ram=True')
            state['llama_active'] += 1
            state['llama_ram'] = True
            try:
                if tag in state['llama_started']:
                    state['llama_started'][tag].set()
                if tag in state['llama_release']:
                    await state['llama_release'][tag].wait()
                else:
                    await asyncio.sleep(state['llama_delay'])
                if body.get('stream'):
                    resp = web.StreamResponse(headers={'Content-Type': 'text/event-stream'})
                    await resp.prepare(request)
                    await resp.write(b'data: {"choices":[{"finish_reason":"stop"}],"usage":{"completion_tokens":3}}\n\n')
                    await resp.write(b'data: [DONE]\n\n')
                    await resp.write_eof()
                    return resp
                return web.json_response({'ok': True, 'engine': 'llama', 'tag': tag})
            finally:
                state['llama_active'] -= 1

        async def mock_splash_chat(request):
            body = await request.json()
            tag = body.get('tag', 's')
            if state['llama_active'] > 0:
                state['overlaps'].append(f'splash:{tag} started while llama_active={state["llama_active"]}')
            if state['llama_ram']:
                state['oom_violations'].append(f'splash:{tag} started while llama_ram=True')
            state['splash_active'] += 1
            state['splash_ram'] = True
            try:
                if tag in state['splash_started']:
                    state['splash_started'][tag].set()
                if tag in state['splash_release']:
                    await state['splash_release'][tag].wait()
                else:
                    await asyncio.sleep(state['splash_delay'])
                if body.get('stream'):
                    resp = web.StreamResponse(headers={'Content-Type': 'text/event-stream'})
                    await resp.prepare(request)
                    await resp.write(b'data: {"choices":[{"finish_reason":"stop"}],"usage":{"completion_tokens":3}}\n\n')
                    await resp.write(b'data: [DONE]\n\n')
                    await resp.write_eof()
                    return resp
                return web.json_response({'ok': True, 'engine': 'splash', 'tag': tag})
            finally:
                state['splash_active'] -= 1

        async def mock_splash_release(request):
            state['splash_release_calls'] += 1
            state['splash_ram'] = False
            return web.json_response({'released': True, 'weights': {'released': True}})

        llama_app = web.Application()
        llama_app.router.add_post('/v1/chat/completions', mock_llama_chat)
        llama_internal_port = free_port()
        llama_runner_box = {'runner': None}

        async def start_llama_upstream():
            if llama_runner_box['runner'] is not None:
                return
            r = web.AppRunner(llama_app, handler_cancellation=True)
            await r.setup()
            await web.TCPSite(r, '127.0.0.1', llama_internal_port).start()
            llama_runner_box['runner'] = r

        async def stop_llama_upstream():
            r = llama_runner_box['runner']
            if r is not None:
                await r.cleanup()
                llama_runner_box['runner'] = None
            state['llama_ram'] = False

        stack.push_async_callback(stop_llama_upstream)

        splash_app = web.Application()
        splash_app.router.add_post('/v1/chat/completions', mock_splash_chat)
        splash_app.router.add_post('/v1/memory/release', mock_splash_release)
        _, splash_internal_port = await start_mock(splash_app, stack)

        gate_port = free_port()
        llama_public = free_port()
        splash_gate.PORT = gate_port
        splash_gate.UPSTREAM = f'http://127.0.0.1:{splash_internal_port}'

        app = splash_gate.make_app(sync_profiles=False, comfy_port=None, llama_port=llama_public)
        gate_runner = web.AppRunner(app, handler_cancellation=True)
        await gate_runner.setup()
        stack.push_async_callback(gate_runner.cleanup)
        await web.TCPSite(gate_runner, '127.0.0.1', gate_port).start()
        await web.TCPSite(gate_runner, '127.0.0.1', llama_public).start()

        client = await stack.enter_async_context(aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=15)))
        ctrl = {'X-AIRAM-Control': '1', 'Content-Type': 'application/json'}
        gate_url = f'http://127.0.0.1:{gate_port}'
        llama_url = f'http://127.0.0.1:{llama_public}'

        hb = {
            'enabled': True, 'critical': False, 'warning': False, 'ready': True,
            'llama_auto_wake': True, 'llama_alias': 'example-llama-qa',
            'llama_internal_port': llama_internal_port,
            'baton_pass_enabled': True, 'baton_min_hold_seconds': 0.25,
            'llama_holding_ram': False, 'splash_holding_ram': False,
        }

        async def post_hb(**overrides):
            async with client.post(f'{gate_url}/gate/fit', headers=ctrl, json={**hb, **overrides}) as resp:
                assert resp.status == 200
                return await resp.json()

        async def wait_baton_claim(exp_from, exp_to, timeout=3.0):
            deadline = time.monotonic() + timeout
            while time.monotonic() < deadline:
                st = await post_hb()
                if st.get('baton_claim'):
                    c = st['baton_claim']
                    assert c['from'] == exp_from and c['to'] == exp_to, f'Unexpected claim {c}'
                    assert st.get('llama_wake_claim') is None, f'Dual claim emitted! {st}'
                    return c, st
                await asyncio.sleep(0.025)
            raise AssertionError(f'Timed out waiting for baton_claim {exp_from}->{exp_to}')

        async def send_llama(tag, stream=False):
            async with client.post(f'{llama_url}/v1/chat/completions', json={
                'model': 'example-llama-qa', 'tag': tag, 'stream': stream, 'messages': [{'role': 'user', 'content': tag}]
            }) as resp:
                if stream and resp.status == 200:
                    body = await resp.text()
                    return resp.status, body
                return resp.status, await resp.json()

        async def send_splash(tag, stream=False):
            async with client.post(f'{gate_url}/user/v1/chat/completions', json={
                'model': 'example-splash-qa', 'tag': tag, 'stream': stream, 'messages': [{'role': 'user', 'content': tag}]
            }) as resp:
                if stream and resp.status == 200:
                    body = await resp.text()
                    return resp.status, body
                return resp.status, await resp.json()

        # ------------------------------------------------------------------
        # QA-1: Dual-trigger race (example-llama STOPPED + example-splash holds RAM)
        #   1a) Success path -> ONLY baton_claim fires, NEVER llama_wake_claim
        #   1b) Failure path (baton_result ready=False while 18080 stopped) -> MUST NOT fire redundant llama_wake_claim!
        # ------------------------------------------------------------------
        await stop_llama_upstream()
        state['splash_ram'] = True
        hb['llama_holding_ram'] = False
        hb['splash_holding_ram'] = True
        hb['llama_auto_wake'] = True
        hb['baton_min_hold_seconds'] = 0.0
        await post_hb()

        t_qa1a = asyncio.create_task(send_llama('qa1a-stopped'))
        c1, _ = await wait_baton_claim('splash', 'llama')
        # Simulate Swift releasing Splash & starting llama
        async with client.post(f'{gate_url}/v1/memory/release', json={}) as r:
            assert r.status == 200
        await start_llama_upstream()
        state['llama_ram'] = True
        hb['splash_holding_ram'] = False
        hb['llama_holding_ram'] = True
        st_after = await post_hb(baton_result={'id': c1['id'], 'ready': True})
        assert st_after.get('llama_wake_claim') is None, 'Redundant llama_wake_claim after baton!'
        status, body = await asyncio.wait_for(t_qa1a, timeout=3)
        assert status == 200 and body['tag'] == 'qa1a-stopped'

        # 1b: Baton failure when llama is stopped must NOT trigger a secondary llama_wake_claim!
        await stop_llama_upstream()
        state['splash_ram'] = True
        hb['llama_holding_ram'] = False
        hb['splash_holding_ram'] = True
        hb['llama_auto_wake'] = True
        await post_hb()

        t_qa1b = asyncio.create_task(send_llama('qa1b-fail-baton'))
        c1b, _ = await wait_baton_claim('splash', 'llama')
        await post_hb(baton_result={'id': c1b['id'], 'ready': False})
        await asyncio.sleep(0.15)
        st_check = await post_hb()
        if st_check.get('llama_wake_claim') is not None or st_check.get('llama_pending_wake', 0) > 0:
            failures.append(
                f'[GATE-BUG-QA1B] After baton_claim(splash->llama) failed (ready=False) while llama is stopped, '
                f'_forward_llama fired a redundant llama_wake_claim! state={st_check}'
            )
            # Unblock so test can continue
            if st_check.get('llama_wake_claim'):
                await post_hb(llama_wake_result={'id': st_check['llama_wake_claim']['id'], 'ready': False})
        st1b, _ = await asyncio.wait_for(t_qa1b, timeout=3)
        assert st1b == 503, f'Expected 503 when stopped llama baton failed, got {st1b}'

        # ------------------------------------------------------------------
        # QA-2: Cold-start stale heartbeat OOM window!
        #   Both holding_ram=False -> fast llama POST loads weights & finishes BEFORE next 3s heartbeat
        #   -> immediate splash POST MUST trigger baton_claim(llama->splash) instead of OOMing!
        # ------------------------------------------------------------------
        await start_llama_upstream()
        state['llama_ram'] = False
        state['splash_ram'] = False
        hb['llama_holding_ram'] = False
        hb['splash_holding_ram'] = False
        hb['baton_min_hold_seconds'] = 0.0
        await post_hb()

        # Run fast llama request WITHOUT sending an updated heartbeat afterwards (simulates 3s poll gap!)
        st_fast, _ = await asyncio.wait_for(send_llama('qa2-fast-cold'), timeout=3)
        assert st_fast == 200
        assert state['llama_ram'] is True  # llama actually loaded weights in RAM!

        # Immediately send splash POST before Swift's next 3s poll updates llama_holding_ram=True
        state['oom_violations'].clear()
        t_qa2_s = asyncio.create_task(send_splash('qa2-splash-after-cold'))
        got_baton = False
        try:
            c2, _ = await wait_baton_claim('llama', 'splash', timeout=0.6)
            got_baton = True
            state['llama_ram'] = False
            hb['llama_holding_ram'] = False
            hb['splash_holding_ram'] = True
            await post_hb(baton_result={'id': c2['id'], 'ready': True})
        except AssertionError:
            pass
        await asyncio.wait_for(t_qa2_s, timeout=3)
        if not got_baton or state['oom_violations']:
            failures.append(
                f'[GATE-BUG-QA2] Cold-start stale-heartbeat OOM window: llama ran and loaded RAM, '
                f'immediate splash POST bypassed baton_claim before 3s heartbeat! got_baton={got_baton}, '
                f'oom_violations={state["oom_violations"]}'
            )

        # ------------------------------------------------------------------
        # QA-3: Stray llama POST when llama is STOPPED & llama_auto_wake=False
        #   MUST NOT evict Splash just to return 503!
        # ------------------------------------------------------------------
        await stop_llama_upstream()
        state['splash_ram'] = True
        hb['llama_holding_ram'] = False
        hb['splash_holding_ram'] = True
        hb['llama_auto_wake'] = False
        hb['baton_min_hold_seconds'] = 0.0
        await post_hb()

        t_qa3 = asyncio.create_task(send_llama('qa3-no-autowake'))
        await asyncio.sleep(0.15)
        st_qa3 = await post_hb()
        if st_qa3.get('baton_claim') is not None or st_qa3.get('baton_switching_to') is not None:
            failures.append(
                f'[GATE-BUG-QA3] Stray llama POST with llama_auto_wake=False & 18080 stopped triggered baton eviction of Splash! state={st_qa3}'
            )
            if st_qa3.get('baton_claim'):
                await post_hb(baton_result={'id': st_qa3['baton_claim']['id'], 'ready': False})
        code3, _ = await asyncio.wait_for(t_qa3, timeout=3)
        assert code3 == 503

        # ------------------------------------------------------------------
        # QA-4: 3 Splash waiters piled in drain barrier + /v1/memory/release 200 (zero 409 deadlock!)
        # ------------------------------------------------------------------
        await start_llama_upstream()
        hb['llama_auto_wake'] = True
        hb['llama_holding_ram'] = False
        hb['splash_holding_ram'] = True
        hb['baton_min_hold_seconds'] = 0.0
        state['llama_ram'] = False
        state['splash_ram'] = True
        await post_hb()

        state['splash_started']['qa4-s1'] = asyncio.Event()
        state['splash_release']['qa4-s1'] = asyncio.Event()
        s1_t = asyncio.create_task(send_splash('qa4-s1'))
        await asyncio.wait_for(state['splash_started']['qa4-s1'].wait(), timeout=2)

        # Llama requests baton -> drain barrier engages
        l_t = asyncio.create_task(send_llama('qa4-l1'))
        await asyncio.sleep(0.08)
        assert (await post_hb())['baton_switching_to'] == 'llama'

        # Pile up 3 MORE splash requests behind drain barrier!
        s_waiters = [asyncio.create_task(send_splash(f'qa4-s-wait-{i}')) for i in range(3)]
        await asyncio.sleep(0.08)

        # Finish s1 -> /gate must show 0 active jobs & /v1/memory/release MUST return 200!
        state['splash_release']['qa4-s1'].set()
        assert (await s1_t)[0] == 200
        c4, _ = await wait_baton_claim('splash', 'llama')
        async with client.get(f'{gate_url}/gate', headers=ctrl) as g_resp:
            g_data = await g_resp.json()
            assert g_data['jobs'] == [], f'Waiting splash requests leaked into self.jobs: {g_data["jobs"]}'
        async with client.post(f'{gate_url}/v1/memory/release', json={}) as rel:
            assert rel.status == 200, f'409 deadlock on /v1/memory/release with 3 queued splash waiters! status={rel.status}'

        hb['splash_holding_ram'] = False
        hb['llama_holding_ram'] = True
        await post_hb(baton_result={'id': c4['id'], 'ready': True})
        assert (await asyncio.wait_for(l_t, timeout=3))[0] == 200

        # Complete llama -> splash handoff so all 3 waiters succeed!
        c4_back, _ = await wait_baton_claim('llama', 'splash')
        state['llama_ram'] = False
        hb['llama_holding_ram'] = False
        hb['splash_holding_ram'] = True
        await post_hb(baton_result={'id': c4_back['id'], 'ready': True})
        results_s = await asyncio.wait_for(asyncio.gather(*s_waiters), timeout=4)
        assert all(code == 200 for code, _ in results_s), f'Splash waiters failed: {results_s}'

        # ------------------------------------------------------------------
        # QA-5: SSE streaming disconnect mid-baton-wait + Coalesced trigger cancellation
        # ------------------------------------------------------------------
        # 5a: Single SSE client disconnects mid-baton-wait
        state['splash_started']['qa5-s1'] = asyncio.Event()
        state['splash_release']['qa5-s1'] = asyncio.Event()
        s5_hold = asyncio.create_task(send_splash('qa5-s1'))
        await asyncio.wait_for(state['splash_started']['qa5-s1'].wait(), timeout=2)

        sse_l = asyncio.create_task(send_llama('qa5-sse-cancel', stream=True))
        await asyncio.sleep(0.08)
        assert (await post_hb())['baton_switching_to'] == 'llama'
        sse_l.cancel()
        await asyncio.gather(sse_l, return_exceptions=True)
        await asyncio.sleep(0.12)
        assert (await post_hb())['baton_switching_to'] is None, 'SSE disconnect leaked baton_switching_to!'

        # 5b: 3 coalesced llama clients; trigger client #0 cancels mid-drain -> #1 & #2 MUST still succeed!
        l_coal = [asyncio.create_task(send_llama(f'qa5-coal-{i}', stream=True)) for i in range(3)]
        await asyncio.sleep(0.08)
        assert (await post_hb())['baton_switching_to'] == 'llama'
        l_coal[0].cancel()
        await asyncio.gather(l_coal[0], return_exceptions=True)
        await asyncio.sleep(0.06)
        assert (await post_hb())['baton_switching_to'] == 'llama', 'Cancelling 1 of 3 coalesced waiters aborted switch!'

        state['splash_release']['qa5-s1'].set()
        assert (await s5_hold)[0] == 200
        c5, _ = await wait_baton_claim('splash', 'llama')
        state['splash_ram'] = False
        hb['splash_holding_ram'] = False
        hb['llama_holding_ram'] = True
        await post_hb(baton_result={'id': c5['id'], 'ready': True})
        r1, r2 = await asyncio.wait_for(asyncio.gather(l_coal[1], l_coal[2]), timeout=3)
        assert r1[0] == 200 and r2[0] == 200 and '[DONE]' in r1[1] and '[DONE]' in r2[1]

        # ------------------------------------------------------------------
        # QA-6: App force-kill mid-handoff + recovery + app restart resume
        # ------------------------------------------------------------------
        state['llama_ram'] = True
        state['splash_ram'] = False
        hb['llama_holding_ram'] = True
        hb['splash_holding_ram'] = False
        await post_hb()

        t_crash = asyncio.create_task(send_splash('qa6-crash-mid'))
        _, _ = await wait_baton_claim('llama', 'splash')
        # App dies (no heartbeats!) — must recover cleanly within HEARTBEAT_SECONDS + margin
        t0 = time.monotonic()
        state['llama_ram'] = False  # clear mock flag only to avoid false oom assert during fallback
        st_crash, _ = await asyncio.wait_for(t_crash, timeout=2.5)
        elapsed_crash = time.monotonic() - t0
        assert st_crash == 200 and elapsed_crash < 2.2, f'Crash recovery slow or failed: {st_crash} in {elapsed_crash:.2f}s'

        # App comes back alive -> baton seamlessly resumes
        state['splash_ram'] = True
        state['llama_ram'] = False
        hb['splash_holding_ram'] = True
        hb['llama_holding_ram'] = False
        await post_hb()
        t_resume = asyncio.create_task(send_llama('qa6-after-restart'))
        c6, _ = await wait_baton_claim('splash', 'llama')
        state['splash_ram'] = False
        hb['splash_holding_ram'] = False
        hb['llama_holding_ram'] = True
        await post_hb(baton_result={'id': c6['id'], 'ready': True})
        assert (await asyncio.wait_for(t_resume, timeout=3))[0] == 200

        # ------------------------------------------------------------------
        # QA-7: Full Automated Swift-Controller Simulation:
        #   Concurrent Burst (3 llama + 3 splash) + Rapid Ping-Pong (8 alternating turns)
        #   Strict Zero-Overlap & Zero-OOM Invariant Verification!
        # ------------------------------------------------------------------
        state['overlaps'].clear()
        state['oom_violations'].clear()
        state['llama_delay'] = 0.08
        state['splash_delay'] = 0.08
        hb['baton_min_hold_seconds'] = 0.15
        hb['llama_holding_ram'] = True
        hb['splash_holding_ram'] = False
        state['llama_ram'] = True
        state['splash_ram'] = False

        stop_ctrl = asyncio.Event()
        baton_switches = []
        in_flight = {'id': None}

        async def handle_claim_bg(claim):
            cid = claim['id']
            try:
                baton_switches.append((claim['from'], claim['to']))
                if claim['from'] == 'llama' and claim['to'] == 'splash':
                    while state['llama_active'] > 0:
                        await asyncio.sleep(0.01)
                    await asyncio.sleep(0.03)
                    state['llama_ram'] = False
                    hb['llama_holding_ram'] = False
                    hb['splash_holding_ram'] = True
                    await post_hb(baton_result={'id': cid, 'ready': True})
                elif claim['from'] == 'splash' and claim['to'] == 'llama':
                    while state['splash_active'] > 0:
                        await asyncio.sleep(0.01)
                    async with client.post(f'{gate_url}/v1/memory/release', json={}) as rel:
                        ok = (rel.status == 200)
                    await asyncio.sleep(0.03)
                    hb['splash_holding_ram'] = False
                    hb['llama_holding_ram'] = True
                    await post_hb(baton_result={'id': cid, 'ready': ok})
            finally:
                in_flight['id'] = None

        async def controller_loop():
            while not stop_ctrl.is_set():
                hb['llama_holding_ram'] = state['llama_ram']
                hb['splash_holding_ram'] = state['splash_ram']
                res = await post_hb()
                c = res.get('baton_claim')
                if c is not None and in_flight['id'] is None:
                    in_flight['id'] = c['id']
                    asyncio.create_task(handle_claim_bg(c))
                await asyncio.sleep(0.04)

        ctrl_task = asyncio.create_task(controller_loop())
        try:
            # 7a: 3 llama + 3 splash simultaneous burst
            burst_tasks = [
                *[asyncio.create_task(send_llama(f'burst-l-{i}')) for i in range(3)],
                *[asyncio.create_task(send_splash(f'burst-s-{i}')) for i in range(3)],
            ]
            burst_res = await asyncio.wait_for(asyncio.gather(*burst_tasks), timeout=10)
            assert all(code == 200 for code, _ in burst_res), f'Burst had failures: {burst_res}'

            # 7b: Rapid alternating ping-pong (8 turns)
            for idx in range(8):
                fn = send_splash if idx % 2 == 0 else send_llama
                code, _ = await asyncio.wait_for(fn(f'pingpong-{idx}'), timeout=6)
                assert code == 200, f'Ping-pong turn {idx} failed with {code}'
        finally:
            stop_ctrl.set()
            await ctrl_task

        if state['overlaps']:
            failures.append(f'[GATE-BUG-QA7] Mutual exclusion overlap detected: {state["overlaps"]}')
        if state['oom_violations']:
            failures.append(f'[GATE-BUG-QA7] Dual-RAM OOM violation detected: {state["oom_violations"]}')
        assert len(baton_switches) >= 2, f'Expected real baton switches during burst+pingpong, got {baton_switches}'

    return failures


async def main():
    all_errors = await run_adversarial_e2e()
    if all_errors:
        print('QA 적대적 검증에서 결함 발견:')
        for err in all_errors:
            print(' -', err)
        sys.exit(1)
    print('QA 적대적 검증 전체 통과 (종료코드 0): 이중청구/실패안전 · 콜드스타트OOM차단 · auto_wake=False보호 · 3대기409무교착 · SSE취소/병합취소 · 앱강제종료복구 · 3+3동시폭주/8연속핑퐁 무겹침')


if __name__ == '__main__':
    asyncio.run(main())
