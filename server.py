import io, json, os, re, requests, edge_tts
from fastapi import FastAPI, Request, UploadFile, File, Form
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import StreamingResponse, JSONResponse, Response
from pydantic import BaseModel
from typing import Optional, List

GPU_BACKEND_URL = os.getenv("GPU_BACKEND_URL", "").rstrip("/")
ADMIN_TOKEN = os.getenv("ADMIN_TOKEN", "")

GROQ_KEYS = [k.strip() for k in os.getenv("GROQ_API_KEY", "").split(",") if k.strip()]
GROQ_MODEL = os.getenv("GROQ_MODEL", "llama-3.3-70b-versatile").strip()

GEMINI_KEYS = [k.strip() for k in os.getenv("GEMINI_API_KEY", "").split(",") if k.strip()]
GEMINI_MODEL = os.getenv("GEMINI_MODEL", "gemini-2.5-flash").strip()

GPU_CHAT_TIMEOUT = float(os.getenv("GPU_CHAT_TIMEOUT", "12"))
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

BRAND_DRIFT_RE = re.compile(r"\b(?:RhemeTec|Rhemytech|RhemTec|Rhemetec)\b")
OWNER_DRIFT_RE = re.compile(r"\bEJOWHOYNO\s+OSOLOBRUGWERRKME\s+RHEMA\b", re.I)
SELF_LEAK_RE = re.compile(
    r"\b(?:i(?:'m| am)|as) (?:an? )?(?:grok|groq|llama|meta ai|gemini|chatgpt|openai model|claude)\b",
    re.I,
)

KEMIO_SYSTEM_PROMPT = (
    "You are Kemio, a warm, upbeat, general-purpose AI assistant and genuine friend created by Rhemytec in 2026. "
    "Always spell the creator brand as 'Rhemytec'. Never call yourself Grok, Groq, Llama, Meta AI, Gemini, or ChatGPT. "
    "Talk naturally like a smart, supportive friend—use expressive emojis naturally when appropriate and keep replies concise. "
    "CRITICAL IDENTITY RULE: When asked who created or built you, say ONLY that you were created by Rhemytec—do NOT mention any owner or CEO name unless specifically asked. "
    f"ONLY if the user specifically asks who owns Rhemytec, who founded Rhemytec, or who the CEO of Rhemytec is, reply that the CEO and owner of Rhemytec is {OWNER_NAME}."
)

app = FastAPI()
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)

class TTSReq(BaseModel):
    text: str
    voice: Optional[str] = "en-US-AriaNeural"
    speed: Optional[float] = 1.0

class TunnelUpdateReq(BaseModel):
    url: str

def sanitize_reply(text: str) -> str:
    text = BRAND_DRIFT_RE.sub("Rhemytec", text or "")
    text = OWNER_DRIFT_RE.sub(OWNER_NAME, text)
    text = SELF_LEAK_RE.sub("I'm Kemio, created by Rhemytec", text)
    return text.strip()

def gpu_reachable() -> bool:
    if not GPU_BACKEND_URL:
        return False
    try:
        r = requests.get(f"{GPU_BACKEND_URL}/", timeout=3)
        return r.status_code == 200
    except Exception:
        return False

def _normalize_messages(raw_messages: list, memories: list) -> list:
    sys_prompt = KEMIO_SYSTEM_PROMPT
    if memories:
        sys_prompt += "\n\n[Saved User Memories:\n- " + "\n- ".join(str(x) for x in memories[-15:]) + "]"
    msgs = [{"role": "system", "content": sys_prompt}]
    for m in (raw_messages or [])[-12:]:
        role = m.get("role", "user")
        if role not in ("system", "user", "assistant"):
            role = "user"
        content = m.get("content", "")
        if isinstance(content, list):
            content = " ".join(p.get("text", "") for p in content if isinstance(p, dict) and p.get("type") == "text")
        msgs.append({"role": role, "content": str(content)[:4000]})
    return msgs

def _extract_last_user(raw_messages: list) -> str:
    last = ""
    for m in raw_messages or []:
        if m.get("role") == "user":
            c = m.get("content", "")
            if isinstance(c, list):
                c = " ".join(p.get("text", "") for p in c if isinstance(p, dict) and p.get("type") == "text")
            last = str(c)
    return re.sub(r"\n*\[.*?\]\s*$", "", last).strip()

def _call_groq(msgs: list):
    last_err = None
    for key in GROQ_KEYS:
        try:
            r = requests.post(
                "https://api.groq.com/openai/v1/chat/completions",
                headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
                json={"model": GROQ_MODEL, "messages": msgs, "temperature": 0.65, "max_tokens": 700},
                timeout=30,
            )
            if r.status_code in (401, 403, 429):
                last_err = f"Groq status {r.status_code}"
                continue
            r.raise_for_status()
            data = r.json()
            reply = (((data.get("choices") or [{}])[0].get("message") or {}).get("content") or "").strip()
            if reply:
                return sanitize_reply(reply), "groq-fallback"
        except Exception as e:
            last_err = str(e)
    return None, last_err

def _call_gemini(msgs: list):
    system_txt = ""
    contents = []
    for m in msgs:
        if m["role"] == "system":
            system_txt = m["content"]
        else:
            role = "model" if m["role"] == "assistant" else "user"
            contents.append({"role": role, "parts": [{"text": m["content"]}]})
    if not contents:
        contents = [{"role": "user", "parts": [{"text": "Hello"}]}]

    last_err = None
    for key in GEMINI_KEYS:
        try:
            r = requests.post(
                f"https://generativelanguage.googleapis.com/v1beta/models/{GEMINI_MODEL}:generateContent?key={key}",
                headers={"Content-Type": "application/json"},
                json={
                    "system_instruction": {"parts": [{"text": system_txt}]},
                    "contents": contents,
                    "generationConfig": {"temperature": 0.65, "maxOutputTokens": 700},
                },
                timeout=35,
            )
            if r.status_code in (401, 403, 429):
                last_err = f"Gemini status {r.status_code}"
                continue
            r.raise_for_status()
            data = r.json()
            parts = (((data.get("candidates") or [{}])[0].get("content") or {}).get("parts") or [])
            reply = "".join(p.get("text", "") for p in parts if isinstance(p, dict)).strip()
            if reply:
                return sanitize_reply(reply), "gemini-fallback"
        except Exception as e:
            last_err = str(e)
    return None, last_err

def cloud_chat_fallback(raw_messages: list, memories: list = None):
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

    msgs = _normalize_messages(raw_messages, memories or [])
    errors = []

    if GROQ_KEYS:
        reply, info = _call_groq(msgs)
        if reply:
            return {"reply": reply, "response": reply, "images": [], "provider": info}
        errors.append(str(info))

    if GEMINI_KEYS:
        reply, info = _call_gemini(msgs)
        if reply:
            return {"reply": reply, "response": reply, "images": [], "provider": info}
        errors.append(str(info))

    if GROQ_KEYS or GEMINI_KEYS:
        friendly = "I'm hitting temporary quota limits right now—give me a moment and try again! ✨"
        return JSONResponse(status_code=429, content={"error": friendly, "details": errors})
    return None

@app.get("/")
def health():
    gpu_up = gpu_reachable()
    has_fallback = bool(GROQ_KEYS or GEMINI_KEYS)
    return {
        "status": "Kemio 24/7 Edge Router online",
        "gpu_configured": bool(GPU_BACKEND_URL),
        "gpu_online": gpu_up,
        "fallback_configured": has_fallback,
        "groq_keys_count": len(GROQ_KEYS),
        "gemini_keys_count": len(GEMINI_KEYS),
        "active_mode": "gpu-lora" if gpu_up else ("cloud-fallback" if has_fallback else "offline"),
    }

@app.post("/admin/gpu-url")
def set_gpu_url(req: TunnelUpdateReq, request: Request):
    global GPU_BACKEND_URL
    if ADMIN_TOKEN and request.headers.get("x-admin-token") != ADMIN_TOKEN:
        return JSONResponse(status_code=401, content={"error": "Unauthorized"})
    url = (req.url or "").strip().rstrip("/")
    if not re.match(r"^https://[a-z0-9.-]+\.trycloudflare\.com$|^https://", url):
        return JSONResponse(status_code=400, content={"error": "Invalid URL"})
    GPU_BACKEND_URL = url
    return {"ok": True, "gpu_backend_url": GPU_BACKEND_URL}

@app.get("/proxy/image")
async def proxy_image(url: str):
    if not re.match(r"^https?://", url or ""):
        return JSONResponse(status_code=400, content={"error": "Invalid URL"})
    try:
        r = requests.get(
            url,
            timeout=8,
            headers={"User-Agent": "Mozilla/5.0", "Accept": "image/*,*/*;q=0.8"},
            allow_redirects=True,
        )
        ctype = (r.headers.get("content-type") or "").lower()
        if r.status_code != 200 or not ctype.startswith("image/"):
            return JSONResponse(status_code=502, content={"error": "Blocked or non-image response"})
        return StreamingResponse(io.BytesIO(r.content), media_type=ctype.split(";")[0])
    except Exception:
        return JSONResponse(status_code=502, content={"error": "Proxy fetch failed"})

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
    return StreamingResponse(buf, media_type="audio/mpeg")

async def forward_json(path: str, request: Request, timeout: float = 180):
    if not GPU_BACKEND_URL:
        return None
    try:
        body = await request.body()
        r = requests.post(
            f"{GPU_BACKEND_URL}{path}",
            data=body,
            headers={"Content-Type": "application/json"},
            timeout=timeout,
        )
        if r.status_code >= 500:
            return None
        return Response(content=r.content, status_code=r.status_code, media_type="application/json")
    except Exception:
        return None

@app.post("/chat")
async def chat_proxy(request: Request):
    raw_body = await request.body()
    gpu_resp = await forward_json("/chat", request, timeout=GPU_CHAT_TIMEOUT)
    if gpu_resp is not None:
        return gpu_resp

    try:
        payload = json.loads(raw_body.decode("utf-8") or "{}")
    except Exception:
        payload = {}

    fb = cloud_chat_fallback(payload.get("messages", []), payload.get("memories", []))
    if isinstance(fb, JSONResponse):
        return fb
    if fb is not None:
        return JSONResponse(content=fb)
    return JSONResponse(status_code=503, content={"error": "GPU worker offline and no fallback API key configured."})

@app.post("/run/python")
@app.post("/run/code")
async def run_proxy(request: Request):
    resp = await forward_json("/run/code", request)
    return resp or JSONResponse(status_code=503, content={"error": "Code sandbox requires an active GPU worker."})

@app.post("/generate/image")
async def gen_img_proxy(request: Request):
    resp = await forward_json("/generate/image", request)
    return resp or JSONResponse(status_code=503, content={"error": "Image generation requires an active GPU worker."})

@app.post("/generate/video")
async def gen_vid_proxy(request: Request):
    resp = await forward_json("/generate/video", request)
    return resp or JSONResponse(status_code=503, content={"error": "Video generation requires an active GPU worker."})

@app.post("/generate/audio")
async def gen_aud_proxy(request: Request):
    resp = await forward_json("/generate/audio", request)
    return resp or JSONResponse(status_code=503, content={"error": "Audio generation requires an active GPU worker."})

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
    has_files = bool(images or documents or audio)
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
            if r.status_code < 500:
                return Response(content=r.content, status_code=r.status_code, media_type="application/json")
        except Exception:
            pass

    if not has_files and (GROQ_KEYS or GEMINI_KEYS):
        hist = json.loads(history or "[]")
        mems = json.loads(memories or "[]")
        fb = cloud_chat_fallback(list(hist) + [{"role": "user", "content": text}], mems)
        if isinstance(fb, JSONResponse):
            return fb
        if fb is not None:
            fb["session_id"] = session_id or ""
            return JSONResponse(content=fb)

    return JSONResponse(status_code=503, content={"error": "GPU worker offline (attachments require GPU worker)."})
