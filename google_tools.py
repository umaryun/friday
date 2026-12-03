"""Gmail and Google Calendar tools. Active only after running setup_google.py once."""
import base64
from datetime import datetime
from email.mime.text import MIMEText

import config

SCOPES = [
    "https://www.googleapis.com/auth/gmail.modify",
    "https://www.googleapis.com/auth/calendar",
]
CLIENT_FILE = config.DATA_DIR / "google_client.json"
TOKEN_FILE = config.DATA_DIR / "google_token.json"


def available() -> bool:
    return TOKEN_FILE.exists()


def _creds():
    from google.auth.transport.requests import Request
    from google.oauth2.credentials import Credentials

    creds = Credentials.from_authorized_user_file(str(TOKEN_FILE), SCOPES)
    if creds.expired and creds.refresh_token:
        creds.refresh(Request())
        TOKEN_FILE.write_text(creds.to_json())
    return creds


def _service(name, version):
    from googleapiclient.discovery import build

    return build(name, version, credentials=_creds(), cache_discovery=False)


def _iso(text: str) -> str:
    dt = datetime.fromisoformat(text)
    return (dt if dt.tzinfo else dt.replace(tzinfo=config.TZ)).isoformat()


# ---------- Gmail ----------

def gmail_search(query: str, max_results: int = 5) -> str:
    gm = _service("gmail", "v1").users().messages()
    ids = gm.list(userId="me", q=query, maxResults=max_results).execute().get("messages", [])
    if not ids:
        return "No emails found."
    out = []
    for m in ids:
        msg = gm.get(userId="me", id=m["id"], format="metadata",
                     metadataHeaders=["From", "Subject", "Date"]).execute()
        h = {x["name"]: x["value"] for x in msg["payload"]["headers"]}
        out.append(f"id={m['id']} | {h.get('Date', '')} | From: {h.get('From', '')} | "
                   f"Subject: {h.get('Subject', '')} | {msg.get('snippet', '')}")
    return "\n".join(out)


def _body_text(payload) -> str:
    if payload.get("mimeType") == "text/plain" and payload.get("body", {}).get("data"):
        return base64.urlsafe_b64decode(payload["body"]["data"]).decode("utf-8", "ignore")
    for part in payload.get("parts", []) or []:
        text = _body_text(part)
        if text:
            return text
    return ""


def gmail_read(message_id: str) -> str:
    msg = _service("gmail", "v1").users().messages().get(userId="me", id=message_id, format="full").execute()
    h = {x["name"]: x["value"] for x in msg["payload"]["headers"]}
    body = _body_text(msg["payload"]) or msg.get("snippet", "")
    return f"From: {h.get('From')}\nSubject: {h.get('Subject')}\nDate: {h.get('Date')}\n\n{body[:8000]}"


def gmail_send(to: str, subject: str, body: str, reply_to_message_id: str = "") -> str:
    gm = _service("gmail", "v1").users().messages()
    mime = MIMEText(body)
    mime["to"] = to
    mime["subject"] = subject
    send_body = {}
    if reply_to_message_id:
        orig = gm.get(userId="me", id=reply_to_message_id, format="metadata",
                      metadataHeaders=["Message-ID", "Subject"]).execute()
        h = {x["name"]: x["value"] for x in orig["payload"]["headers"]}
        if h.get("Message-ID"):
            mime["In-Reply-To"] = mime["References"] = h["Message-ID"]
        send_body["threadId"] = orig["threadId"]
    send_body["raw"] = base64.urlsafe_b64encode(mime.as_bytes()).decode()
    gm.send(userId="me", body=send_body).execute()
    return f"Email sent to {to}."


# ---------- Calendar ----------

def calendar_events(start: str, end: str) -> str:
    items = _service("calendar", "v3").events().list(
        calendarId="primary", timeMin=_iso(start), timeMax=_iso(end),
        singleEvents=True, orderBy="startTime", maxResults=25,
    ).execute().get("items", [])
    if not items:
        return "No events."
    return "\n".join(
        f"id={e['id']} | {e['start'].get('dateTime', e['start'].get('date'))} -> "
        f"{e['end'].get('dateTime', e['end'].get('date'))} | {e.get('summary', '(no title)')}"
        for e in items
    )


def calendar_create(title: str, start: str, end: str, attendee_emails: str = "", description: str = "") -> str:
    event = {
        "summary": title,
        "description": description,
        "start": {"dateTime": _iso(start)},
        "end": {"dateTime": _iso(end)},
    }
    if attendee_emails:
        event["attendees"] = [{"email": e.strip()} for e in attendee_emails.split(",") if e.strip()]
    _service("calendar", "v3").events().insert(calendarId="primary", body=event).execute()
    return f"Created '{title}'."


def calendar_move(event_id: str, new_start: str, new_end: str) -> str:
    _service("calendar", "v3").events().patch(
        calendarId="primary", eventId=event_id,
        body={"start": {"dateTime": _iso(new_start)}, "end": {"dateTime": _iso(new_end)}},
    ).execute()
    return "Event moved."


# ---------- registry ----------

S = {"type": "string"}
ISO = {"type": "string", "description": "ISO 8601 local date-time, e.g. 2026-11-18T15:00"}


def _tool(fn, description, properties, required):
    return {"name": fn.__name__, "description": description, "fn": fn,
            "parameters": {"type": "object", "properties": properties, "required": required}}


TOOLS = [
    _tool(gmail_search, "Search the user's Gmail. Uses Gmail search syntax, e.g. 'is:unread newer_than:1d' or 'from:john'.",
          {"query": S, "max_results": {"type": "integer"}}, ["query"]),
    _tool(gmail_read, "Read one email in full by its id.", {"message_id": S}, ["message_id"]),
    _tool(gmail_send, "Send an email, or reply in a thread when reply_to_message_id is given.",
          {"to": S, "subject": S, "body": S, "reply_to_message_id": S}, ["to", "subject", "body"]),
    _tool(calendar_events, "List Google Calendar events between two times.", {"start": ISO, "end": ISO}, ["start", "end"]),
    _tool(calendar_create, "Create a Google Calendar event. attendee_emails is comma-separated.",
          {"title": S, "start": ISO, "end": ISO, "attendee_emails": S, "description": S}, ["title", "start", "end"]),
    _tool(calendar_move, "Move an existing calendar event to a new time.",
          {"event_id": S, "new_start": ISO, "new_end": ISO}, ["event_id", "new_start", "new_end"]),
]
