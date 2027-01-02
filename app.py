"""Free AI: one chat that moves between free models automatically."""
import asyncio
import base64
import fnmatch
import glob
import hashlib
import json
import locale
import mimetypes
import os
import platform
import re
import secrets
import shutil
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
DATA_DIR = Path(os.environ.get("FREE_AI_DATA", ROOT / "data"))
USERS_FILE = DATA_DIR / "users.json"
SESSIONS_FILE = DATA_DIR / "sessions.json"
PORT = int(os.environ.get("FREE_AI_PORT") or os.environ.get("PORT") or "8766")
HOST = os.environ.get("FREE_AI_HOST", "0.0.0.0")  # listens on the local network so phones on the same Wi-Fi can connect
DEFAULT_LIMIT = int(os.environ.get("FREE_AI_DEFAULT_LIMIT", "0"))  # new users' daily request quota (0 = unlimited)
SESSION_DAYS = 30
SIGNUP_OPEN = os.environ.get("FREE_AI_SIGNUP", "1") != "0"  # let people create their own accounts from the login page
USERNAME_RE = re.compile(r"^[a-z0-9][a-z0-9_.-]{1,31}$")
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
    "sambanova": {"name": "SambaNova", "base": "https://api.sambanova.ai/v1",
                  "signup": "https://cloud.sambanova.ai/apis",
                  "prefer": [r"GLM", r"gpt-oss", r"MiniMax", r"gemma"]},
    "nvidia": {"name": "NVIDIA NIM", "base": "https://integrate.api.nvidia.com/v1",
               "signup": "https://build.nvidia.com/explore/discover",
               "only": r"nemotron-3|qwen|kimi|glm|gemma|minimax|deepseek|step-5|inkling|laguna",
               "prefer": [r"nemotron-3-ultra", r"deepseek", r"glm", r"qwen", r"kimi", r"nemotron-3\.5-(lightning|super)", r"minimax", r"gemma-4"]},
    "huggingface": {"name": "Hugging Face", "base": "https://router.huggingface.co/v1",
                    "signup": "https://huggingface.co/settings/tokens",
                    "prefer": [r"DeepSeek-V4", r"Kimi-K3", r"Qwen4", r"GLM-5", r"GLM-4\.7", r"gpt-oss-120b", r"gemma-4", r"Llama-3\.3"]},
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
                      r"transcri|voxtral|safety|toolcall|robotics|veo|imagen|lyria|computer-use|realtime|"
                      r"detector|rerank|gliner|nvclip|calibration|riva|decider|retriev", re.I)

app = FastAPI()
model_cache = {}   # provider -> (fetched_at, [ids])
cooldown = {}      # default (no-user) state: "provider" or "provider/model" -> (until, reason)
strikes = {}       # default state: same keys -> consecutive rate limits
user_states = {}   # username -> {"cooldown": {...}, "strikes": {...}}


class Failure(Exception):
    def __init__(self, reason, seconds=0, whole_provider=False, shared=False):
        super().__init__(reason)
        self.reason, self.seconds, self.whole_provider, self.shared = reason, seconds, whole_provider, shared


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


AUTH_HTML = """<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="theme-color" content="#161a19" media="(prefers-color-scheme:dark)"><meta name="theme-color" content="#f7f8f7" media="(prefers-color-scheme:light)">
<title>Free AI</title><style>
:root{color-scheme:light dark;--bg:light-dark(#f7f8f7,#161a19);--panel:light-dark(#fff,#1f2523);--ink:light-dark(#1b2421,#e6ecea);--soft:light-dark(#5b6864,#9aa8a3);--line:light-dark(#dbe1de,#323b38);--accent:light-dark(#0b6b57,#5cc9ad);--on:light-dark(#fff,#0c1f1a);--bad:light-dark(#a8321f,#f0937f)}
*{box-sizing:border-box}body{margin:0;min-height:100dvh;display:grid;place-items:center;background:var(--bg);color:var(--ink);font:16px/1.5 "Segoe UI",system-ui,sans-serif;padding:20px}
form{background:var(--panel);border:1px solid var(--line);border-radius:14px;padding:26px;width:min(380px,100%);display:flex;flex-direction:column;gap:12px}
h1{margin:0;font-size:22px}p{margin:0;color:var(--soft);font-size:14px}
input{font:inherit;padding:10px 12px;border-radius:8px;border:1px solid var(--line);background:var(--bg);color:var(--ink);width:100%}
button{font:inherit;padding:10px 12px;border-radius:8px;border:1px solid var(--accent);background:var(--accent);color:var(--on);cursor:pointer}
button:disabled{opacity:.6}#err{color:var(--bad);font-size:14px;min-height:1.2em}
a.alt{color:var(--accent);font-size:14px;text-align:center;text-decoration:none}a.alt:hover{text-decoration:underline}
</style></head><body><form id="f"><h1 id="h">Free AI</h1><p id="p"></p>
<input id="user" autocomplete="username" placeholder="Username" autofocus autocapitalize="none" spellcheck="false" aria-label="Username">
<input id="pw" type="password" autocomplete="current-password" placeholder="Password" aria-label="Password">
<input id="pw2" type="password" autocomplete="new-password" placeholder="Confirm password" aria-label="Confirm password" hidden>
<button id="b" type="submit">Log in</button><div id="err" role="alert"></div><a id="alt" class="alt" hidden></a></form>
<script>
const MODE="__MODE__",f=document.getElementById('f'),u=document.getElementById('user'),pw=document.getElementById('pw'),pw2=document.getElementById('pw2'),b=document.getElementById('b'),err=document.getElementById('err'),alt=document.getElementById('alt');
if(MODE==='setup'){document.getElementById('h').textContent='Set up Free AI';document.getElementById('p').textContent='No accounts exist yet. Create the admin account; you can add other people later in Settings.';pw2.hidden=false;pw.autocomplete='new-password';b.textContent='Create admin account'}
else if(MODE==='signup'){document.getElementById('h').textContent='Create your account';document.getElementById('p').textContent='Pick a username and password. You get your own private chats, files and daily quota.';pw2.hidden=false;pw.autocomplete='new-password';pw.placeholder='Password (8+ characters)';b.textContent='Create account';alt.href='/login';alt.textContent='Already have an account? Log in';alt.hidden=false}
else{document.getElementById('p').textContent='Log in to your account.';alt.href='/signup';alt.textContent='New here? Create an account';alt.hidden=false}
f.onsubmit=async e=>{e.preventDefault();err.textContent='';if(!u.value.trim()||!pw.value)return;if(MODE!=='login'&&pw.value!==pw2.value){err.textContent='Passwords do not match';return}
 b.disabled=true;try{const r=await fetch(MODE==='setup'?'/api/setup':MODE==='signup'?'/api/register':'/api/login',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({username:u.value.trim(),password:pw.value})});
 if(r.ok){location.reload();return}let m='Something went wrong';try{m=(await r.json()).detail||m}catch{}if(Array.isArray(m))m=m[0].msg||'Invalid input';err.textContent=m}
 catch{err.textContent='Could not reach the server. Is it still running?'}b.disabled=false;pw.select()};
</script></body></html>"""


def auth_page(mode):
    return HTMLResponse(AUTH_HTML.replace("__MODE__", mode))


SESSION_COOKIE = "freeai_session"
DATA_LOCK = threading.RLock()
USAGE_LOCK = threading.RLock()
login_fails = {}  # ip -> (failed attempts, window start)
signup_ips = {}  # ip -> (accounts created, window start)


def load_json(path, default):
    try:
        return json.loads(Path(path).read_text("utf-8"))
    except (OSError, ValueError):
        return default


def save_json(path, obj):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(obj, indent=2), "utf-8")
    os.replace(tmp, path)


def load_users():
    with DATA_LOCK:
        data = load_json(USERS_FILE, {})
        return data if isinstance(data, dict) else {}


def save_users(users):
    with DATA_LOCK:
        save_json(USERS_FILE, users)


_loaded_sessions = load_json(SESSIONS_FILE, {})
SESSIONS = _loaded_sessions if isinstance(_loaded_sessions, dict) else {}


def save_sessions():
    with DATA_LOCK:
        save_json(SESSIONS_FILE, SESSIONS)


def clean_username(name):
    return str(name or "").strip().lower()


def valid_username(name):
    name = clean_username(name)
    if not USERNAME_RE.fullmatch(name):
        raise HTTPException(400, "Username must be 2-32 characters: letters, numbers, dot, dash or underscore.")
    return name


def valid_password(password):
    if not isinstance(password, str) or len(password) < 8:
        raise HTTPException(400, "Password must be at least 8 characters.")
    if len(password) > 200:
        raise HTTPException(400, "Password is too long.")
    return password


def parse_limit(value):
    try:
        n = int(value)
    except (TypeError, ValueError):
        raise HTTPException(400, "Daily limit must be a whole number (0 = unlimited).")
    if n < 0 or n > 100000:
        raise HTTPException(400, "Daily limit must be between 0 and 100000.")
    return n


def hash_password(password, salt=None):
    salt = salt or secrets.token_bytes(16)
    return salt.hex(), hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, 120_000).hex()


def check_password(user, password):
    try:
        salt, expect = bytes.fromhex(user["salt"]), user["hash"]
    except (KeyError, ValueError, TypeError):
        return False
    got = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, 120_000).hex()
    return secrets.compare_digest(got, expect)


def new_user_record(name, password, role="user", limit=0):
    salt, digest = hash_password(password)
    return {"name": name, "role": role, "salt": salt, "hash": digest, "daily_limit": limit,
            "api_token": secrets.token_urlsafe(24), "created": time.time()}


def user_dir(name):
    return DATA_DIR / "users" / name


def workspace_for(name):
    ws = user_dir(name) / "workspace"
    ws.mkdir(parents=True, exist_ok=True)
    return ws


def new_session(name):
    token = secrets.token_urlsafe(32)
    now = time.time()
    SESSIONS[token] = {"user": name, "exp": now + SESSION_DAYS * 86400}
    for t in [t for t, s in SESSIONS.items() if s.get("exp", 0) < now]:
        SESSIONS.pop(t, None)
    save_sessions()
    return token


def login_response(name, request):
    token = new_session(name)
    secure = request.url.scheme == "https" or request.headers.get("x-forwarded-proto", "").split(",")[0].strip() == "https"
    resp = JSONResponse({"ok": True, "username": name})
    resp.set_cookie(SESSION_COOKIE, token, max_age=SESSION_DAYS * 86400, httponly=True, samesite="lax", secure=secure, path="/")
    return resp


def user_by_credentials(username, password):
    name = clean_username(username)
    user = load_users().get(name)
    if user and check_password(user, str(password or "")):
        return name
    return None


def user_by_token(token):
    if not token:
        return None
    for name, u in load_users().items():
        t = str(u.get("api_token") or "")
        if t and secrets.compare_digest(token.encode(), t.encode()):
            return name
    return None


def current_user(request):
    token = request.cookies.get(SESSION_COOKIE, "")
    if token:
        sess = SESSIONS.get(token)
        if sess and sess.get("exp", 0) > time.time():
            name = sess.get("user")
            if name in load_users():
                return name
        elif sess:
            SESSIONS.pop(token, None)
    scheme, _, value = request.headers.get("authorization", "").partition(" ")
    if scheme.lower() == "bearer":
        return user_by_token(value.strip())
    if scheme.lower() == "basic":
        try:
            decoded = base64.b64decode(value.strip()).decode("utf-8")
        except (ValueError, UnicodeDecodeError):
            return None
        if ":" in decoded:
            name, _, pw = decoded.partition(":")
            return user_by_credentials(name, pw)
    return None


def require_admin(request):
    name = request.state.user
    user = load_users().get(name, {})
    if user.get("role") != "admin":
        raise HTTPException(403, "Admin only.")
    return name


def load_usage(name):
    data = load_json(user_dir(name) / "usage.json", {})
    if not isinstance(data, dict) or data.get("date") != time.strftime("%Y-%m-%d"):
        data = {"date": time.strftime("%Y-%m-%d"), "used": 0, "total": int(data.get("total", 0)) if isinstance(data, dict) else 0}
    return data


def use_quota(name):
    """Count one request against the user's daily quota; error when it is used up."""
    with USAGE_LOCK:
        user = load_users().get(name)
        if not user:
            raise HTTPException(401, "login required")
        limit = int(user.get("daily_limit") or 0)
        usage = load_usage(name)
        if limit and usage["used"] >= limit:
            raise HTTPException(429, f"Daily limit reached ({limit} requests per day). Try again tomorrow or ask the admin.")
        usage["used"] += 1
        usage["total"] = int(usage.get("total", 0)) + 1
        save_json(user_dir(name) / "usage.json", usage)
        return usage, limit


def same_origin(origin, host):
    try:
        u = urlsplit(origin.strip().lower())
    except ValueError:
        return False
    return u.scheme in ("http", "https") and bool(u.netloc) and u.netloc == host.strip().lower()


OPEN_PATHS = {"/", "/login", "/signup", "/api/login", "/api/register", "/api/setup", "/favicon.ico"}


@app.middleware("http")
async def gate(request: Request, call_next):
    """Every account sees only its own data; cross-site browser requests are refused."""
    host = request.headers.get("host", "")
    origin = request.headers.get("origin")
    if origin and not (origin_ok(origin) or same_origin(origin, host)):
        return JSONResponse({"error": "cross-site request blocked"}, 403)
    if request.url.path in OPEN_PATHS:
        return await call_next(request)
    user = current_user(request)
    if not user:
        return JSONResponse({"error": "login required"}, 401)
    request.state.user = user
    return await call_next(request)


@app.post("/api/setup")
async def setup(request: Request):
    if load_users():
        raise HTTPException(400, "Free AI is already set up. Please log in.")
    body = await request.json()
    name = valid_username(body.get("username"))
    pw = valid_password(body.get("password"))
    users = load_users()
    if users:
        raise HTTPException(400, "Free AI is already set up. Please log in.")
    users[name] = new_user_record(name, pw, role="admin", limit=0)
    save_users(users)
    workspace_for(name)
    return login_response(name, request)


@app.post("/api/login")
async def login(request: Request):
    ip = request.client.host if request.client else "?"
    now = time.time()
    count, since = login_fails.get(ip, (0, now))
    if now - since > 300:
        count, since = 0, now
    if count >= 20:
        raise HTTPException(429, "Too many attempts. Try again in a few minutes.")
    body = await request.json()
    name = user_by_credentials(body.get("username"), body.get("password"))
    if not name:
        login_fails[ip] = (count + 1, since)
        await asyncio.sleep(0.5)
        raise HTTPException(401, "Wrong username or password.")
    login_fails.pop(ip, None)
    return login_response(name, request)


@app.post("/api/register")
async def register(request: Request):
    if not load_users():
        raise HTTPException(400, "Free AI is not set up yet.")
    if not SIGNUP_OPEN:
        raise HTTPException(403, "New accounts are closed. Ask the admin to create one for you.")
    ip = request.client.host if request.client else "?"
    now = time.time()
    count, since = signup_ips.get(ip, (0, now))
    if now - since > 3600:
        count, since = 0, now
    if count >= 20:
        raise HTTPException(429, "Too many accounts created from this address. Try again later.")
    body = await request.json()
    name = valid_username(body.get("username"))
    pw = valid_password(body.get("password"))
    with DATA_LOCK:
        users = load_users()
        if name in users:
            raise HTTPException(400, "That username is already taken.")
        users[name] = new_user_record(name, pw, role="user", limit=DEFAULT_LIMIT)
        save_users(users)
    signup_ips[ip] = (count + 1, since)
    workspace_for(name)
    return login_response(name, request)


@app.get("/login")
async def login_page(request: Request):
    if not load_users():
        return auth_page("setup")
    if current_user(request):
        return FileResponse(ROOT / "static" / "index.html")
    return auth_page("login")


@app.get("/signup")
async def signup_page(request: Request):
    if not load_users():
        return auth_page("setup")
    if not SIGNUP_OPEN or current_user(request):
        return auth_page("login")
    return auth_page("signup")


@app.post("/api/logout")
async def logout(request: Request):
    token = request.cookies.get(SESSION_COOKIE, "")
    if token:
        SESSIONS.pop(token, None)
        save_sessions()
    resp = JSONResponse({"ok": True})
    resp.delete_cookie(SESSION_COOKIE, path="/")
    return resp


@app.get("/api/me")
async def me(request: Request):
    name = request.state.user
    user = load_users().get(name, {})
    usage = load_usage(name)
    return {"username": name, "role": user.get("role", "user"), "daily_limit": int(user.get("daily_limit") or 0),
            "used_today": usage["used"], "api_token": user.get("api_token", "")}


@app.post("/api/me/password")
async def change_password(request: Request):
    name = request.state.user
    body = await request.json()
    current = str(body.get("current") or "")
    new = valid_password(body.get("password"))
    with DATA_LOCK:
        users = load_users()
        user = users.get(name)
        if not user or not check_password(user, current):
            raise HTTPException(400, "Current password is wrong.")
        salt, digest = hash_password(new)
        user["salt"], user["hash"] = salt, digest
        save_users(users)
        caller = request.cookies.get(SESSION_COOKIE, "")
        for t in [t for t, s in SESSIONS.items() if s.get("user") == name and t != caller]:
            SESSIONS.pop(t, None)
        save_sessions()
    return {"ok": True}


def public_user(name, user):
    return {"username": name, "role": user.get("role", "user"), "daily_limit": int(user.get("daily_limit") or 0),
            "used_today": load_usage(name)["used"], "api_token": user.get("api_token", "")}


@app.get("/api/users")
async def list_users(request: Request):
    require_admin(request)
    users = load_users()
    return {"users": [public_user(n, users[n]) for n in sorted(users)]}


@app.post("/api/users")
async def create_user(request: Request):
    require_admin(request)
    body = await request.json()
    name = valid_username(body.get("username"))
    pw = valid_password(body.get("password"))
    limit = parse_limit(body.get("daily_limit", DEFAULT_LIMIT))
    with DATA_LOCK:
        users = load_users()
        if name in users:
            raise HTTPException(400, "That username is already taken.")
        users[name] = new_user_record(name, pw, role="user", limit=limit)
        save_users(users)
    workspace_for(name)
    return {"ok": True, "user": public_user(name, users[name])}


@app.patch("/api/users/{username}")
async def update_user(username: str, request: Request):
    require_admin(request)
    target = clean_username(username)
    body = await request.json()
    with DATA_LOCK:
        users = load_users()
        user = users.get(target)
        if not user:
            raise HTTPException(404, "User not found.")
        if "daily_limit" in body:
            user["daily_limit"] = parse_limit(body.get("daily_limit"))
        if body.get("password"):
            user["salt"], user["hash"] = hash_password(valid_password(body.get("password")))
            caller = request.cookies.get(SESSION_COOKIE, "")
            for t in [t for t, s in SESSIONS.items() if s.get("user") == target and t != caller]:
                SESSIONS.pop(t, None)
            save_sessions()
        save_users(users)
        result = public_user(target, user)
    return {"ok": True, "user": result}


@app.delete("/api/users/{username}")
async def delete_user(username: str, request: Request):
    admin = require_admin(request)
    target = clean_username(username)
    if target == admin:
        raise HTTPException(400, "You cannot delete your own account.")
    with DATA_LOCK:
        users = load_users()
        if target not in users:
            raise HTTPException(404, "User not found.")
        users.pop(target)
        save_users(users)
        for t in [t for t, s in SESSIONS.items() if s.get("user") == target]:
            SESSIONS.pop(t, None)
        save_sessions()
    user_states.pop(target, None)
    shutil.rmtree(user_dir(target), ignore_errors=True)
    return {"ok": True}


CHAT_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
MAX_CHATS = 200


def load_chats(name):
    data = load_json(user_dir(name) / "chats.json", [])
    return data if isinstance(data, list) else []


@app.get("/api/chats")
async def get_chats(request: Request):
    return {"chats": load_chats(request.state.user)}


@app.put("/api/chats/{cid}")
async def put_chat(cid: str, request: Request):
    if not CHAT_ID_RE.fullmatch(cid):
        raise HTTPException(400, "bad chat id")
    body = await request.json()
    raw = body.get("messages")
    if not isinstance(raw, list):
        raise HTTPException(400, "messages must be a list")
    msgs = [m for m in raw if isinstance(m, dict)][-5000:]
    if len(json.dumps(msgs)) > 20_000_000:
        raise HTTPException(413, "chat is too large to save")
    chat = {"id": cid, "title": str(body.get("title") or "New chat")[:120], "agent": bool(body.get("agent")),
            "messages": msgs, "updated": time.time()}
    name = request.state.user
    with DATA_LOCK:
        chats = [c for c in load_chats(name) if isinstance(c, dict) and c.get("id") != cid]
        chats.insert(0, chat)
        save_json(user_dir(name) / "chats.json", chats[:MAX_CHATS])
    return {"ok": True}


@app.delete("/api/chats/{cid}")
async def delete_chat(cid: str, request: Request):
    name = request.state.user
    with DATA_LOCK:
        chats = [c for c in load_chats(name) if isinstance(c, dict) and c.get("id") != cid]
        save_json(user_dir(name) / "chats.json", chats)
    return {"ok": True}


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


def state_for(user=None):
    """Each account gets its own cooldown/strike counters; None is the shared default."""
    if user is None:
        return {"cooldown": cooldown, "strikes": strikes}
    return user_states.setdefault(user, {"cooldown": {}, "strikes": {}})


def blocked(key, user=None):
    now = time.time()
    states = [state_for(None)] if user is None else [state_for(user), state_for(None)]
    for st in states:
        until, reason = st["cooldown"].get(key, (0, ""))
        if until > now:
            return (until, reason)
    return None


def pause(key, seconds, reason, user=None, shared=False):
    for t in ([None] if (shared or user is None) else [user]):
        state_for(t)["cooldown"][key] = (time.time() + seconds, reason)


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


def retry_seconds(resp, key, user=None):
    value = resp.headers.get("retry-after", "")
    if re.fullmatch(r"\d+(\.\d+)?", value):
        return max(1.0, float(value))
    reset = resp.headers.get("x-ratelimit-reset", "")
    if re.fullmatch(r"\d{13}", reset):
        return max(1.0, int(reset) / 1000 - time.time())
    st = state_for(user)["strikes"]
    st[key] = st.get(key, 0) + 1
    return min(3600, 60 * 4 ** (st[key] - 1))


def classify(pid, model, resp, body, user=None):
    code = resp.status_code
    if code == 429:
        whole = "free-models-per" in body  # OpenRouter's limit is shared by all its free models
        return Failure("rate limit reached", retry_seconds(resp, pid if whole else f"{pid}/{model}", user), whole)
    if code == 401 or re.search(r"API key not valid|valid API key", body):
        return Failure("API key rejected", 600, True, shared=True)
    if code in (402, 403, 404):
        return Failure(f"not available on this account ({code})", 3600, shared=True)
    if code in (400, 413, 422):
        return Failure(f"could not handle this request ({code})")
    return Failure(f"provider error ({code})", 60)


async def stream_one(pid, model, messages, extra, tools=None, user=None):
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
                    raise classify(pid, model, r, (await r.aread()).decode("utf-8", "replace"), user)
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


async def route(messages, choice="auto", extra=None, tools=None, user=None):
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
        if blocked(pid, user) or blocked(key, user) or (tools and PROVIDERS[pid].get("no_tools")):
            continue
        tried += 1
        started = False
        content, calls = "", {}
        try:
            async for ev in stream_one(pid, model, messages, extra or {}, tools, user):
                if not started:
                    started = True
                    yield {"type": "model", "model": key, "provider": PROVIDERS[pid]["name"]}
                if "text" in ev:
                    content += ev["text"]
                    yield {"type": "text", "text": ev["text"]}
                else:
                    accumulate_tool(calls, ev["tool"])
            st = state_for(user)["strikes"]
            st.pop(key, None)
            st.pop(pid, None)
            tool_calls = [{"id": t["id"] or f"call_{int(time.time() * 1000)}_{i}", "type": "function",
                           "function": {"name": t["name"], "arguments": t["arguments"]}}
                          for i, (_, t) in enumerate(sorted(calls.items()))]
            yield {"type": "done", "model": key, "content": content, "tool_calls": tool_calls}
            return
        except Failure as f:
            if f.seconds:
                pause(pid if f.whole_provider else key, f.seconds, f.reason, user=user, shared=f.shared)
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
        now = time.time()
        cds = [state_for(None)["cooldown"]] if user is None else [state_for(user)["cooldown"], state_for(None)["cooldown"]]
        waits = [v[0] for cd in cds for v in cd.values() if v[0] > now]
        mins = max(1, round((min(waits) - now) / 60)) if waits else 1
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
    user = request.state.user
    body, messages = await read_messages(request)
    use_quota(user)
    messages = expand_messages(messages, workspace_for(user))

    async def events():
        async for e in route(messages, body.get("model", "auto"), user=user):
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


async def agent_stream(messages, ws, choice, auto, user=None):
    history = clean_messages(messages)
    transcript = []
    for _ in range(MAX_STEPS):
        convo = [{"role": "system", "content": system_prompt(ws)}] + history + transcript
        result = err = None
        async for e in route(convo, choice, None, TOOLS, user):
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
    user = request.state.user
    body, messages = await read_messages(request)
    use_quota(user)
    ws = workspace_for(user).resolve()
    messages = expand_messages(messages, ws)
    choice, auto = body.get("model", "auto"), bool(body.get("auto"))

    async def events():
        async for e in agent_stream(messages, ws, choice, auto, user):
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
    base = workspace_for(request.state.user).resolve()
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
async def status(request: Request):
    user = request.state.user
    out = []
    for pid, p in PROVIDERS.items():
        models = await list_models(pid) if ready(pid) else []
        rest = blocked(pid, user)
        out.append({
            "id": pid, "name": p["name"], "signup": p["signup"], "local": bool(p.get("local")), "keyless": bool(p.get("keyless")),
            "has_key": bool(load_keys().get(pid)), "problem": rest[1] if rest else None,
            "models": [{"id": f"{pid}/{m}", "resting": bool(rest or blocked(f"{pid}/{m}", user))} for m in models]})
    return out


@app.post("/api/keys")
async def save_key(request: Request):
    require_admin(request)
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
    for ust in user_states.values():
        for d in (ust.get("cooldown", {}), ust.get("strikes", {})):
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
    user = request.state.user
    body, messages = await read_messages(request)
    try:
        use_quota(user)
    except HTTPException as e:
        return JSONResponse({"error": {"message": e.detail, "type": "rate_limit" if e.status_code == 429 else "invalid_request_error"}}, e.status_code)
    keep = ("temperature", "top_p", "max_tokens", "stop", "response_format", "tool_choice")
    extra = {k: body[k] for k in keep if k in body}
    text, calls, used, error = [], None, None, None
    async for e in route(messages, body.get("model", "auto"), extra, body.get("tools") or None, user):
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
    if not load_users():
        return auth_page("setup")
    if not current_user(request):
        return auth_page("login")
    return FileResponse(ROOT / "static" / "index.html")


if __name__ == "__main__":
    url = f"http://127.0.0.1:{PORT}"
    print(f"Free AI is running at {url}  (close this window to stop it)")
    if not load_users():
        print("No accounts yet: open the page and create the admin account.")
    on_server = bool(os.environ.get("RENDER") or os.environ.get("FREE_AI_CLOUD"))
    if HOST in ("0.0.0.0", "::") and not on_server:
        for ip in lan_ips():
            print(f"On your phone (same Wi-Fi): http://{ip}:{PORT}")
    if not os.environ.get("FREE_AI_NO_BROWSER") and not on_server:
        threading.Timer(1.5, webbrowser.open, [url]).start()
    uvicorn.run(app, host=HOST, port=PORT, log_level="warning")
