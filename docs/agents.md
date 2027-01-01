# Use with coding agents

A coding agent often holds a diff that `git apply` rejects because a line number, a count or a context line is wrong. Patchling can match it offline and say exactly which line failed.

| Your setup | Use |
| --- | --- |
| The agent can run shell commands | [The command line](#command-line), or [the skill](#skill) that explains it |
| The agent connects to MCP servers | [`apply_patch` with `local_only`](#mcp-server) |
| You are writing the agent | [The library](#library) |

None of the steps on this page calls a model.

## Command line

Run these from the project root, with the patch saved outside it. The first command writes nothing.

```sh
patchling-apply --check --smart-match --anchored-context --diagnostics ../change.patch
patchling-apply --local-only --smart-match --anchored-context --diagnostics ../change.patch
```

Run the second command only if the first one prints `"ok": true`. For a failure, read `status`, `reason` and `source_line` of each entry in `hunks`. With `--check`, `apply.changed` is always empty, so do not use it to judge the result. If `hunks` is not empty and every entry is `satisfied`, the patch is already applied. The message on standard error then says so. The [recovery guide](recovery.md#read-the-receipt) explains the other fields.

**A repeated insertion is refused, not skipped.** If a hunk only adds lines, has context, and the lines are already there, the patch counts as applied or the reason is `ambiguous_match`. Look at the file. If the edit is there, stop. If the file needs the lines twice, show the first copy as context. Patchling 0.9.9, and 0.9.10 without `--anchored-context` or behind the MCP server, do not notice this and add the lines again. Search the file first when you use them.

**Keep `--check` or `--local-only` on every call.** Without them, Patchling 0.9.10 and earlier can send files to a paid model. Later versions do so only if you add `--repair`, `--local-first`, `--model-first`, `--dumb` or `--repair-pending`. See [the application methods](patchling-apply.md#pick-the-application-method).

## Skill

[`skills/apply-patch/SKILL.md`](https://github.com/255BITS/patchling-py/blob/main/skills/apply-patch/SKILL.md) gives an agent the steps above, what to do for each failure, and which commands need your permission. For Claude Code, copy it into your project. Replace `/abs/patchling-py` with the path to your checkout.

```sh
mkdir -p .claude/skills
cp -R /abs/patchling-py/skills/apply-patch .claude/skills/
```

For an agent without skills, link the file from your project's `AGENTS.md`.

## MCP server

[Connect the server](https://github.com/255BITS/patchling-py/blob/main/mcp-server/README.md#connect-a-client), then call `apply_patch` with `local_only`:

```json
{
  "diff": "--- a/note.txt\n+++ b/note.txt\n@@ -1 +1 @@\n-old\n+new\n",
  "paths": ["note.txt"],
  "local_only": true
}
```

The call writes to the selected files at once. If a hunk does not match, nothing changes and the result has an `error`. `methods` tells how each file matched. Review `git diff` afterwards, especially for a file marked `adapted`. To preview, send the current text as `files` in place of `paths`. That writes nothing. Without `local_only`, a mismatch can go to a model.

## Library

`apply_anchored` works on a dictionary of files and never calls a model. It returns a new dictionary or raises `ValueError`. Here the line number and counts are wrong, but the text fits in one place.

```python
from patchling import apply_anchored

files = {"settings.py": "DEBUG = False\nTIMEOUT = 10\nRETRIES = 3\n"}
diff = """--- a/settings.py
+++ b/settings.py
@@ -40,9 +40,9 @@
 DEBUG = False
-TIMEOUT = 10
+TIMEOUT = 30
 RETRIES = 3
"""
updated = apply_anchored(diff, files)
assert updated["settings.py"] == "DEBUG = False\nTIMEOUT = 30\nRETRIES = 3\n"
```

To see why a patch does not fit, use [`plan_anchored`](api.md#plan_anchored). To keep the hunks that fit and get the others back as a patch, use [`apply_partial`](api.md#apply_partial). To use the same calls from JavaScript or Rust, see [Swap runtimes](api.md#swap-runtimes). There are also [ready-made tools](https://github.com/255BITS/patchling-py/blob/main/examples/integrations/README.md) for the OpenAI Agents SDK, Claude Agent SDK and LangChain. Those can call a model.

An index of this documentation for agents is at [`/llms.txt`](https://gptdiff.255labs.xyz/llms.txt).
