"""Iter webcam channel. Share camera with voice.py when video mode is active.

A single exclusive lock protects the camera. While voice.py is filming, read its
latest atomic JPEG instead of accessing the device through another ffmpeg process.
Otherwise, capture a still on demand exactly as before. No new user task is started.
"""
import base64
import fcntl
import hashlib
import os
import stat
import subprocess
import sys
import time
import uuid
from pathlib import Path

INTERVAL = 3.0
MAX_AGE = 5.0
BASE = Path(os.getenv('ITER_CAMERA_DIR', '/tmp/iter-cam'))
FRAME = BASE / 'channel_latest.jpg'
STAMP = BASE / 'channel_last'
SHA = BASE / 'channel_sha'
LOCK = BASE / 'camera.lock'


def camera_input_options():
    if sys.platform.startswith('linux'):
        device = os.getenv('ITER_CAMERA_DEVICE', '/dev/video0')
        if device.isdecimal():
            device = '/dev/video' + device
        # Use the camera's supported native size and frame rate.
        return ['-f', 'v4l2', '-i', device]
    if sys.platform == 'darwin':
        device = os.getenv('ITER_CAMERA_DEVICE', '0')
        return ['-f', 'avfoundation', '-framerate', '30', '-video_size',
                '1280x720', '-i', device + ':none']
    raise RuntimeError(f'Unsupported webcam platform: {sys.platform}')


CAPTURE = [
    'ffmpeg', '-nostdin', '-hide_banner', '-loglevel', 'error',
    *camera_input_options(),
    '-an', '-y', '-frames:v', '1', '-q:v', '4',
]


def _prepare():
    BASE.mkdir(mode=0o700, parents=True, exist_ok=True)
    info = BASE.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid():
        raise RuntimeError(f'Unsafe camera directory: {BASE}')
    if info.st_mode & 0o077:
        BASE.chmod(0o700)  # Keep camera images private, including an old runtime directory.


def _fresh_frame():
    try:
        if time.time() - FRAME.stat().st_mtime <= MAX_AGE:
            data = FRAME.read_bytes()
            if data.startswith(b'\xff\xd8') and data.endswith(b'\xff\xd9'):
                return data
    except OSError:
        pass
    return None


def receive():
    _prepare()
    try:
        if time.time() - float(STAMP.read_text()) < INTERVAL:
            return None
    except (OSError, ValueError):
        pass
    STAMP.write_text(str(time.time()))
    with LOCK.open('a+b') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            # Voice or another capture owns the camera. Never try to open it again.
            data = _fresh_frame()
        else:
            temporary = BASE / ('.frame-' + uuid.uuid4().hex + '.jpg')
            try:
                result = subprocess.run(CAPTURE + [str(temporary)], capture_output=True,
                                        timeout=5, pass_fds=(lock.fileno(),))
                if result.returncode != 0:
                    return None  # Do not accidentally return an older frame.
                data = temporary.read_bytes()
                if not (data.startswith(b'\xff\xd8') and data.endswith(b'\xff\xd9')):
                    return None
                temporary.replace(FRAME)
            except (OSError, subprocess.TimeoutExpired):
                return None
            finally:
                temporary.unlink(missing_ok=True)
    if not data:
        return None
    sha = hashlib.sha1(data).hexdigest()[:8]
    try:
        if SHA.read_text() == sha:
            return None
    except OSError:
        pass
    SHA.write_text(sha)
    return {
        'message': {'role': 'user', 'content': [
            {'type': 'text', 'text': '[webcam] frame ' + time.strftime('%Y-%m-%d %H:%M:%S')},
            {'type': 'image_url', 'image_url': {
                'url': 'data:image/jpeg;base64,' + base64.b64encode(data).decode()}},
        ]},
        'user_task': False,
    }


def send(content):
    pass
