"""Release artifact checks; no Kodi or network required."""
import ast
import hashlib
import importlib.util
import io
import json
from pathlib import Path
import tempfile
import unittest
from xml.etree import ElementTree as ET
import zipfile

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location('family_release', ROOT / 'scripts/build_family_release.py')
release = importlib.util.module_from_spec(spec)
spec.loader.exec_module(release)


class FamilyReleaseTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temporary = tempfile.TemporaryDirectory()
        cls.output = Path(cls.temporary.name) / 'site'
        cls.files = release.build(cls.output, '6.8.01+family.10')
        cls.zip_path = 'omega/%s/%s-6.8.01+family.10.zip' % (release.ADDON_ID, release.ADDON_ID)
        cls.archive = zipfile.ZipFile(io.BytesIO(cls.files[cls.zip_path]))

    @classmethod
    def tearDownClass(cls):
        cls.archive.close()
        cls.temporary.cleanup()

    def read(self, name):
        return self.archive.read(release.ADDON_ID + '/' + name)

    def test_identity_and_repository(self):
        manifest = ET.fromstring(self.read('addon.xml'))
        self.assertEqual(manifest.get('id'), release.ADDON_ID)
        self.assertEqual(manifest.get('name'), 'Umbrella Family')
        self.assertEqual(manifest.get('version'), '6.8.01+family.10')
        self.assertIn(release.ADDON_ID + '/umbrella.py', self.archive.namelist())
        index = ET.fromstring(self.files['omega/addons.xml'])
        self.assertEqual({a.get('id') for a in index}, {release.ADDON_ID, release.REPO_ID, 'skin.estuary.family'})
        self.assertEqual(self.files['omega/addons.xml.md5'].decode(),
                         hashlib.md5(self.files['omega/addons.xml']).hexdigest())
        skin = zipfile.ZipFile(io.BytesIO(self.files['omega/skin.estuary.family/skin.estuary.family-4.0.2.zip']))
        self.assertIsNone(skin.testzip())
        self.assertIn(b'controls_request', skin.read('skin.estuary.family/xml/VideoOSD.xml'))
        self.assertIn('skin.estuary.family/fonts/Inter-Medium.ttf', skin.namelist())
        self.assertIn(b'Inter-Medium.ttf', skin.read('skin.estuary.family/xml/Font.xml'))
        directory = index.find("addon[@id='%s']/extension/dir" % release.REPO_ID)
        self.assertEqual(directory.get('minversion'), '21.0.0')
        self.assertEqual(directory.get('maxversion'), '21.99.99')
        for tag in ('info', 'checksum', 'datadir'):
            self.assertTrue(directory.findtext(tag).startswith(release.BASE_URL + '/'))

    def test_package_clean_and_python_compatible(self):
        self.assertIsNone(self.archive.testzip())
        for name in self.archive.namelist():
            self.assertTrue(name.startswith(release.ADDON_ID + '/'))
            self.assertNotIn('__pycache__', name)
            self.assertNotIn('/.git', name)
            if Path(name).suffix in release.TEXT_SUFFIXES:
                text = self.archive.read(name).decode('utf-8-sig')
                self.assertNotIn(release.OLD_ID, text.replace(release.ADDON_ID, ''), name)
                self.assertNotIn('umbrella_settings', text, name)
                self.assertNotIn('umbrella.family.owner', text, name)
                if name.endswith('.py'):
                    ast.parse(text, feature_version=(3, 8))

    def test_assets_checksums_and_source_present(self):
        manifest = ET.fromstring(self.read('addon.xml'))
        for asset in manifest.findall("extension[@point='xbmc.addon.metadata']/assets/*"):
            self.assertEqual(self.files['omega/%s/%s' % (release.ADDON_ID, asset.text)], self.read(asset.text))
        info = json.loads(self.files['release.json'])
        for path, digest in info['sha256'].items():
            self.assertEqual(hashlib.sha256(self.files[path]).hexdigest(), digest)
        source = zipfile.ZipFile(io.BytesIO(self.files['source/umbrella-family-6.8.01+family.10-source.zip']))
        self.assertIn('umbrella-family-source/scripts/build_family_release.py', source.namelist())
        self.assertIn('umbrella-family-source/omega/plugin.video.umbrella/LICENSE.txt', source.namelist())
        self.assertNotIn('.git/config', source.namelist())

    def test_legacy_backup_import_and_no_armed_audit(self):
        namespace = {}
        exec(compile(self.read('resources/lib/modules/settings_backup.py'), '<packaged backup>', 'exec'), namespace)
        types = namespace['preference_types'](self.read('resources/settings.xml'))
        backup = json.dumps({'format': 'umbrella-preferences', 'version': 1, 'settings': {
            'umbrella.autostart': 'false', 'context.umbrella.addtoLibrary': 'true',
            'family.enabled': 'true', 'family.audit_next': '2', 'trakt.user.token': 'do-not-import'}})
        values, accounts = namespace['parse_backup'](backup, types)
        self.assertEqual(values['umbrellafamily.autostart'], 'false')
        self.assertEqual(values['context.umbrellafamily.addtoLibrary'], 'true')
        self.assertEqual(values['family.enabled'], 'true')
        self.assertNotIn('family.audit_next', values)
        self.assertNotIn('trakt.user.token', values)
        self.assertEqual(accounts, {})

    def test_reject_invalid_version_or_nonempty_output(self):
        for version in ('../test', '6.8.01+family.0', '6.8.01+family.10/dev'):
            with self.assertRaises(ValueError):
                release.release_number(version)
        with self.assertRaises(ValueError):
            release.build(self.output, '6.8.01+family.10')

    def test_corresponding_source_rebuild_is_identical_without_git(self):
        source = zipfile.ZipFile(io.BytesIO(self.files['source/umbrella-family-6.8.01+family.10-source.zip']))
        extracted = Path(self.temporary.name) / 'extracted'
        source.extractall(extracted)
        rebuilt = release.build(Path(self.temporary.name) / 'rebuilt', '6.8.01+family.10',
                                extracted / 'umbrella-family-source')
        self.assertEqual({k: hashlib.sha256(v).hexdigest() for k, v in self.files.items()},
                         {k: hashlib.sha256(v).hexdigest() for k, v in rebuilt.items()})


if __name__ == '__main__':
    unittest.main()
