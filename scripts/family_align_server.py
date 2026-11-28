#!/usr/bin/env python3
"""Optional self-hosted LAN companion server for Umbrella Family Tier 3 audio alignment.

Unlocks Speech-VAD subtitle sync and acoustic constellation fingerprint alignment
on Fire TV Stick / Android Kodi (where Kodi does not expose a CLI ffmpeg binary).

Zero third-party Python dependencies (stdlib + ffmpeg binary).
Usage:
    ALIGN_TOKEN=your-secret python3 scripts/family_align_server.py --host 0.0.0.0 --port 8765
"""
import argparse
import hmac
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import ipaddress
import json
import os
from pathlib import Path
import socket
import sys
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parents[1]
ADDON_PATH = ROOT / 'omega/plugin.video.umbrella'
if ADDON_PATH.is_dir() and str(ADDON_PATH) not in sys.path:
    sys.path.insert(0, str(ADDON_PATH))

from resources.lib.modules.family_filters import FilterError, MAX_BYTES
from resources.lib.modules import family_filter_audio as audio

MAX_REQUEST_BYTES = MAX_BYTES + 256 * 1024


def _is_private_or_local_host(hostname):
    try:
        infos = socket.getaddrinfo(hostname, None)
    except OSError:
        return True
    for _, _, _, _, sockaddr in infos:
        try:
            ip = ipaddress.ip_address(sockaddr[0])
        except ValueError:
            return True
        if ip.is_loopback or ip.is_link_local or ip.is_multicast or ip.is_unspecified or ip.is_private:
            return True
    return False


def validate_stream_target(stream_url, allow_private=False):
    raw_url = str(stream_url or '').split('|', 1)[0]
    parsed = urlsplit(raw_url)
    if parsed.scheme not in ('http', 'https') or not parsed.hostname:
        raise FilterError('Only http(s) stream URLs are permitted')
    if not allow_private and _is_private_or_local_host(parsed.hostname):
        raise FilterError('Stream target resolves to a private/loopback address (enable --allow-private-streams for LAN media)')


def handle_rpc(path, payload, allow_private=False, ffmpeg_bin=None):
    if not isinstance(payload, dict):
        raise FilterError('JSON object body required')
    stream_url = payload.get('stream_url', '')
    validate_stream_target(stream_url, allow_private=allow_private)
    if path == '/align/subtitles':
        subtitle_text = payload.get('subtitle_text', '')
        if not isinstance(subtitle_text, str) or not subtitle_text.strip():
            raise FilterError('subtitle_text is required')
        max_shift = min(180.0, max(5.0, float(payload.get('max_shift', 60.0))))
        return audio.sync_subtitles_with_audio(stream_url, subtitle_text, max_shift=max_shift, ffmpeg_bin=ffmpeg_bin)
    if path == '/fingerprint/extract':
        timestamps = payload.get('timestamps') or []
        if not isinstance(timestamps, list) or not timestamps or len(timestamps) > 5:
            raise FilterError('Provide between 1 and 5 anchor timestamps')
        window_sec = min(45.0, max(10.0, float(payload.get('window_sec', 20.0))))
        anchors = audio.capture_reference_audio_anchors(
            stream_url, timestamps, window_sec=window_sec, ffmpeg_bin=ffmpeg_bin)
        return {'anchors': anchors}
    if path == '/align/audio':
        anchors = payload.get('anchors') or []
        if not isinstance(anchors, list) or not anchors or len(anchors) > 5:
            raise FilterError('Provide between 1 and 5 reference audio anchors')
        search_pad = min(90.0, max(10.0, float(payload.get('search_pad', 60.0))))
        return audio.align_stream_to_audio_anchors(
            stream_url, anchors, search_pad=search_pad, ffmpeg_bin=ffmpeg_bin)
    if path == '/subtitles/extract':
        language = str(payload.get('language') or 'en').strip()[:16]
        return audio.extract_embedded_subtitles_ffmpeg(stream_url, language=language, ffmpeg_bin=ffmpeg_bin)
    raise FilterError('Unknown endpoint')


def make_handler(token='', allow_private=False, ffmpeg_bin=None):
    class AlignHandler(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            # Never log request bodies, tokens, or stream URLs.
            sys.stderr.write('[align-server] %s %s\n' % (self.command, self.path.split('?', 1)[0]))

        def _send_json(self, code, data):
            body = json.dumps(data, sort_keys=True).encode('utf-8')
            self.send_response(code)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Content-Length', str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _authorized(self):
            if not token:
                return True
            header = self.headers.get('Authorization', '')
            expected = 'Bearer ' + token
            return hmac.compare_digest(header.encode('utf-8'), expected.encode('utf-8'))

        def do_GET(self):
            if self.path.split('?', 1)[0] == '/health':
                self._send_json(200, {'ok': True, 'ffmpeg': bool(ffmpeg_bin or audio.find_ffmpeg()), 'version': 1})
                return
            self._send_json(404, {'error': 'Not found'})

        def do_POST(self):
            if not self._authorized():
                self._send_json(401, {'error': 'Unauthorized'})
                return
            endpoint = self.path.split('?', 1)[0]
            try:
                length = int(self.headers.get('Content-Length', '0'))
            except ValueError:
                self._send_json(400, {'error': 'Invalid Content-Length'})
                return
            if length <= 0 or length > MAX_REQUEST_BYTES:
                self._send_json(413, {'error': 'Request body outside allowed size'})
                return
            raw = self.rfile.read(length)
            try:
                payload = json.loads(raw.decode('utf-8'))
            except (UnicodeDecodeError, ValueError):
                self._send_json(400, {'error': 'Invalid JSON body'})
                return
            try:
                result = handle_rpc(endpoint, payload, allow_private=allow_private, ffmpeg_bin=ffmpeg_bin)
                self._send_json(200, result)
            except FilterError as exc:
                self._send_json(422, {'error': str(exc)})
            except Exception:
                self._send_json(500, {'error': 'Internal audio alignment error'})

    return AlignHandler


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--host', default=os.environ.get('ALIGN_HOST', '127.0.0.1'))
    parser.add_argument('--port', type=int, default=int(os.environ.get('ALIGN_PORT', '8765')))
    parser.add_argument('--token', default=os.environ.get('ALIGN_TOKEN', ''))
    parser.add_argument('--allow-private-streams', action='store_true',
                        default=os.environ.get('ALIGN_ALLOW_PRIVATE', '').lower() in ('1', 'true', 'yes'),
                        help='Allow aligning HTTP streams hosted on local/LAN IP addresses (e.g. Plex/Jellyfin/NAS)')
    args = parser.parse_args()
    ffmpeg = audio.find_ffmpeg()
    if not ffmpeg:
        sys.stderr.write('Warning: ffmpeg was not found on PATH; audio alignment calls will fail until installed.\n')
    server = ThreadingHTTPServer((args.host, args.port), make_handler(args.token, args.allow_private_streams, ffmpeg))
    sys.stderr.write('Umbrella Family Tier 3 Align Server listening on http://%s:%d (auth=%s)\n' % (
        args.host, args.port, 'enabled' if args.token else 'disabled'))
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == '__main__':
    main()
