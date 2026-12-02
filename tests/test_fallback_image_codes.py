"""The fallback accepts images named by the short media codes the main path hands it."""
import json
import tempfile
import unittest
from pathlib import Path

from PIL import Image

from hakimi.core.media_codes import WIDE_CODE_LENGTH, code_map, image_code
from hakimi.models.fallback_http import _validate_images
from hakimi.models.fallback_media import _encode_image
from hakimi.models.fallback_runner import IMAGE_ID, FallbackError, prepare_runtime

PROVIDER = {"model": "deepseek-flash", "provider": "deepseek-official", "base_url": "https://example.invalid"}


class FallbackImageCodeTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.base = Path(self.dir.name)
        self.paths = []
        for index in range(3):
            path = self.base / f"img_group_1_{index}_0.jpg"
            Image.new("RGB", (64, 48), (index * 60, 90, 160)).save(path)
            self.paths.append(path)

    def tearDown(self):
        self.dir.cleanup()

    def encoded(self, code):
        return _encode_image(self.paths[0], code, "1")

    def test_every_media_code_shape_is_a_valid_fallback_image_id(self):
        names = [f"/x/img_group_{n}_{n * 7}_0.jpg" for n in range(400)]
        codes = {image_code(name) for name in names} | {image_code(name, WIDE_CODE_LENGTH) for name in names[:50]}
        codes |= set(code_map(names).values())
        for code in codes:
            self.assertTrue(IMAGE_ID.fullmatch(code), code)
        for legacy in ("I1", "I8", "R1"):
            self.assertTrue(IMAGE_ID.fullmatch(legacy))

    def test_http_fallback_takes_images_named_by_media_codes(self):
        codes = code_map([str(p) for p in self.paths])
        images = [_encode_image(path, codes[str(path)], str(i)) for i, path in enumerate(self.paths[:2])]
        self.assertEqual(_validate_images(images), images)

    def test_dsh_runtime_writes_images_named_by_media_codes(self):
        images = [self.encoded(image_code(str(self.paths[0]))), self.encoded("R1")]
        runtime = prepare_runtime(self.base, {}, PROVIDER, images=images)
        written = json.loads((runtime / "vision_input.json").read_text(encoding="utf-8"))
        self.assertEqual([image["id"] for image in written], [image["id"] for image in images])

    def test_ids_outside_the_code_alphabet_are_still_refused(self):
        for bad in ("I9", "R2", "abc", "abcdefg", "il0o", "uabc", "Abcd", "ab/d", "../x", "", "1abc"):
            with self.subTest(bad):
                self.assertIsNone(IMAGE_ID.fullmatch(bad))
                with self.assertRaises(FallbackError):
                    _validate_images([self.encoded(bad)])
                with self.assertRaises(FallbackError):
                    prepare_runtime(self.base, {}, PROVIDER, images=[self.encoded(bad)])


if __name__ == "__main__":
    unittest.main()
