# Jarvis AI Server — Python + ESP32

## Project Structure
```
AI/
├── server/                        ← FastAPI backend (deploy on Render)
│   ├── app.py                     ← Main FastAPI server & Dashboard
│   ├── main.py                    ← Local uvicorn entry point
│   ├── requirements.txt
│   └── .env.example
├── esp32_platformio/              ← ESP32 PlatformIO project
│   ├── platformio.ini
│   ├── README.md
│   └── src/
│       └── main.cpp               ← ESP32 Arduino/PlatformIO firmware
└── render.yaml                    ← Render deploy config
```

## Server Setup (Local)
```bash
cd server
pip install -r requirements.txt
cp .env.example .env
# Edit .env and add your GROQ_API_KEY (and optional API_TOKEN)
uvicorn app:app --host 0.0.0.0 --port 8000
```

## Deploy on Render
1. Fork/connect this repo on [render.com](https://render.com)
2. Add Environment Variable: `GROQ_API_KEY = your_key`
3. Optional security: set `API_TOKEN = your_secret_token` to protect `/api/*` and `/ws` (`/health` stays public)
4. Build & deploy!

## ESP32 (PlatformIO)
- Open `esp32_platformio/` in VS Code with **PlatformIO IDE** (see [esp32_platformio/README.md](esp32_platformio/README.md))
- Build & upload to ESP32 (`pio run --target upload`)
- On first boot: connect to `Jarvis-Setup` WiFi (`12345678`) → configure WiFi, Server Host/Port, and optional API Token

## Get Free Groq API Key
👉 https://console.groq.com
