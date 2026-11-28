"""Run with: python3 -m unittest discover -s tests -v"""
import ast
import base64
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
from resources.lib.modules import family_filter_provider as provider
from resources.lib.modules import family_filter_timing as timing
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
        self.assertEqual(result['segments'][0]['start'], 10)
        self.assertEqual(result['metadata']['source_offsets'], {'local': 1})
        self.assertEqual(result['metadata']['reference']['time'], 0)
        self.assertIn('data:image/jpeg', result['metadata']['reference']['image'])
        self.assertEqual(result['segments'][0]['action'], 'mute')
        self.assertEqual(result['segments'][1]['action'], 'skip')

    def test_skp_disabled_entries_and_invalid_offsets(self):
        result = f.parse_skp('1 --> 2\nprofanity mute // ignored\n\n3 --> 4\nother')
        self.assertEqual(len(result['segments']), 1)
        with self.assertRaises(f.FilterError):
            f.parse_skp('1 --> 2\nother\n\n{"local": "nan"}')

    def test_skp_blur_overrides_audio_and_coordinates_do_not_set_severity(self):
        for label in ('violence 2 blur audio', 'violence BLU [3, 2, 1, 1] 2 mute',
                      'violence [3, 2, 1, 1] 2 blur'):
            with self.subTest(label=label):
                data = f.parse_skp('10 --> 15\n' + label)
                row = data['segments'][0]
                self.assertEqual((row['action'], row['severity']), ('skip', 'medium'))
                timeline = f.compile_timeline(data, {'violence': 2}, padding=0, mute=True)
                self.assertEqual(timeline['skip'], [(10, 15)])
                self.assertEqual(timeline['mute'], [])
                self.assertEqual(f.compile_timeline(data, {'violence': 0}, padding=0,
                                                   mute=True, allow_empty=True)['skip'], [])

    def test_skp_blur_in_comments_does_not_override_audio(self):
        data = f.parse_skp('10 --> 15\nprofanity 2 audio (blur was not requested)')
        self.assertEqual(data['segments'][0]['action'], 'mute')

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
        self.assertEqual((data['metadata']['cue_count'], data['metadata']['word_count'],
                          data['metadata']['matched_term_count']), (4, 4, 2))
        phrase_first = f.subtitle_mutes('1\n00:00:01,000 --> 00:00:02,000\ndamn it!', 'damn, damn it')
        self.assertEqual(phrase_first['metadata']['matched_term_count'], 1)
        self.assertEqual(len(phrase_first['segments']), 1)

    def test_words_are_literal_and_unicode_normalized(self):
        data = f.subtitle_mutes('0:01 --> 0:02\nＦＵＣＫ', 'fuck')
        self.assertEqual(len(data['segments']), 1)
        self.assertEqual(f.subtitle_mutes('0:01 --> 0:02\nhello', '.*')['segments'], [])

    def test_webvtt_identifiers_settings_and_notes(self):
        text = ('WEBVTT\n\nNOTE a comment\nnot a cue\n\nSTYLE\n::cue {color: red}\n\n'
                'some-id\n00:04.000 --> 00:06.000 align:start position:10%\n<v Alice>DAMN</v>\n\n'
                '00:07.000 --> 00:09.000\nhello')
        result = f.subtitle_mutes(text, 'damn')
        self.assertEqual([(x['start'], x['end']) for x in result['segments']], [(4, 6)])
        self.assertEqual(result['metadata']['format'], 'WebVTT')

    def test_webvtt_unsafe_or_malformed_timing_rejected(self):
        for text in ('WEBVTT\nX-TIMESTAMP-MAP=LOCAL:00:00.000,MPEGTS:900000\n\n00:01 --> 00:02\ndamn',
                     'WEBVTT\n\n00:01 --> \ndamn', 'WEBVTT\n00:01 --> 00:02\ndamn',
                     'WEBVTT\n\n00:03 --> 00:02\ndamn'):
            with self.subTest(text=text), self.assertRaises(f.FilterError):
                f.subtitle_mutes(text, 'damn')

    def test_revision_changes_when_source_file_changes(self):
        first = f.parse_file('1 2 0', '.edl')['metadata']['fingerprint']
        second = f.parse_file('1 3 0', '.edl')['metadata']['fingerprint']
        self.assertNotEqual(first, second)

    def test_episode_mcf_metadata_preserved(self):
        result = f.parse_mcf('WEBVTT MovieContentFilter 1.1.0\n\nNOTE\ntype episode\nseason 2\nepisode 3\n\n'
                             '1 --> 2\nlanguage=high=audio')
        self.assertEqual(result['metadata']['episode'], '3')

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


class Timing(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = str(Path(self.temp.name) / 'timing.db')
        self.data = f.parse_file('10 15 0', '.edl')

    def test_roundtrip_forget_and_unknown(self):
        self.assertIsNone(timing.read_timing(self.path, 'unknown'))
        self.assertTrue(timing.save_timing(self.path, 'key', 1.25, -0.5))
        self.assertEqual(timing.read_timing(self.path, 'key'), (1.25, -0.5))
        self.assertTrue(timing.forget_timing(self.path, 'key'))
        self.assertIsNone(timing.read_timing(self.path, 'key'))

    def test_timing_key_binds_stream_identity_revision_and_subtitles(self):
        identity = ['episode', 'tt1234567', 'show', 1, 2]
        key = timing.timing_key('https://example/a?token=secret', identity, self.data)
        cases = [timing.timing_key('https://example/b?token=secret', identity, self.data),
                 timing.timing_key('https://example/a?token=new', identity, self.data),
                 timing.timing_key('https://example/a?token=secret', identity[:-1] + [3], self.data),
                 timing.timing_key('https://example/a?token=secret', identity, f.parse_file('10 16 0', '.edl')),
                 timing.timing_key('https://example/a?token=secret', identity, self.data,
                                  f.subtitle_mutes('10 --> 12\ndamn', 'damn'))]
        self.assertTrue(all(other != key for other in cases))
        self.assertEqual(len(key), 64)
        timing.save_timing(self.path, key, 0, 0)
        self.assertNotIn(b'secret', Path(self.path).read_bytes())

    def test_unwritable_cache_and_invalid_offsets(self):
        invalid = str(Path(self.temp.name) / 'missing' / 'cache.db')
        self.assertFalse(timing.save_timing(invalid, 'key', 0, 0))
        self.assertIsNone(timing.read_timing(invalid, 'key'))
        for value in ('nan', 'inf', 3601, -3601):
            with self.assertRaises(f.FilterError):
                timing.save_timing(self.path, 'key', value, 0)

    def test_episode_identity_rejects_contradictions_and_show_id_as_episode(self):
        for metadata, filename in [({'type': 'movie'}, ''), ({'season': 3}, ''), ({'episode': 4}, ''),
                                   ({'showimdb': 'tt7654321'}, ''), ({'imdb': 'tt1234567'}, ''),
                                   ({}, 'Show.S02E04.edl'), ({}, 'Show.S02E03E04.skp'),
                                   ({}, 'Show.S02E03-04.mkv')]:
            with self.subTest(metadata=metadata, filename=filename), self.assertRaises(f.FilterError):
                timing.validate_identity('episode', 'tt1234567', 2, 3, metadata, filename)
        timing.validate_identity('episode', 'tt1234567', 2, 3,
                                 {'imdb': 'tt7654321', 'season': '2', 'episode': '3'},
                                 'Show.S02E03.skp', 'tt7654321')

    def test_movie_cannot_use_episode_filter(self):
        with self.assertRaises(f.FilterError):
            timing.validate_identity('movie', 'tt1234567', None, None, {'type': 'episode'})

    def test_season_zero_supported_but_episode_zero_or_combined_rejected(self):
        timing.validate_identity('episode', 'tt1234567', 0, 1, {})
        for season, episode in [(1, 0), ('1-2', 1), (1, '2/3'), (None, 1)]:
            with self.assertRaises(f.FilterError):
                timing.validate_identity('episode', 'tt1234567', season, episode, {})

    def test_alignment_and_drift_rejection(self):
        self.assertEqual(timing.alignment_offset(10, '00:12.5'), 2.5)
        self.assertEqual(timing.alignment_offset(10, '12.5', '10:00', '10:02.6'), 2.5)
        for args in [(10, '12.5', '10:00', '10:05'), (10, '12.5', '20', '22.5'), (10, 'nan')]:
            with self.assertRaises(f.FilterError):
                timing.alignment_offset(*args)

    def test_reference_image_bounds(self):
        raw = (ROOT / 'omega/plugin.video.umbrella/resources/skins/Default/media/common/umbwhite.png').read_bytes()
        uri = 'data:image/png;base64,' + base64.b64encode(raw).decode()
        self.assertEqual(timing.reference_image(uri), (raw, 'png'))
        for bad in ('https://example/shot.png', 'data:image/svg+xml;base64,PHN2Zz4=',
                    'data:image/jpeg;base64,YWJj', 'data:image/png;base64,%%%%',
                    'data:image/png;base64,' + 'A' * 700001):
            with self.subTest(bad=bad[:40]), self.assertRaises(f.FilterError):
                timing.reference_image(bad)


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
        self.assertEqual(self.backend.seeks, [15, 15.5])

    def test_princess_bride_endpoint_bounce_is_bounded(self):
        engine = f.PlaybackFilter({'skip': [(251.72, 256.87)], 'mute': []}, self.backend)
        for i, position in enumerate((252, 257, 256, 257, 256, 257)):
            engine.tick(position, 6000, i * .25)
        with self.assertRaisesRegex(f.FilterError, 'Repeated seeks'):
            engine.tick(256, 6000, 1.5)
        self.assertEqual(self.backend.seeks, [256.87, 257.37, 257.87])
        self.assertTrue(self.backend.audio)
        self.assertFalse(self.backend.captions)

    def test_retry_can_clear_the_boundary(self):
        self.engine.tick(11, 100, 0)
        self.engine.tick(15, 100, .1)
        self.engine.tick(14.9, 100, .2)
        self.engine.tick(15.5, 100, .3)
        self.engine.tick(17, 100, 2)
        self.assertEqual(self.backend.seeks, [15, 15.5])
        self.assertIsNone(self.engine.seek_guard)
        self.assertFalse(self.backend.audio)

    def test_rewind_before_cut_resets_attempt_budget(self):
        self.engine.tick(11, 100, 0)
        self.engine.tick(15, 100, .1)
        self.engine.tick(9, 100, .2)
        self.engine.tick(11, 100, 1)
        self.assertEqual(self.backend.seeks, [15, 15])

    def test_progress_past_cut_rearms_for_later_rewind(self):
        self.engine.tick(11, 100, 0)
        self.engine.tick(17, 100, .1)
        self.engine.tick(12, 100, 1)
        self.assertEqual(self.backend.seeks, [15, 15])

    def test_bounce_budget_does_not_reset_just_because_time_passes(self):
        self.engine.tick(11, 100, 0)
        self.engine.tick(15, 100, .1)
        self.engine.tick(14.9, 100, 100)
        self.engine.tick(15, 100, 100.1)
        self.engine.tick(14.9, 100, 200)
        self.engine.tick(15, 100, 200.1)
        with self.assertRaisesRegex(f.FilterError, 'Repeated seeks'):
            self.engine.tick(14.9, 100, 300)
        self.assertEqual(len(self.backend.seeks), 3)

    def test_retry_overlapping_next_cut_does_not_bypass_it(self):
        engine = f.PlaybackFilter({'skip': [(10, 15), (15.25, 18)], 'mute': []}, self.backend)
        engine.tick(11, 100, 0)
        engine.tick(15, 100, .1)
        engine.tick(14.9, 100, .2)
        engine.tick(15.5, 100, .3)
        self.assertEqual(self.backend.seeks, [15, 15.5, 18])
        self.assertTrue(self.backend.audio)

    def test_retry_reaching_eof_stops_instead_of_seeking_past_it(self):
        engine = f.PlaybackFilter({'skip': [(10, 15)], 'mute': []}, self.backend)
        engine.tick(11, 15.25, 0)
        engine.tick(15, 15.25, .1)
        engine.tick(14.9, 15.25, .2)
        self.assertEqual(self.backend.seeks, [15])
        self.assertEqual(self.backend.stops, 1)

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

    def test_wrong_runtime_rejected(self):
        with self.assertRaisesRegex(f.FilterError, 'extend beyond'):
            self.engine.tick(0, 24, 0)

    def test_zero_startup_duration_recovers(self):
        self.engine.tick(0, 0, 100)
        self.engine.tick(1, 0, 101)
        self.engine.tick(2, 100, 102)
        self.engine.tick(10, 100, 110)
        self.assertTrue(self.engine.duration_ready)
        self.assertEqual(self.backend.seeks, [15])

    def test_unknown_duration_has_bounded_wall_clock_grace(self):
        self.engine.tick(0, 0, 100)
        self.engine.tick(0, 0, 104.99)
        with self.assertRaisesRegex(f.FilterError, 'unavailable after 5 seconds'):
            self.engine.tick(0, 0, 105)

    def test_opening_skip_applies_before_duration_arrives(self):
        engine = f.PlaybackFilter({'skip': [(0, 10)], 'mute': []}, self.backend)
        engine.tick(0, 0, 100)
        self.assertEqual(self.backend.seeks, [10])
        self.assertEqual(self.backend.stops, 0)
        self.assertTrue(self.backend.audio)
        self.assertFalse(self.backend.captions)
        engine.tick(10, 100, 100.1)
        self.assertFalse(self.backend.audio)
        self.assertTrue(self.backend.captions)

    def test_opening_mute_applies_before_duration_arrives(self):
        engine = f.PlaybackFilter({'skip': [], 'mute': [(0, 3)]}, self.backend)
        engine.tick(0, 0, 100)
        self.assertTrue(self.backend.audio)
        self.assertFalse(self.backend.captions)
        engine.tick(3, 0, 103)
        self.assertFalse(self.backend.audio)
        self.assertTrue(self.backend.captions)

    def test_unknown_duration_does_not_bypass_seek_deadline(self):
        self.engine.tick(11, 0, 100)
        with self.assertRaisesRegex(f.FilterError, 'did not complete'):
            self.engine.tick(11, 0, 102)
        self.assertTrue(self.backend.audio)

    def test_delayed_duration_still_checks_all_ranges(self):
        self.engine.tick(0, 0, 100)
        with self.assertRaisesRegex(f.FilterError, 'extend beyond'):
            self.engine.tick(1, 24, 101)

    def test_loss_of_previously_known_duration_stops(self):
        self.engine.tick(0, 100, 100)
        with self.assertRaisesRegex(f.FilterError, 'lost the movie duration'):
            self.engine.tick(1, 0, 100.1)

    def test_invalid_position_is_not_treated_as_startup_grace(self):
        for value in (-1.001, float('nan'), float('inf'), 86401, True, None):
            with self.subTest(value=value), self.assertRaisesRegex(f.FilterError, 'playback position'):
                self.engine.tick(value, 0, 100)

    def test_invalid_duration_is_not_treated_as_startup_grace(self):
        for value in (-1, float('nan'), float('inf'), 86401, True, None):
            with self.subTest(value=value), self.assertRaisesRegex(f.FilterError, 'movie duration'):
                self.engine.tick(0, value, 100)

    def test_reported_negative_preroll_recovers(self):
        self.engine.tick(-0.132, 0, 100)
        self.engine.tick(0, 100, 100.1)
        self.engine.tick(10, 100, 110)
        self.assertEqual(self.backend.seeks, [15])

    def test_negative_preroll_still_enforces_opening_skip(self):
        engine = f.PlaybackFilter({'skip': [(0, 10)], 'mute': []}, self.backend)
        engine.tick(-0.132, 100, 100)
        self.assertEqual(self.backend.seeks, [10])
        self.assertTrue(self.backend.audio)
        self.assertFalse(self.backend.captions)
        engine.tick(10, 100, 100.1)
        self.assertFalse(self.backend.audio)

    def test_negative_preroll_still_enforces_opening_mute(self):
        engine = f.PlaybackFilter({'skip': [], 'mute': [(0, 3)]}, self.backend)
        engine.tick(-1, 100, 100)
        self.assertTrue(self.backend.audio)
        self.assertFalse(self.backend.captions)
        engine.tick(3, 100, 103)
        self.assertFalse(self.backend.audio)
        self.assertTrue(self.backend.captions)

    def test_negative_preroll_does_not_reset_startup_deadline(self):
        self.engine.tick(-0.132, 100, 100)
        self.engine.tick(0, 100, 101)
        self.engine.tick(-0.1, 100, 104.99)
        with self.assertRaisesRegex(f.FilterError, 'negative playback position after startup'):
            self.engine.tick(-0.1, 100, 105)

    def test_negative_preroll_does_not_bypass_seek_deadline(self):
        engine = f.PlaybackFilter({'skip': [(0, 10)], 'mute': []}, self.backend)
        engine.tick(-0.132, 0, 100)
        with self.assertRaisesRegex(f.FilterError, 'did not complete'):
            engine.tick(-0.1, 0, 102)
        self.assertTrue(self.backend.audio)

    def test_negative_filter_timestamps_remain_invalid(self):
        with self.assertRaises(f.FilterError):
            f.parse_edl('-0.132 10 0')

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

    def test_missing_is_distinct_from_failure(self):
        for status, body, expected in [(404, b'', provider.NoFilters),
                (200, json.dumps(dict(self.data, segments=[])).encode(), provider.NoFilters),
                (503, b'', f.FilterError),
                (200, json.dumps(dict(self.data, imdbId='tt7654321', segments=[])).encode(), f.FilterError)]:
            self.response.status_code = status
            self.response.iter_content.return_value = [body]
            with self.subTest(status=status, body=body), self.assertRaises(expected) as caught:
                fetch_cleanstream('https://example.com', 'tt1234567', self.cache, self.get)
            self.assertIs(type(caught.exception), expected)

    def test_status_cache_lifetimes_and_classification(self):
        for state, error, ttl in [('available', None, 86400),
                ('missing', provider.NoFilters('missing'), 600),
                ('unavailable', f.FilterError('failed'), 60)]:
            url = 'https://%s.example.com' % state
            with self.subTest(state=state), patch.object(provider, 'fetch_cleanstream', side_effect=error) as fetch:
                with patch.object(provider.time, 'time', return_value=100000):
                    self.assertEqual(provider.availability(url, 'tt1234567', self.cache), state)
                with patch.object(provider.time, 'time', return_value=100000 + ttl - 1):
                    self.assertEqual(provider.availability(url, 'tt1234567', self.cache), state)
                fetch.assert_called_once()
                with patch.object(provider.time, 'time', return_value=100000 + ttl):
                    self.assertEqual(provider.availability(url, 'tt1234567', self.cache), state)
                self.assertEqual(fetch.call_count, 2)

    def test_status_keys_include_server_and_movie(self):
        with patch.object(provider, 'fetch_cleanstream') as fetch:
            for url, imdb in [('https://a.example.com', 'tt1234567'),
                              ('https://b.example.com', 'tt1234567'),
                              ('https://a.example.com', 'tt7654321')]:
                self.assertEqual(provider.availability(url, imdb, self.cache), 'available')
            self.assertEqual(fetch.call_count, 3)

    def test_status_works_without_writable_cache(self):
        with patch.object(provider, 'fetch_cleanstream') as fetch:
            self.assertEqual(provider.availability('https://example.com', 'tt1234567',
                str(Path(self.temp.name) / 'nonexistent' / 'cache.db')), 'available')
            fetch.assert_called_once()

    def test_status_payload_reused_for_playback(self):
        with patch.dict(sys.modules, {'requests': Mock(get=self.get)}):
            self.assertEqual(provider.availability('https://example.com', 'tt1234567', self.cache), 'available')
            result = fetch_cleanstream('https://example.com', 'tt1234567', self.cache)
        self.assertEqual(len(result['segments']), 1)
        self.get.assert_called_once()


class SourceStatus(unittest.TestCase):
    def setUp(self):
        self.values = {'family.enabled': 'true', 'family.cleanstream': 'true', 'family.show_status': 'true'}
        self.control = Mock(dataPath='/unused')
        self.control.setting.side_effect = lambda key: self.values.get(key, '')
        with patch.dict(sys.modules, {'xbmcvfs': Mock(), 'resources.lib.modules.control': self.control}):
            spec = importlib.util.spec_from_file_location('status_under_test',
                ROOT / 'omega/plugin.video.umbrella/resources/lib/modules/family_filter_status.py')
            self.module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(self.module)
        self.thread_patch = patch.object(self.module, 'Thread')
        self.thread = self.thread_patch.start()
        self.addCleanup(self.thread_patch.stop)
        self.lookup_patch = patch.object(self.module, 'availability', return_value='available')
        self.lookup = self.lookup_patch.start()
        self.addCleanup(self.lookup_patch.stop)
        self.window = Mock()
        self.meta = {'imdb': 'tt1234567', 'mediatype': 'movie'}

    def status(self, meta=None):
        return self.module.SourceStatus(self.window, self.meta if meta is None else meta)

    def last_text(self):
        return self.window.setProperty.call_args.args[1]

    def test_starts_once_in_background(self):
        status = self.status()
        status.start()
        status.start()
        self.assertIn('Checking', self.last_text())
        self.lookup.assert_not_called()
        self.thread.assert_called_once_with(target=status._lookup, args=('tt1234567',))
        self.thread.return_value.start.assert_called_once()
        self.assertTrue(self.thread.return_value.daemon)
        status._lookup('tt1234567')
        self.assertIn('timing unverified', self.last_text())
        self.lookup.assert_called_once_with('https://cleanstream.elfhosted.com', 'tt1234567',
                                            '/unused/family_filters.db')

    def test_closed_window_cannot_be_updated_by_late_result(self):
        status = self.status()
        status.start()
        status.close()
        self.window.reset_mock()
        status._lookup('tt1234567')
        status.start()
        self.window.setProperty.assert_not_called()
        self.thread.return_value.join.assert_not_called()

    def test_episode_identity_never_sent_as_movie(self):
        for metadata in [dict(self.meta, mediatype='episode'), dict(self.meta, episode=2),
                         dict(self.meta, mediatype='tvshow'), dict(self.meta, mediatype='season')]:
            with self.subTest(metadata=metadata):
                self.status(metadata).start()
                self.assertIn('CleanStream: unsupported', self.last_text())
                self.assertIn('exact-episode', self.last_text())
        self.thread.assert_not_called()
        self.lookup.assert_not_called()

    def test_disabled_indicator_never_looks_up(self):
        self.values['family.show_status'] = 'false'
        self.status().start()
        self.assertEqual(self.last_text(), '')
        self.thread.assert_not_called()

    def test_disabled_provider_never_looks_up(self):
        self.values['family.cleanstream'] = 'false'
        self.status().start()
        self.assertIn('disabled', self.last_text())
        self.thread.assert_not_called()

    def test_invalid_or_absent_identity_never_looks_up(self):
        for metadata in [None, {}, dict(self.meta, imdb='../other'), dict(self.meta, mediatype='music')]:
            self.module.SourceStatus(self.window, metadata).start()
        self.thread.assert_not_called()

    def test_available_does_not_mean_filtering_enabled(self):
        self.values['family.enabled'] = 'false'
        self.status()._lookup('tt1234567')
        self.assertIn('filtering off', self.last_text())
        self.assertIn('timing unverified', self.last_text())

    def test_missing_and_failure_messages_differ(self):
        status = self.status()
        self.lookup.return_value = 'missing'
        status._lookup('tt1234567')
        self.assertIn('No CleanStream filters found', self.last_text())
        self.lookup.side_effect = RuntimeError('failure')
        status._lookup('tt1234567')
        self.assertIn('lookup failed', self.last_text())

    def test_metadata_is_copied_and_window_failure_is_harmless(self):
        status = self.status()
        self.meta['imdb'] = 'tt7654321'
        self.window.setProperty.side_effect = RuntimeError('closed')
        status.start()
        self.thread.assert_called_once_with(target=status._lookup, args=('tt1234567',))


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
        self.control.dialog.yesnocustom.return_value = 1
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

    def test_provider_menu_respects_availability(self):
        choices = dict(self.kodi.provider_choices(self.player, 'missing', 'missing'))
        self.assertNotIn('cleanstream', choices)
        self.assertNotIn('videoskip_online', choices)
        self.assertIn('videoskip', choices)
        self.assertIn('import', choices)
        choices = dict(self.kodi.provider_choices(self.player, 'available', 'available'))
        self.assertIn('review filters', choices['cleanstream'])
        self.assertIn('choose filters', choices['videoskip_online'])
        choices = dict(self.kodi.provider_choices(self.player, 'unavailable', 'unchecked'))
        self.assertIn('availability unknown', choices['cleanstream'])
        self.assertIn('availability unknown', choices['videoskip_online'])
        self.assertIn('unfiltered', choices)
        audit_choices = dict(self.kodi.provider_choices(self.player, 'available', 'available', audit=True))
        self.assertNotIn('unfiltered', audit_choices)

    def test_startup_unfiltered_option_requires_confirmation_and_keeps_setting(self):
        choices = self.kodi.provider_choices(self.player, 'unknown', 'unknown')
        unfiltered_idx = [k for k, _ in choices].index('unfiltered')
        # Declining confirmation returns to menu; cancelling still blocks playback.
        self.control.dialog.select.side_effect = [unfiltered_idx, -1]
        self.control.dialog.yesno.return_value = False
        with self.assertRaisesRegex(f.FilterError, 'cancelled'):
            self.kodi.prepare(self.player, 'https://example.com/movie.mkv')
        self.control.dialog.yesno.assert_called_once()
        # Confirming plays unfiltered for this playback only without disabling global setting.
        self.control.dialog.select.side_effect = [unfiltered_idx]
        self.control.dialog.yesno.return_value = True
        self.assertIsNone(self.kodi.prepare(self.player, 'https://example.com/movie.mkv'))
        self.control.setSetting.assert_not_called()
        self.control.notification.assert_called()

    def test_edit_words_saves_valid_input_and_ignores_cancel_or_invalid(self):
        self.properties['umbrella_settings'] = json.dumps({'family.words': 'old'})
        self.control.dialog.input.return_value = 'damn, heck'
        self.kodi.edit_subtitle_words()
        self.control.setSetting.assert_called_once_with('family.words', 'damn, heck')
        self.assertEqual(json.loads(self.properties['umbrella_settings'])['family.words'], 'damn, heck')
        self.control.setSetting.reset_mock()
        for value in ('', ',,,', 'x' * 101):
            self.control.dialog.input.return_value = value
            self.kodi.edit_subtitle_words()
        self.control.setSetting.assert_not_called()

    def test_edit_words_returns_to_chooser(self):
        self.values['family.enabled'] = 'true'
        self.control.dialog.input.return_value = 'damn, heck'
        edit_idx = [k for k, _ in self.kodi.provider_choices(self.player, 'missing', 'missing')].index('edit_words')
        with patch.object(self.kodi, 'cached_provider_states', return_value=('missing', 'missing')):
            self.control.dialog.select.side_effect = [edit_idx, -1]
            with self.assertRaisesRegex(f.FilterError, 'cancelled'):
                self.kodi.prepare(self.player, 'https://example.com/movie.mkv')
        self.control.setSetting.assert_called_once_with('family.words', 'damn, heck')

    def test_subtitle_review_shows_match_counts(self):
        self.values['family.preferred'] = '4'
        self.import_file('movie.srt', '1\n00:00:01,000 --> 00:00:02,000\ndamn\n\n'
                         '2\n00:00:03,000 --> 00:00:04,000\nhello')
        self.kodi.prepare(self.player, 'https://example.com/movie.mkv')
        review = self.control.dialog.textviewer.call_args.args[1]
        self.assertIn('1 configured terms | 1 distinct matches | 1 / 2 cues matched', review)

    def test_provider_states_use_matching_fresh_cache_only(self):
        import hashlib
        import sqlite3
        from resources.lib.modules.family_filter_discovery import identity
        self.player.meta = {'title': 'Example'}
        with tempfile.TemporaryDirectory() as directory:
            self.control.dataPath = directory
            self.assertEqual(self.kodi.cached_provider_states(self.player), ('unknown', 'unknown'))
            self.assertFalse((Path(directory) / 'family_filters.db').exists())
            key = hashlib.sha256(json.dumps(identity(dict(self.player.meta, mediatype='movie',
                imdb=self.player.imdb)), sort_keys=True).encode()).hexdigest()
            from contextlib import closing
            with closing(sqlite3.connect(str(Path(directory) / 'family_filters.db'))) as conn, conn as db:
                db.execute('CREATE TABLE filter_status (url TEXT, fetched REAL, state TEXT)')
                db.execute('CREATE TABLE videoskip_status (key TEXT, fetched REAL, result TEXT)')
                db.execute('INSERT INTO filter_status VALUES (?, ?, ?)',
                           ('https://cleanstream.elfhosted.com/api/filters/tt1234567', 1000, 'missing'))
                db.execute('INSERT INTO videoskip_status VALUES (?, ?, ?)',
                           (key, 1000, json.dumps(dict(state='missing', entries=[], partial=False))))
            with patch.object(self.kodi.time, 'time', return_value=1100):
                self.assertEqual(self.kodi.cached_provider_states(self.player), ('missing', 'missing'))
            with patch.object(self.kodi.time, 'time', return_value=5001):
                self.assertEqual(self.kodi.cached_provider_states(self.player), ('unknown', 'unknown'))

    def test_disabled_never_prompts_or_fetches(self):
        self.values['family.enabled'] = 'false'
        self.assertIsNone(self.kodi.prepare(self.player, 'https://example.com/movie.mkv'))
        self.control.dialog.select.assert_not_called()
        self.assertFalse(self.kodi.block_direct())

    def test_audit_is_one_shot_and_requires_unfiltered_confirmation(self):
        self.values.update({'family.audit_next': '2', 'family.preferred': '3', 'family.other': '0',
                            'family.remember_timing': 'true'})
        self.import_file('movie.edl', '10 15 0')
        with patch.object(self.kodi, 'save_timing') as save:
            session = self.kodi.prepare(self.player, 'https://example.com/movie.mkv')
        self.assertIsInstance(session, self.kodi.AuditSession)
        self.assertEqual(session.timeline, {'skip': [], 'mute': []})
        self.assertEqual(session.engine.model.rows[0]['action'], None)
        self.control.setSetting.assert_called_with('family.audit_next', '0')
        self.assertEqual(self.control.dialog.yesnocustom.call_args.kwargs['yeslabel'], 'Start unfiltered audit')
        self.assertIn('WILL play', self.control.dialog.yesnocustom.call_args.args[1])
        self.assertEqual(session.safe_resume(12), 12)
        save.assert_not_called()

    def test_cancelled_audit_does_not_start_and_still_resets(self):
        self.values.update({'family.audit_next': '1', 'family.preferred': '3'})
        self.import_file('movie.edl', '10 15 0')
        self.control.dialog.yesnocustom.return_value = 0
        with self.assertRaisesRegex(f.FilterError, 'cancelled'):
            self.kodi.prepare(self.player, 'https://example.com/movie.mkv')
        self.control.setSetting.assert_called_with('family.audit_next', '0')
        self.player.play.assert_not_called()

    def test_audit_ticks_never_seek_mute_or_hide_subtitles(self):
        rows = [dict(start=10, end=15, action='skip', original_action='skip', category='other',
                     severity='unrated', label='Example', selection='selected', source='test')]
        session = self.kodi.AuditSession(self.player, {'skip': [(10, 15)], 'mute': []},
                                         'https://example.com/movie.mkv', rows, 'all')
        overlay = Mock(ready=True, window_id=13001)
        session.engine.window = overlay
        session.engine.tick(12, 100, 0)
        session.engine.tick(16, 100, 1)
        session.engine.close()
        self.player.seekTime.assert_not_called()
        self.player.showSubtitles.assert_not_called()
        self.xbmc.executeJSONRPC.assert_not_called()
        self.player.stop.assert_not_called()
        overlay.close.assert_called_once()

    def audit_command_session(self):
        from resources.lib.modules.family_filter_audit import audit_rows
        data = f.parse_edl('10 15 0\n30 35 1')
        session = self.kodi.AuditSession(self.player, f.compile_timeline(data),
            'https://example.com/movie.mkv', audit_rows(data), 'all')
        self.properties[self.kodi.OWNER] = session.token
        session.path = self.player.getPlayingFile()
        self.player.getTime.return_value = 0
        return session

    def test_audit_next_is_explicit_and_rapid_clicks_advance(self):
        session = self.audit_command_session()
        session.engine.alignment_status = 'Seek requested: 20.000s.'
        session.command('next')
        self.assertEqual(session.engine.alignment_status, '')
        session.command('next')
        self.assertEqual([call.args[0] for call in self.player.seekTime.call_args_list], [6.5, 26.5])
        session.command('next')
        self.assertEqual(self.player.seekTime.call_count, 2)
        self.control.notification.assert_called_once()
        self.xbmc.executeJSONRPC.assert_not_called()
        session.command('pause')
        self.player.pause.assert_called_once()
        session.engine.alignment_status = 'Seek requested: 21.000s.'
        session.command('view')
        self.assertEqual(session.engine.alignment_status, '')
        self.assertEqual(session.engine.model.mode, 'current')
        session.command('stop')
        self.player.stop.assert_called_once()

    def test_stale_audit_commands_never_touch_new_session(self):
        session = self.audit_command_session()
        self.properties[self.kodi.OWNER] = 'new-session'
        session.command('next')
        session.command('stop')
        self.player.seekTime.assert_not_called()
        self.player.stop.assert_not_called()
        overlay = Mock()
        session.engine.window = overlay
        session.close()
        overlay.close.assert_called_once()
        self.assertEqual(self.properties[self.kodi.OWNER], 'new-session')

    def test_lost_overlay_or_changed_stream_fails_closed(self):
        session = self.audit_command_session()
        session.engine.window = Mock(ready=True, window_id=13001)
        self.xbmc.getCondVisibility.return_value = False
        with self.assertRaisesRegex(f.FilterError, 'overlay closed'):
            session.engine.tick(12, 100, 0)
        self.player.getPlayingFile.return_value = 'https://example.com/other.mkv'
        session.command('next')
        self.player.seekTime.assert_not_called()
        self.player.stop.assert_called_once()

    def test_audit_worker_stops_when_overlay_is_lost(self):
        session = self.audit_command_session()
        overlay = Mock(ready=True, window_id=13001)
        session.engine.window = overlay
        self.xbmc.getCondVisibility.return_value = False
        self.player.isPlaying.return_value = True
        self.player.getTime.return_value = 12
        self.player.getTotalTime.return_value = 100
        session._run()
        self.player.stop.assert_called_once()
        overlay.close.assert_called_once()
        self.assertNotIn(self.kodi.OWNER, self.properties)
        self.assertIn('overlay closed', self.control.dialog.ok.call_args.args[1])
        self.xbmc.executeJSONRPC.assert_not_called()

    def test_audit_worker_runs_unfiltered_and_cleans_up_after_eof(self):
        session = self.audit_command_session()
        overlay = Mock(ready=True, window_id=13001)
        session.engine.window = overlay
        self.xbmc.getCondVisibility.return_value = True
        self.player.isPlaying.side_effect = [True, True, False]
        self.player.getTime.side_effect = [12, 32]
        self.player.getTotalTime.return_value = 100
        session._run()
        self.player.seekTime.assert_not_called()
        self.player.stop.assert_not_called()
        self.player.showSubtitles.assert_not_called()
        self.xbmc.executeJSONRPC.assert_not_called()
        overlay.close.assert_called_once()
        self.assertNotIn(self.kodi.OWNER, self.properties)

    def test_episode_audit_keeps_episode_identity_checks(self):
        self.values.update({'family.audit_next': '2', 'family.preferred': '3'})
        self.player.media_type = 'episode'
        self.player.season, self.player.episode = '2', '3'
        self.control.dialog.yesno.return_value = True
        self.import_file('show.S02E03.edl', '10 15 0')
        session = self.kodi.prepare(self.player, 'https://example.com/show.S02E03.mkv')
        self.assertIsInstance(session, self.kodi.AuditSession)
        self.import_file('show.S02E04.edl', '10 15 0')
        with self.assertRaisesRegex(f.FilterError, 'different episode'):
            self.kodi.prepare(self.player, 'https://example.com/show.S02E03.mkv')

    def test_audit_combines_subtitle_and_disabled_scene_predictions(self):
        self.values.update({'family.audit_next': '2', 'family.preferred': '3',
                            'family.other': '0', 'family.subtitles': 'true', 'family.mute': 'false'})
        self.import_file('movie.edl', '10 15 0')
        subtitles = f.subtitle_mutes('1\n00:00:20,000 --> 00:00:22,000\ndamn', 'damn')
        with patch.object(self.kodi, 'load_subtitles', return_value=subtitles):
            session = self.kodi.prepare(self.player, 'https://example.com/movie.mkv')
        self.assertEqual(session.timeline, {'skip': [], 'mute': [(20, 22)]})
        self.assertEqual([row['action'] for row in session.engine.model.rows], [None, 'mute'])

    def alignment_session(self):
        session = self.audit_command_session()
        session.alignment = dict(reference={'time': 10, 'image': 'test'}, scene_offset=0, subtitle_offset=2,
                                 data=f.parse_edl('10 15 0'), padding=0, cache_path='/unused', key='exact-stream')
        self.player.getTotalTime.return_value = 100
        return session

    def test_alignment_failure_stops_without_saving(self):
        from resources.lib.modules import family_filter_alignment as alignment
        session = self.alignment_session()
        with patch.object(alignment, 'scan', side_effect=f.FilterError('No video pixels')), patch.object(self.kodi, 'save_timing') as save:
            session._align()
        self.player.stop.assert_called_once()
        save.assert_not_called()
        self.assertIn('No timing was saved', self.control.dialog.ok.call_args.args[1])

    def test_alignment_cancel_or_new_owner_does_not_stop_new_video(self):
        from resources.lib.modules import family_filter_alignment as alignment
        session = self.alignment_session()
        self.properties[self.kodi.OWNER] = 'new-owner'
        with patch.object(alignment, 'scan', side_effect=f.FilterError('cancelled')), patch.object(self.kodi, 'save_timing') as save:
            session._align()
        self.player.stop.assert_not_called()
        save.assert_not_called()
        self.control.dialog.ok.assert_not_called()

    def test_alignment_success_requires_preview_and_save_confirmation(self):
        from resources.lib.modules import family_filter_alignment as alignment
        session = self.alignment_session()
        preview = Mock()
        self.control.dialog.yesno.return_value = True
        with patch.object(alignment, 'scan', return_value={'offset': 3, 'actual': 13, 'preview': 'data:image/png;base64,test'}), \
                patch.dict(sys.modules, {'resources.lib.modules.family_filter_reference': Mock(show_reference=preview)}), \
                patch.object(self.kodi, 'save_timing', return_value=True) as save:
            session._align()
        self.player.stop.assert_called_once()
        preview.assert_called_once()
        save.assert_called_once_with('/unused', 'exact-stream', 3, 2)
        self.control.setSetting.assert_called_with('family.remember_timing', 'true')

    def test_rejected_alignment_does_not_save(self):
        from resources.lib.modules import family_filter_alignment as alignment
        session = self.alignment_session()
        self.control.dialog.yesno.return_value = False
        with patch.object(alignment, 'scan', return_value={'offset': 3, 'actual': 13, 'preview': 'data:image/png;base64,test'}), \
                patch.dict(sys.modules, {'resources.lib.modules.family_filter_reference': Mock()}), \
                patch.object(self.kodi, 'save_timing') as save:
            session._align()
        save.assert_not_called()
        self.control.setSetting.assert_not_called()

    def test_alignment_proposal_outside_video_is_rejected_before_save(self):
        from resources.lib.modules import family_filter_alignment as alignment
        session = self.alignment_session()
        with patch.object(alignment, 'scan', return_value={'offset': 99, 'actual': 109, 'preview': 'unused'}), \
                patch.object(self.kodi, 'save_timing') as save:
            session._align()
        save.assert_not_called()
        self.assertIn('beyond the video', self.control.dialog.ok.call_args.args[1])

    def test_preferred_online_provider_uses_existing_review_and_identity(self):
        from resources.lib.modules import family_filter_videoskip as videoskip
        self.values['family.preferred'] = '5'
        with patch.object(videoskip, 'browse', return_value=self.data) as browse:
            session = self.kodi.prepare(self.player, 'https://example.com/movie.mkv')
        browse.assert_called_once_with(self.player)
        self.assertIsInstance(session, self.kodi.Session)
        self.control.dialog.yesnocustom.assert_called_once()

    def test_preferred_videoskip_bypasses_chooser_not_review(self):
        self.values['family.preferred'] = '2'
        self.import_file('movie.skp', '10 --> 15\nviolence 1')
        session = self.kodi.prepare(self.player, 'https://example.com/movie.mkv')
        self.control.dialog.select.assert_not_called()
        self.assertEqual(self.control.dialog.browseSingle.call_args.args[3], '.skp')
        self.control.dialog.yesnocustom.assert_called_once()
        self.assertEqual(session.timeline['skip'], [(10, 15)])

    def test_videoskip_nudity_alone_covers_combined_category(self):
        self.values.update({'family.preferred': '2', 'family.sex': '0', 'family.nudity': '1'})
        self.import_file('movie.skp', '10 --> 15\nnudity 1')
        session = self.kodi.prepare(self.player, 'https://example.com/movie.mkv')
        self.assertEqual(session.timeline['skip'], [(10, 15)])
        self.assertIn('combines sex/nudity', self.control.dialog.textviewer.call_args.args[1])

    def test_preferred_cleanstream_does_not_silently_fallback(self):
        self.values['family.preferred'] = '1'
        self.player.media_type = 'episode'
        self.player.season, self.player.episode = '2', '3'
        with patch.object(provider, 'fetch_cleanstream') as fetch, self.assertRaisesRegex(f.FilterError, 'preferred provider'):
            self.kodi.prepare(self.player, 'https://example.com/show.S02E03.mkv')
        fetch.assert_not_called()
        self.control.dialog.browseSingle.assert_not_called()

    def test_preferred_cleanstream_fetches_and_still_reviews(self):
        self.values['family.preferred'] = '1'
        with patch.object(provider, 'fetch_cleanstream', return_value=self.data) as fetch:
            self.kodi.prepare(self.player, 'https://example.com/movie.mkv')
        fetch.assert_called_once()
        self.control.dialog.select.assert_not_called()
        self.control.dialog.yesnocustom.assert_called_once()

    def test_episode_import_requires_explicit_identity_confirmation(self):
        self.player.media_type = 'episode'
        self.player.name = 'Show S02E03'
        self.player.season, self.player.episode = '2', '3'
        self.control.dialog.select.side_effect = [0, -1]
        self.import_file('Show.S02E03.edl', '10 15 0')
        self.control.dialog.yesno.return_value = False
        with self.assertRaisesRegex(f.FilterError, 'cancelled'):
            self.kodi.prepare(self.player, 'https://example.com/Show.S02E03.mkv')
        self.control.dialog.yesnocustom.assert_not_called()
        self.control.dialog.select.side_effect = None
        self.control.dialog.select.return_value = 0
        self.control.dialog.yesno.return_value = True
        with patch.object(provider, 'fetch_cleanstream') as fetch:
            session = self.kodi.prepare(self.player, 'https://example.com/Show.S02E03.mkv')
        fetch.assert_not_called()
        self.assertEqual(session.timeline['skip'], [(10, 15)])
        self.assertNotIn('CleanStream', ' '.join(self.control.dialog.select.call_args.args[1]))

    def test_episode_source_filename_mismatch_stops_before_approval(self):
        self.player.media_type = 'episode'
        self.player.season, self.player.episode = '2', '3'
        self.control.dialog.select.return_value = 0
        self.import_file('Show.S02E03.edl', '10 15 0')
        with self.assertRaisesRegex(f.FilterError, 'different episode'):
            self.kodi.prepare(self.player, 'https://example.com/Show.S02E04.mkv')
        self.control.dialog.yesno.assert_not_called()

    def test_additional_episode_subtitle_mismatch_is_rejected(self):
        self.player.media_type = 'episode'
        self.player.season, self.player.episode = '2', '3'
        self.control.dialog.select.side_effect = [0, -1]
        self.control.dialog.yesno.return_value = True
        self.values['family.subtitles'] = 'true'
        self.import_file('Show.S02E03.edl', '10 15 0')
        wrong = f.subtitle_mutes('20 --> 22\ndamn', 'damn')
        wrong['metadata']['filename'] = 'Show.S02E04.srt'
        with patch.object(self.kodi, 'load_subtitles', return_value=wrong), self.assertRaisesRegex(f.FilterError, 'cancelled'):
            self.kodi.prepare(self.player, 'https://example.com/Show.S02E03.mkv')
        self.assertIn('different episode', self.control.dialog.ok.call_args.args[1])

    def test_webvtt_subtitle_only_playback(self):
        self.values['family.preferred'] = '4'
        self.import_file('movie.vtt', 'WEBVTT\n\ncue\n00:05 --> 00:07 line:90%\ndamn')
        session = self.kodi.prepare(self.player, 'https://example.com/movie.mkv')
        self.assertEqual(session.timeline, {'skip': [], 'mute': [(5, 7)]})

    def test_reference_alignment_recompiles_before_approval(self):
        self.control.dialog.select.side_effect = [0, 1]
        self.control.dialog.yesnocustom.side_effect = [2, 1]
        self.import_file('movie.skp', '0:00:05\nReference description\n\n10 --> 15\nviolence 1')
        with patch.object(self.kodi, 'align_reference', return_value=2.5) as align:
            session = self.kodi.prepare(self.player, 'https://example.com/movie.mkv')
        align.assert_called_once()
        self.assertEqual(session.timeline['skip'], [(12.5, 17.5)])
        self.assertIn('Manually aligned reference', self.control.dialog.textviewer.call_args.args[1])
        self.assertEqual(self.control.dialog.yesnocustom.call_count, 2)

    def test_remembered_timing_is_optional_and_revision_bound(self):
        with tempfile.TemporaryDirectory() as folder:
            self.control.dataPath = folder
            self.values['family.remember_timing'] = 'true'
            self.values['family.scene_offset'] = '1.25'
            self.control.dialog.select.return_value = 0
            self.import_file('movie.edl', '10 15 0')
            self.kodi.prepare(self.player, 'https://example.com/movie.mkv')
            self.values['family.scene_offset'] = '0'
            session = self.kodi.prepare(self.player, 'https://example.com/movie.mkv')
            self.assertEqual(session.timeline['skip'], [(11.25, 16.25)])
            self.assertIn('Saved offsets', self.control.dialog.textviewer.call_args.args[1])
            self.import_file('movie.edl', '10 16 0')
            changed = self.kodi.prepare(self.player, 'https://example.com/movie.mkv')
            self.assertEqual(changed.timeline['skip'], [(10, 16)])

    def test_cancelled_review_never_saves_timing(self):
        self.values['family.remember_timing'] = 'true'
        self.control.dialog.select.side_effect = [0, -1]
        self.control.dialog.yesnocustom.return_value = 0
        self.import_file('movie.edl', '10 15 0')
        with patch.object(self.kodi, 'save_timing') as save, self.assertRaises(f.FilterError):
            self.kodi.prepare(self.player, 'https://example.com/movie.mkv')
        save.assert_not_called()

    def test_forget_saved_timing_does_not_save_it_again(self):
        self.values['family.remember_timing'] = 'true'
        self.control.dialog.select.side_effect = [0, 1]
        self.control.dialog.yesnocustom.side_effect = [2, 1]
        self.import_file('movie.edl', '10 15 0')
        with patch.object(self.kodi, 'read_timing', return_value=(3, 0)), \
                patch.object(self.kodi, 'forget_timing', return_value=True) as forget, \
                patch.object(self.kodi, 'save_timing') as save:
            session = self.kodi.prepare(self.player, 'https://example.com/movie.mkv')
        forget.assert_called_once()
        save.assert_not_called()
        self.assertEqual(session.timeline['skip'], [(10, 15)])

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
        self.control.dialog.select.side_effect = [0, -1]
        self.import_file('movie.edl', '10 15 0')
        self.control.dialog.yesnocustom.return_value = 0
        with self.assertRaises(f.FilterError):
            self.kodi.prepare(self.player, 'https://example.com/movie.mkv')
        self.assertEqual(self.control.dialog.select.call_count, 3)

    def test_failed_provider_returns_to_chooser_to_pick_another(self):
        # CleanStream (index 2) fails -> user sees message, returns to Filters chooser, picks Import (index 0) and succeeds.
        self.control.dialog.select.side_effect = [2, 0]
        self.import_file('movie.edl', '10 15 0')
        with patch('resources.lib.modules.family_filter_provider.fetch_cleanstream',
                   side_effect=f.FilterError('No CleanStream filters found')):
            session = self.kodi.prepare(self.player, 'https://example.com/movie.mkv')
        self.assertEqual(session.timeline['skip'], [(10, 15)])
        self.assertEqual(self.control.dialog.select.call_count, 2)
        self.assertIn('Returning to Family Filters options', self.control.dialog.ok.call_args.args[1])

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
        self.values['family.scene_offset'] = '2'
        self.values['family.subtitle_offset'] = '-1'
        self.import_file('movie.srt', '1\n00:00:05,000 --> 00:00:07,000\nDamn!')
        with patch('resources.lib.modules.family_filter_provider.fetch_cleanstream', return_value=self.data) as fetch:
            session = self.kodi.prepare(self.player, 'https://example.com/movie.mkv')
        fetch.assert_called_once()
        self.assertEqual(session.timeline, {'skip': [(12, 17)], 'mute': [(4, 6)]})
        self.assertEqual(session.safe_resume(14), 17)
        self.control.dialog.input.assert_not_called()

    def test_imported_imdb_mismatch_is_blocked(self):
        self.control.dialog.select.side_effect = [0, -1]
        self.import_file('movie.mcf', 'WEBVTT MovieContentFilter 1.1.0\n\nNOTE\nIMDB tt9999999\n\n'
                                    '00:00:01 --> 00:00:02\nlanguage=high=audio')
        with self.assertRaises(f.FilterError):
            self.kodi.prepare(self.player, 'https://example.com/movie.mkv')
        self.control.dialog.yesnocustom.assert_not_called()
        self.control.dialog.ok.assert_called_once()

    def test_existing_install_defaults_to_zero_without_offset_prompt(self):
        self.properties['umbrella.window_keep_alive'] = 'true'
        self.control.dialog.select.return_value = 0
        self.import_file('movie.edl', '10 15 0')
        session = self.kodi.prepare(self.player, 'https://example.com/movie.mkv')
        self.assertNotIn('umbrella.window_keep_alive', self.properties)
        self.assertEqual(session.timeline, {'skip': [(10, 15)], 'mute': []})
        self.control.dialog.input.assert_not_called()
        self.control.dialog.yesnocustom.assert_called_once()
        self.assertIn('Scene offset: +0.00s', self.control.dialog.textviewer.call_args[0][1])

    def test_saved_scene_offset_supports_signed_decimals(self):
        self.control.dialog.select.return_value = 0
        self.import_file('movie.edl', '10 15 0')
        for offset in ('1.25', '-1.25'):
            with self.subTest(offset=offset):
                self.values['family.scene_offset'] = offset
                session = self.kodi.prepare(self.player, 'https://example.com/movie.mkv')
                self.assertEqual(session.timeline['skip'], [(10 + float(offset), 15 + float(offset))])
        self.control.dialog.input.assert_not_called()

    def test_subtitle_only_uses_subtitle_default_not_scene_default(self):
        self.values['family.scene_offset'] = 'invalid but unused'
        self.values['family.subtitle_offset'] = '-0.5'
        self.control.dialog.select.return_value = 1
        self.import_file('movie.srt', '1\n00:00:05,000 --> 00:00:07,000\nDamn!')
        session = self.kodi.prepare(self.player, 'https://example.com/movie.mkv')
        self.assertEqual(session.timeline, {'skip': [], 'mute': [(4.5, 6.5)]})
        self.control.dialog.input.assert_not_called()
        self.assertIn('Subtitle offset: -0.50s', self.control.dialog.textviewer.call_args[0][1])

    def test_scene_only_does_not_read_unused_subtitle_default(self):
        self.values['family.subtitle_offset'] = 'invalid but unused'
        self.control.dialog.select.return_value = 0
        self.import_file('movie.edl', '10 15 0')
        self.assertIsNotNone(self.kodi.prepare(self.player, 'https://example.com/movie.mkv'))

    def test_scene_override_is_reviewed_again_and_not_saved(self):
        self.values['family.scene_offset'] = '2'
        self.control.dialog.select.return_value = 0
        self.control.dialog.yesnocustom.side_effect = [2, 1]
        self.control.dialog.input.return_value = '-0.5'
        self.import_file('movie.edl', '10 15 0')
        session = self.kodi.prepare(self.player, 'https://example.com/movie.mkv')
        self.assertEqual(session.timeline['skip'], [(9.5, 14.5)])
        self.assertEqual(self.control.dialog.input.call_args[1]['defaultt'], '2')
        reviews = self.control.dialog.textviewer.call_args_list
        self.assertEqual(len(reviews), 2)
        self.assertIn('SKIP 00:00:12 - 00:00:17 (12.000 - 17.000 seconds)', reviews[0][0][1])
        self.assertIn('SKIP 00:00:09 - 00:00:14 (9.500 - 14.500 seconds)', reviews[1][0][1])
        self.control.setSetting.assert_not_called()
        self.assertEqual(self.values['family.scene_offset'], '2')
        self.control.dialog.yesnocustom.side_effect = None
        self.control.dialog.input.reset_mock()
        next_session = self.kodi.prepare(self.player, 'https://example.com/movie.mkv')
        self.assertEqual(next_session.timeline['skip'], [(12, 17)])
        self.control.dialog.input.assert_not_called()

    def test_combined_override_adjusts_both_offsets_without_reloading(self):
        self.values['family.subtitles'] = 'true'
        self.control.dialog.select.side_effect = [2, 0]
        self.control.dialog.yesnocustom.side_effect = [2, 1]
        self.control.dialog.input.side_effect = ['2', '-1']
        handle = self.import_file('movie.srt', '1\n00:00:05,000 --> 00:00:07,000\nDamn!')
        with patch('resources.lib.modules.family_filter_provider.fetch_cleanstream', return_value=self.data) as fetch:
            session = self.kodi.prepare(self.player, 'https://example.com/movie.mkv')
        fetch.assert_called_once()
        handle.read.assert_called_once()
        self.assertEqual(session.timeline, {'skip': [(12, 17)], 'mute': [(4, 6)]})
        self.assertEqual(self.control.dialog.input.call_count, 2)
        review = self.control.dialog.textviewer.call_args[0][1]
        self.assertIn('Scene offset: +2.00s', review)
        self.assertIn('Subtitle offset: -1.00s', review)
        self.control.setSetting.assert_not_called()

    def test_subtitle_only_override_prompts_only_for_subtitles(self):
        self.values['family.subtitle_offset'] = '1.5'
        self.control.dialog.select.return_value = 1
        self.control.dialog.yesnocustom.side_effect = [2, 1]
        self.control.dialog.input.return_value = '-1'
        self.import_file('movie.srt', '1\n00:00:05,000 --> 00:00:07,000\nDamn!')
        session = self.kodi.prepare(self.player, 'https://example.com/movie.mkv')
        self.assertEqual(session.timeline['mute'], [(4, 6)])
        self.control.dialog.input.assert_called_once()
        self.assertIn('Subtitle offset', self.control.dialog.input.call_args[0][0])
        self.assertEqual(self.control.dialog.input.call_args[1]['defaultt'], '1.5')

    def test_invalid_saved_offset_cancels_before_confirmation(self):
        self.import_file('movie.edl', '10 15 0')
        for value in ('nan', 'inf', 'wrong', '3600.1', '-3600.1'):
            self.control.dialog.select.side_effect = [0, -1]
            self.control.dialog.ok.reset_mock()
            self.values['family.scene_offset'] = value
            with self.subTest(value=value), self.assertRaisesRegex(f.FilterError, 'cancelled'):
                self.kodi.prepare(self.player, 'https://example.com/movie.mkv')
            self.assertIn('Scene offset must be', self.control.dialog.ok.call_args.args[1])
        self.control.dialog.yesnocustom.assert_not_called()

    def test_cancelled_or_invalid_override_does_not_start_playback(self):
        self.import_file('movie.edl', '10 15 0')
        for value in ('', 'nan', '3601', '-3601'):
            # Select Import (0), Adjust timing (2) -> manual (0) -> invalid/cancel input returns to Review -> Cancel (0) -> Cancel menu (-1)
            self.control.dialog.select.side_effect = [0, 0, -1]
            self.control.dialog.yesnocustom.side_effect = [2, 0]
            self.control.dialog.input.return_value = value
            with self.subTest(value=value), self.assertRaises(f.FilterError):
                self.kodi.prepare(self.player, 'https://example.com/movie.mkv')
        self.control.setSetting.assert_not_called()

    def test_cancel_after_adjustment_still_blocks_playback(self):
        self.control.dialog.select.side_effect = [0, 0, -1]
        self.control.dialog.yesnocustom.side_effect = [2, -1]
        self.control.dialog.input.return_value = '1'
        self.import_file('movie.edl', '10 15 0')
        with self.assertRaisesRegex(f.FilterError, 'cancelled'):
            self.kodi.prepare(self.player, 'https://example.com/movie.mkv')
        self.assertEqual(self.control.dialog.textviewer.call_count, 2)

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

    def test_worker_survives_zero_startup_duration(self):
        session = self.session()
        backend = FakeBackend()
        session.engine = f.PlaybackFilter({'skip': [(0, 10)], 'mute': []}, backend)
        self.player.isPlaying.side_effect = [True, True, False]
        self.player.getTime.side_effect = [0, 10]
        self.player.getTotalTime.side_effect = [0, 100]
        with patch.object(self.kodi.time, 'monotonic', side_effect=[100, 100.1]):
            session._run()
        self.player.stop.assert_not_called()
        self.control.dialog.ok.assert_not_called()
        self.assertEqual(backend.seeks, [10])
        self.assertFalse(backend.audio)
        self.assertTrue(backend.captions)
        self.assertNotIn(self.kodi.OWNER, self.properties)

    def test_worker_survives_reported_negative_startup_position(self):
        session = self.session()
        backend = FakeBackend()
        session.engine = f.PlaybackFilter({'skip': [(0, 10)], 'mute': []}, backend)
        self.player.isPlaying.side_effect = [True, True, False]
        self.player.getTime.side_effect = [-0.132, 10]
        self.player.getTotalTime.side_effect = [0, 100]
        with patch.object(self.kodi.time, 'monotonic', side_effect=[100, 100.1]):
            session._run()
        self.player.stop.assert_not_called()
        self.control.dialog.ok.assert_not_called()
        self.assertEqual(backend.seeks, [10])
        self.assertFalse(backend.audio)
        self.assertTrue(backend.captions)
        self.assertNotIn(self.kodi.OWNER, self.properties)

    def test_worker_stops_if_duration_never_arrives(self):
        session = self.session()
        backend = FakeBackend()
        session.engine = f.PlaybackFilter({'skip': [], 'mute': [(0, 20)]}, backend)
        self.player.isPlaying.return_value = True
        self.player.getTime.return_value = 0
        self.player.getTotalTime.return_value = 0
        with patch.object(self.kodi.time, 'monotonic', side_effect=[100, 105]):
            session._run()
        self.player.stop.assert_called_once()
        self.assertIn('unavailable after 5 seconds', self.control.dialog.ok.call_args[0][1])
        self.assertFalse(backend.audio)
        self.assertTrue(backend.captions)
        self.assertNotIn(self.kodi.OWNER, self.properties)

    def test_worker_stops_endpoint_bounce_and_restores_controls(self):
        session = self.session()
        backend = FakeBackend()
        session.engine = f.PlaybackFilter({'skip': [(251.72, 256.87)], 'mute': []}, backend)
        self.player.isPlaying.return_value = True
        self.player.getTime.side_effect = [252, 257, 256, 257, 256, 257, 256]
        self.player.getTotalTime.return_value = 6000
        with patch.object(self.kodi.time, 'monotonic', side_effect=[100 + i * .25 for i in range(7)]):
            session._run()
        self.player.stop.assert_called_once()
        self.assertIn('Repeated seeks', self.control.dialog.ok.call_args[0][1])
        self.assertEqual(backend.seeks, [256.87, 257.37, 257.87])
        self.assertFalse(backend.audio)
        self.assertTrue(backend.captions)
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


class ReferenceTools(unittest.TestCase):
    def setUp(self):
        self.control, self.xbmc, self.vfs = Mock(), Mock(), Mock()
        self.control.addonId.return_value = 'plugin.video.umbrella'
        # Match real control.addonPath(addon) required argument signature.
        self.control.addonPath.side_effect = lambda addon: '/addons/' + addon
        with patch.dict(sys.modules, {'xbmc': self.xbmc, 'xbmcvfs': self.vfs,
                                      'resources.lib.modules.control': self.control}):
            spec = importlib.util.spec_from_file_location('reference_under_test',
                ROOT / 'omega/plugin.video.umbrella/resources/lib/modules/family_filter_reference.py')
            self.module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(self.module)

    def test_probe_requires_video_and_never_starts_it(self):
        self.xbmc.Player.return_value.isPlayingVideo.return_value = False
        self.module.capture_probe()
        self.xbmc.RenderCapture.assert_not_called()
        self.xbmc.Player.return_value.play.assert_not_called()

    def test_capture_black_missing_and_nonblank(self):
        cases = [(b'', 'No usable'), (bytes([0, 0, 0, 255]) * (160 * 90), 'black'),
                 (bytes([10, 50, 100, 255]) * (160 * 90), 'nonblank')]
        for pixels, expected in cases:
            with self.subTest(expected=expected):
                self.xbmc.RenderCapture.return_value.getImage.return_value = pixels
                self.module.capture_probe()
                message = self.control.dialog.ok.call_args.args[1]
                self.assertIn(expected, message)
                self.assertIn('Experimental reference matching', message)
                self.assertIn('does not verify matching accuracy', message)
        self.vfs.File.assert_not_called()
        self.xbmc.Player.return_value.seekTime.assert_not_called()
        self.xbmc.executeJSONRPC.assert_not_called()

    def test_capture_exception_is_reported_without_affecting_playback(self):
        self.xbmc.RenderCapture.side_effect = RuntimeError('unsupported')
        self.module.capture_probe()
        self.assertIn('failed', self.control.dialog.ok.call_args.args[1])
        self.xbmc.Player.return_value.stop.assert_not_called()

    def test_text_reference_does_not_start_video(self):
        self.module.show_reference({'time': 10, 'description': 'landmark'})
        self.control.dialog.textviewer.assert_called_once()
        self.xbmc.Player.assert_not_called()
        self.vfs.File.assert_not_called()

    def test_invalid_reference_image_never_written(self):
        with self.assertRaises(f.FilterError):
            self.module.show_reference({'time': 10, 'image': 'https://untrusted/image.png'})
        self.vfs.File.assert_not_called()

    def test_reference_preview_cleans_up_and_cancel_is_honored(self):
        raw = (ROOT / 'omega/plugin.video.umbrella/resources/skins/Default/media/common/umbwhite.png').read_bytes()
        ref = {'time': 10, 'description': 'landmark', 'image': 'data:image/png;base64,' + base64.b64encode(raw).decode()}
        for action in ('accept', 'back', 'cancel_btn', 'dismiss_ok'):
            init_args = []
            props = {}
            class FakeWindow:
                def __init__(self, *args): init_args.extend(args)
                def setProperty(self, key, value): props[key] = value
                def setFocusId(self, *args): pass
                def close(self): pass
                def doModal(self):
                    self.onInit()
                    if action == 'back':
                        self.onAction(Mock(getId=Mock(return_value=92)))
                    elif action == 'cancel_btn':
                        self.onClick(101)
                    elif action == 'dismiss_ok':
                        self.onAction(Mock(getId=Mock(return_value=92)))
                    else:
                        self.onClick(100)
            self.vfs.reset_mock()
            with patch.dict(sys.modules, {'xbmcgui': Mock(WindowXMLDialog=FakeWindow)}):
                if action in ('back', 'cancel_btn'):
                    with self.assertRaisesRegex(f.FilterError, 'cancelled'):
                        self.module.show_reference(ref)
                elif action == 'dismiss_ok':
                    self.module.show_reference(ref, require_confirm=False, confirm_label='Back to audit')
                    self.assertEqual(props['family.reference.confirm'], 'Back to audit')
                else:
                    self.module.show_reference(ref)
            self.assertEqual(init_args, ['family_reference.xml', '/addons/plugin.video.umbrella', 'Default', '1080i'])
            self.vfs.File.return_value.close.assert_called_once()
            self.vfs.delete.assert_called_once()
            self.assertTrue(self.vfs.delete.call_args.args[0].startswith('special://temp/umbrella-family-reference-'))

    def test_failed_image_write_is_cleaned_up(self):
        self.vfs.File.return_value.write.return_value = False
        with patch.object(self.module, 'reference_image', return_value=(b'valid decoded image', 'png')):
            with self.assertRaisesRegex(f.FilterError, 'Could not display'):
                self.module.show_reference({'time': 10, 'image': 'unused'})
        self.vfs.delete.assert_called_once()


class Packaging(unittest.TestCase):
    def test_all_four_packages_share_code_and_settings(self):
        paths = ['resources/lib/modules/' + name + '.py' for name in
                 ('family_filters', 'family_filter_provider', 'family_filter_kodi', 'family_filter_status',
                  'family_filter_timing', 'family_filter_reference', 'family_filter_audit', 'family_filter_audit_ui', 'family_filter_playback_ui',
                  'family_filter_picker_ui', 'family_filter_videoskip', 'family_filter_alignment', 'family_filter_subtitles', 'family_filter_discovery',
                  'family_filter_sync', 'family_filter_audio', 'family_filter_custom', 'player', 'router', 'settings_backup')]
        paths += ['resources/lib/windows/' + name + '.py' for name in ('source_results', 'uncached_results')]
        paths += ['resources/lib/menus/navigator.py']
        paths += ['resources/skins/Default/1080i/' + name + '.xml' for name in ('source_results', 'uncached_results')]
        paths += ['resources/settings.xml', 'resources/language/resource.language.en_gb/strings.po']
        paths += ['resources/skins/Default/1080i/family_reference.xml', 'resources/skins/Default/1080i/family_audit.xml',
                  'resources/skins/Default/1080i/family_playback.xml', 'resources/skins/Default/1080i/family_cleancut_picker.xml', 'service.py']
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
        for name in ('family.scene_offset', 'family.subtitle_offset'):
            self.assertEqual(next(s for s in family if s.attrib['id'] == name).findtext('default'), '0')
        backup = (ROOT / 'omega/plugin.video.umbrella/resources/lib/modules/settings_backup.py').read_text()
        labels = (ROOT / 'omega/plugin.video.umbrella/resources/language/resource.language.en_gb/strings.po').read_text()
        for setting in family:
            if setting.attrib['id'] == 'family.audit_next':
                self.assertNotIn('family.audit_next', backup)  # Do not restore an armed audit.
                self.assertEqual(setting.findtext('default'), '0')
            else:
                self.assertIn(setting.attrib['id'], backup)
            self.assertIn('msgctxt "#%s"' % setting.attrib['label'], labels)
        categories = root.findall('./section/category')
        family_cats = [(idx, cat) for idx, cat in enumerate(categories) if cat.attrib.get('id') == 'family']
        self.assertEqual(len(family_cats), 1)
        fam_idx, fam_cat = family_cats[0]
        self.assertEqual(fam_idx, 16)
        self.assertEqual(len(fam_cat.findall('.//setting')), len(family))
        playback_cat = next(cat for cat in categories if cat.attrib.get('id') == 'playback')
        self.assertFalse(any(s.attrib['id'].startswith('family.') for s in playback_cat.findall('.//setting')))
        nav_src = (ROOT / 'omega/plugin.video.umbrella/resources/lib/menus/navigator.py').read_text()
        self.assertIn("tools_openSettings&query=%d.0" % fam_idx, nav_src)
        self.assertIn('msgctxt "#40982"', labels)

    def test_changed_modules_parse_on_python38(self):
        for path in (ROOT / 'omega/plugin.video.umbrella/resources/lib/modules').glob('family*.py'):
            ast.parse(path.read_text(), feature_version=(3, 8))

    def test_status_label_wired_into_both_source_windows(self):
        for name in ('source_results', 'uncached_results'):
            skin = ET.parse(ROOT / ('omega/plugin.video.umbrella/resources/skins/Default/1080i/%s.xml' % name))
            labels = [node.text for node in skin.findall('.//label')]
            self.assertIn('$INFO[Window().Property(umbrella.cleanstream.status)]', labels)
            source = (ROOT / ('omega/plugin.video.umbrella/resources/lib/windows/%s.py' % name)).read_text()
            ast.parse(source, feature_version=(3, 8))
            self.assertIn('self.family_status.start()', source)
            self.assertIn('self.family_status.close()', source)

    def test_family_name_version_and_same_update_identity(self):
        for version in ('matrix', 'nexus', 'omega', 'piers'):
            root = ET.parse(ROOT / version / 'plugin.video.umbrella/addon.xml').getroot()
            self.assertEqual(root.get('name'), 'Umbrella Family')
            self.assertEqual(root.get('id'), 'plugin.video.umbrella')
            self.assertEqual(root.get('version'), '6.8.01+family.9')
            self.assertIsNotNone(root.find('./requires/import[@addon="script.module.pil"]'))

    def test_family_service_version_handling(self):
        source = (ROOT / 'omega/plugin.video.umbrella/service.py').read_text()
        tree = ast.parse(source, feature_version=(3, 8))
        update = next(node for node in tree.body if isinstance(node, ast.ClassDef) and node.name == 'AddonCheckUpdate')
        control = Mock(getUmbrellaVersion=Mock(return_value='6.8.01+family.7'))
        namespace = {'control': control, 'LOGINFO': 1, 'log_utils': Mock()}
        requests = Mock()
        with patch.dict(sys.modules, {'requests': requests}):
            exec(compile(ast.Module(body=[update], type_ignores=[]), '<service update>', 'exec'), namespace)
            namespace['AddonCheckUpdate']().run()
        requests.get.assert_not_called()
        namespace['log_utils'].error.assert_not_called()
        control.log.assert_called()
        condition = next(node.value for node in ast.walk(tree) if isinstance(node, ast.Assign)
                         and any(isinstance(target, ast.Name) and target.id == 'do_cacheClear' for target in node.targets))
        for old, current, expected in [('6.8.01+family.6', '6.8.01+family.7', False),
                                       ('6.7.60', '6.8.01+family.7', True)]:
            self.assertEqual(eval(compile(ast.Expression(condition), '<cache version>', 'eval'),
                                  {'oldVersion': old, 'curVersion': current, 'clearDB_version': '6.7.68'}), expected)
        self.assertIn("if '+family.' in addonVersion:", source)

    def test_reference_image_accepts_progressive_jpeg(self):
        raw = (ROOT / 'omega/plugin.video.umbrella/fanart.jpg').read_bytes()
        result, extension = timing.reference_image('data:image/jpeg;base64,' + base64.b64encode(raw).decode('ascii'))
        self.assertEqual(result, raw)
        self.assertEqual(extension, 'jpg')

    def test_reference_dialog_and_playnext_guard(self):
        root = ET.parse(ROOT / 'omega/plugin.video.umbrella/resources/skins/Default/1080i/family_reference.xml')
        self.assertIsNotNone(root.find('.//control[@id="100"]'))
        source = (ROOT / 'omega/plugin.video.umbrella/resources/lib/modules/player.py').read_text()
        guard = source.split('if self.family_filter:', 1)[1].split('else:', 1)[0]
        self.assertIn('self.enable_playnext = False', guard)
        self.assertIn('control.playlist.clear()', guard)


if __name__ == '__main__':
    unittest.main()
