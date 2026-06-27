# SignalGPT Web Forwarder

FastAPI + Telethon web dashboard for Telegram signal forwarding only. No MT5 and no trading.

## Run locally

```bash
python -m venv venv
venv\Scripts\activate
pip install -r requirements.txt
python -m uvicorn app:app --reload
```

Open: http://127.0.0.1:8000

## Important testing steps

1. Login with Telegram API ID, API Hash, phone and OTP.
2. Click **Start 24/7 Listener**.
3. Click **Load Groups**.
4. Select source groups and save, or leave none selected to accept all groups.
5. Enable **Log every Telegram message**.
6. Enable forwarding only when you want accepted signals forwarded.
7. Send a new message in one of the source groups after the listener is running.

Logs auto-refresh every few seconds. Every incoming Telegram message should appear with level `MSG`.

If you see messages but no forwarded signals, check the rejection reason shown in the log.
