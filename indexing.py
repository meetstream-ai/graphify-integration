"""Local structural Graphify indexing and read-only traversal."""
from collections import defaultdict
from datetime import datetime
from decimal import Decimal
from importlib.metadata import version, PackageNotFoundError
import json
from pathlib import Path
import re
import shutil
import subprocess
import sys

from transcript import Problem, clean

PIN = "0.9.130"
GRAPH = Path("docs/graphify-out/graph.json")
NO_ANSWER = {"answer": "Insufficient evidence.", "evidence": []}
DATE = r"(?:January|February|March|April|May|June|July|August|September|October|November|December) [1-9]\d?"
PERSON = r"[A-Za-z][A-Za-z'-]{0,39}"
DECISION = re.compile(
    rf"The launch deadline is (?:now )?({DATE})(st|nd|rd|th)?(?: because ([^.!?]+))?\.?", re.I
)
OWNER = re.compile(
    rf"(?:({PERSON}) (?:now )?owns the launch|The launch owner is (?:now )?({PERSON}))\.?", re.I
)
DEADLINE_UPDATE = re.compile(
    r"^(?:the )?(?:launch deadline|deadline for the launch) "
    r"(?:is|was|has|changed|moved|shifted|will|needs)\b|"
    r"^(?:we |they )?(?:changed|moved|shifted) the launch deadline\b", re.I
)
OWNER_UPDATE = re.compile(
    rf"^(?:(?:the )?(?:launch own(?:er|ership)|owner of the launch) "
    rf"(?:is|was|has|changed|moved|shifted|will|needs)\b|"
    rf"{PERSON}(?: now)? owns the launch\b|"
    r"the launch (?:has a new owner|changed owners)\b)", re.I
)
TOPIC_END = r"(?=$|[,.!;]| (?:anymore|any longer|and|because|yet|now)\b)"
DEADLINE_CANCELLED = re.compile(
    r"^(?:(?:we|they) (?:no longer have|do not have|don['’]t have) (?:a|the) launch deadline|"
    r"there is no (?:longer a )?launch deadline|"
    r"(?:(?:we|they) (?:have )?)?(?:cancelled|canceled|withdrew|withdrawn) the launch deadline|"
    r"(?:the )?(?:launch deadline|deadline for the launch) "
    rf"(?:no longer (?:applies|exists)|cancelled|canceled|withdrawn)){TOPIC_END}", re.I
)
OWNER_CANCELLED = re.compile(
    rf"^(?:{PERSON}(?: {PERSON}){{0,3}} (?:no longer owns|does not own|doesn['’]t own) the launch|"
    r"(?:(?:we|they) (?:have )?)?(?:cancelled|canceled|withdrew|withdrawn) "
    r"the launch (?:ownership|owner assignment)|"
    r"(?:the )?launch (?:ownership|owner(?: assignment)?) "
    rf"(?:(?:is|was|has been) )?(?:cancelled|canceled|withdrawn)){TOPIC_END}", re.I
)
LAUNCH_CANCELLED = re.compile(
    r"^(?:the )?launch (?:(?:is|was|has been) )?(?:cancelled|canceled|withdrawn)\b|"
    r"^(?:(?:we|they) (?:have )?)?(?:cancelled|canceled|withdrew|withdrawn) the launch[.!]?$", re.I
)
UNNAMED = set("anyone everyone he i it nobody no-one she somebody someone tbd they unassigned "
              "undecided unknown we who whoever you".split())
SENTENCES = re.compile(r"(?<=[.!?])\s+")
CONDITIONAL = re.compile(r"\b(?:if|unless|maybe|perhaps|tentatively|subject to)\b", re.I)
LEGACY_DECISION = re.compile(
    rf"The launch deadline is (?:now )?({DATE})(?: because ([^.!?]+))?\."
    rf"(?: ({PERSON}) owns the launch\.)?", re.I
)
LEGACY_OWNER = re.compile(rf"({PERSON}) owns the launch\.", re.I)


def date_value(date, suffix=None):
    try:
        day = datetime.strptime(date + " 2000", "%B %d %Y").day
    except ValueError:
        return None
    expected = "th" if 11 <= day <= 13 else {1: "st", 2: "nd", 3: "rd"}.get(day % 10, "th")
    if suffix and suffix.lower() != expected:
        return None
    return date.title()


def claim(text, legacy=False):
    if legacy:
        match = LEGACY_DECISION.fullmatch(text)
        if match and date_value(match[1]):
            return dict(zip(("deadline", "reason", "owner"), match.groups()))
        match = LEGACY_OWNER.fullmatch(text)
        return {"owner": match[1]} if match else {}
    result = {}
    for sentence in SENTENCES.split(text):
        if sentence.endswith("?"):
            continue
        conditional = CONDITIONAL.search(sentence)
        if not conditional:
            if LAUNCH_CANCELLED.match(sentence):
                result.update(deadline=None, reason=None, owner=None)
                continue
            if DEADLINE_CANCELLED.match(sentence):
                result.update(deadline=None, reason=None)
                continue
            if OWNER_CANCELLED.match(sentence):
                result["owner"] = None
                continue
        if DEADLINE_UPDATE.match(sentence):
            match = DECISION.fullmatch(sentence)
            date = date_value(match[1], match[2]) if match and not conditional else None
            reason = match[3] if date else None
            if not date or date != result.get("deadline") or reason:
                result.update(deadline=date, reason=reason)
        elif OWNER_UPDATE.match(sentence):
            match = OWNER.fullmatch(sentence)
            owner = (match[1] or match[2]) if match else None
            result["owner"] = owner if owner and owner.casefold() not in UNNAMED else None
    return result


def stamp(seconds):
    minutes, secs = divmod(round(seconds * 1000), 60000)
    return f"{minutes:02d}:{secs//1000:02d}.{secs%1000:03d}"


def render(project, meeting, source, previous, legacy=False):
    title = f"Meeting {meeting}"
    lines = ["# " + title, "", f"Project {project} | Started {source['started']}", ""]
    if previous:
        lines += [f"[Previous meeting]({previous}.md)", ""]
    headings = []
    for i, turn in enumerate(source["turns"], 1):
        tags = " ".join(k for k, v in claim(turn["excerpt"], legacy=legacy).items() if v)
        label = f"Turn {i:04d} " + ("launch " + tags if tags else "excerpt")
        seconds = turn["seconds"]
        exact_offset = format(Decimal(str(seconds)), "f")
        offset = f"{seconds:g}" if legacy else exact_offset
        ref = f"{project}/{meeting}#t={offset}-{i}"
        evidence = legacy_turn(turn) if legacy else turn
        exact = f"{project}/{meeting}#t={exact_offset}-{i}"
        headings.append((label, f"L{len(lines)+1}", {**evidence, "meeting": meeting,
                         "timestamp": stamp(seconds), "source": exact}))
        lines += ["## " + label, "", f"    {ref} | {stamp(turn['seconds'])} | {turn['speaker']}",
                  "    " + turn["excerpt"], ""]
    return "\n".join(lines), title, headings


def legacy_turn(turn):
    # Old redaction could leave an unknown suffix after the marker.
    safe = turn.copy()
    for key in ("speaker", "excerpt"):
        value = turn[key]
        safe[key] = "[redacted]" if "[redacted]" in value else clean(value)
    return safe


def order(sources):
    return sorted(sources, key=lambda key: (sources[key]["started"], key))


def build(folder, project, sources):
    docs = folder / "docs"
    docs.mkdir()
    previous = None
    for meeting in order(sources):
        content, _, _ = render(project, meeting, sources[meeting], previous)
        (docs / (meeting + ".md")).write_text(content, encoding="utf-8")
        previous = meeting
    if not sources:
        return
    try:
        if version("graphifyy") != PIN:
            raise Problem("Wrong Graphify version. Install requirements.txt.")
        subprocess.run(
            [sys.executable, "-I", "-B", "-m", "graphify", "update", "docs", "--no-cluster"],
            cwd=folder, env={"HOME": str(folder), "TMPDIR": str(folder),
                             "PATH": "/usr/bin:/bin", "LC_ALL": "C", "PYTHONUTF8": "1"},
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            timeout=60, check=True,
        )
        result = folder / GRAPH
        if not result.is_file() or result.stat().st_size > 32_000_000:
            raise Problem("Missing or oversized Graphify output.")
        graph = result.read_bytes()
        # Keep just the original graph, without caches or machine-specific metadata.
        shutil.rmtree(result.parent)
        result.parent.mkdir()
        result.write_bytes(graph)
        traverse(folder, project, sources)
    except (PackageNotFoundError, OSError, subprocess.SubprocessError):
        raise Problem("Graphify build failed. Check the pinned install and retry.") from None


def traverse(folder, project, sources, legacy=False):
    """Follow actual page -> heading -> turn edges and verify each source location."""
    if not sources:
        return []
    graph = json.loads((folder / GRAPH).read_bytes())
    nodes = {n["id"]: n for n in graph["nodes"]}
    links = defaultdict(list)
    for link in graph["links"]:
        if link["confidence"] == "EXTRACTED":
            links[link["source"], link["relation"]].append(link["target"])
    pages = {n["source_file"]: n["id"] for n in nodes.values() if n["node_kind"] == "page"}
    result = []
    previous = None
    for meeting in order(sources):
        path = f"docs/{meeting}.md"
        content, title, headings = render(project, meeting, sources[meeting], previous, legacy=legacy)
        if (folder / path).read_text(encoding="utf-8") != content:
            raise Problem("Meeting document changed. Rebuild the project.")
        page = pages[path]
        if previous and pages[f"docs/{previous}.md"] not in links[page, "references"]:
            raise Problem("Missing Graphify meeting reference.")
        parent, = links[page, "contains"]
        if nodes[parent]["label"] != title:
            raise Problem("Unexpected meeting heading.")
        locations = {(nodes[k]["source_file"], nodes[k]["source_location"], nodes[k]["label"])
                     for k in links[parent, "contains"]}
        for label, line, evidence in headings:
            if (path, line, label) not in locations:
                raise Problem("Missing Graphify source edge.")
            result.append({**evidence, "location": f"{path}:{line}"})
        previous = meeting
    return result


def recall(evidence, question, search=False):
    question = " ".join(question.casefold().split()).rstrip("?")
    if not question or len(question) > 160:
        return NO_ANSWER
    if search:
        hits = [e for e in reversed(evidence) if question in e["excerpt"].casefold()][:5]
        return {"answer": "Matching excerpts.", "evidence": hits} if hits else NO_ANSWER
    history = [(claim(e["excerpt"]), e) for e in evidence]
    dates = [(c, e) for c, e in history if "deadline" in c]
    owners = [(c, e) for c, e in history if "owner" in c]
    has_owner = owners and owners[-1][0]["owner"]
    if question in ("owner", "who owns the launch", "who owns it"):
        if not has_owner:
            return NO_ANSWER
        c, e = owners[-1]
        return {"answer": f"{c['owner']} owns the launch.", "evidence": [e]}
    if not dates or not dates[-1][0]["deadline"]:
        return NO_ANSWER
    current, latest = dates[-1]
    first = len(dates) - 1
    while first and dates[first - 1][0]["deadline"] == current["deadline"]:
        first -= 1
    earlier = dates[first - 1] if first and dates[first - 1][0]["deadline"] else None
    if question in ("why", "why did the launch deadline change", "why did it change"):
        if earlier:
            for decision, source in reversed(dates[first:]):
                if decision["reason"]:
                    return {"answer": "Because " + decision["reason"] + ".", "evidence": [source, earlier[1]]}
        return NO_ANSWER
    change = question in ("what changed", "what changed about the launch")
    if not change and question not in (
        "deadline", "what is the launch deadline", "what is the current launch deadline",
        "what is the current deadline", "when is the launch", "what is the launch deadline and who owns it",
    ):
        return NO_ANSWER
    if question == "what is the launch deadline and who owns it" and not has_owner:
        return NO_ANSWER
    citations = [latest]
    answer = f"Launch deadline: {current['deadline']}."
    if earlier:
        answer += f" Previously {earlier[0]['deadline']}."
        citations.append(earlier[1])
    elif change:
        return NO_ANSWER
    if has_owner:
        owner, source = owners[-1]
        answer += f" {owner['owner']} owns the launch."
        if source not in citations:
            citations.append(source)
    return {"answer": answer, "evidence": citations}
