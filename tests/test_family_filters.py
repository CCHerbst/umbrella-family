"""Run with: python3 -m unittest discover -s tests -v"""
import ast
import importlib
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch
import xml.etree.ElementTree as ET

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'omega/plugin.video.umbrella'))
from resources.lib.modules import family_filters as f
from resources.lib.modules.family_filter_provider import fetch_cleanstream


class Formats(unittest.TestCase):
    def test_edl_actions_and_timecodes(self):
        result = f.parse_edl('## hello\n1.5 3 0\n00:01:00 1:02.5 1\n70 72 3\n75 2\n0 80 2')
        self.assertEqual([(s['start'], s['end'], s['action']) for s in result['segments']],
                         [(1.5, 3, 'skip'), (60, 62.5, 'mute'), (70, 72, 'skip')])

    def test_edl_frame_rate_required(self):
        with self.assertRaises(f.FilterError):
            f.parse_edl('#24 #48 0')
        self.assertAlmostEqual(f.parse_edl('#24 #48 0', 24)['segments'][0]['end'], 49 / 24)

    def test_invalid_edl_invalidates_whole_document(self):
        for invalid in ('nan 2 0', '-1 2 0', '2 1 0', '1 inf 0', '1 2 9',
                        '0:61 70 0', '0 1 0\nbroken', '<html>error</html>'):
            with self.subTest(invalid=invalid), self.assertRaises(f.FilterError):
                f.parse_edl(invalid)

    def test_mcf_metadata_multiple_channels_and_unclassified(self):
        text = ('WEBVTT MovieContentFilter 1.1.0\n\nNOTE\nIMDB https://imdb.com/title/tt1234567/\n'
                'RELEASE theatrical\n\ncue-1\n00:00:02.000 --> 00:00:04.000\n'
                'language=high=audio\nnewCategory=low=video # note')
        result = f.parse_mcf(text)
        self.assertEqual(result['metadata']['edition'], 'theatrical')
        self.assertEqual(result['segments'][0]['action'], 'mute')
        self.assertEqual(result['segments'][1]['category'], 'other')

    def test_mcf_rejects_unknown_version_channel_and_severity(self):
        for header, label in [('9.0', 'language=high'), ('1.1.0', 'language=high=unknown'),
                              ('1.1.0', 'language=unknown=audio')]:
            with self.subTest(label=label), self.assertRaises(f.FilterError):
                f.parse_mcf('WEBVTT MovieContentFilter %s\n\n00:00:01 --> 00:00:02\n%s' % (header, label))

    def test_skp_offset_and_audio(self):
        text = ('0:00:00\nSource description\n\n1\n0:00:10 --> 0:00:12\nprofanity 3 mute\n\n'
                '2\n0:00:20 --> 0:00:22\nviolence 2 blur\n\n{"local": 1}\n\ndata:image/jpeg;base64,abc')
        result = f.parse_skp(text)
        self.assertEqual(result['segments'][0]['start'], 11)
        self.assertEqual(result['segments'][0]['action'], 'mute')
        self.assertEqual(result['segments'][1]['action'], 'skip')

    def test_skp_disabled_entries_and_invalid_offsets(self):
        result = f.parse_skp('1 --> 2\nprofanity mute // ignored\n\n3 --> 4\nother')
        self.assertEqual(len(result['segments']), 1)
        with self.assertRaises(f.FilterError):
            f.parse_skp('1 --> 2\nother\n\n{"local": "nan"}')

    def test_cleanstream_identity_and_units(self):
        data = {'imdbId': 'tt1234567', 'type': 'movie', 'segments': [
            dict(startMs=1000, endMs=2000, category='violence', severity='high', verified=False)]}
        result = f.parse_cleanstream(data, 'tt1234567')
        self.assertEqual(result['segments'][0]['start'], 1)
        self.assertEqual(result['metadata']['unverified'], 1)
        with self.assertRaises(f.FilterError):
            f.parse_cleanstream(data, 'tt9999999')
        data['segments'].append(dict(startMs=float('nan'), endMs=1000))
        with self.assertRaises(f.FilterError):
            f.parse_cleanstream(data, 'tt1234567')

    def test_word_boundaries_markup_case_and_phrases(self):
        text = ('1\n00:00:01,000 --> 00:00:03,000\nHello class.\n\n'
                '2\n00:00:04,000 --> 00:00:06,000\n<i>DAMN</i> it!\n\n'
                '3\n00:00:07,000 --> 00:00:09,000\nWhat the\nheck?\n\n'
                '4\n00:00:10,000 --> 00:00:11,000\nA damnation.')
        data = f.subtitle_mutes(text, 'hell,ass,damn,what the heck')
        self.assertEqual([(s['start'], s['end']) for s in data['segments']], [(4, 6), (7, 9)])
        self.assertTrue(all(s['action'] == 'mute' for s in data['segments']))

    def test_words_are_literal_and_unicode_normalized(self):
        data = f.subtitle_mutes('0:01 --> 0:02\nＦＵＣＫ', 'fuck')
        self.assertEqual(len(data['segments']), 1)
        self.assertEqual(f.subtitle_mutes('0:01 --> 0:02\nhello', '.*')['segments'], [])

    def test_malformed_subtitles_fail_and_empty_matches_do_not_certify(self):
        with self.assertRaises(f.FilterError):
            f.subtitle_mutes('1\nbad timing\ndamn', 'damn')
        with self.assertRaises(f.FilterError):
            f.subtitle_mutes('1 --> 2\ndamn', '')
        data = f.subtitle_mutes('1 --> 2\nhello', 'damn')
        with self.assertRaises(f.FilterError):
            f.compile_timeline(data)

    def test_limits(self):
        with self.assertRaises(f.FilterError):
            f.parse_file('x' * (f.MAX_BYTES + 1), '.edl')


class Timeline(unittest.TestCase):
    def test_overlap_padding_offsets(self):
        timeline = f.compile_timeline(f.parse_edl('10 12 0\n12 15 0\n11 18 1'), offset=2, padding=1, mute=True)
        self.assertEqual(timeline, {'skip': [(11, 18)], 'mute': [(12, 21)]})
        self.assertEqual(f.skip_target(timeline, 11), 18)
        self.assertIsNone(f.skip_target(timeline, 18))

    def test_severity_unknown_and_no_selected_ranges(self):
        data = f.document([f.segment(1, 2, category='violence', severity='low'),
                           f.segment(3, 4, category='violence', severity='high'),
                           f.segment(5, 6)], 'test')
        timeline = f.compile_timeline(data, {'violence': 2, 'other': 3}, padding=0)
        self.assertEqual(timeline['skip'], [(3, 4), (5, 6)])
        with self.assertRaises(f.FilterError):
            f.compile_timeline(data, {'violence': 0, 'other': 0})

    def test_invalid_offset_and_merge(self):
        with self.assertRaises(f.FilterError):
            f.compile_timeline(f.parse_edl('1 2 0'), offset=-10)
        merged = f.merge_timelines({'skip': [(1, 3)], 'mute': []}, {'skip': [(2, 4)], 'mute': [(5, 6)]})
        self.assertEqual(merged, {'skip': [(1, 4)], 'mute': [(5, 6)]})


class FakeBackend:
    def __init__(self, muted=False, subtitles=True):
        self.audio, self.captions = muted, subtitles
        self.seeks, self.stops = [], 0
    def muted(self): return self.audio
    def subtitles(self): return self.captions
    def set_muted(self, value): self.audio = value
    def set_subtitles(self, value): self.captions = value
    def seek(self, target): self.seeks.append(target)
    def stop(self): self.stops += 1


class Playback(unittest.TestCase):
    def setUp(self):
        self.backend = FakeBackend()
        self.engine = f.PlaybackFilter({'skip': [(10, 15)], 'mute': [(20, 25)]}, self.backend)

    def test_seek_rewind_and_end_exclusive(self):
        self.engine.tick(10, 100, 0)
        self.engine.tick(15, 100, .1)
        self.assertFalse(self.backend.audio)
        self.engine.tick(12, 100, 1)
        self.assertEqual(self.backend.seeks, [15, 15])

    def test_failed_seek_has_deadline_and_remains_muted(self):
        self.engine.tick(11, 100, 0)
        self.engine.tick(11, 100, 1)
        with self.assertRaises(f.FilterError):
            self.engine.tick(11, 100, 2)
        self.assertEqual(self.backend.seeks, [15])
        self.assertTrue(self.backend.audio)
        self.assertFalse(self.backend.captions)

    def test_mutes_hide_subtitles_and_restore_on_exit(self):
        self.engine.tick(20, 100, 0)
        self.assertTrue(self.backend.audio)
        self.assertFalse(self.backend.captions)
        self.engine.tick(25, 100, 1)
        self.assertFalse(self.backend.audio)
        self.assertTrue(self.backend.captions)

    def test_stop_restores_existing_mute(self):
        self.backend.audio, self.backend.captions = True, False
        self.engine.tick(21, 100, 0)
        self.engine.close()
        self.engine.close()
        self.assertTrue(self.backend.audio)
        self.assertFalse(self.backend.captions)

    def test_stop_restores_filter_owned_mute(self):
        self.engine.tick(21, 100, 0)
        self.engine.close()
        self.assertFalse(self.backend.audio)
        self.assertTrue(self.backend.captions)

    def test_wrong_runtime_and_unknown_duration_rejected(self):
        for duration in (0, 24):
            with self.subTest(duration=duration), self.assertRaises(f.FilterError):
                self.engine.tick(0, duration, 0)

    def test_opening_range_and_cut_to_eof(self):
        engine = f.PlaybackFilter({'skip': [(0, 10)], 'mute': []}, self.backend)
        engine.tick(0, 10, 0)
        self.assertEqual(self.backend.stops, 1)

    def test_skip_dominates_overlapping_mute(self):
        engine = f.PlaybackFilter({'skip': [(10, 15)], 'mute': [(12, 20)]}, self.backend)
        engine.tick(11, 100, 0)
        engine.tick(15, 100, .1)
        self.assertTrue(self.backend.audio)
        engine.tick(20, 100, .2)
        self.assertFalse(self.backend.audio)


class Provider(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.cache = str(Path(self.temp.name) / 'cache.db')
        self.data = {'imdbId': 'tt1234567', 'type': 'movie', 'segments': [
            dict(startMs=1000, endMs=2000, category='language', severity='high', channel='audio')]}
        self.response = Mock(status_code=200)
        self.response.iter_content.return_value = [json.dumps(self.data).encode()]
        self.get = Mock(return_value=self.response)

    def test_cached_response_and_request_bounds(self):
        first = fetch_cleanstream('https://example.com', 'tt1234567', self.cache, self.get)
        second = fetch_cleanstream('https://example.com', 'tt1234567', self.cache, self.get)
        self.assertEqual(first, second)
        self.get.assert_called_once_with('https://example.com/api/filters/tt1234567', timeout=(3.05, 6.05),
                                         stream=True, allow_redirects=False)
        self.response.close.assert_called_once()

    def test_missing_unavailable_invalid_and_large_responses(self):
        for status, content in [(404, b''), (503, b''), (302, b''), (200, b'not json'),
                                (200, b'x' * (f.MAX_BYTES + 1))]:
            self.response.status_code = status
            self.response.iter_content.return_value = [content]
            with self.subTest(status=status, size=len(content)), self.assertRaises(f.FilterError):
                fetch_cleanstream('https://example.com', 'tt1234567', self.cache, self.get)

    def test_bad_url_and_id_never_requested(self):
        for url, imdb in [('http://example.com', 'tt1234567'), ('https://user:secret@example.com', 'tt1234567'),
                          ('https://example.com?token=secret', 'tt1234567'), ('https://example.com', '../other')]:
            with self.subTest(url=url), self.assertRaises(f.FilterError):
                fetch_cleanstream(url, imdb, self.cache, self.get)
        self.get.assert_not_called()


class KodiIntegration(unittest.TestCase):
    def setUp(self):
        self.values = {'family.enabled': 'true', 'family.cleanstream': 'true', 'family.mute': 'true',
                       'family.padding': '0', 'family.words': 'damn'}
        self.properties = {}
        self.window = Mock()
        self.window.getProperty.side_effect = lambda key: self.properties.get(key, '')
        self.window.setProperty.side_effect = lambda key, value: self.properties.__setitem__(key, value)
        self.window.clearProperty.side_effect = lambda key: self.properties.pop(key, None)
        self.control = Mock(homeWindow=self.window, dataPath='/unused')
        self.control.setting.side_effect = lambda key: self.values.get(key, '')
        self.control.monitor.abortRequested.return_value = False
        self.control.dialog.input.return_value = '0'
        self.control.dialog.yesno.return_value = True
        self.xbmc, self.vfs = Mock(), Mock()
        self.stub_modules = patch.dict(sys.modules, {'xbmc': self.xbmc, 'xbmcvfs': self.vfs,
            'resources.lib.modules.control': self.control})
        self.stub_modules.start()
        self.addCleanup(self.stub_modules.stop)
        # Load a fresh adapter without importing the real Kodi control module.
        spec = importlib.util.spec_from_file_location('family_kodi_under_test',
            ROOT / 'omega/plugin.video.umbrella/resources/lib/modules/family_filter_kodi.py')
        self.kodi = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.kodi)
        self.player = Mock(media_type='movie', imdb='tt1234567', name='Example (2026)')
        self.player.name = 'Example (2026)'
        self.player.isPlaying.return_value = False
        self.player.isPlayingVideo.return_value = True
        self.player.getPlayingFile.return_value = 'https://example.com/movie.mkv'
        self.data = f.parse_edl('10 15 0')

    def import_file(self, name, content):
        self.control.dialog.browseSingle.return_value = name
        handle = self.vfs.File.return_value
        handle.size.return_value = len(content)
        handle.read.return_value = content
        return handle

    def test_disabled_never_prompts_or_fetches(self):
        self.values['family.enabled'] = 'false'
        self.assertIsNone(self.kodi.prepare(self.player, 'https://example.com/movie.mkv'))
        self.control.dialog.select.assert_not_called()
        self.assertFalse(self.kodi.block_direct())

    def test_unsupported_playback_does_not_start(self):
        with self.assertRaises(f.FilterError):
            self.kodi.prepare(self.player, '/local/movie.mkv')
        self.player.media_type = 'episode'
        with self.assertRaises(f.FilterError):
            self.kodi.prepare(self.player, 'https://example.com/movie.mkv')
        self.assertTrue(self.kodi.block_direct())

    def test_cancellation_and_rejected_review(self):
        self.control.dialog.select.return_value = -1
        with self.assertRaises(f.FilterError):
            self.kodi.prepare(self.player, 'https://example.com/movie.mkv')
        self.control.dialog.select.return_value = 0
        self.import_file('movie.edl', '10 15 0')
        self.control.dialog.yesno.return_value = False
        with self.assertRaises(f.FilterError):
            self.kodi.prepare(self.player, 'https://example.com/movie.mkv')

    def test_subtitle_only_always_silences_and_closes_file(self):
        self.values['family.mute'] = 'false'
        self.values['family.language'] = '0'
        self.control.dialog.select.return_value = 1
        handle = self.import_file('movie.srt', '1\n00:00:01,000 --> 00:00:03,000\nDamn!')
        session = self.kodi.prepare(self.player, 'https://example.com/movie.mkv')
        self.assertEqual(session.timeline, {'skip': [], 'mute': [(1, 3)]})
        handle.close.assert_called_once()

    def test_cleanstream_and_subtitles_have_independent_offsets(self):
        self.values['family.subtitles'] = 'true'
        self.control.dialog.select.return_value = 2
        self.control.dialog.input.side_effect = ['2', '-1']
        self.import_file('movie.srt', '1\n00:00:05,000 --> 00:00:07,000\nDamn!')
        with patch('resources.lib.modules.family_filter_provider.fetch_cleanstream', return_value=self.data) as fetch:
            session = self.kodi.prepare(self.player, 'https://example.com/movie.mkv')
        fetch.assert_called_once()
        self.assertEqual(session.timeline, {'skip': [(12, 17)], 'mute': [(4, 6)]})
        self.assertEqual(session.safe_resume(14), 17)

    def test_imported_imdb_mismatch_is_blocked(self):
        self.control.dialog.select.return_value = 0
        self.import_file('movie.mcf', 'WEBVTT MovieContentFilter 1.1.0\n\nNOTE\nIMDB tt9999999\n\n'
                                    '00:00:01 --> 00:00:02\nlanguage=high=audio')
        with self.assertRaises(f.FilterError):
            self.kodi.prepare(self.player, 'https://example.com/movie.mkv')
        self.control.dialog.yesno.assert_not_called()

    def session(self):
        session = self.kodi.Session(self.player, f.compile_timeline(self.data), 'https://example.com/movie.mkv')
        session.path = session.expected_path
        session.engine = Mock()
        self.properties[self.kodi.OWNER] = session.token
        return session

    def test_worker_error_stops_owned_playback_and_restores(self):
        session = self.session()
        self.player.isPlaying.return_value = True
        session.engine.tick.side_effect = f.FilterError('bad seek')
        session._run()
        self.player.stop.assert_called_once()
        session.engine.close.assert_called_once()
        self.assertNotIn(self.kodi.OWNER, self.properties)

    def test_changed_stream_stops_instead_of_disabling_filters(self):
        session = self.session()
        self.player.isPlaying.return_value = True
        self.player.getPlayingFile.return_value = 'https://example.com/changed.mkv'
        session._run()
        self.player.stop.assert_called_once()
        session.engine.tick.assert_not_called()

    def test_old_worker_cannot_stop_or_unmute_new_owner(self):
        session = self.session()
        self.properties[self.kodi.OWNER] = 'different-session'
        session._run()
        self.player.stop.assert_not_called()
        session.engine.close.assert_not_called()
        self.assertEqual(self.properties[self.kodi.OWNER], 'different-session')

    def test_start_rejects_changed_identity(self):
        session = self.session()
        self.player.getPlayingFile.return_value = 'https://example.com/other.mkv'
        with self.assertRaises(f.FilterError):
            session.start()
        self.assertIsNone(session.thread)


class Packaging(unittest.TestCase):
    def test_all_four_packages_share_code_and_settings(self):
        paths = ['resources/lib/modules/' + name + '.py' for name in
                 ('family_filters', 'family_filter_provider', 'family_filter_kodi', 'player', 'router', 'settings_backup')]
        paths += ['resources/settings.xml', 'resources/language/resource.language.en_gb/strings.po']
        for relative in paths:
            expected = (ROOT / 'omega/plugin.video.umbrella' / relative).read_bytes()
            for version in ('matrix', 'nexus', 'piers'):
                with self.subTest(version=version, path=relative):
                    self.assertEqual((ROOT / version / 'plugin.video.umbrella' / relative).read_bytes(), expected)

    def test_settings_valid_and_disabled_by_default(self):
        root = ET.parse(ROOT / 'omega/plugin.video.umbrella/resources/settings.xml').getroot()
        settings = root.findall('.//setting')
        family = [s for s in settings if s.attrib['id'].startswith('family.')]
        self.assertEqual(len(family), len({s.attrib['id'] for s in family}))
        self.assertEqual(next(s for s in family if s.attrib['id'] == 'family.enabled').findtext('default'), 'false')
        backup = (ROOT / 'omega/plugin.video.umbrella/resources/lib/modules/settings_backup.py').read_text()
        labels = (ROOT / 'omega/plugin.video.umbrella/resources/language/resource.language.en_gb/strings.po').read_text()
        for setting in family:
            self.assertIn(setting.attrib['id'], backup)
            self.assertIn('msgctxt "#%s"' % setting.attrib['label'], labels)

    def test_changed_modules_parse_on_python38(self):
        for path in (ROOT / 'omega/plugin.video.umbrella/resources/lib/modules').glob('family*.py'):
            ast.parse(path.read_text(), feature_version=(3, 8))


if __name__ == '__main__':
    unittest.main()
