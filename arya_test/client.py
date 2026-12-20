"""Async headless Arya: reads continuously, models speaker drain, validates frames."""
import asyncio
import contextlib
from pathlib import Path
import importlib.metadata
import json
import os
import time
import uuid
import unicodedata
from dataclasses import dataclass, field

import aiohttp

from .audio import Opus, speech
from .countdowns import Countdowns
from .wake import ModelError, WakeModels, validate_wake_word

# arya-specs/client.md names no particular chat model, so the one the suite pins for
# cheap, repeatable turns is configuration, not contract. A server that does not
# offer it keeps its own default instead of failing the run.
MODEL = os.environ.get('ARYA_MODEL', 'free')

# Section 5: a wake-word device returns to standby when `quiet_seconds` reaches 5.
QUIET_THRESHOLD = 5


def _version():
    try:
        return importlib.metadata.version('arya-test')
    except importlib.metadata.PackageNotFoundError:
        return 'unknown'


class AudioUnavailable(Exception):
    """The server explicitly declined optional audio with the documented 4503."""


@dataclass
class Turn:
    pcm: bytearray = field(default_factory=bytearray)
    speaking: bool = False
    done: dict | None = None
    interrupted: bool = False
    failed: bool = False
    action: str | None = None
    resumed: bool = False
    saw_thinking: bool = False
    resume_state: bool = False
    started: bool = False       # a frame of this turn other than turn_done has been seen
    ours: bool = False          # this device sent the cancel, or the new-session command, that cut it
    applied: bool = False       # its ending has been applied; later frames are ignored
    drain: asyncio.Task | None = None
    tool_calls: int = 0
    reasoning: int | None = None
    first_audio: float | None = None
    audio_before_text: bool = False
    speaker_until: float = 0
    decoder: Opus | None = None
    drained: asyncio.Event = field(default_factory=asyncio.Event)


class Client:
    # An absolute limit of our own on an ordinary turn. It is suspended while an
    # approval is pending and restarts when one resolves (see `wait`).
    TURN_LIMIT = 160
    # `thinking` arrives about every 5 s, so this is the inactivity limit that
    # replaces TURN_LIMIT during an approval wait.
    APPROVAL_INACTIVITY = 30

    def __init__(self, url, key, device=None, resume=None, auto_controls=True, alarms=None, cache_dir=None, **start):
        self.url, self.key = url, key
        # Section 2: wake-word devices send `quiet_interval: 1`.
        self.start = dict(type='start', assistant_name='Arya', device_name=device or f'arya-test-{uuid.uuid4().hex}',
                          input_rate=16000, output_rate=24000, quiet_interval=1)
        self.auto_controls = auto_controls
        self.alarms = alarms if alarms is not None else Countdowns()
        self.owns_alarms = alarms is None
        self.countdowns = self.alarms.active
        self.claim = self.wake_task = self.denial_task = None
        self.capture_generation = 0
        self.wake_buffer = bytearray()
        self.wake_switch = asyncio.Lock()
        self.audio_tail = b''
        self.audio_lock = asyncio.Lock()
        self.utterance_active = False
        self.local_tones = []
        self.last_state = None
        self.state_revision = 0
        self.start.update(start)
        cache = Path(cache_dir or os.getenv('XDG_CACHE_HOME', Path.home() / '.cache')) / 'arya-test'
        self.models = WakeModels(cache, url, self.start['device_name'], start.get('wake_word_format', 'open_wake_word'))
        self.events, self.turns = [], {}
        self.pending_interruption = None
        self.pending_approvals = {}
        self.approval_epoch = 0
        self.last_frame = time.monotonic()
        self.resume = resume
        self.snapshot_turn = None
        self.activation = False
        self.muted = False
        self.transient_turns = set()
        self.active_audio = None
        self.changed = asyncio.Event()
        self.failure = None
        self.offending_frame = None
        self.closed = False
        self.http = self.ws = self.reader = None
        self.peer_close_code = None
        self.encoder = None
        self.ambient = None
        self.tasks = []
        self.ready = None

    async def connect(self, browser=False, select=True):
        self.http = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=20))
        try:
            protocols = ['hermes-voice-v1', 'hermes-key.' + self.key] if browser else []
            self.ws = await self.http.ws_connect(self.url, protocols=protocols, max_msg_size=8*1024*1024)
            assert self.ws.protocol == ('hermes-voice-v1' if browser else None), 'wrong/secret subprotocol echoed'
            self.reader = asyncio.create_task(self._read())
            self.start_at = time.monotonic()
            await self.send({**self.start, **({} if browser else {'key': self.key})})
            self.ready = await self.wait('ready')
            self._validate_ready()
            if self.start.get('audio_format') == 'opus':
                self.encoder = Opus(self.ready['input']['sample_rate'], encode=True)
            await self.send_controls()  # section 12: report after every `ready`
            if select:
                await self.select_model()
            return self
        except BaseException:
            await self.close()
            raise

    @staticmethod
    def _validate_current_model(state):
        assert isinstance(state, dict), 'missing current_model'
        for key in ('model', 'provider', 'reasoning_override', 'reasoning_level'):
            assert key in state and (state[key] is None or isinstance(state[key], str)), key
        assert type(state.get('pending')) is bool, 'missing reasoning pending state'
        assert state.get('reasoning_support') in ('supported', 'unknown', 'unsupported')
        levels = state.get('reasoning_levels')
        assert isinstance(levels, list) and all(isinstance(v, str) and v for v in levels)
        # The spec lets a route list no levels whatever its support; it fixes none to list.

    def _validate_ready(self):
        r = self.ready
        for k in ['session_id', 'recipient_id']:
            assert isinstance(r.get(k), str) and r[k], f'ready.{k} missing'
        for k in ['assistant_name', 'device_name']:
            expected = unicodedata.normalize('NFC', ' '.join(self.start[k].split()))
            assert r.get(k) == expected, f'ready.{k} mismatch'
        assert r.get('transcripts') is (self.start.get('transcripts') is True)
        if 'wake_word_format' in self.start:
            assert 'wake_word' in r, 'ready.wake_word missing for a wake-word device'
            validate_wake_word(r['wake_word'], self.start['wake_word_format'])
        else:
            assert 'wake_word' not in r, 'ready.wake_word sent to a device without wake_word_format'
        self._validate_current_model(r.get('current_model'))
        fmt = self.start.get('audio_format', 'pcm16')
        for direction, requested in [('input', 'input_rate'), ('output', 'output_rate')]:
            rate = self.start[requested]
            if fmt == 'pcm16':
                rate = max(8000, min(48000, rate)) if type(rate) is int else (16000 if direction == 'input' else 24000)
            assert r[direction]['sample_rate'] == rate, f'{direction} rate mismatch'
            self.start[requested] = rate
            assert r[direction]['format'] == fmt
        assert r['input']['block_ms'] == (20 if fmt == 'opus' else 30)
        if fmt == 'opus':
            assert r['output']['block_ms'] == 20
        assert type(r['server_recv_unix_ms']) is int and type(r['server_send_unix_ms']) is int
        assert 0 < r['server_recv_unix_ms'] <= r['server_send_unix_ms']
        if self.start.get('models') is not True:
            assert 'model_catalog' not in r, 'unsolicited model inventory'
        if isinstance(self.start.get('after'), str):
            assert type(r.get('new_session')) is bool

    async def setting_command(self, name, args):
        offset = len(self.events)
        await self.send(type='command', name=name, args=args)
        return await self.wait('command', after=offset, name=name, args=args)

    async def current_model(self):
        offset = len(self.events)
        await self.send(type='current_model')
        return (await self.wait('current_model', after=offset))['current_model']

    async def select_model(self, model=None):
        """Pin the configured chat model for this session (section 11).

        Section 11 names no model, so a server that does not offer this one is
        conforming: leave its own default in place rather than failing. When the
        selection is made, the echoed `current_model` must confirm it.
        """
        model = MODEL if model is None else model
        if not model:
            return None
        catalog = self.ready.get('model_catalog', {})
        providers = catalog.get('providers', [])
        provider = next((p['slug'] for p in providers if model in p['models']), None)
        if providers and provider is None:
            return None  # the advertised catalog does not offer it
        args = [model, '--provider', provider, '--session'] if provider else [model, '--session']
        result = await self.setting_command('model', args)
        state = result['current_model']
        if 'error' in result and provider is None:
            return None  # nothing advertised it and the server refused; its default stands
        assert 'error' not in result, result  # the catalog offered it, so refusing is a failure
        if state['model'] != model:
            return None  # section 11: a refusal can arrive as reply text; the default stands
        assert not state['pending'], result
        assert provider is None or state['provider'] == provider, state
        return state

    def expect_announcement(self):
        """The next turn is an announcement: prepared speech with no transcript (section 9)."""
        self.transient_turns.add(None)

    async def send(self, data=None, **kwargs):
        frame = data if data is not None else kwargs
        if frame.get('type') == 'cancel' or (frame.get('type') == 'command' and frame.get('name') in ('new', 'reset')):
            # An interruption this device caused is not the person speaking ("Handling `turn_done.next_action`").
            tid = frame.get('turn_id')
            for t in ([self.turns[tid]] if tid in self.turns else [] if tid else self.turns.values()):
                t.ours = t.ours or not t.done
        if frame.get('type') == 'say' and isinstance(frame.get('text'), str) and frame['text'].strip():
            self.transient_turns.add(None)  # bind to the next thinking frame
        await self.ws.send_json(frame)

    async def _read(self):
        try:
            while True:
                msg = await self.ws.receive()
                if msg.type == aiohttp.WSMsgType.CLOSE:
                    # aiohttp may overwrite close_code with 1006 if acknowledging
                    # this frame fails. Keep the code the peer actually sent.
                    self.peer_close_code = msg.data
                    break
                if msg.type in (aiohttp.WSMsgType.CLOSED, aiohttp.WSMsgType.CLOSING):
                    break
                now = self.last_frame = time.monotonic()
                if msg.type == aiohttp.WSMsgType.BINARY:
                    self._audio(msg.data, now)
                elif msg.type == aiohttp.WSMsgType.TEXT:
                    assert self.key not in msg.data, 'server echoed API credential'
                    e = json.loads(msg.data)
                    assert isinstance(e, dict) and isinstance(e.get('type'), str), 'invalid JSON frame'
                    self.offending_frame = e
                    self._validate(e, now)
                    self.offending_frame = None
                    self.events.append(e)
                    await self._act(e)
                elif msg.type == aiohttp.WSMsgType.ERROR:
                    raise AssertionError('WebSocket transport failure')
                self.changed.set()
        except Exception as exc:
            self.failure = exc
        finally:
            self.closed = True
            self._drop_wake()
            if self.alarms.report == self.send:
                self.alarms.report = None
            self.changed.set()

    def _drop_wake(self):
        self.capture_generation += 1
        self.claim = None
        self.wake_buffer.clear()
        for task in (self.wake_task, self.denial_task):
            if task and task is not asyncio.current_task():
                task.cancel()
        self.wake_task = self.denial_task = None

    async def wake(self, pre_roll=b'', **signal):
        """Simulate one local detection and the room microphone during arbitration."""
        if self.closed or self.muted or self.activation or self.claim:
            return None
        if len(pre_roll) % 2:
            raise ValueError('pre-roll must contain whole PCM16 samples')
        self._drop_wake()
        claim = uuid.uuid4().hex
        self.claim = claim, self.models.active[0]
        self.wake_buffer.extend(pre_roll)
        self.pre_roll_bytes = len(pre_roll)
        self.deadline = time.monotonic() + 1
        await self.send(type='wake', claim_id=claim, wake_word=self.claim[1], **signal)
        if self.claim and self.claim[0] == claim:
            self.wake_task = asyncio.create_task(self._await_wake(claim))
            await self.send(type='state', state='arbitrating')
        return claim

    async def capture(self, pcm):
        """Inject PCM from the jig microphone, including while awaiting a decision."""
        if len(pcm) % 2:
            raise ValueError('capture must contain whole PCM16 samples')
        if self.closed or self.muted:
            return
        if self.claim:
            if time.monotonic() >= self.deadline:
                await self._resolve_wake(True)
            elif len(self.wake_buffer) + len(pcm) <= self.pre_roll_bytes + self.start['input_rate'] * 2:
                self.wake_buffer.extend(pcm)
                return
            else:
                self._drop_wake()
                await self.send(type='state', state='standby')
                return
        if self.activation:
            await self._send_samples(pcm, activation_only=True)

    async def _await_wake(self, claim):
        await asyncio.sleep(max(0, self.deadline - time.monotonic()))
        if self.claim and self.claim[0] == claim:
            await self._resolve_wake(True)

    async def _resolve_wake(self, proceed):
        # The headless microphone supplies silence between injected samples.
        # Fill to the detection clock so timer scheduling never drops a block.
        elapsed = min(1, max(0, time.monotonic() - (self.deadline - 1)))
        size = self.pre_roll_bytes + int(elapsed * self.start['input_rate']) * 2
        prefix = bytes(self.wake_buffer).ljust(size, b'\0')
        self._drop_wake()
        if self.muted or self.closed:
            return
        if not proceed:
            await self.send(type='state', state='wake_denied')
            self.denial_task = asyncio.create_task(self._end_denial())
            return
        generation = self.capture_generation
        async with self.audio_lock:
            if generation != self.capture_generation or self.closed or self.muted or self.ws.closed:
                return
            self.activation = True
            self.local_tones.append('listening')
            await self.send(type='state', state='listening')
            await self._write_samples(prefix, activation_only=True, generation=generation)
        self._start_ambient()

    async def _end_denial(self):
        await asyncio.sleep(1.5)
        if not self.activation and not self.closed:
            await self.send(type='state', state='standby')

    async def _switch_word(self, word):
        try:
            async with asyncio.timeout(28):
                async with self.wake_switch:
                    await self.models.switch(self.http, self.url, self.key, word)
            result = dict(status='ok')
        except ModelError as exc:
            result = dict(status='error', error=str(exc))
        except (TimeoutError, OSError):
            result = dict(status='error', error='download_failed')
        if not self.closed:
            await self.send(type='wake_word_set', phrase=word['phrase'], **result)

    async def _act(self, e):
        """What a conforming device does on receiving a validated server frame."""
        kind = e['type']
        turn = self.turns.get(e.get('turn_id'))
        if turn is not None and turn.applied:
            return
        if kind == 'ready':
            now = time.monotonic()
            offset = (e['server_recv_unix_ms'] + e['server_send_unix_ms']) / 2000 - (self.start_at + now) / 2
            await self.alarms.attach(self.send, offset)
        if kind == 'set_wake_word' or (kind == 'ready' and 'wake_word' in e):
            word = e if kind == 'set_wake_word' else e['wake_word']
            validate_wake_word(word, self.start['wake_word_format'])
            self.tasks.append(asyncio.create_task(self._switch_word(word)))
        elif kind in ('wake_grant', 'wake_deny') and self.claim == (e.get('claim_id'), e.get('wake_word')):
            await self._resolve_wake(time.monotonic() >= self.deadline or kind == 'wake_grant')
        elif kind == 'error' and e.get('error') == 'bad_wake' and self.claim:
            self._drop_wake()
            await self.send(type='state', state='standby')
        elif kind == 'speaking' or (kind == 'state' and e['state'] == 'speaking'):
            self.state_revision += 1
            if not self.muted and self.last_state != (e['turn_id'], 'speaking'):
                await self.send(type='state', turn_id=e['turn_id'], state='speaking')
                self.last_state = e['turn_id'], 'speaking'
        elif kind == 'state' and e['state'] in ('thinking', 'listening'):
            # A state that arrives while reply audio plays takes effect once it has drained.
            self.state_revision += 1
            self.tasks.append(asyncio.create_task(self._show(e['turn_id'], e['state'], self.state_revision)))
        elif kind == 'turn_done':
            t = self.turns[e['turn_id']]
            if t.applied:
                return  # an ending already applied: ignore later frames of the turn
            if t.drain:  # a second turn_done replaces the first: its pending action is dropped
                t.drain.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await t.drain
                t.drained.clear()
            t.drain = asyncio.create_task(self._drain(e['turn_id']))
            self.tasks.append(t.drain)
        elif kind == 'quiet':
            if self.activation and e['quiet_seconds'] >= QUIET_THRESHOLD:
                self._drop_wake()
                self.activation = False
                self.audio_tail = b''
                await self.stop_ambient()
                await self.send(type='state', state='standby')  # outside a turn: no turn_id
        elif kind == 'controls':
            # Section 12: apply what is valid, then report what the device now has.
            if type(e.get('muted')) is bool:
                await self.set_muted(e['muted'])
            await self.send_controls()  # no `volume`: the jig has no volume to set
        elif kind == 'client_diagnostics':
            await self.send({'type': 'client_diagnostics', 'request_id': e['request_id'],
                'version': _version(), 'build': os.environ.get('ARYA_TEST_BUILD') or 'dev', 'platform': 'arya-test',
                'diagnostics': {'muted': self.muted, 'activation': self.activation, 'connected': not self.closed}})
        elif kind == 'countdown' and 'deadline_unix_ms' in e:
            await self.alarms.receive(e)
        elif kind == 'countdown_cancel':
            await self.alarms.end(e['countdown_id'])

    async def send_controls(self):
        """Section 12: report what the device now has.

        A device created with ``auto_controls=False`` reports nothing of its own accord: the
        test sends every `controls` frame by hand, so that what the server answers a `set`
        with is the report the test chose and not a second, racing one from the jig."""
        if not self.auto_controls:
            return
        await self.send(type='controls', muted=self.muted)

    async def set_muted(self, muted):
        """Mute as the device's own control does; unmuting always lands in standby (sections 4 and 12)."""
        if muted == self.muted:
            return
        self._drop_wake()
        self.audio_tail = b''
        listening = self.activation
        self.muted, self.activation = muted, False
        await self.stop_ambient()
        if muted and listening:
            await self.send(type='endpointing', commit=True)  # what was already said is committed
        if time.monotonic() >= max((t.speaker_until for t in self.turns.values()), default=0):
            await self.send(type='state', state='standby')  # not while a reply plays: leaving `speaking` is reported at the drain

    async def _show(self, tid, state, revision):
        t = self.turns[tid]
        await asyncio.sleep(max(0, t.speaker_until - time.monotonic()))
        if revision == self.state_revision and not self.closed and not t.done and not t.interrupted and not self.muted:
            await self.send(type='state', turn_id=tid, state=state)
            self.last_state = tid, state

    def _audio(self, packet, now):
        assert self.pending_interruption is None, 'audio between interruption and completion'
        assert self.active_audio is not None, 'binary before speaking or after completion'
        t = self.turns[self.active_audio]
        if self.start.get('transcripts') is True and self.active_audio not in self.transient_turns:
            events = [e for e in self.events if e.get('turn_id') == self.active_audio]
            approval_question = any(e['type']=='approval_request' for e in events)
            # A confirm or error tone is reply audio with no text of its own,
            # so audio alone is allowed; text arriving after it is not.
            if not approval_question and not any(e['type']=='transcript' and e.get('role')=='assistant' and e.get('text') and not e.get('replay') for e in events):
                t.audio_before_text = True
        pcm = t.decoder.decode(packet) if t.decoder else packet
        assert pcm and len(pcm) % 2 == 0, 'invalid PCM16 reply'
        t.pcm.extend(pcm)
        t.first_audio = t.first_audio or now
        rate = self.start['output_rate']
        # 1.5s allowed lead plus 0.75s scheduling/transit tolerance.
        assert len(t.pcm)/(rate*2) <= now-t.first_audio+2.25, 'server audio exceeds playback lead'
        t.speaker_until = max(now, t.speaker_until) + len(pcm)/(rate*2)

    def _validate(self, e, now):
        kind = e['type']
        if kind == 'current_model' or (kind == 'command' and e.get('name') in ('model', 'reasoning')):
            self._validate_current_model(e.get('current_model'))
            if kind == 'command':
                assert isinstance(e.get('reply'), str) != isinstance(e.get('error'), str), e
        if kind == 'set_wake_word':
            assert 'wake_word_format' in self.start, 'set_wake_word sent to a device without wake_word_format'
            validate_wake_word(e, self.start['wake_word_format'])
        tid = e.get('turn_id')
        # Section 4: an applied ending isolates this turn from later activations.
        if tid in self.turns and self.turns[tid].applied:
            return
        if self.pending_interruption is not None and tid is not None:
            assert tid == self.pending_interruption and kind == 'turn_done', 'new/old turn frame before interrupted turn completes'
        if tid in self.turns and self.turns[tid].interrupted:
            assert kind == 'turn_done', 'frame after interruption'
        if kind == 'transcript':
            assert self.start.get('transcripts') is True, 'unsolicited transcript'
            assert e.get('role') in ('user', 'assistant') and isinstance(e.get('text'), str)
            assert isinstance(e.get('turn_id'), str) and e['turn_id']
            if e.get('replay'):
                assert not any(x['type'] in ('thinking', 'speaking', 'state') for x in self.events), 'replay after live output'
                if not e.get('message_id'):
                    assert e['role'] == 'assistant', 'user replay missing cursor'
                    assert self.snapshot_turn is None, 'multiple running-text snapshots'
                    assert not any(x['type'] in ('thinking', 'speaking', 'state') for x in self.events), 'snapshot after live output'
                    self.snapshot_turn = tid
                    self.turns.setdefault(tid, Turn()).resumed = True
                else:
                    assert self.snapshot_turn is None, 'history after running-text snapshot'
                return
        if kind in {'thinking', 'speaking', 'state', 'transcript', 'interrupted', 'turn_done'} or (kind == 'error' and 'turn_id' in e):
            tid = e.get('turn_id')
            assert isinstance(tid, str) and tid, f'{kind} missing turn_id'
            t = self.turns.setdefault(tid, Turn())
            seen = t.started or t.resumed
            t.started = t.started or kind != 'turn_done'
            # "Reconnecting during a turn": the server opens every turn with
            # `state` then `thinking`, so a resume with no reply text looks on
            # the wire like a turn starting. Only the test that reconnected
            # mid-turn knows which it is, and says so with `resume=`.
            if self.resume and tid == self.resume['turn_id']:
                t.resumed = True
            if t.resumed and not t.saw_thinking and kind not in ('state', 'thinking'):
                raise AssertionError('resumed live frame before state and thinking')
            if kind == 'thinking':
                if None in self.transient_turns:
                    self.transient_turns.remove(None)
                    self.transient_turns.add(tid)
                assert not t.done and not t.interrupted, 'liveness after terminal frame'
                count, reason = e.get('tool_calls'), e.get('reasoning_tokens')
                assert type(count) is int and count >= t.tool_calls
                assert reason is None or (type(reason) is int and reason >= (t.reasoning or 0))
                if not t.saw_thinking:
                    if t.resumed:
                        assert t.resume_state, 'resumed thinking before state'
                        baseline = self.resume if self.resume and tid == self.resume['turn_id'] else {}
                        assert count >= baseline.get('tool_calls', 0), 'resumed tool counter reset'
                        previous = baseline.get('reasoning_tokens')
                        assert previous is None or (reason is not None and reason >= previous), 'resumed reasoning counter reset'
                    else:
                        assert count == 0 and reason is None, 'initial counters not reset'
                t.saw_thinking = True
                assert not {'tools', 'arguments', 'results', 'reasoning'} & e.keys()
                t.tool_calls, t.reasoning = count, reason
            elif kind == 'state':
                t.resume_state = True
                assert e.get('state') in ('thinking', 'speaking', 'listening')
            elif kind == 'speaking':
                assert not t.done and not t.interrupted
                if None in self.transient_turns and not t.saw_thinking and not t.speaking:
                    # An announcement is prepared speech: `speaking` may open its turn.
                    self.transient_turns.remove(None)
                    self.transient_turns.add(tid)
                assert self.active_audio in (None, tid), 'interleaved untagged audio'
                if not t.speaking and self.start.get('audio_format') == 'opus':
                    t.decoder = Opus(self.start['output_rate'])
                t.speaking = True
                self.active_audio = tid
            elif kind == 'transcript':
                assert tid not in self.transient_turns, 'say emitted transcript'
                assert not t.failed and not t.done, 'transcript after terminal frame'
                if e['role'] == 'user':
                    assert e.get('message_id'), 'user transcript missing message_id'
                    assert any(x['type'] == 'thinking' and x.get('turn_id') == tid for x in self.events), 'user transcript before thinking'
                elif e.get('message_id'):
                    assert e['text'] == '' and not t.interrupted, 'invalid assistant closing transcript'
                else:
                    assert e['text'], 'empty transcript without cursor'
                    assert not t.audio_before_text, 'reply audio before live transcript text'
            elif kind == 'interrupted':
                t.interrupted, t.speaker_until = True, now
                self.pending_interruption = tid
                if self.active_audio == tid:
                    self.active_audio = None
            elif kind == 'error':
                t.failed = True
            elif kind == 'turn_done':
                # "Handling `turn_done.next_action`": the server sends only
                # listen or standby, and never on a failed or interrupted
                # turn. A client treats any other value as absent, so that is
                # what the drain acts on, but sending one is the server's fault.
                action = e.get('next_action')
                if 'next_action' in e:
                    assert action in ('listen', 'standby'), 'invalid next_action'
                # Ignore `next_action` on a `turn_done` for a turn the device never saw start.
                t.action = action if action in ('listen', 'standby') and seen else None
                if t.interrupted or t.failed:
                    assert 'next_action' not in e, 'terminal failure/interruption carries action'
                if self.pending_interruption == tid:
                    self.pending_interruption = None
                turn_events = [x for x in self.events if x.get('turn_id') == tid]
                pieces = [x for x in turn_events if x['type'] == 'transcript' and x.get('role') == 'assistant' and not x.get('replay')]
                if (pieces or self.snapshot_turn == tid) and not t.interrupted and not any(x['type']=='error' for x in turn_events):
                    assert pieces and pieces[-1].get('message_id') and pieces[-1]['text']=='', 'assistant reply missing closing transcript cursor'
                    assert sum(bool(x.get('message_id')) for x in pieces)==1, 'duplicate assistant closing cursor'
                t.done = e
                for approval in [a for a, turn in self.pending_approvals.items() if turn == tid]:
                    self._approval_settled(approval)
                if self.active_audio == tid:
                    self.active_audio = None
        if kind == 'error':
            assert isinstance(e.get('error'), str) and e['error'], 'missing spoken-safe error'
            assert 'Traceback (most recent call last)' not in e['error'], 'internal traceback exposed'
        if kind == 'countdown':
            assert isinstance(e.get('countdown_id'), str) and e['countdown_id']
            assert type(e.get('deadline_unix_ms')) in (int, float)
            assert type(e.get('ring_seconds')) in (int, float) and e['ring_seconds'] > 0
            assert e.get('sound') in ('alarm-1', 'alarm-2', 'alarm-3', 'alarm-4')
        if kind == 'quiet':
            assert type(e.get('quiet_seconds')) in (int, float) and e['quiet_seconds'] > 0, 'quiet without quiet_seconds'
        if kind == 'client_diagnostics':
            assert isinstance(e.get('request_id'), str) and e['request_id'], 'client_diagnostics without request_id'
        if kind == 'countdown_cancel':
            assert isinstance(e.get('countdown_id'), str) and e['countdown_id']
        if kind == 'controls':
            # Section 12: the server sends only the fields to change.
            assert {'muted', 'volume'} & e.keys(), 'controls with nothing to set'
            assert type(e.get('muted', False)) is bool, 'controls.muted is not a Boolean'
            volume = e.get('volume', 0)
            assert type(volume) in (int, float) and 0 <= volume <= 1, 'controls.volume is not a number from 0 to 1'
        if kind == 'approval_request':
            assert e.get('approval_id')
            assert isinstance(e.get('summary'), str) and isinstance(e.get('command'), str)
            assert e.get('choices') and set(e['choices']) <= {'once', 'session', 'always', 'deny'}
            # A reconnect repeats a still-pending approval under the same id.
            self.pending_approvals[e['approval_id']] = e.get('turn_id')
        if kind == 'approval_resolved':
            assert e.get('approval_id') and e.get('outcome') in ('approved', 'denied', 'expired', 'cancelled')
            self._approval_settled(e['approval_id'])

    def _approval_settled(self, approval_id):
        """Drop a pending approval and restart any absolute limit from zero."""
        if approval_id in self.pending_approvals:
            del self.pending_approvals[approval_id]
            self.approval_epoch += 1
            self.changed.set()

    async def wait(self, kind, *, after=0, timeout=25, **fields):
        epoch, deadline = self.approval_epoch, time.monotonic() + timeout
        while True:
            self.changed.clear()
            if self.failure:
                raise self.failure
            for e in self.events[after:]:
                if e['type'] == kind and all(e.get(k) == v for k, v in fields.items()):
                    return e
            if self.closed and kind == 'ready':
                errors = [e for e in self.events if e['type'] == 'error']
                if errors and errors[-1].get('error') == 'audio_unavailable':
                    assert self.start.get('audio_format') == 'opus', 'mandatory PCM16 unavailable'
                    assert self.ws.close_code == 4503, 'audio_unavailable must close 4503'
                    raise AudioUnavailable('4503 audio_unavailable: optional codec unavailable')
            assert not self.closed, f'socket closed ({self.ws.close_code}) waiting for {kind}; errors: {[e.get("error") for e in self.events if e["type"] == "error"]}'
            if self.approval_epoch != epoch:
                # Approvals: after `approval_resolved` an absolute limit of ours
                # starts again from zero.
                epoch, deadline = self.approval_epoch, time.monotonic() + timeout
            # Approvals: while one is pending we apply no turn limit of our own
            # except inactivity, which `thinking` frames keep fresh; the server
            # ends the wait, and its default `approvals.timeout` is 300 s.
            limit = deadline
            if self.pending_approvals:
                limit = self.last_frame + self.APPROVAL_INACTIVITY
            remaining = limit - time.monotonic()
            if remaining <= 0:
                waiting = ' with an approval pending' if self.pending_approvals else ''
                # Only protocol enums/booleans: never print requested text, IDs,
                # or arbitrary frame contents in a public CI failure summary.
                filters = {k: v for k, v in fields.items()
                           if (k == 'role' and v in ('user', 'assistant'))
                           or (k == 'state' and v in ('thinking', 'speaking', 'listening'))
                           or (k == 'replay' and isinstance(v, bool))}
                context = f' matching {filters}' if filters else ''
                # Fixed counters only; scope to this wait's offset and requested
                # turn, without exposing IDs, transcript text or custom types.
                counts = dict.fromkeys(('user', 'assistant', 'thinking', 'speaking',
                                        'interrupted', 'turn_done', 'set_wake_word', 'error'), 0)
                for e in self.events[after:]:
                    if 'turn_id' in fields and e.get('turn_id') != fields['turn_id']:
                        continue
                    label = e['type']
                    if label == 'transcript':
                        label = e.get('role') if e.get('role') in ('user', 'assistant') else None
                    elif label in ('user', 'assistant'):
                        continue
                    if label in counts:
                        counts[label] += 1
                observed = ' '.join(f'{k}={v if v <= 999 else "999+"}' for k, v in counts.items())
                scope = 'after,turn' if 'turn_id' in fields else 'after'
                raise TimeoutError(f'timed out after {timeout}s waiting for {kind}{context}{waiting}; events({scope}): {observed}')
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self.changed.wait(), remaining)

    async def quiet_for(self, seconds, forbidden):
        offset = len(self.events)
        await asyncio.sleep(seconds)
        if self.failure:
            raise self.failure
        assert not self.closed, 'unexpected close'
        assert not any(e['type'] in forbidden for e in self.events[offset:]), f'unexpected {forbidden}'

    async def _send_samples(self, data, *, activation_only=False):
        generation = self.capture_generation
        async with self.audio_lock:
            await self._write_samples(data, activation_only=activation_only, generation=generation)

    async def _write_samples(self, data, *, activation_only, generation):
        if self.closed or self.muted or generation != self.capture_generation or (activation_only and not self.activation):
            return
        if not self.encoder:
            if data:
                await self.ws.send_bytes(data)
            return
        block = self.start['input_rate'] // 50 * 2
        data = self.audio_tail + data
        end = len(data) // block * block
        self.audio_tail = data[end:]
        for pos in range(0, end, block):
            if self.closed or self.muted or generation != self.capture_generation or (activation_only and not self.activation):
                return
            await self.ws.send_bytes(self.encoder.encode(data[pos:pos+block]))

    async def pcm(self, data, *, activation_only=False):
        rate = self.start['input_rate']
        block = rate // 50 if self.encoder else rate * 30 // 1000
        size, seconds = block * 2, block/rate
        clock = asyncio.get_running_loop().time()
        for pos in range(0, len(data), size):
            frame = data[pos:pos+size].ljust(size, b'\0')
            if self.closed or self.muted or (activation_only and not self.activation):
                return
            await self._send_samples(frame, activation_only=activation_only)
            clock += seconds
            await asyncio.sleep(max(0, clock-asyncio.get_running_loop().time()))

    async def utterance(self, text, commit=True):
        assert not self.muted, 'cannot stream microphone while muted'
        if self.claim or self.denial_task:
            self._drop_wake()
        if not self.activation:
            self.activation = True
            await self.send(type='state', state='listening')  # outside a turn: no turn_id
        pcm = await speech(text, self.start['input_rate'])
        self.utterance_active = True
        await self.stop_ambient()
        try:
            offset = len(self.events)
            await self.pcm(pcm, activation_only=True)
            if self.encoder:  # flush codec lookahead without resetting its stream state
                await self.pcm(bytes(self.start['input_rate']//50*2*3), activation_only=True)
            if commit:
                await self.send(type='endpointing', commit=True)
            else:
                await self.pcm(bytes(self.start['input_rate']*2*5), activation_only=True)
        finally:
            self.utterance_active = False
            self._start_ambient()
        return offset

    def _start_ambient(self):
        if self.activation and not self.closed and not self.muted and not self.utterance_active:
            if self.ambient is None or self.ambient.done():
                self.ambient = asyncio.create_task(self._ambient())

    async def _ambient(self):
        # Test microphone fixture: room silence between synthesized utterances.
        while self.activation and not self.muted and not self.closed:
            await self.pcm(bytes(self.start['input_rate'] * 2 // 5), activation_only=True)

    async def stop_ambient(self):
        if self.ambient:
            self.ambient.cancel()
            with contextlib.suppress(asyncio.CancelledError, ConnectionError):
                await self.ambient
            self.ambient = None

    async def _drain(self, tid):
        t = self.turns[tid]
        try:
            await asyncio.sleep(max(0, t.speaker_until-time.monotonic()))
            if not self.closed:
                t.applied = True
                action = t.action
                if action == 'standby':
                    self._drop_wake()
                    self.activation = False
                    self.audio_tail = b''
                    await self.stop_ambient()
                elif not self.muted and (action == 'listen' or t.interrupted and not t.ours):
                    if self.claim or self.denial_task:
                        self._drop_wake()
                    self.activation = True
                await self.send(type='state', turn_id=tid,
                                state='listening' if self.activation and not self.muted else 'standby')
                self._start_ambient()
        finally:
            t.drained.set()

    async def finish(self, offset=0, audio=True, user=False):
        fields = {}
        if user:
            transcript = await self.wait('transcript', after=offset, role='user', timeout=60)
            fields['turn_id'] = transcript['turn_id']
        done = await self.wait('turn_done', after=offset, timeout=self.TURN_LIMIT, **fields)
        tid = done['turn_id']
        t = self.turns[tid]
        errors = [e for e in self.events[offset:] if e['type'] == 'error' and e.get('turn_id') == tid]
        assert not errors, 'live turn returned an error'
        if audio:
            assert len(t.pcm) > 0 and any(t.pcm), 'no audible reply PCM'
        # All of the reply's audio has arrived, so the drain is bounded by what
        # is left to play rather than by the turn limit.
        await asyncio.wait_for(t.drained.wait(), max(0, t.speaker_until - time.monotonic()) + 30)
        if t.action == 'standby':
            await self.stop_ambient()
        return done

    async def close(self):
        self.closed = True
        self.activation = False
        self._drop_wake()
        if self.alarms.report == self.send:
            self.alarms.report = None
        if self.owns_alarms:
            await self.alarms.close()
        await self.stop_ambient()
        if self.ws and not self.ws.closed:
            # Closing the socket ends the session. No cancel: teardown is not a request to stop the assistant.
            await self.ws.close()
        if self.reader:
            await self.reader
        for task in self.tasks:
            task.cancel()
        await asyncio.gather(*self.tasks, return_exceptions=True)
        if self.encoder:
            self.encoder.close()
        for t in self.turns.values():
            if t.decoder:
                t.decoder.close()
        if self.http:
            await self.http.close()
