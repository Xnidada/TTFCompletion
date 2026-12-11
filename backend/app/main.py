"""TTFCompletion – FastAPI backend.

Provides upload / analysis / completion / download / preview endpoints for a
web tool that fills characters missing from an imported TrueType font using
SIMSUN.TTC.
"""

from __future__ import annotations

import json
import os
import re
import threading
import time
import uuid
from pathlib import Path
from typing import Optional
from urllib.parse import quote

from fastapi import FastAPI, File, HTTPException, Query, UploadFile
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles

from . import fontcore

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

BASE_DIR = Path(__file__).resolve().parent
STATIC_DIR = BASE_DIR / "static"
DATA_DIR = Path(os.environ.get("DATA_DIR", str(BASE_DIR.parent / "data")))
UPLOAD_DIR = DATA_DIR / "uploads"
OUTPUT_DIR = DATA_DIR / "outputs"
SIMSUN_PATH = Path(os.environ.get("SIMSUN_PATH", str(DATA_DIR / "SIMSUN.TTC")))

MAX_UPLOAD_BYTES = int(os.environ.get("MAX_UPLOAD_MB", "100")) * 1024 * 1024
ALLOWED_EXT = {".ttf", ".otf", ".ttc", ".otc"}

for d in (UPLOAD_DIR, OUTPUT_DIR):
    d.mkdir(parents=True, exist_ok=True)

app = FastAPI(title="TTFCompletion", version="1.0.0")

# ---------------------------------------------------------------------------
# In-memory state
# ---------------------------------------------------------------------------

_LOCK = threading.Lock()
_FONTS: dict[str, dict] = {}      # font_id -> record
_JOBS: dict[str, dict] = {}       # job_id -> job state
_WORKER_GATE = threading.Semaphore(1)  # serialise heavy font processing


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _now() -> float:
    return time.time()


def _meta_path(font_id: str) -> Path:
    return UPLOAD_DIR / f"{font_id}.json"


def _save_meta(rec: dict) -> None:
    data = {k: v for k, v in rec.items() if k != "analysis_cps"}
    tmp = _meta_path(rec["id"]).with_suffix(".json.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    tmp.replace(_meta_path(rec["id"]))


def _load_existing() -> None:
    for meta_file in UPLOAD_DIR.glob("*.json"):
        try:
            rec = json.loads(meta_file.read_text(encoding="utf-8"))
            if rec.get("id") and Path(rec.get("path", "")).exists():
                _FONTS[rec["id"]] = rec
        except Exception:
            continue


_load_existing()


def _get_font(font_id: str) -> dict:
    rec = _FONTS.get(font_id)
    if not rec:
        raise HTTPException(status_code=404, detail="字体不存在或已过期，请重新上传。")
    return rec


def _sniff_ok(path: Path) -> bool:
    try:
        with open(path, "rb") as fh:
            head = fh.read(4)
    except Exception:
        return False
    return head in (b"\x00\x01\x00\x00", b"true", b"ttcf", b"OTTO", b"typ1")


def _safe_name(name: str) -> str:
    name = os.path.basename(name or "font")
    name = re.sub(r"[^\w.\-一-鿿（）()]+", "_", name)
    return name or "font"


def _new_job(font_id: str, job_type: str) -> dict:
    job_id = uuid.uuid4().hex
    job = {
        "id": job_id,
        "type": job_type,
        "font_id": font_id,
        "status": "queued",
        "progress": 0.0,
        "message": "排队中…",
        "result": None,
        "error": None,
        "created": _now(),
    }
    with _LOCK:
        _JOBS[job_id] = job
    return job


def _update_job(job: dict, **kw) -> None:
    with _LOCK:
        job.update(kw)


def _run_analyze(job: dict, rec: dict) -> None:
    acquired = _WORKER_GATE.acquire(timeout=600)
    try:
        _update_job(job, status="running", progress=0.05, message="正在分析字体…")
        result = fontcore.analyze(rec["path"], str(SIMSUN_PATH))
        heavy_keys = ("missing_cps", "absent_cps", "blank_cps")
        summary = {k: v for k, v in result.items() if k not in heavy_keys}
        summary["filename"] = rec["original_name"]
        rec["analysis"] = summary
        rec["analysis_cps"] = result["missing_cps"]
        rec["analyzed_at"] = _now()
        _save_meta(rec)
        _update_job(job, status="done", progress=1.0, message="分析完成",
                    result=summary)
    except Exception as exc:
        _update_job(job, status="error", error=str(exc), message=f"分析失败: {exc}")
    finally:
        if acquired:
            _WORKER_GATE.release()


def _run_complete(job: dict, rec: dict) -> None:
    acquired = _WORKER_GATE.acquire(timeout=1200)
    try:
        _update_job(job, status="running", progress=0.01, message="正在补全字体…")

        def progress(frac: float, msg: str):
            _update_job(job, progress=round(frac, 4), message=msg)

        out_path = OUTPUT_DIR / f"{rec['id']}.ttf"
        stats = fontcore.complete(rec["path"], str(SIMSUN_PATH), str(out_path),
                                  progress=progress)
        rec["output_path"] = str(out_path)
        rec["output_name"] = _completed_name(rec["original_name"])
        rec["completed_at"] = _now()
        _save_meta(rec)
        _update_job(job, status="done", progress=1.0, message="补全完成",
                    result=stats)
    except Exception as exc:
        _update_job(job, status="error", error=str(exc), message=f"补全失败: {exc}")
    finally:
        if acquired:
            _WORKER_GATE.release()


def _completed_name(original: str) -> str:
    base, ext = os.path.splitext(_safe_name(original))
    return f"{base}_补全{ext or '.ttf'}"


def _spawn(job: dict, rec: dict) -> None:
    target = _run_analyze if job["type"] == "analyze" else _run_complete
    threading.Thread(target=target, args=(job, rec), daemon=True).start()


# ---------------------------------------------------------------------------
# API
# ---------------------------------------------------------------------------

@app.get("/api/info")
def api_info():
    simsun_ok = SIMSUN_PATH.exists()
    total = None
    if simsun_ok:
        try:
            f = fontcore.open_ttfont(str(SIMSUN_PATH), 0)
            total = len({cp for cp, n in (f.getBestCmap() or {}).items()
                         if not fontcore.glyph_is_empty(f, n)})
            f.close()
        except Exception:
            total = None
    return {
        "service": "TTFCompletion",
        "version": app.version,
        "simsun_available": simsun_ok,
        "simsun_total": total,
        "max_upload_mb": MAX_UPLOAD_BYTES // (1024 * 1024),
    }


@app.post("/api/upload")
async def api_upload(file: UploadFile = File(...)):
    original = _safe_name(file.filename or "font.ttf")
    ext = os.path.splitext(original)[1].lower()
    if ext not in ALLOWED_EXT:
        raise HTTPException(status_code=400,
                            detail=f"不支持的文件类型 {ext}，请上传 .ttf/.otf/.ttc 字体。")

    font_id = uuid.uuid4().hex
    dest = UPLOAD_DIR / f"{font_id}{ext}"

    size = 0
    try:
        with open(dest, "wb") as out:
            while True:
                chunk = await file.read(1024 * 1024)
                if not chunk:
                    break
                size += len(chunk)
                if size > MAX_UPLOAD_BYTES:
                    raise HTTPException(status_code=413,
                                        detail=f"文件超过 {MAX_UPLOAD_BYTES // 1024 // 1024}MB 限制。")
                out.write(chunk)
    except HTTPException:
        dest.unlink(missing_ok=True)
        raise
    except Exception as exc:
        dest.unlink(missing_ok=True)
        raise HTTPException(status_code=500, detail=f"保存文件失败: {exc}")

    if not _sniff_ok(dest):
        dest.unlink(missing_ok=True)
        raise HTTPException(status_code=400, detail="文件不是有效的字体文件。")

    # quick validation + summary (forces glyf decompile so bad fonts fail early)
    try:
        font_number = 0 if ext in (".ttc", ".otc") else None
        f = fontcore.open_ttfont(str(dest), font_number)
        summary = {
            "units_per_em": f["head"].unitsPerEm,
            "glyph_count": f["maxp"].numGlyphs,
            "cmap_count": len(f.getBestCmap() or {}),
        }
        f.close()
    except fontcore.FontError as exc:
        dest.unlink(missing_ok=True)
        raise HTTPException(status_code=400, detail=str(exc))
    except Exception as exc:
        dest.unlink(missing_ok=True)
        raise HTTPException(status_code=400, detail=f"无法解析字体: {exc}")

    rec = {
        "id": font_id,
        "original_name": original,
        "ext": ext,
        "path": str(dest),
        "size": size,
        "uploaded_at": _now(),
        "font_number": 0 if ext in (".ttc", ".otc") else None,
        "summary": summary,
        "analysis": None,
        "output_path": None,
        "output_name": None,
    }
    with _LOCK:
        _FONTS[font_id] = rec
    _save_meta(rec)

    return {"font_id": font_id, "filename": original, "size": size, "summary": summary}


@app.post("/api/analyze/{font_id}")
def api_analyze(font_id: str):
    rec = _get_font(font_id)
    if not SIMSUN_PATH.exists():
        raise HTTPException(status_code=500, detail="服务器缺少 SIMSUN.TTC 参考字体。")
    job = _new_job(font_id, "analyze")
    _spawn(job, rec)
    return {"job_id": job["id"]}


@app.post("/api/complete/{font_id}")
def api_complete(font_id: str):
    rec = _get_font(font_id)
    if not SIMSUN_PATH.exists():
        raise HTTPException(status_code=500, detail="服务器缺少 SIMSUN.TTC 参考字体。")
    job = _new_job(font_id, "complete")
    _spawn(job, rec)
    return {"job_id": job["id"]}


@app.get("/api/jobs/{job_id}")
def api_job(job_id: str):
    job = _JOBS.get(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="任务不存在")
    return {
        "id": job["id"],
        "type": job["type"],
        "status": job["status"],
        "progress": job["progress"],
        "message": job["message"],
        "result": job["result"],
        "error": job["error"],
        "font_id": job["font_id"],
    }


@app.get("/api/missing/{font_id}")
def api_missing(font_id: str, offset: int = 0, limit: int = 500):
    rec = _get_font(font_id)
    cps = rec.get("analysis_cps")
    if cps is None:
        raise HTTPException(status_code=409, detail="请先进行字体分析。")
    total = len(cps)
    offset = max(0, offset)
    limit = max(1, min(limit, 2000))
    page = cps[offset:offset + limit]
    chars = []
    for cp in page:
        try:
            ch = chr(cp)
        except Exception:
            ch = ""
        chars.append({"cp": cp, "hex": f"U+{cp:04X}", "ch": ch})
    return {"total": total, "offset": offset, "limit": limit, "chars": chars}


@app.get("/api/missing/{font_id}/download")
def api_missing_download(font_id: str):
    rec = _get_font(font_id)
    cps = rec.get("analysis_cps")
    if cps is None:
        raise HTTPException(status_code=409, detail="请先进行字体分析。")
    lines = [f"# {rec['original_name']} 相对 SIMSUN.TTC 缺失字符列表",
             f"# 共 {len(cps)} 个字符", ""]
    # group characters in lines of 100 with codepoint annotations
    line = []
    for cp in cps:
        try:
            line.append(chr(cp))
        except Exception:
            continue
        if len(line) >= 100:
            lines.append("".join(line))
            line = []
    if line:
        lines.append("".join(line))
    lines.append("")
    lines.append("# 码位:")
    lines.append(" ".join(f"U+{cp:04X}" for cp in cps))
    body = "\n".join(lines).encode("utf-8")
    fname = f"{os.path.splitext(_safe_name(rec['original_name']))[0]}_缺失字符.txt"
    return _download_response(body, fname, "text/plain; charset=utf-8")


@app.get("/api/download/{font_id}")
def api_download(font_id: str):
    rec = _get_font(font_id)
    out = rec.get("output_path")
    if not out or not Path(out).exists():
        raise HTTPException(status_code=404, detail="补全字体尚未生成，请先执行补全。")
    return FileResponse(out, media_type="font/ttf",
                        filename=rec.get("output_name") or "completed.ttf")


@app.get("/api/preview/{font_id}")
def api_preview(font_id: str, kind: str = "orig", text: str = "汉字ABCabc123",
                size: int = 56):
    rec = _get_font(font_id)
    if kind == "done":
        path = rec.get("output_path")
        if not path or not Path(path).exists():
            raise HTTPException(status_code=404, detail="补全字体尚未生成。")
    else:
        path = rec["path"]
    size = max(12, min(size, 160))
    idx = rec.get("font_number") or 0
    try:
        png = fontcore.render_text_png(path, text, size=size, font_index=idx)
    except fontcore.FontError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return Response(content=png, media_type="image/png",
                    headers={"Cache-Control": "no-store"})


@app.get("/api/status/{font_id}")
def api_status(font_id: str):
    rec = _get_font(font_id)
    return {
        "font_id": font_id,
        "filename": rec["original_name"],
        "summary": rec.get("summary"),
        "analysis": rec.get("analysis"),
        "has_output": bool(rec.get("output_path") and Path(rec["output_path"]).exists()),
        "output_name": rec.get("output_name"),
    }


def _download_response(body: bytes, filename: str, media_type: str) -> Response:
    quoted = quote(filename)
    headers = {
        "Content-Disposition": f"attachment; filename*=UTF-8''{quoted}",
        "Content-Length": str(len(body)),
    }
    return Response(content=body, media_type=media_type, headers=headers)


# ---------------------------------------------------------------------------
# Static frontend (mounted last so /api/* wins)
# ---------------------------------------------------------------------------

if STATIC_DIR.exists():
    app.mount("/", StaticFiles(directory=str(STATIC_DIR), html=True), name="static")
