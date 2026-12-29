"""Free AI: one chat that moves between free models automatically."""
import asyncio
import base64
import fnmatch
import glob
import hashlib
import hmac
import json
import locale
import mimetypes
import os
import platform
import re
import secrets
import socket
import subprocess
import threading
import time
import uuid
import webbrowser
from pathlib import Path
from urllib.parse import urlsplit

import httpx
import uvicorn
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, StreamingResponse

ROOT = Path(__file__).parent
KEYS_FILE = Path(os.environ.get("FREE_AI_KEYS", ROOT / "keys.json"))
PORT = int(os.environ.get("FREE_AI_PORT") or os.environ.get("PORT") or "8766")
HOST = os.environ.get("FREE_AI_HOST", "0.0.0.0")  # listens on the local network so phones on the same Wi-Fi can connect
# Empty = private to this PC/Wi-Fi. Set = require this password, and allow the app behind a tunnel or cloud host.
PASSWORD = os.environ.get("FREE_AI_PASSWORD", "")
MODEL_TTL = 1800
UPLOAD_MAX = 20 * 1024 * 1024
MAX_ATTACH_CHARS = 40000

# Tried top to bottom. `prefer` ranks model ids; `only` drops ids that don't match. `vision` = can see images.
PROVIDERS = {
    "gemini": {"name": "Google Gemini", "base": "https://generativelanguage.googleapis.com/v1beta/openai",
               "signup": "https://aistudio.google.com/apikey", "only": r"flash|gemma", "vision": True,
               "prefer": [r"flash-latest", r"flash(?!-lite)", r"flash"]},
    "groq": {"name": "Groq", "base": "https://api.groq.com/openai/v1",
             "signup": "https://console.groq.com/keys", "vision": True, "prefer": [r"gpt-oss-120b", r"70b", r"qwen", r"gpt-oss"]},
    "cerebras": {"name": "Cerebras", "base": "https://api.cerebras.ai/v1",
                 "signup": "https://cloud.cerebras.ai", "prefer": [r"glm", r"gpt-oss-120b", r"qwen"]},
    "openrouter": {"name": "OpenRouter", "base": "https://openrouter.ai/api/v1", "vision": True,
                   "signup": "https://openrouter.ai/keys", "prefer": [r"glm", r"ultra", r"gemma.*31b", r"super"]},
    "mistral": {"name": "Mistral", "base": "https://api.mistral.ai/v1", "vision": True,
                "signup": "https://console.mistral.ai/api-keys", "only": r"latest", "prefer": [r"mistral-large", r"mistral-medium", r"mistral-small"]},
    # No key needed. OVHcloud allows most models one keyless request per YEAR; this one gets 2 per minute.
    # Keyless prompts are capped at 1000 characters, too small for tool definitions, so agent mode skips it.
    "ovh": {"name": "OVHcloud", "base": "https://oai.endpoints.kepler.ai.cloud.ovh.net/v1",
            "signup": "", "keyless": True, "no_tools": True, "only": r"^qwen3\.8-27b$", "prefer": []},
    "pollinations": {"name": "Pollinations", "base": "https://text.pollinations.ai/openai",
                     "signup": "", "keyless": True, "queued": True, "prefer": []},  # replies can wait 30-45s
    "ollama": {"name": "Ollama (this PC)", "base": os.environ.get("FREE_AI_OLLAMA", "http://127.0.0.1:11434/v1"),
               "signup": "https://ollama.com/download", "local": True, "vision": True, "prefer": []},
}
NOT_CHAT = re.compile(r"whisper|tts|guard|embed|image|audio|live|ocr|moderation|vision-only|orpheus|"
                      r"transcri|voxtral|safety|toolcall|robotics|veo|imagen|lyria|computer-use|realtime", re.I)

app = FastAPI()
model_cache = {}   # provider -> (fetched_at, [ids])
cooldown = {}      # "provider" or "provider/model" -> (until, reason)
strikes = {}       # same keys -> consecutive rate limits


class Failure(Exception):
    def __init__(self, reason, seconds=0, whole_provider=False):
        super().__init__(reason)
        self.reason, self.seconds, self.whole_provider = reason, seconds, whole_provider


def lan_ips():
    """IPv4 addresses of this PC on the local network, best guess first."""
    ips = []
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            s.connect(("8.8.8.8", 80))
            ip = s.getsockname()[0]
            if not ip.startswith("127."):
                ips.append(ip)
        finally:
            s.close()
    except OSError:
        pass
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            ip = info[4][0]
            if not ip.startswith("127.") and ip not in ips:
                ips.append(ip)
    except OSError:
        pass
    return ips


HOSTNAME = socket.gethostname().lower()
ALLOWED_NAMES = {"127.0.0.1", "localhost", HOSTNAME, HOSTNAME + ".local", *lan_ips()}


def host_ok(value):
    v = value.strip().lower()
    return any(v == h or v == f"{h}:{PORT}" for h in ALLOWED_NAMES)


def origin_ok(value):
    o = value.strip().lower().rstrip("/")
    return any(o == f"http://{h}:{PORT}" for h in ALLOWED_NAMES)


LOGIN_HTML = """<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="theme-color" content="#161a19" media="(prefers-color-scheme:dark)"><meta name="theme-color" content="#f7f8f7" media="(prefers-color-scheme:light)">
<title>Free AI - Sign in</title><style>
:root{color-scheme:light dark;--bg:light-dark(#f7f8f7,#161a19);--panel:light-dark(#fff,#1f2523);--ink:light-dark(#1b2421,#e6ecea);--soft:light-dark(#5b6864,#9aa8a3);--line:light-dark(#dbe1de,#323b38);--accent:light-dark(#0b6b57,#5cc9ad);--on:light-dark(#fff,#0c1f1a);--bad:light-dark(#a8321f,#f0937f)}
*{box-sizing:border-box}body{margin:0;min-height:100dvh;display:grid;place-items:center;background:var(--bg);color:var(--ink);font:16px/1.5 "Segoe UI",system-ui,sans-serif;padding:20px}
form{background:var(--panel);border:1px solid var(--line);border-radius:14px;padding:26px;width:min(380px,100%);display:flex;flex-direction:column;gap:12px}
h1{margin:0;font-size:22px}p{margin:0;color:var(--soft);font-size:14px}
input{font:inherit;padding:10px 12px;border-radius:8px;border:1px solid var(--line);background:var(--bg);color:var(--ink);width:100%}
button{font:inherit;padding:10px 12px;border-radius:8px;border:1px solid var(--accent);background:var(--accent);color:var(--on);cursor:pointer}
button:disabled{opacity:.6}#err{color:var(--bad);font-size:14px;min-height:1.2em}
</style></head><body><form id="f"><h1>Free AI</h1><p>This server is password protected. Enter the password to continue.</p>
<input id="pw" type="password" autocomplete="current-password" placeholder="Password" autofocus aria-label="Password">
<button id="b" type="submit">Unlock</button><div id="err" role="alert"></div></form>
<script>
const f=document.getElementById('f'),pw=document.getElementById('pw'),b=document.getElementById('b'),err=document.getElementById('err');
f.onsubmit=async e=>{e.preventDefault();if(!pw.value)return;b.disabled=true;err.textContent='';
 try{const r=await fetch('/api/login',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({password:pw.value})});
  if(r.ok){location.reload();return}let m='Wrong password';try{m=(await r.json()).detail||m}catch{}err.textContent=m}
 catch{err.textContent='Could not reach the server. Is it still running?'}b.disabled=false;pw.select()};
</script></body></html>"""

SESSION_COOKIE = "freeai_session"
SESSION_KEY = secrets.token_bytes(32)
login_fails = {}  # ip -> (failed attempts, window start)


def session_token():
    return hmac.new(SESSION_KEY, PASSWORD.encode(), hashlib.sha256).hexdigest()


def authed(request):
    if not PASSWORD:
        return True
    token = request.cookies.get(SESSION_COOKIE, "")
    if token and secrets.compare_digest(token.encode(), session_token().encode()):
        return True
    scheme, _, value = request.headers.get("authorization", "").partition(" ")
    if scheme.lower() == "bearer":
        return secrets.compare_digest(value.strip().encode(), PASSWORD.encode())
    if scheme.lower() == "basic":
        try:
            decoded = base64.b64decode(value.strip()).decode("utf-8")
        except (ValueError, UnicodeDecodeError):
            return False
        return ":" in decoded and secrets.compare_digest(decoded.split(":", 1)[1].encode(), PASSWORD.encode())
    return False


def same_origin(origin, host):
    try:
        u = urlsplit(origin.strip().lower())
    except ValueError:
        return False
    return u.scheme in ("http", "https") and bool(u.netloc) and u.netloc == host.strip().lower()


@app.middleware("http")
async def gate(request: Request, call_next):
    """Private on this PC/Wi-Fi by default; with FREE_AI_PASSWORD set, anyone with the password can get in."""
    host = request.headers.get("host", "")
    origin = request.headers.get("origin")
    if not PASSWORD and not host_ok(host):
        return JSONResponse({"error": "local access only"}, 403)
    if origin and not (origin_ok(origin) or same_origin(origin, host)):
        return JSONResponse({"error": "local access only"}, 403)
    if PASSWORD:
        path = request.url.path
        if not (path == "/api/login" or (path == "/" and request.method == "GET")) and not authed(request):
            return JSONResponse({"error": "login required"}, 401)
    return await call_next(request)


@app.post("/api/login")
async def login(request: Request):
    ip = request.client.host if request.client else "?"
    now = time.time()
    count, since = login_fails.get(ip, (0, now))
    if now - since > 300:
        count, since = 0, now
    if count >= 10:
        raise HTTPException(429, "Too many attempts. Try again in a few minutes.")
    body = await request.json()
    given = str(body.get("password") or "")
    if not PASSWORD or not secrets.compare_digest(given.encode(), PASSWORD.encode()):
        login_fails[ip] = (count + 1, since)
        await asyncio.sleep(0.5)
        raise HTTPException(401, "Wrong password")
    login_fails.pop(ip, None)
    secure = request.url.scheme == "https" or request.headers.get("x-forwarded-proto", "").split(",")[0].strip() == "https"
    resp = JSONResponse({"ok": True})
    resp.set_cookie(SESSION_COOKIE, session_token(), max_age=30 * 24 * 3600, httponly=True, samesite="lax", secure=secure, path="/")
    return resp


def load_keys():
    try:
        keys = json.loads(KEYS_FILE.read_text("utf-8"))
    except FileNotFoundError:
        keys = {}
    env = os.environ.get("FREE_AI_KEYS_JSON", "").strip()
    if env:
        try:
            extra = json.loads(env)
            if isinstance(extra, dict):
                keys = {**{str(k): str(v) for k, v in extra.items() if isinstance(v, str)}, **keys}
        except ValueError:
            pass
    return keys


def ready(pid):
    p = PROVIDERS[pid]
    return bool(p.get("local") or p.get("keyless") or load_keys().get(pid))


def headers(pid):
    key = load_keys().get(pid)
    return {"Authorization": f"Bearer {key}"} if key else {}


def rank(pid, model):
    for i, pattern in enumerate(PROVIDERS[pid]["prefer"]):
        if re.search(pattern, model, re.I):
            return i
    return 99


def blocked(key):
    until, reason = cooldown.get(key, (0, ""))
    return (until, reason) if until > time.time() else None


def pause(key, seconds, reason):
    cooldown[key] = (time.time() + seconds, reason)


async def list_models(pid):
    at, models = model_cache.get(pid, (0, []))
    if time.time() - at < (MODEL_TTL if models else 30):
        return models
    p = PROVIDERS[pid]
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(12, connect=2 if p.get("local") else 8)) as c:
            r = await c.get(p["base"] + "/models", headers=headers(pid))
        if r.status_code in (400, 401, 403):
            pause(pid, 600, "API key rejected")
        r.raise_for_status()
        rows = r.json().get("data") or []
        if pid == "openrouter":  # never touch anything that costs money
            rows = [m for m in rows if m["id"].endswith(":free")]
        ids = [m["id"].removeprefix("models/") for m in rows]
        only = p.get("only")
        ids = [i for i in dict.fromkeys(ids) if not NOT_CHAT.search(i) and (not only or re.search(only, i, re.I))]
        models = sorted(ids, key=lambda i: rank(pid, i))
    except (httpx.HTTPError, ValueError, KeyError):
        pass  # keep the previous list, if any
    model_cache[pid] = (time.time(), models)
    return models


async def candidates(choice):
    """Best model of each provider first, then the second best, and so on. Then local, then queued services."""
    cloud, local, queued = [], [], []
    for pid, p in PROVIDERS.items():
        if ready(pid):
            for i, m in enumerate(await list_models(pid)):
                (local if p.get("local") else queued if p.get("queued") else cloud).append((i, pid, m))
    order = [(pid, m) for _, pid, m in sorted(cloud, key=lambda x: x[0])] + [(pid, m) for _, pid, m in local + queued]
    if choice == "local":
        return [c for c in order if PROVIDERS[c[0]].get("local")]
    return sorted(order, key=lambda c: f"{c[0]}/{c[1]}" != choice)


def retry_seconds(resp, key):
    value = resp.headers.get("retry-after", "")
    if re.fullmatch(r"\d+(\.\d+)?", value):
        return max(1.0, float(value))
    reset = resp.headers.get("x-ratelimit-reset", "")
    if re.fullmatch(r"\d{13}", reset):
        return max(1.0, int(reset) / 1000 - time.time())
    strikes[key] = strikes.get(key, 0) + 1
    return min(3600, 60 * 4 ** (strikes[key] - 1))


def classify(pid, model, resp, body):
    code = resp.status_code
    if code == 429:
        whole = "free-models-per" in body  # OpenRouter's limit is shared by all its free models
        return Failure("rate limit reached", retry_seconds(resp, pid if whole else f"{pid}/{model}"), whole)
    if code == 401 or re.search(r"API key not valid|valid API key", body):
        return Failure("API key rejected", 600, True)
    if code in (402, 403, 404):
        return Failure(f"not available on this account ({code})", 3600)
    if code in (400, 413, 422):
        return Failure(f"could not handle this request ({code})")
    return Failure(f"provider error ({code})", 60)


async def stream_one(pid, model, messages, extra, tools=None):
    """Yield {"text": ...} and {"tool": ...} deltas from one provider."""
    p = PROVIDERS[pid]
    timeout = httpx.Timeout(240 if p.get("local") else 90 if p.get("queued") else 45, connect=8)
    finished = got = False
    payload = {**({"reasoning_effort": "none"} if p.get("local") else {}), **extra,
               "model": model, "messages": messages, "stream": True}
    if tools:
        payload["tools"] = tools
    try:
        async with httpx.AsyncClient(timeout=timeout) as c:
            async with c.stream("POST", p["base"] + "/chat/completions", headers=headers(pid), json=payload) as r:
                if r.status_code != 200:
                    raise classify(pid, model, r, (await r.aread()).decode("utf-8", "replace"))
                async for line in r.aiter_lines():
                    if not line.startswith("data:"):
                        continue
                    data = line[5:].strip()
                    if data == "[DONE]":
                        finished = True
                        break
                    chunk = json.loads(data)
                    if chunk.get("error"):
                        raise Failure("provider error mid-reply", 60)
                    for ch in chunk.get("choices") or []:
                        delta = ch.get("delta") or {}
                        text = delta.get("content")
                        if text:
                            got = True
                            yield {"text": text}
                        for tc in delta.get("tool_calls") or []:
                            fn = tc.get("function") or {}
                            if tc.get("id") or fn.get("name") or fn.get("arguments"):
                                got = True
                                try:
                                    index = int(tc.get("index") or 0)
                                except (TypeError, ValueError):
                                    index = 0
                                yield {"tool": {"index": index, "id": tc.get("id") or "",
                                                "name": fn.get("name") or "", "arguments": fn.get("arguments") or ""}}
                        if ch.get("finish_reason"):
                            finished = True
    except httpx.TimeoutException:
        raise Failure("too slow", 120)
    except (httpx.HTTPError, ValueError):
        raise Failure("connection failed", 60)
    if not finished:
        raise Failure("reply was cut off", 60)
    if not got:
        raise Failure("empty reply", 60)


def accumulate_tool(calls, d):
    t = calls.setdefault(d["index"], {"id": "", "name": "", "arguments": ""})
    if d["id"]:
        t["id"] = d["id"]
    if d["name"]:
        if not t["name"] or d["name"].startswith(t["name"]):
            t["name"] = d["name"]
        else:
            t["name"] += d["name"]
    t["arguments"] += d["arguments"]


def has_images(messages):
    for m in messages:
        c = m.get("content")
        if isinstance(c, list) and any(isinstance(x, dict) and x.get("type") in ("image_url", "input_image", "image") for x in c):
            return True
    return False


async def route(messages, choice="auto", extra=None, tools=None):
    """Yield events: switch, model, text, reset (discard partial text), done (with content and tool_calls), error."""
    cands = await candidates(choice)
    images = has_images(messages)
    if images:
        cands = [c for c in cands if PROVIDERS[c[0]].get("vision")]
        if not cands:
            vision_ready = any(PROVIDERS[p].get("vision") and (load_keys().get(p) or model_cache.get(p, (0, []))[1])
                               for p in PROVIDERS)
            msg = ("Image attachments need a model that can see images, but none could be reached. Check your connection, "
                   "or add a free Gemini or OpenRouter key in Settings." if vision_ready else
                   "Image attachments need a model that can see images. Add a free Gemini or OpenRouter key in Settings, "
                   "or run a vision model with Ollama.")
            yield {"type": "error", "message": msg}
            return
    tried = 0
    for pid, model in cands:
        key = f"{pid}/{model}"
        if blocked(pid) or blocked(key) or (tools and PROVIDERS[pid].get("no_tools")):
            continue
        tried += 1
        started = False
        content, calls = "", {}
        try:
            async for ev in stream_one(pid, model, messages, extra or {}, tools):
                if not started:
                    started = True
                    yield {"type": "model", "model": key, "provider": PROVIDERS[pid]["name"]}
                if "text" in ev:
                    content += ev["text"]
                    yield {"type": "text", "text": ev["text"]}
                else:
                    accumulate_tool(calls, ev["tool"])
            strikes.pop(key, None)
            strikes.pop(pid, None)
            tool_calls = [{"id": t["id"] or f"call_{int(time.time() * 1000)}_{i}", "type": "function",
                           "function": {"name": t["name"], "arguments": t["arguments"]}}
                          for i, (_, t) in enumerate(sorted(calls.items()))]
            yield {"type": "done", "model": key, "content": content, "tool_calls": tool_calls}
            return
        except Failure as f:
            if f.seconds:
                pause(pid if f.whole_provider else key, f.seconds, f.reason)
            if started:
                yield {"type": "reset"}
            yield {"type": "switch", "model": key, "reason": f.reason}
    usable = [p for p in PROVIDERS if ready(p) and model_cache.get(p, (0, []))[1]
              and not (tools and PROVIDERS[p].get("no_tools"))
              and not (images and not PROVIDERS[p].get("vision"))]
    if not usable:
        msg = ("No model that can use tools is available right now. Add a free key in Settings, or start Ollama."
               if tools else "No models could be reached. Check your internet connection, or start Ollama.")
    elif choice == "local":
        msg = "No local model answered. Check that Ollama is running and has a model installed."
    elif tried:
        msg = "Every available free model failed just now. Try again shortly, or add another free key in Settings."
    else:
        waits = [v[0] for v in cooldown.values() if v[0] > time.time()]
        mins = max(1, round((min(waits) - time.time()) / 60)) if waits else 1
        msg = f"Every free model is resting. The next one is back in about {mins} min. Adding another key or Ollama avoids this."
    yield {"type": "error", "message": msg}


async def read_messages(request):
    body = await request.json()
    messages = body.get("messages")
    if not isinstance(messages, list) or not messages:
        raise HTTPException(400, "messages is required")
    return body, messages


@app.post("/api/chat")
async def chat(request: Request):
    body, messages = await read_messages(request)
    messages = expand_messages(messages, ROOT)

    async def events():
        async for e in route(messages, body.get("model", "auto")):
            if e["type"] == "done":
                e = {"type": "done", "model": e["model"]}
            yield json.dumps(e) + "\n"
    return StreamingResponse(events(), media_type="application/x-ndjson")


# ---- Agent: gives the models tools to read, edit and run things in a workspace ----

MAX_STEPS = 30
SKIP_DIRS = {".git", "node_modules", ".venv", "venv", "__pycache__", ".mypy_cache", ".pytest_cache",
             ".next", "dist", "build", ".idea", ".vscode", ".cache"}
MAX_OUT = 20000
approvals = {}  # id -> Future awaiting the browser's Allow/Deny


class ToolError(Exception):
    pass


def need(args, key):
    v = args.get(key)
    if not isinstance(v, str) or not v.strip():
        raise ToolError(f"{key} is required")
    return v


def as_int(v, default):
    try:
        return int(v)
    except (TypeError, ValueError):
        return default


def clip(s, n=MAX_OUT):
    return s if len(s) <= n else s[:n] + f"\n… (truncated, {len(s)} chars total)"


def in_ws(ws, path):
    p = Path(path).expanduser()
    p = (p if p.is_absolute() else ws / p).resolve()
    if p != ws and ws not in p.parents:
        raise ToolError("path is outside the workspace")
    return p


def rel(ws, p):
    try:
        return p.relative_to(ws).as_posix()
    except ValueError:
        return str(p)


def decode_bytes(b):
    if b"\0" in b[:4096]:
        raise ToolError("binary file")
    for enc in ("utf-8", locale.getpreferredencoding(False)):
        try:
            return b.decode(enc)
        except (UnicodeDecodeError, LookupError):
            pass
    return b.decode("utf-8", "replace")


def tool_read(ws, args):
    p = in_ws(ws, need(args, "path"))
    if not p.exists():
        raise ToolError(f"file not found: {args['path']}")
    if p.is_dir():
        raise ToolError("that is a directory; use list")
    text = decode_bytes(p.read_bytes()[:400000])
    lines = text.splitlines()
    offset = max(1, as_int(args.get("offset"), 1))
    limit = min(2000, max(1, as_int(args.get("limit"), 400)))
    chunk = lines[offset - 1: offset - 1 + limit]
    if not lines:
        return "(empty file)"
    if not chunk:
        return f"(no lines at offset {offset}; file has {len(lines)} lines)"
    body = "\n".join(f"{i:>5}\t{l}" for i, l in enumerate(chunk, offset))
    more = len(lines) - (offset - 1 + len(chunk))
    if more > 0:
        body += f"\n… {more} more lines (use offset and limit)"
    return clip(body)


def tool_write(ws, args):
    p = in_ws(ws, need(args, "path"))
    content = args.get("content")
    if not isinstance(content, str):
        raise ToolError("content must be a string")
    if p.is_dir():
        raise ToolError("that is a directory")
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(content, "utf-8", newline="")
    return f"wrote {len(content.splitlines())} lines to {rel(ws, p)}"


def tool_edit(ws, args):
    p = in_ws(ws, need(args, "path"))
    if not p.is_file():
        raise ToolError(f"file not found: {args['path']}")
    old = args.get("old_string")
    new = args.get("new_string")
    if not isinstance(old, str) or not old:
        raise ToolError("old_string is required")
    if not isinstance(new, str):
        raise ToolError("new_string is required")
    if old == new:
        raise ToolError("old_string and new_string are identical")
    text = p.read_bytes().decode("utf-8", "replace").replace("\r\n", "\n").replace("\r", "\n")
    old = old.replace("\r\n", "\n").replace("\r", "\n")
    new = new.replace("\r\n", "\n").replace("\r", "\n")
    count = text.count(old)
    if not count:
        raise ToolError(f"old_string not found in {rel(ws, p)}")
    if count > 1 and not args.get("replace_all"):
        raise ToolError(f"old_string appears {count} times; add surrounding text or set replace_all to true")
    p.write_text(text.replace(old, new) if args.get("replace_all") else text.replace(old, new, 1), "utf-8", newline="")
    return f"edited {rel(ws, p)}"


def tool_list(ws, args):
    p = in_ws(ws, args.get("path") or ".")
    if not p.exists():
        raise ToolError(f"not found: {args.get('path')}")
    if p.is_file():
        return rel(ws, p)
    entries = []
    for e in sorted(p.iterdir(), key=lambda x: (not x.is_dir(), x.name.lower())):
        if e.name in SKIP_DIRS:
            continue
        entries.append(e.name + ("/" if e.is_dir() else ""))
        if len(entries) >= 500:
            entries.append("…")
            break
    return rel(ws, p) + ":\n" + ("\n".join(entries) or "(empty)")


def tool_glob(ws, args):
    pattern = need(args, "pattern").replace("\\", "/")
    out = []
    for hit in glob.glob(pattern, root_dir=str(ws), recursive=True):
        parts = Path(hit).parts
        if ".." in parts or any(part in SKIP_DIRS for part in parts):
            continue
        p = (ws / hit).resolve()
        if ws != p and ws not in p.parents:
            continue
        out.append(rel(ws, p) + ("/" if p.is_dir() else ""))
    out.sort()
    if len(out) > 300:
        out = out[:300] + [f"… ({len(out)} matches total)"]
    return "\n".join(out) or "(no matches)"


def tool_grep(ws, args):
    pattern = need(args, "pattern")
    try:
        rx = re.compile(pattern)
    except re.error as e:
        raise ToolError(f"bad regex: {e}")
    base = in_ws(ws, args.get("path") or ".")
    if not base.exists():
        raise ToolError(f"not found: {args.get('path')}")
    include = args.get("include") or "*"
    if base.is_file():
        files = [base]
    else:
        files = []
        for root, dirs, names in os.walk(base):
            dirs[:] = sorted(d for d in dirs if d not in SKIP_DIRS)
            for n in sorted(names):
                if fnmatch.fnmatch(n, include):
                    files.append(Path(root) / n)
    rows, size = [], 0
    for f in files:
        try:
            if f.stat().st_size > 1_000_000:
                continue
            text = decode_bytes(f.read_bytes())
        except (OSError, ToolError):
            continue
        for i, line in enumerate(text.splitlines(), 1):
            if rx.search(line):
                row = f"{rel(ws, f)}:{i}: {line[:300]}"
                rows.append(row)
                size += len(row)
                if len(rows) >= 100 or size > 15000:
                    rows.append("… (more matches not shown)")
                    return "\n".join(rows)
    return "\n".join(rows) or "(no matches)"


def tool_bash(ws, args):
    cmd = need(args, "command")
    timeout = max(1, min(600, as_int(args.get("timeout"), 120)))
    try:
        p = subprocess.run(cmd, shell=True, cwd=str(ws), capture_output=True, stdin=subprocess.DEVNULL, timeout=timeout)
    except subprocess.TimeoutExpired:
        return f"Error: timed out after {timeout}s"
    except OSError as e:
        return f"Error: {e}"
    out = decode_bytes(p.stderr) if p.stderr else ""
    out = (decode_bytes(p.stdout) if p.stdout else "") + out
    return clip(f"exit code {p.returncode}\n{out}".rstrip())


TOOL_FUNCS = {"read": tool_read, "write": tool_write, "edit": tool_edit,
              "list": tool_list, "glob": tool_glob, "grep": tool_grep, "bash": tool_bash}
WRITE_TOOLS = {"write", "edit", "bash"}


def _spec(name, desc, props, required):
    return {"type": "function", "function": {"name": name, "description": desc,
            "parameters": {"type": "object", "properties": props, "required": required}}}


TOOLS = [
    _spec("read", "Read a text file from the workspace. Returns numbered lines.",
          {"path": {"type": "string", "description": "File path, relative to the workspace"},
           "offset": {"type": "integer", "description": "First line to read (1-based)"},
           "limit": {"type": "integer", "description": "How many lines (default 400)"}}, ["path"]),
    _spec("write", "Create or overwrite a file with the given content.",
          {"path": {"type": "string"}, "content": {"type": "string"}}, ["path", "content"]),
    _spec("edit", "Replace an exact snippet of text in a file.",
          {"path": {"type": "string"}, "old_string": {"type": "string"}, "new_string": {"type": "string"},
           "replace_all": {"type": "boolean"}}, ["path", "old_string", "new_string"]),
    _spec("list", "List files and folders in a directory (default: workspace root).",
          {"path": {"type": "string"}}, []),
    _spec("glob", "Find files whose path matches a glob pattern, e.g. **/*.py or src/**/*.ts.",
          {"pattern": {"type": "string"}}, ["pattern"]),
    _spec("grep", "Search file contents with a regular expression.",
          {"pattern": {"type": "string"}, "path": {"type": "string", "description": "File or folder to search"},
           "include": {"type": "string", "description": "Only files matching this glob, e.g. *.py"}}, ["pattern"]),
    _spec("bash", "Run a shell command in the workspace and return its exit code and output.",
          {"command": {"type": "string"}, "timeout": {"type": "integer", "description": "Seconds before giving up (default 120)"}},
          ["command"]),
]


def system_prompt(ws):
    shell = "cmd.exe (Windows)" if os.name == "nt" else "/bin/sh"
    return (
        f"You are Free AI, a coding agent working in the folder {ws} on {platform.system()} (shell: {shell}).\n"
        "You act by calling tools; the user sees each call and must approve changes and commands.\n"
        "- Read files before changing them. Use list, glob and grep to find your way around.\n"
        "- Prefer edit for small changes; use write for new files or full rewrites.\n"
        "- Use paths relative to the workspace. Never touch files outside it.\n"
        "- After changing code, run the relevant tests or build commands with bash when useful.\n"
        "- If a tool fails or the user denies it, read the message and adapt.\n"
        "- Keep replies short. Do not paste whole files or describe calls you did not make.\n"
        "- When the task is finished, answer in a few lines."
    )


def clean_messages(items):
    out = []
    for m in items:
        if not isinstance(m, dict):
            continue
        role = m.get("role")
        if role not in ("user", "assistant", "tool"):
            continue
        raw = m.get("content")
        if role == "user" and isinstance(raw, list):
            parts = []
            for part in raw:
                if not isinstance(part, dict):
                    continue
                if part.get("type") == "text" and isinstance(part.get("text"), str):
                    parts.append({"type": "text", "text": part["text"]})
                elif part.get("type") == "image_url" and isinstance(part.get("image_url"), dict) and isinstance(part["image_url"].get("url"), str):
                    parts.append({"type": "image_url", "image_url": {"url": part["image_url"]["url"]}})
            c = {"role": "user", "content": parts or ""}
        else:
            c = {"role": role, "content": raw if isinstance(raw, str) else ""}
        if role == "assistant" and m.get("tool_calls"):
            calls = []
            for t in m["tool_calls"]:
                fn = t.get("function") if isinstance(t, dict) else None
                if isinstance(t, dict) and t.get("id") and isinstance(fn, dict) and fn.get("name"):
                    a = fn.get("arguments")
                    calls.append({"id": t["id"], "type": "function", "function": {
                        "name": fn["name"], "arguments": a if isinstance(a, str) else json.dumps(a or {})}})
            if calls:
                c["tool_calls"] = calls
        if role == "tool":
            c["tool_call_id"] = str(m.get("tool_call_id") or "")
            if m.get("name"):
                c["name"] = str(m["name"])
        out.append(c)
    return out


async def agent_stream(messages, ws, choice, auto):
    history = clean_messages(messages)
    transcript = []
    for _ in range(MAX_STEPS):
        convo = [{"role": "system", "content": system_prompt(ws)}] + history + transcript
        result = err = None
        async for e in route(convo, choice, None, TOOLS):
            if e["type"] == "done":
                result = e
            elif e["type"] == "error":
                err = e
            else:
                yield e
        if err:
            yield {**err, "messages": transcript}
            return
        calls = result["tool_calls"]
        msg = {"role": "assistant", "content": result["content"], "model": result["model"]}
        if calls:
            msg["tool_calls"] = calls
        transcript.append(msg)
        if not calls:
            yield {"type": "done", "model": result["model"], "messages": transcript}
            return
        for call in calls:
            name = call["function"]["name"]
            raw = call["function"]["arguments"] or "{}"
            yield {"type": "tool_start", "id": call["id"], "name": name, "arguments": raw}
            args = None
            output = None
            try:
                args = json.loads(raw)
                if not isinstance(args, dict):
                    raise ValueError("arguments must be a JSON object")
            except (ValueError, json.JSONDecodeError) as e:
                output = f"Error: could not parse arguments: {e}"
            if args is not None and name not in TOOL_FUNCS:
                output = f"Error: unknown tool '{name}'. Available: {', '.join(TOOL_FUNCS)}"
            if args is not None and output is None:
                if name in WRITE_TOOLS and not auto:
                    aid = uuid.uuid4().hex[:12]
                    fut = asyncio.get_running_loop().create_future()
                    approvals[aid] = fut
                    yield {"type": "approval", "id": aid, "call_id": call["id"], "name": name, "arguments": raw}
                    try:
                        allowed = await asyncio.wait_for(fut, 600)
                    except asyncio.TimeoutError:
                        allowed = False
                    finally:
                        approvals.pop(aid, None)
                    if not allowed:
                        output = "The user denied this tool call."
                if output is None:
                    try:
                        output = await asyncio.to_thread(TOOL_FUNCS[name], ws, args)
                    except ToolError as e:
                        output = f"Error: {e}"
                    except Exception as e:
                        output = f"Error: {type(e).__name__}: {e}"
            output = clip(str(output))
            transcript.append({"role": "tool", "tool_call_id": call["id"], "name": name, "content": output})
            yield {"type": "tool_end", "id": call["id"], "name": name, "output": output}
    yield {"type": "error", "message": f"Stopped after {MAX_STEPS} steps without a final answer.", "messages": transcript}


@app.post("/api/agent")
async def agent(request: Request):
    body, messages = await read_messages(request)
    raw_ws = str(body.get("workspace") or "").strip()
    try:
        ws = (Path(raw_ws) if raw_ws else ROOT).expanduser().resolve()
    except OSError:
        raise HTTPException(400, "workspace path is not valid")
    if not ws.is_dir():
        raise HTTPException(400, f"workspace folder not found: {ws}")
    messages = expand_messages(messages, ws)
    choice, auto = body.get("model", "auto"), bool(body.get("auto"))

    async def events():
        async for e in agent_stream(messages, ws, choice, auto):
            yield json.dumps(e) + "\n"
    return StreamingResponse(events(), media_type="application/x-ndjson")


@app.post("/api/approve")
async def approve(request: Request):
    body = await request.json()
    fut = approvals.get(body.get("id"))
    if not fut or fut.done():
        raise HTTPException(404, "that request is no longer pending")
    fut.set_result(bool(body.get("allow")))
    return {"ok": True}


# ---- File attachments: saved to <base>/uploads, text extracted so every model can use them ----

IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp", ".heic", ".heif"}
DOC_EXTS = {".pdf", ".docx", ".xlsx", ".xlsm", ".pptx"}
RESERVED_NAMES = {"CON", "PRN", "AUX", "NUL", *(f"COM{i}" for i in range(1, 10)), *(f"LPT{i}" for i in range(1, 10))}


def safe_upload_name(name):
    name = Path(str(name).replace("\\", "/")).name.strip()
    name = re.sub(r'[\x00-\x1f<>:"/\\|?*]+', "_", name).strip(" .") or "file"
    if name.split(".")[0].upper() in RESERVED_NAMES:
        name = "_" + name
    return name[:120]


def unique_path(folder, name):
    folder.mkdir(parents=True, exist_ok=True)
    p, stem, n = folder / name, Path(name).stem, 1
    while p.exists():
        p = folder / f"{stem}-{n}{Path(name).suffix}"
        n += 1
    return p


def kind_of(p):
    ext = p.suffix.lower()
    if ext in IMAGE_EXTS:
        return "image"
    if ext in DOC_EXTS:
        return "doc"
    with open(p, "rb") as f:
        return "text" if b"\0" not in f.read(4096) else "other"


def extract_pdf(p):
    try:
        from pypdf import PdfReader
    except ImportError:
        return "(reading PDFs needs: pip install pypdf)"
    reader = PdfReader(str(p))
    parts, size = [], 0
    for page in reader.pages[:60]:
        t = page.extract_text() or ""
        parts.append(t)
        size += len(t)
        if size > MAX_ATTACH_CHARS * 2:
            break
    return "\n".join(parts).strip()


def extract_docx(p):
    try:
        import docx
    except ImportError:
        return "(reading DOCX needs: pip install python-docx)"
    d = docx.Document(str(p))
    parts = [x.text for x in d.paragraphs if x.text.strip()]
    for tbl in d.tables:
        for row in tbl.rows:
            parts.append(" | ".join(c.text.strip() for c in row.cells))
    return "\n".join(parts)


def extract_xlsx(p):
    try:
        import openpyxl
    except ImportError:
        return "(reading XLSX needs: pip install openpyxl)"
    wb = openpyxl.load_workbook(str(p), read_only=True, data_only=True)
    parts, size = [], 0
    try:
        for ws in wb.worksheets[:10]:
            parts.append(f"Sheet: {ws.title}")
            for i, row in enumerate(ws.iter_rows(values_only=True)):
                line = "\t".join("" if v is None else str(v) for v in row).rstrip()
                if line:
                    parts.append(line)
                    size += len(line)
                if i >= 2000 or size > MAX_ATTACH_CHARS * 2:
                    break
    finally:
        wb.close()
    return "\n".join(parts)


def extract_pptx(p):
    try:
        from pptx import Presentation
    except ImportError:
        return "(reading PPTX needs: pip install python-pptx)"
    prs = Presentation(str(p))
    parts = []
    for slide in prs.slides:
        for shape in slide.shapes:
            if getattr(shape, "has_text_frame", False) and shape.text_frame.text.strip():
                parts.append(shape.text_frame.text)
    return "\n".join(parts)


def read_attachment(p):
    """Return (kind, text). kind: image, text, doc, other, error. text is None when unreadable."""
    kind = kind_of(p)
    if kind == "text":
        try:
            return "text", decode_bytes(p.read_bytes()[:1_000_000])
        except ToolError:
            return "other", None
    if kind != "doc":
        return kind, None
    ext = p.suffix.lower()
    try:
        if ext == ".pdf":
            return "doc", extract_pdf(p)
        if ext == ".docx":
            return "doc", extract_docx(p)
        if ext in (".xlsx", ".xlsm"):
            return "doc", extract_xlsx(p)
        if ext == ".pptx":
            return "doc", extract_pptx(p)
    except Exception as e:
        return "error", f"{type(e).__name__}: {e}"
    return "other", None


def expand_messages(messages, base):
    """Turn our {attachments: [...]} user messages into plain or multimodal messages for the models."""
    base = Path(base).expanduser().resolve()
    up = (base / "uploads").resolve()
    out = []
    for m in messages:
        if not isinstance(m, dict):
            continue
        if m.get("role") == "user" and isinstance(m.get("attachments"), list) and m["attachments"]:
            text = m.get("content") if isinstance(m.get("content"), str) else ""
            blocks, images = [], []
            for a in m["attachments"]:
                if not isinstance(a, dict):
                    continue
                name = str(a.get("name") or "file")[:200]
                relp = str(a.get("path") or "")
                try:
                    p = (base / relp).resolve()
                    if up not in p.parents or not p.is_file():
                        raise ToolError("missing")
                except (OSError, ToolError):
                    blocks.append(f"[Attached file not found: {name}]")
                    continue
                kind, value = read_attachment(p)
                if kind == "image":
                    images.append(p)
                    blocks.append(f"[Attached image: {name} (saved at {relp})]")
                elif kind == "error":
                    blocks.append(f"[Could not read attached file {name}: {value}]")
                elif value is None or not value.strip():
                    blocks.append(f"[Attached file {name} (saved at {relp}) has no readable text.]")
                else:
                    blocks.append(f"--- Attached file: {name} (saved at {relp}) ---\n"
                                  f"{clip(value, MAX_ATTACH_CHARS)}\n--- End of {name} ---")
            full = text
            if blocks:
                full = ((text + "\n\n") if text.strip() else "") + "\n\n".join(blocks)
            if images:
                content = [{"type": "text", "text": full}]
                for p in images:
                    try:
                        b64 = base64.b64encode(p.read_bytes()).decode("ascii")
                    except OSError:
                        continue
                    mime = mimetypes.guess_type(p.name)[0] or "image/png"
                    content.append({"type": "image_url", "image_url": {"url": f"data:{mime};base64,{b64}"}})
                out.append({"role": "user", "content": content})
            else:
                out.append({"role": "user", "content": full})
        else:
            out.append(m)
    return out


@app.post("/api/upload")
async def upload(request: Request):
    body = await request.json()
    raw = body.get("data")
    if not isinstance(raw, str):
        raise HTTPException(400, "data is required")
    if raw.startswith("data:"):
        raw = raw.split(",", 1)[-1]
    try:
        data = base64.b64decode(raw, validate=True)
    except (ValueError, TypeError):
        raise HTTPException(400, "bad file data")
    if len(data) > UPLOAD_MAX:
        raise HTTPException(400, f"file is too big (max {UPLOAD_MAX // (1024 * 1024)} MB)")
    raw_ws = str(body.get("workspace") or "").strip()
    try:
        base = (Path(raw_ws) if raw_ws else ROOT).expanduser().resolve()
    except OSError:
        raise HTTPException(400, "workspace path is not valid")
    if not base.is_dir():
        raise HTTPException(400, f"workspace folder not found: {base}")
    name = safe_upload_name(body.get("name") or "file")
    p = unique_path(base / "uploads", name)
    p.write_bytes(data)
    return {"ok": True, "name": name, "path": p.relative_to(base).as_posix(), "size": len(data), "kind": kind_of(p)}


@app.get("/api/info")
async def info(request: Request):
    host = request.headers.get("host", "")
    if not host_ok(host):
        scheme = request.headers.get("x-forwarded-proto", "").split(",")[0].strip() or request.url.scheme
        return {"port": PORT, "urls": [f"{scheme}://{host}"], "public": True}
    return {"port": PORT, "urls": [f"http://{ip}:{PORT}" for ip in lan_ips()], "public": False}


@app.get("/api/status")
async def status():
    out = []
    for pid, p in PROVIDERS.items():
        models = await list_models(pid) if ready(pid) else []
        rest = blocked(pid)
        out.append({
            "id": pid, "name": p["name"], "signup": p["signup"], "local": bool(p.get("local")), "keyless": bool(p.get("keyless")),
            "has_key": bool(load_keys().get(pid)), "problem": rest[1] if rest else None,
            "models": [{"id": f"{pid}/{m}", "resting": bool(rest or blocked(f"{pid}/{m}"))} for m in models]})
    return out


@app.post("/api/keys")
async def save_key(request: Request):
    body = await request.json()
    pid, key = body.get("provider"), str(body.get("key", "")).strip()
    if pid not in PROVIDERS or PROVIDERS[pid].get("local") or PROVIDERS[pid].get("keyless"):
        raise HTTPException(400, "unknown provider")
    if not key.isascii() or re.search(r"\s", key):
        raise HTTPException(400, "that does not look like an API key")
    keys = load_keys()
    if key:
        keys[pid] = key
    else:
        keys.pop(pid, None)
    KEYS_FILE.write_text(json.dumps(keys, indent=2), "utf-8")
    model_cache.pop(pid, None)
    for d in (cooldown, strikes):
        for k in [k for k in d if k == pid or k.startswith(pid + "/")]:
            del d[k]
    return {"ok": True}


# OpenAI-compatible endpoint, so other tools can use the same switching.
@app.get("/v1/models")
async def v1_models():
    ids = ["auto", "local"] + [f"{p}/{m}" for p, m in await candidates("auto")]
    return {"object": "list", "data": [{"id": i, "object": "model", "owned_by": "free-ai"} for i in ids]}


@app.post("/v1/chat/completions")
async def v1_chat(request: Request):
    body, messages = await read_messages(request)
    keep = ("temperature", "top_p", "max_tokens", "stop", "response_format", "tool_choice")
    extra = {k: body[k] for k in keep if k in body}
    text, calls, used, error = [], None, None, None
    async for e in route(messages, body.get("model", "auto"), extra, body.get("tools") or None):
        if e["type"] == "text":
            text.append(e["text"])
        elif e["type"] == "reset":
            text.clear()
        elif e["type"] == "done":
            used, calls = e["model"], e["tool_calls"]
        elif e["type"] == "error":
            error = e["message"]
    if error:
        return JSONResponse({"error": {"message": error, "type": "unavailable"}}, 503)
    base = {"id": f"chatcmpl-{time.time_ns()}", "created": int(time.time()), "model": used}
    content = "".join(text)
    message = {"role": "assistant", "content": content or (None if calls else "")}
    if calls:
        message["tool_calls"] = calls
    finish = "tool_calls" if calls else "stop"
    if not body.get("stream"):
        return {**base, "object": "chat.completion", "choices": [
            {"index": 0, "message": message, "finish_reason": finish}]}

    def sse():  # sent after the full reply is in, so a mid-reply switch never shows up as garbled text
        delta = {"role": "assistant"}
        if content:
            delta["content"] = content
        if calls:
            delta["tool_calls"] = [{"index": i, **c} for i, c in enumerate(calls)]
        for d, end in ((delta, None), ({}, finish)):
            yield "data: " + json.dumps({**base, "object": "chat.completion.chunk", "choices": [
                {"index": 0, "delta": d, "finish_reason": end}]}) + "\n\n"
        yield "data: [DONE]\n\n"
    return StreamingResponse(sse(), media_type="text/event-stream")


@app.get("/")
async def index(request: Request):
    if not authed(request):
        return HTMLResponse(LOGIN_HTML)
    return FileResponse(ROOT / "static" / "index.html")


if __name__ == "__main__":
    url = f"http://127.0.0.1:{PORT}"
    print(f"Free AI is running at {url}  (close this window to stop it)")
    if PASSWORD:
        print("Password protection is ON: log in with your FREE_AI_PASSWORD.")
    on_server = bool(os.environ.get("RENDER") or os.environ.get("FREE_AI_CLOUD"))
    if HOST in ("0.0.0.0", "::") and not on_server:
        for ip in lan_ips():
            print(f"On your phone (same Wi-Fi): http://{ip}:{PORT}")
    if not os.environ.get("FREE_AI_NO_BROWSER") and not on_server:
        threading.Timer(1.5, webbrowser.open, [url]).start()
    uvicorn.run(app, host=HOST, port=PORT, log_level="warning")
