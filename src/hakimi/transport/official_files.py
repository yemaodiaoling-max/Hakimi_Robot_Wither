"""QQ media upload, bounded small uploads and sequential large-file parts."""
import asyncio
import base64
import hashlib
import io
import time
from urllib.parse import urlsplit
import urllib.request

SMALL_UPLOAD = 5*1024*1024
# The link from the VPS to QQ sometimes drops to ~35 KB/s, so a 2 MB sticker
# outlasts the 45 s /files timeout; large static images go up re-encoded.
SHRINK_IMAGES_FROM = 600*1024


def upload_bytes(path, kind):
    """(bytes, file name) to upload: big static images re-encoded smaller, anything else as is."""
    data = path.read_bytes()
    if kind != 1 or len(data) <= SHRINK_IMAGES_FROM:
        return data, path.name
    try:
        from PIL import Image
        with Image.open(io.BytesIO(data)) as image:
            if getattr(image, "n_frames", 1) != 1:
                return data, path.name  # animated stickers keep their motion
            image.load()
            alpha = image.mode in ("RGBA", "LA", "PA") or (image.mode == "P" and "transparency" in image.info)
            out = io.BytesIO()
            if alpha:
                small = image.convert("RGBA")
                small.thumbnail((1024, 1024))
                small.quantize(256, method=Image.Quantize.FASTOCTREE).save(out, "PNG", optimize=True)
                suffix = ".png"
            else:
                small = image.convert("RGB")
                small.thumbnail((2048, 2048))
                small.save(out, "JPEG", quality=85, optimize=True)
                suffix = ".jpg"
    except Exception:
        return data, path.name
    smaller = out.getvalue()
    if len(smaller) > len(data)*3//4:
        return data, path.name  # already compact (e.g. the daily report pages)
    return smaller, path.stem + suffix


def hashes(path):
    md5, sha1, head = hashlib.md5(), hashlib.sha1(), hashlib.md5()
    remaining = 10002432
    with path.open("rb") as stream:
        while chunk := stream.read(1024*1024):
            md5.update(chunk); sha1.update(chunk)
            head.update(chunk[:remaining]); remaining = max(0, remaining-len(chunk))
    return {"md5": md5.hexdigest(), "sha1": sha1.hexdigest(), "md5_10m": head.hexdigest()}


def put_part(url, path, offset, length):
    from hakimi.chat.official_base import OfficialError, NoRedirect
    parsed = urlsplit(url)
    if parsed.scheme != "https" or parsed.username or parsed.password:
        raise OfficialError("INVALID_UPLOAD_PART_URL")
    digest = hashlib.md5()
    def content():
        with path.open("rb") as stream:
            stream.seek(offset)
            remaining = length
            while remaining:
                data = stream.read(min(65536, remaining))
                if not data:raise OfficialError("FILE_CHANGED_DURING_UPLOAD")
                digest.update(data)
                remaining -= len(data)
                yield data
    request = urllib.request.Request(url, data=content(), method="PUT", headers={"Content-Length": str(length)})
    try:
        with urllib.request.build_opener(NoRedirect()).open(request, timeout=45) as response:
            if response.status not in {200, 201, 204}:raise OfficialError("UPLOAD_PART_REJECTED")
    except OSError as exc:
        raise OfficialError("UPLOAD_PART_FAILED") from None
    return digest.hexdigest()


async def upload(api, group, path, kind, *, private=False):
    from hakimi.chat.official_base import OfficialError
    stat = path.stat()
    fingerprint = ("users" if private else "groups",group,str(path),stat.st_mtime_ns,stat.st_size,kind)
    cache = getattr(api, "_file_cache", {})
    if fingerprint in cache and cache[fingerprint][0] > time.time():return cache[fingerprint][1]
    prefix = f"/v2/{'users' if private else 'groups'}/{group}"
    data = None
    if stat.st_size < SMALL_UPLOAD or kind == 1:
        data, name = await asyncio.to_thread(upload_bytes, path, kind)
    if data is not None and len(data) < SMALL_UPLOAD:
        body = {"file_type": kind, "file_name": name, "srv_send_msg": False,
                "file_data": base64.b64encode(data).decode("ascii")}
        for attempt in range(2):
            try:
                result = await api.call("POST", prefix+"/files", body)
                break
            except OfficialError as exc:
                # srv_send_msg=False only stores the file, so a second try cannot post twice.
                if exc.code != "NETWORK_UNKNOWN" or attempt:
                    raise
    else:
        digest = await asyncio.to_thread(hashes, path)
        prepared = await api.call("POST", prefix+"/upload_prepare", {
            "file_type": kind, "file_size": stat.st_size, "file_name": path.name, **digest})
        upload_id, block_size = prepared.get("upload_id"), prepared.get("block_size")
        parts = prepared.get("parts", [])
        try:block_size = int(block_size)
        except (TypeError, ValueError):raise OfficialError("INVALID_UPLOAD_PREPARE") from None
        if (not upload_id or not 0 < block_size
                or not isinstance(parts, list) or not parts):raise OfficialError("INVALID_UPLOAD_PREPARE")
        try:
            parts = [{**part, "index":int(part.get("index", part.get("part_index", 0))),
                      "block_size":int(part.get("block_size") or block_size)} for part in parts]
        except (TypeError, ValueError, AttributeError):raise OfficialError("INVALID_UPLOAD_PARTS") from None
        expected = list(range(1, (stat.st_size+block_size-1)//block_size+1))
        if sorted(part.get("index", part.get("part_index", 0)) for part in parts) != expected:
            raise OfficialError("INVALID_UPLOAD_PARTS")
        covered = 0
        for part in sorted(parts, key=lambda row:row.get("index", row.get("part_index"))):
            index = part.get("index", part.get("part_index"))
            length = min(part.get("block_size") or block_size, stat.st_size-(index-1)*block_size)
            if type(length) is not int or length <= 0:raise OfficialError("INVALID_UPLOAD_PARTS")
            covered += length
            url = part.get("presigned_url", part.get("upload_url", ""))
            md5 = await asyncio.to_thread(put_part, url, path, (index-1)*block_size, length)
            for attempt in range(5):
                try:
                    await api.call("POST", prefix+"/upload_part_finish", {
                        "upload_id": upload_id, "part_index": index, "block_size": length, "md5": md5})
                    break
                except OfficialError as exc:
                    if not exc.code.endswith("40093001") or attempt == 4:raise
                    await asyncio.sleep(min(4, 2**attempt))
        if covered != stat.st_size:raise OfficialError("INVALID_UPLOAD_PARTS")
        result = await api.call("POST", prefix+"/files", {"upload_id": upload_id, "srv_send_msg": False})
    if path.stat().st_mtime_ns != stat.st_mtime_ns or path.stat().st_size != stat.st_size:
        raise OfficialError("FILE_CHANGED_DURING_UPLOAD")
    info = result.get("file_info")
    if not isinstance(info, str) or not info:raise OfficialError("INVALID_FILE_INFO")
    ttl = float(result.get("ttl") or 0)
    cache[fingerprint] = (time.time()+max(0, min(ttl if ttl > 0 else 300, 86400)-15), info)
    api._file_cache = dict(list(cache.items())[-32:])
    return info
