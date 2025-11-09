import os
import threading
import uvicorn
from fastapi import FastAPI
from main import loop, tg_send  # import both loop() and Telegram sender

app = FastAPI()


@app.get("/")
def home():
    return {"status": "running", "service": "XAU/USD bot"}


@app.get("/healthz")
def health():
    return {"status": "ok"}


@app.get("/test")
def test():
    tg_send("🔔 Test message from Render: bot is live.")
    return {"ok": True}


def start_bot():
    """Start the Telegram bot loop in a background thread."""
    t = threading.Thread(target=loop, daemon=True)
    t.start()


# Start the bot automatically when FastAPI starts (Render case)
@app.on_event("startup")
def _startup_event():
    start_bot()


if __name__ == "__main__":
    # Local run fallback
    start_bot()
    port = int(os.environ.get("PORT", "10000"))
    uvicorn.run(app, host="0.0.0.0", port=port)
