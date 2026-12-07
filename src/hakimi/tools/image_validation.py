"""Image file checks for QQ tool calls: whitelist containment, verified content, sticker names.

``qq_cli`` re-exports every name here (``vertex_session`` reuses ``_image_bytes``).
"""
import re
from pathlib import Path

from hakimi.tools.bot_tools import ToolError


MAX_IMAGE_BYTES = 8 * 1024 * 1024
IMAGE_SUFFIXES = {".jpg", ".jpeg", ".png", ".gif", ".webp"}


def _contained_path(path, root):
    root = Path(root)
    if root.resolve() != root or root.is_symlink():
        raise ToolError("白名单目录被重定向")
    resolved = Path(path).resolve()
    if not resolved.is_relative_to(root):
        raise ToolError("只能访问白名单目录内的图片")
    return resolved


def _image_bytes(path):
    if path.suffix.lower() not in IMAGE_SUFFIXES or not path.is_file():
        raise ToolError("只允许 jpg/jpeg/png/gif/webp 图片文件")
    with path.open("rb") as stream:
        data = stream.read(MAX_IMAGE_BYTES + 1)
    if not data or len(data) > MAX_IMAGE_BYTES:
        raise ToolError("图片大小须在 1 字节到 8 MiB 之间")
    # Verify content, not merely the extension. PIL is already a bridge dependency.
    import io
    from PIL import Image
    try:
        with Image.open(io.BytesIO(data)) as image:
            if image.format not in {"JPEG", "PNG", "GIF", "WEBP"} or image.width * image.height > 20_000_000:
                raise ToolError("图片格式或尺寸超限")
            image.verify()
    except Exception as exc:
        raise ToolError("文件不是可验证的受支持图片") from exc
    return data


def _safe_sticker_name(name):
    if not isinstance(name, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,79}\.(?:jpg|jpeg|png|gif|webp)", name, re.IGNORECASE):
        raise ToolError("表情名须为英文/数字/下划线/短横线加受支持图片后缀")
    if Path(name).stem.upper() in {"CON", "PRN", "AUX", "NUL", *(f"COM{i}" for i in range(10)), *(f"LPT{i}" for i in range(10))}:
        raise ToolError("表情名不可为系统保留名称")
    return name


def _escape_cq_text(text):
    return text.replace("&", "&amp;").replace("[", "&#91;").replace("]", "&#93;")
