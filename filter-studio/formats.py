"""Standard filter format serializers (MCF 1.1.0, EDL, VideoSkip) and table importer.

Pure Python stdlib only so the Filter Studio web app deploys cleanly to Railway
with zero external dependencies.
"""
import re

VALID_CATEGORIES = (
    'nudity', 'sex', 'violence', 'abuse', 'language', 'drugs', 'fear', 'suicide', 'other',
)
VALID_INTENSITIES = ('low', 'moderate', 'high', 'very_high', 'severe')
INTENSITY_LABELS = {
    'low': 'Low',
    'moderate': 'Moderate',
    'high': 'High',
    'very_high': 'Very High',
    'severe': 'Severe',
}
INTENSITY_RANK = {name: idx for idx, name in enumerate(VALID_INTENSITIES)}
VALID_ACTIONS = ('skip', 'mute')
MAX_SECONDS = 12 * 3600

# Map Studio categories/intensities cleanly to standard MCF 1.1.0 vocabulary
# (preserving exact Studio category + 5-level intensity inside the MCF cue comment).
MCF_CATEGORY_MAP = {
    'nudity': 'nudity',
    'sex': 'sex',
    'violence': 'violence',
    'abuse': 'emotionalViolence',  # Standard MCF 1.1.0 subcategory -> violence in Kodi
    'language': 'language',
    'drugs': 'drugs',
    'fear': 'fear',
    'suicide': 'death',            # Standard MCF 1.1.0 subcategory -> fear in Kodi
    'other': 'other',
}
MCF_SEVERITY_MAP = {
    'low': 'low',
    'moderate': 'medium',
    'high': 'high',
    'very_high': 'high',
    'severe': 'high',
}

_TITANIC_BASE_SEGMENTS = [
    {'start': 9 * 60 + 45, 'end': 11 * 60 + 30, 'situation': "Recovery of Rose's portrait",
     'reason': 'Nude drawing.', 'action': 'skip', 'categories': ['nudity'], 'intensity': 'moderate', 'enabled': True},
    {'start': 38 * 60, 'end': 45 * 60, 'situation': 'Jack intervenes when Rose considers jumping overboard',
     'reason': 'Suicide theme, fear and danger.', 'action': 'skip', 'categories': ['suicide', 'fear'], 'intensity': 'high', 'enabled': True},
    {'start': 48 * 60, 'end': 53 * 60, 'situation': "Rose examines Jack's sketchbook",
     'reason': 'Nude drawings and discussion of his models. Approximate window.', 'action': 'skip', 'categories': ['nudity'], 'intensity': 'moderate', 'enabled': True},
    {'start': 65 * 60, 'end': 70 * 60, 'situation': 'Third-class party',
     'reason': 'Drinking, smoking and rowdy behavior. Lower concern.', 'action': 'skip', 'categories': ['drugs'], 'intensity': 'low', 'enabled': True},
    {'start': 70 * 60, 'end': 73 * 60, 'situation': 'Cal angrily confronts Rose',
     'reason': 'Intimidation and controlling behavior.', 'action': 'skip', 'categories': ['abuse', 'fear'], 'intensity': 'moderate', 'enabled': True},
    {'start': 84 * 60, 'end': 89 * 60, 'situation': 'Jack draws Rose',
     'reason': "Visible nudity in a romantic context. I'd skip this.", 'action': 'skip', 'categories': ['nudity', 'sex'], 'intensity': 'severe', 'enabled': True},
    {'start': 93 * 60, 'end': 97 * 60, 'situation': 'Jack and Rose in the car',
     'reason': "Implied sexual intercourse. I'd skip this.", 'action': 'skip', 'categories': ['sex'], 'intensity': 'severe', 'enabled': True},
    {'start': 98 * 60, 'end': 109 * 60, 'situation': 'Iceberg collision and flooding',
     'reason': 'Mounting peril and frightening scenes.', 'action': 'skip', 'categories': ['fear'], 'intensity': 'high', 'enabled': True},
    {'start': 109 * 60, 'end': 128 * 60, 'situation': 'Evacuation, Cal strikes Rose, Jack is trapped',
     'reason': 'Physical abuse, distress, drowning danger and profanity.', 'action': 'skip', 'categories': ['abuse', 'fear', 'language'], 'intensity': 'high', 'enabled': True},
    {'start': 140 * 60, 'end': 146 * 60, 'situation': 'Cal pursues the couple',
     'reason': 'Gunfire and near-drowning.', 'action': 'skip', 'categories': ['violence', 'fear'], 'intensity': 'high', 'enabled': True},
    {'start': 146 * 60, 'end': 149 * 60, 'situation': 'Officer confronts panicked passengers',
     'reason': "Shootings and suicide. I'd skip this.", 'action': 'skip', 'categories': ['violence', 'suicide'], 'intensity': 'severe', 'enabled': True},
    {'start': 150 * 60, 'end': 165 * 60, 'situation': 'Final sinking',
     'reason': 'Families facing death, terrified crowds, people falling and drowning. Very intense.', 'action': 'skip', 'categories': ['fear'], 'intensity': 'very_high', 'enabled': True},
    {'start': 165 * 60, 'end': 181 * 60, 'situation': 'Aftermath in freezing water',
     'reason': "Numerous deceased passengers, including a child, and Jack's death. Emotionally distressing.", 'action': 'skip', 'categories': ['fear'], 'intensity': 'very_high', 'enabled': True},
]

TITANIC_STARTER = {
    'title': 'Titanic',
    'year': 1997,
    'imdb': 'tt0120338',
    'media_type': 'movie',
    'season': None,
    'episode': None,
    'version_label': 'Kids (8+)',
    'edition': 'Theatrical (3h 14m)',
    'author': 'Family Starter Template',
    'notes': 'All 13 noted scenes enabled for younger viewers. Verify timestamps against your release in Parent Audit.',
    'reference_time': None,
    'reference_desc': '',
    'segments': [dict(row) for row in _TITANIC_BASE_SEGMENTS],
}

TITANIC_TEEN_STARTER = {
    'title': 'Titanic',
    'year': 1997,
    'imdb': 'tt0120338',
    'media_type': 'movie',
    'season': None,
    'episode': None,
    'version_label': 'Teens (13+)',
    'edition': 'Theatrical (3h 14m)',
    'author': 'Family Starter Template',
    'notes': 'Age-group version: only Very High & Severe scenes enabled (nudity, car scene, shootings/suicide, final sinking).',
    'reference_time': None,
    'reference_desc': '',
    'segments': [
        dict(row, enabled=(row['intensity'] in ('very_high', 'severe')))
        for row in _TITANIC_BASE_SEGMENTS
    ],
}


def normalize_category(value):
    raw = str(value or '').strip().lower().replace('-', '_').replace(' ', '_')
    aliases = {
        'nude': 'nudity', 'sexual': 'sex', 'sexuality': 'sex',
        'profanity': 'language', 'swearing': 'language', 'cursing': 'language',
        'alcohol': 'drugs', 'substance': 'drugs', 'smoking': 'drugs',
        'scary': 'fear', 'frightening': 'fear', 'distress': 'fear', 'horror': 'fear',
        'self_harm': 'suicide', 'domestic_abuse': 'abuse', 'physical_abuse': 'abuse',
        'emotional_abuse': 'abuse', 'intimidation': 'abuse',
    }
    raw = aliases.get(raw, raw)
    return raw if raw in VALID_CATEGORIES else 'other'


def normalize_categories(value):
    """Normalize a list or comma/slash/semicolon-separated string into unique canonical categories."""
    if isinstance(value, (list, tuple, set)):
        raw_items = list(value)
    else:
        raw_items = re.split(r'[,;/+|]+', str(value or ''))
    out = []
    for item in raw_items:
        text = str(item or '').strip()
        if not text:
            continue
        cat = normalize_category(text)
        if cat not in out:
            out.append(cat)
    return out or ['other']


def normalize_intensity(value):
    raw = str(value or '').strip().lower().replace('-', '_').replace(' ', '_')
    aliases = {
        'mild': 'low', '1': 'low',
        'medium': 'moderate', 'med': 'moderate', '2': 'moderate',
        '3': 'high',
        'veryhigh': 'very_high', '4': 'very_high',
        'extreme': 'severe', '5': 'severe',
    }
    raw = aliases.get(raw, raw)
    return raw if raw in VALID_INTENSITIES else 'moderate'


def format_clock(seconds, decimals=3):
    """Format seconds as HH:MM:SS.mmm (or HH:MM:SS when decimals == 0)."""
    total = max(0.0, float(seconds))
    if decimals <= 0:
        whole = int(round(total))
        h, rem = divmod(whole, 3600)
        m, s = divmod(rem, 60)
        return '%02d:%02d:%02d' % (h, m, s)
    ms = int(round(total * 1000.0))
    h, ms = divmod(ms, 3600000)
    m, ms = divmod(ms, 60000)
    s, ms = divmod(ms, 1000)
    return '%02d:%02d:%02d.%03d' % (h, m, s, ms)


def parse_clock(value, two_part_as_hm=False):
    """Parse seconds, HH:MM:SS(.mmm), MM:SS(.mmm), or HH:MM into float seconds."""
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        sec = float(value)
        if 0.0 <= sec <= MAX_SECONDS:
            return round(sec, 3)
        raise ValueError('Timestamp out of range')
    raw = str(value or '').strip().strip('*_`~')
    if not raw:
        raise ValueError('Empty timestamp')
    if re.fullmatch(r'\d+(?:\.\d+)?', raw):
        sec = float(raw)
        if 0.0 <= sec <= MAX_SECONDS:
            return round(sec, 3)
        raise ValueError('Timestamp out of range')
    parts = raw.replace(',', '.').split(':')
    if len(parts) == 3:
        h, m, s = int(parts[0]), int(parts[1]), float(parts[2])
        if h < 0 or not (0 <= m < 60) or not (0.0 <= s < 60.0):
            raise ValueError('Invalid HH:MM:SS timestamp: ' + raw)
        sec = h * 3600.0 + m * 60.0 + s
    elif len(parts) == 2:
        a, b = int(parts[0]), float(parts[1])
        if a < 0 or not (0.0 <= b < 60.0):
            raise ValueError('Invalid timestamp: ' + raw)
        sec = (a * 3600.0 + b * 60.0) if two_part_as_hm else (a * 60.0 + b)
    else:
        raise ValueError('Unrecognized timestamp format: ' + raw)
    if sec > MAX_SECONDS:
        raise ValueError('Timestamp exceeds 12 hours')
    return round(sec, 3)


def _clean_single_line(text, limit=300):
    return re.sub(r'[\r\n\t]+', ' ', str(text or '')).strip()[:limit]


def guess_segment_defaults(situation, reason, is_emphasized=False):
    """Heuristically suggest multi-categories, 5-level intensity, and action for pasted notes."""
    combined = (str(situation or '') + ' ' + str(reason or '')).lower()
    categories = []
    rules = (
        ('nudity', r'\b(nude|nudity|naked|topless|portrait|sketchbook|undress)\w*'),
        ('sex', r'\b(sex|sexual|intercourse|intimate|make.?out|seduce|strip)\w*'),
        ('violence', r'\b(shoot|gun|gunfire|kill|murder|blood|gore|fight|stab|violen|weapon)\w*'),
        ('abuse', r'\b(abuse|controlling|intimidat|strikes|slap|domestic)\w*'),
        ('suicide', r'\b(suicide|jumping overboard|kill (?:him|her|them)self)\w*'),
        ('language', r'\b(profan|swear|curse|f-word|language|slur|vulgar|cuss)\w*'),
        ('drugs', r'\b(drink|alcohol|smok|drug|drunk|cigarette|marijuana|weed|cocaine)\w*'),
        ('fear', r'\b(fear|peril|fright|scary|terrif|terror|intense|distress|drown|horror|death|dead|deceased|sinking|danger|trapped)\w*'),
    )
    for cat, pat in rules:
        if re.search(pat, combined):
            categories.append(cat)
    if not categories:
        categories = ['other']

    if re.search(r'\b(lower concern|mild|brief|minor|light)\b', combined):
        intensity = 'low'
    elif is_emphasized or re.search(r"\b(skip this|explicit|visible nudity|intercourse|shooting|severe)\b", combined):
        intensity = 'severe'
    elif re.search(r'\b(very intense|distressing|deceased|graphic|suicide|terror)\b', combined):
        intensity = 'very_high'
    elif re.search(r'\b(gunfire|peril|frightening|abuse|trapped|drowning|violence)\b', combined):
        intensity = 'high'
    else:
        intensity = 'moderate'

    action = 'mute' if (categories == ['language'] and not re.search(r'\b(skip|visual|scene)\b', combined)) else 'skip'
    return categories, intensity, action


def parse_pasted_table(text, two_part_mode='auto'):
    """Parse a Markdown table, TSV, or pipe/tab-delimited lines into segment dicts.

    Supports 3-column tables (`Time frame | Situation | Reason`) AND 5-column
    tables (`Time frame | Situation | Reason | Category | Intensity`) plus optional
    6th `Action` column.
    """
    raw_rows = []
    for raw_line in str(text or '').splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if re.fullmatch(r'[\s|:\-]+', line):
            continue
        if '|' in line:
            cells = [c.strip() for c in line.strip('|').split('|')]
        elif '\t' in line:
            cells = [c.strip() for c in line.split('\t')]
        else:
            m = re.match(r'^(\*{0,2}[\d:.,]+\s*(?:-->|[–—-])\s*[\d:.,]+\*{0,2})\s+(.*)$', line)
            if not m:
                continue
            cells = [m.group(1), m.group(2), '']
        if not cells:
            continue
        first = cells[0].strip()
        if re.search(r'(?i)\b(time|start|frame|range)\b', first) and not re.search(r'\d', first):
            continue
        emphasized = first.startswith('**') or any(c.startswith('**') for c in cells)
        clean_time = first.replace('**', '').replace('__', '').strip()
        parts = re.split(r'\s*(?:-->|[–—-])\s*', clean_time, maxsplit=1)
        if len(parts) != 2:
            if len(cells) >= 2 and re.search(r'\d', cells[0]) and re.search(r'\d', cells[1]):
                start_raw = cells[0].replace('**', '').strip()
                end_raw = cells[1].replace('**', '').strip()
                rest = [c.replace('**', '').strip() for c in cells[2:]]
            else:
                continue
        else:
            start_raw, end_raw = parts[0].strip(), parts[1].strip()
            rest = [c.replace('**', '').strip() for c in cells[1:]]
        situation = rest[0] if len(rest) > 0 else ''
        reason = rest[1] if len(rest) > 1 else ''
        raw_cat = rest[2] if len(rest) > 2 else ''
        raw_int = rest[3] if len(rest) > 3 else ''
        raw_act = rest[4] if len(rest) > 4 else ''
        raw_rows.append((start_raw, end_raw, situation, reason, raw_cat, raw_int, raw_act, emphasized))

    if not raw_rows:
        raise ValueError('No time ranges found. Paste rows like "00:09:45-00:11:30 | Situation | Reason".')

    if two_part_mode == 'hm':
        use_hm = True
    elif two_part_mode == 'ms':
        use_hm = False
    else:
        has_three_part = any(r[0].count(':') == 2 or r[1].count(':') == 2 for r in raw_rows)
        two_part_rows = [(r[0], r[1]) for r in raw_rows if r[0].count(':') == 1 and r[1].count(':') == 1]
        use_hm = False
        if two_part_rows:
            first_vals = [int(a.split(':')[0]) for a, _ in two_part_rows if a.split(':')[0].isdigit()]
            second_vals = [int(a.split(':')[1].split('.')[0]) for a, _ in two_part_rows if a.split(':')[1].split('.')[0].isdigit()]
            if has_three_part and any(v == 0 for v in first_vals):
                first_3p = next(parse_clock(r[0], False) for r in raw_rows if r[0].count(':') == 2)
                first_2p_ms = parse_clock(two_part_rows[0][0], False)
                if first_2p_ms < first_3p:
                    use_hm = True
            if not use_hm and len(first_vals) >= 3 and max(first_vals) <= 4 and min(first_vals) == 0 and any(v >= 1 for v in first_vals):
                if any(s >= 10 for s in second_vals):
                    use_hm = True

    segments = []
    for start_raw, end_raw, situation, reason, raw_cat, raw_int, raw_act, emphasized in raw_rows:
        try:
            start = parse_clock(start_raw, two_part_as_hm=use_hm)
            end = parse_clock(end_raw, two_part_as_hm=use_hm)
        except ValueError:
            continue
        if end <= start:
            continue
        g_cats, g_int, g_act = guess_segment_defaults(situation, reason, is_emphasized=emphasized)
        categories = normalize_categories(raw_cat) if raw_cat else g_cats
        intensity = normalize_intensity(raw_int) if raw_int else g_int
        action = raw_act.lower() if raw_act.lower() in VALID_ACTIONS else g_act
        segments.append({
            'start': start,
            'end': end,
            'situation': _clean_single_line(situation, 200),
            'reason': _clean_single_line(reason, 300),
            'action': action,
            'categories': categories,
            'intensity': intensity,
            'enabled': True,
        })
    if not segments:
        raise ValueError('Could not parse any valid start -> end ranges from the pasted text.')
    return {'segments': segments, 'interpreted_two_part_as_hm': use_hm}


def export_mcf(sheet):
    """Export a filter sheet as standard WEBVTT MovieContentFilter 1.1.0 (.mcf)."""
    active = [s for s in sheet.get('segments', []) if s.get('enabled', True)]
    if not active:
        raise ValueError('At least one enabled segment is required to export MCF')
    meta_lines = ['NOTE']
    media_type = sheet.get('media_type') or 'movie'
    if sheet.get('imdb'):
        key_name = 'SHOWIMDB' if media_type == 'episode' else 'IMDB'
        meta_lines.append(key_name + ' ' + _clean_single_line(sheet['imdb'], 32))
    meta_lines.append('TYPE ' + media_type)
    if sheet.get('title'):
        title_str = _clean_single_line(sheet['title'], 160)
        if sheet.get('year'):
            title_str = '%s (%s)' % (title_str, sheet['year'])
        meta_lines.append('TITLE ' + title_str)
    if media_type == 'episode':
        if sheet.get('season') is not None:
            meta_lines.append('SEASON %d' % int(sheet['season']))
        if sheet.get('episode') is not None:
            meta_lines.append('EPISODE %d' % int(sheet['episode']))
    version_label = _clean_single_line(sheet.get('version_label', ''), 80)
    edition_label = _clean_single_line(sheet.get('edition', ''), 160)
    if version_label:
        meta_lines.append('VERSION ' + version_label)
    combined_release = ' · '.join(p for p in (version_label, edition_label) if p)
    if combined_release:
        meta_lines.append('RELEASE ' + combined_release)
    if sheet.get('author'):
        meta_lines.append('AUTHOR ' + _clean_single_line(sheet['author'], 120))
    if sheet.get('notes'):
        meta_lines.append('NOTES ' + _clean_single_line(sheet['notes'], 400))
    if sheet.get('reference_time') is not None:
        meta_lines.append('REFERENCE_TIME ' + format_clock(sheet['reference_time'], decimals=3))
        if sheet.get('reference_desc'):
            meta_lines.append('REFERENCE_DESC ' + _clean_single_line(sheet['reference_desc'], 240))

    blocks = ['WEBVTT MovieContentFilter 1.1.0', '\n'.join(meta_lines)]
    for idx, seg in enumerate(sorted(active, key=lambda x: (float(x['start']), float(x['end']))), 1):
        cats = normalize_categories(seg.get('categories') or seg.get('category') or 'other')
        intensity = normalize_intensity(seg.get('intensity') or seg.get('severity') or 'moderate')
        mcf_sev = MCF_SEVERITY_MAP.get(intensity, 'medium')
        channel = 'audio' if seg.get('action') == 'mute' else 'both'
        cat_display = ', '.join(c.capitalize() for c in cats)
        tag = '[%s / %s]' % (cat_display, INTENSITY_LABELS.get(intensity, 'Moderate'))
        desc_parts = [tag] + [p for p in (_clean_single_line(seg.get('situation', ''), 200),
                                          _clean_single_line(seg.get('reason', ''), 260)) if p]
        comment = ' # ' + ' — '.join(desc_parts)
        # MCF 1.1.0 natively supports multiple category lines per cue!
        emitted = []
        rule_lines = []
        for cat in cats:
            mcf_cat = MCF_CATEGORY_MAP.get(cat, 'other')
            if mcf_cat not in emitted:
                emitted.append(mcf_cat)
                rule_lines.append('%s=%s=%s%s' % (mcf_cat, mcf_sev, channel, comment))
        blocks.append('cue-%d\n%s --> %s\n%s' % (
            idx, format_clock(seg['start']), format_clock(seg['end']), '\n'.join(rule_lines)))
    return '\n\n'.join(blocks) + '\n'


def export_edl(sheet):
    """Export enabled segments as Kodi/MPlayer EDL (0=skip, 1=mute)."""
    active = [s for s in sheet.get('segments', []) if s.get('enabled', True)]
    if not active:
        raise ValueError('At least one enabled segment is required to export EDL')
    ver = (' · ' + _clean_single_line(sheet.get('version_label', ''), 60)) if sheet.get('version_label') else ''
    lines = ['## Umbrella Family Filter Studio EDL — %s%s (%s)' % (
        _clean_single_line(sheet.get('title', 'Untitled'), 120), ver,
        _clean_single_line(sheet.get('imdb', ''), 32))]
    for seg in sorted(active, key=lambda x: (float(x['start']), float(x['end']))):
        code = '1' if seg.get('action') == 'mute' else '0'
        cats = ', '.join(normalize_categories(seg.get('categories') or seg.get('category') or 'other'))
        intensity = INTENSITY_LABELS.get(normalize_intensity(seg.get('intensity') or seg.get('severity')), 'Moderate')
        note = _clean_single_line(seg.get('situation') or seg.get('reason') or '', 160)
        lines.append('## [%s / %s] %s' % (cats, intensity, note))
        lines.append('%.3f %.3f %s' % (float(seg['start']), float(seg['end']), code))
    return '\n'.join(lines) + '\n'


def export_skp(sheet):
    """Export enabled segments in VideoSkip (.skp) text format."""
    active = [s for s in sheet.get('segments', []) if s.get('enabled', True)]
    if not active:
        raise ValueError('At least one enabled segment is required to export VideoSkip')
    ref_t = sheet.get('reference_time')
    ref_d = _clean_single_line(sheet.get('reference_desc') or sheet.get('edition') or 'Verify timing against your release', 200)
    blocks = ['%s\n%s' % (format_clock(ref_t if ref_t is not None else 0.0, decimals=0), ref_d)]
    int_grade = {'low': 1, 'moderate': 2, 'high': 3, 'very_high': 3, 'severe': 3}
    cat_word = {'nudity': 'nudity', 'sex': 'sex', 'violence': 'violence', 'abuse': 'violence',
                'language': 'profanity', 'drugs': 'drugs', 'fear': 'frightening', 'suicide': 'frightening', 'other': 'other'}
    for idx, seg in enumerate(sorted(active, key=lambda x: (float(x['start']), float(x['end']))), 1):
        cats_raw = normalize_categories(seg.get('categories') or seg.get('category') or 'other')
        int_raw = normalize_intensity(seg.get('intensity') or seg.get('severity'))
        cat = cat_word.get(cats_raw[0], 'other')
        grade = int_grade.get(int_raw, 2)
        mode = 'mute' if seg.get('action') == 'mute' else 'skip'
        note = ' — '.join(p for p in (_clean_single_line(seg.get('situation', ''), 120),
                                      _clean_single_line(seg.get('reason', ''), 180)) if p)
        label = '%s %d %s (%s / %s%s)' % (
            cat, grade, mode, ', '.join(cats_raw), INTENSITY_LABELS.get(int_raw, 'Moderate'),
            (': ' + note) if note else '')
        blocks.append('%d\n%s --> %s\n%s' % (
            idx, format_clock(seg['start'], decimals=3), format_clock(seg['end'], decimals=3), label))
    return '\n\n'.join(blocks) + '\n'
