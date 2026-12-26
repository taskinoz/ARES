import unittest

from combat_checks import combat_errors, combat_script, validate_combat

PROBE = dict(teams=[[['grunt', [0, 0, 0]]], [['spectre', [900, 0, 0]]]], samples=5)


def row(i, npc, x, health=100, enemy='true', alive=True):
    head = f'COMBAT {i} npc={npc} side={npc} kind=grunt alive='
    return head + (f'true health={health} enemy={enemy} origin=(vector : ({x}, 0, 0))' if alive else 'false')


GOOD = [row(0, 0, 0), row(0, 1, 900), row(1, 0, 100, 60), row(1, 1, 800, alive=False), row(2, 1, 700), 'COMBAT DONE']


class CombatTests(unittest.TestCase):
    def test_pass_and_script(self):
        self.assertEqual(combat_errors(GOOD, PROBE), [])
        self.assertEqual(combat_errors([], None), [])
        self.assertIn('SpawnSpectre', combat_script(PROBE))
        self.assertEqual(combat_script(None), '')

    def test_failures(self):
        for bad in (GOOD[:-1], GOOD[:1] + GOOD[-1:], [e.replace('enemy=true', 'enemy=false') for e in GOOD],
                    [row(0, 0, 0), row(0, 1, 900), row(1, 0, 100), row(1, 1, 800), 'COMBAT DONE'],
                    [row(0, 0, 0), row(0, 1, 900, 50), row(1, 0, 1, 60), row(1, 1, 899, 40), 'COMBAT DONE']):
            with self.subTest(events=bad):
                self.assertTrue(combat_errors(bad, PROBE))

    def test_bad_config(self):
        for probe in ({}, {'teams': []}, dict(PROBE, samples=1), dict(PROBE, other=1),
                      dict(PROBE, teams=[[['titan', [0, 0, 0]]], [['grunt', [0, 0, 0]]]])):
            with self.subTest(probe=probe), self.assertRaises(ValueError):
                validate_combat(probe)


if __name__ == '__main__':
    unittest.main()
