#!/usr/bin/env python3
"""Create a separate Estuary-based skin with an Umbrella Family playback button.

The source must be the Estuary skin from the same Kodi version as the target.
Never modify the built-in skin. Generated output is not a published release.
"""
import argparse
from pathlib import Path
import shutil
import xml.etree.ElementTree as ET

SKIN_ID = 'skin.estuary.family'
OWNER = 'umbrellafamily.family.owner'
READY = 'umbrellafamily.family.controls_ready'
REQUEST = 'umbrellafamily.family.controls_request'


def build(source, output, icon):
    source, output, icon = Path(source), Path(output), Path(icon)
    if output.exists():
        raise ValueError('Output already exists; choose a new empty path')
    root = ET.parse(source / 'addon.xml').getroot()
    if root.get('id') != 'skin.estuary':
        raise ValueError('Expected a Kodi Estuary skin as input')
    shutil.copytree(source, output)
    manifest = output / 'addon.xml'
    data = manifest.read_text(encoding='utf-8')
    old = '<addon id="skin.estuary" version="4.0.0" name="Estuary"'
    if old not in data:
        raise ValueError('Unsupported Estuary manifest version; use Kodi 21 Estuary')
    manifest.write_text(data.replace(old, '<addon id="%s" version="4.0.0" name="Estuary Family"' % SKIN_ID, 1), encoding='utf-8')
    shutil.copyfile(icon, output / 'media' / 'family-filter.png')
    osd = output / 'xml' / 'VideoOSD.xml'
    data = osd.read_text(encoding='utf-8')
    anchor = '\t\t\t\t\t<control type="radiobutton" id="70043">'
    button = '''\t\t\t\t\t<control type="radiobutton" id="70056">
\t\t\t\t\t\t<include content="OSDButton">
\t\t\t\t\t\t\t<param name="texture" value="family-filter.png"/>
\t\t\t\t\t\t</include>
\t\t\t\t\t\t<visible>!String.IsEmpty(Window(Home).Property(%s)) + !String.IsEmpty(Window(Home).Property(%s))</visible>
\t\t\t\t\t\t<onclick>SetProperty(%s,$INFO[Window(Home).Property(%s)],home)</onclick>
\t\t\t\t\t</control>
''' % (OWNER, READY, REQUEST, OWNER)
    if data.count(anchor) != 1 or 'id="70056"' in data:
        raise ValueError('Unsupported Estuary video OSD')
    osd.write_text(data.replace(anchor, button + anchor), encoding='utf-8')
    variables = output / 'xml' / 'Variables.xml'
    data = variables.read_text(encoding='utf-8')
    anchor = '\t\t<value condition="Control.HasFocus(70043)">$LOCALIZE[19033]</value>'
    if data.count(anchor) != 1:
        raise ValueError('Unsupported Estuary OSD labels')
    variables.write_text(data.replace(anchor, '\t\t<value condition="Control.HasFocus(70056)">Family Filters</value>\n' + anchor), encoding='utf-8')
    for name in ('addon.xml', 'xml/VideoOSD.xml', 'xml/Variables.xml'):
        ET.parse(output / name)


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('source', help='Kodi 21 Estuary directory')
    parser.add_argument('output', help='New output directory')
    parser.add_argument('icon', help='Umbrella Family icon PNG')
    args = parser.parse_args()
    build(args.source, args.output, args.icon)
