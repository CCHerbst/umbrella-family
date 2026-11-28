# -*- coding: utf-8 -*-
"""Explicitly unfiltered parent review overlay; never changes mute/subtitle state."""
import xbmcgui
from resources.lib.modules import control
from resources.lib.modules.family_filter_playback_ui import _TimelineMarkersMixin


class AuditOverlay(_TimelineMarkersMixin, xbmcgui.WindowXMLDialog):
    TRACK_RECT = (128, 890, 1664, 8)

    def onInit(self):
        self.window_id = xbmcgui.getCurrentWindowDialogId()
        self.ready = True
        self.timing_open = False
        self.setProperty('family.audit.timing_open', '')
        self.setFocusId(100)

    def onClick(self, control_id):
        if control_id == 113:
            # Presentation only: expanding tools never changes playback/settings.
            self.timing_open = not self.timing_open
            self.setProperty('family.audit.timing_open', 'true' if self.timing_open else '')
            target = 113
            if self.timing_open:
                if self.getProperty('family.audit.can_mark') == 'true':
                    target = 107
                elif self.getProperty('family.audit.can_align') == 'true':
                    target = 106
            self.setFocusId(target)
            return
        command = {100: 'next', 101: 'previous', 102: 'view', 103: 'pause', 104: 'details', 105: 'stop',
                   106: 'align', 107: 'reference', 108: 'reference_seek', 109: 'back_second',
                   110: 'forward_second', 111: 'mark', 112: 'enable_filters'}.get(control_id)
        if command:
            self.command(command)

    def onAction(self, action):
        action_id = action.getId()
        if action_id in (9, 10, 13, 92, 216):
            self.command('stop')
        elif action_id in (12, 229):
            self.command('pause')
        elif action_id == 79:
            self.command('play')


def create_overlay(command):
    from resources.lib.modules.family_filter_playback_ui import OverlayHost
    return OverlayHost(AuditOverlay, 'family_audit.xml', command)
