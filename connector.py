"""MeetStream × Graphify. Run python connector.py --help."""
import argparse
from contextlib import contextmanager
from datetime import datetime, timezone
import fcntl
import json
import os
from pathlib import Path
import re
import shutil
import sys
import tempfile

import indexing
from transcript import Problem, clean, digest, fetch, normalize, read, valid_id

ROOT = Path(__file__).resolve().parent
DATA = ROOT / ".local"
GENERATION = re.compile(r"gen-[a-z0-9_]{8}")


def approvals(path, project):
    config = read(path)
    if config["project"] != project:
        raise Problem("Project does not match the approval file.")
    approved = {}
    denied = set()
    identities = set()
    started = set()
    for name, item in config["meetings"].items():
        valid_id(name)
        if item.get("approved") is False:
            denied.add(name)
            continue
        if item.get("approved") is not True:
            raise Problem("Set approved to true or false for each meeting.")
        start = datetime.fromisoformat(item["started"])
        if start.tzinfo is None:
            raise Problem("Meeting start must include a time zone.")
        when = start.astimezone(timezone.utc).isoformat()
        if ("bot_id" in item) == ("file" in item):
            raise Problem("Choose a bot ID or a local transcript for each meeting.")
        if "bot_id" in item:
            if not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", item["bot_id"]):
                raise Problem("Invalid bot ID.")
            value = item["bot_id"]
            kind = "bot"
        else:
            if not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,95}\.json", item["file"]):
                raise Problem("Use a JSON filename beside the approval file.")
            value = path.resolve().parent / item["file"]
            kind = "file"
        transcript_id = item.get("transcript_id")
        if "transcript_id" in item and (
            kind != "bot" or not isinstance(transcript_id, str)
            or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", transcript_id)
        ):
            raise Problem("An exact transcript ID requires an approved bot and a valid job ID.")
        identity = digest(f"{kind}/{value.name if kind == 'file' else value}")
        if identity in identities or when in started:
            raise Problem("Each meeting needs a distinct source and start time.")
        identities.add(identity)
        started.add(when)
        approved[name] = dict(kind=kind, value=value, identity=identity, started=when,
                              legacy_identity=digest(f"{kind}/{value}"), transcript_id=transcript_id)
    return approved, denied


def source_matches(item, identity):
    return identity in (item["identity"], item["legacy_identity"])


@contextmanager
def locked(project, *, wait=True):
    base = DATA / valid_id(project)
    for path in (DATA, base):
        path.mkdir(mode=0o700, exist_ok=True)
        if path.is_symlink() or path.stat().st_uid != os.getuid() or path.stat().st_mode & 0o077:
            raise Problem("Use a private, owner-only project directory.")
    with (base / "lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX if wait else fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield base


def replace(path, text):
    temp = path.with_suffix(".new")
    temp.write_text(text, encoding="utf-8")
    os.replace(temp, path)


def current(base):
    pointer = base / "CURRENT"
    if not pointer.exists():
        return None, {}, False
    name = pointer.read_text()
    folder = base / name
    if not GENERATION.fullmatch(name) or folder.is_symlink():
        raise Problem("Invalid project generation.")
    state = json.loads((folder / "sources.json").read_bytes())
    if state["project"] != base.name:
        raise Problem("Wrong project in local state.")
    schema = state.get("format", 1)
    if schema not in (1, 2):
        raise Problem("Unsupported project generation.")
    return folder, state["sources"], schema == 1


def publish(base, sources):
    if len(sources) > 100 or sum(len(m["turns"]) for m in sources.values()) > 10000:
        raise Problem("Limit this sample to 100 meetings and 10,000 turns.")
    state = json.dumps({"project": base.name, "sources": sources, "format": 2}, ensure_ascii=False)
    if len(state.encode()) > 16_000_000:
        raise Problem("Project exceeds the 16 MB normalized data limit.")
    stage = Path(tempfile.mkdtemp(prefix="gen-", dir=base))
    try:
        (stage / "sources.json").write_text(state, encoding="utf-8")
        indexing.build(stage, base.name, sources)
        replace(base / "CURRENT", stage.name)
    except BaseException:
        shutil.rmtree(stage, ignore_errors=True)
        raise
    for old in base.iterdir():
        if old != stage and GENERATION.fullmatch(old.name) and old.is_dir() and not old.is_symlink():
            try:
                shutil.rmtree(old)
            except OSError:
                raise Problem("New graph active. Old local files remain. Retry rebuild.") from None
    return stage


def run(args, *, live_turns=None, caller=None, live_binding=None):
    project = valid_id(args.project)
    path = args.config or ROOT / "fixtures" / f"{project}.json"
    with locked(project, wait=caller is None) as base:
        folder, sources, legacy = current(base)
        tombstone = base / "revoked.json"
        revoked = json.loads(tombstone.read_bytes()) if tombstone.exists() else {}
        if args.command == "forget":
            meeting = valid_id(args.meeting)
            if meeting not in sources and meeting not in revoked:
                raise Problem("Unknown meeting. No data removed.")
            if meeting in sources:
                revoked[meeting] = sources[meeting]["identity"]
                if legacy:
                    try:
                        allowed, _ = approvals(path, project)
                        item = allowed.get(meeting)
                        if item and source_matches(item, revoked[meeting]):
                            revoked[meeting] = item["identity"]
                    except (Problem, OSError, KeyError, AttributeError, ValueError, TypeError, OverflowError):
                        pass  # Revocation by meeting ID works without the old approval file.
                replace(tombstone, json.dumps(revoked))
            remaining = {k: v for k, v in sources.items() if k not in revoked}
            if legacy:
                remaining = {k: {**v, "turns": [indexing.legacy_turn(t) for t in v["turns"]]}
                             for k, v in remaining.items()}
            publish(base, remaining)
            return {"removed": meeting, "meetings": len(remaining)}

        allowed, denied = approvals(path, project)
        if caller is not None:
            meeting, bot, started = caller
            item = allowed.get(meeting)
            if (not item or item["kind"] != "bot" or item["value"] != bot
                    or item["started"] != started or meeting in revoked
                    or any(source_matches(item, old) for old in revoked.values())):
                raise PermissionError("Caller is outside the active approval.")
        active = {k: v for k, v in sources.items()
                  if k in allowed and k not in revoked and source_matches(allowed[k], v["identity"])
                  and v["started"] == allowed[k]["started"]
                  and not any(source_matches(allowed[k], old) for old in revoked.values())}
        if args.command in ("ask", "search"):
            if not active:
                return indexing.NO_ANSWER
            events = indexing.traverse(folder, project, sources, legacy=legacy)
            return indexing.recall([e for e in events if e["meeting"] in active],
                                   args.question, search=args.command == "search")
        if args.command == "status":
            return {"project": project, "meetings": len(active), "needs_rebuild": legacy or sources != active,
                    "graph": str((folder / indexing.GRAPH).relative_to(ROOT))
                    if folder and active and active == sources and not legacy else None}
        if any(k not in active and k not in denied and k not in revoked for k in sources):
            raise Problem("Stored meeting missing or changed in approvals. Restore it, mark it denied, or forget it.")
        for key, item in allowed.items():
            if any(k != key and source_matches(item, row["identity"]) for k, row in sources.items()):
                raise Problem("An approved source already belongs to another meeting.")
        if legacy or any(v["identity"] != allowed[k]["identity"] for k, v in active.items()):
            active = {
                k: {**v, "identity": allowed[k]["identity"],
                    "turns": [indexing.legacy_turn(t) for t in v["turns"]] if legacy else v["turns"]}
                for k, v in active.items()
            }
        if args.command == "rebuild":
            publish(base, active)
            return {"rebuilt": len(active)}
        requested = list(dict.fromkeys(args.meetings))
        if not requested:
            requested = [k for k, v in allowed.items() if v["kind"] == "file" and k not in revoked]
        if not requested:
            raise Problem("No local sources. Supply explicit approved meeting IDs.")
        for key in requested:
            if (key not in allowed or key in revoked
                    or any(source_matches(allowed[key], old) for old in revoked.values())):
                raise Problem("Unapproved or revoked meeting.")
            if allowed[key]["kind"] == "bot" and not args.live:
                raise Problem("Fetching a bot requires explicit meeting IDs and --live.")
        if live_turns is not None:
            key, = requested
            item = allowed[key]
            if item["kind"] != "bot" or (item["value"], item["started"]) != live_binding:
                raise Problem("Live delivery requires the original approved bot.")
            prior = active.get(key)
            if prior and not prior.get("provisional"):
                return {"updated": 0}
            turns = (prior["turns"] if prior else []) + live_turns
            unique = {(turn["seconds"], turn["speaker"], turn["excerpt"]): turn for turn in turns}
            if len(unique) > 2000:
                raise Problem("Live transcript exceeds 2,000 turns.")
            merged = [unique[k] for k in sorted(unique)]
            if prior and merged == prior["turns"]:
                return {"updated": 0}
            active[key] = {"identity": item["identity"], "started": item["started"],
                           "turns": merged, "provisional": True}
            publish(base, active)
            return {"updated": 1}

        changed = 0
        for key in requested:
            item = allowed[key]
            if item["kind"] == "file":
                rows = read(item["value"])
            elif item["transcript_id"] is None:
                rows = fetch(item["value"])
            else:
                rows = fetch(item["value"], transcript_id=item["transcript_id"])
            source = dict(identity=item["identity"], started=item["started"], turns=normalize(rows))
            changed += int(active.get(key) != source)
            active[key] = source
        if legacy or active != sources:
            publish(base, active)
        else:
            indexing.traverse(folder, project, active)
        return {"updated": changed, "unchanged": len(requested) - changed, "meetings": len(active)}


class Parser(argparse.ArgumentParser):
    def error(self, message):
        raise Problem("Invalid arguments. Run connector.py --help.")


def main(argv=None):
    parser = Parser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--project", default="atlas", help="isolated project ID (default atlas)")
    parser.add_argument("--config", type=Path, help="approval file (default fixtures/PROJECT.json)")
    commands = parser.add_subparsers(required=True, dest="command")
    sync = commands.add_parser("sync", allow_abbrev=False,
                               help="import offline files or explicit approved bots")
    sync.add_argument("meetings", nargs="*")
    sync.add_argument("--live", action="store_true", help="allow an approved MeetStream GET")
    for name in ("ask", "search"):
        commands.add_parser(name, help="read-only, cited recall").add_argument("question")
    commands.add_parser("forget", help="revoke a meeting and rebuild").add_argument("meeting")
    commands.add_parser("rebuild", help="regenerate only from still-approved stored turns")
    commands.add_parser("status", help="show active count and relative graph path")
    try:
        result = run(parser.parse_args(argv))
        print(json.dumps(result, ensure_ascii=True, indent=2))
        return 0
    except Problem as exc:
        print("Error:", exc, file=sys.stderr)
    except (OSError, KeyError, AttributeError, ValueError, TypeError, OverflowError, RecursionError):
        print("Error: Invalid input or local state. Check approval, timestamps and files.", file=sys.stderr)
    return 2


if __name__ == "__main__":
    os.umask(0o077)
    sys.exit(main())
