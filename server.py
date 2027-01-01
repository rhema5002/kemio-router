import io
import json
import os
from pathlib import Path
import re
from typing import Any, List, Optional

import edge_tts
import httpx
import requests
from fastapi import FastAPI, File, Form, Header, HTTPException, Query, Request, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, Response, StreamingResponse
from pydantic import BaseModel, Field

GPU_BACKEND_URL = os.getenv("GPU_BACKEND_URL", "").rstrip("/")
ADMIN_TOKEN = os.getenv("ADMIN_TOKEN", "")
SUPABASE_URL = os.getenv("SUPABASE_URL", "https://dmrfzusxyrywygmntvru.supabase.co").rstrip("/")
SUPABASE_SERVICE_ROLE_KEY = os.getenv("SUPABASE_SERVICE_ROLE_KEY", "")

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
        )
    return Response(
        content=widget_path.read_text(encoding="utf-8"),
        media_type="application/javascript; charset=utf-8",
        headers={
            "Cache-Control": "public, max-age=300",
            "Access-Control-Allow-Origin": "*",
        },
    )


@app.get("/")
def health():
    return {
        "status": "Kemio 24/7 Edge Router online",
        "gpu_configured": bool(GPU_BACKEND_URL),
        "gpu_online": gpu_reachable(),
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


async def forward_json(path: str, request: Request):
    if not GPU_BACKEND_URL:
        return JSONResponse(status_code=503, content={"error": "Colab GPU backend URL not set yet."})
    try:
        body = await request.body()
        r = requests.post(
            f"{GPU_BACKEND_URL}{path}",
            data=body,
            headers={"Content-Type": "application/json"},
            timeout=180,
        )
        return Response(content=r.content, status_code=r.status_code, media_type="application/json")
    except Exception as e:
        return JSONResponse(status_code=503, content={"error": f"GPU worker offline: {e}"})


@app.post("/chat")
async def chat_proxy(request: Request):
    return await forward_json("/chat", request)


@app.post("/chat/stream")
async def chat_stream_proxy(request: Request):
    raw_body = await request.body()
    try:
        payload = json.loads(raw_body.decode("utf-8")) if raw_body else {}
    except Exception:
        payload = {}

    if isinstance(payload, dict):
        images = payload.get("images")
        if isinstance(images, list) and images and not payload.get("image"):
            payload["image"] = images[0]
        raw_body = json.dumps(payload).encode("utf-8")

    headers = {
        "Cache-Control": "no-cache, no-transform",
        "Connection": "keep-alive",
        "X-Accel-Buffering": "no",
    }

    if not GPU_BACKEND_URL:
        async def offline_gen():
            yield _sse_event("error", {"message": "Colab GPU backend URL not set yet."})

        return StreamingResponse(offline_gen(), media_type="text/event-stream", headers=headers)

    async def event_generator():
        try:
            async with httpx.AsyncClient(timeout=180.0) as client:
                async with client.stream(
                    "POST",
                    f"{GPU_BACKEND_URL}/chat/stream",
                    content=raw_body,
                    headers={
                        "Content-Type": "application/json",
                        "Accept": "text/event-stream",
                    },
                ) as upstream:
                    if upstream.status_code in (404, 405):
                        fallback_resp = await client.post(
                            f"{GPU_BACKEND_URL}/chat",
                            content=raw_body,
                            headers={"Content-Type": "application/json"},
                        )
                        if fallback_resp.status_code != 200:
                            yield _sse_event(
                                "error",
                                {
                                    "message": f"GPU worker error ({fallback_resp.status_code})",
                                    "status": fallback_resp.status_code,
                                },
                            )
                            return

                        data = fallback_resp.json() if fallback_resp.content else {}
                        reply_text = (
                            data.get("reply")
                            or data.get("response")
                            or data.get("message")
                            or ""
                        )
                        if reply_text:
                            yield _sse_event("delta", {"text": reply_text})
                        yield _sse_event(
                            "done",
                            {
                                "reply": reply_text,
                                "thinking": data.get("thinking"),
                                "model": data.get("model"),
                                "tier": data.get("tier"),
                                "tools_used": data.get("tools_used"),
                                "artifacts": data.get("artifacts"),
                                "sources": data.get("sources"),
                            },
                        )
                        return

                    if upstream.status_code != 200:
                        err_body = (await upstream.aread()).decode("utf-8", errors="replace")
                        yield _sse_event(
                            "error",
                            {
                                "message": err_body or f"Stream error ({upstream.status_code})",
                                "status": upstream.status_code,
                            },
                        )
                        return

                    async for chunk in upstream.aiter_bytes():
                        if await request.is_disconnected():
                            break
                        if chunk:
                            yield chunk.decode("utf-8", errors="replace")
        except Exception as exc:
            yield _sse_event("error", {"message": f"GPU worker offline: {exc}"})

    return StreamingResponse(event_generator(), media_type="text/event-stream", headers=headers)


async def _lookup_client(api_key: str) -> dict:
    if not api_key:
        raise HTTPException(status_code=401, detail="Missing API key")
    if not SUPABASE_SERVICE_ROLE_KEY:
        raise HTTPException(status_code=500, detail="Supabase service role key not configured")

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
        return JSONResponse(status_code=502, content={"error": "Failed to verify client key"})

    rows = resp.json()
    if not rows:
        return JSONResponse(status_code=401, content={"error": "Invalid API key"})

    tenant = rows[0]
    if not tenant.get("is_active", False):
        return JSONResponse(status_code=403, content={"error": "Client widget is inactive"})

    return tenant


@app.get("/api/v1/widget/config")
async def widget_config(api_key: str = Query(...)):
    tenant = await _lookup_client(api_key)
    if isinstance(tenant, JSONResponse):
        return tenant
    return {
        "brand_name": tenant["brand_name"],
        "brand_color": tenant.get("brand_color") or "#111827",
        "welcome_message": tenant.get("welcome_message") or f"Hi! How can {tenant['brand_name']} help you?",
    }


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
            return JSONResponse(status_code=503, content={"error": "GPU worker offline."})

        system_prompt = (
            f"You are the official AI assistant for {tenant['brand_name']}. "
            f"Answer concisely and accurately using only the company info below when relevant.\n\n"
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
            return JSONResponse(
                status_code=502,
                content={"error": "GPU worker error", "status": r.status_code},
            )
        data = r.json()
        reply = data.get("reply") or data.get("response") or data.get("message") or ""
        return {"reply": reply}
    except HTTPException:
        raise
    except Exception as e:
        return JSONResponse(
            status_code=500,
            content={"error": f"Widget chat failed: {type(e).__name__}: {e}"},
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
        return JSONResponse(status_code=503, content={"error": "Colab GPU backend URL not set yet."})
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
        return Response(content=r.content, status_code=r.status_code, media_type="application/json")
    except Exception as e:
        return JSONResponse(status_code=503, content={"error": f"GPU worker offline: {e}"})
