import unittest

from drop_checks import KINDS, drop_errors, drop_script, validate_drops

POINT = [[0, -384, 0, 90]]


def selects(found=True):
    return [f'DROPS SELECT 0 {k} node=3 origin=0,0,0 yaw=90 bit=true any=true' if found else f'DROPS SELECT 0 {k} none'
            for k in KINDS]


LANDED = ['DROPS LANDED titan alive=true origin=0,0,0 ground=0.03 from_spawn=1',
          'DROPS LANDED pod alive=true origin=0,0,0 ground=0.03 from_spawn=40',
          'DROPS LANDED dropship alive=true origin=0,0,0 ground=0.03 from_spawn=-1']


class DropProbeTests(unittest.TestCase):
    def test_validate(self):
        self.assertIsNone(validate_drops(None))
        self.assertEqual(validate_drops({"points": POINT})["optional"], set())
        self.assertFalse(validate_drops({'points': POINT, 'expect': 'none'})['live'])
        for bad in ({}, {'points': []}, {'points': [[0, 0, 0]]}, {'points': POINT, 'live': 1},
                    {'points': POINT, 'expect': 'x'}, {'points': POINT, 'ground': 0}, {'points': POINT, 'extra': 1},
                    {'points': [[0, 0, 0, True]]}):
            with self.assertRaises(ValueError):
                validate_drops(bad)

    def test_pass(self):
        self.assertEqual(drop_errors(selects() + LANDED + ['DROPS DONE'], {'points': POINT}), [])
        self.assertEqual(drop_errors(selects(False) + ['DROPS DONE'], {'points': POINT, 'expect': 'none'}), [])
        optional = {'points': POINT, 'live': False, 'optional': [[0, k] for k in KINDS]}
        self.assertEqual(drop_errors(selects(False) + ['DROPS DONE'], optional), [])
        unset = [e.replace('bit=true', 'bit=false') for e in selects()]
        self.assertEqual(len(drop_errors(unset + ['DROPS DONE'], optional)), len(KINDS))
        with self.assertRaises(ValueError):
            validate_drops({'points': POINT, 'optional': [[1, 'titan']]})

    def test_failures(self):
        probe = {'points': POINT}
        self.assertIn('drop probe did not finish', drop_errors(selects() + LANDED, probe))
        errors = drop_errors(selects(False) + LANDED + ['DROPS DONE'], probe)
        self.assertEqual(len(errors), len(KINDS))
        errors = drop_errors(selects() + ['DROPS DONE'], probe)
        self.assertEqual(errors, ['titan: nothing landed', 'pod: nothing landed', 'dropship: nothing landed'])
        high = [LANDED[0].replace('ground=0.03', 'ground=40')] + LANDED[1:]
        self.assertEqual(drop_errors(selects() + high + ['DROPS DONE'], probe), ['titan: actor 40 above the ground'])
        self.assertEqual(len(drop_errors(selects() + ['DROPS DONE'], {'points': POINT, 'expect': 'none'})), len(KINDS))
        self.assertTrue(drop_errors(selects() + LANDED + ['DROPS ERROR x', 'DROPS DONE'], probe))

    def test_script(self):
        self.assertEqual(drop_script(None), 'function ARES_RunDrops( player ) {}\n')
        s = drop_script({'points': POINT})
        self.assertNotIn('%POINTS%', s)
        self.assertNotIn('%LIVE%', s)
        self.assertIn('[[0.0,-384.0,0.0,90.0]]', s)
        self.assertIn('if ( true )', s)
        self.assertIn('if ( false )', drop_script({'points': POINT, 'live': False}))
        self.assertEqual(s.count('{'), s.count('}'))


if __name__ == '__main__':
    unittest.main()
