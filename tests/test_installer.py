import importlib.util
import json
from pathlib import Path
import struct
import sys
import tempfile
import unittest
from unittest.mock import patch

SOURCE = Path(__file__).resolve().parents[1]
sys.path.insert(0,str(SOURCE/'installer' if (SOURCE/'installer').is_dir() else SOURCE.parent))
import echo_setup as setup
import steam_shortcuts as steam


def pe_fixture(edits):
    """Small PE with one section; RVAs intentionally differ from file offsets."""
    size = max(rva + len(bytes.fromhex(before)) for rva, before, _ in edits) - 0x1000
    data = bytearray(0x200 + size)
    data[:2] = b'MZ'
    struct.pack_into('<I', data, 0x3c, 0x80)
    data[0x80:0x84] = b'PE\0\0'
    struct.pack_into('<H', data, 0x86, 1)
    struct.pack_into('<H', data, 0x94, 0)
    struct.pack_into('<IIII', data, 0x98+8, size, 0x1000, size, 0x200)
    for rva, before, _ in edits:
        offset = rva - 0x1000 + 0x200
        data[offset:offset+len(bytes.fromhex(before))] = bytes.fromhex(before)
    return bytes(data)


class PatchTests(unittest.TestCase):
    def test_every_manifest_variant_uses_its_own_offsets(self):
        for game in setup.GAMES.values():
            for spec in game['patches']:
                for variant in spec['variants']:
                    with self.subTest(file=spec['file'], variant=variant['name']):
                        data = pe_fixture(variant['edits'])
                        fixture_variant = dict(variant, sha256=[setup.digest(data)])
                        fixture_spec = dict(spec, variants=[fixture_variant])
                        result = setup.patch(data, fixture_spec)
                        expected = bytearray(data)
                        for rva, before, after in variant['edits']:
                            offset = rva - 0x1000 + 0x200
                            expected[offset:offset+len(bytes.fromhex(before))] = bytes.fromhex(after)
                        self.assertEqual(result, bytes(expected))
                        with self.assertRaisesRegex(ValueError, 'SHA-256'):
                            setup.patch(result, fixture_spec)

    def test_select_variant_and_accept_multiple_verified_hashes(self):
        edits = [[0x1010, '7508', 'eb08']]
        data = pe_fixture(edits)
        other = bytearray(data); other[0x40] = 1; other = bytes(other)
        spec = {'file':'game.exe', 'variants':[
            {'sha256':['0'*64], 'edits':[[0x1000,'ffff','0000']]},
            {'sha256':[setup.digest(data), setup.digest(other)], 'edits':edits}]}
        for original in (data, other):
            self.assertEqual(setup.patch(original,spec)[0x210:0x212], b'\xeb\x08')
        with self.assertRaisesRegex(ValueError, 'Ambiguous'):
            setup.patch(data,dict(spec,variants=[spec['variants'][1]]*2))
        altered = bytearray(data); altered[0x41] = 1
        with self.assertRaisesRegex(ValueError, setup.digest(altered)):
            setup.patch(bytes(altered),spec)

    def test_known_hash_still_requires_expected_instructions(self):
        data = pe_fixture([[0x1010,'7508','eb08']])
        for edits in ([[0x1010,'7408','eb08']], [[0x1010,'7508','eb']], [[0x1010,'750800','eb0800']]):
            with self.subTest(edits=edits), self.assertRaises(ValueError):
                setup.patch(data,{'file':'game.exe','sha256':setup.digest(data),'edits':edits})

    def test_manifest_hashes_are_unique_and_well_formed(self):
        for game in setup.GAMES.values():
            for spec in game['patches']:
                hashes = [sha for v in spec['variants'] for sha in v['sha256']]
                self.assertEqual(len(hashes),len(set(hashes)))
                for sha in hashes:
                    self.assertEqual(len(bytes.fromhex(sha)),32)

class InstallerTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory()
        self.root=Path(self.temp.name)
        self.patch=patch.object(setup,'STATE',self.root/'state')
        self.patch.start()
        self.state={'files':[],'complete':True}
    def tearDown(self):
        self.patch.stop()
        self.temp.cleanup()
    def uninstall(self):
        from argparse import Namespace
        setup.uninstall(Namespace(game='le1'))
    def test_restore_original_remove_generated_preserve_save(self):
        original=self.root/'game.dll'; original.write_bytes(b'original')
        generated=self.root/'new.dll'
        save=self.root/'save.dat'; save.write_bytes(b'progress')
        setup.put('le1',self.state,original,b'patched')
        setup.put('le1',self.state,generated,b'shim')
        self.uninstall()
        self.assertEqual(original.read_bytes(),b'original')
        self.assertFalse(generated.exists())
        self.assertEqual(save.read_bytes(),b'progress')
        self.assertFalse((setup.STATE/'le1').exists())
    def test_changed_file_is_preserved_with_backup(self):
        p=self.root/'game.dll';p.write_bytes(b'original')
        setup.put('le1',self.state,p,b'patched')
        p.write_bytes(b'newer game update')
        with self.assertRaises(ValueError):self.uninstall()
        self.assertEqual(p.read_bytes(),b'newer game update')
        state=setup.load('le1')
        self.assertEqual(Path(state['files'][0]['backup']).read_bytes(),b'original')
    def test_interrupted_install_recovers_from_journal(self):
        p=self.root/'game.dll';p.write_bytes(b'original')
        real=setup.atomic
        def fail_target(path,data):
            if path==p: raise OSError('simulated write failure')
            return real(path,data)
        with patch.object(setup,'atomic',side_effect=fail_target):
            with self.assertRaises(OSError):setup.put('le1',self.state,p,b'patched')
        self.uninstall()
        self.assertEqual(p.read_bytes(),b'original')
    def test_missing_original_is_restored(self):
        p=self.root/'game.dll';p.write_bytes(b'original')
        setup.put('le1',self.state,p,b'patched');p.unlink()
        self.uninstall()
        self.assertEqual(p.read_bytes(),b'original')
    def test_symlink_not_overwritten(self):
        p=self.root/'actual';p.write_bytes(b'keep')
        link=self.root/'link';link.symlink_to(p)
        with self.assertRaises(ValueError):setup.put('le1',self.state,link,b'bad')
        self.assertEqual(p.read_bytes(),b'keep')
    def test_unknown_game_build_rejected(self):
        with self.assertRaises(ValueError):setup.patch(b'unknown',setup.GAMES['le1']['patches'][0])
    def test_case_insensitive_lookup_rejects_missing_and_ambiguous(self):
        target=self.root/'loneecho.exe'; target.write_bytes(b'game')
        self.assertEqual(setup.find_case_insensitive(self.root,'LoneEcho.exe'),target)
        with self.assertRaisesRegex(ValueError,'Missing file'):
            setup.find_case_insensitive(self.root,'missing.dll')
        duplicate=self.root/'LONEECHO.EXE'
        if not duplicate.exists():
            duplicate.write_bytes(b'other')
            with self.assertRaisesRegex(ValueError,'Ambiguous'):
                setup.find_case_insensitive(self.root,'loneecho.exe')

    def test_install_launch_restore_with_mixed_case_for_both_games(self):
        from argparse import Namespace
        import contextlib
        import io
        package=self.root/'package'; payload=package/'payload'; payload.mkdir(parents=True)
        names=('LibOVRRT64_1.dll','LibOVRPlatform64_1.dll','openxr_loader.dll')
        for name in names: (payload/name).write_bytes(b'test payload')
        (payload/'manifest.json').write_text(json.dumps({name:setup.digest(b'test payload') for name in names}))
        for game in ('le1','le2'):
            with self.subTest(game=game):
                root=self.root/game; bindir=root/setup.GAMES[game]['bin']
                bindir.mkdir(parents=True); (root/'_data').mkdir()
                edits=[[0x1010,'7508','eb08']]; data=pe_fixture(edits)
                meta=dict(setup.GAMES[game],patches=[
                    {'file':name,'variants':[{'sha256':[setup.digest(data)],'edits':edits}]}
                    for name in (setup.GAMES[game]['exe'],'pnsovr.dll')])
                exe=bindir/meta['exe'].swapcase(); exe.write_bytes(data)
                dll=bindir/'PNSOVR.DLL'; dll.write_bytes(data)
                old_shim=bindir/'libovrrt64_1.DLL'; old_shim.write_bytes(b'prior shim')
                args=Namespace(game=game,game_dir=root,runtime='auto',proton='/fake/proton',
                               no_shortcuts=True,check=True,diagnostics=False,timeout=None)
                with patch.dict(setup.GAMES,{game:meta}), patch.object(setup,'ROOT',package), patch.object(setup,'proton_path',return_value='/fake/proton'):
                    setup.install(args)
                    with contextlib.redirect_stdout(io.StringIO()) as output:
                        setup.launch(args)
                    self.assertEqual(json.loads(output.getvalue())['command'][-1],str(exe))
                    self.assertEqual(len([p for p in bindir.iterdir() if p.name.casefold()=='libovrrt64_1.dll']),1)
                    setup.uninstall(args)
                self.assertEqual(exe.read_bytes(),data)
                self.assertEqual(dll.read_bytes(),data)
                self.assertEqual(old_shim.read_bytes(),b'prior shim')

    def test_failed_preflight_leaves_all_files_untouched(self):
        from argparse import Namespace
        root=self.root/'game'; bindir=root/'bin/win7'
        bindir.mkdir(parents=True); (root/'_data').mkdir()
        edits=[[0x1010,'7508','eb08']]; data=pe_fixture(edits)
        exe=bindir/'loneecho.exe'; exe.write_bytes(data)
        dll=bindir/'pnsovr.dll'; dll.write_bytes(b'unsupported')
        meta=dict(setup.GAMES['le1'],patches=[
            {'file':name,'variants':[{'sha256':[setup.digest(data)],'edits':edits}]}
            for name in ('LoneEcho.exe','pnsovr.dll')])
        with patch.dict(setup.GAMES,{'le1':meta}), self.assertRaisesRegex(ValueError,'pnsovr.dll'):
            setup.install(Namespace(game='le1',game_dir=root))
        self.assertEqual(exe.read_bytes(),data)
        self.assertEqual(dll.read_bytes(),b'unsupported')
        self.assertFalse((setup.STATE/'le1').exists())

    def test_steam_preserves_unrelated_and_later_added_entries(self):
        data,first=steam.add(b'','Existing game','"/x"','"/"','a')
        data,ours=steam.add(data,'Lone Echo','"/python"','"/"','launch le1')
        data,third=steam.add(data,'Added later','"/z"','"/"','b')
        result=steam.remove(data,ours)
        entries=steam.shortcut_list(result)[1]
        self.assertEqual([steam.field(e[2],'AppName') for e in entries],['Existing game','Added later'])
        self.assertEqual(steam.encode(steam.decode(result)),result)
    def test_steam_label_update_keeps_id_and_uninstall_identity(self):
        data,identity=steam.add(b'', 'Lone Echo', '"/python"', '"/"', 'launch le1')
        updated=steam.update_presentation(data,identity,'Lone Echo I — Steam','/icons/le1.png')
        item=steam.shortcut_list(updated)[1][0][2]
        self.assertEqual(steam.field(item,'AppName'),'Lone Echo I — Steam')
        self.assertEqual(steam.field(item,'icon'),'/icons/le1.png')
        self.assertEqual(steam.field(item,'appid'),struct.pack('<I',identity['appid']))
        self.assertEqual(steam.shortcut_list(steam.remove(updated,identity))[1],[])

    def test_truncated_steam_file_rejected(self):
        with self.assertRaises(ValueError):steam.decode(b'\0shortcuts\0\0')
    def test_steam_edited_shortcut_preserved(self):
        data,ours=steam.add(b'','Lone Echo','"/python"','"/"','launch le1')
        data=data.replace(b'launch le1',b'launch le2')
        with self.assertRaises(ValueError):steam.remove(data,ours)
    def test_desktop_arguments_escape_fields_and_metacharacters(self):
        self.assertEqual(setup.desktop_quote('/a %f/$x"'), '"/a %%f/\\$x\\""')

    def test_menu_install_uses_the_same_cli_and_returns_to_menu(self):
        with patch('builtins.input',side_effect=['1','1','"/Games/Lone Echo"','auto','0']), patch.object(setup,'main') as main:
            self.assertEqual(setup.interactive_menu(),0)
        main.assert_called_once_with(['install','le1','--game-dir','/Games/Lone Echo','--runtime','auto'])

    def test_menu_stays_open_after_a_command_error(self):
        with patch('builtins.input',side_effect=['2','2','0']), patch.object(setup,'main',side_effect=SystemExit(1)) as main:
            self.assertEqual(setup.interactive_menu(),0)
        main.assert_called_once_with(['uninstall','le2'])

if __name__=='__main__': unittest.main()
