# -*- coding: utf-8 -*-
"""Interactive split-pane CleanCut version picker with live breakdown and comparison."""
from resources.lib.modules.family_filters import FilterError

_INTENSITY_LABEL = {
    'low': 'Low',
    'moderate': 'Moderate',
    'high': 'High',
    'very_high': 'Very High',
    'severe': 'Severe',
}
_INTENSITY_ORDER = {'low': 0, 'moderate': 1, 'high': 2, 'very_high': 3, 'severe': 4}


def format_duration_short(seconds):
    total = int(round(max(0.0, float(seconds or 0.0))))
    if total <= 0:
        return '0s'
    h, rem = divmod(total, 3600)
    m, s = divmod(rem, 60)
    if h:
        return '%dh %dm' % (h, m) if m else '%dh' % h
    if m:
        return '%dm %ds' % (m, s) if (m < 5 and s) else '%dm' % m
    return '%ds' % s


def format_clock_short(seconds):
    total = int(round(max(0.0, float(seconds or 0.0))))
    h, rem = divmod(total, 3600)
    m, s = divmod(rem, 60)
    return '%02d:%02d:%02d' % (h, m, s)


def intensity_range_summary(item):
    lo = str(item.get('min_intensity') or '').lower()
    hi = str(item.get('max_intensity') or '').lower()
    if lo not in _INTENSITY_ORDER and hi not in _INTENSITY_ORDER:
        return ('Standard', 'See categories below')
    if lo not in _INTENSITY_ORDER:
        lo = hi
    if hi not in _INTENSITY_ORDER:
        hi = lo
    lo_lbl = _INTENSITY_LABEL[lo]
    hi_lbl = _INTENSITY_LABEL[hi]
    range_num = lo_lbl if lo == hi else ('%s - %s' % (lo_lbl, hi_lbl))
    lo_rank = _INTENSITY_ORDER[lo]
    if lo_rank >= 3:
        range_sub = 'Strongest scenes only'
    elif lo_rank == 2:
        range_sub = 'High & above filtered'
    elif lo_rank == 1:
        range_sub = 'Moderate & above'
    else:
        range_sub = 'Broad / family-strict'
    return (range_num, range_sub)


def build_picker_item_data(item):
    """Build all display properties for one CleanCut version in the split-pane picker."""
    version_name = item.get('version_label') or item.get('edition') or 'Standard Filter'
    edition = item.get('edition') or 'Standard Release'
    author = item.get('author') or ''
    skip_count = int(item.get('skip_count') or 0)
    mute_count = int(item.get('mute_count') or 0)
    skip_sec = float(item.get('skip_seconds') or 0.0)
    mute_sec = float(item.get('mute_seconds') or 0.0)
    cat_counts = item.get('category_counts') or {}
    sample_scenes = item.get('sample_scenes') or []
    notes = item.get('notes') or ''

    skip_part = '%d %s' % (skip_count, 'skip' if skip_count == 1 else 'skips')
    if skip_sec > 0:
        skip_part += ' (~%s)' % format_duration_short(skip_sec)
    mute_part = '%d %s' % (mute_count, 'mute' if mute_count == 1 else 'mutes')
    line2 = '%s  ·  %s' % (skip_part, mute_part)

    top_cats = list(cat_counts.keys())[:3]
    if top_cats:
        extra = len(cat_counts) - len(top_cats)
        cat_preview = ', '.join(top_cats) + ((' +%d' % extra) if extra > 0 else '')
        card_sub = cat_preview
    else:
        card_sub = edition

    meta_parts = [edition]
    if author:
        meta_parts.append(author)
    meta = '  ·  '.join(meta_parts)

    skips_num = '%d %s' % (skip_count, 'skip' if skip_count == 1 else 'skips')
    skips_sub = ('~%s removed' % format_duration_short(skip_sec)) if skip_sec > 0 else (
        'No scenes skipped' if skip_count == 0 else 'Scene skips active')
    mutes_num = '%d %s' % (mute_count, 'mute' if mute_count == 1 else 'mutes')
    mutes_sub = ('~%s silenced' % format_duration_short(mute_sec)) if mute_sec > 0 else (
        'Audio unchanged' if mute_count == 0 else 'Dialogue mutes active')
    range_num, range_sub = intensity_range_summary(item)

    if item.get('has_anchors'):
        timing_ok = 'true'
        timing_num = 'Auto-sync'
        timing_sub = ('Ref @ ' + format_clock_short(item['reference_time'])
                      if (item.get('has_reference') and item.get('reference_time') is not None)
                      else 'Aligns to your stream')
    elif item.get('has_reference') and item.get('reference_time') is not None:
        timing_ok = 'true'
        timing_num = 'Landmark set'
        timing_sub = 'Ref @ ' + format_clock_short(item['reference_time'])
    else:
        timing_ok = ''
        timing_num = 'Auto-sync'
        timing_sub = 'Checks on play'

    lines = []
    if cat_counts:
        cat_tokens = ['%s (%d)' % (name, int(cnt)) for name, cnt in cat_counts.items()]
        lines.append('[COLOR FF93C5FD][B]Categories Covered:[/B][/COLOR]  ' + '  ·  '.join(cat_tokens))
    else:
        lines.append('[COLOR FF93C5FD][B]Summary:[/B][/COLOR]  %s, %s' % (skip_part, mute_part))

    int_counts = item.get('intensity_counts') or {}
    if int_counts:
        int_tokens = ['%s: %d' % (_INTENSITY_LABEL.get(k, k.title()), int(v)) for k, v in int_counts.items()]
        lines.append('[COLOR FF93C5FD][B]Intensity Mix:[/B][/COLOR]  ' + '  ·  '.join(int_tokens))

    if notes:
        lines.append('[COLOR FF93C5FD][B]Notes:[/B][/COLOR]  ' + notes)

    if sample_scenes:
        total_enabled = int(item.get('segment_count') or (skip_count + mute_count) or len(sample_scenes))
        showing = len(sample_scenes)
        hdr = 'Included Intervals (%d shown' % showing
        if total_enabled > showing:
            hdr += ' of %d' % total_enabled
        hdr += '):'
        lines.append('')
        lines.append('[COLOR FF93C5FD][B]' + hdr + '[/B][/COLOR]')
        for sc in sample_scenes:
            span = '%s-%s' % (format_clock_short(sc.get('start', 0)), format_clock_short(sc.get('end', 0)))
            act = 'MUTE' if sc.get('action') == 'mute' else 'SKIP'
            lvl = _INTENSITY_LABEL.get(str(sc.get('intensity') or '').lower(), '')
            tag = ('%s · %s' % (act, lvl)) if lvl else act
            cats = ', '.join(sc.get('categories') or [])
            desc = sc.get('situation') or sc.get('reason') or cats or 'Marked interval'
            if cats and cats.lower() not in desc.lower():
                desc = '%s (%s)' % (desc, cats)
            badge_color = 'FFFCD34D' if act == 'MUTE' else 'FF60A5FA'
            lines.append('[COLOR FF94A3B8]%s[/COLOR]  [COLOR %s][%s][/COLOR]  %s' % (span, badge_color, tag, desc))
    else:
        lines.append('')
        lines.append('[COLOR FF94A3B8]Select this version to download and inspect every interval in full review before playback.[/COLOR]')

    return {
        'title': version_name,
        'line2': line2,
        'card_sub': card_sub,
        'meta': meta,
        'skips_num': skips_num,
        'skips_sub': skips_sub,
        'mutes_num': mutes_num,
        'mutes_sub': mutes_sub,
        'range_num': range_num,
        'range_sub': range_sub,
        'timing_num': timing_num,
        'timing_sub': timing_sub,
        'timing_ok': timing_ok,
        'details': '\n'.join(lines),
    }


def format_comparison_text(title, items):
    """Plain-text side-by-side summary of all CleanCut versions for Kodi's textviewer."""
    sections = ['CleanCut versions available for %s (%d total):' % (title, len(items)), '']
    for idx, item in enumerate(items, 1):
        name = item.get('version_label') or item.get('edition') or ('Version %d' % idx)
        edition = item.get('edition') or 'Standard Release'
        author = item.get('author') or ''
        skip_count = int(item.get('skip_count') or 0)
        mute_count = int(item.get('mute_count') or 0)
        skip_sec = float(item.get('skip_seconds') or 0.0)
        mute_sec = float(item.get('mute_seconds') or 0.0)
        range_num, range_sub = intensity_range_summary(item)
        header = '%d. %s  —  %s' % (idx, name, edition)
        if author:
            header += ' (%s)' % author
        sections.append(header)
        skip_str = '%d skips (~%s removed)' % (skip_count, format_duration_short(skip_sec)) if skip_sec > 0 else '%d skips' % skip_count
        mute_str = '%d mutes (~%s silenced)' % (mute_count, format_duration_short(mute_sec)) if mute_sec > 0 else '%d mutes' % mute_count
        sections.append('   Counts: %s  |  %s  |  Range: %s (%s)' % (skip_str, mute_str, range_num, range_sub))
        cat_counts = item.get('category_counts') or {}
        if cat_counts:
            sections.append('   Categories: ' + ', '.join('%s (%d)' % (k, int(v)) for k, v in cat_counts.items()))
        if item.get('notes'):
            sections.append('   Notes: ' + item['notes'])
        sample_scenes = item.get('sample_scenes') or []
        if sample_scenes:
            sections.append('   Included scenes:')
            for sc in sample_scenes[:10]:
                span = '%s-%s' % (format_clock_short(sc.get('start', 0)), format_clock_short(sc.get('end', 0)))
                act = 'MUTE' if sc.get('action') == 'mute' else 'SKIP'
                lvl = _INTENSITY_LABEL.get(str(sc.get('intensity') or '').lower(), '')
                desc = sc.get('situation') or sc.get('reason') or ', '.join(sc.get('categories') or [])
                sections.append('     • %s [%s%s] %s' % (span, act, ('/' + lvl) if lvl else '', desc))
            total_enabled = int(item.get('segment_count') or len(sample_scenes))
            if total_enabled > min(10, len(sample_scenes)):
                sections.append('     ... and %d more intervals (visible in pre-playback review)' % (
                    total_enabled - min(10, len(sample_scenes))))
        sections.append('')
    return '\n'.join(sections).strip()


def format_fallback_label(item):
    """Readable single-line fallback label when custom XML picker is unavailable."""
    name = item.get('version_label') or item.get('edition') or 'Standard Filter'
    skip_count = int(item.get('skip_count') or 0)
    mute_count = int(item.get('mute_count') or 0)
    skip_sec = float(item.get('skip_seconds') or 0.0)
    counts = '%d skip' % skip_count + ((' ~%s' % format_duration_short(skip_sec)) if skip_sec > 0 else '')
    counts += ' / %d mute' % mute_count
    cats = list((item.get('category_counts') or {}).keys())[:3]
    if cats:
        tail = ', '.join(cats)
    elif item.get('author'):
        tail = item['author']
    else:
        tail = item.get('edition') or ''
    if item.get('version_label') and item.get('edition') and item['edition'] not in item['version_label']:
        head = '%s · %s' % (name, item['edition'].split(' (', 1)[0])
    else:
        head = name
    return '%s (%s%s)' % (head, counts, (' · ' + tail) if tail else '')


def _can_use_xml_picker(control):
    try:
        import xbmcgui
        base = getattr(xbmcgui, 'WindowXMLDialog', None)
        list_cls = getattr(xbmcgui, 'ListItem', None)
        if not (isinstance(base, type) and isinstance(list_cls, type)):
            return False
        if base.__module__.startswith('unittest.mock') or list_cls.__module__.startswith('unittest.mock'):
            return False
        addon_path = control.addonPath(control.addonId())
        return isinstance(addon_path, str) and bool(addon_path)
    except Exception:
        return False


def choose_cleancut_version(title, items, control):
    """Show the rich split-pane CleanCut version picker (with graceful select() fallback)."""
    if not items:
        raise FilterError('No saved CleanCut filters found for ' + str(title))

    if _can_use_xml_picker(control):
        try:
            import xbmcgui

            class CleanCutPickerDialog(xbmcgui.WindowXMLDialog):
                def _apply_preview(self, index):
                    if not self._item_data:
                        return
                    idx = index if (isinstance(index, int) and 0 <= index < len(self._item_data)) else 0
                    if idx == self._preview_index:
                        return
                    self._preview_index = idx
                    data = self._item_data[idx]
                    for key in ('title', 'meta', 'skips_num', 'skips_sub', 'mutes_num', 'mutes_sub',
                                'range_num', 'range_sub', 'timing_num', 'timing_sub', 'timing_ok', 'details'):
                        self.setProperty('family.picker.sel_' + key, data[key])

                def _selected_index(self):
                    try:
                        pos = self.getControl(200).getSelectedPosition()
                    except Exception:
                        pos = self._preview_index if self._preview_index >= 0 else 0
                    return pos if isinstance(pos, int) and 0 <= pos < len(self.items) else 0

                def _activate(self, control_id):
                    if self._closed:
                        return
                    if control_id in (200, 100):
                        self.chosen_index = self._selected_index()
                        self.chosen_action = 'watch'
                        self._closed = True
                        self.close()
                    elif control_id == 101:
                        self.control.dialog.textviewer(
                            'Compare CleanCut versions  ·  ' + str(self.title),
                            format_comparison_text(self.title, self.items))
                    elif control_id == 103:
                        self.chosen_index = self._selected_index()
                        self.chosen_action = 'timing'
                        self._closed = True
                        self.close()
                    elif control_id == 102:
                        self.chosen_index = -1
                        self.chosen_action = 'cancel'
                        self._closed = True
                        self.close()

                def onInit(self):
                    self._closed = False
                    self._preview_index = -1
                    self._item_data = [build_picker_item_data(entry) for entry in self.items]
                    single = len(self.items) == 1
                    self.setProperty('family.picker.heading', 'CleanCut  ·  ' + str(self.title))
                    self.setProperty(
                        'family.picker.subtitle',
                        '1 version saved  ·  Review details  ·  Press OK to watch'
                        if single else
                        '%d versions saved  ·  Up/Down to inspect  ·  OK to select' % len(self.items))
                    self.setProperty('family.picker.watch_label',
                                     'Watch with this version' if single else 'Watch selected version')
                    self.setProperty('family.picker.compare_label',
                                     'Full scene list' if single else 'Compare all versions')
                    self.setProperty('family.picker.footer_hint',
                                     'Auto-aligns timing when stream captions match  ·  Beta filter  ·  Press OK to watch'
                                     if single else
                                     'Auto-aligns timing when stream captions match  ·  Beta filter  ·  OK to watch  ·  Right arrow for Compare & Timing')
                    list_ctrl = self.getControl(200)
                    list_ctrl.reset()
                    list_items = []
                    for data in self._item_data:
                        li = xbmcgui.ListItem(label=data['title'], label2=data['line2'])
                        li.setProperty('cleancut.card_sub', data['card_sub'])
                        list_items.append(li)
                    if hasattr(list_ctrl, 'addItems'):
                        list_ctrl.addItems(list_items)
                    else:
                        for li in list_items:
                            list_ctrl.addItem(li)
                    self._apply_preview(0)
                    self.setFocusId(200)

                def onFocus(self, control_id):
                    self._apply_preview(self._selected_index())

                def onClick(self, control_id):
                    self._activate(control_id)

                def onAction(self, action):
                    action_id = action.getId()
                    if action_id in (9, 10, 92, 216):
                        self.chosen_index = -1
                        self.chosen_action = 'cancel'
                        self._closed = True
                        self.close()
                        return
                    if action_id in (7, 100):
                        try:
                            fid = self.getFocusId()
                        except Exception:
                            fid = 200
                        if fid in (200, 100, 101, 102, 103):
                            self._activate(fid)
                            return
                    self._apply_preview(self._selected_index())

            window = CleanCutPickerDialog(
                'family_cleancut_picker.xml', control.addonPath(control.addonId()), 'Default', '1080i')
            window.items = items
            window.title = title
            window.control = control
            window.chosen_index = -1
            window.chosen_action = 'watch'
            window._closed = False
            window._preview_index = -1
            window._item_data = []
            window.doModal()
            idx = window.chosen_index
            action = window.chosen_action
            del window
            if type(idx) is not int or idx < 0 or idx >= len(items):
                raise FilterError('CleanCut filter selection cancelled')
            chosen = dict(items[idx])
            chosen['_picker_reviewed'] = True
            chosen['_picker_action'] = action
            return chosen
        except FilterError:
            raise
        except Exception:
            pass  # Fall through cleanly to native Kodi select dialog if skin XML fails.

    # Fallback: native select dialog (auto-picks single version for headless callers/tests)
    if len(items) == 1:
        return items[0]
    while True:
        labels = [format_fallback_label(item) for item in items]
        labels.append('Compare all versions (view included categories & scenes)')
        idx = control.dialog.select('Choose a CleanCut version', labels)
        if type(idx) is not int or idx < 0 or idx >= len(labels):
            raise FilterError('CleanCut filter selection cancelled')
        if idx == len(items):
            control.dialog.textviewer('Compare CleanCut versions - ' + str(title),
                                      format_comparison_text(title, items))
            continue
        return items[idx]
