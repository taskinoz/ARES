import json
import os
from contextlib import contextmanager
from pathlib import Path
import shutil
import subprocess
import tempfile
import time
import unittest
from unittest.mock import patch

from tfo_harness import SCRIPT, MOD, main, saved_enabled_mods, CrashHandlers, game_crashed, target_map_loaded, target_map_started, write_mod, expectation_errors, height_expectations, screenshot_results, view_errors, map_source


@contextmanager
def process_directory():
    temporary = tempfile.TemporaryDirectory()
    try:
        yield temporary.name
    finally:
        # Windows can retain an executable image lock briefly after all process
        # handles close (including filter-driver work). Retry cleanup, but keep
        # a bounded failure rather than ignoring leaked processes or files.
        deadline = time.monotonic() + 5
        while True:
            try:
                temporary.cleanup()
                break
            except OSError:
                if time.monotonic() >= deadline:
                    raise
                time.sleep(0.05)


def close_process(process):
    if process.poll() is None:
        process.terminate()
    process.wait(timeout=5)
    # CPython retains the Windows process handle until Popen is collected. Close
    # it before TemporaryDirectory removes the executable's image section.
    process._handle.Close()


class MaterialTreeTests(unittest.TestCase):
    def test_package_models_are_installed_with_materials(self):
        from tfo_harness import material_tree
        with tempfile.TemporaryDirectory() as temp:
            source = Path(temp)
            (source / 'materials/mrvn').mkdir(parents=True)
            (source / 'materials/mrvn/crate.vmt').write_text('VertexLitGeneric {}')
            found = [r.as_posix() for _, r in material_tree(source)]
            self.assertEqual(found, ['materials/mrvn/crate.vmt'])
            (source / 'models/mrvn').mkdir(parents=True)
            for part in ('mdl', 'vvd', 'dx11.vtx'):
                (source / f'models/mrvn/crate.{part}').write_bytes(b'x')
            found = [r.as_posix() for _, r in material_tree(source)]
            self.assertEqual(found, ['materials/mrvn/crate.vmt', 'models/mrvn/crate.dx11.vtx',
                                     'models/mrvn/crate.mdl', 'models/mrvn/crate.vvd'])
            (source / 'resource/overviews').mkdir(parents=True)
            (source / 'resource/overviews/mp_x.txt').write_text('"mp_x" {}')
            self.assertIn('resource/overviews/mp_x.txt', [r.as_posix() for _, r in material_tree(source)])
            (source / 'models/mrvn/crate.nut').write_text('script')
            with self.assertRaisesRegex(ValueError, 'unsupported material file'):
                material_tree(source)


class ShaderInstallTests(unittest.TestCase):
    def test_shaders_go_to_the_platform_folder_and_are_removed(self):
        from tfo_harness import install_shaders, material_tree, remove_shaders
        with tempfile.TemporaryDirectory() as temp:
            game, source = Path(temp) / 'game', Path(temp) / 'source'
            (game / 'Mods').mkdir(parents=True)
            (game / 'Data').mkdir()
            (source / 'materials').mkdir(parents=True)
            (source / 'materials/a.vmt').write_text('screenspace_general {}')
            (source / 'shaders/fxc').mkdir(parents=True)
            (source / 'shaders/fxc/a_ps40.vcs').write_bytes(b'x')
            files = [item for item in material_tree(source) if item[1].parts[0] == 'shaders']
            self.assertEqual(len(files), 1)
            install_shaders(game, files)
            target = game / 'Data/platform/shaders/fxc/a_ps40.vcs'
            self.assertEqual(target.read_bytes(), b'x')
            install_shaders(game, files)  # a killed run is cleaned up first
            remove_shaders(game)
            self.assertFalse((game / 'Data/platform').exists())
            self.assertTrue((game / 'Data').is_dir())
            target.parent.mkdir(parents=True)
            target.write_bytes(b'theirs')
            with self.assertRaisesRegex(ValueError, 'exists'):
                install_shaders(game, files)
            remove_shaders(game)
            self.assertEqual(target.read_bytes(), b'theirs')


class TfoHarnessTests(unittest.TestCase):
    def test_map_source_accepts_maps_folder(self):
        with tempfile.TemporaryDirectory() as folder:
            maps = Path(folder) / 'maps'
            maps.mkdir()
            (maps / 'mp_probe.bsp').write_bytes(b'')
            self.assertEqual(map_source(maps, 'mp_probe'), maps)

    def test_map_source_accepts_build_root(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            maps = root / 'maps'
            maps.mkdir()
            (maps / 'mp_probe.bsp').write_bytes(b'')
            self.assertEqual(map_source(root, 'mp_probe'), maps)

    def test_map_source_rejects_nested_wrong_map_before_mod_install(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            maps = root / 'maps'
            maps.mkdir()
            (maps / 'mp_other.bsp').write_bytes(b'')
            with self.assertRaisesRegex(ValueError, 'missing compiled map'):
                map_source(root, 'mp_probe')

    def test_missing_entity_sidecar_fails_before_mod_install(self):
        from test_tf1_sidecars import write_bsp
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            maps = root / 'maps'
            maps.mkdir()
            write_bsp(maps / 'mp_probe.bsp')
            with self.assertRaisesRegex(ValueError, 'mp_probe_spawn.ent'):
                write_mod(root / 'game', maps, {})
            self.assertFalse((root / 'game/Mods' / MOD).exists())

    def test_internal_capture_requires_owned_fresh_decodable_image(self):
        from PIL import Image
        from tfo_harness import collect_internal_capture
        with tempfile.TemporaryDirectory() as folder:
            game = Path(folder)
            screenshots = game/'Data/screenshots'
            screenshots.mkdir(parents=True)
            name = 'ares_' + 'a' * 32 + '_0'
            source = screenshots/(name + '.jpg')
            target = game/'view.png'
            source.write_bytes(b'incomplete')
            self.assertFalse(collect_internal_capture(game, name, target, 0))
            Image.new('RGB', (16, 16), 'red').save(source)
            self.assertFalse(collect_internal_capture(game, name, target, time.time_ns() + 10**9))
            self.assertTrue(source.exists())
            self.assertTrue(collect_internal_capture(game, name, target, 0))
            self.assertFalse(source.exists())
            with Image.open(target) as frame:
                self.assertEqual(frame.size, (16, 16))
            with self.assertRaises(ValueError):
                collect_internal_capture(game, '../user-image', target, 0)

    def test_old_output_images_cannot_satisfy_a_failed_capture(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root / 'view0.png').write_bytes(b'old')
            (root / 'view99.png').write_bytes(b'old')
            shots, errors = screenshot_results(root, 2, set())
            self.assertEqual(shots, [])
            self.assertEqual(len(errors), 2)
            shots, errors = screenshot_results(root, 2, {'0', '1'})
            self.assertEqual([p.name for p in shots], ['view0.png'])
            self.assertEqual(len(errors), 1)  # view1 has no file despite a claimed capture
            self.assertEqual(screenshot_results(root, 0, set()), ([], []))

    def test_missing_or_drifting_view_pose_cannot_pass(self):
        view = [[0, 0, 128, 0, 90]]
        valid = 'VIEW 0 origin=(vector : (0, 0, 127.6)) eye=(vector : (0, 0, 187.6)) alive=true'
        self.assertEqual(view_errors([valid], view), [])
        for event in (valid.replace('alive=true', 'alive=false'), valid.replace(' alive=true', ''),
                      valid.replace('187.6', 'nan')):
            self.assertTrue(view_errors([event], view))
        for events in ([], ['VIEW 0'], [valid, valid], [valid.replace('127.6', '0.0')],
                       [valid.replace('127.6', 'nan')]):
            self.assertTrue(view_errors(events, view))

    def test_failed_launch_restores_enabled_mod_bytes(self):
        with process_directory() as folder:
            root = Path(folder)
            game = root/'game'
            maps = root/'maps'
            maps.mkdir()
            from test_tf1_sidecars import write_bsp
            write_bsp(maps/'mp_test.bsp', declaration=b'')
            base = game/'Mods/TFORevive.Core/mod/scripts/vscripts'
            base.mkdir(parents=True)
            (base/'_mapspawn.nut').write_text('// base')
            enabled = game/'Mods/enabledmods.json'
            original = b'\xef\xbb\xbf{ "existing": true }\n'
            enabled.write_bytes(original)
            arguments = ['tfo_harness','--game',str(game),'--maps',str(maps),
                         '--map','mp_test','--output',str(root/'output')]
            with patch('sys.argv',arguments), patch('tfo_harness.subprocess.Popen',side_effect=OSError('test launch failure')):
                self.assertEqual(main(),1)
            report = json.loads((root/'output'/'report.json').read_text(encoding='utf-8'))
            self.assertIn('OSError: test launch failure',report['errors'][0])
            self.assertEqual(enabled.read_bytes(),original)
            self.assertFalse((game/'Mods'/MOD).exists())

    def test_geometry_sweeps_ignore_the_harness_player(self):
        calls = [line for line in SCRIPT.splitlines() if 'local result = Trace' in line]
        self.assertEqual(len(calls),2)
        self.assertTrue(all(', player, mask,' in line for line in calls))
        self.assertIn('ARES_TraceMasks[i] : TRACE_MASK_PLAYERSOLID', SCRIPT)
        self.assertIn('ARES_HullMasks[i] : TRACE_MASK_PLAYERSOLID', SCRIPT)

    def test_trace_masks_are_allowlisted_and_match_rows(self):
        from tfo_harness import validate_masks
        self.assertEqual(validate_masks([], 2, 'test'), [])
        self.assertEqual(validate_masks(['shot', 'water'], 2, 'test'), ['shot', 'water'])
        self.assertEqual(validate_masks(['shot', 0x4404031], 2, 'test'), ['shot', 0x4404031])
        from tfo_harness import mask_token
        self.assertEqual([mask_token(m) for m in ('shot', 0x4404031)], ['TRACE_MASK_SHOT', '71319601'])
        for values in (None, 'shot', ['solid'], ['shot', None], ['shot', 0], ['shot', -1], ['shot', True],
                       ['shot', 1 << 32], ['shot', 1.5], ['shot', 'unknown'], ['shot', 'water);evil()']):
            with self.assertRaises(ValueError):
                validate_masks(values, 2, 'test')

    def test_lobby_loading_does_not_count_as_target(self):
        text = ('Raw command line: +map mp_test\n'
                'UICodeCallback_LevelLoadingStarted: mp_lobby_02\n'
                'UICodeCallback_LevelLoadingFinished: mp_lobby_02 (error: false)\n')
        self.assertFalse(target_map_started(text, 'mp_test'))
        self.assertFalse(target_map_loaded(text, 'mp_test'))
        text += 'UICodeCallback_LevelLoadingStarted: mp_test\n'
        self.assertTrue(target_map_started(text, 'mp_test'))
        self.assertFalse(target_map_loaded(text, 'mp_test'))
        text += 'UICodeCallback_LevelLoadingFinished: mp_test (error: false) [1 seconds]\n'
        self.assertTrue(target_map_loaded(text, 'mp_test'))
        self.assertFalse(target_map_started(text, 'mp_tes'))

    def test_expectations_detect_missed_collision(self):
        events = ['TRACE 0 fraction=0.999756 end=0.03125 solid=false', 'DROP 0 z=65.3125', 'DONE']
        expected = {'trace_z': [[0, 63.9, 64.1]], 'drop_z': [[0, 65, 66]]}
        errors = expectation_errors(events, expected)
        self.assertEqual(len(errors), 1)
        self.assertIn('TRACE 0', errors[0])
        events[0] = 'TRACE 0 fraction=0.499756 end=64.0313 solid=false'
        self.assertEqual(expectation_errors(events, expected), [])
        self.assertTrue(expectation_errors(['DROP 0 z=gone'], {'drop_z': [[0, 65, 66]]}))
        self.assertTrue(expectation_errors(['DROP 0 z=nan'], {'drop_z': [[0, 65, 66]]}))
        self.assertTrue(expectation_errors([], {'drop_z': [[0, 65, 66]]}))

    def test_expectations_reject_invalid_ranges(self):
        for expect in ({'unknown': []}, {'trace_z': [[0, 5, 4]]}, {'drop_z': [[-1, 0, 1]]},
                       {'drop_z': [[0, 0, float('inf')]]}, {'drop_z': [[True, 0, 1]]}):
            with self.assertRaises(ValueError):
                height_expectations(expect)

    def test_hull_expectations_detect_wrong_contact(self):
        expected = {'hull_z': [[0, 57.9, 58.1]]}
        self.assertEqual(expectation_errors(['HULL 0 fraction=0.5 end=58.03125 solid=false'], expected), [])
        self.assertTrue(expectation_errors(['HULL 0 fraction=1 end=-32 solid=false'], expected))
        self.assertTrue(expectation_errors([], expected))

    def test_hull_rows_are_validated_before_mod_install(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            for hulls in (None, [[0]*11], [[0]*11+[float('nan')]], [[0]*6+[1,0,0,0,0,0]]):
                with self.assertRaises(ValueError):
                    write_mod(root/'game', root/'maps', {'hulls': hulls})
                self.assertFalse((root/'game').exists())

    def test_named_screenshot_command_is_refused(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            for command in ('screenshot ares_x', 'jpeg view 95', 'quit'):
                with self.assertRaises(ValueError):
                    write_mod(root/'game', root/'maps', {'engine_screenshot_command': command})
            self.assertFalse((root/'game').exists())

    def test_script_requests_the_bare_screenshot_command(self):
        self.assertEqual(SCRIPT.count('ClientCommand( player, "%ENGINE_SCREENSHOT_COMMAND%" )'), 2)
        self.assertNotIn('"screenshot %CAPTURE_TOKEN%', SCRIPT)

    def test_crash_after_done_still_closes_handler(self):
        self.assertTrue(game_crashed('[ARES] DONE', 1))
        self.assertTrue(game_crashed('A CRASH HAS BEEN CAPTURED', None))
        self.assertFalse(game_crashed('[ARES] DONE', 0))
        self.assertFalse(game_crashed('', None))

    def test_startup_stack_overflow_is_retried(self):
        from tfo_harness import retry_launch, STACK_OVERFLOW
        startup = 'A CRASH HAS BEEN CAPTURED!\nSCRIPT ERROR: [UI] _utility_ui'
        self.assertTrue(retry_launch(startup, 'mp_x', STACK_OVERFLOW))
        self.assertFalse(retry_launch(startup, 'mp_x', 1))
        self.assertTrue(retry_launch('', 'mp_x', 0))
        self.assertFalse(retry_launch('UICodeCallback_LevelLoadingStarted: mp_x', 'mp_x', STACK_OVERFLOW))

    def test_drop_models_and_observation_duration(self):
        with process_directory() as folder:
            root = Path(folder)
            maps = root/'maps'
            maps.mkdir()
            base = root/'game/Mods/TFORevive.Core/mod/scripts/vscripts'
            base.mkdir(parents=True)
            (base/'_mapspawn.nut').write_text('// base')
            model = 'models/containers/barrel.mdl'
            mod = write_mod(root/'game', maps, {'drops':[[0,0,32]],'drop_models':[model],'drop_wait':8})
            script = (mod/'mod/scripts/vscripts/ares_tf1_harness.nut').read_text()
            self.assertIn('::ARES_DropModels <- ["'+model+'"]',script)
            self.assertIn('::ARES_DropWait <- 8.0',script)
            self.assertEqual(script.count('wait ARES_DropWait'),2)
            self.assertIn('if ( !ARES_DropModels.len() ) prop.SetModel',script)

    def test_freecam_views_place_the_camera_not_the_player(self):
        with process_directory() as folder:
            root = Path(folder)
            maps = root/'maps'
            maps.mkdir()
            base = root/'game/Mods/TFORevive.Core/mod/scripts/vscripts'
            base.mkdir(parents=True)
            (base/'_mapspawn.nut').write_text('// base')
            mod = write_mod(root/'game', maps, {'views': [[1500, 0, 800, 20, 180]], 'freecam': True})
            script = (mod/'mod/scripts/vscripts/ares_tf1_harness.nut').read_text()
            self.assertIn('::ARES_Freecam <- true', script)
            self.assertIn('"freecam_setpos " + v[0]', script)
            self.assertIn('ClientCommand( player, "freecam_disable" )', script)
            shutil.rmtree(mod)
            with self.assertRaises(ValueError):
                write_mod(root/'game', maps, {'views': [[0, 0, 0, 0, 0]], 'freecam': 'yes'})
        event = 'VIEW 0 freecam=true pose=1500,0,800,20,180'
        self.assertEqual(view_errors([event], [[1500, 0, 800, 20, 180]]), [])
        self.assertTrue(view_errors([event, event], [[1500, 0, 800, 20, 180]]))

    def test_invalid_drop_probe_configuration_is_rejected_before_install(self):
        with process_directory() as folder:
            root = Path(folder)
            invalid = ({'drop_models':['models/a.mdl']},
                       {'drops':[[0,0,0]],'drop_velocities':[[1,2]]},
                       {'drops':[[0,0,0]],'drop_angles':[[0,0,0],[0,0,0]]},
                       {'drops':[[0,0,0]],'drop_models':['models/../secret.mdl']},
                       {'drops':[[0,0,0]],'drop_models':['models/a.mdl"; quit']},
                       {'drop_wait':0},{'drop_wait':float('nan')},{'drop_wait':True})
            for checks in invalid:
                with self.assertRaises(ValueError):
                    write_mod(root/'game',root/'maps',checks)
                self.assertFalse((root/'game/Mods'/MOD).exists())

    def test_the_maps_own_level_scripts_are_installed(self):
        import tfo_harness
        from unittest import mock
        with process_directory() as folder:
            root = Path(folder)
            maps = root / 'mod/maps'
            maps.mkdir(parents=True)
            (maps / 'mp_x.bsp').write_bytes(b'')
            levels = root / 'mod/scripts/vscripts/client/levels'
            levels.mkdir(parents=True)
            (levels / 'cl_mp_x.nut').write_text('// client')
            (levels / 'cl_mp_other.nut').write_text('// another map')
            base = root / 'game/Mods/TFORevive.Core/mod/scripts/vscripts'
            base.mkdir(parents=True)
            (base / '_mapspawn.nut').write_text('// base')
            with mock.patch.object(tfo_harness, 'require_entity_sidecars'), mock.patch.object(tfo_harness, 'navigation_graph'):
                mod = write_mod(root / 'game', maps, {})
            scripts = mod / 'mod/scripts/vscripts'
            self.assertEqual((scripts / 'client/levels/cl_mp_x.nut').read_text(), '// client')
            self.assertFalse((scripts / 'client/levels/cl_mp_other.nut').exists())
            self.assertFalse((scripts / 'mp/mp_x.nut').exists())

    def test_sequential_drops_are_opt_in(self):
        with process_directory() as folder:
            root = Path(folder)
            maps = root / 'maps'
            maps.mkdir()
            base = root / 'game/Mods/TFORevive.Core/mod/scripts/vscripts'
            base.mkdir(parents=True)
            (base / '_mapspawn.nut').write_text('// base')
            for enabled in (False, True):
                mod = write_mod(root / 'game', maps, {'drop_sequential': enabled, 'drops': [[1, 2, 3]]})
                script = (mod / 'mod/scripts/vscripts/ares_tf1_harness.nut').read_text()
                self.assertIn('::ARES_DropSequential <- ' + str(enabled).lower(), script)
                self.assertIn('::ARES_Drops <- [[1.000, 2.000, 3.000]]', script)
                self.assertNotIn('%DROP_SEQUENTIAL%', script)
                shutil.rmtree(mod)

    @unittest.skipUnless(os.name == 'nt', 'Windows process APIs')
    def test_replacement_handler_and_normal_exit(self):
        with process_directory() as folder:
            game = Path(folder)
            (game / 'Bin').mkdir()
            executable = game / 'Bin/crashpad_handler.exe'
            shutil.copyfile(Path(os.environ['SystemRoot']) / 'System32/cmd.exe', executable)
            processes = []
            tracker = CrashHandlers(os.getpid(), game)
            try:
                for _ in range(2):
                    process = subprocess.Popen([str(executable), '/c', 'for /L %i in (1,0,2) do @ver >nul'],
                                               creationflags=subprocess.CREATE_NO_WINDOW)
                    processes.append(process)
                    for _ in range(20):
                        tracker.capture()
                        if process.pid in tracker.handles:
                            break
                        time.sleep(0.1)
                    self.assertIn(process.pid, tracker.handles)
                tracker.close(False)
                self.assertTrue(all(process.poll() is None for process in processes))
                tracker.capture()
                tracker.close(True)
                for process in processes:
                    process.wait(timeout=5)
            finally:
                tracker.close(False)
                for process in processes:
                    close_process(process)

    @unittest.skipUnless(os.name == 'nt', 'Windows process APIs')
    def test_nested_crash_dialog_and_foreign_install(self):
        with process_directory() as folder:
            game = Path(folder) / 'game'
            (game / 'Bin').mkdir(parents=True)
            foreign = Path(folder) / 'foreign/messagebox-win.exe'
            foreign.parent.mkdir()
            handler = game / 'Bin/crashpad_handler.exe'
            dialog = game / 'Bin/messagebox-win.exe'
            for path in (handler, dialog, foreign):
                shutil.copyfile(Path(os.environ['SystemRoot']) / 'System32/cmd.exe', path)
            script = game / 'dialog.cmd'
            script.write_text('@echo off\n"' + str(dialog) + '" /c "for /L %%i in (1,0,2) do @ver >nul"\n')
            foreign_process = subprocess.Popen([str(foreign), '/c', 'for /L %i in (1,0,2) do @ver >nul'],
                                               creationflags=subprocess.CREATE_NO_WINDOW)
            parent = subprocess.Popen([str(handler), '/c', str(script)],
                                      creationflags=subprocess.CREATE_NO_WINDOW)
            tracker = CrashHandlers(os.getpid(), game)
            try:
                for _ in range(40):
                    tracker.capture()
                    if len(tracker.handles) == 2:
                        break
                    time.sleep(0.1)
                self.assertIn(parent.pid, tracker.handles)
                self.assertEqual(len(tracker.handles), 2, 'nested dialog must be tracked')
                self.assertNotIn(foreign_process.pid, tracker.handles)
                tracker.close(True)
                parent.wait(timeout=5)
                self.assertIsNone(foreign_process.poll(), 'another install must remain running')
            finally:
                tracker.close(True)
                for process in (parent, foreign_process):
                    close_process(process)

    @unittest.skipUnless(os.name == 'nt', 'Windows process APIs')
    def test_only_owned_crash_handler_is_stopped(self):
        with process_directory() as folder:
            game = Path(folder)
            (game / 'Bin').mkdir()
            executable = game / 'Bin/crashpad_handler.exe'
            shutil.copyfile(Path(os.environ['SystemRoot']) / 'System32/cmd.exe', executable)
            process = subprocess.Popen([str(executable), '/c', 'for /L %i in (1,0,2) do @ver >nul'],
                                       creationflags=subprocess.CREATE_NO_WINDOW)
            try:
                tracker = CrashHandlers(os.getpid(), game)
                for _ in range(20):
                    tracker.capture()
                    if process.pid in tracker.handles:
                        break
                    time.sleep(0.1)
                self.assertIn(process.pid, tracker.handles)
                tracker.close(True)
                process.wait(timeout=5)
            finally:
                close_process(process)

    def test_a_killed_run_gives_back_the_users_mod_list(self):
        with tempfile.TemporaryDirectory() as folder:
            game = Path(folder)
            (game/'Mods').mkdir()
            enabled = game/'Mods/enabledmods.json'
            enabled.write_bytes(b'{"Mine": false}')
            self.assertEqual(saved_enabled_mods(game), b'{"Mine": false}')
            enabled.write_bytes(b'{"Mine": true, "ARES.TF1Harness": true}')  # then the run is killed
            self.assertEqual(saved_enabled_mods(game), b'{"Mine": false}')
            self.assertEqual(enabled.read_bytes(), b'{"Mine": false}')


if __name__ == '__main__':
    unittest.main()
