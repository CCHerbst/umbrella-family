"""Tests for Beta 20 Auto-CC word filter, sanitized CC tracks, and embedded MP4/MKV CC extraction."""
import importlib.util
import json
from pathlib import Path
import struct
import sys
import threading
import unittest
from unittest.mock import Mock, patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen
import xml.etree.ElementTree as ET

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'omega/plugin.video.umbrella'))
from resources.lib.modules import family_filters as f
from resources.lib.modules import family_filter_audio as audio
from resources.lib.modules import family_filter_sync as sync
from resources.lib.modules import settings_backup as backup
import test_family_filters as integration

spec = importlib.util.spec_from_file_location('align_server_cc_test', ROOT / 'scripts/family_align_server.py')
align_server = importlib.util.module_from_spec(spec)
spec.loader.exec_module(align_server)


def _mp4_box(box_type, payload):
    return struct.pack('>I4s', 8 + len(payload), box_type) + payload


def _pack_mp4_lang(code):
    c1, c2, c3 = (ord(ch) - 0x60 for ch in code)
    return ((c1 & 0x1F) << 10) | ((c2 & 0x1F) << 5) | (c3 & 0x1F)


def make_mp4_with_tx3g(tracks_spec, moov_at_end=False, mdat_pad=0, use_co64=False):
    """Build a valid MP4 binary containing embedded tx3g subtitle track(s).

    tracks_spec: list of (lang3, [(duration_sec, text_or_none), ...])
      where text_or_none=None emits an empty 2-byte 0x0000 silent-gap tx3g sample.
    """
    ftyp = _mp4_box(b'ftyp', b'isom\x00\x00\x02\x00isommp41')
    timescale = 1000

    # Prepare mdat payload first so we know relative sample offsets inside mdat.
    mdat_body = bytearray(b'\x00' * mdat_pad)
    track_samples = []
    for lang, items in tracks_spec:
        samples = []
        for dur_sec, text in items:
            rel_off = len(mdat_body)
            if text is None:
                raw = b'\x00\x00'
            else:
                encoded = text.encode('utf-8')
                raw = struct.pack('>H', len(encoded)) + encoded
            mdat_body.extend(raw)
            samples.append((int(round(dur_sec * timescale)), rel_off, len(raw)))
        track_samples.append((lang, samples))

    def build_moov(mdat_data_offset):
        mvhd = _mp4_box(b'mvhd', b'\x00' * 12 + struct.pack('>II', timescale, 120000) + b'\x00' * 80)
        traks = []
        for lang, samples in track_samples:
            mdhd = _mp4_box(
                b'mdhd',
                b'\x00' * 12 + struct.pack('>IIHH', timescale, 120000, _pack_mp4_lang(lang), 0)
            )
            hdlr = _mp4_box(b'hdlr', b'\x00' * 8 + b'sbtl' + b'\x00' * 12)
            stsd = _mp4_box(b'stsd', b'\x00' * 4 + struct.pack('>II', 1, 16) + b'tx3g' + b'\x00' * 8)
            stts_payload = bytearray(b'\x00' * 4 + struct.pack('>I', len(samples)))
            stsz_payload = bytearray(b'\x00' * 4 + struct.pack('>II', 0, len(samples)))
            stsc_payload = b'\x00' * 4 + struct.pack('>IIII', 1, 1, len(samples), 1)
            for dt, _, sz in samples:
                stts_payload.extend(struct.pack('>II', 1, dt))
                stsz_payload.extend(struct.pack('>I', sz))
            first_offset = mdat_data_offset + samples[0][1]
            if use_co64:
                chunk_box = _mp4_box(b'co64', b'\x00' * 4 + struct.pack('>IQ', 1, first_offset))
            else:
                chunk_box = _mp4_box(b'stco', b'\x00' * 4 + struct.pack('>II', 1, first_offset))
            stbl = _mp4_box(
                b'stbl',
                stsd + _mp4_box(b'stts', bytes(stts_payload)) +
                _mp4_box(b'stsz', bytes(stsz_payload)) +
                _mp4_box(b'stsc', stsc_payload) + chunk_box
            )
            minf = _mp4_box(b'minf', stbl)
            mdia = _mp4_box(b'mdia', mdhd + hdlr + minf)
            traks.append(_mp4_box(b'trak', mdia))
        return _mp4_box(b'moov', mvhd + b''.join(traks))

    mdat = _mp4_box(b'mdat', bytes(mdat_body))
    if moov_at_end:
        moov = build_moov(len(ftyp) + 8)
        return ftyp + mdat + moov
    # Two-pass offset computation when moov precedes mdat.
    moov_size = len(build_moov(0))
    moov = build_moov(len(ftyp) + moov_size + 8)
    assert len(moov) == moov_size
    return ftyp + moov + mdat


def make_range_request(blob, force_status=None):
    """Fake requests.Session.request serving HTTP 206 byte ranges from an in-memory blob."""
    calls = []

    def request(method, url, headers=None, timeout=None, stream=True, allow_redirects=True):
        rng = (headers or {}).get('Range', '')
        calls.append(rng)
        resp = Mock()
        if force_status is not None:
            resp.status_code = force_status
            resp.headers = {}
            resp.iter_content = Mock(return_value=[blob])
            return resp
        if not rng.startswith('bytes='):
            resp.status_code = 200
            resp.headers = {}
            resp.iter_content = Mock(return_value=[blob])
            return resp
        start_s, end_s = rng[len('bytes='):].split('-', 1)
        start = int(start_s)
        end = min(int(end_s), len(blob) - 1)
        chunk = blob[start:end + 1]
        resp.status_code = 206
        resp.headers = {'Content-Range': 'bytes %d-%d/%d' % (start, end, len(blob))}
        resp.iter_content = Mock(return_value=[chunk])
        return resp

    return request, calls


class SanitizeSubtitlesTests(unittest.TestCase):
    SAMPLE_SRT = (
        '1\n00:00:01,000 --> 00:00:03,000\nHello class, welcome aboard.\n\n'
        '2\n00:00:04,500 --> 00:00:07,000\n<i>What the heck</i> is going on?\n\n'
        '3\n00:00:08,000 --> 00:00:10,000\nThis is fine.\n\n'
        '4\n00:00:12,000 --> 00:00:15,000\nWhat the\nheck happened here?\n\n'
        '5\n00:00:16,000 --> 00:00:18,000\nOh DAMN it!\n'
    )

    def test_hide_mode_drops_matched_cues_and_respects_boundaries(self):
        res = f.sanitize_subtitles(self.SAMPLE_SRT, 'hell, ass, what the heck, damn', mode='hide')
        self.assertEqual(res['kept_cues'], 2)
        self.assertEqual(res['hidden_cues'], 3)
        self.assertEqual(res['masked_cues'], 0)
        self.assertIn('Hello class, welcome aboard.', res['srt'])
        self.assertIn('This is fine.', res['srt'])
        self.assertNotIn('heck', res['srt'].lower())
        self.assertNotIn('damn', res['srt'].lower())
        # Sequential renumbering 1, 2
        self.assertTrue(res['srt'].startswith('1\n00:00:01,000 --> 00:00:03,000'))
        self.assertIn('\n\n2\n00:00:08,000 --> 00:00:10,000\nThis is fine.', res['srt'])

    def test_mask_mode_replaces_only_blocked_terms_including_multiline_phrases(self):
        res = f.sanitize_subtitles(self.SAMPLE_SRT, 'hell, ass, what the heck, damn', mode='mask')
        self.assertEqual(res['kept_cues'], 5)
        self.assertEqual(res['hidden_cues'], 0)
        self.assertEqual(res['masked_cues'], 3)
        self.assertIn('Hello class, welcome aboard.', res['srt'])
        self.assertIn('**** is going on?', res['srt'])
        self.assertIn('**** happened here?', res['srt'])
        self.assertIn('Oh **** it!', res['srt'])
        self.assertNotIn('heck', res['srt'].lower())
        self.assertNotIn('damn', res['srt'].lower())

    def test_webvtt_conversion_and_segmented_vtt_rejection(self):
        vtt = (
            'WEBVTT\n\nNOTE ignore this\n\n'
            '00:00:05.000 --> 00:00:07.500 align:middle\nClean line\n\n'
            '00:00:10.000 --> 00:00:12.000\nBad darn word\n'
        )
        res = f.sanitize_subtitles(vtt, 'darn', mode='mask')
        self.assertEqual(res['kept_cues'], 2)
        self.assertEqual(res['masked_cues'], 1)
        self.assertIn('00:00:05,000 --> 00:00:07,500\nClean line', res['srt'])
        self.assertIn('00:00:10,000 --> 00:00:12,000\nBad **** word', res['srt'])

        segmented = 'WEBVTT\nX-TIMESTAMP-MAP=MPEGTS:900000,LOCAL:00:00:00.000\n\n00:00:01.000 --> 00:00:02.000\ndarn\n'
        with self.assertRaisesRegex(f.FilterError, 'Segmented WebVTT'):
            f.sanitize_subtitles(segmented, 'darn', mode='hide')

    def test_offset_and_affine_time_map_shift_sanitized_srt(self):
        srt = '1\n00:00:02,000 --> 00:00:04,000\nEarly\n\n2\n00:01:40,000 --> 00:01:42,000\nKeep me\n'
        res = f.sanitize_subtitles(srt, 'darn', mode='hide', offset=-5.0,
                                   time_map={'mode': 'affine', 'scale': 1.0, 'offset': 0.0})
        # First cue ends at -1s -> dropped; second shifts from 100..102 to 95..97 (00:01:35..00:01:37)
        self.assertEqual(res['kept_cues'], 1)
        self.assertIn('00:01:35,000 --> 00:01:37,000\nKeep me', res['srt'])

    def test_cleancut_mute_ranges_length_matched_asterisk_masking(self):
        srt = (
            '1\n00:03:18,000 --> 00:03:20,000\nYou are so full of shit, boss.\n\n'
            '2\n00:04:10,000 --> 00:04:13,000\nWe had enough of that bullshit!\n\n'
            '3\n00:10:44,000 --> 00:10:47,000\nJesus Christ, hold on!\n\n'
            '4\n00:20:00,000 --> 00:20:03,000\nSome rare unlisted idiom here.\n\n'
            '5\n02:37:06,000 --> 02:37:10,000\nNearer, my God, to Thee.\n'
        )
        mute_ranges = [(197.0, 201.0), (249.0, 254.0), (643.0, 648.0), (1199.0, 1204.0)]
        res = f.sanitize_subtitles(srt, 'shit, bullshit', mode='mask',
                                   mute_ranges=mute_ranges, match_length=True)
        self.assertEqual(res['kept_cues'], 5)
        self.assertEqual(res['masked_cues'], 4)
        self.assertIn('You are so full of ****, boss.', res['srt'])
        self.assertIn('We had enough of that ********!', res['srt'])
        self.assertIn('***** ******, hold on!', res['srt'])
        # Unlisted term inside an active CleanCut mute cue falls back to *******
        self.assertIn('\n*******\n', res['srt'])
        self.assertNotIn('unlisted idiom', res['srt'])
        # Reverent prayer outside mute_ranges stays completely untouched!
        self.assertIn('Nearer, my God, to Thee.', res['srt'])

    def test_invalid_mode_rejected(self):
        with self.assertRaisesRegex(f.FilterError, 'Unsupported CC'):
            f.sanitize_subtitles(self.SAMPLE_SRT, 'damn', mode='bleep')

    def test_playback_filter_hide_subtitles_false_keeps_masked_cc_visible(self):
        backend = Mock(muted=Mock(return_value=False), subtitles=Mock(return_value=True))
        pf = f.PlaybackFilter({'skip': [], 'mute': [(10.0, 15.0)]}, backend, hide_subtitles=False)
        pf.tick(12.0, 100.0, 1.0)
        backend.set_muted.assert_called_with(True)
        backend.set_subtitles.assert_not_called()
        backend.subtitles.assert_not_called()
        pf.tick(16.0, 100.0, 2.0)
        backend.set_muted.assert_called_with(False)
        backend.set_subtitles.assert_not_called()

        # Default hide_subtitles=True still hides and restores subtitles.
        backend2 = Mock(muted=Mock(return_value=False), subtitles=Mock(return_value=True))
        pf2 = f.PlaybackFilter({'skip': [], 'mute': [(10.0, 15.0)]}, backend2)
        pf2.tick(12.0, 100.0, 1.0)

    def test_ensure_preferred_tracks_selects_english_audio_and_subtitles_and_preserves_sanitized_cc(self):
        kodi = integration.kodi
        rpc_props = {
            'audiostreams': [
                {'index': 0, 'language': 'rus', 'name': 'Russian DTS 5.1', 'isdefault': True, 'isoriginal': False},
                {'index': 1, 'language': 'eng', 'name': 'English Director Commentary', 'isdefault': False, 'isoriginal': False},
                {'index': 2, 'language': 'eng', 'name': 'English DTS-HD MA 5.1', 'isdefault': False, 'isoriginal': True},
            ],
            'currentaudiostream': {'index': 0, 'language': 'rus', 'name': 'Russian DTS 5.1'},
            'subtitles': [
                {'index': 0, 'language': 'rus', 'name': 'Russian', 'isdefault': True, 'isforced': False},
                {'index': 1, 'language': 'eng', 'name': 'English Forced', 'isdefault': False, 'isforced': True},
                {'index': 2, 'language': 'eng', 'name': 'English SDH', 'isdefault': False, 'isforced': False},
            ],
            'currentsubtitle': {'index': 0, 'language': 'rus', 'name': 'Russian'},
            'subtitleenabled': False,
        }

        def fake_rpc(payload):
            req = json.loads(payload)
            if req['method'] == 'Player.GetActivePlayers':
                return json.dumps({'result': [{'playerid': 1, 'type': 'video'}]})
            return json.dumps({'result': rpc_props})

        player = Mock()
        with unittest.mock.patch.object(kodi.xbmc, 'executeJSONRPC', side_effect=fake_rpc):
            # 1. Without sanitized CC: switches audio to main English (#2, skipping commentary #1)
            #    AND switches subtitles to full English (#2, skipping forced #1) and enables them!
            kodi.ensure_preferred_tracks(player, language='en', has_sanitized_cc=False)
        player.setAudioStream.assert_called_once_with(2)
        player.setSubtitleStream.assert_called_once_with(2)
        player.showSubtitles.assert_called_with(True)

        # 2. With sanitized CC attached: still switches audio to English #2 and enables subtitles,
        #    but NEVER overwrites the sanitized external CC track with embedded subtitles!
        player2 = Mock()
        with unittest.mock.patch.object(kodi.xbmc, 'executeJSONRPC', side_effect=fake_rpc):
            kodi.ensure_preferred_tracks(player2, language='en', has_sanitized_cc=True)
        player2.setAudioStream.assert_called_once_with(2)
        player2.setSubtitleStream.assert_not_called()
        player2.showSubtitles.assert_called_with(True)
        backend2.set_subtitles.assert_called_with(False)
        pf2.tick(16.0, 100.0, 2.0)
        backend2.set_subtitles.assert_called_with(True)


class MP4EmbeddedSubtitleTests(unittest.TestCase):
    def test_extract_mp4_tx3g_moov_at_head_and_language_selection(self):
        blob = make_mp4_with_tx3g([
            ('spa', [(2.0, 'Hola mundo'), (2.0, None), (3.0, 'Maldita sea')]),
            ('eng', [(2.0, 'Hello everyone'), (1.5, None), (2.5, 'Oh damn it')]),
        ], moov_at_end=False)
        req, calls = make_range_request(blob)

        eng = sync.extract_mp4_subtitles('https://cdn.example/movie.mp4', language='en', request=req)
        self.assertIsNotNone(eng)
        self.assertEqual(eng['language'], 'eng')
        self.assertEqual(eng['codec'], 'tx3g')
        self.assertEqual(eng['cue_count'], 2)
        self.assertIn('00:00:00,000 --> 00:00:02,000\nHello everyone', eng['srt'])
        self.assertIn('00:00:03,500 --> 00:00:06,000\nOh damn it', eng['srt'])
        # Only 2 Range calls: head + coalesced subtitle samples.
        self.assertLessEqual(len(calls), 3)

        spa = sync.extract_mp4_subtitles('https://cdn.example/movie.mp4', language='es', request=req)
        self.assertEqual(spa['language'], 'spa')
        self.assertIn('Maldita sea', spa['srt'])

    def test_extract_mp4_tx3g_moov_at_tail_beyond_head_slice_and_co64(self):
        # Pad mdat past 300 KiB so head slice (256 KiB) cannot contain trailing moov.
        blob = make_mp4_with_tx3g(
            [('eng', [(3.0, 'Opening line'), (2.0, 'Bad darn phrase')])],
            moov_at_end=True,
            mdat_pad=300000,
            use_co64=True,
        )
        req, _ = make_range_request(blob)
        res = sync.extract_mp4_subtitles('https://cdn.example/large.mp4', language='en', request=req)
        self.assertIsNotNone(res)
        self.assertEqual(res['cue_count'], 2)
        self.assertIn('Bad darn phrase', res['srt'])

    def test_extract_mp4_returns_none_for_non_mp4_or_no_range(self):
        req_200, _ = make_range_request(b'not an mp4', force_status=200)
        self.assertIsNone(sync.extract_mp4_subtitles('https://cdn.example/movie.mp4', request=req_200))
        req_mkv, _ = make_range_request(b'\x1a\x45\xdf\xa3' + b'\x00' * 1024)
        self.assertIsNone(sync.extract_mp4_subtitles('https://cdn.example/movie.mkv', request=req_mkv))


class FFmpegAndServerSubtitleTests(unittest.TestCase):
    SAMPLE_SRT = '1\n00:00:01,000 --> 00:00:03,000\nDamn that was close.\n'

    def test_extract_embedded_subtitles_ffmpeg_hardened_and_language_fallback(self):
        calls = []

        def fake_run(cmd, stdout=None, stderr=None, timeout=None, check=False):
            calls.append(cmd)
            proc = Mock()
            # First call (0:s:m:language:eng) fails; second call (0:s:0) succeeds.
            if len(calls) == 1:
                proc.returncode = 1
                proc.stdout = b''
                proc.stderr = b'Stream map matches no streams'
            else:
                proc.returncode = 0
                proc.stdout = self.SAMPLE_SRT.encode('utf-8')
                proc.stderr = b''
            return proc

        with patch('subprocess.run', side_effect=fake_run):
            res = audio.extract_embedded_subtitles_ffmpeg(
                'https://cdn.example/show.mkv|User-Agent=TestUA&X-Secret=nope',
                language='en',
                ffmpeg_bin='/usr/bin/ffmpeg',
            )
        self.assertEqual(res['language'], 'en')
        self.assertIn('Damn that was close.', res['srt'])
        self.assertEqual(len(calls), 2)
        self.assertIn('-protocol_whitelist', calls[0])
        wl_idx = calls[0].index('-protocol_whitelist')
        self.assertEqual(calls[0][wl_idx + 1], 'http,https,tcp,tls,crypto')
        self.assertIn('0:s:m:language:eng', calls[0])
        self.assertIn('0:s:0', calls[1])
        # Only safe headers forwarded.
        hdr_idx = calls[0].index('-headers')
        self.assertIn('User-Agent: TestUA', calls[0][hdr_idx + 1])
        self.assertNotIn('X-Secret', calls[0][hdr_idx + 1])

    def test_extract_embedded_subtitles_ffmpeg_rejects_bitmap_pgs(self):
        proc = Mock(returncode=1, stdout=b'', stderr=b'Subtitle encoding currently only possible from text to text (hdmv_pgs_subtitle)')
        with patch('subprocess.run', return_value=proc):
            with self.assertRaisesRegex(f.FilterError, 'bitmap images'):
                audio.extract_embedded_subtitles_ffmpeg('https://cdn.example/bluray.mkv', ffmpeg_bin='/usr/bin/ffmpeg')

    def test_companion_server_subtitles_extract_endpoint_auth_and_ssrf(self):
        server = align_server.ThreadingHTTPServer(
            ('127.0.0.1', 0),
            align_server.make_handler(token='cc-secret', allow_private=False, ffmpeg_bin='/fake/ffmpeg'),
        )
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.shutdown)
        self.addCleanup(server.server_close)
        base = 'http://127.0.0.1:%d' % port

        # Missing bearer token -> 401
        req = Request(base + '/subtitles/extract',
                      data=json.dumps({'stream_url': 'https://cdn.example/ep.mkv', 'language': 'en'}).encode(),
                      headers={'Content-Type': 'application/json'}, method='POST')
        with self.assertRaises(HTTPError) as ctx:
            urlopen(req, timeout=5)
        self.assertEqual(ctx.exception.code, 401)
        ctx.exception.close()

        # Private IP stream_url -> 422 SSRF block
        req_ssrf = Request(base + '/subtitles/extract',
                           data=json.dumps({'stream_url': 'http://127.0.0.1/secret.mkv', 'language': 'en'}).encode(),
                           headers={'Content-Type': 'application/json', 'Authorization': 'Bearer cc-secret'},
                           method='POST')
        with self.assertRaises(HTTPError) as ctx2:
            urlopen(req_ssrf, timeout=5)
        self.assertEqual(ctx2.exception.code, 422)
        self.assertIn('private/loopback', ctx2.exception.read().decode())
        ctx2.exception.close()

        # Valid authenticated request routes to extract_embedded_subtitles_ffmpeg
        def local_req(method, url, json=None, headers=None, timeout=None, allow_redirects=False):
            r = Request(url, data=__import__('json').dumps(json).encode(), headers=headers, method=method)
            with urlopen(r, timeout=5) as resp:
                raw = resp.read()
                return Mock(status_code=resp.status,
                            json=Mock(return_value=__import__('json').loads(raw.decode())),
                            close=Mock())

        with patch.object(align_server, 'validate_stream_target'), \
             patch.object(align_server.audio, 'extract_embedded_subtitles_ffmpeg',
                          return_value={'srt': self.SAMPLE_SRT, 'language': 'en', 'source': 'Embedded stream CC'}) as ext:
            res = audio.extract_embedded_subtitles(
                'https://cdn.example/ep.mkv', language='en', server_url=base, token='cc-secret', request=local_req)
        ext.assert_called_once()
        self.assertIn('Damn that was close.', res['srt'])


class AutoCCKodiIntegrationTests(unittest.TestCase):
    def setUp(self):
        integration.KodiIntegration.setUp(self)
        self.written_files = {}
        self.deleted_files = []
        orig_file = self.vfs.File

        def fake_file(path, mode='r'):
            if mode == 'w':
                buf = []
                handle = Mock()
                handle.write.side_effect = lambda data: (buf.append(data.decode('utf-8') if isinstance(data, bytes) else data), True)[1]
                handle.close.side_effect = lambda: self.written_files.__setitem__(path, ''.join(buf))
                return handle
            return orig_file(path, mode)

        self.vfs.File = Mock(side_effect=fake_file)
        self.vfs.delete = Mock(side_effect=lambda p: (self.deleted_files.append(p), True)[1])
        self.player.setSubtitles = Mock()
        self.player.showSubtitles = Mock()
        self.xbmc.executeJSONRPC.return_value = json.dumps({'result': {'muted': False}})
        self.xbmc.getCondVisibility.return_value = False
        self.xbmc.getSkinDir.return_value = 'skin.estuary'

    def test_auto_cc_mp4_embedded_movie_hide_and_mask_sanitized_lifecycle(self):
        mp4_blob = make_mp4_with_tx3g([
            ('eng', [(3.0, 'Welcome to the show'), (3.0, 'What the heck is that'), (3.0, 'All clear now')])
        ])
        for cc_mode, expect_hide in (('1', True), ('2', False)):
            with self.subTest(cc_mode=cc_mode):
                self.written_files.clear()
                self.deleted_files.clear()
                self.player.setSubtitles.reset_mock()
                self.player.isPlaying.return_value = False
                self.values.update({
                    'family.enabled': 'true',
                    'family.preferred': '6',  # Auto-CC word filter
                    'family.words': 'what the heck',
                    'family.cc_mode': cc_mode,
                    'family.padding': '0.5',
                    'family.subtitle_language': 'en',
                })
                self.control.dialog.yesnocustom.return_value = 1  # Use filters
                self.player.getPlayingFile.return_value = 'https://cdn.example/movie.mp4'
                real_extract = sync.extract_mp4_subtitles
                with patch('resources.lib.modules.family_filter_sync.extract_mp4_subtitles',
                           side_effect=lambda u, language='en': real_extract(
                               u, language=language, request=make_range_request(mp4_blob)[0])):
                    session = self.kodi.prepare(self.player, 'https://cdn.example/movie.mp4')
                self.assertIsNotNone(session)
                self.assertEqual(len(session.timeline['mute']), 1)
                self.assertIsNotNone(session.sanitized_cc)
                review_text = self.control.dialog.textviewer.call_args.args[1]
                self.assertIn('Embedded MP4 CC', review_text)
                if cc_mode == '2':
                    self.assertIn('masking blocked words with ****', review_text)
                else:
                    self.assertIn('blanking 1 matched cue', review_text)

                self.player.isPlaying.return_value = True
                self.player.getTime.return_value = 0.5
                self.player.getTotalTime.return_value = 60.0
                session.start()
                try:
                    self.player.setSubtitles.assert_called_once()
                    cc_path = self.player.setSubtitles.call_args.args[0]
                    self.assertTrue(cc_path.startswith('special://temp/umbrella-family-cc-'))
                    self.assertIn(cc_path, self.written_files)
                    written_srt = self.written_files[cc_path]
                    self.assertNotIn('heck', written_srt.lower())
                    if cc_mode == '2':
                        self.assertIn('**** is that', written_srt)
                    else:
                        self.assertNotIn('is that', written_srt)
                    self.assertEqual(session.engine.hide_subtitles, expect_hide)
                finally:
                    session.close()
                self.assertIn(cc_path, self.deleted_files)

    def test_auto_cc_tv_episode_via_lan_align_server_without_provider_entries(self):
        self.player.media_type = 'episode'
        self.player.season = '2'
        self.player.episode = '5'
        self.player.name = 'Show Name S02E05'
        self.player.getPlayingFile.return_value = 'https://cdn.example/Show.S02E05.mkv'
        self.values.update({
            'family.enabled': 'true',
            'family.preferred': '6',
            'family.words': 'damn',
            'family.cc_mode': '2',
            'family.align_server': 'http://192.168.1.50:8765',
            'family.align_token': 'secret',
            'family.padding': '0.5',
        })
        self.control.dialog.yesno.return_value = True  # Confirm episode identity
        self.control.dialog.yesnocustom.return_value = 1  # Use filters
        fake_srt = '1\n00:00:05,000 --> 00:00:08,000\nDamn, we missed the train.\n'
        with patch('resources.lib.modules.family_filter_audio.extract_embedded_subtitles',
                   return_value={'srt': fake_srt, 'language': 'en', 'source': 'Embedded stream CC'}):
            session = self.kodi.prepare(self.player, 'https://cdn.example/Show.S02E05.mkv')
        self.assertIsNotNone(session)
        self.assertEqual(len(session.timeline['mute']), 1)
        self.assertEqual(session.sanitized_cc['mode'], 'mask')
        self.assertIn('****, we missed the train.', session.sanitized_cc['srt'])

    def test_auto_cc_opensubtitles_fallback_and_fail_closed_when_unavailable(self):
        # 1. With OpenSubtitles credentials, falls back to retrieve() when stream has no embedded CC.
        self.values.update({
            'family.enabled': 'true',
            'family.preferred': '6',
            'family.words': 'darn',
            'family.cc_mode': '1',
            'family.subtitle_api_key': 'k',
            'opensubsusername': 'u',
            'opensubspassword': 'p',
            'family.padding': '0.5',
        })
        self.control.dialog.yesnocustom.return_value = 1
        raw_srt = '1\n00:00:10,000 --> 00:00:12,000\nDarn it.\n\n2\n00:00:20,000 --> 00:00:22,000\nSafe.\n'
        os_result = f.subtitle_mutes(raw_srt, 'darn')
        os_result['raw_text'] = raw_srt
        os_result['metadata'].update(filename='Movie.srt', moviehash_match=True)
        with patch('resources.lib.modules.family_filter_subtitles.retrieve', return_value=os_result) as mock_ret:
            session = self.kodi.prepare(self.player, 'https://cdn.example/movie.mkv')
        mock_ret.assert_called_once()
        self.assertIsNotNone(session.sanitized_cc)
        self.assertIn('Safe.', session.sanitized_cc['srt'])
        self.assertNotIn('Darn', session.sanitized_cc['srt'])

        # 2. Without OpenSubtitles credentials, zero-account public Auto-CC runs automatically.
        self.values.pop('family.subtitle_api_key')
        pub_result = f.subtitle_mutes(raw_srt, 'darn')
        pub_result['raw_text'] = raw_srt
        pub_result['source'] = 'Auto-CC public subtitles'
        pub_result['metadata'].update(filename='Movie.Public.srt', moviehash_match=True)
        with patch('resources.lib.modules.family_filter_subtitles.retrieve_public', return_value=pub_result) as mock_pub:
            session_pub = self.kodi.prepare(self.player, 'https://cdn.example/movie.mkv')
        mock_pub.assert_called_once()
        self.assertIsNotNone(session_pub.sanitized_cc)
        self.assertIn('Safe.', session_pub.sanitized_cc['srt'])

        # 3. When public lookup also fails and user declines local file, fail closed when preferred.
        self.control.dialog.yesno.return_value = False
        with patch('resources.lib.modules.family_filter_subtitles.retrieve_public',
                   side_effect=f.FilterError('No automatic captions found for this title')):
            with self.assertRaisesRegex(f.FilterError, 'No automatic captions found'):
                self.kodi.prepare(self.player, 'https://cdn.example/movie.mkv')

    def test_auto_cc_back_to_options_in_ask_mode_returns_to_chooser(self):
        self.values.update({
            'family.enabled': 'true',
            'family.preferred': '0',  # Ask mode
            'family.words': 'damn',
            'family.padding': '0',
        })
        choices = self.kodi.provider_choices(self.player, 'unknown', 'unknown')
        auto_cc_idx = [k for k, _ in choices].index('auto_cc')
        # First select Auto-CC (public lookup finds none -> clicks 'Back to options'), then select Import (0) -> succeeds.
        self.control.dialog.select.side_effect = [auto_cc_idx, 0]
        self.control.dialog.yesno.return_value = False  # Click 'Back to options' on Auto-CC fallback dialog
        self.control.dialog.yesnocustom.return_value = 1
        self.control.dialog.browseSingle.return_value = 'movie.edl'
        handle = Mock()
        handle.size.return_value = 7
        handle.read.return_value = '10 15 0'
        orig_file = self.vfs.File
        self.vfs.File = Mock(side_effect=lambda p, mode='r': handle if mode == 'r' else orig_file(p, mode))
        with patch('resources.lib.modules.family_filter_subtitles.retrieve_public',
                   side_effect=f.FilterError('No automatic captions found for this title')):
            session = self.kodi.prepare(self.player, 'https://cdn.example/movie.mkv')
        self.assertIsNotNone(session)
        self.assertEqual(session.timeline['skip'], [(10, 15)])
        self.assertEqual(self.control.dialog.select.call_count, 2)
        self.control.dialog.ok.assert_not_called()

    def test_switchable_session_reattaches_sanitized_cc_on_resume_filters(self):
        self.player.getPlayingFile.return_value = 'https://cdn.example/movie.mp4'
        self.player.isPlaying.return_value = True
        self.player.isPlayingVideo.return_value = True
        self.player.getTime.return_value = 5.0
        self.player.getTotalTime.return_value = 120.0
        sanitized = {
            'srt': '1\n00:00:01,000 --> 00:00:03,000\nClean\n',
            'mode': 'mask',
            'hide_subtitles': False,
            'kept_cues': 1,
            'hidden_cues': 0,
            'masked_cues': 1,
        }
        session = self.kodi.SwitchableSession(
            self.player, {'skip': [], 'mute': [(10.0, 12.0)]},
            'https://cdn.example/movie.mp4', [], None, {}, 'review', sanitized_cc=sanitized
        )
        session.start()
        try:
            self.assertEqual(self.player.setSubtitles.call_count, 1)
            self.assertFalse(session.engine.hide_subtitles)
            self.control.dialog.yesno.return_value = True
            session.switch_mode('off', session.revision)
            self.assertEqual(session.mode, 'off')
            session.switch_mode('filtered', session.revision)
            self.assertEqual(session.mode, 'filtered')
            self.assertEqual(self.player.setSubtitles.call_count, 2)
            self.assertFalse(session.engine.hide_subtitles)
        finally:
            session.close()
        self.assertEqual(len(self.deleted_files), 1)

    def test_cc_mode_setting_backup_and_default(self):
        self.assertIn('family.cc_mode', backup.ALLOWED_SETTINGS)
        root = ET.parse(ROOT / 'omega/plugin.video.umbrella/resources/settings.xml').getroot()
        setting = root.find('.//setting[@id="family.cc_mode"]')
        self.assertIsNotNone(setting)
        self.assertEqual(setting.findtext('default'), '1')
        preferred = root.find('.//setting[@id="family.preferred"]')
        self.assertIn('6', [opt.text for opt in preferred.findall('.//option')])


class PublicAutoCCSubtitlesTests(unittest.TestCase):
    def test_public_search_url_movie_and_episode_with_hash(self):
        from resources.lib.modules import family_filter_subtitles as sub
        movie_url = sub.public_search_url({'type': 'movie', 'imdb': 'tt0120338'},
                                          moviehash='0123456789abcdef', video_size=4000000000)
        self.assertEqual(
            movie_url,
            'https://opensubtitles-v3.strem.io/subtitles/movie/tt0120338/videoHash=0123456789abcdef&videoSize=4000000000.json'
        )
        ep_url = sub.public_search_url({'type': 'episode', 'imdb': 'tt0386676', 'season': 1, 'episode': 2})
        self.assertEqual(ep_url, 'https://opensubtitles-v3.strem.io/subtitles/series/tt0386676:1:2.json')

    def test_public_candidates_rank_hash_and_fps_and_reject_wrong_episode_or_multidisc(self):
        from resources.lib.modules import family_filter_subtitles as sub
        payload = {'subtitles': [
            # Wrong language -> skipped
            {'lang': 'spa', 'url': 'https://subs5.strem.io/file/111', 'subtitleFileName': 'Show.S01E02.srt', 'season': 1, 'episode': 2},
            # Wrong episode -> skipped
            {'lang': 'eng', 'url': 'https://subs5.strem.io/file/222', 'subtitleFileName': 'Show.S01E03.srt', 'season': 1, 'episode': 3},
            # Multi-disc -> skipped
            {'lang': 'eng', 'url': 'https://subs5.strem.io/file/333', 'subtitleFileName': 'Show.S01E02.CD1.srt', 'season': 1, 'episode': 2},
            # Normal 25fps match
            {'lang': 'eng', 'm': 'i', 'fpsMilli': 25000, 'url': 'https://subs5.strem.io/file/444',
             'subtitleFileName': 'Show.S01E02.srt', 'movieReleaseName': 'Show.S01E02.PAL', 'season': 1, 'episode': 2},
            # 23.976fps match (should beat 25fps when stream is 23.976fps)
            {'lang': 'eng', 'm': 'i', 'fpsMilli': 23976, 'url': 'https://subs5.strem.io/file/555',
             'subtitleFileName': 'Show.S01E02.WEB.srt', 'movieReleaseName': 'Show.S01E02.WEB', 'season': 1, 'episode': 2},
            # Exact binary hash match (should rank #1!)
            {'lang': 'eng', 'm': 'h', 'fpsMilli': 23976, 'url': 'https://subs5.strem.io/file/666',
             'subtitleFileName': 'Show.S01E02.Exact.srt', 'movieReleaseName': 'Show.S01E02.Exact', 'season': 1, 'episode': 2},
        ]}
        rows = sub.public_candidates(payload, {'type': 'episode', 'imdb': 'tt0386676', 'season': 1, 'episode': 2},
                                     'en', 'Show.S01E02.WEB.mkv', stream_fps=23.976)
        self.assertEqual([r['file_id'] for r in rows], [666, 555, 444])
        self.assertTrue(rows[0]['hash_match'])
        self.assertTrue(rows[1]['fps_match'])
        self.assertFalse(rows[2]['fps_match'])

    def test_public_client_download_cleans_srt_handles_cp1252_and_blocks_html(self):
        from resources.lib.modules import family_filter_subtitles as sub
        cp1252_srt = (
            '1\r\n00:00:01,000 --> 00:00:02,000 X1:00\r\nCaf\xe9 damn\r\n\r\n'
            '2\r\n00:00:05,000 --> 00:00:06,000\r\n\r\n'  # Empty spacer cue dropped cleanly
            '3\r\n00:00:08,000 --> 00:00:10,000\r\nAll good.\r\n'
        ).encode('cp1252')

        def fake_req(method, url, headers=None, timeout=None, stream=True, allow_redirects=False):
            self.assertEqual(url, 'https://dl.opensubtitles.org/en/download/subencoding-utf8/file/95876')
            return Mock(status_code=200, headers={}, iter_content=Mock(return_value=[cp1252_srt]), close=Mock())

        client = sub.PublicClient('6.8.01+family.22', request=fake_req, wait=lambda _: None)
        res = client.download({'file_id': 95876, 'metadata': {'filename': 'Titanic.srt', 'edition': 'Titanic'}}, 'damn')
        self.assertEqual(len(res['segments']), 1)
        self.assertEqual(res['metadata']['cue_count'], 2)
        self.assertIn('Caf\xe9', res['raw_text'])

        # Rejects HTML error page fail-closed
        def html_req(method, url, headers=None, timeout=None, stream=True, allow_redirects=False):
            return Mock(status_code=200, headers={}, iter_content=Mock(return_value=[b'<html>Error</html>']), close=Mock())

        client2 = sub.PublicClient('6.8.01+family.22', request=html_req, wait=lambda _: None)
        with self.assertRaisesRegex(f.FilterError, 'not valid SRT'):
            client2.download({'file_id': 95876, 'metadata': {}}, 'damn')


if __name__ == '__main__':
    unittest.main()
