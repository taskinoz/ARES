import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import r1_harness


class R1HarnessTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.game = self.root / 'Titanfall'
        self.r1 = self.game / 'r1'
        self.app = self.root / 'R1Delta/app-3.0.4'
        self.maps = self.root / 'build'
        (self.game / 'vpk').mkdir(parents=True)
        self.r1.mkdir(parents=True)
        self.app.mkdir(parents=True)
        (self.app / 'Titanfall.exe').write_bytes(b'')
        (self.r1 / 'GameInfo.txt').write_text('"GameInfo" {}')
        self.maps.mkdir()
        (self.maps / 'mp_test.bsp').write_bytes(b'BSP')
        (self.maps / 'mp_test_spawn.ent').write_text('ENT')
        (self.maps / 'mp_test.bsp.0000.bsp_lump').write_bytes(b'LUMP')
        (self.maps / 'mp_test.map').write_text('SOURCE')
        (self.maps / 'other.bsp').write_bytes(b'OTHER')
        (self.r1 / 'addonlist.txt').write_text('"AddonList"\n{\n"UserMod" "1"\n}\n')

    def prepare(self, maps=True):
        return r1_harness.prepare(self.app, self.game, self.maps if maps else None, 'mp_test',
                                  ['models/containers/barrel.mdl'] if maps else None, run_id='a' * 32)

    def test_native_ain_initialization_flag_is_explicit_and_typed(self):
        session = {'app': str(self.app), 'game': str(self.game)}
        with patch.object(r1_harness.subprocess, 'Popen') as launch:
            r1_harness.launch(session, 12345)
            self.assertNotIn(r1_harness.AIN_BUILD_FLAG, launch.call_args.args[0])
            r1_harness.launch(dict(session, build_navigation=True), 12345)
            self.assertEqual(launch.call_args.args[0].count(r1_harness.AIN_BUILD_FLAG), 1)
            self.assertEqual(launch.call_args.kwargs['cwd'], self.game)
            launch.reset_mock()
            with self.assertRaises(ValueError):
                r1_harness.launch(dict(session, build_navigation='yes'), 12345)
            launch.assert_not_called()

    def test_staging_copies_only_the_level_and_cleanup_preserves_other_addons(self):
        session = self.prepare()
        addon = Path(session['addon'])
        staged = sorted(p.name for p in (addon / 'maps').iterdir())
        self.assertEqual(staged, ['mp_test.bsp', 'mp_test.bsp.0000.bsp_lump', 'mp_test_spawn.ent'])
        self.assertIn('"addonContent_Map" "1"', (addon / 'addoninfo.txt').read_text())
        hook = (addon / 'scripts/vscripts/test/myscript.nut').read_text()
        self.assertIn('PrecacheModel( "models/containers/barrel.mdl" )', hook)
        self.assertIn('"ARES.TF1Harness.' + 'a' * 32 + '" "1"', (self.r1 / 'addonlist.txt').read_text())
        r1_harness.cleanup(session)
        self.assertFalse(addon.exists())
        listing = (self.r1 / 'addonlist.txt').read_text()
        self.assertIn('"UserMod" "1"', listing)
        self.assertNotIn('ARES.TF1Harness', listing)

    def test_missing_declared_spawn_sidecar_fails_before_addon_mutation(self):
        from test_tf1_sidecars import write_bsp
        write_bsp(self.maps / 'mp_test.bsp')
        (self.maps / 'mp_test_spawn.ent').unlink()
        original = (self.r1 / 'addonlist.txt').read_bytes()
        with self.assertRaisesRegex(ValueError, 'mp_test_spawn.ent'):
            self.prepare()
        self.assertEqual((self.r1 / 'addonlist.txt').read_bytes(), original)
        self.assertFalse((self.r1 / 'addons').exists())

    def test_drop_model_files_are_staged_from_a_loose_tree(self):
        dump = self.root / 'assets_dump/models/containers'
        dump.mkdir(parents=True)
        for name in ('barrel.mdl', 'barrel.vvd', 'barrel.dx11.vtx', 'barrel.phy', 'barrel.txt', 'barrel_lid.mdl'):
            (dump / name).write_bytes(b'x')
        session = r1_harness.prepare(self.app, self.game, self.maps, 'mp_test', [], run_id='a' * 32,
                                     model_source=self.root / 'assets_dump')
        addon = Path(session['addon'])
        staged = sorted(p.name for p in (addon / 'models/containers').iterdir())
        self.assertEqual(staged, ['barrel.dx11.vtx', 'barrel.mdl', 'barrel.phy', 'barrel.vvd'])
        r1_harness.cleanup(session)
        self.assertFalse(addon.exists())
        with self.assertRaisesRegex(ValueError, 'crate.mdl is not in'):
            r1_harness.prepare(self.app, self.game, self.maps, 'mp_test', ['models/containers/crate.mdl'],
                               run_id='b' * 32, model_source=self.root / 'assets_dump')
        self.assertFalse((self.r1 / 'addons' / ('ARES.TF1Harness.' + 'b' * 32)).exists())

    def test_material_dependencies_are_staged_and_removed(self):
        source = self.root / 'assets'
        material = source / 'materials/water/test.vmt'
        material.parent.mkdir(parents=True)
        material.write_text('Water {}')
        material.with_suffix('.vtf').write_bytes(b'texture')
        session = r1_harness.prepare(self.app, self.game, self.maps, 'mp_test',
                                     material_source=source)
        addon = Path(session['addon'])
        self.assertEqual((addon / 'materials/water/test.vmt').read_text(), 'Water {}')
        self.assertEqual((addon / 'materials/water/test.vtf').read_bytes(), b'texture')
        r1_harness.cleanup(session)
        self.assertFalse(addon.exists())

    def test_package_models_are_staged_with_materials(self):
        source = self.root / 'package'
        (source / 'materials/mrvn').mkdir(parents=True)
        (source / 'materials/mrvn/crate.vmt').write_text('VertexLitGeneric {}')
        (source / 'models/mrvn').mkdir(parents=True)
        for part in ('mdl', 'vvd', 'dx11.vtx', 'phy'):
            (source / f'models/mrvn/crate.{part}').write_bytes(part.encode())
        staged = sorted(relative.as_posix() for _, relative in r1_harness.material_files(source))
        self.assertEqual(staged, ['materials/mrvn/crate.vmt', 'models/mrvn/crate.dx11.vtx', 'models/mrvn/crate.mdl',
                                  'models/mrvn/crate.phy', 'models/mrvn/crate.vvd'])
        (source / 'shaders/fxc').mkdir(parents=True)
        (source / 'shaders/fxc/a_ps40.vcs').write_bytes(b'x')
        self.assertIn('shaders/fxc/a_ps40.vcs', [r.as_posix() for _, r in r1_harness.material_files(source)])
        (source / 'models/mrvn/run.nut').write_text('script')
        with self.assertRaisesRegex(ValueError, 'unsupported material file'):
            r1_harness.material_files(source)

    def test_material_tree_rejects_scripts_before_staging(self):
        source = self.root / 'assets'
        (source / 'materials').mkdir(parents=True)
        (source / 'materials/unexpected.nut').write_text('script')
        before = (self.r1 / 'addonlist.txt').read_bytes()
        with self.assertRaisesRegex(ValueError, 'unsupported material file'):
            r1_harness.prepare(self.app, self.game, self.maps, 'mp_test', material_source=source)
        self.assertEqual((self.r1 / 'addonlist.txt').read_bytes(), before)
        self.assertFalse((self.r1 / 'addons').exists())
        (source / 'materials/unexpected.nut').unlink()
        with self.assertRaisesRegex(ValueError, 'empty'):
            r1_harness.material_files(source)

    def test_cleanup_accepts_the_games_tab_indented_listing(self):
        session = self.prepare()
        name = Path(session['addon']).name
        (self.r1 / 'addonlist.txt').write_text(f'"AddonList"\n{{\n\t"UserMod"\t\t"1"\n\t"{name}"\t\t"1"\n}}\n')
        r1_harness.cleanup(session)
        self.assertEqual((self.r1 / 'addonlist.txt').read_text(), '"AddonList"\n{\n\t"UserMod"\t\t"1"\n}\n')

    def test_existing_precache_hook_is_not_shadowed(self):
        other = self.r1 / 'addons/UserMod/scripts/vscripts/test/myscript.nut'
        other.parent.mkdir(parents=True)
        other.write_text('// user script')
        with self.assertRaises(ValueError):
            self.prepare()
        self.assertFalse((self.r1 / 'addons' / ('ARES.TF1Harness.' + 'a' * 32)).exists())

    def test_retail_map_with_drops_stages_only_the_precache_hook(self):
        session = r1_harness.prepare(self.app, self.game, None, 'mp_test', [], run_id='b' * 32)
        addon = Path(session['addon'])
        self.assertFalse((addon / 'maps').exists())
        self.assertIn(r1_harness.DEFAULT_MODEL, (addon / 'scripts/vscripts/test/myscript.nut').read_text())
        self.assertIn('"addonContent_Map" "0"', (addon / 'addoninfo.txt').read_text())
        r1_harness.cleanup(session)
        self.assertFalse(addon.exists())

    def test_retail_map_stages_nothing(self):
        session = self.prepare(maps=False)
        self.assertIsNone(session['addon'])
        self.assertFalse((self.r1 / 'addons').exists())
        r1_harness.cleanup(session)
        self.assertEqual((self.r1 / 'addonlist.txt').read_text(), '"AddonList"\n{\n"UserMod" "1"\n}\n')

    def test_changed_addon_prevents_cleanup(self):
        session = self.prepare()
        (Path(session['addon']) / 'addoninfo.txt').write_text('user changes')
        with self.assertRaises(ValueError):
            r1_harness.cleanup(session)
        self.assertTrue(Path(session['addon']).exists())

    def test_unsupported_addon_list_is_not_rewritten(self):
        (self.r1 / 'addonlist.txt').write_text('"AddonList" { "Nested" { } }')
        with self.assertRaises(ValueError):
            self.prepare()
        self.assertFalse((self.r1 / 'addons').exists())

    def test_cubemap_balls(self):
        checks = r1_harness.validate_checks({'views': [[0, 0, 0, 10, 90]], 'cubemap_balls': True})
        self.assertTrue(checks['cubemap_balls'])
        self.assertFalse(r1_harness.validate_checks({})['cubemap_balls'])
        for bad in ({'cubemap_balls': True}, {'views': [[0, 0, 0, 0, 0]], 'cubemap_balls': 1}):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                r1_harness.validate_checks(bad)
        script = r1_harness.balls_script(2, [0, 0, 0, 15, 90])
        self.assertIn('b.kv.model = "models/dev/envballs.mdl"', script)
        self.assertIn('SetAngles( Vector( 15.0, 90.0, 0 ) )', script)
        self.assertIn('"[ARES] BALLS 2 valid="', script)
        self.assertIn('::ARES_Balls <- b\n}', script)  # newslot needs a line break before the brace

    def test_check_validation_matches_tfo_schema(self):
        checks = r1_harness.validate_checks({
            'traces': [[0, 0, 10, 0, 0, 0]], 'hulls': [[0, 0, 10, 0, 0, 0, -8, -8, 0, 8, 8, 72]],
            'drops': [[0, 0, 10]], 'drop_models': ['models/containers/barrel.mdl'], 'drop_wait': 2,
            'drop_samples': True, 'expect': {'trace_z': [[0, -1, 1]]}})
        self.assertTrue(checks['drop_samples'])
        for bad in ({'hulls': [[0, 0, 0, 0, 0, 0, 8, 0, 0, -8, 0, 0]]},
                    {'drops': [[0, 0, 0]], 'drop_models': ['../x.mdl']},
                    {'drop_wait': 0}, {'traces': [[0, 0, float('nan'), 0, 0, 0]]},
                    {'expect': {'trace_z': [[0, 2, 1]]}}):
            with self.assertRaises(ValueError):
                r1_harness.validate_checks(bad)

    def test_trace_script_matches_tfo_event_format(self):
        script = r1_harness.trace_script([[1, 2, 3, 4, 5, 6, -1, -1, -1, 1, 1, 1]], 7, True)
        self.assertIn('TraceHull( Vector( 1.0000, 2.0000, 3.0000 )', script)
        self.assertIn('"[ARES] HULL 7 fraction=" + r.fraction + " end=" + r.endPos.z', script)
        self.assertIn('TRACE_COLLISION_GROUP_NONE );', script)

    def test_trace_masks_select_constants_per_batch(self):
        rows = [[0, 0, 10, 0, 0, 0]] * 2
        script = r1_harness.trace_script(rows, 120, False, ['shot', 'water'])
        self.assertIn('TRACE_MASK_SHOT,', script)
        self.assertIn('TRACE_MASK_WATER,', script)
        self.assertIn('TRACE 120', script)
        self.assertIn('TRACE 121', script)
        with self.assertRaises(ValueError):
            r1_harness.validate_checks({'traces': rows, 'trace_masks': ['shot']})
        with self.assertRaises(ValueError):
            r1_harness.trace_script(rows, 0, False, ['water', 'bad'])

    def test_sequential_drops_keep_indices_and_destroy_before_next_spawn(self):
        calls = []
        class FakeControl:
            def squirrel(self, script):
                if 'CreateEntity' in script:
                    calls.append('spawn')
                    return ['SPAWNED 0 valid=true']
                if 'p.Destroy()' in script:
                    calls.append('destroy')
                    return []
                calls.append('sample')
                return ['DROP 0 z=0.5']
        checks = r1_harness.validate_checks({'drops': [[0, 0, 32], [128, 0, 32]],
                                            'drop_sequential': True, 'drop_wait': 1})
        events = []
        with patch('r1_harness.time.sleep'):
            r1_harness.run_checks(FakeControl(), checks, 0, self.root, events, [])
        self.assertEqual(calls, ['spawn', 'sample', 'destroy', 'spawn', 'sample', 'destroy'])
        self.assertEqual(events, ['SPAWNED 0 valid=true', 'DROP 0 z=0.5',
                                  'SPAWNED 1 valid=true', 'DROP 1 z=0.5'])
        with self.assertRaises(ValueError):
            r1_harness.validate_checks({'drop_sequential': 'true'})

    def test_view_hold_is_cancelled_on_success_and_capture_failure(self):
        for capture_ok in ('printwindow', None):
            scripts = []
            commands = []
            class FakeControl:
                def squirrel(self, script, context='server'):
                    scripts.append(script)
                    return ['VIEW 0 origin=(vector : (0, 0, 128))'] if 'printl' in script else []
                def console(self, command):
                    commands.append(command)
            checks = r1_harness.validate_checks({'views': [[0, 0, 128, 0, 90]]})
            shots = []
            methods = {}
            with patch('r1_harness.time.sleep'), patch('r1_harness.capture_window', return_value=capture_ok) as grab:
                if capture_ok:
                    r1_harness.run_checks(FakeControl(), checks, 0, self.root, [], shots, capture_methods=methods)
                    self.assertEqual(methods, {'0': 'printwindow'})
                    self.assertTrue(grab.call_args.kwargs['print_first'])
                else:
                    with self.assertRaisesRegex(RuntimeError, 'screenshot capture failed'):
                        r1_harness.run_checks(FakeControl(), checks, 0, self.root, [], shots)
            self.assertEqual(commands, ['unpause nomsg', 'sv_cheats 1', 'noclip', 'con_drawnotify 0',
                                        'con_drawnotify 1', 'noclip'])
            self.assertEqual(len(shots), int(bool(capture_ok)))
            self.assertIn('::ARES_ViewToken = ""', scripts[-1])
            self.assertEqual(sum('thread ARES_HoldView' in s for s in scripts), 1)

    def test_addon_list_keeps_its_line_endings(self):
        listing = self.root / 'addonlist.txt'
        for ending in (b'\n', b'\r\n'):
            listing.write_bytes(b'"AddonList"' + ending + b'{' + ending + b'}' + ending)
            r1_harness.write_listing(listing, '"AddonList"\n{\n\t"MRVN.Test"\t"1"\n}\n')
            data = listing.read_bytes()
            self.assertEqual(data.count(ending), 4)
            self.assertEqual(data.replace(b'\r\n', b'\n').count(b'\n'), 4)
            self.assertFalse(data.startswith(b'\xef\xbb\xbf'))

    def test_blank_frames_are_refused(self):
        from PIL import Image
        import tfo_harness
        self.assertTrue(tfo_harness.image_is_blank(Image.new('RGB', (64, 64), (255, 255, 255))))
        self.assertTrue(tfo_harness.image_is_blank(Image.new('RGB', (64, 64), (0, 0, 0))))
        frame = Image.new('RGB', (64, 64), (40, 60, 80))
        frame.paste((200, 180, 160), (0, 0, 32, 64))
        self.assertFalse(tfo_harness.image_is_blank(frame))

    def test_capture_window_order_and_covered_screen(self):
        import tfo_harness
        path = self.root / 'view.png'
        with patch('tfo_harness.game_window', return_value=None):
            self.assertIsNone(tfo_harness.capture_window(1, path, print_first=True))
        with patch('tfo_harness.game_window', return_value=(5, 640, 480)), \
                patch('tfo_harness.print_window', return_value=True) as printed:
            self.assertEqual(tfo_harness.capture_window(1, path, print_first=True), 'printwindow')
            printed.assert_called_once_with(5, 640, 480, path)
        fake_user32 = unittest.mock.MagicMock()
        with patch('tfo_harness.game_window', return_value=(5, 640, 480)), \
                patch('tfo_harness.print_window', return_value=False), \
                patch('tfo_harness.window_on_top', return_value=False), \
                patch('tfo_harness.time.sleep'), \
                patch.object(tfo_harness.ctypes, 'windll', unittest.mock.MagicMock(user32=fake_user32)), \
                patch('PIL.ImageGrab.grab') as grab:
            self.assertIsNone(tfo_harness.capture_window(1, path, print_first=True))
            grab.assert_not_called()
            # The window is never left topmost.
            self.assertEqual(fake_user32.SetWindowPos.call_args.args[1], -2)

    def test_engine_capture_uses_the_bare_numbered_screenshot(self):
        from PIL import Image
        folder = self.root / 'Screenshots'
        folder.mkdir()
        Image.new('RGB', (8, 8), (9, 9, 9)).save(folder / 'mp_box0000.tga')  # an older capture
        commands = []
        class FakeControl:
            def console(self, command):
                commands.append(command)
                Image.new('RGB', (16, 8), (200, 10, 10)).save(folder / 'mp_box0001.tga')
        out = self.root / 'view_0.png'
        with patch('r1_harness.time.sleep'):
            self.assertTrue(r1_harness.engine_capture(FakeControl(), folder, out, owned=True))
        # 'screenshot <name>' crashes R1Delta 5.0.10; only the bare command may be sent.
        self.assertEqual(commands, ['screenshot'])
        with Image.open(out) as frame:
            self.assertEqual((frame.size, frame.getpixel((0, 0))), ((16, 8), (200, 10, 10)))
        self.assertFalse((folder / 'mp_box0001.tga').exists())
        self.assertTrue((folder / 'mp_box0000.tga').exists())

    def test_engine_capture_keeps_files_it_does_not_own_and_times_out(self):
        from PIL import Image
        folder = self.root / 'Screenshots'
        folder.mkdir()
        class Writes:
            def console(self, command):
                Image.new('RGB', (4, 4)).save(folder / 'mp_box0000.tga')
        with patch('r1_harness.time.sleep'):
            self.assertTrue(r1_harness.engine_capture(Writes(), folder, self.root / 'a.png', owned=False))
        self.assertTrue((folder / 'mp_box0000.tga').exists())
        class Silent:
            def console(self, command):
                pass
        clock = iter(range(0, 100, 1))
        with patch('r1_harness.time.sleep'), patch('r1_harness.time.monotonic', lambda: next(clock)):
            self.assertFalse(r1_harness.engine_capture(Silent(), folder, self.root / 'b.png', timeout=3))

    def test_userdir_launch_and_screenshot_folder(self):
        session = {'app': str(self.root), 'game': str(self.root), 'map': 'mp_box', 'userdir': str(self.root / 'u')}
        with patch('r1_harness.subprocess.Popen') as popen:
            r1_harness.launch(session, 1234)
        command = popen.call_args[0][0]
        self.assertEqual(command[1:3], ['-r1delta_userdir', str(self.root / 'u')])
        self.assertEqual(r1_harness.screenshot_dir(session), self.root / 'u' / 'Respawn' / 'R1Delta' / 'Screenshots')
        with patch.dict(r1_harness.os.environ, {'USERPROFILE': str(self.root)}):
            self.assertEqual(r1_harness.screenshot_dir({'map': 'x'}),
                             self.root / 'Saved Games' / 'Respawn' / 'R1Delta' / 'Screenshots')

    def test_find_app_prefers_current_and_crash_reports_are_found(self):
        app = self.root / 'R1Delta' / 'current'
        (app / 'r1delta').mkdir(parents=True)
        (app / 'r1delta' / 'GameInfo.txt').write_text('x')
        with patch.dict(r1_harness.os.environ, {'LOCALAPPDATA': str(self.root)}):
            self.assertEqual(r1_harness.find_app(), app)
        (app / 'crashes').mkdir()
        self.assertIsNone(r1_harness.newest_crash_report(app, 0))
        (app / 'crashes' / 'r1delta_crash_1_2.log').write_text('header\nSUMMARY: version=v5 fault=engine+0x1\n')
        crash = r1_harness.newest_crash_report(app, 0)
        self.assertEqual(crash['summary'], 'SUMMARY: version=v5 fault=engine+0x1')
        self.assertIsNone(r1_harness.newest_crash_report(app, 4e9))


if __name__ == '__main__':
    unittest.main()
