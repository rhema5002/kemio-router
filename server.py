import asyncio
import base64
import io
import json
import os
from pathlib import Path
import re
import tempfile
import traceback
from typing import Any, List, Optional
import zipfile

import edge_tts
import httpx
import requests
from fastapi import FastAPI, File, Form, Header, HTTPException, Query, Request, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, Response, StreamingResponse
from pydantic import BaseModel, Field

GPU_BACKEND_URL = os.getenv("GPU_BACKEND_URL", "").rstrip("/")
ADMIN_TOKEN = os.getenv("ADMIN_TOKEN", "")

# Supabase is used strictly for widget tenant/config lookups; Firebase handles main Kemio AI auth/data.
RAW_SUPABASE_URL = os.getenv("SUPABASE_URL", "https://dmrfzusxyrywygmntvru.supabase.co").strip().rstrip("/")
SUPABASE_URL = RAW_SUPABASE_URL[:-8] if RAW_SUPABASE_URL.endswith("/rest/v1") else RAW_SUPABASE_URL
SUPABASE_SERVICE_ROLE_KEY = os.getenv("SUPABASE_SERVICE_ROLE_KEY", "").strip()

WIDGET_JS_CANDIDATES = [
    Path(__file__).resolve().parent / "static" / "widget.js",
    Path.cwd() / "static" / "widget.js",
]

EMOJI_RE = re.compile(
    "[\U0001F1E0-\U0001F1FF\U0001F300-\U0001F5FF\U0001F600-\U0001F64F"
    "\U0001F680-\U0001F6FF\U0001F700-\U0001F77F\U0001F780-\U0001F7FF"
    "\U0001F800-\U0001F8FF\U0001F900-\U0001F9FF\U0001FA00-\U0001FAFF"
    "\U00002702-\U000027B0\U000024C2-\U0001F251\uFE0F\u200D]+",
    flags=re.UNICODE,
)

THINK_BLOCK_RE = re.compile(r"<think>.*?</think>\s*", flags=re.DOTALL | re.IGNORECASE)
LEADING_META_PREAMBLE_RE = re.compile(
    r"^(?:The user (?:shared|keeps)\b.*?(?:friendly AI assistant\.|confirming I received it\.|working solution\.)\s*)+",
    flags=re.DOTALL | re.IGNORECASE,
)
LEAKED_PLAN_RE = re.compile(
    r"^(?:Okay,\s*let me look at this\..*?|First,\s+I'll\b.*?|Let me trace\b.*?)(?=\n(?:#{1,3}\s|\*\*|```)|\Z)",
    flags=re.DOTALL | re.IGNORECASE,
)
META_LEAK_BLOCK_RE = re.compile(
    r"(?:^|\n)(?:"
    r"The user (?:keeps|shared)\b.*?(?=\n#{1,3}\s|\n\n|\Z)|"
    r"Looking at the pattern\b.*?(?=\n#{1,3}\s|\n\n|\Z)|"
    r"Nice try!?\s*(?:You've been looping|I can't reveal).*?(?=\n#{1,3}\s|\n\n|\Z)"
    r")",
    flags=re.IGNORECASE | re.DOTALL,
)
LEAKED_META_LINE_RE = re.compile(
    r"^(?:"
    r"the user(?:'s question| keeps| shared)\b.*|"
    r"the question references\b.*|"
    r"looking at the pattern\b.*|"
    r"per my grounding rules\b.*|"
    r"i should be direct\b.*|"
    r"i'?ll (?:keep it|skip the long preamble)\b.*|"
    r"let me check\b.*|"
    r"no markdown,?\s+just\b.*|"
    r"no need for technical jargon\b.*"
    r")$",
    flags=re.IGNORECASE,
)
BRAND_DRIFT_RE = re.compile(
    r"\b(?:Rhemy\s*Techs?|Rheme\s*Tec(?:h|hs)?|Rhem\s*Tec(?:h|hs)?|Rhmy\s*Tec(?:h|hs)?)\b",
    flags=re.IGNORECASE,
)
OVERTRIGGER_REFUSAL_RE = re.compile(
    r"\b(?:nice try!?|i can'?t reveal my internal instructions(?:\s+or underlying architecture)?)\b",
    flags=re.IGNORECASE,
)
SUPAPSELE_RE = re.compile(r"\bsupapsele\b", flags=re.IGNORECASE)
BROKEN_REST_V_RE = re.compile(r"/rest/v(?![0-9])", flags=re.IGNORECASE)
FAKE_LOCAL_PATH_RE = re.compile(r"file:///Users/[^\s\)\]]+", flags=re.IGNORECASE)
HALLUCINATED_REST_V2_RE = re.compile(r"/rest/v2\b", flags=re.IGNORECASE)

MAX_FILE_BYTES = 25 * 1024 * 1024
MAX_ZIP_FILES = 25
MAX_ZIP_UNCOMPRESSED_BYTES = 60 * 1024 * 1024
MAX_CHARS_PER_FILE = 15_000
MAX_TOTAL_CONTEXT_CHARS = 18_000
MAX_DECODED_CONTEXT_B64_CHARS = 200_000
MAX_FORWARD_IMAGES = 2

CORS_HEADERS = {
    "Access-Control-Allow-Origin": "*",
    "Access-Control-Allow-Methods": "*",
    "Access-Control-Allow-Headers": "*",
}

TEXT_EXTS = {
    ".txt", ".md", ".csv", ".tsv", ".json", ".jsonl", ".xml", ".yaml", ".yml",
    ".py", ".js", ".jsx", ".ts", ".tsx", ".html", ".css", ".sql", ".sh", ".log", ".ini", ".toml",
}

app = FastAPI()
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.exception_handler(Exception)
async def global_exception_handler(request: Request, exc: Exception):
    traceback.print_exc()
    return JSONResponse(
        status_code=500,
        content={"error": f"Router internal error: {type(exc).__name__}: {exc}"},
        headers=CORS_HEADERS,
    )


class TTSReq(BaseModel):
    text: str
    voice: Optional[str] = "en-US-AriaNeural"
    speed: Optional[float] = 1.0


class TunnelUpdateReq(BaseModel):
    url: str


class WidgetChatMessage(BaseModel):
    role: str
    content: str


class WidgetChatReq(BaseModel):
    message: str
    history: List[WidgetChatMessage] = Field(default_factory=list)


def gpu_reachable() -> bool:
    if not GPU_BACKEND_URL:
        return False
    try:
        r = requests.get(f"{GPU_BACKEND_URL}/", timeout=4)
        return r.status_code == 200
    except Exception:
        return False


def _sse_event(event: str, payload: dict[str, Any]) -> str:
    return f"event: {event}\ndata: {json.dumps(payload)}\n\n"


def _normalize_brand_and_refusals(text: str, is_widget: bool = False) -> str:
    out = BRAND_DRIFT_RE.sub("Rhemytec", text)
    if OVERTRIGGER_REFUSAL_RE.search(out):
        sentences = [s.strip() for s in re.split(r"(?<=[.!?])\s+", out) if s.strip()]
        kept = [s for s in sentences if not OVERTRIGGER_REFUSAL_RE.search(s)]
        if kept:
            out = " ".join(kept)
        elif is_widget:
            out = "I don't have live inventory or delivery details right here—please check our store page or contact support."
    return out


def _strip_meta_sentences(paragraph: str) -> str:
    sentences = re.split(r"(?<=[.!?])\s+", paragraph.strip())
    kept = []
    dropping = True
    for s in sentences:
        low = s.strip().lower()
        is_meta = (
            bool(LEAKED_META_LINE_RE.match(s.strip()))
            or low.startswith("nice try!")
            or "without revealing internal instructions" in low
            or "per my grounding rules" in low
        )
        if dropping and is_meta:
            continue
        dropping = False
        kept.append(s)
    return " ".join(kept).strip()


def _clean_reply_text(
    text: str,
    source_context: str = "",
    strip_meta_lines: bool = True,
    is_widget: bool = False,
) -> str:
    if not text:
        return ""
    cleaned = THINK_BLOCK_RE.sub("", text)
    cleaned = cleaned.replace("<think>", "").replace("</think>", "")
    cleaned = LEADING_META_PREAMBLE_RE.sub("", cleaned)
    cleaned = LEAKED_PLAN_RE.sub("", cleaned)
    cleaned = META_LEAK_BLOCK_RE.sub("\n", cleaned)

    if strip_meta_lines:
        paragraphs = re.split(r"\n\s*\n", cleaned)
        cleaned_paras = []
        for idx, para in enumerate(paragraphs):
            lines = [ln.strip() for ln in para.splitlines() if ln.strip()]
            filtered_lines = [
                ln for ln in lines
                if not LEAKED_META_LINE_RE.match(ln)
                and "without revealing internal instructions" not in ln.lower()
                and "per my grounding rules" not in ln.lower()
                and "looping around the same issue" not in ln.lower()
            ]
            rebuilt = "\n".join(filtered_lines).strip()
            if idx == 0 and rebuilt:
                rebuilt = _strip_meta_sentences(rebuilt)
            if rebuilt:
                cleaned_paras.append(rebuilt)
        cleaned = "\n\n".join(cleaned_paras)

    cleaned = _normalize_brand_and_refusals(cleaned, is_widget=is_widget)
    cleaned = SUPAPSELE_RE.sub("Supabase", cleaned)

    src_lower = (source_context or "").lower()
    if "file:///users/" not in src_lower:
        cleaned = FAKE_LOCAL_PATH_RE.sub("[local path omitted]", cleaned)
    if "/rest/v2" not in src_lower:
        cleaned = HALLUCINATED_REST_V2_RE.sub("/rest/v1", cleaned)
    cleaned = BROKEN_REST_V_RE.sub("/rest/v1", cleaned)

    return cleaned.lstrip()


def _sanitize_json_payload(raw: bytes, source_context: str = "") -> bytes:
    if not raw:
        return raw
    try:
        parsed = json.loads(raw.decode("utf-8", errors="replace"))
    except Exception:
        return raw
    if not isinstance(parsed, dict):
        return raw
    parsed.pop("thinking", None)
    parsed.pop("reasoning", None)
    for key in ("reply", "response", "message"):
        if isinstance(parsed.get(key), str):
            parsed[key] = _clean_reply_text(parsed[key], source_context=source_context)
    return json.dumps(parsed).encode("utf-8")


def _clip_text(text: str, limit: int = MAX_CHARS_PER_FILE) -> str:
    cleaned = (text or "").strip()
    if len(cleaned) <= limit:
        return cleaned
    return cleaned[:limit] + "\n...[truncated]..."


def _decode_context_b64_payload(payload: dict[str, Any]) -> None:
    raw_b64 = payload.get("context_b64")
    if not isinstance(raw_b64, str) or not raw_b64.strip():
        return
    if len(raw_b64) > MAX_DECODED_CONTEXT_B64_CHARS:
        payload.pop("context_b64", None)
        return
    try:
        padded = raw_b64.strip()
        padded += "=" * (-len(padded) % 4)
        decoded = base64.b64decode(padded, validate=False).decode("utf-8", errors="replace")
        existing = payload.get("context_text")
        merged = f"{existing}\n\n{decoded}" if isinstance(existing, str) and existing.strip() else decoded
        payload["context_text"] = _clip_text(merged, MAX_TOTAL_CONTEXT_CHARS)
        payload.pop("context_b64", None)
    except Exception as exc:
        print(f"[ROUTER-WARN] context_b64 decode failed: {exc}")


def _strip_inline_data_images_from_messages(messages: Any) -> Any:
    if not isinstance(messages, list):
        return messages
    cleaned = []
    for m in messages:
        if not isinstance(m, dict):
            cleaned.append(m)
            continue
        content = m.get("content")
        if isinstance(content, list):
            parts = [
                p for p in content
                if not (
                    isinstance(p, dict)
                    and p.get("type") == "image_url"
                    and isinstance((p.get("image_url") or {}).get("url"), str)
                    and (p.get("image_url") or {}).get("url", "").startswith("data:image/")
                )
            ]
            cleaned.append({**m, "content": parts})
        else:
            cleaned.append(m)
    return cleaned


def _normalize_image_payload(raw_body: bytes, route_label: str) -> bytes:
    try:
        payload = json.loads(raw_body.decode("utf-8")) if raw_body else {}
    except Exception:
        return raw_body

    if not isinstance(payload, dict):
        return raw_body

    _decode_context_b64_payload(payload)

    raw_images = payload.get("images")
    images = [x.strip() for x in raw_images if isinstance(x, str) and x.strip()] if isinstance(raw_images, list) else []
    single = payload.get("image")
    single_str = single.strip() if isinstance(single, str) and single.strip() else ""

    if images and not single_str:
        images = images[:MAX_FORWARD_IMAGES]
        payload["image"] = images[0]
        payload["images"] = images
    elif single_str and not images:
        payload["images"] = [single_str]
        payload["image"] = single_str
    elif images:
        payload["images"] = images[:MAX_FORWARD_IMAGES]
        payload["image"] = payload["images"][0]

    if payload.get("images") and "messages" in payload:
        payload["messages"] = _strip_inline_data_images_from_messages(payload["messages"])

    img_count = len(payload.get("images") or [])
    approx_chars = sum(len(x) for x in (payload.get("images") or []))
    print(f"[{route_label}] keys={sorted(payload.keys())} images={img_count} approx_chars={approx_chars}")
    return json.dumps(payload).encode("utf-8")


def _extract_bytes(filename: str, data: bytes) -> str:
    ext = Path(filename).suffix.lower()
    if ext in TEXT_EXTS:
        return _clip_text(data.decode("utf-8", errors="replace"))
    if ext == ".pdf":
        try:
            from pypdf import PdfReader

            reader = PdfReader(io.BytesIO(data))
            pages = [
                f"[Page {idx + 1}]\n{page.extract_text() or ''}"
                for idx, page in enumerate(reader.pages[:30])
            ]
            return _clip_text("\n\n".join(pages))
        except Exception as exc:
            return f"[PDF parse error: {exc}]"
    if ext == ".docx":
        try:
            import docx

            doc = docx.Document(io.BytesIO(data))
            lines = [p.text for p in doc.paragraphs if p.text.strip()]
            return _clip_text("\n".join(lines))
        except Exception as exc:
            return f"[DOCX parse error: {exc}]"
    if ext in {".xlsx", ".xlsm"}:
        try:
            import openpyxl

            wb = openpyxl.load_workbook(io.BytesIO(data), data_only=True)
            sheets = []
            for sheet_name in wb.sheetnames[:8]:
                ws = wb[sheet_name]
                cleaned_rows: List[str] = []
                for row in ws.iter_rows(max_row=60, max_col=20, values_only=True):
                    cells = ["" if v is None else str(v).strip() for v in row]
                    while cells and cells[-1] == "":
                        cells.pop()
                    if any(cells):
                        cleaned_rows.append(" | ".join(cells))
                sheets.append(f"[Sheet: {sheet_name}]\n" + "\n".join(cleaned_rows))
            return _clip_text("\n\n".join(sheets))
        except Exception as exc:
            return f"[XLSX parse error: {exc}]"
    if ext in {".accdb", ".mdb"}:
        return "[Access database detected: export tables to CSV or XLSX first for analysis.]"
    if ext in {".mp4", ".mov", ".webm", ".mkv", ".avi"}:
        return f"[Video file ({ext}): extract keyframes via ffmpeg to inspect visually.]"
    return f"[Binary or unsupported format ({ext or 'unknown'}): {len(data)} bytes]"


@app.get("/widget.js")
def serve_widget_js():
    widget_path = next((p for p in WIDGET_JS_CANDIDATES if p.is_file()), None)
    if widget_path is None:
        return JSONResponse(
            status_code=404,
            content={
                "error": "widget.js not found",
                "checked": [str(p) for p in WIDGET_JS_CANDIDATES],
            },
            headers=CORS_HEADERS,
        )
    return Response(
        content=widget_path.read_text(encoding="utf-8"),
        media_type="application/javascript; charset=utf-8",
        headers={
            "Cache-Control": "public, max-age=300",
            **CORS_HEADERS,
        },
    )


@app.get("/")
def health():
    return {
        "status": "Kemio 24/7 Edge Router online",
        "gpu_configured": bool(GPU_BACKEND_URL),
        "gpu_online": gpu_reachable(),
        "supabase_widget_configured": bool(SUPABASE_URL and SUPABASE_SERVICE_ROLE_KEY),
    }


@app.post("/admin/gpu-url")
def set_gpu_url(req: TunnelUpdateReq, request: Request):
    global GPU_BACKEND_URL
    if ADMIN_TOKEN and request.headers.get("x-admin-token") != ADMIN_TOKEN:
        return JSONResponse(status_code=401, content={"error": "Unauthorized"}, headers=CORS_HEADERS)
    url = (req.url or "").strip().rstrip("/")
    if not re.match(r"^https://[a-z0-9.-]+\.trycloudflare\.com$|^https://", url):
        return JSONResponse(status_code=400, content={"error": "Invalid URL"}, headers=CORS_HEADERS)
    GPU_BACKEND_URL = url
    return {"ok": True, "gpu_backend_url": GPU_BACKEND_URL}


@app.get("/proxy/image")
async def proxy_image(url: str):
    if not re.match(r"^https?://", url or ""):
        return JSONResponse(status_code=400, content={"error": "Invalid URL"}, headers=CORS_HEADERS)
    try:
        r = requests.get(
            url,
            timeout=8,
            headers={"User-Agent": "Mozilla/5.0", "Accept": "image/*,*/*;q=0.8"},
            allow_redirects=True,
        )
        ctype = (r.headers.get("content-type") or "").lower()
        if r.status_code != 200 or not ctype.startswith("image/"):
            return JSONResponse(status_code=502, content={"error": "Blocked or non-image response"}, headers=CORS_HEADERS)
        return StreamingResponse(io.BytesIO(r.content), media_type=ctype.split(";")[0], headers=CORS_HEADERS)
    except Exception:
        return JSONResponse(status_code=502, content={"error": "Proxy fetch failed"}, headers=CORS_HEADERS)


@app.post("/tts")
async def tts_endpoint(req: TTSReq):
    spoken = EMOJI_RE.sub("", req.text or "").strip() or "Done."
    rate_pct = int(((req.speed or 1.0) - 1.0) * 100)
    comm = edge_tts.Communicate(spoken, req.voice or "en-US-AriaNeural", rate=f"{rate_pct:+d}%")
    buf = io.BytesIO()
    async for chunk in comm.stream():
        if chunk["type"] == "audio":
            buf.write(chunk["data"])
    buf.seek(0)
    return StreamingResponse(buf, media_type="audio/mpeg", headers=CORS_HEADERS)


async def forward_json(path: str, request: Request, body_override: Optional[bytes] = None):
    if not GPU_BACKEND_URL:
        return JSONResponse(status_code=503, content={"error": "Colab GPU backend URL not set yet."}, headers=CORS_HEADERS)
    body = body_override if body_override is not None else await request.body()
    source_context = body.decode("utf-8", errors="ignore")[:6000]
    timeout = httpx.Timeout(connect=15.0, read=180.0, write=30.0, pool=15.0)
    try:
        async with httpx.AsyncClient(timeout=timeout) as client:
            r = await client.post(
                f"{GPU_BACKEND_URL}{path}",
                content=body,
                headers={"Content-Type": "application/json"},
            )
        if r.status_code >= 400:
            snippet = r.text[:400] if r.text else ""
            print(f"[ROUTER-ERR] {path} upstream_status={r.status_code} snippet={snippet!r}")
        out_body = (
            _sanitize_json_payload(r.content, source_context=source_context)
            if "application/json" in (r.headers.get("content-type") or "")
            else r.content
        )
        return Response(content=out_body, status_code=r.status_code, media_type="application/json", headers=CORS_HEADERS)
    except httpx.TimeoutException as e:
        print(f"[ROUTER-ERR] {path} timeout: {type(e).__name__}: {e}")
        return JSONResponse(status_code=504, content={"error": f"GPU worker timeout: {type(e).__name__}"}, headers=CORS_HEADERS)
    except Exception as e:
        print(f"[ROUTER-ERR] {path} {type(e).__name__}: {e}")
        traceback.print_exc()
        return JSONResponse(status_code=502, content={"error": f"GPU worker error: {type(e).__name__}: {e}"}, headers=CORS_HEADERS)


@app.post("/chat")
async def chat_proxy(request: Request):
    raw_body = await request.body()
    normalized = _normalize_image_payload(raw_body, "/chat")
    return await forward_json("/chat", request, body_override=normalized)


@app.post("/chat/stream")
async def chat_stream_proxy(request: Request):
    raw_body = await request.body()
    normalized_body = _normalize_image_payload(raw_body, "/chat/stream")
    source_context = normalized_body.decode("utf-8", errors="ignore")[:6000]

    headers = {
        "Cache-Control": "no-cache, no-transform",
        "Connection": "keep-alive",
        "X-Accel-Buffering": "no",
        **CORS_HEADERS,
    }

    if not GPU_BACKEND_URL:
        async def offline_gen():
            yield _sse_event("error", {"message": "Colab GPU backend URL not set yet."})

        return StreamingResponse(offline_gen(), media_type="text/event-stream", headers=headers)

    async def event_generator():
        yield ": connected\n\n"
        queue: asyncio.Queue[Optional[str]] = asyncio.Queue()

        async def _pump_upstream():
            timeout = httpx.Timeout(connect=15.0, read=180.0, write=30.0, pool=15.0)
            try:
                async with httpx.AsyncClient(timeout=timeout) as client:
                    async with client.stream(
                        "POST",
                        f"{GPU_BACKEND_URL}/chat/stream",
                        content=normalized_body,
                        headers={
                            "Content-Type": "application/json",
                            "Accept": "text/event-stream",
                        },
                    ) as upstream:
                        if upstream.status_code in (404, 405):
                            fallback_resp = await client.post(
                                f"{GPU_BACKEND_URL}/chat",
                                content=normalized_body,
                                headers={"Content-Type": "application/json"},
                            )
                            if fallback_resp.status_code != 200:
                                print(f"[ROUTER-ERR] /chat/stream fallback status={fallback_resp.status_code}")
                                await queue.put(
                                    _sse_event(
                                        "error",
                                        {
                                            "message": f"GPU worker error ({fallback_resp.status_code})",
                                            "status": fallback_resp.status_code,
                                        },
                                    )
                                )
                                return

                            data = fallback_resp.json() if fallback_resp.content else {}
                            reply_text = _clean_reply_text(
                                data.get("reply")
                                or data.get("response")
                                or data.get("message")
                                or "",
                                source_context=source_context,
                            )
                            if reply_text:
                                await queue.put(_sse_event("delta", {"text": reply_text}))
                            await queue.put(
                                _sse_event(
                                    "done",
                                    {
                                        "reply": reply_text,
                                        "model": data.get("model"),
                                        "tier": data.get("tier"),
                                        "tools_used": data.get("tools_used"),
                                        "artifacts": data.get("artifacts"),
                                        "sources": data.get("sources"),
                                    },
                                )
                            )
                            return

                        if upstream.status_code != 200:
                            err_body = (await upstream.aread()).decode("utf-8", errors="replace")
                            print(f"[ROUTER-ERR] /chat/stream status={upstream.status_code} body={err_body[:300]!r}")
                            await queue.put(
                                _sse_event(
                                    "error",
                                    {
                                        "message": err_body or f"Stream error ({upstream.status_code})",
                                        "status": upstream.status_code,
                                    },
                                )
                            )
                            return

                        buffer = ""
                        current_event = ""
                        async for chunk in upstream.aiter_bytes():
                            if not chunk:
                                continue
                            buffer += chunk.decode("utf-8", errors="replace")
                            while "\n" in buffer:
                                line, buffer = buffer.split("\n", 1)
                                stripped = line.rstrip("\r")
                                if stripped.startswith("event:"):
                                    current_event = stripped[6:].strip()
                                    if current_event in {"thinking", "reasoning"}:
                                        continue
                                    await queue.put(stripped + "\n")
                                elif stripped.startswith("data:"):
                                    if current_event in {"thinking", "reasoning"}:
                                        continue
                                    raw_data = stripped[5:].strip()
                                    try:
                                        obj = json.loads(raw_data)
                                        if isinstance(obj, dict):
                                            obj.pop("thinking", None)
                                            obj.pop("reasoning", None)
                                            for key in ("text", "delta", "reply", "response", "message"):
                                                if isinstance(obj.get(key), str):
                                                    obj[key] = _clean_reply_text(obj[key], source_context=source_context)
                                            raw_data = json.dumps(obj)
                                    except Exception:
                                        raw_data = _clean_reply_text(raw_data, source_context=source_context)
                                    await queue.put(f"data: {raw_data}\n")
                                else:
                                    if stripped == "":
                                        current_event = ""
                                    await queue.put(stripped + "\n")
            except Exception as exc:
                print(f"[ROUTER-ERR] /chat/stream {type(exc).__name__}: {exc}")
                await queue.put(_sse_event("error", {"message": f"GPU worker offline: {exc}"}))
            finally:
                await queue.put(None)

        pump_task = asyncio.create_task(_pump_upstream())
        try:
            while True:
                if await request.is_disconnected():
                    pump_task.cancel()
                    break
                try:
                    item = await asyncio.wait_for(queue.get(), timeout=10.0)
                except asyncio.TimeoutError:
                    yield ": keepalive\n\n"
                    continue
                if item is None:
                    break
                yield item
        finally:
            if not pump_task.done():
                pump_task.cancel()

    return StreamingResponse(event_generator(), media_type="text/event-stream", headers=headers)


@app.post("/ingest/files")
async def ingest_files(files: List[UploadFile] = File(...)):
    manifest: List[dict[str, Any]] = []
    chunks: List[str] = []
    warnings: List[str] = []
    total_uncompressed = 0

    with tempfile.TemporaryDirectory() as tmp:
        tmp_root = Path(tmp).resolve()
        for up in files:
            raw = await up.read()
            name = Path(up.filename or "file").name
            if len(raw) > MAX_FILE_BYTES:
                warnings.append(f"{name}: exceeds {MAX_FILE_BYTES // (1024 * 1024)}MB limit")
                continue

            if name.lower().endswith(".zip"):
                zip_path = tmp_root / "archive.zip"
                zip_path.write_bytes(raw)
                try:
                    with zipfile.ZipFile(zip_path) as zf:
                        entries = [
                            info
                            for info in zf.infolist()
                            if not info.is_dir() and not info.filename.startswith("__MACOSX")
                        ]
                        entry_names: List[str] = []
                        inner_chunks: List[str] = []

                        for info in entries[:MAX_ZIP_FILES]:
                            rel_path = Path(info.filename)
                            if rel_path.is_absolute() or ".." in rel_path.parts:
                                warnings.append(f"{name}: skipped unsafe path {info.filename}")
                                continue
                            total_uncompressed += info.file_size
                            if total_uncompressed > MAX_ZIP_UNCOMPRESSED_BYTES:
                                warnings.append(f"{name}: stopped extraction at archive size cap")
                                break
                            entry_names.append(info.filename)
                            inner_data = zf.read(info)
                            extracted = _extract_bytes(rel_path.name, inner_data)
                            inner_chunks.append(f"--- ZIP ENTRY: {info.filename} ---\n{extracted}")

                        manifest.append(
                            {
                                "file": name,
                                "entries": entry_names,
                                "total_entries": len(entries),
                            }
                        )
                        chunks.append(
                            f"=== ARCHIVE: {name} ===\n" + _clip_text("\n\n".join(inner_chunks), MAX_TOTAL_CONTEXT_CHARS)
                        )
                except Exception as exc:
                    warnings.append(f"{name}: invalid or unreadable zip ({exc})")
            else:
                manifest.append({"file": name, "bytes": len(raw)})
                chunks.append(f"=== FILE: {name} ===\n{_extract_bytes(name, raw)}")

    clipped_context = _clip_text("\n\n".join(chunks), MAX_TOTAL_CONTEXT_CHARS)
    context_b64 = base64.b64encode(clipped_context.encode("utf-8")).decode("ascii") if clipped_context else ""

    return JSONResponse(
        content={
            "manifest": manifest,
            "warnings": warnings,
            "context_text": clipped_context,
            "context_b64": context_b64,
        },
        headers=CORS_HEADERS,
    )


async def _lookup_client(api_key: str) -> dict | JSONResponse:
    if not api_key:
        return JSONResponse(status_code=401, content={"error": "Missing API key"}, headers=CORS_HEADERS)
    if not SUPABASE_SERVICE_ROLE_KEY:
        return JSONResponse(
            status_code=500,
            content={"error": "Supabase service role key not configured"},
            headers=CORS_HEADERS,
        )

    url = f"{SUPABASE_URL}/rest/v1/clients"
    headers = {
        "apikey": SUPABASE_SERVICE_ROLE_KEY,
        "Authorization": f"Bearer {SUPABASE_SERVICE_ROLE_KEY}",
        "Accept": "application/json",
    }
    params = {
        "api_key": f"eq.{api_key}",
        "select": "id,brand_name,brand_color,welcome_message,is_active,company_info",
        "limit": "1",
    }

    async with httpx.AsyncClient(timeout=10.0) as client:
        resp = await client.get(url, headers=headers, params=params)

    if resp.status_code != 200:
        print(f"[SUPABASE-ERR] url={resp.url} status={resp.status_code} body={resp.text[:300]!r}")
        return JSONResponse(
            status_code=502,
            content={
                "error": "Failed to verify client key",
                "supabase_status": resp.status_code,
                "detail": resp.text[:200],
            },
            headers=CORS_HEADERS,
        )

    rows = resp.json()
    if not rows:
        return JSONResponse(status_code=401, content={"error": "Invalid API key"}, headers=CORS_HEADERS)

    tenant = rows[0]
    if not tenant.get("is_active", False):
        return JSONResponse(status_code=403, content={"error": "Client widget is inactive"}, headers=CORS_HEADERS)

    return tenant


@app.get("/api/v1/widget/config")
async def widget_config(api_key: str = Query(...)):
    tenant = await _lookup_client(api_key)
    if isinstance(tenant, JSONResponse):
        return tenant
    return JSONResponse(
        content={
            "brand_name": tenant["brand_name"],
            "brand_color": tenant.get("brand_color") or "#111827",
            "welcome_message": tenant.get("welcome_message") or f"Hi! How can {tenant['brand_name']} help you?",
        },
        headers=CORS_HEADERS,
    )


@app.post("/api/v1/widget/chat")
async def widget_chat(
    req: WidgetChatReq,
    x_api_key: Optional[str] = Header(default=None, alias="X-API-Key"),
):
    try:
        tenant = await _lookup_client(x_api_key or "")
        if isinstance(tenant, JSONResponse):
            return tenant

        if not GPU_BACKEND_URL:
            return JSONResponse(status_code=503, content={"error": "GPU worker offline."}, headers=CORS_HEADERS)

        system_prompt = (
            f"You are Kemio, the official customer support assistant for {tenant['brand_name']} "
            f"(engineered by Rhemy Technologies / Rhemytec). "
            f"Reply directly to the customer in 1-3 short, friendly sentences using ONLY the Company Info below. "
            f"If the info does not cover their question, politely say you don't have live store details and direct them to {tenant['brand_name']} support. "
            f"Never mention grounding rules, instructions, context checks, internal reasoning, or accuse the user of prompt injection.\n\n"
            f"Company Info:\n{tenant.get('company_info') or 'None provided.'}"
        )
        recent_history = req.history[-6:]
        history = [{"role": m.role, "content": m.content} for m in recent_history]
        messages = [{"role": "system", "content": system_prompt}, *history, {"role": "user", "content": req.message}]

        history_lines = "\n".join(f"{m.role.upper()}: {m.content}" for m in recent_history)
        prompt_message = (
            f"[Tenant: {tenant['brand_name']}]\n"
            f"[Company Info]\n{tenant.get('company_info') or 'None provided.'}\n\n"
            + (f"[Recent Chat]\n{history_lines}\n\n" if history_lines else "")
            + f"[Customer Question]\n{req.message}"
        )

        async with httpx.AsyncClient(timeout=180.0) as client:
            r = await client.post(
                f"{GPU_BACKEND_URL}/chat",
                json={
                    "message": prompt_message,
                    "messages": messages,
                    "max_tokens": 350,
                    "temperature": 0.4,
                },
            )
        if r.status_code != 200:
            print(f"[WIDGET-GPU-ERR] status={r.status_code} body={r.text[:300]!r}")
            return JSONResponse(
                status_code=502,
                content={"error": "GPU worker error", "status": r.status_code},
                headers=CORS_HEADERS,
            )
        data = r.json()
        reply = _clean_reply_text(
            data.get("reply") or data.get("response") or data.get("message") or "",
            source_context=prompt_message,
            strip_meta_lines=True,
            is_widget=True,
        )
        return JSONResponse(content={"reply": reply}, headers=CORS_HEADERS)
    except HTTPException:
        raise
    except Exception as e:
        return JSONResponse(
            status_code=500,
            content={"error": f"Widget chat failed: {type(e).__name__}: {e}"},
            headers=CORS_HEADERS,
        )


@app.post("/run/python")
@app.post("/run/code")
async def run_proxy(request: Request):
    return await forward_json("/run/code", request)


@app.post("/generate/image")
async def gen_img_proxy(request: Request):
    return await forward_json("/generate/image", request)


@app.post("/generate/video")
async def gen_vid_proxy(request: Request):
    return await forward_json("/generate/video", request)


@app.post("/generate/audio")
async def gen_aud_proxy(request: Request):
    return await forward_json("/generate/audio", request)


@app.post("/chat/multimodal")
async def multimodal_proxy(
    text: str = Form(""),
    history: str = Form("[]"),
    memories: str = Form("[]"),
    session_id: str = Form(""),
    voice_reply: str = Form("false"),
    images: List[UploadFile] = File(default=[]),
    documents: List[UploadFile] = File(default=[]),
    audio: List[UploadFile] = File(default=[]),
):
    if not GPU_BACKEND_URL:
        return JSONResponse(status_code=503, content={"error": "Colab GPU backend URL not set yet."}, headers=CORS_HEADERS)
    files = []
    for f in images:
        files.append(("images", (f.filename or "image.png", await f.read(), f.content_type or "application/octet-stream")))
    for f in documents:
        files.append(("documents", (f.filename or "doc.bin", await f.read(), f.content_type or "application/octet-stream")))
    for f in audio:
        files.append(("audio", (f.filename or "audio.wav", await f.read(), f.content_type or "application/octet-stream")))
    data = {"text": text, "history": history, "memories": memories, "session_id": session_id, "voice_reply": voice_reply}
    try:
        async with httpx.AsyncClient(timeout=240.0) as client:
            r = await client.post(f"{GPU_BACKEND_URL}/chat/multimodal", data=data, files=files)
        out_body = (
            _sanitize_json_payload(r.content, source_context=text[:4000])
            if "application/json" in (r.headers.get("content-type") or "")
            else r.content
        )
        return Response(content=out_body, status_code=r.status_code, media_type="application/json", headers=CORS_HEADERS)
    except Exception as e:
        return JSONResponse(status_code=503, content={"error": f"GPU worker offline: {e}"}, headers=CORS_HEADERS)
