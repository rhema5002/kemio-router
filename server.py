import io, json, logging, os, re, requests, edge_tts
from fastapi import FastAPI, Request, UploadFile, File, Form
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import StreamingResponse, JSONResponse, Response
from pydantic import BaseModel
from typing import Optional, List

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("kemio-router")

GPU_BACKEND_URL = os.getenv("GPU_BACKEND_URL", "").rstrip("/")
ADMIN_TOKEN = os.getenv("ADMIN_TOKEN", "")
GPU_CHAT_TIMEOUT = float(os.getenv("GPU_CHAT_TIMEOUT", "180"))

OWNER_NAME = "EJOWHONYO OSOLOBRUGWERUKEME RHEMA"

EMOJI_RE = re.compile(
    "[\U0001F1E0-\U0001F1FF\U0001F300-\U0001F5FF\U0001F600-\U0001F64F"
    "\U0001F680-\U0001F6FF\U0001F700-\U0001F77F\U0001F780-\U0001F7FF"
    "\U0001F800-\U0001F8FF\U0001F900-\U0001F9FF\U0001FA00-\U0001FAFF"
    "\U00002702-\U000027B0\U000024C2-\U0001F251\uFE0F\u200D]+",
    flags=re.UNICODE,
)

OWNER_Q_RE = re.compile(
    r"\b(?:who\s+is\s+the\s+owner|who\s+owns\s+(?:you|it|this|rhemytec)|owner|ceo|founder|founded)\b(?:\s*\??$|\s+(?:of|for)\s+(?:you|it|this|rhemytec))",
    re.I,
)
CREATOR_Q_RE = re.compile(r"\b(who (?:created|built|made) you|who is your creator)\b", re.I)
YEAR_Q_RE = re.compile(r"\b(what year|when were you (?:created|built|made|developed)|year (?:created|built|made|developed))\b", re.I)

CORS_HEADERS = {
    "Access-Control-Allow-Origin": "*",
    "Access-Control-Allow-Methods": "GET, POST, PUT, DELETE, OPTIONS",
    "Access-Control-Allow-Headers": "*",
    "Access-Control-Max-Age": "86400",
}

app = FastAPI()
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)

@app.options("/{full_path:path}")
async def preflight_handler(full_path: str):
    return Response(status_code=204, headers=CORS_HEADERS)

@app.get("/favicon.ico", include_in_schema=False)
@app.options("/favicon.ico", include_in_schema=False)
def favicon():
    return Response(status_code=204, headers=CORS_HEADERS)

class TTSReq(BaseModel):
    text: str
    voice: Optional[str] = "en-US-AriaNeural"
    speed: Optional[float] = 1.0

class TunnelUpdateReq(BaseModel):
    url: str

def gpu_reachable() -> bool:
    if not GPU_BACKEND_URL:
        return False
    try:
        r = requests.get(f"{GPU_BACKEND_URL}/", timeout=3)
        return r.status_code == 200
    except Exception:
        return False

def _extract_last_user(raw_messages: list) -> str:
    last = ""
    for m in raw_messages or []:
        if m.get("role") == "user":
            c = m.get("content", "")
            if isinstance(c, list):
                c = " ".join(p.get("text", "") for p in c if isinstance(p, dict) and p.get("type") == "text")
            last = str(c)
    return re.sub(r"\n*\[.*?\]\s*$", "", last).strip()

def identity_guard_reply(raw_messages: list):
    prompt = _extract_last_user(raw_messages)
    if OWNER_Q_RE.search(prompt):
        ans = f"The CEO and owner of Rhemytec is {OWNER_NAME}. ✨"
        return {"reply": ans, "response": ans, "images": [], "provider": "identity-guard"}
    if CREATOR_Q_RE.search(prompt):
        ans = "I was created by Rhemytec. ✨"
        return {"reply": ans, "response": ans, "images": [], "provider": "identity-guard"}
    if YEAR_Q_RE.search(prompt):
        ans = "Kemio was developed by Rhemytec in 2026. ✨"
        return {"reply": ans, "response": ans, "images": [], "provider": "identity-guard"}
    return None

@app.get("/")
def health():
    gpu_up = gpu_reachable()
    return {
        "status": "Kemio 24/7 Edge Router online",
        "gpu_configured": bool(GPU_BACKEND_URL),
        "gpu_online": gpu_up,
        "active_mode": "gpu-lora" if gpu_up else "gpu-offline",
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
    voice = req.voice or "en-US-AriaNeural"

    # 1. Try local GPU worker first when registered
    if GPU_BACKEND_URL:
        try:
            r = requests.post(
                f"{GPU_BACKEND_URL}/tts",
                json={"text": spoken, "voice": voice, "speed": req.speed or 1.0},
                timeout=8,
            )
            if r.status_code == 200:
                ctype = (r.headers.get("content-type") or "").lower()
                if ctype.startswith("audio/") and r.content:
                    return Response(content=r.content, media_type=ctype.split(";")[0], headers=CORS_HEADERS)
                data = r.json()
                file_url = data.get("url", "")
                if file_url.startswith("/"):
                    audio_resp = requests.get(f"{GPU_BACKEND_URL}{file_url}", timeout=8)
                    if audio_resp.status_code == 200 and audio_resp.content:
                        return Response(
                            content=audio_resp.content,
                            media_type=data.get("mime", "audio/mpeg"),
                            headers=CORS_HEADERS,
                        )
        except Exception as e:
            logger.warning("GPU /tts skipped/failed, falling back to edge_tts: %s", e)

    # 2. Fallback to edge_tts on router
    try:
        buf = io.BytesIO()
        comm = edge_tts.Communicate(spoken, voice, rate=f"{rate_pct:+d}%")
        async for chunk in comm.stream():
            if chunk.get("type") == "audio":
                buf.write(chunk["data"])
        if buf.getbuffer().nbytes > 0:
            buf.seek(0)
            return StreamingResponse(buf, media_type="audio/mpeg", headers=CORS_HEADERS)
        logger.warning("edge_tts returned 0 audio bytes")
    except Exception as e:
        logger.exception("edge_tts failed: %s", e)

    return JSONResponse(
        status_code=502,
        content={"error": "TTS unavailable on both GPU worker and router"},
        headers=CORS_HEADERS,
    )

async def forward_json(path: str, request: Request, timeout: float = 180):
    if not GPU_BACKEND_URL:
        return JSONResponse(
            status_code=503,
            content={"error": "GPU worker offline. Start your GPU worker and update /admin/gpu-url."},
            headers=CORS_HEADERS,
        )
    try:
        body = await request.body()
        r = requests.post(
            f"{GPU_BACKEND_URL}{path}",
            data=body,
            headers={"Content-Type": "application/json"},
            timeout=timeout,
        )
        hdrs = dict(CORS_HEADERS)
        hdrs["Content-Type"] = "application/json"
        return Response(content=r.content, status_code=r.status_code, headers=hdrs)
    except requests.Timeout:
        return JSONResponse(
            status_code=504,
            content={"error": "GPU worker timed out generating a response."},
            headers=CORS_HEADERS,
        )
    except Exception as e:
        return JSONResponse(
            status_code=502,
            content={"error": f"GPU upstream error: {e}"},
            headers=CORS_HEADERS,
        )

@app.post("/chat")
async def chat_proxy(request: Request):
    raw_body = await request.body()
    try:
        payload = json.loads(raw_body.decode("utf-8") or "{}")
    except Exception:
        payload = {}

    guarded = identity_guard_reply(payload.get("messages", []))
    if guarded is not None:
        return JSONResponse(content=guarded, headers=CORS_HEADERS)

    return await forward_json("/chat", request, timeout=GPU_CHAT_TIMEOUT)

@app.post("/chat/stream")
async def chat_stream_proxy(request: Request):
    raw_body = await request.body()
    try:
        payload = json.loads(raw_body.decode("utf-8") or "{}")
    except Exception:
        payload = {}

    guarded = identity_guard_reply(payload.get("messages", []))
    if guarded is not None:
        async def guard_stream():
            yield f"data: {json.dumps({'type': 'token', 'token': guarded['reply']})}\n\n".encode("utf-8")
            yield f"data: {json.dumps({'type': 'done', 'reply': guarded['reply'], 'tools_used': [], 'artifacts': [], 'sources': []})}\n\n".encode("utf-8")
        hdrs = dict(CORS_HEADERS)
        hdrs["Cache-Control"] = "no-cache"
        hdrs["X-Accel-Buffering"] = "no"
        return StreamingResponse(guard_stream(), media_type="text/event-stream", headers=hdrs)

    if not GPU_BACKEND_URL:
        return JSONResponse(
            status_code=503,
            content={"error": "GPU worker offline. Start your GPU worker and update /admin/gpu-url."},
            headers=CORS_HEADERS,
        )

    def stream_upstream():
        try:
            with requests.post(
                f"{GPU_BACKEND_URL}/chat/stream",
                data=raw_body,
                headers={"Content-Type": "application/json", "Accept": "text/event-stream"},
                stream=True,
                timeout=(10, 300),
            ) as r:
                if r.status_code >= 500:
                    yield f"data: {json.dumps({'error': f'GPU upstream HTTP {r.status_code}'})}\n\n".encode("utf-8")
                    yield b"data: [DONE]\n\n"
                    return
                for chunk in r.iter_content(chunk_size=None):
                    if chunk:
                        yield chunk
        except Exception as e:
            yield f"data: {json.dumps({'error': str(e)})}\n\n".encode("utf-8")
            yield b"data: [DONE]\n\n"

    hdrs = dict(CORS_HEADERS)
    hdrs["Cache-Control"] = "no-cache"
    hdrs["X-Accel-Buffering"] = "no"
    return StreamingResponse(stream_upstream(), media_type="text/event-stream", headers=hdrs)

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
    if GPU_BACKEND_URL:
        files = []
        for f in images:
            files.append(("images", (f.filename or "image.png", await f.read(), f.content_type or "application/octet-stream")))
        for f in documents:
            files.append(("documents", (f.filename or "doc.bin", await f.read(), f.content_type or "application/octet-stream")))
        for f in audio:
            files.append(("audio", (f.filename or "audio.wav", await f.read(), f.content_type or "application/octet-stream")))
        data = {"text": text, "history": history, "memories": memories, "session_id": session_id, "voice_reply": voice_reply}
        try:
            r = requests.post(f"{GPU_BACKEND_URL}/chat/multimodal", data=data, files=files, timeout=240)
            hdrs = dict(CORS_HEADERS)
            hdrs["Content-Type"] = "application/json"
            return Response(content=r.content, status_code=r.status_code, headers=hdrs)
        except requests.Timeout:
            return JSONResponse(
                status_code=504,
                content={"error": "GPU worker timed out on multimodal request."},
                headers=CORS_HEADERS,
            )
        except Exception as e:
            return JSONResponse(
                status_code=502,
                content={"error": f"GPU upstream error: {e}"},
                headers=CORS_HEADERS,
            )

    try:
        hist = json.loads(history or "[]")
        guarded = identity_guard_reply(list(hist) + [{"role": "user", "content": text}])
        if guarded is not None:
            guarded["session_id"] = session_id or ""
            return JSONResponse(content=guarded, headers=CORS_HEADERS)
    except Exception:
        pass

    return JSONResponse(
        status_code=503,
        content={"error": "GPU worker offline. Start your GPU worker and update /admin/gpu-url."},
        headers=CORS_HEADERS,
    )
