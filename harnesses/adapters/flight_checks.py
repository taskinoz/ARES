"""Flight-analysis profile for TF1/TFO: what the game's own scripts measure from models.

`"flight_profile": true` (or `{"nodes": N}`) in checks.json makes the harness log, as
`FLIGHT ...` events, the data `_flightpath_shared.nut` derives from animations
(dropship flight paths, deploy frames, rope attachments, the grunt zipline offset,
the titan's hotdrop impact offset), the trace masks and hulls the analyses use, and
samples of the native node queries the dropship analysis calls. Graph generators
use the profile to compute the AIN flight bits offline; nothing here is shipped.
"""

FIELDS = {'nodes'}


def validate_flight(profile):
    if profile is None or profile is False:
        return None
    if profile is True:
        return {'nodes': 64}
    if not isinstance(profile, dict) or set(profile) - FIELDS:
        raise ValueError('flight_profile must be true or {"nodes": N}')
    nodes = profile.get('nodes', 64)
    if type(nodes) is not int or not 0 <= nodes <= 4096:
        raise ValueError('flight_profile nodes must be an integer from 0 to 4096')
    return {'nodes': nodes}


def flight_errors(events, profile):
    if validate_flight(profile) is None:
        return []
    if not any(e.startswith('FLIGHT DONE') for e in events):
        return ['flight profile did not finish']
    return []


def flight_script(profile):
    profile = validate_flight(profile)
    if profile is None:
        return 'function ARES_RunFlightProfile() {}\n::ARES_FlightEvents <- []\n'
    return r'''
::ARES_FlightEvents <- []
function ARES_V( v ) { return v.x + " " + v.y + " " + v.z }
function ARES_FlightLog( text ) { ARES_FlightEvents.append( "FLIGHT " + text ) }
function ARES_RunFlightProfile()
{
	try
	{
		foreach ( name, value in { NPCWORLDSTATIC = TRACE_MASK_NPCWORLDSTATIC, TITANSOLID = TRACE_MASK_TITANSOLID,
			PLAYERSOLID = TRACE_MASK_PLAYERSOLID, SOLID = TRACE_MASK_SOLID, NPCSOLID = TRACE_MASK_NPCSOLID,
			SHOT_HULL = TRACE_MASK_SHOT_HULL, TITANCLIP = CONTENTS_TITANCLIP, MOVEABLE = CONTENTS_MOVEABLE,
			ANALYSIS_STEPS = ANALYSIS_STEPS, SAFE_TITANFALL_DISTANCE = SAFE_TITANFALL_DISTANCE,
			SAFE_TITANFALL_DISTANCE_CTF = SAFE_TITANFALL_DISTANCE_CTF, AIN_REV = AIN_REV } )
			ARES_FlightLog( "CONST " + name + " " + value )
		ARES_FlightLog( "SOLDIER " + ARES_V( level.traceMins[ "npc_soldier" ] ) + " " + ARES_V( level.traceMaxs[ "npc_soldier" ] ) )
		foreach ( model, offset in level.superCallinOffset )
			ARES_FlightLog( "CALLIN " + model + " " + offset )
		foreach ( model, table in level.ainAnalysisIndices )
			foreach ( anim, index in table )
				ARES_FlightLog( "INDEX " + model + " " + anim + " " + index )
		foreach ( model, table in level.flightAnalysis )
		{
			foreach ( anim, a in table )
			{
				local hull = ( "hull" in a ) ? a.hull : -1
				local mins = a.mins ? ARES_V( a.mins ) : "none"
				local maxs = a.maxs ? ARES_V( a.maxs ) : "none"
				ARES_FlightLog( "ANALYSIS " + model + " " + anim + " mask=" + a.traceMask + " iterator=" + a.iterator + " hull=" + hull + " mins=" + mins + " maxs=" + maxs + " points=" + a.points.len() )
				foreach ( i, p in a.points )
					ARES_FlightLog( "POINT " + model + " " + anim + " " + i + " " + ARES_V( p.origin ) + " " + ARES_V( p.angles ) )
				if ( a.preview )
					ARES_FlightLog( "PREVIEW " + model + " " + anim + " " + ARES_V( a.preview.origin ) + " " + ARES_V( a.preview.angles ) )
				foreach ( side, list in a.deployAttach )
					foreach ( i, p in list )
						ARES_FlightLog( "ATTACH " + model + " " + anim + " " + side + " " + i + " " + p.name + " " + ARES_V( p.origin ) + " " + ARES_V( p.angles ) )
			}
		}
		local titan = CreateNPCTitanFromSettings( "titan_atlas_tier0", TEAM_IMC, Vector( 0, 0, 0 ), Vector( 0, 0, 0 ) )
		titan.SetModel( ATLAS_MODEL )
		local impact = GetHotDropImpactTime( titan, HOTDROP_TURBO_ANIM )
		foreach ( yaw in [ 0, 90 ] )
		{
			titan.SetAngles( Vector( 0, yaw, 0 ) )
			titan.SetOrigin( Vector( 0, 0, 0 ) )
			local result = titan.Anim_GetAttachmentAtTime( HOTDROP_TURBO_ANIM, "OFFSET", impact )
			ARES_FlightLog( "TITAN yaw=" + yaw + " impact=" + impact + " offset=" + ARES_V( result.position ) + " mins=" + ARES_V( titan.GetBoundingMins() ) + " maxs=" + ARES_V( titan.GetBoundingMaxs() ) + " mask=" + titan.GetPhysicsSolidMask() )
		}
		titan.Destroy()
		local count = GetNodeCount()
		local limit = count < %NODES% ? count : %NODES%
		ARES_FlightLog( "NODES " + count + " version=" + GetAINScriptVersion() )
		for ( local i = 0; i < limit; i++ )
		{
			local bits = ""
			for ( local b = 0; b < 64; b++ )
				bits += GetNodeScriptData_Boolean( i, b ) ? "1" : "0"
			local near = ""
			foreach ( n in GetNeighborNodes( i, 20, HULL_HUMAN ) )
				near += " " + n
			ARES_FlightLog( "NODE " + i + " spectre=" + IsSpectreNode( i ) + " pos=" + ARES_V( GetNodePos( i, HULL_HUMAN ) ) + " titan=" + ARES_V( GetNodePos( i, HULL_TITAN ) ) + " bits=" + bits + " neighbors=" + near )
			local pos = GetNodePos( i, HULL_HUMAN )
			foreach ( offset in [ Vector( 37, -53, 0 ), Vector( 0, 0, 300 ), Vector( 101, 97, 40 ), Vector( -150, 20, -4 ) ] )
				ARES_FlightLog( "NEAREST " + ARES_V( pos + offset ) + " " + GetNearestNodeToPos( pos + offset ) )
		}
		ARES_FlightLog( "DONE" )
	}
	catch ( e )
	{
		ARES_FlightLog( "ERROR " + e )
	}
}
'''.replace('%NODES%', str(profile['nodes']))
