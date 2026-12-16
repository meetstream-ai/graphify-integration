"""Read only the explicitly approved, completed meeting. Never log raw input."""
import hashlib
import http.client
import json
import math
import os
from pathlib import Path
import re
import stat
import unicodedata

CAP = 2_000_000
NAME = re.compile(r"[a-z][a-z0-9-]{0,47}")
FIELD = (r"api[ _-]?key|authorization|pass(?:word|phrase|wd)|pwd|"
         r"(?:access[ _-]?|refresh[ _-]?|auth[ _-]?)?token|"
         r"(?:client[ _-]?)?secret|private[ _-]?key")
CREDENTIAL = re.compile(
    rf"\b(?:[a-z][a-z0-9_-]{{0,63}}[_-])?(?:{FIELD})\s*[:=].*|"
    rf"\b(?:{FIELD}|bearer)\s+\S.*|"
    r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*", re.I | re.ASCII,
)
SECRET = re.compile(
    r"https?://\S+|[^\s@]{1,256}@[^\s@]{1,256}\.[^\s@]+|"
    r"\b(?:sk-|gh[pousr]_|github_pat_|xox[baprs]-)\S+|"
    r"\b(?:AKIA|ASIA)[A-Z0-9]{16}\b|[\w-]{32,}(?:\.[\w-]+)*", re.I | re.ASCII,
)


class Problem(Exception):
    """Messages are safe for operator output."""


def valid_id(value):
    if not isinstance(value, str) or not NAME.fullmatch(value):
        raise Problem("Use a short lowercase ID with letters, digits and hyphens.")
    return value


def digest(value):
    return hashlib.sha256(value.encode()).hexdigest()


def clean(value):
    if not isinstance(value, str):
        raise Problem("Expected transcript text and speaker labels.")
    key = os.getenv("MEETSTREAM_API_KEY")
    if key:
        value = value.replace(key, "[redacted]")
    text = "".join(" " if c.isspace() else c for c in value
                   if c.isspace() or not unicodedata.category(c).startswith("C"))
    text = " ".join(text.split())
    if key:
        text = text.replace(key, "[redacted]")
    return SECRET.sub("[redacted]", CREDENTIAL.sub("[redacted]", text))


def unique_fields(pairs):
    data = dict(pairs)
    if len(data) != len(pairs):
        raise Problem("JSON fields must be unique.")
    return data


def load_json(raw):
    if len(raw) > CAP:
        raise Problem("Transcript or config exceeds the 2 MB limit.")
    try:
        return json.loads(raw, object_pairs_hook=unique_fields)
    except (ValueError, RecursionError):
        raise Problem("Expected valid JSON.") from None


def read(path: Path):
    with open(path, "rb", opener=lambda p, flags: os.open(p, flags | os.O_NOFOLLOW | os.O_NONBLOCK)) as f:
        info = os.fstat(f.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise Problem("Use a regular file with no alternate hard links.")
        return load_json(f.read(CAP + 1))


def fetch(bot, *, transcript_id=None):
    identifier = bot if transcript_id is None else transcript_id
    if not isinstance(identifier, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", identifier):
        raise Problem("Invalid transcript or bot ID.")
    kind = "bots" if transcript_id is None else "transcript"
    key = os.getenv("MEETSTREAM_API_KEY", "")
    if not re.fullmatch(r"[!-~]{8,512}", key):
        raise Problem("Supply MEETSTREAM_API_KEY through your environment.")
    client = http.client.HTTPSConnection("api.meetstream.ai", timeout=12)
    try:
        client.request("GET", f"/api/v1/{kind}/{identifier}/get_transcript",
                       headers={"Authorization": "Token " + key})
        response = client.getresponse()
        if response.status == 202:
            body = load_json(response.read(16384))
            if isinstance(body, dict) and (
                str(body.get("transcript_status", "")).lower() == "skipped"
                or re.search(r"current status:\s*skipped\b", str(body.get("message")), re.I)
            ):
                raise Problem("Transcription skipped. Stop retrying.")
            raise Problem("Still processing. Retry after the call.")
        if response.status != 200:
            raise Problem(f"MeetStream returned HTTP {response.status}. Check access and transcript status.")
        return load_json(response.read(CAP + 1))
    except (OSError, http.client.HTTPException):
        raise Problem("Transcript request failed. Check the network and retry.") from None
    finally:
        client.close()


def normalize(rows):
    if not isinstance(rows, list) or len(rows) > 2000:
        raise Problem("Expected up to 2,000 formatted transcript turns.")
    turns = []
    for row in rows:
        if not isinstance(row, dict):
            raise Problem("Invalid transcript row.")
        if "transcript" in row:
            # Formatted segment-list rows can also carry optional word details.
            start, speaker, text = row.get("start_time"), row.get("speaker"), row["transcript"]
        elif "words" in row:
            words = row["words"]
            participant = row.get("participant") or {}
            if not isinstance(words, list) or not isinstance(participant, dict):
                raise Problem("Invalid word list or participant.")
            if not words:
                continue
            if not all(isinstance(w, dict) and isinstance(w.get("text"), str) for w in words):
                raise Problem("Invalid transcript word.")
            stamp = words[0].get("start_timestamp")
            start = stamp.get("relative") if isinstance(stamp, dict) else None
            speaker = participant.get("name") or row.get("speaker")
            text = " ".join(w["text"] for w in words)
        else:
            start, speaker, text = row.get("start_time"), row.get("speaker"), row.get("transcript")
        text = clean(text)
        if not text:
            continue
        if type(start) not in (int, float) or not 0 <= start <= 86400 or not math.isfinite(start):
            raise Problem("A turn is missing a valid relative timestamp.")
        if len(text) > 8000:
            raise Problem("A turn exceeds 8,000 characters.")
        turns.append({"speaker": clean(speaker or "Unknown")[:96] or "Unknown",
                      "seconds": start, "excerpt": text})
    if not turns:
        raise Problem("No completed transcript turns found.")
    return sorted(turns, key=lambda turn: turn["seconds"])
