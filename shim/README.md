# gptdiff has moved to patchling

This final compatibility release installs Patchling 0.9.5 or later. Existing
`from gptdiff import generate_diff` calls resolve to Patchling's implementation.
The first import of `gptdiff` in a process prints a one-line migration notice
to standard error.

To migrate, install `patchling` and update your imports.

```python
from patchling import generate_diff, smartapply
```

Patchling provides both pairs of commands. Use `patchling` in place of
`gptdiff` and `patchling-apply` in place of `gptpatch`. The old command
names continue to work when you uninstall the compatibility package.
