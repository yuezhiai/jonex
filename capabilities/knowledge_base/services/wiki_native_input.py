"""Read the original in a Wiki parse step when the remote renderer is unavailable."""

import json
import math
import os
import re
import subprocess
import tempfile
import zipfile
from pathlib import Path
from xml.etree import ElementTree

SHEETS = {".xlsx", ".xlsm"}
VISUAL = {".png", ".jpg", ".jpeg", ".mp4"}
FORMATS = SHEETS | VISUAL | {".pdf", ".docx"}


def _parallel_prose(page):
    # A number in a neighbouring table cell is not a second prose column.
    lines = 0
    for line in page.splitlines():
        chunks = re.split(r"[ \t]{4,}", line.strip())
        if len(chunks) > 1 and sum(len(re.findall(r"[A-Za-z]{2,}", part)) >= 4 for part in chunks) >= 2:
            lines += 1
            if lines >= 6:
                return True
    return False


def _pdf_pages(path, out, mode):
    subprocess.run(["pdftotext", mode, "-enc", "UTF-8", str(path), str(out)],
                   check=True, timeout=90, capture_output=True)
    if out.stat().st_size > 64 * 1024 * 1024:
        raise ValueError("WIKI_PDF_TEXT_LIMIT")
    return out.read_text("utf-8").replace("\x00", "").rstrip("\f").split("\f")


def _pdf(path):
    # Keep physical rows for tables. For multi-column publications, read
    # prose in PDF content order so lines from adjacent columns don't mix.
    with tempfile.TemporaryDirectory() as folder:
        out = Path(folder) / "pages.txt"
        pages = _pdf_pages(path, out, "-layout")
        columns = [i for i, text in enumerate(pages) if _parallel_prose(text)]
        if len(columns) * 2 > len(pages):
            flow = _pdf_pages(path, out, "-raw")
            if len(flow) == len(pages):
                for i in columns:
                    if flow[i].strip():
                        pages[i] = flow[i]
    items = [{"type": "text", "text": part.strip(), "page_idx": number}
             for number, text in enumerate(pages) for part in re.split(r"\n[ \t]*\n", text) if part.strip()]
    if not items:
        raise ValueError("WIKI_PDF_NO_TEXT_LAYER")
    return items, {}, ["pdf_text_layer_only", *[f"no_text_page:{n+1}" for n, p in enumerate(pages) if not p.strip()]]


def _video_speech(path, duration):
    """Use the platform's configured ASR for the original audio track only."""
    import httpx
    with tempfile.TemporaryDirectory() as folder:
        audio = Path(folder) / "audio.wav"
        subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-protocol_whitelist", "file",
                        "-f", "mov", "-i", str(path), "-vn", "-map", "0:a:0", "-ac", "1", "-ar", "16000",
                        "-fs", str(64 * 1024 * 1024), str(audio)], timeout=90, check=True, capture_output=True)
        if audio.stat().st_size >= 64 * 1024 * 1024:
            raise ValueError("WIKI_VIDEO_AUDIO_LIMIT")
        base = os.environ["ASR_BASE_URL"].rstrip("/").removesuffix("/v1")
        key = os.environ.get("ASR_API_KEY")
        with audio.open("rb") as stream:
            response = httpx.post(base + "/v1/audio/transcriptions",
                                  headers={"Authorization": f"Bearer {key}"} if key else {},
                                  data={"model": os.environ["ASR_MODEL"], "response_format": "verbose_json"},
                                  files={"file": ("audio.wav", stream, "audio/wav")}, timeout=90, trust_env=False)
        response.raise_for_status()
        body = response.json()
    parts = body.get("segments") or [{"start": 0, "end": duration, "text": body.get("text")}]
    return [{"type": "video", "text": p["text"].strip(), "evidence_kind": "transcript",
             "time_start": float(p["start"]), "time_end": float(p["end"])}
            for p in parts if (p.get("text") or "").strip() and 0 <= float(p["start"]) < float(p["end"]) <= duration + 1]


def _visual(path, suffix):
    # Bind the actual pixels to the article. The original remains the query source.
    video = suffix == ".mp4"
    fmt = "mov" if video else "png_pipe" if suffix == ".png" else "jpeg_pipe"
    source = ["-v", "error", "-protocol_whitelist", "file,pipe", "-f", fmt, "-i", str(path)]
    image = subprocess.run(["ffmpeg", "-nostdin", *source, "-frames:v", "1", "-an",
                            "-vf", "scale='min(1600,iw)':-2", "-f", "image2pipe", "-vcodec", "png", "pipe:1"],
                           check=True, timeout=30, capture_output=True).stdout
    if not image.startswith(b"\x89PNG\r\n\x1a\n"):
        raise ValueError("WIKI_NO_VISUAL_FRAME")
    items = [{"type": "image", "img_path": "images/visual.png"}]
    gaps = ["no_upstream_ocr"]
    if video:
        probe = subprocess.run(["ffprobe", *source, "-show_entries", "format=duration:stream=codec_type",
                                "-of", "json"], check=True, timeout=20, capture_output=True)
        info = json.loads(probe.stdout)
        duration = float(info["format"]["duration"])
        if not math.isfinite(duration) or duration <= 0:
            raise ValueError("WIKI_INVALID_VIDEO")
        if any(s.get("codec_type") == "audio" for s in info["streams"]):
            items.extend(_video_speech(path, duration))
        gaps.append("sampled_video_frames")
    return items, {"images/visual.png": image}, gaps


def read_original(path: Path, suffix: str):
    if suffix == ".pdf":
        return _pdf(path)
    if suffix == ".docx":
        # The engine reads paragraphs, tables and images directly from this same OOXML package.
        with zipfile.ZipFile(path) as doc:
            if sum(p.file_size for p in doc.infolist()) > 256 * 1024 * 1024:
                raise ValueError("DOCX_UNCOMPRESSED_SIZE_LIMIT")
            body = ElementTree.fromstring(doc.read("word/document.xml"))
            if not any((node.text or "").strip() for node in body.findall(".//{*}t")):
                raise ValueError("WIKI_NO_DOCX_TEXT")
        return [], {}, ["native_docx_without_page_layout"]
    if suffix in VISUAL:
        return _visual(path, suffix)
    raise ValueError("WIKI_UNSUPPORTED_NATIVE_INPUT")
