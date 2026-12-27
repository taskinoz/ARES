import json
import os
from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent))
from harness_common import (VIDEO_BACKUP, VIDEO_LIST, film_grain_line, restore_film_grain,  # noqa: E402
                            restore_startup_videos, skip_startup_videos,
                            split_console_commands, write_failure_report)
from tfo_harness import console_token, expectation_errors, height_expectations, insert_console  # noqa: E402

ORIGINAL = b'media/respawn.bik\r\nmedia/ea.bik\r\n'


class StartupVideos(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.media = Path(self.temp.name)
        (self.media / VIDEO_LIST).write_bytes(ORIGINAL)

    def tearDown(self):
        self.temp.cleanup()

    def test_skip_and_restore(self):
        result = skip_startup_videos(self.media)
        self.assertTrue(result['skipped'])
        self.assertEqual((self.media / VIDEO_LIST).read_bytes(), b'')
        self.assertEqual((self.media / VIDEO_BACKUP).read_bytes(), ORIGINAL)
        self.assertTrue(restore_startup_videos(self.media))
        self.assertEqual((self.media / VIDEO_LIST).read_bytes(), ORIGINAL)
        self.assertFalse((self.media / VIDEO_BACKUP).exists())

    def test_second_skip_keeps_the_first_backup(self):
        skip_startup_videos(self.media)
        self.assertEqual(skip_startup_videos(self.media)['reason'], 'already empty')
        self.assertEqual((self.media / VIDEO_BACKUP).read_bytes(), ORIGINAL)

    def test_hard_link_source_is_untouched(self):
        install = Path(self.temp.name) / 'install'
        install.mkdir()
        os.replace(self.media / VIDEO_LIST, install / VIDEO_LIST)
        os.link(install / VIDEO_LIST, self.media / VIDEO_LIST)
        skip_startup_videos(self.media)
        self.assertEqual((install / VIDEO_LIST).read_bytes(), ORIGINAL)
        self.assertEqual((self.media / VIDEO_LIST).read_bytes(), b'')

    def test_missing_list(self):
        (self.media / VIDEO_LIST).unlink()
        self.assertFalse(skip_startup_videos(self.media)['skipped'])
        self.assertFalse(restore_startup_videos(self.media))


class ConsoleCommands(unittest.TestCase):
    def test_split(self):
        self.assertEqual(split_console_commands('host_timescale 1; sv_cheats 1;'), ['host_timescale 1', 'sv_cheats 1'])
        self.assertEqual(split_console_commands('script printt( "a;b" ); echo x'), ['script printt( "a;b" )', 'echo x'])
        self.assertEqual(split_console_commands('map mp_box'), ['map mp_box'])

    def test_rejects(self):
        for line in ('', ' ; ', 'a\nb', None, 3):
            with self.assertRaises(ValueError):
                split_console_commands(line)


class ConsoleVariables(unittest.TestCase):
    def test_inserted_before_map(self):
        command = insert_console(['tfo.exe', '-noborder', '+map', 'mp_x'], [('ai_ainRebuildOnMapStart', '1')])
        self.assertEqual(command, ['tfo.exe', '-noborder', '+ai_ainRebuildOnMapStart', '1', '+map', 'mp_x'])

    def test_rejects_anything_but_tokens(self):
        self.assertEqual(console_token('sv_cheats'), 'sv_cheats')
        for bad in ('a;quit', 'a b', '+map', '', 'x' * 65):
            with self.assertRaises(Exception):
                console_token(bad)


class FailureReport(unittest.TestCase):
    def test_written(self):
        with tempfile.TemporaryDirectory() as temp:
            write_failure_report(Path(temp) / 'out', 'mp_box', ValueError('bad checks'))
            report = json.loads((Path(temp) / 'out' / 'report.json').read_text(encoding='utf-8'))
        self.assertEqual(report['map'], 'mp_box')
        self.assertFalse(report['loaded'])
        self.assertIn('ValueError: bad checks', report['errors'][0])


class DropExpectations(unittest.TestCase):
    FINAL = ('DROP 0 z=64 origin=(vector : (10, 20, 64)) velocity=(vector : (0, 0, 0)) '
             'angles=(vector : (0, 0, 0)) bounds_mins=(vector : (-8, -8, 0)) bounds_maxs=(vector : (8, 8, 16))')

    def samples(self, moving):
        rows = []
        for step in range(16):
            t = step * 0.2
            x = 10 + (3 - t if moving and t < 3 else 0)
            rows.append(f'SAMPLE 0 t={t:.1f} origin=(vector : ({x}, 20, 64)) velocity=(vector : (0, 0, 0))')
        return rows

    def test_xy(self):
        expect = {'drop_x': [[0, 9, 11]], 'drop_y': [[0, 19, 21]]}
        self.assertEqual(expectation_errors([self.FINAL], expect), [])
        self.assertTrue(expectation_errors([self.FINAL], {'drop_x': [[0, 11, 12]]}))

    def test_settle(self):
        expect = {'drop_settle': [[0, 0, 0.5]]}
        self.assertEqual(expectation_errors(self.samples(False) + [self.FINAL], expect), [])
        self.assertTrue(expectation_errors(self.samples(True) + [self.FINAL], expect))
        self.assertIn('too few samples', expectation_errors([self.FINAL], expect)[0])

    def test_rejects_unknown(self):
        with self.assertRaises(ValueError):
            height_expectations({'drop_q': []})


class FilmGrain(unittest.TestCase):
    def test_the_players_value_comes_back_and_nothing_else_changes(self):
        with tempfile.TemporaryDirectory() as temp:
            profile = Path(temp) / 'profile.cfg'
            self.assertIsNone(film_grain_line(profile))
            self.assertFalse(restore_film_grain(profile, None))
            profile.write_bytes(b'a "1"\r\nnoise_filter_scale "5"\r\nb "2"\r\n')
            before = film_grain_line(profile)
            self.assertFalse(restore_film_grain(profile, before))
            profile.write_bytes(b'a "3"\r\nnoise_filter_scale "0"\r\nb "2"\r\n')
            self.assertTrue(restore_film_grain(profile, before))
            self.assertEqual(profile.read_bytes(), b'a "3"\r\nnoise_filter_scale "5"\r\nb "2"\r\n')
            self.assertTrue(restore_film_grain(profile, None))
            self.assertEqual(profile.read_bytes(), b'a "3"\r\nb "2"\r\n')


class HarnessEntryPoints(unittest.TestCase):
    def test_r1_drop_velocities_and_angles(self):
        from r1_harness import validate_checks
        checks = validate_checks({'drops': [[0, 0, 64]], 'drop_velocities': [[100, 0, 0]], 'drop_angles': [[0, 45, 0]]})
        self.assertEqual(checks['drop_velocities'], [[100, 0, 0]])
        with self.assertRaises(ValueError):
            validate_checks({'drops': [[0, 0, 64]], 'drop_velocities': [[1, 0, 0], [2, 0, 0]]})

    def test_flowstate_bad_checks_write_a_report(self):
        import flowstate_harness
        with tempfile.TemporaryDirectory() as temp:
            checks = Path(temp) / 'checks.json'
            checks.write_text('﻿{"views": [[0, 0, 0, 0, 0]], "server_commands": ["a\\nb"]}', encoding='utf-8')
            code = flowstate_harness.main(['--game', temp, '--runtime', temp + '-rt', '--map', 'mp_x', '--playlist', 'p',
                                           '--checks', str(checks), '--output', str(Path(temp) / 'out')])
            report = json.loads((Path(temp) / 'out' / 'report.json').read_text(encoding='utf-8'))
        self.assertEqual(code, 1)
        self.assertIn('single-line', report['errors'][0])


if __name__ == '__main__':
    unittest.main()
