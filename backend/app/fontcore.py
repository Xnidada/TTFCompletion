"""Core font-processing logic for TTFCompletion.

Compares an imported TrueType font against SIMSUN.TTC and fills every
character that the imported font cannot render (either absent from its
cmap, or mapped to an empty outline) with the corresponding glyph from
SIMSUN.TTC.

Design notes
------------
* Both SimSun and the imported fonts are glyf-based TrueType fonts, and
  SimSun's glyphs are all *simple* (no composite glyphs), which makes a
  direct per-glyph copy safe and lossless.
* Some real-world fonts are shipped with inconsistent `loca` / `hhea`
  counters; we normalise them so fontTools can decompile the `glyf` table.
* Units-per-em differ between fonts (SimSun uses 256), so coordinates and
  advance widths are scaled to the target's units-per-em.
"""

from __future__ import annotations

import copy
import io
import os
import struct
from typing import Callable, Iterable, Optional

from fontTools.ttLib import TTFont
from fontTools.ttLib.tables._g_l_y_f import GlyphCoordinates
from fontTools.ttLib.tables._c_m_a_p import cmap_format_4, cmap_format_12
from fontTools.ttLib.tables import ttProgram

ProgressCb = Optional[Callable[[float, str], None]]


class FontError(Exception):
    """Raised when a font cannot be processed."""


# ---------------------------------------------------------------------------
# Loading / repair
# ---------------------------------------------------------------------------

def open_ttfont(path: str, font_number: Optional[int] = None) -> TTFont:
    """Open a font and make sure its ``glyf`` table can be decompiled.

    Handles TrueType Collection (``.ttc``) inputs and repairs common
    counter inconsistencies (``loca`` entry count, ``hhea.numberOfHMetrics``)
    that otherwise make fontTools refuse the file.
    """
    kwargs = {"fontNumber": font_number} if font_number is not None else {}
    try:
        font = TTFont(path, **kwargs)
    except Exception as exc:  # pragma: no cover - defensive
        raise FontError(f"无法打开字体文件: {exc}") from exc

    if "glyf" not in font:
        raise FontError(
            "仅支持 TrueType 轮廓（glyf）字体；该文件使用 CFF/PostScript 轮廓，暂不支持补全。"
        )

    try:
        _normalise_tables(font)
        font["glyf"]  # force decompile; raises if still broken
    except FontError:
        raise
    except Exception as exc:
        raise FontError(f"字体轮廓数据损坏，无法解析: {exc}") from exc

    return font


def _normalise_tables(font: TTFont) -> None:
    """Fix loca / hhea counters that disagree with maxp.numGlyphs."""
    try:
        num_glyphs = font["maxp"].numGlyphs
    except Exception:
        return

    loca = font["loca"]
    locs = list(loca.locations)
    changed = False
    if len(locs) != num_glyphs + 1:
        locs = locs[: num_glyphs + 1]
        changed = True
    # enforce monotonic non-decreasing offsets
    for i in range(1, len(locs)):
        if locs[i] < locs[i - 1]:
            locs[i] = locs[i - 1]
            changed = True
    if changed:
        loca.locations = locs

    hhea = font["hhea"]
    if hhea.numberOfHMetrics > num_glyphs or hhea.numberOfHMetrics < 1:
        hhea.numberOfHMetrics = num_glyphs


# ---------------------------------------------------------------------------
# Glyph inspection
# ---------------------------------------------------------------------------

def glyph_is_empty(font: TTFont, glyph_name: str) -> bool:
    """True when a glyph carries no drawable ink."""
    try:
        g = font["glyf"][glyph_name]
    except Exception:
        return True
    nc = getattr(g, "numberOfContours", 0)
    if nc == 0:
        return True
    if nc < 0:  # composite glyph – assume it renders
        return False
    try:
        return (g.xMax - g.xMin) <= 0 or (g.yMax - g.yMin) <= 0
    except Exception:
        return False


def _renderable_cmap(font: TTFont) -> dict:
    """codepoint -> glyph name for codepoints that actually render ink."""
    try:
        cmap = font.getBestCmap() or {}
    except Exception as exc:
        raise FontError(f"无法读取字符映射表(cmip): {exc}") from exc
    out = {}
    for cp, name in cmap.items():
        if not glyph_is_empty(font, name):
            out[cp] = name
    return out


# ---------------------------------------------------------------------------
# Analysis
# ---------------------------------------------------------------------------

def analyze(target_path: str, simsun_path: str,
            font_number: Optional[int] = None) -> dict:
    """Compare the imported font with SIMSUN and report what is missing."""
    target = open_ttfont(target_path, font_number)
    simsun = open_ttfont(simsun_path, 0)

    try:
        t_all = target.getBestCmap() or {}
        s_all = simsun.getBestCmap() or {}

        # codepoints SimSun can render
        simsun_render = {cp: n for cp, n in s_all.items()
                         if not glyph_is_empty(simsun, n)}
        # codepoints the imported font renders
        target_render = {cp: n for cp, n in t_all.items()
                         if not glyph_is_empty(target, n)}

        simsun_total = len(simsun_render)
        covered = len(target_render)

        absent = [cp for cp in simsun_render if cp not in t_all]
        blank = [cp for cp in simsun_render
                 if cp in t_all and cp not in target_render]
        missing = sorted(set(absent) | set(blank))

        missing_set = set(missing)
        covered_in_simsun = sum(1 for cp in target_render if cp in simsun_render)
        coverage_pct = (covered_in_simsun / simsun_total * 100.0) if simsun_total else 0.0

        result = {
            "filename": os.path.basename(target_path),
            "units_per_em": target["head"].unitsPerEm,
            "glyph_count": target["maxp"].numGlyphs,
            "cmap_count": len(t_all),
            "render_count": covered,
            "simsun_total": simsun_total,
            "absent_count": len(absent),
            "blank_count": len(blank),
            "missing_count": len(missing),
            "coverage_pct": round(coverage_pct, 2),
            "missing_cps": missing,
            "absent_cps": sorted(absent),
            "blank_cps": sorted(blank),
        }
        return result
    finally:
        target.close()
        simsun.close()
        del missing_set


# ---------------------------------------------------------------------------
# Completion
# ---------------------------------------------------------------------------

def complete(target_path: str, simsun_path: str, output_path: str,
             font_number: Optional[int] = None,
             progress: ProgressCb = None) -> dict:
    """Fill every missing character in *target_path* using *simsun_path*.

    Writes a new TrueType font to *output_path* and returns statistics.
    """
    def tick(frac: float, msg: str):
        if progress:
            try:
                progress(max(0.0, min(1.0, frac)), msg)
            except Exception:
                pass

    tick(0.02, "正在加载字体…")
    target = open_ttfont(target_path, font_number)
    simsun = open_ttfont(simsun_path, 0)

    tick(0.08, "正在比对字符集…")
    t_all = target.getBestCmap() or {}
    s_all = simsun.getBestCmap() or {}

    simsun_render = {cp: n for cp, n in s_all.items()
                     if not glyph_is_empty(simsun, n)}
    target_render = {cp: n for cp, n in t_all.items()
                     if not glyph_is_empty(target, n)}

    absent = [cp for cp in simsun_render if cp not in t_all]
    blank = [cp for cp in simsun_render
             if cp in t_all and cp not in target_render]
    to_fill = sorted(set(absent) | set(blank))

    scale = target["head"].unitsPerEm / simsun["head"].unitsPerEm
    tglyf = target["glyf"]
    sglyf = simsun["glyf"]
    t_hmtx = target["hmtx"]
    s_hmtx = simsun["hmtx"]

    order = list(target.getGlyphOrder())
    used = set(order)
    combined_cmap = dict(t_all)

    added = 0
    total = max(1, len(to_fill))
    tick(0.15, f"准备补全 {len(to_fill)} 个字符…")

    for idx, cp in enumerate(to_fill):
        sname = simsun_render[cp]
        sg = sglyf[sname]
        if getattr(sg, "numberOfContours", 0) == 0:
            continue  # nothing to copy

        # work on a copy of coordinates only; reuse the source glyph object
        ng = copy.copy(sg)
        ng.coordinates = GlyphCoordinates(
            [(round(x * scale), round(y * scale)) for (x, y) in sg.coordinates]
        )
        # drop source hinting (cvt/fpgm indices don't transfer across fonts)
        ng.program = ttProgram.Program()
        ng.program.fromBytecode(b"")
        try:
            ng.recalcBounds(tglyf)
        except Exception:
            pass

        newname = sname
        if newname in used:
            newname = "src_" + sname
            i = 1
            while newname in used:
                newname = f"src_{sname}_{i}"
                i += 1
        used.add(newname)
        tglyf.glyphs[newname] = ng
        order.append(newname)

        adv, lsb = s_hmtx[sname]
        adv = round(adv * scale)
        lsb = getattr(ng, "xMin", 0) if getattr(ng, "numberOfContours", 0) > 0 else round(lsb * scale)
        t_hmtx.metrics[newname] = (adv, lsb)

        combined_cmap[cp] = newname
        added += 1

        if idx % 1500 == 0:
            tick(0.15 + 0.6 * (idx / total),
                 f"正在写入字符… {idx}/{len(to_fill)}")

    tick(0.78, "正在重建字符映射表…")
    target.setGlyphOrder(order)
    target["maxp"].numGlyphs = len(order)
    target["hhea"].numberOfHMetrics = len(order)
    _rebuild_cmap(target, combined_cmap)
    if "post" in target:
        target["post"].formatType = 3.0

    tick(0.86, "正在生成字体文件…")
    target.save(output_path)

    tick(0.97, "正在校验结果…")
    check = TTFont(output_path)
    final_cmap = check.getBestCmap() or {}
    # how many of SimSun's renderable chars are now present & non-empty
    still_missing = sum(1 for cp in simsun_render
                        if cp not in final_cmap or glyph_is_empty(check, final_cmap[cp]))
    final_glyphs = check["maxp"].numGlyphs
    final_cmap_count = len(final_cmap)
    check.close()

    target.close()
    simsun.close()

    tick(1.0, "补全完成")
    return {
        "added": added,
        "absent_count": len(absent),
        "blank_count": len(blank),
        "missing_count": len(to_fill),
        "still_missing": still_missing,
        "final_glyph_count": final_glyphs,
        "final_cmap_count": final_cmap_count,
    }


def _rebuild_cmap(font: TTFont, combined: dict) -> None:
    """Rebuild the cmap with a BMP (format 4) and full (format 12) subtable."""
    new_cmap = type(font["cmap"])()
    new_cmap.tableVersion = 0
    new_cmap.tables = []

    bmp = {cp: n for cp, n in combined.items() if cp <= 0xFFFF}

    t4 = cmap_format_4(4)
    t4.platformID, t4.platEncID, t4.language = 3, 1, 0
    t4.cmap = bmp
    new_cmap.tables.append(t4)

    t4b = cmap_format_4(4)
    t4b.platformID, t4b.platEncID, t4b.language = 0, 3, 0
    t4b.cmap = bmp
    new_cmap.tables.append(t4b)

    t12 = cmap_format_12(12)
    t12.format = 12
    t12.platformID, t12.platEncID, t12.language = 3, 10, 0
    t12.cmap = combined
    new_cmap.tables.append(t12)

    t12b = cmap_format_12(12)
    t12b.format = 12
    t12b.platformID, t12b.platEncID, t12b.language = 0, 4, 0
    t12b.cmap = combined
    new_cmap.tables.append(t12b)

    font["cmap"] = new_cmap


# ---------------------------------------------------------------------------
# Rendering previews
# ---------------------------------------------------------------------------

def render_text_png(font_path: str, text: str, size: int = 64,
                    font_index: int = 0) -> bytes:
    """Render *text* with the given font to a PNG (for the web preview)."""
    from PIL import Image, ImageDraw, ImageFont

    text = (text or "")[:200]
    if not text:
        text = " "
    try:
        font = ImageFont.truetype(font_path, size, index=font_index)
    except Exception as exc:
        raise FontError(f"无法加载字体用于预览: {exc}") from exc

    try:
        bbox = font.getbbox(text)
    except Exception:
        bbox = None

    pad = 12
    width = max(1, (bbox[2] - bbox[0]) if bbox else size * len(text)) + pad * 2
    height = max(1, (bbox[3] - bbox[1]) if bbox else size) + pad * 2
    width = min(width, 4000)
    height = min(height, 400)

    img = Image.new("L", (width, height), 255)
    draw = ImageDraw.Draw(img)
    draw.text((pad - (bbox[0] if bbox else 0), pad - (bbox[1] if bbox else 0)),
              text, font=font, fill=0)

    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()
