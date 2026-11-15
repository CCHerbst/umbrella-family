"""Guarded single-stream mode transitions against mocked Kodi adapters."""
import sys
import time
import unittest
from unittest.mock import Mock, patch
import test_family_filters as integration


class Switching(unittest.TestCase):
    def setUp(self):
        integration.KodiIntegration.setUp(self)
        self.player.getTime.return_value = 5
        self.player.getTotalTime.return_value = 100
        self.xbmc.getCondVisibility.return_value = True
        self.control.dialog.yesno.return_value = True
        self.session = self.kodi.SwitchableSession(self.player,
            {'skip': [(10, 15)], 'mute': [(60, 65)]}, self.player.getPlayingFile(),
            [dict(start=10, end=15, action='skip', category='violence', severity=1)])
        self.session.path = self.session.expected_path
        self.properties[self.kodi.OWNER] = self.session.token
        self.backend = Mock(muted=Mock(return_value=False), subtitles=Mock(return_value=True))
        self.session.engine.backend = self.backend
        factory = patch.object(self.kodi, 'Backend', return_value=self.backend)
        factory.start()
        self.addCleanup(factory.stop)
        self.overlay = Mock(ready=True, window_id=123)
        self.overlay.closed.is_set.return_value = False
        ui = patch.dict(sys.modules, {'resources.lib.modules.family_filter_audit_ui':
            Mock(create_overlay=Mock(return_value=self.overlay))})
        ui.start()
        self.addCleanup(ui.stop)

    def test_cancel_preserves_engine_and_preferences(self):
        engine = self.session.engine
        self.control.dialog.yesno.return_value = False
        self.session.switch_mode('off')
        self.assertIs(self.session.engine, engine)
        self.assertEqual(self.session.mode, 'filtered')
        self.assertFalse(engine.closed)
        self.control.setSetting.assert_not_called()
        self.player.stop.assert_not_called()

    def test_disable_restores_audio_and_subtitles_keeps_stream_and_owner(self):
        self.session.engine.tick(62, 100, 1)
        self.session.switch_mode('off')
        self.assertEqual(self.session.mode, 'off')
        self.backend.set_muted.assert_called_with(False)
        self.backend.set_subtitles.assert_called_with(True)
        self.assertEqual(self.properties[self.kodi.OWNER], self.session.token)
        for name in ('seekTime', 'play', 'pause', 'stop'):
            getattr(self.player, name).assert_not_called()
        self.control.setSetting.assert_not_called()

    def test_existing_user_mute_is_preserved(self):
        self.backend.muted.return_value = True
        self.backend.subtitles.return_value = False
        self.session.engine.tick(62, 100, 1)
        self.session.switch_mode('off')
        self.backend.set_muted.assert_called_with(True)
        self.backend.set_subtitles.assert_called_with(False)

    def test_reenable_in_cut_enforces_immediately(self):
        self.session.switch_mode('off')
        self.player.getTime.return_value = 12
        self.session.switch_mode('filtered')
        self.backend.seek.assert_called_with(15)
        self.backend.set_muted.assert_called_with(True)
        self.assertEqual(self.session.engine.seek_guard, (10, 15, 1))
        self.assertEqual(self.session.mode, 'filtered')
        self.player.play.assert_not_called()

    def test_reenable_in_mute_hides_subtitles(self):
        self.session.switch_mode('off')
        self.player.getTime.return_value = 62
        self.session.switch_mode('filtered')
        self.backend.set_muted.assert_called_with(True)
        self.backend.set_subtitles.assert_called_with(False)

    def test_audit_unfiltered_then_same_reviewed_filters(self):
        self.session.switch_mode('audit')
        self.assertIsInstance(self.session.engine, self.kodi.AuditController)
        self.assertIsNone(self.session.controls)
        self.assertEqual(self.session.safe_resume(12), 12)
        self.player.seekTime.assert_not_called()
        self.session.command('enable_filters')
        self.assertEqual(self.session.mode, 'filtered')
        self.assertIs(self.session.controls, self.session.playback_controls)
        self.assertEqual(self.session.safe_resume(12), 15)
        self.overlay.close.assert_called_once()
        self.player.play.assert_not_called()

    def test_initial_audit_can_enable_filters(self):
        s = self.kodi.SwitchableSession(self.player, self.session.timeline,
            self.session.path, self.session.rows, 'all')
        s.path = self.session.path
        self.properties[self.kodi.OWNER] = s.token
        s.command('enable_filters')
        self.assertEqual(s.mode, 'filtered')

    def test_pending_filter_seek_blocks_transition(self):
        self.session.engine.tick(12, 100, 1)
        self.session.switch_mode('off')
        self.assertEqual(self.session.mode, 'filtered')
        self.control.dialog.yesno.assert_not_called()

    def test_seek_during_confirmation_blocks_transition(self):
        def confirm(*a, **k):
            self.session.engine.tick(12, 100, 1)
            return True
        self.control.dialog.yesno.side_effect = confirm
        self.session.switch_mode('audit')
        self.assertEqual(self.session.mode, 'filtered')

    def test_owner_changed_during_confirmation_does_not_restore_new_owner(self):
        engine = self.session.engine
        def confirm(*a, **k):
            self.properties[self.kodi.OWNER] = 'new-session'
            return True
        self.control.dialog.yesno.side_effect = confirm
        self.session.switch_mode('off')
        self.assertIs(self.session.engine, engine)
        self.assertFalse(engine.closed)
        self.player.stop.assert_not_called()

    def test_shutdown_or_source_change_invalidates_confirmation(self):
        for shutdown in (True, False):
            with self.subTest(shutdown=shutdown):
                self.control.monitor.abortRequested.return_value = False
                self.player.getPlayingFile.return_value = self.session.path
                def confirm(*a, **k):
                    if shutdown:
                        self.control.monitor.abortRequested.return_value = True
                    else:
                        self.player.getPlayingFile.return_value = 'new-file'
                    return True
                self.control.dialog.yesno.side_effect = confirm
                self.session.switch_mode('off')
                self.assertEqual(self.session.mode, 'filtered')
        self.player.stop.assert_not_called()

    def test_duplicate_click_does_not_make_second_transition(self):
        def confirm(*a, **k):
            self.session.switch_mode('audit')
            return True
        self.control.dialog.yesno.side_effect = confirm
        self.session.switch_mode('off')
        self.assertEqual(self.session.mode, 'off')
        self.assertEqual(self.session.revision, 1)
        self.control.dialog.yesno.assert_called_once()

    def test_transition_failure_stops_playback(self):
        self.session.engine.close = Mock(side_effect=RuntimeError('restore failed'))
        self.session.switch_mode('off')
        self.player.stop.assert_called_once()
        self.assertTrue(self.session.done.is_set())

    def test_invalid_timeline_on_reenable_stops(self):
        self.session.switch_mode('off')
        self.player.getTotalTime.return_value = 11
        self.session.switch_mode('filtered')
        self.player.stop.assert_called_once()
        self.assertTrue(self.session.done.is_set())

    def test_stale_audit_and_playback_commands_ignored(self):
        self.session.command('next')
        self.player.seekTime.assert_not_called()
        self.session.switch_mode('audit')
        self.session.playback_controls.command('toggle_filters')
        self.assertEqual(self.session.mode, 'audit')

    def test_alignment_blocks_mode_switch(self):
        self.session.switch_mode('audit')
        self.session.aligning = True
        self.session.command('enable_filters')
        self.assertEqual(self.session.mode, 'audit')

    def test_old_session_close_does_not_restore_new_owner_audio(self):
        self.session.engine.tick(62, 100, 1)
        self.backend.reset_mock()
        self.properties[self.kodi.OWNER] = 'new-owner'
        self.session.close()
        self.backend.set_muted.assert_not_called()
        self.backend.set_subtitles.assert_not_called()

    def test_pending_transport_and_audit_seeks_block_transition(self):
        self.session.playback_controls.pending_seek = (20, time.monotonic() + 2)
        self.session.switch_mode('off')
        self.assertEqual(self.session.mode, 'filtered')
        self.session.playback_controls.pending_seek = None
        self.session.switch_mode('audit')
        self.session.pending_seek = (20, time.monotonic() + 2)
        self.session.switch_mode('filtered')
        self.assertEqual(self.session.mode, 'audit')

    def test_empty_timeline_cannot_claim_filtered(self):
        self.session.switch_mode('audit')
        self.session.timeline = {'skip': [], 'mute': []}
        self.session.command('enable_filters')
        self.assertEqual(self.session.mode, 'audit')
        self.assertIn('No intervals', self.control.dialog.ok.call_args.args[1])

    def test_stale_callback_ignored_after_round_trip(self):
        self.session.switch_mode('audit')
        old_callback = self.session.engine.command
        self.session.switch_mode('filtered')
        self.session.switch_mode('audit')
        old_callback('next')
        self.player.seekTime.assert_not_called()
        self.session.playback_controls.command('stop', 0)
        self.player.stop.assert_not_called()

    def test_ui_toggle_and_audit_actions(self):
        self.session.playback_controls.command('toggle_filters')
        self.assertEqual(self.session.mode, 'off')
        self.session.playback_controls.command('toggle_filters')
        self.assertEqual(self.session.mode, 'filtered')
        self.session.playback_controls.command('audit')
        self.assertEqual(self.session.mode, 'audit')

    def test_auto_align_confirmation_rechecks_mode_revision(self):
        self.session.switch_mode('audit')
        self.session.engine.can_align = True
        revision = self.session.revision
        def confirm(*a, **k):
            self.session.switch_mode('filtered')
            return True
        self.control.dialog.yesno.side_effect = confirm
        with patch.object(self.kodi, 'Thread') as thread:
            self.session.command('align', revision)
        thread.assert_not_called()
        self.assertFalse(self.session.aligning)
        self.assertEqual(self.session.mode, 'filtered')

    def test_manual_timing_rejects_old_revision(self):
        self.session.switch_mode('audit')
        old = self.session.revision
        self.session.switch_mode('filtered')
        self.session._manual_timing('reference_seek', old)
        self.player.seekTime.assert_not_called()
