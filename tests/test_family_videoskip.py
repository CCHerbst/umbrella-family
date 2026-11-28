import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'omega/plugin.video.umbrella'))
from resources.lib.modules import family_filter_videoskip as vs
from resources.lib.modules.family_filters import FilterError

SEARCH = '''<h1>Showing results for Test</h1><h3>Series with existing videos</h3>
<a href="/exchange/series/1/">Example Show</a><h3>Videos with skip files</h3>
<a href="/exchange/videos/2/">Movie &amp; sequel (2000)</a>
<a href="/exchange/videos/3/">Example Show S2 E3: Episode</a>
<a href="https://evil.example/exchange/videos/4/">Wrong host</a>
<h3>Videos with requests</h3><a href="/exchange/videos/5/">Request</a>'''
MOVIE = '''<h1>Movie</h1><a href="https://www.imdb.com/title/tt1234567">IMDb</a>
<a href="https://www.imdb.com/title/tt1234567/parentalguide">Guide</a>
<a href="/exchange/skip/7/">Skip</a>'''
SERIES = '''<h1>Show</h1><a href="https://www.imdb.com/title/tt7654321/">IMDb</a>
<a href="/exchange/videos/3/">S2 E3: Episode</a>'''
EPISODE = '''<h1><a href="/exchange/series/1/">Show</a> S2 E3: Episode</h1>
<a href="https://www.imdb.com/title/tt1111111/">IMDb</a><a href="/exchange/skip/7/">Skip</a>'''
SKIP = '''<h1>Skip file for <a href="/exchange/videos/2/">Movie</a></h1>
<h4>By Tester</h4><ul><li>Synced with: Example release</li></ul>
<p style="white-space: pre-wrap">Coverage [COLOR red]notes</p>
<form action="/exchange/skip/7/download/"><input type="submit"></form>'''


class Parsing(unittest.TestCase):
    def test_search_separates_movies_shows_and_requests(self):
        self.assertEqual(vs.parse_search(SEARCH, 'movie'), [{'id': '2', 'title': 'Movie & sequel (2000)'}])
        self.assertEqual(vs.parse_search(SEARCH, 'episode'), [{'id': '1', 'title': 'Example Show'}])

    def test_changed_layout_not_silently_treated_as_no_coverage(self):
        with self.assertRaises(FilterError):
            vs.parse_search('<h1>Login</h1>', 'movie')

    def test_title_requires_unique_imdb_identity(self):
        self.assertEqual(vs.parse_title(MOVIE)['imdb'], 'tt1234567')
        with self.assertRaises(FilterError):
            vs.parse_title(MOVIE + '<a href="https://www.imdb.com/title/tt0000000/">Other</a>')
        with self.assertRaises(FilterError):
            vs.parse_title(MOVIE.replace('www.imdb.com', 'evil.example'))

    def test_episode_mapping_requires_show_id_and_exact_numbers(self):
        self.assertEqual(vs.parse_series(SERIES, 'tt7654321', 2, 3), '3')
        self.assertEqual(vs.parse_title(EPISODE)['season'], 2)
        self.assertEqual(vs.parse_title(EPISODE)['kind'], 'episode')
        for imdb, season, episode in [('tt0000000', 2, 3), ('tt7654321', 1, 3)]:
            with self.assertRaises(FilterError):
                vs.parse_series(SERIES, imdb, season, episode)

    def test_skip_requires_parent_title_and_get_download(self):
        data = vs.parse_skip(SKIP, '2', '7')
        self.assertEqual(data['edition'], 'Example release')
        self.assertNotIn('[', data['description'])
        for body in [SKIP.replace('videos/2/', 'videos/99/'), SKIP.replace('<form ', '<form method="post" '),
                     SKIP.replace('/exchange/skip/7/download/', 'https://evil.example/file')]:
            with self.assertRaises(FilterError):
                vs.parse_skip(body, '2', '7')

    def test_deep_markup_is_bounded(self):
        with self.assertRaises(FilterError):
            vs.Page('<div>' * 90)


class Requests(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        self.response = Mock(status_code=200)
        self.response.iter_content.return_value = [SEARCH.encode()]
        self.get = Mock(return_value=self.response)
        self.client = vs.Exchange(os.path.join(self.folder.name, 'cache.db'), self.get)
        self.sleep = patch.object(vs.time, 'sleep')
        self.sleep.start()
        self.addCleanup(self.sleep.stop)

    def test_cache_reuses_response_without_more_requests(self):
        self.assertEqual(self.client.search('Movie', 'movie'), self.client.search('Movie', 'movie'))
        self.get.assert_called_once()
        self.assertFalse(self.get.call_args.kwargs['allow_redirects'])
        self.assertTrue(self.get.call_args.args[0].startswith(vs.ORIGIN))
        self.response.close.assert_called_once()

    def test_rejects_redirects_rate_limit_and_errors_without_retry(self):
        for status in (301, 302, 404, 429, 500):
            self.response.status_code = status
            self.get.reset_mock()
            with self.assertRaises(FilterError):
                self.client.get('/exchange/videos/2/')
            self.get.assert_called_once()

    def test_download_size_limit_and_untrusted_routes(self):
        self.response.iter_content.return_value = [b'x' * (vs.MAX_BYTES + 1)]
        with self.assertRaises(FilterError):
            self.client.get('/exchange/skip/7/download/')
        self.get.reset_mock()
        for path in ('https://evil.example/', '//evil.example/', '/exchange/../admin/', '/exchange/videos/2/?url=x'):
            with self.assertRaises(FilterError):
                self.client.get(path)
        self.get.assert_not_called()


class Browsing(unittest.TestCase):
    def run_browse(self, episode=False, wrong=False, cancel=False, found=True, stale=False):
        from resources.lib.modules import family_filter_discovery as discovery
        control = Mock(dataPath='/unused')
        self.control = control
        control.monitor.abortRequested.return_value = False
        control.dialog.input.return_value = 'Example'
        control.dialog.select.side_effect = [0] if found else [0, 0]
        control.dialog.yesno.return_value = not cancel
        meta = {'title': 'Movie', 'tvshowtitle': 'Show'}
        player = Mock(media_type='episode' if episode else 'movie', imdb='tt7654321' if episode else 'tt1234567',
                      season='2', episode='3', meta=meta)
        player.name = 'Example'
        pages = {'/exchange/series/1/': SERIES,
                 '/exchange/skip/99/': SKIP.replace('skip/7/', 'skip/99/'),
                 '/exchange/videos/3/': EPISODE,
                 '/exchange/videos/2/': MOVIE.replace('tt1234567', 'tt0000000') if wrong else MOVIE,
                 '/exchange/skip/7/': SKIP.replace('videos/2/', 'videos/3/') if episode else SKIP,
                 '/exchange/skip/7/download/': '10 --> 15\nviolence 1'}
        client = Mock()
        self.client = client
        client.search.return_value = [{'id': '1' if episode else '2', 'title': 'Example'}]
        client.get.side_effect = lambda path, **kwargs: pages[path]
        result = dict(state='available' if found else 'missing', partial=False,
            entries=[dict(video='3' if episode else '2', skip='99' if stale else '7', title='Example')] if found else [])
        with patch.dict(sys.modules, {'resources.lib.modules.control': control, 'xbmcvfs': Mock()}), \
                patch.object(vs, 'Exchange', return_value=client), \
                patch.object(discovery, 'availability', return_value=result):
            return vs.browse(player), client

    def test_movie_identity_and_attribution(self):
        result, client = self.run_browse()
        self.assertEqual(result['metadata']['imdb'], 'tt1234567')
        self.assertEqual(result['metadata']['author'], 'By Tester')
        self.assertIn('fingerprint', result['metadata'])
        client.get.assert_called_with('/exchange/skip/7/download/', ttl=86400)
        client.search.assert_not_called()
        self.control.dialog.input.assert_not_called()
        self.control.dialog.select.assert_called_once()
        self.assertTrue(self.control.dialog.select.call_args.kwargs['useDetails'])
        preview = self.control.item.call_args.kwargs
        self.assertIn('Example release', preview['label'])
        self.assertIn('By Tester', preview['label'])
        self.assertIn('Coverage', preview['label2'])
        self.assertIn('blur instructions to full scene skips', self.control.dialog.textviewer.call_args.args[1])

    def test_source_list_discovery_cache_is_reused_by_playback(self):
        from resources.lib.modules import family_filter_discovery as discovery
        with tempfile.TemporaryDirectory() as folder:
            meta = dict(title='Movie', imdb='tt1234567', mediatype='movie')
            client = Mock()
            client.search.return_value = [{'id': '2', 'title': 'Movie'}]
            pages = {'/exchange/videos/2/': MOVIE, '/exchange/skip/7/': SKIP,
                     '/exchange/skip/7/download/': '10 --> 15\nviolence 1 blur'}
            client.get.side_effect = lambda path, **kwargs: pages[path]
            with patch.object(discovery, 'Exchange', return_value=client):
                result = discovery.availability(os.path.join(folder, 'family_filters.db'), discovery.identity(meta))
            self.assertEqual(result['state'], 'available')
            client.reset_mock()
            control = Mock(dataPath=folder)
            control.monitor.abortRequested.return_value = False
            control.dialog.select.return_value = 0
            control.dialog.yesno.return_value = True
            player = Mock(media_type='movie', imdb=meta['imdb'], meta=meta)
            player.name = 'Movie'
            with patch.dict(sys.modules, {'resources.lib.modules.control': control, 'xbmcvfs': Mock()}), \
                    patch.object(vs, 'Exchange', return_value=client), \
                    patch.object(discovery, 'discover', side_effect=AssertionError('Repeated discovery')):
                data = vs.browse(player)
            self.assertEqual(data['segments'][0]['action'], 'skip')
            client.search.assert_not_called()
            control.dialog.input.assert_not_called()

    def test_manual_search_is_only_a_fallback_when_no_matches_are_known(self):
        result, client = self.run_browse(found=False)
        self.assertEqual(result['metadata']['imdb'], 'tt1234567')
        self.control.dialog.input.assert_called_once()
        client.search.assert_called_once_with('Example', 'movie')

    def test_declining_manual_fallback_does_not_search_or_download(self):
        with self.assertRaisesRegex(FilterError, 'cancelled'):
            self.run_browse(found=False, cancel=True)
        self.control.dialog.input.assert_not_called()
        self.client.search.assert_not_called()
        self.client.get.assert_not_called()

    def test_stale_filter_is_not_downloaded_from_discovery_results(self):
        with self.assertRaisesRegex(FilterError, 'no longer listed'):
            self.run_browse(stale=True)
        self.assertFalse(any('download' in call.args[0] for call in self.client.get.call_args_list))

    def test_episode_verified_by_show_and_numbers_not_show_as_episode_id(self):
        result, _ = self.run_browse(episode=True)
        self.assertEqual(result['metadata']['showimdb'], 'tt7654321')
        self.assertEqual(result['metadata']['provider_episode_imdb'], 'tt1111111')
        self.assertNotIn('imdb', result['metadata'])
        self.assertEqual((result['metadata']['season'], result['metadata']['episode']), (2, 3))

    def test_wrong_identity_and_cancel_block_download(self):
        with self.assertRaisesRegex(FilterError, 'different IMDb'):
            self.run_browse(wrong=True)
        with self.assertRaisesRegex(FilterError, 'cancelled'):
            self.run_browse(cancel=True)


class SelectionPreviews(unittest.TestCase):
    def test_unavailable_preview_still_allows_selection_without_download(self):
        client, control = Mock(), Mock()
        client.get.side_effect = FilterError('Unavailable')
        control.monitor.abortRequested.return_value = False
        control.dialog.select.return_value = 0
        row = dict(video='2', skip='7', title='Movie')
        self.assertEqual(vs.choose_filter(client, [row], control), row)
        self.assertIn('Preview unavailable', control.item.call_args.kwargs['label2'])
        client.get.assert_called_once_with('/exchange/skip/7/')

    def test_pages_bound_requests_and_preserve_selected_identity(self):
        client, control = Mock(), Mock()
        client.get.side_effect = FilterError('Unavailable')
        control.monitor.abortRequested.return_value = False
        control.dialog.select.side_effect = [6, 0]
        rows = [dict(video='2', skip=str(i), title='Movie') for i in range(10)]
        self.assertEqual(vs.choose_filter(client, rows, control), rows[6])
        self.assertEqual(len(control.dialog.select.call_args_list[0].args[1]), 7)
        self.assertEqual(client.get.call_count, 10)

    def test_cancel_before_preview_does_not_fetch(self):
        client, control = Mock(), Mock()
        control.monitor.abortRequested.return_value = True
        with self.assertRaises(FilterError):
            vs.choose_filter(client, [dict(video='2', skip='7', title='Movie')], control)
        client.get.assert_not_called()
