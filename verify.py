"""Reproduce the synthetic walkthrough in an isolated temporary copy."""
import json
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory

ROOT = Path(__file__).resolve().parent


def verify(work):
    env = {"HOME": str(work), "TMPDIR": str(work), "PATH": "/usr/bin:/bin", "PYTHONUTF8": "1"}
    for module in ("connector.py", "indexing.py", "transcript.py"):
        shutil.copyfile(ROOT / module, work / module)
    for folder, files in {
        "fixtures": ("atlas.json", "plan.json", "review.json", "harbor.json", "harbor-plan.json",
                     "qa.json", "qa-call.json"),
    }.items():
        (work / folder).mkdir(parents=True)
        for name in files:
            shutil.copyfile(ROOT / folder / name, work / folder / name)

    def command(*args):
        print("$ python", shlex.join(args), flush=True)
        proc = subprocess.run([sys.executable, "-B", *args], cwd=work, env=env,
                              capture_output=True, text=True, timeout=90)
        if proc.returncode:
            raise SystemExit("Verification command failed.")
        print(proc.stdout.strip(), flush=True)
        return proc.stdout

    def cli(*args):
        return json.loads(command("connector.py", *args))

    def docs(project):
        base = work / ".local" / project
        return base / (base / "CURRENT").read_text() / "docs"

    command("-m", "graphify", "--version")
    assert cli("sync")["updated"] == 2
    assert cli("sync")["updated"] == 0
    shutil.copytree(docs("atlas"), work / "atlas" / "docs")
    graph = "atlas/docs/graphify-out/graph.json"
    raw = command("-m", "graphify", "query", "deadline", "--graph", graph)
    assert "references" in raw and "deadline" in raw
    result = cli("ask", "What changed?")
    assert [e["seconds"] for e in result["evidence"]] == [74.25, 8.25]
    assert "December 19" in result["answer"] and "Mira" in result["answer"]
    assert cli("ask", "Who owns the launch?")["answer"] == "Mira owns the launch."
    assert "accessibility" in cli("ask", "Why did the launch deadline change?")["answer"]
    assert not cli("ask", "What is the budget?")["evidence"]
    assert cli("--project", "harbor", "sync")["updated"] == 1
    assert not cli("--project", "harbor", "ask", "What changed?")["evidence"]
    qa = ["--project", "qa", "--config", "fixtures/qa.json"]
    assert cli(*qa, "sync")["updated"] == 1
    first = cli(*qa, "search", "blue notebook")
    assert first["evidence"][0]["seconds"] == 21
    assert cli(*qa, "rebuild")["rebuilt"] == 1
    assert first == cli(*qa, "search", "blue notebook")
    assert cli(*qa, "sync")["updated"] == 0
    assert not cli("search", "blue notebook")["evidence"]
    assert cli("forget", "review")["meetings"] == 1
    assert cli("rebuild")["rebuilt"] == 1
    assert cli("ask", "deadline")["answer"] == "Launch deadline: December 12. Jules owns the launch."
    assert not cli("search", "Mira")["evidence"]
    print("PASS: fixture workflow and replay of a fictional QA transcript excerpt.")


if __name__ == "__main__":
    if not __debug__:
        raise SystemExit("Run Python with assertions enabled.")
    scratch = ROOT / ".scratch"
    scratch.mkdir(mode=0o700, exist_ok=True)
    with TemporaryDirectory(dir=scratch) as directory:
        verify(Path(directory))
