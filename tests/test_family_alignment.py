import base64
from io import BytesIO
from pathlib import Path
import random
import sys
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'omega/plugin.video.umbrella'))
from resources.lib.modules import family_filter_alignment as align
from resources.lib.modules.family_filters import FilterError
try:
    from PIL import Image
except ImportError:
    Image = None


class MatchSelection(unittest.TestCase):
    def samples(self):
        return [(i / 10, 0.01 if i == 50 else 0.7, 0.01 if i == 50 else 0.3) for i in range(101)]

    def test_unique_close_interior_match(self):
        self.assertEqual(align.choose_match(self.samples(), 0, 10), 5)

    def test_rejects_static_repeated_weak_sparse_boundary_matches(self):
        cases = [[(t, 0, 0) for t, _, _ in self.samples()],
                 [(t, 0 if t in (3, 7) else e, c) for t, e, c in self.samples()],
                 [(t, 0.4, 0.3) for t, _, _ in self.samples()],
                 self.samples()[::10], self.samples()[10:],
                 [(t, 0 if t == 0 else 0.8, 0) for t, _, _ in self.samples()]]
        # Two equally good separated matches must be rejected.
        cases[1] = [(t, 0.01 if t in (3, 7) else 0.7, 0.01 if t in (3, 7) else 0.3) for t, _, _ in self.samples()]
        for samples in cases:
            with self.subTest(samples=len(samples)), self.assertRaises(FilterError):
                align.choose_match(samples, 0, 10)


@unittest.skipIf(Image is None, 'Pillow required for pixel-level alignment tests')
class CaptureMatching(unittest.TestCase):
    @staticmethod
    def picture(seed):
        rng = random.Random(seed)
        image = Image.new('RGB', (16, 9))
        image.putdata([(rng.randrange(256), rng.randrange(256), rng.randrange(256)) for _ in range(144)])
        return image.resize((160, 90), getattr(Image, 'Resampling', Image).NEAREST)

    def setUp(self):
        self.picture_ref = self.picture(991)
        output = BytesIO()
        self.picture_ref.save(output, format='PNG')
        self.reference = {'time': 10, 'image': 'data:image/png;base64,' + base64.b64encode(output.getvalue()).decode()}
        self.position = 0
        self.wall = 0
        self.player = Mock()
        self.player.getTime.side_effect = lambda: self.position
        self.player.getTotalTime.return_value = 60
        self.player.seekTime.side_effect = self.seek
        self.capture = Mock()
        self.capture.getAspectRatio.return_value = 16 / 9
        self.capture.getImage.side_effect = self.frame

    def seek(self, position):
        self.position = position

    def wait(self, seconds):
        self.position += seconds
        self.wall += seconds

    def frame(self, timeout):
        image = self.picture_ref if abs(self.position - 10.2) < 0.051 else self.picture(int(round(self.position * 10)))
        return image.convert('RGBA').tobytes('raw', 'BGRA')

    def run_scan(self, check=None):
        with patch.object(align.time, 'monotonic', side_effect=lambda: self.wall):
            return align.scan(self.player, self.reference, 0, check or Mock(), self.wait,
                              lambda: self.capture, lambda: False, Mock())

    def test_scan_finds_known_synthetic_offset_and_builds_bounded_preview(self):
        result = self.run_scan()
        self.assertAlmostEqual(result['offset'], 0.2, places=2)
        self.assertTrue(result['preview'].startswith('data:image/png;base64,'))
        self.player.seekTime.assert_called_once_with(0)
        self.player.showSubtitles.assert_not_called()
        self.player.stop.assert_not_called()  # Host owns termination.

    def test_black_and_frozen_capture_cannot_align(self):
        for frame in [bytes(160 * 90 * 4), self.picture_ref.convert('RGBA').tobytes('raw', 'BGRA')]:
            self.position = self.wall = 0
            self.capture.getImage.side_effect = None
            self.capture.getImage.return_value = frame
            with self.assertRaises(FilterError):
                self.run_scan()

    def test_missing_pixels_and_aspect_mismatch_fail(self):
        self.capture.getImage.side_effect = None
        self.capture.getImage.return_value = b''
        with self.assertRaisesRegex(FilterError, 'pixels'):
            self.run_scan()
        self.capture.getAspectRatio.return_value = 1
        self.player.seekTime.reset_mock()
        with self.assertRaisesRegex(FilterError, 'aspect'):
            self.run_scan()
        self.player.seekTime.assert_not_called()

    def test_cancellation_prevents_seek(self):
        with self.assertRaisesRegex(FilterError, 'cancelled'):
            self.run_scan(Mock(side_effect=FilterError('cancelled')))
        self.player.seekTime.assert_not_called()

    def test_no_decoder_prevents_seek(self):
        with patch.object(align, 'image_module', side_effect=FilterError('decoder missing')):
            with self.assertRaisesRegex(FilterError, 'decoder'):
                self.run_scan()
        self.player.seekTime.assert_not_called()

    def test_black_reference_is_rejected_before_seek(self):
        output = BytesIO()
        Image.new('RGB', (160, 90)).save(output, format='PNG')
        self.reference['image'] = 'data:image/png;base64,' + base64.b64encode(output.getvalue()).decode()
        with self.assertRaisesRegex(FilterError, 'low-detail'):
            self.run_scan()
        self.player.seekTime.assert_not_called()

    def test_seek_can_complete_asynchronously(self):
        count = [0]
        def position():
            count[0] += 1
            return 40 if count[0] < 3 else self.position
        self.player.getTime.side_effect = position
        result = self.run_scan()
        self.assertAlmostEqual(result['offset'], 0.2, places=2)

    def test_scan_timeout_is_bounded(self):
        def stalled_wait(seconds):
            self.wall += seconds
        self.wait = stalled_wait
        with self.assertRaisesRegex(FilterError, 'timed out'):
            self.run_scan()
        self.assertLess(self.wall, 46)
