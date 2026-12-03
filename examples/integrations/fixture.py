"""Shared input and a stand-in for Patchling's diff-generation model."""

from unittest.mock import patch

FILES = {"greeting.txt": "hello\n"}
GOAL = "Capitalize the greeting."
DIFF = """--- a/greeting.txt
+++ b/greeting.txt
@@ -1 +1 @@
-hello
+Hello
"""


def mocked_diff_model():
    return patch("patchling.core.call_llm_for_diff", return_value=("", DIFF, 0, 0, 0))
