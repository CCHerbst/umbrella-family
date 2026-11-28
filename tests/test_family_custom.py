"""End-to-end tests for Filter Studio (Railway web app) and Kodi Custom Filter Studio provider."""
import json
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from unittest.mock import Mock
from urllib.error import HTTPError
from urllib.request import Request, urlopen
import xml.etree.ElementTree as ET

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'omega/plugin.video.umbrella'))
sys.path.insert(0, str(ROOT / 'filter-studio'))

import app as studio_app
import formats as studio_formats
from resources.lib.modules import family_filters as f
from resources.lib.modules import family_filter_custom as custom
from resources.lib.modules import settings_backup as backup
import test_family_filters as integration

TITANIC_MARKDOWN = """
| Time frame | Situation | Reason for concern |
|---|---|---|
| 00:09:45–00:11:30 | Recovery of Rose’s portrait | Nude drawing. |
| 00:38–00:45 | Jack intervenes when Rose considers jumping overboard | Suicide theme, fear and danger. |
| 00:48–00:53 | Rose examines Jack’s sketchbook | Nude drawings and discussion of his models. Approximate window. |
| 01:05–01:10 | Third-class party | Drinking, smoking and rowdy behavior. Lower concern. |
| 01:10–01:13 | Cal angrily confronts Rose | Intimidation and controlling behavior. |
| **01:24–01:29** | Jack draws Rose | Visible nudity in a romantic context. I'd skip this. |
| **01:33–01:37** | Jack and Rose in the car | Implied sexual intercourse. I'd skip this. |
| 01:38–01:49 | Iceberg collision and flooding | Mounting peril and frightening scenes. |
| 01:49–02:08 | Evacuation, Cal strikes Rose, Jack is trapped | Physical abuse, distress, drowning danger and profanity. |
| 02:20–02:26 | Cal pursues the couple | Gunfire and near-drowning. |
| **02:26–02:29** | Officer confronts panicked passengers | Shootings and suicide. I'd skip this. |
| 02:30–02:45 | Final sinking | Families facing death, terrified crowds, people falling and drowning. Very intense. |
| 02:45–03:01 | Aftermath in freezing water | Numerous deceased passengers, including a child, and Jack’s death. Emotionally distressing. |
"""


def _local_req(method, url, headers=None, timeout=None, stream=True, allow_redirects=False):
    req = Request(url, headers=headers or {}, method=method)
    try:
        with urlopen(req, timeout=5) as resp:
            body = resp.read()
            return Mock(status_code=resp.status, headers=dict(resp.headers),
                        iter_content=Mock(return_value=[body]), close=Mock())
    except HTTPError as err:
        body = err.read()
        code = err.code
        err.close()
        return Mock(status_code=code, headers={}, iter_content=Mock(return_value=[body]), close=Mock())


class FilterStudioFormatTests(unittest.TestCase):
    def test_titanic_markdown_table_parses_all_13_cues_with_hm_detection_and_roundtrips_kodi(self):
        parsed = studio_formats.parse_pasted_table(TITANIC_MARKDOWN, two_part_mode='auto')
        self.assertTrue(parsed['interpreted_two_part_as_hm'])
        segs = parsed['segments']
        self.assertEqual(len(segs), 13)
        # First row: 00:09:45 -> 00:11:30
        self.assertEqual((segs[0]['start'], segs[0]['end']), (9 * 60 + 45, 11 * 60 + 30))
        # Row 6 (**01:24–01:29** Jack draws Rose): 84m -> 89m, nudity, severe
        self.assertEqual((segs[5]['start'], segs[5]['end']), (84 * 60, 89 * 60))
        self.assertIn('nudity', segs[5]['categories'])
        self.assertEqual(segs[5]['intensity'], 'severe')
        # Row 9 (Evacuation, Cal strikes Rose): multi-category (abuse + fear + language!)
        self.assertTrue({'abuse', 'fear', 'language'}.issubset(set(segs[8]['categories'])))
        # Last row (02:45–03:01): 165m -> 181m
        self.assertEqual((segs[12]['start'], segs[12]['end']), (165 * 60, 181 * 60))

        # Round-trip through Kodi's real MCF, EDL, and SKP parsers!
        sheet = dict(studio_formats.TITANIC_STARTER, segments=segs,
                     reference_time=138.0, reference_desc='Title card fades in')
        mcf = studio_formats.export_mcf(sheet)
        kodi_mcf = f.parse_mcf(mcf)
        # Multi-category cues emit one MCF line per mapped category (>= 13 total rules)
        self.assertGreater(len(kodi_mcf['segments']), 13)
        self.assertEqual(kodi_mcf['metadata']['imdb'], 'tt0120338')
        self.assertEqual(kodi_mcf['metadata']['reference']['time'], 138.0)
        self.assertIn('Kids (8+)', kodi_mcf['metadata']['edition'])

        edl = studio_formats.export_edl(sheet)
        self.assertEqual(len(f.parse_edl(edl)['segments']), 13)

        skp = studio_formats.export_skp(sheet)
        self.assertEqual(len(f.parse_skp(skp)['segments']), 13)

    def test_five_column_markdown_table_preserves_multi_categories_and_5_level_intensity(self):
        table = (
            '| Time frame | Situation | Reason | Category | Intensity | Action |\n'
            '|---|---|---|---|---|---|\n'
            '| 00:05:00-00:06:00 | Evacuation chaos | Abuse, peril and swearing | abuse, fear, language | very high | skip |\n'
            '| 00:10:00-00:10:15 | Swearing | Profane outburst | language | moderate | mute |\n'
        )
        res = studio_formats.parse_pasted_table(table)
        self.assertEqual(len(res['segments']), 2)
        self.assertEqual(res['segments'][0]['categories'], ['abuse', 'fear', 'language'])
        self.assertEqual(res['segments'][0]['intensity'], 'very_high')
        self.assertEqual(res['segments'][0]['action'], 'skip')
        self.assertEqual(res['segments'][1]['categories'], ['language'])
        self.assertEqual(res['segments'][1]['intensity'], 'moderate')
        self.assertEqual(res['segments'][1]['action'], 'mute')

        # Multi-category cue emits all 3 MCF category lines (emotionalViolence->violence, fear, language)
        mcf = studio_formats.export_mcf({'title': 'Test', 'imdb': 'tt1234567', 'media_type': 'movie',
                                         'version_label': 'Kids', 'segments': res['segments']})
        parsed = f.parse_mcf(mcf)
        first_cue_cats = {s['category'] for s in parsed['segments'] if s['start'] == 300.0}
        self.assertEqual(first_cue_cats, {'violence', 'fear', 'language'})
        self.assertIn('[Abuse, Fear, Language / Very High]', parsed['segments'][0]['label'])
        # Enabling ONLY 'fear' in Kodi still skips the 00:05:00-00:06:00 multi-category scene!
        tl = f.compile_timeline(parsed, {'fear': 1, 'violence': 0, 'language': 0, 'nudity': 0, 'sex': 0, 'drugs': 0, 'other': 0}, padding=0, mute=True)
        self.assertEqual(tl['skip'], [(300.0, 360.0)])
        self.assertEqual(tl['mute'], [])


class FilterStudioLiveEndToEndTests(unittest.TestCase):
    def setUp(self):
        integration.KodiIntegration.setUp(self)
        self.tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmpdir.cleanup)
        db_path = Path(self.tmpdir.name) / 'studio.db'
        self.server, self.store = studio_app.create_server('127.0.0.1', 0, db_path=db_path, seed_starter=True)
        self.port = self.server.server_address[1]
        self.base = 'http://127.0.0.1:%d' % self.port
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.addCleanup(self.server.shutdown)
        self.addCleanup(self.server.server_close)

    def _json(self, method, path, body=None):
        data = json.dumps(body).encode('utf-8') if body is not None else None
        req = Request(self.base + path, data=data, headers={'Content-Type': 'application/json'}, method=method)
        with urlopen(req, timeout=5) as resp:
            return resp.status, json.loads(resp.read().decode('utf-8'))

    def test_health_crud_age_versions_and_parse_table_api(self):
        code, health = self._json('GET', '/health')
        self.assertEqual(code, 200)
        self.assertTrue(health['ok'])
        # Seeded with 2 Titanic age-group starter versions (Kids 8+ and Teens 13+)
        self.assertEqual(health['count'], 2)

        code, listing = self._json('GET', '/api/filters?imdb=tt0120338&type=movie')
        self.assertEqual(code, 200)
        self.assertEqual(len(listing['filters']), 2)
        versions = {item['version_label'] for item in listing['filters']}
        self.assertEqual(versions, {'Kids (8+)', 'Teens (13+)'})

        # Parse table endpoint
        code, parsed = self._json('POST', '/api/parse-table', {'text': TITANIC_MARKDOWN, 'two_part_mode': 'auto'})
        self.assertEqual(code, 200)
        self.assertEqual(len(parsed['segments']), 13)

        # Create, update, and delete a TV episode filter
        ep_payload = {
            'title': 'The Office',
            'year': 2005,
            'imdb': 'tt0386676',
            'media_type': 'episode',
            'season': 1,
            'episode': 1,
            'version_label': 'Kids (8+)',
            'edition': 'Netflix / Blu-ray',
            'author': 'Parent',
            'notes': 'Episode pilot filter',
            'segments': [
                {'start': '00:01:00', 'end': '00:01:15', 'situation': 'Joke', 'reason': 'Crude humor',
                 'category': 'language', 'intensity': 'moderate', 'action': 'mute', 'enabled': True},
            ],
        }
        code, created = self._json('POST', '/api/filters', ep_payload)
        self.assertEqual(code, 201)
        ep_id = created['id']

        ep_payload['version_label'] = 'Tweens (11+)'
        code, updated = self._json('PUT', '/api/filters/' + ep_id, ep_payload)
        self.assertEqual(code, 200)
        self.assertEqual(updated['version_label'], 'Tweens (11+)')

        # Verify Kodi can fetch and identity-check the TV episode MCF directly!
        data = custom.fetch_custom_mcf(self.base, ep_id, 'episode', 'tt0386676', season=1, episode=1, request=_local_req)
        self.assertEqual(data['source'], 'CleanCut')
        self.assertEqual(data['segments'][0]['action'], 'mute')
        self.assertEqual(data['metadata']['showimdb'], 'tt0386676')

        # Wrong episode fails closed!
        with self.assertRaisesRegex(f.FilterError, 'different season or episode'):
            custom.fetch_custom_mcf(self.base, ep_id, 'episode', 'tt0386676', season=1, episode=2, request=_local_req)

        code, deleted = self._json('DELETE', '/api/filters/' + ep_id)
        self.assertEqual(code, 200)
        self.assertTrue(deleted['deleted'])

    def test_kodi_prepare_pulls_age_group_version_from_live_filter_studio(self):
        self.player.imdb = 'tt0120338'
        self.player.name = 'Titanic (1997)'
        self.values.update({
            'family.enabled': 'true',
            'family.preferred': '7',  # Custom Filter Studio
            'family.custom_server': self.base,
            'family.padding': '0',
            'family.nudity': '1',
            'family.sex': '1',
            'family.violence': '1',
            'family.language': '1',
            'family.drugs': '1',
            'family.fear': '1',
            'family.other': '1',
        })
        # Two Titanic versions exist -> Kodi shows version chooser; pick index 0 (Kids 8+, 13 skips)
        self.control.dialog.select.return_value = 0
        self.control.dialog.yesnocustom.return_value = 1
        real_browse = custom.browse_custom
        with unittest.mock.patch('resources.lib.modules.family_filter_custom.browse_custom',
                                 side_effect=lambda url, p, c: real_browse(url, p, c, request=_local_req)):
            session = self.kodi.prepare(self.player, 'https://cdn.example/Titanic.1997.mkv')
        self.assertIsNotNone(session)
        # Verify version labels appeared in Kodi's selector
        labels = self.control.dialog.select.call_args.args[1]
        self.assertTrue(any('Kids (8+)' in lbl for lbl in labels))
        self.assertTrue(any('Teens (13+)' in lbl for lbl in labels))
        self.assertGreaterEqual(len(session.timeline['skip']), 5)
        review_text = self.control.dialog.textviewer.call_args.args[1]
        self.assertIn('CleanCut', review_text)

    def test_custom_server_setting_in_backup_and_url_validation(self):
        self.assertIn('family.custom_server', backup.ALLOWED_SETTINGS)
        root = ET.parse(ROOT / 'omega/plugin.video.umbrella/resources/settings.xml').getroot()
        self.assertIsNotNone(root.find('.//setting[@id="family.custom_server"]'))
        with self.assertRaises(f.FilterError):
            custom.normalize_server_url('ftp://example.com')
        with self.assertRaises(f.FilterError):
            custom.normalize_server_url('https://user:pass@example.com')
        self.assertEqual(custom.normalize_server_url('https://studio.up.railway.app/'), 'https://studio.up.railway.app')

    def test_api_filters_returns_rich_summary_and_picker_formats_details_and_comparison(self):
        from resources.lib.modules import family_filter_picker_ui as picker
        items = custom.fetch_custom_list(self.base, 'movie', 'tt0120338', request=_local_req)
        self.assertEqual(len(items), 2)
        kids = next(it for it in items if 'Kids' in it['version_label'])
        teens = next(it for it in items if 'Teens' in it['version_label'])
        self.assertGreater(kids['skip_seconds'], teens['skip_seconds'])
        self.assertIn('Nudity', kids['category_counts'])
        self.assertEqual(teens['min_intensity'], 'very_high')
        self.assertEqual(kids['min_intensity'], 'low')
        self.assertGreaterEqual(len(kids['sample_scenes']), 5)

        kids_data = picker.build_picker_item_data(kids)
        teens_data = picker.build_picker_item_data(teens)
        self.assertIn('13 skips', kids_data['skips_num'])
        self.assertIn('removed', kids_data['skips_sub'])
        self.assertIn('Broad', kids_data['range_sub'])
        self.assertIn('Strongest', teens_data['range_sub'])
        self.assertIn('Categories Covered:', kids_data['details'])
        self.assertIn('00:09:45-00:11:30', kids_data['details'])

        comparison = picker.format_comparison_text('Titanic (1997)', items)
        self.assertIn('Kids (8+)', comparison)
        self.assertIn('Teens (13+)', comparison)
        self.assertIn('Categories:', comparison)

        # Fallback dialog supports choosing "Compare all versions" then selecting index 1
        self.control.dialog.select.side_effect = [2, 1]
        chosen = picker.choose_cleancut_version('Titanic (1997)', items, self.control)
        self.assertEqual(chosen['id'], items[1]['id'])
        self.control.dialog.textviewer.assert_called_once()

    def test_provider_ordering_puts_cleancut_first_when_available_and_disabled_when_missing(self):
        # 1. Available CleanCut -> listed FIRST (index 0) with version summary
        items = custom.fetch_custom_list(self.base, 'movie', 'tt0120338', request=_local_req)
        choices = self.kodi.provider_choices(self.player, 'available', 'available',
                                             custom_state='available', custom_items=items)
        self.assertEqual(choices[0][0], 'custom_server')
        self.assertIn('CleanCut', choices[0][1])
        self.assertIn('2 versions available', choices[0][1])

        # 2. Missing CleanCut for this title -> listed as not enabled (disabled key)
        missing_choices = self.kodi.provider_choices(self.player, 'available', 'available',
                                                     custom_state='missing', custom_items=[])
        self.assertNotEqual(missing_choices[0][0], 'custom_server')
        keys = [k for k, _ in missing_choices]
        self.assertIn('custom_server_disabled', keys)
        disabled_label = dict(missing_choices)['custom_server_disabled']
        self.assertIn('not enabled', disabled_label)

        # 3. Clicking disabled CleanCut in Ask mode shows explanation and returns to chooser
        self.values['family.enabled'] = 'true'
        self.values['family.preferred'] = '0'
        self.values['family.custom_server'] = ''
        default_choices = self.kodi.provider_choices(self.player, 'unknown', 'unknown')
        disabled_idx = [k for k, _ in default_choices].index('custom_server_disabled')
        self.control.dialog.select.side_effect = [disabled_idx, -1]
        with self.assertRaisesRegex(f.FilterError, 'cancelled'):
            self.kodi.prepare(self.player, 'https://cdn.example/movie.mkv')
        self.control.dialog.ok.assert_called_once()
        self.assertIn('not enabled', self.control.dialog.ok.call_args.args[1].lower())

        # 4. In Ask mode with live server & matching title -> CleanCut appears FIRST and launches directly!
        self.player.imdb = 'tt0120338'
        self.player.name = 'Titanic (1997)'
        self.values['family.custom_server'] = self.base
        self.values['family.padding'] = '0'
        self.control.dialog.ok.reset_mock()
        self.control.dialog.select.reset_mock()
        self.control.dialog.select.side_effect = [0, 0]  # 0 = CleanCut (first!), then 0 = first version
        self.control.dialog.yesnocustom.return_value = 1
        orig_check = custom.check_custom_availability
        orig_browse = custom.browse_custom
        with unittest.mock.patch('resources.lib.modules.family_filter_custom.check_custom_availability',
                                 side_effect=lambda *a, **kw: orig_check(*a, request=_local_req, **kw)), \
             unittest.mock.patch('resources.lib.modules.family_filter_custom.browse_custom',
                                 side_effect=lambda *a, **kw: orig_browse(*a, request=_local_req, **kw)):
            session = self.kodi.prepare(self.player, 'https://cdn.example/Titanic.1997.mkv')
        self.assertIsNotNone(session)
        first_menu_labels = self.control.dialog.select.call_args_list[0].args[1]
        self.assertTrue(first_menu_labels[0].startswith('CleanCut - 2 versions available'))

    def test_xml_picker_dialog_populates_listitems_and_handles_actions(self):
        from resources.lib.modules import family_filter_picker_ui as picker
        items = custom.fetch_custom_list(self.base, 'movie', 'tt0120338', request=_local_req)

        class FakeListItem:
            def __init__(self, label='', label2=''):
                self.label, self.label2, self.props = label, label2, {}
            def setProperty(self, k, v):
                self.props[k] = v

        class FakeListControl:
            def __init__(self):
                self.items = []
                self.selected = 0
            def reset(self):
                self.items.clear()
            def addItems(self, items):
                self.items.extend(items)
            def getSelectedPosition(self):
                return self.selected

        created = []
        class FakeWindowXMLDialog:
            def __init__(self, xml, path, skin, res):
                self.xml, self.path, self.skin, self.res = xml, path, skin, res
                self.props = {}
                self.list_ctrl = FakeListControl()
                self.focused = None
                self.closed = False
                created.append(self)
            def setProperty(self, k, v):
                self.props[k] = v
            def getControl(self, cid):
                assert cid == 200
                return self.list_ctrl
            def setFocusId(self, cid):
                self.focused = cid
            def getFocusId(self):
                return self.focused
            def close(self):
                self.closed = True
            def doModal(self):
                self.onInit()
                # Move down to item 1 -> updates live preview properties on the window!
                self.list_ctrl.selected = 1
                self.onAction(Mock(getId=Mock(return_value=4)))
                self.onClick(101)  # Compare all versions
                # Press OK / Enter (action 7) while focused on list 200 -> selects item 1!
                self.onAction(Mock(getId=Mock(return_value=7)))

        fake_xbmcgui = type('FakeXbmcGui', (), {'WindowXMLDialog': FakeWindowXMLDialog, 'ListItem': FakeListItem})
        self.control.addonId.return_value = 'plugin.video.umbrella'
        self.control.addonPath.return_value = '/addons/plugin.video.umbrella'
        with unittest.mock.patch.dict(sys.modules, {'xbmcgui': fake_xbmcgui}):
            chosen = picker.choose_cleancut_version('Titanic (1997)', items, self.control)
        self.assertEqual(chosen['id'], items[1]['id'])
        self.assertEqual(len(created), 1)
        win = created[0]
        self.assertEqual(win.xml, 'family_cleancut_picker.xml')
        self.assertEqual(win.focused, 200)
        self.assertEqual(len(win.list_ctrl.items), 2)
        self.assertEqual(win.props['family.picker.sel_title'], items[1]['version_label'])
        self.assertIn('Categories Covered:', win.props['family.picker.sel_details'])
        self.assertIn('removed', win.props['family.picker.sel_skips_sub'])
        self.control.dialog.textviewer.assert_called_once()

        # Single CleanCut version ALSO shows the rich split-pane XML picker with tailored single-version labels!
        created.clear()
        self.control.dialog.textviewer.reset_mock()
        with unittest.mock.patch.dict(sys.modules, {'xbmcgui': fake_xbmcgui}):
            single_chosen = picker.choose_cleancut_version('Titanic (1997)', [items[0]], self.control)
        self.assertEqual(single_chosen['id'], items[0]['id'])
        self.assertEqual(len(created), 1)
        self.assertIn('1 version saved', created[0].props['family.picker.subtitle'])
        self.assertEqual(created[0].props['family.picker.watch_label'], 'Watch with this version')
        self.assertEqual(created[0].props['family.picker.compare_label'], 'Full scene list')

    def test_cleancut_automatic_smart_alignment_and_streamlined_launch(self):
        # Build 10 distinctive dialogue cues spanning 00:00:30 to 00:20:00
        def _mk_srt(shift=0.0):
            lines_data = [
                (30, 'Good morning everyone welcome aboard the ocean liner today'),
                (120, 'Look at the horizon across the Atlantic ocean right now'),
                (240, 'We should head down to the dining room before dinner starts'),
                (360, 'Have you seen the portrait sketches inside that leather portfolio'),
                (480, 'The orchestra is tuning their violins on the grand staircase'),
                (620, 'Captain says the wireless operators received an ice warning message'),
                (760, 'Please hold onto the wooden railing while the wind blows hard'),
                (900, 'All passengers must gather near the lifeboats on the upper deck'),
                (1040, 'Keep your lantern raised high so the rescue boat can spot us'),
                (1180, 'Nobody will ever forget the quiet stillness of that cold night'),
            ]
            out = []
            for idx, (sec, txt) in enumerate(lines_data, 1):
                s = sec + shift
                e = s + 3.0
                def _ts(v):
                    ms = int(round(v * 1000))
                    h, ms = divmod(ms, 3600000)
                    m, ms = divmod(ms, 60000)
                    ss, ms = divmod(ms, 1000)
                    return '%02d:%02d:%02d,%03d' % (h, m, ss, ms)
                out.append('%d\n%s --> %s\n%s' % (idx, _ts(s), _ts(e), txt))
            return '\n\n'.join(out) + '\n'

        anchor_srt = _mk_srt(0.0)
        shifted_stream_srt = _mk_srt(12.0)  # Stream has +12.0s studio bumper offset

        code, created_sheet = self._json('POST', '/api/filters', {
            'title': 'Synced Voyage',
            'year': 2022,
            'imdb': 'tt4444555',
            'media_type': 'movie',
            'version_label': 'Kids (8+)',
            'edition': 'Theatrical',
            'author': 'CleanCut',
            'anchor_srt': anchor_srt,
            'segments': [
                {'start': 300, 'end': 330, 'situation': 'Intense scene', 'reason': 'Peril',
                 'categories': ['fear'], 'intensity': 'high', 'action': 'skip', 'enabled': True},
            ],
        })
        self.assertEqual(code, 201)
        self.assertTrue(created_sheet['has_anchors'])

        # Verify /api/filters/<id>/anchors serves the compact dialogue anchor SRT
        fetched_anchors = custom.fetch_custom_anchors(self.base, created_sheet['id'], request=_local_req)
        self.assertIn('welcome aboard the ocean liner', fetched_anchors)

        class FakeListItem:
            def __init__(self, label='', label2=''):
                self.label, self.label2, self.props = label, label2, {}
            def setProperty(self, k, v):
                self.props[k] = v

        class FakeListControl:
            def __init__(self):
                self.items = []
                self.selected = 0
            def reset(self):
                self.items.clear()
            def addItems(self, items):
                self.items.extend(items)
            def getSelectedPosition(self):
                return self.selected

        click_control = [100]  # 100 = Watch with this version; 103 = Timing tools
        class FakeWindowXMLDialog:
            def __init__(self, xml, path, skin, res):
                self.props = {}
                self.list_ctrl = FakeListControl()
                self.focused = None
            def setProperty(self, k, v):
                self.props[k] = v
            def getControl(self, cid):
                return self.list_ctrl
            def setFocusId(self, cid):
                self.focused = cid
            def getFocusId(self):
                return self.focused
            def close(self):
                pass
            def doModal(self):
                self.onInit()
                self.onClick(click_control[0])

        fake_xbmcgui = type('FakeXbmcGui', (), {'WindowXMLDialog': FakeWindowXMLDialog, 'ListItem': FakeListItem})
        self.control.addonId.return_value = 'plugin.video.umbrella'
        self.control.addonPath.return_value = '/addons/plugin.video.umbrella'
        self.control.dataPath = self.tmpdir.name
        self.player.imdb = 'tt4444555'
        self.player.name = 'Synced Voyage (2022)'
        self.values.update({
            'family.enabled': 'true',
            'family.preferred': '7',
            'family.custom_server': self.base,
            'family.padding': '0',
            'family.remember_timing': 'true',
            'family.stream_probe': 'false',
            'family.fear': '1',
        })
        orig_browse = custom.browse_custom
        stream_url = 'https://cdn.example/Synced.Voyage.2022.1080p.mkv'

        # 1. Watch directly via CleanCut picker -> auto-aligns +12.0s AND skips redundant textviewer & yesnocustom!
        self.control.dialog.textviewer.reset_mock()
        self.control.dialog.yesnocustom.reset_mock()
        self.control.notification.reset_mock()
        with unittest.mock.patch.dict(sys.modules, {'xbmcgui': fake_xbmcgui}), \
             unittest.mock.patch('resources.lib.modules.family_filter_custom.browse_custom',
                                 side_effect=lambda *a, **kw: orig_browse(*a, request=_local_req, **kw)), \
             unittest.mock.patch('resources.lib.modules.family_filter_subtitles.fetch_auto_stream_srt',
                                 return_value=(shifted_stream_srt, 'Hash-matched captions')):
            session = self.kodi.prepare(self.player, stream_url)
        self.assertIsNotNone(session)
        self.assertEqual(len(session.timeline['skip']), 1)
        self.assertAlmostEqual(session.timeline['skip'][0][0], 312.0, delta=0.2)
        self.assertAlmostEqual(session.timeline['skip'][0][1], 342.0, delta=0.2)
        self.control.dialog.textviewer.assert_not_called()
        self.control.dialog.yesnocustom.assert_not_called()
        self.control.notification.assert_called()
        self.assertIn('Auto-aligned', self.control.notification.call_args.kwargs['message'])

        # 2. Re-playing the same stream recalls saved alignment automatically without fetching captions again!
        self.control.dialog.textviewer.reset_mock()
        self.control.dialog.yesnocustom.reset_mock()
        with unittest.mock.patch.dict(sys.modules, {'xbmcgui': fake_xbmcgui}), \
             unittest.mock.patch('resources.lib.modules.family_filter_custom.browse_custom',
                                 side_effect=lambda *a, **kw: orig_browse(*a, request=_local_req, **kw)), \
             unittest.mock.patch('resources.lib.modules.family_filter_subtitles.fetch_auto_stream_srt',
                                 side_effect=AssertionError('Should recall saved alignment instead of refetching')):
            session2 = self.kodi.prepare(self.player, stream_url)
        self.assertAlmostEqual(session2.timeline['skip'][0][0], 312.0, delta=0.2)
        self.control.dialog.yesnocustom.assert_not_called()

        # 3. Clicking "Timing tools" (id 103) in CleanCut picker opens Timing tools directly
        click_control[0] = 103
        self.values['family.remember_timing'] = 'false'
        self.control.dialog.select.reset_mock()
        self.control.dialog.select.return_value = 0  # Enter offsets manually
        self.control.dialog.input.return_value = '5'
        self.control.dialog.yesnocustom.return_value = 1
        with unittest.mock.patch.dict(sys.modules, {'xbmcgui': fake_xbmcgui}), \
             unittest.mock.patch('resources.lib.modules.family_filter_custom.browse_custom',
                                 side_effect=lambda *a, **kw: orig_browse(*a, request=_local_req, **kw)):
            session3 = self.kodi.prepare(self.player, stream_url)
        self.assertEqual(self.control.dialog.select.call_args.args[0], 'Timing tools')
        self.assertEqual(session3.timeline['skip'], [(305.0, 335.0)])
        self.control.dialog.yesnocustom.assert_called_once()

        # 4. Parent Audit mode STILL requires explicit unfiltered confirmation even via CleanCut picker
        click_control[0] = 100
        self.values['family.audit_next'] = '2'
        self.control.dialog.yesnocustom.reset_mock()
        self.control.dialog.yesnocustom.return_value = 1
        with unittest.mock.patch.dict(sys.modules, {'xbmcgui': fake_xbmcgui}), \
             unittest.mock.patch('resources.lib.modules.family_filter_custom.browse_custom',
                                 side_effect=lambda *a, **kw: orig_browse(*a, request=_local_req, **kw)), \
             unittest.mock.patch('resources.lib.modules.family_filter_subtitles.fetch_auto_stream_srt',
                                 return_value=(None, None)):
            audit_session = self.kodi.prepare(self.player, stream_url)
        self.assertIsNotNone(audit_session)
        self.control.dialog.yesnocustom.assert_called_once()
        self.assertIn('WILL play', self.control.dialog.yesnocustom.call_args.args[1])

        # 5. Extra-footage cut warning DOES pause with a focused warning confirmation dialog
        self.values['family.audit_next'] = '0'
        # Verify CleanCut honors ALL enabled CleanCut categories even when global Kodi sliders disable fear/other/drugs!
        self.values['family.fear'] = '0'
        self.values['family.violence'] = '3'
        self.control.dialog.yesnocustom.reset_mock()
        self.control.dialog.yesnocustom.return_value = 1
        fake_auto = ({
            'time_map': {'mode': 'piecewise', 'scale': 1.0, 'offset': 0.0, 'anchors': [[0.0, 0.0], [1000.0, 1050.0]]},
            'summary': 'Auto-aligned (Hash-matched captions · cut detected)',
            'short_summary': 'Hash-matched captions · cut detected',
            'unreviewed_gaps': [(600.0, 650.0, 50.0)],
            'target_source': 'Hash-matched captions',
        }, None)
        with unittest.mock.patch.dict(sys.modules, {'xbmcgui': fake_xbmcgui}), \
             unittest.mock.patch('resources.lib.modules.family_filter_custom.browse_custom',
                                 side_effect=lambda *a, **kw: orig_browse(*a, request=_local_req, **kw)), \
             unittest.mock.patch.object(self.kodi, 'auto_align_cleancut', return_value=fake_auto):
            warn_session = self.kodi.prepare(self.player, stream_url)
        self.assertIsNotNone(warn_session)
        # Fear skip MUST still be present despite family.fear == '0' in global settings!
        self.assertEqual(len(warn_session.timeline['skip']), 1)
        self.control.dialog.yesnocustom.assert_called_once()
        self.assertIn('EXTRA FOOTAGE', self.control.dialog.yesnocustom.call_args.args[1])

        # 6. Regression guard: mislabeled PAL subtitle (scale ~0.959) MUST be rejected on a 23.976fps stream!
        pal_stream_srt = _mk_srt(0.0)
        # Compress timestamps by 23.976/25.0 (PAL speedup)
        pal_lines = []
        for idx, (sec, txt) in enumerate([
            (30, 'Good morning everyone welcome aboard the ocean liner today'),
            (120, 'Look at the horizon across the Atlantic ocean right now'),
            (240, 'We should head down to the dining room before dinner starts'),
            (360, 'Have you seen the portrait sketches inside that leather portfolio'),
            (480, 'The orchestra is tuning their violins on the grand staircase'),
            (620, 'Captain says the wireless operators received an ice warning message'),
            (760, 'Please hold onto the wooden railing while the wind blows hard'),
            (900, 'All passengers must gather near the lifeboats on the upper deck'),
            (1040, 'Keep your lantern raised high so the rescue boat can spot us'),
            (1180, 'Nobody will ever forget the quiet stillness of that cold night'),
        ], 1):
            s = sec * (23.976 / 25.0)
            e = s + 2.8
            def _ts_pal(v):
                ms = int(round(v * 1000))
                h, ms = divmod(ms, 3600000)
                m, ms = divmod(ms, 60000)
                ss, ms = divmod(ms, 1000)
                return '%02d:%02d:%02d,%03d' % (h, m, ss, ms)
            pal_lines.append('%d\n%s --> %s\n%s' % (idx, _ts_pal(s), _ts_pal(e), txt))
        pal_stream_srt = '\n\n'.join(pal_lines) + '\n'
        data_with_anchor = {'metadata': {'_anchor_fetcher': lambda: anchor_srt}}
        with unittest.mock.patch('resources.lib.modules.family_filter_subtitles.fetch_auto_stream_srt',
                                 return_value=(pal_stream_srt, 'Release-matched captions')):
            rejected_report, _ = self.kodi.auto_align_cleancut(
                self.player, stream_url, data_with_anchor,
                stream_info={'container': 'mkv', 'fps': 23.976, 'duration': 11694.0},
            )
        self.assertIsNone(rejected_report)

    def test_rest_opensubtitles_rejects_mislabeled_generic_title_only_subtitles(self):
        from resources.lib.modules import family_filter_subtitles as ffs
        # Generic "anglais.srt | Titanic (1997)" tagged fps=24.000 must NOT match a random Blu-ray release
        fake_items = [
            {
                'SubFormat': 'srt',
                'SubActualCD': '1',
                'SubFileName': 'anglais.srt',
                'MovieReleaseName': 'Titanic (1997)',
                'MovieFPS': '24.000',
                'SubDownloadsCnt': '73534',
                'SubLastTS': '02:55:59',
                'SubDownloadLink': 'https://dl.opensubtitles.org/en/download/src-api/vrf-1/file/111.gz',
            },
            {
                'SubFormat': 'srt',
                'SubActualCD': '1',
                'SubFileName': 'Titanic.1997.720p.BluRay.X264-AMIABLE.srt',
                'MovieReleaseName': 'Titanic.1997.720p.BluRay.X264-AMIABLE',
                'MovieFPS': '23.976',
                'SubDownloadsCnt': '514415',
                'SubLastTS': '03:03:02',
                'SubDownloadLink': 'https://dl.opensubtitles.org/en/download/src-api/vrf-1/file/222.gz',
            },
        ]
        sample_srt = b'1\n00:03:18,000 --> 00:03:20,000\nHello world.\n'

        class FakeResp:
            def __init__(self, body, status=200):
                self.status_code = status
                self._body = body
            def iter_content(self, chunk_size=16384):
                yield self._body
            def close(self):
                pass

        def fake_req(method, url, **kw):
            if 'rest.opensubtitles.org' in url:
                return FakeResp(json.dumps(fake_items).encode('utf-8'))
            return FakeResp(sample_srt)

        expected = {'type': 'movie', 'imdb': 'tt0120338'}
        # Different release group (FGT) with no moviehash hit -> must return (None, None), NOT pick anglais.srt or AMIABLE!
        srt_none, lbl_none = ffs._fetch_rest_opensubtitles_auto_srt(
            expected, 'en', 'Titanic.1997.1080p.BluRay.x264.DTS-FGT.mkv',
            stream_info={'fps': 23.976, 'duration': 11694.0},
            request=fake_req, title_hint='Titanic 1997',
        )
        self.assertIsNone(srt_none)
        self.assertIsNone(lbl_none)

        # Exact matching release group (AMIABLE) -> matches cleanly!
        srt_ok, lbl_ok = ffs._fetch_rest_opensubtitles_auto_srt(
            expected, 'en', 'Titanic.1997.1080p.BluRay.x264-AMIABLE.mkv',
            stream_info={'fps': 23.976, 'duration': 11694.0},
            request=fake_req, title_hint='Titanic 1997',
        )
        self.assertIn('Hello world', srt_ok or '')
        self.assertEqual(lbl_ok, 'Release-matched captions')

        # Canonical CC lookup strictly for CleanCut sanitized CC masking picks AMIABLE (514k dls, 23.976fps), never anglais.srt!
        player_stub = type('P', (), {'media_type': 'movie', 'imdb': 'tt0120338', 'meta': {}})()
        ctrl_stub = type('C', (), {'setting': lambda self, k: 'en' if 'lang' in k else '', 'monitor': Mock(abortRequested=Mock(return_value=False))})()
        cc_srt, cc_lbl = ffs.fetch_canonical_cc_srt(
            player_stub, 'https://cdn.example/Titanic.1997.1080p.BluRay.x264.DTS-FGT.mkv',
            ctrl_stub, stream_info={'fps': 23.976, 'duration': 11694.0}, request=fake_req,
        )
        self.assertIn('Hello world', cc_srt or '')
        self.assertIn('AMIABLE', cc_lbl or '')

    def test_cleancut_attaches_length_matched_masked_cc_for_muted_cues(self):
        # Verify CleanCut prepares sanitized CC with ******* masking and hide_subtitles=False!
        def _mk_srt():
            cues = [
                (30, 'Good morning everyone welcome aboard the ocean liner today'),
                (120, 'Look at the horizon across the Atlantic ocean right now'),
                (198, 'You are so full of shit, boss.'),
                (250, 'We had enough of that bullshit!'),
                (360, 'Have you seen the portrait sketches inside that leather portfolio'),
                (480, 'The orchestra is tuning their violins on the grand staircase'),
                (620, 'Captain says the wireless operators received an ice warning message'),
                (760, 'Please hold onto the wooden railing while the wind blows hard'),
                (900, 'All passengers must gather near the lifeboats on the upper deck'),
                (1040, 'Keep your lantern raised high so the rescue boat can spot us'),
                (1180, 'Nearer, my God, to Thee.'),
            ]
            out = []
            for idx, (sec, txt) in enumerate(cues, 1):
                h, rem = divmod(sec, 3600)
                m, s = divmod(rem, 60)
                h2, rem2 = divmod(sec + 2, 3600)
                m2, s2 = divmod(rem2, 60)
                out.append('%d\n%02d:%02d:%02d,000 --> %02d:%02d:%02d,000\n%s' % (idx, h, m, s, h2, m2, s2, txt))
            return '\n\n'.join(out) + '\n'

        full_srt = _mk_srt()
        code, sheet = self._json('POST', '/api/filters', {
            'title': 'Ocean Mask',
            'year': 1997,
            'imdb': 'tt5555666',
            'media_type': 'movie',
            'version_label': 'Kids (8+)',
            'edition': 'Theatrical',
            'author': 'CleanCut',
            'anchor_srt': full_srt,
            'segments': [
                {'start': 198, 'end': 200, 'situation': 'Profanity', 'reason': 'Profanity',
                 'categories': ['language'], 'intensity': 'moderate', 'action': 'mute', 'enabled': True},
                {'start': 250, 'end': 252, 'situation': 'Profanity', 'reason': 'Profanity',
                 'categories': ['language'], 'intensity': 'moderate', 'action': 'mute', 'enabled': True},
            ],
        })
        self.assertEqual(code, 201)

        class FakeListItem:
            def __init__(self, label='', label2=''):
                self.label, self.label2, self.props = label, label2, {}
            def setProperty(self, k, v):
                self.props[k] = v

        class FakeListControl:
            def __init__(self):
                self.items = []
            def reset(self):
                self.items.clear()
            def addItems(self, items):
                self.items.extend(items)
            def getSelectedPosition(self):
                return 0

        class FakeWindowXMLDialog:
            def __init__(self, xml, path, skin, res):
                self.props = {}
                self.list_ctrl = FakeListControl()
            def setProperty(self, k, v):
                self.props[k] = v
            def getControl(self, cid):
                return self.list_ctrl
            def setFocusId(self, cid):
                pass
            def getFocusId(self):
                return 200
            def close(self):
                pass
            def doModal(self):
                self.onInit()
                self.onClick(100)

        fake_xbmcgui = type('FakeXbmcGui', (), {'WindowXMLDialog': FakeWindowXMLDialog, 'ListItem': FakeListItem})
        self.control.addonId.return_value = 'plugin.video.umbrella'
        self.control.addonPath.return_value = '/addons/plugin.video.umbrella'
        self.control.dataPath = self.tmpdir.name
        self.player.imdb = 'tt5555666'
        self.player.name = 'Ocean Mask (1997)'
        self.values.update({
            'family.enabled': 'true',
            'family.preferred': '7',
            'family.custom_server': self.base,
            'family.padding': '1',
            'family.mute': 'true',
            'family.cc_mode': '2',
            'family.remember_timing': 'false',
            'family.stream_probe': 'false',
            'family.words': 'shit, bullshit',
        })
        orig_browse = custom.browse_custom
        with unittest.mock.patch.dict(sys.modules, {'xbmcgui': fake_xbmcgui}), \
             unittest.mock.patch('resources.lib.modules.family_filter_custom.browse_custom',
                                 side_effect=lambda *a, **kw: orig_browse(*a, request=_local_req, **kw)), \
             unittest.mock.patch('resources.lib.modules.family_filter_subtitles.fetch_auto_stream_srt',
                                 return_value=(None, None)), \
             unittest.mock.patch('resources.lib.modules.family_filter_subtitles.fetch_canonical_cc_srt',
                                 return_value=(full_srt, 'Ocean.Mask.1997.BluRay-AMIABLE.srt')):
            session = self.kodi.prepare(self.player, 'https://cdn.example/Ocean.Mask.1997.BluRay.mkv')
        self.assertIsNotNone(session)
        self.assertIsNotNone(session.sanitized_cc)
        self.assertEqual(session.sanitized_cc['mode'], 'mask')
        self.assertFalse(session.sanitized_cc['hide_subtitles'])
        self.assertEqual(session.sanitized_cc['masked_cues'], 2)
        self.assertIn('You are so full of ****, boss.', session.sanitized_cc['srt'])
        self.assertIn('We had enough of that ********!', session.sanitized_cc['srt'])
        self.assertIn('Nearer, my God, to Thee.', session.sanitized_cc['srt'])


if __name__ == '__main__':
    unittest.main()
