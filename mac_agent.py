"""Runs on your Mac. Dials into the Jarvis server and gives it Mac-only powers:
WhatsApp (desktop app), iMessage, Contacts, files and Claude Code.

Run:  .venv/bin/python mac_agent.py
"""
import asyncio
import glob
import json
import os
import re
import shutil
import subprocess
import time
import urllib.parse
from pathlib import Path

import websockets

import config

WS: websockets.ClientConnection | None = None
CLAUDE_TIMEOUT_INLINE = 45  # seconds to wait before switching to "I'll notify you"
CLAUDE_ARGS = os.getenv("CLAUDE_CODE_ARGS", "--permission-mode acceptEdits").split()
last_claude_results: dict[str, str] = {}


def osascript(script: str, *args: str, timeout: int = 30) -> str:
    """Run AppleScript, passing values as arguments (never pasted into the script)."""
    out = subprocess.run(["osascript", "-e", script, *args], capture_output=True, text=True, timeout=timeout)
    if out.returncode != 0:
        raise RuntimeError(out.stderr.strip())
    return out.stdout.strip()


# ---------- Contacts ----------

def contacts_search(name: str) -> str:
    script = '''
    on run argv
      set q to item 1 of argv
      set out to ""
      tell application "Contacts"
        repeat with p in (every person whose name contains q)
          set out to out & (name of p) & ": "
          repeat with ph in (phones of p)
            set out to out & (value of ph) & "; "
          end repeat
          repeat with em in (emails of p)
            set out to out & (value of em) & "; "
          end repeat
          set out to out & linefeed
        end repeat
      end tell
      return out
    end run'''
    result = osascript(script, name)
    return result or f"No contact matching '{name}'."


def _normalize_phone(phone: str) -> str:
    digits = re.sub(r"\D", "", phone)
    if not phone.strip().startswith("+") and digits.startswith("0") and config.DEFAULT_COUNTRY_CODE:
        digits = config.DEFAULT_COUNTRY_CODE + digits[1:]
    return digits


# ---------- WhatsApp (official desktop app) ----------

def whatsapp_send(phone: str, message: str) -> str:
    number = _normalize_phone(phone)
    if len(number) < 8:
        return f"'{phone}' doesn't look like a full phone number with country code."
    url = f"whatsapp://send?phone={number}&text={urllib.parse.quote(message)}"
    subprocess.run(["open", url], check=True)
    time.sleep(3)  # let WhatsApp open the chat with the text filled in
    osascript('''
    tell application "WhatsApp" to activate
    delay 0.7
    tell application "System Events" to key code 36''')
    return f"Opened the WhatsApp chat with +{number}, filled in the message and pressed Enter."


# ---------- iMessage ----------

def imessage_send(recipient: str, message: str) -> str:
    osascript('''
    on run argv
      tell application "Messages"
        set svc to 1st account whose service type = iMessage
        send (item 2 of argv) to participant (item 1 of argv) of svc
      end tell
    end run''', recipient, message)
    return f"iMessage sent to {recipient}."


# ---------- files ----------

def find_files(query: str, search_contents: bool = False) -> str:
    cmd = ["mdfind", "-onlyin", str(Path.home())] + ([query] if search_contents else ["-name", query])
    out = subprocess.run(cmd, capture_output=True, text=True, timeout=20).stdout.splitlines()
    out = [p for p in out if "/Library/" not in p and "/." not in p][:15]
    return "\n".join(out) or "No files found."


def read_file(path: str) -> str:
    p = Path(os.path.expanduser(path))
    if p.suffix.lower() in {".pdf", ".docx", ".rtf", ".doc", ".html"}:
        text = subprocess.run(["textutil", "-convert", "txt", "-stdout", str(p)] if p.suffix != ".pdf"
                              else ["mdls", "-raw", "-name", "kMDItemTextContent", str(p)],
                              capture_output=True, text=True, timeout=20).stdout
    else:
        text = p.read_text(errors="ignore")
    return text[:12000] or "The file is empty or I couldn't read its text."


# ---------- Claude Code ----------

def _claude_bin() -> str | None:
    found = shutil.which("claude")
    if found:
        return found
    bundled = glob.glob(os.path.expanduser(
        "~/Library/Application Support/Claude/claude-code/*/*/claude.app/Contents/MacOS/claude"))
    return max(bundled, key=os.path.getmtime) if bundled else None


def list_projects() -> str:
    return ", ".join(sorted(p.name for p in config.PROJECTS_DIR.iterdir() if p.is_dir() and not p.name.startswith(".")))


def _project_dir(project: str) -> Path | None:
    exact = config.PROJECTS_DIR / project
    if exact.is_dir():
        return exact
    matches = [p for p in config.PROJECTS_DIR.iterdir() if p.is_dir() and project.lower().replace(" ", "") in p.name.lower().replace("_", "").replace("-", "")]
    return matches[0] if len(matches) == 1 else None


async def ask_claude_code(project: str, request: str, continue_last_conversation: bool = False) -> str:
    claude = _claude_bin()
    if not claude:
        return "Claude Code isn't installed on the Mac."
    folder = _project_dir(project)
    if not folder:
        return f"I couldn't find one project called '{project}'. Projects: {list_projects()}"
    prompt = (request + "\n\nYour answer will be read aloud on a smartwatch: end with a 1-3 sentence "
              "plain-language summary of what you found or changed.")
    args = [claude, "-p", prompt, *CLAUDE_ARGS] + (["--continue"] if continue_last_conversation else [])
    proc = await asyncio.create_subprocess_exec(*args, cwd=folder, stdout=subprocess.PIPE,
                                                stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL)
    task = asyncio.create_task(proc.communicate())
    try:
        out, _ = await asyncio.wait_for(asyncio.shield(task), CLAUDE_TIMEOUT_INLINE)
        return _store_result(folder.name, out)
    except asyncio.TimeoutError:
        async def finish_later():
            out, _ = await task
            summary = _store_result(folder.name, out)
            await _send({"type": "notify", "title": f"Claude Code · {folder.name}", "message": summary[-1500:]})
        asyncio.create_task(finish_later())
        return (f"Claude Code is still working on {folder.name}. I'll send a notification when it's done, "
                "or ask me what Claude Code said.")


def _store_result(project: str, out: bytes) -> str:
    text = out.decode(errors="ignore").strip() or "(no output)"
    last_claude_results[project] = text
    return text[-2000:]


def claude_code_last_result(project: str) -> str:
    folder = _project_dir(project)
    name = folder.name if folder else project
    return last_claude_results.get(name, f"No Claude Code result for {name} since the Mac agent started.")[-2000:]


# ---------- registry ----------

S = {"type": "string"}
B = {"type": "boolean"}


def _tool(fn, description, properties, required):
    return {"name": fn.__name__, "description": description, "fn": fn,
            "parameters": {"type": "object", "properties": properties, "required": required}}


TOOLS = [
    _tool(contacts_search, "Look up people in the Mac's Contacts by name. Returns phones and emails.", {"name": S}, ["name"]),
    _tool(whatsapp_send, "Send a WhatsApp message from the user's own account via the WhatsApp Mac app. "
          "phone must include the country code.", {"phone": S, "message": S}, ["phone", "message"]),
    _tool(imessage_send, "Send an iMessage. recipient is a phone number or Apple ID email.",
          {"recipient": S, "message": S}, ["recipient", "message"]),
    _tool(find_files, "Find files on the Mac by name, or by contents when search_contents is true.",
          {"query": S, "search_contents": B}, ["query"]),
    _tool(read_file, "Read the text of a file on the Mac (txt, code, pdf, docx...).", {"path": S}, ["path"]),
    _tool(list_projects, "List the user's code projects.", {}, []),
    _tool(ask_claude_code, "Talk to Claude Code in one of the user's code projects: ask questions about the code, "
          "or ask it to fix, change or build things. Set continue_last_conversation to follow up on the "
          "previous request in that project.",
          {"project": S, "request": S, "continue_last_conversation": B}, ["project", "request"]),
    _tool(claude_code_last_result, "Get the last answer Claude Code gave in a project.", {"project": S}, ["project"]),
]
BY_NAME = {t["name"]: t["fn"] for t in TOOLS}


# ---------- connection ----------

async def _send(msg: dict):
    if WS is not None:
        await WS.send(json.dumps(msg))


async def _handle_call(msg: dict):
    fn = BY_NAME.get(msg["tool"])
    print(f"-> {msg['tool']} {msg['args']}")
    try:
        if fn is None:
            raise RuntimeError(f"Unknown tool {msg['tool']}")
        result = await fn(**msg["args"]) if asyncio.iscoroutinefunction(fn) else await asyncio.to_thread(fn, **msg["args"])
        await _send({"type": "result", "id": msg["id"], "result": result})
    except Exception as e:
        await _send({"type": "result", "id": msg["id"], "result": f"Error: {e}", "is_error": True})


async def main():
    global WS
    if not config.JARVIS_TOKEN:
        raise SystemExit("Set JARVIS_TOKEN in .env first.")
    url = re.sub(r"^http", "ws", config.SERVER_URL.rstrip("/")) + "/mac"
    headers = {"Authorization": f"Bearer {config.JARVIS_TOKEN}"}
    hello = {"type": "hello", "tools": [{k: v for k, v in t.items() if k != "fn"} for t in TOOLS]}
    delay = 2
    while True:
        try:
            async with websockets.connect(url, additional_headers=headers, ping_interval=20) as ws:
                WS, delay = ws, 2
                await ws.send(json.dumps(hello))
                print(f"Connected to {config.SERVER_URL}. Jarvis can now use this Mac.")
                async for raw in ws:
                    msg = json.loads(raw)
                    if msg.get("type") == "call":
                        asyncio.create_task(_handle_call(msg))
        except Exception as e:
            WS = None
            print(f"Not connected ({e}). Retrying in {delay}s...")
            await asyncio.sleep(delay)
            delay = min(delay * 2, 60)


if __name__ == "__main__":
    asyncio.run(main())
