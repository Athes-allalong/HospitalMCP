# Offline mode: everything on one laptop, no internet

In offline mode, the hospital system runs entirely on one computer: the database, sign-in, MCP server, web portal,
public chatbot and AI model. Phones and other computers on the **same Wi-Fi** (no internet needed) can open the
portal and the chatbot in a browser.

| Part | Online setup | Offline setup |
|---|---|---|
| Database | MongoDB / Atlas | **SQLite file** `data/hospital.db` (comes with Python, nothing to install) |
| Staff sign-in | Auth0 | **E-mail + password** stored on this computer (hashed) |
| AI for the chatbots | Groq / OpenRouter | **Ollama** running a model on this computer |
| Page styling | loaded from a CDN | **saved copy** in `web/static/vendor` |
| MCP clients | Claude via remote connector | MCP Inspector or Claude Desktop on this computer (see below) |

## 1. While you still have internet (one time)

```powershell
pip install -r requirements.txt
python scripts/fetch_ui_assets.py        # saves Bootstrap + icons for offline use
```
Install **Ollama** from https://ollama.com and download a model that can call tools:
```powershell
ollama pull qwen2.5:7b                   # ~4.7 GB, needs about 8 GB RAM. Smaller: qwen2.5:3b or llama3.2:3b
```

## 2. `.env` for offline

```env
MONGO_URI=sqlite://data/hospital.db
AUTH_MODE=local
DEV_JWT_SECRET=<python -c "import secrets; print(secrets.token_urlsafe(48))">
LLM_MODELS=ollama:qwen2.5:7b
# optional: let phones on the same Wi-Fi open the portal
WEB_HOST=0.0.0.0
```
Leave `GROQ_API_KEY`, `OPENROUTER_API_KEY` and the `AUTH0_*` lines empty. The first start creates `data/hospital.db`
with the two demo hospitals. Every demo account's password is **`Hospital@123`**. Change it under **Account** after
signing in.

## 3. Run it (no internet needed from here)

```powershell
python -m web.app                    # portal + public chatbot: http://localhost:5000
python -m hospital_mcp.mcp_server    # MCP server: http://localhost:8000/mcp   (second terminal, optional)
```
Both processes share `data/hospital.db` safely. A booking made in one is immediately visible in the other, and
double booking is blocked across both.

**From a phone on the same Wi-Fi:** find the laptop's IP (`ipconfig` → IPv4 Address, e.g. `192.168.1.23`) and open
`http://192.168.1.23:5000`. Visitors can use the chatbot without signing in; staff sign in with their password.
(Windows may ask to allow Python through the firewall. Allow it on *Private* networks.)

## 4. Connecting MCP clients offline

- **MCP Inspector:** sign in to the portal → **Account** → copy your MCP token. In the Inspector, choose
  Streamable HTTP, URL `http://localhost:8000/mcp`, header `Authorization: Bearer <token>`.
- **Claude Desktop on this computer (stdio):** `claude_desktop_config.json`:
  ```json
  {"mcpServers": {"hospital": {
     "command": "C:\\path\\to\\HospitalMCP\\.venv\\Scripts\\python.exe",
     "args": ["-m", "hospital_mcp.mcp_server"],
     "env": {"PYTHONPATH": "C:\\path\\to\\HospitalMCP", "MCP_TRANSPORT": "stdio",
             "AUTH_MODE": "local", "DEV_EMAIL": "reception@dummyhospital.dev",
             "MONGO_URI": "sqlite://data/hospital.db", "DEV_JWT_SECRET": "<same as .env>"}}}}
  ```
  The MCP server itself needs no internet. Claude Desktop's own model does, so for a fully offline demo use the
  portal's AI assistant (Ollama) or the MCP Inspector.

## 5. Staff accounts offline

- New staff: **Admin console → Add a staff user → Preview → Confirm**. A one-time password is shown **once**;
  give it to the person, who changes it under **Account**.
- Forgotten password: **Admin console → Reset…** next to the user (also shows a one-time password once).
- From the command line: `python -m hospital_mcp.cli set-password someone@hospital.dev`
- New hospital: sign in as `platform@hospital-mcp.dev` → **Hospitals → Onboard a hospital**, or
  `python -m hospital_mcp.cli create-hospital --name "City Care" --slug city-care --admin-email admin@citycare.dev`.
  With `AUTH_MODE=local`, both print the first admin's one-time password.

## Limits (honest)

- SQLite is meant for one hospital laptop or a small intranet, not hundreds of simultaneous users.
- A local 3B to 7B model is slower and makes more mistakes than the online models. Confirmation cards still
  protect every change, and the gender guardrail rewrites its replies just as it does online.
- Over plain `http://` on Wi-Fi, traffic isn't encrypted. That's fine for a demo, but use it only on a network you trust.
- Back up `data/hospital.db` by copying it while the apps are stopped.
