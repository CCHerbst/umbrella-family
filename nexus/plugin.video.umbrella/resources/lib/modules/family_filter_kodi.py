# -*- coding: utf-8 -*-
"""Opt-in movie filtering: review before resolving, then monitor the original timeline."""
import os
import re
import time
import uuid
from json import dumps, loads
from threading import Event, RLock, Thread, current_thread
from urllib.parse import unquote, urlsplit

import xbmc
import xbmcvfs

from resources.lib.modules import control
from resources.lib.modules.family_filters import (CATEGORIES, MAX_BYTES, FilterError, PlaybackFilter,
                                                  compile_timeline, merge_timelines, number, parse_file,
                                                  skip_target, subtitle_mutes)

HEADING = 'Family Filters (beta)'
OWNER = 'umbrella.family.owner'


def enabled():
    return control.setting('family.enabled') == 'true'


def block_direct():
    if not enabled():
        return False
    control.dialog.ok(HEADING, 'This playback route cannot apply family filters. Open a movie from its title page instead.')
    return True


def read_file(filename):
    handle = xbmcvfs.File(filename)
    try:
        if handle.size() > MAX_BYTES:
            raise FilterError('File exceeds 2 MiB')
        return handle.read(MAX_BYTES + 1)
    finally:
        handle.close()


def load_subtitles():
    filename = control.dialog.browseSingle(1, 'Choose matching SRT subtitles', 'files', '.srt',
                                           defaultt=control.setting('family.folder'))
    if not filename:
        raise FilterError('No subtitles selected; playback was not started')
    return subtitle_mutes(read_file(filename), control.setting('family.words'))


def prepare(player, url):
    """Return a reviewed session, None when disabled, or raise to cancel playback."""
    if not enabled():
        return None
    if player.media_type != 'movie':
        raise FilterError('Family Filters currently supports movies only. Episode playback is blocked while it is enabled.')
    if player.isPlaying():
        raise FilterError('Stop the current video before starting a filtered movie')
    for _ in range(20):
        if not control.homeWindow.getProperty(OWNER):
            break
        if control.monitor.waitForAbort(0.05):
            raise FilterError('Kodi is shutting down')
    else:
        raise FilterError('The previous filter session is still closing. Try again after stopping playback.')
    path = url.split('|', 1)[0]
    # Native local EDL cuts change Kodi's timeline. Do not run a second controller on top.
    if urlsplit(path).scheme not in ('http', 'https'):
        raise FilterError('This beta supports HTTP(S) movie streams only; local/native EDL playback is not supported here')
    control.hide()
    options = ['Import an EDL, VideoSkip or MCF file', 'Silence words using an SRT subtitle file']
    if control.setting('family.cleanstream') == 'true':
        options.append('Look up this movie on CleanStream')
    choice = control.dialog.select(HEADING, options)
    if choice < 0:
        raise FilterError('Filtering cancelled; playback was not started')
    if choice == 0:
        filename = control.dialog.browseSingle(1, 'Choose a movie filter', 'files', '.edl|.mcf|.skp',
                                               defaultt=control.setting('family.folder'))
        if not filename:
            raise FilterError('No filter selected; playback was not started')
        data = parse_file(read_file(filename), os.path.splitext(filename)[1])
    elif choice == 1:
        data = load_subtitles()
    else:
        from resources.lib.modules.family_filter_provider import fetch_cleanstream
        xbmcvfs.mkdirs(control.dataPath)
        data = fetch_cleanstream(control.setting('family.server') or 'https://cleanstream.elfhosted.com',
                                 player.imdb, os.path.join(control.dataPath, 'family_filters.db'))
    metadata = data['metadata']
    imported_id = re.search(r'tt\d{7,10}', str(metadata.get('imdb', '')))
    if imported_id and player.imdb and imported_id[0] != player.imdb:
        raise FilterError('This filter belongs to a different IMDb movie')
    thresholds = {key: int(control.setting('family.' + key) or '1') for key in CATEGORIES}
    padding = float(control.setting('family.padding') or '1')
    mute = control.setting('family.mute') == 'true'
    offset = control.dialog.input('Timing offset in seconds (positive = later)', defaultt='0')
    if not offset:
        raise FilterError('Timing adjustment cancelled; playback was not started')
    offset = number(offset, -3600, 3600)
    timeline = compile_timeline(data, {'language': 1} if choice == 1 else thresholds,
                                offset, padding, True if choice == 1 else mute)
    if choice != 1 and control.setting('family.subtitles') == 'true':
        subtitles = load_subtitles()
        subtitle_offset = control.dialog.input('Subtitle offset in seconds (positive = later)', defaultt='0')
        if not subtitle_offset:
            raise FilterError('Subtitle timing cancelled; playback was not started')
        if subtitles['segments']:
            # These explicit word matches always silence, independent of scene-category settings.
            subtitle_timeline = compile_timeline(subtitles, offset=subtitle_offset, padding=padding, mute=True)
            timeline = merge_timelines(timeline, subtitle_timeline)
        else:
            control.dialog.ok(HEADING, 'No blocked words found in these subtitles. The selected scene filters will still apply.')
    release = unquote(os.path.basename(urlsplit(path).path)) or '(stream has no release filename)'
    summary = [player.name, 'Selected stream: ' + release, 'Source: ' + data['source'],
               'Filter title: ' + str(metadata.get('title', 'Not supplied')),
               'Filter edition: ' + str(metadata.get('edition', 'Not supplied')),
               'Offset: %+.2fs; padding: %.2fs' % (offset, padding),
               'Edition and timestamp accuracy are not automatically verified.',
               'All listed ranges below will be applied. Muted ranges also hide subtitles.']
    if choice == 1 or control.setting('family.subtitles') == 'true':
        summary.append('Subtitle word filtering silences whole caption intervals. Missing or mistimed captions can miss spoken words.')
    if 'unverified' in metadata:
        summary.append('Provider marks %s segments unverified.' % metadata['unverified'])
    summary.extend('%s %.3f - %.3f seconds' % (action.upper(), start, end)
                   for action, ranges in timeline.items() for start, end in ranges)
    control.dialog.textviewer('Review family filters', '\n'.join(summary))
    if not control.dialog.yesno(HEADING,
            'Use these filters for this release? Confirm their timing against your movie. '
            'This beta can briefly expose content during startup or seeking and is not a guaranteed child-safety control.',
            nolabel='Cancel', yeslabel='Use filters'):
        raise FilterError('Filter review cancelled; playback was not started')
    return Session(player, timeline, path)


class Backend:
    def __init__(self, player):
        self.player = player

    def seek(self, seconds):
        self.player.seekTime(seconds)

    def stop(self):
        self.player.stop()

    def muted(self):
        response = loads(xbmc.executeJSONRPC(dumps({'jsonrpc': '2.0', 'id': 1,
            'method': 'Application.GetProperties', 'params': {'properties': ['muted']}})))
        return response['result']['muted']

    def set_muted(self, muted):
        # An explicit boolean avoids toggling a user's pre-existing mute state.
        response = loads(xbmc.executeJSONRPC(dumps({'jsonrpc': '2.0', 'id': 1,
            'method': 'Application.SetMute', 'params': {'mute': bool(muted)}})))
        if 'error' in response:
            raise FilterError('Unable to control audio muting')

    def subtitles(self):
        return bool(xbmc.getCondVisibility('VideoPlayer.SubtitlesEnabled'))

    def set_subtitles(self, visible):
        if self.player.isPlayingVideo():
            self.player.showSubtitles(bool(visible))


class Session:
    def __init__(self, player, timeline, expected_path):
        self.player, self.timeline, self.expected_path = player, timeline, expected_path
        self.engine = PlaybackFilter(timeline, Backend(player))
        self.token = uuid.uuid4().hex
        self.lock, self.done = RLock(), Event()
        self.thread = None
        self.path = None

    def safe_resume(self, position):
        return skip_target(self.timeline, float(position)) or position

    def start(self):
        with self.lock:
            if self.thread or self.done.is_set():
                return
            self.path = self.player.getPlayingFile()
            if self.path.split('|', 1)[0] != self.expected_path:
                raise FilterError('Player stream identity changed; filters could not be attached')
            control.homeWindow.setProperty(OWNER, self.token)
            self.thread = Thread(target=self._run)
            self.thread.daemon = True
            self.thread.start()

    def _run(self):
        failure = None
        try:
            while not self.done.is_set() and not control.monitor.abortRequested():
                with self.lock:
                    if control.homeWindow.getProperty(OWNER) != self.token:
                        break
                    if not self.player.isPlaying():
                        break
                    if self.player.getPlayingFile() != self.path:
                        raise FilterError('The stream changed during filtered playback')
                    self.engine.tick(self.player.getTime(), self.player.getTotalTime(), time.monotonic())
                self.done.wait(0.05)
        except Exception as exc:
            failure = str(exc) if isinstance(exc, FilterError) else 'Playback filtering failed'
            try:
                if control.homeWindow.getProperty(OWNER) == self.token:
                    self.player.stop()
            except Exception:
                pass
        finally:
            self.close()
        if failure:
            control.dialog.ok(HEADING, failure + '. Playback stopped.')

    def close(self):
        self.done.set()
        with self.lock:
            if control.homeWindow.getProperty(OWNER) == self.token:
                try:
                    self.engine.close()
                except Exception:
                    # Playback may have already ended; audio restoration is attempted
                    # before subtitle restoration, which can fail after EOF.
                    from resources.lib.modules import log_utils
                    log_utils.log('Family Filters: could not restore playback controls', level=log_utils.LOGWARNING)
                finally:
                    control.homeWindow.clearProperty(OWNER)
        if self.thread and self.thread is not current_thread():
            self.thread.join(1)
