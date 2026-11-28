# -*- coding: utf-8 -*-
"""Playback UI on its own Kodi callback thread, independent of filtering ticks."""
import os
from threading import Event, Lock, Thread
try:
    import xbmc
except ImportError:
    xbmc = None
import xbmcgui
from resources.lib.modules import control


def compute_timeline_markers(timeline, duration, track_left, track_top, track_width, track_height,
                             min_skip_px=5, min_mute_px=4, max_markers=120):
    """Map skip/mute timeline ranges to clamped, merged pixel rects for Kodi ControlImage overlays."""
    try:
        dur = float(duration or 0.0)
    except (TypeError, ValueError):
        return []
    if dur <= 0.0 or track_width <= 0 or track_height <= 0 or not isinstance(timeline, dict):
        return []

    left = int(round(track_left))
    top = int(round(track_top))
    width = int(round(track_width))
    height = max(2, int(round(track_height)))
    right = left + width

    def to_pixel_spans(ranges, min_px):
        spans = []
        for pair in ranges or ():
            try:
                start, end = float(pair[0]), float(pair[1])
            except (TypeError, ValueError, IndexError):
                continue
            if end <= 0.0 or start >= dur or end <= start:
                continue
            s = max(0.0, min(dur, start))
            e = max(s, min(dur, end))
            x1 = left + int(round((s / dur) * width))
            x2 = left + int(round((e / dur) * width))
            if x2 - x1 < min_px:
                mid = (x1 + x2) // 2
                x1 = max(left, mid - (min_px // 2))
                x2 = min(right, x1 + min_px)
                x1 = max(left, x2 - min_px)
            spans.append((x1, x2))
        if not spans:
            return []
        spans.sort()
        merged = [list(spans[0])]
        for x1, x2 in spans[1:]:
            if x1 <= merged[-1][1] + 1:
                merged[-1][1] = max(merged[-1][1], x2)
            else:
                merged.append([x1, x2])
        return [(a, b) for a, b in merged if b > a]

    skips = to_pixel_spans(timeline.get('skip'), min_skip_px)
    mutes = to_pixel_spans(timeline.get('mute'), min_mute_px)
    # Hide mute ticks that sit entirely inside an already-marked skip range
    visible_mutes = [
        (mx1, mx2) for mx1, mx2 in mutes
        if not any(sx1 <= mx1 and mx2 <= sx2 for sx1, sx2 in skips)
    ]

    # Prioritize skips if total markers exceed cap; draw mutes first so skips stay prominent on top
    kept_skips = skips[:max_markers]
    remaining = max(0, max_markers - len(kept_skips))
    kept_mutes = visible_mutes[:remaining]

    out = [('mute', x1, top, x2 - x1, height) for x1, x2 in kept_mutes]
    out.extend(('skip', x1, top, x2 - x1, height) for x1, x2 in kept_skips)
    return out


class _TimelineMarkersMixin:
    TRACK_RECT = (172, 800, 1576, 8)
    MARKER_COLORS = {
        'skip': '0xF0F43F5E',
        'mute': '0xF0FBBF24',
        'skip_dim': '0x55F43F5E',
        'mute_dim': '0x55FBBF24',
    }

    def clear_markers(self):
        controls = getattr(self, '_marker_controls', None)
        if not controls:
            return
        self._marker_controls = []
        try:
            if hasattr(self, 'removeControls'):
                self.removeControls(controls)
            else:
                for ctrl in controls:
                    self.removeControl(ctrl)
        except Exception:
            pass

    def apply_timeline(self, timeline, duration, dimmed=False):
        self.clear_markers()
        if not timeline or not duration or duration <= 0:
            return
        try:
            raw_w = self.getWidth() if hasattr(self, 'getWidth') else 1920
            raw_h = self.getHeight() if hasattr(self, 'getHeight') else 1080
            sx = (float(raw_w) / 1920.0) if isinstance(raw_w, (int, float)) and raw_w > 0 else 1.0
            sy = (float(raw_h) / 1080.0) if isinstance(raw_h, (int, float)) and raw_h > 0 else 1.0
            tx, ty, tw, th = self.TRACK_RECT
            markers = compute_timeline_markers(
                timeline, duration, tx * sx, ty * sy, tw * sx, th * sy,
                min_skip_px=max(3, int(round(5 * sx))),
                min_mute_px=max(2, int(round(4 * sx))),
            )
            if not markers:
                return
            tex_path = os.path.join(
                control.addonPath(control.addonId()), 'resources', 'skins', 'Default', 'media', 'common', 'umbwhite.png'
            )
            created = []
            for kind, x, y, w, h in markers:
                color = self.MARKER_COLORS[kind + ('_dim' if dimmed else '')]
                created.append(xbmcgui.ControlImage(int(x), int(y), int(w), int(h), tex_path, colorDiffuse=color))
            if hasattr(self, 'addControls'):
                self.addControls(created)
            else:
                for ctrl in created:
                    self.addControl(ctrl)
            self._marker_controls = created
        except Exception as exc:
            # Timeline markers are purely visual; never interfere with playback controls.
            if xbmc is not None and hasattr(xbmc, 'log'):
                try:
                    xbmc.log('Umbrella Family: timeline markers skipped: %s' % exc, getattr(xbmc, 'LOGDEBUG', 0))
                except Exception:
                    pass
            self._marker_controls = []


class OverlayHost:
    def __init__(self, window_type, filename, command):
        self.ready, self.window_id, self.failed = False, None, False
        self.closed = Event()
        self.lock = Lock()
        self.properties = {}
        self._pending_timeline = None
        self.thread = Thread(target=self._run, args=(window_type, filename, command))
        self.thread.daemon = True
        self.thread.start()

    def setProperty(self, key, value):
        with self.lock:
            self.properties[key] = value

    def setTimeline(self, timeline, duration, dimmed=False):
        with self.lock:
            self._pending_timeline = (timeline, duration, bool(dimmed))

    def close(self):
        # Never wait for a UI callback while holding the playback session lock.
        self.closed.set()

    def _run(self, window_type, filename, command):
        window = None
        try:
            if self.closed.is_set():
                return
            window = window_type(filename, control.addonPath(control.addonId()), 'Default', '1080i')
            window.command, window.ready = command, False
            if self.closed.is_set():
                return
            window.show()
            while not self.closed.is_set() and not control.monitor.abortRequested():
                with self.lock:
                    properties, self.properties = self.properties, {}
                    pending_tl = self._pending_timeline if window.ready else None
                    if pending_tl is not None:
                        self._pending_timeline = None
                for key, value in properties.items():
                    window.setProperty(key, value)
                if pending_tl is not None and hasattr(window, 'apply_timeline'):
                    window.apply_timeline(*pending_tl)
                # xbmc.sleep dispatches Kodi callbacks on the window's creating
                # thread. threading.Event.wait alone does not do that.
                xbmc.sleep(50)
                if window.ready:
                    self.window_id, self.ready = window.window_id, True
                    if not xbmc.getCondVisibility('Window.IsVisible(%d)' % self.window_id):
                        break
        except Exception:
            self.failed = True
        finally:
            self.closed.set()
            if window is not None:
                try:
                    if hasattr(window, 'clear_markers'):
                        window.clear_markers()
                    window.close()
                except Exception:
                    pass


class PlaybackOverlay(_TimelineMarkersMixin, xbmcgui.WindowXMLDialog):
    TRACK_RECT = (172, 800, 1576, 8)

    def onInit(self):
        self.window_id = xbmcgui.getCurrentWindowDialogId()
        self.ready = True
        self.setFocusId(100)

    def onClick(self, control_id):
        action = {100: 'pause', 101: 'back', 102: 'forward', 103: 'next_filter',
                  104: 'details', 105: 'native', 106: 'dismiss', 107: 'stop',
                  108: 'toggle_filters', 109: 'audit'}.get(control_id)
        if action:
            self.command(action)

    def onAction(self, action):
        action_id = action.getId()
        if action_id in (9, 10, 24, 92, 216):
            self.command('dismiss')
        elif action_id == 13:
            self.command('stop')
        elif action_id in (12, 229):
            self.command('pause')
        elif action_id == 79:
            self.command('play')
        elif action_id in (77, 20):
            self.command('forward')
        elif action_id in (78, 21):
            self.command('back')


def create_controls(command):
    return OverlayHost(PlaybackOverlay, 'family_playback.xml', command)
