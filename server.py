import httpx
from fastapi import Header, Query
from pydantic import Field

SUPABASE_URL = os.getenv("SUPABASE_URL", "https://dmrfzusxyrywygmntvru.supabase.co").rstrip("/")
SUPABASE_SERVICE_ROLE_KEY = os.getenv("SUPABASE_SERVICE_ROLE_KEY", "")

class WidgetChatMessage(BaseModel):
    role: str
    content: str

class WidgetChatReq(BaseModel):
    message: str
    history: List[WidgetChatMessage] = Field(default_factory=list)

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
async def widget_chat(req: WidgetChatReq, x_api_key: str = Header(..., alias="X-API-Key")):
    tenant = await _lookup_client(x_api_key)
    if isinstance(tenant, JSONResponse):
        return tenant

    if not GPU_BACKEND_URL:
        return JSONResponse(status_code=503, content={"error": "GPU worker offline."})

    system_prompt = (
        f"You are the official AI assistant for {tenant['brand_name']}. "
        f"Answer concisely and accurately using only the company info below when relevant.\n\n"
        f"Company Info:\n{tenant.get('company_info') or 'None provided.'}"
    )
    history = [{"role": m.role, "content": m.content} for m in req.history[-6:]]
    messages = [{"role": "system", "content": system_prompt}, *history, {"role": "user", "content": req.message}]

    try:
        r = requests.post(
            f"{GPU_BACKEND_URL}/chat",
            json={"messages": messages, "max_tokens": 350, "temperature": 0.4},
            timeout=180,
        )
        if r.status_code != 200:
            return JSONResponse(status_code=502, content={"error": "GPU worker error"})
        data = r.json()
        reply = data.get("reply") or data.get("response") or data.get("message") or ""
        return {"reply": reply}
    except Exception as e:
        return JSONResponse(status_code=503, content={"error": f"GPU worker offline: {e}"})
