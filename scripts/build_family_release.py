#!/usr/bin/env python3
"""Build a deterministic, download-only Kodi 21 beta repository (stdlib only)."""
import argparse
import ast
import hashlib
import html
import io
import json
from pathlib import Path
import re
import subprocess
from xml.etree import ElementTree as ET
import zipfile

ROOT = Path(__file__).resolve().parents[1]
OLD_ID = 'plugin.video.umbrella'
ADDON_ID = 'plugin.video.umbrellafamily'
REPO_ID = 'repository.umbrellafamily'
REPO_VERSION = '1.0.0'
PUBLIC_REPO = 'CCHerbst/umbrella-family-repo'
BASE_URL = 'https://ccherbst.github.io/umbrella-family-repo'
TEXT_SUFFIXES = {'.py', '.xml', '.po', '.txt', '.json', '.md', '.html'}


def release_number(version):
    match = re.fullmatch(r'6\.8\.01\+family\.([1-9][0-9]*)', version)
    if not match:
        raise ValueError('Expected version 6.8.01+family.N (positive integer N)')
    return int(match.group(1))


def transform(data):
    # Keep Python filenames and third-party module IDs. Isolate plugin routes,
    # profile paths, shared Window properties, context menus, and settings cache.
    text = data.decode('utf-8')
    text = text.replace(OLD_ID, ADDON_ID)
    text = re.sub(r'\bumbrella\.(?!py\b)', 'umbrellafamily.', text)
    text = text.replace('umbrella_settings', 'umbrellafamily_settings')
    text = text.replace('isUmbrella_widget', 'isUmbrellaFamily_widget')
    return text.encode('utf-8')


def xml_bytes(root):
    return ET.tostring(root, encoding='utf-8', xml_declaration=True)


def zip_bytes(files):
    output = io.BytesIO()
    with zipfile.ZipFile(output, 'w', zipfile.ZIP_DEFLATED, compresslevel=9) as archive:
        for name, data in sorted(files.items()):
            info = zipfile.ZipInfo(name, date_time=(2026, 1, 1, 0, 0, 0))
            info.compress_type = zipfile.ZIP_DEFLATED
            info.external_attr = 0o100644 << 16
            archive.writestr(info, data)
    return output.getvalue()


def source_files(root):
    # Explicit scope: no .git, user profiles, local backups, .env, or unrelated
    # inherited upstream ZIPs. Include all mirrors because parity tests need them.
    if (root / '.git').exists():
        paths = subprocess.check_output(
            ['git', 'ls-files', '--cached', '--others', '--exclude-standard', '-z'], cwd=root
        ).decode().split('\0')
    else:
        # The corresponding-source ZIP intentionally contains no Git history.
        paths = [str(p.relative_to(root)) for p in root.rglob('*') if p.is_file()]
    prefixes = tuple('%s/%s/' % (v, OLD_ID) for v in ('matrix', 'nexus', 'omega', 'piers'))
    for relative in sorted(set(paths)):
        path = Path(relative)
        if not relative or path.is_absolute() or '..' in path.parts:
            continue
        if any(p.startswith('.') or p == '__pycache__' for p in path.parts):
            continue
        if path.suffix in ('.pyc', '.pyo'):
            continue
        if relative == 'README.md' or relative.startswith(prefixes + ('scripts/', 'tests/', 'skin.estuary.family/')):
            full = root / path
            if full.is_symlink():
                raise ValueError('Refusing source symlink: ' + relative)
            if full.is_file():
                yield relative, full.read_bytes()


def build(output, version, root=ROOT):
    beta = release_number(version)
    output = Path(output)
    if output.exists() and any(output.iterdir()):
        raise ValueError('Build output must be empty; publishing preserves prior releases separately')
    output.mkdir(parents=True, exist_ok=True)
    sources = dict(source_files(root))
    prefix = 'omega/' + OLD_ID + '/'
    packaged = {}
    for relative, data in sources.items():
        if not relative.startswith(prefix):
            continue
        name = relative[len(prefix):]
        if Path(name).suffix in TEXT_SUFFIXES:
            data = transform(data)
        if name.endswith('.py'):
            ast.parse(data.decode('utf-8-sig'), filename=name, feature_version=(3, 8))
        packaged[name] = data
    manifest = ET.fromstring(packaged['addon.xml'])
    manifest.set('id', ADDON_ID)
    manifest.set('version', version)
    metadata = manifest.find("extension[@point='xbmc.addon.metadata']")
    metadata.find('summary').text = (
        'Umbrella Family - beta %s. Experimental filtering; not a child-safety guarantee.' % beta)
    metadata.find('description').text = (
        'Independent Umbrella fork with optional scene skipping, subtitle-based word silencing, '
        'and Parent Audit. Kodi 21 beta channel. Adult review is required; filter coverage and '
        'timing vary by source. Not affiliated with Kodi or the original Umbrella maintainers.')
    metadata.find('website').text = BASE_URL + '/'
    metadata.find('source').text = BASE_URL + '/source/umbrella-family-%s-source.zip' % version
    metadata.find('news').text = (
        'Beta %s: refreshed frosted-glass playback, Parent Audit, reference-landmark, and source-availability UI '
        'with playback progress bars, live clocks, dynamic ON/UNFILTERED status badges, fixed Parent Audit D-pad navigation, '
        'and fixed reference-preview, OpenSubtitles version, and cached-settings runtime issues. '
        'Retains the optional Estuary Family skin (umbrella icon beside Info during reviewed playback), subtitle word review, '
        'and guarded live mode switching between filtered playback, unfiltered playback, and Parent Audit. '
        'Category/timing changes still require restarting through review. '
        'Timing/coverage remain unverified; Fire TV device and credentialed subtitle-download testing remain required. '
        'Adult-only testing required. Repository updates preserve the separate Umbrella Family profile.' % beta)
    packaged['addon.xml'] = xml_bytes(manifest)
    packaged['FAMILY-RELEASE.txt'] = (
        'Umbrella Family %s\nIndependent modified distribution of Umbrella, GPLv3.\n'
        'Built with scripts/build_family_release.py from the corresponding source ZIP.\n'
        'Release transformation isolates identity, shared property names and settings keys.\n'
        'Copyright and license notices from upstream are retained.\n' % version).encode()
    repo = ET.Element('addon', id=REPO_ID, name='Umbrella Family Repository (Beta)',
                      version=REPO_VERSION, **{'provider-name': 'Umbrella Family contributors'})
    extension = ET.SubElement(repo, 'extension', point='xbmc.addon.repository')
    directory = ET.SubElement(extension, 'dir', minversion='21.0.0', maxversion='21.99.99')
    ET.SubElement(directory, 'info').text = BASE_URL + '/omega/addons.xml'
    ET.SubElement(directory, 'checksum').text = BASE_URL + '/omega/addons.xml.md5'
    ET.SubElement(directory, 'datadir').text = BASE_URL + '/omega/'
    # GitHub Pages cannot emit Kodi's content-sha256 response header. HTTPS plus
    # immutable ZIP names are used; SHA256SUMS provides independent verification.
    ET.SubElement(directory, 'hashes').text = 'false'
    info = ET.SubElement(repo, 'extension', point='xbmc.addon.metadata')
    for key, value in [('summary', 'Umbrella Family beta updates for Kodi 21 Omega'),
                       ('description', 'Install once for future beta updates. Adult review required.'),
                       ('platform', 'all'), ('license', 'GPL-3.0-or-later'),
                       ('website', BASE_URL + '/')]:
        ET.SubElement(info, key).text = value
    installer = REPO_ID + '-' + REPO_VERSION + '.zip'
    repo_zip = zip_bytes({REPO_ID + '/addon.xml': xml_bytes(repo),
                          REPO_ID + '/LICENSE.txt': packaged['LICENSE.txt']})
    files = {
        installer: repo_zip,
        'omega/%s/%s' % (REPO_ID, installer): repo_zip,
        'omega/%s/%s-%s.zip' % (ADDON_ID, ADDON_ID, version): zip_bytes(
            {ADDON_ID + '/' + name: data for name, data in packaged.items()}),
        'source/umbrella-family-%s-source.zip' % version: zip_bytes(
            {'umbrella-family-source/' + name: data for name, data in sources.items()}),
        '.nojekyll': b'',
        'LICENSE.txt': packaged['LICENSE.txt'],
    }
    skin_prefix = 'skin.estuary.family/'
    skin_files = {name: data for name, data in sources.items() if name.startswith(skin_prefix)}
    if not skin_files:
        raise ValueError('Estuary Family skin source is missing')
    skin_manifest = ET.fromstring(skin_files[skin_prefix + 'addon.xml'])
    skin_version = skin_manifest.get('version')
    files['omega/skin.estuary.family/skin.estuary.family-%s.zip' % skin_version] = zip_bytes(skin_files)
    for asset in skin_manifest.findall("extension[@point='xbmc.addon.metadata']/assets/*"):
        files['omega/skin.estuary.family/' + asset.text] = skin_files[skin_prefix + asset.text]
    addons = ET.Element('addons')
    addons.extend([manifest, repo, skin_manifest])
    files['omega/addons.xml'] = xml_bytes(addons)
    files['omega/addons.xml.md5'] = hashlib.md5(files['omega/addons.xml']).hexdigest().encode()
    for asset in metadata.findall('assets/*'):
        files['omega/%s/%s' % (ADDON_ID, asset.text)] = packaged[asset.text]
    files['omega/%s/changelog-%s.txt' % (ADDON_ID, version)] = metadata.find('news').text.encode()
    replacements = {'VERSION': version, 'BETA': str(beta), 'BASE_URL': BASE_URL,
                    'INSTALLER': installer, 'ADDON_ID': ADDON_ID}
    for template, target in [('release_README.md', 'README.md'), ('release_index.html', 'index.html')]:
        text = (root / 'scripts' / template).read_text()
        for key, value in replacements.items():
            text = text.replace('{{' + key + '}}', html.escape(value) if target.endswith('.html') else value)
        files[target] = text.encode()
    checksums = {path: hashlib.sha256(data).hexdigest() for path, data in sorted(files.items()) if path.endswith('.zip')}
    files['SHA256SUMS'] = ''.join('%s  %s\n' % (digest, path) for path, digest in checksums.items()).encode()
    files['release.json'] = (json.dumps({'version': version, 'channel': 'beta', 'kodi': 21,
        'addon_id': ADDON_ID, 'repository_id': REPO_ID, 'sha256': checksums}, indent=2) + '\n').encode()
    for relative, data in files.items():
        path = output / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
    return files


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--version', required=True)
    parser.add_argument('--output', required=True, type=Path)
    args = parser.parse_args()
    build(args.output, args.version)
    print('Built %s in %s' % (args.version, args.output))
