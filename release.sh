#!/bin/sh
# Nothing is published from a local machine.
cat >&2 <<'EOF'
Releases go through .github/workflows/publish.yml, pinned by .github/pypi-release.txt.
Follow "Publishing to PyPI" in README.md.
EOF
exit 1
