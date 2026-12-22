"""Load names on first use. The provider clients take longer to import than everything else."""

import sys
from importlib import import_module


def lazy_names(namespace, sources):
    """Return a module `__getattr__`. Each source is "module" or "module:attribute".

    The module itself calls it too. A name that was replaced there, as tests do, wins.
    """
    def load(name):
        if name in namespace:
            return namespace[name]
        if name not in sources:
            raise AttributeError(f"module {namespace['__name__']!r} has no attribute {name!r}")
        module, _, attribute = sources[name].partition(":")
        value = import_module(module, namespace["__package__"])
        return getattr(value, attribute) if attribute else value

    return load


def bind_exports(name):
    """Fix the package's exports once their module loads, so that replacing one there does not change both."""
    package = vars(sys.modules[__package__])
    for export, source in package["_EXPORTS"].items():
        if source.startswith(name.removeprefix(__package__) + ":"):
            package.setdefault(export, getattr(sys.modules[name], source.partition(":")[2]))
