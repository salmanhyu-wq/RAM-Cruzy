"""Hold an unstarted local request while RAM Cruzy frees memory."""
import asyncio
from collections import Counter
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
import json
import os
import re
import time
import uuid

import aiohttp
from aiohttp import web
from yarl import URL


FIT_GATE_VERSION = 14
COMFY_ENGINE_PORT = int(os.environ.get('AIRAM_COMFY_ENGINE_PORT', '8188'))
COMFY_BRIDGE_PORT = int(os.environ.get('AIRAM_COMFY_BRIDGE_PORT', '8189'))
COMFY_ALIAS_PORT = 8189
LLAMA_BRIDGE_PORT = int(os.environ.get('AIRAM_LLAMA_BRIDGE_PORT', '0'))
LLAMA_INTERNAL_PORT = int(os.environ.get('AIRAM_LLAMA_INTERNAL_PORT', '18080'))
LLAMA_WAKE_WAIT_SECONDS = 120
BATON_WAIT_SECONDS = 180
BATON_HANDOFF_SECONDS = 120
BATON_STALE_HB_GRACE = 5.0
LEASE_MIN_TTL = 30.0
LEASE_DEFAULT_TTL = 90.0
LEASE_MAX_TTL = 300.0
LEASE_MAX_WAIT = 1800.0
LEASE_MAX_QUEUE = 16
LEASE_EVICT_TIMEOUT = 28.0
LEASE_VALID_KINDS = {'video', 'audio', 'image', 'other'}
def _default_comfy_label():
    configured = os.environ.get('AIRAM_COMFY_ENGINE_LABEL', '').strip()
    if configured:
        return configured
    agents = os.path.expanduser('~/Library/LaunchAgents')
    standard = 'local.airam.comfy-engine'
    if os.path.exists(os.path.join(agents, f'{standard}.plist')):
        return standard
    legacy = 'org.ramcruzy.comfy-engine'
    if os.path.exists(os.path.join(agents, f'{legacy}.plist')):
        return legacy
    return standard


COMFY_ENGINE_LABEL = _default_comfy_label()
DEFAULT_PORTS = {'mlxServe': 11234, 'lmStudio': 1234, 'mlxStudio': 8080, 'comfy': COMFY_ENGINE_PORT}
WAIT_SECONDS = 30
HEARTBEAT_SECONDS = 15
MAX_HELD = 8
ERROR_LIMIT = 16 * 1024
HOP_HEADERS = {'connection', 'keep-alive', 'proxy-authenticate', 'proxy-authorization',
               'te', 'trailers', 'transfer-encoding', 'upgrade'}
CHAT_PATHS = {'/v1/chat/completions', '/v1/completions', '/v1/responses', '/v1/messages',
              '/api/chat', '/api/generate'}
API_READS = {'/v1/models', '/api/tags', '/api/ps', '/v1/load-progress', '/health', '/props', '/api/v1/models'}
GENERATION = {
    'mlxServe': CHAT_PATHS | {'/v1/embeddings', '/api/embed', '/api/embeddings', '/v1/load-model',
                              '/v1/images/generations', '/v1/images/edits', '/v1/video/generations',
                              '/v1/videos/generations', '/v1/music/generations', '/v1/3d/generations',
                              '/v1/audio/speech', '/v1/audio/transcriptions', '/v1/audio/generations',
                              '/v1/audio/music-generations', '/v1/audio/sound-generations'},
    'lmStudio': CHAT_PATHS | {'/api/v1/chat', '/api/v1/models/load', '/v1/embeddings'},
    'mlxStudio': CHAT_PATHS | {'/v1/embeddings', '/api/embed', '/api/embeddings'},
    'comfy': {'/prompt', '/api/prompt'},
}
MEMORY_CODES = {'resource_timeout', 'insufficient_memory', 'insufficient_gpu_memory',
                'insufficient_vram', 'out_of_memory', 'gpu_out_of_memory', 'vram_out_of_memory',
                'memory_pressure', 'metal_out_of_memory'}
GPU_CODES = {'insufficient_gpu_memory', 'insufficient_vram', 'gpu_out_of_memory',
             'vram_out_of_memory', 'metal_out_of_memory'}
MEMORY_MESSAGE = re.compile(
    r'\b(?:out of (?:gpu |device )?memory|'
    r'(?:not enough|insufficient) (?:free |available )?(?:gpu memory|unified memory|system memory|memory|vram)|'
    r'(?:gpu|metal) (?:memory )?allocation (?:has )?failed|'
    r'requires? [\d.]+\s*(?:gib|gb|mib|mb) (?:of )?free (?:gpu memory|vram))\b', re.I)


def memory_failure(provider, status, payload):
    if status not in (400, 422, 500, 503, 507) or not isinstance(payload, dict):
        return None
    error = payload.get('error')
    if not isinstance(error, (str, dict)):
        return None
    code = (error.get('code') or error.get('type') or '') if isinstance(error, dict) else ''
    message = error.get('message', '') if isinstance(error, dict) else error
    if not isinstance(code, str) or not isinstance(message, str):
        return None
    code = code.lower()
    if code in MEMORY_CODES:
        return 'gpu' if code in GPU_CODES else 'memory'
    if provider == 'splash' or code in ('capacity_exhausted', 'context_length_exceeded', 'request_quarantined'):
        return None
    match = MEMORY_MESSAGE.search(message[:500])
    if match:
        return 'gpu' if re.search(r'gpu|metal|vram', match[0], re.I) else 'memory'
    return None


async def error_body(response):
    length = response.content_length
    if (response.status not in (400, 422, 500, 503, 507) or length is None or length > ERROR_LIMIT
            or response.headers.get('Content-Encoding', 'identity') != 'identity'
            or response.content_type != 'application/json'):
        return None, None
    data = await response.read()
    try:
        return data, json.loads(data)
    except (ValueError, UnicodeError):
        return data, None


def response_headers(response):
    connection = {name.strip().lower() for name in response.headers.get('Connection', '').split(',')}
    return [(key, value) for key, value in response.headers.items()
            if key.lower() not in HOP_HEADERS | connection]


async def relay_response(request, upstream, headers, buffered=None, observe=None):
    response = web.StreamResponse(status=upstream.status, headers=headers)
    request['ai_response_started'] = True
    await response.prepare(request)
    if buffered is not None:
        if buffered:
            await response.write(buffered)
            if observe is not None:
                observe(buffered)
    else:
        async for chunk in upstream.content.iter_any():
            await response.write(chunk)
            if observe is not None:
                observe(chunk)
    await response.write_eof()
    return response


@dataclass
class HeldRequest:
    provider: str
    model: str
    reason: str
    port: int
    result: asyncio.Future
    id: str = field(default_factory=lambda: uuid.uuid4().hex)
    claimed: bool = False
    waiters: int = 0
    reserved: set = field(default_factory=set)
    ram_bytes: int = 0

    def view(self):
        view = {'id': self.id, 'provider': self.provider, 'model': self.model,
                'reason': self.reason, 'port': self.port, 'claimed': self.claimed}
        if self.ram_bytes > 0:
            view['ram_bytes'] = self.ram_bytes
        return view


@dataclass
class ExternalLease:
    id: str
    owner: str
    kind: str
    ram_bytes: int
    pid: int | None
    ttl: float
    granted_at: float
    expires_at: float
    preparing: bool = True

    def view(self, now):
        return {
            'id': self.id,
            'owner': self.owner,
            'kind': self.kind,
            'ram_bytes': self.ram_bytes,
            'pid': self.pid,
            'preparing': self.preparing,
            'age_seconds': max(0, int(now - self.granted_at)),
            'ttl_remaining': max(0, int(self.expires_at - now)),
        }


@dataclass
class BatonJob:
    from_side: str
    to_side: str
    reason: str
    result: asyncio.Future
    id: str = field(default_factory=lambda: uuid.uuid4().hex)
    claimed: bool = False

    def view(self):
        return {'id': self.id, 'from': self.from_side, 'to': self.to_side, 'reason': self.reason}


class MemoryFit:
    def __init__(self, splash_port, internal_port, legacy_port):
        self.splash_port = splash_port
        self.internal_port = internal_port
        self.legacy_port = legacy_port
        self.ports = DEFAULT_PORTS.copy()
        self.comfy_port = None
        self.comfy_aliases = set()
        self.comfy_launch = None
        self.wake_providers = set()
        self.server_wakes = {}
        self.llama_port = None
        self.llama_internal_port = LLAMA_INTERNAL_PORT
        self.llama_auto_wake = False
        self.llama_alias = 'local-llama'
        self.llama_wake_jobs = {}
        self.llama_wake_waiters = 0
        self.baton_pass_enabled = False
        self.baton_min_hold_seconds = 60.0
        self.llama_holding_ram = False
        self.splash_holding_ram = False
        self.baton_owner = None
        self.baton_owner_since = 0.0
        self.baton_switching_to = None
        self.baton_job = None
        self.baton_waiters = {'llama': 0, 'splash': 0}
        self.baton_inflight = {'llama': 0, 'splash': 0}
        self.baton_recent_use = {'llama': 0.0, 'splash': 0.0}
        self.baton_event = asyncio.Event()
        self.baton_switch_task = None
        self.baton_switch_seq = 0
        self.baton_last_switch = None
        self.splash_active_fn = None
        self.last_seen = 0
        self.enabled = False
        self.critical = False
        self.warning = False
        self.held = {}
        self.active = Counter()
        self.traffic = {provider: Counter() for provider in ('splash', 'llama', *self.ports)}
        self.changed = asyncio.Event()
        self.coordination = False
        self.video_busy = False
        self.comfy_busy = False
        self.comfy_accepted = None
        self.comfy_checked = 0.0
        self.accepted_at = 0.0
        self.turn_queue = []
        self.shared_lane = None
        self.running_turns = Counter()
        self.turn_event = asyncio.Event()
        self.external_leases = {}
        self.lease_waiters = 0
        self.peaks = {}
        self.loaded_bytes = {}
        self.free_bytes = self.reserve_bytes = 0

    @staticmethod
    def _pid_alive(pid):
        if pid is None or type(pid) is not int or pid <= 1:
            return True
        try:
            os.kill(pid, 0)
            return True
        except ProcessLookupError:
            return False
        except PermissionError:
            return True
        except OSError:
            return False

    def prune_expired_leases(self):
        if not self.external_leases:
            return False
        now = time.monotonic()
        stale = [lid for lid, lease in self.external_leases.items()
                 if now >= lease.expires_at or not self._pid_alive(lease.pid)]
        if not stale:
            return False
        for lid in stale:
            self.external_leases.pop(lid, None)
        if not self.external_leases and self.running_turns.get('external'):
            self.running_turns.pop('external', None)
        self.turn_event.set()
        self.turn_event.clear()
        self.notify_baton()
        return True

    @property
    def has_preparing_lease(self):
        self.prune_expired_leases()
        return any(lease.preparing for lease in self.external_leases.values())

    @property
    def heavy_busy(self):
        self.prune_expired_leases()
        return (self.video_busy and self.app_alive) or bool(self.external_leases)

    def heavy_label(self):
        self.prune_expired_leases()
        if self.external_leases:
            lease = next(iter(self.external_leases.values()))
            prefix = {'video': '영상', 'audio': '음악', 'image': '이미지'}.get(lease.kind, '외부 AI')
            return f'{prefix} · {lease.owner}'
        return ''

    def count(self, provider, key):
        self.traffic[provider][key] += 1

    def notify_baton(self):
        self.baton_event.set()
        self.baton_event.clear()

    @property
    def baton_active(self):
        return self.app_alive and self.baton_pass_enabled

    def _active_count(self, side):
        if side == 'splash':
            live = self.splash_active_fn() if self.splash_active_fn is not None else self.active['splash']
            return max(0, int(live), self.baton_inflight['splash'])
        if side == 'llama':
            return max(0, int(self.active['llama']), self.baton_inflight['llama'])
        return 0

    def _holding_ram(self, side):
        return self.splash_holding_ram if side == 'splash' else self.llama_holding_ram

    def _set_holding_ram(self, side, value):
        if side == 'splash':
            self.splash_holding_ram = bool(value)
        elif side == 'llama':
            self.llama_holding_ram = bool(value)

    def _other_occupied(self, target):
        other = 'llama' if target == 'splash' else 'splash'
        return self._active_count(other) > 0 or self._holding_ram(other)

    def baton_status_text(self):
        if not self.baton_active:
            return ''
        if self.baton_job is not None and not self.baton_job.result.done():
            if self.baton_job.to_side == 'splash':
                return '라마 모델 마무리 후 스플래시로 자동 교대 중'
            return '스플래시 마무리 후 라마 모델로 자동 교대 중'
        if self.baton_switching_to == 'splash':
            return '라마 모델 마무리 후 스플래시로 교대 대기 중'
        if self.baton_switching_to == 'llama':
            return '스플래시 마무리 후 라마 모델로 교대 대기 중'
        if self.baton_waiters['splash'] > 0 and self._other_occupied('splash'):
            return '라마 모델 마무리 후 스플래시로 교대 대기 중'
        if self.baton_waiters['llama'] > 0 and self._other_occupied('llama'):
            return '스플래시 마무리 후 라마 모델로 교대 대기 중'
        return ''

    def snapshot(self):
        self.prune_expired_leases()
        now = time.monotonic()
        preparing = any(lease.preparing for lease in self.external_leases.values())
        protected = {p for p, count in self.active.items() if count}
        protected.update(p for p, count in self.running_turns.items() if count)
        if not preparing:
            protected.update(lane[0] for _, lane in self.turn_queue)
        protected.update(job.provider for job in self.held.values())
        if self.llama_wake_waiters:
            protected.add('llama')
        if self._active_count('splash'):
            protected.add('splash')
        if self.comfy_busy or self.comfy_accepted is not None:
            protected.add('comfy')
        return {'held': [job.view() for job in self.held.values()],
                'coordination_version': 1, 'coordination_enabled': self.coordination and self.available,
                'coordination_waiting': len(self.turn_queue), 'protected_routes': sorted(protected),
                'video_busy': self.video_busy and self.app_alive,
                'heavy_busy': self.heavy_busy,
                'heavy_label': self.heavy_label(),
                'external_leases': [lease.view(now) for lease in self.external_leases.values()],
                'lease_waiting': self.lease_waiters,
                'wake_providers': sorted(self.wake_providers) if self.app_alive else [],
                'wake_version': FIT_GATE_VERSION,
                'comfy_port': self.comfy_port, 'enabled': self.available,
                'llama_port': self.llama_port, 'llama_internal_port': self.llama_internal_port,
                'llama_auto_wake': self.llama_auto_wake and self.app_alive,
                'llama_pending_wake': self.llama_wake_waiters,
                'baton_pass_enabled': self.baton_active,
                'baton_owner': self.baton_owner if self.baton_active else None,
                'baton_switching_to': self.baton_switching_to if self.baton_active else None,
                'baton_status': self.baton_status_text(),
                'routes': {provider: {
                    'active': self.active[provider],
                    'holding': sum(job.provider == provider and not job.result.done() for job in self.held.values()),
                    'received': counts['received'], 'retried': counts['retried'], 'recovered': counts['recovered'],
                } for provider, counts in self.traffic.items()}}

    @property
    def app_alive(self):
        return time.monotonic() - self.last_seen < HEARTBEAT_SECONDS

    @property
    def available(self):
        return self.enabled and self.app_alive

    def _finish_baton_job(self, job, ok):
        if self.baton_job is job:
            self.baton_job = None
        if ok:
            self.baton_recent_use[job.from_side] = 0.0
            self._set_holding_ram(job.from_side, False)
            self._set_holding_ram(job.to_side, True)
            self.baton_owner = job.to_side
            self.baton_owner_since = time.monotonic()
        if self.baton_switching_to == job.to_side:
            self.baton_switching_to = None
        self.baton_last_switch = (self.baton_switch_seq, job.to_side, ok)
        if not job.result.done():
            job.result.set_result(ok)
        self.notify_baton()

    def _clear_stale_baton_if_dead(self):
        if not self.baton_active:
            job = self.baton_job
            if job is not None:
                self._finish_baton_job(job, False)
            if self.baton_switching_to is not None:
                self.baton_switching_to = None
                self.notify_baton()

    def update(self, data):
        self.last_seen = time.monotonic()
        self.enabled = data.get('enabled') is True
        self.critical = data.get('critical') is True
        self.warning = data.get('warning') is True
        self.coordination = data.get('coordination_version') == 1
        self.video_busy = data.get('video_busy') is True
        self.comfy_busy = data.get('comfy_busy') is True
        if (self.comfy_accepted is not None and data.get('comfy_empty') is True and not self.comfy_busy
                and self.last_seen - self.accepted_at >= 5 and self.comfy_accepted == self.ports['comfy']):
            self.comfy_accepted = None
        def amount(n):
            return n if type(n) is int and 0 <= n <= 2 ** 44 else 0
        def estimates(name):
            values = data.get(name)
            return {k: amount(v) for k, v in values.items() if isinstance(k, str)} if isinstance(values, dict) else {}
        self.peaks = estimates('peaks')
        self.loaded_bytes = estimates('loaded_bytes')
        self.free_bytes = amount(data.get('free_bytes'))
        self.reserve_bytes = amount(data.get('reserve_bytes'))
        self.turn_event.set()
        self.turn_event.clear()
        supplied = data.get('ports')
        if isinstance(supplied, dict):
            forbidden = {self.splash_port, self.internal_port, self.legacy_port, self.comfy_port,
                         self.llama_port, self.llama_internal_port} | self.comfy_aliases
            for provider in self.ports:
                port = supplied.get(provider)
                if type(port) is int and 1024 <= port <= 65535 and port not in forbidden:
                    self.ports[provider] = port
        if isinstance(data.get('wake_providers'), list):
            self.wake_providers = {p for p in data['wake_providers'] if isinstance(p, str) and p in self.ports}
        result = data.get('server_wake_result')
        for (provider, port), job in self.server_wakes.items():
            if job.result.done():
                continue
            if provider not in self.wake_providers or port != self.ports[provider]:
                job.result.set_result(False)
            elif isinstance(result, dict) and result.get('id') == job.id:
                job.result.set_result(result.get('ready') is True)
        if not self.enabled:
            for job in self.held.values():
                if not job.result.done():
                    job.result.set_result(False)
        result = data.get('result')
        if isinstance(result, dict) and isinstance(result.get('id'), str):
            job = self.held.get(result['id'])
            if job and job.claimed and not job.result.done():
                job.result.set_result(result.get('changed') is True)
        claim = None
        if self.enabled and data.get('ready') is True and not any(j.claimed for j in self.held.values()):
            job = next(iter(self.held.values()), None)
            if job and not job.result.done():
                job.claimed = True
                claim = job.view()
        if isinstance(data.get('llama_auto_wake'), bool):
            self.llama_auto_wake = data['llama_auto_wake']
        if isinstance(data.get('llama_alias'), str) and data['llama_alias'].strip():
            self.llama_alias = data['llama_alias'].strip()[:200]
        llama_int = data.get('llama_internal_port')
        if type(llama_int) is int and 1024 <= llama_int <= 65535 and llama_int not in {
                self.splash_port, self.internal_port, self.legacy_port, self.comfy_port, self.llama_port}:
            self.llama_internal_port = llama_int
        wake_result = data.get('llama_wake_result')
        if isinstance(wake_result, dict) and isinstance(wake_result.get('id'), str):
            wjob = self.llama_wake_jobs.get(wake_result['id'])
            if wjob and not wjob.result.done():
                wjob.result.set_result(wake_result.get('ready') is True)
        if not self.llama_auto_wake:
            for wjob in self.llama_wake_jobs.values():
                if not wjob.result.done():
                    wjob.result.set_result(False)
        if isinstance(data.get('baton_pass_enabled'), bool):
            self.baton_pass_enabled = data['baton_pass_enabled']
        min_hold = data.get('baton_min_hold_seconds')
        if isinstance(min_hold, (int, float)) and not isinstance(min_hold, bool):
            self.baton_min_hold_seconds = float(max(0, min(600, min_hold)))
        now = time.monotonic()
        hb_llama = data.get('llama_holding_ram')
        hb_splash = data.get('splash_holding_ram')
        if isinstance(hb_llama, bool):
            if hb_llama:
                self.llama_holding_ram = True
            elif hb_splash is True or (now - self.baton_recent_use['llama'] >= BATON_STALE_HB_GRACE):
                self.llama_holding_ram = False
                if hb_splash is True:
                    self.baton_recent_use['llama'] = 0.0
        if isinstance(hb_splash, bool):
            if hb_splash:
                self.splash_holding_ram = True
            elif hb_llama is True or (now - self.baton_recent_use['splash'] >= BATON_STALE_HB_GRACE):
                self.splash_holding_ram = False
                if hb_llama is True:
                    self.baton_recent_use['splash'] = 0.0
        baton_result = data.get('baton_result')
        if isinstance(baton_result, dict) and isinstance(baton_result.get('id'), str):
            bjob = self.baton_job
            if bjob is not None and bjob.id == baton_result['id'] and not bjob.result.done():
                self._finish_baton_job(bjob, baton_result.get('ready') is True)
        if not self.baton_pass_enabled:
            bjob = self.baton_job
            if bjob is not None:
                self._finish_baton_job(bjob, False)
            if self.baton_switching_to is not None:
                self.baton_switching_to = None
        if self.baton_switching_to is None and self.baton_job is None:
            if self.llama_holding_ram and not self.splash_holding_ram:
                if self.baton_owner != 'llama':
                    self.baton_owner = 'llama'
                    self.baton_owner_since = time.monotonic()
            elif self.splash_holding_ram and not self.llama_holding_ram:
                if self.baton_owner != 'splash':
                    self.baton_owner = 'splash'
                    self.baton_owner_since = time.monotonic()
            elif (not self.llama_holding_ram and not self.splash_holding_ram
                  and self._active_count('llama') == 0 and self._active_count('splash') == 0
                  and self.baton_waiters['llama'] == 0 and self.baton_waiters['splash'] == 0):
                self.baton_owner = None
        if self.baton_waiters['llama'] or self.baton_waiters['splash'] or self.baton_switching_to is not None:
            self.notify_baton()
        baton_claim = None
        if (self.baton_pass_enabled and self.baton_job is not None
                and not self.baton_job.claimed and not self.baton_job.result.done()):
            self.baton_job.claimed = True
            baton_claim = self.baton_job.view()
        baton_in_flight = self.baton_job is not None and not self.baton_job.result.done()
        llama_wake_claim = None
        if (self.llama_auto_wake and not baton_in_flight and not self.heavy_busy
                and not any(w.claimed for w in self.llama_wake_jobs.values())):
            wjob = next(iter(self.llama_wake_jobs.values()), None)
            if wjob and not wjob.result.done():
                wjob.claimed = True
                llama_wake_claim = wjob.view()
        return {**self.snapshot(), 'server_wake_claims': [job.view() for job in self.server_wakes.values() if not job.result.done()],
                'claim': claim, 'llama_wake_claim': llama_wake_claim, 'baton_claim': baton_claim}

    def reserve(self, data):
        id_ = data.get('id')
        job = self.held.get(id_) if isinstance(id_, str) else None
        if not self.available or not job or not job.claimed or job.result.done():
            return False
        provider = data.get('provider')
        if provider is None:
            return True
        if (not isinstance(provider, str) or provider == job.provider or self.active[provider]
                or provider in self.snapshot()['protected_routes']
                or provider not in ('splash', 'mlxServe', 'comfy')):
            return False
        if data.get('port') != (self.splash_port if provider == 'splash' else self.ports[provider]):
            return False
        job.reserved.add(provider)
        return True

    def is_reserved(self, provider):
        return any(provider in job.reserved for job in self.held.values())

    async def wait_for_release(self, provider):
        async with asyncio.timeout(WAIT_SECONDS):
            while self.is_reserved(provider):
                await self.changed.wait()

    async def recover(self, provider, model, reason, port, *, ram_bytes=0, timeout=WAIT_SECONDS):
        if not self.available or len(self.held) >= MAX_HELD:
            return False
        job = HeldRequest(provider, model, reason, port, asyncio.get_running_loop().create_future(),
                          ram_bytes=max(0, int(ram_bytes)))
        self.held[job.id] = job
        try:
            return await asyncio.wait_for(job.result, timeout)
        except TimeoutError:
            return False
        finally:
            self.held.pop(job.id, None)
            self.changed.set()
            self.changed.clear()

    def lease_needs_eviction(self, ram_bytes):
        if not self.available:
            return False
        if self.critical or self.warning:
            return True
        if ram_bytes >= 20 * (1 << 30) and (self.llama_holding_ram or self.splash_holding_ram):
            return True
        if ram_bytes > 0:
            reserve = max(self.reserve_bytes, 6 * (1 << 30))
            if self.free_bytes == 0 or ram_bytes + reserve > self.free_bytes:
                return True
        return False

    async def acquire_external_lease(self, owner, kind, ram_bytes, pid=None,
                                     wait_seconds=300.0, ttl_seconds=LEASE_DEFAULT_TTL, session=None):
        self.prune_expired_leases()
        if self.lease_waiters >= LEASE_MAX_QUEUE or len(self.turn_queue) >= 64:
            return None, 'lease_queue_full'
        ttl = float(max(LEASE_MIN_TTL, min(LEASE_MAX_TTL, ttl_seconds)))
        wait = float(max(0.0, min(LEASE_MAX_WAIT, wait_seconds)))
        lane = ('external', owner)
        entry = (object(), lane)
        deadline = time.monotonic() + wait
        self.lease_waiters += 1
        self.turn_queue.append(entry)
        lease = None
        try:
            while True:
                self.prune_expired_leases()
                can_enter = (
                    self.turn_queue
                    and self.turn_queue[0] is entry
                    and not self.external_leases
                    and not self.running_turns
                    and not self.comfy_busy
                    and not (self.video_busy and self.app_alive)
                    and self._active_count('splash') == 0
                    and self._active_count('llama') == 0
                    and (self.baton_job is None or self.baton_job.result.done())
                )
                if can_enter and await self._comfy_drained(session):
                    self.prune_expired_leases()
                    if (self.turn_queue[0] is entry and not self.external_leases and not self.running_turns
                            and not self.comfy_busy and not (self.video_busy and self.app_alive)
                            and self._active_count('splash') == 0 and self._active_count('llama') == 0):
                        self.turn_queue.pop(0)
                        self.shared_lane = None
                        now = time.monotonic()
                        lease = ExternalLease(
                            id=uuid.uuid4().hex,
                            owner=owner,
                            kind=kind,
                            ram_bytes=ram_bytes,
                            pid=pid,
                            ttl=ttl,
                            granted_at=now,
                            expires_at=now + max(ttl, LEASE_EVICT_TIMEOUT + 15.0),
                            preparing=True,
                        )
                        self.external_leases[lease.id] = lease
                        self.running_turns['external'] += 1
                        self.turn_event.set()
                        self.turn_event.clear()
                        self.notify_baton()
                        break
                if time.monotonic() >= deadline:
                    return None, 'timeout'
                step = min(0.5, max(0.02, deadline - time.monotonic()))
                try:
                    await asyncio.wait_for(self.turn_event.wait(), timeout=step)
                except TimeoutError:
                    pass

            evicted = False
            if self.lease_needs_eviction(ram_bytes):
                evicted = await self.recover('external', owner, 'lease', self.splash_port,
                                             ram_bytes=ram_bytes, timeout=LEASE_EVICT_TIMEOUT)
            if lease.id not in self.external_leases:
                return None, 'expired'
            now = time.monotonic()
            lease.preparing = False
            lease.expires_at = now + lease.ttl
            self.turn_event.set()
            self.turn_event.clear()
            return {'granted': True, 'id': lease.id, 'owner': lease.owner, 'kind': lease.kind,
                    'ttl_seconds': lease.ttl, 'evicted': evicted, 'free_bytes': self.free_bytes}, None
        except BaseException:
            if lease is not None:
                self.release_external_lease(lease.id)
            raise
        finally:
            self.lease_waiters = max(0, self.lease_waiters - 1)
            if entry in self.turn_queue:
                self.turn_queue.remove(entry)
            self.turn_event.set()
            self.turn_event.clear()
            self.notify_baton()

    def heartbeat_external_lease(self, lease_id, ttl_seconds=None):
        self.prune_expired_leases()
        lease = self.external_leases.get(lease_id)
        if lease is None:
            return None
        if ttl_seconds is not None and isinstance(ttl_seconds, (int, float)) and not isinstance(ttl_seconds, bool):
            lease.ttl = float(max(LEASE_MIN_TTL, min(LEASE_MAX_TTL, ttl_seconds)))
        now = time.monotonic()
        lease.expires_at = now + lease.ttl
        return lease.view(now)

    def release_external_lease(self, lease_id):
        removed = self.external_leases.pop(lease_id, None) is not None
        if removed:
            if self.running_turns.get('external', 0) > 1:
                self.running_turns['external'] -= 1
            else:
                self.running_turns.pop('external', None)
            self.turn_event.set()
            self.turn_event.clear()
            self.notify_baton()
        return removed

    def expected_shortfall(self, provider, model):
        name = 'ComfyUI' if provider == 'comfy' and not model else model
        key = provider + ':' + name.rsplit('/', 1)[-1][:100].strip().lower()
        extra = self.peaks.get(key, 0) - self.loaded_bytes.get(key, 0)
        return self.coordination and extra > 0 and self.reserve_bytes > 0 and extra + self.reserve_bytes > self.free_bytes

    async def preflight(self, provider, model, port, media=False):
        if not self.available:
            return False
        pressure = self.critical or (media and self.warning)
        if not pressure and not self.expected_shortfall(provider, model):
            return False
        await self.recover(provider, model, 'pressure' if pressure else 'estimate', port)
        if self.available and self.critical:
            raise web.HTTPServiceUnavailable(headers={'Retry-After': '5'}, content_type='application/json',
                text=json.dumps({'error': {'message': '아직 작업을 시작할 램이 부족해요.',
                                          'code': 'memory_pressure'}}, ensure_ascii=False))
        # An estimate is advisory. Keep the one safe retry if the first real attempt fails.
        return pressure

    @staticmethod
    def model_name(data):
        if not data:
            return ''
        try:
            model = json.loads(data).get('model')
        except (ValueError, UnicodeError, AttributeError):
            return ''
        return model[:240] if isinstance(model, str) else ''

    @staticmethod
    def comfy_model_name(data):
        # Only checkpoint names, never prompt text. Mixed workflows use the aggregate.
        if not data or len(data) > 2 * 1024 * 1024:
            return ''
        try:
            nodes = json.loads(data).get('prompt')
            names = {v.rsplit('/', 1)[-1] for node in nodes.values() if isinstance(node, dict)
                     for k, v in node.get('inputs', {}).items()
                     if k in ('ckpt_name', 'unet_name') and isinstance(v, str) and v}
        except (ValueError, AttributeError, RecursionError):
            return ''
        return next(iter(names))[:100] if len(names) == 1 else ''

    async def start_comfy_if_needed(self, port):
        if COMFY_ENGINE_PORT == 8188 or port != COMFY_ENGINE_PORT:
            return

        async def listening():
            try:
                async with asyncio.timeout(.5):
                    _, writer = await asyncio.open_connection('127.0.0.1', port)
                    writer.close()
                    await writer.wait_closed()
                return True
            except (OSError, TimeoutError):
                return False

        async def start():
            if await listening():
                return
            target = f'gui/{os.getuid()}/{COMFY_ENGINE_LABEL}'
            process = await asyncio.create_subprocess_exec('/bin/launchctl', 'kickstart', target,
                stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL)
            if await process.wait() == 0:
                for _ in range(48):
                    if await listening():
                        return
                    await asyncio.sleep(.5)

        if await listening():
            return
        if self.comfy_launch is None or self.comfy_launch.done():
            self.comfy_launch = asyncio.create_task(start())
        await asyncio.shield(self.comfy_launch)

    async def wake_for_submission(self, provider, port):
        key = (provider, port)
        if key not in self.server_wakes and await self._tcp_listening(port):
            return
        if provider not in self.wake_providers or not self.app_alive:
            if provider == 'comfy':
                await self.start_comfy_if_needed(port)
            return
        job = self.server_wakes.get(key)
        if job is None:
            job = HeldRequest(provider, '', 'wake', port, asyncio.get_running_loop().create_future())
            self.server_wakes[key] = job
        job.waiters += 1
        try:
            async with asyncio.timeout(LLAMA_WAKE_WAIT_SECONDS):
                while self.app_alive:
                    done, _ = await asyncio.wait({job.result}, timeout=.5)
                    if done:
                        if job.result.result():
                            return
                        break
            raise web.HTTPServiceUnavailable(content_type='application/json', headers={'Retry-After': '5'},
                text=json.dumps({'error': {'code': 'server_wake_failed', 'message': '서버 시작을 확인하지 못했어요.'}},
                                ensure_ascii=False))
        finally:
            job.waiters -= 1
            if not job.waiters:
                self.server_wakes.pop(key, None)

    async def _comfy_drained(self, session):
        # /prompt returns on acceptance, not at the end of rendering.
        port = self.comfy_accepted
        if port is None:
            return True
        if time.monotonic() < self.comfy_checked or session is None:
            return False
        self.comfy_checked = time.monotonic() + 1
        try:
            async with session.get(f'http://127.0.0.1:{port}/queue', allow_redirects=False,
                                   timeout=aiohttp.ClientTimeout(total=2)) as response:
                if response.status != 200:
                    return False
                queue = await response.json()
                if (isinstance(queue, dict) and queue.get('queue_running') == []
                        and queue.get('queue_pending') == [] and port == self.comfy_accepted):
                    self.comfy_accepted = None
                    return True
        except (aiohttp.ClientError, TimeoutError, ValueError):
            pass
        return False

    @asynccontextmanager
    async def ordered_turn(self, provider, *, media=False, model='', session=None):
        self.prune_expired_leases()
        entered_with_app = self.coordination and self.available
        must_gate = bool(self.external_leases) or self.lease_waiters > 0 or entered_with_app
        if not provider or not must_gate:
            yield
            return
        if len(self.turn_queue) >= 64:
            raise web.HTTPServiceUnavailable(headers={'Retry-After': '5'}, text='작업 대기열이 가득 찼어요.')
        # Only concurrent chats using the same engine may share a turn. A later chat cannot
        # jump in front of an already queued image/movie/lease. No payload is kept in this queue.
        lane = (provider, '' if provider in ('splash', 'llama') else model)
        entry = (object(), lane)
        deadline = time.monotonic() + 1800
        self.turn_queue.append(entry)
        started = False
        try:
            while (self.coordination and self.available) or self.external_leases or self.lease_waiters > 0:
                self.prune_expired_leases()
                if time.monotonic() >= deadline:
                    raise web.HTTPServiceUnavailable(headers={'Retry-After': '10'}, text='앞선 작업이 아직 끝나지 않았어요.')
                if self.turn_queue[0] is entry and not self.heavy_busy and not self.comfy_busy:
                    shared = not media and self.running_turns and self.shared_lane == lane
                    if shared or (not self.running_turns and await self._comfy_drained(session)):
                        if self.heavy_busy or self.comfy_busy:
                            continue
                        self.turn_queue.pop(0)
                        self.shared_lane = None if media else lane
                        self.running_turns[provider] += 1
                        started = True
                        self.turn_event.set()
                        self.turn_event.clear()
                        break
                try:
                    await asyncio.wait_for(self.turn_event.wait(), timeout=1)
                except TimeoutError:
                    pass
            if not started and entered_with_app and self.enabled and not self.app_alive:
                raise web.HTTPServiceUnavailable(headers={'Retry-After': '5'}, text='작업 순서를 확인할 수 없어요.')
            yield
        finally:
            if started:
                self.running_turns[provider] -= 1
                if not self.running_turns[provider]:
                    del self.running_turns[provider]
            elif entry in self.turn_queue:
                self.turn_queue.remove(entry)
            self.turn_event.set()
            self.turn_event.clear()

    async def proxy(self, request, provider, path, ingress):
        is_comfy_port = ingress == self.comfy_port or ingress in self.comfy_aliases
        if provider not in self.ports or (provider == 'comfy') != is_comfy_port:
            raise web.HTTPNotFound()
        if request.host not in {f'localhost:{ingress}', f'127.0.0.1:{ingress}'}:
            raise web.HTTPForbidden()
        origin = request.headers.get('Origin')
        if (origin is not None and origin != f'http://{request.host}'
                or request.headers.get('Sec-Fetch-Site') in {'cross-site', 'same-site'}):
            raise web.HTTPForbidden()
        generation = request.method == 'POST' and path in GENERATION[provider]
        media = provider == 'comfy' or (provider == 'mlxServe' and any(
            path.startswith('/v1/' + category + '/') for category in ('images', 'video', 'videos', 'audio', 'music', '3d')))
        model_read = path.startswith('/v1/models/') and not {'.', '..'} & set(path.split('/'))
        if provider != 'comfy' and not (generation or (request.method in ('GET', 'HEAD')
                and (path in API_READS or model_read))):
            raise web.HTTPNotFound()

        port = self.ports[provider]
        if port == self.llama_port:
            raise web.HTTPServiceUnavailable(text='이 포트는 llama.cpp 연결에 사용 중이에요.')
        target = URL(f'http://127.0.0.1:{port}').with_path(path).with_query(request.query)
        if target.host != '127.0.0.1' or target.port != port:
            raise web.HTTPBadRequest()
        headers = {key: value for key, value in request.headers.items()
                   if key.lower() not in HOP_HEADERS | {'host', 'content-length', 'expect'}
                   and not key.lower().startswith(('sec-websocket-', 'x-airam-'))}
        if origin is not None:
            headers['Origin'] = str(target.origin())
        if generation and self.available:
            headers['Accept-Encoding'] = 'identity'
        if provider == 'comfy' and path in ('/ws', '/api/ws') and request.headers.get('Upgrade', '').lower() == 'websocket':
            return await self.websocket(request, target, headers)

        # Only submission requests must be replayable. Uploads and other ComfyUI routes stream.
        data = await request.read() if generation else request.content if request.can_read_body else None
        model = self.model_name(data) if generation and provider != 'comfy' else ''
        if generation and provider == 'comfy':
            model = self.comfy_model_name(data)
        if generation:
            self.count(provider, 'received')
        async with self.ordered_turn(provider if generation else None, media=media,
                                     model=model, session=request.app['upstream']):
            return await self._proxy_ready(request, provider, generation, media, model, port, path, target, headers, data)

    async def _proxy_ready(self, request, provider, generation, media, model, port, path, target, headers, data):
        retried = False
        try:
            tried = generation and await self.preflight(provider, model, port, media=media)
            if provider == 'comfy' and request.method == 'GET' and path == '/':
                await self.start_comfy_if_needed(port)
            while True:
                if generation:
                    await self.wait_for_release(provider)
                    if self.ports[provider] != port:
                        raise web.HTTPConflict()
                    self.active[provider] += 1
                try:
                    if generation and not retried:
                        await self.wake_for_submission(provider, port)
                        if self.ports[provider] != port:
                            raise web.HTTPConflict()
                    async with request.app['upstream'].request(request.method, target, headers=headers, data=data,
                              allow_redirects=False) as upstream:
                        if provider == 'comfy' and generation and self.coordination and 200 <= upstream.status < 300:
                            self.comfy_accepted = port
                            self.accepted_at = time.monotonic()
                            self.comfy_checked = 0.0
                        buffered, kind = None, None
                        if generation and not tried and self.available:
                            buffered, error = await error_body(upstream)
                            kind = memory_failure(provider, upstream.status, error)
                        if not kind:
                            result = await relay_response(request, upstream, response_headers(upstream), buffered)
                            if retried and 200 <= upstream.status < 300:
                                self.count(provider, 'recovered')
                            return result
                        status, result_headers = upstream.status, response_headers(upstream)
                finally:
                    if generation:
                        self.active[provider] -= 1
                if not await self.recover(provider, model, kind, port):
                    return web.Response(status=status, headers=result_headers, body=buffered)
                tried = retried = True
                self.count(provider, 'retried')
        except (aiohttp.ClientError, TimeoutError):
            if request.get('ai_response_started'):
                if request.transport:
                    request.transport.close()
                raise asyncio.CancelledError
            return web.json_response({'error': {'message': '로컬 서버에 연결하지 못했어요.',
                                                'code': 'local_upstream_unavailable'}},
                                     status=503, headers={'Retry-After': '5'})

    @staticmethod
    async def websocket(request, target, headers):
        try:
            async with request.app['upstream'].ws_connect(target, headers=headers, heartbeat=30,
                                                           max_msg_size=64 * 1024 * 1024) as upstream:
                browser = web.WebSocketResponse(heartbeat=30, max_msg_size=64 * 1024 * 1024)
                await browser.prepare(request)

                async def pipe(source, destination):
                    async for msg in source:
                        if msg.type == aiohttp.WSMsgType.TEXT:
                            await destination.send_str(msg.data)
                        elif msg.type == aiohttp.WSMsgType.BINARY:
                            await destination.send_bytes(msg.data)
                        elif msg.type == aiohttp.WSMsgType.ERROR:
                            break

                tasks = (asyncio.create_task(pipe(browser, upstream)), asyncio.create_task(pipe(upstream, browser)))
                try:
                    await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
                finally:
                    for task in tasks:
                        task.cancel()
                    await asyncio.gather(*tasks, return_exceptions=True)
                    await browser.close()
                return browser
        except aiohttp.ClientError:
            raise web.HTTPServiceUnavailable(text='ComfyUI 화면에 연결하지 못했어요.') from None

    @staticmethod
    async def _tcp_listening(port):
        try:
            async with asyncio.timeout(.35):
                _, writer = await asyncio.open_connection('127.0.0.1', port)
                writer.close()
                await writer.wait_closed()
            return True
        except (OSError, TimeoutError):
            return False

    async def _wait_baton_step(self, until):
        now = time.monotonic()
        remaining = max(0.01, until - now)
        hb_left = max(0.05, HEARTBEAT_SECONDS - (now - self.last_seen))
        step = min(remaining, hb_left, 0.25)
        try:
            await asyncio.wait_for(self.baton_event.wait(), timeout=step)
        except TimeoutError:
            pass

    def _ensure_switch_task(self, target):
        if self.baton_switch_task is None or self.baton_switch_task.done():
            self.baton_switch_seq += 1
            self.baton_switch_task = asyncio.create_task(self._run_baton_switch(target))
        return self.baton_switch_seq, self.baton_switch_task

    async def _run_baton_switch(self, target):
        from_side = 'llama' if target == 'splash' else 'splash'
        seq = self.baton_switch_seq
        ok = False
        try:
            drain_deadline = time.monotonic() + BATON_WAIT_SECONDS
            while self._active_count(from_side) > 0:
                if not self.baton_active or self.baton_waiters[target] == 0:
                    return False
                if time.monotonic() >= drain_deadline:
                    return False
                await self._wait_baton_step(drain_deadline)

            if not self.baton_active or self.baton_waiters[target] == 0:
                return False
            if not self._holding_ram(from_side):
                self.baton_owner = target
                self.baton_owner_since = time.monotonic()
                ok = True
                return True

            job = BatonJob(from_side, target, 'baton', asyncio.get_running_loop().create_future())
            self.baton_job = job
            self.notify_baton()
            handoff_deadline = time.monotonic() + BATON_HANDOFF_SECONDS
            try:
                while not job.result.done():
                    if not self.baton_active:
                        self._finish_baton_job(job, False)
                        return False
                    if not job.claimed and self.baton_waiters[target] == 0:
                        self._finish_baton_job(job, False)
                        return False
                    if time.monotonic() >= handoff_deadline:
                        self._finish_baton_job(job, False)
                        return False
                    await self._wait_baton_step(handoff_deadline)
                ok = not job.result.cancelled() and bool(job.result.result())
                return ok
            finally:
                if self.baton_job is job:
                    self._finish_baton_job(job, ok)
        finally:
            if self.baton_switching_to == target:
                self.baton_switching_to = None
            if self.baton_switch_task is asyncio.current_task():
                self.baton_switch_task = None
            self.baton_last_switch = (seq, target, ok)
            self.notify_baton()

    async def acquire_heavy_turn(self, target, _hold_inflight=False):
        if target not in ('llama', 'splash'):
            return False
        if not self.baton_active:
            self._clear_stale_baton_if_dead()
            if _hold_inflight:
                self.baton_inflight[target] += 1
            return True
        other = 'llama' if target == 'splash' else 'splash'
        deadline = time.monotonic() + BATON_WAIT_SECONDS + BATON_HANDOFF_SECONDS
        joined_switch_seq = None
        baton_ok = True
        self.baton_waiters[target] += 1
        try:
            while True:
                if not self.baton_active:
                    self._clear_stale_baton_if_dead()
                    break
                if time.monotonic() >= deadline:
                    baton_ok = False
                    break

                if (joined_switch_seq is not None and self.baton_last_switch is not None
                        and self.baton_last_switch[0] == joined_switch_seq
                        and self.baton_last_switch[1] == target
                        and not self.baton_last_switch[2]):
                    baton_ok = False
                    break

                if self.baton_switching_to is not None:
                    if self.baton_switching_to == target:
                        seq, _ = self._ensure_switch_task(target)
                        joined_switch_seq = seq
                    await self._wait_baton_step(deadline)
                    continue

                if self.baton_owner == other and self.baton_waiters[other] > 0:
                    await self._wait_baton_step(min(deadline, time.monotonic() + 0.05))
                    continue

                other_active = self._active_count(other)
                other_holding = self._holding_ram(other)
                if not other_active and not other_holding:
                    if self.baton_owner != target:
                        self.baton_owner = target
                        self.baton_owner_since = time.monotonic()
                    break

                if other_active > 0:
                    if self.baton_owner != other:
                        self.baton_owner = other
                        self.baton_owner_since = time.monotonic()
                    elapsed = time.monotonic() - self.baton_owner_since
                    if elapsed < self.baton_min_hold_seconds:
                        hold_left = self.baton_min_hold_seconds - elapsed
                        await self._wait_baton_step(min(deadline, time.monotonic() + hold_left))
                        continue

                self.baton_switching_to = target
                seq, _ = self._ensure_switch_task(target)
                joined_switch_seq = seq
                self.notify_baton()
                await self._wait_baton_step(deadline)

            if _hold_inflight:
                self.baton_inflight[target] += 1
            return baton_ok
        finally:
            self.baton_waiters[target] = max(0, self.baton_waiters[target] - 1)
            self.notify_baton()

    @asynccontextmanager
    async def heavy_turn(self, target, session=None):
        async with self.ordered_turn(target, session=session):
            async with self._engine_turn(target) as ok:
                yield ok

    @asynccontextmanager
    async def _engine_turn(self, target):
        baton_ok = await self.acquire_heavy_turn(target, _hold_inflight=True)
        if baton_ok and self.baton_active:
            self._set_holding_ram(target, True)
            self.baton_recent_use[target] = time.monotonic()
        try:
            yield baton_ok
        finally:
            if baton_ok and self.baton_active and self.baton_owner == target:
                self._set_holding_ram(target, True)
                self.baton_recent_use[target] = time.monotonic()
            self.baton_inflight[target] = max(0, self.baton_inflight[target] - 1)
            self.notify_baton()

    async def _wait_llama_wake(self, model):
        if not (self.app_alive and self.llama_auto_wake):
            return False

        async def await_job(future):
            deadline = time.monotonic() + LLAMA_WAKE_WAIT_SECONDS
            while not future.done():
                if not (self.app_alive and self.llama_auto_wake):
                    return False
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return False
                try:
                    return await asyncio.wait_for(asyncio.shield(future), timeout=min(remaining, 0.25))
                except TimeoutError:
                    continue
            return not future.cancelled() and bool(future.result())

        existing = next((j for j in self.llama_wake_jobs.values() if not j.result.done()), None)
        if existing is not None:
            self.llama_wake_waiters += 1
            try:
                return await await_job(existing.result)
            finally:
                self.llama_wake_waiters = max(0, self.llama_wake_waiters - 1)
        job = HeldRequest('llama', model or self.llama_alias, 'wake', self.llama_internal_port,
                          asyncio.get_running_loop().create_future())
        self.llama_wake_jobs[job.id] = job
        self.llama_wake_waiters += 1
        try:
            return await await_job(job.result)
        finally:
            self.llama_wake_jobs.pop(job.id, None)
            self.llama_wake_waiters = max(0, self.llama_wake_waiters - 1)

    async def _forward_llama(self, request, path, data, model, generation, allow_wake=True):
        upstream_up = await self._tcp_listening(self.llama_internal_port)

        if not upstream_up:
            if request.method in ('GET', 'HEAD') and path in ('/v1/models', '/models'):
                if self.app_alive and self.llama_auto_wake:
                    return web.json_response({
                        'object': 'list',
                        'data': [{'id': self.llama_alias, 'object': 'model', 'created': int(time.time()), 'owned_by': 'llamacpp'}],
                    }, headers={'Cache-Control': 'no-store'})
                return web.json_response({'error': {'message': '로컬 라마 서버가 꺼져 있어요.',
                                                    'code': 'local_upstream_unavailable'}},
                                         status=503, headers={'Retry-After': '5'})
            if request.method in ('GET', 'HEAD') and path == '/health':
                if self.app_alive and self.llama_auto_wake:
                    return web.json_response({'status': 'sleeping', 'auto_wake': True}, headers={'Cache-Control': 'no-store'})
                return web.json_response({'status': 'offline'}, status=503)
            if generation and allow_wake and self.app_alive and self.llama_auto_wake:
                woke = await self._wait_llama_wake(model)
                if not woke and not await self._tcp_listening(self.llama_internal_port):
                    return web.json_response({'error': {'message': '로컬 라마 모델을 자동으로 깨우지 못했어요.',
                                                        'code': 'local_upstream_unavailable'}},
                                             status=503, headers={'Retry-After': '5'})
            else:
                return web.json_response({'error': {'message': '로컬 라마 서버에 연결하지 못했어요.',
                                                    'code': 'local_upstream_unavailable'}},
                                         status=503, headers={'Retry-After': '5'})

        port = self.llama_internal_port
        target = URL(f'http://127.0.0.1:{port}').with_path(path).with_query(request.query)
        headers = {key: value for key, value in request.headers.items()
                   if key.lower() not in HOP_HEADERS | {'host', 'content-length', 'expect'}
                   and not key.lower().startswith('x-airam-')}
        if generation:
            self.count('llama', 'received')
            if self.available:
                await self.preflight('llama', model, port, media=False)
                headers['Accept-Encoding'] = 'identity'
            self.active['llama'] += 1
        try:
            async with request.app['upstream'].request(request.method, target, headers=headers, data=data,
                      allow_redirects=False) as upstream:
                return await relay_response(request, upstream, response_headers(upstream))
        except (aiohttp.ClientError, TimeoutError):
            if request.get('ai_response_started'):
                if request.transport:
                    request.transport.close()
                raise asyncio.CancelledError
            return web.json_response({'error': {'message': '로컬 라마 서버에 연결하지 못했어요.',
                                                'code': 'local_upstream_unavailable'}},
                                     status=503, headers={'Retry-After': '5'})
        finally:
            if generation:
                self.active['llama'] -= 1
                self.notify_baton()

    async def proxy_llama(self, request, ingress):
        if ingress != self.llama_port:
            raise web.HTTPNotFound()
        if request.host not in {f'localhost:{ingress}', f'127.0.0.1:{ingress}'}:
            raise web.HTTPForbidden()
        path = request.path
        generation = request.method == 'POST' and path in (
            CHAT_PATHS | {'/completion', '/v1/embeddings', '/api/embed', '/api/embeddings'})
        data = await request.read() if generation else (await request.read() if request.can_read_body else None)
        model = self.model_name(data) if generation else ''
        if generation:
            if not (self.app_alive and self.llama_auto_wake) and not await self._tcp_listening(self.llama_internal_port):
                return web.json_response({'error': {'message': '로컬 라마 서버에 연결하지 못했어요.',
                                                    'code': 'local_upstream_unavailable'}},
                                         status=503, headers={'Retry-After': '5'})
            async with self.heavy_turn('llama', request.app['upstream']) as baton_ok:
                if self.coordination and self.available and not baton_ok:
                    raise web.HTTPServiceUnavailable(headers={'Retry-After': '5'}, text='앞선 AI 작업을 보호하고 있어요.')
                return await self._forward_llama(request, path, data, model, generation=True, allow_wake=baton_ok)
        return await self._forward_llama(request, path, data, model, generation=False)
