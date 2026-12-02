# SPDX-License-Identifier: GPL-3.0-or-later
# KDF / ION writing derived from kpfgen kdf.py (https://github.com/xxyzz/kpfgen)

from __future__ import annotations

from collections import deque
from concurrent.futures import Future, ThreadPoolExecutor
import io
import logging
import os
import random
import sqlite3
import string
import tempfile
import time
from pathlib import Path
from typing import Any, Literal

from amazon.ion import simpleion
from amazon.ion.core import IonType
from amazon.ion.simple_types import (
    IonPyBool,
    IonPyDict,
    IonPyFloat,
    IonPyInt,
    IonPyList,
    IonPySymbol,
    IonPyText,
)
from amazon.ion.symbols import SymbolTableCatalog, shared_symbol_table
import numpy as np
from PIL import Image

from .epub_collect import EPUBMetadata
from .rainbow_artifacts_eraser import gpu_runtime_status
from .yj_symbols import YJ_CONVERSION_SYMBOLS, YJ_SYMBOLS

logger = logging.getLogger(__name__)

TOOL_NAME = "kckfxgen"
TOOL_VERSION = "0.1.0"

JPEG_REENCODE_QUALITY = 80
PNG_REENCODE_COMPRESS_LEVEL = 3
PAGE_THUMBNAIL_SIZE = (270, 384)

_png_quant_dither_none = getattr(getattr(Image, "Dither", None), "NONE", Image.NONE)


def _sym(name: str) -> IonPySymbol:
    return IonPySymbol.from_value(IonType.SYMBOL, name)


def _kfx_id(value: str) -> IonPyText:
    return IonPyText.from_value(IonType.STRING, value, ("kfx_id",))


def _struct(fields: dict[str, Any], annotation: str | None = None) -> IonPyDict:
    if annotation:
        return IonPyDict.from_value(IonType.STRUCT, fields, (annotation,))
    return IonPyDict.from_value(IonType.STRUCT, fields)


def _png_for_reencode_after_rainbow(
    cleaned: Image.Image, source: Image.Image
) -> Image.Image:
    """Preserve palette mode when possible after Colorsoft rainbow artifact removal."""
    if source.mode == "P" and source.palette is not None:
        return cleaned.quantize(palette=source, dither=_png_quant_dither_none)
    return cleaned


def _png_save_kwargs() -> dict[str, Any]:
    return {
        "compress_level": PNG_REENCODE_COMPRESS_LEVEL,
    }


def _make_page_thumbnail(
    image_bytes: bytes | None = None,
    *,
    source_image: Image.Image | None = None,
) -> tuple[bytes, int, int] | None:
    """Create the small JPEG preview referenced by a KFX page resource."""
    opened_local = False
    src = source_image
    try:
        if src is None:
            if image_bytes is None:
                return None
            src = Image.open(io.BytesIO(image_bytes))
            src.load()
            opened_local = True
        thumbnail = src.copy()
        thumbnail.thumbnail(PAGE_THUMBNAIL_SIZE, Image.Resampling.BILINEAR)
        if thumbnail.mode not in ("L", "RGB"):
            if "A" in thumbnail.getbands():
                rgba = thumbnail.convert("RGBA")
                background = Image.new("RGB", rgba.size, "white")
                background.paste(rgba, mask=rgba.getchannel("A"))
                thumbnail = background
            else:
                thumbnail = thumbnail.convert("RGB")
        width, height = thumbnail.size
        output = io.BytesIO()
        thumbnail.save(output, format="JPEG", quality=82, optimize=False)
        return output.getvalue(), width, height
    except (OSError, ValueError):
        logger.warning("Failed to create KFX thumbnail for page.")
        return None
    finally:
        if opened_local and src is not None:
            src.close()


def _jpeg_reencode_kwargs_from_source(im: Image.Image) -> dict[str, Any]:
    """Extract fast JPEG encoding options from a source PIL image."""
    kwargs: dict[str, Any] = {"optimize": False}
    qt = getattr(im, "quantization", None)
    if im.format == "JPEG" and isinstance(qt, dict) and qt:
        kwargs["qtables"] = qt
    else:
        q = im.info.get("quality")
        if isinstance(q, (int, float)) and 1 <= int(q) <= 95:
            kwargs["quality"] = int(q)
        else:
            kwargs["quality"] = JPEG_REENCODE_QUALITY
    if im.info.get("progressive"):
        kwargs["progressive"] = True
    return kwargs


# sqlite_master.sql must match single-line DDL in kfxlib's kpf_container.py.
_KDF_SCHEMA_SQL = (
    "CREATE TABLE capabilities(key char(20), version smallint, primary key (key, version)) without rowid;\n"
    "CREATE TABLE fragments(id char(40), payload_type char(10), payload_value blob, primary key (id));\n"
    "CREATE TABLE fragment_properties(id char(40), key char(40), value char(40), primary key (id, key, value)) without rowid;\n"
    "CREATE TABLE gc_fragment_properties(id varchar(40), key varchar(40), value varchar(40), primary key (id, key, value)) without rowid;\n"
    "CREATE TABLE gc_reachable(id varchar(40), primary key (id)) without rowid;\n"
    "INSERT INTO capabilities VALUES('db.schema', 1);\n"
)


def remove_ion_table(binary: bytes) -> bytes:
    return b"\xe0\x01\x00\xea" + binary[36:]


def int_to_base32(num: int) -> str:
    if num == 0:
        return "0"
    symbols = "0123456789ABCDEFGHJKMNPRSTUVWXYZ"
    digits: list[str] = []
    while num > 0:
        digits.append(symbols[num % 32])
        num //= 32
    digits.reverse()
    return "".join(digits)


def _unlink_retry(path: Path, attempts: int = 8, base_delay: float = 0.05) -> None:
    """Retry file removal briefly if another process holds a transient lock."""
    for i in range(attempts):
        try:
            path.unlink()
            return
        except FileNotFoundError:
            return
        except OSError:
            if i == attempts - 1:
                raise
            time.sleep(base_delay * (i + 1))


def _install_db_from_temp(tmp_path: Path, final_path: Path) -> None:
    """Atomically replace target KDF path after closing SQLite connection."""
    final_path = final_path.resolve()
    tmp_path = tmp_path.resolve()
    if final_path.exists():
        _unlink_retry(final_path)
    tmp_path.replace(final_path)


def _first_portrait_cover_index(
    paths: list[Path], *, rotate_landscape_90: bool = False
) -> int:
    """Return index of the first portrait image (height > width), or 0."""
    for i, p in enumerate(paths):
        try:
            with Image.open(p) as im:
                w, h = im.size
        except OSError as e:
            logger.debug("[kdf] Skipping cover candidate: %s — %s", p, e)
            continue
        effective_portrait = h > w or (rotate_landscape_90 and w > h)
        if effective_portrait:
            logger.debug(
                "[kdf] Selected portrait cover: index=%d path=%s (%dx%d)", i, p, w, h
            )
            return i
    logger.debug("[kdf] No portrait image found; falling back to index 0")
    return 0


def _sniff_jpeg_png_format(raw: bytes, suffix: str) -> str | None:
    """Detect JPEG or PNG from magic bytes, falling back to file extension."""
    if raw.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png"
    if len(raw) >= 3 and raw[:3] == b"\xff\xd8\xff":
        return "jpg"
    s = suffix.lower()
    if s in (".jpg", ".jpeg"):
        return "jpg"
    if s == ".png":
        return "png"
    return None


def _find_active_spans(
    activity: np.ndarray, min_activity: float, min_gap: int
) -> list[tuple[int, int]]:
    """Return contiguous (start, end) index spans where activity exceeds min_activity."""
    active = activity > min_activity
    spans: list[tuple[int, int]] = []
    start: int | None = None
    gap_count = 0

    for idx, is_active in enumerate(active):
        if is_active:
            if start is None:
                start = idx
            gap_count = 0
        elif start is not None:
            gap_count += 1
            if gap_count > min_gap:
                end = idx - gap_count
                if end >= start:
                    spans.append((start, end))
                start = None
                gap_count = 0

    if start is not None:
        spans.append((start, len(active) - 1 - gap_count))

    return spans


def _filter_page_number_span(
    spans: list[tuple[int, int]],
    row_activity: np.ndarray,
    total_height: int,
    max_span_ratio: float = 0.04,
    min_gap_ratio: float = 0.005,
    max_activity_ratio: float = 0.25,
) -> list[tuple[int, int]]:
    """Drop small, isolated bottom-margin spans likely corresponding to a page number."""
    if len(spans) <= 1:
        return spans

    main_peak = float(np.max(row_activity))
    if main_peak <= 0.0:
        return spans

    filtered = list(spans)
    while len(filtered) > 1:
        _, prev_end = filtered[-2]
        curr_start, curr_end = filtered[-1]

        span_height = curr_end - curr_start + 1
        gap_height = curr_start - prev_end - 1
        span_peak = float(np.max(row_activity[curr_start : curr_end + 1]))

        is_small = span_height <= total_height * max_span_ratio
        is_isolated = gap_height >= total_height * min_gap_ratio
        is_low_density = span_peak <= main_peak * max_activity_ratio

        if is_small and is_isolated and is_low_density:
            filtered.pop()
        else:
            break

    return filtered


def _fit_box_to_aspect_ratio(
    box: tuple[int, int, int, int],
    target_ratio: float,
    img_width: int,
    img_height: int,
) -> tuple[int, int, int, int]:
    """Expand or adjust (left, top, right, bottom) to match target_ratio within image bounds."""
    left, top, right, bottom = [float(v) for v in box]

    width = max(1.0, right - left)
    height = max(1.0, bottom - top)
    current_ratio = width / height

    if current_ratio < target_ratio:
        desired_width = min(float(img_width), height * target_ratio)
        delta = desired_width - width
        left -= delta / 2.0
        right += delta / 2.0
    elif current_ratio > target_ratio:
        desired_height = min(float(img_height), width / target_ratio)
        delta = desired_height - height
        top -= delta / 2.0
        bottom += delta / 2.0

    if left < 0.0:
        right = min(float(img_width), right - left)
        left = 0.0
    if right > float(img_width):
        left = max(0.0, left - (right - float(img_width)))
        right = float(img_width)

    if top < 0.0:
        bottom = min(float(img_height), bottom - top)
        top = 0.0
    if bottom > float(img_height):
        top = max(0.0, top - (bottom - float(img_height)))
        bottom = float(img_height)

    final_w = right - left
    final_h = bottom - top
    if final_w / max(1.0, final_h) < target_ratio:
        center_h = (top + bottom) / 2.0
        new_h = min(float(img_height), final_w / target_ratio)
        top = max(0.0, center_h - new_h / 2.0)
        bottom = min(float(img_height), top + new_h)
    elif final_w / max(1.0, final_h) > target_ratio:
        center_w = (left + right) / 2.0
        new_w = min(float(img_width), final_h * target_ratio)
        left = max(0.0, center_w - new_w / 2.0)
        right = min(float(img_width), left + new_w)

    x0 = max(0, min(img_width - 1, int(round(left))))
    y0 = max(0, min(img_height - 1, int(round(top))))
    x1 = max(x0 + 1, min(img_width, int(round(right))))
    y1 = max(y0 + 1, min(img_height, int(round(bottom))))
    return (x0, y0, x1, y1)


def _autocrop_image(
    src_img: Image.Image,
    ink_threshold: int = 200,
    min_gap: int = 6,
    min_activity: float = 0.002,
    crop_mode: Literal["keep_ratio", "full"] = "keep_ratio",
) -> Image.Image:
    """Autocrop a PIL image in memory while preserving aspect ratio and filtering page numbers."""
    orig_width, orig_height = src_img.size

    gray_img = src_img if src_img.mode == "L" else src_img.convert("L")
    gray = np.asarray(gray_img, dtype=np.uint8)
    ink_mask = gray < ink_threshold

    row_activity = ink_mask.mean(axis=1)
    row_spans = _find_active_spans(
        row_activity, min_activity=min_activity, min_gap=min_gap
    )
    valid_row_spans = _filter_page_number_span(
        row_spans,
        row_activity=row_activity,
        total_height=orig_height,
    )

    if valid_row_spans:
        top = max(0, valid_row_spans[0][0])
        bottom = min(orig_height, valid_row_spans[-1][1] + 1)
    else:
        top, bottom = 0, orig_height

    col_activity = ink_mask[top:bottom, :].mean(axis=0)
    col_spans = _find_active_spans(
        col_activity, min_activity=min_activity, min_gap=min_gap
    )

    if col_spans:
        left = max(0, col_spans[0][0])
        right = min(orig_width, col_spans[-1][1] + 1)
    else:
        left, right = 0, orig_width

    raw_box = (left, top, right, bottom)

    if crop_mode == "keep_ratio":
        crop_box = _fit_box_to_aspect_ratio(
            box=raw_box,
            target_ratio=orig_width / orig_height,
            img_width=orig_width,
            img_height=orig_height,
        )
    else:
        crop_box = raw_box

    return src_img.crop(crop_box)


def _fit_size_to_target(
    width: int,
    height: int,
    target: dict[str, Any],
) -> tuple[int, int]:
    """Compute final dimensions bounded by target screen resolution."""
    target_w = int(target["width"])
    target_h = int(target["height"])

    scale = 1.0
    if width > target_w:
        scale = min(scale, target_w / width)
    if height > target_h:
        scale = min(scale, target_h / height)

    if scale >= 1.0:
        return width, height

    new_w = max(1, round(width * scale))
    new_h = max(1, round(height * scale))
    return new_w, new_h


def _transpose_rotate_90_ccw(im: Image.Image) -> Image.Image:
    """Rotate image 90 degrees counter-clockwise."""
    trans = getattr(Image, "Transpose", None)
    if trans is not None:
        return im.transpose(trans.ROTATE_90)
    return im.transpose(Image.ROTATE_90)  # type: ignore[attr-defined]


def _rgb_for_jpeg(im: Image.Image) -> Image.Image:
    """Convert image to RGB for JPEG encoding (compositing alpha over white)."""
    if im.mode == "RGBA":
        bg = Image.new("RGBA", im.size, (255, 255, 255, 255))
        bg.paste(im, mask=im.split()[3])
        return bg.convert("RGB")
    if im.mode != "RGB":
        return im.convert("RGB")
    return im


def _encode_final_image(
    im: Image.Image,
    ion_fmt: str,
    *,
    source_jpeg_kwargs: dict[str, Any] | None = None,
    was_converted_from_png: bool = False,
) -> tuple[bytes, Image.Image]:
    """Encode final PIL image once for KDF output without slow multi-pass Huffman optimization."""
    buf = io.BytesIO()
    fmt_norm = ion_fmt.lower()
    if fmt_norm in ("jpg", "jpeg"):
        out_im = _rgb_for_jpeg(im)
        if was_converted_from_png and source_jpeg_kwargs:
            out_im.save(buf, format="JPEG", **source_jpeg_kwargs)
        else:
            out_im.save(buf, format="JPEG", quality=90, optimize=False)
        return buf.getvalue(), out_im
    im.save(buf, format="PNG", **_png_save_kwargs())
    return buf.getvalue(), im


def _load_page_raster_for_kdf(
    image_path: Path,
    *,
    rotate_landscape_90: bool,
    erase_colorsoft_rainbow: bool,
    rainbow_use_gpu: bool = False,
    target: dict[str, Any] | None = None,
    auto_crop_comic_page: Literal[False, "keep_ratio", "full"] = False,
    margin: int = 0,
) -> tuple[bytes, str, int, int, Image.Image]:
    """Decode once, apply transforms in memory, and encode once."""
    from .rainbow_artifacts_eraser import erase_rainbow_artifacts

    target_w = int(target["width"])
    target_h = int(target["height"])

    raw = image_path.read_bytes()
    fmt = _sniff_jpeg_png_format(raw, image_path.suffix)
    if fmt is None:
        raise ValueError(f"Only JPEG/PNG pages are supported: {image_path}")

    with Image.open(io.BytesIO(raw)) as opened:
        opened.load()
        source_jpeg_kwargs = (
            _jpeg_reencode_kwargs_from_source(opened) if fmt == "png" else None
        )
        working: Image.Image = opened

        if auto_crop_comic_page:
            working = _autocrop_image(working, crop_mode=auto_crop_comic_page)

        w, h = working.size
        available_w = target_w - (margin * 2)
        available_h = target_h - (margin * 2)
        scale = min(available_w / w, available_h / h)
        new_w = round(w * scale)
        new_h = round(h * scale)

        scaled = (
            working
            if (new_w == w and new_h == h)
            else working.resize((new_w, new_h), Image.Resampling.BICUBIC)
        )
        canvas_mode = "L" if scaled.mode == "L" else "RGB"
        bg_color = 255 if canvas_mode == "L" else (255, 255, 255)
        if scaled.mode != canvas_mode:
            scaled = scaled.convert(canvas_mode)

        if new_w == target_w and new_h == target_h:
            working = scaled
        else:
            canvas = Image.new(canvas_mode, (target_w, target_h), color=bg_color)
            offset_x = (target_w - new_w) // 2
            offset_y = (target_h - new_h) // 2
            canvas.paste(scaled, (offset_x, offset_y))
            working = canvas

        was_png = fmt == "png"
        ion_fmt = "jpg" if was_png else fmt

        if erase_colorsoft_rainbow:
            is_color = working.mode in ("RGB", "RGBA")
            cleaned = erase_rainbow_artifacts(
                working, is_color, use_gpu=rainbow_use_gpu
            )
            if ion_fmt == "png":
                cleaned = _png_for_reencode_after_rainbow(cleaned, working)
            working = cleaned

        im_width, im_height = working.size
        if rotate_landscape_90 and im_width > im_height:
            working = _transpose_rotate_90_ccw(working).copy()
            im_width, im_height = working.size

        image_bytes, final_im = _encode_final_image(
            working,
            ion_fmt,
            source_jpeg_kwargs=source_jpeg_kwargs,
            was_converted_from_png=was_png,
        )
        if final_im is opened:
            final_im = opened.copy()

    return image_bytes, ion_fmt, im_width, im_height, final_im


def _parallel_raster_row(
    task: tuple[
        Path,
        bool,
        bool,
        bool,
        dict[str, Any] | None,
        Literal[False, "keep_ratio", "full"],
    ],
) -> tuple[bytes, str, int, int, Image.Image]:
    """Worker target for streaming parallel page raster preprocessing."""
    (
        image_path,
        rotate_landscape_90,
        erase_colorsoft_rainbow,
        rainbow_use_gpu,
        target,
        auto_crop,
    ) = task
    return _load_page_raster_for_kdf(
        image_path,
        rotate_landscape_90=rotate_landscape_90,
        erase_colorsoft_rainbow=erase_colorsoft_rainbow,
        rainbow_use_gpu=rainbow_use_gpu,
        target=target,
        auto_crop_comic_page=auto_crop,
    )


class ImageKdfWriter:
    def __init__(self, epub_metadata: EPUBMetadata) -> None:
        self.epub_metadata = epub_metadata
        self.symbol_table = shared_symbol_table(
            "YJ_symbols", 10, YJ_SYMBOLS + YJ_CONVERSION_SYMBOLS
        )
        self.catalog = SymbolTableCatalog()
        self.catalog.register(self.symbol_table)
        self.fragment_id = 0
        self.conn: sqlite3.Connection | None = None
        self.res_dir: Path | None = None

    def create_fragment_id(self, prefix: str) -> str:
        fragment_id_str = prefix + int_to_base32(self.fragment_id)
        self.fragment_id += 1
        return fragment_id_str

    def create_kdf(
        self,
        _work_root: Path,
        db_path: Path,
        image_paths: list[Path],
        *,
        spread_pair_starts: set[int] | None = None,
        cover_index: int | None = None,
        cover_from_first_portrait: bool = False,
        rotate_landscape_90: bool = False,
        erase_colorsoft_rainbow: bool = False,
        colorsoft_page_workers: int = 1,
        rainbow_use_gpu: bool = False,
        page_progression: Literal["ltr", "rtl"] = "ltr",
        layout_view: Literal["fixed", "virtual"] = "fixed",
        virtual_panel_axis: Literal["vertical", "horizontal"] = "vertical",
        target: dict[str, Any] | None = None,
        auto_crop_comic_page: Literal[False, "keep_ratio", "full"] = False,
    ) -> None:
        self.res_dir = db_path.parent / "res"
        cover_idx = (
            cover_index
            if cover_index is not None
            else (
                _first_portrait_cover_index(
                    image_paths, rotate_landscape_90=rotate_landscape_90
                )
                if cover_from_first_portrait
                else 0
            )
        )
        spread_pair_starts = set(spread_pair_starts or ())
        if any(i < 0 or i + 1 >= len(image_paths) for i in spread_pair_starts):
            raise ValueError("Page spread index out of range for KDF images.")
        self.res_dir.mkdir(exist_ok=True)
        db_path = db_path.resolve()
        parent = db_path.parent
        tmp_fd, tmp_name = tempfile.mkstemp(
            suffix=".kdf",
            prefix=".book_kdf_wip_",
            dir=parent,
        )
        os.close(tmp_fd)
        tmp_db = Path(tmp_name)

        executor: ThreadPoolExecutor | None = None
        pending_futures: deque[Future[tuple[bytes, str, int, int, Image.Image]]] = (
            deque()
        )
        try:
            self._create_kdf_tables(tmp_db)
            assert self.conn is not None
            self.conn.execute("PRAGMA synchronous=NORMAL")
            self.conn.execute("BEGIN IMMEDIATE")
            try:
                self._insert_ion_symbol_table()

                all_structure_ids: dict[str, list[tuple[str, int]]] = {}
                section_ids: list[str] = []
                first_cover_res = ""
                authoring_aux_ids: list[str] = []

                total_pages = len(image_paths)
                worker_count = min(max(1, colorsoft_page_workers), max(1, total_pages))
                use_streaming_pool = worker_count > 1 and total_pages > 1
                prefetch_limit = worker_count * 2
                next_submit_idx = 0

                if use_streaming_pool:
                    executor = ThreadPoolExecutor(max_workers=worker_count)
                    while (
                        next_submit_idx < total_pages
                        and len(pending_futures) < prefetch_limit
                    ):
                        pending_futures.append(
                            executor.submit(
                                _parallel_raster_row,
                                (
                                    image_paths[next_submit_idx],
                                    rotate_landscape_90,
                                    erase_colorsoft_rainbow,
                                    rainbow_use_gpu,
                                    target,
                                    auto_crop_comic_page,
                                ),
                            )
                        )
                        next_submit_idx += 1

                def _pop_next_raster() -> (
                    tuple[bytes, str, int, int, Image.Image] | None
                ):
                    nonlocal next_submit_idx
                    if not use_streaming_pool or executor is None:
                        return None
                    fut = pending_futures.popleft()
                    while (
                        next_submit_idx < total_pages
                        and len(pending_futures) < prefetch_limit
                    ):
                        pending_futures.append(
                            executor.submit(
                                _parallel_raster_row,
                                (
                                    image_paths[next_submit_idx],
                                    rotate_landscape_90,
                                    erase_colorsoft_rainbow,
                                    rainbow_use_gpu,
                                    target,
                                    auto_crop_comic_page,
                                ),
                            )
                        )
                        next_submit_idx += 1
                    return fut.result()

                progress_stride = 1 if total_pages <= 120 else max(1, total_pages // 20)
                if erase_colorsoft_rainbow:
                    if rainbow_use_gpu:
                        logger.info(
                            "[kdf] Colorsoft GPU status: %s", gpu_runtime_status()
                        )
                    else:
                        logger.info("[kdf] Colorsoft GPU status: off (CPU)")

                idx = 0
                while idx < total_pages:
                    img_path = image_paths[idx]
                    page_no = idx + 1
                    if (
                        page_no == 1
                        or page_no == total_pages
                        or (page_no % progress_stride == 0)
                    ):
                        logger.info(
                            "[kdf] Page progress %d/%d (%.1f%%) - %s",
                            page_no,
                            total_pages,
                            (page_no * 100.0) / max(1, total_pages),
                            img_path.name,
                        )

                    if idx in spread_pair_starts:
                        pr1 = _pop_next_raster()
                        pr2 = _pop_next_raster()
                        section_id, spm_list, res_ids, aux_ids = (
                            self._add_facing_image_section(
                                [img_path, image_paths[idx + 1]],
                                virtual_panel_axis=virtual_panel_axis,
                                rotate_landscape_90=rotate_landscape_90,
                                erase_colorsoft_rainbow=erase_colorsoft_rainbow,
                                preloaded_rasters=(
                                    [pr1, pr2] if use_streaming_pool else None
                                ),
                                rainbow_use_gpu=rainbow_use_gpu,
                                target=target,
                                auto_crop_comic_page=auto_crop_comic_page,
                            )
                        )
                        if layout_view == "virtual":
                            authoring_aux_ids.extend(aux_ids)
                        section_ids.append(section_id)
                        all_structure_ids[section_id] = spm_list
                        if idx == cover_idx or idx + 1 == cover_idx:
                            first_cover_res = res_ids[cover_idx - idx]
                        idx += 2
                        continue

                    pr = _pop_next_raster()
                    if layout_view == "virtual":
                        section_id, spm_list, res_id, aux_id = (
                            self._add_virtual_panel_image_section(
                                img_path,
                                rotate_landscape_90=rotate_landscape_90,
                                erase_colorsoft_rainbow=erase_colorsoft_rainbow,
                                virtual_panel_axis=virtual_panel_axis,
                                preloaded_raster=pr,
                                rainbow_use_gpu=rainbow_use_gpu,
                                target=target,
                                auto_crop_comic_page=auto_crop_comic_page,
                            )
                        )
                        authoring_aux_ids.append(aux_id)
                    else:
                        section_id, spm_list, res_id = self._add_fixed_image_section(
                            img_path,
                            rotate_landscape_90=rotate_landscape_90,
                            erase_colorsoft_rainbow=erase_colorsoft_rainbow,
                            preloaded_raster=pr,
                            rainbow_use_gpu=rainbow_use_gpu,
                            target=target,
                            auto_crop_comic_page=auto_crop_comic_page,
                        )
                    section_ids.append(section_id)
                    all_structure_ids[section_id] = spm_list
                    if idx == cover_idx:
                        first_cover_res = res_id
                    idx += 1

                authoring_root_id: str | None = None
                if layout_view == "virtual":
                    authoring_root_id = self._insert_authoring_root(authoring_aux_ids)

                self._insert_book_metadata(
                    first_cover_res,
                    layout_view=layout_view,
                    has_page_spreads=bool(spread_pair_starts),
                )
                self._create_document_data(
                    section_ids,
                    cover_res_id=first_cover_res,
                    page_progression=page_progression,
                    layout_view=layout_view,
                    authoring_root_id=authoring_root_id,
                )
                self._create_section_pid_count_map(all_structure_ids)
                self.conn.commit()
            except BaseException:
                self.conn.rollback()
                raise

            self.conn.close()
            self.conn = None
            _install_db_from_temp(tmp_db, db_path)
        except BaseException:
            if self.conn is not None:
                try:
                    self.conn.close()
                except sqlite3.Error:
                    pass
                self.conn = None
            tmp_db.unlink(missing_ok=True)
            raise
        finally:
            if executor is not None:
                for fut in pending_futures:
                    fut.cancel()
                executor.shutdown(wait=False)

    def _create_kdf_tables(self, db_path: Path) -> None:
        self.conn = sqlite3.connect(
            db_path,
            isolation_level=None,
            timeout=60.0,
        )
        self.conn.executescript(_KDF_SCHEMA_SQL)

    def _insert_ion_symbol_table(self) -> None:
        max_id = 9 + len(YJ_SYMBOLS) + len(YJ_CONVERSION_SYMBOLS)
        ion_val = _struct(
            {
                "max_id": IonPyInt.from_value(IonType.INT, max_id),
                "imports": IonPyList.from_value(
                    IonType.LIST,
                    [
                        _struct(
                            {
                                "name": "YJ_symbols",
                                "version": IonPyInt.from_value(IonType.INT, 10),
                                "max_id": IonPyInt.from_value(
                                    IonType.INT, len(YJ_SYMBOLS)
                                ),
                            }
                        )
                    ],
                ),
                "symbols": IonPyList.from_value(
                    IonType.LIST, list(YJ_CONVERSION_SYMBOLS)
                ),
            },
            "$ion_symbol_table",
        )
        self._insert_blob_fragment("$ion_symbol_table", ion_val)
        self._insert_fragment("max_id", "blob", simpleion.dumps(max_id, binary=True))
        self._insert_fragment_properties(
            [
                ("$ion_symbol_table", "element_type", "$ion_symbol_table"),
                ("max_id", "element_type", "max_id"),
            ]
        )

    def _insert_fragment(
        self, fragment_id: str, payload_type: str, payload_value: str | bytes
    ) -> None:
        assert self.conn is not None
        if isinstance(payload_value, str):
            payload_value = payload_value.encode("utf-8")
        self.conn.execute(
            "INSERT INTO fragments VALUES(?, ?, ?)",
            (fragment_id, payload_type, payload_value),
        )

    def _insert_fragment_property(self, fragment_id: str, key: str, value: str) -> None:
        assert self.conn is not None
        self.conn.execute(
            "INSERT INTO fragment_properties VALUES(?, ?, ?)",
            (fragment_id, key, value),
        )

    def _insert_fragment_properties(self, data: list[tuple[str, str, str]]) -> None:
        assert self.conn is not None
        self.conn.executemany("INSERT INTO fragment_properties VALUES(?, ?, ?)", data)

    def _insert_blob_fragment(
        self, fragment_id: str, ion: str | IonPyDict, annotation: str = ""
    ) -> None:
        if isinstance(ion, str):
            value = simpleion.loads(ion, catalog=self.catalog)
            value = IonPyDict.from_value(IonType.STRUCT, value, (annotation,))
        else:
            value = ion
        self._insert_fragment(
            fragment_id,
            "blob",
            remove_ion_table(
                simpleion.dumps(value, binary=True, imports=(self.symbol_table,))
            ),
        )

    def _add_thumbnail_resource(
        self,
        image_bytes: bytes,
        *,
        source_image: Image.Image | None = None,
    ) -> str | None:
        """Store a page thumbnail and return its KFX resource symbol name."""
        assert self.res_dir is not None
        generated = _make_page_thumbnail(image_bytes, source_image=source_image)
        if generated is None:
            return None
        thumbnail_bytes, width, height = generated
        thumbnail_id = self.create_fragment_id("e")
        location_id = self.create_fragment_id("rsrc")
        (self.res_dir / location_id).write_bytes(thumbnail_bytes)

        thumbnail_ion = _struct(
            {
                "format": _sym("jpg"),
                "location": location_id,
                "resource_width": IonPyInt.from_value(IonType.INT, width),
                "resource_name": _kfx_id(thumbnail_id),
                "resource_height": IonPyInt.from_value(IonType.INT, height),
            },
            "external_resource",
        )
        self._insert_blob_fragment(thumbnail_id, thumbnail_ion)
        self._insert_fragment_properties(
            [
                (thumbnail_id, "child", location_id),
                (thumbnail_id, "element_type", "external_resource"),
                (location_id, "element_type", "bcRawMedia"),
            ]
        )
        self._insert_fragment(location_id, "blob", thumbnail_bytes)
        return thumbnail_id

    def _insert_book_metadata(
        self,
        cover_res_id: str,
        *,
        layout_view: Literal["fixed", "virtual"] = "fixed",
        has_page_spreads: bool = False,
    ) -> None:
        metadata: list[dict[str, object]] = [
            {
                "key": "book_id",
                "value": "".join(
                    random.choices(string.digits + string.ascii_letters, k=23)
                ),
            },
        ]
        if cover_res_id:
            metadata.append(
                {
                    "key": "cover_image",
                    "value": _kfx_id(cover_res_id),
                }
            )
        for metadata_key in ("language", "title", "description", "author", "publisher"):
            value = getattr(self.epub_metadata, metadata_key, "") or ""
            if isinstance(value, Path):
                continue
            if len(str(value)) > 0:
                metadata.append({"key": metadata_key, "value": str(value)})

        capability_metadata: list[dict[str, object]] = [
            {"key": "yj_fixed_layout", "value": 1},
            {
                "key": "yj_publisher_panels",
                "value": 0 if layout_view == "virtual" else 1,
            },
        ]
        if has_page_spreads:
            capability_metadata.append({"key": "yj_double_page_spread", "value": 1})

        ion = _struct(
            {
                "categorised_metadata": [
                    {
                        "category": "kindle_ebook_metadata",
                        "metadata": [
                            {"key": "selection", "value": "enabled"},
                            {"key": "nested_span", "value": "enabled"},
                        ],
                    },
                    {
                        "category": "kindle_capability_metadata",
                        "metadata": capability_metadata,
                    },
                    {
                        "category": "kindle_audit_metadata",
                        "metadata": [
                            {"key": "file_creator", "value": TOOL_NAME},
                            {"key": "creator_version", "value": TOOL_VERSION},
                        ],
                    },
                    {"category": "kindle_title_metadata", "metadata": metadata},
                ]
            },
            "book_metadata",
        )
        self._insert_blob_fragment("book_metadata", ion)
        self._insert_fragment_property("book_metadata", "element_type", "book_metadata")
        self._insert_content_features(
            layout_view=layout_view, has_page_spreads=has_page_spreads
        )

    def _insert_content_features(
        self,
        *,
        layout_view: Literal["fixed", "virtual"] = "fixed",
        has_page_spreads: bool = False,
    ) -> None:
        primary_key = (
            "yj_non_pdf_fixed_layout" if layout_view == "virtual" else "reflow-style"
        )
        primary_major = 2 if layout_view == "virtual" else 1
        features: list[IonPyDict] = [
            _struct(
                {
                    "namespace": "com.amazon.yjconversion",
                    "key": primary_key,
                    "version_info": _struct(
                        {
                            "version": _struct(
                                {
                                    "major_version": IonPyInt.from_value(
                                        IonType.INT, primary_major
                                    ),
                                    "minor_version": IonPyInt.from_value(
                                        IonType.INT, 0
                                    ),
                                }
                            )
                        }
                    ),
                }
            )
        ]
        if has_page_spreads:
            features.append(
                _struct(
                    {
                        "namespace": "com.amazon.yjconversion",
                        "key": "yj_double_page_spread",
                        "version_info": _struct(
                            {
                                "version": _struct(
                                    {
                                        "major_version": IonPyInt.from_value(
                                            IonType.INT, 1
                                        ),
                                        "minor_version": IonPyInt.from_value(
                                            IonType.INT, 0
                                        ),
                                    }
                                )
                            }
                        ),
                    }
                )
            )
        features.append(
            _struct(
                {
                    "namespace": "com.amazon.yjconversion",
                    "key": "yj_thumbnails_present",
                    "version_info": _struct(
                        {
                            "version": _struct(
                                {
                                    "major_version": IonPyInt.from_value(
                                        IonType.INT, 1
                                    ),
                                    "minor_version": IonPyInt.from_value(
                                        IonType.INT, 0
                                    ),
                                }
                            )
                        }
                    ),
                }
            )
        )
        ion = _struct(
            {
                "kfx_id": _sym("content_features"),
                "features": IonPyList.from_value(IonType.LIST, features),
            },
            "content_features",
        )
        self._insert_blob_fragment("content_features", ion)
        self._insert_fragment_property(
            "content_features", "element_type", "content_features"
        )

    def _insert_authoring_root(self, resource_aux_ids: list[str]) -> str:
        """Create root auxiliary_data fragment for virtual panel layout."""
        if not resource_aux_ids:
            raise ValueError("virtual layout requires at least one source auxiliary.")
        root_id = self.create_fragment_id("d")
        ion = _struct(
            {
                "kfx_id": _kfx_id(root_id),
                "metadata": IonPyList.from_value(
                    IonType.LIST,
                    [
                        _struct(
                            {
                                "key": "auxData_resource_list",
                                "value": IonPyList.from_value(
                                    IonType.LIST,
                                    [_kfx_id(x) for x in resource_aux_ids],
                                ),
                            }
                        )
                    ],
                ),
            },
            "auxiliary_data",
        )
        self._insert_blob_fragment(root_id, ion)
        self._insert_fragment_property(root_id, "element_type", "auxiliary_data")
        return root_id

    def _add_facing_image_section(
        self,
        image_paths: list[Path],
        *,
        virtual_panel_axis: Literal["vertical", "horizontal"],
        rotate_landscape_90: bool,
        erase_colorsoft_rainbow: bool,
        preloaded_rasters: list[tuple[bytes, str, int, int, Image.Image] | None] | None,
        rainbow_use_gpu: bool,
        target: dict[str, Any] | None,
        auto_crop_comic_page: Literal[False, "keep_ratio", "full"],
    ) -> tuple[str, list[tuple[str, int]], list[str], list[str]]:
        """Write two page images as one KDF page_spread reading section."""
        if len(image_paths) != 2:
            raise ValueError("A page_spread section requires exactly two pages.")
        assert self.res_dir is not None
        axis_sym = _sym(
            "vertical" if virtual_panel_axis == "vertical" else "horizontal"
        )

        section_id = self.create_fragment_id("c")
        template_id = self.create_fragment_id("i")
        story_id = self.create_fragment_id("l")
        page_nodes: list[tuple[str, str, str, str, str, str]] = []
        resource_ids: list[str] = []
        aux_ids: list[str] = []
        spm_list: list[tuple[str, int]] = [(template_id, 0)]

        for page_index, image_path in enumerate(image_paths):
            preloaded = (
                preloaded_rasters[page_index] if preloaded_rasters is not None else None
            )
            if preloaded is None:
                image_bytes, ion_fmt, width, height, decoded_im = (
                    _load_page_raster_for_kdf(
                        image_path,
                        rotate_landscape_90=rotate_landscape_90,
                        erase_colorsoft_rainbow=erase_colorsoft_rainbow,
                        rainbow_use_gpu=rainbow_use_gpu,
                        target=target,
                        auto_crop_comic_page=auto_crop_comic_page,
                    )
                )
            else:
                image_bytes, ion_fmt, width, height, decoded_im = preloaded

            try:
                outer_id = self.create_fragment_id("i")
                inner_id = self.create_fragment_id("i")
                image_struct_id = self.create_fragment_id("i")
                resource_id = self.create_fragment_id("e")
                location_id = self.create_fragment_id("rsrc")
                aux_id = self.create_fragment_id("d")
                thumbnail_id = self._add_thumbnail_resource(
                    image_bytes, source_image=decoded_im
                )

                (self.res_dir / location_id).write_bytes(image_bytes)
                resolved_path = str(image_path.resolve())
                mtime_val = str(int(image_path.stat().st_mtime))
                aux_ion = _struct(
                    {
                        "kfx_id": _kfx_id(aux_id),
                        "metadata": IonPyList.from_value(
                            IonType.LIST,
                            [
                                _struct({"key": "location", "value": resolved_path}),
                                _struct({"key": "modified_time", "value": mtime_val}),
                                _struct(
                                    {"key": "size", "value": str(len(image_bytes))}
                                ),
                                _struct({"key": "type", "value": "resource"}),
                                _struct(
                                    {"key": "resource_stream", "value": location_id}
                                ),
                            ],
                        ),
                    },
                    "auxiliary_data",
                )
                self._insert_blob_fragment(aux_id, aux_ion)
                self._insert_fragment_property(aux_id, "element_type", "auxiliary_data")

                res_fields: dict[str, Any] = {
                    "format": _sym(ion_fmt),
                    "location": location_id,
                    "auxiliary_data": _kfx_id(aux_id),
                    "resource_width": IonPyFloat.from_value(
                        IonType.FLOAT, float(width)
                    ),
                    "resource_name": _kfx_id(resource_id),
                    "resource_height": IonPyFloat.from_value(
                        IonType.FLOAT, float(height)
                    ),
                }
                if thumbnail_id:
                    res_fields["thumbnails"] = _kfx_id(thumbnail_id)
                self._insert_blob_fragment(
                    resource_id, _struct(res_fields, "external_resource")
                )

                properties = [
                    (resource_id, "child", location_id),
                    (resource_id, "element_type", "external_resource"),
                    (location_id, "element_type", "bcRawMedia"),
                ]
                if thumbnail_id:
                    properties.append((resource_id, "child", thumbnail_id))
                self._insert_fragment_properties(properties)
                self._insert_fragment(location_id, "blob", image_bytes)

                image_ion = _struct(
                    {
                        "kfx_id": _kfx_id(image_struct_id),
                        "width": IonPyInt.from_value(IonType.INT, width),
                        "resource_name": _kfx_id(resource_id),
                        "height": IonPyInt.from_value(IonType.INT, height),
                        "sizing_bounds": _sym("content_bounds"),
                        "type": _sym("image"),
                        "position": _sym("fixed"),
                    },
                    "structure",
                )
                self._insert_blob_fragment(image_struct_id, image_ion)
                self._insert_fragment_properties(
                    [
                        (image_struct_id, "element_type", "structure"),
                        (image_struct_id, "child", resource_id),
                    ]
                )

                inner_ion = _struct(
                    {
                        "kfx_id": _kfx_id(inner_id),
                        "width": IonPyInt.from_value(IonType.INT, width),
                        "height": IonPyInt.from_value(IonType.INT, height),
                        "sizing_bounds": _sym("content_bounds"),
                        "layout": axis_sym,
                        "type": _sym("container"),
                        "content_list": IonPyList.from_value(
                            IonType.LIST, [_kfx_id(image_struct_id)]
                        ),
                    },
                    "structure",
                )
                self._insert_blob_fragment(inner_id, inner_ion)
                self._insert_fragment_properties(
                    [
                        (inner_id, "element_type", "structure"),
                        (inner_id, "child", image_struct_id),
                    ]
                )

                outer_ion = _struct(
                    {
                        "kfx_id": _kfx_id(outer_id),
                        "writing_mode": _sym("horizontal_tb"),
                        "direction": _sym("ltr"),
                        "font_size": IonPyFloat.from_value(IonType.FLOAT, 16.0),
                        "fixed_width": IonPyInt.from_value(IonType.INT, width),
                        "fixed_height": IonPyInt.from_value(IonType.INT, height),
                        "layout": _sym("scale_fit"),
                        "float": _sym("center"),
                        "type": _sym("container"),
                        "content_list": IonPyList.from_value(
                            IonType.LIST, [_kfx_id(inner_id)]
                        ),
                    },
                    "structure",
                )
                self._insert_blob_fragment(outer_id, outer_ion)
                self._insert_fragment_properties(
                    [
                        (outer_id, "element_type", "structure"),
                        (outer_id, "child", inner_id),
                    ]
                )

                page_nodes.append(
                    (
                        outer_id,
                        inner_id,
                        image_struct_id,
                        resource_id,
                        location_id,
                        aux_id,
                    )
                )
                resource_ids.append(resource_id)
                aux_ids.append(aux_id)
                spm_list.extend(
                    [
                        (outer_id, len(spm_list)),
                        (inner_id, len(spm_list) + 1),
                        (image_struct_id, len(spm_list) + 2),
                    ]
                )
            finally:
                decoded_im.close()

        section_ion = _struct(
            {
                "section_name": _kfx_id(section_id),
                "page_templates": IonPyList.from_value(
                    IonType.LIST,
                    [
                        _struct(
                            {
                                "kfx_id": _kfx_id(template_id),
                                "story_name": _kfx_id(story_id),
                                "virtual_panel": _sym("enabled"),
                                "layout": _sym("page_spread"),
                                "type": _sym("container"),
                            },
                            "structure",
                        )
                    ],
                ),
            },
            "section",
        )
        self._insert_blob_fragment(section_id, section_ion)
        self._insert_fragment_property(section_id, "element_type", "section")

        storyline_ion = _struct(
            {
                "story_name": _kfx_id(story_id),
                "content_list": IonPyList.from_value(
                    IonType.LIST, [_kfx_id(node[0]) for node in page_nodes]
                ),
            },
            "storyline",
        )
        self._insert_blob_fragment(story_id, storyline_ion)
        storyline_properties = [
            (story_id, "element_type", "storyline"),
            (story_id, "child", story_id),
        ]
        storyline_properties.extend((story_id, "child", node[0]) for node in page_nodes)
        self._insert_fragment_properties(storyline_properties)

        contains_items = [
            IonPyList.from_value(
                IonType.LIST,
                [
                    IonPyInt.from_value(IonType.INT, pid + 1),
                    _kfx_id(fid),
                ],
            )
            for fid, pid in spm_list
        ]
        spm_ion = _struct(
            {
                "section_name": _kfx_id(section_id),
                "contains": IonPyList.from_value(IonType.LIST, contains_items),
            },
            "section_position_id_map",
        )
        spm_id = f"{section_id}-spm"
        self._insert_blob_fragment(spm_id, spm_ion)
        self._insert_fragment_property(
            spm_id, "element_type", "section_position_id_map"
        )
        self._insert_section_auxiliary_data(section_id)

        return section_id, spm_list, resource_ids, aux_ids

    def _add_virtual_panel_image_section(
        self,
        image_path: Path,
        *,
        rotate_landscape_90: bool = False,
        erase_colorsoft_rainbow: bool = False,
        virtual_panel_axis: Literal["vertical", "horizontal"] = "vertical",
        preloaded_raster: tuple[bytes, str, int, int, Image.Image] | None = None,
        rainbow_use_gpu: bool = False,
        target: dict[str, Any] | None = None,
        auto_crop_comic_page: Literal[False, "keep_ratio", "full"] = False,
    ) -> tuple[str, list[tuple[str, int]], str, str]:
        """Virtual panel layout with virtual_panel: enabled and three SPM slots."""
        assert self.res_dir is not None
        if preloaded_raster is not None:
            image_bytes, ion_fmt, im_width, im_height, decoded_im = preloaded_raster
        else:
            image_bytes, ion_fmt, im_width, im_height, decoded_im = (
                _load_page_raster_for_kdf(
                    image_path,
                    rotate_landscape_90=rotate_landscape_90,
                    erase_colorsoft_rainbow=erase_colorsoft_rainbow,
                    rainbow_use_gpu=rainbow_use_gpu,
                    target=target,
                    auto_crop_comic_page=auto_crop_comic_page,
                )
            )

        try:
            axis_sym = _sym(
                "vertical" if virtual_panel_axis == "vertical" else "horizontal"
            )
            section_id = self.create_fragment_id("c")
            section_struct_id = self.create_fragment_id("i")
            middle_id = self.create_fragment_id("i")
            image_struct_id = self.create_fragment_id("i")
            story_id = self.create_fragment_id("l")
            aux_id = self.create_fragment_id("d")

            section_ion = _struct(
                {
                    "section_name": _kfx_id(section_id),
                    "page_templates": IonPyList.from_value(
                        IonType.LIST,
                        [
                            _struct(
                                {
                                    "kfx_id": _kfx_id(section_struct_id),
                                    "story_name": _kfx_id(story_id),
                                    "fixed_width": IonPyInt.from_value(
                                        IonType.INT, im_width
                                    ),
                                    "virtual_panel": _sym("enabled"),
                                    "fixed_height": IonPyInt.from_value(
                                        IonType.INT, im_height
                                    ),
                                    "layout": _sym("scale_fit"),
                                    "float": _sym("center"),
                                    "type": _sym("container"),
                                },
                                "structure",
                            )
                        ],
                    ),
                },
                "section",
            )
            self._insert_blob_fragment(section_id, section_ion)
            self._insert_fragment_property(section_id, "element_type", "section")

            storyline_ion = _struct(
                {
                    "story_name": _kfx_id(story_id),
                    "content_list": IonPyList.from_value(
                        IonType.LIST, [_kfx_id(middle_id)]
                    ),
                },
                "storyline",
            )
            self._insert_blob_fragment(story_id, storyline_ion)
            self._insert_fragment_properties(
                [
                    (story_id, "child", middle_id),
                    (story_id, "child", story_id),
                    (story_id, "element_type", "storyline"),
                ]
            )

            middle_ion = _struct(
                {
                    "kfx_id": _kfx_id(middle_id),
                    "width": IonPyInt.from_value(IonType.INT, im_width),
                    "height": IonPyInt.from_value(IonType.INT, im_height),
                    "sizing_bounds": _sym("content_bounds"),
                    "layout": axis_sym,
                    "type": _sym("container"),
                    "content_list": IonPyList.from_value(
                        IonType.LIST, [_kfx_id(image_struct_id)]
                    ),
                },
                "structure",
            )
            self._insert_blob_fragment(middle_id, middle_ion)
            self._insert_fragment_properties(
                [
                    (middle_id, "element_type", "structure"),
                    (middle_id, "child", image_struct_id),
                ]
            )

            res_id = self.create_fragment_id("e")
            res_loc_id = self.create_fragment_id("rsrc")
            (self.res_dir / res_loc_id).write_bytes(image_bytes)
            thumbnail_id = self._add_thumbnail_resource(
                image_bytes, source_image=decoded_im
            )

            resolved_path = str(image_path.resolve())
            mtime_s = str(int(image_path.stat().st_mtime))
            size_s = str(len(image_bytes))

            aux_ion = _struct(
                {
                    "kfx_id": _kfx_id(aux_id),
                    "metadata": IonPyList.from_value(
                        IonType.LIST,
                        [
                            _struct({"key": "location", "value": resolved_path}),
                            _struct({"key": "modified_time", "value": mtime_s}),
                            _struct({"key": "size", "value": size_s}),
                            _struct({"key": "type", "value": "resource"}),
                            _struct({"key": "resource_stream", "value": res_loc_id}),
                        ],
                    ),
                },
                "auxiliary_data",
            )
            self._insert_blob_fragment(aux_id, aux_ion)
            self._insert_fragment_property(aux_id, "element_type", "auxiliary_data")

            res_fields: dict[str, Any] = {
                "format": _sym(ion_fmt),
                "location": res_loc_id,
                "auxiliary_data": _kfx_id(aux_id),
                "resource_width": IonPyFloat.from_value(IonType.FLOAT, float(im_width)),
                "resource_name": _kfx_id(res_id),
                "resource_height": IonPyFloat.from_value(
                    IonType.FLOAT, float(im_height)
                ),
            }
            if thumbnail_id:
                res_fields["thumbnails"] = _kfx_id(thumbnail_id)
            self._insert_blob_fragment(res_id, _struct(res_fields, "external_resource"))

            resource_properties = [
                (res_id, "child", res_loc_id),
                (res_id, "element_type", "external_resource"),
                (res_loc_id, "element_type", "bcRawMedia"),
            ]
            if thumbnail_id:
                resource_properties.append((res_id, "child", thumbnail_id))
            self._insert_fragment_properties(resource_properties)
            self._insert_fragment(res_loc_id, "blob", image_bytes)

            struct_ion = _struct(
                {
                    "kfx_id": _kfx_id(image_struct_id),
                    "width": IonPyInt.from_value(IonType.INT, im_width),
                    "resource_name": _kfx_id(res_id),
                    "height": IonPyInt.from_value(IonType.INT, im_height),
                    "sizing_bounds": _sym("content_bounds"),
                    "type": _sym("image"),
                    "position": _sym("fixed"),
                },
                "structure",
            )
            self._insert_blob_fragment(image_struct_id, struct_ion)
            self._insert_fragment_properties(
                [
                    (image_struct_id, "element_type", "structure"),
                    (image_struct_id, "child", res_id),
                ]
            )

            spm_ion = _struct(
                {
                    "section_name": _kfx_id(section_id),
                    "contains": IonPyList.from_value(
                        IonType.LIST,
                        [
                            IonPyList.from_value(
                                IonType.LIST,
                                [
                                    IonPyInt.from_value(IonType.INT, 1),
                                    _kfx_id(section_struct_id),
                                ],
                            ),
                            IonPyList.from_value(
                                IonType.LIST,
                                [
                                    IonPyInt.from_value(IonType.INT, 2),
                                    _kfx_id(middle_id),
                                ],
                            ),
                            IonPyList.from_value(
                                IonType.LIST,
                                [
                                    IonPyInt.from_value(IonType.INT, 3),
                                    _kfx_id(image_struct_id),
                                ],
                            ),
                        ],
                    ),
                },
                "section_position_id_map",
            )
            spm_id = f"{section_id}-spm"
            self._insert_blob_fragment(spm_id, spm_ion)
            self._insert_fragment_property(
                spm_id, "element_type", "section_position_id_map"
            )
            self._insert_section_auxiliary_data(section_id)

            spm_list: list[tuple[str, int]] = [
                (section_struct_id, 0),
                (middle_id, 1),
                (image_struct_id, 2),
            ]
            return section_id, spm_list, res_id, aux_id
        finally:
            decoded_im.close()

    def _insert_section_auxiliary_data(self, section_id: str) -> None:
        ad_id = section_id + "-ad"
        ion = _struct(
            {
                "kfx_id": _kfx_id(ad_id),
                "metadata": IonPyList.from_value(
                    IonType.LIST,
                    [
                        _struct(
                            {
                                "key": "IS_TARGET_SECTION",
                                "value": IonPyBool.from_value(IonType.BOOL, True),
                            }
                        )
                    ],
                ),
            },
            "auxiliary_data",
        )
        self._insert_blob_fragment(ad_id, ion)
        self._insert_fragment_properties(
            [
                (section_id, "child", ad_id),
                (ad_id, "element_type", "auxiliary_data"),
            ]
        )

    def _add_fixed_image_section(
        self,
        image_path: Path,
        *,
        rotate_landscape_90: bool = False,
        erase_colorsoft_rainbow: bool = False,
        preloaded_raster: tuple[bytes, str, int, int, Image.Image] | None = None,
        rainbow_use_gpu: bool = False,
        target: dict[str, Any] | None = None,
        auto_crop_comic_page: Literal[False, "keep_ratio", "full"] = False,
    ) -> tuple[str, list[tuple[str, int]], str]:
        assert self.res_dir is not None
        if preloaded_raster is not None:
            image_bytes, ion_fmt, im_width, im_height, decoded_im = preloaded_raster
        else:
            image_bytes, ion_fmt, im_width, im_height, decoded_im = (
                _load_page_raster_for_kdf(
                    image_path,
                    rotate_landscape_90=rotate_landscape_90,
                    erase_colorsoft_rainbow=erase_colorsoft_rainbow,
                    rainbow_use_gpu=rainbow_use_gpu,
                    target=target,
                    auto_crop_comic_page=auto_crop_comic_page,
                )
            )

        try:
            section_id = self.create_fragment_id("c")
            section_struct_id = self.create_fragment_id("i")
            story_id = self.create_fragment_id("l")
            section_ion = _struct(
                {
                    "section_name": _kfx_id(section_id),
                    "page_templates": IonPyList.from_value(
                        IonType.LIST,
                        [
                            _struct(
                                {
                                    "kfx_id": _kfx_id(section_struct_id),
                                    "story_name": _kfx_id(story_id),
                                    "fixed_width": IonPyInt.from_value(
                                        IonType.INT, im_width
                                    ),
                                    "fixed_height": IonPyInt.from_value(
                                        IonType.INT, im_height
                                    ),
                                    "layout": _sym("scale_fit"),
                                    "float": _sym("center"),
                                    "type": _sym("container"),
                                },
                                "structure",
                            )
                        ],
                    ),
                },
                "section",
            )
            self._insert_blob_fragment(section_id, section_ion)
            self._insert_fragment_property(section_id, "element_type", "section")

            struct_id = self.create_fragment_id("i")
            storyline_ion = _struct(
                {
                    "story_name": _kfx_id(story_id),
                    "content_list": IonPyList.from_value(
                        IonType.LIST, [_kfx_id(struct_id)]
                    ),
                },
                "storyline",
            )
            self._insert_blob_fragment(story_id, storyline_ion)
            self._insert_fragment_properties(
                [
                    (story_id, "child", struct_id),
                    (story_id, "child", story_id),
                    (story_id, "element_type", "storyline"),
                ]
            )

            res_id = self.create_fragment_id("e")
            res_loc_id = self.create_fragment_id("rsrc")
            (self.res_dir / res_loc_id).write_bytes(image_bytes)
            thumbnail_id = self._add_thumbnail_resource(
                image_bytes, source_image=decoded_im
            )

            res_fields: dict[str, Any] = {
                "format": _sym(ion_fmt),
                "location": res_loc_id,
                "resource_width": IonPyInt.from_value(IonType.INT, im_width),
                "resource_name": _kfx_id(res_id),
                "resource_height": IonPyInt.from_value(IonType.INT, im_height),
            }
            if thumbnail_id:
                res_fields["thumbnails"] = _kfx_id(thumbnail_id)
            self._insert_blob_fragment(res_id, _struct(res_fields, "external_resource"))

            resource_properties = [
                (res_id, "child", res_loc_id),
                (res_id, "element_type", "external_resource"),
                (res_loc_id, "element_type", "bcRawMedia"),
            ]
            if thumbnail_id:
                resource_properties.append((res_id, "child", thumbnail_id))
            self._insert_fragment_properties(resource_properties)
            self._insert_fragment(res_loc_id, "blob", image_bytes)

            style_id = self.create_fragment_id("s")
            style_ion = _struct(
                {
                    "font_size": _struct(
                        {
                            "value": IonPyFloat.from_value(IonType.FLOAT, 1.0),
                            "unit": _sym("rem"),
                        }
                    ),
                    "line_height": _struct(
                        {
                            "value": IonPyFloat.from_value(IonType.FLOAT, 1.0),
                            "unit": _sym("lh"),
                        }
                    ),
                    "style_name": _kfx_id(style_id),
                },
                "style",
            )
            self._insert_blob_fragment(style_id, style_ion)

            struct_ion = _struct(
                {
                    "kfx_id": _kfx_id(struct_id),
                    "style": _kfx_id(style_id),
                    "type": _sym("image"),
                    "resource_name": _kfx_id(res_id),
                },
                "structure",
            )
            self._insert_blob_fragment(struct_id, struct_ion)
            self._insert_fragment_property(struct_id, "element_type", "structure")
            self._insert_fragment_property(struct_id, "child", res_id)

            spm_ion = _struct(
                {
                    "section_name": _kfx_id(section_id),
                    "contains": IonPyList.from_value(
                        IonType.LIST,
                        [
                            IonPyList.from_value(
                                IonType.LIST,
                                [
                                    IonPyInt.from_value(IonType.INT, 1),
                                    _kfx_id(section_struct_id),
                                ],
                            ),
                            IonPyList.from_value(
                                IonType.LIST,
                                [
                                    IonPyInt.from_value(IonType.INT, 2),
                                    _kfx_id(struct_id),
                                ],
                            ),
                        ],
                    ),
                },
                "section_position_id_map",
            )
            spm_id = f"{section_id}-spm"
            self._insert_blob_fragment(spm_id, spm_ion)
            self._insert_fragment_property(
                spm_id, "element_type", "section_position_id_map"
            )
            self._insert_section_auxiliary_data(section_id)

            spm_list: list[tuple[str, int]] = [
                (section_struct_id, 0),
                (struct_id, 1),
            ]
            return section_id, spm_list, res_id
        finally:
            decoded_im.close()

    def _create_document_data(
        self,
        section_ids: list[str],
        *,
        cover_res_id: str,
        page_progression: Literal["ltr", "rtl"],
        layout_view: Literal["fixed", "virtual"] = "fixed",
        authoring_root_id: str | None = None,
    ) -> None:
        sections_list = IonPyList.from_value(
            IonType.LIST, [_kfx_id(s) for s in section_ids]
        )
        dir_sym = _sym("rtl" if page_progression == "rtl" else "ltr")
        reading_orders = IonPyList.from_value(
            IonType.LIST,
            [
                _struct(
                    {
                        "reading_order_name": _sym("default"),
                        "sections": sections_list,
                    }
                )
            ],
        )
        if layout_view == "virtual":
            if not authoring_root_id:
                raise ValueError("virtual layout requires authoring_root_id")
            document_data_ion = _struct(
                {
                    "direction": dir_sym,
                    "writing_mode": _sym("horizontal_tb"),
                    "column_count": _sym("auto"),
                    "selection": _sym("enabled"),
                    "spacing_percent_base": _sym("width"),
                    "font_size": IonPyFloat.from_value(IonType.FLOAT, 16.0),
                    "max_id": IonPyInt.from_value(IonType.INT, self.fragment_id),
                    "pan_zoom": _sym("enabled"),
                    "auxiliary_data": _struct(
                        {"yj.authoring": _kfx_id(authoring_root_id)}
                    ),
                    "reading_orders": reading_orders,
                },
                "document_data",
            )
        else:
            document_data_ion = _struct(
                {
                    "direction": dir_sym,
                    "writing_mode": _sym("horizontal_tb"),
                    "column_count": _sym("auto"),
                    "selection": _sym("enabled"),
                    "spacing_percent_base": _sym("width"),
                    "reading_orders": reading_orders,
                },
                "document_data",
            )
        self._insert_blob_fragment("document_data", document_data_ion)
        self._insert_fragment_property("document_data", "element_type", "document_data")

        meta_fields: dict[str, Any] = {"reading_orders": reading_orders}
        m = self.epub_metadata
        if (m.title or "").strip():
            meta_fields["title"] = m.title.strip()
        if (m.author or "").strip():
            meta_fields["author"] = m.author.strip()
        if (m.publisher or "").strip():
            meta_fields["publisher"] = m.publisher.strip()
        if (m.language or "").strip():
            meta_fields["language"] = m.language.strip()
        if (m.description or "").strip():
            meta_fields["description"] = m.description.strip()
        if cover_res_id:
            meta_fields["cover_image"] = _kfx_id(cover_res_id)

        self._insert_blob_fragment("metadata", _struct(meta_fields, "metadata"))
        self._insert_fragment_property("metadata", "element_type", "metadata")

    def _create_section_pid_count_map(
        self, structure_ids: dict[str, list[tuple[str, int]]]
    ) -> None:
        contains = IonPyList.from_value(
            IonType.LIST,
            [
                _struct(
                    {
                        "section_name": _kfx_id(section_id),
                        "length": IonPyInt.from_value(IonType.INT, len(spml)),
                    }
                )
                for section_id, spml in structure_ids.items()
            ],
        )
        map_ion = _struct({"contains": contains}, "yj.section_pid_count_map")
        self._insert_blob_fragment("yj.section_pid_count_map", map_ion)
        self._insert_fragment_property(
            "yj.section_pid_count_map",
            "element_type",
            "yj.section_pid_count_map",
        )
