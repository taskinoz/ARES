"""Sampled native grunt/spectre/atlas routing; combat is in combat_checks.py.

`obstacle` ({"model", "from", "to", "seconds", "after"}) slides a solid prop from one place to
another on the first leg, starting after that many samples. `hold`: false asks only that
each leg reaches its goal, and ends the leg there: TFO's own AI wanders off after about ten
seconds, on retail graphs too.

Copyright (C) 2026 MRVN-Radiant contributors. GPL-2.0-or-later.
"""
import json
import math
import re

from titan_checks import SETTINGS


def validate_navigation(probe):
    if probe is None:
        return None
    if not isinstance(probe, dict) or set(probe) - {
            'start', 'goal', 'nodes', 'samples', 'wait', 'radius', 'floor_z', 'forbidden_box', 'round_trips', 'actor', 'obstacle', 'hold'}:
        raise ValueError('unsupported navigation_probe fields')
    def xyz(value):
        return (isinstance(value, list) and len(value) == 3 and
                all(type(v) in (int, float) and math.isfinite(v) and abs(v) <= 16384 for v in value))
    if not xyz(probe.get('start')) or not xyz(probe.get('goal')):
        raise ValueError('navigation start/goal must be finite XYZ within world bounds')
    if math.dist(probe['start'], probe['goal']) < 64:
        raise ValueError('navigation start and goal must be at least 64 units apart')
    for key, default, low, high in [('nodes', None, 2, 32767), ('samples', 12, 5, 30)]:
        if type(probe.get(key, default)) is not int or not low <= probe.get(key, default) <= high:
            raise ValueError(f'navigation {key} outside bounds')
    # floor_z is optional: without it a route may change floors (stairs, ramps, lifts).
    for key, default, low, high in [('wait', 1, .25, 2), ('radius', 24, 1, 32),
                                   ('floor_z', 0, -16384, 16384)]:
        value = probe.get(key, default)
        if type(value) not in (int, float) or not math.isfinite(value) or not low <= value <= high:
            raise ValueError(f'navigation {key} outside bounds')
    if probe.get('actor', 'grunt') not in ('grunt', 'spectre', 'atlas'):
        raise ValueError('navigation actor must be grunt, spectre or atlas')
    if type(probe.get('hold', True)) is not bool:
        raise ValueError('navigation hold must be true or false')
    if 'obstacle' in probe:
        o = probe['obstacle']
        if (not isinstance(o, dict) or set(o) != {'model', 'from', 'to', 'seconds', 'after'} or
                not isinstance(o['model'], str) or not re.fullmatch(r'models/[a-z0-9_/]+\.mdl', o['model']) or
                not xyz(o['from']) or not xyz(o['to']) or
                type(o['seconds']) not in (int, float) or not .1 <= o['seconds'] <= 30 or
                type(o['after']) is not int or not 0 <= o['after'] < probe.get('samples', 12)):
            raise ValueError('navigation obstacle needs model, from, to, seconds and after')
    trips = probe.get('round_trips', 0)
    if type(trips) is not int or not 0 <= trips <= 3:
        raise ValueError('navigation round_trips must be an integer from 0 to 3')
    if max(1, 2 * trips) * probe.get('samples', 12) * probe.get('wait', 1) > 180:
        raise ValueError('navigation total sampled route duration exceeds 180 seconds')
    if 'forbidden_box' in probe:
        box = probe['forbidden_box']
        if (not isinstance(box, list) or len(box) != 2 or not all(xyz(p) for p in box) or
                any(a >= b for a, b in zip(*box))):
            raise ValueError('navigation forbidden_box requires ordered finite min/max XYZ')
    return probe


def navigation_script(probe, runtime='r1'):
    if validate_navigation(probe) is None:
        return ''
    if runtime not in SETTINGS:
        raise ValueError('unsupported navigation runtime')
    actor = probe.get('actor', 'grunt')
    spawn = 'npc=SpawnGrunt(player.GetTeam(),"ares_navigation",start,Vector(0,0,0),false,"mp_weapon_rspn101")'
    if actor == 'spectre':
        spawn = 'npc=SpawnSpectre(player.GetTeam(),"ares_navigation",start,Vector(0,0,0))'
    if actor == 'atlas':
        spawn = ('local template=CreateSpawnNPCTitanTemplate(player.GetTeam(),"' + SETTINGS[runtime] + '")\n'
                 '  template.origin=start\n  template.angles=Vector(0,0,0)\n'
                 '  template.weapon="mp_titanweapon_xo16"\n  template.title="ARES atlas navigation"\n'
                 '  npc=SpawnNPCTitan(template)\n'
                 '  ARES_NavigationEvents.append("NAVIGATION ACTOR atlas titan="+npc.IsTitan()+" mins="+npc.GetBoundingMins()+" maxs="+npc.GetBoundingMaxs())')
    config = [probe['start'], probe['goal'], probe.get('samples', 12), probe.get('wait', 1), probe.get('radius', 24), probe.get('round_trips', 0)]
    obstacle = probe.get('obstacle')
    slide = precache = ''
    if obstacle:
        vector = lambda v: 'Vector(%s)' % ','.join(str(float(x)) for x in v)
        precache = f'PrecacheModel("{obstacle["model"]}")\n'
        slide = (f'if(leg==0 && i=={obstacle["after"]}) {{ local mover=CreateScriptMover(null,{vector(obstacle["from"])},Vector(0,0,0)); '
                 f'block=CreatePropDynamic("{obstacle["model"]}",{vector(obstacle["from"])},Vector(0,0,0),6); block.SetParent(mover); '
                 f'mover.MoveTo({vector(obstacle["to"])},{float(obstacle["seconds"])}) }}')
    return precache + r'''
::ARES_NavigationEvents <- []
::ARES_NavigationDone <- false
function ARES_RunNavigation(player) {
 local npc=null
 local block=null
 try {
  local ready=false
  for(local i=0;i<90;i++) {
   if(GetGameState()==eGameState.Playing) { ready=true; break }
   wait 1
  }
  if(!ready) throw "match did not reach Playing"
  local config=%CONFIG%
  local start=Vector(config[0][0],config[0][1],config[0][2])
  local goal=Vector(config[1][0],config[1][1],config[1][2])
  local count=GetNodeCount()
  local neighbors=count>0 ? GetNeighborNodes(0,32,%HULL%).len() : 0
  ARES_NavigationEvents.append("NAVIGATION CONTEXT nodes="+count+" neighbors="+neighbors)
  SetEnableNPCs(true)
  %SPAWN%
  npc.StayCloseToSquad(false)
  npc.DisableStarts()
  wait 1
  local legs=config[5]>0 ? config[5]*2 : 1
  for(local leg=0;leg<legs;leg++) {
   local prefix=config[5]>0 ? "NAVIGATION LEG "+leg+" " : "NAVIGATION "
   local target=leg%2==0 ? goal : start
   ARES_NavigationEvents.append(prefix+"START valid="+IsValid(npc)+" alive="+IsAlive(npc)+" origin="+npc.GetOrigin())
   thread SendAIToAssaultPoint(npc,target,%ANGLES%,config[4])
   for(local i=0;i<config[2];i++) {
    %SLIDE%
    wait config[3]
    ARES_NavigationEvents.append(prefix+"SAMPLE "+i+" valid="+IsValid(npc)+" alive="+IsAlive(npc)+" origin="+npc.GetOrigin())
    if(block!=null) ARES_NavigationEvents.append("OBSTACLE leg="+leg+" sample="+i+" origin="+block.GetOrigin()+" mins="+block.GetBoundingMins()+" maxs="+block.GetBoundingMaxs()+" distance="+Distance(block.GetOrigin(),npc.GetOrigin()))
    %ARRIVED%
   }
  }
 } catch(e) { ARES_NavigationEvents.append("NAVIGATION ERROR "+e) }
 if(IsValid(npc)) npc.Destroy()
 ::ARES_NavigationDone=true
}
'''.replace('%SLIDE%', slide).replace('%ARRIVED%', '' if probe.get('hold', True) else 'if(Distance(npc.GetOrigin(),target)<=config[4]) break').replace('%CONFIG%', json.dumps(config, allow_nan=False)).replace('%SPAWN%', spawn).replace('%HULL%', 'HULL_TITAN' if actor == 'atlas' else 'HULL_HUMAN').replace('%ANGLES%', 'null' if actor == 'atlas' else 'Vector(0,0,0)')


def navigation_errors(events, probe):
    if validate_navigation(probe) is None:
        return []
    errors = []
    rows = [e for e in events if e.startswith('NAVIGATION ')]
    samples = probe.get('samples', 12)
    hold = probe.get('hold', True)
    most = 1 + int(probe.get('actor') == 'atlas') + max(1, probe.get('round_trips', 0) * 2) * (samples + 1)
    if len(rows) > most or hold and len(rows) != most or any(e.startswith('NAVIGATION ERROR') for e in rows):
        errors.append('NAVIGATION: unexpected, missing or duplicate events')
    context = [e for e in rows if e.startswith('NAVIGATION CONTEXT ')]
    match = re.fullmatch(r'NAVIGATION CONTEXT nodes=(\d+) neighbors=(\d+)', context[0]) if len(context) == 1 else None
    if not match or int(match[1]) != probe['nodes'] or not 2 <= int(match[2]) <= min(probe['nodes'], 32):
        errors.append('NAVIGATION: missing or unexpected node connectivity')
    bounds_bottom = 0
    if probe.get('actor') == 'atlas':
        actor_rows = [e for e in rows if e.startswith('NAVIGATION ACTOR ')]
        shape = re.fullmatch(r'NAVIGATION ACTOR atlas titan=true mins=\(vector : \(([^)]+)\)\) maxs=\(vector : \(([^)]+)\)\)', actor_rows[0]) if len(actor_rows) == 1 else None
        try:
            mins, maxs = [[float(v.strip()) for v in group.split(',')] for group in shape.groups()] if shape else ([], [])
            if (len(mins) != 3 or len(maxs) != 3 or not all(math.isfinite(v) and abs(v) <= 16384 for v in mins+maxs) or
                    not all(a < b for a, b in zip(mins, maxs)) or
                    min(maxs[0]-mins[0], maxs[1]-mins[1]) <= 64 or maxs[2]-mins[2] <= 128):
                raise ValueError()
            bounds_bottom = mins[2]
        except ValueError:
            errors.append('NAVIGATION: missing, duplicate or invalid native atlas type/bounds')
    if 'obstacle' in probe:
        rows_o = [re.search(r'origin=\(vector : \(([^)]+)\)\)', e) for e in events if e.startswith('OBSTACLE ')]
        ends = [[float(v) for v in m[1].split(',')] for m in rows_o if m]
        if not ends or math.dist(ends[-1], probe['obstacle']['to']) > 2:
            errors.append('NAVIGATION: the obstacle did not reach its place')
    legs = max(1, probe.get('round_trips', 0) * 2)
    for leg in range(legs):
        positions = []
        scope = f'LEG {leg} ' if probe.get('round_trips', 0) else ''
        expected_start = probe['start'] if leg % 2 == 0 else probe['goal']
        target = probe['goal'] if leg % 2 == 0 else probe['start']
        for label in ['START'] + [f'SAMPLE {i}' for i in range(samples)]:
            prefix = f'NAVIGATION {scope}{label} '
            found = [e[len(prefix):] for e in rows if e.startswith(prefix)]
            if not found and not hold and positions and math.dist(positions[-1], target) <= probe.get('radius', 24):
                continue    # the leg ended where it arrived
            match = re.fullmatch(r'valid=true alive=true origin=\(vector : \(([^)]+)\)\)', found[0]) if len(found) == 1 else None
            try:
                xyz = [float(v.strip()) for v in match[1].split(',')] if match else []
                if len(xyz) != 3 or not all(math.isfinite(v) and abs(v) <= 16384 for v in xyz):
                    raise ValueError()
                if 'floor_z' in probe and abs(xyz[2] + bounds_bottom - probe['floor_z']) > 2:
                    raise ValueError()
                if label == 'START' and hold and math.dist(xyz, expected_start) > (2 if leg == 0 else probe.get('radius', 24)):
                    raise ValueError()
                if 'forbidden_box' in probe and all(a <= v <= b for a, v, b in zip(probe['forbidden_box'][0], xyz, probe['forbidden_box'][1])):
                    raise ValueError()
                positions.append(xyz)
            except ValueError:
                errors.append(f'NAVIGATION {scope}{label}: missing, duplicate, dead or invalid sampled pose')
        if not hold:
            if not positions or min(math.dist(p, target) for p in positions) > probe.get('radius', 24):
                errors.append(f'NAVIGATION {scope}never reached the goal')
        elif len(positions) == samples + 1:
            if any(math.dist(p, target) > probe.get('radius', 24) for p in positions[-2:]):
                errors.append(f'NAVIGATION {scope}final two samples did not reach/hold goal')
    return errors
