"""Big static images go up to QQ re-encoded smaller, and a dropped upload is tried once more."""
import asyncio
import base64
import io
import os
import tempfile
import unittest
from pathlib import Path

from PIL import Image

from hakimi.chat.official_base import OfficialError
from hakimi.transport import official_files
from hakimi.transport.official_files import upload, upload_bytes


def noise(mode, size):
    return Image.frombytes(mode, size, os.urandom(size[0] * size[1] * len(mode)))


class FakeAPI:
    def __init__(self, *outcomes):
        self.outcomes, self.calls = list(outcomes), []

    async def call(self, method, path, body):
        self.calls.append((method, path, body))
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome


class UploadBytesTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.root = Path(self.dir.name)

    def tearDown(self):
        self.dir.cleanup()

    def save(self, image, name, **options):
        path = self.root / name
        image.save(path, **options)
        return path

    def test_large_transparent_sticker_becomes_a_small_png_with_alpha(self):
        path = self.save(noise('RGBA', (1254, 600)), 'sticker.png')
        self.assertGreater(path.stat().st_size, official_files.SHRINK_IMAGES_FROM)
        data, name = upload_bytes(path, 1)
        self.assertLess(len(data), path.stat().st_size * 3 // 4)
        self.assertEqual(name, 'sticker.png')
        with Image.open(io.BytesIO(data)) as image:
            self.assertEqual(image.format, 'PNG')
            self.assertLessEqual(max(image.size), 1024)
            self.assertIn('A', image.convert('RGBA').getbands())
            self.assertTrue('transparency' in image.info or image.mode in ('RGBA', 'PA'))

    def test_large_drawing_keeps_its_size_as_a_lighter_jpeg(self):
        path = self.save(noise('RGB', (1408, 768)), '_drawing_x.jpg', quality=100)
        data, name = upload_bytes(path, 1)
        self.assertLess(len(data), path.stat().st_size * 3 // 4)
        self.assertEqual(name, '_drawing_x.jpg')
        with Image.open(io.BytesIO(data)) as image:
            self.assertEqual((image.format, image.size), ('JPEG', (1408, 768)))

    def test_opaque_png_is_sent_as_jpeg_with_a_matching_name(self):
        path = self.save(noise('RGB', (900, 600)), 'shot.png')
        data, name = upload_bytes(path, 1)
        self.assertEqual(name, 'shot.jpg')
        self.assertEqual(Image.open(io.BytesIO(data)).format, 'JPEG')

    def test_small_compact_animated_and_non_image_files_are_untouched(self):
        small = self.save(noise('RGB', (200, 200)), 'small.png')
        compact = self.save(noise('RGB', (1400, 900)), 'page.jpg', quality=82)
        frames = [noise('RGB', (700, 700)).convert('P') for _ in range(2)]
        animated = self.root / 'spin.gif'
        frames[0].save(animated, save_all=True, append_images=frames[1:], duration=100)
        cases = [(small, 1), (compact, 1), (animated, 1), (self.save(noise('RGB', (900, 600)), 'doc.png'), 4)]
        for path, kind in cases:
            with self.subTest(path.name):
                self.assertGreater(path.stat().st_size, 0)
                self.assertEqual(upload_bytes(path, kind), (path.read_bytes(), path.name))
        self.assertGreater(animated.stat().st_size, official_files.SHRINK_IMAGES_FROM)
        self.assertGreater(compact.stat().st_size, official_files.SHRINK_IMAGES_FROM)

    def test_unreadable_image_bytes_are_sent_unchanged(self):
        path = self.root / 'broken.png'
        path.write_bytes(b'\x89PNG' + os.urandom(700 * 1024))
        self.assertEqual(upload_bytes(path, 1), (path.read_bytes(), 'broken.png'))


class UploadRetryTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.path = Path(self.dir.name) / 'sticker.png'
        noise('RGBA', (1254, 600)).save(self.path)

    def tearDown(self):
        self.dir.cleanup()

    def test_a_dropped_upload_is_tried_once_more_with_the_shrunk_image(self):
        api = FakeAPI(OfficialError('NETWORK_UNKNOWN', ambiguous=True), {'file_info': 'info-1', 'ttl': 60})
        self.assertEqual(asyncio.run(upload(api, 'G', self.path, 1)), 'info-1')
        self.assertEqual(len(api.calls), 2)
        body = api.calls[1][2]
        self.assertEqual((api.calls[1][1], body['srv_send_msg']), ('/v2/groups/G/files', False))
        self.assertEqual(base64.b64decode(body['file_data']), upload_bytes(self.path, 1)[0])

    def test_rejections_and_a_second_drop_are_not_retried(self):
        api = FakeAPI(OfficialError('HTTP_40093003'))
        with self.assertRaises(OfficialError):
            asyncio.run(upload(api, 'G', self.path, 1))
        self.assertEqual(len(api.calls), 1)
        api = FakeAPI(*(OfficialError('NETWORK_UNKNOWN', ambiguous=True) for _ in range(3)))
        with self.assertRaises(OfficialError):
            asyncio.run(upload(api, 'G', self.path, 1))
        self.assertEqual(len(api.calls), 2)


if __name__ == '__main__':
    unittest.main()
