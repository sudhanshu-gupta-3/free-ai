# Free AI
Double-click `start.bat`. It opens http://127.0.0.1:8766. No keys needed; free keys added in Settings give it more models. (Port 8765 is left free for the trading bot's Fyers login; set `FREE_AI_PORT` to change it.)

Accounts: the first time you open the app you create an admin account. Other people can create their own account from the login page ("New here? Create an account"), or the admin can add them under Settings -> People. Everyone has separate chats, files/workspace, daily request quota (0 = unlimited, and unlimited by default) and model cooldowns, and can change their own password in Settings -> Account. The admin can add/remove people, set limits, reset passwords and manage model keys; set `FREE_AI_SIGNUP=0` to close self-registration. App data lives in `data/` (users, sessions, per-user chats, usage and workspace); set `FREE_AI_DATA` to move it.

Order: the best model from each provider, then the next best, then Ollama on this PC, then Pollinations (works, but often queues for 30-45 seconds).
Free-key providers: Gemini, Groq, Cerebras, OpenRouter, Mistral, SambaNova, NVIDIA NIM and Hugging Face; OVH and Pollinations work with no key at all. A model that hits a limit rests until its limit resets. To change providers or ranking, edit `PROVIDERS` in `app.py`.

Agent mode: tick `Agent` in a new chat and the models get tools to read, write and edit files, list/glob/grep the workspace, and run shell commands. Each person's workspace is `data/users/<name>/workspace`. With `Ask before changes` ticked, each edit, write or command waits for Allow/Deny. The shell tool runs with the same permissions as the computer's user, so share accounts only with people you trust; the file tools stay inside the person's workspace.

Use it on your phone: keep the PC and phone on the same Wi-Fi and open the `http://<this PC's IP>:8766` address printed by `start.bat` (also shown in Settings under "Open on your phone"). If the phone cannot connect, allow Python through Windows Firewall. Every page and API call needs a login (or API token), so the login is what protects it on any network. Set `FREE_AI_HOST=127.0.0.1` to keep it on this PC alone.

Over the internet without deploying: keep this PC on and run a tunnel, for example `cloudflared tunnel --url http://127.0.0.1:8766 --protocol http2`, then share the `https://....trycloudflare.com` address it prints. The free quick-tunnel address changes each time it starts and stops if the PC sleeps or the tunnel closes; for a stable address deploy to Render or use a named tunnel.

Attachments: use the paperclip in the chat box (or paste a screenshot on desktop). Text and code files, PDF, DOCX and XLSX are read and their text is sent to the model. Images (photos, screenshots) are sent to a model that can see images, so they need a free Gemini or OpenRouter key in Settings (or a vision model in Ollama); without one, the app replies with a clear message instead of guessing. Files are saved under `uploads/` in your own workspace and are limited to 20 MB each. Install reading support with `pip install -r requirements.txt`.

Settings: Account shows your username, today's usage, your API token and a Change password form. The admin also sees People (add/delete accounts, daily limits, password resets) and Model keys (shared by everyone).

OpenAI-compatible API: base URL `http://127.0.0.1:8766/v1`, model `auto`, and your API token as the key (`Authorization: Bearer <token>`), or `Authorization: Basic base64(user:password)`. Tool calls are passed through, and each request counts toward that user's daily quota.

Environment variables: `FREE_AI_PORT` (default 8766), `FREE_AI_HOST` (default 0.0.0.0), `FREE_AI_DATA` (default `data/`), `FREE_AI_DEFAULT_LIMIT` (new user daily quota, default 0 = unlimited), `FREE_AI_SIGNUP=0` closes self-registration, `FREE_AI_NO_BROWSER=1` stops the browser opening, `FREE_AI_KEYS_JSON` holds keys as JSON so they survive restarts on hosts with ephemeral disks (example: `{"gemini":"...","groq":"..."}`).

Deploy free on Render: this repo includes `render.yaml`. After pushing to GitHub, open `https://render.com/deploy?repo=https://github.com/sudhanshu-gupta-3/free-ai`, sign in to Render and deploy. The app listens on Render's `PORT` automatically. On the free plan the disk is ephemeral, so accounts, chats, usage and keys added in Settings reset whenever the instance restarts; for persistence add a Render disk (mount it, for example at `/var/data`, and set `FREE_AI_DATA=/var/data`) or set `FREE_AI_KEYS_JSON`. The first visit after idle can take ~30-60 seconds. In the cloud, Agent mode works inside the container's own filesystem, not on your PC.

Tests: `python test_app.py`
