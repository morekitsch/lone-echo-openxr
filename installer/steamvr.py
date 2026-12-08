"""Linux SteamVR launch adapter: temporary manifests and local socket handoff."""
import ctypes
import json
import os
from pathlib import Path
import select
import shlex
import signal
import socket
import subprocess
import sys
import tempfile
import time

TITLES = {'le1': 'Lone Echo', 'le2': 'Lone Echo II'}
LIMIT = 65536
GATE = ('import os,sys\n'
        'fd=int(sys.argv[1]); ready=os.read(fd,1); os.close(fd)\n'
        'if ready != b"1": sys.exit(1)\n'
        'os.execvpe(sys.argv[2],sys.argv[2:],os.environ)\n')


def host_launcher(python, arguments, key=None):
    if not python or not Path(python).is_absolute():
        raise ValueError('Steam launcher requires an absolute Python interpreter path')
    command = shlex.join([str(python), *map(str, arguments)])
    export = f'export STEAMVR_APPKEY={shlex.quote(key)}\n' if key else ''
    forwarding = f'--env=STEAMVR_APPKEY={shlex.quote(key)} ' if key else ''
    return ('#!/bin/sh\nset -eu\n'+export+
            'if [ -n "${PRESSURE_VESSEL_RUNTIME:-}" ]; then\n'
            '  exec steam-runtime-launch-client --alongside-steam --host '
            f'{forwarding}-- {command}\nfi\nexec {command}\n').encode()


class FunctionTable(ctypes.Structure):
    _fields_ = [
        ('add', ctypes.CFUNCTYPE(ctypes.c_int, ctypes.c_char_p, ctypes.c_bool)),
        ('remove', ctypes.c_void_p),
        ('installed', ctypes.CFUNCTYPE(ctypes.c_bool, ctypes.c_char_p)),
        ('count', ctypes.c_void_p), ('key_by_index', ctypes.c_void_p),
        ('key_by_pid', ctypes.c_void_p),
        ('launch', ctypes.CFUNCTYPE(ctypes.c_int, ctypes.c_char_p)),
    ]


class Client:
    def __init__(self, library):
        self.library = ctypes.CDLL(str(library))
        self.library.VR_InitInternal2.argtypes = [ctypes.POINTER(ctypes.c_int), ctypes.c_int, ctypes.c_char_p]
        self.library.VR_InitInternal2.restype = ctypes.c_uint32
        self.library.VR_GetGenericInterface.argtypes = [ctypes.c_char_p, ctypes.POINTER(ctypes.c_int)]
        self.library.VR_GetGenericInterface.restype = ctypes.c_void_p
        self.library.VR_ShutdownInternal.argtypes = []
        self.library.VR_ShutdownInternal.restype = None
        error = ctypes.c_int()
        self.library.VR_InitInternal2(ctypes.byref(error), 4, None)  # Utility, never a scene/overlay.
        if error.value:
            raise ValueError(f'Start SteamVR and connect your headset first (OpenVR error {error.value}).')
        try:
            for version in (b'FnTable:IVRApplications_008', b'FnTable:IVRApplications_007'):
                error.value = 0
                pointer = self.library.VR_GetGenericInterface(version, ctypes.byref(error))
                if pointer and not error.value:
                    self.table = ctypes.cast(pointer, ctypes.POINTER(FunctionTable)).contents
                    break
            else:
                raise ValueError(f'SteamVR has no supported IVRApplications interface ({error.value})')
        except Exception:
            self.close()
            raise

    def close(self):
        self.library.VR_ShutdownInternal()

    def register(self, path, key):
        # Re-add the same temporary manifest to refresh its current launcher.
        result = self.table.add(str(path).encode(), True)
        if result or not self.table.installed(key.encode()):
            raise ValueError(f'SteamVR could not register the launch manifest ({result})')

    def launch(self, key):
        result = self.table.launch(key.encode())
        if result:
            raise ValueError(f'SteamVR could not launch the game ({result})')


def _send(channel, message):
    data = json.dumps(message).encode()+b'\n'
    if len(data) > LIMIT:
        raise ValueError('SteamVR launch message is too large')
    channel.sendall(data)


def _read(reader):
    data = reader.readline(LIMIT+1)
    if not data or len(data) > LIMIT or not data.endswith(b'\n'):
        raise ValueError('SteamVR worker disconnected or sent an invalid message')
    message = json.loads(data)
    if not isinstance(message, dict):
        raise ValueError('Invalid SteamVR launch message')
    if 'error' in message:
        raise ValueError('SteamVR worker: '+str(message['error']))
    return message


def group_alive(pid):
    for path in Path('/proc').glob('[0-9]*/stat'):
        try:
            fields = path.read_text().rsplit(')', 1)[1].split()
            if int(fields[2]) == pid and fields[0] not in ('Z', 'X'):
                return True
        except (OSError, ValueError, IndexError):
            pass
    return False


def stop(request, pid, log=None, env=None):
    """Stop only the dedicated prefix and the worker's reported process group."""
    if type(pid) is not int or pid <= 1 or pid == os.getpgrp():
        return
    try:
        subprocess.run([str(Path(request['proton'])/'files/bin/wineserver'), '-k'],
                       env=(os.environ if env is None else env) | {'WINEPREFIX': str(Path(request['prefix'])/'pfx')},
                       stdout=log or subprocess.DEVNULL, stderr=log or subprocess.DEVNULL, timeout=10, check=True)
    except (OSError, subprocess.SubprocessError) as error:
        if log:
            log.write(f'Wine shutdown failed: {error}\n'.encode())
    for sig in (signal.SIGTERM, signal.SIGKILL):
        try:
            os.killpg(pid, sig)
        except ProcessLookupError:
            return
        deadline = time.monotonic()+2
        while group_alive(pid):
            if time.monotonic() >= deadline:
                break
            time.sleep(0.05)
        else:
            return
    raise ValueError(f'Game process group {pid} did not stop')


def exchange(channel, request, lock):
    """Transfer ownership of the existing flock, then acknowledge the game PID."""
    pid = None
    try:
        socket.send_fds(channel, [b'L'], [lock.fileno()])
        _send(channel, request)
        with channel.makefile('rb') as reader:
            pid = _read(reader).get('pid')
            if type(pid) is not int or pid <= 1:
                raise ValueError('SteamVR worker did not report a valid PID')
            channel.sendall(b'1')  # The game is gated until its PID is known here.
            channel.settimeout(None)
            code = _read(reader).get('exit')
            if type(code) is not int:
                raise ValueError('SteamVR worker did not report an exit code')
            return code if 0 <= code <= 255 else 1
    except BaseException:
        try:
            channel.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        stop(request, pid)
        raise


def _worker(channel):
    message, fds, flags, _ = socket.recv_fds(channel, 1, 1)
    if message != b'L' or len(fds) != 1 or flags & socket.MSG_CTRUNC:
        for fd in fds:
            os.close(fd)
        raise ValueError('Missing Steam game lock')
    os.set_inheritable(fds[0], False)
    with os.fdopen(fds[0], 'rb'), channel.makefile('rb') as reader:
        request = _read(reader)
        if os.environ.get('STEAMVR_APPKEY') != request['app_key']:
            raise ValueError('Worker must be started by its registered SteamVR manifest')
        env = os.environ.copy()
        for key, value in request['env'].items():
            if value is None:
                env.pop(key, None)
            else:
                env[key] = value
        with Path(request['log']).open('wb') as log:
            read_fd, write_fd = os.pipe()
            process = None
            try:
                process = subprocess.Popen([request['python'], '-c', GATE, str(read_fd), *request['command']],
                    pass_fds=(read_fd,), cwd=request['cwd'], env=env, stdout=log, stderr=subprocess.STDOUT,
                    start_new_session=True)
                _send(channel, {'pid': process.pid})
                if channel.recv(1) != b'1':
                    raise KeyboardInterrupt
                os.write(write_fd, b'1')
                deadline = time.monotonic()+request['timeout'] if request.get('timeout') else None
                while True:
                    if select.select([channel], [], [], 0)[0]:
                        raise KeyboardInterrupt
                    if deadline is not None and time.monotonic() >= deadline:
                        raise KeyboardInterrupt
                    try:
                        code = process.wait(timeout=0.2)
                        break
                    except subprocess.TimeoutExpired:
                        pass
            except KeyboardInterrupt:
                code = 124
            finally:
                os.close(read_fd)
                os.close(write_fd)
                if process is not None and (process.poll() is None or group_alive(process.pid)):
                    stop(request, process.pid, log, env)
                    process.wait(timeout=5)
        try:
            _send(channel, {'exit': code})
        except OSError:
            pass  # Parent was stopped; the shared game lock is released on exit.
        return code


def worker(channel):
    try:
        return _worker(channel)
    except (OSError, ValueError, KeyError, subprocess.SubprocessError) as error:
        try:
            _send(channel, {'error': str(error)})
        except OSError:
            pass
        return 1


def launch(package, game, entry, runtime, request, lock):
    """Use an ephemeral helper; SteamVR never reloads it after a restart."""
    request = dict(request, app_key=f'lone-echo-openxr.{game}.{entry["identity"]["appid"]}')
    key = request['app_key']
    image = Path(entry['path']).parent/'grid'/f'{entry["identity"]["appid"]}.png'
    if not image.is_file():
        image = package/'artwork'/game/'landscape.png'
    with tempfile.TemporaryDirectory(prefix='le-vr-', dir='/tmp') as directory, socket.socket(socket.AF_UNIX) as listener:
        root = Path(directory)
        address = root/'launch.sock'
        listener.bind(str(address))
        listener.listen(1)
        listener.settimeout(60)
        launcher = root/'launch.sh'
        launcher.write_bytes(host_launcher(request['python'], [package/'steamvr.py', address], key))
        manifest = package/'state'/game/'steam-launch.vrmanifest'
        if manifest.is_symlink():
            raise ValueError(f'Refusing a symlink for the SteamVR manifest: {manifest}')
        manifest.parent.mkdir(parents=True, exist_ok=True)
        api = Client(Path(runtime).parent/'bin/linux64/libopenvr_api.so')
        try:
            manifest.write_text(json.dumps({'applications': [{
                'app_key': key, 'launch_type': 'binary', 'binary_path_linux': '/bin/sh',
                'arguments': shlex.quote(str(launcher)), 'working_directory': str(package),
                'image_path': str(image), 'is_hidden': True,
                'strings': {'en_us': {'name': TITLES[game]}},
            }]}))
            api.register(manifest, key)
            api.launch(key)
            with listener.accept()[0] as channel:
                channel.settimeout(60)
                return exchange(channel, request, lock)
        finally:
            api.close()
            manifest.unlink(missing_ok=True)


if __name__ == '__main__':
    try:
        with socket.socket(socket.AF_UNIX) as channel:
            channel.connect(sys.argv[1])
            sys.exit(worker(channel))
    except (OSError, ValueError, KeyError, IndexError, subprocess.SubprocessError) as error:
        sys.exit(f'Stopped: {error}')
