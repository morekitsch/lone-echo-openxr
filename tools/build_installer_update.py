#!/usr/bin/env python3
"""Package installer fixes over an existing release, preserving its runtime."""
import argparse
import hashlib
import json
from pathlib import Path, PurePosixPath
import zipfile

ROOT = Path(__file__).resolve().parents[1]
INSTALLER = ROOT/'installer' if (ROOT/'installer').is_dir() else ROOT.parent
VERSION = '0.1.1'


def build(base, out):
    replacements = {name: INSTALLER/name for name in
                    ('echo_setup.py', 'steamvr.py', 'games.json', 'LICENSE.txt', 'README.md', 'SETUP.md', 'RELEASE_NOTES.md')}
    replacements.update({
        'source/tests/test_installer.py': ROOT/'tests/test_installer.py',
        'source/tests/test_steam_features.py': ROOT/'tests/test_steam_features.py',
        'source/tools/build_release.py': ROOT/'tools/build_release.py',
        'source/tools/verify_release.py': ROOT/'tools/verify_release.py',
        'source/BUILDING.md': ROOT/'BUILDING.md',
        'source/tools/build_installer_update.py': Path(__file__).resolve(),
    })
    for game in ('le1', 'le2'):
        for name in ('portrait.png', 'landscape.png', 'hero.png', 'logo.png'):
            replacements[f'artwork/{game}/{name}'] = INSTALLER/'artwork'/game/name
    replacements['artwork/CREDITS.md'] = INSTALLER/'artwork/CREDITS.md'
    with zipfile.ZipFile(base) as source:
        names = source.namelist()
        prefixes = {name.split('/')[0] for name in names}
        if len(prefixes) != 1 or len(names) != len(set(names)):
            raise ValueError('Expected a release with one root and no duplicate entries')
        old_prefix = prefixes.pop()+'/'
        entries = {}
        for name in names:
            relative = name[len(old_prefix):]
            if not relative:
                continue
            parts = PurePosixPath(relative).parts
            if relative.startswith('/') or '\\' in relative or '..' in parts:
                raise ValueError(f'Unsafe archive path: {name}')
            if any(p in ('state','userdata','originals','working','__pycache__') for p in parts):
                raise ValueError(f'Private files in base archive: {name}')
            if parts[0] == 'games' and not name.endswith('/'):
                raise ValueError(f'Game files in base archive: {name}')
            entries[relative] = source.read(name)
        payload = json.loads(entries['payload/manifest.json'])
        if set(payload) != {'LibOVRRT64_1.dll','LibOVRPlatform64_1.dll','openxr_loader.dll'}:
            raise ValueError('Unexpected runtime payload')
        windows = json.loads(entries['windows-bundle.json'])['files']
        for name, sha in {**{'payload/'+k:v for k,v in payload.items()}, **windows}.items():
            if hashlib.sha256(entries[name]).hexdigest() != sha:
                raise ValueError(f'Base checksum mismatch: {name}')
        for name, path in replacements.items():
            entries[name] = path.read_bytes()
        out.mkdir(parents=True, exist_ok=True)
        archive = out/f'lone-echo-openxr-{VERSION}.zip'
        if archive.resolve() == base.resolve():
            raise ValueError('Output must differ from base archive')
        prefix = f'lone-echo-openxr-{VERSION}/'
        with zipfile.ZipFile(archive,'w',compression=zipfile.ZIP_DEFLATED,compresslevel=9) as dest:
            for name, data in sorted(entries.items()):
                old_name = old_prefix+name
                info = source.getinfo(old_name) if old_name in names else zipfile.ZipInfo(prefix+name)
                info.filename = prefix+name
                info.compress_type = zipfile.ZIP_DEFLATED
                dest.writestr(info,data)
    with zipfile.ZipFile(archive) as result:
        if result.testzip() is not None:
            raise ValueError('Archive integrity check failed')
        for name, data in entries.items():
            if result.read(prefix+name) != data:
                raise ValueError(f'Archive content mismatch: {name}')
    sha = hashlib.sha256(archive.read_bytes()).hexdigest()
    archive.with_suffix('.zip.sha256').write_text(f'{sha}  {archive.name}\n')
    print(f'{archive}\nSHA-256: {sha}\nRuntime and Windows bundle verified and preserved.')


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--base',type=Path,required=True)
    parser.add_argument('--out',type=Path,default=ROOT/'dist')
    args = parser.parse_args()
    build(args.base,args.out)
