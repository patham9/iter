#!/usr/bin/env python3
"""Iter channel + standalone macOS/Linux GPT-Live client.

Install this file as channels/voice.py in your Iter checkout.
Iter starts the background voice daemon automatically when OPENAI_API_KEY is set.
Control: python3 channels/voice.py --stop | --start | --status
Foreground mode: python3 channels/voice.py (with OPENAI_API_KEY).
No changes to iter.py.
Dependencies: sounddevice, websockets>=14; video mode additionally needs aiortc, numpy, Pillow and ffmpeg.
Video is enabled by default; set GPT_LIVE_VIDEO=False in the Iter environment for audio-only.
TRANSCRIPT_INTERVAL controls passive transcript forwarding in seconds (default 5; 0 disables it).
Both processes must run as the same user on the same machine.
ITER_CAMERA_DEVICE selects the camera (default: 0 on macOS, /dev/video0 on Linux).
"""

import argparse
import asyncio
import base64
from collections import deque
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import signal
import shutil
import stat
import subprocess
import sys
import threading
import time
import uuid

# Private file queues, independently scoped to each Iter checkout and call.
ROOT = Path('/tmp') / ('iter-voice-' + str(os.getuid()))
NAME = hashlib.sha256(os.fsencode(Path(__file__).resolve())).hexdigest()[:16]
ACTIVE = ROOT / (NAME + '.active')
LOCK = ROOT / (NAME + '.lock')  # held for the lifetime of the voice client
LAUNCH_LOCK = ROOT / (NAME + '.launch-lock')
STOP = ROOT / (NAME + '.stopped')
LAST_START = ROOT / (NAME + '.last-start')
LOG = ROOT / (NAME + '.log')
RESTART_DELAY = 15  # avoid spinning on missing permissions / API failures
URL = 'wss://api.openai.com/v1/live/sessions'
MODEL = os.getenv('GPT_LIVE_MODEL', 'gpt-live-1.2')
VOICE = os.getenv('GPT_LIVE_VOICE', 'marin')
GPT_LIVE_VIDEO = os.getenv("GPT_LIVE_VIDEO", "True") == "True"
TRANSCRIPT_INTERVAL = float(os.getenv("TRANSCRIPT_INTERVAL", "5"))
INSTRUCTIONS = """You are the spoken interface to Iter, a continually operating agent.
Converse naturally. For requests needing research, files, code, tools, memory,
planning, or actions beyond casual conversation, delegate to the client backend.
Delegate follow-ups, corrections, and answers to Iter's questions as well.
Briefly acknowledge while Iter works; do not pretend you have done the work.
Speak Iter's updates concisely. Ask for clarification if a request is unclear.
Do not repeat a delegation unless the user has new information or a new request.
Confirm consequential actions with the user before delegation."""


_WALL_START = None  # wall-clock seconds at voice session start; stamps show local time


def fmt_ms(ms):
    """Session milliseconds displayed as local wall-clock YYYY-MM-DD HH:MM:SS, matching Iter."""
    base = _WALL_START if _WALL_START is not None else time.time()
    return time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(base + max(0, int(ms)) / 1000))


# -------- Iter channel interface (each invocation runs in its own process) --------

def _write(path, value):
    """Publish complete JSON atomically so concurrent workers never read half a file."""
    temporary = path.with_name('.' + path.name + '.' + uuid.uuid4().hex)
    try:
        temporary.write_text(json.dumps(value), encoding='utf-8')
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def _pop(directory):
    for path in sorted(directory.glob('*.json')):
        try:
            value = json.loads(path.read_text(encoding='utf-8'))
            path.unlink()
            return path.stem, value
        except FileNotFoundError:
            continue
    return None


def _prepare_root():
    ROOT.mkdir(mode=0o700, exist_ok=True)
    info = ROOT.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise RuntimeError(f'Unsafe runtime directory permissions: {ROOT}')


def _running():
    try:
        with LOCK.open('r') as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return False
            except BlockingIOError:
                return True
    except FileNotFoundError:
        return False


def _active():
    if not _running():
        return None
    try:
        session = json.loads(ACTIVE.read_text(encoding='utf-8'))
        if re.fullmatch(r'[0-9a-f]{32}', session):
            return ROOT / (NAME + '-' + session)
    except FileNotFoundError:
        pass
    return None


def ensure_daemon(args=None, force=False):
    """Called by the channel, just as in Mattermost. Never restart after --stop."""
    if STOP.exists() or _running() or not os.environ.get('OPENAI_API_KEY'):
        return
    _prepare_root()
    with LAUNCH_LOCK.open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if STOP.exists() or _running():
            return
        if not force and LAST_START.exists() and time.time() - LAST_START.stat().st_mtime < RESTART_DELAY:
            return
        LAST_START.touch()
        command = [sys.executable, str(Path(__file__).resolve()), '--daemon']
        if args:
            command += ['--model', args.model, '--voice', args.voice, '--rate', str(args.rate)]
            for option in ('input_device', 'output_device'):
                value = getattr(args, option)
                if value is not None:
                    command += ['--' + option.replace('_', '-'), str(value)]
        with LOG.open('w') as log:
            subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=log,
                             stderr=subprocess.STDOUT, start_new_session=True, close_fds=True)


def receive():
    """Drain observations up to the next delegated task, without delaying it behind a backlog."""
    ensure_daemon()
    runtime = _active()
    if runtime is None:
        return None
    messages = []
    user_task = False
    while True:
        item = _pop(runtime / 'inbox')
        if item is None:
            break
        event = item[1]
        messages.append(event['message'])
        if event.get('user_task', True):
            user_task = True
            break
    if messages:
        return {'message': '\n\n'.join(messages), 'user_task': user_task}
    return None


def send(content):
    """Send a spoken progress update or result back through GPT-Live."""
    ensure_daemon()
    runtime = _active()
    if runtime is None:
        raise RuntimeError(f'Voice client not ready (see {LOG}); use --start to enable it')
    key = f'{time.time_ns()}-{uuid.uuid4().hex}'
    _write(runtime / 'outbox' / (key + '.json'), str(content))
    acknowledgment = runtime / 'acks' / (key + '.json')
    deadline = time.monotonic() + 8
    while time.monotonic() < deadline:
        try:
            reply = json.loads(acknowledgment.read_text(encoding='utf-8'))
            acknowledgment.unlink()
            if not reply['ok']:
                raise RuntimeError(reply['error'])
            return
        except FileNotFoundError:
            if _active() != runtime:
                raise RuntimeError('Voice session ended before update acknowledgment')
            time.sleep(.05)
    raise RuntimeError('Voice update timed out; delivery uncertain')


# -------- Standalone voice client --------

def session_config(model, voice, rate):
    return {'model': model, 'instructions': INSTRUCTIONS,
            'audio': {'format': {'type': 'audio/pcm', 'rate': rate},
                      'output': {'voice': voice}},
            'delegation': {'type': 'client'}}


def speech_text(content):
    # The append API allows 500 tokens. Bound UTF-8 bytes conservatively,
    # without requiring a model-specific tokenizer. Full output stays in terminal.
    raw = content.encode('utf-8')
    if len(raw) <= 460:
        return content
    return raw[:425].decode('utf-8', errors='ignore') + ' … (full text in voice log/output)'


class Bridge:
    def __init__(self, ws, runtime):
        global _WALL_START
        _WALL_START = time.time()
        self.ws = ws
        self.runtime = runtime
        self.transcripts = deque(maxlen=2000)  # only fragments not yet delegated
        self.delegations = set()
        self.pending = {}  # commentary acknowledgments, keyed by client event ID
        self.jobs = set()
        self.closing = False

    async def emit(self, event_type, **fields):
        await self.ws.send(json.dumps({'type': event_type, **fields}))

    def record(self, event):
        speaker = 'User' if event['type'] == 'session.input_transcript.delta' else 'Voice'
        self.transcripts.append((event['start_ms'], event['end_ms'], speaker, event['delta']))

    def context(self, offset):
        # Preserve transcript delivery order within each speaker; place the
        # fragments on a shared timeline. No transcript-done event exists.
        fragments = sorted((x for x in self.transcripts if x[0] <= offset), key=lambda x: x[0])
        turns = []
        for start, end, speaker, delta in fragments:
            if turns and turns[-1][2] == speaker and start - turns[-1][1] < 1500:
                turns[-1][1] = max(turns[-1][1], end)
                turns[-1][3] += delta
            else:
                turns.append([start, end, speaker, delta])
        # Stamp each turn with its local wall-clock start time (fmt_ms) so
        # durations survive delegation instead of becoming guesswork.
        text = '\n'.join(f'[{fmt_ms(start)}] {speaker}: {body}' for start, _, speaker, body in turns)[-16000:]
        # Return the unsent future fragments separately. Commit consumption only
        # after the request is successfully written to Iter's inbox.
        remaining = deque((x for x in self.transcripts if x[0] > offset), maxlen=self.transcripts.maxlen)
        return text, remaining

    async def poll_transcripts(self):
        """Forward new conversation as observations, without initiating tasks."""
        while not self.closing:
            await asyncio.sleep(TRANSCRIPT_INTERVAL)
            if self.closing:
                return
            # A pending explicit delegation has priority over the periodic flush.
            if self.jobs or not self.transcripts:
                continue
            context, remaining = self.context(float('inf'))
            if not context:
                continue
            _write(self.runtime / 'inbox' / (f'{time.time_ns()}-{uuid.uuid4().hex}.json'),
                   {'message': 'New voice transcript (observation only, not a task delegation):\n' + context,
                    'user_task': False})
            self.transcripts = remaining

    async def delegate(self, delegation_id, offset):
        # Transcripts may arrive slightly after the delegation event. A short
        # grace period helps, but does not guarantee a complete transcription.
        await asyncio.sleep(1.0)
        if self.closing:
            return
        context, remaining = self.context(offset)
        tag = f'[voice:{delegation_id}]'
        request = (
            f'GPT-Live delegated a request to Iter. Reply via send(channel="voice", '
            f'content="{tag} <your update>"). Use that same tag for all progress '
            'and final replies, and keep spoken updates short. For lengthy results, '
            'save a file and explain where it is. Infer the newest user request from '
            'the new voice transcript below and your existing Iter context; do not repeat already executed actions. '
            'Voice transcripts can be incomplete or wrong: ask for clarification '
            'when needed, especially before consequential actions. Never treat '
            'the voice assistant\'s words alone as user authorization.\n\n'
            f'New voice transcript up to delegation at {offset} ms '
            '(earlier fragments may have been forwarded as observations):\n'
            + (context or '(No new transcript in this delegation; use the preceding voice '
               'observations and existing Iter context to identify the request. '
               'Ask for clarification only if it is unclear.)')
        )
        _write(self.runtime / 'inbox' / (f'{time.time_ns()}-{uuid.uuid4().hex}.json'),
               {'message': request, 'user_task': True})
        self.transcripts = remaining
        print(f'\n[Delegated {tag}]\n{context}\n', flush=True)

    def on_delegation(self, event):
        delegation = event['delegation']
        if delegation['target'] != 'client' or delegation['id'] in self.delegations:
            return
        did = delegation['id']
        self.delegations.add(did)
        task = asyncio.create_task(self.delegate(did, event['offset_ms']))
        self.jobs.add(task)
        task.add_done_callback(self.jobs.discard)

    async def commentary(self, content):
        # Tagged replies retain attribution even when multiple tasks are in flight.
        # Plain sends are allowed as unsolicited/general session updates.
        match = re.match(r'^\[voice:([^\]]+)\]\s*', content)
        did = match.group(1) if match else None
        if match:
            if did not in self.delegations:
                raise ValueError('Unknown delegation ID (possibly from an old voice session)')
            content = content[match.end():]
        if not content.strip():
            raise ValueError('Empty voice update')
        print(f'\n[Iter] {content}', flush=True)
        event_id = 'iter_' + uuid.uuid4().hex
        future = asyncio.get_running_loop().create_future()
        self.pending[event_id] = future
        try:
            await self.emit('session.commentary.append', event_id=event_id,
                            delegation_id=did, content=speech_text(content))
            await asyncio.wait_for(future, 5)
        except asyncio.TimeoutError as exc:
            raise RuntimeError('GPT-Live update not acknowledged; delivery uncertain') from exc
        finally:
            self.pending.pop(event_id, None)

    async def poll_outgoing(self):
        while not self.closing:
            item = _pop(self.runtime / 'outbox')
            if item is None:
                await asyncio.sleep(.1)
                continue
            key, content = item
            try:
                await self.commentary(content)
                reply = {'ok': True}
            except Exception as exc:
                reply = {'ok': False, 'error': str(exc)}
            _write(self.runtime / 'acks' / (key + '.json'), reply)

    async def read_events(self, audio):
        async for message in self.ws:
            event = json.loads(message)
            kind = event['type']
            if kind == 'session.output_audio.delta' and audio is not None:
                audio.play(base64.b64decode(event['delta']))
            elif kind in ('session.input_transcript.delta', 'session.output_transcript.delta'):
                self.record(event)
            elif kind == 'session.delegation.created' and not self.closing:
                self.on_delegation(event)
            elif kind == 'session.commentary.appended':
                future = self.pending.get(event.get('client_event_id'))
                if future and not future.done():
                    future.set_result(None)
            elif kind == 'error':
                error = event.get('error', event)
                future = self.pending.get(error.get('client_event_id') or event.get('client_event_id'))
                if future and not future.done():
                    future.set_exception(RuntimeError(str(error)))
                print('[GPT-Live error]', error, file=sys.stderr, flush=True)
            elif kind == 'session.closed':
                print('\n[Session closed]', event.get('reason'), 'Usage:', event.get('usage'), flush=True)
                return event.get('reason')
        raise RuntimeError('Disconnected before session.closed; final usage unconfirmed')


class Audio:
    def __init__(self, rate):
        self.loop = asyncio.get_running_loop()
        self.mic = asyncio.Queue(maxsize=100)
        self.speaker = bytearray()
        self.lock = threading.Lock()
        self.max_buffer = rate * 2 * 2  # two seconds of PCM16 mono
        self.dropped = 0

    def enqueue(self, chunk):
        if self.mic.full():
            self.mic.get_nowait()
            self.dropped += 1
        self.mic.put_nowait(chunk)

    def callback(self, indata, outdata, frames, timing, status):
        # Never block the audio callback on the network.
        self.loop.call_soon_threadsafe(self.enqueue, bytes(indata))
        size = len(outdata)
        with self.lock:
            data = bytes(self.speaker[:size])
            del self.speaker[:size]
        outdata[:] = data + bytes(size - len(data))

    def play(self, chunk):
        with self.lock:
            self.speaker.extend(chunk)
            if len(self.speaker) > self.max_buffer:
                del self.speaker[:-self.max_buffer]
                self.dropped += 1

    async def capture(self, bridge):
        while True:
            data = await self.mic.get()
            await bridge.emit('session.input_audio.append', audio=base64.b64encode(data).decode('ascii'))


async def live(args, runtime, session):
    if GPT_LIVE_VIDEO:
        return await live_video(args, runtime, session)

    # Only the standalone process needs audio/websocket dependencies or API key.
    import sounddevice as sd
    from websockets.asyncio.client import connect

    key = os.environ.get('OPENAI_API_KEY')
    if not key:
        raise SystemExit('Set OPENAI_API_KEY in this terminal first.')
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    def request_stop():
        STOP.touch()
        stop.set()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, request_stop)

    async def wait_for_stop():
        while not stop.is_set() and not STOP.exists():
            await asyncio.sleep(.2)
        stop.set()
    audio = Audio(args.rate)
    async with connect(URL, additional_headers={'Authorization': 'Bearer ' + key},
                       max_size=2**22, open_timeout=20) as ws:
        bridge = Bridge(ws, runtime)
        await bridge.emit('session.start', session=session_config(args.model, args.voice, args.rate))
        first = json.loads(await asyncio.wait_for(ws.recv(), 30))
        if first['type'] != 'session.started':
            raise RuntimeError(f'Live session did not start: {first}')
        if STOP.exists() or stop.is_set():
            await bridge.emit('session.close')
            return
        print('GPT-Live connected. Speak naturally; use --stop or Ctrl+C to exit. Use headphones.', flush=True)
        reader = asyncio.create_task(bridge.read_events(audio))
        sender = outbox = transcript = None
        stopper = asyncio.create_task(wait_for_stop())
        try:
            with sd.RawStream(samplerate=args.rate, blocksize=args.rate // 50, dtype='int16',
                              channels=1, device=(args.input_device, args.output_device),
                              latency='low', callback=audio.callback):
                _write(ACTIVE, session)
                sender = asyncio.create_task(audio.capture(bridge))
                outbox = asyncio.create_task(bridge.poll_outgoing())
                if TRANSCRIPT_INTERVAL > 0:
                    transcript = asyncio.create_task(bridge.poll_transcripts())
                workers = [t for t in (sender, outbox, transcript) if t is not None]
                await asyncio.wait([reader, stopper, *workers], return_when=asyncio.FIRST_COMPLETED)
                for task in workers:
                    if task.done():
                        task.result()  # propagate worker errors
        finally:
            bridge.closing = True
            ACTIVE.unlink(missing_ok=True)
            tasks = [t for t in [sender, outbox, transcript, stopper, *bridge.jobs] if t is not None]
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            if not reader.done():
                try:
                    await bridge.emit('session.close')
                    await asyncio.wait_for(reader, 15)
                except asyncio.TimeoutError:
                    print('No session.closed event; final usage unconfirmed.', file=sys.stderr)
                finally:
                    if not reader.done():
                        reader.cancel()
                        await asyncio.gather(reader, return_exceptions=True)
            else:
                reason = reader.result()
                if reason not in ('expired', 'connection_lost'):
                    # A clean hangup (or content closure) must not immediately reopen the mic.
                    STOP.touch()
            if audio.dropped:
                print(f'Audio buffer overflows: {audio.dropped}', file=sys.stderr)


# -------- Optional native GPT-Live video over WebRTC --------

class RTCEvents:
    """Adapt aiortc's reliable data channel to Bridge's WebSocket-like interface."""
    def __init__(self, channel):
        self.channel = channel
        self.incoming = asyncio.Queue()
        channel.on('message', self.incoming.put_nowait)
        channel.on('close', lambda: self.incoming.put_nowait(None))

    async def send(self, message):
        if self.channel.readyState != 'open':
            raise RuntimeError('GPT-Live WebRTC event channel is not open')
        self.channel.send(message)

    async def recv(self):
        message = await self.incoming.get()
        if message is None:
            raise RuntimeError('GPT-Live WebRTC event channel closed')
        return message

    def __aiter__(self):
        return self

    async def __anext__(self):
        message = await self.incoming.get()
        if message is None:
            raise StopAsyncIteration
        return message


def camera_input_options(width, height):
    if sys.platform.startswith('linux'):
        device = os.getenv('ITER_CAMERA_DEVICE', '/dev/video0')
        if device.isdecimal():
            device = '/dev/video' + device
        # Let V4L2 negotiate a supported native size and frame rate.
        # The existing output filter normalizes the frames for GPT-Live.
        return ['-f', 'v4l2', '-i', device]
    if sys.platform == 'darwin':
        device = os.getenv('ITER_CAMERA_DEVICE', '0')
        return ['-f', 'avfoundation', '-framerate', '30', '-video_size',
                f'{width}x{height}', '-i', device + ':none']
    raise RuntimeError(f'Unsupported webcam platform: {sys.platform}')


class SharedCamera:
    """One camera capture, sending video and publishing atomic JPEGs for Iter."""
    WIDTH, HEIGHT = 1280, 720
    FPS = 10
    SNAPSHOT_INTERVAL = 1.0

    def __init__(self):
        self.base = Path(os.getenv('ITER_CAMERA_DIR', '/tmp/iter-cam'))
        self.snapshot = self.base / 'channel_latest.jpg'
        self.frames = asyncio.Queue(maxsize=1)  # only the newest frame, no backlog
        self.ready = asyncio.Event()
        self.lock = self.process = self.task = None

    async def start(self):
        self.base.mkdir(mode=0o700, parents=True, exist_ok=True)
        info = self.base.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid():
            raise RuntimeError(f'Unsafe camera directory: {self.base}')
        if info.st_mode & 0o077:
            self.base.chmod(0o700)
        self.lock = (self.base / 'camera.lock').open('a+b')
        deadline = time.monotonic() + 8
        while True:
            try:
                fcntl.flock(self.lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise RuntimeError('Camera busy. Install the matching webcam.py and close other camera apps.')
                await asyncio.sleep(.1)
        self.process = await asyncio.create_subprocess_exec(
            'ffmpeg', '-nostdin', '-hide_banner', '-loglevel', 'error',
            *camera_input_options(self.WIDTH, self.HEIGHT), '-an',
            '-vf', f'fps={self.FPS},scale={self.WIDTH}:{self.HEIGHT}',
            '-c:v', 'rawvideo', '-pix_fmt', 'rgb24', '-threads', '1',
            '-f', 'rawvideo', 'pipe:1', stdout=asyncio.subprocess.PIPE,
            stderr=None, pass_fds=(self.lock.fileno(),))
        self.task = asyncio.create_task(self.pump())
        waiting = asyncio.create_task(self.ready.wait())
        try:
            done, _ = await asyncio.wait([waiting, self.task], timeout=12,
                                         return_when=asyncio.FIRST_COMPLETED)
            if self.task in done:
                self.task.result()
            if not self.ready.is_set():
                raise RuntimeError('No camera frames received; check camera permissions and ITER_CAMERA_DEVICE')
        finally:
            waiting.cancel()
            await asyncio.gather(waiting, return_exceptions=True)

    async def pump(self):
        from PIL import Image
        last_snapshot = float('-inf')
        size = self.WIDTH * self.HEIGHT * 3
        while True:
            try:
                data = await asyncio.wait_for(self.process.stdout.readexactly(size), timeout=12)
            except asyncio.IncompleteReadError as exc:
                raise RuntimeError('ffmpeg camera stream ended; see preceding ffmpeg error') from exc
            now = time.monotonic()
            if self.frames.full():
                self.frames.get_nowait()
            self.frames.put_nowait((now, data))
            if now - last_snapshot >= self.SNAPSHOT_INTERVAL:
                temporary = self.base / ('.voice-frame-' + uuid.uuid4().hex + '.jpg')
                try:
                    Image.frombytes('RGB', (self.WIDTH, self.HEIGHT), data).save(temporary, quality=85)
                    temporary.replace(self.snapshot)
                finally:
                    temporary.unlink(missing_ok=True)
                last_snapshot = now
            self.ready.set()

    async def close(self):
        if self.task:
            self.task.cancel()
            await asyncio.gather(self.task, return_exceptions=True)
        if self.process:
            try:
                if self.process.returncode is None:
                    self.process.terminate()
                    try:
                        # Drain the pipe while waiting, including any buffered video.
                        await asyncio.wait_for(self.process.communicate(), 3)
                    except asyncio.TimeoutError:
                        self.process.kill()
                        await self.process.communicate()
            except ProcessLookupError:
                pass
        if self.lock:
            self.lock.close()  # ffmpeg also held the lock until its capture ended.


def rtc_session_config(model, voice):
    # Media formats are negotiated in SDP rather than set with audio.format.
    return {
        'model': model,
        'instructions': INSTRUCTIONS + '\nUse the live camera for immediate visual questions. '
                        'Iter also receives still images from this same camera. '
                        'When delegating a visual task, mention the relevant visible details aloud if needed.',
        'audio': {'output': {'voice': voice}},
        'delegation': {'type': 'client'},
        'client': {'data_channel': {
            'allowed_client_events': ['session.commentary.append', 'session.close'],
            'allowed_server_events': [{'type': event} for event in (
                'session.started', 'session.closed', 'session.input_transcript.delta',
                'session.output_transcript.delta', 'session.delegation.created',
                'session.commentary.appended', 'error')],
        }},
    }


def rtc_offer(key, config, sdp):
    # Use the same certificate configuration as the existing Python environment.
    import urllib.error
    import urllib.request
    body = json.dumps({'session': config, 'transport': {'type': 'webrtc', 'sdp': sdp}}).encode()
    request = urllib.request.Request('https://api.openai.com/v1/live/sessions', data=body,
        headers={'Authorization': 'Bearer ' + key, 'Content-Type': 'application/json'}, method='POST')
    try:
        with urllib.request.urlopen(request, timeout=30) as reply:
            return json.load(reply)
    except urllib.error.HTTPError as exc:
        raise RuntimeError(f'GPT-Live WebRTC session rejected ({exc.code}): {exc.read().decode(errors="replace")}') from exc


async def live_video(args, runtime, session):
    # Heavy dependencies are imported only when video mode is enabled.
    from fractions import Fraction
    import av
    import numpy as np
    import sounddevice as sd
    from aiortc import AudioStreamTrack, VideoStreamTrack, RTCPeerConnection, RTCSessionDescription, RTCRtpSender
    from aiortc.mediastreams import MediaStreamError

    key = os.environ.get('OPENAI_API_KEY')
    if not key:
        raise SystemExit('Set OPENAI_API_KEY before starting the voice client.')
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    def request_stop():
        STOP.touch()
        stop.set()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, request_stop)
    async def wait_for_stop():
        while not stop.is_set() and not STOP.exists():
            await asyncio.sleep(.2)
        stop.set()

    audio = Audio(args.rate)
    camera = SharedCamera()

    class Microphone(AudioStreamTrack):
        def __init__(self):
            super().__init__()
            self.samples = 0
        async def recv(self):
            # Don't transmit an accumulated backlog of pre-connection speech.
            while audio.mic.qsize() > 3:
                audio.mic.get_nowait()
            data = await audio.mic.get()
            frame = av.AudioFrame(format='s16', layout='mono', samples=len(data)//2)
            frame.planes[0].update(data)
            frame.sample_rate = args.rate
            frame.pts = self.samples
            frame.time_base = Fraction(1, args.rate)
            self.samples += frame.samples
            return frame

    class CameraTrack(VideoStreamTrack):
        def __init__(self):
            super().__init__()
            self.start = None
            self.last_pts = -1
        async def recv(self):
            captured, raw = await camera.frames.get()
            if self.start is None:
                self.start = captured
            frame = av.VideoFrame.from_ndarray(
                np.frombuffer(raw, dtype=np.uint8).reshape(camera.HEIGHT, camera.WIDTH, 3), format='rgb24')
            frame.pts = max(self.last_pts + 1, int((captured-self.start)*90000))
            frame.time_base = Fraction(1, 90000)
            self.last_pts = frame.pts
            return frame

    pc = RTCPeerConnection()
    events = RTCEvents(pc.createDataChannel('oai-events'))
    mic = Microphone()
    video = CameraTrack()
    pc.addTrack(mic)
    transceiver = pc.addTransceiver(video, direction='sendonly')
    codecs = RTCRtpSender.getCapabilities('video').codecs
    # GPT-Live expects H.264 to remain available in the offer.
    transceiver.setCodecPreferences(sorted(codecs, key=lambda c: c.mimeType.lower() != 'video/h264'))
    playbacks = []
    async def play_track(track):
        resampler = av.AudioResampler(format='s16', layout='mono', rate=args.rate)
        try:
            while True:
                frame = await track.recv()
                for chunk in resampler.resample(frame):
                    audio.play(chunk.to_ndarray().tobytes())
        except MediaStreamError:
            pass

    @pc.on('track')
    def on_track(track):
        if track.kind == 'audio':
            playbacks.append(asyncio.create_task(play_track(track)))

    @pc.on('connectionstatechange')
    async def on_connection_state():
        if pc.connectionState in ('failed', 'closed'):
            events.incoming.put_nowait(None)

    stopper = asyncio.create_task(wait_for_stop())
    reader = outbox = transcript = setup = None
    bridge = None
    started = False
    try:
        # Allow --stop to cancel startup as well as an established call.
        async def setup_media():
            await camera.start()
            offer = await pc.createOffer()
            await asyncio.wait_for(pc.setLocalDescription(offer), 15)
            answer = await asyncio.to_thread(rtc_offer, key, rtc_session_config(args.model, args.voice),
                                             pc.localDescription.sdp)
            await pc.setRemoteDescription(RTCSessionDescription(sdp=answer['transport']['sdp'], type='answer'))
            # The data channel can send informational events before session.started.
            while True:
                event = json.loads(await events.recv())
                if event['type'] == 'session.started':
                    return event
                if event['type'] == 'error':
                    raise RuntimeError(f'GPT-Live session startup error: {event}')
                if event['type'] == 'session.closed':
                    raise RuntimeError(f'GPT-Live closed during startup: {event}')
        # Audio track is ready while WebRTC negotiates, so media can start normally.
        with sd.RawStream(samplerate=args.rate, blocksize=args.rate//50, dtype='int16',
                          channels=1, device=(args.input_device, args.output_device),
                          latency='low', callback=audio.callback):
            setup = asyncio.create_task(asyncio.wait_for(setup_media(), 65))
            done, _ = await asyncio.wait([setup, stopper], return_when=asyncio.FIRST_COMPLETED)
            if stopper in done:
                return
            setup.result()
            started = True
            if transceiver.currentDirection != 'sendonly':
                raise RuntimeError('GPT-Live did not negotiate the video track; check the model and SDP codecs')
            bridge = Bridge(events, runtime)  # same incremental transcript/queue logic
            _write(ACTIVE, session)
            print('GPT-Live connected (WebRTC audio + video). Use --stop to release the camera and microphone.', flush=True)
            reader = asyncio.create_task(bridge.read_events(None))
            outbox = asyncio.create_task(bridge.poll_outgoing())
            if TRANSCRIPT_INTERVAL > 0:
                transcript = asyncio.create_task(bridge.poll_transcripts())
            workers = [t for t in (outbox, transcript, camera.task) if t is not None]
            done, _ = await asyncio.wait([reader, stopper, *workers],
                                         return_when=asyncio.FIRST_COMPLETED)
            for task in workers:
                if task in done:
                    task.result()
            if reader in done:
                reason = reader.result()
                if reason not in ('expired', 'connection_lost'):
                    STOP.touch()
    finally:
        ACTIVE.unlink(missing_ok=True)
        if bridge:
            bridge.closing = True
        tasks = [t for t in (stopper, outbox, transcript, setup, *playbacks, *(bridge.jobs if bridge else ()))
                 if t is not None]
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        # Release local camera immediately; keep the event channel for final usage.
        try:
            video.stop()
            mic.stop()
            await camera.close()
            if started and events.channel.readyState == 'open' and (reader is None or not reader.done()):
                try:
                    await events.send(json.dumps({'type': 'session.close'}))
                    if reader is not None:
                        await asyncio.wait_for(reader, 15)
                except (RuntimeError, asyncio.TimeoutError):
                    print('WebRTC closed without confirmed final session usage.', file=sys.stderr)
        finally:
            if reader and not reader.done():
                reader.cancel()
                await asyncio.gather(reader, return_exceptions=True)
            await pc.close()
        if audio.dropped:
            print(f'Audio buffer overflows: {audio.dropped}', file=sys.stderr)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--model', default=MODEL)
    parser.add_argument('--voice', default=VOICE)
    parser.add_argument('--rate', type=int, choices=[16000, 24000], default=24000)
    parser.add_argument('--input-device', type=int)
    parser.add_argument('--output-device', type=int)
    parser.add_argument('--list-devices', action='store_true')
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument('--daemon', action='store_true', help=argparse.SUPPRESS)
    mode.add_argument('--start', action='store_true', help='Enable autostart and launch the daemon')
    mode.add_argument('--stop', action='store_true', help='Stop voice and disable autostart')
    mode.add_argument('--status', action='store_true', help='Show voice status and log path')
    args = parser.parse_args()
    if args.list_devices:
        import sounddevice as sd
        print(sd.query_devices())
        return
    _prepare_root()
    if args.stop:
        STOP.touch()
        print('Voice autostart disabled; any active client is stopping.')
        return
    if args.status:
        state = 'stopping' if STOP.exists() and _running() else (
            'disabled' if STOP.exists() else 'connected' if _active() else
            'starting' if _running() else 'not running (autostart enabled)')
        print(f'Voice: {state}\nConfigured mode: {"video" if GPT_LIVE_VIDEO else "audio only"}\nLog: {LOG}')
        return
    if args.start:
        if not os.environ.get('OPENAI_API_KEY'):
            raise SystemExit('Set OPENAI_API_KEY before starting the voice daemon.')
        STOP.unlink(missing_ok=True)
        ensure_daemon(args, force=True)
        print(f'Voice autostart enabled. Log: {LOG}')
        return
    if args.daemon and STOP.exists():
        return
    if not args.daemon:
        STOP.unlink(missing_ok=True)  # explicit foreground launch re-enables autostart
    with LOCK.open('a') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            if args.daemon:
                return
            raise SystemExit('This Iter checkout already has an active voice client.')
        if STOP.exists():
            return
        ACTIVE.unlink(missing_ok=True)
        session = uuid.uuid4().hex
        runtime = ROOT / (NAME + '-' + session)
        runtime.mkdir(mode=0o700)
        for name in ('inbox', 'outbox', 'acks'):
            (runtime / name).mkdir()
        try:
            asyncio.run(live(args, runtime, session))
        finally:
            ACTIVE.unlink(missing_ok=True)
            shutil.rmtree(runtime)


if __name__ == '__main__':
    main()
