"""Runs the real router against fake providers. python test_app.py"""
import asyncio, json, os, tempfile
from pathlib import Path
os.environ["FREE_AI_KEYS"] = os.path.join(tempfile.mkdtemp(), "keys.json")
os.environ["FREE_AI_DATA"] = os.path.join(tempfile.mkdtemp(), "data")
import base64
import httpx
import app as A

BEHAVE, CALLS, REQUESTS = {}, [], []
def sse(*parts, done=True):
    s = "".join("data: " + json.dumps({"choices": [{"delta": {"content": p}}]}) + "\n\n" for p in parts)
    return httpx.Response(200, text=s + ("data: [DONE]\n\n" if done else ""))
def tool_sse(name, args, cid="call_1"):
    a = json.dumps(args)
    parts = [
        {"choices": [{"delta": {"tool_calls": [{"index": 0, "id": cid, "type": "function", "function": {"name": name, "arguments": a[:4]}}]}}]},
        {"choices": [{"delta": {"tool_calls": [{"index": 0, "function": {"arguments": a[4:]}}]}}]},
        {"choices": [{"delta": {}, "finish_reason": "tool_calls"}]}]
    return httpx.Response(200, text="".join("data: " + json.dumps(x) + "\n\n" for x in parts) + "data: [DONE]\n\n")
def fake(req):
    pid = next(p for p, v in A.PROVIDERS.items() if str(req.url).startswith(v["base"]))
    if req.method == "GET":
        ids = {"gemini": ["models/gemini-flash-latest", "models/gemini-pro"], "groq": ["openai/gpt-oss-120b", "whisper-x"],
               "openrouter": ["paid/model", "z/glm:free", "g/gemma:free"], "ollama": ["small"],
               "ovh": ["Qwen3.8-27B", "gpt-oss-120b"], "pollinations": ["openai-fast"]}[pid]
        return httpx.Response(200, json={"data": [{"id": i} for i in ids]})
    body = json.loads(req.content)
    CALLS.append(pid + "/" + body["model"])
    REQUESTS.append((pid, body))
    return BEHAVE[pid]()
Real = httpx.AsyncClient
A.httpx.AsyncClient = lambda **k: Real(transport=httpx.MockTransport(fake), **k)

ADMIN_TOKEN = ""
def auth_header(token=None):
    return {"authorization": "Bearer " + (token or ADMIN_TOKEN)}
async def create_admin():
    global ADMIN_TOKEN
    async with Real(transport=httpx.ASGITransport(app=A.app), base_url=f"http://127.0.0.1:{A.PORT}") as c:
        r = await c.post("/api/setup", json={"username": "admin", "password": "admin-pass-123"})
        assert r.status_code == 200, r.text
    ADMIN_TOKEN = A.load_users()["admin"]["api_token"]

def reset(**b):
    for d in (A.cooldown, A.strikes, A.model_cache, CALLS, REQUESTS): d.clear()
    A.user_states.clear()
    BEHAVE.clear(); BEHAVE.update({p: (lambda: httpx.Response(500)) for p in A.PROVIDERS}); BEHAVE.update(b)
async def run(choice="auto"): return [e async for e in A.route([{"role": "user", "content": "hi"}], choice)]
def text(ev):
    out = ""
    for e in ev: out = "" if e["type"] == "reset" else out + e.get("text", "")
    return out

async def main():
    await create_admin()
    A.KEYS_FILE.write_text(json.dumps({"gemini": "k", "groq": "k", "openrouter": "k"}))
    reset(gemini=lambda: httpx.Response(429, headers={"retry-after": "30"}), groq=lambda: sse("he", "llo"))
    assert text(await run()) == "hello" and CALLS == ["gemini/gemini-flash-latest", "groq/openai/gpt-oss-120b"]
    CALLS.clear(); await run(); assert CALLS == ["groq/openai/gpt-oss-120b"], "resting model must be skipped"
    print("ok  rate limit switches, and the limited model is skipped next time")
    reset(gemini=lambda: sse("partial", done=False), groq=lambda: sse("full"))
    assert text(await run()) == "full"; print("ok  cut-off reply is discarded and redone")
    reset(openrouter=lambda: httpx.Response(429, text="free-models-per-day"), ollama=lambda: sse("local"))
    assert text(await run()) == "local" and sum(c.startswith("openrouter") for c in CALLS) == 1
    assert not any("paid" in c or "whisper" in c or "pro" in c.split("/")[-1] for c in CALLS)
    print("ok  shared limit skips whole provider, paid models never used, local is last resort")
    A.KEYS_FILE.write_text("{}"); reset(ollama=lambda: sse("local"))
    assert text(await run()) == "local" and CALLS == ["ovh/Qwen3.8-27B", "ollama/small"]
    reset(pollinations=lambda: sse("queued")); assert text(await run()) == "queued" and CALLS[-2:] == ["ollama/small", "pollinations/openai-fast"]
    print("ok  works with no keys at all")
    reset(ollama=lambda: sse("x")); await run("local"); assert CALLS == ["ollama/small"]; print("ok  local-only stays local")
    reset(); assert (await run())[-1]["type"] == "error"; assert (await run())[-1]["message"].startswith("Every free model is resting")
    print("ok  clear error when everything fails")
    reset(ovh=lambda: sse("hey"))
    async with Real(transport=httpx.ASGITransport(app=A.app), base_url=f"http://127.0.0.1:{A.PORT}") as c:
        c.headers.update(auth_header())
        b = {"model": "auto", "messages": [{"role": "user", "content": "hi"}]}
        assert (await c.post("/v1/chat/completions", json=b)).json()["choices"][0]["message"]["content"] == "hey"
        assert "[DONE]" in (await c.post("/v1/chat/completions", json={**b, "stream": True})).text
        assert (await c.post("/api/chat", json=b, headers={"origin": "https://evil.example"})).status_code == 403
        assert (await c.get("/api/status", headers={"host": "evil.example"})).status_code == 200
    print("ok  OpenAI-compatible API works, other websites are blocked")
    await agent_checks()
    await attachment_checks()
    await auth_checks()

async def agent_checks():
    ws = A.workspace_for("admin").resolve()
    A.tool_write(ws, {"path": "sub/a.txt", "content": "hello\nworld\n"})
    assert "2\tworld" in A.tool_read(ws, {"path": "sub/a.txt"})
    A.tool_edit(ws, {"path": "sub/a.txt", "old_string": "world", "new_string": "there"})
    assert (ws / "sub/a.txt").read_text("utf-8") == "hello\nthere\n"
    assert "there" in A.tool_grep(ws, {"pattern": "there"})
    assert "sub/a.txt" in A.tool_glob(ws, {"pattern": "**/*.txt"})
    assert "sub/" in A.tool_list(ws, {})
    out = A.tool_bash(ws, {"command": "echo hi"})
    assert "exit code 0" in out and "hi" in out
    for fn, args in ((A.tool_read, {"path": "../x"}), (A.tool_write, {"path": "../x", "content": "x"})):
        try:
            fn(ws, args); assert False, "path escaped workspace"
        except A.ToolError:
            pass
    assert A.tool_glob(ws, {"pattern": "../*"}) == "(no matches)"
    print("ok  agent tools read/write/edit/list/glob/grep/bash, and stay inside the workspace")

    A.KEYS_FILE.write_text(json.dumps({"groq": "k"}))
    seq = {"n": 0}
    def groq_agent():
        seq["n"] += 1
        return tool_sse("read", {"path": "sub/a.txt"}) if seq["n"] == 1 else sse("All done.")
    reset(groq=groq_agent)
    async with Real(transport=httpx.ASGITransport(app=A.app), base_url=f"http://127.0.0.1:{A.PORT}") as c:
        c.headers.update(auth_header())
        r = await c.post("/api/agent", json={"model": "auto", "auto": True,
                                              "messages": [{"role": "user", "content": "read the file"}]})
        assert r.status_code == 200, r.text
        evs = [json.loads(l) for l in r.text.splitlines() if l.strip()]
        kinds = [e["type"] for e in evs]
        assert "tool_start" in kinds and "tool_end" in kinds and kinds[-1] == "done", kinds
        end = next(e for e in evs if e["type"] == "tool_end")
        assert "there" in end["output"]
        final = evs[-1]["messages"]
        assert [m["role"] for m in final] == ["assistant", "tool", "assistant"]
        assert final[-1]["content"] == "All done."
        second = REQUESTS[-1][1]
        assert {p for p, _ in REQUESTS} == {"groq"}, "keyless OVH cannot fit tool schemas, so it must be skipped"
        assert second.get("tools") and second["messages"][-1]["role"] == "tool"
        assert "there" in second["messages"][-1]["content"] and second["messages"][-1]["tool_call_id"] == "call_1"
        assert (await c.post("/api/approve", json={"id": "nope", "allow": True})).status_code == 404
    print("ok  agent loop calls a tool, feeds the result back, and returns the final answer")

    ws2 = Path(tempfile.mkdtemp()).resolve()
    (ws2 / "f.txt").write_text("one", "utf-8")
    seq2 = {"n": 0}
    def groq_edit():
        seq2["n"] += 1
        return tool_sse("edit", {"path": "f.txt", "old_string": "one", "new_string": "two"}, cid="e1") if seq2["n"] == 1 else sse("Edited.")
    reset(groq=groq_edit)
    evs = []
    async for e in A.agent_stream([{"role": "user", "content": "edit it"}], ws2, "auto", False):
        evs.append(e)
        if e["type"] == "approval":
            assert (ws2 / "f.txt").read_text("utf-8") == "one"
            A.approvals[e["id"]].set_result(True)
    assert (ws2 / "f.txt").read_text("utf-8") == "two"
    assert any(e["type"] == "tool_end" and e["output"].startswith("edited") for e in evs)
    (ws2 / "f.txt").write_text("one", "utf-8"); seq2["n"] = 0
    reset(groq=groq_edit)
    evs = []
    async for e in A.agent_stream([{"role": "user", "content": "edit it"}], ws2, "auto", False):
        evs.append(e)
        if e["type"] == "approval":
            A.approvals[e["id"]].set_result(False)
    assert (ws2 / "f.txt").read_text("utf-8") == "one"
    assert any(e["type"] == "tool_end" and "denied" in e["output"] for e in evs)
    print("ok  edits wait for approval; allowing applies them, denying leaves the file alone")

    reset(groq=lambda: tool_sse("list", {}, cid="l1"))
    async with Real(transport=httpx.ASGITransport(app=A.app), base_url=f"http://127.0.0.1:{A.PORT}") as c:
        c.headers.update(auth_header())
        spec = [{"type": "function", "function": {"name": "list", "parameters": {"type": "object", "properties": {}}}}]
        r = await c.post("/v1/chat/completions", json={"model": "auto", "messages": [{"role": "user", "content": "ls"}], "tools": spec})
        j = r.json()["choices"][0]
        assert j["finish_reason"] == "tool_calls" and j["message"]["tool_calls"][0]["function"]["name"] == "list"
        rs = await c.post("/v1/chat/completions", json={"model": "auto", "stream": True, "messages": [{"role": "user", "content": "ls"}], "tools": spec})
        assert '"tool_calls"' in rs.text and "[DONE]" in rs.text
    print("ok  /v1/chat/completions passes tools through, so other agents can use it too")


async def attachment_checks():
    ws = A.workspace_for("admin").resolve()
    (ws / "secret.txt").write_text("TOP SECRET", "utf-8")
    async with Real(transport=httpx.ASGITransport(app=A.app), base_url=f"http://127.0.0.1:{A.PORT}") as c:
        c.headers.update(auth_header())
        raw = b"Hello notes\nLine 2"
        r = await c.post("/api/upload", json={"name": "../../evil notes.txt", "data": base64.b64encode(raw).decode()})
        assert r.status_code == 200, r.text
        up = r.json()
        assert up["path"] == "uploads/evil notes.txt" and up["kind"] == "text", up
        assert (ws / "uploads/evil notes.txt").read_bytes() == raw
        png = b"\x89PNG\r\n\x1a\n" + b"\0" * 32
        r = await c.post("/api/upload", json={"name": "pic.png", "data": base64.b64encode(png).decode()})
        img = r.json()
        assert img["kind"] == "image" and img["path"] == "uploads/pic.png", img
        old = A.UPLOAD_MAX
        A.UPLOAD_MAX = 100
        try:
            r = await c.post("/api/upload", json={"name": "big.bin", "data": base64.b64encode(b"x" * 101).decode()})
            assert r.status_code == 400
        finally:
            A.UPLOAD_MAX = old
        assert (await c.get("/api/info")).json()["urls"] == [f"http://{ip}:{A.PORT}" for ip in A.lan_ips()]
        assert (await c.get("/api/status", headers={"host": f"{A.HOSTNAME}:{A.PORT}"})).status_code == 200
    out = A.expand_messages([{"role": "user", "content": "summarize", "attachments": [up, {"name": "s", "path": "../secret.txt"}]}], ws)
    msg = out[0]["content"]
    assert msg.startswith("summarize") and "Hello notes" in msg and "uploads/evil notes.txt" in msg
    assert "TOP SECRET" not in msg and "not found" in msg
    out = A.expand_messages([{"role": "user", "content": "", "attachments": [img]}], ws)
    content = out[0]["content"]
    assert isinstance(content, list) and content[0]["type"] == "text" and content[1]["type"] == "image_url"
    assert content[1]["image_url"]["url"].startswith("data:image/png;base64,")
    assert A.clean_messages([{"role": "user", "content": content}])[0]["content"][1]["type"] == "image_url"
    try:
        import pymupdf
        doc = pymupdf.open(); page = doc.new_page(); page.insert_text((72, 72), "Hello PDF"); doc.save(str(ws / "uploads" / "a.pdf")); doc.close()
        k, t = A.read_attachment(ws / "uploads" / "a.pdf"); assert k == "doc" and "Hello PDF" in t
    except ImportError:
        pass
    import docx
    d = docx.Document(); d.add_paragraph("Docx paragraph"); d.save(str(ws / "uploads" / "a.docx"))
    k, t = A.read_attachment(ws / "uploads" / "a.docx"); assert k == "doc" and "Docx paragraph" in t
    import openpyxl
    wb = openpyxl.Workbook(); sh = wb.active; sh["A1"] = "cell one"; sh["B2"] = 42; wb.save(str(ws / "uploads" / "a.xlsx"))
    k, t = A.read_attachment(ws / "uploads" / "a.xlsx"); assert k == "doc" and "cell one" in t and "42" in t

    A.KEYS_FILE.write_text("{}"); reset()
    A.model_cache["ollama"] = (A.time.time(), [])
    evs = [e async for e in A.route(out, "auto")]
    assert evs[-1]["type"] == "error" and evs[-1]["message"].startswith("Image attachments need a model that can see images"), evs
    A.KEYS_FILE.write_text(json.dumps({"groq": "k", "ovh": "k"}))
    reset(groq=lambda: sse("seen"))
    evs = [e async for e in A.route(out, "auto")]
    assert text(evs) == "seen" and CALLS == ["groq/openai/gpt-oss-120b"], CALLS
    sent = REQUESTS[-1][1]["messages"][0]["content"]
    assert isinstance(sent, list) and any(x["type"] == "image_url" for x in sent)
    print("ok  attachments upload safely, text/PDF/DOCX/XLSX are extracted, images go only to vision models")


async def auth_checks():
    A.login_fails.clear()
    async with Real(transport=httpx.ASGITransport(app=A.app), base_url="http://free-ai.onrender.com") as anon:
        r = await anon.get("/")
        assert r.status_code == 200 and "Log in to your account" in r.text, r.text
        assert (await anon.get("/api/status")).status_code == 401
        assert (await anon.post("/api/chat", json={"messages": [{"role": "user", "content": "hi"}]})).status_code == 401
        assert (await anon.post("/api/setup", json={"username": "late", "password": "late-pass-123"})).status_code == 400
        assert (await anon.post("/api/login", json={"username": "admin", "password": "nope"})).status_code == 401
        r = await anon.post("/api/login", json={"username": "Admin", "password": "admin-pass-123"})
        assert r.status_code == 200 and r.cookies.get(A.SESSION_COOKIE)
        assert "New chat" in (await anon.get("/")).text
        assert (await anon.get("/api/status")).status_code == 200
        me = (await anon.get("/api/me")).json()
        assert me["username"] == "admin" and me["role"] == "admin" and me["api_token"] == ADMIN_TOKEN
        inf = await anon.get("/api/info", headers={"x-forwarded-proto": "https"})
        assert inf.json()["urls"] == ["https://free-ai.onrender.com"], inf.json()
        assert (await anon.post("/api/logout")).json()["ok"]
        assert (await anon.get("/api/me")).status_code == 401
    print("ok  first-run setup, cookie login/logout, and the login page work")

    assert {"sambanova", "nvidia", "huggingface"} <= set(A.PROVIDERS)
    async with Real(transport=httpx.ASGITransport(app=A.app), base_url=f"http://127.0.0.1:{A.PORT}") as anon:
        assert "Log in to your account" in (await anon.get("/login")).text
        assert "Create your account" in (await anon.get("/signup")).text
        r = await anon.post("/api/register", json={"username": "Carol", "password": "carol-pass-123"})
        assert r.status_code == 200 and r.cookies.get(A.SESSION_COOKIE), r.text
        me = (await anon.get("/api/me")).json()
        assert me["username"] == "carol" and me["role"] == "user" and me["daily_limit"] == 0, me
        assert "New chat" in (await anon.get("/")).text
        assert (await anon.post("/api/register", json={"username": "carol", "password": "carol-pass-123"})).status_code == 400
        assert (await anon.post("/api/register", json={"username": "x!", "password": "dave-pass-123"})).status_code == 400
        assert (await anon.post("/api/register", json={"username": "dave", "password": "short"})).status_code == 400
        assert (await anon.post("/api/me/password", json={"current": "wrong-pass", "password": "carol-pass-456"})).status_code == 400
        assert (await anon.post("/api/me/password", json={"current": "carol-pass-123", "password": "carol-pass-456"})).status_code == 200
        assert (await anon.post("/api/logout")).status_code == 200
        assert (await anon.post("/api/login", json={"username": "carol", "password": "carol-pass-123"})).status_code == 401
        assert (await anon.post("/api/login", json={"username": "carol", "password": "carol-pass-456"})).status_code == 200
        async with Real(transport=httpx.ASGITransport(app=A.app), base_url=f"http://127.0.0.1:{A.PORT}") as adm0:
            adm0.headers.update(auth_header())
            cu = [u for u in (await adm0.get("/api/users")).json()["users"] if u["username"] == "carol"]
            assert cu and cu[0]["role"] == "user" and cu[0]["daily_limit"] == 0, cu
            assert (await adm0.delete("/api/users/carol")).status_code == 200
    print("ok  people can sign up, get unlimited access by default, change their password, and admins can still remove them")

    async with Real(transport=httpx.ASGITransport(app=A.app), base_url=f"http://127.0.0.1:{A.PORT}") as adm:
        adm.headers.update(auth_header())
        r = await adm.post("/api/users", json={"username": "Bob", "password": "bob-pass-123", "daily_limit": 2})
        assert r.status_code == 200, r.text
        bob_info = r.json()["user"]
        assert bob_info["username"] == "bob" and bob_info["daily_limit"] == 2 and bob_info["api_token"]
        bob_token = bob_info["api_token"]
        assert {u["username"] for u in (await adm.get("/api/users")).json()["users"]} == {"admin", "bob"}
        assert (await adm.post("/api/users", json={"username": "bob", "password": "another-pass-123"})).status_code == 400
        assert (await adm.post("/api/users", json={"username": "x!", "password": "another-pass-123"})).status_code == 400
        assert (await adm.post("/api/users", json={"username": "short", "password": "short"})).status_code == 400
        assert (await adm.delete("/api/users/admin")).status_code == 400

        admin_chat = {"title": "Admin notes", "agent": False, "messages": [{"role": "user", "content": "secret"}]}
        assert (await adm.put("/api/chats/a1", json=admin_chat)).status_code == 200
        assert (await adm.put("/api/chats/bad id!", json=admin_chat)).status_code == 400
        assert [c["id"] for c in (await adm.get("/api/chats")).json()["chats"]] == ["a1"]

        async with Real(transport=httpx.ASGITransport(app=A.app), base_url=f"http://127.0.0.1:{A.PORT}") as bob:
            bob.headers.update(auth_header(bob_token))
            assert (await bob.get("/api/me")).json()["username"] == "bob"
            assert (await bob.get("/api/users")).status_code == 403
            assert (await bob.post("/api/users", json={"username": "eve", "password": "eve-pass-123"})).status_code == 403
            assert (await bob.post("/api/keys", json={"provider": "gemini", "key": "k"})).status_code == 403
            assert (await bob.get("/api/chats")).json()["chats"] == []
            r = await bob.post("/api/upload", json={"name": "bob.txt", "data": base64.b64encode(b"bob only").decode(),
                                                    "workspace": str(A.workspace_for("admin"))})
            assert r.status_code == 200 and r.json()["path"] == "uploads/bob.txt", r.text
            assert (A.workspace_for("bob") / "uploads/bob.txt").read_bytes() == b"bob only"
            assert not (A.workspace_for("admin") / "uploads/bob.txt").exists()
            assert (await bob.put("/api/chats/b1", json={"title": "Bob chat", "agent": False, "messages": [{"role": "user", "content": "mine"}]})).status_code == 200
            assert [c["id"] for c in (await bob.get("/api/chats")).json()["chats"]] == ["b1"]
            assert [c["id"] for c in (await adm.get("/api/chats")).json()["chats"]] == ["a1"]
            assert (await bob.delete("/api/chats/a1")).status_code == 200
            assert [c["id"] for c in (await adm.get("/api/chats")).json()["chats"]] == ["a1"]

            A.KEYS_FILE.write_text(json.dumps({"gemini": "k", "groq": "k", "ovh": "k"}))
            reset(ovh=lambda: sse("bob reply"))
            body = {"model": "auto", "messages": [{"role": "user", "content": "hi"}]}
            for _ in range(2):
                r = await bob.post("/api/chat", json=body)
                assert r.status_code == 200 and "bob reply" in r.text, r.text
            r = await bob.post("/api/chat", json=body)
            assert r.status_code == 429 and "Daily limit reached" in r.json()["detail"], r.text
            r = await bob.post("/v1/chat/completions", json=body)
            assert r.status_code == 429 and r.json()["error"]["type"] == "rate_limit", r.text
            assert (await bob.get("/api/me")).json()["used_today"] == 2
            r = await adm.post("/api/chat", json=body)
            assert r.status_code == 200 and "bob reply" in r.text, "the admin has no daily limit"

            r = await adm.patch("/api/users/bob", json={"daily_limit": 5})
            assert r.status_code == 200 and r.json()["user"]["daily_limit"] == 5
            r = await adm.patch("/api/users/bob", json={"password": "new-bob-pass-456"})
            assert r.status_code == 200 and r.json()["user"]["daily_limit"] == 5

        async with Real(transport=httpx.ASGITransport(app=A.app), base_url=f"http://127.0.0.1:{A.PORT}") as fresh:
            assert (await fresh.post("/api/login", json={"username": "bob", "password": "bob-pass-123"})).status_code == 401
            assert (await fresh.post("/api/login", json={"username": "bob", "password": "new-bob-pass-456"})).status_code == 200
            assert (await fresh.get("/api/me")).json()["username"] == "bob"

        reset(ovh=lambda: sse("basic ok"))
        basic = "Basic " + base64.b64encode(b"bob:new-bob-pass-456").decode()
        async with Real(transport=httpx.ASGITransport(app=A.app), base_url=f"http://127.0.0.1:{A.PORT}") as bc:
            r = await bc.post("/v1/chat/completions", json={"model": "auto", "messages": [{"role": "user", "content": "hi"}]},
                              headers={"authorization": basic})
            assert r.status_code == 200 and r.json()["choices"][0]["message"]["content"] == "basic ok", r.text
            r = await bc.post("/v1/chat/completions", json={"model": "auto", "messages": [{"role": "user", "content": "hi"}]},
                              headers={"authorization": "Bearer wrong"})
            assert r.status_code == 401

        A.KEYS_FILE.write_text(json.dumps({"gemini": "k", "groq": "k"}))
        reset(gemini=lambda: httpx.Response(429, headers={"retry-after": "3600"}), groq=lambda: sse("ok"))
        um = [{"role": "user", "content": "hi"}]
        ev = [e async for e in A.route(um, "auto", user="alice")]
        assert text(ev) == "ok" and CALLS == ["gemini/gemini-flash-latest", "groq/openai/gpt-oss-120b"], CALLS
        assert "gemini/gemini-flash-latest" not in A.cooldown, "a per-user limit must not pause the model for everyone"
        CALLS.clear()
        ev = [e async for e in A.route(um, "auto", user="alice")]
        assert text(ev) == "ok" and CALLS == ["groq/openai/gpt-oss-120b"], CALLS
        CALLS.clear()
        ev = [e async for e in A.route(um, "auto", user="bob")]
        assert text(ev) == "ok" and CALLS == ["gemini/gemini-flash-latest", "groq/openai/gpt-oss-120b"], CALLS

        r = await adm.post("/api/users", json={"username": "temp", "password": "temp-pass-123"})
        assert r.status_code == 200
        temp_token = r.json()["user"]["api_token"]
        async with Real(transport=httpx.ASGITransport(app=A.app), base_url=f"http://127.0.0.1:{A.PORT}") as tc:
            tc.headers.update(auth_header(temp_token))
            assert (await tc.put("/api/chats/t1", json={"title": "Temp", "messages": []})).status_code == 200
            assert (await tc.post("/api/upload", json={"name": "t.txt", "data": base64.b64encode(b"t").decode()})).status_code == 200
        assert (await adm.delete("/api/users/temp")).status_code == 200
        assert not A.user_dir("temp").exists() and "temp" not in A.load_users()
        async with Real(transport=httpx.ASGITransport(app=A.app), base_url=f"http://127.0.0.1:{A.PORT}") as gone:
            gone.headers.update(auth_header(temp_token))
            assert (await gone.get("/api/me")).status_code == 401
        r = await adm.post("/api/users", json={"username": "temp", "password": "temp-pass-456", "daily_limit": 0})
        assert r.status_code == 200
        async with Real(transport=httpx.ASGITransport(app=A.app), base_url=f"http://127.0.0.1:{A.PORT}") as tc2:
            tc2.headers.update(auth_header(r.json()["user"]["api_token"]))
            assert (await tc2.get("/api/chats")).json()["chats"] == []
            assert not (A.workspace_for("temp") / "uploads" / "t.txt").exists()
        r = await adm.post("/api/keys", json={"provider": "groq", "key": "k2"})
        assert r.status_code == 200 and A.load_keys()["groq"] == "k2"
    print("ok  accounts are isolated: private chats, files, quotas, cooldown state and admin-only controls")


asyncio.run(main())
