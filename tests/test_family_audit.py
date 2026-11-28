"""Pure audit model and remote-overlay regression tests; no real Kodi required."""
import importlib.util
from pathlib import Path
import sys
import unittest
from unittest.mock import Mock, patch
import xml.etree.ElementTree as ET

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'omega/plugin.video.umbrella'))
from resources.lib.modules import family_filters as f
from resources.lib.modules.family_filter_audit import AuditModel, audit_rows, clock


class AuditModelTests(unittest.TestCase):
    def setUp(self):
        self.data = f.document([
            f.segment(10, 20, 'skip', 'violence', 'low', 'A fight'),
            f.segment(15, 25, 'mute', 'language', 'high', 'Strong language'),
            f.segment(40, 50, 'skip', 'fear', 'high', 'Scary creature')], 'test')
        self.thresholds = {'violence': 3, 'language': 1, 'fear': 0}
        self.rows = audit_rows(self.data, self.thresholds, padding=0, mute=True)
        self.timeline = f.compile_timeline(self.data, self.thresholds, padding=0, mute=True)
        self.model = AuditModel(self.rows, self.timeline, 'all')

    def test_all_marks_disabled_and_below_threshold(self):
        self.assertEqual([row['action'] for row in self.rows], [None, 'mute', None])
        self.assertEqual(self.rows[0]['selection'], 'below selected severity')
        self.assertEqual(self.rows[2]['selection'], 'category disabled')
        self.assertEqual(len(self.model.visible_rows()), 3)
        self.model.toggle()
        self.assertEqual(len(self.model.visible_rows()), 1)

    def test_boundaries_and_allow_banner(self):
        self.model.tick(10, 100, 0)
        self.assertEqual(len(self.model.active()), 1)
        self.assertIn('ALLOW', self.model.banner())
        self.assertIn('A fight', self.model.banner())
        self.model.tick(20, 100, 1)
        self.assertEqual(len(self.model.active()), 1)
        self.assertEqual(self.model.effective(), 'mute')
        self.assertIn('hide subtitles', self.model.banner())
        self.model.tick(25, 100, 2)
        self.assertEqual(self.model.active(), [])

    def test_skip_precedes_overlapping_mute_and_retains_both_reasons(self):
        rows = audit_rows(self.data, padding=0, mute=True)
        model = AuditModel(rows, f.compile_timeline(self.data, padding=0, mute=True), 'all')
        model.tick(16, 100, 0)
        self.assertEqual(model.effective(), 'skip')
        self.assertIn('A fight', model.banner())
        self.assertIn('Strong language', model.banner())

    def test_disabled_audio_muting_predicts_skip(self):
        rows = audit_rows(self.data, self.thresholds, padding=0, mute=False)
        self.assertEqual(rows[1]['action'], 'skip')
        self.assertEqual(rows[1]['selection'], 'audio markers set to skip')

    def test_offsets_padding_use_real_filter_compiler(self):
        rows = audit_rows(self.data, self.thresholds, offset=2, padding=1, mute=True)
        self.assertEqual((rows[1]['start'], rows[1]['end']), (16, 28))
        actual = f.compile_timeline(self.data, self.thresholds, 2, 1, True)
        self.assertEqual(actual['mute'], [(16, 28)])

    def test_invalid_disabled_marker_timing_is_not_ignored_in_audit(self):
        with self.assertRaises(f.FilterError):
            audit_rows(self.data, self.thresholds, offset=-30, padding=0)

    def test_navigate_merges_overlaps_and_leads_in(self):
        self.assertEqual(self.model.navigate(1, 0), 7)
        self.assertEqual(self.model.navigate(1, 7), 37)
        self.assertIsNone(self.model.navigate(1, 45))
        self.assertEqual(self.model.navigate(-1, 45), 37)
        self.assertEqual(self.model.navigate(-1, 37), 7)
        self.assertIsNone(self.model.navigate(-1, 7))

    def test_current_navigation_excludes_disabled_markers(self):
        self.model.toggle()
        self.assertEqual(self.model.navigate(1, 0), 12)
        self.assertIsNone(self.model.navigate(1, 20))

    def test_start_of_video_clamps_navigation(self):
        rows = audit_rows(f.parse_edl('1 2 0\n10 12 0'), padding=0)
        model = AuditModel(rows, {'skip': [], 'mute': []}, 'all')
        self.assertEqual(model.navigate(1, 0), 0)
        self.assertEqual(model.navigate(1, 0), 7)

    def test_empty_current_view_is_allowed_only_for_audit(self):
        settings = {category: 0 for category in f.CATEGORIES}
        with self.assertRaises(f.FilterError):
            f.compile_timeline(self.data, settings)
        timeline = f.compile_timeline(self.data, settings, allow_empty=True)
        model = AuditModel(audit_rows(self.data, settings), timeline, 'current')
        self.assertEqual(model.visible_rows(), [])
        self.assertIsNone(model.navigate(1, 0))
        self.assertEqual(model.effective(), 'allow')

    def test_no_false_safety_or_certification(self):
        self.model.tick(30, 100, 0)
        self.assertIn('not a content-safety rating', self.model.banner())
        self.assertIn('unverified', self.model.details())

    def test_startup_and_invalid_clocks(self):
        self.model.tick(-0.132, 0, 0)
        self.assertEqual(self.model.position, 0)
        self.model.tick(0, 100, 1)
        for position, duration, now in [(float('nan'), 100, 2), (0, 0, 2), (-0.2, 100, 6), (0, 30, 2)]:
            with self.subTest(position=position, duration=duration), self.assertRaises(f.FilterError):
                self.model.tick(position, duration, now)

    def test_provider_text_cannot_inject_kodi_markup(self):
        data = f.document([f.segment(0, 1, label='[COLOR red]Hi[/COLOR]\nhello')], 'test')
        row = audit_rows(data)[0]
        self.assertNotIn('[', row['label'])
        self.assertNotIn('\n', row['label'])

    def test_videoskip_combined_category_and_unknown_edl_reason(self):
        row = audit_rows(f.parse_skp('10 --> 15\nnudity 1'))[0]
        self.assertEqual(row['category'], 'sex/nudity (combined)')
        row = audit_rows(f.parse_edl('10 15 0'))[0]
        self.assertEqual(row['label'], 'No detailed reason supplied')
        self.assertEqual(row['severity'], 'unrated')

    def test_subtitle_rows_always_predict_mute(self):
        data = f.subtitle_mutes('1\n00:00:10,000 --> 00:00:12,000\ndamn', 'damn')
        row = audit_rows(data, {'language': 1}, padding=0, mute=True)[0]
        self.assertEqual(row['action'], 'mute')
        self.assertEqual(row['label'], 'Subtitle word match')

    def test_clock_format(self):
        self.assertEqual(clock(3661.9), '01:01:01')


class AuditOverlayTests(unittest.TestCase):
    def test_remote_controls_and_xml_ids_match(self):
        class Window:
            def __init__(self, *args):
                self.properties = {}
            def setProperty(self, key, value):
                self.properties[key] = value
            def getProperty(self, key):
                return self.properties.get(key, '')
            def show(self):
                self.onInit()
            def setFocusId(self, value):
                self.focus = value
        gui = Mock(WindowXMLDialog=Window, getCurrentWindowDialogId=Mock(return_value=13000))
        with patch.dict(sys.modules, {'xbmcgui': gui, 'resources.lib.modules.control': Mock()}):
            spec = importlib.util.spec_from_file_location('audit_ui_test', ROOT / 'omega/plugin.video.umbrella/resources/lib/modules/family_filter_audit_ui.py')
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
            command = Mock()
            host = Mock()
            with patch.dict(sys.modules, {'resources.lib.modules.family_filter_playback_ui': host}):
                self.assertIs(module.create_overlay(command), host.OverlayHost.return_value)
                host.OverlayHost.assert_called_once_with(module.AuditOverlay, 'family_audit.xml', command)
            window = module.AuditOverlay()
            window.command = command
            window.show()
            self.assertTrue(window.ready)
            self.assertEqual(window.window_id, 13000)
            self.assertEqual(window.focus, 100)
            for control_id, expected in [(100, 'next'), (101, 'previous'), (102, 'view'), (103, 'pause'), (104, 'details'), (105, 'stop')]:
                window.onClick(control_id)
                command.assert_called_with(expected)
            for action_id in (9, 10, 13, 92, 216):
                window.onAction(Mock(getId=Mock(return_value=action_id)))
                command.assert_called_with('stop')
            window.onAction(Mock(getId=Mock(return_value=79)))
            command.assert_called_with('play')
            root = ET.parse(ROOT / 'omega/plugin.video.umbrella/resources/skins/Default/1080i/family_audit.xml')
            self.assertEqual({int(node.get('id')) for node in root.findall('.//control[@type="button"]')}, set(range(100, 114)))
            window.onClick(112)
            command.assert_called_with('enable_filters')
            window.onClick(106)
            command.assert_called_with('align')
            for control_id, action in [(107, 'reference'), (108, 'reference_seek'), (109, 'back_second'),
                                       (110, 'forward_second'), (111, 'mark')]:
                window.onClick(control_id)
                command.assert_called_with(action)
                button = root.find('.//control[@id="%d"]' % control_id)
                self.assertIn('family.audit.can_mark', button.findtext('enable'))
            # Timing is collapsed initially and toggling it is presentation only.
            command.reset_mock()
            self.assertEqual(window.getProperty('family.audit.timing_open'), '')
            for properties, expected_focus in [({}, 113),
                    ({'family.audit.can_align': 'true'}, 106),
                    ({'family.audit.can_mark': 'true'}, 107)]:
                window.properties = dict(properties)
                window.onClick(113)
                self.assertEqual(window.getProperty('family.audit.timing_open'), 'true')
                self.assertEqual(window.focus, expected_focus)
                window.onClick(113)
                self.assertEqual(window.getProperty('family.audit.timing_open'), '')
                self.assertEqual(window.focus, 113)
            command.assert_not_called()


class FamilySkinLayoutTests(unittest.TestCase):
    def test_controls_are_on_screen_with_packaged_rounded_textures(self):
        skin = ROOT / 'omega/plugin.video.umbrella/resources/skins/Default'
        for name in ('family_audit.xml', 'family_playback.xml', 'family_reference.xml', 'family_cleancut_picker.xml'):
            with self.subTest(layout=name):
                raw_xml = (skin / '1080i' / name).read_text()
                self.assertNotIn('00000000', raw_xml, 'colordiffuse=00000000 renders opaque white in Kodi')
                self.assertNotIn('5EEAD4', raw_xml.upper(), 'Teal accent should use CleanCut deep blue')
                tree = ET.parse(skin / '1080i' / name)
                buttons = tree.findall('.//control[@type="button"]')
                lists = tree.findall('.//control[@type="list"]')
                ids = {button.get('id') for button in buttons}
                focusable_ids = ids | {lst.get('id') for lst in lists if lst.get('id')}
                self.assertEqual(len(ids), len(buttons))
                for button in buttons:
                    x, y, w, h = (int(button.findtext(key)) for key in ('left', 'top', 'width', 'height'))
                    self.assertTrue(0 <= x < x + w <= 1920)
                    self.assertTrue(0 <= y < y + h <= 1080)
                    self.assertGreaterEqual(w, 200)
                    self.assertGreaterEqual(h, 46)
                    for direction in ('onleft', 'onright', 'onup', 'ondown'):
                        self.assertIn(button.findtext(direction), focusable_ids)
                    for field in ('texturefocus', 'texturenofocus'):
                        texture = button.find(field)
                        self.assertEqual(texture.get('border'), '16')
                        self.assertTrue((skin / 'media' / texture.text).is_file())
                    self.assertIsNotNone(button.find('disabledcolor'))
                for prog in tree.findall('.//control[@type="progress"]'):
                    for cap in ('lefttexture', 'righttexture', 'overlaytexture'):
                        node = prog.find(cap)
                        self.assertTrue(node is None or not (node.text or '').strip(),
                                        'Progress %s must be empty to prevent Kodi 200px scaling bug' % cap)
                for tag in ('texture', 'texturebg', 'midtexture', 'lefttexture', 'righttexture', 'overlaytexture'):
                    for tex in tree.findall('.//' + tag):
                        if tex.text and not tex.text.startswith('$INFO'):
                            self.assertTrue((skin / 'media' / tex.text).is_file(), tex.text)
                self.assertTrue(all(font.text in ('font12', 'font13') for font in tree.findall('.//font')))

    def test_audit_dpad_navigates_between_main_and_timing_rows(self):
        root = ET.parse(ROOT / 'omega/plugin.video.umbrella/resources/skins/Default/1080i/family_audit.xml').getroot()
        buttons = {int(b.get('id')): b for b in root.findall('.//control[@type="button"]')}
        row1 = {100, 101, 102, 103}
        row2 = {104, 105, 112, 113}
        timing_ids = {106, 107, 108, 109, 110, 111}
        for cid in row1:
            self.assertIn(int(buttons[cid].findtext('onup')), timing_ids)
            self.assertIn(int(buttons[cid].findtext('ondown')), row2)
        for cid in row2:
            self.assertIn(int(buttons[cid].findtext('onup')), row1)
        for cid in timing_ids:
            self.assertIn(int(buttons[cid].findtext('ondown')), row1)

    def test_playback_header_clock_and_status_do_not_overlap(self):
        root = ET.parse(ROOT / 'omega/plugin.video.umbrella/resources/skins/Default/1080i/family_playback.xml').getroot()
        for mode_off in (False, True):
            boxes = []
            def collect(parent):
                for node in parent.findall('control'):
                    vis = node.findtext('visible', '')
                    if 'family.playback.mode' in vis:
                        is_off_only = '!' not in vis
                        if is_off_only != mode_off:
                            continue
                    if node.get('type') == 'group':
                        collect(node)
                    elif node.get('type') == 'label':
                        x, y, w, h = (int(node.findtext(k)) for k in ('left', 'top', 'width', 'height'))
                        boxes.append((node.findtext('label', ''), x, y, x + w, y + h))
            collect(root.find('controls'))
            for i, (la, ax1, ay1, ax2, ay2) in enumerate(boxes):
                for lb, bx1, by1, bx2, by2 in boxes[i + 1:]:
                    overlap = ax1 < bx2 and bx1 < ax2 and ay1 < by2 and by1 < ay2
                    self.assertFalse(overlap, 'Labels overlap (mode_off=%s): %r vs %r' % (mode_off, la, lb))

    def test_warning_and_main_controls_are_not_hidden_with_timing_tools(self):
        root = ET.parse(ROOT / 'omega/plugin.video.umbrella/resources/skins/Default/1080i/family_audit.xml').getroot()
        controls = root.find('controls')
        advanced = next(group for group in controls.findall('control[@type="group"]')
                        if 'timing_open' in group.findtext('visible', ''))
        self.assertEqual({int(button.get('id')) for button in advanced.findall('control[@type="button"]')}, set(range(106, 112)))
        self.assertEqual({int(button.get('id')) for button in controls.findall('control[@type="button"]')}, set(range(100, 106)) | {112, 113})
        headings = [control for control in controls.findall('control')
                    if 'family.audit.heading' in control.findtext('label', '')]
        self.assertEqual(len(headings), 1)
        self.assertIsNone(headings[0].find('visible'))


if __name__ == '__main__':
    unittest.main()
