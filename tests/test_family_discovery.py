"""Bounded VideoSkip availability and source-window integration, no live network."""
import importlib.util
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'omega/plugin.video.umbrella'))
from resources.lib.modules import family_filter_discovery as d
from resources.lib.modules import family_filter_videoskip as vs
from resources.lib.modules.family_filters import FilterError
from test_family_videoskip import MOVIE, SERIES, EPISODE, SKIP, SEARCH


class Discovery(unittest.TestCase):
    def setUp(self):
        self.meta = dict(mediatype='movie', title='Example', imdb='tt1234567')
        self.movie = d.identity(self.meta)
        self.episode = d.identity(dict(mediatype='episode', tvshowtitle='Show', imdb='tt7654321', season=2, episode=3))
        self.client = Mock()
        self.client.search.return_value = [{'id': '2', 'title': 'Example'}]
        self.pages = {'/exchange/videos/2/': MOVIE, '/exchange/series/1/': SERIES,
                      '/exchange/videos/3/': EPISODE, '/exchange/skip/7/': SKIP}
        self.client.get.side_effect = lambda path: self.pages[path]

    def test_identity_copies_only_public_title_and_exact_identity(self):
        self.meta.update(url='https://secret.example/token', file_name='private-release')
        self.assertEqual(d.identity(self.meta), self.movie)
        for value in ({}, dict(self.meta, imdb='bad'), dict(self.meta, title=''),
                      dict(self.meta, mediatype='tvshow'), dict(self.meta, episode=2)):
            with self.subTest(value=value), self.assertRaises(FilterError):
                d.identity(value)

    def test_episode_requires_show_title_and_explicit_single_episode(self):
        for changes in ({'season': None}, {'episode': '1-2'}, {'episode': 0},
                        {'tvshowtitle': ''}, {'episode_imdb': 'invalid'}):
            meta = dict(mediatype='episode', tvshowtitle='Show', imdb='tt7654321', season=2, episode=3)
            meta.update(changes)
            with self.subTest(changes=changes), self.assertRaises(FilterError):
                d.identity(meta)
        self.assertEqual(d.identity(dict(imdb='tt7654321', tvshowtitle='Show', season=0, episode=1))['season'], 0)

    def test_movie_confirms_imdb_not_search_title_and_never_downloads(self):
        result = d.discover(self.client, self.movie)
        self.assertEqual(result['state'], 'available')
        self.assertEqual(result['entries'][0]['skip'], '7')
        self.client.search.assert_called_once_with('Example', 'movie')
        self.client.get.assert_called_once_with('/exchange/videos/2/')

    def test_same_title_wrong_imdb_is_not_available(self):
        self.pages['/exchange/videos/2/'] = MOVIE.replace('tt1234567', 'tt9999999')
        self.assertEqual(d.discover(self.client, self.movie)['state'], 'missing')

    def test_empty_search_and_request_only_title_are_missing(self):
        self.client.search.return_value = []
        self.assertEqual(d.discover(self.client, self.movie)['state'], 'missing')
        self.client.search.return_value = [{'id': '2'}]
        self.pages['/exchange/videos/2/'] = MOVIE.replace('<a href="/exchange/skip/7/">Skip</a>', '')
        self.assertEqual(d.discover(self.client, self.movie)['state'], 'missing')

    def test_exact_episode_checks_show_numbers_and_parent_link(self):
        self.client.search.return_value = [{'id': '1'}]
        result = d.discover(self.client, self.episode)
        self.assertEqual(result['state'], 'available')
        self.assertEqual(result['entries'][0]['video'], '3')
        self.assertEqual(self.client.get.call_count, 2)

    def test_other_show_or_other_episode_does_not_match(self):
        self.client.search.return_value = [{'id': '1'}]
        for body in (SERIES.replace('tt7654321', 'tt9999999'), SERIES.replace('S2 E3:', 'S2 E30:')):
            self.pages['/exchange/series/1/'] = body
            self.assertEqual(d.discover(self.client, self.episode)['state'], 'missing')

    def test_conflicting_episode_page_is_failure_not_missing(self):
        self.client.search.return_value = [{'id': '1'}]
        for body in (EPISODE.replace('S2 E3:', 'S2 E4:'), EPISODE.replace('series/1/', 'series/9/')):
            self.pages['/exchange/videos/3/'] = body
            self.assertEqual(d.discover(self.client, self.episode)['state'], 'unavailable')

    def test_explicit_episode_imdb_conflict_and_duplicate_numbers_fail(self):
        self.client.search.return_value = [{'id': '1'}]
        self.episode['episode_imdb'] = 'tt9999999'
        self.assertEqual(d.discover(self.client, self.episode)['state'], 'unavailable')
        self.episode['episode_imdb'] = ''
        self.pages['/exchange/series/1/'] += '<a href="/exchange/videos/99/">S2 E3: Other</a>'
        self.assertEqual(d.discover(self.client, self.episode)['state'], 'unavailable')

    def test_candidate_limit_never_claims_none_found(self):
        self.client.search.return_value = [{'id': str(i)} for i in range(10)]
        self.client.get.side_effect = lambda path: MOVIE.replace('tt1234567', 'tt9999999')
        self.assertEqual(d.discover(self.client, self.movie)['state'], 'unchecked')
        self.assertEqual(self.client.get.call_count, d.MAX_CANDIDATES)

    def test_partial_result_preserves_verified_availability(self):
        self.client.search.return_value = [{'id': '2'}, {'id': '9'}]
        self.client.get.side_effect = [MOVIE, FilterError('429')]
        result = d.discover(self.client, self.movie)
        self.assertEqual(result['state'], 'available')
        self.assertTrue(result['partial'])

    def test_network_failure_does_not_mean_no_filters(self):
        self.client.search.side_effect = FilterError('unavailable')
        self.assertEqual(d.discover(self.client, self.movie)['state'], 'unavailable')

    def test_cancel_and_time_budget_prevent_more_requests(self):
        d.discover(self.client, self.movie, lambda: True)
        self.client.search.assert_not_called()
        with patch.object(d.time, 'monotonic', side_effect=[0, 0, 26]):
            self.assertEqual(d.discover(self.client, self.movie)['state'], 'unavailable')
        self.client.get.assert_not_called()

    def test_missing_search_section_fails_instead_of_empty(self):
        with self.assertRaises(FilterError):
            vs.parse_search('<h1>Showing results for Test</h1><h3>New layout</h3>', 'movie')

    def test_details_only_fetches_notes_with_parent_validation(self):
        with patch.object(d, 'Exchange', return_value=self.client):
            text = d.details('/unused', dict(video='2', skip='7', title='Movie'))
            self.assertIn('Example release', text)
            self.assertIn('Tester', text)
            self.assertIn('does not match', text)
            self.client.get.assert_called_once_with('/exchange/skip/7/')
            self.pages['/exchange/skip/7/'] = SKIP.replace('videos/2/', 'videos/9/')
            with self.assertRaises(FilterError):
                d.details('/unused', dict(video='2', skip='7', title='Movie'))

    def test_result_cache_reuses_success_and_failure_then_expires(self):
        for state in ('available', 'missing', 'unavailable', 'unchecked'):
            with self.subTest(state=state), tempfile.TemporaryDirectory() as directory:
                path = str(Path(directory) / 'cache.db')
                result = dict(state=state, entries=[], partial=False)
                with patch.object(d, 'discover', return_value=result) as lookup, patch.object(d.time, 'time', return_value=10000) as now:
                    d.availability(path, self.movie)
                    d.availability(path, self.movie)
                    lookup.assert_called_once()
                    now.return_value = 10301 if state in ('unavailable', 'unchecked') else 13601
                    d.availability(path, self.movie)
                    self.assertEqual(lookup.call_count, 2)

    def test_cache_separates_episodes_and_cancelled_work_is_not_cached(self):
        with tempfile.TemporaryDirectory() as directory, patch.object(d, 'discover') as lookup:
            lookup.return_value = dict(state='missing', entries=[], partial=False)
            path = str(Path(directory) / 'cache.db')
            d.availability(path, self.episode, lambda: True)
            lookup.assert_not_called()
            d.availability(path, self.episode)
            d.availability(path, dict(self.episode, episode=4))
            self.assertEqual(lookup.call_count, 2)


class WindowStatus(unittest.TestCase):
    def setUp(self):
        self.values = {'family.enabled': 'true', 'family.show_status': 'true', 'family.cleanstream': 'true'}
        self.control = Mock(dataPath='/unused')
        self.control.setting.side_effect = lambda key: self.values.get(key, '')
        self.control.monitor.abortRequested.return_value = False
        with patch.dict(sys.modules, {'xbmcvfs': Mock(), 'resources.lib.modules.control': self.control}):
            spec = importlib.util.spec_from_file_location('discovery_status_test', ROOT / 'omega/plugin.video.umbrella/resources/lib/modules/family_filter_status.py')
            self.module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(self.module)
        self.thread = patch.object(self.module, 'Thread').start()
        self.clean = patch.object(self.module, 'availability', return_value='available').start()
        self.video = patch.object(d, 'availability', return_value=dict(state='available', partial=False,
                     entries=[dict(video='2', skip='7', title='Example')])).start()
        self.addCleanup(patch.stopall)
        self.window = Mock()
        self.meta = dict(mediatype='movie', imdb='tt1234567', title='Example')

    def status(self, meta=None):
        return self.module.SourceStatus(self.window, self.meta if meta is None else meta)

    def test_two_independent_workers_and_results(self):
        status = self.status()
        status.start()
        status.start()
        self.assertEqual(self.thread.call_count, 2)
        self.video.assert_not_called()
        status._lookup_video(d.identity(self.meta))
        status._lookup('tt1234567')
        banner = self.window.setProperty.call_args.args[1]
        self.assertIn('CleanStream filters available', banner)
        self.assertIn('VideoSkip: filters found', banner)
        self.assertIn('timing unverified', banner)

    def test_episode_never_queries_cleanstream(self):
        meta = dict(imdb='tt7654321', tvshowtitle='Show', season=2, episode=3)
        status = self.status(meta)
        status.start()
        self.thread.assert_called_once_with(target=status._lookup_video, args=(d.identity(meta),))
        status._lookup_video(d.identity(meta))
        self.clean.assert_not_called()
        self.assertIn('S02E03', self.window.setProperty.call_args.args[1])

    def test_disabled_indicator_performs_neither_lookup_nor_inspection(self):
        self.values['family.show_status'] = 'false'
        status = self.status()
        status.start()
        status.inspect()
        self.thread.assert_not_called()
        self.control.dialog.textviewer.assert_not_called()

    def test_disabling_cleanstream_keeps_videoskip_independent(self):
        self.values['family.cleanstream'] = 'false'
        status = self.status()
        status.start()
        self.thread.assert_called_once_with(target=status._lookup_video, args=(d.identity(self.meta),))

    def test_closed_window_drops_result_and_exposes_cancellation(self):
        status = self.status()
        status.start()
        status.close()
        self.window.reset_mock()
        status._lookup_video(d.identity(self.meta))
        self.assertTrue(self.video.call_args.kwargs['cancelled']())
        self.window.setProperty.assert_not_called()
        self.assertIsNone(status.video_result)

    def test_failure_limit_and_missing_have_distinct_labels(self):
        status = self.status()
        for state, expected in [('missing', 'none found in search'), ('unavailable', 'lookup failed'), ('unchecked', 'not confirmed')]:
            self.video.return_value = dict(state=state, partial=True, entries=[])
            status._lookup_video(d.identity(self.meta))
            self.assertIn(expected, self.window.setProperty.call_args.args[1])

    def test_inspection_does_not_download_or_start_playback(self):
        status = self.status()
        status._lookup_video(d.identity(self.meta))
        self.control.dialog.select.return_value = 0
        with patch.object(d, 'details', return_value='Edition and notes') as details:
            status.inspect()
            details.assert_called_once()
        self.assertEqual(self.control.dialog.textviewer.call_count, 2)
        self.control.execute.assert_not_called()

    def test_cancel_inspection_does_not_fetch_notes(self):
        status = self.status()
        status._lookup_video(d.identity(self.meta))
        self.control.dialog.select.return_value = -1
        with patch.object(d, 'details') as details:
            status.inspect()
            details.assert_not_called()

    def test_details_failure_keeps_source_window_open(self):
        status = self.status()
        status._lookup_video(d.identity(self.meta))
        self.control.dialog.select.return_value = 0
        with patch.object(d, 'details', side_effect=FilterError('failed')):
            status.inspect()
        self.assertFalse(status.closed)
        self.control.dialog.ok.assert_called_once()


if __name__ == '__main__':
    unittest.main()
