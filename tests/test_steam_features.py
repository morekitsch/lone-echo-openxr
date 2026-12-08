"""Steam integration contracts, isolated profiles, and real local IPC processes."""
from argparse import Namespace
import contextlib
import hashlib
import io
import zipfile
import json
import os
from pathlib import Path
import shutil
import shlex
import signal
import socket
import struct
import subprocess
import sys
import tempfile
import time
import unittest
import zlib
from unittest.mock import patch

SOURCE = Path(__file__).resolve().parents[1]
INSTALLER = SOURCE/'installer' if (SOURCE/'installer').is_dir() else SOURCE.parent
sys.path.insert(0, str(INSTALLER))
import echo_setup as setup
import steam_shortcuts as shortcuts
import steamvr

PNG = (INSTALLER/'icons/le1.png').read_bytes()


class BundledArtworkTests(unittest.TestCase):
    def test_both_games_ship_four_complete_png_images(self):
        for game in ('le1', 'le2'):
            folder = INSTALLER/'artwork'/game
            self.assertEqual({p.name for p in folder.iterdir()}, {'portrait.png', 'landscape.png', 'hero.png', 'logo.png'})
            for name, dimensions in (('portrait', (600, 900)), ('landscape', (920, 430)), ('hero', (1920, 620)), ('logo', None)):
                data = (folder/f'{name}.png').read_bytes()
                with self.subTest(game=game, asset=name):
                    self.assertEqual(data[:8], b'\x89PNG\r\n\x1a\n')
                    width, height = struct.unpack('>II', data[16:24])
                    self.assertGreater(width, 0); self.assertGreater(height, 0)
                    if dimensions: self.assertEqual((width, height), dimensions)
                    cursor, compressed = 8, b''
                    while cursor < len(data):
                        size = struct.unpack('>I', data[cursor:cursor+4])[0]
                        kind = data[cursor+4:cursor+8]; payload = data[cursor+8:cursor+8+size]
                        crc = struct.unpack('>I', data[cursor+8+size:cursor+12+size])[0]
                        self.assertEqual(zlib.crc32(kind+payload), crc)
                        if kind == b'IDAT': compressed += payload
                        cursor += size+12
                        if kind == b'IEND': break
                    self.assertEqual(kind, b'IEND'); self.assertEqual(cursor, len(data))
                    self.assertTrue(zlib.decompress(compressed))


@unittest.skipUnless(shutil.which('cc') and os.name != 'nt', 'C compiler and Linux ABI required')
class OpenVrAbiTests(unittest.TestCase):
    def test_real_ctypes_calls_fallback_and_error_propagation(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root/'openvr.c'
            source.write_text(r'''
#include <stdbool.h>
#include <stdio.h>
#include <stdint.h>
#include <string.h>
static int stopped, launch_result, registered, adds, removes;
static char manifest_path[4096];
static int add(const char *path, bool temporary) {
 if (!temporary) return 107;
 if (registered && strcmp(path, manifest_path) != 0) return 100;
 snprintf(manifest_path, sizeof(manifest_path), "%s", path);
 registered = 1; adds++; return 0;
}
static int remove_manifest(const char *path) { removes++; return 107; }
static bool installed(const char *key) { return registered && strcmp(key, "test.app") == 0; }
static int launch(const char *key) { return launch_result; }
static struct {
 int (*add)(const char *, bool); int (*remove)(const char *);
 bool (*installed)(const char *); void *count, *by_index, *by_pid;
 int (*launch)(const char *);
} table = {add, remove_manifest, installed, 0, 0, 0, launch};
uint32_t VR_InitInternal2(int *error, int type, const char *info) { *error = type == 4 ? 0 : 1; return 1; }
void *VR_GetGenericInterface(const char *version, int *error) {
 if (strcmp(version, "FnTable:IVRApplications_007") == 0) { *error = 0; return &table; }
 *error = 105; return 0;
}
void VR_ShutdownInternal(void) { stopped++; }
int shutdown_count(void) { return stopped; }
int add_count(void) { return adds; }
int remove_count(void) { return removes; }
void set_launch_result(int result) { launch_result = result; }
''')
            library = root/'libopenvr.so'
            subprocess.run(['cc', '-shared', '-fPIC', str(source), '-o', str(library)], check=True)
            client = steamvr.Client(library)
            (root/'manifest').write_text('{}')
            client.register(root/'manifest', 'test.app')
            self.assertEqual(client.library.remove_count(), 0)
            client.register(root/'manifest', 'test.app')  # Reload the same temporary manifest.
            self.assertEqual(client.library.add_count(), 2)
            self.assertEqual(client.library.remove_count(), 0)
            client.launch('test.app')
            client.library.set_launch_result(109)
            with self.assertRaisesRegex(ValueError, '109'):
                client.launch('test.app')
            client.close()
            self.assertEqual(client.library.shutdown_count(), 1)
            self.assertEqual(client.library.remove_count(), 0)



@unittest.skipUnless(os.name != 'nt', 'Linux Steam integration')
class InstallerSteamTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)/'package with spaces'
        self.root.mkdir()
        self.profile = self.root/'Steam/userdata/123/config'
        self.profile.mkdir(parents=True)
        self.path = self.profile/'shortcuts.vdf'
        self.original, _ = shortcuts.add(b'', 'Other game', '"/other"', '"/"', '')
        self.path.write_bytes(self.original)
        (self.root/'icons').mkdir()
        for game in ('le1', 'le2'):
            (self.root/'icons'/f'{game}.png').write_bytes(PNG)
            artwork = self.root/'artwork'/game; artwork.mkdir(parents=True)
            for name in ('portrait', 'landscape', 'hero', 'logo'):
                (artwork/f'{name}.png').write_bytes(b'art')
            binary = self.root/game/setup.GAMES[game]['bin']
            binary.mkdir(parents=True)
            (binary/setup.GAMES[game]['exe']).write_bytes(b'game fixture')
        self.state = dict(complete=True, files=[], runtime=None, runtime_choice='auto',
                          game_dir=str(self.root/'le1'), proton='/test/proton')
        for patcher in [patch.object(setup, 'ROOT', self.root), patch.object(setup, 'STATE', self.root/'state'),
                        patch.object(setup, 'steam_root', return_value=self.root/'Steam'),
                        patch.object(shortcuts, 'check_closed'),
                        patch.dict(os.environ, {'XDG_DATA_HOME': str(self.root/'xdg')})]:
            patcher.start(); self.addCleanup(patcher.stop)

    @staticmethod
    def assets(appid, data=b'art'):
        return [(f'{appid}{suffix}.png', data) for suffix in ('p', '', '_hero', '_logo')]

    def test_both_games_get_artwork_and_native_launch_without_flags(self):
        for game in ('le1', 'le2'):
            state = dict(self.state, files=[], game_dir=str(self.root/game))
            setup.save(game, state)
            with patch.object(socket, 'socket', side_effect=AssertionError('artwork must install offline')):
                self.assertIsNone(setup.main(['register-steam', game]))
            state = setup.load(game)
            self.assertTrue(state['steam']['native'])
            self.assertEqual(state['steam']['python'], sys.executable)
            wrapper = Path(state['steam']['identity']['exe'].strip('"'))
            self.assertTrue(os.access(wrapper, os.X_OK))
            self.assertIn('--steamvr', wrapper.read_text())
            self.assertTrue(all((self.profile/'grid'/name).exists() for name, _ in self.assets(state['steam']['identity']['appid'])))
            with patch.object(socket, 'socket', side_effect=AssertionError('artwork must reinstall offline')):
                setup.main(['register-steam', game])
        self.assertEqual(len(shortcuts.shortcut_list(self.path.read_bytes())[1]), 3)

    def test_existing_artwork_is_skipped_and_not_tracked_for_uninstall(self):
        launcher = self.root/'state/le1/steam-launch.sh'
        _, identity = shortcuts.add(self.original, 'Lone Echo', f'"{launcher}"', f'"{self.root}"', '')
        grid = self.profile/'grid'; grid.mkdir()
        originals = self.assets(identity['appid'], b'personal artwork')
        for name, data in originals: (grid/name).write_bytes(data)
        setup.register_steam('le1', self.state)
        for name, data in originals: self.assertEqual((grid/name).read_bytes(), data)
        self.assertFalse(any(Path(e['path']).parent == grid for e in self.state['files']))
        setup.uninstall(Namespace(game='le1'))
        for name, data in originals: self.assertEqual((grid/name).read_bytes(), data)

    def test_registration_failure_on_either_side_of_vdf_write_can_retry(self):
        for after in (False, True):
            with self.subTest(after=after):
                original = setup.atomic
                def fail(path, data):
                    if path == self.path and not after:
                        raise OSError('before VDF write')
                    original(path, data)
                    if path == self.path and after:
                        raise OSError('after VDF write')
                with patch.object(setup, 'atomic', side_effect=fail), self.assertRaises(OSError):
                    setup.register_steam('le1', self.state)
                self.state = setup.load('le1')
                setup.register_steam('le1', self.state)
                self.assertEqual(len(shortcuts.shortcut_list(self.path.read_bytes())[1]), 2)
                setup.uninstall(Namespace(game='le1'))
                self.assertEqual(self.path.read_bytes(), self.original)
                self.state = dict(self.state, files=[])
                self.state.pop('steam', None)

    def test_removed_shortcut_can_be_readded_and_user_edits_are_preserved(self):
        setup.register_steam('le1', self.state)
        self.path.write_bytes(self.original)
        setup.register_steam('le1', self.state)
        edited = self.path.read_bytes().replace(b'steam-launch.sh', b'steam-edited.sh')
        self.path.write_bytes(edited)
        with self.assertRaisesRegex(ValueError, 'edited'):
            setup.register_steam('le1', self.state)
        self.assertEqual(self.path.read_bytes(), edited)

    def test_legacy_install_uses_existing_uninstall_update_contract(self):
        self.state['steam'] = {'native': False}
        with self.assertRaisesRegex(ValueError, 'old installer'):
            setup.register_steam('le1', self.state)
        self.assertEqual(self.path.read_bytes(), self.original)

    def test_missing_bundled_asset_can_retry_without_rewriting_existing_slots(self):
        missing = self.root/'artwork/le1/logo.png'; missing.unlink()
        setup.register_steam('le1', self.state)
        self.assertIn('steam', setup.load('le1'))
        self.assertTrue(setup.load('le1')['complete'])
        appid = self.state['steam']['identity']['appid']; grid = self.profile/'grid'
        self.assertEqual(len(list(grid.iterdir())), 3)
        (grid/f'{appid}p.png').write_bytes(b'existing artwork')
        missing.write_bytes(b'art')
        setup.steam_artwork('le1', self.state)
        self.assertEqual((grid/f'{appid}p.png').read_bytes(), b'existing artwork')
        self.assertEqual((grid/f'{appid}_logo.png').read_bytes(), b'art')
        self.assertFalse(any(Path(e['path']).parent == grid for e in self.state['files']))

    def test_existing_formats_and_broken_symlink_are_skipped_per_slot(self):
        setup.register_steam('le1', self.state)
        appid = self.state['steam']['identity']['appid']; grid = self.profile/'grid'
        for suffix, extension in (('p', '.png'), ('', '.jpg'), ('_hero', '.jpeg'), ('_logo', '.webp')):
            (grid/f'{appid}{suffix}.png').unlink()
            (grid/f'{appid}{suffix}{extension}').write_bytes(b'custom artwork')
        before = {p.name: p.read_bytes() for p in grid.iterdir()}
        setup.steam_artwork('le1', self.state)
        self.assertEqual({p.name: p.read_bytes() for p in grid.iterdir()}, before)
        logo = grid/f'{appid}_logo.webp'; logo.unlink()
        (grid/f'{appid}_logo.png').symlink_to(self.root/'missing image')
        setup.steam_artwork('le1', self.state)
        self.assertTrue((grid/f'{appid}_logo.png').is_symlink())
        (grid/f'{appid}_logo.png').unlink()
        setup.steam_artwork('le1', self.state)
        self.assertEqual((grid/f'{appid}_logo.png').read_bytes(), b'art')

    def test_managed_file_retry_boundaries_preserve_originals(self):
        targets = []
        for stage in ('before', 'after', 'checkpoint'):
            with self.subTest(stage=stage):
                target = self.root/f'{stage}.sh'; targets.append(target)
                target.write_bytes(b'original')
                setup.managed_file('le1', self.state, target, b'first')
                count = len(self.state['files'])
                original = setup.atomic
                def fail(path, data):
                    if stage == 'checkpoint' and path.name == 'install.json':
                        entries = [e for e in json.loads(data)['files'] if e['path'] == str(target)]
                        if entries and entries[-1]['installed'] == setup.digest(b'next') and not entries[-1].get('pending'):
                            raise OSError('completion checkpoint')
                    if path == target and stage == 'before': raise OSError('before replacement')
                    original(path, data)
                    if path == target and stage == 'after': raise OSError('after replacement')
                with patch.object(setup, 'atomic', side_effect=fail), self.assertRaises(OSError):
                    setup.managed_file('le1', self.state, target, b'next')
                self.state = setup.load('le1')
                setup.managed_file('le1', self.state, target, b'next')
                self.assertEqual(len(self.state['files']), count+1)
                self.assertNotIn('pending', setup.load('le1')['files'][-1])
        setup.uninstall(Namespace(game='le1'))
        self.assertTrue(all(p.read_bytes() == b'original' for p in targets))

    def test_user_edit_during_pending_write_and_reversion_after_completion_are_preserved(self):
        target = self.root/'owned.sh'
        setup.managed_file('le1', self.state, target, b'first')
        original = setup.atomic
        def fail(path, data):
            if path == target: raise OSError('interrupted')
            original(path, data)
        with patch.object(setup, 'atomic', side_effect=fail), self.assertRaises(OSError):
            setup.managed_file('le1', self.state, target, b'next')
        self.state = setup.load('le1'); target.write_bytes(b'user edit')
        with self.assertRaisesRegex(ValueError, 'preserved'):
            setup.managed_file('le1', self.state, target, b'next')
        self.assertEqual(target.read_bytes(), b'user edit')
        target.write_bytes(b'first')
        setup.managed_file('le1', self.state, target, b'next')
        target.write_bytes(b'first')
        with self.assertRaisesRegex(ValueError, 'preserved'):
            setup.managed_file('le1', self.state, target, b'next')

    def test_interrupted_artwork_copy_retries_only_missing_slots(self):
        original = setup.atomic
        def fail(path, data):
            if path.parent.name == 'grid' and path.name.endswith('_hero.png'):
                raise OSError('disk full')
            original(path, data)
        with patch.object(setup, 'atomic', side_effect=fail):
            setup.register_steam('le1', self.state)
        appid = self.state['steam']['identity']['appid']; grid = self.profile/'grid'
        self.assertEqual(len(list(grid.iterdir())), 2)
        portrait = grid/f'{appid}p.png'; portrait.write_bytes(b'existing artwork')
        with patch.object(setup, 'atomic', wraps=original) as write:
            setup.steam_artwork('le1', self.state)
        self.assertEqual(write.call_count, 2)
        self.assertEqual(portrait.read_bytes(), b'existing artwork')
        self.assertEqual((grid/f'{appid}_hero.png').read_bytes(), b'art')
        self.assertEqual((grid/f'{appid}_logo.png').read_bytes(), b'art')
        self.assertFalse(any(Path(e['path']).parent == grid for e in self.state['files']))

    def test_native_preflight_prepares_only_explicit_environment(self):
        setup.register_steam('le1', self.state)
        self.state.update(runtime_choice='wivrn', runtime='/removed/wivrn.json'); setup.save('le1', self.state)
        with patch.object(setup, 'runtime_path', return_value='/SteamVR/runtime.json'), \
                patch.object(steamvr, 'launch', return_value=0) as launch, \
                patch.dict(os.environ, {'PRIVATE_CANARY': 'never serialize this'}):
            self.assertEqual(setup.main(['launch', 'le1', '--steamvr']), 0)
        request = launch.call_args.args[4]
        self.assertNotIn('PRIVATE_CANARY', request['env'])
        self.assertIsNone(request['env']['XR_RUNTIME_JSON'])
        self.assertIsNone(request['env']['VR_PATHREG_OVERRIDE'])
        self.assertEqual(request['env']['SteamAppId'], str(self.state['steam']['identity']['appid']))
        self.assertNotIn('steamvr_manifest', setup.load('le1'))
        (self.root/'le1'/setup.GAMES['le1']['bin']/setup.GAMES['le1']['exe']).unlink()
        with patch.object(steamvr, 'launch') as launch:
            with self.assertRaises(SystemExit): setup.main(['launch', 'le1', '--steamvr'])
        launch.assert_not_called()

    def test_host_handoff_quotes_paths_and_preserves_app_identity(self):
        script = self.root/'worker.py'; script.write_text('import json,os,sys;print(json.dumps([sys.argv[1:],os.environ["STEAMVR_APPKEY"]]))')
        wrapper = self.root/'worker.sh'
        wrapper.write_bytes(steamvr.host_launcher(sys.executable, [script, self.root/'socket path'], 'test.app'))
        env = os.environ.copy(); env.pop('PRESSURE_VESSEL_RUNTIME', None)
        actual = subprocess.check_output(['/bin/sh', str(wrapper)], env=env, text=True)
        self.assertEqual(json.loads(actual), [[str(self.root/'socket path')], 'test.app'])
        client = self.root/'steam-runtime-launch-client'
        client.write_text('#!'+sys.executable+'\nimport json,sys;print(json.dumps(sys.argv[1:]))'); client.chmod(0o700)
        actual = subprocess.check_output(['/bin/sh', str(wrapper)], env=env | {'PRESSURE_VESSEL_RUNTIME': 'test', 'PATH': str(self.root)+os.pathsep+env['PATH']}, text=True)
        self.assertIn('--env=STEAMVR_APPKEY=test.app', json.loads(actual))


    def test_interrupted_uninstall_can_retry_after_backups_were_removed(self):
        target = self.root/'original.dll'; target.write_bytes(b'original')
        setup.managed_file('le1', self.state, target, b'patched')
        backup = Path(self.state['files'][-1]['backup'])
        def partial_cleanup(path):
            backup.unlink()
            raise OSError('interrupted cleanup')
        with patch.object(setup.shutil, 'rmtree', side_effect=partial_cleanup), self.assertRaises(OSError):
            setup.uninstall(Namespace(game='le1'))
        self.assertEqual(target.read_bytes(), b'original')
        self.assertEqual(setup.load('le1')['files'], [])
        setup.uninstall(Namespace(game='le1'))
        self.assertFalse((self.root/'state/le1').exists())

    def test_native_stop_handler_returns_130_and_restores_previous_handler(self):
        setup.register_steam('le1', self.state)
        previous = signal.getsignal(signal.SIGTERM)
        def terminate(*args): signal.getsignal(signal.SIGTERM)(signal.SIGTERM, None)
        with patch.object(setup, 'runtime_path', return_value='/SteamVR/runtime.json'), \
                patch.object(steamvr, 'launch', side_effect=terminate):
            self.assertEqual(setup.main(['launch', 'le1', '--steamvr']), 130)
        self.assertEqual(signal.getsignal(signal.SIGTERM), previous)


@unittest.skipUnless(os.name != 'nt', 'Linux descriptor-passing IPC')
class SocketLaunchTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.lock_path = self.root/'game.lock'
        self.prefix = self.root/'prefix'
        self.proton = self.root/'proton'

    def request(self, program='raise SystemExit(7)', timeout=None):
        return dict(command=[sys.executable, '-c', program], python=sys.executable, app_key='test.app',
                    cwd=str(self.root), env={'SteamAppId': '123', 'XR_RUNTIME_JSON': None},
                    log=str(self.root/'game.log'), proton=str(self.proton), prefix=str(self.prefix), timeout=timeout)

    def start_worker(self, channel, app_key='test.app', injection=''):
        code = ('import socket,sys,os\n'
                f'sys.path.insert(0,{str(INSTALLER)!r})\nimport steamvr\n'+injection+
                '\nwith socket.socket(fileno=int(sys.argv[1])) as connection:\n'
                ' sys.exit(steamvr.worker(connection))\n')
        process = subprocess.Popen([sys.executable, '-c', code, str(channel.fileno())],
            pass_fds=(channel.fileno(),), env=os.environ | {'STEAMVR_APPKEY': app_key, 'XR_RUNTIME_JSON': '/invalid/runtime.json'},
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.addCleanup(self.finish_worker, process)
        return process

    @staticmethod
    def finish_worker(process):
        if process.poll() is None:
            process.kill()
        process.wait(timeout=5)

    @contextlib.contextmanager
    def locked(self):
        import fcntl
        with self.lock_path.open('a+b') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            yield lock  # Closing, rather than LOCK_UN, preserves transferred ownership.

    def assert_locked(self):
        import fcntl
        with self.lock_path.open('a+b') as contender:
            with self.assertRaises(BlockingIOError):
                fcntl.flock(contender, fcntl.LOCK_EX | fcntl.LOCK_NB)

    def test_real_worker_reports_exit_and_applies_explicit_environment(self):
        program = 'import json,os,time;print(json.dumps(dict(app=os.environ["SteamAppId"],xr=os.environ.get("XR_RUNTIME_JSON"))));time.sleep(.2);raise SystemExit(7)'
        left, right = socket.socketpair()
        with left, right, self.locked() as lock:
            process = self.start_worker(right); right.close()
            started = time.monotonic()
            self.assertEqual(steamvr.exchange(left, self.request(program), lock), 7)
            self.assertGreaterEqual(time.monotonic()-started, .2)
            self.assertEqual(process.wait(timeout=5), 7)
        self.assertEqual(json.loads((self.root/'game.log').read_text()), {'app': '123', 'xr': None})

    def test_worker_rejects_wrong_identity_without_starting_game(self):
        marker = self.root/'started'
        left, right = socket.socketpair()
        with left, right, self.locked() as lock:
            process = self.start_worker(right, app_key='wrong.app'); right.close()
            request = self.request(f'from pathlib import Path;Path({str(marker)!r}).touch()')
            with self.assertRaisesRegex(ValueError, 'registered SteamVR manifest'):
                steamvr.exchange(left, request, lock)
            self.assertEqual(process.wait(timeout=5), 1)
            self.assertFalse(marker.exists())

    def test_worker_boot_failure_is_reported(self):
        left, right = socket.socketpair()
        with left, right, self.locked() as lock:
            process = self.start_worker(right); right.close()
            request = self.request(); request['cwd'] = str(self.root/'missing')
            with self.assertRaisesRegex(ValueError, 'SteamVR worker:'):
                steamvr.exchange(left, request, lock)
            self.assertEqual(process.wait(timeout=5), 1)

    def test_lost_ack_never_starts_game(self):
        marker = self.root/'started'
        left, right = socket.socketpair()
        with right, self.locked() as lock:
            process = self.start_worker(right); right.close()
            socket.send_fds(left, [b'L'], [lock.fileno()])
            steamvr._send(left, self.request(f'from pathlib import Path;Path({str(marker)!r}).touch()'))
            with left.makefile('rb') as reader:
                pid = steamvr._read(reader)['pid']
            left.close()  # Never acknowledge the PID.
            self.assertEqual(process.wait(timeout=5), 124)
            self.assertFalse(marker.exists())
            self.assertFalse(steamvr.group_alive(pid))

    def test_worker_death_before_pid_send_never_starts_game(self):
        marker = self.root/'started'
        injection = ('_send=steamvr._send\n'
                     'def crash(channel,message):\n'
                     ' if "pid" in message: os._exit(1)\n'
                     ' return _send(channel,message)\nsteamvr._send=crash\n')
        left, right = socket.socketpair()
        with left, right, self.locked() as lock:
            process = self.start_worker(right, injection=injection); right.close()
            with self.assertRaises(ValueError):
                steamvr.exchange(left, self.request(f'from pathlib import Path;Path({str(marker)!r}).touch()'), lock)
            self.assertEqual(process.wait(timeout=5), 1)
            self.assertFalse(marker.exists())

    def test_parent_disconnect_stops_game_and_keeps_lock_until_worker_finishes(self):
        marker = self.root/'started'
        wineserver = self.proton/'files/bin/wineserver'; wineserver.parent.mkdir(parents=True)
        wineserver.write_text('#!'+sys.executable+'\nimport time;time.sleep(.3)\n'); wineserver.chmod(0o700)
        left, right = socket.socketpair()
        with right:
            with self.locked() as lock:
                process = self.start_worker(right); right.close()
                socket.send_fds(left, [b'L'], [lock.fileno()])
                steamvr._send(left, self.request(f'from pathlib import Path;import time;Path({str(marker)!r}).touch();time.sleep(30)'))
                with left.makefile('rb') as reader:
                    pid = steamvr._read(reader)['pid']
                    left.sendall(b'1')
                    deadline = time.monotonic()+5
                    while not marker.exists() and time.monotonic()<deadline: time.sleep(.01)
                    self.assertTrue(marker.exists())
                left.close()
            self.assert_locked()  # The parent descriptor is already closed.
            self.assertEqual(process.wait(timeout=5), 124)
            self.assertFalse(steamvr.group_alive(pid))
        with self.locked(): pass

    def test_timeout_stops_game(self):
        left, right = socket.socketpair()
        with left, right, self.locked() as lock:
            process = self.start_worker(right); right.close()
            self.assertEqual(steamvr.exchange(left, self.request('import time;time.sleep(30)', timeout=.1), lock), 124)
            self.assertEqual(process.wait(timeout=5), 124)

    def test_killed_worker_leaves_parent_with_known_pid_for_cleanup(self):
        marker = self.root/'pid'
        injection = ('_send=steamvr._send\n'
                     'def send(channel,message):\n'
                     f' if "pid" in message: open({str(marker)!r},"w").write(str(message["pid"]))\n'
                     ' return _send(channel,message)\nsteamvr._send=send\n')
        # Terminate the worker after the acknowledgement lets its game start.
        import threading
        left, right = socket.socketpair()
        with left, right, self.locked() as lock:
            process = self.start_worker(right, injection=injection); right.close()
            ready = self.root/'ready'
            def kill():
                deadline = time.monotonic()+5
                while not ready.exists() and time.monotonic()<deadline: time.sleep(.01)
                process.kill()
            thread = threading.Thread(target=kill); thread.start()
            try:
                with self.assertRaises(ValueError):
                    steamvr.exchange(left, self.request(f'from pathlib import Path;import time;Path({str(ready)!r}).touch();time.sleep(30)'), lock)
                self.assertFalse(steamvr.group_alive(int(marker.read_text())))
            finally:
                thread.join(timeout=6)
                if marker.exists():
                    try: os.killpg(int(marker.read_text()), signal.SIGKILL)
                    except ProcessLookupError: pass

    def test_stubborn_game_and_failed_wineserver_are_cleaned_up(self):
        request = self.request()
        wineserver = self.proton/'files/bin/wineserver'; wineserver.parent.mkdir(parents=True)
        wineserver.write_text('#!/bin/sh\nexit 7\n'); wineserver.chmod(0o700)
        ready = self.root/'ready'
        process = subprocess.Popen([sys.executable, '-c', f'import signal,time;from pathlib import Path;signal.signal(signal.SIGTERM,signal.SIG_IGN);Path({str(ready)!r}).touch();time.sleep(30)'], start_new_session=True)
        try:
            deadline = time.monotonic()+5
            while not ready.exists() and time.monotonic()<deadline: time.sleep(.01)
            self.assertTrue(ready.exists())
            with (self.root/'stop.log').open('wb') as log: steamvr.stop(request, process.pid, log)
            self.assertEqual(process.wait(timeout=5), -signal.SIGKILL)
            self.assertIn('exit status 7', (self.root/'stop.log').read_text())
        finally:
            if process.poll() is None: os.killpg(process.pid, signal.SIGKILL)
            process.wait(timeout=5)

    def test_invalid_or_oversized_protocol_frames_are_rejected(self):
        for data in (b'[]\n', b'not json\n', b'x'*(steamvr.LIMIT+1)):
            with self.subTest(size=len(data)), self.assertRaises(ValueError):
                steamvr._read(io.BytesIO(data))

    def test_launcher_exit_still_cleans_up_descendants(self):
        child_pid = self.root/'child.pid'
        program = (f'import subprocess,sys;from pathlib import Path;'
                   f'p=subprocess.Popen([sys.executable,"-c","import time;time.sleep(30)"]);'
                   f'Path({str(child_pid)!r}).write_text(str(p.pid));raise SystemExit(7)')
        left, right = socket.socketpair()
        with left, right, self.locked() as lock:
            process = self.start_worker(right); right.close()
            self.assertEqual(steamvr.exchange(left, self.request(program), lock), 7)
            self.assertEqual(process.wait(timeout=5), 7)
        stat = Path('/proc')/child_pid.read_text()/'stat'
        self.assertTrue(not stat.exists() or stat.read_text().rsplit(')', 1)[1].split()[0] == 'Z')

    def test_parent_process_termination_keeps_real_installer_lock_until_cleanup(self):
        import fcntl
        for sig in (signal.SIGTERM, signal.SIGKILL):
            with self.subTest(signal=sig):
                ready = self.root/f'ready-{sig}'
                request = self.request(f'from pathlib import Path;import os,time;Path({str(ready)!r}).write_text(str(os.getpid()));time.sleep(30)')
                wineserver = self.proton/'files/bin/wineserver'; wineserver.parent.mkdir(parents=True, exist_ok=True)
                wineserver.write_text('#!'+sys.executable+'\nimport time;time.sleep(.4)\n'); wineserver.chmod(0o700)
                left, right = socket.socketpair()
                code = ('import socket,sys;from pathlib import Path\n'
                        f'sys.path.insert(0,{str(INSTALLER)!r})\nimport echo_setup,steamvr\n'
                        f'echo_setup.STATE=Path({str(self.root)!r})\n'
                        f'with socket.socket(fileno=int(sys.argv[1])) as channel, echo_setup.operation_lock("le1") as lock:\n'
                        f' sys.exit(steamvr.exchange(channel,{request!r},lock))\n')
                parent = subprocess.Popen([sys.executable, '-c', code, str(left.fileno())],
                    pass_fds=(left.fileno(),), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                self.addCleanup(self.finish_worker, parent)
                worker = self.start_worker(right)
                left.close(); right.close()
                pid = None
                try:
                    deadline = time.monotonic()+5
                    while not ready.exists() and time.monotonic()<deadline: time.sleep(.01)
                    self.assertTrue(ready.exists())
                    pid = int(ready.read_text())
                    parent.send_signal(sig); parent.wait(timeout=5)
                    with (self.root/'.le1.lock').open('a+b') as contender:
                        with self.assertRaises(BlockingIOError): fcntl.flock(contender, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    self.assertEqual(worker.wait(timeout=5), 124)
                    self.assertFalse(steamvr.group_alive(pid))
                    with patch.object(setup, 'STATE', self.root), setup.operation_lock('le1'): pass
                finally:
                    if pid is not None:
                        try: os.killpg(pid, signal.SIGKILL)
                        except ProcessLookupError: pass

    def test_manifest_session_uses_real_worker_and_cleans_up_temporary_files(self):
        left, right = socket.socketpair()
        processes, manifests = [], []
        entry = dict(path=str(self.root/'config/shortcuts.vdf'), identity={'appid': 123})
        class Listener:
            def __enter__(inner): return inner
            def __exit__(inner, *args): left.close()
            def bind(inner, address): pass
            def listen(inner, count): pass
            def settimeout(inner, timeout): pass
            def accept(inner): return left, None
        class Api:
            def __init__(inner, library):
                self.assertEqual(library, self.root/'bin/linux64/libopenvr_api.so')
            def register(inner, path, key):
                manifests.append(path)
                app = json.loads(path.read_text())['applications'][0]
                self.assertEqual(app['strings']['en_us']['name'], 'Lone Echo II')
                self.assertTrue(app['is_hidden']); self.assertEqual(app['app_key'], key)
                self.assertEqual(app['binary_path_linux'], '/bin/sh')
                self.assertIn(key, Path(shlex.split(app['arguments'])[0]).read_text())
            def launch(inner, key):
                processes.append(self.start_worker(right, app_key=key)); right.close()
            def close(inner): pass
        with left, right, patch.object(steamvr.socket, 'socket', return_value=Listener()), \
                patch.object(steamvr, 'Client', Api), self.locked() as lock:
            self.assertEqual(steamvr.launch(self.root, 'le2', entry, self.root/'runtime.json', self.request(), lock), 7)
        self.assertEqual(processes[0].wait(timeout=5), 7)
        self.assertFalse(manifests[0].exists())

    def test_stable_identity_refreshes_temporary_registration_and_separates_games(self):
        entry = dict(path=str(self.root/'config/shortcuts.vdf'), identity={'appid': 123})
        registered, keys, manifests, launchers = {}, [], [], []
        class Listener:
            def __enter__(inner): return inner
            def __exit__(inner, *args): pass
            def bind(inner, address): pass
            def listen(inner, count): pass
            def settimeout(inner, timeout): pass
            def accept(inner): return inner, None
        class Api:
            def __init__(inner, library): pass
            def register(inner, path, key):
                self.assertFalse(any(p != path and k == key for p, k in registered.items()))
                registered[path] = key; keys.append(key); manifests.append(path)
                app = json.loads(path.read_text())['applications'][0]
                launchers.append(shlex.split(app['arguments'])[0])
            def launch(inner, key): pass
            def close(inner): pass
        with patch.object(steamvr.socket, 'socket', return_value=Listener()), \
                patch.object(steamvr, 'Client', Api), patch.object(steamvr, 'exchange', return_value=0):
            for _ in range(2):
                self.assertEqual(steamvr.launch(self.root, 'le1', entry, self.root/'runtime.json', self.request(), None), 0)
            steamvr.launch(self.root, 'le2', entry, self.root/'runtime.json', self.request(), None)
            other = dict(entry, identity={'appid': 456})
            steamvr.launch(self.root, 'le1', other, self.root/'runtime.json', self.request(), None)
        self.assertEqual(keys[0], keys[1])
        self.assertEqual(manifests[0], manifests[1])
        self.assertNotEqual(keys[0], keys[2])
        self.assertNotEqual(keys[0], keys[3])
        self.assertEqual(registered[manifests[0]], keys[3])
        self.assertEqual(registered[manifests[2]], keys[2])
        self.assertNotEqual(launchers[0], launchers[1])
        self.assertTrue(all(not Path(p).exists() for p in launchers))
        self.assertTrue(all(not p.exists() for p in manifests))

    def test_registration_failure_closes_api_without_cleanup_warning(self):
        entry = dict(path=str(self.root/'config/shortcuts.vdf'), identity={'appid': 123})
        output = io.StringIO()
        with patch.object(steamvr.socket, 'socket'), patch.object(steamvr, 'Client') as api, \
                contextlib.redirect_stdout(output):
            api.return_value.register.side_effect = ValueError('registration failed')
            with self.assertRaisesRegex(ValueError, 'registration failed'):
                steamvr.launch(self.root, 'le1', entry, self.root/'runtime.json', self.request(), None)
        api.return_value.launch.assert_not_called()
        api.return_value.close.assert_called_once()
        self.assertNotIn('cleanup pending', output.getvalue())
        self.assertFalse((self.root/'state/le1/steam-launch.vrmanifest').exists())

    def test_next_up_uses_bundled_landscape_unless_steam_has_png(self):
        grid = self.root/'config/grid'; grid.mkdir(parents=True)
        entry = dict(path=str(self.root/'config/shortcuts.vdf'), identity={'appid': 123})
        for game in ('le1', 'le2'):
            bundled = self.root/'artwork'/game/'landscape.png'
            bundled.parent.mkdir(parents=True, exist_ok=True)
            bundled.write_bytes((INSTALLER/'artwork'/game/'landscape.png').read_bytes())
            for extension in (None, '.jpg', '.jpeg', '.webp', '.png'):
                with self.subTest(game=game, extension=extension):
                    for path in grid.iterdir(): path.unlink()
                    existing = grid/f'123{extension}' if extension else None
                    if existing: existing.write_bytes(b'existing Steam image')
                    expected = existing if extension == '.png' else bundled
                    def check_manifest(path, key):
                        app = json.loads(path.read_text())['applications'][0]
                        self.assertEqual(Path(app['image_path']), expected)
                        self.assertTrue(expected.is_file())
                    with patch.object(steamvr.socket, 'socket'), patch.object(steamvr, 'Client') as api, \
                            patch.object(steamvr, 'exchange', return_value=0):
                        api.return_value.register.side_effect = check_manifest
                        self.assertEqual(steamvr.launch(self.root, game, entry, self.root/'runtime.json', self.request(), None), 0)
                    if existing: self.assertEqual(existing.read_bytes(), b'existing Steam image')

    def test_manifest_executes_script_without_execute_permission(self):
        entry = dict(path=str(self.root/'config/shortcuts.vdf'), identity={'appid': 123})
        marker = self.root/'shell ran'
        class Listener:
            def __enter__(inner): return inner
            def __exit__(inner, *args): pass
            def bind(inner, address): pass
            def listen(inner, count): pass
            def settimeout(inner, timeout): pass
            def accept(inner): return inner, None
        class Api:
            def __init__(inner, library): pass
            def register(inner, path, key):
                inner.app = json.loads(path.read_text())['applications'][0]
            def launch(inner, key):
                args = shlex.split(inner.app['arguments'])
                script = Path(args[0]); script.chmod(0o600)
                self.assertFalse(os.access(script, os.X_OK))
                subprocess.run([inner.app['binary_path_linux'], *args], check=True)
            def close(inner): pass
        content = ('#!/bin/sh\nprintf ready > '+shlex.quote(str(marker))+'\n').encode()
        with patch.object(steamvr.socket, 'socket', return_value=Listener()), \
                patch.object(steamvr, 'Client', Api), patch.object(steamvr, 'exchange', return_value=0), \
                patch.object(steamvr, 'host_launcher', return_value=content):
            self.assertEqual(steamvr.launch(self.root, 'le1', entry, self.root/'runtime.json', self.request(), None), 0)
        self.assertEqual(marker.read_text(), 'ready')

    def test_manifest_symlink_is_preserved(self):
        target = self.root/'user file'; target.write_text('preserve this')
        manifest = self.root/'state/le1/steam-launch.vrmanifest'
        manifest.parent.mkdir(parents=True); manifest.symlink_to(target)
        class Listener:
            def __enter__(inner): return inner
            def __exit__(inner, *args): pass
            def bind(inner, address): pass
            def listen(inner, count): pass
            def settimeout(inner, timeout): pass
        with patch.object(steamvr.socket, 'socket', return_value=Listener()), \
                patch.object(steamvr, 'Client') as api, self.assertRaisesRegex(ValueError, 'symlink'):
            steamvr.launch(self.root, 'le1', dict(path=str(self.root/'config/shortcuts.vdf'), identity={'appid': 123}),
                           self.root/'runtime.json', self.request(), None)
        api.assert_not_called()
        self.assertTrue(manifest.is_symlink())
        self.assertEqual(target.read_text(), 'preserve this')

    def test_temporary_manifest_launches_real_named_socket_worker(self):
        try:
            probe = socket.socket(socket.AF_UNIX)
            with probe:
                probe.bind(str(self.root/'probe.sock'))
        except PermissionError as error:
            self.skipTest(f'Named Unix sockets blocked by sandbox: {error}')
        entry = dict(path=str(self.root/'config/shortcuts.vdf'), identity={'appid': 123})
        processes, manifests = [], []
        class Api:
            def __init__(inner, library): pass
            def register(inner, path, key):
                manifests.append(path)
                inner.app = json.loads(path.read_text())['applications'][0]
                self.assertTrue(inner.app['is_hidden'])
                self.assertEqual(inner.app['strings']['en_us']['name'], 'Lone Echo')
                self.assertEqual(inner.app['app_key'], key)
            def launch(inner, key):
                env = os.environ.copy(); env.pop('PRESSURE_VESSEL_RUNTIME', None)
                process = subprocess.Popen([inner.app['binary_path_linux'], *shlex.split(inner.app['arguments'])], env=env)
                processes.append(process); self.addCleanup(self.finish_worker, process)
            def close(inner): pass
        request = self.request()
        shutil.copyfile(INSTALLER/'steamvr.py', self.root/'steamvr.py')
        with patch.object(steamvr, 'Client', Api), self.locked() as lock:
            self.assertEqual(steamvr.launch(self.root, 'le1', entry, self.root/'runtime.json', request, lock), 7)
        self.assertEqual(processes[0].wait(timeout=5), 7)
        self.assertFalse(manifests[0].exists())


class PackagingTests(unittest.TestCase):
    def base_archive(self, path, extra=None):
        payload = {name: b'unchanged runtime' for name in ('LibOVRRT64_1.dll', 'LibOVRPlatform64_1.dll', 'openxr_loader.dll')}
        entries = {'payload/'+name: data for name, data in payload.items()}
        entries.update({
            'payload/manifest.json': json.dumps({name: hashlib.sha256(data).hexdigest() for name, data in payload.items()}).encode(),
            'windows-bundle.json': b'{"files": {}}',
            'steam_shortcuts.py': (INSTALLER/'steam_shortcuts.py').read_bytes(),
            'licenses/test.txt': b'preserved license',
            'source/runtime/test.rs': b'preserved runtime source',
            'games/lone-echo/': b'', 'games/lone-echo-2/': b'',
        })
        entries.update(extra or {})
        with zipfile.ZipFile(path, 'w') as archive:
            for name, data in entries.items(): archive.writestr('base/'+name, data)
        return entries

    def test_updater_includes_helpers_and_rebuilds_from_extracted_source(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory); base = root/'base.zip'
            original = self.base_archive(base)
            builder = SOURCE/'tools/build_installer_update.py'
            subprocess.run([sys.executable, str(builder), '--base', str(base), '--out', str(root/'dist')], check=True, stdout=subprocess.DEVNULL)
            output = root/'dist/lone-echo-openxr-0.1.1.zip'
            with zipfile.ZipFile(output) as archive:
                prefix = 'lone-echo-openxr-0.1.1/'
                for name in ('echo_setup.py', 'steamvr.py'):
                    self.assertEqual(archive.read(prefix+name), (INSTALLER/name).read_bytes())
                for name, data in original.items():
                    self.assertEqual(archive.read(prefix+name), data)
                self.assertNotIn(prefix+'steamgriddb.py', archive.namelist())
                for path in (INSTALLER/'artwork').rglob('*'):
                    if path.is_file(): self.assertEqual(archive.read(prefix+path.relative_to(INSTALLER).as_posix()), path.read_bytes())
                self.assertIn(prefix+'source/tests/test_steam_features.py', archive.namelist())
                self.assertFalse(any('/state/' in n or '/userdata/' in n for n in archive.namelist()))
                archive.extractall(root/'extracted')
            package = root/'extracted'/prefix
            subprocess.run([sys.executable, '-c', 'import echo_setup, steamvr'], cwd=package, check=True)
            subprocess.run([sys.executable, str(package/'source/tools/build_installer_update.py'), '--base', str(output), '--out', str(root/'rebuilt')], check=True, stdout=subprocess.DEVNULL)
            with zipfile.ZipFile(output) as one, zipfile.ZipFile(root/'rebuilt'/output.name) as two:
                self.assertEqual({n: one.read(n) for n in one.namelist()}, {n: two.read(n) for n in two.namelist()})

    def test_updater_rejects_private_or_game_files(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for name in ('state/le1/install.json', 'userdata/saves.dat', 'games/lone-echo/game.exe'):
                with self.subTest(name=name):
                    base = root/'base.zip'; self.base_archive(base, {name: b'private'})
                    result = subprocess.run([sys.executable, str(SOURCE/'tools/build_installer_update.py'), '--base', str(base), '--out', str(root/'dist')], capture_output=True)
                    self.assertNotEqual(result.returncode, 0)
                    self.assertFalse((root/'dist').exists())
