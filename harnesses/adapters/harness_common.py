"""Small pieces every map harness needs.

- Startup videos: Titanfall 1, Titanfall 2, R5Reloaded and R5Flowstate play the
  videos listed in <media>/startupvids.txt at launch, and ``-novid`` does not
  stop all of them (R1Delta and the Apex clients). ``skip_startup_videos``
  empties the list and keeps the original beside it as
  ``startupvids.txt.ares-original``; ``restore_startup_videos`` puts it back.
  The list is replaced, not written through, so another hard link to it (an
  isolated runtime and its install) keeps its contents.
- Console lines: the engines split a console line on ``;`` outside quotes.
  The netconsoles take one command per request, so a line is split the same
  way before it is sent.
- Failure reports: a harness that fails before its run (bad checks, a
  missing install, staging errors) still writes report.json, so callers that
  read it get the error instead of a missing file.

Original implementation, GPL-2.0-or-later.

  python harnesses/adapters/harness_common.py skip-videos GAME_MEDIA_DIR
  python harnesses/adapters/harness_common.py restore-videos GAME_MEDIA_DIR
"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import sys

VIDEO_LIST = 'startupvids.txt'
VIDEO_BACKUP = VIDEO_LIST + '.ares-original'


def _replace(path, data):
    temporary = path.with_name(path.name + '.ares-tmp')
    temporary.write_bytes(data)
    os.replace(temporary, path)


def skip_startup_videos(media):
    """Empty ``media/startupvids.txt``; return what was done, for the report."""
    path = Path(media) / VIDEO_LIST
    if not path.is_file():
        return {'path': str(path), 'skipped': False, 'reason': 'no startup video list'}
    data = path.read_bytes()
    if not data.strip():
        return {'path': str(path), 'skipped': True, 'reason': 'already empty'}
    backup = path.with_name(VIDEO_BACKUP)
    if not backup.exists():
        _replace(backup, data)
    _replace(path, b'')
    return {'path': str(path), 'skipped': True, 'backup': str(backup)}


def restore_startup_videos(media):
    path, backup = Path(media) / VIDEO_LIST, Path(media) / VIDEO_BACKUP
    if not backup.is_file():
        return False
    os.replace(backup, path)
    return True


FILM_GRAIN = 'noise_filter_scale'  # Titanfall 2 and Apex; 0 is off, 0.006 the default


def film_grain_line(profile):
    """The film grain line of a profile.cfg, or None. The game saves the setting there at exit."""
    path = Path(profile)
    lines = path.read_bytes().splitlines(keepends=True) if path.is_file() else []
    return next((line for line in lines if line.startswith(FILM_GRAIN.encode() + b' ')), None)


def restore_film_grain(profile, line):
    """Put back the line film_grain_line returned before a run; True if the file changed."""
    path, now = Path(profile), film_grain_line(profile)
    if now is None or now == line:
        return False
    path.write_bytes(path.read_bytes().replace(now, line or b'', 1))
    return True


def split_console_commands(line):
    """``a; b "c;d"`` -> ['a', 'b "c;d"'], as the engine's command buffer splits it."""
    if not isinstance(line, str) or any(c in line for c in '\r\n\0'):
        raise ValueError('expected a single-line console command string')
    commands, current, quoted = [], [], False
    for char in line:
        if char == '"':
            quoted = not quoted
        if char == ';' and not quoted:
            commands.append(''.join(current))
            current = []
        else:
            current.append(char)
    commands.append(''.join(current))
    commands = [c.strip() for c in commands if c.strip()]
    if not commands:
        raise ValueError('empty console command')
    return commands


def write_failure_report(output, map_name, error, **extra):
    """report.json for a run that failed before it started."""
    report = {'map': map_name, 'loaded': False, 'finished': False, 'events': [], 'screenshots': [],
              'errors': [f'harness: {type(error).__name__}: {error}'], **extra}
    try:
        Path(output).mkdir(parents=True, exist_ok=True)
        (Path(output) / 'report.json').write_text(json.dumps(report, indent=2), encoding='utf-8')
    except OSError as write_error:
        report['errors'].append(f'harness: could not write report.json: {write_error}')
    print(json.dumps(report, indent=2))
    return report


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument('action', choices=('skip-videos', 'restore-videos'))
    p.add_argument('media', type=Path, help="the game's media folder (r1/media, r2/media or media)")
    args = p.parse_args(argv)
    if args.action == 'skip-videos':
        print(json.dumps(skip_startup_videos(args.media)))
    else:
        print('restored' if restore_startup_videos(args.media) else 'no backup to restore')
    return 0


if __name__ == '__main__':
    sys.exit(main())
