# -*- coding: utf-8 -*-
"""Opt-in filtering: review each movie/episode, then monitor its original timeline."""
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
                                                  sanitize_subtitles, skip_target, subtitle_mutes, subtitle_vocabulary)
from resources.lib.modules.family_filter_timing import (alignment_offset, audio_anchor_key, episode_number,
    forget_alignment, forget_timing, read_alignment, read_audio_anchors, read_timing, save_alignment,
    save_audio_anchors, save_timing, timing_key, validate_identity)
from resources.lib.modules.family_filter_audit import AuditModel, audit_rows, clock

HEADING = 'Umbrella Family - Filters (beta)'
OWNER = 'umbrella.family.owner'
CONTROLS_READY = 'umbrella.family.controls_ready'
CONTROLS_REQUEST = 'umbrella.family.controls_request'
FAMILY_SKIN = 'skin.estuary.family'


def _family_log(message):
    """Privacy-safe LOGINFO diagnostics (never pass stream URLs, tokens, or credentials)."""
    try:
        xbmc.log('Umbrella Family: ' + str(message), getattr(xbmc, 'LOGINFO', 1))
    except Exception:
        pass


class BackToChooser(FilterError):
    """User backed out or declined a fallback; return to the Filters chooser in Ask mode."""


def enabled():
    return control.setting('family.enabled') == 'true'


def _save_setting(key, value):
    """Persist setting and sync Umbrella's cached Home property immediately."""
    control.setSetting(key, value)
    try:
        raw = control.homeWindow.getProperty('umbrella_settings')
        if raw:
            cached = loads(raw)
            if isinstance(cached, dict):
                cached[key] = str(value)
                control.homeWindow.setProperty('umbrella_settings', dumps(cached))
    except Exception:
        pass


def block_direct():
    if not enabled():
        return False
    control.dialog.ok(HEADING, 'This playback route cannot apply family filters. Open a movie or individual episode from its title page instead.')
    return True


def read_file(filename):
    handle = xbmcvfs.File(filename)
    try:
        if handle.size() > MAX_BYTES:
            raise FilterError('File exceeds 2 MiB')
        return handle.read(MAX_BYTES + 1)
    finally:
        handle.close()


def load_subtitles(player=None, url=None, stream_info=None):
    if control.setting('family.subtitle_source') == '1':
        from resources.lib.modules.family_filter_subtitles import retrieve, SubtitleCancelled
        try:
            if player is None or not url:
                raise FilterError('Title and source metadata are required for online subtitles')
            return retrieve(player, url, control, stream_info=stream_info) if stream_info else retrieve(player, url, control)
        except SubtitleCancelled:
            raise
        except FilterError as error:
            if not control.dialog.yesno(HEADING, str(error) + '\n\nChoose a local SRT/VTT file instead?',
                                        nolabel='Back to options', yeslabel='Choose local file'):
                raise BackToChooser(str(error))
    filename = control.dialog.browseSingle(1, 'Choose matching SRT or WebVTT subtitles', 'files', '.srt|.vtt',
                                           defaultt=control.setting('family.folder'))
    if not filename:
        raise BackToChooser('No subtitles selected; playback was not started')
    raw_text = read_file(filename)
    result = subtitle_mutes(raw_text, control.setting('family.words'))
    result['metadata']['filename'] = os.path.basename(filename)
    result['raw_text'] = raw_text
    return result


def parse_offset(value, label):
    try:
        return number(value, -3600, 3600)
    except FilterError:
        raise FilterError(label + ' must be a number between -3600 and 3600 seconds. Check Family Filters settings.')


def adjust_offset(label, current):
    value = control.dialog.input(label + ' in seconds (positive = later)', defaultt='%g' % current)
    if not value:
        raise FilterError('Timing adjustment cancelled; playback was not started')
    return parse_offset(value, label)


def align_reference(reference):
    from resources.lib.modules.family_filter_reference import show_reference
    from resources.lib.modules.family_filter_sync import fit_affine_landmarks
    if not reference or 'time' not in reference:
        raise FilterError('This file has no reference timestamp')
    show_reference(reference)
    actual = control.dialog.input('Matching moment in YOUR video (seconds or HH:MM:SS)')
    if not actual:
        raise FilterError('Alignment cancelled; playback was not started')
    if control.dialog.yesno(HEADING, 'Do you have another known reference timestamp and its matching time in your video? '
                            'Use a later point to check drift or PAL/24fps speed differences. Do not guess.'):
        second_reference = control.dialog.input('Second moment in the FILTER reference timeline')
        second_actual = control.dialog.input('Same second moment in YOUR video')
        if not second_reference or not second_actual:
            raise FilterError('Second landmark check cancelled')
        fitted = fit_affine_landmarks(reference['time'], actual, second_reference, second_actual)
        if fitted['time_map']:
            return fitted['offset'], fitted['time_map'], fitted['label']
        return fitted['offset']
    return alignment_offset(reference['time'], actual)


def align_filter_with_subtitles(player, url, stream_info=None, existing_target_srt=None, source_srt_hint=None):
    """Align any scene filter across versions/editions using source & target SRT/VTT files."""
    from resources.lib.modules.family_filter_sync import align_subtitles
    src_text = None
    if source_srt_hint and '-->' in str(source_srt_hint):
        if control.dialog.yesno(HEADING, 'Use CleanCut\'s saved dialogue timing anchors as the filter reference timeline?'):
            src_text = source_srt_hint
    if not src_text:
        src_file = control.dialog.browseSingle(
            1, 'Choose subtitle matching the FILTER edition (SRT / VTT)', 'files', '.srt|.vtt',
            defaultt=control.setting('family.folder'))
        if not src_file:
            raise FilterError('Subtitle alignment cancelled')
        src_text = read_file(src_file)
    dst_text = None
    if existing_target_srt:
        if control.dialog.yesno(HEADING, 'Use the subtitles already loaded for this stream as the target timeline?'):
            dst_text = existing_target_srt
    if dst_text is None:
        use_online = (control.setting('family.subtitle_source') == '1' and
                      control.dialog.yesno(HEADING, 'Search OpenSubtitles for the stream\'s matching subtitles?',
                                           nolabel='Choose local file', yeslabel='Search OpenSubtitles'))
        if use_online:
            loaded = load_subtitles(player, url, stream_info=stream_info)
            dst_text = loaded.get('raw_text')
        if not dst_text:
            dst_file = control.dialog.browseSingle(
                1, 'Choose subtitle matching YOUR stream (SRT / VTT)', 'files', '.srt|.vtt',
                defaultt=control.setting('family.folder'))
            if not dst_file:
                raise FilterError('Subtitle alignment cancelled')
            dst_text = read_file(dst_file)
    return align_subtitles(src_text, dst_text)


def auto_align_cleancut(player, url, data, stream_info=None, stream_info_getter=None):
    """Automatically align a CleanCut filter to the selected stream using dialogue anchors.

    Returns (report_dict, updated_stream_info) or (None, stream_info). Never fails playback.
    """
    meta = data.get('metadata') if isinstance(data, dict) else {}
    fetcher = meta.get('_anchor_fetcher') if isinstance(meta, dict) else None
    if not callable(fetcher):
        return None, stream_info

    progress = control.progressDialog
    progress.create('CleanCut', 'Smart-aligning filter timing to your video...')
    try:
        def _cancelled():
            if control.monitor.abortRequested() is True:
                return True
            return bool(hasattr(progress, 'iscanceled') and progress.iscanceled() is True)

        anchor_srt = fetcher()
        if not anchor_srt or '-->' not in anchor_srt or _cancelled():
            return None, stream_info
        if isinstance(meta, dict):
            meta['_cleancut_anchor_srt'] = anchor_srt

        # Probe container / FPS / moviehash right before playback if not already probed
        if stream_info is None and callable(stream_info_getter):
            try:
                stream_info = stream_info_getter()
            except Exception:
                stream_info = None
        if _cancelled():
            return None, stream_info

        language = (control.setting('family.subtitle_language') or 'en').strip().lower()
        path_lower = url.split('|', 1)[0].lower()
        target_srt = None
        target_source = None
        target_srt_partial = False

        # 1. Pure-Python embedded MP4 closed captions (exact stream timeline, zero ffmpeg)
        is_mp4 = (isinstance(stream_info, dict) and stream_info.get('container') == 'mp4') or path_lower.endswith(('.mp4', '.m4v'))
        if is_mp4 and not _cancelled():
            try:
                from resources.lib.modules.family_filter_sync import extract_mp4_subtitles
                mp4_cc = extract_mp4_subtitles(url, language=language)
                if mp4_cc and mp4_cc.get('srt'):
                    target_srt = mp4_cc['srt']
                    target_source = 'Embedded MP4 CC'
            except Exception:
                pass

        # 1b. Pure-Python embedded MKV text subtitle sampling (exact stream timeline, zero ffmpeg)
        is_mkv = (isinstance(stream_info, dict) and stream_info.get('container') == 'mkv') or path_lower.endswith(('.mkv', '.webm'))
        allow_range_extract = (control.setting('family.stream_probe') != 'false') or (isinstance(stream_info, dict) and stream_info.get('container') == 'mkv')
        if not target_srt and allow_range_extract and (is_mkv or not is_mp4) and not _cancelled():
            mkv_diag = {}
            try:
                from resources.lib.modules.family_filter_sync import extract_mkv_subtitles
                mkv_cc = extract_mkv_subtitles(
                    url, language=language, cancelled=_cancelled, diagnostics=mkv_diag, anchor_srt=anchor_srt)
                if mkv_cc and mkv_cc.get('srt'):
                    target_srt = mkv_cc['srt']
                    target_source = 'Embedded MKV CC'
                    target_srt_partial = bool(mkv_cc.get('partial', True))
                    _family_log('Extracted %d embedded MKV subtitle cues (%s/%s, direct=%s, guided=%s, pred_off=%s, ok=%s/%s, ms=%s/%s/%s) for exact stream alignment' % (
                        int(mkv_cc.get('cue_count') or 0), mkv_cc.get('language', '?'), mkv_cc.get('codec', '?'),
                        mkv_diag.get('direct_cues'), mkv_diag.get('guided', False),
                        mkv_diag.get('pred_offset', '-'),
                        mkv_diag.get('http_ok', '?'), mkv_diag.get('direct_tried', '?'),
                        mkv_diag.get('t_head_ms', '?'), mkv_diag.get('t_cues_ms', '?'), mkv_diag.get('t_sample_ms', '?')))
                elif mkv_diag:
                    _family_log('Embedded MKV subtitle extraction skipped (reason=%s, tracks=%s, chosen=%s, cues=%s, direct=%s)' % (
                        mkv_diag.get('reason', '?'), mkv_diag.get('text_tracks', []),
                        mkv_diag.get('chosen', '-'), mkv_diag.get('cues_indexed', 0), mkv_diag.get('direct_cues')))
            except Exception as exc:
                _family_log('Embedded MKV subtitle extraction error (%s)' % exc)

        # 2. Embedded MKV/stream text CC via local ffmpeg or configured Align Server (exact stream timeline)
        if not target_srt and _audio_sync_configured() and not _cancelled():
            tracks = stream_info.get('subtitle_tracks') if isinstance(stream_info, dict) else None
            text_codecs = ('S_TEXT/UTF8', 'S_TEXT/ASS', 'S_TEXT/SSA', 'S_TEXT/WEBVTT', 'tx3g', 'text')
            has_text_track = (not tracks) or any(
                any(tc.lower() in str(t.get('codec', '')).lower() for tc in text_codecs) for t in tracks
            )
            if has_text_track:
                try:
                    from resources.lib.modules.family_filter_audio import extract_embedded_subtitles
                    extracted = extract_embedded_subtitles(
                        url, language=language,
                        server_url=(control.setting('family.align_server') or '').strip(),
                        token=control.setting('family.align_token') or '',
                    )
                    if extracted and extracted.get('srt'):
                        target_srt = extracted['srt']
                        target_source = 'Embedded stream CC'
                except Exception:
                    pass

        # 3. Automatic binary [HASH MATCH] or strong release-matched captions
        if not target_srt and not _cancelled():
            try:
                from resources.lib.modules.family_filter_subtitles import fetch_auto_stream_srt
                target_srt, target_source = fetch_auto_stream_srt(
                    player, url, control, stream_info=stream_info, cancelled=_cancelled)
            except Exception:
                target_srt, target_source = None, None

        if not target_srt or _cancelled():
            _family_log('CleanCut auto-align skipped (no matching stream captions found)')
            return None, stream_info

        from resources.lib.modules.family_filter_sync import align_subtitles
        report = align_subtitles(anchor_srt, target_srt)
        tmap = report.get('time_map') or {}
        scale = float(tmap.get('scale') or 1.0)
        probed_fps = None
        if isinstance(stream_info, dict) and stream_info.get('fps'):
            try:
                probed_fps = float(stream_info['fps'])
            except (TypeError, ValueError):
                probed_fps = None
        exact_stream_truth = target_source in ('Embedded MP4 CC', 'Embedded MKV CC', 'Embedded stream CC', 'Hash-matched captions')
        # Sanity-check FPS warp against the stream's real container FPS so a mislabeled
        # PAL subtitle (e.g. 25fps SRT tagged 24fps on OpenSubtitles) can never warp a
        # 23.976fps Blu-ray stream by 4.27% (shifting scenes by minutes!).
        if probed_fps is not None:
            if 23.8 <= probed_fps <= 24.2 and (scale < 0.985 or (not exact_stream_truth and abs(scale - 1.0) > 0.015)):
                _family_log('CleanCut auto-align rejected: %s proposed scale=%.5f contradicting probed %.3f fps stream' % (
                    target_source, scale, probed_fps))
                return None, stream_info
            if 24.8 <= probed_fps <= 25.2 and (scale > 1.015 or (not exact_stream_truth and abs(scale - 1.0) > 0.015)):
                _family_log('CleanCut auto-align rejected: %s proposed scale=%.5f contradicting probed %.3f fps stream' % (
                    target_source, scale, probed_fps))
                return None, stream_info
        offset_hint = ''
        try:
            if tmap.get('mode') == 'affine':
                offset_hint = '%+.1fs' % float(tmap.get('offset') or 0.0)
            elif tmap.get('mode') == 'piecewise' and tmap.get('anchors'):
                a0 = tmap['anchors'][0]
                offset_hint = '%+.1fs' % (float(a0[1]) - float(a0[0]))
        except Exception:
            offset_hint = ''
        if report.get('detected_fps_change'):
            offset_hint = (offset_hint + ' · ' if offset_hint else '') + str(report['detected_fps_change'])
        short_desc = ('%s · %s' % (offset_hint, target_source)) if offset_hint else target_source
        _family_log('CleanCut auto-aligned via %s (%s)' % (target_source, report['summary']))
        return {
            'time_map': tmap,
            'summary': 'Auto-aligned (%s · %s)' % (target_source, report['summary']),
            'short_summary': short_desc,
            'unreviewed_gaps': report.get('unreviewed_gaps') or [],
            'target_source': target_source,
            'target_srt': target_srt,
            'target_srt_partial': target_srt_partial,
            'report': report,
        }, stream_info
    except Exception as exc:
        _family_log('CleanCut auto-align skipped (%s)' % exc)
        return None, stream_info
    finally:
        try:
            progress.close()
        except Exception:
            pass


def choose_fps_conversion(stream_info=None):
    """Offer standard cinema/PAL framerate conversion presets."""
    from resources.lib.modules.family_filter_sync import STANDARD_FPS_RATIOS
    detected = stream_info.get('fps') if isinstance(stream_info, dict) else None
    header = ('Framerate conversion (stream detected: %.3f fps)' % detected) if detected else 'Framerate conversion'
    labels = [label for label, _ in STANDARD_FPS_RATIOS]
    choice = control.dialog.select(header, labels)
    if not isinstance(choice, int) or choice < 0 or choice >= len(STANDARD_FPS_RATIOS):
        raise FilterError('Framerate conversion cancelled')
    label, ratio = STANDARD_FPS_RATIOS[choice]
    if ratio == 1.0:
        return None, 'No framerate conversion (1:1)'
    return {'mode': 'affine', 'scale': ratio, 'offset': 0.0}, 'Framerate conversion: ' + label


def _audio_sync_configured():
    if (control.setting('family.align_server') or '').strip():
        return True
    if control.setting('family.stream_probe') == 'true':
        from resources.lib.modules.family_filter_audio import find_ffmpeg
        return bool(find_ffmpeg())
    return False


def audio_sync_subtitles(url, subtitle_text):
    """Align subtitle timing against the stream's spoken audio via Speech-VAD."""
    from resources.lib.modules.family_filter_audio import sync_subtitles_with_audio
    server_url = (control.setting('family.align_server') or '').strip()
    token = control.setting('family.align_token') or ''
    progress = control.progressDialog
    progress.create('Audio speech alignment', 'Sampling sparse audio windows to align subtitles...')
    try:
        return sync_subtitles_with_audio(url, subtitle_text, server_url=server_url, token=token)
    finally:
        progress.close()


def audio_anchor_align_or_capture(url, data, cache_path, anchor_key, stream_info=None):
    """Align any stream recording against saved audio fingerprints, or capture new anchors."""
    from resources.lib.modules.family_filter_audio import (
        align_stream_to_audio_anchors,
        capture_reference_audio_anchors,
    )
    server_url = (control.setting('family.align_server') or '').strip()
    token = control.setting('family.align_token') or ''
    saved_anchors = read_audio_anchors(cache_path, anchor_key)
    actions = []
    if saved_anchors:
        actions.append(('align', 'Align this stream using saved audio fingerprints (%d anchors)' % len(saved_anchors)))
    actions.append(('capture', 'Capture & save audio fingerprints from this verified stream (for future rips)'))
    selected = control.dialog.select('Audio fingerprint alignment (Tier 3)', [label for _, label in actions])
    if not isinstance(selected, int) or selected < 0 or selected >= len(actions):
        raise FilterError('Audio fingerprint alignment cancelled')
    mode = actions[selected][0]
    progress = control.progressDialog
    if mode == 'align':
        progress.create('Audio fingerprint alignment', 'Matching stream audio against saved reference landmarks...')
        try:
            return 'align', align_stream_to_audio_anchors(url, saved_anchors, server_url=server_url, token=token)
        finally:
            progress.close()
    # Capture 3 well-spread non-reversible acoustic fingerprint windows across the film.
    dur = (stream_info or {}).get('duration')
    if not dur or dur < 120:
        max_seg = max((seg['end'] for seg in data.get('segments') or []), default=0)
        dur = max(max_seg + 60.0, 600.0)
    timestamps = sorted({round(max(30.0, dur * frac), 1) for frac in (0.15, 0.50, 0.82) if dur * frac < dur - 30.0})
    if not timestamps:
        timestamps = [max(0.0, min(30.0, dur / 3.0))]
    progress.create('Capture audio fingerprints', 'Extracting non-reversible acoustic landmarks from stream...')
    try:
        anchors = capture_reference_audio_anchors(url, timestamps, server_url=server_url, token=token)
    finally:
        progress.close()
    xbmcvfs.mkdirs(control.dataPath)
    if not save_audio_anchors(cache_path, anchor_key, anchors):
        raise FilterError('Could not save audio fingerprint anchors')
    control.dialog.ok(HEADING,
        'Saved %d non-reversible audio fingerprint anchor(s) for this filter.\n'
        'Future playbacks of other recordings/rips of this title can now align automatically via Timing tools.' % len(anchors))
    return 'captured', None


def load_auto_cc(player, url, stream_info=None):
    """Look-ahead CC word filter: embedded MP4/MKV CC -> OpenSubtitles [HASH MATCH] -> local file.

    Works for any movie or TV episode even when CleanStream and VideoSkip have no entry.
    Never silently starts unfiltered playback if captions cannot be obtained.
    """
    words = control.setting('family.words') or ''
    subtitle_vocabulary(words)  # Fail fast if word list is empty/invalid.
    language = (control.setting('family.subtitle_language') or 'en').strip().lower()
    raw_text = None
    source_label = None
    edition_label = None
    extra_meta = {}
    path_lower = url.split('|', 1)[0].lower()

    # 1. Pure-Python embedded MP4 closed captions (zero ffmpeg, zero account needed).
    is_mp4 = (isinstance(stream_info, dict) and stream_info.get('container') == 'mp4') or path_lower.endswith(('.mp4', '.m4v'))
    if is_mp4:
        from resources.lib.modules.family_filter_sync import extract_mp4_subtitles
        progress = control.progressDialog
        progress.create('Auto-CC word filter', 'Reading embedded MP4 closed captions...')
        try:
            mp4_cc = extract_mp4_subtitles(url, language=language)
        finally:
            progress.close()
        if mp4_cc and mp4_cc.get('srt'):
            raw_text = mp4_cc['srt']
            source_label = 'Embedded MP4 CC word filter'
            edition_label = 'Embedded in this exact stream (synchronized)'
            extra_meta = {'filename': 'Embedded MP4 CC (%s)' % mp4_cc.get('codec', 'tx3g'),
                          'language': mp4_cc.get('language', language), 'embedded_cc': True}

    # 2. Embedded MKV/stream text CC via local ffmpeg or configured LAN Align Server.
    if raw_text is None and _audio_sync_configured():
        tracks = stream_info.get('subtitle_tracks') if isinstance(stream_info, dict) else None
        text_codecs = ('S_TEXT/UTF8', 'S_TEXT/ASS', 'S_TEXT/SSA', 'S_TEXT/WEBVTT', 'tx3g', 'text')
        has_text_track = (not tracks) or any(
            any(tc.lower() in str(t.get('codec', '')).lower() for tc in text_codecs) for t in tracks
        )
        if has_text_track:
            from resources.lib.modules.family_filter_audio import extract_embedded_subtitles
            server_url = (control.setting('family.align_server') or '').strip()
            token = control.setting('family.align_token') or ''
            progress = control.progressDialog
            progress.create('Auto-CC word filter', 'Extracting embedded text closed captions from stream...')
            try:
                extracted = extract_embedded_subtitles(url, language=language, server_url=server_url, token=token)
                if extracted and extracted.get('srt'):
                    raw_text = extracted['srt']
                    source_label = 'Embedded stream CC word filter'
                    edition_label = 'Embedded in this exact stream (synchronized)'
                    extra_meta = {'filename': 'Embedded stream CC', 'language': extracted.get('language', language),
                                  'embedded_cc': True}
            except FilterError:
                pass
            finally:
                progress.close()

    if raw_text is not None:
        result = subtitle_mutes(raw_text, words)
        result['source'] = source_label
        result['metadata'].update(extra_meta)
        result['metadata']['edition'] = edition_label
        result['raw_text'] = raw_text
        return result

    # 3. OpenSubtitles [HASH MATCH] (official REST API if credentials configured, otherwise zero-account public Auto-CC).
    from resources.lib.modules.family_filter_subtitles import retrieve, retrieve_public, SubtitleCancelled
    has_os_creds = all(str(control.setting(k) or '').strip() for k in (
        'family.subtitle_api_key', 'opensubsusername', 'opensubspassword'))
    lookup_err = None
    if has_os_creds:
        try:
            return retrieve(player, url, control, stream_info=stream_info)
        except SubtitleCancelled:
            raise
        except FilterError as error:
            lookup_err = str(error)
    else:
        try:
            return retrieve_public(player, url, control, stream_info=stream_info)
        except SubtitleCancelled:
            raise
        except FilterError as error:
            lookup_err = str(error)

    prompt = ((lookup_err + '\n\nChoose a local SRT/VTT file instead?') if lookup_err else
              'No automatic captions were found for this title.\nChoose a local SRT/VTT file instead?')
    if not control.dialog.yesno(HEADING, prompt, nolabel='Back to options', yeslabel='Choose local file'):
        raise BackToChooser(lookup_err or 'No closed captions available; playback was not started')

    filename = control.dialog.browseSingle(1, 'Choose matching SRT or WebVTT subtitles', 'files', '.srt|.vtt',
                                           defaultt=control.setting('family.folder'))
    if not filename:
        raise BackToChooser('No subtitles selected; playback was not started')
    local_text = read_file(filename)
    result = subtitle_mutes(local_text, words)
    result['metadata']['filename'] = os.path.basename(filename)
    result['raw_text'] = local_text
    return result


def _cleancut_choice_entry(custom_state, custom_items=None):
    """Build the CleanCut provider choice entry and whether it should be prioritized first."""
    items = custom_items if isinstance(custom_items, list) else []
    if custom_state == 'available':
        if len(items) == 1:
            item = items[0]
            ver = item.get('version_label') or item.get('edition') or 'Saved filter'
            counts = '%d skip / %d mute' % (int(item.get('skip_count') or 0), int(item.get('mute_count') or 0))
            label = 'CleanCut - %s (%s)' % (ver, counts)
        elif len(items) > 1:
            names = [it.get('version_label') or it.get('edition') or 'Version' for it in items[:3]]
            more = (' +%d' % (len(items) - 3)) if len(items) > 3 else ''
            label = 'CleanCut - %d versions available (%s%s)' % (len(items), ', '.join(names), more)
        else:
            label = 'CleanCut - load your saved filters (available)'
        return True, ('custom_server', label)
    if custom_state == 'missing':
        return False, ('custom_server_disabled', '[COLOR FF888888]CleanCut (not enabled - no saved filters for this title)[/COLOR]')
    if custom_state == 'unconfigured':
        return False, ('custom_server_disabled', '[COLOR FF888888]CleanCut (not enabled - configure CleanCut Studio URL in Settings)[/COLOR]')
    if custom_state == 'unavailable':
        return False, ('custom_server', '[COLOR FF94A3B8]CleanCut (not enabled - server unreachable; select to retry)[/COLOR]')
    return False, ('custom_server', 'CleanCut - load your saved filters')


def provider_choices(player, clean_state, video_state, audit=False, custom_state=None, custom_items=None):
    """Show known results, putting CleanCut first when available and listing it disabled otherwise."""
    if custom_state is None:
        custom_state = 'unknown' if (control.setting('family.custom_server') or '').strip() else 'unconfigured'
    cleancut_first, cleancut_entry = _cleancut_choice_entry(custom_state, custom_items)

    choices = []
    if cleancut_first:
        choices.append(cleancut_entry)
    choices.extend([('import', 'Import an EDL, VideoSkip or MCF file'),
                    ('subtitles', 'Silence words using SRT / WebVTT subtitles')])
    if player.media_type != 'episode' and control.setting('family.cleanstream') == 'true':
        if clean_state == 'available':
            choices.append(('cleanstream', 'CleanStream - review filters for this movie'))
        elif clean_state != 'missing':
            choices.append(('cleanstream', 'CleanStream - availability unknown; try lookup'))
    choices.append(('videoskip', 'VideoSkip - choose a downloaded .skp file'))
    if video_state == 'available':
        choices.append(('videoskip_online', 'VideoSkip - choose filters for this title'))
    elif video_state != 'missing':
        choices.append(('videoskip_online', 'VideoSkip - availability unknown; search or retry'))
    if not cleancut_first:
        choices.append(cleancut_entry)
    choices.append(('auto_cc', 'Auto-CC word filter (embedded CC / hash-matched subtitles)'))
    choices.append(('edit_words', 'Edit words and phrases to silence'))
    if not audit:
        choices.append(('unfiltered', 'Play without filters (this playback only - UNFILTERED)'))
    return choices


def cleancut_provider_state(player, live=True):
    """Check CleanCut Studio availability for this movie/episode (uses short-lived cache)."""
    server = (control.setting('family.custom_server') or '').strip()
    if not server:
        return 'unconfigured', []
    from resources.lib.modules.family_filter_custom import check_custom_availability
    cache_path = os.path.join(control.dataPath, 'family_filters.db')
    if live:
        try:
            xbmcvfs.mkdirs(control.dataPath)
        except Exception:
            pass
    is_episode = player.media_type == 'episode'
    season = player.season if is_episode else None
    episode = player.episode if is_episode else None
    return check_custom_availability(server, cache_path, player.media_type, player.imdb,
                                     season=season, episode=episode, live=live)


def edit_subtitle_words():
    current = control.setting('family.words') or ''
    value = control.dialog.input('Words and phrases to silence (comma-separated)', defaultt=current)
    if not value:
        return
    try:
        subtitle_vocabulary(value)
    except FilterError as error:
        control.dialog.ok(HEADING, str(error))
        return
    _save_setting('family.words', value)
    control.notification(title='Family Filters', message='Word list saved for future subtitle filtering')


def cached_provider_states(player):
    """Read the banner's recent results without blocking playback on network requests."""
    from contextlib import closing
    import hashlib
    import json
    import sqlite3
    from resources.lib.modules.family_filter_discovery import identity
    cache_path = os.path.join(control.dataPath, 'family_filters.db')
    clean_state = video_state = 'unknown'
    try:
        with closing(sqlite3.connect('file:' + cache_path + '?mode=ro', uri=True, timeout=0.2)) as conn, conn as db:
            now = time.time()
            try:
                base = (control.setting('family.server') or 'https://cleanstream.elfhosted.com').strip().rstrip('/')
                row = db.execute('SELECT fetched, state FROM filter_status WHERE url=?',
                                 (base + '/api/filters/' + str(player.imdb),)).fetchone()
                ttl = {'available': 86400, 'missing': 600, 'unavailable': 60}
                if row and row[1] in ttl and 0 <= now - row[0] < ttl[row[1]]:
                    clean_state = row[1]
            except sqlite3.Error:
                pass
            try:
                meta = player.meta if isinstance(getattr(player, 'meta', None), dict) else {}
                lookup = dict(meta, mediatype=player.media_type, imdb=player.imdb)
                key_title = 'tvshowtitle' if player.media_type == 'episode' else 'title'
                lookup[key_title] = meta.get(key_title) or player.name
                if player.media_type == 'episode':
                    lookup.update(season=episode_number(player.season), episode=episode_number(player.episode, 1))
                subject = identity(lookup)
                key = hashlib.sha256(json.dumps(subject, sort_keys=True).encode()).hexdigest()
                row = db.execute('SELECT fetched, result FROM videoskip_status WHERE key=?', (key,)).fetchone()
                if row:
                    result = json.loads(row[1])
                    ttl = 300 if result['state'] in ('unavailable', 'unchecked') or result['partial'] else 3600
                    if 0 <= now - row[0] < ttl:
                        video_state = result['state']
            except (sqlite3.Error, ValueError, TypeError, KeyError, FilterError):
                pass
    except (sqlite3.Error, ValueError):
        pass
    return clean_state, video_state


def prepare(player, url):
    """Return a reviewed session, None when disabled, or raise to cancel playback."""
    if not enabled():
        return None
    audit = {'1': 'current', '2': 'all'}.get(control.setting('family.audit_next'))
    # One attempt only, including cancellation/errors. Never persist an unfiltered
    # default that could surprise the next person starting a video.
    if audit:
        _save_setting('family.audit_next', '0')
    if player.media_type not in ('movie', 'episode'):
        raise FilterError('Open a movie or a single episode to use Family Filters')
    is_episode = player.media_type == 'episode'
    if is_episode:
        episode_number(player.season)
        episode_number(player.episode, 1)
    if player.isPlaying():
        raise FilterError('Stop the current video before starting filtered playback')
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
        raise FilterError('This beta supports HTTP(S) streams only; local/native EDL playback is not supported here')
    release = unquote(os.path.basename(urlsplit(path).path)) or '(stream has no release filename)'
    season = player.season if is_episode else None
    episode = player.episode if is_episode else None
    player_meta = getattr(player, 'meta', None)
    episode_imdb = player_meta.get('episode_imdb', '') if isinstance(player_meta, dict) else ''
    if is_episode:
        validate_identity('episode', player.imdb, season, episode, {}, release)
    control.homeWindow.clearProperty('umbrella.window_keep_alive')
    control.hide()
    preferred = {'1': 'cleanstream', '2': 'videoskip', '3': 'import', '4': 'subtitles',
                 '5': 'videoskip_online', '6': 'auto_cc', '7': 'custom_server'}.get(control.setting('family.preferred'))
    custom_state, custom_items = (cleancut_provider_state(player, live=True)
                                  if not preferred else (None, []))
    choices = provider_choices(player, *cached_provider_states(player), audit=bool(audit),
                               custom_state=custom_state, custom_items=custom_items)
    if preferred and preferred not in [key for key, _ in choices]:
        raise FilterError('The preferred provider is unavailable for this title. Choose Ask, VideoSkip or Import in Family Filters settings.')
    stream_info = None
    stream_probed = False

    def get_stream_info(provider_key=None):
        nonlocal stream_info, stream_probed
        # Only probe the video CDN URL before playback when subtitles/Auto-CC or
        # remembered-timing fingerprinting actually need it (prevents unnecessary
        # Range requests against rate-limited/single-use Debrid CDN links).
        if provider_key is not None and provider_key not in ('auto_cc', 'subtitles'):
            if control.setting('family.subtitles') != 'true' and control.setting('family.remember_timing') != 'true':
                return None
        if not stream_probed:
            stream_probed = True
            if control.setting('family.stream_probe') == 'true':
                from resources.lib.modules.family_filter_sync import probe_stream
                stream_info = probe_stream(url)
        return stream_info

    if preferred:
        return _prepare_provider(player, url, path, release, is_episode, season, episode,
                                 episode_imdb, audit, preferred, get_stream_info(preferred),
                                 stream_info_getter=lambda: get_stream_info(None))

    while True:
        selected = control.dialog.select(HEADING, [label for _, label in choices])
        if not isinstance(selected, int) or selected < 0 or selected >= len(choices):
            raise FilterError('Filtering cancelled; playback was not started')
        provider = choices[selected][0]
        if provider == 'custom_server_disabled':
            if custom_state == 'unconfigured':
                control.dialog.ok(HEADING, 'CleanCut is not enabled because no CleanCut Studio server URL is configured.\n\n'
                                           'Add your CleanCut Studio URL in Settings > Family, or choose another filter option.')
            else:
                control.dialog.ok(HEADING, 'No saved CleanCut filters were found for %s.\n\n'
                                           'Publish a version in CleanCut Studio, or choose another filter option.' % player.name)
            continue
        if provider == 'edit_words':
            edit_subtitle_words()
            continue
        if provider == 'unfiltered':
            if control.dialog.yesno(HEADING,
                    'Play %s WITHOUT family filters? Original scenes, words, and subtitles will play UNFILTERED.\n'
                    'This applies to this playback only; Family Filters stays enabled for future playbacks.' % player.name,
                    nolabel='Back to options', yeslabel='Play unfiltered'):
                control.notification(title='Family Filters',
                    message='Playing this title UNFILTERED (filters remain enabled for next time)')
                return None
            continue
        try:
            prefetched = custom_items if (provider == 'custom_server' and custom_state == 'available' and custom_items) else None
            return _prepare_provider(player, url, path, release, is_episode, season, episode,
                                     episode_imdb, audit, provider, get_stream_info(provider),
                                     prefetched_custom=prefetched,
                                     stream_info_getter=lambda: get_stream_info(None))
        except FilterError as exc:
            if control.monitor.abortRequested():
                raise
            if not isinstance(exc, BackToChooser) and 'cancelled' not in str(exc).lower():
                clean_msg = str(exc).replace('; playback was not started', '')
                control.dialog.ok(HEADING, clean_msg + '\n\nReturning to Family Filters options.')
            custom_state, custom_items = cleancut_provider_state(player, live=True)
            choices = provider_choices(player, *cached_provider_states(player), audit=bool(audit),
                                       custom_state=custom_state, custom_items=custom_items)
            continue


def _prepare_provider(player, url, path, release, is_episode, season, episode, episode_imdb, audit, provider, stream_info,
                      prefetched_custom=None, stream_info_getter=None):
    choice = 1 if provider in ('subtitles', 'auto_cc') else 0
    if provider in ('import', 'videoskip'):
        filename = control.dialog.browseSingle(1, 'Choose a filter for ' + player.name, 'files',
                                               '.skp' if provider == 'videoskip' else '.edl|.mcf|.skp',
                                               defaultt=control.setting('family.folder'))
        if not filename:
            raise BackToChooser('No filter selected; playback was not started')
        data = parse_file(read_file(filename), os.path.splitext(filename)[1])
        data['metadata']['filename'] = os.path.basename(filename)
    elif provider == 'videoskip_online':
        from resources.lib.modules.family_filter_videoskip import browse
        data = browse(player)
    elif provider == 'custom_server':
        from resources.lib.modules.family_filter_custom import browse_custom
        server = control.setting('family.custom_server')
        if prefetched_custom is not None and getattr(browse_custom, '__name__', '') == 'browse_custom':
            data = browse_custom(server, player, control, prefetched_items=prefetched_custom)
        else:
            data = browse_custom(server, player, control)
    elif provider == 'subtitles':
        data = load_subtitles(player, url, stream_info=stream_info)
    elif provider == 'auto_cc':
        data = load_auto_cc(player, url, stream_info=stream_info)
    elif provider == 'cleanstream':
        from resources.lib.modules.family_filter_provider import fetch_cleanstream
        xbmcvfs.mkdirs(control.dataPath)
        data = fetch_cleanstream(control.setting('family.server') or 'https://cleanstream.elfhosted.com',
                                 player.imdb, os.path.join(control.dataPath, 'family_filters.db'))
    else:
        raise BackToChooser('Filtering cancelled; playback was not started')
    metadata = data['metadata']
    validate_identity(player.media_type, player.imdb, season, episode, metadata,
                      metadata.get('filename', ''), episode_imdb)
    if is_episode:
        if not control.dialog.yesno(HEADING, 'Confirm this file was made for exactly ' + player.name + '.\n'
                'Selected filter: ' + metadata.get('filename', 'Not supplied') + '\n'
                'Title/edition cannot be inferred from timestamps. Combined episodes and next-episode autoplay are not supported.'):
            raise BackToChooser('Episode identity was not confirmed; playback was not started')
    if provider == 'custom_server':
        # CleanCut versions are already curated per viewer profile in CleanCut Studio;
        # honor every enabled segment in the chosen version instead of dropping scenes
        # via unrelated global Kodi category sliders (e.g. fear=0, violence=3).
        thresholds = {key: 1 for key in CATEGORIES}
    else:
        thresholds = {key: int(control.setting('family.' + key) or '1') for key in CATEGORIES}
    if data['source'] == 'VideoSkip import':
        # VideoSkip combines sex/nudity. Either enabled category must cover it;
        # use the more inclusive threshold and disclose this in the review.
        combined = [thresholds[key] for key in ('sex', 'nudity') if thresholds[key] > 0]
        thresholds['sex'] = min(combined) if combined else 0
    padding = float(control.setting('family.padding') or '1')
    mute = control.setting('family.mute') == 'true'
    scene_offset = parse_offset(control.setting('family.scene_offset') or '0', 'Scene offset') if choice != 1 else 0
    subtitles = data if choice == 1 else None
    if choice != 1 and control.setting('family.subtitles') == 'true':
        subtitles = load_subtitles(player, url, stream_info=stream_info)
        validate_identity(player.media_type, player.imdb, season, episode, subtitles['metadata'],
                          subtitles['metadata'].get('filename', ''), episode_imdb)
        if is_episode and not control.dialog.yesno(HEADING,
                'Confirm these additional subtitles belong to exactly ' + player.name + ':\n' +
                subtitles['metadata'].get('filename', 'Not supplied')):
            raise FilterError('Subtitle episode identity was not confirmed')
        if not subtitles['segments']:
            control.dialog.ok(HEADING, 'No blocked words found in these subtitles. The selected scene filters will still apply.')
    subtitle_offset = parse_offset(control.setting('family.subtitle_offset') or '0', 'Subtitle offset') if subtitles is not None else 0
    defaults = (scene_offset, subtitle_offset)
    remember = control.setting('family.remember_timing') == 'true'
    cache_path = os.path.join(control.dataPath, 'family_filters.db')
    identity_tuple = [player.media_type, player.imdb, player.name, season, episode]
    key = timing_key(url, identity_tuple, data, subtitles)
    media_key = (timing_key(url, identity_tuple, data, subtitles, media_fingerprint=stream_info['fingerprint'])
                 if stream_info and stream_info.get('fingerprint') else None)
    anchor_key = audio_anchor_key(identity_tuple, data) if choice != 1 else None
    scene_time_map = None
    subtitle_time_map = None
    alignment_warnings = []
    saved = None
    saved_alignment = None
    if remember:
        for candidate_key in [k for k in (media_key, key) if k]:
            saved_alignment = read_alignment(cache_path, candidate_key)
            if saved_alignment:
                scene_offset = saved_alignment['scene']
                subtitle_offset = saved_alignment['subtitle']
                if choice == 1:
                    subtitle_time_map = saved_alignment.get('time_map')
                else:
                    scene_time_map = saved_alignment.get('time_map')
                saved = (scene_offset, subtitle_offset)
                break
        if saved is None:
            for candidate_key in [k for k in (media_key, key) if k]:
                saved = read_timing(cache_path, candidate_key)
                if saved:
                    scene_offset, subtitle_offset = saved
                    break
    auto_aligned_short = ''
    if saved_alignment and saved_alignment.get('status'):
        timing_status = 'Saved alignment (' + saved_alignment['status'] + ')'
    elif saved:
        timing_status = 'Saved offsets - alignment unverified'
    else:
        timing_status = 'Unchecked'

    # Automatic Smart Time Alignment for CleanCut when no verified/manual saved alignment exists yet.
    # Ignore stale unverified (0.0, 0.0) 'Unchecked' rows from earlier attempts so auto-align can succeed!
    has_real_saved = bool(
        (saved_alignment and (
            saved_alignment.get('time_map') is not None
            or saved_alignment.get('scene') not in (None, 0, 0.0)
            or saved_alignment.get('subtitle') not in (None, 0, 0.0)
            or saved_alignment.get('status') not in ('', None, 'Unchecked')
        ))
        or (saved is not None and saved != (0.0, 0.0))
    )
    auto_target_srt = None
    auto_target_srt_partial = False
    if (provider == 'custom_server' and not has_real_saved
            and not metadata.get('_cleancut_open_timing')):
        auto_result, stream_info = auto_align_cleancut(
            player, url, data, stream_info=stream_info, stream_info_getter=stream_info_getter)
        if stream_info and stream_info.get('fingerprint') and not media_key:
            media_key = timing_key(url, identity_tuple, data, subtitles, media_fingerprint=stream_info['fingerprint'])
        if auto_result:
            scene_time_map = auto_result['time_map']
            scene_offset = 0.0
            timing_status = auto_result['summary']
            auto_aligned_short = auto_result['short_summary']
            auto_target_srt = auto_result.get('target_srt')
            auto_target_srt_partial = bool(auto_result.get('target_srt_partial'))
            alignment_warnings = [
                'WARNING - UNREVIEWED EXTRA FOOTAGE: ~%.0fs added in your stream near %s-%s not in filter edition.' %
                (delta, clock(g_start), clock(g_end))
                for g_start, g_end, delta in auto_result.get('unreviewed_gaps', [])
            ]
    cleancut_cc_cache = {'fetched': False, 'srt': None, 'tmap': None, 'offset': 0.0, 'label': '', 'stream_locked': False}

    manual_adjusted = False
    open_timing_now = bool(provider == 'custom_server' and metadata.get('_cleancut_open_timing'))
    cleancut_reviewed = bool(provider == 'custom_server' and metadata.get('_cleancut_reviewed'))
    cleancut_mute_padding = min(padding, 0.30) if provider == 'custom_server' else None
    while True:
        offset = subtitle_offset if choice == 1 else scene_offset
        active_map = subtitle_time_map if choice == 1 else scene_time_map
        timeline = compile_timeline(data, {'language': 1} if choice == 1 else thresholds,
                                    offset, padding, True if choice == 1 else mute, allow_empty=bool(audit),
                                    time_map=active_map, mute_padding=cleancut_mute_padding)
        if choice != 1 and subtitles is not None and subtitles['segments']:
            # Explicit word matches always silence, independent of scene-category settings.
            subtitle_timeline = compile_timeline(subtitles, offset=subtitle_offset, padding=padding, mute=True,
                                                 time_map=subtitle_time_map)
            timeline = merge_timelines(timeline, subtitle_timeline)
        rows = audit_rows(data, {'language': 1} if choice == 1 else thresholds,
                          offset, padding, True if choice == 1 else mute, time_map=active_map)
        if choice != 1 and subtitles is not None:
            rows.extend(audit_rows(subtitles, offset=subtitle_offset, padding=padding, mute=True,
                                   time_map=subtitle_time_map))
        if audit and not rows:
            raise FilterError('There are no supplied markers to audit')
        summary = [player.name, 'Selected stream: ' + release, 'Source: ' + data['source'],
                   'Filter title: ' + str(metadata.get('title', 'Not supplied')),
                   'Filter edition: ' + str(metadata.get('edition', 'Not supplied')),
                   'Author: ' + str(metadata.get('author', 'Not supplied')),
                   'Coverage notes: ' + str(metadata.get('description') or metadata.get('notes') or 'Not supplied'),
                   'Timing status: ' + timing_status]
        if stream_info:
            probe_parts = [stream_info.get('container', 'stream').upper()]
            if stream_info.get('fps'):
                probe_parts.append('%.3f fps' % stream_info['fps'])
            if stream_info.get('duration'):
                probe_parts.append('Duration ' + clock(stream_info['duration']))
            if stream_info.get('moviehash'):
                probe_parts.append('Hash ' + stream_info['moviehash'][:8] + '...')
            summary.append('Stream probe: ' + ' | '.join(probe_parts))
        if active_map:
            if active_map.get('mode') == 'affine':
                summary.append('Time warp: affine scale=%.6f, base offset=%+.2fs' % (
                    active_map.get('scale', 1.0), active_map.get('offset', 0.0)))
            elif active_map.get('mode') == 'piecewise':
                summary.append('Time warp: piecewise across %d dialogue knots (base scale=%.6f)' % (
                    len(active_map.get('anchors') or []), active_map.get('scale', 1.0)))
        for warning in alignment_warnings:
            summary.append(warning)
        summary.extend([
                   'Categories represented: ' + ', '.join(sorted({row['category'] for row in data['segments']})),
                   'Category presence is not proof of complete coverage.',
                   'Padding: %.2fs' % padding,
                   'Edition and timestamp accuracy are not automatically verified.',
                   ('PARENT AUDIT: all content plays UNFILTERED. Ranges below are predictions only.' if audit else
                    'All listed ranges below will be applied. Muted ranges also hide subtitles.')])
        if audit:
            summary += ['Audit view: ' + audit, '%d supplied markers; no new content detection.' % len(rows),
                        'Current settings are snapshotted for this playback. Disabled categories remain visible in All marked content.',
                        'Next/Previous jumps to 3 seconds before an interval. Back stops playback.',
                        'Auditing does not certify timing or coverage and does not save approved timing.']
        if choice != 1:
            summary.append('Scene offset: %+.2fs' % scene_offset)
        if metadata.get('source_offsets'):
            summary.append('VideoSkip reference offsets (NOT automatically applied): ' + dumps(metadata['source_offsets'], sort_keys=True))
        if data['source'] == 'VideoSkip import':
            summary.append('VideoSkip combines sex/nudity: the more inclusive enabled threshold is used for both.')
            summary.append('VideoSkip blur instructions are converted to full scene skips when their category is selected.')
        if metadata.get('reference'):
            summary.append('Reference landmark: %s (%.3fs) - %s' % (
                clock(metadata['reference']['time']), metadata['reference']['time'], metadata['reference']['description']))
        sanitized_cc = None
        cc_mode = {'1': 'hide', '2': 'mask'}.get(control.setting('family.cc_mode'))
        if cc_mode and subtitles is not None and subtitles.get('raw_text'):
            try:
                sanitized = sanitize_subtitles(subtitles['raw_text'], control.setting('family.words'),
                                               mode=cc_mode, offset=subtitle_offset, time_map=subtitle_time_map)
                if sanitized['srt']:
                    sanitized_cc = {
                        'srt': sanitized['srt'],
                        'mode': cc_mode,
                        'hide_subtitles': (cc_mode != 'mask' or choice != 1),
                        'kept_cues': sanitized['kept_cues'],
                        'hidden_cues': sanitized['hidden_cues'],
                        'masked_cues': sanitized['masked_cues'],
                    }
            except FilterError:
                sanitized_cc = None
        elif cc_mode and provider == 'custom_server' and timeline.get('mute') and not audit:
            if not cleancut_cc_cache['fetched']:
                cleancut_cc_cache['fetched'] = True
                if auto_target_srt and not auto_target_srt_partial:
                    cleancut_cc_cache['srt'] = auto_target_srt
                    cleancut_cc_cache['tmap'] = None
                    cleancut_cc_cache['offset'] = 0.0
                    cleancut_cc_cache['label'] = 'Matched stream captions'
                    cleancut_cc_cache['stream_locked'] = True
                else:
                    try:
                        from resources.lib.modules.family_filter_subtitles import fetch_canonical_cc_srt
                        from resources.lib.modules.family_filter_sync import align_subtitles
                        cand_srt, cand_lbl = fetch_canonical_cc_srt(
                            player, url, control, stream_info=stream_info)
                        # If we sampled exact embedded MKV cues from this stream, align the full
                        # canonical SRT directly onto the stream's own MKV timeline in one hop!
                        if cand_srt and auto_target_srt and auto_target_srt_partial:
                            try:
                                rep_mkv = align_subtitles(cand_srt, auto_target_srt)
                                mkv_tmap = rep_mkv.get('time_map') or {}
                                mkv_err = float(rep_mkv.get('median_error') or 0.0)
                                if mkv_err <= 1.5:
                                    cleancut_cc_cache['srt'] = cand_srt
                                    cleancut_cc_cache['tmap'] = mkv_tmap
                                    cleancut_cc_cache['offset'] = 0.0
                                    cleancut_cc_cache['label'] = cand_lbl or 'Stream-aligned captions'
                                    cleancut_cc_cache['stream_locked'] = True
                            except Exception:
                                pass
                        if not cleancut_cc_cache['srt']:
                            anchor_srt = metadata.get('_cleancut_anchor_srt')
                            if not anchor_srt and callable(metadata.get('_anchor_fetcher')):
                                try:
                                    anchor_srt = metadata['_anchor_fetcher']()
                                except Exception:
                                    anchor_srt = None
                            if cand_srt and anchor_srt and '-->' in anchor_srt:
                                rep = align_subtitles(cand_srt, anchor_srt)
                                ctmap = rep.get('time_map') or {}
                                cscale = float(ctmap.get('scale') or 1.0)
                                cerr = float(rep.get('median_error') or 0.0)
                                if abs(cscale - 1.0) <= 0.006 and cerr <= 1.5:
                                    cleancut_cc_cache['srt'] = cand_srt
                                    cleancut_cc_cache['tmap'] = ctmap
                                    cleancut_cc_cache['offset'] = 0.0
                                    cleancut_cc_cache['label'] = cand_lbl or 'Canonical captions'
                                else:
                                    _family_log('CleanCut CC skipped: candidate captions did not match guide timing (scale=%.5f, err=%.2fs)' % (cscale, cerr))
                    except Exception as exc:
                        _family_log('CleanCut CC lookup skipped (%s)' % exc)
            if cleancut_cc_cache['srt']:
                try:
                    cc_tmap = cleancut_cc_cache['tmap']
                    cc_off = cleancut_cc_cache['offset']
                    # When captions came from canonical lookup (aligned to CleanCut's guide timeline),
                    # also apply any manual scene_offset or saved affine/piecewise scene_time_map.
                    if not cleancut_cc_cache.get('stream_locked'):
                        cc_off = cc_off + scene_offset
                        if scene_time_map is not None:
                            if (isinstance(cc_tmap, dict) and cc_tmap.get('mode') == 'affine'
                                    and isinstance(scene_time_map, dict) and scene_time_map.get('mode') == 'affine'):
                                s1 = float(cc_tmap.get('scale', 1.0))
                                o1 = float(cc_tmap.get('offset', 0.0))
                                s2 = float(scene_time_map.get('scale', 1.0))
                                o2 = float(scene_time_map.get('offset', 0.0))
                                cc_tmap = {'mode': 'affine', 'scale': s2 * s1, 'offset': s2 * o1 + o2}
                            else:
                                cc_tmap = scene_time_map
                    elif scene_offset:
                        cc_off = cc_off + scene_offset
                    sanitized = sanitize_subtitles(
                        cleancut_cc_cache['srt'],
                        control.setting('family.words') or '',
                        mode=cc_mode,
                        offset=cc_off,
                        time_map=cc_tmap,
                        mute_ranges=timeline['mute'],
                        match_length=True,
                    )
                    if sanitized['srt']:
                        sanitized_cc = {
                            'srt': sanitized['srt'],
                            'mode': cc_mode,
                            'hide_subtitles': False,
                            'kept_cues': sanitized['kept_cues'],
                            'hidden_cues': sanitized['hidden_cues'],
                            'masked_cues': sanitized['masked_cues'],
                            'source_label': cleancut_cc_cache['label'],
                        }
                except FilterError:
                    sanitized_cc = None
        if subtitles is not None:
            summary.append('Subtitle offset: %+.2fs' % subtitle_offset)
            submeta = subtitles['metadata']
            summary.extend(['Subtitle source: ' + subtitles['source'],
                            'Subtitle file: ' + str(submeta.get('filename', 'Not supplied')),
                            'Subtitle edition: ' + str(submeta.get('edition', 'Not supplied')),
                            'Subtitle language: ' + str(submeta.get('language', 'Not supplied'))])
            if submeta.get('embedded_cc'):
                summary.append('Closed captions: extracted directly from this stream.')
            if submeta.get('moviehash_match'):
                summary.append('Subtitle file hash: MATCHED this exact stream binary.')
            if 'cue_count' in submeta:
                summary.append('Subtitle review: %d configured terms | %d distinct matches | %d / %d cues matched.' %
                               (submeta['word_count'], submeta['matched_term_count'], len(subtitles['segments']), submeta['cue_count']))
            if sanitized_cc:
                if sanitized_cc['mode'] == 'mask':
                    summary.append('Sanitized CC track: masking blocked words with **** in %d cue(s) (%d total cues).' %
                                   (sanitized_cc['masked_cues'], sanitized_cc['kept_cues']))
                else:
                    summary.append('Sanitized CC track: blanking %d matched cue(s) (%d clean cues kept).' %
                                   (sanitized_cc['hidden_cues'], sanitized_cc['kept_cues']))
            summary.append('Subtitle word filtering silences whole caption intervals. Missing or mistimed captions can miss spoken words.')
        if 'unverified' in metadata:
            summary.append('Provider marks %s segments unverified.' % metadata['unverified'])
        for action, ranges in timeline.items():
            for start, end in ranges:
                labels = []
                for row in rows:
                    if row.get('action') == action and row['start'] < end and row['end'] > start:
                        lbl = str(row.get('label') or '').strip()
                        if lbl and lbl != 'No detailed reason supplied' and lbl not in labels:
                            labels.append(lbl)
                detail = ''
                if labels:
                    shown = '; '.join(labels[:2])
                    if len(labels) > 2:
                        shown += ' (+%d more)' % (len(labels) - 2)
                    detail = '  |  ' + shown[:140]
                summary.append('%s %s - %s (%.3f - %.3f seconds)%s' % (
                    action.upper(), clock(start), clock(end), start, end, detail))
        if open_timing_now:
            open_timing_now = False
            decision = 2
        elif cleancut_reviewed and not audit and not manual_adjusted:
            # User already reviewed CleanCut's split-pane details and clicked Watch.
            # Skip redundant textviewer & generic confirmation unless extra footage was detected.
            if alignment_warnings:
                decision = control.dialog.yesnocustom(
                    'CleanCut - Edition difference detected',
                    '\n'.join(alignment_warnings) + '\n\nStart playback with auto-aligned CleanCut filters anyway?',
                    customlabel='Adjust timing', nolabel='Cancel', yeslabel='Play anyway')
            else:
                decision = 1
                toast_msg = (
                    ('Auto-aligned (%s)' % auto_aligned_short)
                    if auto_aligned_short else
                    ('Saved timing applied' if (saved_alignment or saved) else
                     'Ready · %d skips / %d mutes' % (len(timeline['skip']), len(timeline['mute'])))
                )
                try:
                    control.notification(title='CleanCut', message=toast_msg)
                except Exception:
                    pass
        else:
            control.dialog.textviewer('Review family filters', '\n'.join(summary))
            decision = control.dialog.yesnocustom(HEADING,
                ('PARENT AUDIT — UNFILTERED: scenes and words WILL play, including content your settings would block. '
                 'For an adult without children watching. Banners predict filtering; they do not protect playback. Start this one audit?' if audit else
                 'Use these filters for this release? Confirm their timing against your video. '
                 'This beta can briefly expose content during startup or seeking and is not a guaranteed child-safety control.'),
                customlabel='Adjust timing', nolabel='Cancel', yeslabel='Start unfiltered audit' if audit else 'Use filters')
        if decision == 1:
            alignment = dict(reference=metadata.get('reference'), cache_path=cache_path, key=key, media_key=media_key,
                             scene_offset=scene_offset, subtitle_offset=subtitle_offset, data=data, padding=padding,
                             time_map=active_map)
            if audit:
                return SwitchableSession(player, timeline, path, rows, audit, alignment, '\n'.join(summary),
                                         sanitized_cc=sanitized_cc)
            should_persist = remember and (
                provider != 'custom_server'
                or active_map is not None
                or manual_adjusted
                or scene_offset != 0.0
                or subtitle_offset != 0.0
            )
            if should_persist:
                xbmcvfs.mkdirs(control.dataPath)
                saved_ok = save_timing(cache_path, key, scene_offset, subtitle_offset)
                if media_key:
                    save_alignment(cache_path, media_key, scene_offset, subtitle_offset, active_map, timing_status)
                if active_map:
                    save_alignment(cache_path, key, scene_offset, subtitle_offset, active_map, timing_status)
                if not saved_ok:
                    control.dialog.ok(HEADING, 'Filters are ready, but timing could not be saved. It will need checking again next time.')
            return SwitchableSession(player, timeline, path, rows, None, alignment, '\n'.join(summary),
                                     sanitized_cc=sanitized_cc)
        if decision != 2:
            raise BackToChooser('Filter review cancelled; playback was not started')
        # Never overwrite global defaults. Re-review every adjusted timeline.
        manual_adjusted = True
        try:
            has_sub_text = bool(subtitles is not None and subtitles.get('raw_text'))
            show_tools = bool(metadata.get('reference') or saved or scene_time_map or subtitle_time_map or choice != 1 or
                              (has_sub_text and _audio_sync_configured()))
            if show_tools:
                if stream_info is None and callable(stream_info_getter):
                    stream_info = stream_info_getter()
                tool_actions = [('manual', 'Enter offsets manually')]
                if metadata.get('reference'):
                    tool_actions.append(('reference', 'View reference and calculate offset / FPS from measured landmark(s)'))
                if saved or scene_time_map or subtitle_time_map:
                    tool_actions.append(('forget', 'Forget saved timing / alignment and use defaults'))
                if choice != 1:
                    tool_actions.append(('sub_align', 'Align filter across versions using subtitles (offset + FPS + cut check)'))
                    fps_hint = (' (stream: %.3f fps)' % stream_info['fps']) if (stream_info and stream_info.get('fps')) else ''
                    tool_actions.append(('fps', 'Apply framerate conversion (23.976 / 24 / 25 fps)' + fps_hint))
                    tool_actions.append(('audio_align', 'Audio-sync filter (match or capture audio fingerprint)'))
                if has_sub_text:
                    tool_actions.append(('sub_audio_sync', 'Auto-sync subtitles to stream audio (speech VAD)'))
                action = control.dialog.select('Timing tools', [label for _, label in tool_actions])
                if not isinstance(action, int) or action < 0 or action >= len(tool_actions):
                    raise FilterError('Timing adjustment cancelled')
                chosen = tool_actions[action][0]
                if chosen == 'reference':
                    result = align_reference(metadata['reference'])
                    if isinstance(result, tuple):
                        scene_offset, scene_time_map, timing_status = result
                    else:
                        scene_offset = result
                        scene_time_map = None
                        timing_status = 'Manually aligned reference - not full-video verification'
                    alignment_warnings = []
                    continue
                if chosen == 'forget':
                    if not forget_timing(cache_path, key):
                        raise FilterError('Could not forget the saved timing')
                    forget_alignment(cache_path, key)
                    if media_key:
                        forget_timing(cache_path, media_key)
                        forget_alignment(cache_path, media_key)
                    scene_offset, subtitle_offset = defaults
                    scene_time_map = None
                    subtitle_time_map = None
                    alignment_warnings = []
                    saved, saved_alignment, remember = None, None, False
                    timing_status = 'Unchecked'
                    continue
                if chosen == 'sub_align':
                    existing_srt = subtitles.get('raw_text') if isinstance(subtitles, dict) else None
                    anchor_fetcher = metadata.get('_anchor_fetcher')
                    src_hint = anchor_fetcher() if callable(anchor_fetcher) else None
                    report = align_filter_with_subtitles(
                        player, url, stream_info=stream_info,
                        existing_target_srt=existing_srt, source_srt_hint=src_hint)
                    scene_time_map = report['time_map']
                    scene_offset = 0.0
                    timing_status = report['summary']
                    alignment_warnings = [
                        'WARNING - UNREVIEWED EXTRA FOOTAGE: ~%.0fs added in your stream near %s-%s not in filter edition.' %
                        (delta, clock(g_start), clock(g_end))
                        for g_start, g_end, delta in report.get('unreviewed_gaps', [])
                    ]
                    continue
                if chosen == 'fps':
                    scene_time_map, timing_status = choose_fps_conversion(stream_info)
                    alignment_warnings = []
                    continue
                if chosen == 'audio_align':
                    kind, report = audio_anchor_align_or_capture(url, data, cache_path, anchor_key, stream_info=stream_info)
                    if kind == 'align' and report:
                        scene_time_map = report['time_map']
                        scene_offset = 0.0
                        timing_status = report['summary']
                        alignment_warnings = [
                            'WARNING - UNREVIEWED EXTRA FOOTAGE: ~%.0fs added in your stream near %s-%s not in reference recording.' %
                            (delta, clock(g_start), clock(g_end))
                            for g_start, g_end, delta in report.get('unreviewed_gaps', [])
                        ]
                    continue
                if chosen == 'sub_audio_sync':
                    report = audio_sync_subtitles(url, subtitles['raw_text'])
                    subtitle_time_map = report.get('time_map')
                    subtitle_offset = 0.0 if subtitle_time_map else report['offset']
                    timing_status = report['summary']
                    continue
            if choice != 1:
                scene_offset = adjust_offset('Scene offset', scene_offset)
            if subtitles is not None and subtitles['segments']:
                subtitle_offset = adjust_offset('Subtitle offset', subtitle_offset)
            timing_status = 'Manually entered offsets - alignment unverified'
        except FilterError as exc:
            if control.monitor.abortRequested():
                raise
            if 'cancelled' not in str(exc).lower():
                control.dialog.ok(HEADING, str(exc))
            continue


_LANG_ALIASES = {
    'en': ('en', 'eng', 'english'),
    'es': ('es', 'spa', 'esp', 'spanish'),
    'fr': ('fr', 'fra', 'fre', 'french'),
    'de': ('de', 'deu', 'ger', 'german'),
    'it': ('it', 'ita', 'italian'),
    'pt': ('pt', 'por', 'portuguese'),
    'nl': ('nl', 'nld', 'dut', 'dutch'),
    'pl': ('pl', 'pol', 'polish'),
    'ru': ('ru', 'rus', 'russian'),
    'ja': ('ja', 'jpn', 'japanese'),
    'ko': ('ko', 'kor', 'korean'),
    'zh': ('zh', 'zho', 'chi', 'chinese'),
}
_COMMENTARY_TRACK_RE = re.compile(r'(?i)\b(?:commentary|director|descriptive|narration|audio\s*desc|visual\s*desc|ad)\b')
_FORCED_TRACK_RE = re.compile(r'(?i)\b(?:forced|signs|songs)\b')


def _preferred_lang_set(language=None):
    raw = str(language or control.setting('family.subtitle_language') or 'en').strip().lower()
    base = raw.split('-', 1)[0].split('_', 1)[0] or 'en'
    return base, set(_LANG_ALIASES.get(base, (base,)))


def _track_matches_lang(track, wanted):
    if not isinstance(track, dict):
        return False
    lang = str(track.get('language') or '').strip().lower()
    if lang:
        base = lang.split('-', 1)[0].split('_', 1)[0]
        if lang in wanted or base in wanted:
            return True
    name = str(track.get('name') or '').strip().lower()
    if name:
        tokens = set(re.findall(r'[a-z]{2,}', name))
        if tokens & wanted:
            return True
    return False


def ensure_preferred_tracks(player, language=None, has_sanitized_cc=False):
    """Automatically ensure the preferred language (default English) audio and subtitle tracks are active.

    Skips commentary/descriptive tracks when main audio is available, and never replaces an
    attached sanitized CleanCut/Auto-CC subtitle track with an uncensored embedded track.
    """
    base_lang, wanted = _preferred_lang_set(language)
    audio_switched = False
    try:
        active_resp = loads(xbmc.executeJSONRPC(dumps({
            'jsonrpc': '2.0', 'id': 1, 'method': 'Player.GetActivePlayers',
        })))
        players = active_resp.get('result') or []
        video_player = next((p for p in players if p.get('type') == 'video'), players[0] if players else None)
        playerid = int(video_player['playerid']) if isinstance(video_player, dict) and 'playerid' in video_player else 1
        props_resp = loads(xbmc.executeJSONRPC(dumps({
            'jsonrpc': '2.0', 'id': 2, 'method': 'Player.GetProperties',
            'params': {
                'playerid': playerid,
                'properties': ['audiostreams', 'currentaudiostream', 'subtitles', 'currentsubtitle', 'subtitleenabled'],
            },
        })))
        props = props_resp.get('result') if isinstance(props_resp, dict) else None
        if not isinstance(props, dict):
            if has_sanitized_cc:
                try:
                    player.showSubtitles(True)
                except Exception:
                    pass
            return
    except Exception:
        if has_sanitized_cc:
            try:
                player.showSubtitles(True)
            except Exception:
                pass
        return

    # 1. Select preferred language main audio track FIRST (default: English)
    try:
        audiostreams = props.get('audiostreams') or []
        cur_audio = props.get('currentaudiostream') or {}
        cur_ok = (_track_matches_lang(cur_audio, wanted)
                  and not _COMMENTARY_TRACK_RE.search(str(cur_audio.get('name') or '')))
        if not cur_ok and audiostreams:
            candidates = [a for a in audiostreams if _track_matches_lang(a, wanted)]
            if candidates:
                candidates.sort(key=lambda a: (
                    1 if _COMMENTARY_TRACK_RE.search(str(a.get('name') or '')) else 0,
                    0 if a.get('isoriginal') else 1,
                    0 if a.get('isdefault') else 1,
                    int(a.get('index', 999)),
                ))
                best = candidates[0]
                best_idx = int(best.get('index', 0))
                if cur_audio.get('index') != best_idx:
                    player.setAudioStream(best_idx)
                    audio_switched = True
                    _family_log('Auto-selected %s audio track #%d (%s)' % (
                        base_lang, best_idx, str(best.get('name') or best.get('language') or '')))
    except Exception:
        pass

    # 2. Select/enable preferred language subtitles AFTER audio stream switch so Kodi's
    #    stream reload never leaves our sanitized external CC track toggled off!
    if has_sanitized_cc:
        try:
            if audio_switched:
                time.sleep(0.15)
            player.showSubtitles(True)
        except Exception:
            pass
        return
    try:
        subtitles = props.get('subtitles') or []
        cur_sub = props.get('currentsubtitle') or {}
        cur_sub_ok = (
            _track_matches_lang(cur_sub, wanted)
            and not bool(cur_sub.get('isforced'))
            and not _FORCED_TRACK_RE.search(str(cur_sub.get('name') or ''))
            and not _COMMENTARY_TRACK_RE.search(str(cur_sub.get('name') or ''))
        )
        if cur_sub_ok:
            if not props.get('subtitleenabled'):
                player.showSubtitles(True)
                _family_log('Auto-enabled %s subtitle track #%d (%s)' % (
                    base_lang, int(cur_sub.get('index', 0)), str(cur_sub.get('name') or cur_sub.get('language') or '')))
        elif subtitles:
            sub_cands = [s for s in subtitles if _track_matches_lang(s, wanted)]
            if sub_cands:
                sub_cands.sort(key=lambda s: (
                    1 if _COMMENTARY_TRACK_RE.search(str(s.get('name') or '')) else 0,
                    1 if (bool(s.get('isforced')) or _FORCED_TRACK_RE.search(str(s.get('name') or ''))) else 0,
                    0 if s.get('isdefault') else 1,
                    int(s.get('index', 999)),
                ))
                best_sub = sub_cands[0]
                best_sub_idx = int(best_sub.get('index', 0))
                if cur_sub.get('index') != best_sub_idx:
                    player.setSubtitleStream(best_sub_idx)
                player.showSubtitles(True)
                _family_log('Auto-selected %s subtitle track #%d (%s)' % (
                    base_lang, best_sub_idx, str(best_sub.get('name') or best_sub.get('language') or '')))
    except Exception:
        pass


class Backend:
    def __init__(self, player):
        self.player = player

    def seek(self, seconds):
        _family_log('SKIP seek -> %s (%.2fs)' % (clock(seconds), float(seconds)))
        self.player.seekTime(seconds)

    def stop(self):
        self.player.stop()

    def muted(self):
        response = loads(xbmc.executeJSONRPC(dumps({'jsonrpc': '2.0', 'id': 1,
            'method': 'Application.GetProperties', 'params': {'properties': ['muted']}})))
        return response['result']['muted']

    def set_muted(self, muted):
        # An explicit boolean avoids toggling a user's pre-existing mute state.
        _family_log('MUTE %s' % ('ON' if muted else 'OFF'))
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
    def __init__(self, player, timeline, expected_path, engine=None, review_text='', sanitized_cc=None):
        self.player, self.timeline, self.expected_path = player, timeline, expected_path
        self.sanitized_cc = sanitized_cc
        self._cc_path = None
        self._cc_attached = False
        self.engine = engine if engine is not None else PlaybackFilter(timeline, Backend(player))
        self.token = uuid.uuid4().hex
        self.lock, self.done = RLock(), Event()
        self.thread = None
        self.path = None
        self.controls = PlaybackControls(self, review_text) if engine is None else None

    def _attach_sanitized_cc(self):
        """Write and load the sanitized temporary SRT so uncensored words never flash on screen."""
        if not self.sanitized_cc or not self.sanitized_cc.get('srt'):
            return False
        if not self._cc_path:
            path = 'special://temp/umbrella-family-cc-%s.srt' % self.token
            handle = xbmcvfs.File(path, 'w')
            try:
                handle.write(self.sanitized_cc['srt'].encode('utf-8'))
            finally:
                handle.close()
            self._cc_path = path
        try:
            self.player.setSubtitles(self._cc_path)
            try:
                self.player.showSubtitles(True)
            except Exception:
                pass
            self._cc_attached = True
            if isinstance(self.engine, PlaybackFilter):
                self.engine.hide_subtitles = bool(self.sanitized_cc.get('hide_subtitles', True))
            _family_log('Sanitized CC attached (mode=%s, masked=%d, hidden=%d, cues=%d, hide_during_mute=%s)' % (
                self.sanitized_cc.get('mode', '?'),
                int(self.sanitized_cc.get('masked_cues') or 0),
                int(self.sanitized_cc.get('hidden_cues') or 0),
                int(self.sanitized_cc.get('kept_cues') or 0),
                bool(self.sanitized_cc.get('hide_subtitles', True)),
            ))
            return True
        except Exception:
            self._cc_attached = False
            if isinstance(self.engine, PlaybackFilter):
                self.engine.hide_subtitles = True
            return False

    def _cleanup_sanitized_cc(self):
        if self._cc_path:
            try:
                xbmcvfs.delete(self._cc_path)
            except Exception:
                pass
            self._cc_path = None
            self._cc_attached = False

    def safe_resume(self, position):
        return skip_target(self.timeline, float(position)) or position

    def start(self):
        with self.lock:
            if self.thread or self.done.is_set():
                return
            self.path = self.player.getPlayingFile()
            if self.path.split('|', 1)[0] != self.expected_path:
                raise FilterError('Player stream identity changed; filters could not be attached')
            if isinstance(self.engine, PlaybackFilter):
                self._attach_sanitized_cc()
            ensure_preferred_tracks(self.player, has_sanitized_cc=self._cc_attached)
            skips = self.timeline.get('skip') or []
            mutes = self.timeline.get('mute') or []
            first_skip = ('%s-%s' % (clock(skips[0][0]), clock(skips[0][1]))) if skips else 'none'
            first_mute = ('%s-%s' % (clock(mutes[0][0]), clock(mutes[0][1]))) if mutes else 'none'
            _family_log('Session started (mode=%s, skips=%d [first %s], mutes=%d [first %s])' % (
                getattr(self, 'mode', 'filtered'), len(skips), first_skip, len(mutes), first_mute))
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
                    position, duration, now = self.player.getTime(), self.player.getTotalTime(), time.monotonic()
                    self.engine.tick(position, duration, now)
                    if self.controls:
                        self.controls.tick(position, now)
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
            if self.controls:
                self.controls.close()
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
            self._cleanup_sanitized_cc()
        if self.thread and self.thread is not current_thread():
            self.thread.join(1)


class PlaybackControls:
    """Optional OSD companion. Hiding/failing UI never disables filtering."""
    def __init__(self, session, review_text):
        self.session, self.review_text = session, review_text
        self.window = None
        self.osd_visible = False
        self.disabled = False
        self.opened_at = 0
        self.native_until = 0
        self.pending_seek = None
        self.hint_shown = False
        self.last_state = None
        self.last_markers = None

        rows = [dict(start=start, end=end, action=action)
                for action, ranges in session.timeline.items() for start, end in ranges]
        self.navigation = AuditModel(rows, session.timeline, 'current')

    def _close_window(self):
        if self.window:
            self.window.close()
            self.window = None
        self.last_state = None
        self.last_markers = None

    def close(self):
        self._close_window()
        if control.homeWindow.getProperty(CONTROLS_READY) == self.session.token:
            control.homeWindow.clearProperty(CONTROLS_READY)
        if control.homeWindow.getProperty(CONTROLS_REQUEST) == self.session.token:
            control.homeWindow.clearProperty(CONTROLS_REQUEST)

    def tick(self, position=None, now=None):
        if self.disabled:
            return
        try:
            if now is None:
                now = time.monotonic()
            family_skin = xbmc.getSkinDir() == FAMILY_SKIN
            if control.homeWindow.getProperty(CONTROLS_READY) != self.session.token:
                control.homeWindow.setProperty(CONTROLS_READY, self.session.token)
            request = control.homeWindow.getProperty(CONTROLS_REQUEST)
            if request:
                control.homeWindow.clearProperty(CONTROLS_REQUEST)
            if not self.hint_shown:
                self.hint_shown = True
                try:
                    control.notification(title='Family Filters', message=('Open player controls and select the Family icon' if family_skin else 'Open player controls (usually OK / Select) for Family controls'))
                except Exception:
                    pass  # A failed hint must not disable the controls.
            visible = bool(xbmc.getCondVisibility('Window.IsVisible(videoosd)'))
            opening = visible and not self.osd_visible
            self.osd_visible = visible
            if self.window and self.window.closed.is_set():
                if self.window.failed:
                    raise FilterError('Playback controls could not open')
                self.window = None
                self.last_state = None
                self.last_markers = None
                return
            show_requested = request == self.session.token if family_skin else opening
            if self.window is None and show_requested and (family_skin or now >= self.native_until):
                from resources.lib.modules.family_filter_playback_ui import create_controls
                revision = getattr(self.session, 'revision', None)
                callback = self.command if revision is None else lambda action: self.command(action, revision)
                self.window = create_controls(callback)
                self.opened_at = now
                self.last_state = None
                self.last_markers = None
            if self.window:
                if not self.window.ready and now - self.opened_at > 5:
                    raise FilterError('Playback controls did not open')
                if position is None:
                    position = self.session.player.getTime()
                mode = getattr(self.session, 'mode', 'filtered')
                toggle = 'Enable filters' if mode == 'off' else 'Disable filters'
                timeline = self.session.timeline
                selected = next((action.upper() for action in ('skip', 'mute')
                    if any(start <= position < end for start, end in timeline[action])), 'No selected interval here')
                prefix = 'UNFILTERED playback  ·  ' if mode == 'off' else ''
                status = '%s%d skip / %d mute intervals  ·  %s' % (
                    prefix, len(timeline['skip']), len(timeline['mute']), selected)
                state = (mode, toggle, status)
                if state != self.last_state:
                    self.window.setProperty('family.playback.mode', mode)
                    self.window.setProperty('family.playback.toggle', toggle)
                    self.window.setProperty('family.playback.status', status)
                    self.last_state = state
                try:
                    raw_dur = self.session.player.getTotalTime()
                    dur_val = float(raw_dur) if isinstance(raw_dur, (int, float)) and raw_dur > 0 else 0.0
                except Exception:
                    dur_val = 0.0
                if dur_val > 0 and hasattr(self.window, 'setTimeline'):
                    marker_key = (id(timeline), int(dur_val), mode == 'off')
                    if marker_key != self.last_markers:
                        self.window.setTimeline(timeline, dur_val, dimmed=(mode == 'off'))
                        self.last_markers = marker_key
        except Exception:
            # Controls are supplementary; filtering must keep running even if
            # the skin/UI is unavailable. Do not open a blocking error dialog.
            self.close()
            self.disabled = True
            control.notification(title='Family Filters', message=('Playback controls unavailable; filtering remains active'
                if getattr(self.session, 'mode', 'filtered') == 'filtered' else 'Playback controls unavailable; playback is UNFILTERED'))

    def command(self, action, expected_revision=None):
        session = self.session
        if (getattr(session, 'mode', 'filtered') == 'audit' or
                (expected_revision is not None and expected_revision != session.revision)):
            return
        details = None
        try:
            if action in ('toggle_filters', 'audit') and hasattr(session, 'switch_mode'):
                session.switch_mode('audit' if action == 'audit' else ('filtered' if session.mode == 'off' else 'off'), expected_revision)
                return
            with session.lock:
                if expected_revision is not None and expected_revision != session.revision:
                    return
                if session.done.is_set() or control.homeWindow.getProperty(OWNER) != session.token:
                    return
                if not session.player.isPlayingVideo() or session.player.getPlayingFile() != session.path:
                    return
                if action == 'stop':
                    session.player.stop()
                    session.done.set()
                elif action == 'pause':
                    session.player.pause()
                elif action == 'play':
                    if xbmc.getCondVisibility('Player.Paused'):
                        session.player.pause()
                elif action in ('dismiss', 'native'):
                    self._close_window()
                    if action == 'dismiss':
                        control.execute('Dialog.Close(videoosd)')
                    else:
                        # Kodi may have timed out its underlying OSD while this
                        # panel was open. Reopen it without immediately taking
                        # focus back during the asynchronous window transition.
                        self.native_until = time.monotonic() + 1
                        self.osd_visible = True
                        control.execute('ActivateWindow(videoosd)')
                elif action == 'details':
                    details = (('FAMILY FILTERS OFF — playback is UNFILTERED.\n' if getattr(session, 'mode', 'filtered') == 'off'
                                else 'FAMILY FILTERS ON — playback continues with the reviewed filters.\n') +
                        'Timing and coverage are unverified. Settings are a snapshot for this playback.\n'
                        'To change categories or timing, stop and restart through filter review.\n'
                        'Parent Audit plays UNFILTERED content; use the separate button without children watching.\n\n' +
                        self.review_text)
                elif action in ('back', 'forward', 'next_filter'):
                    now = time.monotonic()
                    position = number(session.player.getTime(), -1)
                    if self.pending_seek and now < self.pending_seek[1]:
                        position = self.pending_seek[0]
                    raw_duration = session.player.getTotalTime()
                    if not raw_duration or raw_duration <= 0:
                        return
                    duration = number(raw_duration, 0.001)
                    if action == 'next_filter':
                        target = self.navigation.navigate(1, position)
                        if target is None:
                            control.notification(title='Family Filters', message='No later selected interval')
                            return
                    else:
                        self.navigation.navigation = None
                        target = max(0, min(duration - 0.1, position + (-10 if action == 'back' else 30)))
                    # Never deliberately land inside an interval selected to skip.
                    target = session.safe_resume(target)
                    if target >= duration:
                        session.player.stop()
                        session.done.set()
                    else:
                        session.player.seekTime(target)
                        self.pending_seek = (target, now + 2)
            if details is not None:
                control.dialog.textviewer('Family Filters - review / timing', details)
        except Exception:
            # Do not change the filter engine or global mute state on UI errors.
            self.close()


class AuditController:
    def __init__(self, rows, timeline, mode):
        self.model = AuditModel(rows, timeline, mode)
        self.window = None
        self.command = None
        self.can_align = False
        self.can_mark = False
        self.alignment_status = ''
        self.last_banner = None
        self.last_markers = None

    def tick(self, position, duration, now):
        self.model.tick(position, duration, now)
        if self.window is None:
            from resources.lib.modules.family_filter_audit_ui import create_overlay
            self.window = create_overlay(self.command)
            self.last_markers = None
        if not self.window.ready:
            if now - self.model.started_at > 5:
                raise FilterError('Parent audit overlay did not open')
        elif not xbmc.getCondVisibility('Window.IsVisible(%d)' % self.window.window_id):
            raise FilterError('Parent audit overlay closed')
        heading = 'PARENT AUDIT - UNFILTERED | %s | Timing / coverage unverified' % (
            'All marked content' if self.model.mode == 'all' else 'Current settings')
        if self.alignment_status:
            heading = 'TIMING SETUP - UNFILTERED | ' + self.alignment_status
        text = self.model.banner()
        active = bool(self.model.active())
        banner = (heading, text, active)
        if banner != self.last_banner:
            self.window.setProperty('family.audit.can_align', 'true' if self.can_align else '')
            self.window.setProperty('family.audit.can_mark', 'true' if self.can_mark else '')
            self.window.setProperty('family.audit.heading', heading)
            self.window.setProperty('family.audit.text', text)
            self.window.setProperty('family.audit.active', 'true' if active else '')
            self.last_banner = banner
        if isinstance(duration, (int, float)) and duration > 0 and hasattr(self.window, 'setTimeline'):
            marker_key = (self.model.mode, int(duration))
            if marker_key != self.last_markers:
                if self.model.mode == 'all':
                    audit_tl = {'skip': [], 'mute': []}
                    for row in self.model.rows:
                        act = 'mute' if (row.get('action') or row.get('original_action')) == 'mute' else 'skip'
                        audit_tl[act].append((row['start'], row['end']))
                else:
                    audit_tl = self.model.timeline
                self.window.setTimeline(audit_tl, float(duration), dimmed=False)
                self.last_markers = marker_key

    def close(self):
        if self.window is not None:
            self.window.close()
            self.window = None
        self.last_markers = None


class AuditSession(Session):
    def __init__(self, player, timeline, expected_path, rows, mode, alignment=None):
        super().__init__(player, timeline, expected_path, AuditController(rows, timeline, mode))
        self.engine.command = self.command
        self.pending_seek = None
        self.alignment = alignment or {}
        self.engine.can_align = bool(self.alignment.get('reference', {}).get('image')) if self.alignment.get('reference') else False
        self.engine.can_mark = bool(self.alignment.get('reference')) and self.alignment['reference'].get('time') is not None
        self.aligning = False
        self.alignment_thread = None

    def safe_resume(self, position):
        # Audit must not skip a blocked interval while applying a resume bookmark.
        return position

    def close(self):
        super().close()
        # Unlike audio restoration, removing our own overlay is safe even if a
        # newer session owns playback. Never leave stale remote controls behind.
        with self.lock:
            self.engine.close()

    def command(self, action, expected_revision=None):
        details = None
        align = False
        manual = None
        try:
            with self.lock:
                if expected_revision is not None and expected_revision != getattr(self, 'revision', None):
                    return
                if self.done.is_set() or control.homeWindow.getProperty(OWNER) != self.token:
                    return
                if not self.player.isPlayingVideo() or self.player.getPlayingFile() != self.path:
                    raise FilterError('The audit stream changed')
                model = self.engine.model
                if self.aligning and action != 'stop':
                    return
                if action == 'stop':
                    self.player.stop()
                    self.done.set()
                elif action == 'pause':
                    self.player.pause()
                elif action == 'view':
                    model.toggle()
                    self.pending_seek = None
                    self.engine.alignment_status = ''
                elif action == 'play':
                    if xbmc.getCondVisibility('Player.Paused'):
                        self.player.pause()
                elif action == 'details':
                    details = model.details()
                elif action == 'align' and self.engine.can_align:
                    align = True
                elif action in ('reference', 'reference_seek', 'back_second', 'forward_second', 'mark') and self.engine.can_mark:
                    manual = action
                elif action in ('next', 'previous'):
                    self.engine.alignment_status = ''
                    now = time.monotonic()
                    position = self.player.getTime()
                    if self.pending_seek and now < self.pending_seek[1]:
                        position = self.pending_seek[0]
                    target = model.navigate(1 if action == 'next' else -1, position)
                    if target is not None:
                        self.player.seekTime(target)
                        self.pending_seek = (target, now + 2)
                    else:
                        control.notification(title='Parent audit', message='No %s marked interval in this view' % action)
            # Do not block the monitor lock while a parent reads the dialog.
            if details is not None:
                control.dialog.textviewer('Parent audit - current markers', details)
            if manual:
                self._manual_timing(manual, expected_revision)
            if align and control.dialog.yesno('Auto-align - adult setup',
                    'Search 10 seconds either side of the reference plus your current offset? '
                    'Original picture and audio WILL play. Playback stops when done. '
                    'This experimental image matcher only proposes an offset; it cannot verify the whole video. '
                    'Back/Stop cancels. Do this without children watching.'):
                with self.lock:
                    if (self.done.is_set() or self.aligning or control.homeWindow.getProperty(OWNER) != self.token
                            or control.monitor.abortRequested() or not self.player.isPlayingVideo()
                            or self.player.getPlayingFile() != self.path
                            or getattr(self, 'mode', 'audit') != 'audit'
                            or (expected_revision is not None and expected_revision != getattr(self, 'revision', None))):
                        return
                    self.aligning = True
                    self.engine.alignment_status = 'Starting bounded reference search'
                    self.alignment_thread = Thread(target=self._align)
                    self.alignment_thread.daemon = True
                    self.alignment_thread.start()
        except Exception:
            if control.homeWindow.getProperty(OWNER) == self.token:
                self.player.stop()
                self.done.set()

    def _check_manual(self, expected_revision=None):
        if (getattr(self, 'mode', 'audit') != 'audit' or
                (expected_revision is not None and expected_revision != getattr(self, 'revision', None)) or
                self.done.is_set() or control.monitor.abortRequested() or
                control.homeWindow.getProperty(OWNER) != self.token or
                not self.player.isPlayingVideo() or self.player.getPlayingFile() != self.path):
            raise FilterError('Timing setup cancelled or playback changed')

    def _manual_timing(self, action, expected_revision=None):
        """Adult-observed landmark, without frame capture or audio changes."""
        try:
            with self.lock:
                self._check_manual(expected_revision)
                reference = self.alignment['reference']
                reference_time = number(reference['time'])
                duration = number(self.player.getTotalTime(), 0.001)
                if action == 'reference':
                    if not xbmc.getCondVisibility('Player.Paused'):
                        self.player.pause()
                elif action in ('reference_seek', 'back_second', 'forward_second'):
                    position = number(self.player.getTime())
                    if action == 'reference_seek':
                        target = reference_time + self.alignment['scene_offset'] - 3
                    else:
                        if self.pending_seek and time.monotonic() < self.pending_seek[1]:
                            position = self.pending_seek[0]
                        target = position + (-1 if action == 'back_second' else 1)
                    target = max(0, min(duration - 0.1, target))
                    self.player.seekTime(target)
                    self.pending_seek = (target, time.monotonic() + 2)
                    self.engine.alignment_status = 'Seek requested: %.3fs. Pause on the matching landmark, then Mark reference.' % target
                    return
                elif action == 'mark':
                    if not xbmc.getCondVisibility('Player.Paused'):
                        raise FilterError('Pause on the matching reference first; then choose Mark reference')
                    if self.pending_seek and time.monotonic() < self.pending_seek[1]:
                        raise FilterError('Wait for the seek to settle before marking the reference')
                    actual = number(self.player.getTime(), 0, duration)
            if action == 'reference':
                from resources.lib.modules.family_filter_reference import show_reference
                show_reference(reference, 'Parent timing setup - UNFILTERED. Reference: %.3fs.\n%s\n\n'
                    'Find this exact landmark in your video. Close this preview, use Go to reference and '
                    'the one-second seek buttons, then Pause / resume to pause on the matching frame. '
                    'Mark reference proposes an offset; it does not verify synchronization. '
                    'Closing this preview does not resume playback.' %
                    (reference_time, str(reference.get('description', ''))),
                    heading='Parent Audit  ·  Reference landmark',
                    confirm_label='Back to audit', cancel_label='Close', require_confirm=False)
                return
            # A paused clock must stay stable after decoder seeks have settled.
            self.done.wait(0.25)
            with self.lock:
                self._check_manual(expected_revision)
                if (not xbmc.getCondVisibility('Player.Paused') or
                        abs(number(self.player.getTime(), 0, duration) - actual) > 0.05):
                    raise FilterError('Playback position changed; pause and mark the reference again')
                offset = alignment_offset(reference_time, actual)
                rows = audit_rows(self.alignment['data'], offset=offset, padding=self.alignment['padding'])
                if any(row['end'] > duration for row in rows):
                    raise FilterError('Proposed alignment moves filters beyond the video')
                self.player.stop()
            self.close()
            if control.homeWindow.getProperty(OWNER):
                return
            if not control.dialog.yesno('Save manually marked timing?',
                    'Reference %.3fs; your paused position %.3fs; proposed scene offset %+.3fs. '
                    'Playback has stopped. Save for this exact stream/filter and enable remembered timing? '
                    'Subtitle timing and global defaults stay unchanged. A single landmark cannot verify drift, '
                    'decoder accuracy, or different editions. Restart the same source and audit a later scene '
                    'before family use.' % (reference_time, actual, offset)):
                return
            # A new playback/session while the dialog was open invalidates this action.
            if control.homeWindow.getProperty(OWNER) or self.player.isPlaying() or control.monitor.abortRequested():
                return
            if not save_timing(self.alignment['cache_path'], self.alignment['key'], offset, self.alignment['subtitle_offset']):
                raise FilterError('Could not save the proposed timing')
            if self.alignment.get('media_key'):
                save_alignment(self.alignment['cache_path'], self.alignment['media_key'], offset,
                               self.alignment['subtitle_offset'], self.alignment.get('time_map'), 'Manually marked reference')
            _save_setting('family.remember_timing', 'true')
            control.dialog.ok('Manual timing saved', 'Restart the same source and audit the result, including a later scene. '
                              'This is a parent-selected offset, not verified synchronization.')
        except FilterError as exc:
            # Invalid marks and cancelled previews leave the audit unchanged.
            if control.homeWindow.getProperty(OWNER) in ('', self.token):
                control.dialog.ok('Manual timing not saved', str(exc))

    def _align(self):
        from resources.lib.modules.family_filter_alignment import scan
        result, failure = None, None
        def check():
            if (self.done.is_set() or control.monitor.abortRequested() or
                    control.homeWindow.getProperty(OWNER) != self.token or
                    not self.player.isPlayingVideo() or self.player.getPlayingFile() != self.path):
                raise FilterError('Alignment cancelled or playback changed')
        def wait(seconds):
            self.done.wait(seconds)
            check()
        def progress(message):
            self.engine.alignment_status = message
        try:
            result = scan(self.player, self.alignment['reference'], self.alignment['scene_offset'], check, wait,
                          xbmc.RenderCapture, lambda: xbmc.getCondVisibility('Player.Paused'), progress, expand=True)
            check()
            proposed = audit_rows(self.alignment['data'], offset=result['offset'], padding=self.alignment['padding'])
            if any(row['end'] > self.player.getTotalTime() for row in proposed):
                raise FilterError('Proposed alignment moves filters beyond the video')
        except Exception as exc:
            failure = str(exc) if isinstance(exc, FilterError) else 'Automatic alignment failed; use manual timing'
        # Never stop or alter a newer session. User cancellation produces no prompt.
        with self.lock:
            if self.done.is_set() or control.homeWindow.getProperty(OWNER) != self.token:
                return
            self.player.stop()
        self.close()
        if control.homeWindow.getProperty(OWNER):
            return
        if failure:
            control.dialog.ok('Auto-align did not find a usable match', failure + '. No timing was saved. Playback stopped.')
            return
        try:
            from resources.lib.modules.family_filter_reference import show_reference
            instructions = ('LEFT: provider reference. RIGHT: proposed matching video frame.\n'
                'Reference: %.3fs; captured candidate: %.3fs; proposed offset: %+.3fs.\n\n'
                'Inspect BOTH images. Similar frames or decoder latency can give a wrong timestamp. '
                'A single point cannot verify drift or edition changes. Continue only to review the save prompt; '
                'Back rejects this proposal. Playback has stopped.' %
                (self.alignment['reference']['time'], result['actual'], result['offset']))
            show_reference({'image': result['preview'], 'time': result['actual'], 'description': ''}, instructions,
                heading='Auto-align  ·  Compare reference and candidate',
                confirm_label='Continue to save', cancel_label='Reject')
            if not control.dialog.yesno('Save proposed timing?',
                    'Save scene offset %+.3fs for this exact stream/filter and enable remembered timing? '
                    'Subtitle timing stays unchanged. Restart the same source and audit the result, including a later scene. '
                    'This is an adult-accepted candidate, NOT verified synchronization.' % result['offset']):
                return
            if control.homeWindow.getProperty(OWNER) or self.player.isPlaying() or control.monitor.abortRequested():
                return
            if not save_timing(self.alignment['cache_path'], self.alignment['key'], result['offset'], self.alignment['subtitle_offset']):
                raise FilterError('Could not save the proposed timing')
            if self.alignment.get('media_key'):
                save_alignment(self.alignment['cache_path'], self.alignment['media_key'], result['offset'],
                               self.alignment['subtitle_offset'], self.alignment.get('time_map'), 'Auto-aligned reference')
            _save_setting('family.remember_timing', 'true')
            control.dialog.ok('Timing proposal saved', 'Restart the same source and review/audit before family use. '
                              'A changed signed stream URL will not reuse this proposal. Global timing defaults were not changed.')
        except FilterError as exc:
            control.dialog.ok('Timing proposal not saved', str(exc))


class UnfilteredEngine:
    """No filtering; the session continues to monitor identity and shutdown."""
    def tick(self, position, duration, now):
        number(position, minimum=-5)
        number(duration)

    def close(self):
        pass


class SwitchableSession(AuditSession):
    """Change controllers without replacing playback, owner, or monitoring thread."""
    def __init__(self, player, timeline, expected_path, rows, audit=None, alignment=None, review_text='', sanitized_cc=None):
        super().__init__(player, timeline, expected_path, rows, audit or 'current', alignment)
        self.sanitized_cc = sanitized_cc
        self.rows = rows
        self.mode = 'audit' if audit else 'filtered'
        self.switching = False
        self.revision = 0
        self.engine.command = lambda action: self.command(action, 0)
        self.playback_controls = PlaybackControls(self, review_text)
        if not audit:
            self.engine = PlaybackFilter(timeline, Backend(player))
            self.controls = self.playback_controls

    def safe_resume(self, position):
        return Session.safe_resume(self, position) if self.mode == 'filtered' else position

    def close(self):
        engine = self.engine
        Session.close(self)
        if isinstance(engine, AuditController):
            engine.close()

    def _seek_pending(self):
        now = time.monotonic()
        return (getattr(self.engine, 'pending', None) or
                (self.pending_seek and now < self.pending_seek[1]) or
                (self.playback_controls.pending_seek and now < self.playback_controls.pending_seek[1]))

    def _active(self):
        return (not self.done.is_set() and not control.monitor.abortRequested()
                and control.homeWindow.getProperty(OWNER) == self.token
                and self.player.isPlayingVideo() and self.player.getPlayingFile() == self.path)

    def switch_mode(self, target, expected_revision=None):
        with self.lock:
            if expected_revision is not None and expected_revision != self.revision:
                return
            if target not in ('filtered', 'off', 'audit') or target == self.mode:
                return
            if not self._active() or self.switching or self.aligning:
                return
            if target == 'filtered' and not any(self.timeline.values()):
                control.dialog.ok(HEADING, 'No intervals are selected. Stop and restart through filter review to choose filters.')
                return
            if self._seek_pending():
                control.notification(title=HEADING, message='Wait for the current filtered seek to finish, then try again')
                return
            self.switching = True
            revision = self.revision
        try:
            if target != 'filtered':
                message = ('PARENT AUDIT - UNFILTERED: original scenes, words and subtitles will play. '
                           'Use without children watching. Enter audit for this playback?' if target == 'audit' else
                           'Disable filters for this playback? Original scenes, words and subtitles will play UNFILTERED. '
                           'This does not change your default settings.')
                if not control.dialog.yesno(HEADING, message, nolabel='Keep current mode', yeslabel='Play unfiltered'):
                    return
            with self.lock:
                # Revalidate after a dialog without holding up the filter monitor.
                if not self._active() or revision != self.revision or self.aligning:
                    return
                if self._seek_pending():
                    control.notification(title=HEADING, message='A filtered seek is in progress; try switching again')
                    return
                self.engine.close()
                if self.controls:
                    self.controls.close()
                if target == 'audit':
                    engine = AuditController(self.rows, self.timeline, 'current')
                    next_revision = self.revision + 1
                    engine.command = lambda action: self.command(action, next_revision)
                    reference = self.alignment.get('reference') or {}
                    engine.can_align = bool(reference.get('image'))
                    engine.can_mark = reference.get('time') is not None
                    self.controls = None
                else:
                    engine = PlaybackFilter(self.timeline, Backend(self.player)) if target == 'filtered' else UnfilteredEngine()
                    self.controls = self.playback_controls
                    self.controls.disabled = False
                    self.controls.osd_visible = False
                    self.controls.pending_seek = None
                self.engine = engine
                self.mode = target
                self.revision += 1
                self.pending_seek = None
                if target == 'filtered':
                    self._attach_sanitized_cc()
                # Re-enabling inside a cut seeks out immediately; inside a mute silences.
                engine.tick(self.player.getTime(), self.player.getTotalTime(), time.monotonic())
                if target != 'audit':
                    control.execute('ActivateWindow(videoosd)')
                control.notification(title=HEADING, message='Filters enabled' if target == 'filtered' else
                                     ('Parent Audit - UNFILTERED' if target == 'audit' else 'Filters OFF - UNFILTERED'))
        except Exception:
            with self.lock:
                if control.homeWindow.getProperty(OWNER) == self.token:
                    self.player.stop()
                    self.done.set()
            control.dialog.ok(HEADING, 'Could not safely switch playback mode. Playback stopped; restart through filter review.')
        finally:
            with self.lock:
                self.switching = False

    def command(self, action, expected_revision=None):
        if expected_revision is not None and expected_revision != self.revision:
            return
        if self.mode != 'audit':
            return
        if action == 'enable_filters':
            self.switch_mode('filtered', expected_revision)
        else:
            super().command(action, expected_revision)
