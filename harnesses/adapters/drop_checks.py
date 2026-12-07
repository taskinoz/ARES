"""Drop probe for TF1/TFO: titanfall, drop pod and dropship spawns chosen by the game.

`"drop_probe": {"points": [[x, y, z, yaw], ...]}` asks the game's own
`GetSpawnPointForStyle` (`_flightpath_shared_utility.nut`) for a titan hotdrop,
drop pod and dropship spawn point near each point. It reads the flight-path bits
of the map's AI graph (`maps/graphs/<map>.ain`), so a graph without them yields
no spawn point. With `live` (default true) it then drops an atlas with the
replacement titan's hotdrop (`SuperHotDropGenericTitan`; an offline player has no
titan loadout for `ForceReplacementTitan`), a drop pod (`LaunchDropPodToGround`)
and a zipline dropship (`RunDropshipDropoff`, `eDropStyle.ZIPLINE_NPC`, as the
AI game modes call it) at the first point, and samples where they end up.

Keys:
- `points`: 1 to 8 `[x, y, z, yaw]` search origins.
- `live`: drop the actors as well as selecting spawn points (default true).
- `expect`: `"spawn"` (default) requires every selection to find a node whose bit
  for the chosen yaw is set, and the live actors to land on the ground alive;
  `"none"` requires every selection to fail (a graph without flight bits).
- `optional`: `[[point, kind], ...]` selections that may find nothing (the engine's
  own graph finds nothing there either); one that finds a node still needs its bit.
- `ground`: the largest gap allowed between an actor and the ground below it
  (default 8).

Events are logged as `DROPS ...` lines.
"""
import re

FIELDS = {'points', 'live', 'expect', 'ground', 'optional'}
KINDS = ('titan', 'pod', 'strafe', 'vertical', 'zipline')


def validate_drops(probe):
    if probe is None:
        return None
    if not isinstance(probe, dict) or set(probe) - FIELDS:
        raise ValueError('drop_probe must be an object with ' + ', '.join(sorted(FIELDS)))
    points = probe.get('points')
    if (not isinstance(points, list) or not 1 <= len(points) <= 8 or
            any(not isinstance(p, list) or len(p) != 4 or
                any(type(v) not in (int, float) or abs(v) > 32768 for v in p) for p in points)):
        raise ValueError('drop_probe points must be 1 to 8 [x, y, z, yaw] lists')
    live = probe.get('live', True)
    if type(live) is not bool:
        raise ValueError('drop_probe live must be true or false')
    expect = probe.get('expect', 'spawn')
    if expect not in ('spawn', 'none'):
        raise ValueError('drop_probe expect must be "spawn" or "none"')
    ground = probe.get('ground', 8)
    if type(ground) not in (int, float) or not 0 < ground <= 64:
        raise ValueError('drop_probe ground must be a number from 0 to 64')
    optional = probe.get('optional', [])
    if (not isinstance(optional, list) or
            any(not isinstance(o, list) or len(o) != 2 or type(o[0]) is not int or
                not 0 <= o[0] < len(points) or o[1] not in KINDS for o in optional)):
        raise ValueError('drop_probe optional must list [point index, kind] pairs')
    return {'points': points, 'live': live and expect == 'spawn', 'expect': expect, 'ground': ground,
            'optional': {(o[0], o[1]) for o in optional}}


def _fields(event):
    return dict(re.findall(r'(\w+)=(\S+)', event))


def drop_errors(events, probe):
    probe = validate_drops(probe)
    if probe is None:
        return []
    drops = [e[len('DROPS '):] for e in events if e.startswith('DROPS ')]
    errors = [e for e in drops if e.startswith('ERROR')]
    if 'DONE' not in drops:
        errors.append('drop probe did not finish')
    selects = {}
    for e in drops:
        parts = e.split()
        if len(parts) >= 3 and parts[0] == 'SELECT':
            selects[(int(parts[1]), parts[2])] = e
    for i in range(len(probe['points'])):
        for kind in KINDS:
            e = selects.get((i, kind))
            if e is None:
                errors.append(f'point {i} {kind}: no selection logged')
            elif probe['expect'] == 'none' and ' none' not in e:
                errors.append(f'point {i} {kind}: found a spawn point without flight bits: {e}')
            elif probe['expect'] == 'spawn' and (i, kind) in probe['optional'] and e.endswith(' none'):
                continue
            elif probe['expect'] == 'spawn' and _fields(e).get('bit') != 'true':
                errors.append(f'point {i} {kind}: no spawn point with its flight bit set: {e}')
    if probe['live']:
        for kind in ('titan', 'pod', 'dropship'):
            actors = [_fields(e) for e in drops if e.startswith(f'LANDED {kind} ')]
            if not actors:
                errors.append(f'{kind}: nothing landed')
                continue
            for a in actors:
                if a.get('alive') != 'true' and kind != 'pod':  # the pod is a prop, never alive
                    errors.append(f'{kind}: actor not alive: {a}')
                elif a.get('valid') == 'false':
                    errors.append(f'{kind}: actor not alive: {a}')
                elif float(a.get('ground', 'inf')) > probe['ground']:
                    errors.append(f'{kind}: actor {a.get("ground")} above the ground')
    return errors


def drop_script(probe):
    probe = validate_drops(probe)
    if probe is None:
        return 'function ARES_RunDrops( player ) {}\n'
    points = '[' + ','.join('[' + ','.join(f'{float(v)}' for v in p) + ']' for p in probe['points']) + ']'
    return r'''
function ARES_DropLog( text ) { printl( "[ARES] DROPS " + text ) }
function ARES_DropV( v ) { return v.x + "," + v.y + "," + v.z }
function ARES_DropGround( ent )
{
	local o = ent.GetOrigin()
	local r = TraceLine( o + Vector( 0, 0, 8 ), o - Vector( 0, 0, 512 ), ent, TRACE_MASK_NPCSOLID, TRACE_COLLISION_GROUP_NONE )
	return o.z - r.endPos.z
}
function ARES_DropActor( kind, ent, target )
{
	if ( !IsValid( ent ) )
	{
		ARES_DropLog( "LANDED " + kind + " alive=false valid=false" )
		return
	}
	local o = ent.GetOrigin()
	local d = target ? ( o - target ).Length() : -1
	ARES_DropLog( "LANDED " + kind + " alive=" + IsAlive( ent ) + " origin=" + ARES_DropV( o ) + " ground=" + ARES_DropGround( ent ) + " from_spawn=" + d )
}
function ARES_DropSelect( i, kind, model, anim, origin, yaw, style )
{
	local analysis = GetAnalysisForModel( model, anim )
	local di = GetAnalysisDataIndex( analysis )
	local drop = CreateCallinTable()
	drop.origin = origin
	drop.yaw = yaw
	drop.style = style
	drop.dist = 768
	local sp = GetSpawnPointForStyle( analysis, drop )
	if ( !sp )
	{
		ARES_DropLog( "SELECT " + i + " " + kind + " none" )
		return null
	}
	// GetSpawnPointForStyle reserves the node; free it so later queries see the same graph.
	if ( sp.node in level.spawnPointsInUse )
		delete level.spawnPointsInUse[ sp.node ]
	local y = sp.angles.y
	while ( y < 0 ) y += 360
	local yi = ( ( y / ANALYSIS_YAW_STEP ) + 0.5 ).tointeger() % ANALYSIS_STEPS
	ARES_DropLog( "SELECT " + i + " " + kind + " node=" + sp.node + " origin=" + ARES_DropV( sp.origin ) + " node_pos=" + ARES_DropV( GetNodePos( sp.node, analysis.hull ) ) + " yaw=" + y + " bit=" + GetNodeScriptData_Boolean( sp.node, di + yi ) + " any=" + NodeHasFlightPath( di, sp.node ) )
	return sp
}
function ARES_DropTitan( team, sp, state )
{
	try
	{
		// An offline player has no titan loadout, so drop an NPC atlas with the same
		// hotdrop animation the replacement titan uses.
		local template = CreateSpawnNPCTitanTemplate( team, "titan_atlas_tier0" )
		template.origin = sp.origin
		template.angles = sp.angles
		template.weapon = "mp_titanweapon_xo16"
		template.title = "ARES titanfall"
		state.titan = SpawnNPCTitan( template )
		waitthread SuperHotDropGenericTitan( state.titan, sp.origin, sp.angles )
	}
	catch ( e ) { ARES_DropLog( "ERROR titan " + e ) }
	state.done = true
}
function ARES_DropPod( team, sp, state )
{
	try { state.pod = LaunchDropPodToGround( team, sp.origin, sp.angles ) }
	catch ( e ) { ARES_DropLog( "ERROR pod " + e ) }
	state.done = true
}
function ARES_DropShip( drop, state )
{
	try
	{
		thread RunDropshipDropoff( drop )
		local result = WaitSignal( drop, "OnDropoff" )
		state.guys = result.guys
	}
	catch ( e ) { ARES_DropLog( "ERROR dropship " + e ) }
	state.done = true
}
function ARES_DropUntil( state, seconds )
{
	for ( local t = 0; t < seconds && !state.done; t += 0.5 )
		wait 0.5
	return state.done
}
function ARES_RunDrops( player )
{
	try
	{
		local ready = false
		for ( local i = 0; i < 90; i++ )
		{
			if ( GetGameState() == eGameState.Playing ) { ready = true; break }
			wait 1
		}
		if ( !ready ) throw "match did not reach Playing"
		SetEnableNPCs( true )
		local team = player.GetTeam()
		ARES_DropLog( "CONTEXT nodes=" + GetNodeCount() + " version=" + GetAINScriptVersion() + " rev=" + AIN_REV + " dropships_disabled=" + Flag( "DisableDropships" ) + " anims=" + level.dropshipDropoffAnims.len() )
		local points = %POINTS%
		local first = {}
		foreach ( i, p in points )
		{
			local origin = Vector( p[0], p[1], p[2] )
			local yaw = p[3]
			local titan = ARES_DropSelect( i, "titan", ATLAS_MODEL, HOTDROP_TURBO_ANIM, origin, yaw, eDropStyle.NEAREST_YAW )
			local pod = ARES_DropSelect( i, "pod", DROPPOD_MODEL, DROPPOD_DROP_ANIM, origin, yaw, eDropStyle.NEAREST_YAW )
			ARES_DropSelect( i, "strafe", DROPSHIP_MODEL, DROPSHIP_STRAFE, origin, yaw, eDropStyle.NEAREST_YAW )
			ARES_DropSelect( i, "vertical", DROPSHIP_MODEL, DROPSHIP_VERTICAL, origin, yaw, eDropStyle.NEAREST_YAW )
			ARES_DropSelect( i, "zipline", DROPSHIP_MODEL, DROPSHIP_STRAFE, origin, yaw, eDropStyle.ZIPLINE_NPC )
			if ( i == 0 )
				first = { titan = titan, pod = pod, origin = origin, yaw = yaw }
		}
		if ( %LIVE% )
		{
			if ( first.titan )
			{
				local state = { done = false, titan = null }
				thread ARES_DropTitan( team, first.titan, state )
				ARES_DropUntil( state, 20 )
				wait 2
				local t = state.titan
				ARES_DropActor( "titan", t, first.titan.origin )
				if ( IsValid( t ) ) t.Destroy()
			}
			if ( first.pod )
			{
				local state = { done = false, pod = null }
				thread ARES_DropPod( team, first.pod, state )
				ARES_DropUntil( state, 20 )
				wait 2
				ARES_DropActor( "pod", state.pod, first.pod.origin )
				if ( IsValid( state.pod ) ) state.pod.Destroy()
			}
			local drop = CreateDropshipDropoff()
			drop.origin = first.origin
			drop.yaw = first.yaw
			drop.dist = 768
			drop.count = 4
			drop.team = team
			drop.style = eDropStyle.ZIPLINE_NPC
			local state = { done = false, guys = null }
			thread ARES_DropShip( drop, state )
			ARES_DropUntil( state, 60 )
			if ( drop.success && IsValid( drop.dropship ) )
				ARES_DropLog( "DROPSHIP origin=" + ARES_DropV( drop.dropship.GetOrigin() ) )
			ARES_DropLog( "DROPSHIP success=" + drop.success + " done=" + state.done )
			wait 5
			if ( state.guys )
				foreach ( g in state.guys ) { ARES_DropActor( "dropship", g, null ); if ( IsValid( g ) ) g.Destroy() }
		}
	}
	catch ( e )
	{
		ARES_DropLog( "ERROR " + e )
	}
	ARES_DropLog( "DONE" )
}
'''.replace('%POINTS%', points).replace('%LIVE%', 'true' if probe['live'] else 'false')
