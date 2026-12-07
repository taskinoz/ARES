import unittest

from flight_checks import flight_errors, flight_script, validate_flight


class FlightProfileTests(unittest.TestCase):
    def test_validate(self):
        self.assertIsNone(validate_flight(None))
        self.assertIsNone(validate_flight(False))
        self.assertEqual(validate_flight(True), {'nodes': 64})
        self.assertEqual(validate_flight({'nodes': 0}), {'nodes': 0})
        for bad in ({'nodes': -1}, {'nodes': 5000}, {'nodes': 1.5}, {'nodes': True}, {'node': 3}, 'yes'):
            with self.assertRaises(ValueError):
                validate_flight(bad)

    def test_errors_need_done(self):
        self.assertEqual(flight_errors([], None), [])
        self.assertEqual(flight_errors(['FLIGHT NODES 3 version=1'], True), ['flight profile did not finish'])
        self.assertEqual(flight_errors(['FLIGHT DONE'], True), [])

    def test_script(self):
        off = flight_script(None)
        self.assertIn('function ARES_RunFlightProfile() {}', off)
        self.assertIn('ARES_FlightEvents', off)
        on = flight_script({'nodes': 12})
        self.assertNotIn('%NODES%', on)
        self.assertIn('count < 12 ? count : 12', on)
        for kind in ('CONST', 'SOLDIER', 'CALLIN', 'INDEX', 'ANALYSIS', 'POINT', 'PREVIEW', 'ATTACH', 'TITAN',
                     'NODES', 'NODE', 'NEAREST', 'DONE', 'ERROR'):
            self.assertIn(f'"{kind} ', on.replace('"DONE"', '"DONE "'))


if __name__ == '__main__':
    unittest.main()
