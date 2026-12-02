"""Animated images reach the models as one sheet of time-ordered frames."""
import base64
import io
import tempfile
import time
import unittest
from pathlib import Path

from PIL import Image

from hakimi.chat.image_permissions import register_cached_image
from hakimi.core.media_codes import image_code
from hakimi.models.fallback_http import _validate_images
from hakimi.models.fallback_media import _encode_image
from hakimi.models.gif_storyboard import HEADER, MAX_FRAMES_READ, MAX_SIDE, _picks, caption, storyboard
from hakimi.models.vertex_session import VertexSession

COLOURS = ['red', 'orange', 'yellow', 'green', 'blue', 'purple', 'black', 'white']


def gif(path, colours, size=(40, 30), duration=100):
    frames = [Image.new('RGB', size, colour) for colour in colours]
    frames[0].save(path, save_all=True, append_images=frames[1:], duration=duration, loop=0)
    return path


class StoryboardTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.root = Path(self.dir.name)

    def tearDown(self):
        self.dir.cleanup()

    def test_still_images_and_single_frame_gifs_are_left_alone(self):
        Image.new('RGB', (20, 20), 'red').save(self.root / 'a.png')
        gif(self.root / 'one.gif', ['red'])
        for name in ('a.png', 'one.gif'):
            with Image.open(self.root / name) as image:
                self.assertIsNone(storyboard(image))

    def test_moving_gif_becomes_six_labelled_cells_in_time_order(self):
        with Image.open(gif(self.root / 'spin.gif', COLOURS)) as image:
            sheet, info = storyboard(image)
        self.assertEqual(info, {'frames': 8, 'seconds': 0.8, 'cells': 6})
        self.assertEqual(sheet.size, (3 * 40, HEADER + 2 * 30))
        # Cells run left to right, top to bottom: first is the first frame, last is the last frame.
        self.assertEqual(sheet.getpixel((35, HEADER + 25)), (255, 0, 0))
        self.assertEqual(sheet.getpixel((3 * 40 - 5, HEADER + 30 + 25)), (255, 255, 255))
        self.assertIn('6格分镜', caption(info))
        self.assertIn('8帧', caption(info))

    def test_picks_follow_display_time_not_frame_numbers(self):
        # A long first frame then a quick burst: evenly spaced moments land mostly on the burst.
        frames = [(0, Image.new('RGB', (8, 8), 'red'))]
        frames += [(5000 + 100 * i, Image.new('RGB', (8, 8), COLOURS[1 + i % 7])) for i in range(10)]
        self.assertEqual(_picks(frames)[0], 0)
        self.assertEqual(_picks(frames)[-1], 10)
        self.assertLess(len([i for i in _picks(frames) if i > 0]), 6)

    def test_nearly_still_gif_gives_one_frame_and_says_so(self):
        with Image.open(gif(self.root / 'still.gif', ['red', 'red', (254, 0, 0), 'red'])) as image:
            sheet, info = storyboard(image)
        self.assertEqual(info['cells'], 1)
        self.assertIn('基本静止', caption(info))
        self.assertEqual(sheet.size, (40, HEADER + 30))

    def test_large_and_long_gifs_stay_bounded(self):
        with Image.open(gif(self.root / 'big.gif', COLOURS[:6], size=(900, 700))) as image:
            sheet, _ = storyboard(image)
        self.assertLessEqual(max(sheet.size), MAX_SIDE)
        self.assertEqual(sheet.getpixel((6, HEADER + 6)), (0, 0, 0))  # big cells carry the time label
        many = [COLOURS[i % 8] for i in range(MAX_FRAMES_READ + 50)]
        with Image.open(gif(self.root / 'long.gif', many, size=(8, 8), duration=20)) as image:
            _, info = storyboard(image)
        self.assertEqual(info['frames'], MAX_FRAMES_READ)

    def test_transparent_frames_are_shown_on_white(self):
        frames = []
        for index in (0, 1):  # palette index 0 is the transparent colour, 1 is blue
            frame = Image.new('P', (20, 20), index)
            frame.putpalette([0, 0, 0, 0, 0, 255] + [0, 0, 0] * 254)
            frames.append(frame)
        path = self.root / 'clear.gif'
        frames[0].save(path, save_all=True, append_images=frames[1:], duration=200, transparency=0, disposal=2)
        with Image.open(path) as image:
            sheet, info = storyboard(image)
        self.assertEqual(info['cells'], 2)
        self.assertEqual(sheet.getpixel((15, HEADER + 15)), (255, 255, 255))
        self.assertEqual(sheet.getpixel((35, HEADER + 15)), (0, 0, 255))


class ModelInputTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.base = Path(self.dir.name).resolve()
        (self.base / 'state' / 'img_cache').mkdir(parents=True)
        self.session = 'group:850245632'
        self.path = gif(self.base / 'state' / 'img_cache' / 'img_group_850245632_7_0.gif', COLOURS)
        register_cached_image(self.session, self.path, self.base)
        self.code = image_code(str(self.path))

    def tearDown(self):
        self.dir.cleanup()

    def test_fallback_gets_the_sheet_within_its_limits(self):
        image = _encode_image(self.path, self.code, '7')
        self.assertEqual((image['width'], image['height']), (120, HEADER + 60))
        self.assertEqual(_validate_images([image]), [image])

    def test_vertex_gets_the_sheet_with_a_caption(self):
        now = time.time()
        row = {'session_key': self.session, 'message_id': '7', 'user_id': '22', 'received_at': now,
               'text': f'看这个 [群友发图#{self.code}]', 'image_paths': [str(self.path)]}
        claim = {'token': 't', 'payload': {'session_key': self.session, 'trigger_id': '7', 'created_at': now,
                                           'recent_context_messages': [row]}}
        parts = VertexSession([], self.base, {})._images(claim, requested=[self.code])
        texts = [p['text'] for p in parts if 'text' in p]
        data, = [p['inlineData'] for p in parts if 'inlineData' in p]
        self.assertTrue(any('6格分镜' in t for t in texts))
        self.assertFalse(any('首个实际画面' in t for t in texts))
        self.assertEqual(data['mimeType'], 'image/jpeg')
        with Image.open(io.BytesIO(base64.b64decode(data['data']))) as sheet:
            self.assertEqual(sheet.size, (120, HEADER + 60))


if __name__ == '__main__':
    unittest.main()
