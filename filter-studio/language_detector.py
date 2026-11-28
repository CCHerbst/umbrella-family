"""Hybrid Language Detection & Classification engine (SRT/VTT parser + configurable
dictionary scanner + contextual disambiguation for all 6 language categories).

Covers:
  - profanity
  - vulgar_language
  - religious_disrespect (distinguishes irreverent use from sincere religious discussion)
  - sexual_language
  - slurs (never reproduced verbatim)
  - verbal_abuse

Pure Python stdlib only.
"""
import re

from guide_schema import (
    INTENSITY_RANK,
    format_dialogue_excerpt_line,
    format_hms,
    format_time_frame,
    sanitize_clinical_text,
)

# Configurable lexicons (word-boundary regexes, grouped by subtype and baseline intensity)
DEFAULT_LANGUAGE_LEXICON = (
    # --- Slurs (Very High — NEVER echoed verbatim) ---
    ('slurs', 'very_high', r'\b(nigg(?:er|a)s?|fagg?ots?|kikes?|spics?|chinks?|wetbacks?|trann(?:y|ies)|retards?|retarded)\b'),
    # --- Profanity ---
    ('profanity', 'high', r'\b(motherfuck(?:er|ers|ing)?|fuck(?:s|ed|er|ers|ing|in)?|cunts?|cocksuck(?:er|ers|ing)?)\b'),
    ('profanity', 'moderate', r'\b(shits?|shitt(?:y|ing|ed)|bullshit|horseshit|dipshit|shithead\w*|apeshit|batshit|bitch(?:es|ing|ed|y)?|assholes?|bastards?|piss(?:ed|ing)?\s+off|son of a bitch)\b'),
    ('profanity', 'low', r'\b(damn(?:ed|ing|it)?|dammit|hell|hells|hellhole|crap|crappy|arse|ass|asses|piss(?:ed|ing)?|pricks?)\b'),
    # --- Vulgar Language ---
    ('vulgar_language', 'high', r'\b(blowjobs?|handjobs?|jack(?:ing)?\s+off|jerk(?:ing)?\s+off|dildos?|whores?|sluts?)\b'),
    ('vulgar_language', 'moderate', r'\b(cocks?|dicks?|tits?|titties|boobs?|pussy|scrotum|douche(?:bag)?s?|ball\s*sack|testicles?|turds?)\b'),
    ('vulgar_language', 'low', r'\b(farts?|farted|farting|puke|puking|barf|butt(?:head|hole)?|booger|snot|pee(?:ing)?|poop(?:ing)?)\b'),
    # --- Religious Disrespect (broad Pass-1 recall; Pass-2 context separates sincere vs irreverent!) ---
    ('religious_disrespect', 'high', r'\b(god\s*damn(?:ed|it)?|goddammit|jesus\s+fucking\s+christ|christ\s+almighty)\b'),
    ('religious_disrespect', 'moderate', r'\b(jesus\s+christ|oh\s+my\s+god|for\s+god(?:\'?s)?\s+sake|for\s+christ(?:\'?s)?\s+sake|by\s+god|jesus|christ|my\s+god|good\s+lord|oh\s+god|oh\s+lord|holy\s+hell|holy\s+shit|holy\s+crap)\b'),
    ('religious_disrespect', 'low', r'\b(omg|lord\s+knows|god\s+knows|thank\s+god|for\s+heaven(?:\'?s)?\s+sake|hell\s+no|hell\s+yeah)\b'),
    # --- Sexual Language ---
    ('sexual_language', 'high', r'\b(have\s+sex|having\s+sex|had\s+sex|orgasm\w*|orgy|orgies|strip\s+for\s+me|get\s+laid|getting\s+laid|bang(?:ed|ing)\s+(?:her|him|them)|screw(?:ed|ing)\s+(?:her|him|them))\b'),
    ('sexual_language', 'moderate', r'\b(horny|turned\s+on|make\s+love|making\s+love|sleep\s+with\s+(?:me|him|her|you|them)|hook(?:ed|ing)?\s+up\s+with|in\s+bed\s+with|one\s+night\s+stand|strip\s+club|prostitut\w*)\b'),
    ('sexual_language', 'low', r'\b(make\s+out|making\s+out|sexy|seduce\w*|virgin(?:ity)?|boob\s+job|affairs?)\b'),
    # --- Verbal Abuse ---
    ('verbal_abuse', 'very_high', r'\b(kill\s+yourself|you\s+should\s+(?:die|be\s+dead)|i(?:\'?ll|\s+will)\s+(?:kill|murder|destroy)\s+you|you(?:\'?re|\s+are)\s+(?:nothing|worthless|garbage|trash))\b'),
    ('verbal_abuse', 'high', r'\b(shut\s+the\s+(?:hell|fuck)\s+up|you\s+(?:pathetic|worthless|stupid|useless)\s+\w+|drop\s+dead|go\s+to\s+hell|i\s+hate\s+you)\b'),
    ('verbal_abuse', 'moderate', r'\b(shut\s+up|you(?:\'?re|\s+are)\s+(?:an?\s+)?(?:idiot|moron|loser|freak|coward|pathetic|stupid)|stupid\s+\w+|dumbass\w*)\b'),
)

# Censored / softened caption indicators (Addendum: captions may omit or soften profanity)
_CENSORED_CAPTION_RE = re.compile(
    r'(\[bleep\]|\[censored\]|\[expletive\]|\[profanity\]|'
    r'\b[a-z]\*{2,}[a-z]?\b|\b[a-z]-{2,}[a-z]?\b|\*{3,})',
    re.IGNORECASE,
)

# --- Heuristic Contextual Disambiguation Rules (used offline / before or alongside Jev/LLM) ---
_SINCERE_RELIGIOUS_RE = re.compile(
    r'\b(pray(?:s|ed|ing|er|ers)?|bless(?:ed|ing|es)?|god\s+bless|lord\s+have\s+mercy|'
    r'our\s+father|who\s+art\s+in\s+heaven|amen|church|chapel|priest|pastor|minister|rev\.|reverend|'
    r'bible|scripture|gospel|sermon|worship|almighty\s+father|in\s+(?:god|jesus|christ)(?:\'?s)?\s+name|'
    r'faith\s+in\s+god|son\s+of\s+god|grace\s+of\s+god|kingdom\s+of\s+heaven|thank\s+the\s+lord|'
    r'may\s+god|god\s+be\s+with|god\s+forgive|god\s+help\s+us|lord\s+is\s+my\s+shepherd|psalm|'
    r'christ\s+died|jesus\s+taught|jesus\s+said|born\s+in\s+bethlehem|crucifixion|resurrection)\b',
    re.IGNORECASE,
)

_HOMONYM_BENIGN_PATTERNS = {
    'dick': re.compile(r'\b(mr\.|mrs\.|ms\.|dr\.|officer|detective|inspector|uncle|cousin|chief|agent|captain|private)\s+dick\b|\bdick\s+[A-Z][a-z]+\b|\bmoby\s+dick\b|\bdick\s+tracy\b|\bdick\s+van\b', re.IGNORECASE),
    'cock': re.compile(r'\bcock(?:ed|ing)?\s+(?:the\s+)?(?:gun|rifle|pistol|hammer|head|ear|eyebrow)\b|\bweather\s*cock\b|\bshuttle\s*cock\b|\bpea\s*cock\b|\bcock\s+crow\w*\b', re.IGNORECASE),
    'ass': re.compile(r'\b(?:wild\s+|stubborn\s+|pack\s+)?ass\s+(?:and\s+(?:ox|mule|donkey)|cart|brayed)\b', re.IGNORECASE),
    'prick': re.compile(r'\bprick(?:ed|ing)?\s+(?:my|your|his|her|their|a)\s+(?:finger|thumb|skin|needle|thorn)\b', re.IGNORECASE),
    'hell': re.compile(r'\b(?:gates\s+of|burn\s+in|heaven\s+and|went\s+to|fire\s+and\s+brimstone\s+of)\s+hell\b', re.IGNORECASE),
    'damn': re.compile(r'\b(?:hoover|beaver|hydroelectric|river)\s+dam\b', re.IGNORECASE),
    'bastard': re.compile(r'\b(?:illegitimate|royal|king(?:\'?s)?)\s+bastard\b', re.IGNORECASE),
}

_NON_GRAPHIC_REASONS = {
    ('profanity', 'low'): 'Mild expletive in dialogue.',
    ('profanity', 'moderate'): 'Moderate profanity in dialogue.',
    ('profanity', 'high'): 'Strong expletive in dialogue.',
    ('profanity', 'very_high'): 'Severe explicit profanity in dialogue.',
    ('vulgar_language', 'low'): 'Mild crude expression in dialogue.',
    ('vulgar_language', 'moderate'): 'Crude or vulgar expression in dialogue.',
    ('vulgar_language', 'high'): 'Obscene or graphic vulgar language.',
    ('vulgar_language', 'very_high'): 'Extreme obscene expression.',
    ('religious_disrespect', 'low'): 'Casual irreverent religious expression.',
    ('religious_disrespect', 'moderate'): 'Sacred name used irreverently.',
    ('religious_disrespect', 'high'): 'Strong profane misuse of sacred name.',
    ('religious_disrespect', 'very_high'): 'Severe irreverent or blasphemous expression.',
    ('sexual_language', 'low'): 'Mild suggestive comment.',
    ('sexual_language', 'moderate'): 'Suggestive sexual dialogue.',
    ('sexual_language', 'high'): 'Explicit sexual language.',
    ('sexual_language', 'very_high'): 'Graphic or degrading sexual language.',
    ('slurs', 'low'): 'Derogatory identity-based term.',
    ('slurs', 'moderate'): 'Derogatory identity-based slur.',
    ('slurs', 'high'): 'Hateful identity-based slur.',
    ('slurs', 'very_high'): 'Degrading identity-based slur.',
    ('verbal_abuse', 'low'): 'Harsh or insulting speech.',
    ('verbal_abuse', 'moderate'): 'Degrading or hostile verbal attack.',
    ('verbal_abuse', 'high'): 'Serious threatening or abusive speech.',
    ('verbal_abuse', 'very_high'): 'Extreme threatening or degrading verbal abuse.',
}

_SITUATION_TEMPLATES = {
    'profanity': 'Dialogue includes profanity',
    'vulgar_language': 'Dialogue includes vulgar expression',
    'religious_disrespect': 'Irreverent religious exclamation in dialogue',
    'sexual_language': 'Sexually suggestive or explicit dialogue',
    'slurs': 'Derogatory slur used in dialogue',
    'verbal_abuse': 'Hostile or abusive speech directed at a character',
}


def _parse_srt_timestamp(raw):
    m = re.match(r'^\s*(\d{1,2}):(\d{2}):(\d{2})[.,](\d{1,3})\s*$', raw or '')
    if m:
        h, mi, s, ms = int(m.group(1)), int(m.group(2)), int(m.group(3)), int(m.group(4).ljust(3, '0'))
        return h * 3600.0 + mi * 60.0 + s + ms / 1000.0
    m2 = re.match(r'^\s*(\d{1,2}):(\d{2})[.,](\d{1,3})\s*$', raw or '')
    if m2:
        mi, s, ms = int(m2.group(1)), int(m2.group(2)), int(m2.group(3).ljust(3, '0'))
        return mi * 60.0 + s + ms / 1000.0
    return None


def parse_subtitle_cues(text):
    """Parse SRT or WebVTT subtitles into structured cues + censored-caption metadata."""
    raw = str(text or '').lstrip('\ufeff').replace('\r\n', '\n').replace('\r', '\n')
    blocks = re.split(r'\n\s*\n+', raw.strip())
    cues = []
    censored_count = 0
    for block in blocks:
        lines = [ln.strip() for ln in block.splitlines() if ln.strip()]
        if not lines:
            continue
        if lines[0].upper().startswith('WEBVTT') or lines[0].upper().startswith('NOTE'):
            continue
        ts_idx = next((i for i, ln in enumerate(lines) if '-->' in ln), None)
        if ts_idx is None:
            continue
        parts = lines[ts_idx].split('-->')
        if len(parts) != 2:
            continue
        start = _parse_srt_timestamp(parts[0].strip().split()[0])
        end = _parse_srt_timestamp(parts[1].strip().split()[0])
        if start is None or end is None or end <= start:
            continue
        body_lines = lines[ts_idx + 1:]
        if not body_lines:
            continue
        raw_text = ' '.join(body_lines)
        clean_text = re.sub(r'<[^>]+>', '', raw_text)
        clean_text = re.sub(r'\{[^}]+\}', '', clean_text)
        clean_text = re.sub(r'\s+', ' ', clean_text).strip()
        if not clean_text:
            continue
        has_censored = bool(_CENSORED_CAPTION_RE.search(clean_text))
        if has_censored:
            censored_count += 1
        cues.append({
            'index': len(cues) + 1,
            'startSeconds': round(start, 3),
            'endSeconds': round(end, 3),
            'text': clean_text,
            'censoredIndicator': has_censored,
        })
    cues.sort(key=lambda c: (c['startSeconds'], c['endSeconds']))
    duration = int(round(cues[-1]['endSeconds'])) if cues else 0
    return {
        'cues': cues,
        'cueCount': len(cues),
        'durationSeconds': duration,
        'censoredCueCount': censored_count,
    }


def _heuristic_classify_candidate(cand):
    """Deterministic contextual disambiguator (homonyms, names, sincere religious speech)."""
    text = cand['cueText']
    context = cand['contextWindow']
    term = cand['matchedTerm'].lower().strip()
    subtype = cand['proposedSubtype']
    intensity = cand['proposedIntensity']

    # Check censored captions explicitly
    if cand.get('censoredCue'):
        return {
            'concerning': True,
            'subtype': 'profanity',
            'intensity': 'moderate',
            'confidence': 'medium',
            'method': 'dictionary+censored_caption',
            'reason': 'Censored or softened caption marker detected; spoken audio may contain stronger profanity.',
        }

    # Check benign homonyms / proper names
    hom_pat = _HOMONYM_BENIGN_PATTERNS.get(term)
    if hom_pat and (hom_pat.search(text) or hom_pat.search(context)):
        return {'concerning': False, 'subtype': None, 'intensity': None, 'confidence': 'high', 'method': 'heuristic_homonym_filter'}

    # Capitalized standalone "Dick" as a proper name ("Hi Dick", "Dick, wait!", "Look at Dick")
    if term == 'dick':
        if re.search(r'(?:^|[.!?]\s+|,\s+|\b(?:hi|hey|hello|thanks|sorry|ask|tell|with|for|is|was|named|called)\s+)Dick\b', text):
            return {'concerning': False, 'subtype': None, 'intensity': None, 'confidence': 'high', 'method': 'heuristic_name_filter'}

    # Separate sincere religious discussion/prayer from Religious Disrespect!
    if subtype == 'religious_disrespect':
        explicit_irreverent = re.search(
            r'\b(god\s*damn|goddammit|jesus\s+fucking|holy\s+shit|holy\s+hell|'
            r'jesus\s+christ\s*[,!]|oh\s+my\s+god\s*[,!]|for\s+(?:god|christ)(?:\'?s)?\s+sake)\b',
            text, re.IGNORECASE,
        )
        if not explicit_irreverent and (_SINCERE_RELIGIOUS_RE.search(text) or _SINCERE_RELIGIOUS_RE.search(context)):
            return {'concerning': False, 'subtype': None, 'intensity': None, 'confidence': 'high', 'method': 'heuristic_sincere_religious_filter'}
        # Bare "Jesus" or "Christ" without exclamation/profane cue in calm narrative context
        if term in ('jesus', 'christ') and not re.search(r'[!]|^(?:jesus|christ)[,.!\s]|oh\s+(?:jesus|christ)|jesus\s+christ', text, re.IGNORECASE):
            if re.search(r'\b(teachings?|disciples?|nazareth|cross|apostle|lord|savior|messiah|christian|sunday)\b', context, re.IGNORECASE):
                return {'concerning': False, 'subtype': None, 'intensity': None, 'confidence': 'high', 'method': 'heuristic_sincere_religious_filter'}

    reason = _NON_GRAPHIC_REASONS.get((subtype, intensity), 'Potentially inappropriate language in dialogue.')
    return {
        'concerning': True,
        'subtype': subtype,
        'intensity': intensity,
        'confidence': 'high' if subtype in ('profanity', 'slurs') else 'medium',
        'method': 'dictionary+heuristic_context',
        'reason': reason,
    }


def _tighten_word_window(cue_start, cue_end, text, spans):
    """Estimate exact millisecond mute bounds around matched term(s) inside a subtitle cue.

    Preserves exact millisecond cue bounds on short cues (<= 2.2s). On longer multi-clause cues
    (e.g. a 4.5s sentence with one curse word near the end), estimates the spoken word position
    proportionally with a generous safety margin so muting targets the offending word rather
    than blanking 4-5 seconds of clean surrounding dialogue.
    """
    cs = round(max(0.0, float(cue_start)), 3)
    ce = round(max(cs + 0.4, float(cue_end)), 3)
    dur = ce - cs
    clean_txt = str(text or '')
    n = len(clean_txt)
    if dur <= 2.2 or not spans or n < 8:
        return cs, ce
    first_pos = min(s for s, _ in spans)
    last_pos = max(e for _, e in spans)
    frac_s = max(0.0, min(1.0, first_pos / float(n)))
    frac_e = max(frac_s, min(1.0, last_pos / float(n)))
    est_s = cs + dur * frac_s - 0.50
    est_e = cs + dur * frac_e + 0.55
    # Guarantee a minimum 1.25s mute window around the estimated spoken word
    if est_e - est_s < 1.25:
        mid = 0.5 * (est_s + est_e)
        est_s = mid - 0.625
        est_e = mid + 0.625
    ws = round(max(cs, est_s), 3)
    we = round(min(ce, est_e), 3)
    if we - ws < 0.5:
        return cs, ce
    return ws, we


def scan_cues_for_language(cues, custom_lexicon=None):
    """Pass 1: Deterministic dictionary & pattern scan across time-aligned cues with ±2 cue context."""
    lexicon = custom_lexicon if custom_lexicon is not None else DEFAULT_LANGUAGE_LEXICON
    compiled = [(sub, lvl, re.compile(pat, re.IGNORECASE)) for sub, lvl, pat in lexicon]
    candidates = []

    for idx, cue in enumerate(cues or []):
        text = cue['text']
        ctx_start = max(0, idx - 2)
        ctx_end = min(len(cues), idx + 3)
        # Only pull nearby dialogue cues within ±15s so an unrelated scene doesn't bleed context
        nearby_cues = [
            cues[i] for i in range(ctx_start, ctx_end)
            if abs(cues[i]['startSeconds'] - cue['startSeconds']) <= 15.0
            and not _SUBTITLE_AD_RE.search(cues[i]['text'])
        ]
        ctx_window = ' | '.join([c['text'] for c in nearby_cues] or [text])

        # Capture tight human-readable surrounding lines (1 cue before, match, 1 cue after within ±20s)
        excerpt_raw = []
        for off in (-1, 0, 1):
            j = idx + off
            if 0 <= j < len(cues):
                c_adj = cues[j]
                if off == 0 or (abs(c_adj['startSeconds'] - cue['startSeconds']) <= 20.0
                                and not _SUBTITLE_AD_RE.search(c_adj['text'])):
                    excerpt_raw.append({
                        'cueIndex': c_adj['index'],
                        'time': format_hms(int(c_adj['startSeconds'])),
                        'text': c_adj['text'],
                        'isMatch': (off == 0),
                    })

        matches_for_cue = []
        for subtype, lvl, pat in compiled:
            for m in pat.finditer(text):
                matches_for_cue.append((subtype, lvl, m.group(0), m.start(), m.end()))

        if not matches_for_cue and cue.get('censoredIndicator'):
            cs = round(max(0.0, float(cue['startSeconds'])), 3)
            ce = round(max(cs + 0.5, float(cue['endSeconds'])), 3)
            candidates.append({
                'cueIndex': cue['index'],
                'startSeconds': int(cs),
                'endSeconds': max(int(cs) + 1, int(round(ce))),
                'exactStartSeconds': cs,
                'exactEndSeconds': ce,
                'cueText': text,
                'contextWindow': ctx_window,
                'excerptRaw': excerpt_raw,
                'matchedTerm': '[censored]',
                'proposedSubtype': 'profanity',
                'proposedIntensity': 'moderate',
                'censoredCue': True,
            })
            continue

        # Deduplicate per subtype on the same cue, keeping highest intensity + all matched character spans
        best_by_sub = {}
        spans_by_sub = {}
        for subtype, lvl, term, m_s, m_e in matches_for_cue:
            spans_by_sub.setdefault(subtype, []).append((m_s, m_e))
            prev = best_by_sub.get(subtype)
            if prev is None or INTENSITY_RANK[lvl] > INTENSITY_RANK[prev[0]]:
                best_by_sub[subtype] = (lvl, term)

        for subtype, (lvl, term) in best_by_sub.items():
            ws, we = _tighten_word_window(cue['startSeconds'], cue['endSeconds'], text, spans_by_sub.get(subtype))
            candidates.append({
                'cueIndex': cue['index'],
                'startSeconds': int(ws),
                'endSeconds': max(int(ws) + 1, int(round(we))),
                'exactStartSeconds': ws,
                'exactEndSeconds': we,
                'cueText': text,
                'contextWindow': ctx_window,
                'excerptRaw': excerpt_raw,
                'matchedTerm': term,
                'proposedSubtype': subtype,
                'proposedIntensity': lvl,
                'censoredCue': False,
            })

    return candidates


def detect_language_events(
    subtitle_text,
    evidence_id,
    edition_match='probable',
    audio_language='en',
    classifier=None,
    group_gap_seconds=12,
    custom_lexicon=None,
):
    """Run the full hybrid language pipeline on time-aligned subtitle/transcript text.

    Args:
        subtitle_text: SRT or WebVTT transcript text.
        evidence_id: EvidenceSource ID backing these detections.
        edition_match: 'exact' (verified transcript) or 'probable' (public subtitle).
        audio_language: ISO language code (e.g. 'en', 'es').
        classifier: Optional callable(candidates) -> list of verdict dicts (e.g., Jev or OpenRouter LLM).
                    Falls back to deterministic heuristic contextual classifier if None or on failure.
        group_gap_seconds: Merge closely spaced occurrences within this gap into one display row
                           while retaining individual occurrences internally.
    Returns:
        dict with 'events', 'cueCount', 'durationSeconds', 'censoredCueCount', 'limitations', 'stats'.
    """
    parsed = parse_subtitle_cues(subtitle_text)
    cues = parsed['cues']
    if not cues:
        return {
            'events': [],
            'cueCount': 0,
            'durationSeconds': 0,
            'censoredCueCount': 0,
            'limitations': ['Supplied subtitle/transcript contained no parseable timed cues.'],
            'stats': {'candidates': 0, 'kept': 0, 'filteredBenign': 0},
        }

    candidates = scan_cues_for_language(cues, custom_lexicon=custom_lexicon)
    limitations = []
    if parsed['censoredCueCount'] > 0:
        limitations.append(
            'Detected %d censored/softened caption cue(s); spoken audio may contain stronger profanity than captions show.'
            % parsed['censoredCueCount']
        )

    verdicts = None
    if classifier is not None and candidates:
        try:
            verdicts = classifier(candidates)
        except Exception:
            verdicts = None

    occurrences = []
    filtered_benign = 0
    for idx, cand in enumerate(candidates):
        verdict = None
        if verdicts and idx < len(verdicts) and isinstance(verdicts[idx], dict):
            verdict = verdicts[idx]
        if verdict is None:
            verdict = _heuristic_classify_candidate(cand)

        if not verdict.get('concerning'):
            filtered_benign += 1
            continue

        subtype = verdict.get('subtype') or cand['proposedSubtype']
        intensity = verdict.get('intensity') or cand['proposedIntensity']
        method = verdict.get('method') or 'dictionary+context'
        reason = sanitize_clinical_text(
            verdict.get('reason') or _NON_GRAPHIC_REASONS.get((subtype, intensity), 'Inappropriate language in dialogue.'),
            240,
        )
        occurrences.append({
            'startSeconds': cand['startSeconds'],
            'endSeconds': cand['endSeconds'],
            'exactStartSeconds': cand.get('exactStartSeconds', float(cand['startSeconds'])),
            'exactEndSeconds': cand.get('exactEndSeconds', float(cand['endSeconds'])),
            'subtype': subtype,
            'intensity': intensity,
            'confidence': verdict.get('confidence') or 'medium',
            'detectionMethod': method,
            'reason': reason,
            'cueIndex': cand['cueIndex'],
            'matchedTerm': cand.get('matchedTerm'),
            'excerptRaw': cand.get('excerptRaw') or [],
        })

    # Sort chronologically and group closely spaced occurrences (while preserving individual occurrences!)
    occurrences.sort(key=lambda o: (o['startSeconds'], o['endSeconds'], o['cueIndex']))
    timing_status = 'verified' if edition_match == 'exact' else 'approximate'
    uncertainty = 0 if timing_status == 'verified' else 5

    grouped_events = []
    groups = []
    for occ in occurrences:
        if groups:
            prev = groups[-1]
            same_window = (occ['startSeconds'] - prev['endSeconds']) <= group_gap_seconds
            # Keep distinct severity/slurs/religious_disrespect separate if gap > 4s, or group closely spaced dialogue bursts
            compatible = same_window and (
                occ['subtype'] == prev['primarySubtype']
                or (occ['startSeconds'] - prev['endSeconds']) <= 5
            )
            if compatible:
                prev['endSeconds'] = max(prev['endSeconds'], occ['endSeconds'])
                prev['items'].append(occ)
                continue
        groups.append({
            'startSeconds': occ['startSeconds'],
            'endSeconds': occ['endSeconds'],
            'primarySubtype': occ['subtype'],
            'items': [occ],
        })

    for g_idx, grp in enumerate(groups, 1):
        items = grp['items']
        # Aggregate per-category highest intensities
        cat_best = {}
        for it in items:
            sub = it['subtype']
            lvl = it['intensity']
            if sub not in cat_best or INTENSITY_RANK[lvl] > INTENSITY_RANK[cat_best[sub]]:
                cat_best[sub] = lvl
        categories = [{'category': k, 'intensity': v} for k, v in cat_best.items()]
        primary = max(categories, key=lambda c: INTENSITY_RANK[c['intensity']])['category']
        top_int = cat_best[primary]
        count = len(items)

        # Repeated mild language -> elevate contextual note (and moderate if >=3 mild in one burst)
        if count >= 3 and top_int == 'low' and primary == 'profanity':
            top_int = 'moderate'
            for c in categories:
                if c['category'] == 'profanity':
                    c['intensity'] = 'moderate'

        if count == 1:
            situation = _SITUATION_TEMPLATES.get(primary, 'Inappropriate language in dialogue')
            reason = items[0]['reason']
        else:
            situation = '%s (%d occurrences)' % (
                _SITUATION_TEMPLATES.get(primary, 'Inappropriate language in dialogue'),
                count,
            )
            reason = 'Repeated concerning dialogue (%d instances); %s' % (
                count, items[0]['reason'][0].lower() + items[0]['reason'][1:] if items[0]['reason'] else 'see occurrences.',
            )

        confs = {it['confidence'] for it in items}
        confidence = 'high' if confs == {'high'} else ('low' if 'low' in confs else 'medium')
        methods = sorted({it['detectionMethod'] for it in items})

        # Build deduplicated, chronologically ordered dialogue excerpt lines for "Why this rating?"
        by_cue_idx = {}
        for it in items:
            mterm = it.get('matchedTerm')
            for raw_ln in it.get('excerptRaw') or []:
                cidx = raw_ln['cueIndex']
                prev_ln = by_cue_idx.get(cidx)
                is_m = bool(raw_ln.get('isMatch')) or (prev_ln['isMatch'] if prev_ln else False)
                masked_txt = format_dialogue_excerpt_line(
                    raw_ln['text'], matched_term=mterm if is_m else None, reveal_non_slurs=False,
                )
                revealed_txt = format_dialogue_excerpt_line(
                    raw_ln['text'], matched_term=None, reveal_non_slurs=True,
                )
                if prev_ln is None or is_m:
                    by_cue_idx[cidx] = {
                        'time': raw_ln['time'],
                        'textMasked': masked_txt,
                        'textRevealed': revealed_txt,
                        'isMatch': is_m,
                    }
        excerpt_lines = [by_cue_idx[k] for k in sorted(by_cue_idx)[:7]]

        grouped_events.append({
            'id': 'lang_%04d' % g_idx,
            'startSeconds': grp['startSeconds'],
            'endSeconds': max(grp['startSeconds'] + 1, grp['endSeconds']),
            'timeFrame': format_time_frame(grp['startSeconds'], max(grp['startSeconds'] + 1, grp['endSeconds']), timing_status),
            'timingStatus': timing_status,
            'timingUncertaintySeconds': uncertainty,
            'situation': sanitize_clinical_text(situation, 120),
            'categories': categories,
            'primaryCategory': primary,
            'intensity': top_int,
            'reason': sanitize_clinical_text(reason, 240),
            'evidenceIds': [evidence_id],
            'contentConfidence': confidence,
            'editionMatch': edition_match,
            'reviewStatus': 'unreviewed',
            'occurrenceCount': count,
            'languageSubtype': primary,
            'audioLanguage': audio_language,
            'detectionMethod': '+'.join(methods)[:60],
            'excerptLines': excerpt_lines,
            'occurrences': [
                {
                    'startSeconds': it['startSeconds'],
                    'endSeconds': it['endSeconds'],
                    'exactStartSeconds': it.get('exactStartSeconds', float(it['startSeconds'])),
                    'exactEndSeconds': it.get('exactEndSeconds', float(it['endSeconds'])),
                    'subtype': it['subtype'],
                    'intensity': it['intensity'],
                    'detectionMethod': it['detectionMethod'],
                }
                for it in items
            ],
        })

    return {
        'events': grouped_events,
        'cueCount': parsed['cueCount'],
        'durationSeconds': parsed['durationSeconds'],
        'censoredCueCount': parsed['censoredCueCount'],
        'limitations': limitations,
        'stats': {
            'candidates': len(candidates),
            'kept': len(occurrences),
            'filteredBenign': filtered_benign,
            'groupedRows': len(grouped_events),
        },
    }


_SUBTITLE_AD_RE = re.compile(
    r'(opensubtitles|subscene|yify|addic7ed|podnapisi|subtitles\s+by|synced\s+(?:and\s+corrected\s+)?by|'
    r'advertise\s+your\s+product|www\.|\.com\b|\.org\b|\.net\b)',
    re.IGNORECASE,
)


def build_dialogue_scene_map(cues, max_samples=None, max_chars=68000, bucket_seconds=30):
    """Build a dense, chronological time-coded dialogue digest from SRT cues so the LLM
    can anchor visual/thematic scenes to exact integer second windows on the real clock.

    Groups cues into ~30s blocks formatted as:
        [01:24:10 (5050s) - 01:24:38 (5078s)] Line 1 | Line 2 | ...
    Including integer seconds avoids HH:MM:SS arithmetic errors during extraction.
    """
    clean_cues = [c for c in (cues or []) if not _SUBTITLE_AD_RE.search(c.get('text', ''))]
    if not clean_cues:
        return ''

    buckets = []
    cur = None
    for c in clean_cues:
        s = int(round(float(c['startSeconds'])))
        e = max(s + 1, int(round(float(c['endSeconds']))))
        txt = sanitize_clinical_text(c.get('text', ''), 120)
        if not txt:
            continue
        if cur is None or (s - cur['start']) >= bucket_seconds:
            cur = {'start': s, 'end': e, 'texts': [txt]}
            buckets.append(cur)
        else:
            cur['end'] = max(cur['end'], e)
            cur['texts'].append(txt)

    if not buckets:
        return ''

    def _fmt_hms(sec):
        h, rem = divmod(max(0, int(sec)), 3600)
        m, s = divmod(rem, 60)
        return '%02d:%02d:%02d' % (h, m, s)

    # Budget per bucket so every single time window across a 3+ hour film stays represented
    per_bucket_chars = max(90, int((max_chars - len(buckets) * 40) / max(1, len(buckets))))
    lines = []
    for b in buckets:
        joined = ' / '.join(b['texts'])
        if len(joined) > per_bucket_chars:
            joined = joined[:per_bucket_chars - 1].rstrip() + '…'
        lines.append('[%s (%ds) - %s (%ds)] %s' % (
            _fmt_hms(b['start']), b['start'], _fmt_hms(b['end']), b['end'], joined
        ))

    if max_samples is not None and max_samples > 0 and len(lines) > max_samples:
        step = max(1, len(lines) // max_samples)
        sampled = lines[::step][:max_samples]
        if sampled[-1] != lines[-1]:
            sampled[-1] = lines[-1]
        lines = sampled

    return '\n'.join(lines)


def pick_dialogue_reference_anchor(cues):
    """Pick an early, distinctive dialogue line (between 60s and 600s) as a Kodi calibration landmark."""
    for c in cues or []:
        if 60 <= c['startSeconds'] <= 600 and 18 <= len(c['text']) <= 95:
            if not re.search(r'^\s*[\[(♪]', c['text']) and not _SUBTITLE_AD_RE.search(c['text']):
                quote = sanitize_clinical_text(c['text'], 110)
                return {
                    'seconds': int(c['startSeconds']),
                    'description': 'Dialogue landmark: "%s"' % quote,
                }
    return None


def build_anchor_srt(cues, max_cues=360):
    """Build a compact, evenly distributed SRT of distinctive dialogue cues for automatic Kodi alignment."""
    candidates = []
    text_counts = {}
    for c in cues or []:
        raw_txt = str(c.get('text') or '').strip()
        if not raw_txt or _SUBTITLE_AD_RE.search(raw_txt):
            continue
        clean_txt = re.sub(r'<[^>]*>|\{[^}]*\}|\[[^\]]*\]|\([^)]*\)', ' ', raw_txt)
        clean_txt = re.sub(r'\s+', ' ', clean_txt).strip()
        words = re.findall(r'[a-z0-9]+', clean_txt.lower())
        if len(words) < 3 and len(clean_txt) < 16:
            continue
        try:
            start = float(c['startSeconds'])
            end = float(c['endSeconds'])
        except (KeyError, TypeError, ValueError):
            continue
        if start < 0 or end <= start:
            continue
        norm = ' '.join(words)
        text_counts[norm] = text_counts.get(norm, 0) + 1
        candidates.append((start, end, clean_txt[:180], norm))

    unique = [(s, e, txt) for s, e, txt, norm in candidates if text_counts.get(norm, 0) == 1]
    if len(unique) < 8:
        unique = [(s, e, txt) for s, e, txt, _ in candidates]
    if not unique:
        return ''

    if len(unique) > max_cues:
        # Evenly spread across the full timeline, always retaining start and end cues
        step = (len(unique) - 1) / float(max_cues - 1)
        picked = []
        last_idx = -1
        for i in range(max_cues):
            idx = int(round(i * step))
            if idx != last_idx and 0 <= idx < len(unique):
                picked.append(unique[idx])
                last_idx = idx
        unique = picked

    def _srt_ts(sec):
        ms = int(round(max(0.0, float(sec)) * 1000.0))
        h, ms = divmod(ms, 3600000)
        m, ms = divmod(ms, 60000)
        s, ms = divmod(ms, 1000)
        return '%02d:%02d:%02d,%03d' % (h, m, s, ms)

    blocks = []
    for idx, (s, e, txt) in enumerate(unique, 1):
        blocks.append('%d\n%s --> %s\n%s' % (idx, _srt_ts(s), _srt_ts(e), txt))
    return '\n\n'.join(blocks) + '\n'
