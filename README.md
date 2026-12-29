# Free AI
Double-click `start.bat`. It opens http://127.0.0.1:8766. No keys needed; free keys added in Settings give it more models. (Port 8765 is left free for the trading bot's Fyers login; set `FREE_AI_PORT` to change it.)

Order: the best model from each provider, then the next best, then Ollama on this PC, then Pollinations (works, but often queues for 30-45 seconds).
A model that hits a limit rests until its limit resets. To change providers or ranking, edit `PROVIDERS` in `app.py`.

Agent mode: tick `Agent` in a new chat and the models get tools to read, write and edit files, list/glob/grep the workspace, and run shell commands. Set the workspace folder in the box that appears (empty means this app's folder). With `Ask before changes` ticked, each edit, write or command waits for Allow/Deny.

Use it on your phone: keep the PC and phone on the same Wi-Fi and open the `http://<this PC's IP>:8766` address printed by `start.bat` (also shown in Settings under "Open on your phone"). If the phone cannot connect, allow Python through Windows Firewall on Private networks. The server listens on all network interfaces and accepts local network addresses only (no outside access). Set `FREE_AI_HOST=127.0.0.1` to keep it on this PC alone.

Attachments: use the paperclip in the chat box (or paste a screenshot on desktop). Text and code files, PDF, DOCX and XLSX are read and their text is sent to the model. Images (photos, screenshots) are sent to a model that can see images, so they need a free Gemini or OpenRouter key in Settings (or a vision model in Ollama); without one, the app replies with a clear message instead of guessing. Files are saved under `uploads/` in the workspace (or this app's folder) and are limited to 20 MB each. Install reading support with `pip install -r requirements.txt`.

Public / live mode: set `FREE_AI_PASSWORD` and the app shows a login page, accepts cloud/tunnel hostnames, and requires that password (or `Authorization: Bearer <password>` for API clients). Without it, non-local hosts are refused. `FREE_AI_NO_BROWSER=1` stops the browser opening; `FREE_AI_KEYS_JSON` can hold keys as JSON so they survive restarts on hosts with ephemeral disks.

Deploy free on Render: this repo includes `render.yaml`. After pushing to GitHub, open `https://render.com/deploy?repo=https://github.com/sudhanshu-gupta-3/free-ai`, sign in to Render, enter a password for `FREE_AI_PASSWORD` when asked, and deploy. The app listens on Render's `PORT` automatically. Free instances sleep after 15 minutes idle, so the first visit can take ~30-60 seconds. Keys added in Settings are lost when a free instance restarts; set the `FREE_AI_KEYS_JSON` environment variable (example: `{"gemini":"...","groq":"..."}`) for permanent keys. In the cloud, Agent mode works inside the container's own filesystem, not on your PC.

Other tools can use it as an OpenAI-compatible API: base URL `http://127.0.0.1:8766/v1`, model `auto`, any key. Tool calls are passed through.

Tests: `python test_app.py`
