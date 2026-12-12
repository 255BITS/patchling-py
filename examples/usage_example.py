#!/usr/bin/env python3
"""Run a complete in-memory edit offline. Pass --live to use a provider."""

import argparse

from patchling import build_environment, generate_diff, parse_diff_per_file, resolve_api_key, smartapply

FILES = {"settings.py": "TIMEOUT = 10\n", "README.md": "Timeout: 10 seconds\n"}
GOAL = "Increase the timeout to 30 seconds in settings.py and README.md."


def recorded_completion(**request):
    """Match the chat completions format so the usual diff extraction runs."""
    response = """```diff
--- a/settings.py
+++ b/settings.py
@@ -1 +1 @@
-TIMEOUT = 10
+TIMEOUT = 30
--- a/README.md
+++ b/README.md
@@ -1 +1 @@
-Timeout: 10 seconds
+Timeout: 30 seconds
```"""
    return {"choices": [{"message": {"content": response}, "finish_reason": "stop"}]}


def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--live", action="store_true", help="Send the two example files to your configured model.")
    args = parser.parse_args()
    if args.live and not (resolve_api_key() or "").strip():
        parser.error("Set PATCHLING_LLM_API_KEY for --live, or omit --live for the offline example.")

    try:
        diff = generate_diff(
            build_environment(FILES), GOAL,
            call_llm=None if args.live else recorded_completion,
        )
        print(diff)
        if {path for path, _ in parse_diff_per_file(diff)} != FILES.keys():
            raise SystemExit("Expected an edit to both example files and no other paths.")
        candidate = smartapply(diff, FILES)
    except Exception as exc:
        raise SystemExit(f"Could not complete the example. No files written. {exc}") from None
    if candidate != {"settings.py": "TIMEOUT = 30\n", "README.md": "Timeout: 30 seconds\n"}:
        raise SystemExit("The proposal did not make the requested changes exactly.")
    print("Verified both edits in memory. No files written.")


if __name__ == "__main__":
    main()
