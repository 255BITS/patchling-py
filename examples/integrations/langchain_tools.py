"""Run with python examples/integrations/langchain_tools.py."""

import json

from fixture import DIFF, FILES, GOAL
from langchain_core.language_models.fake_chat_models import FakeMessagesListChatModel
from langchain_core.messages import AIMessage
from langsmith import tracing_context

from patchling.integrations.langchain import create_tools


def main():
    tools = {tool.name: tool for tool in create_tools(FILES)}
    model = FakeMessagesListChatModel(responses=[
        AIMessage(content="", tool_calls=[{
            "id": "apply", "name": "patchling_apply_diff", "args": {"diff": DIFF},
        }])
    ])
    with tracing_context(enabled=False):
        call = model.invoke(GOAL).tool_calls[0]
        message = tools[call["name"]].invoke(call)
    print(json.loads(message.content)["changes"]["greeting.txt"], end="")


if __name__ == "__main__":
    main()
