"""Playback controls, GUI lifecycle and startup ordering without a Kodi device."""
import ast
import copy
import importlib.util
import sys
import threading
import unittest
from unittest.mock import Mock, patch
import xml.etree.ElementTree as ET

import test_family_filters as integration

ROOT = integration.ROOT


class Controls(unittest.TestCase):
    def setUp(self):
        integration.KodiIntegration.setUp(self)
        self.player.getTime.return_value = 0
        self.player.getTotalTime.return_value = 100
        self.session = self.kodi.Session(self.player, {'skip': [(10, 15), (40, 45)], 'mute': [(60, 65)]},
                                        self.player.getPlayingFile(), review_text='Categories: violence, language')
        self.session.path = self.session.expected_path
        self.properties[self.kodi.OWNER] = self.session.token
        self.controls = self.session.controls
        self.overlay = Mock(ready=True, failed=False)
        self.overlay.closed.is_set.return_value = False
        self.ui = Mock()
        self.ui.create_controls.return_value = self.overlay
        self.ui_patch = patch.dict(sys.modules, {'resources.lib.modules.family_filter_playback_ui': self.ui})
        self.ui_patch.start()
        self.addCleanup(self.ui_patch.stop)

    def test_playback_control_hint_is_shown_once(self):
        self.xbmc.getCondVisibility.return_value = False
        self.controls.tick()
        self.controls.tick()
        self.control.notification.assert_called_once()
        self.assertIn('OK / Select', self.control.notification.call_args.kwargs['message'])

    def test_family_skin_opens_only_on_current_session_icon_request(self):
        self.xbmc.getSkinDir.return_value = 'skin.estuary.family'
        self.xbmc.getCondVisibility.return_value = True
        self.controls.tick()
        self.ui.create_controls.assert_not_called()
        self.assertEqual(self.properties[self.kodi.CONTROLS_READY], self.session.token)
        self.properties[self.kodi.CONTROLS_REQUEST] = 'stale-session'
        self.controls.tick()
        self.ui.create_controls.assert_not_called()
        self.assertNotIn(self.kodi.CONTROLS_REQUEST, self.properties)
        self.properties[self.kodi.CONTROLS_REQUEST] = self.session.token
        self.controls.tick()
        self.ui.create_controls.assert_called_once_with(self.controls.command)
        self.controls.close()
        self.assertNotIn(self.kodi.CONTROLS_READY, self.properties)
        self.assertFalse(self.session.done.is_set())

    def test_osd_opens_once_and_reopens_after_a_new_osd_edge(self):
        self.xbmc.getCondVisibility.return_value = False
        self.controls.tick()
        self.ui.create_controls.assert_not_called()
        self.xbmc.getCondVisibility.return_value = True
        self.controls.tick()
        self.controls.tick()
        self.ui.create_controls.assert_called_once_with(self.controls.command)
        self.controls.command('native')
        self.controls.tick()
        self.ui.create_controls.assert_called_once()
        self.xbmc.getCondVisibility.return_value = False
        self.controls.tick()
        self.xbmc.getCondVisibility.return_value = True
        with patch.object(self.kodi.time, 'monotonic', return_value=self.controls.native_until + 2):
            self.controls.tick()
        self.assertEqual(self.ui.create_controls.call_count, 2)
        self.control.execute.assert_called_with('ActivateWindow(videoosd)')
        self.assertFalse(self.session.done.is_set())
        self.player.stop.assert_not_called()

    def test_back_hides_controls_not_filters(self):
        self.properties[self.kodi.CONTROLS_READY] = self.session.token
        self.controls.window = self.overlay
        self.controls.command('dismiss')
        self.overlay.close.assert_called_once()
        self.control.execute.assert_called_once_with('Dialog.Close(videoosd)')
        self.assertEqual(self.properties[self.kodi.CONTROLS_READY], self.session.token)
        self.assertFalse(self.session.done.is_set())
        self.assertIsNotNone(self.session.engine)
        self.xbmc.executeJSONRPC.assert_not_called()

    def test_status_property_is_deduplicated_and_zero_duration_seek_keeps_panel(self):
        self.xbmc.getCondVisibility.return_value = True
        self.controls.tick(0, 1)
        first_calls = self.overlay.setProperty.call_count
        self.assertEqual(first_calls, 3)
        self.controls.tick(1, 2)
        self.assertEqual(self.overlay.setProperty.call_count, first_calls)
        self.player.getTotalTime.return_value = 0
        self.controls.command('forward')
        self.overlay.close.assert_not_called()
        self.player.seekTime.assert_not_called()

    def test_ui_failure_and_timeout_do_not_stop_filtering(self):
        self.ui.create_controls.side_effect = RuntimeError('UI unavailable')
        self.xbmc.getCondVisibility.return_value = True
        self.controls.tick()
        self.assertTrue(self.controls.disabled)
        self.player.stop.assert_not_called()
        self.assertFalse(self.session.done.is_set())
        self.controls.disabled = False
        self.controls.window = self.overlay
        self.overlay.ready = False
        with patch.object(self.kodi.time, 'monotonic', return_value=10):
            self.controls.tick()
        self.overlay.close.assert_called_once()
        self.player.stop.assert_not_called()

    def test_seek_skips_blocked_target_and_accumulates_rapid_presses(self):
        self.player.getTime.return_value = 20
        self.controls.command('back')
        self.player.seekTime.assert_called_with(15)
        self.controls.command('forward')
        self.player.seekTime.assert_called_with(45)
        self.controls.command('forward')
        self.player.seekTime.assert_called_with(75)

    def test_next_filter_preserves_engine_and_never_enters_skip(self):
        engine = self.session.engine
        for expected in (7, 37, 57):
            self.controls.command('next_filter')
            self.player.seekTime.assert_called_with(expected)
        self.controls.command('next_filter')
        self.assertEqual(self.player.seekTime.call_count, 3)
        self.assertIs(self.session.engine, engine)
        self.xbmc.executeJSONRPC.assert_not_called()

    def test_seek_to_end_of_final_skip_stops_instead(self):
        self.session.timeline['skip'] = [(10, 100)]
        self.controls.command('forward')
        self.player.seekTime.assert_not_called()
        self.player.stop.assert_called_once()
        self.assertTrue(self.session.done.is_set())

    def test_stale_or_changed_stream_controls_are_inert(self):
        for stale in ('owner', 'path', 'stopped'):
            self.properties[self.kodi.OWNER] = 'other' if stale == 'owner' else self.session.token
            self.player.getPlayingFile.return_value = 'other' if stale == 'path' else self.session.path
            if stale == 'stopped':
                self.session.done.set()
            for action in ('pause', 'forward', 'stop', 'details', 'dismiss'):
                self.controls.command(action)
        self.player.pause.assert_not_called()
        self.player.seekTime.assert_not_called()
        self.player.stop.assert_not_called()
        self.control.dialog.textviewer.assert_not_called()

    def test_details_do_not_hold_playback_lock_or_change_filters(self):
        acquired = threading.Event()
        def tick_in_other_thread():
            with self.session.lock:
                acquired.set()
        def show(*args):
            worker = threading.Thread(target=tick_in_other_thread)
            worker.start()
            self.assertTrue(acquired.wait(1), 'Details blocked the playback lock')
            worker.join(1)
        self.control.dialog.textviewer.side_effect = show
        self.controls.command('details')
        text = self.control.dialog.textviewer.call_args.args[1]
        self.assertIn('Categories: violence, language', text)
        self.assertIn('UNFILTERED', text)
        self.assertIn('stop and restart', text)
        self.control.setSetting.assert_not_called()

    def test_pause_play_stop_and_cleanup(self):
        self.controls.command('pause')
        self.player.pause.assert_called_once()
        self.player.pause.reset_mock()
        self.xbmc.getCondVisibility.return_value = False
        self.controls.command('play')
        self.player.pause.assert_not_called()
        self.xbmc.getCondVisibility.return_value = True
        self.controls.command('play')
        self.player.pause.assert_called_once()
        self.controls.window = self.overlay
        self.controls.command('stop')
        self.assertTrue(self.session.done.is_set())
        self.session.close()
        self.overlay.close.assert_called_once()

    def test_audit_remains_separate_and_play_does_not_pause_running_video(self):
        session = self.kodi.AuditSession(self.player, self.session.timeline, self.session.path, [], 'all')
        session.path = session.expected_path
        self.properties[self.kodi.OWNER] = session.token
        self.assertIsNone(session.controls)
        self.xbmc.getCondVisibility.return_value = False
        session.command('play')
        self.player.pause.assert_not_called()
        self.xbmc.getCondVisibility.return_value = True
        session.command('play')
        self.player.pause.assert_called_once()


class PlaybackUI(unittest.TestCase):
    def setUp(self):
        class Window:
            def __init__(self, *args):
                self.setProperty, self.close, self.setFocusId = Mock(), Mock(), Mock()
            def show(self):
                pass  # onInit is dispatched later by Kodi, not synchronously.
        self.gui = Mock(WindowXMLDialog=Window, getCurrentWindowDialogId=Mock(return_value=13001))
        self.xbmc, self.control = Mock(), Mock()
        self.control.addonId.return_value = 'plugin.video.umbrella'
        # Match the real helper's required argument; a bare Mock hid the
        # missing add-on ID and let a panel that cannot open pass these tests.
        self.control.addonPath.side_effect = lambda addon: '/addons/' + addon
        self.control.monitor.abortRequested.return_value = False
        self.xbmc.getCondVisibility.return_value = True
        with patch.dict(sys.modules, {'xbmc': self.xbmc, 'xbmcgui': self.gui,
                                     'resources.lib.modules.control': self.control}):
            spec = importlib.util.spec_from_file_location('playback_ui_test',
                ROOT / 'omega/plugin.video.umbrella/resources/lib/modules/family_filter_playback_ui.py')
            self.module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(self.module)

    def host(self):
        with patch.object(self.module, 'Thread') as thread:
            host = self.module.OverlayHost(self.module.PlaybackOverlay, 'family_playback.xml', Mock())
            thread.return_value.start.assert_called_once()
        return host

    def test_host_pumps_callbacks_and_applies_properties_on_gui_thread(self):
        host = self.host()
        window = self.module.PlaybackOverlay()
        host.setProperty('test', 'value')
        calls = []
        def pump(ms):
            calls.append(ms)
            if len(calls) == 1:
                window.onInit()
                window.onClick(100)
            else:
                host.close()
        self.xbmc.sleep.side_effect = pump
        command = Mock()
        factory = Mock(return_value=window)
        host._run(factory, 'family_playback.xml', command)
        factory.assert_called_once_with('family_playback.xml', '/addons/plugin.video.umbrella', 'Default', '1080i')
        self.assertTrue(host.ready)
        self.assertEqual(host.window_id, 13001)
        self.assertFalse(host.failed)
        window.setProperty.assert_called_once_with('test', 'value')
        command.assert_called_once_with('pause')
        window.close.assert_called_once()

    def test_close_before_creation_never_opens_window(self):
        host = self.host()
        host.close()
        factory = Mock()
        host._run(factory, 'unused.xml', Mock())
        factory.assert_not_called()

    def test_creation_failure_is_reported_without_blocking(self):
        host = self.host()
        host._run(Mock(side_effect=RuntimeError('missing skin')), 'unused.xml', Mock())
        self.assertTrue(host.failed)
        self.assertTrue(host.closed.is_set())

    def test_remote_actions_and_focus_targets_match_xml(self):
        window = self.module.PlaybackOverlay()
        window.command = Mock()
        for control_id, command in enumerate(('pause', 'back', 'forward', 'next_filter', 'details', 'native', 'dismiss', 'stop', 'toggle_filters', 'audit'), 100):
            window.onClick(control_id)
            window.command.assert_called_with(command)
        for action_id, command in ((24, 'dismiss'), (92, 'dismiss'), (13, 'stop'), (12, 'pause'), (79, 'play'), (77, 'forward'), (78, 'back')):
            window.onAction(Mock(getId=Mock(return_value=action_id)))
            window.command.assert_called_with(command)
        root = ET.parse(ROOT / 'omega/plugin.video.umbrella/resources/skins/Default/1080i/family_playback.xml')
        buttons = root.findall('.//control[@type="button"]')
        ids = {button.get('id') for button in buttons}
        self.assertEqual(ids, {str(i) for i in range(100, 110)})
        for button in buttons:
            for direction in ('onleft', 'onright', 'onup', 'ondown'):
                self.assertIn(button.findtext(direction), ids)

    def test_timeline_markers_compute_clamped_merged_rects_and_apply_to_overlay(self):
        tl = {
            'skip': [(100.0, 200.0), (500.0, 501.0)],
            'mute': [(120.0, 125.0), (300.0, 302.0), (303.0, 304.0)],  # 120-125 inside skip -> omitted; 300-304 merged!
        }
        markers = self.module.compute_timeline_markers(tl, 1000.0, 172, 800, 1576, 8)
        skips = [m for m in markers if m[0] == 'skip']
        mutes = [m for m in markers if m[0] == 'mute']
        self.assertEqual(len(skips), 2)
        self.assertEqual(len(mutes), 1)  # 120-125 hidden inside skip, 300-304 merged into 1 tick
        for _, x, y, w, h in markers:
            self.assertGreaterEqual(x, 172)
            self.assertLessEqual(x + w, 172 + 1576)
            self.assertEqual(y, 800)
            self.assertEqual(h, 8)
            self.assertGreaterEqual(w, 4)

        # Applying markers onto PlaybackOverlay creates ControlImage controls and clears them cleanly
        window = self.module.PlaybackOverlay()
        window.getWidth = Mock(return_value=1920)
        window.getHeight = Mock(return_value=1080)
        window.addControls = Mock()
        window.removeControls = Mock()
        window.apply_timeline(tl, 1000.0, dimmed=False)
        window.addControls.assert_called_once()
        added = window.addControls.call_args.args[0]
        self.assertEqual(len(added), 3)
        window.clear_markers()
        window.removeControls.assert_called_once_with(added)


class StartupOrdering(unittest.TestCase):
    def setUp(self):
        tree = ast.parse((ROOT / 'omega/plugin.video.umbrella/resources/lib/modules/player.py').read_text())
        self.methods = {node.name: node for node in ast.walk(tree) if isinstance(node, ast.FunctionDef)}

    def test_keepalive_never_closes_family_overlay_but_retains_normal_cleanup(self):
        method = copy.deepcopy(self.methods['keepAlive'])
        # Execute the actual startup portion, excluding the long-running loop.
        cutoff = next(i for i, node in enumerate(method.body)
                      if isinstance(node, ast.Expr) and isinstance(node.value, ast.Call)
                      and any(isinstance(arg, ast.Constant) and arg.value == 5000 for arg in node.value.args))
        method.body = method.body[:cutoff]
        control, xbmc, home = Mock(), Mock(), Mock()
        home.getProperty.return_value = ''
        namespace = dict(control=control, xbmc=xbmc, homeWindow=home)
        exec(compile(ast.Module(body=[method], type_ignores=[]), '<startup>', 'exec'), namespace)
        for family in (Mock(), None):
            control.closeAll.reset_mock()
            player = Mock(family_filter=family)
            player.isPlayback.return_value = True
            namespace['keepAlive'](player)
            self.assertEqual(control.closeAll.call_count, 0 if family else 1)

    def test_family_cleanup_is_synchronous_and_precedes_resolve(self):
        nodes = list(ast.walk(self.methods['play_source']))
        calls = [n for n in nodes if isinstance(n, ast.Call)]
        cleanup = next(n for n in calls if isinstance(n.func, ast.Attribute) and n.func.attr == 'execute'
                       and n.args and isinstance(n.args[0], ast.Constant) and n.args[0].value == 'Dialog.Close(all,true)')
        self.assertIs(cleanup.args[1].value, True)
        resolves = [n.lineno for n in calls if isinstance(n.func, ast.Attribute) and n.func.attr in ('resolve', 'play')]
        self.assertLess(cleanup.lineno, min(resolves))


if __name__ == '__main__':
    unittest.main()
