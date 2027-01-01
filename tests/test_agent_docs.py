"""Keep the instructions for coding agents true: commands, paths and links."""

import asyncio
import json
import os
from pathlib import Path
import re
import shlex
import subprocess
import sys

import pytest

ROOT = Path(__file__).resolve().parents[1]
SKILL = ROOT / "skills/apply-patch/SKILL.md"
GUIDE = ROOT / "docs/agents.md"
MCP_GUIDE = ROOT / "mcp-server/README.md"
SITE = "https://gptdiff.255labs.xyz/"
REPO = "https://github.com/255BITS/patchling-py/blob/main/"

# The console script, with any attempt to reach a network turned into a failure.
OFFLINE = """
import sys

def deny_network(event, args):
    if event in ("socket.connect", "socket.getaddrinfo"):
        raise AssertionError(event)

sys.addaudithook(deny_network)
from patchling.gptpatch import main

sys.argv[0] = "patchling-apply"
sys.exit(main())
"""

STALE_NUMBERS = "--- a/f.txt\n+++ b/f.txt\n@@ -9,7 +9,7 @@\n a\n-old\n+new\n c\n"
STALE_DELETION = "--- a/f.txt\n+++ b/f.txt\n@@ -1,3 +1,3 @@\n a\n-older\n+new\n c\n"


def fences(page, language):
    return re.findall(rf"^```{language}\n(.*?)^```$", page.read_text(encoding="utf-8"), re.M | re.S)


def apply_commands(page):
    lines = [line for block in fences(page, "sh") for line in block.splitlines()]
    return [line for line in lines if line.startswith("patchling-apply ")]


@pytest.fixture
def run(tmp_path):
    project = tmp_path / "project"
    project.mkdir()
    target = project / "f.txt"
    target.write_text("a\nold\nc\n")
    # A configured key proves that the commands stay offline by choice.
    env = {**os.environ, "PATCHLING_LLM_API_KEY": "fake", "PYTHONUTF8": "1"}

    def call(command, patch, source=None):
        if source is not None:
            target.write_text(source)
        (tmp_path / "change.patch").write_text(patch)
        result = subprocess.run([sys.executable, "-c", OFFLINE, *shlex.split(command)[1:]],
                                cwd=project, env=env, capture_output=True, encoding="utf-8")
        assert result.stdout.startswith("{"), result.stderr
        return result.returncode, json.loads(result.stdout), target.read_text()

    return call


@pytest.mark.parametrize("page", [SKILL, GUIDE], ids=["skill", "guide"])
def test_documented_commands_check_then_apply_offline(run, page):
    check, write = apply_commands(page)
    assert "--check" in check and "--local-only" in write

    status, receipt, text = run(check, STALE_NUMBERS)
    assert (status, receipt["ok"], text) == (0, True, "a\nold\nc\n")
    assert receipt["hunks"][0]["status"] == "matched"
    # The documented trap: a successful check lists nothing as changed.
    assert receipt["apply"]["changed"] == [] and receipt["apply"]["unchanged"] == ["f.txt"]

    status, receipt, text = run(write, STALE_NUMBERS)
    assert (status, receipt["apply"]["changed"], text) == (0, ["f.txt"], "a\nnew\nc\n")
    assert receipt["repair"]["requests"] == 0

    status, receipt, _ = run(check, STALE_NUMBERS)
    assert (status, receipt["hunks"][0]["status"]) == (0, "satisfied")


def test_skill_reads_a_mismatch(run):
    for command in apply_commands(SKILL):
        status, receipt, text = run(command, STALE_DELETION)
        hunk = receipt["hunks"][0]
        assert (status, receipt["ok"], text) == (1, False, "a\nold\nc\n")
        assert (hunk["status"], hunk["reason"], hunk["source_line"]) == ("pending", "deletion_mismatch", 2)
        assert receipt["repair"]["requests"] == 0


@pytest.mark.parametrize("patch, expected", [
    (STALE_DELETION.replace("a/f", "a/gone").replace("b/f", "b/gone"), [("pending", "no_anchor")]),
    ("--- /dev/null\n+++ b/f.txt\n@@ -0,0 +1 @@\n+x\n", [("pending", "file_operation_conflict")]),
    ("f.txt\n<<<<<<< SEARCH\nzzz\n=======\ny\n>>>>>>> REPLACE\n", [("pending", "search_mismatch")]),
    (STALE_DELETION + "--- a/f.txt\n+++ b/f.txt\n@@ -1,2 +1,2 @@\n a\n-new\n+x\n",
     [("pending", "deletion_mismatch"), ("blocked", "prior_section")]),
    ("no edit here\n", []),
])
def test_skill_describes_each_failure(run, patch, expected):
    status, receipt, text = run(apply_commands(SKILL)[0], patch)
    assert (status, receipt["ok"], text) == (1, False, "a\nold\nc\n")
    seen = [(hunk["status"], hunk["reason"]) for hunk in receipt["hunks"]]
    assert seen == expected
    skill = SKILL.read_text(encoding="utf-8")
    assert all(f"`{word}`" in skill for pair in seen for word in pair if word)


def test_skill_describes_ambiguous_and_adapted_matches(run):
    check = apply_commands(SKILL)[0]
    status, receipt, _ = run(check, STALE_NUMBERS, "a\nold\nc\n" * 2)
    assert (status, receipt["hunks"][0]["reason"]) == (1, "ambiguous_match")

    source = "def f(items):\n    total = 0\n    for item in items:\n        total += item\n    return total\n"
    patch = ("--- a/f.txt\n+++ b/f.txt\n@@ -1,5 +1,5 @@\n def g(items):\n     total = 1\n     for item in items:\n"
             "-        total += item\n+        total += item * 2\n     return result\n")
    status, receipt, text = run(check, patch, source)
    assert (status, receipt["ok"], receipt["hunks"][0]["method"], text) == (0, True, "adapted", source)


@pytest.mark.parametrize("source, hunk, expected", [
    ("a\nold\nextra\nc\n", " a\n-old\n+new\n c\n", ("pending", "unverified_gap")),
    ("old\nB\nb\n", "@ B\n-old\n+new\n", ("pending", "label_mismatch")),
    ("a\nb\nc\n", "-c\n+C\n@@\n-a\n+A\n", ("blocked", "overlapping_hunk")),
    ("a\nb\n", " a\n-b\n\\ No newline at end of file\n+B\n", ("pending", "newline_mismatch")),
])
def test_skill_describes_the_rarer_reasons(run, source, hunk, expected):
    header = "@@ @" if hunk.startswith("@ ") else "@@\n"
    status, receipt, _ = run(apply_commands(SKILL)[0], f"--- a/f.txt\n+++ b/f.txt\n{header}{hunk}", source)
    assert status == 1 and (receipt["hunks"][-1]["status"], receipt["hunks"][-1]["reason"]) == expected
    assert f"| `{expected[1]}` |" in SKILL.read_text(encoding="utf-8")


def test_one_sided_insertion_is_never_applied_twice(run):
    patch = "--- a/f.txt\n+++ b/f.txt\n@@ -1 +1,2 @@\n import os\n+import sys\n"
    check, write = apply_commands(SKILL)
    assert run(write, patch, "import os\n")[::2] == (0, "import os\nimport sys\n")
    for command in (check, write):
        status, receipt, text = run(command, patch)
        assert (status, receipt["ok"], text) == (1, False, "import os\nimport sys\n")
        assert (receipt["hunks"][0]["status"], receipt["hunks"][0]["reason"]) == ("pending", "ambiguous_match")


def test_mcp_never_repeats_an_insertion_beside_its_context():
    # The skill, the guide and the MCP README rely on this.
    patches = pytest.importorskip("patchling_mcp.patches")
    diff = "--- a/f.txt\n+++ b/f.txt\n@@ -1 +1,2 @@\n import os\n+import sys\n"
    with pytest.raises(patches.LocalMismatch) as refused:
        patches.plan(diff, {"f.txt": "import os\nimport sys\n"}, local_only=True)
    assert refused.value.details["code"] == "ambiguous"
    source = "import os\nimport sys\nimport time\n"
    assert patches.plan(diff + " import time\n", {"f.txt": source}, local_only=True) == ({}, {"f.txt": "satisfied"})


def test_skill_frontmatter():
    _, header, body = SKILL.read_text(encoding="utf-8").split("---\n", 2)
    fields = dict(line.split(": ", 1) for line in header.splitlines())
    assert fields.keys() == {"name", "description"}
    assert fields["name"] == SKILL.parent.name
    assert 0 < len(fields["description"]) <= 1024
    assert body.strip()


@pytest.mark.parametrize("page", [SKILL, GUIDE], ids=["skill", "guide"])
def test_documented_mcp_call(page, tmp_path):
    server = pytest.importorskip("patchling_mcp.server")
    workspace = pytest.importorskip("patchling_mcp.workspace")
    [call] = map(json.loads, fences(page, "json"))
    assert call["local_only"] is True
    note = tmp_path / "note.txt"
    note.write_bytes(b"old\n")
    root = workspace.open_root(tmp_path)
    try:
        mcp = server.create_server(root)
        _, result = asyncio.run(mcp.call_tool("apply_patch", call))
        assert (result, note.read_bytes()) == ({"changed": ["note.txt"], "methods": {"note.txt": "exact"}}, b"new\n")
        note.write_bytes(b"other\n")
        _, result = asyncio.run(mcp.call_tool("apply_patch", call))
        assert result["changed"] == [] and note.read_bytes() == b"other\n"
        assert result["error"].keys() == {"code", "path", "reason", "source_line"}
    finally:
        os.close(root)


def test_mcp_client_script(tmp_path):
    pytest.importorskip("patchling_mcp.server")
    [script] = fences(MCP_GUIDE, "python")
    start = "from patchling_mcp.server import main; main()"  # The console script may not be on PATH.
    script = script.replace('"patchling-mcp", args=[', f'{sys.executable!r}, args=["-c", {start!r}, ')
    script = script.replace("/abs/project", str(tmp_path))
    result = subprocess.run([sys.executable, "-c", script], cwd=tmp_path, capture_output=True, text=True, timeout=60)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() in MCP_GUIDE.read_text(encoding="utf-8")
    assert "note.txt" in result.stdout and not list(tmp_path.iterdir())


def test_agents_file_paths_exist():
    text = (ROOT / "AGENTS.md").read_text(encoding="utf-8")
    code = re.findall(r"`([^`\n]+)`", re.sub(r"^```.*?^```$", "", text, flags=re.M | re.S))
    paths = {word for word in code if re.fullmatch(r"[\w.-]+(/[\w.-]*)*", word)
             and ("/" in word or word.endswith((".md", ".py", ".yml", ".json", ".txt")))}
    paths.remove("test/fixtures/executor-contract.json")  # In the JavaScript repository.
    paths |= {link.split("#")[0] for link in re.findall(r"\]\((?!https?:)([^)]+)\)", text)}
    paths |= set(re.findall(r"\btests/\w+\.py", text))
    assert len(paths) > 15
    assert [path for path in sorted(paths) if not (ROOT / path).exists()] == []


def test_claude_file_only_imports_the_agents_file():
    assert (ROOT / "CLAUDE.md").read_text() == "@AGENTS.md\n"


def test_index_and_guide_links_resolve():
    index = (ROOT / "docs/llms.txt").read_text(encoding="utf-8")
    assert index.startswith("# ") and "\n> " in index
    text = index + GUIDE.read_text(encoding="utf-8") + SKILL.read_text(encoding="utf-8")
    links = [link.split("#")[0] for link in re.findall(r"\]\((https://[^)]+)\)", text)]
    for link in links:
        if link.startswith(SITE):
            page = link.removeprefix(SITE)
            assert (ROOT / "docs" / (page if page.endswith(".txt") else page.strip("/") + ".md")).is_file(), link
        elif link.startswith(REPO):
            assert (ROOT / link.removeprefix(REPO)).is_file(), link
    assert sum(link.startswith((SITE, REPO)) for link in links) > 10


def test_release_script_only_points_to_the_workflow():
    text = (ROOT / "release.sh").read_text()
    assert "publish.yml" in text
    assert not re.search(r"twine|git push|bump2version|\brm\b", text)
