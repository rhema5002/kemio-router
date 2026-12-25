import logging
logger = logging.getLogger("kemio-router")

@app.post("/tts")
async def tts_endpoint(req: TTSReq):
    spoken = EMOJI_RE.sub("", req.text or "").strip() or "Done."
    rate_pct = int(((req.speed or 1.0) - 1.0) * 100)
    voice = req.voice or "en-US-AriaNeural"

    # 1. Try edge_tts on the router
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

    # 2. Fallback to GPU worker /tts -> /files/...
    if GPU_BACKEND_URL:
        try:
            r = requests.post(
                f"{GPU_BACKEND_URL}/tts",
                json={"text": spoken, "voice": voice, "speed": req.speed or 1.0},
                timeout=20,
            )
            if r.status_code == 200:
                data = r.json()
                file_url = data.get("url", "")
                if file_url.startswith("/"):
                    audio_resp = requests.get(f"{GPU_BACKEND_URL}{file_url}", timeout=20)
                    if audio_resp.status_code == 200:
                        return Response(
                            content=audio_resp.content,
                            media_type=data.get("mime", "audio/mpeg"),
                            headers=CORS_HEADERS,
                        )
        except Exception as e:
            logger.exception("GPU /tts fallback failed: %s", e)

    return JSONResponse(
        status_code=502,
        content={"error": "TTS unavailable on both router and GPU worker"},
        headers=CORS_HEADERS,
    )
