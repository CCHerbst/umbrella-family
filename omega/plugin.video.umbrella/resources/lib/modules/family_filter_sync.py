# -*- coding: utf-8 -*-
"""Version-agnostic stream probing, framerate drift, and dialogue-anchor alignment.

Pure Python (stdlib + requests); no ffmpeg, Pillow, RenderCapture, or Kodi UI
dependency. Designed to work identically on Fire TV Stick, macOS, Linux, and
Windows before playback starts. Alignment proposals always require adult review.
"""
import bisect
from concurrent.futures import ThreadPoolExecutor
import hashlib
from html import unescape
import math
import re
import statistics
import struct
import unicodedata
from urllib.parse import parse_qsl, urlsplit
import zlib

from resources.lib.modules.family_filters import FilterError, MAX_BYTES, MAX_SECONDS, number, timestamp

HASH_CHUNK = 65536
PROBE_CHUNK = 131072
SAFE_STREAM_HEADERS = frozenset(('user-agent', 'referer', 'cookie', 'authorization', 'accept', 'origin'))

FILM_FPS = 24000.0 / 1001.0  # 23.976023976...
STANDARD_FPS = (FILM_FPS, 24.0, 25.0, 30000.0 / 1001.0, 30.0)
STANDARD_FPS_RATIOS = (
    ('No rate change (1:1)', 1.0),
    ('23.976 fps -> 25.000 fps (PAL speedup)', FILM_FPS / 25.0),
    ('25.000 fps -> 23.976 fps (PAL slowdown)', 25.0 / FILM_FPS),
    ('23.976 fps -> 24.000 fps (true 24p)', 1000.0 / 1001.0),
    ('24.000 fps -> 23.976 fps (NTSC film)', 1001.0 / 1000.0),
    ('24.000 fps -> 25.000 fps (PAL speedup)', 24.0 / 25.0),
    ('25.000 fps -> 24.000 fps (PAL slowdown)', 25.0 / 24.0),
)


def compute_moviehash(size, head, tail):
    """Official OpenSubtitles 64-bit hash of size + first 64 KiB + last 64 KiB."""
    if isinstance(size, bool) or not isinstance(size, int) or size < HASH_CHUNK:
        raise FilterError('Stream is too small for OpenSubtitles file hashing')
    if not isinstance(head, (bytes, bytearray)) or not isinstance(tail, (bytes, bytearray)):
        raise FilterError('Stream chunks must be bytes')
    if len(head) < HASH_CHUNK or len(tail) < HASH_CHUNK:
        raise FilterError('Insufficient stream bytes for OpenSubtitles file hashing')
    total = size
    for chunk in (head[:HASH_CHUNK], tail[-HASH_CHUNK:]):
        for (word,) in struct.iter_unpack('<Q', chunk):
            total = (total + word) & 0xFFFFFFFFFFFFFFFF
    return '%016x' % total


def _ebml_vint(buf, pos, keep_marker=False):
    if pos >= len(buf):
        return None, pos
    first = buf[pos]
    if first == 0:
        return None, pos
    length = 1
    mask = 0x80
    while not (first & mask):
        mask >>= 1
        length += 1
        if length > 8:
            return None, pos
    if pos + length > len(buf):
        return None, pos
    value = first if keep_marker else (first & (mask - 1))
    for i in range(1, length):
        value = (value << 8) | buf[pos + i]
    if not keep_marker:
        all_ones = (1 << (7 * length)) - 1
        if value == all_ones:
            return -1, pos + length  # Unknown/streaming EBML size
    return value, pos + length


def _ebml_uint(raw):
    value = 0
    for byte in raw:
        value = (value << 8) | byte
    return value


def _ebml_float(raw):
    if len(raw) == 4:
        return struct.unpack('>f', raw)[0]
    if len(raw) == 8:
        return struct.unpack('>d', raw)[0]
    return None


def parse_mkv_header(data):
    """Extract duration, video FPS, and subtitle track info from MKV/WebM bytes."""
    if not data or len(data) < 16 or data[:4] != b'\x1a\x45\xdf\xa3':
        return None
    pos, steps = 0, 0
    duration = None
    fps = None
    subtitles = []
    timestamp_scale = 1000000

    def walk_info(buf, start, end):
        nonlocal timestamp_scale, duration
        p, raw_dur = start, None
        for _ in range(128):
            if p >= end:
                break
            eid, p = _ebml_vint(buf, p, keep_marker=True)
            size, p = _ebml_vint(buf, p, keep_marker=False)
            if eid is None or size is None or size < 0 or p + size > end:
                break
            payload = buf[p:p + size]
            if eid == 0x2AD7B1 and 1 <= size <= 8:
                timestamp_scale = _ebml_uint(payload) or 1000000
            elif eid == 0x4489 and size in (4, 8):
                raw_dur = _ebml_float(payload)
            p += size
        if raw_dur is not None and math.isfinite(raw_dur) and raw_dur > 0:
            sec = raw_dur * timestamp_scale / 1e9
            if 0 < sec <= MAX_SECONDS:
                duration = sec

    def walk_track_entry(buf, start, end):
        nonlocal fps
        p = start
        track_type = None
        default_dur = None
        codec = ''
        lang = ''
        for _ in range(128):
            if p >= end:
                break
            eid, p = _ebml_vint(buf, p, keep_marker=True)
            size, p = _ebml_vint(buf, p, keep_marker=False)
            if eid is None or size is None or size < 0 or p + size > end:
                break
            payload = buf[p:p + size]
            if eid == 0x83 and 1 <= size <= 4:
                track_type = _ebml_uint(payload)
            elif eid == 0x23E383 and 1 <= size <= 8:
                default_dur = _ebml_uint(payload)
            elif eid == 0x86 and size <= 64:
                codec = payload.decode('ascii', 'ignore').strip('\x00')
            elif eid in (0x22B59C, 0x22B59D) and size <= 32:
                lang = payload.decode('ascii', 'ignore').strip('\x00')
            p += size
        if track_type == 1 and default_dur and fps is None:
            candidate = 1e9 / default_dur
            if 10.0 <= candidate <= 240.0:
                fps = candidate
        elif track_type == 17 and len(subtitles) < 32:
            subtitles.append({'codec': codec or 'unknown', 'language': lang or 'und'})

    def walk_tracks(buf, start, end):
        p = start
        for _ in range(128):
            if p >= end:
                break
            eid, p = _ebml_vint(buf, p, keep_marker=True)
            size, p = _ebml_vint(buf, p, keep_marker=False)
            if eid is None or size is None or size < 0:
                break
            stop = min(end, p + size)
            if eid == 0xAE:
                walk_track_entry(buf, p, stop)
            if p + size > end:
                break
            p += size

    while pos < len(data) and steps < 200:
        steps += 1
        eid, pos = _ebml_vint(data, pos, keep_marker=True)
        size, pos = _ebml_vint(data, pos, keep_marker=False)
        if eid is None or size is None:
            break
        if eid == 0x18538067:  # Segment: descend into its children
            seg_end = len(data) if size < 0 else min(len(data), pos + size)
            sp = pos
            for _ in range(200):
                if sp >= seg_end:
                    break
                ceid, sp = _ebml_vint(data, sp, keep_marker=True)
                csize, sp = _ebml_vint(data, sp, keep_marker=False)
                if ceid is None or csize is None:
                    break
                if ceid == 0x1F43B675:  # Cluster starts media payload
                    break
                cend = seg_end if csize < 0 else min(seg_end, sp + csize)
                if ceid == 0x1549A966:
                    walk_info(data, sp, cend)
                elif ceid == 0x1654AE6B:
                    walk_tracks(data, sp, cend)
                if csize < 0 or sp + csize > seg_end:
                    break
                sp += csize
            break
        if size < 0 or pos + size > len(data):
            break
        pos += size
    return {'container': 'mkv', 'duration': duration, 'fps': fps, 'subtitle_tracks': subtitles}


def _iter_mp4_boxes(buf, start, end):
    pos, count = start, 0
    while pos + 8 <= end and count < 256:
        count += 1
        size, box_type = struct.unpack('>I4s', buf[pos:pos + 8])
        header = 8
        if size == 1:
            if pos + 16 > end:
                break
            size = struct.unpack('>Q', buf[pos + 8:pos + 16])[0]
            header = 16
        elif size == 0:
            size = end - pos
        if size < header or pos + size > end:
            break
        yield box_type, pos + header, pos + size
        pos += size


def parse_mp4_header(head, tail=b''):
    """Extract duration and video FPS from MP4/MOV moov atom (head or tail)."""
    if not head or len(head) < 12 or head[4:8] != b'ftyp':
        return None
    duration = None
    fps = None

    def parse_moov(buf, start, end):
        nonlocal duration, fps
        for btype, bstart, bend in _iter_mp4_boxes(buf, start, end):
            if btype == b'mvhd' and bend - bstart >= 20:
                version = buf[bstart]
                if version == 0 and bend - bstart >= 20:
                    timescale, dur = struct.unpack('>II', buf[bstart + 12:bstart + 20])
                elif version == 1 and bend - bstart >= 32:
                    timescale, dur = struct.unpack('>IQ', buf[bstart + 20:bstart + 32])
                else:
                    timescale, dur = 0, 0
                if timescale > 0 and dur > 0:
                    sec = dur / float(timescale)
                    if 0 < sec <= MAX_SECONDS:
                        duration = sec
            elif btype == b'trak' and fps is None:
                for ttype, tstart, tend in _iter_mp4_boxes(buf, bstart, bend):
                    if ttype != b'mdia':
                        continue
                    is_video, md_scale, sample_delta = False, 0, 0
                    for mtype, mstart, mend in _iter_mp4_boxes(buf, tstart, tend):
                        if mtype == b'hdlr' and mend - mstart >= 12:
                            is_video = buf[mstart + 8:mstart + 12] == b'vide'
                        elif mtype == b'mdhd' and mend - mstart >= 20:
                            ver = buf[mstart]
                            if ver == 0 and mend - mstart >= 16:
                                md_scale = struct.unpack('>I', buf[mstart + 12:mstart + 16])[0]
                            elif ver == 1 and mend - mstart >= 24:
                                md_scale = struct.unpack('>I', buf[mstart + 20:mstart + 24])[0]
                        elif mtype == b'minf':
                            for ntype, nstart, nend in _iter_mp4_boxes(buf, mstart, mend):
                                if ntype != b'stbl':
                                    continue
                                for stype, sstart, send in _iter_mp4_boxes(buf, nstart, nend):
                                    if stype == b'stts' and send - sstart >= 16:
                                        entries = struct.unpack('>I', buf[sstart + 4:sstart + 8])[0]
                                        if entries >= 1:
                                            _, sample_delta = struct.unpack('>II', buf[sstart + 8:sstart + 16])
                    if is_video and md_scale > 0 and sample_delta > 0:
                        candidate = md_scale / float(sample_delta)
                        if 10.0 <= candidate <= 240.0:
                            fps = candidate

    for blob in (head, tail):
        if not blob:
            continue
        for btype, bstart, bend in _iter_mp4_boxes(blob, 0, len(blob)):
            if btype == b'moov':
                parse_moov(blob, bstart, bend)
                break
        if duration is not None or fps is not None:
            break
        # Handle tail slice that starts mid-file before a trailing moov atom.
        idx = blob.find(b'moov')
        if idx >= 4:
            size = struct.unpack('>I', blob[idx - 4:idx])[0]
            if 8 <= size <= len(blob) - (idx - 4):
                parse_moov(blob, idx + 4, idx - 4 + size)
                if duration is not None or fps is not None:
                    break
    return {'container': 'mp4', 'duration': duration, 'fps': fps, 'subtitle_tracks': []}


def _mp4_lang_code(packed):
    """Decode ISO-639-2/T 3-letter language packed into 15 bits of MP4 mdhd."""
    c1 = ((packed >> 10) & 0x1F) + 0x60
    c2 = ((packed >> 5) & 0x1F) + 0x60
    c3 = (packed & 0x1F) + 0x60
    if all(97 <= c <= 122 for c in (c1, c2, c3)):
        return chr(c1) + chr(c2) + chr(c3)
    return 'und'


ISO639_1_TO_2 = {
    'en': ('eng',), 'es': ('spa',), 'fr': ('fra', 'fre'), 'de': ('deu', 'ger'),
    'it': ('ita',), 'pt': ('por',), 'nl': ('nld', 'dut'), 'pl': ('pol',),
    'ru': ('rus',), 'ja': ('jpn',), 'ko': ('kor',), 'zh': ('zho', 'chi'),
}


def parse_mp4_subtitle_tracks(blob):
    """Parse MP4 moov atom for embedded text subtitle tracks (tx3g/mov_text) and sample locations."""
    moov_bounds = None
    for btype, bstart, bend in _iter_mp4_boxes(blob, 0, len(blob)):
        if btype == b'moov':
            moov_bounds = (bstart, bend)
            break
    if moov_bounds is None:
        idx = blob.find(b'moov')
        if idx >= 4:
            size = struct.unpack('>I', blob[idx - 4:idx])[0]
            if 8 <= size <= len(blob) - (idx - 4):
                moov_bounds = (idx + 4, idx - 4 + size)
    if moov_bounds is None:
        return []
    tracks = []
    for btype, bstart, bend in _iter_mp4_boxes(blob, moov_bounds[0], moov_bounds[1]):
        if btype != b'trak':
            continue
        for ttype, tstart, tend in _iter_mp4_boxes(blob, bstart, bend):
            if ttype != b'mdia':
                continue
            handler, timescale, lang = b'', 0, 'und'
            stts_entries, stsz_sizes, stsc_entries, chunk_offsets, codec = [], [], [], [], ''
            for mtype, mstart, mend in _iter_mp4_boxes(blob, tstart, tend):
                if mtype == b'hdlr' and mend - mstart >= 12:
                    handler = blob[mstart + 8:mstart + 12]
                elif mtype == b'mdhd' and mend - mstart >= 24:
                    ver = blob[mstart]
                    if ver == 0 and mend - mstart >= 22:
                        timescale = struct.unpack('>I', blob[mstart + 12:mstart + 16])[0]
                        lang = _mp4_lang_code(struct.unpack('>H', blob[mstart + 20:mstart + 22])[0])
                    elif ver == 1 and mend - mstart >= 34:
                        timescale = struct.unpack('>I', blob[mstart + 20:mstart + 24])[0]
                        lang = _mp4_lang_code(struct.unpack('>H', blob[mstart + 32:mstart + 34])[0])
                elif mtype == b'minf':
                    for ntype, nstart, nend in _iter_mp4_boxes(blob, mstart, mend):
                        if ntype != b'stbl':
                            continue
                        for stype, sstart, send in _iter_mp4_boxes(blob, nstart, nend):
                            if stype == b'stsd' and send - sstart >= 16:
                                codec = blob[sstart + 12:sstart + 16].decode('ascii', 'ignore')
                            elif stype == b'stts' and send - sstart >= 8:
                                count = min(20000, struct.unpack('>I', blob[sstart + 4:sstart + 8])[0])
                                p = sstart + 8
                                for _ in range(count):
                                    if p + 8 > send:
                                        break
                                    stts_entries.append(struct.unpack('>II', blob[p:p + 8]))
                                    p += 8
                            elif stype == b'stsz' and send - sstart >= 12:
                                fixed, count = struct.unpack('>II', blob[sstart + 4:sstart + 12])
                                count = min(20000, count)
                                if fixed > 0:
                                    stsz_sizes = [fixed] * count
                                else:
                                    p = sstart + 12
                                    for _ in range(count):
                                        if p + 4 > send:
                                            break
                                        stsz_sizes.append(struct.unpack('>I', blob[p:p + 4])[0])
                                        p += 4
                            elif stype == b'stsc' and send - sstart >= 8:
                                count = min(20000, struct.unpack('>I', blob[sstart + 4:sstart + 8])[0])
                                p = sstart + 8
                                for _ in range(count):
                                    if p + 12 > send:
                                        break
                                    stsc_entries.append(struct.unpack('>III', blob[p:p + 12]))
                                    p += 12
                            elif stype == b'stco' and send - sstart >= 8:
                                count = min(20000, struct.unpack('>I', blob[sstart + 4:sstart + 8])[0])
                                p = sstart + 8
                                for _ in range(count):
                                    if p + 4 > send:
                                        break
                                    chunk_offsets.append(struct.unpack('>I', blob[p:p + 4])[0])
                                    p += 4
                            elif stype == b'co64' and send - sstart >= 8:
                                count = min(20000, struct.unpack('>I', blob[sstart + 4:sstart + 8])[0])
                                p = sstart + 8
                                for _ in range(count):
                                    if p + 8 > send:
                                        break
                                    chunk_offsets.append(struct.unpack('>Q', blob[p:p + 8])[0])
                                    p += 8
            if handler in (b'sbtl', b'text') and codec in ('tx3g', 'text') and timescale > 0 and stsz_sizes and chunk_offsets:
                # Expand timing & byte positions for each sample.
                deltas = []
                for sc, sd in stts_entries:
                    deltas.extend([sd] * min(sc, 20000 - len(deltas)))
                    if len(deltas) >= len(stsz_sizes):
                        break
                samples = []
                cur_t = 0
                sample_idx = 0
                n_chunks = len(chunk_offsets)
                for ci in range(n_chunks):
                    chunk_num = ci + 1
                    spc = 1
                    for first_c, per_c, _ in stsc_entries:
                        if first_c <= chunk_num:
                            spc = per_c
                        else:
                            break
                    byte_off = chunk_offsets[ci]
                    for _ in range(spc):
                        if sample_idx >= len(stsz_sizes) or sample_idx >= len(deltas):
                            break
                        sz = stsz_sizes[sample_idx]
                        dt = deltas[sample_idx]
                        if 3 <= sz <= 8192 and dt > 0:
                            samples.append((cur_t / float(timescale), (cur_t + dt) / float(timescale), byte_off, sz))
                        cur_t += dt
                        byte_off += sz
                        sample_idx += 1
                if samples:
                    tracks.append({'language': lang, 'codec': codec, 'samples': samples})
    return tracks


def _format_srt_time(seconds):
    ms = int(round(max(0.0, float(seconds)) * 1000.0))
    h, ms = divmod(ms, 3600000)
    m, ms = divmod(ms, 60000)
    s, ms = divmod(ms, 1000)
    return '%02d:%02d:%02d,%03d' % (h, m, s, ms)


def extract_mp4_subtitles(stream_url, language='en', request=None, timeout=(2.5, 4.5)):
    """Pure-Python HTTP Range extraction of embedded MP4 tx3g/mov_text closed captions.

    Reads only the moov metadata + coalesced subtitle sample byte ranges (never the
    video/audio payload). Returns {'srt': str, 'language': str, 'codec': str} or None.
    """
    url, base_headers = _parse_stream_url(stream_url)
    if not url:
        return None
    session = None
    if request is None:
        try:
            from requests import Session
            session = Session()
            session.trust_env = False
            request = session.request
        except Exception:
            return None

    def fetch_range(start, end):
        headers = dict(base_headers)
        headers['Range'] = 'bytes=%d-%d' % (start, end)
        resp = None
        try:
            resp = request('GET', url, headers=headers, timeout=timeout, stream=True, allow_redirects=True)
            if resp.status_code != 206:
                return None, None
            cr = resp.headers.get('Content-Range', '')
            match = re.match(r'^bytes\s+(\d+)-(\d+)/(\d+)$', cr.strip())
            total_size = int(match.group(3)) if match else None
            return _read_bounded(resp, end - start + 1), total_size
        finally:
            if resp is not None:
                resp.close()

    try:
        head, total = fetch_range(0, 262143)
        if not head or len(head) < 12 or head[4:8] != b'ftyp':
            return None
        tracks = parse_mp4_subtitle_tracks(head)
        if not tracks and total:
            # Scan top-level MP4 boxes to locate a larger (>256 KiB) moov at head or after mdat.
            moov_blob = None
            pos = 0
            while pos + 8 <= len(head):
                box_size = struct.unpack('>I', head[pos:pos + 4])[0]
                box_type = head[pos + 4:pos + 8]
                if box_size == 1 and pos + 16 <= len(head):
                    box_size = struct.unpack('>Q', head[pos + 8:pos + 16])[0]
                elif box_size == 0:
                    box_size = total - pos
                if box_size < 8:
                    break
                if box_type == b'moov' and pos + box_size > len(head) and box_size <= 4 * 1024 * 1024:
                    moov_blob, _ = fetch_range(pos, min(total - 1, pos + box_size - 1))
                    break
                if box_type == b'mdat' and pos + box_size < total and (total - (pos + box_size)) <= 4 * 1024 * 1024:
                    moov_blob, _ = fetch_range(pos + box_size, total - 1)
                    break
                pos += box_size
            if moov_blob:
                tracks = parse_mp4_subtitle_tracks(moov_blob)
            elif total > 262144:
                tail_start = max(0, total - 524288)
                tail, _ = fetch_range(tail_start, total - 1)
                if tail:
                    tracks = parse_mp4_subtitle_tracks(tail)
        if not tracks:
            return None
        wanted = ISO639_1_TO_2.get(str(language or 'en').lower().split('-')[0], (str(language or 'en').lower(),))
        track = next((t for t in tracks if t['language'] in wanted), None) or tracks[0]
        samples = sorted(track['samples'], key=lambda item: item[2])
        # Coalesce nearby subtitle byte ranges (up to 64 KiB gap, max 16 requests, <= 2 MiB total).
        groups = []
        for s_start, s_end, off, sz in samples:
            if groups and off - groups[-1][1] <= 65536 and (off + sz - groups[-1][0]) <= 262144:
                groups[-1][1] = max(groups[-1][1], off + sz)
                groups[-1][2].append((s_start, s_end, off, sz))
            else:
                groups.append([off, off + sz, [(s_start, s_end, off, sz)]])
        if len(groups) > 16 or sum(g[1] - g[0] for g in groups) > MAX_BYTES:
            return None
        cues = []
        for g_start, g_end, items in groups:
            raw, _ = fetch_range(g_start, g_end - 1)
            if not raw:
                return None
            for s_start, s_end, off, sz in items:
                rel = off - g_start
                chunk = raw[rel:rel + sz]
                if len(chunk) < 2:
                    continue
                tlen = struct.unpack('>H', chunk[:2])[0]
                if tlen == 0 or 2 + tlen > len(chunk):
                    continue
                text = chunk[2:2 + tlen].decode('utf-8', 'ignore').strip()
                if text:
                    cues.append((s_start, s_end, text))
        if not cues:
            return None
        cues.sort(key=lambda c: c[0])
        srt = '\n\n'.join('%d\n%s --> %s\n%s' % (i + 1, _format_srt_time(a), _format_srt_time(b), txt)
                          for i, (a, b, txt) in enumerate(cues)) + '\n'
        return {'srt': srt, 'language': track['language'], 'codec': track['codec'], 'cue_count': len(cues)}
    except Exception:
        return None
    finally:
        if session is not None:
            session.close()


_MKV_TEXT_SUB_CODECS = frozenset(('s_text/utf8', 's_text/ass', 's_text/ssa', 's_text/webvtt', 's_text/ascii'))
_MKV_COMMENTARY_RE = re.compile(r'(?i)\b(?:commentary|director|signs|songs|forced)\b')


def _strip_ass_dialogue(raw_text):
    """Extract clean spoken text from a Matroska S_TEXT/ASS or S_TEXT/SSA block payload."""
    text = str(raw_text or '')
    # Matroska ASS block format: ReadOrder,Layer,Style,Name,MarginL,MarginR,MarginV,Effect,Text
    parts = text.split(',', 8)
    if len(parts) == 9:
        text = parts[8]
    text = re.sub(r'\{[^}]*\}', '', text)
    text = text.replace('\\N', ' ').replace('\\n', ' ').replace('\\h', ' ')
    return re.sub(r'\s+', ' ', text).strip()


def _parse_mkv_seekhead(buf, start, end):
    """Parse EBML SeekHead (0x114D9B74) -> dict mapping target element ID int to relative Segment offset."""
    targets = {}
    p = start
    for _ in range(128):
        if p >= end:
            break
        eid, p = _ebml_vint(buf, p, keep_marker=True)
        size, p = _ebml_vint(buf, p, keep_marker=False)
        if eid is None or size is None or size < 0 or p + size > end:
            break
        if eid == 0x4DBB:  # Seek
            sp, send = p, p + size
            seek_id, seek_pos = None, None
            for _ in range(16):
                if sp >= send:
                    break
                seid, sp = _ebml_vint(buf, sp, keep_marker=True)
                ssize, sp = _ebml_vint(buf, sp, keep_marker=False)
                if seid is None or ssize is None or ssize < 0 or sp + ssize > send:
                    break
                val = buf[sp:sp + ssize]
                if seid == 0x53AB and 1 <= ssize <= 4:
                    seek_id = _ebml_uint(val)
                elif seid == 0x53AC and 1 <= ssize <= 8:
                    seek_pos = _ebml_uint(val)
                sp += ssize
            if seek_id is not None and seek_pos is not None and seek_id not in targets:
                targets[seek_id] = seek_pos
        p += size
    return targets


def _parse_mkv_text_tracks(buf, start, end):
    """Parse MKV Tracks (0x1654AE6B) returning text subtitle tracks with compression metadata."""
    tracks = []
    p = start
    for _ in range(256):
        if p >= end:
            break
        eid, p = _ebml_vint(buf, p, keep_marker=True)
        size, p = _ebml_vint(buf, p, keep_marker=False)
        if eid is None or size is None or size < 0:
            break
        stop = min(end, p + size)
        if eid == 0xAE:  # TrackEntry
            tp = p
            # RFC 9559 (Matroska spec): omitted Language element defaults to "eng"
            track_num, track_type, codec, lang, name = None, None, '', 'eng', ''
            flag_default, flag_forced = 1, 0
            comp_algo, comp_settings = None, b''
            for _ in range(128):
                if tp >= stop:
                    break
                teid, tp = _ebml_vint(buf, tp, keep_marker=True)
                tsize, tp = _ebml_vint(buf, tp, keep_marker=False)
                if teid is None or tsize is None or tsize < 0 or tp + tsize > stop:
                    break
                payload = buf[tp:tp + tsize]
                if teid == 0xD7 and 1 <= tsize <= 4:
                    track_num = _ebml_uint(payload)
                elif teid == 0x83 and 1 <= tsize <= 4:
                    track_type = _ebml_uint(payload)
                elif teid == 0x86 and tsize <= 64:
                    codec = payload.decode('ascii', 'ignore').strip('\x00')
                elif teid in (0x22B59C, 0x22B59D) and tsize <= 32:
                    lang = payload.decode('ascii', 'ignore').strip('\x00').lower() or 'und'
                elif teid == 0x536E and tsize <= 256:
                    name = payload.decode('utf-8', 'ignore').strip('\x00')
                elif teid == 0x88 and 1 <= tsize <= 4:
                    flag_default = _ebml_uint(payload)
                elif teid == 0x55AA and 1 <= tsize <= 4:
                    flag_forced = _ebml_uint(payload)
                elif teid == 0x6D80:  # ContentEncodings
                    ep, eend = tp, tp + tsize
                    for _ in range(16):
                        if ep >= eend:
                            break
                        ceid, ep = _ebml_vint(buf, ep, keep_marker=True)
                        csize, ep = _ebml_vint(buf, ep, keep_marker=False)
                        if ceid is None or csize is None or csize < 0 or ep + csize > eend:
                            break
                        if ceid == 0x6240:  # ContentEncoding
                            kp, kend = ep, ep + csize
                            for _ in range(16):
                                if kp >= kend:
                                    break
                                keid, kp = _ebml_vint(buf, kp, keep_marker=True)
                                ksize, kp = _ebml_vint(buf, kp, keep_marker=False)
                                if keid is None or ksize is None or ksize < 0 or kp + ksize > kend:
                                    break
                                if keid == 0x5034:  # ContentCompression
                                    mp, mend = kp, kp + ksize
                                    comp_algo = 0  # Matroska default when ContentCompAlgo omitted is 0 (zlib)
                                    for _ in range(8):
                                        if mp >= mend:
                                            break
                                        meid, mp = _ebml_vint(buf, mp, keep_marker=True)
                                        msize, mp = _ebml_vint(buf, mp, keep_marker=False)
                                        if meid is None or msize is None or msize < 0 or mp + msize > mend:
                                            break
                                        if meid == 0x4254 and 1 <= msize <= 4:
                                            comp_algo = _ebml_uint(buf[mp:mp + msize])
                                        elif meid == 0x4255 and msize <= 64:
                                            comp_settings = bytes(buf[mp:mp + msize])
                                        mp += msize
                                kp += ksize
                        ep += csize
                tp += tsize
            if track_type == 17 and track_num and codec.lower() in _MKV_TEXT_SUB_CODECS:
                tracks.append({
                    'number': track_num,
                    'codec': codec,
                    'language': lang,
                    'name': name,
                    'default': bool(flag_default),
                    'forced': bool(flag_forced),
                    'comp_algo': comp_algo,
                    'comp_settings': comp_settings,
                })
        if p + size > end:
            break
        p += size
    return tracks


def parse_mkv_subtitle_layout(data):
    """Parse MKV header for Segment data offset, TimestampScale, SeekHead offsets, and text subtitle tracks."""
    if not data or len(data) < 16 or data[:4] != b'\x1a\x45\xdf\xa3':
        return None
    pos, steps = 0, 0
    segment_data_pos = None
    timestamp_scale = 1000000
    duration = None
    seeks = {}
    text_tracks = []
    tracks_range = None
    while pos < len(data) and steps < 200:
        steps += 1
        eid, pos = _ebml_vint(data, pos, keep_marker=True)
        size, pos = _ebml_vint(data, pos, keep_marker=False)
        if eid is None or size is None:
            break
        if eid == 0x18538067:  # Segment
            segment_data_pos = pos
            seg_end = len(data) if size < 0 else min(len(data), pos + size)
            sp = pos
            for _ in range(200):
                if sp >= seg_end:
                    break
                ceid, sp = _ebml_vint(data, sp, keep_marker=True)
                csize, sp = _ebml_vint(data, sp, keep_marker=False)
                if ceid is None or csize is None:
                    break
                if ceid == 0x1F43B675:  # Cluster
                    break
                cend = seg_end if csize < 0 else min(seg_end, sp + csize)
                if ceid == 0x114D9B74:  # SeekHead
                    for k, v in _parse_mkv_seekhead(data, sp, cend).items():
                        seeks.setdefault(k, v)
                elif ceid == 0x1549A966:  # Info
                    ip, raw_dur = sp, None
                    for _ in range(128):
                        if ip >= cend:
                            break
                        ieid, ip = _ebml_vint(data, ip, keep_marker=True)
                        isize, ip = _ebml_vint(data, ip, keep_marker=False)
                        if ieid is None or isize is None or isize < 0 or ip + isize > cend:
                            break
                        if ieid == 0x2AD7B1 and 1 <= isize <= 8:
                            timestamp_scale = _ebml_uint(data[ip:ip + isize]) or 1000000
                        elif ieid == 0x4489 and isize in (4, 8):
                            raw_dur = _ebml_float(data[ip:ip + isize])
                        ip += isize
                    if raw_dur is not None and math.isfinite(raw_dur) and raw_dur > 0:
                        sec = raw_dur * timestamp_scale / 1e9
                        if 0 < sec <= MAX_SECONDS:
                            duration = sec
                elif ceid == 0x1654AE6B:  # Tracks
                    if csize > 0 and sp + csize > len(data):
                        tracks_range = (sp, csize)
                    text_tracks.extend(_parse_mkv_text_tracks(data, sp, cend))
                if csize < 0 or sp + csize > seg_end:
                    break
                sp += csize
            break
        if size < 0 or pos + size > len(data):
            break
        pos += size
    if segment_data_pos is None:
        return None
    return {
        'segment_data_pos': segment_data_pos,
        'timestamp_scale': timestamp_scale,
        'duration': duration,
        'seeks': seeks,
        'text_tracks': text_tracks,
        'tracks_range': tracks_range,
    }


def parse_mkv_cues(buf, segment_data_pos, timestamp_scale=1000000, target_track=None):
    """Parse an MKV Cues (0x1C53BB6B) blob into sorted (time_sec, abs_cluster_offset, rel_pos) entries.

    If target_track is given and Cues contains explicit subtitle-track CueTrack entries
    (common in MKVToolNix muxes), prefers those exact subtitle cue positions!
    """
    idx = buf.find(b'\x1c\x53\xbb\x6b')
    if idx < 0:
        return []
    eid, p = _ebml_vint(buf, idx, keep_marker=True)
    size, p = _ebml_vint(buf, p, keep_marker=False)
    if eid != 0x1C53BB6B or size is None:
        return []
    end = len(buf) if size < 0 else min(len(buf), p + size)
    target_entries = []
    generic_entries = []
    seen_target = set()
    seen_generic = set()
    for _ in range(40000):
        if p >= end:
            break
        ceid, p = _ebml_vint(buf, p, keep_marker=True)
        csize, p = _ebml_vint(buf, p, keep_marker=False)
        if ceid is None or csize is None or csize < 0 or p + csize > end:
            break
        if ceid == 0xBB:  # CuePoint
            qp, qend = p, p + csize
            cue_time = None
            track_positions = []
            for _ in range(32):
                if qp >= qend:
                    break
                qeid, qp = _ebml_vint(buf, qp, keep_marker=True)
                qsize, qp = _ebml_vint(buf, qp, keep_marker=False)
                if qeid is None or qsize is None or qsize < 0 or qp + qsize > qend:
                    break
                if qeid == 0xB3 and 1 <= qsize <= 8:
                    cue_time = _ebml_uint(buf[qp:qp + qsize])
                elif qeid == 0xB7:  # CueTrackPositions
                    tp, tend = qp, qp + qsize
                    ctrack, cpos, crel = None, None, None
                    for _ in range(16):
                        if tp >= tend:
                            break
                        teid, tp = _ebml_vint(buf, tp, keep_marker=True)
                        tsize, tp = _ebml_vint(buf, tp, keep_marker=False)
                        if teid is None or tsize is None or tsize < 0 or tp + tsize > tend:
                            break
                        if teid == 0xF7 and 1 <= tsize <= 4:
                            ctrack = _ebml_uint(buf[tp:tp + tsize])
                        elif teid == 0xF1 and 1 <= tsize <= 8:
                            cpos = _ebml_uint(buf[tp:tp + tsize])
                        elif teid == 0xF0 and 1 <= tsize <= 8:
                            crel = _ebml_uint(buf[tp:tp + tsize])
                        tp += tsize
                    if cpos is not None:
                        track_positions.append((ctrack, cpos, crel))
                qp += qsize
            if cue_time is not None and track_positions:
                t_sec = cue_time * timestamp_scale / 1e9
                for ctrack, cpos, crel in track_positions:
                    abs_cluster = segment_data_pos + cpos
                    if target_track is not None and ctrack == target_track:
                        key = (abs_cluster, crel)
                        if key not in seen_target:
                            seen_target.add(key)
                            target_entries.append((t_sec, abs_cluster, crel))
                    elif abs_cluster not in seen_generic:
                        seen_generic.add(abs_cluster)
                        generic_entries.append((t_sec, abs_cluster, None))
        p += csize
    chosen = target_entries if len(target_entries) >= 8 else generic_entries
    chosen.sort(key=lambda item: item[0])
    return chosen


def parse_mkv_cluster_subtitles(buf, track_info, timestamp_scale=1000000):
    """Extract (start_sec, end_sec, text) cues for one MKV text track from a buffer starting at a Cluster."""
    target_num = int(track_info['number'])
    codec_low = str(track_info.get('codec') or '').lower()
    is_ass = codec_low in ('s_text/ass', 's_text/ssa')
    comp_algo = track_info.get('comp_algo')
    comp_settings = track_info.get('comp_settings') or b''

    def _decode_block(block_bytes, cluster_ts, block_dur):
        if not block_bytes or len(block_bytes) < 4:
            return None
        tnum, bp = _ebml_vint(block_bytes, 0, keep_marker=False)
        if tnum != target_num or bp + 3 > len(block_bytes):
            return None
        rel_ts = struct.unpack('>h', block_bytes[bp:bp + 2])[0]
        flags = block_bytes[bp + 2]
        if (flags & 0x06) != 0:  # Lacing is unused for text subtitles; skip safely if present
            return None
        payload = bytes(block_bytes[bp + 3:])
        if not payload:
            return None
        if comp_algo == 0:
            try:
                payload = zlib.decompress(payload)
            except Exception:
                return None
        elif comp_algo == 3 and comp_settings:
            payload = comp_settings + payload
        elif comp_algo is not None and comp_algo not in (0, 3):
            return None
        try:
            text = payload.decode('utf-8-sig', 'ignore').strip()
        except Exception:
            return None
        if is_ass:
            text = _strip_ass_dialogue(text)
        else:
            text = re.sub(r'<[^>]*>|\{[^}]*\}', '', text)
            text = re.sub(r'\s+', ' ', text).strip()
        if not text:
            return None
        start_sec = (cluster_ts + rel_ts) * timestamp_scale / 1e9
        if start_sec < 0 or start_sec > MAX_SECONDS:
            return None
        dur_sec = (block_dur * timestamp_scale / 1e9) if (block_dur and block_dur > 0) else 2.5
        dur_sec = max(0.4, min(15.0, dur_sec))
        return (start_sec, start_sec + dur_sec, text)

    cues = []
    pos = buf.find(b'\x1f\x43\xb6\x75')
    clusters_scanned = 0
    while 0 <= pos < len(buf) - 8 and clusters_scanned < 24:
        clusters_scanned += 1
        eid, p = _ebml_vint(buf, pos, keep_marker=True)
        size, p = _ebml_vint(buf, p, keep_marker=False)
        if eid != 0x1F43B675 or size is None:
            break
        cend = len(buf) if size < 0 else min(len(buf), p + size)
        cluster_ts = None
        cp = p
        for _ in range(50000):
            if cp >= cend:
                break
            beid, cp = _ebml_vint(buf, cp, keep_marker=True)
            bsize, cp = _ebml_vint(buf, cp, keep_marker=False)
            if beid is None or bsize is None or bsize < 0:
                break
            if cp + bsize > cend:
                break
            if beid == 0xE7 and 1 <= bsize <= 8:  # Cluster Timestamp
                cluster_ts = _ebml_uint(buf[cp:cp + bsize])
            elif beid == 0xA3 and cluster_ts is not None:  # SimpleBlock
                item = _decode_block(buf[cp:cp + bsize], cluster_ts, None)
                if item:
                    cues.append(item)
            elif beid == 0xA0 and cluster_ts is not None:  # BlockGroup
                gp, gend = cp, cp + bsize
                blk_raw, blk_dur = None, None
                for _ in range(16):
                    if gp >= gend:
                        break
                    geid, gp = _ebml_vint(buf, gp, keep_marker=True)
                    gsize, gp = _ebml_vint(buf, gp, keep_marker=False)
                    if geid is None or gsize is None or gsize < 0 or gp + gsize > gend:
                        break
                    if geid == 0xA1:  # Block
                        blk_raw = buf[gp:gp + gsize]
                    elif geid == 0x9B and 1 <= gsize <= 8:  # BlockDuration
                        blk_dur = _ebml_uint(buf[gp:gp + gsize])
                    gp += gsize
                if blk_raw:
                    item = _decode_block(blk_raw, cluster_ts, blk_dur)
                    if item:
                        cues.append(item)
            cp += bsize
        if size < 0 or p + size >= len(buf):
            break
        next_pos = p + size
        pos = buf.find(b'\x1f\x43\xb6\x75', next_pos)
    return cues


def _correlate_mkv_cue_times(anchor_times, direct_sub_cues):
    """Find best (scale, offset) mapping anchor_times -> direct_sub_cues timestamps via 1D histogram.

    Pure Python using bisect (~15ms, zero HTTP requests). Also computes local third-of-movie offsets
    so extended/theatrical cuts with mid-movie scene additions are tracked cleanly.
    Returns (best_scale, global_offset, peak_hits, third_offsets) or None.
    """
    if len(anchor_times) < 6 or len(direct_sub_cues) < 10:
        return None
    cue_ts = [e[0] for e in direct_sub_cues]
    # Cap anchors for correlation to 400 evenly spaced points to guarantee <20ms runtime
    if len(anchor_times) > 400:
        step = (len(anchor_times) - 1) / 399.0
        sample_a = [anchor_times[int(round(i * step))] for i in range(400)]
    else:
        sample_a = list(anchor_times)

    def _peak_for_subset(sub_anchors, scale, max_shift):
        bins = {}
        for a_t in sub_anchors:
            pred = scale * a_t
            lo = bisect.bisect_left(cue_ts, pred - max_shift)
            hi = bisect.bisect_right(cue_ts, pred + max_shift)
            seen_bins = set()
            for j in range(lo, hi):
                d = cue_ts[j] - pred
                b = int(math.floor(d * 2.0))  # 0.5s bins
                if b not in seen_bins:
                    seen_bins.add(b)
                    bins[b] = bins.get(b, 0) + 1
        if not bins:
            return 0, 0.0
        best_b, best_cnt = 0, 0
        for b, cnt in bins.items():
            # Sliding 1.0s window (two adjacent 0.5s bins) prevents bin-edge splitting
            w = cnt + bins.get(b + 1, 0)
            if w > best_cnt:
                best_cnt = w
                best_b = b
        center = (best_b + 1.0) * 0.5
        # Refine exact offset via median of differences within +-0.75s of peak center
        inliers = []
        for a_t in sub_anchors:
            pred = scale * a_t + center
            idx = bisect.bisect_left(cue_ts, pred)
            best_d = None
            for cand in (idx - 1, idx):
                if 0 <= cand < len(cue_ts):
                    diff = cue_ts[cand] - scale * a_t
                    if abs(diff - center) <= 0.75:
                        if best_d is None or abs(diff - center) < abs(best_d - center):
                            best_d = diff
            if best_d is not None:
                inliers.append(best_d)
        if not inliers:
            return 0, 0.0
        return len(inliers), statistics.median(inliers)

    candidate_scales = (1.0, FILM_FPS / 25.0, 25.0 / FILM_FPS, 1000.0 / 1001.0, 1001.0 / 1000.0)
    best_scale, best_hits, best_off = 1.0, 0, 0.0
    for max_shift in (240.0, 900.0):
        for sc in candidate_scales:
            hits, off = _peak_for_subset(sample_a, sc, max_shift)
            # Small tie-breaker preference for 1.0x scale when hit counts are equal
            if hits > best_hits or (hits == best_hits and sc == 1.0 and best_scale != 1.0):
                best_scale, best_hits, best_off = sc, hits, off
        if best_hits >= max(8, int(len(sample_a) * 0.12)):
            break
    if best_hits < 6:
        return None

    # Compute local offset per third of movie ONLY when a third genuinely breaks from global_off
    # (e.g. an extended cut adding a new scene mid-movie), never overriding a strong global match.
    n = len(sample_a)
    third_offsets = []
    if n >= 18:
        t1, t2 = n // 3, (2 * n) // 3
        for seg in (sample_a[:t1], sample_a[t1:t2], sample_a[t2:]):
            # Count how many anchors in this third already match global_off within +-0.75s
            g_hits = 0
            for a_t in seg:
                pred = best_scale * a_t + best_off
                idx = bisect.bisect_left(cue_ts, pred)
                if any(0 <= c < len(cue_ts) and abs(cue_ts[c] - pred) <= 0.75 for c in (idx - 1, idx)):
                    g_hits += 1
            if g_hits >= max(4, int(len(seg) * 0.35)):
                third_offsets.append((seg[0], seg[-1], best_off))
            else:
                sh, so = _peak_for_subset(seg, best_scale, 600.0)
                use_off = so if (sh >= max(6, g_hits * 2)) else best_off
                third_offsets.append((seg[0], seg[-1], use_off))
    return best_scale, best_off, best_hits, third_offsets


def extract_mkv_subtitles(stream_url, language='en', request=None, timeout=(3.0, 5.5), max_samples=20,
                          cancelled=None, diagnostics=None, anchor_srt=None):
    """Pure-Python HTTP Range sampling of embedded MKV text subtitles (S_TEXT/UTF8, ASS/SSA, WebVTT).

    Zero ffmpeg required. Reads the MKV Tracks + Cues index and samples evenly spaced subtitle cues
    or Clusters across the movie to collect exact millisecond dialogue cues straight from the stream
    binary for pinpoint CleanCut auto-alignment. When anchor_srt is supplied and the MKV Cues index
    contains subtitle CueRelativePosition entries, uses fast 1D cue-timestamp correlation (~15ms)
    to target the exact MKV blocks matching CleanCut's dialogue anchors over Keep-Alive HTTP Range
    requests. Returns {'srt': str, ..., 'partial': True} or None.
    """
    diag = diagnostics if isinstance(diagnostics, dict) else {}
    url, base_headers = _parse_stream_url(stream_url)
    if not url:
        diag['reason'] = 'invalid_url'
        return None
    cancel_fn = cancelled or (lambda: False)
    session = None
    if request is None:
        try:
            from requests import Session
            session = Session()
            session.trust_env = False
            request = session.request
        except Exception:
            diag['reason'] = 'no_requests'
            return None

    active_url = [url]

    def fetch_range(start, end, update_redirect=False, req_timeout=None):
        if cancel_fn():
            return None, None
        headers = dict(base_headers)
        headers['Range'] = 'bytes=%d-%d' % (max(0, int(start)), max(0, int(end)))
        resp = None
        try:
            resp = request('GET', active_url[0], headers=headers, timeout=req_timeout or timeout,
                           stream=True, allow_redirects=True)
            if resp.status_code != 206:
                return None, None
            if update_redirect:
                final_u = getattr(resp, 'url', None)
                if isinstance(final_u, str) and urlsplit(final_u).scheme in ('http', 'https'):
                    active_url[0] = final_u
            cr = resp.headers.get('Content-Range', '')
            match = re.match(r'^bytes\s+(\d+)-(\d+)/(\d+)$', cr.strip())
            total_size = int(match.group(3)) if match else None
            return _read_bounded(resp, int(end) - int(start) + 1), total_size
        except Exception:
            return None, None
        finally:
            if resp is not None:
                resp.close()

    try:
        import time as _time
        _t0 = _time.monotonic()
        head, total_size = fetch_range(0, 524287, update_redirect=True)
        diag['t_head_ms'] = int((_time.monotonic() - _t0) * 1000)
        if not head or len(head) < 16 or head[:4] != b'\x1a\x45\xdf\xa3':
            diag['reason'] = 'not_mkv_or_no_range'
            return None
        layout = parse_mkv_subtitle_layout(head)
        if not layout:
            diag['reason'] = 'invalid_mkv_layout'
            return None
        seg_pos = layout['segment_data_pos']
        ts_scale = layout['timestamp_scale']
        seeks = dict(layout['seeks'])
        text_tracks = list(layout['text_tracks'])

        # Follow secondary SeekHead (common at tail of MKVToolNix files) if Cues or Tracks missing
        if (0x1C53BB6B not in seeks or (not text_tracks and 0x1654AE6B not in seeks)) and 0x114D9B74 in seeks:
            sh_off = seg_pos + seeks[0x114D9B74]
            sh_end = min(total_size - 1, sh_off + 65535) if total_size else (sh_off + 65535)
            sh_blob, _ = fetch_range(sh_off, sh_end)
            if sh_blob:
                idx = sh_blob.find(b'\x11\x4d\x9b\x74')
                if idx >= 0:
                    _, shp = _ebml_vint(sh_blob, idx, keep_marker=True)
                    shsize, shp = _ebml_vint(sh_blob, shp, keep_marker=False)
                    if shsize is not None:
                        shend = len(sh_blob) if shsize < 0 else min(len(sh_blob), shp + shsize)
                        for k, v in _parse_mkv_seekhead(sh_blob, shp, shend).items():
                            seeks.setdefault(k, v)

        # If Tracks was truncated past 512 KiB or lived after large attachments, fetch full Tracks
        tracks_range = layout.get('tracks_range')
        if tracks_range is not None:
            tr_start, tr_size = tracks_range
            tr_end = min(total_size - 1, tr_start + min(tr_size, 524288) - 1) if total_size else (tr_start + min(tr_size, 524288) - 1)
            tr_blob, _ = fetch_range(tr_start, tr_end)
            if tr_blob:
                text_tracks = _parse_mkv_text_tracks(tr_blob, 0, len(tr_blob))
        elif not text_tracks and 0x1654AE6B in seeks:
            t_off = seg_pos + seeks[0x1654AE6B]
            t_end = min(total_size - 1, t_off + 524287) if total_size else (t_off + 524287)
            t_blob, _ = fetch_range(t_off, t_end)
            if t_blob:
                idx = t_blob.find(b'\x16\x54\xae\x6b')
                if idx >= 0:
                    _, tp = _ebml_vint(t_blob, idx, keep_marker=True)
                    tsize, tp = _ebml_vint(t_blob, tp, keep_marker=False)
                    if tsize is not None:
                        tend = len(t_blob) if tsize < 0 else min(len(t_blob), tp + tsize)
                        text_tracks.extend(_parse_mkv_text_tracks(t_blob, tp, tend))
        diag['text_tracks'] = ['%s/%s' % (t['language'], t['codec']) for t in text_tracks[:8]]
        if not text_tracks or cancel_fn():
            diag['reason'] = 'cancelled' if cancel_fn() else 'no_text_tracks'
            return None

        # Choose the best matching-language (default English), non-forced, non-commentary text track.
        # Normalize BCP-47 tags like "en-us" -> "en" so MKVToolNix LanguageBCP47 tracks match cleanly.
        base_lang = str(language or 'en').strip().lower().split('-')[0].split('_')[0]
        wanted = set(ISO639_1_TO_2.get(base_lang, (base_lang,))) | {base_lang}

        def _lang_base(raw_lang):
            return str(raw_lang or '').strip().lower().split('-')[0].split('_')[0]

        lang_tracks = [
            t for t in text_tracks
            if (_lang_base(t['language']) in wanted) or (t['language'] == 'und' and len(text_tracks) == 1)
        ]
        if not lang_tracks:
            diag['reason'] = 'no_lang_match'
            return None
        lang_tracks.sort(key=lambda t: (
            1 if (t['forced'] or _MKV_COMMENTARY_RE.search(t['name'])) else 0,
            0 if _lang_base(t['language']) in wanted else 1,
            0 if t['default'] else 1,
            t['number'],
        ))
        chosen = lang_tracks[0]
        diag['chosen'] = '#%d %s/%s (%s)' % (chosen['number'], chosen['language'], chosen['codec'], chosen['name'] or 'unnamed')

        # Locate and fetch Cues seek index (preferring explicit subtitle CueTrack positions if indexed).
        # Use a generous 10s read timeout for the one-time tail seek on large 4K files.
        _tc0 = _time.monotonic()
        cues_entries = []
        cues_timeout = (3.5, 10.0)
        if 0x1C53BB6B in seeks:
            c_off = seg_pos + seeks[0x1C53BB6B]
            c_end = min(total_size - 1, c_off + 786431) if total_size else (c_off + 786431)
            c_blob, _ = fetch_range(c_off, c_end, req_timeout=cues_timeout)
            if c_blob:
                cues_entries = parse_mkv_cues(c_blob, seg_pos, ts_scale, target_track=chosen['number'])
        if not cues_entries:
            cues_entries = parse_mkv_cues(head, seg_pos, ts_scale, target_track=chosen['number'])
        if not cues_entries and total_size and total_size > 65536:
            tail_start = max(0, total_size - 1048576)
            tail_blob, _ = fetch_range(tail_start, total_size - 1, req_timeout=cues_timeout)
            if tail_blob:
                cues_entries = parse_mkv_cues(tail_blob, seg_pos, ts_scale, target_track=chosen['number'])
        diag['t_cues_ms'] = int((_time.monotonic() - _tc0) * 1000)
        diag['cues_indexed'] = len(cues_entries)
        if not cues_entries or cancel_fn():
            diag['reason'] = 'cancelled' if cancel_fn() else 'no_cues'
            return None

        # Parse informative unique anchor start times if anchor_srt was supplied
        anchor_starts = []
        if anchor_srt and '-->' in str(anchor_srt):
            try:
                parsed_anchors = parse_subtitle_cues(anchor_srt)
                info_anchors = [c for c in parsed_anchors if len(c[4]) >= 3 or len(c[3]) >= 16]
                counts = {}
                for c in info_anchors:
                    counts[c[3]] = counts.get(c[3], 0) + 1
                anchor_starts = sorted({c[0] for c in info_anchors if counts.get(c[3], 0) == 1})
            except Exception:
                anchor_starts = []

        # Check if Cues directly indexed the subtitle track with CueRelativePosition!
        direct_sub_cues = [e for e in cues_entries if e[2] is not None]
        use_direct = len(direct_sub_cues) >= 10
        diag['direct_cues'] = use_direct

        def _pick_evenly(entries, limit):
            n = len(entries)
            if n <= limit:
                return list(entries)
            lo_idx = min(n - 1, max(0, int(n * 0.01)))
            hi_idx = min(n - 1, max(lo_idx + 1, int(n * 0.95)))
            step = (hi_idx - lo_idx) / float(max(1, limit - 1))
            out, seen = [], set()
            for i in range(limit):
                idx = int(round(lo_idx + i * step))
                if idx not in seen and 0 <= idx < n:
                    seen.add(idx)
                    out.append(entries[idx])
            return out

        dur = layout.get('duration') or 0.0
        bps = (total_size / dur) if (total_size and dur and dur > 60.0) else 1048576.0
        cluster_chunk_bytes = int(max(393216, min(2621440, bps * 1.5)))

        def _decode_direct_cue(t_sec, blob):
            # RFC 9559: CueRelativePosition is relative to the Cluster's DATA start (after the
            # 4-byte Cluster ID + 1..8-byte EBML size VINT, so 5..12 bytes after abs_cluster).
            # Check standard offsets 5..14 first, then 0..4 and 15..23 for non-standard muxers.
            if not blob or len(blob) < 6:
                return []
            fake_cluster_ts = max(100000, int(round(t_sec * 1e9 / ts_scale)))
            ts_bytes = fake_cluster_ts.to_bytes(max(1, (fake_cluster_ts.bit_length() + 7) // 8), 'big')
            ts_el = b'\xe7' + bytes([0x80 | len(ts_bytes)]) + ts_bytes
            max_delta = min(24, len(blob) - 4)
            scan_order = list(range(5, min(15, max_delta))) + list(range(0, min(5, max_delta))) + list(range(15, max_delta))
            for delta in scan_order:
                if blob[delta] not in (0xA0, 0xA3):
                    continue
                beid, bp = _ebml_vint(blob, delta, keep_marker=True)
                bsize, bp = _ebml_vint(blob, bp, keep_marker=False)
                if beid in (0xA0, 0xA3) and bsize is not None and 2 <= bsize <= 65536 and bp + bsize <= len(blob):
                    inner = ts_el + blob[delta:bp + bsize]
                    n = len(inner)
                    if n < 0x3FFF:
                        sz_vint = bytes([0x40 | (n >> 8), n & 0xFF])
                    else:
                        sz_vint = bytes([0x20 | (n >> 16), (n >> 8) & 0xFF, n & 0xFF])
                    cues = parse_mkv_cluster_subtitles(b'\x1f\x43\xb6\x75' + sz_vint + inner, chosen, ts_scale)
                    if cues:
                        return [(t_sec, t_sec + max(0.5, c[1] - c[0]), c[2]) for c in cues]
            return []

        def _fetch_and_parse(entries, chunk_sz, direct_mode):
            def _entry_range(entry):
                _, abs_cluster, rel_pos = entry
                if direct_mode and rel_pos is not None:
                    start_off = abs_cluster + rel_pos
                    return start_off, start_off + chunk_sz - 1
                return abs_cluster, abs_cluster + chunk_sz - 1

            def _parse_blob(entry, blob):
                if not blob:
                    return []
                if direct_mode and entry[2] is not None:
                    return _decode_direct_cue(entry[0], blob)
                return parse_mkv_cluster_subtitles(blob, chosen, ts_scale)

            results = []
            req_timeout = (3.0, 7.5) if direct_mode else (3.5, 9.0)
            http_ok = [0]
            http_fail = [0]
            if session is not None and len(entries) > 1:
                from queue import Queue
                from requests import Session as _Sess
                # 6 concurrent Keep-Alive sessions keep 18 guided 8KiB seeks to only 3 waves (~6-9s)
                # even when cold storage seeks on 70GB 4K MKVs take 2-4s each!
                n_workers = min(6 if direct_mode else 4, len(entries))
                sess_pool = Queue()
                all_sessions = []
                for _ in range(n_workers):
                    s = _Sess()
                    s.trust_env = False
                    sess_pool.put(s)
                    all_sessions.append(s)
                try:
                    def _sample_thread(entry):
                        if cancel_fn():
                            return []
                        s = sess_pool.get()
                        try:
                            headers = dict(base_headers)
                            lo, hi = _entry_range(entry)
                            if total_size:
                                hi = min(total_size - 1, hi)
                            headers['Range'] = 'bytes=%d-%d' % (lo, hi)
                            r = s.request('GET', active_url[0], headers=headers, timeout=req_timeout, stream=True, allow_redirects=True)
                            try:
                                if r.status_code != 206:
                                    http_fail[0] += 1
                                    return []
                                blob = _read_bounded(r, hi - lo + 1)
                                http_ok[0] += 1
                                return _parse_blob(entry, blob)
                            finally:
                                r.close()
                        except Exception:
                            http_fail[0] += 1
                            return []
                        finally:
                            sess_pool.put(s)

                    with ThreadPoolExecutor(max_workers=n_workers) as pool:
                        for res in pool.map(_sample_thread, entries):
                            results.extend(res)
                finally:
                    for s in all_sessions:
                        try:
                            s.close()
                        except Exception:
                            pass
            else:
                for entry in entries:
                    if cancel_fn():
                        break
                    lo, hi = _entry_range(entry)
                    if total_size:
                        hi = min(total_size - 1, hi)
                    blob, _ = fetch_range(lo, hi)
                    if blob:
                        http_ok[0] += 1
                        results.extend(_parse_blob(entry, blob))
                    else:
                        http_fail[0] += 1
            diag['http_ok'] = http_ok[0]
            diag['http_fail'] = http_fail[0]
            return results

        _ts0 = _time.monotonic()
        if use_direct:
            selected = []
            if anchor_starts:
                corr = _correlate_mkv_cue_times(anchor_starts, direct_sub_cues)
                if corr is not None:
                    best_scale, global_off, peak_hits, third_offsets = corr
                    diag['guided'] = True
                    diag['pred_scale'] = round(best_scale, 5)
                    diag['pred_offset'] = round(global_off, 2)
                    diag['pred_hits'] = peak_hits
                    cue_ts = [e[0] for e in direct_sub_cues]

                    def _local_off(a_t):
                        for lo_a, hi_a, off_a in third_offsets:
                            if lo_a <= a_t <= hi_a:
                                return off_a
                        return global_off

                    # Pick up to 18 evenly spaced informative anchors (~90% exact match rate,
                    # needing only 8 matches) = just 3 waves across 6 Keep-Alive workers!
                    pick_anchors = _pick_evenly(anchor_starts, min(18, len(anchor_starts)))
                    seen_cue_idx = set()
                    for a_t in pick_anchors:
                        pred_t = best_scale * a_t + _local_off(a_t)
                        idx = bisect.bisect_left(cue_ts, pred_t)
                        best_i, best_diff = None, 2.5
                        for cand in (idx - 1, idx):
                            if 0 <= cand < len(cue_ts):
                                d = abs(cue_ts[cand] - pred_t)
                                if d < best_diff:
                                    best_diff = d
                                    best_i = cand
                        if best_i is not None and best_i not in seen_cue_idx:
                            seen_cue_idx.add(best_i)
                            selected.append(direct_sub_cues[best_i])
            if len(selected) < 12:
                diag['guided'] = False
                selected = _pick_evenly(direct_sub_cues, min(40, len(direct_sub_cues)))
            diag['direct_tried'] = len(selected)
            diag['chunk_kib'] = 8
            raw_cues = _fetch_and_parse(selected, 8192, True)
            if len(raw_cues) < 6 and not cancel_fn():
                # Fallback: scan full Clusters at those exact subtitle Cluster offsets
                seen_cl = set()
                cl_entries = []
                for e in direct_sub_cues:
                    if e[1] not in seen_cl:
                        seen_cl.add(e[1])
                        cl_entries.append((e[0], e[1], None))
                limit = 12 if cluster_chunk_bytes > 1572864 else max_samples
                selected = _pick_evenly(cl_entries, min(limit, len(cl_entries)))
                diag['direct_cues'] = False
                diag['chunk_kib'] = cluster_chunk_bytes // 1024
                raw_cues = _fetch_and_parse(selected, cluster_chunk_bytes, False)
        else:
            limit = 12 if cluster_chunk_bytes > 1572864 else max_samples
            selected = _pick_evenly(cues_entries, min(limit, len(cues_entries)))
            diag['chunk_kib'] = cluster_chunk_bytes // 1024
            raw_cues = _fetch_and_parse(selected, cluster_chunk_bytes, False)
        diag['t_sample_ms'] = int((_time.monotonic() - _ts0) * 1000)

        diag['raw_cues'] = len(raw_cues)
        if len(raw_cues) < 6:
            diag['reason'] = 'too_few_cues(%d)' % len(raw_cues)
            return None
        deduped = []
        seen_cues = set()
        for a, b, txt in sorted(raw_cues, key=lambda c: (c[0], c[1])):
            key = (round(a, 2), txt)
            if key in seen_cues:
                continue
            seen_cues.add(key)
            deduped.append((a, b, txt))
        srt = '\n\n'.join('%d\n%s --> %s\n%s' % (i + 1, _format_srt_time(a), _format_srt_time(b), txt)
                          for i, (a, b, txt) in enumerate(deduped)) + '\n'
        diag['reason'] = 'ok'
        return {
            'srt': srt,
            'language': chosen['language'],
            'codec': chosen['codec'],
            'track_name': chosen['name'],
            'cue_count': len(deduped),
            'partial': True,
        }
    except Exception as exc:
        diag['reason'] = 'exception:%s' % exc
        return None
    finally:
        if session is not None:
            session.close()


def _parse_stream_url(stream_url):
    raw_url, sep, pipe = str(stream_url or '').partition('|')
    parsed = urlsplit(raw_url)
    if parsed.scheme not in ('http', 'https') or not parsed.hostname:
        return None, {}
    headers = {}
    if sep and pipe:
        for key, value in parse_qsl(pipe, keep_blank_values=False):
            if key.lower() in SAFE_STREAM_HEADERS and not re.search(r'[\r\n]', key + value):
                headers[key] = value
    return raw_url, headers


def _read_bounded(response, limit):
    chunks, total = [], 0
    for chunk in response.iter_content(chunk_size=16384):
        if not chunk:
            continue
        remaining = limit - total
        if remaining <= 0:
            break
        if len(chunk) > remaining:
            chunks.append(chunk[:remaining])
            total += remaining
            break
        chunks.append(chunk)
        total += len(chunk)
        # Do NOT break when total == limit so iter_content finishes cleanly on exact-length
        # 206 Range responses and urllib3 returns the open socket to the HTTP/1.1 Keep-Alive pool!
    return b''.join(chunks)


def probe_stream(stream_url, request=None, timeout=(2.5, 4.0)):
    """Read bounded head/tail HTTP Range slices to extract hash, FPS, and duration.

    Returns None gracefully if the server does not support Range requests or is
    unreachable. Never logs or stores stream URLs or credentials.
    """
    url, base_headers = _parse_stream_url(stream_url)
    if not url:
        return None
    session = None
    if request is None:
        try:
            from requests import Session
            session = Session()
            session.trust_env = False
            request = session.request
        except Exception:
            return None

    def fetch_range(start, end):
        headers = dict(base_headers)
        headers['Range'] = 'bytes=%d-%d' % (start, end)
        resp = None
        try:
            resp = request('GET', url, headers=headers, timeout=timeout, stream=True, allow_redirects=True)
            if resp.status_code != 206:
                return None, None
            cr = resp.headers.get('Content-Range', '')
            match = re.match(r'^bytes\s+(\d+)-(\d+)/(\d+)$', cr.strip())
            if not match:
                return None, None
            total_size = int(match.group(3))
            body = _read_bounded(resp, end - start + 1)
            return body, total_size
        finally:
            if resp is not None:
                resp.close()

    try:
        head, total = fetch_range(0, PROBE_CHUNK - 1)
        if not head or not total or total < HASH_CHUNK or len(head) < HASH_CHUNK:
            return None
        tail_start = max(0, total - PROBE_CHUNK)
        tail, _ = fetch_range(tail_start, total - 1)
        if not tail or len(tail) < HASH_CHUNK:
            return None
        moviehash = compute_moviehash(total, head[:HASH_CHUNK], tail[-HASH_CHUNK:])
        meta = parse_mkv_header(head) or parse_mp4_header(head, tail) or {
            'container': 'unknown', 'duration': None, 'fps': None, 'subtitle_tracks': []}
        dur = meta['duration']
        material = 'v1:%s:%d:%s' % (moviehash, total, '%.1f' % dur if dur is not None else '')
        return {
            'size': total,
            'moviehash': moviehash,
            'container': meta['container'],
            'duration': dur,
            'fps': meta['fps'],
            'subtitle_tracks': meta['subtitle_tracks'],
            'fingerprint': hashlib.sha256(material.encode('ascii')).hexdigest(),
        }
    except Exception:
        return None
    finally:
        if session is not None:
            session.close()


def snap_fps_ratio(scale, tolerance=0.0006):
    """Snap a measured speed ratio to a standard cinema/PAL conversion if close."""
    best_label, best_ratio, best_diff = None, None, float('inf')
    for label, ratio in STANDARD_FPS_RATIOS:
        diff = abs(scale - ratio)
        if diff < best_diff:
            best_label, best_ratio, best_diff = label, ratio, diff
    if best_diff <= tolerance:
        return best_label, best_ratio
    return None, None


def fps_conversion_map(source_fps, target_fps):
    """Build an affine time_map converting filter timestamps from source_fps to target_fps."""
    src = number(source_fps, 10, 240)
    dst = number(target_fps, 10, 240)
    scale = src / dst
    if not 0.85 <= scale <= 1.15:
        raise FilterError('Framerate ratio outside supported range')
    label, snapped = snap_fps_ratio(scale, tolerance=0.0006)
    final_scale = snapped if snapped is not None else scale
    return {'mode': 'affine', 'scale': final_scale, 'offset': 0.0}, (label or '%.3f -> %.3f fps' % (src, dst))


def fit_affine_landmarks(reference1, actual1, reference2, actual2):
    """Fit constant offset or standard cinema FPS drift from two measured landmarks.

    Rejects non-standard drift ratios (strong indicator of a different editorial cut).
    """
    r1, a1 = number(reference1), timestamp(actual1)
    r2, a2 = timestamp(reference2), timestamp(actual2)
    if abs(r2 - r1) < 60:
        raise FilterError('Use a second reference at least one minute away, preferably late in the video')
    if r2 < r1:
        r1, a1, r2, a2 = r2, a2, r1, a1
    raw_scale = (a2 - a1) / (r2 - r1)
    off1, off2 = a1 - r1, a2 - r2
    if abs(off2 - off1) <= 0.25:
        avg = number((off1 + off2) / 2.0, -3600, 3600)
        return {'kind': 'constant', 'offset': avg, 'scale': 1.0, 'time_map': None,
                'label': 'Constant offset verified across 2 landmarks'}
    label, ratio = snap_fps_ratio(raw_scale, tolerance=0.0006)
    if ratio is not None and ratio != 1.0:
        o1, o2 = a1 - ratio * r1, a2 - ratio * r2
        if abs(o2 - o1) <= 0.5:
            offset = number((o1 + o2) / 2.0, -3600, 3600)
            return {'kind': 'fps_drift', 'offset': offset, 'scale': ratio,
                    'time_map': {'mode': 'affine', 'scale': ratio, 'offset': offset},
                    'label': label}
    raise FilterError(
        'The two landmarks disagree by %.2fs (implied rate %.4fx, not a standard framerate ratio). '
        'This stream is likely a different cut/edition; use Subtitle Alignment or choose a matching release.' %
        (abs(off2 - off1), raw_scale))


def parse_subtitle_cues(text):
    """Parse SRT/WebVTT text into [(start, end, mid, normalized_text, words), ...]."""
    if len(text.encode('utf-8')) > MAX_BYTES:
        raise FilterError('Subtitle file exceeds 2 MiB')
    cleaned = text.lstrip('\ufeff').replace('\r\n', '\n').strip()
    is_vtt = cleaned.startswith('WEBVTT')
    if is_vtt and 'X-TIMESTAMP-MAP' in cleaned:
        raise FilterError('Segmented WebVTT timestamp maps are not supported')
    blocks = re.split(r'\n\s*\n', cleaned)
    if is_vtt:
        header = blocks.pop(0).splitlines()
        if not re.fullmatch(r'WEBVTT(?:[ \t].*)?', header[0]) or any('-->' in line for line in header):
            raise FilterError('Invalid WebVTT header')
    cues = []
    for block in blocks:
        lines = [line for line in block.splitlines() if line.strip()]
        if not lines:
            continue
        if is_vtt and (lines[0] in ('STYLE', 'REGION', 'NOTE') or lines[0].startswith(('NOTE ', 'NOTE\t'))):
            continue
        if lines and (lines[0].strip().isdigit() or (is_vtt and '-->' not in lines[0])):
            lines.pop(0)
        if len(lines) < 2 or '-->' not in lines[0]:
            continue
        times = lines.pop(0).split('-->')
        if len(times) != 2:
            continue
        if is_vtt:
            parts = times[1].strip().split()
            if not parts:
                continue
            times[1] = parts[0]
        try:
            start, end = timestamp(times[0].strip()), timestamp(times[1].strip())
        except FilterError:
            continue
        if end <= start:
            continue
        raw = unescape(re.sub(r'<[^>]*>|\{[^}]*\}|\[[^\]]*\]|\([^)]*\)', ' ', ' '.join(lines)))
        raw = re.sub(r'^[A-Z0-9 ._-]{2,20}:\s*', '', raw.strip())
        norm = unicodedata.normalize('NFKC', raw).casefold()
        words = re.findall(r'[a-z0-9]+', norm)
        if not words:
            continue
        cues.append((start, end, (start + end) / 2.0, ' '.join(words), tuple(words)))
    if not cues:
        raise FilterError('No usable dialogue cues found in subtitle file')
    return cues


def _lis_pairs(pairs):
    """Longest strictly increasing subsequence in dst_mid for sorted (src, dst) pairs."""
    if not pairs:
        return []
    tails = []
    tail_idx = []
    prev = [-1] * len(pairs)
    for i, (_, dst) in enumerate(pairs):
        pos = bisect.bisect_left(tails, dst)
        if pos == len(tails):
            tails.append(dst)
            tail_idx.append(i)
        else:
            tails[pos] = dst
            tail_idx[pos] = i
        if pos > 0:
            prev[i] = tail_idx[pos - 1]
    out = []
    k = tail_idx[-1]
    while k >= 0:
        out.append(pairs[k])
        k = prev[k]
    out.reverse()
    return out


def _match_dialogue_cues(src_cues, dst_cues):
    """Match unambiguous dialogue cues between source (filter) and target (stream) SRTs."""
    # Filter to informative dialogue cues (>= 3 words or >= 16 chars).
    src_info = [c for c in src_cues if len(c[4]) >= 3 or len(c[3]) >= 16]
    dst_info = [c for c in dst_cues if len(c[4]) >= 3 or len(c[3]) >= 16]
    if not src_info or not dst_info:
        return []

    src_counts = {}
    for _, _, _, text, _ in src_info:
        src_counts[text] = src_counts.get(text, 0) + 1
    dst_exact = {}
    for idx, (_, _, _, text, _) in enumerate(dst_info):
        dst_exact.setdefault(text, []).append(idx)

    shingle_index = {}
    for idx, (_, _, _, _, words) in enumerate(dst_info):
        if len(words) < 3:
            continue
        seen = set()
        for i in range(len(words) - 2):
            shingle = (words[i], words[i + 1], words[i + 2])
            if shingle not in seen:
                seen.add(shingle)
                shingle_index.setdefault(shingle, []).append(idx)
    # Ignore very common 3-word phrases that appear > 3 times.
    shingle_index = {k: v for k, v in shingle_index.items() if len(v) <= 3}

    raw_matches = []
    used_dst = {}
    for _, _, smid, stext, swords in src_info:
        if src_counts.get(stext, 0) != 1:
            continue
        exact_hits = dst_exact.get(stext)
        if exact_hits and len(exact_hits) == 1:
            didx = exact_hits[0]
            raw_matches.append((smid, dst_info[didx][2], 1.0, didx))
            used_dst[didx] = used_dst.get(didx, 0) + 1
            continue
        if len(swords) < 3:
            continue
        counts = {}
        for i in range(len(swords) - 2):
            for didx in shingle_index.get((swords[i], swords[i + 1], swords[i + 2]), ()):
                counts[didx] = counts.get(didx, 0) + 1
        if not counts:
            continue
        sset = set(swords)
        scored = []
        for didx, hits in counts.items():
            if len(swords) >= 4 and hits < 2:
                continue
            dset = set(dst_info[didx][4])
            jaccard = len(sset & dset) / float(len(sset | dset))
            if jaccard >= 0.60:
                scored.append((jaccard, didx))
        if not scored:
            continue
        scored.sort(reverse=True)
        if len(scored) > 1 and scored[0][0] - scored[1][0] < 0.15:
            continue
        didx = scored[0][1]
        raw_matches.append((smid, dst_info[didx][2], scored[0][0], didx))
        used_dst[didx] = used_dst.get(didx, 0) + 1

    # Drop any target cue claimed by multiple source cues; deduplicate source timestamps.
    unique = []
    last_src = -1.0
    for smid, dmid, _, didx in sorted(raw_matches, key=lambda x: x[0]):
        if used_dst.get(didx, 0) != 1 or smid <= last_src:
            continue
        unique.append((smid, dmid))
        last_src = smid
    return _lis_pairs(unique)


def _fit_single_affine(pairs):
    """RANSAC affine fit over monotonic (src, dst) pairs."""
    n = len(pairs)
    span = pairs[-1][0] - pairs[0][0]
    min_sep = max(30.0, span * 0.2)
    step = max(1, n // 24)
    candidates = []
    # Always test standard cinema ratios with median offsets first.
    for _, ratio in STANDARD_FPS_RATIOS:
        med_off = statistics.median(d - ratio * s for s, d in pairs)
        candidates.append((ratio, med_off))
    for i in range(0, n, step):
        for j in range(i + 1, n, step):
            ds = pairs[j][0] - pairs[i][0]
            if ds < min_sep:
                continue
            slope = (pairs[j][1] - pairs[i][1]) / ds
            if not 0.90 <= slope <= 1.10:
                continue
            _, snapped = snap_fps_ratio(slope, tolerance=0.0008)
            sc = snapped if snapped is not None else slope
            off = pairs[i][1] - sc * pairs[i][0]
            candidates.append((sc, off))
    best_inliers, best_model = [], (1.0, 0.0)
    for sc, off in candidates:
        inliers = [(s, d) for s, d in pairs if abs(d - (sc * s + off)) <= 0.5]
        if len(inliers) > len(best_inliers):
            best_inliers = inliers
            best_model = (sc, off)
    if not best_inliers:
        return None
    # Refine offset using median on inliers; refine slope via least-squares then snap.
    xs = [s for s, _ in best_inliers]
    ys = [d for _, d in best_inliers]
    mx, my = statistics.mean(xs), statistics.mean(ys)
    denom = sum((x - mx) ** 2 for x in xs)
    raw_slope = sum((x - mx) * (y - my) for x, y in zip(xs, ys)) / denom if denom > 0 else best_model[0]
    label, snapped = snap_fps_ratio(raw_slope, tolerance=0.0008)
    scale = snapped if snapped is not None else raw_slope
    offset = statistics.median(y - scale * x for x, y in zip(xs, ys))
    residuals = [abs(d - (scale * s + offset)) for s, d in pairs]
    inlier_flags = [r <= 0.5 for r in residuals]
    # Check for any contiguous cluster of >= 3 outliers (indicates a real cut/shift!).
    max_outlier_run, run = 0, 0
    for ok in inlier_flags:
        if ok:
            run = 0
        else:
            run += 1
            if run > max_outlier_run:
                max_outlier_run = run
    inlier_ratio = sum(inlier_flags) / float(n)
    med_err = statistics.median(r for r, ok in zip(residuals, inlier_flags) if ok)
    return {
        'scale': scale,
        'offset': offset,
        'fps_label': label if (label and scale != 1.0) else None,
        'inlier_ratio': inlier_ratio,
        'max_outlier_run': max_outlier_run,
        'median_error': med_err,
        'inlier_count': sum(inlier_flags),
    }


def _estimate_base_scale(pairs):
    """Estimate underlying FPS scale from local pair slopes (immune to cut jumps)."""
    slopes = []
    n = len(pairs)
    for i in range(n):
        s1, d1 = pairs[i]
        for j in range(i + 1, min(n, i + 12)):
            ds = pairs[j][0] - s1
            if 15.0 <= ds <= 400.0:
                slope = (pairs[j][1] - d1) / ds
                if 0.92 <= slope <= 1.08:
                    slopes.append(slope)
    if not slopes:
        return 1.0, None
    med = statistics.median(slopes)
    label, snapped = snap_fps_ratio(med, tolerance=0.0012)
    if snapped is not None:
        return snapped, (label if snapped != 1.0 else None)
    return 1.0, None


def align_subtitles(source_srt, target_srt):
    """Compute a verified affine or piecewise warp mapping source_srt -> target_srt.

    Handles constant studio-bumper offsets, PAL 25fps / 24fps framerate drift,
    broadcast commercial shifts, and Theatrical <-> Extended editorial cuts while
    reporting unreviewed extra-footage gaps explicitly.
    """
    src_cues = parse_subtitle_cues(source_srt)
    dst_cues = parse_subtitle_cues(target_srt)
    src_span = src_cues[-1][1] - src_cues[0][0]
    min_anchors = 8 if src_span >= 600 else 4
    pairs = _match_dialogue_cues(src_cues, dst_cues)
    if len(pairs) < min_anchors:
        raise FilterError(
            'Could not find enough matching dialogue lines between the two subtitle files '
            '(%d found, need at least %d). Verify both subtitles belong to the same title and language.' %
            (len(pairs), min_anchors))
    matched_span = pairs[-1][0] - pairs[0][0]
    if src_span > 0 and matched_span < src_span * 0.25:
        raise FilterError('Matched dialogue spans too little of the video to align safely')

    affine = _fit_single_affine(pairs)
    affine_strong = bool(
        affine and affine['inlier_count'] >= min_anchors and affine['max_outlier_run'] < 3
        and (
            (affine['inlier_ratio'] >= 0.85 and affine['median_error'] <= 0.5)
            or (affine['inlier_ratio'] >= 0.75 and affine['median_error'] <= 0.35)
        )
    )
    if affine_strong:
        scale, offset = affine['scale'], affine['offset']
        time_map = {'mode': 'affine', 'scale': scale, 'offset': offset}
        rate_note = ' | ' + affine['fps_label'] if affine['fps_label'] else ''
        return {
            'time_map': time_map,
            'anchor_count': affine['inlier_count'],
            'median_error': affine['median_error'],
            'detected_fps_change': affine['fps_label'],
            'cut_jumps': [],
            'unreviewed_gaps': [],
            'summary': 'Dialogue alignment: %d anchors, median error %.2fs, offset %+.2fs%s' % (
                affine['inlier_count'], affine['median_error'], offset, rate_note),
        }

    # Piecewise regime segmentation for commercial breaks or different editorial cuts.
    base_scale, fps_label = _estimate_base_scale(pairs)
    residuals = [d - base_scale * s for s, d in pairs]
    raw_plateaus = []
    current = [(pairs[0][0], pairs[0][1], residuals[0])]
    for (s, d), r in zip(pairs[1:], residuals[1:]):
        cur_med = statistics.median(item[2] for item in current)
        if abs(r - cur_med) <= 0.65:
            current.append((s, d, r))
        else:
            raw_plateaus.append(current)
            current = [(s, d, r)]
    raw_plateaus.append(current)

    min_cluster = 3 if len(pairs) >= 12 else 2
    plateaus = [p for p in raw_plateaus if len(p) >= min_cluster]
    if not plateaus:
        raise FilterError('Dialogue alignment did not find consistent timing segments; check editions')

    # Merge adjacent plateaus whose medians agree after noise removal.
    merged = [plateaus[0]]
    for p in plateaus[1:]:
        prev_med = statistics.median(item[2] for item in merged[-1])
        cur_med = statistics.median(item[2] for item in p)
        if abs(cur_med - prev_med) <= 0.65:
            merged[-1] = merged[-1] + p
        else:
            merged.append(p)

    # Build clean monotonic knots and detect editorial jumps / unreviewed extra footage.
    knots = []
    cut_jumps = []
    unreviewed_gaps = []
    all_errors = []
    total_anchors = 0
    prev_end_dst = None
    prev_med = None
    for p in merged:
        med = statistics.median(item[2] for item in p)
        total_anchors += len(p)
        for s, d, _ in p:
            all_errors.append(abs(d - (base_scale * s + med)))
        p_knots = [(p[0][0], base_scale * p[0][0] + med)]
        if p[-1][0] > p[0][0] + 1.0:
            p_knots.append((p[-1][0], base_scale * p[-1][0] + med))
        if prev_med is not None:
            delta = med - prev_med
            if abs(delta) >= 1.0:
                cut_jumps.append((prev_end_dst, p_knots[0][1], delta))
            if delta > 3.0:
                unreviewed_gaps.append((prev_end_dst, p_knots[0][1], delta))
        for ks, kd in p_knots:
            if knots and (ks <= knots[-1][0] + 0.01 or kd <= knots[-1][1] + 0.01):
                continue
            knots.append((ks, kd))
        prev_end_dst = p_knots[-1][1]
        prev_med = med

    if total_anchors < min_anchors or len(knots) < 2:
        raise FilterError('Not enough consistent dialogue segments to build a piecewise timing map')
    med_err = statistics.median(all_errors)
    if med_err > 0.5:
        raise FilterError('Dialogue timing residuals are too high (median %.2fs) for safe alignment' % med_err)

    rate_note = ' | ' + fps_label if fps_label else ''
    gap_note = ' | WARNING: %d extra-footage gap(s) detected in stream' % len(unreviewed_gaps) if unreviewed_gaps else ''
    return {
        'time_map': {'mode': 'piecewise', 'scale': base_scale, 'anchors': knots},
        'anchor_count': total_anchors,
        'median_error': med_err,
        'detected_fps_change': fps_label,
        'cut_jumps': cut_jumps,
        'unreviewed_gaps': unreviewed_gaps,
        'summary': 'Piecewise dialogue alignment: %d anchors across %d segments, median error %.2fs%s%s' % (
            total_anchors, len(merged), med_err, rate_note, gap_note),
    }
