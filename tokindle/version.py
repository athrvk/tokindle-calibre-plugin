"""Plugin version, shared by __init__.py, the HTTP User-Agent and build.py."""

PLUGIN_VERSION = (0, 1, 0)


def version_string():
    return '.'.join(str(x) for x in PLUGIN_VERSION)
