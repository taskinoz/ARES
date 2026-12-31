"""Northstar harness tests that need no game install."""
import json
import http.client
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest.mock import patch

import northstar_harness as nh
from tfo_harness import expectation_errors


def post(controller, path, body, token=None):
    request = urllib.request.Request(f'http://127.0.0.1:{controller.port}{path}', data=json.dumps(body).encode(),
                                     headers={'Authorization': 'Bearer ' + (token or controller.token)})
    with urllib.request.urlopen(request, timeout=5) as response:
        return response.status, response.read()


def write_mod(folder, name, version='1.0.0'):
    folder.mkdir(parents=True)
    (folder / 'mod.json').write_text(json.dumps({'Name': name, 'Version': version}))
    return folder


def fake_game(root):
    game = root / 'Titanfall2'
    game.mkdir()
    (game / 'NorthstarLauncher.exe').write_bytes(b'')
    for core in nh.CORE_MODS:
        write_mod(game / 'R2Northstar' / 'mods' / core, core, '1.31.15')
    return game


class ControllerTests(unittest.TestCase):
    def setUp(self):
        self.controller = nh.Controller().start()

    def tearDown(self):
        self.controller.stop()

    def test_rejects_wrong_token(self):
        with self.assertRaises(urllib.error.HTTPError) as caught:
            post(self.controller, '/poll/ui', {}, token='wrong')
        self.assertEqual(caught.exception.code, 403)

    def test_server_initialization_hook_requires_all_opt_ins_statically(self):
        manifest = json.loads((nh.HARNESS_SOURCE / 'mod.json').read_text())
        script = nh.HARNESS_SOURCE / 'mod' / 'scripts' / 'vscripts' / manifest['Scripts'][0]['Path']
        source = script.read_text()
        early_hook = source.split('void function MTH_Start()', 1)[0]
        for guard in ('GetConVarBool( "ares_harness_enabled" )', 'GetConVarString( "ip" ) == "127.0.0.1"',
                      'GetConVarString( "ares_harness_token" ) != ""', 'NSIsHttpEnabled()', 'NSIsLocalHttpAllowed()'):
            self.assertIn(guard, early_hook)

    def test_rejects_invalid_bodies_without_poisoning_state(self):
        for body in ([], None, 'text', 1):
            with self.subTest(body=body), self.assertRaises(urllib.error.HTTPError) as caught:
                post(self.controller, '/poll/ui', body)
            self.assertEqual(caught.exception.code, 400)
        self.assertEqual(self.controller.state('ui'), {})
        self.assertEqual(post(self.controller, '/poll/ui', {'ready': True})[0], 204)

    def test_bounded_body_and_bad_length(self):
        for length, expected in (('-1', 413), (str(nh.MAX_BODY + 1), 413), ('not-a-number', 400)):
            with self.subTest(length=length):
                connection = http.client.HTTPConnection('127.0.0.1', self.controller.port, timeout=5)
                try:
                    connection.request('POST', '/poll/ui', body=b'', headers={
                        'Authorization': 'Bearer ' + self.controller.token, 'Content-Length': length})
                    response = connection.getresponse()
                    self.assertEqual(response.status, expected)
                    response.read()
                finally:
                    connection.close()

    def test_unknown_endpoint_and_ack_id_rejected(self):
        for path, body, status in (('/missing', {}, 404), ('/ack', {}, 400), ('/ack', {'id': []}, 400)):
            with self.subTest(path=path, body=body), self.assertRaises(urllib.error.HTTPError) as caught:
                post(self.controller, path, body)
            self.assertEqual(caught.exception.code, status)

    def test_poll_records_state_and_delivers_one_job(self):
        status, _ = post(self.controller, '/poll/ui', {'ready': True})
        self.assertEqual(status, 204)
        self.assertTrue(self.controller.state('ui')['ready'])
        job_id = self.controller.submit('ui', 'console', command='status')
        status, body = post(self.controller, '/poll/ui', {})
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body), {'id': job_id, 'op': 'console', 'command': 'status'})
        self.assertEqual(post(self.controller, '/poll/ui', {})[0], 204)

    def test_held_poll_answers_as_soon_as_a_job_arrives(self):
        threading.Timer(0.3, self.controller.submit, ('server', 'status')).start()
        start = time.monotonic()
        status, body = post(self.controller, '/poll/server', {'hold': 4, 'ready': True})
        self.assertEqual((status, json.loads(body)['op']), (200, 'status'))
        self.assertLess(time.monotonic() - start, 2)
        self.assertEqual(self.controller.state('server'), {'ready': True})

    def test_newer_poll_ends_a_held_one_without_losing_a_job(self):
        old = []
        thread = threading.Thread(target=lambda: old.append(post(self.controller, '/poll/server', {'hold': 4})[0]))
        thread.start()
        while not self.controller.polls['server']:
            time.sleep(0.01)
        self.assertEqual(post(self.controller, '/poll/server', {})[0], 204)
        self.controller.submit('server', 'status')
        thread.join(2)
        self.assertEqual(old, [204])
        self.assertEqual(post(self.controller, '/poll/server', {})[0], 200)

    def test_run_returns_ack_and_raises_on_failure(self):
        def game():
            for ok in (True, False):
                while True:
                    status, body = post(self.controller, '/poll/server', {})
                    if status == 200:
                        break
                    time.sleep(0.05)
                job = json.loads(body)
                post(self.controller, '/ack', {'id': job['id'], 'ok': ok, 'data': {'fraction': 0.5},
                                               'error': None if ok else 'boom', 'stage': 'x'})
        threading.Thread(target=game, daemon=True).start()
        self.assertEqual(self.controller.run('server', 'trace', timeout=5)['data'], {'fraction': 0.5})
        with self.assertRaisesRegex(RuntimeError, 'boom'):
            self.controller.run('server', 'trace', timeout=5)

    def test_run_stops_when_game_exits(self):
        with self.assertRaisesRegex(RuntimeError, 'game exited'):
            self.controller.run('ui', 'status', timeout=5, alive=lambda: False)

    def test_unknown_context_rejected(self):
        with self.assertRaises(ValueError):
            self.controller.submit('menu', 'status')


class CheckTests(unittest.TestCase):
    def test_valid_checks(self):
        checks = {'traces': [[0, 0, 64, 0, 0, -64]], 'hulls': [[0, 0, 64, 0, 0, -64, -16, -16, 0, 16, 16, 72]],
                  'views': [[0, 0, 64, 10, 90]], 'spawn_probe': [[0, 0, 0]], 'mode_check': True,
                  'console': ['sv_cheats 1'], 'expect': {'trace_z': [[0, -1, 1]]}}
        self.assertIs(nh.validate_checks(checks), checks)
        cubemap = {'views': [[0, 0, 0, 10, 90]], 'cubemap_weapon': True}
        self.assertIs(nh.validate_checks(cubemap), cubemap)

    def test_invalid_checks(self):
        for checks in ({'trace': []}, {'traces': [[0, 0, 0]]}, {'hulls': [[0] * 6 + [16, 0, 0, -16, 0, 0]]},
                       {'console': ['quit; rm']}, {'settle': -1}, {'mode_check': 1},
                       {'expect': {'drop_z': [[0, 0, 1]]}}, {'traces': [[float('nan')] * 6]},
                       {'cubemap_weapon': 'yes'}, {'cubemap_weapon': True, 'thirdperson': True}):
            with self.subTest(checks=checks), self.assertRaises(ValueError):
                nh.validate_checks(checks)

    def test_trace_events_feed_tfo_expectations(self):
        event = nh.trace_event('TRACE', 0, {'fraction': 0.5, 'end': [1, 2, 16.03], 'startSolid': False,
                                            'normal': [0, 0, 1]})
        self.assertEqual(expectation_errors([event], {'trace_z': [[0, 16, 16.1]]}), [])
        self.assertTrue(expectation_errors([event], {'trace_z': [[0, 0, 1]]}))

    def test_trace_masks_match_probes(self):
        checks = {'traces': [[0, 0, 64, 0, 0, -64]] * 2, 'trace_masks': ['brushonly', 'solid'],
                  'hulls': [[0, 0, 64, 0, 0, -64, -16, -16, 0, 16, 16, 72]], 'hull_masks': ['playersolid']}
        self.assertIs(nh.validate_checks(checks), checks)
        for bad in ({'traces': [[0] * 6], 'trace_masks': ['solid', 'solid']}, {'traces': [[0] * 6], 'trace_masks': ['props']},
                    {'trace_masks': ['solid']}, {'hulls': [], 'hull_masks': 'solid'}):
            with self.subTest(checks=bad), self.assertRaises(ValueError):
                nh.validate_checks(bad)
        self.assertIsNone(nh.probe_mask({}, 'trace_masks', 0))
        self.assertEqual(nh.probe_mask(checks, 'trace_masks', 1), 'solid')

    def test_trace_event_names_mask_and_hit_entity(self):
        data = {'fraction': 0.25, 'end': [0, 0, 48.0], 'startSolid': False, 'normal': [0, 0, 1],
                'hitClass': 'prop_dynamic', 'hitModel': 'models/props/pelican_case.mdl'}
        event = nh.trace_event('TRACE', 1, data, 'solid')
        self.assertTrue(event.endswith(' mask=solid hit=prop_dynamic model=models/props/pelican_case.mdl'))
        self.assertEqual(expectation_errors([event], {'trace_z': [[1, 47.9, 48.1]]}), [])
        plain = nh.trace_event('TRACE', 0, {'fraction': 1, 'end': [0, 0, 0], 'startSolid': False})
        self.assertNotIn('mask=', plain)
        self.assertNotIn('hit=', plain)


class SessionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.game = fake_game(self.root)

    def tearDown(self):
        self.tmp.cleanup()

    def session(self, **kw):
        return nh.Session(self.game, self.root / 'out', **kw)

    def test_profile_name_must_be_separate(self):
        for profile in ('R2Northstar', 'r2northstar', '.', '..', 'R2Northstar.', 'CON'):
            with self.subTest(profile=profile), self.assertRaises(ValueError):
                self.session(profile=profile)

    def test_failed_copy_rolls_back_without_explicit_close(self):
        mod = write_mod(self.root / 'src' / 'My.Mod', 'My.Mod')
        session = self.session(mods=[mod])
        session.ensure_profile()
        enabled = session.profile / 'enabledmods.json'
        original = enabled.read_bytes()
        copytree = nh.shutil.copytree

        def fail_mod(source, destination, *args, **kwargs):
            if Path(source).resolve() == mod.resolve():
                (Path(destination) / 'partial.txt').write_bytes(b'partial')
                raise OSError('simulated copy failure')
            return copytree(source, destination, *args, **kwargs)

        with patch.object(nh.shutil, 'copytree', side_effect=fail_mod), self.assertRaisesRegex(OSError, 'simulated'):
            session.prepare()
        self.assertEqual(enabled.read_bytes(), original)
        self.assertFalse((session.profile / 'mods' / 'My.Mod').exists())
        self.assertFalse((session.profile / 'mods' / nh.HARNESS_MOD).exists())
        self.assertFalse(session.controller.thread.is_alive())

    def test_map_selection_does_not_copy_neighboring_map_names(self):
        build = self.root / 'build'
        build.mkdir()
        for name in ('mp_x.bsp', 'mp_x_spawn.ent', 'mp_x.bsp.0000.bsp_lump',
                     'mp_xy.bsp', 'mp_xy.ent', 'mp_x_variant.bsp'):
            (build / name).write_bytes(b'map')
        self.assertEqual(sorted(path.name for path in nh.map_files(build, 'mp_x')),
                         ['mp_x.bsp', 'mp_x.bsp.0000.bsp_lump', 'mp_x_spawn.ent'])

    def test_repeated_close_does_not_restore_over_later_user_changes(self):
        session = self.session()
        session.prepare()
        session.close()
        enabled = session.profile / 'enabledmods.json'
        enabled.write_bytes(b'user changes')
        session.close()
        self.assertEqual(enabled.read_bytes(), b'user changes')

    def test_existing_unowned_profile_is_never_modified(self):
        session = self.session(profile='Dedicated')
        session.profile.mkdir()
        enabled = session.profile / 'enabledmods.json'
        enabled.write_bytes(b'user profile')
        with self.assertRaisesRegex(FileExistsError, 'ARES-owned'):
            session.prepare()
        self.assertEqual(enabled.read_bytes(), b'user profile')
        self.assertEqual([path.name for path in session.profile.iterdir()], ['enabledmods.json'])

    def test_profile_lock_prevents_concurrent_session_overwrite(self):
        first = self.session()
        first.prepare()
        try:
            before = (first.profile / 'enabledmods.json').read_bytes()
            second = self.session()
            with self.assertRaises(FileExistsError):
                second.prepare()
            self.assertTrue(first.controller.thread.is_alive())
            self.assertEqual((first.profile / 'enabledmods.json').read_bytes(), before)
            self.assertTrue(first.profile_lock.is_file())
            with self.assertRaisesRegex(RuntimeError, 'already prepared'):
                first.prepare()
        finally:
            first.close()
        self.assertFalse(first.profile_lock.exists())

    def test_redirected_profile_is_rejected_before_writing(self):
        session = self.session()
        outside = self.root / 'outside'
        outside.mkdir()
        try:
            session.profile.symlink_to(outside, target_is_directory=True)
        except OSError as error:
            self.skipTest(f'symlink creation unavailable: {error}')
        with self.assertRaisesRegex(ValueError, 'redirected'):
            session.prepare()
        self.assertEqual(list(outside.iterdir()), [])

    def test_prepare_creates_profile_and_close_restores_everything(self):
        mod = write_mod(self.root / 'src' / 'My.Mod', 'My.Mod', '0.2.0')
        (mod / 'mod').mkdir()
        build = self.root / 'build'
        build.mkdir()
        for name in ('mp_x.bsp', 'mp_x.ent', 'mp_x.bsp.0000.bsp_lump', 'mp_x.map', 'mp_y.bsp'):
            (build / name).write_bytes(b'x')
        session = self.session(mods=[mod], maps=build, map_name='mp_x')
        session.prepare()
        profile = self.game / 'R2AresHarness'
        enabled = json.loads((profile / 'enabledmods.json').read_text())
        self.assertEqual(enabled['Northstar.Client'], {'1.31.15': True})
        self.assertEqual(enabled['My.Mod'], {'0.2.0': True})
        self.assertEqual(enabled[nh.HARNESS_MOD], {'0.1.0': True})
        self.assertEqual(enabled['ARES.MapUnderTest'], {'0.0.1': True})
        staged = sorted(p.name for p in (profile / 'mods' / 'ARES.MapUnderTest' / 'mod' / 'maps').iterdir())
        self.assertEqual(staged, ['mp_x.bsp', 'mp_x.bsp.0000.bsp_lump', 'mp_x.ent'])
        self.assertTrue((profile / 'mods' / nh.HARNESS_MOD / 'mod' / 'scripts' / 'vscripts' /
                         '_ares_map_harness.nut').exists())
        session.close()
        self.assertEqual(json.loads(session.enabled_backup), json.loads((profile / 'enabledmods.json').read_text()))
        self.assertNotIn('My.Mod', json.loads((profile / 'enabledmods.json').read_text()))
        self.assertEqual(sorted(p.name for p in (profile / 'mods').iterdir()), sorted(nh.CORE_MODS))

    def test_close_collects_only_new_crash_dumps_and_redacts_token(self):
        session = self.session()
        session.ensure_profile()
        logs = session.profile / 'logs'
        logs.mkdir()
        (logs / 'nsdump old.dmp').write_bytes(b'old')
        session.prepare()
        token = session.controller.token
        (logs / 'nslog new.txt').write_text(f'Command line: +ares_harness_token {token}\nok\n')
        (logs / 'nsdump new.dmp').write_bytes(b'new')
        text = session.close()
        self.assertNotIn(token, text)
        saved = (session.output / 'nslog.txt').read_text()
        self.assertNotIn(token, saved)
        self.assertIn('<redacted>', saved)
        self.assertEqual(session.crash_dumps, ['crash/nsdump new.dmp'])
        self.assertEqual((session.output / 'crash' / 'nsdump new.dmp').read_bytes(), b'new')
        self.assertFalse((session.output / 'crash' / 'nsdump old.dmp').exists())

    def test_failure_before_start_does_not_report_old_crash_dumps(self):
        session = self.session()
        session.ensure_profile()
        logs = session.profile / 'logs'
        logs.mkdir()
        (logs / 'nsdump old.dmp').write_bytes(b'old')
        self.assertEqual(session.new_crash_dumps(), [])

    def test_existing_profile_backup_is_byte_identical(self):
        session = self.session()
        session.ensure_profile()
        enabled_path = self.game / 'R2AresHarness' / 'enabledmods.json'
        original = b'\xef\xbb\xbf{"Version": 1, "Other.Mod": {"1.0.0": true, "2.0.0": true}}'
        enabled_path.write_bytes(original)
        session = self.session(enable_installed=['Other.Mod'])
        session.prepare()
        self.assertEqual(json.loads(enabled_path.read_text())['Other.Mod'], {'2.0.0': True})
        session.close()
        self.assertEqual(enabled_path.read_bytes(), original)

    def test_refuses_to_overwrite_unowned_mod(self):
        mod = write_mod(self.root / 'src' / 'My.Mod', 'My.Mod')
        session = self.session(mods=[mod])
        session.ensure_profile()
        write_mod(self.game / 'R2AresHarness' / 'mods' / 'My.Mod', 'My.Mod')
        with self.assertRaises(FileExistsError):
            session.prepare()
        session.close()
        self.assertTrue((self.game / 'R2AresHarness' / 'mods' / 'My.Mod' / 'mod.json').exists())

    def test_missing_bsp_rejected(self):
        build = self.root / 'build'
        build.mkdir()
        with self.assertRaises(FileNotFoundError):
            nh.map_files(build, 'mp_x')


class ResultTests(unittest.TestCase):
    def test_result_matches_contract_fields(self):
        report = {'map': 'mp_x', 'loaded': True, 'finished': True, 'checks': [{'name': 'view[0] captured', 'passed': True}],
                  'screenshots': ['view0.png'], 'errors': [], 'script_errors': []}
        result = nh.build_result(report, time.time(), 'tdm')
        schema = json.loads((Path(__file__).resolve().parents[1] / 'contracts' / 'result.schema.json').read_text())
        self.assertLessEqual(set(schema['required']), set(result))
        self.assertEqual(result['status'], 'success')
        report['errors'] = ['TRACE 0: expected Z in [0, 1], observed [5]']
        self.assertEqual(nh.build_result(report, time.time(), 'tdm')['status'], 'partial')

    def test_crash_dump_fails_result_and_is_listed(self):
        report = {'map': 'mp_x', 'loaded': True, 'finished': True, 'checks': [], 'screenshots': [],
                  'errors': [], 'script_errors': [], 'crash_dumps': ['crash/nsdump.dmp']}
        result = nh.build_result(report, time.time(), 'tdm')
        self.assertNotEqual(result['status'], 'success')
        self.assertIn({'name': 'no crash dumps', 'passed': False}, result['checks'])
        self.assertIn({'path': 'crash/nsdump.dmp', 'type': 'crash-dump'}, result['artifacts'])


if __name__ == '__main__':
    unittest.main()
