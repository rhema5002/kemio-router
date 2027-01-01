(function () {
  const s = document.currentScript;
  const API_KEY = s?.getAttribute("data-api-key") || "";
  const ROUTER_URL = (s?.getAttribute("data-router-url") || "https://kemio-router.onrender.com").replace(/\/$/, "");
  if (!API_KEY) return console.error("[Kemio Widget] Missing data-api-key");

  const host = document.createElement("div");
  host.id = "kemio-widget-root";
  document.body.appendChild(host);
  const shadow = host.attachShadow({ mode: "open" });

  let history = [], isOpen = false, isSending = false;

  const esc = (str) => String(str).replace(/[&<>"']/g, (m) => ({
    "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;"
  }[m]));

  const formatMessage = (str) => {
    const lines = String(str).split("\n"), out = [];
    let inList = false;
    const inline = (t) => esc(t).replace(/\*\*(.+?)\*\*/g, "<strong>$1</strong>");
    for (const raw of lines) {
      const m = raw.match(/^\s*[-*]\s+(.*)$/);
      if (m) {
        if (!inList) { out.push("<ul style='margin:6px 0 6px 18px;padding:0;'>"); inList = true; }
        out.push(`<li style='margin:3px 0;'>${inline(m[1])}</li>`);
      } else {
        if (inList) { out.push("</ul>"); inList = false; }
        out.push(raw.trim() === "" ? "<div style='height:6px;'></div>" : `<div>${inline(raw)}</div>`);
      }
    }
    if (inList) out.push("</ul>");
    return out.join("");
  };

  async function init() {
    try {
      const res = await fetch(`${ROUTER_URL}/api/v1/widget/config?api_key=${encodeURIComponent(API_KEY)}`);
      if (!res.ok) throw new Error(`Config failed (${res.status})`);
      render(await res.json());
    } catch (err) {
      console.error("[Kemio Widget] Init error:", err);
    }
  }

  function render({ brand_name, brand_color, welcome_message }) {
    shadow.innerHTML = `
      <style>
        *{box-sizing:border-box;font-family:-apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,sans-serif}
        .launcher{position:fixed;bottom:20px;right:20px;z-index:999999;width:56px;height:56px;border-radius:50%;border:none;background:${brand_color};color:#fff;cursor:pointer;box-shadow:0 8px 24px rgba(0,0,0,.22);display:flex;align-items:center;justify-content:center}
        .panel{position:fixed;bottom:88px;right:20px;z-index:999999;width:360px;max-width:calc(100vw - 32px);height:500px;max-height:calc(100vh - 110px);background:#fff;border-radius:16px;box-shadow:0 12px 40px rgba(0,0,0,.18);display:none;flex-direction:column;overflow:hidden;border:1px solid #e5e7eb}
        .panel.open{display:flex}
        .header{background:${brand_color};color:#fff;padding:14px 16px;display:flex;align-items:center;justify-content:space-between}
        .header-title{font-weight:600;font-size:15px}.header-sub{font-size:11px;opacity:.85}
        .close-btn{background:transparent;border:none;color:#fff;font-size:20px;cursor:pointer}
        .messages{flex:1;padding:14px;overflow-y:auto;display:flex;flex-direction:column;gap:10px;background:#f9fafb}
        .msg{max-width:82%;padding:10px 13px;border-radius:14px;font-size:13.5px;line-height:1.45;word-wrap:break-word}
        .msg.bot{background:#fff;color:#111827;border:1px solid #e5e7eb;align-self:flex-start;border-bottom-left-radius:4px}
        .msg.user{background:${brand_color};color:#fff;align-self:flex-end;border-bottom-right-radius:4px;white-space:pre-wrap}
        .input-row{display:flex;gap:8px;padding:10px 12px;background:#fff;border-top:1px solid #e5e7eb}
        .input-row input{flex:1;border:1px solid #d1d5db;border-radius:999px;padding:9px 14px;font-size:13.5px;outline:none}
        .input-row button{background:${brand_color};color:#fff;border:none;border-radius:999px;padding:0 16px;font-size:13.5px;font-weight:600;cursor:pointer}
        .powered{text-align:center;font-size:10.5px;color:#9ca3af;padding:4px 0 8px;background:#fff}
      </style>
      <div class="panel" id="panel">
        <div class="header">
          <div><div class="header-title">${esc(brand_name)}</div><div class="header-sub">Online • Instant AI Support</div></div>
          <button class="close-btn" id="closeBtn">&times;</button>
        </div>
        <div class="messages" id="messages"><div class="msg bot">${formatMessage(welcome_message)}</div></div>
        <form class="input-row" id="chatForm">
          <input type="text" id="chatInput" placeholder="Ask a question..." autocomplete="off" required />
          <button type="submit" id="sendBtn">Send</button>
        </form>
        <div class="powered">Powered by Kemio AI</div>
      </div>
      <button class="launcher" id="launcher" aria-label="Open support chat">
        <svg width="24" height="24" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2"><path d="M21 15a2 2 0 0 1-2 2H7l-4 4V5a2 2 0 0 1 2-2h14a2 2 0 0 1 2 2z"></path></svg>
      </button>`;

    const panel = shadow.getElementById("panel"), launcher = shadow.getElementById("launcher"),
          closeBtn = shadow.getElementById("closeBtn"), chatForm = shadow.getElementById("chatForm"),
          chatInput = shadow.getElementById("chatInput"), sendBtn = shadow.getElementById("sendBtn"),
          messagesEl = shadow.getElementById("messages");

    const toggle = () => { isOpen = !isOpen; panel.classList.toggle("open", isOpen); if (isOpen) chatInput.focus(); };
    launcher.addEventListener("click", toggle);
    closeBtn.addEventListener("click", toggle);

    const append = (text, role, isHtml = false) => {
      const div = document.createElement("div");
      div.className = `msg ${role}`;
      if (isHtml) div.innerHTML = text; else div.textContent = text;
      messagesEl.appendChild(div);
      messagesEl.scrollTop = messagesEl.scrollHeight;
      return div;
    };

    chatForm.addEventListener("submit", async (e) => {
      e.preventDefault();
      const text = chatInput.value.trim();
      if (!text || isSending) return;
      isSending = true; sendBtn.disabled = true; chatInput.value = "";
      append(text, "user", false);
      const typing = append("Typing...", "bot", false);
      try {
        const res = await fetch(`${ROUTER_URL}/api/v1/widget/chat`, {
          method: "POST",
          headers: { "Content-Type": "application/json", "X-API-Key": API_KEY },
          body: JSON.stringify({ message: text, history }),
        });
        const data = await res.json();
        if (!res.ok) throw new Error(data.error || data.detail || "Request failed");
        typing.innerHTML = formatMessage(data.reply);
        history.push({ role: "user", content: text }, { role: "assistant", content: data.reply });
      } catch (err) {
        typing.textContent = "Sorry, I couldn't reach support right now. Please try again shortly.";
        console.error("[Kemio Widget] Chat error:", err);
      } finally {
        isSending = false; sendBtn.disabled = false; chatInput.focus();
      }
    });
  }
  init();
})();
