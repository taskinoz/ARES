"""Load a compiled Titanfall 1 map in Titanfall Online (TFORevive) and run checks.

Installs the map folder as a temporary mod, adds a _mapspawn hook that runs
traces and takes screenshots from chosen views, launches TFO without auth,
waits for the run to finish in tforevive.log, collects the results, then
removes the mod and restores enabledmods.json. Offline sessions have no player
data, so the hook falls back to a stock pilot settings file to let the player
spawn. Copyright (C) 2026 MRVN-Radiant contributors. GPL-2.0-or-later.

  python harnesses/adapters/tfo_harness.py --game "D:/Games/Titanfall Online" \\
      --maps BUILD_DIR --map mp_name --checks checks.json --output REPORT_DIR

--maps accepts a build root or its maps/ folder; a missing BSP fails before
any game files are touched. If TFO exits before level load, see
harnesses/docs/tfo.md#startup-blockers for the sentry.dll workaround.

checks.json: {"traces": [[x, y, z, ex, ey, ez], ...],
              "hulls": [[x,y,z,ex,ey,ez,minx,miny,minz,maxx,maxy,maxz], ...],
              "views": [[x, y, z, pitch, yaw], ...], "view_commands": ["thirdperson"],
              "drops": [[x, y, z], ...],
              "drop_sequential": true,
              "drop_models": ["models/containers/barrel.mdl", ...],
              "drop_wait": 8,
              "drop_samples": true,
              "entity_snapshot": 71319601,
              "expect": {"trace_z": [[0, 63.9, 64.1]],
                         "drop_z": [[0, 65, 66]]}}
Optional expectations give [check index, minimum Z, maximum Z]; failures make
this command return nonzero. Sequential drops isolate each physics object.
Optional drop_models must match drops and use models/... .mdl paths; they use
the selected model's physics and appearance. Omit them for the legacy rocket
physics probe. drop_wait is the positive observation duration in seconds
(default 4), per object for sequential drops or shared for simultaneous drops.
drop_velocities and drop_angles give a start velocity (a throw) and pitch, yaw,
roll for each drop. drop_samples logs every simultaneous drop's position each 0.2 seconds.
entity_snapshot (a trace mask) logs an ENT line for every entity with a model as
it stands in game: class, model, name, origin, angles, bounds, parent, and
whether a line down through its centre under that mask stops on it.
"""
import argparse
import ctypes
import ctypes.wintypes
import json
import math
import os
import re
import shutil
import subprocess
import sys
import time
import uuid
from pathlib import Path
from physics_observations import observations, vector as parse_vector
from tf1_sidecars import require_entity_sidecars
from tf1_ain import navigation_graph
from navigation_checks import validate_navigation, navigation_script, navigation_errors
from combat_checks import validate_combat, combat_script, combat_errors
from flight_checks import validate_flight, flight_script, flight_errors
from drop_checks import validate_drops, drop_script, drop_errors

from capture_checks import validate_capture, capture_errors, capture_script
from screenshots import collect_engine_screenshot, convert_frame, fresh_numbered, review_frames
from sound_definitions import load_sound_sources
from tfo_cp_dialogue import patch_dialogue, validate_compat
from mode_checks import validate_mode, mode_errors, mode_script
from titan_checks import validate_titans, titan_errors, titan_script
from spawn_checks import validate_spawn, spawn_script, spawn_errors
from trigger_checks import validate_triggers, trigger_errors, trigger_script
from harness_common import write_failure_report

MOD = 'ARES.TF1Harness'
STACK_OVERFLOW = 0xC00000FD


def map_source(maps, map_name):
    """Return the folder holding the compiled BSP, accepting a build root or maps folder.

    Passing a build root whose BSP sits one level deeper installs an empty
    `mod/maps` directory; TFO then stays on the loading screen with no marker.
    Resolve both layouts here and fail before touching the game instead.
    """
    maps = Path(maps)
    source = maps / 'maps' if (maps / 'maps' / f'{map_name}.bsp').is_file() else maps
    if not (source / f'{map_name}.bsp').is_file():
        raise ValueError(f'missing compiled map: {maps / (map_name + ".bsp")}')
    return source


def target_map_started(text, map_name):
    return bool(re.search(r'UICodeCallback_LevelLoadingStarted:\s*' + re.escape(map_name) + r'(?:\s|$)', text))


def target_map_loaded(text, map_name):
    return bool(re.search(r'UICodeCallback_LevelLoadingFinished:\s*' + re.escape(map_name) +
                          r'\s+\(error:\s*false\)', text))


def saved_enabled_mods(game: Path) -> bytes:
    """The user's enabledmods.json, kept on disk while a run changes it.

    A run that was killed leaves its copy behind; that copy is the user's file, not the
    one the run edited.
    """
    enabled, saved = game/'Mods/enabledmods.json', game/'Mods/enabledmods.json.ares-backup'
    if saved.is_file():
        enabled.write_bytes(saved.read_bytes())
        print('restored enabledmods.json from a run that was stopped before it could clean up', flush=True)
    else:
        saved.write_bytes(enabled.read_bytes())
    return saved.read_bytes()


SHADER_ROOT = 'Data/platform'
SHADER_RECORD = 'Mods/ares-shaders.json'


def remove_shaders(game):
    """Delete the shader files and folders a run added, also one that was killed."""
    record = game/SHADER_RECORD
    if not record.is_file():
        return
    added = json.loads(record.read_text(encoding='utf-8'))
    for name in added['files']:
        (game/name).unlink(missing_ok=True)
    for name in reversed(added['folders']):
        try:
            (game/name).rmdir()
        except OSError:  # gone, or somebody else's file is in it
            pass
    record.unlink()


def install_shaders(game, files):
    """Copy (file, shaders/... path) pairs to Data/platform until remove_shaders.

    TFO opens shaders under its PLATFORM path, and TFORevive adds mod folders to GAME
    only, so a mod's own shaders/ is never read. An existing file is never replaced.
    """
    remove_shaders(game)
    names = [f'{SHADER_ROOT}/{relative.as_posix()}' for _, relative in files]
    for name in names:
        if (game/name).exists():
            raise ValueError(f'{game/name} exists; remove it first')
    if not files:
        return
    folders = {parent.as_posix() for name in names for parent in Path(name).parents if parent.as_posix() != '.'}
    folders = sorted(folder for folder in folders if not (game/folder).exists())
    (game/SHADER_RECORD).write_text(json.dumps({'files': names, 'folders': folders}), encoding='utf-8')
    for (source, _), name in zip(files, names):
        (game/name).parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, game/name)


def run_stopped(text):
    return any(marker in text for marker in ('[ARES] DONE', 'A CRASH HAS BEEN CAPTURED', 'SCRIPT ERROR'))


def retry_launch(text, map_name, exit_code):
    """Retry launches that died before the map: TFO's startup stack overflow logs a
    UI SCRIPT ERROR too, so a script error only ends the attempts after any other exit."""
    if target_map_started(text, map_name):
        return False
    return exit_code == STACK_OVERFLOW or 'SCRIPT ERROR' not in text


def game_crashed(text, exit_code):
    return 'A CRASH HAS BEEN CAPTURED' in text or exit_code not in (None, 0)


EXPECT_KINDS = (('trace_z', 'TRACE'), ('hull_z', 'HULL'), ('drop_z', 'DROP'),
                ('drop_speed', 'DROP_SPEED'), ('drop_bounds_bottom', 'DROP_BOUNDS_BOTTOM'),
                ('drop_x', 'DROP_X'), ('drop_y', 'DROP_Y'), ('drop_settle', 'DROP_SETTLE'))
SETTLE_SECONDS = 2.0


def settle_movement(events, index):
    """How far drop ``index`` moved over the last SETTLE_SECONDS of its SAMPLE
    events and its final DROP event. R1Delta's GetVelocity only echoes the
    velocity a prop was given, so settling is measured from positions."""
    samples = []
    for event in events:
        match = re.match(rf'SAMPLE {index} t=(\S+) ', event)
        if match:
            try:
                samples.append((float(match[1]), parse_vector(event, 'origin')))
            except ValueError:
                pass
    finals = [row['origin'] for row in observations({'events': events}) if row['index'] == index and 'origin' in row]
    if not finals or not samples:
        return None
    last = samples[-1][0]
    if last < SETTLE_SECONDS:
        return None
    window = [origin for t, origin in samples if t >= last - SETTLE_SECONDS] + [finals[-1]]
    return max(math.dist(window[0], origin) for origin in window)


def height_expectations(expect):
    keys = {key for key, _ in EXPECT_KINDS}
    if not isinstance(expect, dict) or set(expect) - keys:
        raise ValueError('unsupported expectation; use ' + ', '.join(sorted(keys)))
    result = []
    for key, kind in EXPECT_KINDS:
        rows = expect.get(key, [])
        if not isinstance(rows, list):
            raise ValueError(f'{key} must be a list')
        for row in rows:
            if (not isinstance(row, list) or len(row) != 3 or type(row[0]) is not int or row[0] < 0 or
                    any(type(v) not in (int, float) or not math.isfinite(v) for v in row[1:]) or row[1] > row[2]):
                raise ValueError(f'{key} expectations must be [nonnegative index, finite minimum, finite maximum]')
            result.append((kind, *row))
    return result


def expectation_errors(events, expect):
    errors = []
    for kind, index, low, high in height_expectations(expect):
        if kind in ('DROP_SPEED', 'DROP_BOUNDS_BOTTOM'):
            field = 'speed' if kind == 'DROP_SPEED' else 'world_bounds_bottom'
            rows = [row for row in observations({'events': events}) if row['index'] == index]
            values = [row[field] for row in rows if field in row]
            if not rows or len(values) != len(rows) or any(not low <= value <= high for value in values):
                errors.append(f'{kind} {index}: expected [{low}, {high}], observed {values or "missing diagnostics"}')
            continue
        if kind in ('DROP_X', 'DROP_Y'):
            axis = 0 if kind == 'DROP_X' else 1
            rows = [row for row in observations({'events': events}) if row['index'] == index]
            values = [row['origin'][axis] for row in rows if 'origin' in row]
            if not rows or len(values) != len(rows) or any(not low <= value <= high for value in values):
                errors.append(f'DROP {index}: expected {"XY"[axis]} in [{low}, {high}], '
                              f'observed {values or "no final origin"}')
            continue
        if kind == 'DROP_SETTLE':
            moved = settle_movement(events, index)
            if moved is None or not low <= moved <= high:
                errors.append(f'DROP {index}: expected settling movement in [{low}, {high}] over the last '
                              f'{SETTLE_SECONDS:g} s, observed {moved if moved is not None else "too few samples (drop_samples)"}')
            continue
        pattern = rf'^{kind} {index} fraction=\S+ end=(\S+)' if kind in ('TRACE', 'HULL') else rf'^DROP {index} z=(\S+)'
        matches = [match.group(1) for event in events if (match := re.search(pattern, event))]
        try:
            values = [float(value) for value in matches]
        except ValueError:
            values = []
        if not values or any(not math.isfinite(value) or not low <= value <= high for value in values):
            errors.append(f'{kind} {index}: expected Z in [{low}, {high}], observed {matches or "no result"}')
    return errors


def screenshot_results(output, view_count, captured):
    """Only successful captures from this launch count; ignore stale output PNGs."""
    shots = [Path(output) / f'view{i}.png' for i in range(view_count)
             if str(i) in captured and (Path(output) / f'view{i}.png').is_file()]
    names = {shot.name for shot in shots}
    errors = [f'VIEW {i}: no screenshot captured in this launch' for i in range(view_count)
              if f'view{i}.png' not in names]
    return shots, errors


def view_errors(events, views):
    errors = []
    for index, view in enumerate(views):
        matches = [event for event in events if re.match(rf'^VIEW {index}(?:\s|$)', event)]
        if len(matches) != 1:
            errors.append(f'VIEW {index}: expected one recorded pose, found {len(matches)}')
            continue
        if re.search(r'\bfreecam=true\b', matches[0]):
            continue  # the camera, not the player, was placed; nothing can drift or die
        if not re.search(r'\balive=true(?:\s|$)', matches[0]):
            errors.append(f'VIEW {index}: player is dead or alive state was not recorded')
        try:
            origin = parse_vector(matches[0], 'origin')
            parse_vector(matches[0], 'eye')
            if math.dist(origin, view[:3]) > 1.0:
                errors.append(f'VIEW {index}: player origin drifted from the requested position: {origin}')
        except ValueError as exc:
            errors.append(f'VIEW {index}: {exc}')
    return errors


def executable_path_key(path):
    # Compare canonical long paths: CI temp folders use 8.3 names (RUNNER~1),
    # and QueryFullProcessImageNameW may echo whichever form launched the process.
    return os.path.normcase(os.path.realpath(str(path)))


class CrashHandlers:
    def __init__(self, parent_pid, game):
        self.parent_pid = parent_pid
        self.executables = {name: executable_path_key(game / 'Bin' / name)
                            for name in ('crashpad_handler.exe', 'messagebox-win.exe')}
        self.handles = {}

    def capture(self):
        class ProcessEntry(ctypes.Structure):
            _fields_ = [('size', ctypes.wintypes.DWORD), ('usage', ctypes.wintypes.DWORD),
                        ('pid', ctypes.wintypes.DWORD), ('heap', ctypes.c_size_t),
                        ('module', ctypes.wintypes.DWORD), ('threads', ctypes.wintypes.DWORD),
                        ('parent', ctypes.wintypes.DWORD), ('priority', ctypes.wintypes.LONG),
                        ('flags', ctypes.wintypes.DWORD), ('name', ctypes.wintypes.WCHAR * 260)]

        kernel = ctypes.WinDLL('kernel32', use_last_error=True)
        kernel.CreateToolhelp32Snapshot.argtypes = [ctypes.wintypes.DWORD, ctypes.wintypes.DWORD]
        kernel.CreateToolhelp32Snapshot.restype = ctypes.wintypes.HANDLE
        kernel.Process32FirstW.argtypes = [ctypes.wintypes.HANDLE, ctypes.POINTER(ProcessEntry)]
        kernel.Process32NextW.argtypes = [ctypes.wintypes.HANDLE, ctypes.POINTER(ProcessEntry)]
        kernel.OpenProcess.argtypes = [ctypes.wintypes.DWORD, ctypes.wintypes.BOOL, ctypes.wintypes.DWORD]
        kernel.OpenProcess.restype = ctypes.wintypes.HANDLE
        kernel.QueryFullProcessImageNameW.argtypes = [ctypes.wintypes.HANDLE, ctypes.wintypes.DWORD,
                                                     ctypes.wintypes.LPWSTR, ctypes.POINTER(ctypes.wintypes.DWORD)]
        kernel.CloseHandle.argtypes = [ctypes.wintypes.HANDLE]
        snapshot = kernel.CreateToolhelp32Snapshot(2, 0)
        if snapshot == ctypes.wintypes.HANDLE(-1).value:
            return
        try:
            entry = ProcessEntry()
            entry.size = ctypes.sizeof(entry)
            found = kernel.Process32FirstW(snapshot, ctypes.byref(entry))
            entries = []
            while found:
                entries.append((entry.pid, entry.parent, entry.name.casefold()))
                found = kernel.Process32NextW(snapshot, ctypes.byref(entry))
            # A crashpad child may launch the dialog. Resolve parents after the
            # complete snapshot so process enumeration order does not matter.
            pending = True
            while pending:
                pending = False
                for pid, parent, name in entries:
                    if (parent not in {self.parent_pid, *self.handles} or
                            name not in self.executables or pid in self.handles):
                        continue
                    handle = kernel.OpenProcess(0x101001, False, pid)
                    if handle:
                        path = ctypes.create_unicode_buffer(32768)
                        length = ctypes.wintypes.DWORD(len(path))
                        if (kernel.QueryFullProcessImageNameW(handle, 0, path, ctypes.byref(length)) and
                                executable_path_key(path.value) == self.executables[name]):
                            self.handles[pid] = handle
                            pending = True
                        else:
                            kernel.CloseHandle(handle)
        finally:
            kernel.CloseHandle(snapshot)

    def close(self, crashed):
        kernel = ctypes.WinDLL('kernel32', use_last_error=True)
        kernel.TerminateProcess.argtypes = [ctypes.wintypes.HANDLE, ctypes.wintypes.UINT]
        kernel.WaitForSingleObject.argtypes = [ctypes.wintypes.HANDLE, ctypes.wintypes.DWORD]
        kernel.WaitForSingleObject.restype = ctypes.wintypes.DWORD
        kernel.CloseHandle.argtypes = [ctypes.wintypes.HANDLE]
        if crashed:
            for pid, handle in self.handles.items():
                if kernel.TerminateProcess(handle, 1):
                    print(f'closed TFO crash handler {pid}', flush=True)
        for handle in self.handles.values():
            if crashed:
                kernel.WaitForSingleObject(handle, 5000)
            kernel.CloseHandle(handle)
        self.handles.clear()


SCRIPT = r'''
// ARES TF1 harness: native probes and screenshots, then quit.
%TRIGGER_SCRIPT%
%TITAN_SCRIPT%
%CAPTURE_SCRIPT%
%NAVIGATION_SCRIPT%
%FLIGHT_SCRIPT%
%DROP_SCRIPT%
::ARES_TraceMasks <- %TRACE_MASKS%
::ARES_HullMasks <- %HULL_MASKS%
::ARES_Traces <- %TRACES%
::ARES_Hulls <- %HULLS%
::ARES_Views <- %VIEWS%
::ARES_ViewCommands <- %VIEW_COMMANDS%
::ARES_Freecam <- %FREECAM%
::ARES_Drops <- %DROPS%
::ARES_DropSequential <- %DROP_SEQUENTIAL%
::ARES_DropModels <- %DROP_MODELS%
::ARES_DropVelocities <- %DROP_VELOCITIES%
::ARES_DropAngles <- %DROP_ANGLES%
::ARES_DropWait <- %DROP_WAIT%
::ARES_DropSamples <- %DROP_SAMPLES%

// This include runs during level initialization, before prop spawning is allowed.
foreach ( model in ARES_DropModels ) PrecacheModel( model )

::ARES_OriginalPilotSetFile <- GetPlayerPilotSetFile
function GetPlayerPilotSetFile( self )
{
	local file = null
	try { file = ARES_OriginalPilotSetFile( self ) } catch ( e ) {}
	if ( file == null )
		file = "pilot_male_fastest"  // offline sessions have no loadout data
	return file
}

function ARES_Log( text ) { printl( "[ARES] " + text ) }

function ARES_LogDrop( i, prop )
{
	if ( IsValid( prop ) )
		ARES_Log( "DROP " + i + " z=" + prop.GetOrigin().z + " origin=" + prop.GetOrigin() + " velocity=" + prop.GetVelocity() + " angles=" + prop.GetAngles() + " bounds_mins=" + prop.GetBoundingMins() + " bounds_maxs=" + prop.GetBoundingMaxs() )
	else
		ARES_Log( "DROP " + i + " z=gone" )
}

::ARES_Snapshot <- %ENTITY_SNAPSHOT%
::ARES_SnapshotClasses <- [ "prop_physics", "prop_physics_multiplayer", "prop_dynamic", "prop_dynamic_override",
	"script_mover", "func_brush", "func_door", "func_door_rotating", "func_movelinear", "func_rotating",
	"npc_turret_mega", "npc_turret_mega_bb", "npc_turret_sentry", "prop_control_panel", "prop_bigbrother_panel",
	"prop_exfil_panel", "info_hardpoint", "npc_marvin", "npc_titan", "npc_dropship", "prop_door" ]

// One line per entity with a model: where it is in game, how big, and whether a line
// down through its centre under the snapshot mask stops on the entity itself.
function ARES_SnapshotOne( e, player )
{
	local model = ""
	try { model = e.GetModelName() } catch ( x ) {}
	if ( model == null || model == "" )
		return
	local s = "ENT class=" + e.GetClassname() + " model=" + model
	try { s += " name=" + e.GetName() } catch ( x ) {}
	try { s += " origin=" + e.GetOrigin().x + "," + e.GetOrigin().y + "," + e.GetOrigin().z } catch ( x ) {}
	try { s += " angles=" + e.GetAngles().x + "," + e.GetAngles().y + "," + e.GetAngles().z } catch ( x ) {}
	try
	{
		local lo = e.GetBoundingMins(), hi = e.GetBoundingMaxs()
		s += " mins=" + lo.x + "," + lo.y + "," + lo.z + " maxs=" + hi.x + "," + hi.y + "," + hi.z
		local c = e.GetOrigin() + ( lo + hi ) * 0.5
		local top = Vector( c.x, c.y, e.GetOrigin().z + hi.z + 8 ), bottom = Vector( c.x, c.y, e.GetOrigin().z + lo.z - 8 )
		local r = TraceLine( top, bottom, player, ARES_Snapshot, TRACE_COLLISION_GROUP_NONE )
		s += " blocks=" + ( r.hitEnt == e ) + " hit=" + ( r.hitEnt == null ? "null" : r.hitEnt.GetClassname() ) + " fraction=" + r.fraction
	}
	catch ( x ) { s += " error=" + x }
	try { s += " parent=" + ( e.GetParent() == null ? "none" : e.GetParent().GetClassname() ) } catch ( x ) {}
	ARES_Log( s )
}

function ARES_RunSnapshot( player )
{
	if ( ARES_Snapshot == null )
		return
	try { ARES_Log( "CVAR sv_pushaway_clientside_size=" + GetConVarFloat( "sv_pushaway_clientside_size" ) ) } catch ( x ) {}
	local count = 0
	try
	{
		local e = Entities.First()
		while ( e != null )
		{
			ARES_SnapshotOne( e, player )
			count++
			e = Entities.Next( e )
		}
		ARES_Log( "SNAPSHOT walk=all entities=" + count )
		return
	}
	catch ( x ) { ARES_Log( "SNAPSHOT walk=failed " + x ) }
	foreach ( cls in ARES_SnapshotClasses )
		foreach ( e in GetEntArrayByClass_Expensive( cls ) )
		{
			ARES_SnapshotOne( e, player )
			count++
		}
	ARES_Log( "SNAPSHOT walk=classes entities=" + count )
}

function ARES_Run( player )
{
	player.EndSignal( "OnDestroy" )
	wait 3
	ARES_Log( "BEGIN" )
	ARES_RunSnapshot( player )
	%MODE_SCRIPT%
	%SPAWN_SCRIPT%
	ARES_RunCapture(player)
	foreach(e in ARES_CaptureEvents) ARES_Log(e)
	%NAVIGATION_RUN%
	ARES_RunFlightProfile()
	foreach(e in ARES_FlightEvents) ARES_Log(e)
	ARES_RunDrops(player)
	ARES_RunTitans()
	foreach(e in ARES_TitanEvents) ARES_Log(e)
	ARES_RunTriggers(player)
	foreach(e in ARES_TriggerEvents) ARES_Log(e)
	foreach ( i, t in ARES_Traces )
	{
		local mask = ARES_TraceMasks.len() ? ARES_TraceMasks[i] : TRACE_MASK_PLAYERSOLID
		local result = TraceLine( Vector( t[0], t[1], t[2] ), Vector( t[3], t[4], t[5] ), player, mask, TRACE_COLLISION_GROUP_NONE )
		ARES_Log( "TRACE " + i + " fraction=" + result.fraction + " end=" + result.endPos.z + " solid=" + result.startSolid + " normal=" + result.surfaceNormal )
	}
	foreach ( i, t in ARES_Hulls )
	{
		local mask = ARES_HullMasks.len() ? ARES_HullMasks[i] : TRACE_MASK_PLAYERSOLID
		local result = TraceHull( Vector( t[0], t[1], t[2] ), Vector( t[3], t[4], t[5] ), Vector( t[6], t[7], t[8] ), Vector( t[9], t[10], t[11] ), player, mask, TRACE_COLLISION_GROUP_NONE )
		ARES_Log( "HULL " + i + " fraction=" + result.fraction + " end=" + result.endPos.z + " solid=" + result.startSolid + " normal=" + result.surfaceNormal )
	}
	// Physics objects dropped from each point show whether VPhysics collides with the world.
	local dropped = []
	foreach ( i, d in ARES_Drops )
	{
		local prop = CreateEntity( "prop_physics" )
		prop.kv.model = ARES_DropModels.len() ? ARES_DropModels[i] : "models/weapons/bullets/projectile_rocket.mdl"
		prop.kv.minhealthdmg = 9999
		prop.SetOrigin( Vector( d[0], d[1], d[2] ) )
		if ( ARES_DropAngles.len() ) prop.SetAngles( Vector( ARES_DropAngles[i][0], ARES_DropAngles[i][1], ARES_DropAngles[i][2] ) )
		DispatchSpawn( prop, false )
		// After the spawn, once the VPhysics object exists.
		if ( ARES_DropVelocities.len() ) prop.SetVelocity( Vector( ARES_DropVelocities[i][0], ARES_DropVelocities[i][1], ARES_DropVelocities[i][2] ) )
		if ( !ARES_DropModels.len() ) prop.SetModel( "models/weapons/grenades/m20_f_grenade.mdl" )
		dropped.append( prop )
		if ( ARES_DropSequential )
		{
			if ( ARES_DropSamples )
			{
				for ( local t = 0.0; t < ARES_DropWait; t += 0.2 )
				{
					if ( IsValid( prop ) )
						ARES_Log( "SAMPLE " + i + " t=" + t + " origin=" + prop.GetOrigin() + " velocity=" + prop.GetVelocity() )
					wait 0.2
				}
			}
			else
				wait ARES_DropWait
			ARES_LogDrop( i, prop )
			if ( IsValid( prop ) ) prop.Destroy()
		}
	}
	if ( dropped.len() && !ARES_DropSequential )
	{
		if ( ARES_DropSamples )
		{
			for ( local t = 0.0; t < ARES_DropWait; t += 0.2 )
			{
				foreach ( i, prop in dropped )
					if ( IsValid( prop ) )
						ARES_Log( "SAMPLE " + i + " t=" + t + " origin=" + prop.GetOrigin() + " velocity=" + prop.GetVelocity() )
				wait 0.2
			}
		}
		else
			wait ARES_DropWait
		foreach ( i, prop in dropped )
			ARES_LogDrop( i, prop )
	}
	if ( ARES_Views.len() && ARES_ViewCommands.len() )
	{
		ServerCommand( "sv_cheats 1" )
		wait 1
		foreach ( command in ARES_ViewCommands )
			ClientCommand( player, command )
		wait 1
	}
	if ( ARES_Freecam && ARES_Views.len() )
	{
		// The client freecam renders from any pose with no HUD; the player
		// stays where it is, so gravity and death can't move the view.
		ServerCommand( "sv_cheats 1" )
		wait 1
		ClientCommand( player, "freecam_enable" )
		ClientCommand( player, "cl_drawhud 0" )
		ClientCommand( player, "r_drawvgui 0" )  // announcements and subtitles
		wait 1
		foreach ( i, v in ARES_Views )
		{
			ClientCommand( player, "freecam_setpos " + v[0] + " " + v[1] + " " + v[2] )
			ClientCommand( player, "freecam_setang " + v[3] + " " + v[4] + " 0" )
			wait 2.0
			if ( %ENGINE_SCREENSHOTS% )
				ClientCommand( player, "%ENGINE_SCREENSHOT_COMMAND%" )
			ARES_Log( "VIEW " + i + " freecam=true pose=" + v[0] + "," + v[1] + "," + v[2] + "," + v[3] + "," + v[4] )
			wait 2.0
		}
		ClientCommand( player, "freecam_disable" )
		ClientCommand( player, "cl_drawhud 1" )
		ClientCommand( player, "r_drawvgui 1" )
	}
	foreach ( i, v in ( ARES_Freecam ? [] : ARES_Views ) )
	{
		local announceAt = Time() + 2.0
		local endAt = announceAt + 2.0
		local announced = false
		while ( Time() < endAt )
		{
			// Hold each frame: gravity must not move an above-water camera below it.
			player.SetOrigin( Vector( v[0], v[1], v[2] ) )
			player.SetAngles( Vector( v[3], v[4], 0 ) )
			player.SetVelocity( Vector( 0, 0, 0 ) )
			if ( !announced && Time() >= announceAt )
			{
				if ( %ENGINE_SCREENSHOTS% )
					ClientCommand( player, "%ENGINE_SCREENSHOT_COMMAND%" )
				ARES_Log( "VIEW " + i + " origin=" + player.GetOrigin() + " eye=" + player.EyePosition() + " alive=" + IsAlive( player ) )
				announced = true
			}
			wait 0
		}
	}
	ARES_Log( "DONE" )
	wait 2
	ServerCommand( "quit" )
}

function ARES_OnSpawn( player )
{
	player.SetInvulnerable()
	thread ARES_Run( player )
}

AddCallback_OnPlayerRespawned( ARES_OnSpawn )
'''


SCREENSHOT_COMMANDS = ('screenshot', 'jpeg')


def tfo_screenshot_dir():
    """Where TFO's bare screenshot/jpeg commands write: Documents/TitanfallOnline/Screenshots."""
    buffer = ctypes.create_unicode_buffer(260)
    if ctypes.windll.shell32.SHGetFolderPathW(None, 5, None, 0, buffer) != 0:  # CSIDL_PERSONAL
        return None
    return Path(buffer.value) / 'TitanfallOnline' / 'Screenshots'


def collect_internal_capture(game, name, path, launch_time):
    """Collect only a fresh, uniquely named engine screenshot; never desktop pixels."""
    roots = [root/'screenshots' for root in (game, game/'Bin', game/'Data', game/'r1', game/'r1delta')]
    return collect_engine_screenshot(roots, name, path, launch_time)


def game_window(pid, path=None):
    """The process's engine window as (hwnd, width, height), or None.

    The visible windows are listed in PATH.windows.txt when PATH is given."""
    user32 = ctypes.windll.user32
    found = []
    def visit(hwnd, _):
        owner = ctypes.wintypes.DWORD()
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(owner))
        if owner.value == pid and user32.IsWindowVisible(hwnd):
            found.append(hwnd)
        return True
    user32.EnumWindows(ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.wintypes.HWND, ctypes.wintypes.LPARAM)(visit), 0)
    best = None
    seen = []
    for hwnd in found:
        rect = ctypes.wintypes.RECT()
        user32.GetClientRect(hwnd, ctypes.byref(rect))
        name = ctypes.create_unicode_buffer(256)
        user32.GetClassNameW(hwnd, name, 256)
        seen.append(f'{name.value} {rect.right}x{rect.bottom}')
        # The engine's window, not the launcher's web UI windows.
        engine = name.value.startswith(('Respawn', 'Valve'))
        if rect.right >= 640 and (best is None or engine > best[3]):
            best = (hwnd, rect.right, rect.bottom, engine)
    if path is not None:
        Path(path).with_suffix('.windows.txt').write_text('\n'.join(seen))
    return best[:3] if best else None


def image_is_blank(image, spread=2.0):
    """True for a frame of one colour (PrintWindow's failure mode is plain white or black)."""
    from PIL import ImageStat
    return max(ImageStat.Stat(image.convert('L')).stddev) < spread


def print_window(hwnd, width, height, path):
    """Saves the window's client area with PrintWindow(PW_RENDERFULLCONTENT | PW_CLIENTONLY).

    This reads the DirectX surface even while other windows cover the game and
    does not take focus. Without PW_RENDERFULLCONTENT the frame is blank, so a
    blank result is refused (False) and nothing is saved."""
    from PIL import Image
    user32 = ctypes.windll.user32
    gdi32 = ctypes.windll.gdi32

    class Header(ctypes.Structure):
        _fields_ = [('biSize', ctypes.wintypes.DWORD), ('biWidth', ctypes.c_long), ('biHeight', ctypes.c_long),
                    ('biPlanes', ctypes.wintypes.WORD), ('biBitCount', ctypes.wintypes.WORD),
                    ('biCompression', ctypes.wintypes.DWORD), ('biSizeImage', ctypes.wintypes.DWORD),
                    ('biXPelsPerMeter', ctypes.c_long), ('biYPelsPerMeter', ctypes.c_long),
                    ('biClrUsed', ctypes.wintypes.DWORD), ('biClrImportant', ctypes.wintypes.DWORD)]
    screen = user32.GetDC(hwnd)
    memory = gdi32.CreateCompatibleDC(screen)
    bitmap = gdi32.CreateCompatibleBitmap(screen, width, height)
    try:
        gdi32.SelectObject(memory, bitmap)
        if not user32.PrintWindow(hwnd, memory, 3):
            return False
        header = Header(ctypes.sizeof(Header), width, -height, 1, 32, 0, 0, 0, 0, 0, 0)
        pixels = ctypes.create_string_buffer(width * height * 4)
        if gdi32.GetDIBits(memory, bitmap, 0, height, pixels, ctypes.byref(header), 0) != height:
            return False
    finally:
        gdi32.DeleteObject(bitmap)
        gdi32.DeleteDC(memory)
        user32.ReleaseDC(hwnd, screen)
    image = Image.frombuffer('RGB', (width, height), pixels, 'raw', 'BGRX', 0, 1)
    if image_is_blank(image):
        return False
    image.save(path)
    return True


def window_on_top(hwnd, width, height):
    """True when the window owns the screen pixels at the centre and corners of its client area."""
    user32 = ctypes.windll.user32
    user32.WindowFromPoint.argtypes = [ctypes.wintypes.POINT]
    user32.WindowFromPoint.restype = ctypes.wintypes.HWND
    user32.GetAncestor.restype = ctypes.wintypes.HWND
    for x, y in ((width // 2, height // 2), (8, 8), (width - 9, 8), (8, height - 9), (width - 9, height - 9)):
        point = ctypes.wintypes.POINT(x, y)
        user32.ClientToScreen(hwnd, ctypes.byref(point))
        owner = user32.WindowFromPoint(point)
        if not owner or user32.GetAncestor(owner, 2) != hwnd:  # GA_ROOT
            return False
    return True


def capture_window(pid, path, print_first=False):
    """Saves the client area of the process's engine window.

    Returns the method used ('printwindow' or 'window-fallback'), or None. With
    PRINT_FIRST, PrintWindow is tried before the screen is read. A screen grab
    is refused when another window still covers the game after it was raised,
    so a desktop or another program is never saved as a game frame."""
    best = game_window(pid, path)
    if best is None:
        return None
    hwnd, width, height = best
    if print_first and print_window(hwnd, width, height, path):
        return 'printwindow'
    # Windows only lets a background process raise a window after a key event;
    # the window is topmost while it is captured.
    from PIL import ImageGrab
    user32 = ctypes.windll.user32
    user32.keybd_event(0x12, 0, 0, 0)
    user32.keybd_event(0x12, 0, 2, 0)
    user32.ShowWindow(hwnd, 9)
    user32.SetWindowPos(hwnd, -1, 0, 0, 0, 0, 0x0003)  # HWND_TOPMOST, no move or size
    user32.SetForegroundWindow(hwnd)
    time.sleep(0.6)
    try:
        if not window_on_top(hwnd, width, height):
            return None
        corner = ctypes.wintypes.POINT(0, 0)
        user32.ClientToScreen(hwnd, ctypes.byref(corner))
        ImageGrab.grab((corner.x, corner.y, corner.x + width, corner.y + height), all_screens=True).save(path)
    finally:
        user32.SetWindowPos(hwnd, -2, 0, 0, 0, 0, 0x0003)  # HWND_NOTOPMOST
    return 'window-fallback'


TRACE_MASKS = {name: 'TRACE_MASK_' + name.upper()
               for name in ('playersolid', 'solid', 'shot', 'water')}


def validate_masks(values, count, label):
    """Mask names, or raw contents masks as integers (0x4404031: the AI builder's safety rays)."""
    if (not isinstance(values, list) or (values and len(values) != count) or
            any(not (isinstance(value, str) and value in TRACE_MASKS or
                     type(value) is int and 0 < value < 1 << 32) for value in values)):
        raise ValueError(f'{label} must be empty or match probe rows with known trace mask names or integers')
    return values


def mask_token(value):
    return str(value) if type(value) is int else TRACE_MASKS[value]


MATERIAL_EXTENSIONS = {'.vmt', '.vtf'}
MODEL_EXTENSIONS = {'.mdl', '.vvd', '.vvc', '.vtx', '.phy', '.ani'}


def material_tree(source):
    """(file, relative path) for every .vmt and .vtf under SOURCE/materials and,
    when SOURCE/models or SOURCE/shaders exists, every model file or .vcs under it.
    SOURCE/resource/overviews/*.txt (the minimap) comes along as well.

    Retail materials and models load from Data/*.pkg; a package's own ones must
    be installed with the map (build_tf1_package.py ships them). Linked paths and
    other file types are refused so the temporary mod can only gain materials
    and models."""
    source = Path(source)
    root = source / 'materials'
    if not root.is_dir() or root.is_symlink():
        raise ValueError(f'--material-files needs an unlinked materials/ folder: {source}')
    trees = [(root, MATERIAL_EXTENSIONS)]
    if (source / 'models').exists():
        if (source / 'models').is_symlink() or not (source / 'models').is_dir():
            raise ValueError(f'linked material path: {source / "models"}')
        trees.append((source / 'models', MODEL_EXTENSIONS))
    if (source / 'shaders').exists():
        if (source / 'shaders').is_symlink() or not (source / 'shaders').is_dir():
            raise ValueError(f'linked material path: {source / "shaders"}')
        trees.append((source / 'shaders', {'.vcs'}))
    overviews = source / 'resource' / 'overviews'  # the minimap's position and scale
    if overviews.exists():
        if overviews.is_symlink() or (source / 'resource').is_symlink() or not overviews.is_dir():
            raise ValueError(f'linked material path: {overviews}')
        trees.append((overviews, {'.txt'}))
    found = []
    for tree, allowed in trees:
        for folder, directories, files in os.walk(tree, followlinks=False):
            parent = Path(folder)
            for name in directories + files:
                if (parent / name).is_symlink():
                    raise ValueError(f'linked material path: {parent / name}')
            for name in sorted(files):
                if Path(name).suffix.lower() not in allowed:
                    raise ValueError(f'unsupported material file: {parent / name}')
                found.append((parent / name, (parent / name).relative_to(source)))
    if not found:
        raise ValueError(f'no materials in {root}')
    return sorted(found)


def write_mod(game, maps, checks, capture_token=None, sound_files=None, repair_hardpoint_sound=False,
              materials=()):
    validate_mode(checks.get('mode_check'))
    validate_compat(checks)
    validate_capture(checks.get('cp_capture'), (checks.get('mode_check') or {}).get('mode'))
    validate_navigation(checks.get('navigation_probe'))
    validate_combat(checks.get('combat_probe'))
    validate_flight(checks.get('flight_profile'))
    validate_drops(checks.get('drop_probe'))
    validate_titans(checks.get('titans', []))
    validate_spawn(checks.get('spawn_probe'))
    validate_triggers(checks.get('triggers', []))
    if type(checks.get('engine_screenshots', True)) is not bool:
        raise ValueError('engine_screenshots must be a boolean')
    if checks.get('engine_screenshot_command', 'screenshot') not in SCREENSHOT_COMMANDS:
        # 'screenshot <name>' crashes TFO (and R1Delta); only the bare commands are safe.
        raise ValueError('engine_screenshot_command must be "screenshot" or "jpeg"')
    capture_token = capture_token or 'ares_' + uuid.uuid4().hex
    if not re.fullmatch(r'ares_[a-f0-9]{32}', capture_token):
        raise ValueError('invalid capture token')
    hulls = checks.get('hulls', [])
    if not isinstance(hulls, list) or any(
            not isinstance(row, list) or len(row) != 12 or
            any(type(v) not in (int, float) or not math.isfinite(v) for v in row) or
            any(row[6+i] > row[9+i] for i in range(3)) for row in hulls):
        raise ValueError('hulls must contain finite start/end/mins/maxs rows with ordered extents')
    traces = checks.get('traces', [])
    if not isinstance(traces, list):
        raise ValueError('traces must be a list')
    trace_masks = validate_masks(checks.get('trace_masks', []), len(traces), 'trace_masks')
    hull_masks = validate_masks(checks.get('hull_masks', []), len(hulls), 'hull_masks')
    snapshot = checks.get('entity_snapshot')
    if snapshot is not None and (type(snapshot) is not int or not 0 <= snapshot < 2 ** 32):
        raise ValueError('entity_snapshot must be a trace mask (an int) or absent')
    models = checks.get('drop_models', [])
    if (not isinstance(models, list) or (models and len(models) != len(checks.get('drops', []))) or
            any(not isinstance(name, str) or not re.fullmatch(r'models/[A-Za-z0-9_/-]+\.mdl', name) or
                '..' in name.split('/') for name in models)):
        raise ValueError('drop_models must match drops and contain model paths')
    for key in ('drop_velocities', 'drop_angles'):
        rows = checks.get(key, [])
        if (not isinstance(rows, list) or (rows and len(rows) != len(checks.get('drops', []))) or
                any(not isinstance(row, list) or len(row) != 3 or
                    any(type(v) not in (int, float) or not math.isfinite(v) for v in row) for row in rows)):
            raise ValueError(f'{key} must give three finite numbers for each drop')
    drop_wait = checks.get('drop_wait', 4)
    if type(drop_wait) not in (int, float) or not math.isfinite(drop_wait) or drop_wait <= 0:
        raise ValueError('drop_wait must be a positive finite duration')
    # Console commands for the views, e.g. ["thirdperson"] to see the character's lighting.
    view_commands = checks.get('view_commands', [])
    if not isinstance(view_commands, list) or any(
            not isinstance(c, str) or not re.fullmatch(r'[A-Za-z0-9_ .+-]{1,64}', c) for c in view_commands):
        raise ValueError('view_commands must be short console commands')
    if type(checks.get('freecam', False)) is not bool:
        raise ValueError('freecam must be true or false')
    audio = load_sound_sources(sound_files, repair_hardpoint_sound, (checks.get('mode_check') or {}).get('mode'))
    mods = game/'Mods'
    if audio:
        manifest = (mods/'TFORevive.Core/mod/scripts/game_sounds_manifest.txt').read_text(encoding='utf-8-sig')
        manifest = re.sub(r'//[^\n]*|/\*.*?\*/', '', manifest, flags=re.S)
        mounted = {value.casefold() for value in re.findall(r'"precache_file"\s*"([^"]+)"', manifest)}
        if any(('scripts/audio/' + name).casefold() not in mounted for name, _, _ in audio):
            raise ValueError('sound source is not listed in the installed Core manifest')
    dialogue = None
    compatibility = None
    if validate_compat(checks):
        source = mods/'TFORevive.Core/mod/scripts/vscripts/game_state_dialog.nut'
        if source.is_symlink() or not source.is_file() or source.stat().st_size > 2*1024*1024:
            raise ValueError('unsupported Hardpoint dialogue source')
        dialogue, compatibility = patch_dialogue(source.read_bytes())
    for bsp in maps.glob('*.bsp'):
        require_entity_sidecars(bsp)
        navigation_graph(bsp)
    mod = mods/MOD
    if mod.exists():
        raise SystemExit(f'{mod} exists; remove it first')
    scripts = mod/'mod/scripts/vscripts'
    scripts.mkdir(parents=True)
    if audio:
        folder = mod/'mod/scripts/audio'
        folder.mkdir(parents=True)
        for name, payload, _ in audio:
            (folder/name).write_bytes(payload)
        compatibility = compatibility or {'kind': 'supplied_sound_definitions', 'scope': 'Owned temporary sound definitions; playback unverified'}
        compatibility['sound_definitions'] = [dict(filename=name, **info) for name, _, info in audio]
    if compatibility is not None:
        (mod/'compatibility.json').write_bytes(json.dumps(compatibility, indent=2).encode('utf-8'))
    if dialogue is not None:
        (scripts/'game_state_dialog.nut').write_bytes(dialogue)
    shutil.copytree(maps, mod/'mod/maps', ignore=shutil.ignore_patterns('*.map', '*.log', '*.json', '*.prt', '*.srf'))
    # A packaged map's own level scripts: without its client script a map with megaturrets
    # stops on "the index 'TurretPanelChanged' does not exist".
    for bsp in maps.glob('*.bsp'):
        for relative in (Path('mp')/f'{bsp.stem}.nut', Path('client/levels')/f'cl_{bsp.stem}.nut'):
            if (level_script := maps.parent/'scripts/vscripts'/relative).is_file():
                (scripts/relative).parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(level_script, scripts/relative)
    for path, relative in materials:
        target = mod/'mod'/relative
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(path, target)
    base = (mods/'TFORevive.Core/mod/scripts/vscripts/_mapspawn.nut').read_bytes()
    (scripts/'_mapspawn.nut').write_bytes(base + b'\nIncludeScript( "ares_tf1_harness", getroottable() )\n')
    sq = lambda rows: '[' + ', '.join('[' + ', '.join(f'{float(v):.3f}' for v in row) + ']' for row in rows) + ']'
    (scripts/'ares_tf1_harness.nut').write_text(SCRIPT.replace('%NAVIGATION_SCRIPT%', navigation_script(checks.get('navigation_probe'), runtime='tfo') + combat_script(checks.get('combat_probe'))).replace('%FLIGHT_SCRIPT%', flight_script(checks.get('flight_profile'))).replace('%DROP_SCRIPT%', drop_script(checks.get('drop_probe'))).replace('%NAVIGATION_RUN%', 'ARES_RunNavigation(player); foreach(e in ARES_NavigationEvents) ARES_Log(e)' if checks.get('navigation_probe') else 'ARES_RunCombat(player)' if checks.get('combat_probe') else '').replace('%CAPTURE_SCRIPT%', capture_script(checks.get('cp_capture'))).replace('%MODE_SCRIPT%', mode_script(checks.get('mode_check'))).replace('%TITAN_SCRIPT%', titan_script(checks.get('titans', []), 'tfo')).replace('%SPAWN_SCRIPT%', spawn_script(checks.get('spawn_probe'))).replace('%TRIGGER_SCRIPT%', trigger_script(checks.get('triggers', []))).replace('%TRACES%', sq(checks.get('traces', [])))
                                                .replace('%CAPTURE_TOKEN%', capture_token)
                                                .replace('%ENGINE_SCREENSHOTS%', 'true' if checks.get('engine_screenshots', True) else 'false')
                                                .replace('%ENGINE_SCREENSHOT_COMMAND%', checks.get('engine_screenshot_command', 'screenshot'))
                                                .replace('%HULLS%', sq(hulls))
                                                .replace('%TRACE_MASKS%', '[' + ','.join(mask_token(m) for m in trace_masks) + ']')
                                                .replace('%HULL_MASKS%', '[' + ','.join(mask_token(m) for m in hull_masks) + ']')
                                                .replace('%VIEWS%', sq(checks.get('views', [])))
                                                .replace('%VIEW_COMMANDS%', json.dumps(view_commands))
                                                .replace('%FREECAM%', 'true' if checks.get('freecam', False) else 'false')
                                                .replace('%DROPS%', sq(checks.get('drops', [])))
                                                .replace('%DROP_SEQUENTIAL%', 'true' if checks.get('drop_sequential', False) else 'false')
                                                .replace('%DROP_MODELS%', json.dumps(models))
                                                .replace('%DROP_VELOCITIES%', sq(checks.get('drop_velocities', [])))
                                                .replace('%DROP_ANGLES%', sq(checks.get('drop_angles', [])))
                                                .replace('%DROP_WAIT%', str(float(drop_wait)))
                                                .replace('%ENTITY_SNAPSHOT%', 'null' if snapshot is None else mask_token(snapshot))
                                                .replace('%DROP_SAMPLES%', 'true' if checks.get('drop_samples', False) is True else 'false'))
    (mod/'mod.json').write_text(json.dumps({'Name': MOD, 'Description': 'ARES TF1 map harness', 'Authors': ['ARES'],
                                            'Version': '0.1.0', 'LoadPriority': 50, 'RequiredOnClient': True}, indent=1))
    return mod


def console_token(value):
    if not re.fullmatch(r'[A-Za-z0-9_.\-]{1,64}', value):
        raise argparse.ArgumentTypeError('console names and values must be simple tokens')
    return value


def insert_console(command, pairs):
    """Put +NAME VALUE for each pair just before +map, so it applies to the map load."""
    command = list(command)
    for name, value in pairs:
        position = command.index('+map')
        command[position:position] = ['+' + name, value]
    return command


def sentry_warning(game):
    """Warn when Bin/sentry.dll is stock: the patch stays applied between runs, but a
    TFORevive update can put the original back, and then TFO often crashes before the map."""
    import tfo_sentry_patch
    state = tfo_sentry_patch.state(Path(game) / 'Bin' / 'sentry.dll')
    if state != 'patched':
        print(f'warning: sentry.dll is {state}, not patched; TFO may crash before the map loads. '
              f'Apply it with: python harnesses/adapters/tfo_sentry_patch.py --game "{game}" apply',
              file=sys.stderr)
    return state


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument('--game', type=Path, required=True)
    p.add_argument('--maps', type=Path, required=True, help='Folder with the compiled .bsp and .ent files')
    p.add_argument('--map', required=True)
    p.add_argument('--checks', type=Path)
    p.add_argument('--sound-file', type=Path, action='append', default=[], help='Explicit sound definition file already listed by Core; repeat as needed')
    p.add_argument('--repair-hardpoint-sound', action='store_true', help='Repair the known commented brace in supplied mp_hardpoints.txt (cp mode only)')
    p.add_argument('--material-files', type=Path,
                   help='Folder containing materials/ (.vmt, .vtf) and optionally models/ to install with the map, '
                        'e.g. the tfo/<Name>/mod folder of build_tf1_package.py')
    p.add_argument('--output', type=Path, required=True)
    p.add_argument('--timeout', type=int, default=300)
    p.add_argument('--attempts', type=int, default=3)
    p.add_argument('--enable', action='append', default=[], help='Also enable this installed mod, e.g. Titanfall1.Content.Client')
    p.add_argument('--console', nargs=2, action='append', default=[], metavar=('NAME', 'VALUE'),
                   type=console_token,
                   help='Set a console variable before +map, e.g. --console ai_ainRebuildOnMapStart 1 '
                        '(TFORevive then builds the AI graph and writes Local/ain_generated/<map>.ain)')
    args = p.parse_args()
    if args.attempts < 1 or args.timeout < 1:
        p.error('--attempts and --timeout must be positive')
    if not re.fullmatch(r'[A-Za-z0-9_]+', args.map):
        raise SystemExit('invalid map name')
    sentry_warning(args.game)
    try:
        return run(args)
    except Exception as error:  # report.json in the usual place, whatever failed
        write_failure_report(args.output, args.map, error)
        return 1


def run(args):
    checks = json.loads(args.checks.read_text(encoding='utf-8-sig')) if args.checks else {}
    validate_mode(checks.get('mode_check'))
    validate_compat(checks)
    validate_capture(checks.get('cp_capture'), (checks.get('mode_check') or {}).get('mode'))
    validate_navigation(checks.get('navigation_probe'))
    validate_combat(checks.get('combat_probe'))
    validate_flight(checks.get('flight_profile'))
    validate_drops(checks.get('drop_probe'))
    validate_titans(checks.get('titans', []))
    validate_spawn(checks.get('spawn_probe'))
    validate_triggers(checks.get('triggers', []))
    height_expectations(checks.get('expect', {}))  # reject malformed expectations before installing the mod
    enabled_path = args.game/'Mods/enabledmods.json'
    log = args.game/'Logs/tforevive.log'
    capture_token = 'ares_' + uuid.uuid4().hex
    capture_methods = {}
    sound_options = {}
    if args.sound_file:
        sound_options['sound_files'] = args.sound_file
    if args.repair_hardpoint_sound:
        sound_options['repair_hardpoint_sound'] = True
    source = map_source(args.maps, args.map)
    if args.material_files:
        sound_options['materials'] = material_tree(args.material_files)
    shaders = [item for item in sound_options.get('materials', []) if item[1].parts[0] == 'shaders']
    if shaders:
        sound_options['materials'] = [item for item in sound_options['materials'] if item not in shaders]
    enabled_backup = saved_enabled_mods(args.game)
    mod = write_mod(args.game, source, checks, capture_token, **sound_options)
    compatibility_path = mod/'compatibility.json'
    compatibility = json.loads(compatibility_path.read_text(encoding='utf-8')) if compatibility_path.is_file() else None
    try:
        install_shaders(args.game, shaders)
        enabled = json.loads(enabled_backup)
        enabled[MOD] = True
        for name in args.enable:
            enabled[name] = True
        enabled_path.write_text(json.dumps(enabled, indent=4))
        # TFO.exe requires --authToken even with -noauth; the value is not a credential.
        command = [str(args.game/'Bin/TFO.exe'), '--authToken', 'ares-local-noauth', '-noauth', '-novid', '-windowed',
                   '-w', '1280', '-h', '720', '+sv_lan', '1', '+sv_cheats', '1', '+developer', '1', '+map', args.map]
        if checks.get('mode_check') is not None:
            position = command.index('+map')
            command[position:position] = ['+mp_gamemode', checks['mode_check']['mode']]
        command = insert_console(command, args.console)
        # TFO recreates its log on every launch. Its graphics driver sometimes
        # overflows the stack while starting up; such launches are retried.
        engine_dir = tfo_screenshot_dir() if checks.get('engine_screenshots', True) else None
        for attempt in range(args.attempts):
            launch_time = time.time_ns()
            # Only files that appear during this launch are taken (and then removed);
            # the player's own screenshots in the same folder are never touched.
            known = {entry.name for entry in engine_dir.iterdir()} if engine_dir and engine_dir.is_dir() else set()
            view_order = []
            engine_taken = 0
            process = subprocess.Popen(command, cwd=args.game/'Bin')
            handlers = CrashHandlers(process.pid, args.game)
            deadline = time.time() + args.timeout
            text = ''
            captured = set()
            seen_views = set()
            pending_views = {}
            try:
                while time.time() < deadline and process.poll() is None:
                    # Capture every time: TFO can launch a replacement handler.
                    handlers.capture()
                    time.sleep(0.25)
                    if log.exists() and log.stat().st_mtime_ns >= launch_time:
                        text = log.read_text('utf-8', 'replace')
                    for view in re.findall(r'\[ARES\] VIEW (\d+)', text):
                        if view not in seen_views:
                            seen_views.add(view)
                            view_order.append(view)
                            pending_views[view] = time.monotonic()
                    args.output.mkdir(parents=True, exist_ok=True)
                    if engine_dir is not None:
                        # The k-th new numbered file belongs to the k-th announced view.
                        # A late engine frame replaces a window capture of the same view.
                        for source in fresh_numbered(engine_dir, known, launch_time):
                            if engine_taken >= len(view_order):
                                break
                            view = view_order[engine_taken]
                            if not convert_frame(source, args.output/f'view{view}.png'):
                                break
                            known.add(source.name)
                            source.unlink()
                            engine_taken += 1
                            captured.add(view)
                            capture_methods[view] = 'engine'
                            pending_views.pop(view, None)
                    for view, announced in list(pending_views.items()):
                        path = args.output/f'view{view}.png'
                        if time.monotonic() - announced >= (1.5 if engine_dir is not None else 1):
                            method = capture_window(process.pid, path, print_first=True)
                            if method:
                                captured.add(view)
                                capture_methods[view] = method
                                del pending_views[view]
                    if run_stopped(text):
                        time.sleep(4)
                        break
                handlers.capture()
                if log.exists() and log.stat().st_mtime_ns >= launch_time:
                    text = log.read_text('utf-8', 'replace')
            finally:
                exit_code = process.poll()
                crashed = game_crashed(text, exit_code)
                try:
                    if exit_code is None:
                        process.terminate()
                        process.wait(timeout=30)
                finally:
                    handlers.capture()
                    handlers.close(crashed)
            if not retry_launch(text, args.map, exit_code):
                break
            print(f'attempt {attempt + 1}: exited before loading the map, retrying', flush=True)
    finally:
        shutil.rmtree(mod, ignore_errors=True)
        remove_shaders(args.game)
        enabled_path.write_bytes(enabled_backup)
        enabled_path.with_name('enabledmods.json.ares-backup').unlink(missing_ok=True)
    args.output.mkdir(parents=True, exist_ok=True)
    (args.output/'tforevive.log').write_text(text, encoding='utf-8')
    new_shots, shot_errors = screenshot_results(args.output, len(checks.get('views', [])), captured)
    events = [line.split('[ARES] ', 1)[1] for line in text.splitlines() if '[ARES] ' in line]
    errors = [line for line in text.splitlines() if 'SCRIPT ERROR' in line or 'CRASH HAS BEEN CAPTURED' in line]
    errors.extend(capture_errors(events, checks.get('cp_capture')))
    errors.extend(mode_errors(events, checks.get('mode_check')))
    errors.extend(navigation_errors(events, checks.get('navigation_probe')))
    errors.extend(combat_errors(events, checks.get('combat_probe')))
    errors.extend(flight_errors(events, checks.get('flight_profile')))
    errors.extend(drop_errors(events, checks.get('drop_probe')))
    errors.extend(titan_errors(events, checks.get('titans', [])))
    errors.extend(spawn_errors(events, checks.get('spawn_probe')))
    errors.extend(trigger_errors(events, checks.get('triggers', [])))
    errors.extend(expectation_errors(events, checks.get('expect', {})))
    errors.extend(shot_errors)
    errors.extend(view_errors(events, checks.get('views', [])))
    frames = review_frames(new_shots)
    errors.extend(frames['errors'])
    if exit_code not in (None, 0):
        errors.append(f'TFO exited abnormally with code {exit_code}')
    report = {'map': args.map, 'compatibility': compatibility, 'events': events, 'errors': errors, 'screenshots': [s.name for s in new_shots],
              'capture_methods': capture_methods, 'frames': frames['frames'], 'frame_warnings': frames['warnings'],
              'loaded': target_map_loaded(text, args.map), 'finished': '[ARES] DONE' in text,
              'drop_sequential': bool(checks.get('drop_sequential', False))}
    (args.output/'report.json').write_text(json.dumps(report, indent=2))
    print(json.dumps(report, indent=2))
    return 0 if report['loaded'] and report['finished'] and not report['errors'] else 1


if __name__ == '__main__':
    sys.exit(main())
