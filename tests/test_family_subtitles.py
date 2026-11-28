"""Pre-playback subtitle discovery: synthetic data, no accounts or live downloads."""
import ast
import json
from pathlib import Path
import sys
import unittest
from unittest.mock import Mock, patch
from xml.etree import ElementTree as ET

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'omega/plugin.video.umbrella'))
from resources.lib.modules import family_filter_subtitles as sub
from resources.lib.modules import settings_backup as backup
from resources.lib.modules.family_filters import FilterError, MAX_BYTES
import test_family_filters as integration

SRT = b'1\n00:00:10,000 --> 00:00:12,000\ndamn\n'
MOVIE = sub.identity('movie', 'tt0093779')
EPISODE = sub.identity('episode', 'tt1234567', 0, 1)


def record(movie=True, file_id=42):
    feature = {'feature_type': 'Movie', 'imdb_id': 93779, 'title': 'Test movie'} if movie else {
        'feature_type': 'Episode', 'imdb_id': 7654321, 'parent_imdb_id': 1234567,
        'season_number': 0, 'episode_number': 1, 'title': 'Test special'}
    return {'attributes': {'language': 'en', 'foreign_parts_only': False, 'feature_details': feature,
            'release': 'Test.1080p', 'files': [{'file_name': 'Test.srt', 'file_id': file_id}],
            'uploader': {'name': 'Uploader'}, 'ai_translated': False, 'machine_translated': False}}


def response(body=None, status=200, headers=None):
    if not isinstance(body, bytes):
        body = json.dumps(body or {}).encode()
    return Mock(status_code=status, headers=headers or {}, iter_content=Mock(return_value=iter([body])))


def selection():
    return sub.candidates({'data': [record()]}, MOVIE, 'en', 'Test.1080p.mkv')[0]


class Parsing(unittest.TestCase):
    def test_movie_search_does_not_send_stream_or_filename(self):
        params = sub.search_parameters(MOVIE, 'en')
        self.assertEqual(params['imdb_id'], 93779)
        self.assertNotIn('query', params)
        self.assertNotIn('moviehash', params)

    def test_specials_use_show_identity_and_exact_numbers(self):
        params = sub.search_parameters(EPISODE, 'en')
        self.assertEqual(params['parent_imdb_id'], 1234567)
        self.assertEqual(params['season_number'], 0)
        self.assertEqual(params['episode_number'], 1)
        self.assertNotIn('imdb_id', params)
        self.assertEqual(len(sub.candidates({'data': [record(False)]}, EPISODE, 'en', 'Test')), 1)

    def test_missing_or_wrong_episode_identity_is_not_offered(self):
        for key, value in [('parent_imdb_id', 9999999), ('episode_number', 2), ('season_number', None),
                           ('feature_type', 'Movie')]:
            row = record(False)
            row['attributes']['feature_details'][key] = value
            self.assertEqual(sub.candidates({'data': [row]}, EPISODE, 'en', 'Test'), [])
        expected = dict(EPISODE, episode_imdb='tt0000001')
        self.assertEqual(sub.candidates({'data': [record(False)]}, expected, 'en', 'Test'), [])

    def test_wrong_movie_language_forced_and_translations_excluded(self):
        changes = [('language', 'es'), ('foreign_parts_only', True), ('foreign_parts_only', None),
                   ('ai_translated', True), ('machine_translated', 'false')]
        for key, value in changes:
            row = record()
            row['attributes'][key] = value
            self.assertEqual(sub.candidates({'data': [row]}, MOVIE, 'en', 'Test'), [])
        row = record()
        row['attributes']['feature_details']['imdb_id'] = 1111111
        self.assertEqual(sub.candidates({'data': [row]}, MOVIE, 'en', 'Test'), [])

    def test_multidisc_combined_episode_and_bad_ids_excluded(self):
        for filename in ('Show.S00E01E02.srt', 'Show.S00E02.srt', 'Show.CD1.srt'):
            row = record(False)
            row['attributes']['files'][0]['file_name'] = filename
            self.assertEqual(sub.candidates({'data': [row]}, EPISODE, 'en', 'Show'), [])
        row = record()
        row['attributes']['files'].append({'file_id': 43, 'file_name': 'CD2.srt'})
        self.assertEqual(sub.candidates({'data': [row]}, MOVIE, 'en', 'Test'), [])
        for file_id in (True, -1, '42', None):
            self.assertEqual(sub.candidates({'data': [record(file_id=file_id)]}, MOVIE, 'en', 'Test'), [])

    def test_remote_labels_sanitized_ranking_local_and_duplicates_removed(self):
        first, second = record(), record(file_id=43)
        first['attributes']['release'] = '[COLOR red]Elsewhere[/COLOR]\n'
        rows = sub.candidates({'data': [first, first, second]}, MOVIE, 'en', 'Test.1080p')
        self.assertEqual([r['file_id'] for r in rows], [43, 42])
        self.assertNotIn('[', rows[1]['metadata']['edition'])
        self.assertNotIn('\n', rows[1]['metadata']['edition'])

    def test_invalid_inputs_and_changed_response_fail(self):
        for language in ('', 'English', '../en', 'en,es', 'en\r\nX:a'):
            with self.assertRaises(FilterError): sub.language_code(language)
        for value in (True, None, 'oops', 'tt0000000'):
            with self.assertRaises(FilterError): sub.imdb_number(value)
        for payload in ([], {}, {'data': None}, {'data': [record()] * 61}):
            with self.assertRaises(FilterError): sub.candidates(payload, MOVIE, 'en', 'Test')

    def test_only_bounded_https_provider_urls(self):
        for url in ('http://www.opensubtitles.com/a', 'https://evil.test/a',
                    'https://www.opensubtitles.com.evil.test/a', 'https://user:pass@www.opensubtitles.com/a',
                    'https://127.0.0.1/a', 'https://www.opensubtitles.com:444/a',
                    'https://www.opensubtitles.com/a#fragment', 'https://www.opensubtitles.com/\nfoo',
                    None, 'https://www.opensubtitles.com/' + 'a' * 8192):
            with self.assertRaises(FilterError): sub.safe_url(url, sub.DOWNLOAD_HOSTS)


class Transport(unittest.TestCase):
    def setUp(self):
        self.request = Mock()
        self.client = sub.Client('test-family-key', 'test-user', 'test-password', 'test-version',
                                 request=self.request, wait=Mock())
        self.addCleanup(self.client.close)

    def test_login_search_and_download_credentials_scoped(self):
        replies = [response({'base_url': 'vip-api.opensubtitles.com', 'token': 'test-token'}),
                   response({'data': [record()]}), response({'link': 'https://www.opensubtitles.com/download/test'}),
                   response(SRT)]
        self.request.side_effect = replies
        rows = self.client.search(MOVIE, 'en', 'Test.1080p')
        result = self.client.download(rows[0], 'damn')
        self.assertEqual(result['source'], 'OpenSubtitles word silencing')
        self.assertEqual(result['segments'][0]['start'], 10)
        self.assertEqual(result['metadata']['imdb'], MOVIE['imdb'])
        calls = self.request.call_args_list
        self.assertIn('vip-api.opensubtitles.com', calls[1].args[1])
        self.assertEqual(calls[1].kwargs['headers']['Authorization'], 'Bearer test-token')
        self.assertEqual(calls[2].kwargs['json'], {'file_id': 42, 'sub_format': 'srt'})
        self.assertNotIn('Authorization', calls[3].kwargs['headers'])
        self.assertNotIn('Api-Key', calls[3].kwargs['headers'])
        self.assertTrue(all(call.kwargs['allow_redirects'] is False for call in calls))
        for reply in replies: reply.close.assert_called_once()

    def test_credentials_required_before_network(self):
        with self.assertRaises(FilterError):
            sub.Client('', 'user', 'pass', '1', request=self.request)
        self.request.assert_not_called()

    def test_auth_failure_or_bad_login_host_not_retried(self):
        for reply in (response(status=401), response({'base_url': 'evil.test', 'token': 'secret'}),
                      response({'base_url': 'api.opensubtitles.com', 'token': 'bad\r\nheader'})):
            self.request.reset_mock()
            self.request.return_value = reply
            with self.assertRaises(FilterError): self.client.login()
            self.assertEqual(self.request.call_count, 1)

    def test_quota_and_redirected_posts_are_not_retried(self):
        for reply in (response(status=429), response(status=406),
                      response(status=307, headers={'Location': 'https://api.opensubtitles.com/other'})):
            self.request.reset_mock()
            self.request.return_value = reply
            with self.assertRaises(FilterError): self.client.download(selection(), 'damn')
            self.assertEqual(self.request.call_count, 1)

    def test_get_redirect_outside_provider_blocked(self):
        self.request.return_value = response(status=302, headers={'Location': 'https://evil.test/steal'})
        with self.assertRaises(FilterError): self.client.api('GET', 'subtitles')
        self.assertEqual(self.request.call_count, 1)

    def test_download_redirect_has_no_credentials_and_is_bounded(self):
        self.client.token = 'secret'
        self.request.side_effect = [response({'link': 'https://www.opensubtitles.com/download/test'}),
            response(status=302, headers={'Location': 'https://dl.opensubtitles.com/test'}), response(SRT)]
        self.client.download(selection(), 'damn')
        for call in self.request.call_args_list[1:]:
            self.assertEqual(set(call.kwargs['headers']), {'User-Agent'})

    def test_unsafe_download_destination_blocked_before_fetch(self):
        self.request.return_value = response({'link': 'https://evil.test/download'})
        with self.assertRaises(FilterError): self.client.download(selection(), 'damn')
        self.assertEqual(self.request.call_count, 1)

    def test_response_limits_utf8_html_and_segmented_vtt(self):
        for body in (b'x' * (MAX_BYTES + 1), b'\xff\xfe', b'<html>login</html>',
                     b'WEBVTT\nX-TIMESTAMP-MAP=LOCAL:00:00.000,MPEGTS:1\n\n00:01 --> 00:02\ndamn'):
            self.request.side_effect = [response({'link': 'https://www.opensubtitles.com/download/test'}), response(body)]
            with self.assertRaises(FilterError): self.client.download(selection(), 'damn')

    def test_cancellation_and_errors_do_not_expose_credentials(self):
        self.client.cancelled = lambda: True
        with self.assertRaises(sub.SubtitleCancelled): self.client.login()
        self.request.assert_not_called()
        self.client.cancelled = lambda: False
        self.request.side_effect = RuntimeError('token=SECRET&password=SECRET')
        with self.assertRaises(FilterError) as caught: self.client.login()
        self.assertNotIn('SECRET', str(caught.exception))
        self.assertTrue(caught.exception.__suppress_context__)


class KodiFlow(unittest.TestCase):
    setUp = integration.KodiIntegration.setUp
    import_file = integration.KodiIntegration.import_file

    def test_manual_default_has_no_online_call(self):
        self.import_file('matching.srt', SRT.decode())
        with patch.object(sub, 'retrieve') as retrieve:
            result = self.kodi.load_subtitles(self.player, 'https://example.test/movie')
        retrieve.assert_not_called()
        self.assertEqual(result['segments'][0]['start'], 10)

    def test_online_prepare_reviews_downloaded_subtitle(self):
        self.values.update({'family.preferred': '4', 'family.subtitle_source': '1'})
        data = self.kodi.subtitle_mutes(SRT.decode(), 'damn')
        data['metadata'].update(selection()['metadata'])
        data['metadata']['imdb'] = 'tt1234567'
        data['source'] = 'OpenSubtitles word silencing'
        with patch.object(sub, 'retrieve', return_value=data) as retrieve:
            session = self.kodi.prepare(self.player, 'https://example.test/movie.mkv?token=secret')
        self.assertIsNotNone(session)
        retrieve.assert_called_once()
        review = self.control.dialog.textviewer.call_args.args[1]
        self.assertIn('OpenSubtitles', review)
        self.assertIn('Subtitle language: en', review)
        self.assertNotIn('token=secret', review)
        self.control.dialog.browseSingle.assert_not_called()

    def test_cancellation_does_not_fallback_or_start_playback(self):
        self.values.update({'family.preferred': '4', 'family.subtitle_source': '1'})
        with patch.object(sub, 'retrieve', side_effect=sub.SubtitleCancelled('cancelled')):
            with self.assertRaises(sub.SubtitleCancelled): self.kodi.prepare(self.player, 'https://example.test/movie')
        self.control.dialog.browseSingle.assert_not_called()
        self.control.dialog.yesnocustom.assert_not_called()

    def test_provider_error_fallback_requires_explicit_choice(self):
        self.values['family.subtitle_source'] = '1'
        self.control.dialog.yesno.return_value = False
        with patch.object(sub, 'retrieve', side_effect=FilterError('Unavailable')):
            with self.assertRaises(FilterError): self.kodi.load_subtitles(self.player, 'https://example.test/movie')
            self.control.dialog.browseSingle.assert_not_called()
            self.control.dialog.yesno.return_value = True
            self.import_file('local.srt', SRT.decode())
            result = self.kodi.load_subtitles(self.player, 'https://example.test/movie')
        self.assertEqual(result['metadata']['filename'], 'local.srt')

    def test_disabled_does_not_start_retrieval(self):
        self.values.update({'family.enabled': 'false', 'family.subtitle_source': '1'})
        with patch.object(sub, 'retrieve') as retrieve:
            self.assertIsNone(self.kodi.prepare(self.player, 'https://example.test/movie'))
        retrieve.assert_not_called()

    def test_ui_requires_selection_and_download_consent(self):
        self.values.update({'family.subtitle_api_key': 'key', 'opensubsusername': 'user', 'opensubspassword': 'password'})
        self.control.getUmbrellaVersion.return_value = '6.8.01+family.14'
        self.control.dialog.select.return_value = 0
        client = Mock()
        client.search.return_value = [selection()]
        self.control.dialog.yesno.return_value = False
        with patch.object(sub, 'Client', return_value=client):
            with self.assertRaises(sub.SubtitleCancelled): sub.retrieve(self.player, 'https://example.test/movie', self.control)
        client.download.assert_not_called()
        client.close.assert_called_once()

    def test_retrieve_uses_string_version_not_callable_addon_version(self):
        # Match real control.py where addonVersion is a function taking addon ID.
        self.values.update({'family.subtitle_api_key': 'key', 'opensubsusername': 'user', 'opensubspassword': 'password'})
        self.control.addonVersion = lambda addon: '6.8.01+family.14'
        self.control.getUmbrellaVersion = lambda: '6.8.01+family.14'
        self.control.progressDialog.iscanceled.return_value = False
        self.control.dialog.select.return_value = 0
        self.control.dialog.yesno.return_value = False
        matching = record()
        matching['attributes']['feature_details']['imdb_id'] = 1234567
        fake_session = Mock()
        fake_session.request.side_effect = [
            response({'base_url': 'api.opensubtitles.com', 'token': 'tok'}),
            response({'data': [matching]}),
        ]
        with patch.dict(sys.modules, {'requests': Mock(Session=Mock(return_value=fake_session))}):
            with self.assertRaises(sub.SubtitleCancelled):
                sub.retrieve(self.player, 'https://example.test/movie.mkv', self.control)
        self.assertEqual(fake_session.request.call_args_list[0].kwargs['headers']['User-Agent'],
                         'UmbrellaFamily v6.8.01+family.14')

    def test_legacy_after_start_downloader_is_disabled_during_family_sessions(self):
        tree = ast.parse((ROOT / 'omega/plugin.video.umbrella/resources/lib/modules/player.py').read_text())
        guard = next(node for node in ast.walk(tree) if isinstance(node, ast.If) and
                     any(isinstance(child, ast.Call) and isinstance(child.func, ast.Attribute) and
                         child.func.attr == 'get' and isinstance(child.func.value, ast.Call) and
                         isinstance(child.func.value.func, ast.Name) and child.func.value.func.id == 'Subtitles'
                         for statement in node.body for child in ast.walk(statement)) and
                     'family_filter' in ast.dump(node.test))
        for session, expected in ((None, True), (object(), False)):
            self.assertEqual(eval(compile(ast.Expression(guard.test), '<subtitle guard>', 'eval'),
                                  {'getSetting': lambda key: 'true', 'self': Mock(family_filter=session)}), expected)


class Backup(unittest.TestCase):
    def setUp(self):
        schema = (ROOT / 'omega/plugin.video.umbrella/resources/settings.xml').read_text()
        self.types = backup.preference_types(schema)
        self.values = {'family.subtitle_source': '1', 'family.subtitle_language': 'en',
                       'family.subtitle_api_key': 'PRIVATE-KEY', 'opensubsusername': 'user', 'opensubspassword': 'PRIVATE-PASSWORD'}

    def test_preferences_never_export_api_key(self):
        content = backup.serialize_preferences(lambda key: self.values.get(key, ''), self.types)
        self.assertNotIn('PRIVATE', content)
        self.assertNotIn('family.subtitle_api_key', backup.ALLOWED_SETTINGS)

    def test_declined_account_drops_online_preference_and_secrets(self):
        types = {key: self.types[key] for key in ('family.subtitle_source', 'family.subtitle_language')}
        choose = Mock(return_value=False)
        content = backup.serialize_backup(lambda key: self.values.get(key, ''), types, choose)
        choose.assert_called_once()
        self.assertNotIn('PRIVATE', content)
        self.assertNotIn('family.subtitle_source', json.loads(content)['settings'])

    def test_account_consent_round_trip_and_missing_key_disables_online(self):
        types = {key: self.types[key] for key in ('family.subtitle_source', 'family.subtitle_language')}
        content = backup.serialize_backup(lambda key: self.values.get(key, ''), types, lambda *args: True)
        values, accounts = backup.parse_backup(content, types)
        self.assertEqual(values['family.subtitle_source'], '1')
        self.assertEqual(accounts['opensubs']['family.subtitle_api_key'], 'PRIVATE-KEY')
        data = json.loads(content)
        data['accounts']['opensubs'].pop('family.subtitle_api_key')
        values, _ = backup.parse_backup(json.dumps(data), types)
        self.assertNotIn('family.subtitle_source', values)

    def test_preference_only_import_cannot_enable_network_mode(self):
        content = json.dumps({'format': backup.FORMAT, 'version': 1, 'settings': {
            'family.subtitle_source': '1', 'family.subtitle_language': 'en'}})
        values, accounts = backup.parse_backup(content, self.types)
        self.assertNotIn('family.subtitle_source', values)
        self.assertEqual(accounts, {})

    def test_credentials_visible_without_enabling_legacy_downloads(self):
        root = ET.parse(ROOT / 'omega/plugin.video.umbrella/resources/settings.xml')
        for key in ('opensubsusername', 'opensubspassword'):
            condition = root.find(".//setting[@id='%s']/dependencies/dependency/or/condition[@setting='family.subtitle_source']" % key)
            self.assertIsNotNone(condition)
            self.assertEqual(condition.text, '1')


if __name__ == '__main__':
    unittest.main()
