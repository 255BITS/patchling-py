# Patchling MCP server

Apply a patch from your editor, ask Patchling to generate an edit, or find the files relevant to a goal. The server speaks MCP over stdio. It requires Python 3.10+, Git, and a POSIX environment such as Linux, macOS, or WSL.

<!-- mcp-name: io.github.255BITS/patchling-mcp -->

## Connect a client

Choose the physical absolute path to the project this server may edit (`pwd -P` inside the project). Replace `/abs/project` in the examples with that path. The server requires `--root` at startup. A client tool call cannot change it.

Use a checkout of [patchling-py](https://github.com/255BITS/patchling-py) and `uvx`. Replace `/abs/patchling-py` with the absolute path to your checkout. This directory supplies the server code. It is separate from the project the server can edit. Check that the server starts and prints its options.

```sh
uvx --from /abs/patchling-py/mcp-server patchling-mcp --help
```

This uses the server from the checkout and resolves its Patchling library dependency from the package index. Model defaults come from that library. Patchling 0.9.9 uses `tencent/hy4-flash` for generation, repair and filtering. Set `PATCHLING_MODEL` and `PATCHLING_FILTER_MODEL` to choose alternatives. To use the library from the same checkout, add `--with-editable /abs/patchling-py` before `--from` in the client commands below. Try the full command first.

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
| `apply_patch` | `diff` and exactly one of `paths` or `files` | With `paths`, edit the selected workspace files and return `changed`. With a `files` map, return `changed` and the updated map in memory. |
| `generate_and_apply` | `goal`, `paths` | Send selected text to the model, validate its diff against the same paths, apply it, and return `diff` and `changed`. |
| `filter_relevant` | `goal`, `paths` | Ask the relevance model about the selected files and return matching `paths` in input order. |

Try this `apply_patch` call in MCP Inspector. It runs in memory and needs no model key:

```json
{
  "diff": "--- a/note.txt\n+++ b/note.txt\n@@ -1 +1 @@\n-old\n+new\n",
  "files": {"note.txt": "old\n"}
}
```

The result includes `"changed": ["note.txt"]` and the in-memory text `"new\n"`. The workspace stays untouched.

For a workspace edit, put `old` followed by a newline in `note.txt` under the chosen root. Replace the entire `"files"` entry with `"paths": ["note.txt"]`. **This writes to the workspace.** The server reads the current text on each call. After a successful edit, read the new version before sending another patch.

Select exact relative file names, including any intended new files. Their parent directories must exist. For an in-memory creation, declare the new name with a JSON `null` value. Deletions omit the key from the returned map. The server expects one unified section per selected target. A creation needs a missing file and a deletion needs an existing file. Other selected files may be left unchanged.

Git applies standard hunks in a private scratch directory. On a context mismatch Patchling tries its deterministic appliers, then its model-assisted rewrite with output checks. For model use, provide `PATCHLING_LLM_API_KEY` in the server process environment through your client's local configuration. `PATCHLING_LLM_BASE_URL`, `PATCHLING_MODEL`, `PATCHLING_SMARTAPPLY_MODEL`, and `PATCHLING_FILTER_MODEL` configure the provider and models. A configured key allows an ambiguous `apply_patch` call to send the affected file and hunk to the provider. Review the selected paths before approving a tool call.

The server accepts unified text diffs with paired file headers, including creations and deletions. It refuses path escapes, symlinks, hard-linked files, Git metadata directories, renames, and mode-only changes. Each call accepts up to 128 paths and 16 MiB of selected UTF-8 text. Before writing, the server checks for intervening edits and stages replacements. Replacements are atomic per file. Use a workspace controlled by the operator.

## Recover from a failed request

A blank key stops a model request locally. After a 401 or 403, check the server key and model access. A 402 calls for a balance check. Keep keys in the server environment. Restart the server after changing that environment. The 0.9.6 relevance filter reports a general classification error when a provider rejects a request. Patchling 0.9.7 reports the rejection status separately.

If the model returns no patch, check the goal and selected paths. For a truncated reply, reduce the edit size or check the model's output limit. These failures happen before the server writes files. Read the current files before retrying, especially if an editor was open during the call.

## Inspect locally

```sh
npx @modelcontextprotocol/inspector --cli uvx --from /abs/patchling-py/mcp-server patchling-mcp --root /abs/project --method tools/list
```
