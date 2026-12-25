"""Load a Titanfall 1 map in R1Delta and run traces, hulls, drops and views.

R1Delta ships a JSON-RPC (MCP) control server, enabled with -usemcp and
started with +mcp_start_http PORT on 127.0.0.1. The harness launches R1Delta as
its own launcher does, loads the map through that server, and runs server
Squirrel directly, reading printed results back without console dumps. A
compiled map is mounted as a temporary owned addon in <game>/r1/addons; omit
--maps to test a retail map. Copyright (C) 2026 MRVN-Radiant contributors.
GPL-2.0-or-later.

  python harnesses/adapters/r1_harness.py --maps BUILD_DIR --map mp_name \\
      --checks checks.json --output REPORT_DIR

checks.json uses the TFO harness schema (harnesses/adapters/tfo_harness.py):
  traces [[x,y,z,ex,ey,ez]], hulls [[x,y,z,ex,ey,ez,minx,miny,minz,maxx,maxy,maxz]],
  views [[x,y,z,pitch,yaw]], drops [[x,y,z]], drop_models, drop_wait,
  drop_samples, expect {trace_z, hull_z, drop_z}. Events and report.json match
  that harness, so results from both engines compare line for line.
  cubemap_balls (R1Delta only): true places the stock dev model
  models/dev/envballs.mdl (chrome, metal and glass spheres) at the eye for every
  view, so each capture shows what the map's cubemaps reflect there. TF1 has no
  weapon_cubemap; the model's spheres sit about 11 units in front of its origin.
  hide_hud (R1Delta only): true hides the HUD and the weapon in every view.

Screenshots: the engine's own capture is used first. Only the bare, numbered
'screenshot' command is safe in R1Delta 5.0.10 ('screenshot <name>' crashes
the game). The file appears in <userdir>/Respawn/R1Delta/Screenshots. A
capture of the game window with PrintWindow comes next (it reads the DirectX
surface while other windows cover the game, without taking focus), then a
screen grab of the raised window, refused when something still covers it.
capture_methods in report.json says which one made each view. Runs use an
isolated -r1delta_userdir in OUTPUT/r1delta_userdir unless --user-profile is given, so the player's settings and screenshots stay
untouched.
"""
import argparse
import hashlib
import json
import math
import os
from pathlib import Path
import re
import shutil
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parent))
from tfo_harness import capture_window, expectation_errors, height_expectations, view_errors, validate_masks, TRACE_MASKS  # noqa: E402
from capture_checks import validate_capture, capture_errors, capture_script
from screenshots import review_frames
from mode_checks import validate_mode, mode_errors, mode_script
from titan_checks import validate_titans, titan_errors, titan_script
from spawn_checks import validate_spawn, spawn_script, spawn_errors
from trigger_checks import validate_triggers, trigger_errors, trigger_script
from tf1_sidecars import require_entity_sidecars  # noqa: E402
from tf1_ain import navigation_graph
from navigation_checks import validate_navigation, navigation_script, navigation_errors
from harness_common import skip_startup_videos, write_failure_report

ADDON_PREFIX = 'ARES.TF1Harness.'
OWNER = '.ares-harness-owner.json'
# Barrels spawn as physics props in R1Delta; crate.mdl and projectile_rocket.mdl do not.
DEFAULT_MODEL = 'models/containers/barrel.mdl'
BALLS_MODEL = 'models/dev/envballs.mdl'  # stock TF1 cubemap test spheres (mp_common)
ADDON_LIST = re.compile(r'\s*"AddonList"\s*\{[^{}]*\}\s*', re.I | re.S)
MAP_NAME = re.compile(r'[A-Za-z0-9_]+')
MODEL_NAME = re.compile(r'models/[A-Za-z0-9_/-]+\.mdl')
MODEL_EXTENSIONS = {'.mdl', '.vvd', '.vvc', '.vtx', '.phy', '.ani', '.vcs'}
PROTOCOL = '2025-06-18'
AIN_BUILD_FLAG = '-r1delta_build_ain_no_existing'
BATCH = 120  # rows per Squirrel call; R1Delta captures at most 500 output lines


def digest(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def linked(path):
    return path.is_symlink() or bool(getattr(path, 'is_junction', lambda: False)())


def resolve_dir(path, label):
    path = Path(path).resolve(strict=True)
    if not path.is_dir():
        raise ValueError(f'{label} is not a directory: {path}')
    return path


def finite_rows(rows, width, label):
    if not isinstance(rows, list) or any(
            not isinstance(row, list) or len(row) != width or
            any(type(v) not in (int, float) or not math.isfinite(v) for v in row) for row in rows):
        raise ValueError(f'checks.{label} must be a list of {width}-number lists')
    return rows


def validate_checks(checks):
    checks = checks or {}
    if not isinstance(checks, dict):
        raise ValueError('checks must be a JSON object')
    result = {key: finite_rows(checks.get(key, []), width, key)
              for key, width in (('traces', 6), ('hulls', 12), ('views', 5), ('drops', 3))}
    if type(checks.get('engine_screenshots', True)) is not bool:
        raise ValueError('engine_screenshots must be a boolean')
    if type(checks.get('hide_hud', False)) is not bool:
        raise ValueError('hide_hud must be a boolean')
    result['navigation_probe'] = validate_navigation(checks.get('navigation_probe'))
    result['mode_check'] = validate_mode(checks.get('mode_check'))
    result['cp_capture'] = validate_capture(checks.get('cp_capture'), (result['mode_check'] or {}).get('mode'))
    result['titans'] = validate_titans(checks.get('titans', []))
    result['spawn_probe'] = validate_spawn(checks.get('spawn_probe'))
    result['triggers'] = validate_triggers(checks.get('triggers', []))
    result['engine_screenshots'] = checks.get('engine_screenshots', True)
    result['hide_hud'] = checks.get('hide_hud', False)
    if any(row[6 + i] > row[9 + i] for row in result['hulls'] for i in range(3)):
        raise ValueError('hull mins must not exceed maxs')
    for key, rows in (('trace_masks', 'traces'), ('hull_masks', 'hulls')):
        result[key] = validate_masks(checks.get(key, []), len(result[rows]), key)
    for key in ('drop_velocities', 'drop_angles'):
        result[key] = finite_rows(checks.get(key, []), 3, key)
        if result[key] and len(result[key]) != len(result['drops']):
            raise ValueError(f'{key} must match drops')
    models = checks.get('drop_models', [])
    if (not isinstance(models, list) or (models and len(models) != len(result['drops'])) or
            any(not isinstance(m, str) or not MODEL_NAME.fullmatch(m) or '..' in m.split('/') for m in models)):
        raise ValueError('drop_models must match drops and contain models/... .mdl paths')
    wait = checks.get('drop_wait', 4)
    if type(wait) not in (int, float) or not math.isfinite(wait) or not 0 < wait <= 120:
        raise ValueError('drop_wait must be a positive duration of at most 120 seconds')
    sequential = checks.get('drop_sequential', False)
    if type(sequential) is not bool:
        raise ValueError('drop_sequential must be a boolean')
    balls = checks.get('cubemap_balls', False)
    if type(balls) is not bool:
        raise ValueError('cubemap_balls must be a boolean')
    if balls and not result['views']:
        raise ValueError('cubemap_balls needs views')
    result.update(drop_models=models, drop_wait=float(wait), drop_samples=checks.get('drop_samples', False) is True,
                  drop_sequential=sequential, expect=checks.get('expect', {}), cubemap_balls=balls)
    height_expectations(result['expect'])  # reject malformed expectations before launching
    return result


def find_app(explicit=None):
    if explicit:
        return resolve_dir(explicit, 'R1Delta app')
    root = Path(os.environ.get('LOCALAPPDATA', '')) / 'R1Delta'
    # Installs since December 2026 keep the app in R1Delta/current; older ones in app-<version>.
    if (root / 'current' / 'r1delta' / 'GameInfo.txt').is_file():
        return root / 'current'
    candidates = []
    for path in root.glob('app-*'):
        match = re.fullmatch(r'app-(\d+(?:\.\d+)*)', path.name)
        if match and (path / 'r1delta' / 'GameInfo.txt').is_file():
            candidates.append((tuple(int(v) for v in match.group(1).split('.')), path))
    if not candidates:
        raise ValueError('could not find %LOCALAPPDATA%/R1Delta/current or app-*; pass --r1delta')
    return max(candidates, key=lambda item: item[0])[1]


def find_game(explicit=None):
    if explicit:
        return resolve_dir(explicit, 'Titanfall install')
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r'Software\R1Delta') as key:
            value, _ = winreg.QueryValueEx(key, 'InstallPath')
        if value:
            return resolve_dir(value, 'Titanfall install')
    except (ImportError, FileNotFoundError, OSError):
        pass
    raise ValueError('could not read R1Delta InstallPath; pass --game')


def model_files(source, models):
    """Loose files of each drop model (.mdl and its .vvd/.vtx/.phy/... siblings)
    from a model tree such as Titanfall Online's assets_dump."""
    source = resolve_dir(source, 'model files')
    found = []
    for model in sorted(set(models)):
        stem = source / model[:-len('.mdl')]
        files = sorted(p for p in stem.parent.glob(stem.name + '.*')
                       if p.is_file() and p.suffix.lower() in MODEL_EXTENSIONS and not linked(p))
        if not any(p.suffix.lower() == '.mdl' for p in files):
            raise ValueError(f'{model} is not in {source}')
        found += [(p, Path(model).parent / p.name) for p in files]
    return found


def material_files(source):
    """Stage an explicit materials/ tree and, when present, a models/ tree (a
    package's custom models) and a shaders/ tree; never admit scripts or linked files."""
    source = resolve_dir(source, 'material files')
    root = source / 'materials'
    if not root.is_dir() or linked(root):
        raise ValueError('material files must contain an unlinked materials/ directory')
    found = []
    trees = [(root, {'.vmt', '.vtf'})]
    if (source / 'models').exists():
        if linked(source / 'models') or not (source / 'models').is_dir():
            raise ValueError('linked material paths are not supported')
        trees.append((source / 'models', MODEL_EXTENSIONS))
    if (source / 'shaders').exists():
        if linked(source / 'shaders') or not (source / 'shaders').is_dir():
            raise ValueError('linked material paths are not supported')
        trees.append((source / 'shaders', {'.vcs'}))
    for tree, allowed in trees:
        for folder, directories, files in os.walk(tree, followlinks=False):
            parent = Path(folder)
            if any(linked(parent / name) for name in directories + files):
                raise ValueError('linked material paths are not supported')
            for name in sorted(files):
                path = parent / name
                if path.suffix.lower() not in allowed:
                    raise ValueError(f'unsupported material file: {path.name}')
                found.append((path, path.relative_to(source)))
    if not found:
        raise ValueError('material files tree is empty')
    return sorted(found)


def prepare(app, game, maps, map_name, models=None, run_id=None, model_source=None, material_source=None):
    """Stage an owned addon with the compiled map (maps=None: a retail map) and,
    when models is not None, a level-init precache script for drop models.

    R1Delta ignores PrecacheModel after level load, and a prop_physics with an
    unprecached model removes itself on spawn. With developer > 0, _mapspawn.nut
    includes test/myscript during level init on any map, so the harness stages
    that script (and launches with +developer 1). Per-map level scripts in an
    addon were not loaded.

    TF1 keeps most model render data in per-map VPKs (mp_common has only some
    .mdl/.phy files), and a custom map mounts no map VPK. Its models then load
    with empty keyvalues, so prop_physics finds no prop_data and deletes itself
    ("no propdata ... DELETED", server.dll 0x1c3c54). model_source copies each
    drop model's loose files into the addon."""
    app = resolve_dir(app, 'R1Delta app')
    game = resolve_dir(game, 'Titanfall install')
    r1 = game / 'r1'
    if not (app / 'Titanfall.exe').is_file():
        raise ValueError(f'missing R1Delta launcher: {app / "Titanfall.exe"}')
    if not (r1 / 'GameInfo.txt').is_file():
        raise ValueError(f'expected the Titanfall install containing r1/: {game}')
    if not (game / 'vpk').is_dir():
        raise ValueError(f'expected Titanfall VPKs in {game / "vpk"}')
    if not MAP_NAME.fullmatch(map_name):
        raise ValueError('invalid map name')
    run_id = run_id or uuid.uuid4().hex
    if not re.fullmatch(r'[a-f0-9]{32}', run_id):
        raise ValueError('invalid run ID')
    session = {'run_id': run_id, 'app': str(app), 'game': str(game), 'r1': str(r1), 'map': map_name, 'addon': None}
    if maps is None and models is None and material_source is None:
        return session
    staged = model_files(model_source, set(models or ()) | {DEFAULT_MODEL}) if model_source and models is not None else []
    if material_source is not None:
        staged += material_files(material_source)
    source = None
    graph = None
    if maps is not None:
        maps = resolve_dir(maps, 'map build')
        source = maps / 'maps' if (maps / 'maps' / f'{map_name}.bsp').is_file() else maps
        if not (source / f'{map_name}.bsp').is_file():
            raise ValueError(f'missing compiled map: {maps / (map_name + ".bsp")}')
        require_entity_sidecars(source / f'{map_name}.bsp')
        graph = navigation_graph(source / f'{map_name}.bsp')
    hook = 'scripts/vscripts/test/myscript.nut'
    if models is not None:
        owners = [app / 'r1delta' / hook] + list((r1 / 'addons').glob('*/' + hook))
        if any(path.exists() for path in owners):
            raise ValueError(f'another {hook} exists; refusing to shadow it: {[str(p) for p in owners if p.exists()]}')

    addon = r1 / 'addons' / (ADDON_PREFIX + run_id)
    listing = r1 / 'addonlist.txt'
    for path in (listing, addon, addon.parent, r1):
        if linked(path):
            raise ValueError(f'refusing linked harness path: {path}')
    if addon.exists():
        raise ValueError('harness path already exists')
    listing_existed = listing.exists()
    original = listing.read_text(encoding='utf-8-sig') if listing_existed else '"AddonList"\n{\n}\n'
    if not ADDON_LIST.fullmatch(original):
        raise ValueError('unsupported addon list; refusing to rewrite it')

    addon.parent.mkdir(parents=True, exist_ok=True)
    addon.mkdir()
    (addon / OWNER).write_text(json.dumps({'run_id': run_id}), encoding='utf-8')
    updated = None
    try:
        if source is not None:
            target = addon / 'maps'
            target.mkdir()
            for item in source.iterdir():
                # Only the level itself: .bsp, its .bsp_lump files and .ent sidecars.
                if item.is_file() and item.name.startswith(map_name) and (
                        item.suffix.lower() in ('.bsp', '.ent', '.bsp_lump') or '.bsp.' in item.name):
                    shutil.copyfile(item, target / item.name)
        if graph is not None:
            (target / 'graphs').mkdir()
            (target / 'graphs' / (map_name + '.ain')).write_bytes(graph)
        for item, relative in staged:
            (addon / relative).parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(item, addon / relative)
        if models is not None:
            script = addon / hook
            script.parent.mkdir(parents=True)
            script.write_text(f'// ARES harness {run_id}: precache drop models at level init\n' +
                              ''.join(f'PrecacheModel( "{m}" )\n' for m in sorted(set(models) | {DEFAULT_MODEL})) +
                              '::ARES_PrecacheHook <- true\nprintl( "[ARES] PRECACHE HOOK" )\n',
                              encoding='utf-8')
        (addon / 'addoninfo.txt').write_text(
            '"AddonInfo"\n{\n"addontitle" "ARES TF1 Harness ' + run_id + '"\n'
            '"addonversion" "1"\n"addonauthor" "ares"\n'
            f'"addonContent_Map" "{int(source is not None)}"\n"addonContent_Script" "{int(models is not None)}"\n}}\n',
            encoding='utf-8')
        updated = original[:original.rfind('}')] + f'"{addon.name}" "1"\n' + original[original.rfind('}'):]
        listing.parent.mkdir(parents=True, exist_ok=True)
        write_listing(listing, updated)
    except BaseException:
        shutil.rmtree(addon, ignore_errors=True)
        if updated is not None and listing.exists() and listing.read_text(encoding='utf-8-sig') == updated:
            if listing_existed:
                write_listing(listing, original)
            else:
                listing.unlink()
        raise
    session.update(addon=str(addon), listing=str(listing), listing_existed=listing_existed,
                   addon_sha256=digest(addon / 'addoninfo.txt'))
    return session


def write_listing(listing, text):
    """Write r1/addonlist.txt keeping its line endings (Path.write_text would turn LF into CRLF)."""
    crlf = listing.exists() and b'\r\n' in listing.read_bytes()
    listing.write_text(text, encoding='utf-8', newline='\r\n' if crlf else '\n')


def cleanup(session):
    """Remove only the addon and addon-list entry this session created."""
    if not session.get('addon'):
        return
    run_id = session['run_id']
    if not re.fullmatch(r'[a-f0-9]{32}', run_id):
        raise ValueError('invalid session ID')
    r1 = Path(session['r1']).resolve()
    addon = Path(session['addon']).resolve()
    if addon.parent != (r1 / 'addons').resolve() or addon.name != ADDON_PREFIX + run_id:
        raise ValueError('session addon path mismatch')
    if not addon.is_dir():
        raise ValueError('session addon is missing')
    try:
        owner = json.loads((addon / OWNER).read_text(encoding='utf-8'))
    except (OSError, ValueError):
        raise ValueError('session owner file is missing or invalid')
    if owner.get('run_id') != run_id or digest(addon / 'addoninfo.txt') != session['addon_sha256']:
        raise ValueError('session owner mismatch; refusing removal')
    listing = r1 / 'addonlist.txt'
    text = listing.read_text(encoding='utf-8-sig') if listing.exists() else ''
    updated, count = re.subn(r'(?m)^[ \t]*"' + re.escape(addon.name) + r'"\s+"[01]"\s*\n?', '', text)
    if count != 1:
        raise ValueError('owned addon entry missing or ambiguous')
    shutil.rmtree(addon)
    if not session.get('listing_existed', True) and updated.strip() == '"AddonList"\n{\n}':
        listing.unlink()
    else:
        write_listing(listing, updated)


class Control:
    """Minimal client for R1Delta's MCP HTTP server."""

    def __init__(self, port):
        self.url = f'http://127.0.0.1:{port}'
        self.session = None
        self.ident = 0

    def healthy(self):
        try:
            with urllib.request.urlopen(self.url + '/health', timeout=2) as reply:
                return json.loads(reply.read()).get('status') == 'ok'
        except (OSError, ValueError):
            return False

    def post(self, message, timeout=90):
        headers = {'Content-Type': 'application/json', 'MCP-Protocol-Version': PROTOCOL}
        if self.session:
            headers['Mcp-Session-Id'] = self.session
        request = urllib.request.Request(self.url + '/', json.dumps(message).encode(), headers)
        with urllib.request.urlopen(request, timeout=timeout) as reply:
            body = reply.read()
            return reply.headers.get('Mcp-Session-Id'), json.loads(body) if body else {}

    def initialize(self):
        session, reply = self.post({'jsonrpc': '2.0', 'id': 0, 'method': 'initialize', 'params': {
            'protocolVersion': PROTOCOL, 'capabilities': {}, 'clientInfo': {'name': 'ares-r1-harness', 'version': '1'}}})
        if 'result' not in reply:
            raise RuntimeError(f'MCP initialize failed: {reply}')
        self.session = session
        self.post({'jsonrpc': '2.0', 'method': 'notifications/initialized'})

    def call(self, name, arguments, timeout=90):
        self.ident += 1
        _, reply = self.post({'jsonrpc': '2.0', 'id': self.ident, 'method': 'tools/call',
                              'params': {'name': name, 'arguments': arguments}}, timeout)
        if 'result' not in reply:
            raise RuntimeError(f'MCP {name} failed: {reply.get("error", reply)}')
        return reply['result']

    def state(self):
        return self.call('get_game_state', {}).get('structuredContent', {})

    def console(self, command):
        self.call('execute_console_command', {'command': command, 'capture_output': False})

    def squirrel(self, script, attempts=4, context='server'):
        """Run server Squirrel; return its [ARES] lines, raising on script errors.

        R1Delta gives a script 2 s to reach the engine thread (the first call
        after a map load always misses that) but still runs it later, so
        retried scripts must be idempotent."""
        for number in range(attempts):
            try:
                result = self.call('execute_squirrel', {'context': context, 'script': script})
                break
            except RuntimeError as error:
                if 'Timed out waiting for VM task' not in str(error) or number == attempts - 1:
                    raise
                time.sleep(1)
        text = ''.join(part.get('text', '') for part in result.get('content', []))
        if result.get('isError'):
            raise RuntimeError('Squirrel error: ' + text[-600:])
        return [line.split('[ARES] ', 1)[1].strip() for line in text.splitlines() if '[ARES] ' in line]


def vec(values):
    return 'Vector( ' + ', '.join(f'{float(v):.4f}' for v in values) + ' )'


def trace_script(rows, first, hull, masks=None):
    masks = validate_masks([] if masks is None else masks, len(rows), 'masks')
    lines = ['local player = GetPlayerArray().len() ? GetPlayerArray()[0] : null']
    for i, t in enumerate(rows, first):
        call = (f'TraceHull( {vec(t[:3])}, {vec(t[3:6])}, {vec(t[6:9])}, {vec(t[9:12])}, player, '
                if hull else f'TraceLine( {vec(t[:3])}, {vec(t[3:6])}, player, ')
        kind = 'HULL' if hull else 'TRACE'
        mask = TRACE_MASKS[masks[i - first]] if masks else 'TRACE_MASK_PLAYERSOLID'
        lines.append(f'{{ local r = {call}{mask}, TRACE_COLLISION_GROUP_NONE ); '
                     f'printl( "[ARES] {kind} {i} fraction=" + r.fraction + " end=" + r.endPos.z + '
                     f'" solid=" + r.startSolid + " normal=" + r.surfaceNormal ) }}')
    return '\n'.join(lines)


def held_view_script(view, token):
    if not re.fullmatch(r'[a-f0-9]{32}', token):
        raise ValueError('invalid view ownership token')
    return '''::ARES_HoldView <- function( p, origin, angles, token ) {
        p.EndSignal( "OnDestroy" )
        local deadline = Time() + 60.0
        while ( ::ARES_ViewToken == token && Time() < deadline ) {
            p.SetOrigin( origin ); p.SetAngles( angles ); p.SetVelocity( Vector( 0, 0, 0 ) )
            wait 0
        }
    }
    ''' + f'''if ( !( "ARES_ViewToken" in getroottable() ) || ::ARES_ViewToken != "{token}" ) {{
        ::ARES_ViewToken <- "{token}"
        thread ARES_HoldView( GetPlayerArray()[0], {vec(view[:3])},
                             Vector( {float(view[3])}, {float(view[4])}, 0 ), "{token}" )
    }}'''


def run_capture_checks(control, probe, events):
    if probe is None:
        return
    token = uuid.uuid4().hex
    control.squirrel(f'if (!("ARES_CaptureToken" in getroottable()) || ::ARES_CaptureToken != "{token}") {{' +
                     capture_script(probe) + f'::ARES_CaptureToken <- "{token}"; thread ARES_RunCapture(GetPlayerArray()[0]);' + '}')
    deadline = time.monotonic() + 30 + probe.get('ready_wait', 30) + probe.get('samples', 10) * probe.get('wait', 2)
    while time.monotonic() < deadline:
        result = control.squirrel('if (::ARES_CaptureDone) { foreach(e in ::ARES_CaptureEvents) printl("[ARES] " + e); printl("[ARES] CAPTURE_DONE"); }')
        if 'CAPTURE_DONE' in result:
            events.extend(e for e in result if e != 'CAPTURE_DONE')
            return
        time.sleep(.5)
    raise TimeoutError('Hardpoint capture probe did not finish')


def run_mode_checks(control, probe, events):
    if probe is None:
        return
    token = uuid.uuid4().hex
    # Cache once without printing: a delayed MCP retry must not emit two sets.
    control.squirrel(f'if (!("ARES_ModeToken" in getroottable()) || ::ARES_ModeToken != "{token}") {{' +
                     f'::ARES_ModeToken <- "{token}"; ::ARES_ModeEvents <- [];' + mode_script(probe, capture=True) + '}')
    events.extend(control.squirrel('foreach(e in ::ARES_ModeEvents) printl("[ARES] " + e);'))


def run_navigation_checks(control, probe, events):
    if probe is None:
        return
    token = uuid.uuid4().hex
    control.squirrel(f'if (!("ARES_NavigationToken" in getroottable()) || ::ARES_NavigationToken != "{token}") {{' +
                     navigation_script(probe) + f'::ARES_NavigationToken <- "{token}"; thread ARES_RunNavigation(GetPlayerArray()[0]);' + '}')
    deadline = time.monotonic() + 120 + max(1, probe.get('round_trips', 0) * 2) * probe.get('samples', 12) * probe.get('wait', 1)
    while time.monotonic() < deadline:
        result = control.squirrel('if (::ARES_NavigationDone) { foreach(e in ::ARES_NavigationEvents) printl("[ARES] " + e); printl("[ARES] NAVIGATION_DONE"); }')
        if 'NAVIGATION_DONE' in result:
            events.extend(e for e in result if e != 'NAVIGATION_DONE')
            return
        time.sleep(.5)
    raise TimeoutError('navigation probe did not finish')


def run_titan_checks(control, rows, events):
    if not rows:
        return
    token = uuid.uuid4().hex
    control.squirrel(f'if (!("ARES_TitanToken" in getroottable()) || ::ARES_TitanToken != "{token}") {{' +
                     titan_script(rows, 'r1') + f'::ARES_TitanToken <- "{token}"; thread ARES_RunTitans();' + '}')
    deadline = time.monotonic() + 30 + sum(r.get('samples', 5) * r.get('wait', 1) for r in rows)
    while time.monotonic() < deadline:
        result = control.squirrel('if (::ARES_TitanDone) { foreach(e in ::ARES_TitanEvents) printl("[ARES] " + e); printl("[ARES] TITANS_DONE"); }')
        if 'TITANS_DONE' in result:
            events.extend(e for e in result if e != 'TITANS_DONE')
            return
        time.sleep(.5)
    raise TimeoutError('titan probes did not finish')


def run_trigger_checks(control, rows, events):
    if not rows:
        return
    token = uuid.uuid4().hex
    # MCP may execute a timed-out call before its retry: guard setup and thread.
    control.squirrel(f'if (!("ARES_TriggerToken" in getroottable()) || ::ARES_TriggerToken != "{token}") {{' +
                     trigger_script(rows) + f'::ARES_TriggerToken <- "{token}"; thread ARES_RunTriggers(GetPlayerArray()[0]);' + '}')
    deadline = time.monotonic() + 30 + sum(len(r['points']) * r.get('wait', 1) for r in rows)
    while time.monotonic() < deadline:
        result = control.squirrel('if (::ARES_TriggerDone) { foreach(e in ::ARES_TriggerEvents) printl("[ARES] " + e); printl("[ARES] TRIGGERS_DONE"); }')
        if 'TRIGGERS_DONE' in result:
            events.extend(e for e in result if e != 'TRIGGERS_DONE')
            return
        time.sleep(.5)
    raise TimeoutError('trigger probes did not finish')


def run_checks(control, checks, pid, output, events, screenshots, game=None, capture_methods=None,
               shot_dir=None, shot_dir_owned=False):
    for key, hull in (('traces', False), ('hulls', True)):
        rows = checks[key]
        for first in range(0, len(rows), BATCH):
            masks = checks.get('hull_masks' if hull else 'trace_masks', [])
            events += control.squirrel(trace_script(rows[first:first + BATCH], first, hull,
                                                   masks[first:first + BATCH]))
    if checks.get('drop_sequential') and checks['drops']:
        # Reuse the guarded single-batch path, retaining original event indices.
        # Each body's final observation precedes its destruction and next spawn.
        for index, drop in enumerate(checks['drops']):
            isolated = dict(checks, traces=[], hulls=[], views=[], drops=[drop], drop_sequential=False,
                            drop_models=[checks['drop_models'][index]] if checks['drop_models'] else [],
                            **{key: [checks[key][index]] if checks.get(key) else []
                               for key in ('drop_velocities', 'drop_angles')})
            single_events = []
            run_checks(control, isolated, pid, output, single_events, screenshots, game, capture_methods,
                       shot_dir, shot_dir_owned)
            events.extend(re.sub(r'^(SPAWNED|SAMPLE|DROP) 0\b', lambda m: f'{m[1]} {index}', line)
                          for line in single_events)
            control.squirrel('foreach ( p in ::ARES_Drops ) if ( IsValid( p ) ) p.Destroy()')
        checks = dict(checks, drops=[])
    drops = checks['drops']
    if drops:
        models = checks['drop_models'] or [DEFAULT_MODEL] * len(drops)
        token = uuid.uuid4().hex
        # Guarded by a token: a timed-out call still runs later, so a retry
        # must not spawn a second set.
        spawn = [f'if ( !( "ARES_DropToken" in getroottable() ) || ::ARES_DropToken != "{token}" ) {{',
                 f'::ARES_DropToken <- "{token}"', '::ARES_Drops <- []']
        for model in sorted(set(models)):
            spawn.append(f'PrecacheModel( "{model}" )')
        for i, (d, model) in enumerate(zip(drops, models)):
            angles = f'p.SetAngles( {vec(checks["drop_angles"][i])} ); ' if checks.get('drop_angles') else ''
            # Velocity is set after the spawn, once the VPhysics object exists.
            velocity = f'p.SetVelocity( {vec(checks["drop_velocities"][i])} ); ' if checks.get('drop_velocities') else ''
            spawn.append(f'{{ local p = CreateEntity( "prop_physics" ); p.kv.model = "{model}"; p.kv.minhealthdmg = 9999; '
                         f'p.SetOrigin( {vec(d)} ); {angles}DispatchSpawn( p, false ); {velocity}::ARES_Drops.append( p ) }}')
        spawn.append('}')
        spawn.append('foreach ( i, p in ::ARES_Drops ) printl( "[ARES] SPAWNED " + i + " valid=" + IsValid( p ) )')
        spawned = control.squirrel('\n'.join(spawn))
        events += spawned
        invalid = [line.split()[1] for line in spawned if line.endswith('valid=false')]
        if invalid:
            names = sorted({models[int(i)] for i in invalid})
            raise RuntimeError(f'drops {invalid} did not spawn as physics props in R1Delta (models {names}); '
                               'on a compiled map, stage the model files with --model-files')
        report = ('foreach ( i, p in ::ARES_Drops ) { if ( IsValid( p ) ) printl( "[ARES] %s " + i + %s" origin=" + '
                  'p.GetOrigin() + " velocity=" + p.GetVelocity() + " angles=" + p.GetAngles() + '
                  '" bounds_mins=" + p.GetBoundingMins() + " bounds_maxs=" + p.GetBoundingMaxs() ); '
                  'else printl( "[ARES] %s " + i + " z=gone" ) }')
        start = time.monotonic()
        while checks['drop_samples'] and time.monotonic() - start < checks['drop_wait']:
            t = round(time.monotonic() - start, 2)
            events += control.squirrel(report % ('SAMPLE', f'" t={t}" + ', 'SAMPLE'))
            time.sleep(0.2)
        time.sleep(max(0.0, checks['drop_wait'] - (time.monotonic() - start)))
        events += control.squirrel(report % ('DROP', '" z=" + p.GetOrigin().z + ', 'DROP'))
    if checks['views']:
        # The pilot loadout menu covers the screen on maps without a match intro.
        control.squirrel('CloseAllMenus()', context='ui')
        control.console('unpause nomsg')
        time.sleep(1)
    if not checks['views']:
        return
    # This adapter launches a fresh local game. Only the capture phase uses
    # noclip; all collision/drop probes above ran with normal movement/physics.
    # Per-frame SetOrigin alone can drift several units between server ticks.
    control.console('sv_cheats 1')
    control.console('noclip')
    control.console('con_drawnotify 0')  # console lines would cover the top left of every frame
    hide_hud = checks.get('cubemap_balls') or checks.get('hide_hud')
    if hide_hud:
        # The rifle and HUD would cover the spheres or the map.
        control.console('r_drawviewmodel 0')
        control.console('cl_drawhud 0')
    try:
        for i, v in enumerate(checks['views']):
            token = uuid.uuid4().hex
            try:
                control.squirrel(held_view_script(v, token))
                time.sleep(2)
                if checks.get('cubemap_balls'):
                    events += control.squirrel(balls_script(i, v))
                    time.sleep(0.5)
                events += control.squirrel(f'local p = GetPlayerArray()[0]; printl( "[ARES] VIEW {i} origin=" + '
                                           'p.GetOrigin() + " eye=" + p.EyePosition() + " alive=" + IsAlive( p ) )')
                path = output / f'view_{i}.png'
                method = None
                if shot_dir is not None and checks.get('engine_screenshots', False):
                    method = 'engine' if engine_capture(control, shot_dir, path, owned=shot_dir_owned) else None
                if method is None:
                    method = capture_window(pid, path, print_first=True)
                if not method:
                    raise RuntimeError(f'VIEW {i}: screenshot capture failed (engine, PrintWindow and an uncovered screen grab all failed)')
                if capture_methods is not None:
                    capture_methods[str(i)] = method
                screenshots.append(str(path))
            finally:
                control.squirrel(f'if ( "ARES_ViewToken" in getroottable() && ::ARES_ViewToken == "{token}" ) '
                                 '::ARES_ViewToken = ""')
    finally:
        if checks.get('cubemap_balls'):
            control.squirrel('if ( "ARES_Balls" in getroottable() && IsValid( ::ARES_Balls ) ) ::ARES_Balls.Destroy()')
        if hide_hud:
            control.console('r_drawviewmodel 1')
            control.console('cl_drawhud 1')
        control.console('con_drawnotify 1')
        control.console('noclip')


def balls_script(index, view):
    """Server script placing the envballs prop at the held player's eye, facing the view."""
    # One statement per line: R1Delta's compiler wants ";" or a line break
    # before a block's closing brace after a newslot (<-).
    return '\n'.join([
        'if ( !( "ARES_Balls" in getroottable() ) || !IsValid( ::ARES_Balls ) ) {',
        f'local b = CreateEntity( "prop_dynamic" ); b.kv.model = "{BALLS_MODEL}"; b.kv.solid = 0',
        'DispatchSpawn( b, false )',
        '::ARES_Balls <- b',
        '}',
        'local p = GetPlayerArray()[0]',
        '::ARES_Balls.SetOrigin( p.EyePosition() )',
        f'::ARES_Balls.SetAngles( Vector( {float(view[3])}, {float(view[4])}, 0 ) )',
        f'printl( "[ARES] BALLS {index} valid=" + IsValid( ::ARES_Balls ) + " origin=" + ::ARES_Balls.GetOrigin() )'])


def free_port():
    with socket.socket() as sock:
        sock.bind(('127.0.0.1', 0))
        return sock.getsockname()[1]


def launch(session, port):
    app, game = Path(session['app']), Path(session['game'])
    env = os.environ.copy()
    # As R1Delta's launcher (launcher_ex/App.xaml.cs): no -game, game cwd, DLL paths.
    env.update(FROM_DELTA_LAUNCHER='1', ContentId='1025161', __COMPAT_LAYER='NoDTToDITMouseBatch=1')
    paths = [app / 'r1delta/bin_delta', app / 'r1delta/bin', game / 'bin/x64_retail', game / 'r1/bin/x64_retail']
    env['PATH'] = os.pathsep.join([str(p) for p in paths if p.is_dir()] + [env.get('PATH', '')])
    # -multiple (R1Delta's tier0): without it a second Titanfall process, such as a retry while the
    # previous attempt is still closing, stops at a modal "only one instance" dialog and hangs the run.
    command = [str(app / 'Titanfall.exe'), '-multiple', '-novid', '-usemcp', '-windowed', '-w', '1280', '-h', '720',
               '+developer', '1', '+mcp_start_http', str(port)]
    build_navigation = session.get('build_navigation', False)
    if type(build_navigation) is not bool:
        raise ValueError('build_navigation must be a boolean')
    if build_navigation:
        command.insert(1, AIN_BUILD_FLAG)
    if session.get('userdir'):
        # Settings, profile and screenshots go here instead of the player's Saved Games
        # (r1delta/src/windows/userdir.cpp).
        command[1:1] = ['-r1delta_userdir', str(session['userdir'])]
    return subprocess.Popen(command, cwd=game, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def screenshot_dir(session):
    """Where R1Delta's engine writes screenshots: <userdir>/Respawn/R1Delta/Screenshots, the
    user directory being -r1delta_userdir or the player's Saved Games."""
    root = Path(session['userdir']) if session.get('userdir') else Path(os.environ.get('USERPROFILE', '')) / 'Saved Games'
    return root / 'Respawn' / 'R1Delta' / 'Screenshots'


def engine_capture(control, folder, path, timeout=6.0, owned=False):
    """Take an engine screenshot and convert it to PNG at path.

    Only the bare, auto-numbered 'screenshot' command is used. In R1Delta 5.0.10,
    'screenshot <name>' throws an unhandled C++ exception that ends the game, and
    'jpeg <name>' and cl_screenshotname write nothing. The new file is the one that was not
    in the folder before the command. It is deleted after conversion only if the folder
    belongs to this run (owned)."""
    from PIL import Image
    folder = Path(folder)
    before = {p.name for p in folder.glob('*')} if folder.is_dir() else set()
    control.console('screenshot')
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        time.sleep(0.25)
        if not folder.is_dir():
            continue
        for source in sorted(p for p in folder.glob('*.tga') if p.name not in before):
            try:
                with Image.open(source) as frame:
                    frame.load()
                    Path(path).parent.mkdir(parents=True, exist_ok=True)
                    frame.convert('RGB').save(path, format='PNG')
            except (OSError, ValueError):
                continue  # still being written
            if owned:
                source.unlink()
            return True
    return False


def newest_crash_report(app, since):
    """The R1Delta crash report written after `since` (epoch seconds), with its summary line."""
    reports = [p for p in (Path(app) / 'crashes').glob('r1delta_crash_*.log') if p.stat().st_mtime >= since]
    if not reports:
        return None
    path = max(reports, key=lambda p: p.stat().st_mtime)
    summary = next((line.strip() for line in path.read_text(encoding='utf-8', errors='replace').splitlines()[:20]
                    if line.startswith('SUMMARY:')), '')
    return {'path': str(path), 'summary': summary}


def stop(process, control):
    if process is None or process.poll() is not None:
        return
    try:
        control.console('quit')
        process.wait(timeout=30)
    except (OSError, RuntimeError, subprocess.TimeoutExpired, urllib.error.URLError):
        process.kill()
        process.wait(timeout=30)


def attempt(session, checks, output, timeout):
    port = free_port()
    control = Control(port)
    launched = time.time()
    process = launch(session, port)
    report = {'map': session['map'], 'events': [], 'errors': [], 'screenshots': [], 'loaded': False, 'finished': False}
    start = time.monotonic()
    try:
        while not control.healthy():
            if process.poll() is not None:
                raise RuntimeError(f'R1Delta exited with code {process.returncode} before its control server started')
            if time.monotonic() - start > timeout:
                raise TimeoutError('R1Delta control server did not start')
            time.sleep(1)
        control.initialize()
        time.sleep(5)  # let the main menu finish initialising
        if checks.get('mode_check') is not None:
            control.console('mp_gamemode ' + checks['mode_check']['mode'])
        control.console('map ' + session['map'])
        requested = time.monotonic()
        while True:
            if process.poll() is not None:
                raise RuntimeError(f'R1Delta exited with code {process.returncode} while loading the map')
            if time.monotonic() - start > timeout:
                raise TimeoutError('map did not load')
            state = control.state()
            if state.get('in_game') and state.get('current_map', '').lower() in (session['map'].lower(),
                                                                              session['map'].lower() + '.bsp'):
                break
            time.sleep(0.25)
        # From the map command to in game, at the 0.25 s poll granularity.
        report['load_seconds'] = round(time.monotonic() - requested, 2)
        while True:  # the local player spawns after the map loads
            try:
                if control.squirrel('printl( "[ARES] PLAYERS " + GetPlayerArray().len() )') != ['PLAYERS 0']:
                    break
            except RuntimeError:
                pass
            if time.monotonic() - start > timeout:
                raise TimeoutError('no player spawned')
            time.sleep(2)
        report['loaded'] = True
        # The pilot loadout menu runs "setpause nomsg" on maps without a match
        # intro, which stops server time (and physics); "unpause" is a no-op otherwise.
        control.console('unpause nomsg')
        time.sleep(3)
        report['events'].append('BEGIN')
        report['capture_methods'] = {}
        run_mode_checks(control, checks.get('mode_check'), report['events'])
        if checks.get('spawn_probe') is not None:
            report['events'].extend(control.squirrel('local player=GetPlayerArray()[0];' + spawn_script(checks['spawn_probe'])))
        run_capture_checks(control, checks.get('cp_capture'), report['events'])
        run_navigation_checks(control, checks.get('navigation_probe'), report['events'])
        run_titan_checks(control, checks.get('titans', []), report['events'])
        run_trigger_checks(control, checks.get('triggers', []), report['events'])
        run_checks(control, checks, process.pid, output, report['events'], report['screenshots'],
                   Path(session['game']), report['capture_methods'],
                   shot_dir=screenshot_dir(session), shot_dir_owned=bool(session.get('userdir')))
        report['events'].append('DONE')
        report['finished'] = True
    except Exception as error:
        report['errors'].append(f'{type(error).__name__}: {error}')
        try:  # the last console lines usually name the failure
            lines = control.call('get_console_log', {}, timeout=10).get('structuredContent', {}).get('lines', [])
            report['console_tail'] = [line.rstrip() for line in lines]
        except Exception:
            pass
    finally:
        stop(process, control)
    if not report['finished']:
        # R1Delta writes a report with a call stack and the last console lines when it crashes.
        crash = newest_crash_report(session['app'], launched)
        if crash:
            report['crash_report'] = crash
            report['errors'].append('R1Delta crashed: ' + (crash['summary'] or crash['path']))
    if report['finished']:
        report['errors'] += capture_errors(report['events'], checks.get('cp_capture'))
        report['errors'] += mode_errors(report['events'], checks.get('mode_check'))
        report['errors'] += navigation_errors(report['events'], checks.get('navigation_probe'))
        report['errors'] += titan_errors(report['events'], checks.get('titans', []))
        report['errors'] += spawn_errors(report['events'], checks.get('spawn_probe'))
        report['errors'] += trigger_errors(report['events'], checks.get('triggers', []))
        report['errors'] += expectation_errors(report['events'], checks['expect'])
        report['errors'] += view_errors(report['events'], checks['views'])
        frames = review_frames(report['screenshots'])
        report['frames'], report['frame_warnings'] = frames['frames'], frames['warnings']
        report['errors'] += frames['errors']
    return report


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument('--game', type=Path, help='Titanfall install (default: R1Delta InstallPath)')
    p.add_argument('--r1delta', type=Path, help='R1Delta app directory (default: newest app-*)')
    p.add_argument('--maps', type=Path, help='Folder with the compiled .bsp/.ent; omit for a retail map')
    p.add_argument('--map', required=True)
    p.add_argument('--checks', type=Path)
    p.add_argument('--model-files', type=Path,
                   help="Loose model tree (e.g. Titanfall Online's assets_dump) to stage drop models from; "
                        'needed for drops on compiled maps')
    p.add_argument('--material-files', type=Path,
                   help='Explicit tree containing materials/*.vmt and *.vtf dependencies to stage, '
                        'plus models/ (.mdl, .vvd, .vtx, ...) when present, e.g. r1delta/<Name> of '
                        'build_tf1_package.py')
    p.add_argument('--output', type=Path, required=True)
    p.add_argument('--timeout', type=int, default=300, help='Seconds to start, load and spawn')
    p.add_argument('--attempts', type=int, default=3)
    p.add_argument('--keep-startup-videos', action='store_true',
                   help='leave r1/media/startupvids.txt alone (by default it is emptied; the original is kept '
                        'as startupvids.txt.ares-original, restore with harness_common.py restore-videos)')
    p.add_argument('--user-profile', action='store_true',
                   help="use the player's own R1Delta settings and profile (Saved Games/Respawn/R1Delta) instead of "
                        'an isolated user directory in OUTPUT/r1delta_userdir')
    args = p.parse_args(argv)
    if not 30 <= args.timeout <= 3600 or args.attempts < 1:
        p.error('--timeout must be 30..3600 and --attempts at least 1')
    try:
        checks = validate_checks(json.loads(args.checks.read_text(encoding='utf-8-sig')) if args.checks else {})
        args.output.mkdir(parents=True, exist_ok=True)
        precache = (checks['drop_models'] if checks['drops'] else []) + ([BALLS_MODEL] if checks['cubemap_balls'] else [])
        session = prepare(find_app(args.r1delta), find_game(args.game), args.maps, args.map,
                          precache if (checks['drops'] or checks['cubemap_balls']) else None,
                          model_source=args.model_files, material_source=args.material_files)
        if not args.user_profile:
            session['userdir'] = str((args.output / 'r1delta_userdir').resolve())
    except Exception as error:  # report.json in the usual place, whatever failed
        write_failure_report(args.output, args.map, error)
        return 1
    # -novid does not stop R1Delta's intro videos; an empty list does.
    videos = None if args.keep_startup_videos else skip_startup_videos(Path(session['r1']) / 'media')
    try:
        for number in range(1, args.attempts + 1):
            report = attempt(session, checks, args.output, args.timeout)
            report['attempts'] = number
            if report['loaded'] or number == args.attempts:
                break
            print(f'attempt {number}: {report["errors"]}, retrying', flush=True)
    except Exception as error:
        report = write_failure_report(args.output, args.map, error)
    finally:
        cleanup(session)
    report['startup_videos'] = videos
    (args.output / 'report.json').write_text(json.dumps(report, indent=2))
    print(json.dumps(report, indent=2))
    return 0 if report['finished'] and not report['errors'] else 1


if __name__ == '__main__':
    sys.exit(main())
