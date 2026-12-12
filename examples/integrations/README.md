# Agent-framework tools

Use Patchling when your agent has a goal or a unified diff and your application owns the files. Give the adapter a mapping of relative paths to text. The two tools each take one string.

| Tool | Argument | What it does |
| --- | --- | --- |
| `patchling_edit_files` | `goal` | Sends the goal and supplied snapshot to the configured Patchling model, then applies its diff in memory. |
| `patchling_apply_diff` | `diff` | Applies a unified diff in memory. Clean hunks run locally. When local matching fails, `smartapply` may send the affected file and patch to the configured model. |

On success both return JSON. The `diff` field contains the input or generated diff. The `changes` field maps only changed paths to their proposed full text, or to `null` for a deletion. An existing diff that yields no changes returns an empty mapping.

```json
{"diff":"--- a/greeting.txt\n+++ b/greeting.txt\n@@ -1 +1 @@\n-hello\n+Hello\n","changes":{"greeting.txt":"Hello\n"}}
```

Supply files you are authorized to share with the configured models. Each call uses the snapshot taken when you construct the tools. The host reviews proposed changes, verifies target paths against its workspace, and authorizes writes or deletions. To build on approved changes, construct tools from the updated snapshot. Patchling reads model settings from `PATCHLING_MODEL`, `PATCHLING_LLM_BASE_URL` and `PATCHLING_LLM_API_KEY`.

## Recover from a failed call

An error leaves the snapshot untouched. If the model produced no file patch, check the goal and the files it can see. If you supplied a diff, check the file headers and hunks. A missing key or a rejected account requires attention from the host. Keep credentials out of the tool arguments.

- **OpenAI Agents** returns a short error message as tool output. Check for a JSON proposal with both fields before accepting an edit.
- **Claude Agent SDK** marks the result with `isError`. Check it before parsing the text.
- **LangChain** raises exceptions to the calling application when you invoke a tool directly. Handle them locally. Avoid relaying raw provider messages to a model.

For example, after approving the greeting above, build the next set of tools with `{"greeting.txt": "Hello\n"}`. The original tools still use `"hello\n"` even if your application has saved the change.

## OpenAI Agents SDK

```python
from agents import Agent
from patchling.integrations.openai_agents import create_tools

files = {"greeting.txt": "hello\n"}
agent = Agent(name="Editor", tools=create_tools(files))
```

From the repository root, run the example with a scripted agent model and a mocked Patchling model. It prints `Hello`. [Example](openai_tools.py)

```sh
python -m pip install '.[openai-agents]'
python examples/integrations/openai_tools.py
```

## Claude Agent SDK

```python
from claude_agent_sdk import ClaudeAgentOptions
from patchling.integrations.claude_agent_sdk import create_server

files = {"greeting.txt": "hello\n"}
options = ClaudeAgentOptions(
    tools=[],
    mcp_servers={"patchling": create_server(files)},
    allowed_tools=[
        "mcp__patchling__patchling_edit_files",
        "mcp__patchling__patchling_apply_diff",
    ],
)
```

Pass `options` to `ClaudeSDKClient` for a live agent. The offline example calls the registered server through an in-memory MCP client, mocks Patchling’s diff model and prints `Hello`. [Example](claude_tools.py)

```sh
python -m pip install '.[claude-agent-sdk]'
python examples/integrations/claude_tools.py
```

## LangChain

```python
from patchling.integrations.langchain import create_tools

files = {"greeting.txt": "hello\n"}
tools = create_tools(files)
# In an existing LangChain app: create_agent(model=model, tools=tools)
```

The adapter depends on `langchain-core`. The example uses a fake chat model to emit a tool call, dispatches it to the matching structured tool and prints `Hello`. [Example](langchain_tools.py)

```sh
python -m pip install '.[langchain]'
python examples/integrations/langchain_tools.py
```

For an install from a distribution containing the adapters, use `python -m pip install 'patchling[openai-agents]'`, `'patchling[claude-agent-sdk]'` or `'patchling[langchain]'` as appropriate.
