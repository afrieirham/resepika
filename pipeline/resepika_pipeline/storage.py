from __future__ import annotations

from dataclasses import dataclass
from io import BytesIO
from typing import Any, Protocol

from .config import ConfigError, normalize_public_media_url
from .models import require_shortcode


class ImageProcessingError(ValueError):
    """Raised when image bytes cannot be optimized into a JPEG thumbnail."""


class ImageDependencyError(ImageProcessingError):
    """Raised when Pillow is unavailable to process an image."""


@dataclass
class StoredMedia:
    key: str
    url: str
    content: bytes
    uploaded: bool = True


class MediaStore(Protocol):
    def upload(self, shortcode: str, image_bytes: bytes) -> StoredMedia: ...


def build_image_key(shortcode: str) -> str:
    shortcode = require_shortcode(shortcode)
    return f"instagram/{shortcode}.jpg"


def build_public_url(public_media_url: str, key: str) -> str:
    base = normalize_public_media_url(public_media_url)
    return f"{base}/{key.lstrip('/')}"


def optimize_image(
    image_bytes: bytes, *, max_size: int = 1080, quality: int = 82
) -> bytes:
    """Resize/convert an image to an optimized progressive JPEG."""
    if not image_bytes:
        raise ImageProcessingError("Image data is empty")
    if max_size < 1:
        raise ImageProcessingError("max_size must be positive")
    if not 1 <= quality <= 95:
        raise ImageProcessingError("quality must be between 1 and 95")

    try:
        from PIL import Image, ImageOps, UnidentifiedImageError
    except ImportError as exc:  # pragma: no cover - exercised in deployment
        raise ImageDependencyError(
            "Pillow is required for image processing; install pipeline/requirements.txt"
        ) from exc

    try:
        with Image.open(BytesIO(image_bytes)) as opened:
            image = ImageOps.exif_transpose(opened)
            has_alpha = image.mode in ("RGBA", "LA") or (
                image.mode == "P" and "transparency" in image.info
            )
            if has_alpha:
                rgba = image.convert("RGBA")
                background = Image.new("RGB", rgba.size, (255, 255, 255))
                background.paste(rgba, mask=rgba.getchannel("A"))
                image = background
            else:
                image = image.convert("RGB")

            image.thumbnail((max_size, max_size), Image.Resampling.LANCZOS)
            output = BytesIO()
            image.save(
                output,
                format="JPEG",
                quality=quality,
                optimize=True,
                progressive=True,
            )
            return output.getvalue()
    except UnidentifiedImageError as exc:
        raise ImageProcessingError("Unsupported or corrupt image data") from exc
    except Exception as exc:
        # Includes PIL DecompressionBombError, Exif/Value errors, OSError, etc.
        raise ImageProcessingError(f"Unable to process image: {exc}") from exc


class MediaUploader:
    def __init__(
        self,
        *,
        bucket: str,
        endpoint_url: str,
        access_key_id: str,
        secret_access_key: str,
        region: str,
        public_media_url: str,
        max_size: int = 1080,
        quality: int = 82,
        client: Any | None = None,
    ) -> None:
        self.bucket = bucket
        self.endpoint_url = endpoint_url
        self.access_key_id = access_key_id
        self.secret_access_key = secret_access_key
        self.region = region
        self.public_media_url = normalize_public_media_url(public_media_url)
        self.max_size = max_size
        self.quality = quality
        self._client = client

    def _get_client(self) -> Any:
        if self._client is not None:
            return self._client
        if not (
            self.endpoint_url
            and self.access_key_id
            and self.secret_access_key
            and self.bucket
        ):
            raise ConfigError(
                "R2/S3 media storage is not configured; set R2_ENDPOINT_URL, "
                "R2_ACCESS_KEY_ID, R2_SECRET_ACCESS_KEY and R2_BUCKET "
                "(or S3_* equivalents)"
            )
        try:
            import boto3
        except ImportError as exc:  # pragma: no cover - exercised in deployment
            raise ConfigError(
                "boto3 is required for media uploads; install pipeline/requirements.txt"
            ) from exc

        self._client = boto3.client(
            "s3",
            endpoint_url=self.endpoint_url,
            aws_access_key_id=self.access_key_id,
            aws_secret_access_key=self.secret_access_key,
            region_name=self.region,
        )
        return self._client

    def upload(self, shortcode: str, image_bytes: bytes) -> StoredMedia:
        key = build_image_key(shortcode)
        url = build_public_url(self.public_media_url, key)
        optimized = optimize_image(
            image_bytes, max_size=self.max_size, quality=self.quality
        )
        client = self._get_client()
        client.put_object(
            Bucket=self.bucket,
            Key=key,
            Body=optimized,
            ContentType="image/jpeg",
            CacheControl="public, max-age=31536000, immutable",
        )
        return StoredMedia(key=key, url=url, content=optimized, uploaded=True)


class DryRunMediaStore:
    """Computes the deterministic media plan locally without network uploads."""

    def __init__(
        self,
        *,
        public_media_url: str,
        max_size: int = 1080,
        quality: int = 82,
    ) -> None:
        self.public_media_url = normalize_public_media_url(public_media_url)
        self.max_size = max_size
        self.quality = quality

    def plan(self, shortcode: str) -> StoredMedia:
        key = build_image_key(shortcode)
        return StoredMedia(
            key=key,
            url=build_public_url(self.public_media_url, key),
            content=b"",
            uploaded=False,
        )

    def upload(self, shortcode: str, image_bytes: bytes | None) -> StoredMedia:
        key = build_image_key(shortcode)
        url = build_public_url(self.public_media_url, key)
        optimized = b""
        if image_bytes is not None:
            try:
                optimized = optimize_image(
                    image_bytes, max_size=self.max_size, quality=self.quality
                )
            except ImageDependencyError:
                # Dry-run preview can still show the planned upload without Pillow.
                optimized = b""
        return StoredMedia(
            key=key,
            url=url,
            content=optimized,
            uploaded=False,
        )
