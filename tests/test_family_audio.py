"""Tier 3 audio alignment tests: Speech-VAD, acoustic constellation fingerprinting, and LAN Align Server."""
import importlib.util
import json
import math
from pathlib import Path
import random
import struct
import sys
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch
from urllib.request import Request, urlopen
from urllib.error import HTTPError

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'omega/plugin.video.umbrella'))
from resources.lib.modules import family_filters as f
from resources.lib.modules import family_filter_audio as audio
from resources.lib.modules import family_filter_timing as timing
from resources.lib.modules import settings_backup as backup
import test_family_filters as integration
import test_family_sync as sync_tests

spec = importlib.util.spec_from_file_location('align_server_under_test', ROOT / 'scripts/family_align_server.py')
align_server = importlib.util.module_from_spec(spec)
spec.loader.exec_module(align_server)


def synth_speech_pcm(window_start, duration, intervals, sample_rate=8000, seed=1):
    """Synthesize mono 16-bit PCM with vocal-band harmonics during speech intervals and quiet noise otherwise."""
    rng = random.Random(seed)
    n = int(round(duration * sample_rate))
    samples = [0] * n
    for i in range(n):
        t = window_start + i / float(sample_rate)
        # Quiet room tone
        val = (rng.random() - 0.5) * 0.015
        for s, e in intervals:
            if s <= t < e:
                # Modulated vocal-band harmonics (450Hz, 950Hz, 1850Hz)
                env = 0.55 + 0.35 * math.sin(2.0 * math.pi * 4.0 * (t - s))
                val += env * (
                    0.35 * math.sin(2.0 * math.pi * 440.0 * t) +
                    0.25 * math.sin(2.0 * math.pi * 980.0 * t) +
                    0.18 * math.sin(2.0 * math.pi * 1750.0 * t)
                )
                break
        clamped = max(-32767, min(32767, int(val * 24000)))
        samples[i] = clamped
    return struct.pack('<%dh' % n, *samples)


def synth_rich_audio(duration, sample_rate=8000, seed=7):
    """Synthesize a rich time-varying multi-tone acoustic signal with distinct spectral landmarks."""
    rng = random.Random(seed)
    n = int(round(duration * sample_rate))
    # Build deterministic sequence of 0.25s chords/melody events
    chord_samples = sample_rate // 4
    n_chords = (n + chord_samples - 1) // chord_samples
    chords = [
        (rng.uniform(350.0, 900.0), rng.uniform(1000.0, 2200.0), rng.uniform(2300.0, 3600.0))
        for _ in range(n_chords)
    ]
    out = [0] * n
    for i in range(n):
        cidx = i // chord_samples
        f1, f2, f3 = chords[cidx]
        t = i / float(sample_rate)
        v = (0.35 * math.sin(2.0 * math.pi * f1 * t) +
             0.30 * math.sin(2.0 * math.pi * f2 * t) +
             0.25 * math.sin(2.0 * math.pi * f3 * t))
        out[i] = max(-32767, min(32767, int(v * 20000)))
    return struct.pack('<%dh' % n, *out)


def add_noise_and_gain(pcm_bytes, gain=0.72, noise_amp=900, seed=99):
    """Simulate lossy re-encode / volume change on PCM audio."""
    rng = random.Random(seed)
    samples = [s for (s,) in struct.iter_unpack('<h', pcm_bytes)]
    noisy = [max(-32767, min(32767, int(s * gain + rng.uniform(-noise_amp, noise_amp)))) for s in samples]
    return struct.pack('<%dh' % len(noisy), *noisy)


class SpeechVADAlignmentTests(unittest.TestCase):
    def _dialogue_cues(self):
        # Irregular speech-and-pause pattern across 3600s so cross-correlation peak is uniquely sharp.
        rng = random.Random(123)
        cues = []
        for base in (100.0, 1200.0, 2400.0, 3300.0):
            t = base
            for k in range(10):
                dur = rng.uniform(1.4, 3.2)
                gap = rng.uniform(1.1, 4.2)
                cues.append((round(t, 2), round(t + dur, 2), 'Unique spoken sentence %d at %.1f' % (k, t)))
                t += dur + gap
        return cues

    def test_constant_intro_offset_alignment_from_sparse_audio_windows(self):
        cues = self._dialogue_cues()
        srt = sync_tests.make_srt(cues)
        true_offset = 12.4
        shifted = [(s + true_offset, e + true_offset) for s, e, _ in cues]
        windows = [
            (105.0, synth_speech_pcm(105.0, 40.0, shifted, seed=1)),
            (1205.0, synth_speech_pcm(1205.0, 40.0, shifted, seed=2)),
            (2405.0, synth_speech_pcm(2405.0, 40.0, shifted, seed=3)),
        ]
        result = audio.align_subtitles_to_audio_windows(srt, windows, max_shift=30.0)
        self.assertAlmostEqual(result['offset'], true_offset, delta=0.15)
        self.assertEqual(result['scale'], 1.0)
        self.assertIsNone(result['time_map'])
        self.assertEqual(result['windows_matched'], 3)

    def test_pal_25fps_speedup_detected_from_sparse_audio_windows(self):
        cues = self._dialogue_cues()
        srt = sync_tests.make_srt(cues)
        pal_ratio = (24000.0 / 1001.0) / 25.0
        true_offset = 4.0
        shifted = [(s * pal_ratio + true_offset, e * pal_ratio + true_offset) for s, e, _ in cues]
        # Probe around the shifted timestamps (as happens when probing late in a PAL stream).
        windows = [
            (95.0, synth_speech_pcm(95.0, 42.0, shifted, seed=11)),
            (1150.0, synth_speech_pcm(1150.0, 42.0, shifted, seed=12)),
            (2300.0, synth_speech_pcm(2300.0, 42.0, shifted, seed=13)),
        ]
        result = audio.align_subtitles_to_audio_windows(srt, windows, max_shift=25.0)
        self.assertAlmostEqual(result['scale'], pal_ratio, places=5)
        self.assertAlmostEqual(result['offset'], true_offset, delta=0.25)
        self.assertIn('PAL speedup', result['detected_fps_change'])
        self.assertEqual(result['time_map']['mode'], 'affine')

    def test_silent_audio_fails_closed(self):
        srt = sync_tests.make_srt(self._dialogue_cues())
        silent = bytes(8000 * 30 * 2)
        with self.assertRaisesRegex(f.FilterError, 'speech'):
            audio.align_subtitles_to_audio_windows(srt, [(100.0, silent), (1200.0, silent)], max_shift=20.0)


class AcousticFingerprintTests(unittest.TestCase):
    def test_constellation_fingerprint_matches_under_shift_gain_and_noise(self):
        full = synth_rich_audio(28.0, seed=42)
        bps = audio.SAMPLE_RATE * 2
        # Reference window covers [6s .. 20s] of the original track (base_time=600.0).
        ref_pcm = full[6 * bps:20 * bps]
        # Target window starts 3.6s earlier (covers [2.4s .. 26.4s]) at target base_time=610.0:
        # Reference event at 600.0 corresponds to target time 610.0 + 3.6 = 613.6 -> true offset = +13.6s!
        start_byte = int(round(2.4 * audio.SAMPLE_RATE)) * 2
        end_byte = int(round(26.4 * audio.SAMPLE_RATE)) * 2
        tgt_pcm = add_noise_and_gain(full[start_byte:end_byte], gain=0.68, noise_amp=1100)
        ref_fp = audio.extract_audio_fingerprint(ref_pcm, base_time=600.0)
        tgt_fp = audio.extract_audio_fingerprint(tgt_pcm, base_time=610.0)
        match = audio.match_audio_fingerprint_window(ref_fp, tgt_fp)
        self.assertAlmostEqual(match['offset'], 13.6, delta=0.15)
        self.assertGreaterEqual(match['matches'], 15)

        # Unrelated audio must fail closed.
        other = audio.extract_audio_fingerprint(synth_rich_audio(16.0, seed=999), base_time=610.0)
        with self.assertRaises(f.FilterError):
            audio.match_audio_fingerprint_window(ref_fp, other)

    def test_multi_window_audio_alignment_handles_piecewise_extended_cut(self):
        bps = audio.SAMPLE_RATE * 2
        ref_windows, tgt_windows = [], []
        for idx, (ref_t, true_offset) in enumerate([(300.0, 5.0), (1500.0, 5.0), (2700.0, 125.0)]):
            clip = synth_rich_audio(18.0, seed=50 + idx)
            ref_windows.append(audio.extract_audio_fingerprint(clip[3 * bps:15 * bps], base_time=ref_t))
            tgt_windows.append(audio.extract_audio_fingerprint(
                add_noise_and_gain(clip, gain=0.8, noise_amp=500, seed=idx),
                base_time=ref_t + true_offset - 3.0))
        res = audio.align_audio_fingerprints(ref_windows, tgt_windows)
        self.assertEqual(res['time_map']['mode'], 'piecewise')
        self.assertAlmostEqual(f.map_time(300.0, res['time_map']), 305.0, delta=0.2)
        self.assertAlmostEqual(f.map_time(2700.0, res['time_map']), 2825.0, delta=0.2)
        self.assertEqual(len(res['unreviewed_gaps']), 1)
        self.assertAlmostEqual(res['unreviewed_gaps'][0][2], 120.0, delta=0.5)


class FfmpegHardeningAndCompanionServerTests(unittest.TestCase):
    def test_ffmpeg_command_uses_protocol_whitelist_and_rejects_local_paths(self):
        with self.assertRaisesRegex(f.FilterError, 'HTTP'):
            audio.probe_audio_window_ffmpeg('/etc/passwd', 0, 10, ffmpeg_bin='/usr/bin/ffmpeg')
        fake_pcm = b'\x01\x00' * 1000
        with patch.object(audio.subprocess, 'run', return_value=Mock(returncode=0, stdout=fake_pcm)) as run:
            out = audio.probe_audio_window_ffmpeg(
                'https://cdn.example/movie.mkv|User-Agent=TestUA&X-Evil=1', 120.0, 30.0, ffmpeg_bin='/usr/bin/ffmpeg')
        self.assertEqual(out, fake_pcm)
        cmd = run.call_args.args[0]
        self.assertIn('-protocol_whitelist', cmd)
        self.assertEqual(cmd[cmd.index('-protocol_whitelist') + 1], 'http,https,tcp,tls,crypto')
        self.assertIn('-headers', cmd)
        self.assertIn('User-Agent: TestUA\r\n', cmd[cmd.index('-headers') + 1])
        self.assertNotIn('X-Evil', cmd[cmd.index('-headers') + 1])

    def test_companion_server_auth_ssrf_and_rpc_roundtrip(self):
        server = align_server.ThreadingHTTPServer(
            ('127.0.0.1', 0), align_server.make_handler(token='secret-tok', allow_private=False, ffmpeg_bin='/fake/ffmpeg'))
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.shutdown)
        self.addCleanup(server.server_close)
        base = 'http://127.0.0.1:%d' % port

        with urlopen(base + '/health', timeout=5) as resp:
            health = json.loads(resp.read().decode())
        self.assertTrue(health['ok'])
        self.assertTrue(health['ffmpeg'])

        # Missing/wrong token -> 401
        req = Request(base + '/align/subtitles', data=b'{}', headers={'Content-Type': 'application/json'}, method='POST')
        with self.assertRaises(HTTPError) as err:
            urlopen(req, timeout=5)
        self.assertEqual(err.exception.code, 401)

        # SSRF block on localhost stream URL -> 422
        ssrf_req = Request(
            base + '/align/subtitles',
            data=json.dumps({'stream_url': 'http://127.0.0.1/secret', 'subtitle_text': '1\n00:00:01,000 --> 00:00:02,000\nhi'}).encode(),
            headers={'Content-Type': 'application/json', 'Authorization': 'Bearer secret-tok'},
            method='POST',
        )
        with self.assertRaises(HTTPError) as err:
            urlopen(ssrf_req, timeout=5)
        self.assertEqual(err.exception.code, 422)
        self.assertIn('private/loopback', err.exception.read().decode())

        # Valid client call via family_filter_audio -> mocks handle_rpc inside server cleanly.
        expected = {'offset': 7.5, 'scale': 1.0, 'time_map': None, 'summary': 'Audio speech-VAD sync: ok'}
        with patch.object(align_server, 'handle_rpc', return_value=expected) as rpc:
            # Use urllib via tiny requests-like adapter so test stays zero-external-network.
            def local_req(method, url, json=None, headers=None, timeout=None, allow_redirects=False):
                r = Request(url, data=__import__('json').dumps(json).encode(), headers=headers, method=method)
                with urlopen(r, timeout=5) as resp:
                    raw = resp.read()
                    return Mock(status_code=resp.status, json=Mock(return_value=__import__('json').loads(raw.decode())), close=Mock())
            res = audio.sync_subtitles_with_audio('https://cdn.example/video.mkv', 'srt', server_url=base, token='secret-tok', request=local_req)
        self.assertEqual(res['offset'], 7.5)
        rpc.assert_called_once()


class KodiIntegrationAndPersistenceTests(unittest.TestCase):
    setUp = integration.KodiIntegration.setUp
    import_file = integration.KodiIntegration.import_file

    def test_audio_anchors_persist_independently_of_stream_url_and_token_not_backed_up(self):
        self.assertNotIn('family.align_token', backup.ALLOWED_SETTINGS)
        self.assertIn('family.align_server', backup.ALLOWED_SETTINGS)
        data = f.parse_file('10 15 0', '.edl')
        key = timing.audio_anchor_key(['movie', 'tt1234567', 'Movie', None, None], data)
        anchors = [{'base_time': 100.0, 'duration': 20.0, 'hashes': [[1234, 500]]}]
        with tempfile.TemporaryDirectory() as folder:
            db = str(Path(folder) / 'anchors.db')
            self.assertTrue(timing.save_audio_anchors(db, key, anchors))
            self.assertEqual(timing.read_audio_anchors(db, key), anchors)
            self.assertTrue(timing.forget_audio_anchors(db, key))
            self.assertIsNone(timing.read_audio_anchors(db, key))

    def test_kodi_prepare_subtitle_speech_vad_sync_and_scene_audio_anchor_flow(self):
        with tempfile.TemporaryDirectory() as folder:
            self.control.dataPath = folder
            self.values.update({'family.align_server': 'http://192.168.1.50:8765', 'family.align_token': 'tok'})
            # Subtitle-only flow: select Subtitles (1), Adjust timing (2) -> Speech VAD (1) -> Use filters (1)
            self.import_file('movie.srt', '1\n00:00:10,000 --> 00:00:12,000\ndamn')
            self.control.dialog.select.side_effect = [1, 1]
            self.control.dialog.yesnocustom.side_effect = [2, 1]
            with patch('resources.lib.modules.family_filter_audio.sync_subtitles_with_audio',
                       return_value={'offset': 6.5, 'scale': 1.0, 'time_map': None, 'summary': 'Audio speech-VAD sync: +6.50s'}) as vad:
                session = self.kodi.prepare(self.player, 'https://cdn.example/movie.mkv')
            vad.assert_called_once()
            self.assertEqual(session.timeline['mute'], [(16.5, 18.5)])

            # Scene-filter audio anchor capture then cross-rip align
            self.import_file('movie.edl', '100 110 0')
            # First run: import (0), Adjust (2) -> Audio-sync (3) -> Capture (0) -> Use filters (1)
            self.control.dialog.select.side_effect = [0, 3, 0]
            self.control.dialog.yesnocustom.side_effect = [2, 1]
            fake_anchors = [{'base_time': 90.0, 'duration': 20.0, 'hashes': [[11, 200]] * 15}]
            with patch('resources.lib.modules.family_filter_audio.capture_reference_audio_anchors',
                       return_value=fake_anchors) as cap:
                self.kodi.prepare(self.player, 'https://cdn.example/original-bluray.mkv')
            cap.assert_called_once()

            # Second run on a DIFFERENT rip: import (0), Adjust (2) -> Audio-sync (3) -> Align saved (0) -> Use filters (1)
            self.control.dialog.select.side_effect = [0, 3, 0]
            self.control.dialog.yesnocustom.side_effect = [2, 1]
            with patch('resources.lib.modules.family_filter_audio.align_stream_to_audio_anchors',
                       return_value={'offset': 0.0, 'scale': 1.0,
                                     'time_map': {'mode': 'affine', 'scale': 1.0, 'offset': 18.0},
                                     'unreviewed_gaps': [], 'summary': 'Audio fingerprint alignment: +18.00s'}) as al:
                aligned = self.kodi.prepare(self.player, 'https://other-host.example/webdl-rip.mkv')
            al.assert_called_once()
            self.assertEqual(aligned.timeline['skip'], [(118.0, 128.0)])


if __name__ == '__main__':
    unittest.main()
