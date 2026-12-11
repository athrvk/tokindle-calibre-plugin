"""Put the repo root on sys.path so tests can import the tokindle package."""

import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA = os.path.join(ROOT, 'tests', 'data')
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)


def _stub_calibre():
    """Let tokindle/__init__.py import outside Calibre.

    The plugin class must sit at top level for Calibre's plugin index, so the
    package imports calibre.customize unconditionally. Plain Python has no
    calibre, so give it a minimal stand-in. Never used inside Calibre.
    """
    try:
        import calibre.customize  # noqa: F401  (real Calibre, e.g. calibre-debug)
        return
    except ImportError:
        pass
    import types
    calibre = sys.modules.get('calibre') or types.ModuleType('calibre')
    customize = types.ModuleType('calibre.customize')

    class InterfaceActionBase(object):
        actual_plugin_ = None

        def __init__(self, *args, **kwargs):
            pass

    customize.InterfaceActionBase = InterfaceActionBase
    calibre.customize = customize
    sys.modules.setdefault('calibre', calibre)
    sys.modules['calibre.customize'] = customize


_stub_calibre()
