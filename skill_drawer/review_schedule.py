"""User-level ingestion notifications and periodic semantic review, never publication."""

import json
from pathlib import Path
import shutil
import subprocess

from ._platform import IS_LINUX, IS_MACOS, IS_WINDOWS

_NAME = 'skill-drawer-review'
_MARK = '# Managed by skill-drawer schedule --review\n'

def _systemd_arg(value: str) -> str:
    if not value.isprintable():
        raise ValueError('unsupported argument for systemd')
    if any(c.isspace() or c in "'\"\\%$" for c in value):
        return json.dumps(value, ensure_ascii=False).replace('%', '%%').replace('$', '$$')
    return value



def schedule(state: Path, calendar: str, *, install: bool, remove: bool) -> dict:
    if not calendar.isprintable() or not calendar.strip() or '%' in calendar:
        raise ValueError('invalid review calendar')
    binary = shutil.which('skill-drawer')
    if not binary:
        raise RuntimeError('install skill-drawer before configuring the reviewer')
    location = str(state.resolve())
    argv = [binary, '--state', location, 'review', '--run', '--limit', '3']
    if IS_MACOS:
        import plistlib

        label = 'com.skill-drawer.review'
        plist_path = Path.home() / 'Library' / 'LaunchAgents' / f'{label}.plist'
        plist_obj = {
            'Label': label,
            'ProgramArguments': argv,
            'WatchPaths': [
                str(state.resolve() / 'skill-drawer' / 'catalog.json'),
                str(state.resolve() / 'skill-proposals'),
            ],
            'StartCalendarInterval': {'Weekday': 0, 'Hour': 3, 'Minute': 30},
            'RunAtLoad': False,
        }
        plist_xml = plistlib.dumps(plist_obj).decode('utf-8')
        result = dict(backend='launchd', command=subprocess.list2cmdline(argv), plist_path=str(plist_path),
                      units={plist_path.name: plist_xml}, installed=False, removed=False)
        if not install and not remove:
            return result
        if remove:
            subprocess.run(['launchctl', 'unload', '-w', str(plist_path)], check=False, capture_output=True)
            plist_path.unlink(missing_ok=True)
            result['removed'] = True
        else:
            plist_path.parent.mkdir(parents=True, exist_ok=True)
            plist_path.write_text(plist_xml, encoding='utf-8')
            subprocess.run(['launchctl', 'load', '-w', str(plist_path)], check=True, timeout=30, stdout=subprocess.DEVNULL)
            result['installed'] = True
        return result
    if IS_WINDOWS:
        task_name = 'SkillDrawerReview'
        cmd_str = subprocess.list2cmdline(argv)
        create_cmd = ['schtasks', '/Create', '/F', '/SC', 'WEEKLY', '/D', 'SUN', '/ST', '03:30', '/TN', task_name, '/TR', cmd_str]
        result = dict(backend='schtasks', command=cmd_str, units={task_name: subprocess.list2cmdline(create_cmd)},
                      installed=False, removed=False)
        if not install and not remove:
            return result
        if remove:
            subprocess.run(['schtasks', '/Delete', '/F', '/TN', task_name], check=False, capture_output=True)
            result['removed'] = True
        else:
            subprocess.run(create_cmd, check=True, timeout=30, stdout=subprocess.DEVNULL)
            result['installed'] = True
        return result
    if not location.isprintable() or '\\' in location:
        raise ValueError('unsupported state directory for systemd')
    argument = _systemd_arg
    base = location.replace('%', '%%')
    command = f'{argument(binary)} --state {argument(location)} review --run --limit 3'
    units = {
        'service': f'''[Unit]
Description=Review changed Skill Drawer neighborhoods
[Service]
Type=oneshot
UMask=0077
TimeoutStartSec=900
ExecStartPre=/usr/bin/flock -w 120 {argument(location + '/.lock')} /usr/bin/true
ExecStart={command}
StandardOutput=null
''',
        'path': f'''[Unit]
Description=Observe approved findings, indexed guides and staged arrivals
[Path]
PathChanged={base}/reviewed.sqlite3
PathChanged={base}/skill-drawer/catalog.json
PathChanged={base}/skill-proposals
[Install]
WantedBy=default.target
''',
        'timer': f'''[Unit]
Description=Reconcile outstanding Skill Drawer reviews
[Timer]
OnCalendar={calendar}
Persistent=true
RandomizedDelaySec=15m
[Install]
WantedBy=timers.target
''',
    }
    directory = Path.home() / '.config/systemd/user'
    files = {directory / f'{_NAME}.{ext}': _MARK + body for ext, body in units.items()}
    result = dict(command=command, units={path.name: body for path, body in files.items()}, installed=False, removed=False)
    if not install and not remove:
        return result
    for path in files:
        if path.is_symlink() or (path.exists() and not path.read_text().startswith(_MARK)):
            raise ValueError(f'not a managed unit: {path}')
    def ctl(*args):
        subprocess.run(['systemctl', '--user', *args], check=True, timeout=30, stdout=subprocess.DEVNULL)
    triggers = [_NAME + '.path', _NAME + '.timer']
    if remove:
        if any(path.exists() for path in files):
            ctl('disable', '--now', *triggers)
            ctl('stop', _NAME + '.service')
            for path in files:
                path.unlink(missing_ok=True)
            ctl('daemon-reload')
        result['removed'] = True
    else:
        if not IS_LINUX or not shutil.which('systemctl'):
            raise RuntimeError(f'systemctl not available; run `{command}` via cron or your OS scheduler')
        subprocess.run(['systemd-analyze', 'calendar', '--', calendar], check=True, stdout=subprocess.DEVNULL)
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        for path, text in files.items():
            path.write_text(text, encoding='utf-8')
        ctl('daemon-reload')
        ctl('enable', *triggers)
        ctl('restart', *triggers)
        result['installed'] = True
    return result
