import unittest
from io import BytesIO

from resepika_pipeline.config import ConfigError
from resepika_pipeline.models import DataValidationError
from resepika_pipeline.storage import (
    DryRunMediaStore,
    ImageDependencyError,
    ImageProcessingError,
    MediaUploader,
    build_image_key,
    build_public_url,
    optimize_image,
)
from unittest import mock

try:
    from PIL import Image
except ImportError:  # pragma: no cover
    Image = None


def make_image_bytes(width=1600, height=800, mode="RGB", fmt="PNG") -> bytes:
    if Image is None:
        raise unittest.SkipTest("Pillow not installed")
    color = (200, 120, 60, 180) if mode == "RGBA" else (200, 120, 60)
    image = Image.new(mode, (width, height), color)
    buffer = BytesIO()
    image.save(buffer, format=fmt)
    return buffer.getvalue()


class FakeS3Client:
    def __init__(self):
        self.calls = []

    def put_object(self, **kwargs):
        self.calls.append(kwargs)
        return {"ETag": "etag"}


class ImageStorageTests(unittest.TestCase):
    def test_deterministic_key_and_public_url(self):
        self.assertEqual(build_image_key("DQs-8VdExBg"), "instagram/DQs-8VdExBg.jpg")
        self.assertEqual(
            build_public_url("https://media.test/", "instagram/ABC.jpg"),
            "https://media.test/instagram/ABC.jpg",
        )
        self.assertEqual(
            build_public_url("https://media.test", "/instagram/ABC.jpg"),
            "https://media.test/instagram/ABC.jpg",
        )
        self.assertEqual(
            build_public_url("media.test", "instagram/ABC.jpg"),
            "https://media.test/instagram/ABC.jpg",
        )
        self.assertEqual(
            build_public_url("media.test/base/", "/instagram/ABC.jpg"),
            "https://media.test/base/instagram/ABC.jpg",
        )
        with self.assertRaises(ConfigError):
            build_public_url("http://media.test", "instagram/ABC.jpg")
        with self.assertRaises(DataValidationError):
            build_image_key("../escape")

    def test_optimize_image_resizes_converts_and_encodes_jpeg(self):
        source = make_image_bytes(1600, 800, mode="RGBA")
        optimized = optimize_image(source, max_size=400, quality=80)
        self.assertTrue(optimized.startswith(b"\xff\xd8\xff"))
        self.assertLess(len(optimized), len(source))
        with Image.open(BytesIO(optimized)) as result:
            self.assertEqual(result.format, "JPEG")
            self.assertEqual(result.mode, "RGB")
            self.assertEqual(result.size, (400, 200))
            self.assertLessEqual(max(result.size), 400)

    def test_optimize_image_converts_jpeg_png_webp_covers_to_jpeg(self):
        for fmt in ("JPEG", "PNG", "WEBP"):
            with self.subTest(fmt=fmt):
                source = make_image_bytes(600, 400, fmt=fmt)
                optimized = optimize_image(source, max_size=300, quality=80)
                self.assertTrue(optimized.startswith(b"\xff\xd8\xff"))
                with Image.open(BytesIO(optimized)) as result:
                    self.assertEqual(result.format, "JPEG")
                    self.assertEqual(result.size, (300, 200))

    @unittest.skipIf(Image is None, "Pillow not installed")
    def test_optimize_image_wraps_unexpected_pillow_errors(self):
        with mock.patch("PIL.Image.open", side_effect=RuntimeError("boom")):
            with self.assertRaises(ImageProcessingError):
                optimize_image(b"not-empty-bytes")

    def test_optimize_image_rejects_bad_input(self):
        with self.assertRaises(ImageProcessingError):
            optimize_image(b"")
        with self.assertRaises(ImageProcessingError):
            optimize_image(b"not an image")
        with self.assertRaises(ImageProcessingError):
            optimize_image(make_image_bytes(10, 10), max_size=0)
        with self.assertRaises(ImageProcessingError):
            optimize_image(make_image_bytes(10, 10), quality=0)

    def test_media_uploader_uploads_deterministic_key_with_boto3_shape(self):
        fake_s3 = FakeS3Client()
        uploader = MediaUploader(
            bucket="resepika-media",
            endpoint_url="https://r2.test",
            access_key_id="access",
            secret_access_key="secret",
            region="auto",
            public_media_url="media.test/",
            max_size=200,
            quality=75,
            client=fake_s3,
        )
        self.assertEqual(uploader.public_media_url, "https://media.test")
        source = make_image_bytes(500, 500)
        stored = uploader.upload("Short_Code-1", source)
        self.assertEqual(stored.key, "instagram/Short_Code-1.jpg")
        self.assertEqual(
            stored.url, "https://media.test/instagram/Short_Code-1.jpg"
        )
        self.assertTrue(stored.uploaded)
        self.assertEqual(len(fake_s3.calls), 1)
        call = fake_s3.calls[0]
        self.assertEqual(call["Bucket"], "resepika-media")
        self.assertEqual(call["Key"], "instagram/Short_Code-1.jpg")
        self.assertEqual(call["ContentType"], "image/jpeg")
        self.assertIn("immutable", call["CacheControl"])
        self.assertTrue(call["Body"].startswith(b"\xff\xd8\xff"))
        with Image.open(BytesIO(call["Body"])) as uploaded:
            self.assertLessEqual(max(uploaded.size), 200)

        # Repeated upload uses the same deterministic key/URL.
        stored_again = uploader.upload("Short_Code-1", source)
        self.assertEqual(stored_again.key, stored.key)
        self.assertEqual(stored_again.url, stored.url)
        self.assertEqual(fake_s3.calls[1]["Key"], "instagram/Short_Code-1.jpg")

    def test_media_uploader_requires_credentials_without_injected_client(self):
        uploader = MediaUploader(
            bucket="b",
            endpoint_url="",
            access_key_id="",
            secret_access_key="",
            region="auto",
            public_media_url="https://media.test",
        )
        with self.assertRaises(ConfigError):
            uploader.upload("ABC", make_image_bytes(100, 100))

    def test_dry_run_media_store_never_uploads(self):
        store = DryRunMediaStore(public_media_url="https://media.test/", max_size=300)
        self.assertEqual(store.public_media_url, "https://media.test")
        self.assertEqual(store.plan("ABC").url, "https://media.test/instagram/ABC.jpg")
        bare_store = DryRunMediaStore(public_media_url="media.test/")
        self.assertEqual(bare_store.public_media_url, "https://media.test")
        self.assertEqual(
            bare_store.plan("ABC").url, "https://media.test/instagram/ABC.jpg"
        )
        plan = store.plan("ABC")
        self.assertEqual(plan.key, "instagram/ABC.jpg")
        self.assertEqual(plan.url, "https://media.test/instagram/ABC.jpg")
        self.assertFalse(plan.uploaded)
        self.assertEqual(plan.content, b"")

        stored = store.upload("ABC", make_image_bytes(600, 600))
        self.assertFalse(stored.uploaded)
        self.assertTrue(stored.content.startswith(b"\xff\xd8\xff"))
        with Image.open(BytesIO(stored.content)) as result:
            self.assertLessEqual(max(result.size), 300)

        self.assertEqual(store.upload("ABC", None).content, b"")
        with self.assertRaises(ImageProcessingError):
            store.upload("ABC", b"")
        with self.assertRaises(ImageProcessingError):
            store.upload("ABC", b"not an image")
        with mock.patch(
            "resepika_pipeline.storage.optimize_image",
            side_effect=ImageDependencyError("Pillow missing"),
        ):
            planned = store.upload("ABC", b"image-bytes")
        self.assertFalse(planned.uploaded)
        self.assertEqual(planned.content, b"")


if __name__ == "__main__":
    unittest.main()
