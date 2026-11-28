# -*- coding: utf-8 -*-
"""Tier 3 audio alignment: pure-Python Speech-VAD & spectral constellation fingerprinting.

Zero numpy/scipy/Kodi dependency (Python 3.8+ stdlib + optional requests).
Audio decoding uses either a local ffmpeg binary (macOS/Linux/Windows) or an
optional self-hosted LAN companion server (for Fire TV Stick / Android Kodi).
All proposals require explicit adult review; never certifies timing or coverage.
"""
import cmath
import json
import math
import os
import re
import shutil
import statistics
import struct
import subprocess
from urllib.parse import parse_qsl, urlsplit

from resources.lib.modules.family_filters import FilterError, MAX_BYTES, MAX_SECONDS, number
from resources.lib.modules.family_filter_sync import (
    ISO639_1_TO_2,
    SAFE_STREAM_HEADERS,
    parse_subtitle_cues,
    snap_fps_ratio,
)

SAMPLE_RATE = 8000
FRAME_MS = 50
SAMPLES_PER_FRAME = SAMPLE_RATE * FRAME_MS // 1000  # 400 samples (50ms)
MAX_PCM_BYTES = 8 * 1024 * 1024  # Hard cap per decoded audio probe (~8.5 min mono s16le @ 8kHz)
FFT_SIZE = 512
FFT_HOP = 256
# 6 logarithmic vocal/music bands inside 8kHz Nyquist (bin width = 8000 / 512 = 15.625 Hz)
SPECTRAL_BANDS = ((19, 32), (32, 52), (52, 84), (84, 128), (128, 192), (192, 250))


def _hann_window(n):
    return tuple(0.5 - 0.5 * math.cos(2.0 * math.pi * i / (n - 1)) for i in range(n))


_HANN_512 = _hann_window(FFT_SIZE)


def _fft_magnitudes(samples):
    """Iterative radix-2 Cooley-Tukey FFT returning magnitudes for bins 0..N//2."""
    n = len(samples)
    # Bit-reversal permutation
    bits = n.bit_length() - 1
    data = [0j] * n
    for i in range(n):
        rev = 0
        x = i
        for _ in range(bits):
            rev = (rev << 1) | (x & 1)
            x >>= 1
        data[rev] = complex(samples[i], 0.0)
    size = 2
    while size <= n:
        half = size // 2
        angle = -2.0 * math.pi / size
        w_step = cmath.rect(1.0, angle)
        for start in range(0, n, size):
            w = 1.0 + 0.0j
            for j in range(half):
                u = data[start + j]
                v = data[start + j + half] * w
                data[start + j] = u + v
                data[start + j + half] = u - v
                w *= w_step
        size <<= 1
    return [abs(data[k]) for k in range(n // 2 + 1)]


def decode_pcm_samples(pcm_bytes):
    """Unpack mono 16-bit little-endian signed PCM bytes into floats in [-1, 1]."""
    if not isinstance(pcm_bytes, (bytes, bytearray)):
        raise FilterError('Audio buffer must be bytes')
    usable = len(pcm_bytes) - (len(pcm_bytes) % 2)
    if usable < SAMPLES_PER_FRAME * 2:
        raise FilterError('Decoded audio window is too short for alignment')
    if usable > MAX_PCM_BYTES:
        raise FilterError('Decoded audio window exceeds size limit')
    inv = 1.0 / 32768.0
    return [sample * inv for (sample,) in struct.iter_unpack('<h', pcm_bytes[:usable])]


def extract_speech_activity(pcm_bytes, sample_rate=SAMPLE_RATE, frame_ms=FRAME_MS):
    """Compute a normalized [0, 1] vocal speech-activity envelope per frame."""
    samples = decode_pcm_samples(pcm_bytes)
    step = max(1, int(sample_rate * frame_ms // 1000))
    n_frames = len(samples) // step
    if n_frames < 20:
        raise FilterError('Audio probe window is too short for speech detection')
    vocal_energies = []
    for fidx in range(n_frames):
        base = fidx * step
        chunk = samples[base:base + step]
        # RMS energy + first-difference energy (attenuates sub-bass rumble < 250Hz)
        sq = 0.0
        diff_sq = 0.0
        prev = chunk[0]
        zc = 0
        for s in chunk:
            sq += s * s
            d = s - prev
            diff_sq += d * d
            if (s >= 0) != (prev >= 0):
                zc += 1
            prev = s
        rms = math.sqrt(sq / step)
        hf_rms = math.sqrt(diff_sq / step)
        zcr = zc / float(step)
        # Human speech at 8kHz typically has ZCR in ~0.04..0.48 and strong vocal-band energy.
        speech_weight = 1.0 if 0.03 <= zcr <= 0.55 else 0.35
        vocal_energies.append(math.sqrt(rms * hf_rms) * speech_weight)
    ordered = sorted(vocal_energies)
    noise_floor = ordered[max(0, int(len(ordered) * 0.25))]
    peak_ref = ordered[min(len(ordered) - 1, int(len(ordered) * 0.92))]
    span = peak_ref - noise_floor
    if span < 1e-4:
        return [0.0] * n_frames
    envelope = []
    for e in vocal_energies:
        val = (e - noise_floor) / span
        if val <= 0.12:
            envelope.append(0.0)
        elif val >= 1.0:
            envelope.append(1.0)
        else:
            envelope.append(val)
    # 3-frame moving average smooths brief syllable pauses.
    smoothed = []
    for i in range(n_frames):
        lo = max(0, i - 1)
        hi = min(n_frames, i + 2)
        smoothed.append(sum(envelope[lo:hi]) / float(hi - lo))
    return smoothed


def subtitle_activity_grid(cues, start_t, duration, frame_ms=FRAME_MS):
    """Render subtitle cue intervals onto a 0/1 speech-activity grid."""
    step = frame_ms / 1000.0
    n_frames = max(1, int(round(duration / step)))
    grid = [0.0] * n_frames
    end_t = start_t + duration
    for cs, ce, _, _, _ in cues:
        if ce <= start_t or cs >= end_t:
            continue
        i0 = max(0, int(math.floor((cs - start_t) / step)))
        i1 = min(n_frames, int(math.ceil((ce - start_t) / step)))
        for i in range(i0, i1):
            grid[i] = 1.0
    return grid


def select_speech_probe_windows(cues, max_windows=4, window_sec=45.0):
    """Pick speech-dense timestamps spread across the movie for sparse audio probing."""
    if not cues:
        raise FilterError('No subtitle cues available to choose probe windows')
    first_t = cues[0][0]
    last_t = cues[-1][1]
    span = last_t - first_t
    if span < 20.0:
        return [max(0.0, first_t)]
    if span <= window_sec * 1.5:
        return [max(0.0, first_t)]
    fractions = (0.12, 0.37, 0.63, 0.86)[:max_windows]
    selected = []
    for frac in fractions:
        target = first_t + span * frac
        # Pick the 45s window near target with the richest dialogue coverage (not dead silence).
        best_start = max(0.0, target - window_sec / 2.0)
        best_score = -1.0
        for shift in (-30.0, -15.0, 0.0, 15.0, 30.0):
            cand = max(0.0, target - window_sec / 2.0 + shift)
            if cand + window_sec > last_t + 5.0:
                cand = max(0.0, last_t - window_sec)
            active = sum(
                max(0.0, min(ce, cand + window_sec) - max(cs, cand))
                for cs, ce, _, _, _ in cues
                if ce > cand and cs < cand + window_sec
            )
            # Favor windows with 25%-80% speech density (high contrast between speech & silence).
            ratio = active / window_sec
            score = ratio * (1.0 - abs(ratio - 0.55))
            if score > best_score:
                best_score = score
                best_start = cand
        if not selected or all(abs(best_start - prev) >= window_sec for prev in selected):
            selected.append(round(best_start, 2))
    return selected


def correlate_window_offset(audio_vad, cues, window_start, max_shift=60.0, frame_ms=FRAME_MS, scale=1.0):
    """Find best offset delta (audio_time = scale * sub_time + delta) via coarse-to-fine Pearson correlation."""
    n = len(audio_vad)
    if n < 20:
        raise FilterError('Audio window too short')
    a_mean = sum(audio_vad) / float(n)
    a_centered = [v - a_mean for v in audio_vad]
    a_norm = math.sqrt(sum(v * v for v in a_centered))
    if a_norm < 1e-4:
        raise FilterError('Audio window has no distinct speech/silence contrast')

    step = frame_ms / 1000.0
    duration = n * step
    scaled_cues = [(cs * scale, ce * scale, 0.0, '', ()) for cs, ce, _, _, _ in cues]
    # Build extended subtitle grid covering [window_start - max_shift, window_start + duration + max_shift]
    pad_frames = int(round(max_shift / step))
    grid_start = window_start - pad_frames * step
    full_grid = subtitle_activity_grid(scaled_cues, grid_start, duration + 2 * pad_frames * step, frame_ms=frame_ms)

    def corr_at(lag_frames):
        # lag_frames > 0 means audio happens LATER than subtitles: sub_t = audio_t - lag*step
        # so subtitle grid index is (pad_frames - lag_frames) + i
        base = pad_frames - lag_frames
        if base < 0 or base + n > len(full_grid):
            return -1.0
        s_sum = 0.0
        for i in range(n):
            s_sum += full_grid[base + i]
        s_mean = s_sum / float(n)
        dot = 0.0
        s_sq = 0.0
        for i in range(n):
            sv = full_grid[base + i] - s_mean
            dot += a_centered[i] * sv
            s_sq += sv * sv
        if s_sq < 1e-6:
            return 0.0
        return dot / (a_norm * math.sqrt(s_sq))

    # Coarse pass every 4 frames (200ms)
    coarse_step = 4
    coarse = []
    for lag in range(-pad_frames, pad_frames + 1, coarse_step):
        coarse.append((corr_at(lag), lag))
    coarse.sort(reverse=True)
    if not coarse:
        raise FilterError('No correlation lags available')
    scores = [c[0] for c in coarse]
    mean_s = statistics.mean(scores)
    std_s = statistics.pstdev(scores) or 1e-6

    # Fine pass (+/- 6 frames = +/- 300ms) around top 3 coarse peaks
    best_corr, best_lag = -2.0, 0
    tested = set()
    for _, peak_lag in coarse[:3]:
        for lag in range(max(-pad_frames, peak_lag - 6), min(pad_frames, peak_lag + 6) + 1):
            if lag in tested:
                continue
            tested.add(lag)
            c = corr_at(lag)
            if c > best_corr:
                best_corr, best_lag = c, lag
    z_score = (best_corr - mean_s) / std_s
    # Also ensure peak is not right on the search boundary.
    near_edge = abs(best_lag) >= pad_frames - 2
    return {
        'offset': best_lag * step,
        'correlation': best_corr,
        'z_score': z_score,
        'near_edge': near_edge,
    }


def align_subtitles_to_audio_windows(subtitle_text, audio_windows, max_shift=60.0, frame_ms=FRAME_MS):
    """Align SRT/WebVTT subtitle timing against sparse decoded PCM windows [(window_start, pcm_bytes), ...].

    Detects constant intro/bumper offsets AND standard PAL 25fps / 24fps drift.
    """
    cues = parse_subtitle_cues(subtitle_text)
    if not audio_windows:
        raise FilterError('No audio windows provided for speech alignment')
    vads = []
    for start_t, pcm in audio_windows:
        t0 = number(start_t, 0, MAX_SECONDS)
        try:
            vad = extract_speech_activity(pcm, SAMPLE_RATE, frame_ms)
            vads.append((t0, vad))
        except FilterError:
            continue
    if not vads:
        raise FilterError('No usable speech activity found in sampled audio windows')

    # Try scale=1.0 first; if windows drift linearly, evaluate standard FPS ratios too.
    def evaluate_scale(scale):
        hits = []
        for t0, vad in vads:
            try:
                res = correlate_window_offset(vad, cues, t0, max_shift=max_shift, frame_ms=frame_ms, scale=scale)
            except FilterError:
                continue
            if res['correlation'] >= 0.28 and res['z_score'] >= 2.8 and not res['near_edge']:
                hits.append((t0, res))
        return hits

    best_hits = evaluate_scale(1.0)
    best_scale = 1.0
    best_fps_label = None
    min_needed = 1 if len(vads) == 1 else 2

    # Check if hits at scale=1.0 show linear drift -> test standard cinema/PAL ratios.
    if len(best_hits) >= 2:
        offsets = [h[1]['offset'] for h in best_hits]
        spread = max(offsets) - min(offsets)
        if spread > 0.8:
            # Estimate implied scale from first and last window
            t_first, o_first = best_hits[0][0], best_hits[0][1]['offset']
            t_last, o_last = best_hits[-1][0], best_hits[-1][1]['offset']
            sub_first = t_first - o_first
            sub_last = t_last - o_last
            if abs(sub_last - sub_first) >= 60.0:
                est_scale = (t_last - t_first) / (sub_last - sub_first)
                label, snapped = snap_fps_ratio(est_scale, tolerance=0.002)
                if snapped is not None and snapped != 1.0:
                    fps_hits = evaluate_scale(snapped)
                    if len(fps_hits) >= min_needed:
                        fps_spread = max(h[1]['offset'] for h in fps_hits) - min(h[1]['offset'] for h in fps_hits)
                        if fps_spread < spread:
                            best_hits = fps_hits
                            best_scale = snapped
                            best_fps_label = label

    # If scale=1.0 failed (e.g., PAL speedup shifted late windows past max_shift), test PAL/24p scales explicitly.
    if len(best_hits) < min_needed and len(vads) >= 2:
        for label, ratio in (
            ('23.976 fps -> 25.000 fps (PAL speedup)', (24000.0 / 1001.0) / 25.0),
            ('25.000 fps -> 23.976 fps (PAL slowdown)', 25.0 / (24000.0 / 1001.0)),
            ('23.976 fps -> 24.000 fps (true 24p)', 1000.0 / 1001.0),
            ('24.000 fps -> 23.976 fps (NTSC film)', 1001.0 / 1000.0),
        ):
            cand_hits = evaluate_scale(ratio)
            if len(cand_hits) >= min_needed:
                cand_spread = max(h[1]['offset'] for h in cand_hits) - min(h[1]['offset'] for h in cand_hits)
                if cand_spread <= 0.8:
                    best_hits = cand_hits
                    best_scale = ratio
                    best_fps_label = label
                    break

    if len(best_hits) < min_needed:
        raise FilterError(
            'Could not reliably lock subtitles to stream speech (%d/%d audio windows matched). '
            'The stream may be a different language, dub, or shifted beyond +/-%ds.' %
            (len(best_hits), len(vads), int(max_shift)))

    offsets = [h[1]['offset'] for h in best_hits]
    spread = max(offsets) - min(offsets) if len(offsets) > 1 else 0.0
    if spread > 1.2:
        raise FilterError(
            'Sampled audio windows disagree by %.2fs across the video (possible different editorial cut). '
            'Use Subtitle-to-Subtitle Piecewise Alignment or manual review.' % spread)

    final_offset = statistics.median(offsets)
    avg_corr = statistics.mean(h[1]['correlation'] for h in best_hits)
    time_map = None if best_scale == 1.0 else {'mode': 'affine', 'scale': best_scale, 'offset': final_offset}
    rate_note = ' | ' + best_fps_label if best_fps_label else ''
    return {
        'offset': final_offset,
        'scale': best_scale,
        'time_map': time_map,
        'windows_matched': len(best_hits),
        'windows_total': len(vads),
        'confidence': round(avg_corr, 3),
        'detected_fps_change': best_fps_label,
        'summary': 'Audio speech-VAD sync: %d/%d windows matched, offset %+.2fs, corr %.2f%s' % (
            len(best_hits), len(vads), final_offset, avg_corr, rate_note),
    }


def extract_audio_fingerprint(pcm_bytes, base_time=0.0, sample_rate=SAMPLE_RATE):
    """Extract compact, non-reversible spectral-peak constellation hashes from PCM audio.

    Returns {'base_time': float, 'duration': float, 'hashes': [[hash_int, rel_time_ms], ...]}.
    """
    samples = decode_pcm_samples(pcm_bytes)
    n_frames = (len(samples) - FFT_SIZE) // FFT_HOP + 1
    if n_frames < 12:
        raise FilterError('Audio window too short for acoustic fingerprinting')
    peaks = []  # (frame_idx, band_idx, bin_idx)
    frame_sec = FFT_HOP / float(sample_rate)
    for fi in range(n_frames):
        offset = fi * FFT_HOP
        windowed = [samples[offset + j] * _HANN_512[j] for j in range(FFT_SIZE)]
        mags = _fft_magnitudes(windowed)
        # Find strongest spectral peak in each logarithmic band
        band_peaks = []
        for bi, (lo, hi) in enumerate(SPECTRAL_BANDS):
            best_k, best_m = lo, 0.0
            for k in range(lo, hi):
                if mags[k] > best_m:
                    best_m = mags[k]
                    best_k = k
            band_peaks.append((best_m, bi, best_k))
        # Keep top 2 peaks above frame mean to suppress silence/flat noise
        mean_peak = sum(p[0] for p in band_peaks) / float(len(band_peaks))
        if mean_peak < 0.08:
            continue
        band_peaks.sort(reverse=True)
        for mag, bi, bk in band_peaks[:2]:
            if mag >= mean_peak * 1.15:
                peaks.append((fi, bi, bk))

    if len(peaks) < 12:
        raise FilterError('Audio window lacks distinct spectral features (silent or flat noise)')

    # Pair each anchor peak with up to 4 target peaks in a short forward time zone (dt in 3..24 frames)
    hashes = []
    n_peaks = len(peaks)
    for i in range(n_peaks):
        f1, _, k1 = peaks[i]
        paired = 0
        for j in range(i + 1, n_peaks):
            f2, _, k2 = peaks[j]
            dt = f2 - f1
            if dt < 3:
                continue
            if dt > 24:
                break
            # Compact 22-bit perceptual hash: (k1:8 bits | k2:8 bits | dt:6 bits)
            hval = ((k1 & 0xFF) << 14) | ((k2 & 0xFF) << 6) | (dt & 0x3F)
            rel_ms = int(round(f1 * frame_sec * 1000.0))
            hashes.append([hval, rel_ms])
            paired += 1
            if paired >= 4:
                break
        if len(hashes) >= 4000:
            break
    if len(hashes) < 12:
        raise FilterError('Too few acoustic fingerprint landmarks extracted')
    return {
        'base_time': round(float(base_time), 3),
        'duration': round(len(samples) / float(sample_rate), 3),
        'hashes': hashes,
    }


def match_audio_fingerprint_window(ref_fp, target_fp, bin_ms=100):
    """Match one reference audio fingerprint window against a target audio window via offset histogram."""
    ref_hashes = ref_fp.get('hashes') or []
    tgt_hashes = target_fp.get('hashes') or []
    if len(ref_hashes) < 12 or len(tgt_hashes) < 12:
        raise FilterError('Insufficient acoustic fingerprint landmarks to match')
    ref_base = float(ref_fp.get('base_time', 0.0))
    tgt_base = float(target_fp.get('base_time', 0.0))

    index = {}
    for hval, r_ms in ref_hashes:
        bucket = index.setdefault(hval, [])
        if len(bucket) < 12:
            bucket.append(r_ms)

    bins = {}
    deltas_by_bin = {}
    for hval, t_ms in tgt_hashes:
        hits = index.get(hval)
        if not hits:
            continue
        for r_ms in hits:
            # Global offset = (tgt_base + t_ms/1000) - (ref_base + r_ms/1000)
            delta = (tgt_base - ref_base) + (t_ms - r_ms) / 1000.0
            b = int(round(delta * 1000.0 / bin_ms))
            bins[b] = bins.get(b, 0) + 1
            deltas_by_bin.setdefault(b, []).append(delta)

    if not bins:
        raise FilterError('No matching acoustic landmarks found between reference and stream')

    # Sum 3 adjacent bins (+/- bin_ms) to absorb quantization boundary splits.
    scored = []
    for b in bins:
        cluster_count = bins.get(b - 1, 0) + bins[b] + bins.get(b + 1, 0)
        scored.append((cluster_count, b))
    scored.sort(reverse=True)
    best_count, best_bin = scored[0]
    runner_up = next((cnt for cnt, b in scored[1:] if abs(b - best_bin) >= 4), 0)
    if best_count < 10 or (runner_up > 0 and best_count < runner_up * 1.8):
        raise FilterError('Acoustic landmark match is too weak or ambiguous (top=%d, runner_up=%d)' % (best_count, runner_up))

    cluster_deltas = []
    for nb in (best_bin - 1, best_bin, best_bin + 1):
        cluster_deltas.extend(deltas_by_bin.get(nb, ()))
    offset = statistics.median(cluster_deltas)
    return {
        'ref_time': ref_base,
        'offset': offset,
        'matches': best_count,
        'distinctness': round(best_count / float(max(1, runner_up)), 2),
    }


def align_audio_fingerprints(ref_windows, target_windows):
    """Align multi-window audio fingerprints -> constant offset, FPS drift, or piecewise warp."""
    if not ref_windows or not target_windows or len(ref_windows) != len(target_windows):
        raise FilterError('Matching reference and target audio windows are required')
    matches = []
    for rfp, tfp in zip(ref_windows, target_windows):
        try:
            matches.append(match_audio_fingerprint_window(rfp, tfp))
        except FilterError:
            continue
    min_needed = 1 if len(ref_windows) == 1 else 2
    if len(matches) < min_needed:
        raise FilterError('Could not match enough acoustic fingerprint windows (%d/%d matched)' % (len(matches), len(ref_windows)))
    matches.sort(key=lambda m: m['ref_time'])
    offsets = [m['offset'] for m in matches]
    spread = max(offsets) - min(offsets) if len(offsets) > 1 else 0.0
    if spread <= 0.45:
        off = statistics.median(offsets)
        return {
            'offset': off,
            'scale': 1.0,
            'time_map': {'mode': 'affine', 'scale': 1.0, 'offset': off},
            'windows_matched': len(matches),
            'unreviewed_gaps': [],
            'summary': 'Audio fingerprint alignment: %d/%d windows matched, offset %+.2fs' % (len(matches), len(ref_windows), off),
        }
    # Check for standard FPS drift between first and last matched window.
    r1, o1 = matches[0]['ref_time'], matches[0]['offset']
    r2, o2 = matches[-1]['ref_time'], matches[-1]['offset']
    if r2 - r1 >= 60.0:
        est_scale = ((r2 + o2) - (r1 + o1)) / (r2 - r1)
        label, snapped = snap_fps_ratio(est_scale, tolerance=0.0015)
        if snapped is not None and snapped != 1.0:
            errs = [abs((m['ref_time'] + m['offset']) - (snapped * m['ref_time'] + (o1 + r1 - snapped * r1))) for m in matches]
            if max(errs) <= 0.6:
                off = statistics.median((m['ref_time'] + m['offset']) - snapped * m['ref_time'] for m in matches)
                return {
                    'offset': off,
                    'scale': snapped,
                    'time_map': {'mode': 'affine', 'scale': snapped, 'offset': off},
                    'windows_matched': len(matches),
                    'unreviewed_gaps': [],
                    'summary': 'Audio fingerprint alignment: %d/%d windows, offset %+.2fs | %s' % (
                        len(matches), len(ref_windows), off, label),
                }
    # Multiple distinct offset jumps across windows -> piecewise map + explicit cut warning.
    knots = [(m['ref_time'], m['ref_time'] + m['offset']) for m in matches]
    unreviewed_gaps = []
    for a, b in zip(matches, matches[1:]):
        delta = b['offset'] - a['offset']
        if delta > 3.0:
            unreviewed_gaps.append((a['ref_time'] + a['offset'], b['ref_time'] + b['offset'], delta))
    return {
        'offset': 0.0,
        'scale': 1.0,
        'time_map': {'mode': 'piecewise', 'scale': 1.0, 'anchors': knots},
        'windows_matched': len(matches),
        'unreviewed_gaps': unreviewed_gaps,
        'summary': 'Piecewise audio fingerprint alignment: %d/%d windows (%d extra-footage gap(s))' % (
            len(matches), len(ref_windows), len(unreviewed_gaps)),
    }


def _split_kodi_stream_url(stream_url):
    raw_url, sep, pipe = str(stream_url or '').partition('|')
    parsed = urlsplit(raw_url)
    if parsed.scheme not in ('http', 'https') or not parsed.hostname:
        raise FilterError('Audio alignment supports HTTP(S) streams only')
    if re.search(r'[\x00-\x1f\x7f]', raw_url):
        raise FilterError('Invalid characters in stream URL')
    headers = {}
    if sep and pipe:
        for key, value in parse_qsl(pipe, keep_blank_values=False):
            if key.lower() in SAFE_STREAM_HEADERS and not re.search(r'[\r\n\x00]', key + value):
                headers[key] = value
    return raw_url, headers


def find_ffmpeg():
    """Return path to local ffmpeg executable, or None if unavailable."""
    found = shutil.which('ffmpeg')
    if found:
        return found
    for candidate in ('/opt/homebrew/bin/ffmpeg', '/usr/local/bin/ffmpeg', '/usr/bin/ffmpeg'):
        if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            return candidate
    return None


def probe_audio_window_ffmpeg(stream_url, start_sec, duration_sec=45.0, ffmpeg_bin=None, timeout=25):
    """Decode one sparse mono 8kHz s16le PCM window from an HTTP(S) stream via ffmpeg."""
    binary = ffmpeg_bin or find_ffmpeg()
    if not binary:
        raise FilterError('Local ffmpeg is not installed; configure a LAN Align Server in Family Filters settings or install ffmpeg')
    url, headers = _split_kodi_stream_url(stream_url)
    start_sec = number(start_sec, 0, MAX_SECONDS)
    duration_sec = number(duration_sec, 5, 180)
    cmd = [
        binary, '-hide_banner', '-loglevel', 'error', '-nostdin',
        '-protocol_whitelist', 'http,https,tcp,tls,crypto',
    ]
    if headers:
        hdr_blob = ''.join('%s: %s\r\n' % (k, v) for k, v in headers.items())
        cmd.extend(['-headers', hdr_blob])
    cmd.extend([
        '-ss', '%.3f' % start_sec,
        '-t', '%.3f' % duration_sec,
        '-i', url,
        '-vn', '-sn', '-dn',
        '-ac', '1', '-ar', str(SAMPLE_RATE),
        '-f', 's16le', 'pipe:1',
    ])
    try:
        proc = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=timeout, check=False)
    except subprocess.TimeoutExpired:
        raise FilterError('Audio decode timed out on stream window') from None
    except OSError:
        raise FilterError('Could not launch local ffmpeg for audio alignment') from None
    if proc.returncode != 0 or len(proc.stdout) < SAMPLES_PER_FRAME * 2:
        raise FilterError('ffmpeg could not decode audio from the stream')
    if len(proc.stdout) > MAX_PCM_BYTES:
        raise FilterError('Decoded audio window exceeded safety limit')
    return proc.stdout


def _safe_companion_url(base_url):
    base = str(base_url or '').strip().rstrip('/')
    parsed = urlsplit(base)
    if parsed.scheme not in ('http', 'https') or not parsed.hostname or parsed.username or parsed.password:
        raise FilterError('Invalid Align Server URL; use http://host:port or https://host')
    if parsed.query or parsed.fragment or re.search(r'[\x00-\x20\x7f\\]', base):
        raise FilterError('Align Server URL must not contain query strings or whitespace')
    return base


def _post_companion(base_url, endpoint, payload, token='', request=None, timeout=(3.0, 45.0)):
    url = _safe_companion_url(base_url) + endpoint
    headers = {'Content-Type': 'application/json', 'Accept': 'application/json'}
    if token:
        if re.search(r'[\r\n]', str(token)):
            raise FilterError('Invalid Align Server token')
        headers['Authorization'] = 'Bearer ' + str(token).strip()
    session = None
    if request is None:
        from requests import Session
        session = Session()
        session.trust_env = False
        request = session.request
    resp = None
    try:
        resp = request('POST', url, json=payload, headers=headers, timeout=timeout, allow_redirects=False)
        if resp.status_code in (401, 403):
            raise FilterError('Align Server rejected the access token; check Family Filters settings')
        data = resp.json()
        if resp.status_code != 200:
            raise FilterError(str(data.get('error') or ('Align Server error (HTTP %d)' % resp.status_code)))
        if not isinstance(data, dict):
            raise FilterError('Align Server returned an invalid response')
        return data
    except FilterError:
        raise
    except Exception:
        raise FilterError('Could not reach the configured Align Server; check URL and network') from None
    finally:
        if resp is not None:
            resp.close()
        if session is not None:
            session.close()


def sync_subtitles_with_audio(stream_url, subtitle_text, server_url='', token='', max_shift=60.0, request=None, ffmpeg_bin=None):
    """Run Tier 3 Speech-VAD subtitle alignment via LAN companion server or local ffmpeg."""
    if server_url and str(server_url).strip():
        return _post_companion(server_url, '/align/subtitles', {
            'stream_url': stream_url,
            'subtitle_text': subtitle_text,
            'max_shift': float(max_shift),
        }, token=token, request=request)
    cues = parse_subtitle_cues(subtitle_text)
    starts = select_speech_probe_windows(cues, max_windows=4, window_sec=45.0)
    windows = []
    for t0 in starts:
        try:
            pcm = probe_audio_window_ffmpeg(stream_url, t0, duration_sec=45.0, ffmpeg_bin=ffmpeg_bin)
            windows.append((t0, pcm))
        except FilterError:
            continue
    if not windows:
        raise FilterError('Could not decode stream audio (install local ffmpeg or configure a LAN Align Server)')
    return align_subtitles_to_audio_windows(subtitle_text, windows, max_shift=max_shift)


def capture_reference_audio_anchors(stream_url, timestamps, server_url='', token='', window_sec=20.0, request=None, ffmpeg_bin=None):
    """Capture compact non-reversible audio fingerprint windows at selected timestamps."""
    clean_times = [round(number(t, 0, MAX_SECONDS), 2) for t in timestamps[:5]]
    if not clean_times:
        raise FilterError('At least one anchor timestamp is required')
    if server_url and str(server_url).strip():
        resp = _post_companion(server_url, '/fingerprint/extract', {
            'stream_url': stream_url,
            'timestamps': clean_times,
            'window_sec': float(window_sec),
        }, token=token, request=request)
        anchors = resp.get('anchors')
        if not isinstance(anchors, list) or not anchors:
            raise FilterError('Align Server returned no audio fingerprint anchors')
        return anchors
    anchors = []
    for t0 in clean_times:
        pcm = probe_audio_window_ffmpeg(stream_url, t0, duration_sec=window_sec, ffmpeg_bin=ffmpeg_bin)
        anchors.append(extract_audio_fingerprint(pcm, base_time=t0))
    return anchors


def align_stream_to_audio_anchors(stream_url, ref_anchors, server_url='', token='', search_pad=60.0, request=None, ffmpeg_bin=None):
    """Align any stream recording against saved reference audio fingerprint windows."""
    if not isinstance(ref_anchors, list) or not ref_anchors:
        raise FilterError('No saved audio fingerprint anchors for this filter')
    if server_url and str(server_url).strip():
        return _post_companion(server_url, '/align/audio', {
            'stream_url': stream_url,
            'anchors': ref_anchors,
            'search_pad': float(search_pad),
        }, token=token, request=request)
    target_windows = []
    for ref in ref_anchors:
        ref_t = number(ref['base_time'], 0, MAX_SECONDS)
        ref_dur = number(ref.get('duration', 20.0), 5, 60)
        probe_start = max(0.0, ref_t - search_pad)
        probe_dur = min(180.0, (ref_t - probe_start) + ref_dur + search_pad)
        pcm = probe_audio_window_ffmpeg(stream_url, probe_start, duration_sec=probe_dur, ffmpeg_bin=ffmpeg_bin)
        target_windows.append(extract_audio_fingerprint(pcm, base_time=probe_start))
    return align_audio_fingerprints(ref_anchors, target_windows)


def extract_embedded_subtitles_ffmpeg(stream_url, language='en', ffmpeg_bin=None, timeout=45):
    """Extract an embedded text subtitle/CC track (MKV SRT/ASS, MP4 mov_text) as SRT via ffmpeg."""
    binary = ffmpeg_bin or find_ffmpeg()
    if not binary:
        raise FilterError('Local ffmpeg is not installed; configure a LAN Align Server or use OpenSubtitles')
    url, headers = _split_kodi_stream_url(stream_url)
    base_lang = str(language or 'en').strip().lower().split('-')[0]
    iso2_candidates = ISO639_1_TO_2.get(base_lang, (base_lang,))
    map_specs = ['0:s:m:language:%s' % code for code in iso2_candidates] + ['0:s:0']
    last_err = 'No embedded text closed-caption track could be extracted from this stream'
    for map_spec in map_specs:
        cmd = [
            binary, '-hide_banner', '-loglevel', 'error', '-nostdin',
            '-protocol_whitelist', 'http,https,tcp,tls,crypto',
        ]
        if headers:
            hdr_blob = ''.join('%s: %s\r\n' % (k, v) for k, v in headers.items())
            cmd.extend(['-headers', hdr_blob])
        cmd.extend(['-i', url, '-vn', '-an', '-dn', '-map', map_spec, '-f', 'srt', 'pipe:1'])
        try:
            proc = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=timeout, check=False)
        except subprocess.TimeoutExpired:
            raise FilterError('Embedded CC extraction timed out on this stream') from None
        except OSError:
            raise FilterError('Could not launch local ffmpeg for embedded CC extraction') from None
        if proc.returncode == 0 and proc.stdout:
            if len(proc.stdout) > MAX_BYTES:
                raise FilterError('Extracted subtitle track exceeds 2 MiB limit')
            try:
                text = proc.stdout.decode('utf-8-sig')
            except UnicodeError:
                raise FilterError('Extracted subtitle track is not valid UTF-8 text') from None
            if '-->' in text:
                return {'srt': text, 'language': base_lang, 'source': 'Embedded stream CC'}
        err_text = (proc.stderr or b'').decode('utf-8', 'ignore').lower()
        if any(hint in err_text for hint in ('pgs', 'hdmv', 'dvd_subtitle', 'vobsub', 'bitmap')):
            last_err = 'Embedded subtitles are bitmap images (PGS/VobSub), not text CC; use OpenSubtitles [HASH MATCH]'
    raise FilterError(last_err)


def extract_embedded_subtitles(stream_url, language='en', server_url='', token='', request=None, ffmpeg_bin=None):
    """Extract embedded text CC via LAN Align Server (Fire TV) or local ffmpeg (desktop)."""
    if server_url and str(server_url).strip():
        return _post_companion(server_url, '/subtitles/extract', {
            'stream_url': stream_url,
            'language': str(language or 'en'),
        }, token=token, request=request, timeout=(3.0, 60.0))
    return extract_embedded_subtitles_ffmpeg(stream_url, language=language, ffmpeg_bin=ffmpeg_bin)
