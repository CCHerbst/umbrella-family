#!/usr/bin/env python3
"""Approximate XML layout previews, not Kodi screenshots. Requires Pillow.

Renders the family overlays using their packaged textures and Estuary font.
Does not emulate Kodi's layout engine, callback lifecycle, or remote input.
"""
import argparse
from pathlib import Path
import re
import xml.etree.ElementTree as ET
from PIL import Image, ImageDraw, ImageFont

ROOT = Path(__file__).resolve().parents[1]
SKIN = ROOT / 'omega/plugin.video.umbrella/resources/skins/Default'
FONT = ROOT / 'skin.estuary.family/fonts/Inter-Medium.ttf'
FONT_BOLD = ROOT / 'skin.estuary.family/fonts/Inter-SemiBold.ttf'


def rgba(value):
    value = value or 'FFFFFFFF'
    return tuple(int(value[i:i + 2], 16) for i in (2, 4, 6, 0))


def strip_kodi_markup(text):
    return re.sub(r'\[/?(?:B|I|UPPERCASE|LOWERCASE|COLOR(?: [^\]]+)?)\]', '', text)


def texture(element, width, height):
    source = Image.open(SKIN / 'media' / element.text).convert('RGBA')
    if element.get('flipy', '').lower() == 'true':
        source = source.transpose(Image.FLIP_TOP_BOTTOM)
    tint = rgba(element.get('colordiffuse'))
    fill = Image.new('RGBA', source.size, tint)
    fill.putalpha(source.getchannel('A').point(lambda alpha: alpha * tint[3] // 255))
    border = int(element.get('border', '0'))
    if not border or width <= border * 2 or height <= border * 2:
        return fill.resize((width, height))
    result = Image.new('RGBA', (width, height))
    sx, sy = (0, border, fill.width - border, fill.width), (0, border, fill.height - border, fill.height)
    dx, dy = (0, border, width - border, width), (0, border, height - border, height)
    for col in range(3):
        for row in range(3):
            part = fill.crop((sx[col], sy[row], sx[col + 1], sy[row + 1]))
            result.paste(part.resize((dx[col + 1] - dx[col], dy[row + 1] - dy[row])), (dx[col], dy[row]))
    return result


def render(filename, output, expanded=False, font_path=FONT):
    canvas = Image.new('RGBA', (1920, 1080), '#1B2836')
    draw = ImageDraw.Draw(canvas)
    for y in range(1080):
        shade = int(34 * (1 - y / 1080))
        draw.line((0, y, 1920, y), fill=(14 + shade, 24 + shade, 36 + shade))
    values = {
        '$INFO[Window().Property(family.playback.status)]': '12 skip / 8 mute intervals  ·  No selected interval here',
        '$INFO[Window().Property(family.playback.toggle)]': 'Disable filters',
        '$INFO[VideoPlayer.Title,,  ·  ]Timing / coverage unverified': 'Glass Onion (2022)  ·  Timing / coverage unverified',
        '[B]$INFO[Player.Time][/B]  [COLOR FF94A3B8]/  $INFO[Player.Duration][/COLOR]': '00:42:16  /  02:19:08',
        '$INFO[Player.Time] / $INFO[Player.Duration]': '00:42:16 / 02:19:08',
        '[B]$INFO[Window().Property(family.audit.heading)][/B]': 'PARENT AUDIT - UNFILTERED | All marked content | Timing / coverage unverified',
        '$INFO[Window().Property(family.audit.text)]': 'Current settings: would MUTE audio and hide subtitles; picture plays\nlanguage / high | MUTE (selected) | Strong language',
        '[B]$INFO[Window().Property(family.reference.heading)][/B]': 'Umbrella Family  ·  Reference landmark',
        '$INFO[Window().Property(family.reference.text)]': 'Reference time: 00:04:12.500\nOpening studio logo fade-out.\n\nAdult setup only. Find this same moment in your video, then continue to enter its measured timestamp.',
        '$INFO[Window().Property(family.reference.confirm)]': 'Continue to timestamp',
        '$INFO[Window().Property(family.reference.cancel)]': 'Cancel',
    }

    def paint(parent):
        for node in parent.findall('control'):
            condition = node.findtext('visible', '')
            if 'family.audit.timing_open' in condition and not expanded:
                continue
            if 'String.IsEmpty(Window().Property(family.audit.can_mark))' in condition and '!' not in condition:
                continue
            if 'String.IsEqual(Window().Property(family.playback.mode),off)' in condition and '!' not in condition:
                continue
            if node.get('type') == 'group':
                paint(node)
                continue
            x, y, w, h = (int(node.findtext(name, '0')) for name in ('left', 'top', 'width', 'height'))
            if node.get('type') == 'progress':
                bg = node.find('texturebg')
                mid = node.find('midtexture')
                if bg is not None:
                    canvas.alpha_composite(texture(bg, w, h), (x, y))
                if mid is not None:
                    canvas.alpha_composite(texture(mid, max(h, int(w * 0.34)), h), (x, y))
                continue
            focused = node.get('id') == ('107' if expanded and filename == 'family_audit.xml' else '100')
            bitmap = node.find('texture') if node.get('type') == 'image' else node.find('texturefocus' if focused else 'texturenofocus')
            if bitmap is not None and bitmap.text and not bitmap.text.startswith('$INFO'):
                canvas.alpha_composite(texture(bitmap, w, h), (x, y))
            # alpha_composite may replace Pillow's pixel buffer; bind a fresh
            # drawing context rather than retaining a stale buffer reference.
            painter = ImageDraw.Draw(canvas)
            text = node.findtext('label', '')
            if not text:
                continue
            is_bold = '[B]' in text
            text = strip_kodi_markup(values.get(text, text))
            size = 26 if node.findtext('font') == 'font12' else 30
            chosen_font = FONT_BOLD if is_bold and font_path == FONT and FONT_BOLD.is_file() else font_path
            font = ImageFont.truetype(str(chosen_font), size)
            color = rgba(node.findtext('focusedcolor' if focused else 'textcolor', 'FFFFFFFF'))
            lines = []
            for raw_line in text.splitlines():
                if node.get('type') == 'textbox' and raw_line:
                    current = ''
                    for word in raw_line.split(' '):
                        candidate = (current + ' ' + word).strip()
                        if current and painter.textlength(candidate, font=font) > w:
                            lines.append(current)
                            current = word
                        else:
                            current = candidate
                    lines.append(current)
                else:
                    lines.append(raw_line)
            for index, line in enumerate(lines):
                length = painter.textlength(line, font=font)
                if node.get('type') == 'button':
                    if length > w - 24:
                        raise ValueError('Button label would overflow: ' + line)
                    tx = x + (w - length) / 2
                elif node.findtext('align') == 'center':
                    tx = x + (w - length) / 2
                elif node.findtext('align') == 'right':
                    tx = x + w - length
                else:
                    tx = x
                ty = y + (h - size) / 2 if len(lines) == 1 else y + index * (size + 8)
                painter.text((tx, ty), line, font=font, fill=color, anchor='lt')

    paint(ET.parse(SKIN / '1080i' / filename).getroot().find('controls'))
    ImageDraw.Draw(canvas).text((24, 1050), 'Layout preview - not a Kodi device screenshot',
                                font=ImageFont.truetype(str(font_path), 18), fill='#94A3B8')
    canvas.convert('RGB').save(output)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', required=True, type=Path)
    parser.add_argument('--font', type=Path, default=FONT, help='Optional local preview font; actual Kodi skin controls fonts')
    args = parser.parse_args()
    args.output.mkdir(parents=True, exist_ok=True)
    for filename, name, expanded in [
        ('family_playback.xml', 'playback.png', False),
        ('family_audit.xml', 'audit.png', False),
        ('family_audit.xml', 'audit-timing.png', True),
        ('family_reference.xml', 'reference.png', False),
    ]:
        path = args.output / name
        render(filename, path, expanded, args.font)
        print(path)


if __name__ == '__main__':
    main()
