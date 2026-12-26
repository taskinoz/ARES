"""Native combat between NPCs of two teams, sampled: enemies seen, damage and movement.

`"combat_probe": {"teams": [[["grunt", [x, y, z]], ...], [["spectre", [x, y, z]], ...]], "samples": 20, "wait": 1}`
spawns each team's NPCs (the first list is the player's team) and sends both teams towards each
other's first spawn. Passing needs, for each team, an NPC that had an enemy, and somewhere damage or a
death, and an NPC of each team that moved at least `moved` units (default 64).

Copyright (C) 2026 MRVN-Radiant contributors. GPL-2.0-or-later.
"""
import json
import math
import re


def validate_combat(probe):
    if probe is None:
        return None
    if not isinstance(probe, dict) or set(probe) - {'teams', 'samples', 'wait', 'moved'} or 'teams' not in probe:
        raise ValueError('unsupported combat_probe fields')
    teams = probe['teams']
    if not isinstance(teams, list) or len(teams) != 2 or not all(isinstance(t, list) and 1 <= len(t) <= 8 for t in teams):
        raise ValueError('combat teams must be two lists of 1 to 8 NPCs')
    for team in teams:
        for row in team:
            if (not isinstance(row, list) or len(row) != 2 or row[0] not in ('grunt', 'spectre') or
                    not isinstance(row[1], list) or len(row[1]) != 3 or
                    any(type(v) not in (int, float) or not math.isfinite(v) or abs(v) > 16384 for v in row[1])):
                raise ValueError('combat NPCs must be ["grunt" or "spectre", [x, y, z]]')
    if type(probe.get('samples', 20)) is not int or not 5 <= probe.get('samples', 20) <= 60:
        raise ValueError('combat samples outside bounds')
    for key, default, low, high in (('wait', 1, .25, 2), ('moved', 64, 0, 2048)):
        value = probe.get(key, default)
        if type(value) not in (int, float) or not low <= value <= high:
            raise ValueError(f'combat {key} outside bounds')
    return probe


def combat_script(probe):
    if validate_combat(probe) is None:
        return ''
    config = [probe['teams'], probe.get('samples', 20), probe.get('wait', 1)]
    return r'''
function ARES_RunCombat(player) {
 local all=[]
 try {
  for(local i=0;i<90 && GetGameState()!=eGameState.Playing;i++) wait 1
  if(GetGameState()!=eGameState.Playing) throw "match did not reach Playing"
  local config=%CONFIG%
  SetEnableNPCs(true)
  foreach(side,team in config[0]) {
   local number=side==0 ? player.GetTeam() : (player.GetTeam()==TEAM_IMC ? TEAM_MILITIA : TEAM_IMC)
   local goal=config[0][1-side][0][1]
   foreach(row in team) {
    local at=Vector(row[1][0],row[1][1],row[1][2])
    local squad="ares_combat_"+side
    local npc=row[0]=="grunt" ? SpawnGrunt(number,squad,at,Vector(0,0,0),true,"mp_weapon_rspn101") : SpawnSpectre(number,squad,at,Vector(0,0,0))
    all.append({npc=npc,side=side,kind=row[0],goal=Vector(goal[0],goal[1],goal[2])})
   }
  }
  wait 1
  foreach(a in all) if(IsAlive(a.npc)) thread SendAIToAssaultPoint(a.npc,a.goal,Vector(0,0,0),128)
  for(local i=0;i<=config[1];i++) {
   foreach(n,a in all) {
    if(IsAlive(a.npc)) ARES_Log("COMBAT "+i+" npc="+n+" side="+a.side+" kind="+a.kind+" alive=true health="+a.npc.GetHealth()+" enemy="+(a.npc.GetEnemy()!=null)+" origin="+a.npc.GetOrigin())
    else ARES_Log("COMBAT "+i+" npc="+n+" side="+a.side+" kind="+a.kind+" alive=false")
   }
   wait config[2]
  }
  ARES_Log("COMBAT DONE")
 } catch(e) { ARES_Log("COMBAT ERROR "+e) }
 foreach(a in all) if(IsValid(a.npc)) a.npc.Destroy()
}
'''.replace('%CONFIG%', json.dumps(config, allow_nan=False))


def combat_errors(events, probe):
    if validate_combat(probe) is None:
        return []
    errors = [f'COMBAT: {e}' for e in events if e.startswith('COMBAT ERROR')]
    if 'COMBAT DONE' not in events:
        errors.append('COMBAT: did not finish')
    npcs = {}
    for e in events:
        m = re.match(r'COMBAT \d+ npc=(\d+) side=(\d) kind=\w+ alive=(true|false)(?: health=(\S+) enemy=(true|false) origin=\(vector : \(([^)]+)\)\))?', e)
        if m:
            row = npcs.setdefault(int(m[1]), dict(side=int(m[2]), health=[], enemy=False, died=False, at=[]))
            if m[3] == 'false':
                row['died'] = True
            else:
                row['health'].append(float(m[4])); row['enemy'] |= m[5] == 'true'
                row['at'].append([float(v) for v in m[6].split(',')])
    if len(npcs) != sum(map(len, probe['teams'])):
        return errors + ['COMBAT: NPCs missing from the log']
    for side in (0, 1):
        mine = [n for n in npcs.values() if n['side'] == side]
        if not any(n['enemy'] for n in mine):
            errors.append(f'COMBAT: side {side} never had an enemy')
        if not any(n['at'] and max(math.dist(n['at'][0], p) for p in n['at']) >= probe.get('moved', 64) for n in mine):
            errors.append(f'COMBAT: side {side} did not move')
    if not any(n['died'] or (n['health'] and min(n['health']) < n['health'][0]) for n in npcs.values()):
        errors.append('COMBAT: nobody was hurt')
    return errors
