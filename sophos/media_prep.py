"""Read-only media preprocessing over FileStore for image generation APIs."""

from __future__ import annotations

import asyncio
import io
import math
from dataclasses import dataclass

from PIL import Image

from sophos.file_store import FileStore

_SUPPORTED_API_MIMES = frozenset({"image/png", "image/jpeg", "image/webp"})
_MIME_EXT = {
    "image/png": "png",
    "image/jpeg": "jpg",
    "image/webp": "webp",
}


@dataclass(frozen=True, slots=True)
class PreparedImage:
    file_id: int
    data: bytes
    mime_type: str
    width: int
    height: int
    filename: str


def _prepare_reference_sync(
    file_id: int,
    raw_bytes: bytes,
    mime_type: str,
    *,
    max_bytes: int,
    max_dimension: int,
) -> PreparedImage:
    with Image.open(io.BytesIO(raw_bytes)) as img:
        img.load()
        n_frames = int(getattr(img, "n_frames", 1) or 1)
        if n_frames > 1:
            img.seek(0)
        width, height = img.size

        needs_reencode = (
            mime_type not in _SUPPORTED_API_MIMES
            or n_frames > 1
            or len(raw_bytes) > max_bytes
            or max(width, height) > max_dimension
        )
        if not needs_reencode:
            ext = _MIME_EXT[mime_type]
            return PreparedImage(
                file_id=file_id,
                data=raw_bytes,
                mime_type=mime_type,
                width=width,
                height=height,
                filename=f"ref_{file_id}.{ext}",
            )

        work = img.copy()
        if max(work.size) > max_dimension:
            work.thumbnail((max_dimension, max_dimension), Image.Resampling.LANCZOS)

        has_alpha = "A" in work.getbands() or "transparency" in work.info or work.mode in {"RGBA", "LA", "PA"}
        if has_alpha:
            out_img = work.convert("RGBA")
            buf = io.BytesIO()
            out_img.save(buf, format="PNG", optimize=True)
            data = buf.getvalue()
            out_mime = "image/png"
            ext = "png"
            while len(data) > max_bytes and min(out_img.size) > 256:
                out_img = out_img.resize(
                    (max(256, out_img.width * 3 // 4), max(256, out_img.height * 3 // 4)),
                    Image.Resampling.LANCZOS,
                )
                buf = io.BytesIO()
                out_img.save(buf, format="PNG", optimize=True)
                data = buf.getvalue()
        else:
            out_img = work.convert("RGB")
            quality = 92
            buf = io.BytesIO()
            out_img.save(buf, format="JPEG", quality=quality, optimize=True)
            data = buf.getvalue()
            out_mime = "image/jpeg"
            ext = "jpg"
            while len(data) > max_bytes and (quality > 65 or min(out_img.size) > 256):
                if quality > 65:
                    quality = max(65, quality - 10)
                else:
                    out_img = out_img.resize(
                        (max(256, out_img.width * 3 // 4), max(256, out_img.height * 3 // 4)),
                        Image.Resampling.LANCZOS,
                    )
                buf = io.BytesIO()
                out_img.save(buf, format="JPEG", quality=quality, optimize=True)
                data = buf.getvalue()

        if len(data) > max_bytes:
            raise ValueError(f"参考图 #{file_id} 压缩后仍超过大小上限 ({len(data)} > {max_bytes})")

        return PreparedImage(
            file_id=file_id,
            data=data,
            mime_type=out_mime,
            width=out_img.width,
            height=out_img.height,
            filename=f"ref_{file_id}.{ext}",
        )


def _prepare_mask_sync(
    file_id: int,
    raw_bytes: bytes,
    *,
    target_size: tuple[int, int],
    max_bytes: int,
    binary: bool = False,
) -> PreparedImage:
    with Image.open(io.BytesIO(raw_bytes)) as img:
        img.load()
        has_alpha = "A" in img.getbands() or "transparency" in img.info or img.mode in {"RGBA", "LA", "PA"}
        if not has_alpha:
            raise ValueError(f"蒙版图片 #{file_id} 必须包含 Alpha 透明通道（透明区域表示需要重绘的部分）")
        rgba = img.convert("RGBA")
        alpha_extrema = rgba.getchannel("A").getextrema()
        if alpha_extrema[0] == 255:
            raise ValueError(f"蒙版图片 #{file_id} 没有任何透明区域（Alpha 全为 255），无法定位重绘区域")
        if rgba.size != target_size:
            rgba = rgba.resize(target_size, Image.Resampling.NEAREST)
        if binary:
            if alpha_extrema[0] >= 128:
                raise ValueError(f"蒙版图片 #{file_id} 没有任何有效透明区域（Alpha 均 >= 128），无法定位重绘区域")
            out_img = rgba.getchannel("A").point(lambda a: 255 if a < 128 else 0, mode="L").convert("RGB")
        else:
            out_img = rgba
        buf = io.BytesIO()
        out_img.save(buf, format="PNG", optimize=True)
        data = buf.getvalue()
        if len(data) > max_bytes:
            raise ValueError(f"蒙版图片 #{file_id} 超过大小上限 ({len(data)} > {max_bytes})")
        return PreparedImage(
            file_id=file_id,
            data=data,
            mime_type="image/png",
            width=out_img.width,
            height=out_img.height,
            filename=f"mask_{file_id}.png",
        )


async def prepare_reference_images(
    file_store: FileStore,
    file_ids: list[int] | tuple[int, ...],
    *,
    max_count: int = 8,
    max_bytes: int = 16 * 1024 * 1024,
    max_dimension: int = 4096,
) -> list[PreparedImage]:
    if len(file_ids) > max_count:
        raise ValueError(f"参考图数量不能超过 {max_count} 张（收到 {len(file_ids)} 张）")
    loop = asyncio.get_running_loop()
    prepared: list[PreparedImage] = []
    for raw_fid in file_ids:
        fid = int(raw_fid)
        stored, raw_bytes = await file_store.materialize(fid)
        if stored.kind != "image":
            raise ValueError(f"文件 #{fid} 不是图片（kind={stored.kind}）")
        item = await loop.run_in_executor(
            None,
            lambda f=fid, b=raw_bytes, m=stored.mime_type: _prepare_reference_sync(
                f,
                b,
                m,
                max_bytes=max_bytes,
                max_dimension=max_dimension,
            ),
        )
        prepared.append(item)
    return prepared


def _ensure_min_area_sync(image: PreparedImage, min_area: int) -> PreparedImage:
    if image.width * image.height >= min_area:
        return image
    scale = math.sqrt(min_area / max(1, image.width * image.height))
    new_w = max(1, math.ceil(image.width * scale))
    new_h = max(1, math.ceil(image.height * scale))
    with Image.open(io.BytesIO(image.data)) as img:
        img.load()
        has_alpha = "A" in img.getbands() or "transparency" in img.info or img.mode in {"RGBA", "LA", "PA"}
        mode = "RGBA" if has_alpha else "RGB"
        resized = img.convert(mode).resize((new_w, new_h), Image.Resampling.LANCZOS)
        buf = io.BytesIO()
        if has_alpha or image.mime_type == "image/png":
            resized.save(buf, format="PNG", optimize=True)
            out_mime, ext = "image/png", "png"
        else:
            resized.save(buf, format="JPEG", quality=92, optimize=True)
            out_mime, ext = "image/jpeg", "jpg"
    return PreparedImage(
        file_id=image.file_id,
        data=buf.getvalue(),
        mime_type=out_mime,
        width=new_w,
        height=new_h,
        filename=f"ref_{image.file_id}.{ext}",
    )


async def ensure_min_image_area(image: PreparedImage, *, min_area: int = 512 * 512) -> PreparedImage:
    if image.width * image.height >= min_area:
        return image
    loop = asyncio.get_running_loop()
    return await loop.run_in_executor(None, lambda: _ensure_min_area_sync(image, min_area))


async def prepare_mask_image(
    file_store: FileStore,
    mask_file_id: int,
    *,
    target_size: tuple[int, int],
    max_bytes: int = 16 * 1024 * 1024,
    binary: bool = False,
) -> PreparedImage:
    fid = int(mask_file_id)
    stored, raw_bytes = await file_store.materialize(fid)
    if stored.kind != "image":
        raise ValueError(f"蒙版文件 #{fid} 不是图片（kind={stored.kind}）")
    loop = asyncio.get_running_loop()
    return await loop.run_in_executor(
        None,
        lambda: _prepare_mask_sync(
            fid,
            raw_bytes,
            target_size=target_size,
            max_bytes=max_bytes,
            binary=binary,
        ),
    )
