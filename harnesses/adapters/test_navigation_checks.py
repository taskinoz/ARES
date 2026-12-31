import copy
import unittest

from navigation_checks import navigation_errors, navigation_script, validate_navigation
from r1_harness import validate_checks


PROBE = dict(start=[-400, 0, 1], goal=[400, 0, 0], nodes=8, samples=5, floor_z=0,
             forbidden_box=[[-64, -144, -1], [64, 144, 192]])


def events():
    def pose(label, x, y):
        return f'NAVIGATION {label} valid=true alive=true origin=(vector : ({x}, {y}, 0.03125))'
    return ['NAVIGATION CONTEXT nodes=8 neighbors=8', pose('START', -400, 0)] + [
        pose(f'SAMPLE {i}', *point) for i, point in enumerate(
            [(-200, -90), (0, -166), (200, -90), (400, 0), (400, 0)])]


class NavigationTests(unittest.TestCase):
    def test_valid_probe_and_route(self):
        self.assertEqual(validate_navigation(PROBE), PROBE)
        self.assertEqual(validate_checks({'navigation_probe': PROBE})['navigation_probe'], PROBE)
        self.assertEqual(navigation_errors(events(), PROBE), [])
        self.assertEqual(navigation_errors([], None), [])
        self.assertEqual(navigation_script(None), '')

    def test_spectre_and_obstacle(self):
        block = {'model': 'models/a/b.mdl', 'from': [0, 0, 500], 'to': [0, 0, 0], 'seconds': 1, 'after': 1}
        probe = dict(PROBE, actor='spectre', obstacle=block)
        self.assertIn('SpawnSpectre', navigation_script(probe, 'tfo'))
        self.assertIn('PrecacheModel("models/a/b.mdl")', navigation_script(probe, 'tfo'))
        self.assertNotIn('%SLIDE%', navigation_script(PROBE))
        at = 'OBSTACLE leg=0 sample=4 origin=(vector : (0, 0, 0)) mins= maxs= distance=9'
        self.assertEqual(navigation_errors(events() + [at], probe), [])
        self.assertTrue(navigation_errors(events(), probe))
        for change in ({'model': 'x'}, {'after': 99}, {'seconds': 0}, {'extra': 1}):
            with self.subTest(change=change), self.assertRaises(ValueError):
                validate_navigation(dict(PROBE, obstacle=dict(block, **change)))

    def test_reaching_without_holding(self):
        rows = events()
        rows[-1] = rows[-1].replace('400, 0,', '-300, 0,')
        self.assertTrue(navigation_errors(rows, PROBE))
        self.assertEqual(navigation_errors(rows, dict(PROBE, hold=False)), [])
        rows[-2] = rows[-2].replace('400, 0,', '300, 0,')
        self.assertTrue(navigation_errors(rows, dict(PROBE, hold=False)))
        self.assertEqual(navigation_errors(events()[:-1], dict(PROBE, hold=False)), [])   # ended on arrival
        self.assertTrue(navigation_errors(events()[:-2], dict(PROBE, hold=False)))
        self.assertTrue(navigation_errors(events()[:-1] + ['NAVIGATION ERROR x'], dict(PROBE, hold=False)))
        self.assertIn('break', navigation_script(dict(PROBE, hold=False)).split('SAMPLE')[1])
        self.assertNotIn('%ARRIVED%', navigation_script(PROBE))

    def test_floor_is_optional(self):
        probe = {k: v for k, v in PROBE.items() if k != 'floor_z'}
        self.assertEqual(validate_navigation(probe), probe)
        rows = [r.replace(' 0.03125))', ' 96.03125))') if 'SAMPLE 2' in r else r for r in events()]
        self.assertEqual(navigation_errors(rows, probe), [])
        self.assertTrue(navigation_errors(rows, PROBE))

    def test_bad_config(self):
        for key, value in [('start', [0, 0]), ('goal', [-400, 0, 1]), ('nodes', True),
                           ('samples', 4), ('samples', 31), ('wait', float('nan')),
                           ('radius', 100), ('floor_z', None),
                           ('forbidden_box', [[0, 0, 0], [0, 1, 1]]), ('extra', 1)]:
            probe = copy.deepcopy(PROBE)
            probe[key] = value
            with self.subTest(key=key, value=value), self.assertRaises(ValueError):
                validate_navigation(probe)

    def test_absent_duplicate_dead_nonfinite_and_wrong_start(self):
        rows = events()
        variants = [rows[:-1], rows + [rows[-1]],
                    [e.replace('alive=true', 'alive=false') for e in rows],
                    [e.replace('-400, 0,', 'nan, 0,') for e in rows],
                    [e.replace('-400, 0,', '-300, 0,') for e in rows],
                    rows + ['NAVIGATION ERROR failed']]
        for bad in variants:
            with self.subTest(events=bad):
                self.assertTrue(navigation_errors(bad, PROBE))

    def test_stationary_grunt_and_incomplete_hold_fail(self):
        rows = events()
        rows[-1] = rows[-1].replace('400, 0,', '-400, 0,')
        self.assertTrue(navigation_errors(rows, PROBE))
        rows = [e if 'SAMPLE' not in e else e[:e.index('origin=')] +
                'origin=(vector : (-400, 0, 0.03125))' for e in events()]
        self.assertTrue(navigation_errors(rows, PROBE))

    def test_obstacle_and_floor_fail(self):
        for old, new in [('0, -166,', '0, 0,'), ('0.03125', '30')]:
            self.assertTrue(navigation_errors([e.replace(old, new) for e in events()], PROBE))

    def test_disconnected_and_missing_context_fail(self):
        self.assertTrue(navigation_errors([e.replace('neighbors=8', 'neighbors=1') for e in events()], PROBE))
        self.assertTrue(navigation_errors(events()[1:], PROBE))

    def repeated(self):
        rows = [events()[0]]
        for leg in range(4):
            reverse = leg % 2
            for row in events()[1:]:
                if reverse:
                    row = row.replace('-400,', 'NEGATIVE,').replace('400,', '-400,').replace('NEGATIVE,', '400,')
                    row = row.replace('-200,', 'NEGATIVE,').replace('200,', '-200,').replace('NEGATIVE,', '200,')
                rows.append(row.replace('NAVIGATION ', f'NAVIGATION LEG {leg} ', 1))
        return rows

    def test_two_round_trips_require_every_leg(self):
        probe = dict(PROBE, round_trips=2)
        self.assertEqual(navigation_errors(self.repeated(), probe), [])
        for bad in (self.repeated()[:-1], self.repeated() + [self.repeated()[-1]],
                    [r for r in self.repeated() if not r.startswith('NAVIGATION LEG 2 ')]):
            self.assertTrue(navigation_errors(bad, probe))

    def test_reverse_and_later_arrival_cannot_reuse_first_leg_success(self):
        probe = dict(PROBE, round_trips=2)
        for leg in range(1, 4):
            rows = self.repeated()
            rows = [r.partition('origin=')[0] + 'origin=(vector : (-200, 0, 0.03125))'
                    if r.startswith(f'NAVIGATION LEG {leg} SAMPLE 4 ') else r for r in rows]
            self.assertTrue(any('final two samples' in error for error in navigation_errors(rows, probe)))

    def test_repeated_start_floor_and_living_state_are_checked(self):
        probe = dict(PROBE, round_trips=2)
        for old, new in [('LEG 1 START valid=true', 'LEG 1 START valid=false'),
                         ('LEG 2 START valid=true alive=true', 'LEG 2 START valid=true alive=false'),
                         ('LEG 3 SAMPLE 2', 'LEG 3 SAMPLE 99')]:
            self.assertTrue(navigation_errors([r.replace(old, new) for r in self.repeated()], probe))

    def test_round_trip_config_and_duration_limits(self):
        for value in (True, -1, 4, 1.5, '2'):
            with self.subTest(value=value), self.assertRaises(ValueError):
                validate_navigation(dict(PROBE, round_trips=value))
        with self.assertRaises(ValueError):
            validate_navigation(dict(PROBE, round_trips=3, samples=30, wait=2))

    def test_repeated_script_spawns_once_and_never_repositions(self):
        script = navigation_script(dict(PROBE, round_trips=2))
        self.assertEqual(script.count('SpawnGrunt('), 1)
        self.assertLess(script.index('SpawnGrunt('), script.index('for(local leg='))
        self.assertIn('leg%2==0 ? goal : start', script)
        self.assertNotIn('SetOrigin', script)

    def test_atlas_requires_native_type_and_large_finite_bounds(self):
        probe = dict(PROBE, actor='atlas')
        actor = 'NAVIGATION ACTOR atlas titan=true mins=(vector : (-60, -60, 0)) maxs=(vector : (60, 60, 235))'
        rows = events()
        rows.insert(1, actor)
        self.assertEqual(navigation_errors(rows, probe), [])
        for bad in (events(), rows+[actor],
                    [r.replace('titan=true', 'titan=false') for r in rows],
                    [r.replace('-60, -60, 0', '60, 60, 235') for r in rows],
                    [r.replace('-60, -60, 0', 'nan, -60, 0') for r in rows],
                    [r.replace('60, 60, 235', '60000, 60000, 235') for r in rows],
                    [r.replace('-60, -60, 0', '-16, -16, 0').replace('60, 60, 235', '16, 16, 72') for r in rows]):
            self.assertTrue(navigation_errors(bad, probe))

    def test_atlas_uses_target_settings_and_hull(self):
        probe = dict(PROBE, actor='atlas')
        for runtime, setting in [('r1', 'titan_atlas'), ('tfo', 'titan_atlas_tier0')]:
            script = navigation_script(probe, runtime)
            self.assertIn('HULL_TITAN', script)
            self.assertIn('"' + setting + '"', script)
            self.assertIn('npc.IsTitan()', script)
            self.assertIn('SendAIToAssaultPoint(npc,target,null,config[4])', script)
            self.assertNotIn('SpawnGrunt(', script)
            self.assertNotIn('SetOrigin', script)
        self.assertIn('HULL_HUMAN', navigation_script(PROBE))

    def test_unsupported_actor_and_runtime_rejected(self):
        for actor in ('ogre', '', True, None, 3):
            with self.subTest(actor=actor), self.assertRaises(ValueError):
                validate_navigation(dict(PROBE, actor=actor))
        with self.assertRaises(ValueError):
            navigation_script(PROBE, 'r2')

    def test_script_has_natural_goal_and_bounded_waits(self):
        script = navigation_script(PROBE)
        self.assertIn('SendAIToAssaultPoint', script)
        self.assertIn('i<90', script)
        self.assertIn('npc.Destroy()', script)
        self.assertNotIn('SetOrigin', script)
        self.assertNotIn('SetGameState', script)
        self.assertNotIn('%CONFIG%', script)
