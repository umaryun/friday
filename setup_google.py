"""One-time Google sign-in. Run: .venv/bin/python setup_google.py

Needs data/google_client.json (an OAuth "Desktop app" client from Google Cloud Console; see README).
"""
from google_auth_oauthlib.flow import InstalledAppFlow

from google_tools import CLIENT_FILE, SCOPES, TOKEN_FILE

if not CLIENT_FILE.exists():
    raise SystemExit(f"Put your OAuth client file at {CLIENT_FILE} first (see README).")

creds = InstalledAppFlow.from_client_secrets_file(str(CLIENT_FILE), SCOPES).run_local_server(port=0)
TOKEN_FILE.write_text(creds.to_json())
print(f"Done. Saved {TOKEN_FILE}. Gmail and Calendar are now on.")
