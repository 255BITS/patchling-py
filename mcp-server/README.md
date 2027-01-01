# Patchling MCP server

Apply a patch from your editor, ask Patchling to generate an edit, or find the files relevant to a goal. The server speaks MCP over stdio. It requires Python 3.10+, Git, and a POSIX environment such as Linux, macOS, or WSL.

<!-- mcp-name: io.github.255BITS/patchling-mcp -->

## Connect a client

Choose the physical absolute path to the project this server may edit (`pwd -P` inside the project). Replace `/abs/project` in the examples with that path. The server requires `--root` at startup. A client tool call cannot change it.

Use a checkout of [patchling-py](https://github.com/255BITS/patchling-py) and `uvx`. Replace `/abs/patchling-py` with the absolute path to your checkout. This directory supplies the server code. It is separate from the project the server can edit. Check that the server starts and prints its options.

```sh
uvx --from /abs/patchling-py/mcp-server patchling-mcp --help
```

This uses the server from the checkout and resolves its Patchling library dependency from the package index. Model defaults come from that library. Patchling 0.10.0 uses `tencent/hy4-flash` for generation, repair and filtering. Set `PATCHLING_MODEL` and `PATCHLING_FILTER_MODEL` to choose alternatives. To use the library from the same checkout, add `--with-editable /abs/patchling-py` before `--from` in the client commands below. Try the full command first.

```sh
uvx --with-editable /abs/patchling-py --from /abs/patchling-py/mcp-server patchling-mcp --root /abs/project
```

The server now waits for a client on standard input. Press Ctrl+C to stop the manual run before connecting your client. Restart the server after editing the checkout. Its build cache tracks changes to the server's Python files.

For **Claude Code**, run this in the project.

```sh
claude mcp add --transport stdio --scope local patchling -- uvx --from /abs/patchling-py/mcp-server patchling-mcp --root /abs/project
```

For **Cursor**, add this entry to the project's `.cursor/mcp.json`.

```json
{
  "mcpServers": {
    "patchling": {
      "command": "uvx",
      "args": ["--from", "/abs/patchling-py/mcp-server", "patchling-mcp", "--root", "/abs/project"]
    }
  }
}
```

For **Codex**, register the same stdio command.

```sh
codex mcp add patchling -- uvx --from /abs/patchling-py/mcp-server patchling-mcp --root /abs/project
```

## Call the tools

| Tool | Input | Result |
| --- | --- | --- |
| `apply_patch` | `diff`, exactly one of `paths` or `files`, and optional `local_only` | With `paths`, edit the selected workspace files and return `changed` and `methods`. With a `files` map, also return the updated map in memory. With `local_only: true`, never use a model. |
| `generate_and_apply` | `goal`, `paths` | Send selected text to the model, validate its diff against the same paths, apply it, and return `diff`, `changed` and `methods`. |
| `filter_relevant` | `goal`, `paths` | Ask the relevance model about the selected files and return matching `paths` in input order. |

Try this `apply_patch` call in MCP Inspector. It runs in memory and needs no model key:

```json
{
  "diff": "--- a/note.txt\n+++ b/note.txt\n@@ -1 +1 @@\n-old\n+new\n",
  "files": {"note.txt": "old\n"}
}
```

The result includes `"changed": ["note.txt"]`, `"methods": {"note.txt": "exact"}` and the in-memory text `"new\n"`. The workspace stays untouched.

For a workspace edit, put `old` followed by a newline in `note.txt` under the chosen root. Replace the entire `"files"` entry with `"paths": ["note.txt"]`. **This writes to the workspace.** The server reads the current text on each call. After a successful edit, read the new version before sending another patch.

Select exact relative file names, including any intended new files. Their parent directories must exist. For an in-memory creation, declare the new name with a JSON `null` value. Deletions omit the key from the returned map. The server expects one unified section per selected target. A creation needs a missing file and a deletion needs an existing file. Other selected files may be left unchanged.

Patchling first matches all context and removed lines exactly. On a mismatch it tries its other deterministic appliers, then its model-assisted rewrite with output checks. For model use, provide `PATCHLING_LLM_API_KEY` in the server process environment through your client's local configuration. `PATCHLING_LLM_BASE_URL`, `PATCHLING_MODEL`, `PATCHLING_SMARTAPPLY_MODEL`, and `PATCHLING_FILTER_MODEL` configure the provider and models. With a configured key, an `apply_patch` call that does not match locally sends the affected file and patch to the provider. Review the selected paths before approving a tool call.

Pass `"local_only": true` to `apply_patch` to stop before any model request. The same local steps run. If a hunk still does not match, nothing changes and the result describes the first unresolved hunk:

```json
{"changed": [], "error": {"code": "no_match", "path": "note.txt", "reason": "deletion_mismatch", "source_line": 2}}
```

`code` is `no_match`, `ambiguous` or `invalid_patch`. `reason` and `source_line` can be `null`. A diff that stops inside its last hunk has the reason `malformed_hunk`. So has one that adds only lines starting with `+ `, because that looks like a doubled marker. Keep Git's `index` line to prove that it is not. An edit that is already in place is not an error and leaves `changed` empty. Unselected paths, malformed diffs and conflicting creations or deletions still fail the tool call.

The server accepts unified text diffs with paired file headers, including creations and deletions. It refuses path escapes, symlinks, hard-linked files, Git metadata directories, renames, and mode-only changes. Each call accepts up to 128 paths and 16 MiB of selected UTF-8 text. Before writing, the server checks for intervening edits and stages replacements. Replacements are atomic per file. Use a workspace controlled by the operator.

`methods` tells how each file in the patch matched:

| Method | Meaning |
| --- | --- |
| `exact` | All context and removed lines matched, possibly at another line number. If the file holds them more than once, the line number named the place |
| `line_number` | An insertion had no context, so only its line number placed it. Compare the edit with the file |
| `adapted` | Some context or names differed, for example around a comment the patch lacks. Compare the edit with the file |
| `anchored` | Some hunks were already applied |
| `satisfied` | The whole patch is already applied |
| `model` | A model rewrote the file |

**An insertion without context is added again each time.** With context, the server reports the second attempt as `satisfied`, or refuses it as `ambiguous` without a model request. If its old lines occur a second time in the file, it can still edit that place.

Review the changed files after each call. A `files` call returns the updated text without writing, so it can serve as a preview.

## Recover from a failed request

Without a key, an unmatched patch fails with its code, path, reason and source line. The missing key is mentioned after that. A blank key stops a model request locally. After a 401 or 403, check the server key and model access. A 402 calls for a balance check. Keep keys in the server environment. Restart the server after changing that environment. The 0.9.6 relevance filter reports a general classification error when a provider rejects a request. Patchling 0.9.7 reports the rejection status separately.

If the model returns no patch, check the goal and selected paths. For a truncated reply, reduce the edit size or check the model's output limit. These failures happen before the server writes files. Read the current files before retrying, especially if an editor was open during the call.

## Inspect locally

After `python -m pip install ./mcp-server` in a checkout, start the server without `uvx` or `npx` as `patchling-mcp --root /abs/project`. This script uses the installed server to make one offline call. It runs in memory.

```python
import asyncio

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

SERVER = StdioServerParameters(command="patchling-mcp", args=["--root", "/abs/project"])
CALL = {
    "diff": "--- a/note.txt\n+++ b/note.txt\n@@ -1 +1 @@\n-old\n+new\n",
    "files": {"note.txt": "old\n"},
    "local_only": True,
}


async def main():
    async with stdio_client(SERVER) as streams, ClientSession(*streams) as session:
        await session.initialize()
        result = await session.call_tool("apply_patch", CALL)
        print(result.structuredContent)


asyncio.run(main())
```

It prints `{'changed': ['note.txt'], 'methods': {'note.txt': 'exact'}, 'files': {'note.txt': 'new\n'}}`.

To list the tools with MCP Inspector, which `npx` may download:

```sh
npx @modelcontextprotocol/inspector --cli uvx --from /abs/patchling-py/mcp-server patchling-mcp --root /abs/project --method tools/list
```
