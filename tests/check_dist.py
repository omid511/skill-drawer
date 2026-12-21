"""Run from the checkout after building both distributions."""

import subprocess
import sys
import tarfile
import zipfile
from pathlib import Path, PurePosixPath


def check(names, expected):
    actual = set(names)
    if actual != expected or len(actual) != len(names):
        raise SystemExit(f'Unexpected: {actual - expected}; missing: {expected - actual}; '
                         f'duplicates: {len(names) - len(actual)}')


def main(dist):
    tracked = subprocess.check_output(['git', 'ls-files', '-z']).decode().split('\0')[:-1]
    for name in tracked:
        path = PurePosixPath(name.lower())
        if path.name == 'skill.md' or path.parts[0] in {'skills', 'drawers'}:
            raise SystemExit(f'Local bundle tracked: {name}')
    modules = {name for name in tracked if PurePosixPath(name).parent == PurePosixPath('skill_drawer')
               and name.endswith('.py')}
    if 'skill_drawer/cli.py' not in modules:
        raise SystemExit('Missing CLI module')
    integrations = {'integrations/agy-rule.md', 'integrations/omp-rule.md',
                    'integrations/retrieval-only.ts', 'integrations/skill-drawer-preflight.ts'}
    for path in modules | integrations | {'README.md', 'LICENSE', 'pyproject.toml'}:
        if Path(path).is_symlink():
            raise SystemExit(f'Symlink in package inputs: {path}')
    source, = dist.glob('*.tar.gz')
    wheel, = dist.glob('*.whl')
    check([file for file in dist.iterdir() if file.name != '.gitignore'], {source, wheel})
    root = source.name.removesuffix('.tar.gz')
    with tarfile.open(source) as archive:
        files = modules | integrations | {'.gitignore', 'LICENSE', 'README.md', 'pyproject.toml', 'PKG-INFO'}
        names = []
        for entry in archive:
            if not entry.isfile():
                raise SystemExit(f'Non-file source entry: {entry.name}')
            names.append(entry.name)
        check(names, {f'{root}/{name}' for name in files})
    with zipfile.ZipFile(wheel) as archive:
        metadata = {'METADATA', 'WHEEL', 'entry_points.txt', 'licenses/LICENSE', 'RECORD'}
        check(archive.namelist(), modules | {f'skill_drawer/{name}' for name in integrations}
              | {f'{root}.dist-info/{name}' for name in metadata})
    print(f'Checked {source.name} and {wheel.name}')


if __name__ == '__main__':
    main(Path(sys.argv[1] if len(sys.argv) > 1 else 'dist'))
