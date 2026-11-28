"""Tests for Tier 1 + Tier 2 version-agnostic alignment (Range probe, moviehash, FPS drift, dialogue warp)."""
import base64
from io import BytesIO
from pathlib import Path
import random
import struct
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'omega/plugin.video.umbrella'))
from resources.lib.modules import family_filters as f
from resources.lib.modules import family_filter_alignment as align
from resources.lib.modules import family_filter_audit as audit
from resources.lib.modules import family_filter_subtitles as sub
from resources.lib.modules import family_filter_sync as sync
from resources.lib.modules import family_filter_timing as timing
import test_family_filters as integration

try:
    from PIL import Image
except ImportError:
    Image = None


def _ebml_size(n):
    if n < 0x7F:
        return bytes([0x80 | n])
    if n < 0x3FFF:
        return struct.pack('>H', 0x4000 | n)
    return struct.pack('>I', 0x10000000 | n)


def _ebml_elem(eid_bytes, payload):
    return eid_bytes + _ebml_size(len(payload)) + payload


def make_synthetic_mkv(duration_sec=5400.0, fps=23.976023976023978):
    """Build a minimal valid MKV header with Duration, video FPS, and an SRT track."""
    ebml = _ebml_elem(b'\x1a\x45\xdf\xa3', _ebml_elem(b'\x42\x86', b'\x01'))
    ts_scale = _ebml_elem(b'\x2a\xd7\xb1', struct.pack('>I', 1000000))
    dur = _ebml_elem(b'\x44\x89', struct.pack('>d', duration_sec * 1000.0))
    info = _ebml_elem(b'\x15\x49\xa9\x66', ts_scale + dur)
    default_dur = int(round(1e9 / fps))
    vid_entry = _ebml_elem(
        b'\xae',
        _ebml_elem(b'\x83', b'\x01') +
        _ebml_elem(b'\x23\xe3\x83', struct.pack('>Q', default_dur)) +
        _ebml_elem(b'\x86', b'V_MPEG4/ISO/AVC')
    )
    sub_entry = _ebml_elem(
        b'\xae',
        _ebml_elem(b'\x83', b'\x11') +
        _ebml_elem(b'\x86', b'S_TEXT/UTF8') +
        _ebml_elem(b'\x22\xb5\x9c', b'eng')
    )
    tracks = _ebml_elem(b'\x16\x54\xae\x6b', vid_entry + sub_entry)
    segment = _ebml_elem(b'\x18\x53\x80\x67', info + tracks)
    return ebml + segment


def _mp4_box(box_type, payload):
    return struct.pack('>I4s', 8 + len(payload), box_type) + payload


def make_synthetic_mp4(duration_sec=5400.0, fps=25.0, moov_at_end=False):
    ftyp = _mp4_box(b'ftyp', b'isom\x00\x00\x02\x00isommp41')
    timescale = 1000
    mvhd = _mp4_box(b'mvhd', b'\x00' * 12 + struct.pack('>II', timescale, int(round(duration_sec * timescale))) + b'\x00' * 80)
    md_scale = 25000
    sample_delta = int(round(md_scale / fps))
    hdlr = _mp4_box(b'hdlr', b'\x00' * 8 + b'vide' + b'\x00' * 12)
    mdhd = _mp4_box(b'mdhd', b'\x00' * 12 + struct.pack('>II', md_scale, int(round(duration_sec * md_scale))) + b'\x00' * 4)
    stts = _mp4_box(b'stts', b'\x00' * 4 + struct.pack('>III', 1, 1000, sample_delta))
    stbl = _mp4_box(b'stbl', stts)
    minf = _mp4_box(b'minf', stbl)
    mdia = _mp4_box(b'mdia', mdhd + hdlr + minf)
    trak = _mp4_box(b'trak', mdia)
    moov = _mp4_box(b'moov', mvhd + trak)
    if moov_at_end:
        return ftyp + b'\x00' * 200, b'\x00' * 200 + moov
    return ftyp + moov, b''


def make_srt(cues):
    """Build SRT text from [(start, end, text), ...]."""
    def fmt(sec):
        ms = int(round(sec * 1000))
        h, ms = divmod(ms, 3600000)
        m, ms = divmod(ms, 60000)
        s, ms = divmod(ms, 1000)
        return '%02d:%02d:%02d,%03d' % (h, m, s, ms)
    return '\n\n'.join('%d\n%s --> %s\n%s' % (i + 1, fmt(a), fmt(b), txt) for i, (a, b, txt) in enumerate(cues))


SAMPLE_LINES = [
    'We need to reach the northern harbor before sunset arrives',
    'Captain Reynolds left the brass compass inside the wooden locker',
    'Nobody expected the lighthouse keeper to lock the iron gate',
    'Tell the engineer to check the pressure gauge on deck three',
    'She hid the encrypted telegram underneath the parlor floorboards',
    'Three ships departed from Lisbon during the November storm',
    'The professor discovered an older manuscript behind the library wall',
    'Bring two lanterns and the folded nautical chart to the pier',
    'Our train leaves Paddington station at quarter past midnight',
    'Guard the southern bridge until the morning courier returns',
    'The clockmaker repaired the silver pendulum before the ceremony',
    'Every passenger aboard the ferry noticed the sudden fog',
    'Someone swapped the velvet briefcase inside the dining carriage',
    'Wait beside the stone fountain until the bells finish ringing',
    'The astronomer sketched the comet from the observatory balcony',
    'Remember to seal the mahogany chest before boarding the launch',
    'They found the missing ledger hidden inside the conservatory',
    'Hold the rudder steady while we cross the narrow sandbar',
    'Her brother mailed the postcard from Vienna last Tuesday',
    'The orchestra began the finale as the curtains rose slowly',
]


class StreamProbeAndHashTests(unittest.TestCase):
    def test_moviehash_deterministic_and_validates_inputs(self):
        head = bytes(range(256)) * 256
        tail = bytes(reversed(range(256))) * 256
        h1 = sync.compute_moviehash(1048576, head, tail)
        self.assertEqual(len(h1), 16)
        self.assertEqual(h1, sync.compute_moviehash(1048576, head, tail))
        self.assertNotEqual(h1, sync.compute_moviehash(1048577, head, tail))
        with self.assertRaises(f.FilterError):
            sync.compute_moviehash(100, head, tail)
        with self.assertRaises(f.FilterError):
            sync.compute_moviehash(1048576, b'short', tail)

    def test_mkv_and_mp4_header_parsing(self):
        mkv = make_synthetic_mkv(duration_sec=5432.5, fps=24000.0 / 1001.0)
        parsed = sync.parse_mkv_header(mkv)
        self.assertEqual(parsed['container'], 'mkv')
        self.assertAlmostEqual(parsed['duration'], 5432.5, places=2)
        self.assertAlmostEqual(parsed['fps'], 23.976, places=2)
        self.assertEqual(parsed['subtitle_tracks'], [{'codec': 'S_TEXT/UTF8', 'language': 'eng'}])

        for moov_at_end in (False, True):
            with self.subTest(moov_at_end=moov_at_end):
                head, tail = make_synthetic_mp4(duration_sec=6120.0, fps=25.0, moov_at_end=moov_at_end)
                mp4 = sync.parse_mp4_header(head, tail)
                self.assertEqual(mp4['container'], 'mp4')
                self.assertAlmostEqual(mp4['duration'], 6120.0, places=1)
                self.assertAlmostEqual(mp4['fps'], 25.0, places=2)

    def test_probe_stream_uses_two_bounded_range_requests_and_forwards_pipe_headers(self):
        mkv = make_synthetic_mkv(duration_sec=7200.0, fps=25.0)
        head = (mkv + b'\x11' * sync.PROBE_CHUNK)[:sync.PROBE_CHUNK]
        tail = b'\x22' * sync.PROBE_CHUNK
        total = 5000000
        calls = []

        def fake_request(method, url, headers=None, **kwargs):
            calls.append((method, url, dict(headers or {})))
            rng = headers['Range']
            if rng == 'bytes=0-131071':
                return Mock(status_code=206, headers={'Content-Range': 'bytes 0-131071/%d' % total},
                            iter_content=Mock(return_value=iter([head])))
            return Mock(status_code=206, headers={'Content-Range': 'bytes %d-%d/%d' % (total - sync.PROBE_CHUNK, total - 1, total)},
                        iter_content=Mock(return_value=iter([tail])))

        info = sync.probe_stream('https://cdn.example/video.mkv?tok=1|User-Agent=KodiTest&X-Ignore=bad', request=fake_request)
        self.assertIsNotNone(info)
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[0][2]['User-Agent'], 'KodiTest')
        self.assertNotIn('X-Ignore', calls[0][2])
        self.assertEqual(info['container'], 'mkv')
        self.assertEqual(info['size'], total)
        self.assertAlmostEqual(info['fps'], 25.0, places=2)
        self.assertAlmostEqual(info['duration'], 7200.0, places=1)
        self.assertEqual(info['moviehash'], sync.compute_moviehash(total, head[:65536], tail[-65536:]))
        # Graceful None when Range is unsupported (HTTP 200).
        no_range = sync.probe_stream('https://cdn.example/video.mkv',
                                     request=Mock(return_value=Mock(status_code=200, headers={})))
        self.assertIsNone(no_range)


class AffineAndTimeMapTests(unittest.TestCase):
    def test_fit_affine_detects_constant_pal_drift_and_rejects_editorial_cut(self):
        const = sync.fit_affine_landmarks(100, '105.0', '3700', '3705.1')
        self.assertEqual(const['kind'], 'constant')
        self.assertIsNone(const['time_map'])
        self.assertAlmostEqual(const['offset'], 5.05, places=2)

        # PAL 25fps speedup of 23.976fps film + 12.0s studio bumper.
        pal_ratio = (24000.0 / 1001.0) / 25.0
        a1 = pal_ratio * 100.0 + 12.0
        a2 = pal_ratio * 5000.0 + 12.0
        pal = sync.fit_affine_landmarks(100.0, '%.3f' % a1, '5000.0', '%.3f' % a2)
        self.assertEqual(pal['kind'], 'fps_drift')
        self.assertAlmostEqual(pal['scale'], pal_ratio, places=6)
        self.assertAlmostEqual(pal['offset'], 12.0, places=2)
        self.assertIn('PAL speedup', pal['label'])

        # Arbitrary 180s jump mid-movie (different editorial cut) must be rejected cleanly.
        with self.assertRaisesRegex(f.FilterError, 'different cut'):
            sync.fit_affine_landmarks(100, '105', '3700', '3885')

    def test_compile_timeline_and_audit_rows_apply_affine_and_piecewise_maps(self):
        doc = f.document([f.segment(100, 110, 'skip', 'violence', 'high', 'Scene 1'),
                          f.segment(2000, 2010, 'mute', 'language', 'high', 'Scene 2')], 'test')
        tmap = {'mode': 'affine', 'scale': 0.96, 'offset': 10.0}
        tl = f.compile_timeline(doc, padding=0, mute=True, time_map=tmap)
        self.assertEqual(tl['skip'], [(106.0, 115.6)])
        self.assertEqual(tl['mute'], [(1930.0, 1939.6)])
        rows = audit.audit_rows(doc, padding=0, mute=True, time_map=tmap)
        self.assertEqual((rows[0]['start'], rows[0]['end']), (106.0, 115.6))

        pw = {'mode': 'piecewise', 'scale': 1.0, 'anchors': [(50, 55), (1000, 1005), (1100, 1225), (3000, 3125)]}
        tl_pw = f.compile_timeline(doc, padding=0, mute=True, time_map=pw)
        self.assertEqual(tl_pw['skip'], [(105.0, 115.0)])
        self.assertEqual(tl_pw['mute'], [(2125.0, 2135.0)])


class SubtitleDialogueWarpTests(unittest.TestCase):
    def _base_cues(self):
        return [(60 + i * 240, 64 + i * 240, text) for i, text in enumerate(SAMPLE_LINES)]

    def test_constant_bumper_offset_alignment(self):
        src = self._base_cues()
        dst = [(s + 14.5, e + 14.5, txt) for s, e, txt in src]
        report = sync.align_subtitles(make_srt(src), make_srt(dst))
        self.assertEqual(report['time_map']['mode'], 'affine')
        self.assertAlmostEqual(report['time_map']['scale'], 1.0, places=5)
        self.assertAlmostEqual(report['time_map']['offset'], 14.5, places=2)
        self.assertEqual(report['unreviewed_gaps'], [])

    def test_pal_25fps_speedup_with_intro_offset(self):
        pal_ratio = (24000.0 / 1001.0) / 25.0
        src = self._base_cues()
        dst = [(s * pal_ratio + 8.2, e * pal_ratio + 8.2, txt) for s, e, txt in src]
        report = sync.align_subtitles(make_srt(src), make_srt(dst))
        self.assertEqual(report['time_map']['mode'], 'affine')
        self.assertAlmostEqual(report['time_map']['scale'], pal_ratio, places=5)
        self.assertAlmostEqual(report['time_map']['offset'], 8.2, places=2)
        self.assertIn('PAL speedup', report['detected_fps_change'])
        self.assertAlmostEqual(f.map_time(3000.0, report['time_map']), 3000.0 * pal_ratio + 8.2, places=1)

    def test_extended_cut_piecewise_warp_and_unreviewed_gap_warning(self):
        src = self._base_cues()
        # Insert 120 seconds of brand-new extended-cut dialogue after cue 9 (t ~ 2220s).
        dst = []
        for idx, (s, e, txt) in enumerate(src):
            shift = 5.0 if idx < 10 else 125.0
            if idx == 10:
                dst.append((2300.0, 2304.0, 'Brand new extended cut dialogue never seen in theatrical release'))
                dst.append((2350.0, 2354.0, 'Another exclusive scene added only in the director edition'))
            dst.append((s + shift, e + shift, txt))
        report = sync.align_subtitles(make_srt(src), make_srt(dst))
        self.assertEqual(report['time_map']['mode'], 'piecewise')
        self.assertAlmostEqual(f.map_time(500.0, report['time_map']), 505.0, places=1)
        self.assertAlmostEqual(f.map_time(3500.0, report['time_map']), 3625.0, places=1)
        self.assertEqual(len(report['unreviewed_gaps']), 1)
        self.assertAlmostEqual(report['unreviewed_gaps'][0][2], 120.0, places=1)

    def test_unrelated_subtitles_rejected_fail_closed(self):
        src = make_srt(self._base_cues())
        other = make_srt([(60 + i * 240, 64 + i * 240, 'Completely unrelated documentary sentence number %d about penguins' % i)
                          for i in range(20)])
        with self.assertRaisesRegex(f.FilterError, 'matching dialogue'):
            sync.align_subtitles(src, other)

    def test_pure_python_extract_mkv_subtitles_zlib_and_aligns_offset(self):
        import re
        import zlib as _zlib

        def ebml_vint_size(n):
            if n < 0x7F:
                return bytes([0x80 | n])
            if n < 0x3FFF:
                return bytes([0x40 | (n >> 8), n & 0xFF])
            return bytes([0x20 | (n >> 16), (n >> 8) & 0xFF, n & 0xFF])

        def el(eid_bytes, payload):
            return eid_bytes + ebml_vint_size(len(payload)) + payload

        def uint_bytes(val):
            if val == 0:
                return b'\x00'
            out = []
            while val:
                out.append(val & 0xFF)
                val >>= 8
            return bytes(reversed(out))

        # Build a realistic Matroska MKV with SeekHead, Info, Tracks (track 2 = rus, track 3 = eng zlib S_TEXT/UTF8),
        # 12 shifted (+10.0s) Clusters, and trailing Cues index!
        base_cues = self._base_cues()[:12]
        info_el = el(b'\x15\x49\xa9\x66', el(b'\x2a\xd7\xb1', uint_bytes(1000000)))
        rus_track = el(b'\xae',
            el(b'\xd7', b'\x02') + el(b'\x83', b'\x11') + el(b'\x86', b'S_TEXT/UTF8') + el(b'\x22\xb5\x9c', b'rus'))
        eng_comp = el(b'\x6d\x80', el(b'\x62\x40', el(b'\x50\x34', el(b'\x42\x54', b'\x00'))))
        # Omit Language (0x22B59C) on the English track — RFC 9559 Matroska spec defaults omitted Language to "eng"!
        eng_track = el(b'\xae',
            el(b'\xd7', b'\x03') + el(b'\x83', b'\x11') + el(b'\x86', b'S_TEXT/UTF8')
            + el(b'\x53\x6e', b'English Full') + eng_comp)
        tracks_el = el(b'\x16\x54\xae\x6b', rus_track + eng_track)

        clusters = bytearray()
        cue_points = bytearray()
        # Placeholder SeekHead padded to fixed length after calculating Cues offset
        # Layout inside Segment: Info + Tracks + Clusters + Cues (SeekHead omitted -> tail Cues fallback OR included!)
        prefix_body = info_el + tracks_el
        for s, e, txt in base_cues:
            shifted_ms = int(round((s + 10.0) * 1000))
            dur_ms = int(round((e - s) * 1000))
            cluster_rel_pos = len(prefix_body) + len(clusters)
            comp_payload = _zlib.compress(txt.encode('utf-8'))
            # Block: track 3 (vint 0x83), rel_ts=0 (0x0000), flags=0x00, compressed text
            blk = b'\x83\x00\x00\x00' + comp_payload
            bg = el(b'\xa0', el(b'\xa1', blk) + el(b'\x9b', uint_bytes(dur_ms)))
            cluster_el = el(b'\x1f\x43\xb6\x75', el(b'\xe7', uint_bytes(shifted_ms)) + bg)
            clusters.extend(cluster_el)
            cue_points.extend(el(b'\xbb',
                el(b'\xb3', uint_bytes(shifted_ms))
                + el(b'\xb7', el(b'\xf1', uint_bytes(cluster_rel_pos)))))
        cues_el = el(b'\x1c\x53\xbb\x6b', bytes(cue_points))
        ebml_hdr = el(b'\x1a\x45\xdf\xa3', el(b'\x42\x82', b'matroska'))
        seg_body = prefix_body + bytes(clusters) + cues_el
        mkv_bytes = ebml_hdr + b'\x18\x53\x80\x67' + ebml_vint_size(len(seg_body)) + seg_body

        def fake_range_req(method, url, headers=None, **kw):
            rng = (headers or {}).get('Range', '')
            m = re.match(r'^bytes=(\d+)-(\d+)$', rng)
            lo, hi = int(m.group(1)), min(len(mkv_bytes) - 1, int(m.group(2)))
            chunk = mkv_bytes[lo:hi + 1]
            return Mock(
                status_code=206,
                headers={'Content-Range': 'bytes %d-%d/%d' % (lo, hi, len(mkv_bytes))},
                iter_content=lambda chunk_size=16384: [chunk],
                close=Mock(),
            )

        res = sync.extract_mkv_subtitles('https://cdn.example/Titanic.4K.HEVC.mkv', language='en', request=fake_range_req)
        self.assertIsNotNone(res)
        self.assertTrue(res['partial'])
        self.assertEqual(res['language'], 'eng')
        self.assertEqual(res['cue_count'], 12)
        report = sync.align_subtitles(make_srt(base_cues), res['srt'])
        self.assertAlmostEqual(report['time_map']['offset'], 10.0, delta=0.1)

    def test_pure_python_extract_mkv_subtitles_cue_relative_position_and_bcp47(self):
        import re

        def ebml_vint_size(n):
            if n < 0x7F:
                return bytes([0x80 | n])
            if n < 0x3FFF:
                return bytes([0x40 | (n >> 8), n & 0xFF])
            return bytes([0x20 | (n >> 16), (n >> 8) & 0xFF, n & 0xFF])

        def el(eid_bytes, payload):
            return eid_bytes + ebml_vint_size(len(payload)) + payload

        def uint_bytes(val):
            if val == 0:
                return b'\x00'
            out = []
            while val:
                out.append(val & 0xFF)
                val >>= 8
            return bytes(reversed(out))

        # Build an MKV with LanguageBCP47="en-US", 12-byte Cluster headers (8-byte VINT size),
        # dummy audio SimpleBlocks before each subtitle BlockGroup, and RFC 9559 CueTrack +
        # CueRelativePosition (relative to Cluster payload start, NOT Cluster element start!).
        base_cues = self._base_cues()[:12]
        info_el = el(b'\x15\x49\xa9\x66', el(b'\x2a\xd7\xb1', uint_bytes(1000000)))
        eng_track = el(b'\xae',
            el(b'\xd7', b'\x05') + el(b'\x83', b'\x11') + el(b'\x86', b'S_TEXT/UTF8')
            + el(b'\x22\xb5\x9d', b'en-US') + el(b'\x53\x6e', b'English SDH'))
        tracks_el = el(b'\x16\x54\xae\x6b', eng_track)
        prefix_body = info_el + tracks_el

        clusters = bytearray()
        cue_points = bytearray()
        for s, e, txt in base_cues:
            shifted_ms = int(round((s - 7.0) * 1000))
            dur_ms = int(round((e - s) * 1000))
            cluster_rel_pos = len(prefix_body) + len(clusters)
            ts_el = el(b'\xe7', uint_bytes(shifted_ms))
            # Put 3 dummy audio/video SimpleBlocks (track 1) BEFORE the subtitle BlockGroup
            dummy_blk = el(b'\xa3', b'\x81\x00\x00\x80' + b'\x55' * 120)
            before_sub = ts_el + dummy_blk * 3
            # RFC 9559: CueRelativePosition is byte offset from first byte of Cluster payload data!
            cue_rel_pos = len(before_sub)
            # Negative rel_ts (-500ms) inside block to verify exact CueTime handling
            blk = b'\x85' + struct.pack('>h', -500) + b'\x00' + txt.encode('utf-8')
            bg = el(b'\xa0', el(b'\xa1', blk) + el(b'\x9b', uint_bytes(dur_ms)))
            cluster_payload = before_sub + bg
            # 8-byte VINT size header (12 bytes total Cluster header, just like MKVToolNix!)
            size8 = struct.pack('>Q', (1 << 56) | len(cluster_payload))
            cluster_el = b'\x1f\x43\xb6\x75' + size8 + cluster_payload
            clusters.extend(cluster_el)
            cue_points.extend(el(b'\xbb',
                el(b'\xb3', uint_bytes(shifted_ms))
                + el(b'\xb7', el(b'\xf7', b'\x05') + el(b'\xf1', uint_bytes(cluster_rel_pos)) + el(b'\xf0', uint_bytes(cue_rel_pos)))))

        cues_el = el(b'\x1c\x53\xbb\x6b', bytes(cue_points))
        ebml_hdr = el(b'\x1a\x45\xdf\xa3', el(b'\x42\x82', b'matroska'))
        seg_body = prefix_body + bytes(clusters) + cues_el
        mkv_bytes = ebml_hdr + b'\x18\x53\x80\x67' + ebml_vint_size(len(seg_body)) + seg_body

        range_sizes = []
        def fake_range_req(method, url, headers=None, **kw):
            rng = (headers or {}).get('Range', '')
            m = re.match(r'^bytes=(\d+)-(\d+)$', rng)
            lo, hi = int(m.group(1)), min(len(mkv_bytes) - 1, int(m.group(2)))
            range_sizes.append(int(m.group(2)) - int(m.group(1)) + 1)
            chunk = mkv_bytes[lo:hi + 1]
            return Mock(
                status_code=206,
                headers={'Content-Range': 'bytes %d-%d/%d' % (lo, hi, len(mkv_bytes))},
                iter_content=lambda chunk_size=16384: [chunk],
                close=Mock(),
            )

        diag = {}
        res = sync.extract_mkv_subtitles('https://cdn.example/Titanic.BCP47.mkv', language='en',
                                         request=fake_range_req, diagnostics=diag)
        self.assertIsNotNone(res)
        self.assertTrue(diag.get('direct_cues'))
        self.assertEqual(diag.get('chunk_kib'), 8)
        self.assertEqual(res['cue_count'], 12)
        # All 12 cue reads used tiny <=8 KiB direct Range fetches (not multi-MiB clusters!)
        self.assertGreaterEqual(len(range_sizes), 13)
        self.assertTrue(all(sz <= 8192 for sz in range_sizes[1:]))
        report = sync.align_subtitles(make_srt(base_cues), res['srt'])
        self.assertAlmostEqual(report['time_map']['offset'], -7.0, delta=0.1)

    def test_anchor_guided_mkv_correlation_matches_sparse_anchors_among_dense_mkv_cues(self):
        import re

        def ebml_vint_size(n):
            if n < 0x7F:
                return bytes([0x80 | n])
            if n < 0x3FFF:
                return bytes([0x40 | (n >> 8), n & 0xFF])
            return bytes([0x20 | (n >> 16), (n >> 8) & 0xFF, n & 0xFF])

        def el(eid_bytes, payload):
            return eid_bytes + ebml_vint_size(len(payload)) + payload

        def uint_bytes(val):
            if val == 0:
                return b'\x00'
            out = []
            while val:
                out.append(val & 0xFF)
                val >>= 8
            return bytes(reversed(out))

        # Build a realistic dense MKV with 200 subtitle cues (shifted by -10.0s),
        # while CleanCut's sparse anchor_srt only has 20 cues (10% of the MKV!).
        all_cues = []
        anchor_cues = []
        for idx in range(200):
            base_s = 60.0 + idx * 15.0
            if idx % 10 == 0 and (idx // 10) < len(SAMPLE_LINES):
                txt = SAMPLE_LINES[idx // 10]
                anchor_cues.append((base_s, base_s + 3.0, txt))
            else:
                txt = 'Filler background conversation cue number %d aboard ship' % idx
            all_cues.append((base_s - 10.0, base_s - 7.0, txt))

        info_el = el(b'\x15\x49\xa9\x66', el(b'\x2a\xd7\xb1', uint_bytes(1000000)))
        eng_track = el(b'\xae', el(b'\xd7', b'\x04') + el(b'\x83', b'\x11') + el(b'\x86', b'S_TEXT/UTF8'))
        prefix_body = info_el + el(b'\x16\x54\xae\x6b', eng_track)
        clusters = bytearray()
        cue_points = bytearray()
        for s, e, txt in all_cues:
            ms = int(round(s * 1000))
            dur_ms = int(round((e - s) * 1000))
            cl_pos = len(prefix_body) + len(clusters)
            ts_el = el(b'\xe7', uint_bytes(ms))
            blk = b'\x84\x00\x00\x00' + txt.encode('utf-8')
            bg = el(b'\xa0', el(b'\xa1', blk) + el(b'\x9b', uint_bytes(dur_ms)))
            payload = ts_el + bg
            clusters.extend(b'\x1f\x43\xb6\x75' + struct.pack('>Q', (1 << 56) | len(payload)) + payload)
            cue_points.extend(el(b'\xbb',
                el(b'\xb3', uint_bytes(ms))
                + el(b'\xb7', el(b'\xf7', b'\x04') + el(b'\xf1', uint_bytes(cl_pos)) + el(b'\xf0', uint_bytes(len(ts_el))))))
        seg_body = prefix_body + bytes(clusters) + el(b'\x1c\x53\xbb\x6b', bytes(cue_points))
        mkv_bytes = el(b'\x1a\x45\xdf\xa3', el(b'\x42\x82', b'matroska')) + b'\x18\x53\x80\x67' + ebml_vint_size(len(seg_body)) + seg_body

        def fake_range_req(method, url, headers=None, **kw):
            rng = (headers or {}).get('Range', '')
            m = re.match(r'^bytes=(\d+)-(\d+)$', rng)
            lo, hi = int(m.group(1)), min(len(mkv_bytes) - 1, int(m.group(2)))
            chunk = mkv_bytes[lo:hi + 1]
            return Mock(
                status_code=206,
                url='https://resolved-cdn.example/video.mkv',
                headers={'Content-Range': 'bytes %d-%d/%d' % (lo, hi, len(mkv_bytes))},
                iter_content=lambda chunk_size=16384: [chunk],
                close=Mock(),
            )

        diag = {}
        anchor_srt = make_srt(anchor_cues)
        res = sync.extract_mkv_subtitles(
            'https://rd.example/Titanic.Dense.mkv', language='en',
            request=fake_range_req, diagnostics=diag, anchor_srt=anchor_srt)
        self.assertIsNotNone(res)
        self.assertTrue(diag.get('guided'))
        self.assertAlmostEqual(diag.get('pred_offset'), -10.0, delta=0.5)
        self.assertGreaterEqual(res['cue_count'], 16)
        report = sync.align_subtitles(anchor_srt, res['srt'])
        self.assertGreaterEqual(report['anchor_count'], 16)
        self.assertAlmostEqual(report['time_map']['offset'], -10.0, delta=0.05)


class MoviehashSubtitlesAndPersistenceTests(unittest.TestCase):
    def test_moviehash_search_and_ranking(self):
        expected = sub.identity('movie', 'tt0093779')
        params = sub.search_parameters(expected, 'en', moviehash='0123456789abcdef')
        self.assertEqual(params['moviehash'], '0123456789abcdef')
        non_hash = {'attributes': {'language': 'en', 'foreign_parts_only': False, 'ai_translated': False,
                    'machine_translated': False, 'moviehash_match': False, 'release': 'Exact.Match.1080p',
                    'feature_details': {'feature_type': 'Movie', 'imdb_id': 93779, 'title': 'M'},
                    'files': [{'file_name': 'Exact.Match.1080p.srt', 'file_id': 10}], 'uploader': {'name': 'A'}}}
        hashed = {'attributes': {'language': 'en', 'foreign_parts_only': False, 'ai_translated': False,
                  'machine_translated': False, 'moviehash_match': True, 'release': 'Different.Name',
                  'feature_details': {'feature_type': 'Movie', 'imdb_id': 93779, 'title': 'M'},
                  'files': [{'file_name': 'Other.srt', 'file_id': 20}], 'uploader': {'name': 'B'}}}
        rows = sub.candidates({'data': [non_hash, hashed]}, expected, 'en', 'Exact.Match.1080p.mkv')
        self.assertEqual(rows[0]['file_id'], 20)
        self.assertTrue(rows[0]['hash_match'])

    def test_media_fingerprint_key_survives_signed_url_rotation(self):
        data = f.parse_file('10 15 0', '.edl')
        ident = ['movie', 'tt1234567', 'Movie', None, None]
        k1 = timing.timing_key('https://rd1.example/a?token=aaa', ident, data, media_fingerprint='fp123')
        k2 = timing.timing_key('https://rd2.example/b?token=zzz', ident, data, media_fingerprint='fp123')
        self.assertEqual(k1, k2)
        with tempfile.TemporaryDirectory() as folder:
            db = str(Path(folder) / 'align.db')
            tmap = {'mode': 'affine', 'scale': 0.96, 'offset': 4.5}
            self.assertTrue(timing.save_alignment(db, k1, 0.0, 0.0, tmap, 'PAL speedup'))
            loaded = timing.read_alignment(db, k2)
            self.assertEqual(loaded['time_map'], tmap)
            self.assertEqual(loaded['status'], 'PAL speedup')
            self.assertTrue(timing.forget_alignment(db, k2))
            self.assertIsNone(timing.read_alignment(db, k2))


@unittest.skipIf(Image is None, 'Pillow required for letterbox alignment tests')
class LetterboxAndWideVisualAlignmentTests(unittest.TestCase):
    def test_letterboxed_reference_matches_cropped_video(self):
        rng = random.Random(42)
        content = Image.new('RGB', (16, 7))
        content.putdata([(rng.randrange(40, 240), rng.randrange(40, 240), rng.randrange(40, 240)) for _ in range(112)])
        cropped_video = content.resize((160, 70), getattr(Image, 'Resampling', Image).NEAREST)
        # Put black bars top/bottom to create a 16:9 letterboxed 160x90 reference.
        letterboxed = Image.new('RGB', (160, 90), (0, 0, 0))
        letterboxed.paste(cropped_video, (0, 10))
        trimmed, was_trimmed = align.trim_letterbox(letterboxed)
        self.assertTrue(was_trimmed)
        self.assertEqual(trimmed.size, (160, 70))
        s, c = align.distance(align.signature(trimmed), align.signature(cropped_video))
        self.assertLess(s, 0.05)
        self.assertLess(c, 0.02)


class EndToEndKodiSyncTests(unittest.TestCase):
    setUp = integration.KodiIntegration.setUp
    import_file = integration.KodiIntegration.import_file

    def test_stream_probe_survives_url_rotation_and_applies_saved_alignment(self):
        with tempfile.TemporaryDirectory() as folder:
            self.control.dataPath = folder
            self.values.update({'family.remember_timing': 'true', 'family.stream_probe': 'true'})
            self.import_file('movie.edl', '100 110 0')
            probe_data = {'size': 5000000, 'moviehash': '0123456789abcdef', 'container': 'mkv',
                          'duration': 5400.0, 'fps': 25.0, 'subtitle_tracks': [], 'fingerprint': 'binary-fp-1'}
            # Run 1: select import (0), Adjust timing (2) -> Apply framerate conversion (2) -> PAL 23.976->25 (1) -> Use filters (1).
            self.control.dialog.select.side_effect = [0, 2, 1]
            self.control.dialog.yesnocustom.side_effect = [2, 1]
            with patch('resources.lib.modules.family_filter_sync.probe_stream', return_value=probe_data):
                first = self.kodi.prepare(self.player, 'https://rd.example/token1/movie.mkv')
            pal = (24000.0 / 1001.0) / 25.0
            self.assertAlmostEqual(first.timeline['skip'][0][0], 100 * pal, places=1)
            self.assertIn('Stream probe: MKV | 25.000 fps', self.control.dialog.textviewer.call_args.args[1])

            # Run 2: completely different signed URL for the SAME movie binary -> recalls PAL alignment automatically!
            self.control.dialog.select.side_effect = None
            self.control.dialog.select.return_value = 0
            self.control.dialog.yesnocustom.side_effect = None
            self.control.dialog.yesnocustom.return_value = 1
            with patch('resources.lib.modules.family_filter_sync.probe_stream', return_value=probe_data):
                second = self.kodi.prepare(self.player, 'https://rd-other.example/rotated-token99/movie.mkv')
            self.assertAlmostEqual(second.timeline['skip'][0][0], 100 * pal, places=1)


if __name__ == '__main__':
    unittest.main()
