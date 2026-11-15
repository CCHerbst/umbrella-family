"""Adult landmark calibration: mocked Kodi clocks, no device accuracy claims."""
import sys
import unittest
from unittest.mock import Mock, patch

import test_family_filters as integration
from resources.lib.modules.family_filter_audit import audit_rows
from resources.lib.modules import family_filters as f


class ManualTiming(unittest.TestCase):
    def setUp(self):
        integration.KodiIntegration.setUp(self)
        self.player.getTime.return_value = 22.5
        self.player.getTotalTime.return_value = 100
        self.xbmc.getCondVisibility.return_value = True
        self.control.dialog.yesno.return_value = True
        self.save = patch.object(self.kodi, 'save_timing', return_value=True).start()
        self.addCleanup(patch.stopall)
        self.reference = Mock()
        self.stub_reference = patch.dict(sys.modules, {
            'resources.lib.modules.family_filter_reference': self.reference})
        self.stub_reference.start()
        self.addCleanup(self.stub_reference.stop)
        self.alignment = dict(reference={'time': 20, 'description': 'A distinct landmark'},
                              cache_path='/unused/timing.db', key='exact-stream-filter-hash',
                              scene_offset=0, subtitle_offset=-1.25, data=self.data, padding=0)

    def session(self):
        session = self.kodi.AuditSession(self.player, f.compile_timeline(self.data),
                                        self.player.getPlayingFile(), audit_rows(self.data), 'all', self.alignment)
        session.path = session.expected_path
        self.properties[self.kodi.OWNER] = session.token
        return session

    def test_mark_without_capture_stops_then_saves_only_scene_offset(self):
        session = self.session()
        self.control.dialog.yesno.side_effect = lambda *args: self.player.stop.called
        session.command('mark')
        self.save.assert_called_once_with('/unused/timing.db', 'exact-stream-filter-hash', 2.5, -1.25)
        self.control.setSetting.assert_called_once_with('family.remember_timing', 'true')
        self.player.stop.assert_called_once()
        self.assertTrue(session.done.is_set())
        self.xbmc.RenderCapture.assert_not_called()
        self.xbmc.executeJSONRPC.assert_not_called()
        self.player.showSubtitles.assert_not_called()
        self.player.pause.assert_not_called()

    def test_reference_timestamp_zero_and_text_only_supported(self):
        self.alignment['reference']['time'] = 0
        session = self.session()
        self.assertTrue(session.engine.can_mark)
        self.assertFalse(session.engine.can_align)
        session.command('mark')
        self.assertEqual(self.save.call_args.args[2], 22.5)

    def test_no_reference_disables_manual_controls(self):
        self.alignment['reference'] = None
        session = self.session()
        self.assertFalse(session.engine.can_mark)
        for action in ('reference', 'reference_seek', 'back_second', 'forward_second', 'mark'):
            session.command(action)
        self.save.assert_not_called()
        self.player.seekTime.assert_not_called()
        self.reference.show_reference.assert_not_called()

    def test_running_video_cannot_be_marked(self):
        self.xbmc.getCondVisibility.return_value = False
        self.session().command('mark')
        self.save.assert_not_called()
        self.player.stop.assert_not_called()
        self.assertIn('Pause', self.control.dialog.ok.call_args.args[1])

    def test_unstable_paused_clock_is_rejected(self):
        self.player.getTime.side_effect = [22.5, 23]
        self.session().command('mark')
        self.save.assert_not_called()
        self.player.stop.assert_not_called()

    def test_recent_seek_cannot_be_marked(self):
        session = self.session()
        session.command('reference_seek')
        session.command('mark')
        self.save.assert_not_called()
        self.assertIn('settle', self.control.dialog.ok.call_args.args[1])

    def test_invalid_or_out_of_bounds_clock_is_rejected(self):
        for actual in (float('nan'), -1, 101):
            self.player.getTime.return_value = actual
            self.session().command('mark')
        self.save.assert_not_called()
        self.player.stop.assert_not_called()

    def test_invalid_shifted_filters_are_rejected(self):
        for actual, edl in ((0, '10 15 0'), (99, '10 95 0')):
            self.alignment['data'] = f.parse_edl(edl)
            self.player.getTime.return_value = actual
            self.session().command('mark')
        self.save.assert_not_called()
        self.player.stop.assert_not_called()

    def test_cancel_save_leaves_stopped_without_changes(self):
        self.control.dialog.yesno.return_value = False
        self.session().command('mark')
        self.player.stop.assert_called_once()
        self.save.assert_not_called()
        self.control.setSetting.assert_not_called()

    def test_storage_failure_does_not_enable_remembered_timing(self):
        self.save.return_value = False
        self.session().command('mark')
        self.control.setSetting.assert_not_called()
        self.assertIn('Could not save', self.control.dialog.ok.call_args.args[1])

    def test_new_owner_or_playback_during_save_dialog_prevents_save(self):
        for new_owner in (False, True):
            self.player.isPlaying.return_value = False
            session = self.session()
            def changed(*args):
                if new_owner:
                    self.properties[self.kodi.OWNER] = 'new-session'
                else:
                    self.player.isPlaying.return_value = True
                return True
            self.control.dialog.yesno.side_effect = changed
            session.command('mark')
        self.save.assert_not_called()

    def test_ownership_change_during_stability_sample_does_not_stop_new_player(self):
        session = self.session()
        session.done = Mock(is_set=Mock(return_value=False))
        session.done.wait.side_effect = lambda seconds: self.properties.__setitem__(self.kodi.OWNER, 'new-session')
        session.command('mark')
        self.player.stop.assert_not_called()
        self.save.assert_not_called()
        self.control.dialog.yesno.assert_not_called()

    def test_stream_change_during_stability_sample_is_not_saved(self):
        session = self.session()
        session.done = Mock(is_set=Mock(return_value=False))
        session.done.wait.side_effect = lambda seconds: setattr(self.player.getPlayingFile, 'return_value', 'other-stream')
        session.command('mark')
        self.save.assert_not_called()

    def test_preview_pauses_but_never_resumes_or_captures(self):
        self.xbmc.getCondVisibility.return_value = False
        self.session().command('reference')
        self.player.pause.assert_called_once()
        self.reference.show_reference.assert_called_once()
        self.player.seekTime.assert_not_called()
        self.player.stop.assert_not_called()
        self.save.assert_not_called()

    def test_cancelled_preview_preserves_audit(self):
        self.reference.show_reference.side_effect = f.FilterError('Reference alignment cancelled')
        session = self.session()
        session.command('reference')
        self.assertFalse(session.done.is_set())
        self.player.stop.assert_not_called()
        self.save.assert_not_called()

    def test_seek_lead_in_uses_existing_offset_and_nudges_accumulate(self):
        self.alignment['scene_offset'] = 5
        session = self.session()
        session.command('reference_seek')
        self.player.seekTime.assert_called_with(22)
        session.command('forward_second')
        self.player.seekTime.assert_called_with(23)
        session.command('forward_second')
        self.player.seekTime.assert_called_with(24)
        session.command('back_second')
        self.player.seekTime.assert_called_with(23)
        self.player.pause.assert_not_called()
        self.save.assert_not_called()

    def test_seeks_clamp_inside_video(self):
        self.alignment['reference']['time'] = 0
        session = self.session()
        session.command('reference_seek')
        session.command('back_second')
        self.player.seekTime.assert_called_with(0)
        session.pending_seek = None
        self.player.getTime.return_value = 99.9
        session.command('forward_second')
        self.player.seekTime.assert_called_with(99.9)

    def test_auto_scan_blocks_manual_commands(self):
        session = self.session()
        session.aligning = True
        session.command('mark')
        session.command('reference_seek')
        self.save.assert_not_called()
        self.player.seekTime.assert_not_called()


if __name__ == '__main__':
    unittest.main()
