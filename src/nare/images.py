"""Image limits and checks, and the block an attached image is kept as."""

from __future__ import annotations

import base64
import hashlib
import re
from collections.abc import Iterable, Iterator
from io import BytesIO
from typing import Any

from PIL import Image

MAX_IMAGE_BYTES = 4 * 1024 * 1024
MAX_IMAGE_PIXELS = 20_000_000
MAX_IMAGE_EDGE = 8000
MEDIA_TYPES = ("image/png", "image/jpeg")

_BASE64_RUN = re.compile(r"[A-Za-z0-9+/]{16,}")


def inspect_image(data: bytes) -> tuple[str, int, int]:
    """The media type, width and height of an image within the limits, or a
    ValueError that names the limit it breaks."""
    if len(data) > MAX_IMAGE_BYTES:
        raise ValueError(f"image exceeds {MAX_IMAGE_BYTES} bytes")
    try:
        with Image.open(BytesIO(data)) as image:
            if image.format not in {"PNG", "JPEG"}:
                raise ValueError("only PNG/JPEG image input is supported")
            width, height = image.size
            if width * height > MAX_IMAGE_PIXELS:
                raise ValueError(f"image exceeds {MAX_IMAGE_PIXELS} pixels")
            if max(width, height) > MAX_IMAGE_EDGE:
                raise ValueError(f"image edge exceeds {MAX_IMAGE_EDGE} pixels")
            mime = "image/png" if image.format == "PNG" else "image/jpeg"
            image.load()
    except ValueError:
        raise
    except Exception as exc:
        raise ValueError(f"invalid image: {exc}") from exc
    return mime, width, height


def image_source(data: bytes, media_type: str) -> dict[str, Any]:
    return {
        "type": "base64",
        "media_type": media_type,
        "data": base64.b64encode(data).decode("ascii"),
    }


def image_block(data: bytes, media_type: str) -> dict[str, Any]:
    """A checked user-turn image block. Errors never repeat an argument, since
    a caller that swaps the two would put the image in the message."""
    if not isinstance(data, bytes):
        raise ValueError(f"image data must be bytes, not {type(data).__name__}")
    if not data:
        raise ValueError("image data is empty")
    if media_type not in MEDIA_TYPES:
        raise ValueError(
            "only PNG/JPEG image input is supported: the media type must be "
            + " or ".join(MEDIA_TYPES)
        )
    mime, width, height = inspect_image(data)
    if mime != media_type:
        raise ValueError(f"image data is {mime}, not the declared {media_type}")
    return {
        "type": "image",
        "width": width,
        "height": height,
        "size": len(data),
        "sha256": hashlib.sha256(data).hexdigest(),
        "source": image_source(data, mime),
    }


def is_attached(block: dict[str, Any]) -> bool:
    """Whether a content block is an image the caller attached. A `read`
    image is a field of its tool result instead."""
    return block.get("type") == "image"


def carried_image(block: dict[str, Any]) -> dict[str, Any] | None:
    """The image a content block carries, attached or read."""
    image = block if is_attached(block) else None
    if block.get("type") == "tool_result":
        image = block.get("image")
    return image if isinstance(image, dict) else None


def lacks_data(block: dict[str, Any]) -> bool:
    """Whether an attached image came from a session file, which keeps none."""
    source = block.get("source") or {}
    return source.get("type") == "base64" and not source.get("data")


def described(block: dict[str, Any]) -> str:
    source = block.get("source") or {}
    return f"{source.get('media_type')}, {block.get('width')}x{block.get('height')}"


def attachment_refusal(
    block: dict[str, Any], *, image_input: bool, image_model: str
) -> str | None:
    """Why an attached image cannot be sent, or None when it can."""
    if not image_input:
        return (
            f"{image_model} does not accept image input, and a user turn has an "
            "attached image; image_input=True is required on a capable transport"
        )
    if lacks_data(block):
        return (
            f"an attached image ({described(block)}) is not kept in the session "
            "file; attach it again to resume"
        )
    return None


def attached_source(
    block: dict[str, Any], *, image_input: bool, image_model: str
) -> dict[str, Any]:
    """An attached image's source for the wire. Raises rather than withhold it."""
    refusal = attachment_refusal(
        block, image_input=image_input, image_model=image_model
    )
    if refusal is not None:
        raise ValueError(refusal)
    source: dict[str, Any] = block["source"]
    return source


def without_image_data(text: str, blocks: Iterable[dict[str, Any]]) -> str:
    """`text` with any piece of these blocks' base64 replaced, whole or cut."""
    held = [
        image["source"]["data"]
        for block in blocks
        if (image := carried_image(block)) and (image.get("source") or {}).get("data")
    ]
    if not held:
        return text
    return _BASE64_RUN.sub(
        lambda run: (
            "[image data]" if any(run.group() in data for data in held) else run.group()
        ),
        text,
    )


def scrub_exception(exc: BaseException, blocks: Iterable[dict[str, Any]]) -> None:
    """Take image data out of an error a provider wrote, and out of its causes."""
    held = [block for block in blocks if carried_image(block)]
    if not held:
        return
    for each in _chain(exc):
        each.args = tuple(
            without_image_data(arg, held) if isinstance(arg, str) else arg
            for arg in each.args
        )


def _chain(exc: BaseException) -> Iterator[BaseException]:
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        yield current
        current = current.__cause__ or current.__context__
