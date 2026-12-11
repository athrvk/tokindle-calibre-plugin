"""toKindle (Send to KOReader), a Calibre plugin.

Calibre loads this package from the plugin zip as calibre_plugins.tokindle
and finds the InterfaceActionBase subclass below. Outside Calibre (unit
tests with plain Python) the calibre import fails, the plugin class is not
defined, and only the pure modules (formats, filename, meta, client, upload,
pairing, messages) are used.
"""

from .version import PLUGIN_VERSION

PLUGIN_NAME = 'toKindle (Send to KOReader)'
PLUGIN_DESCRIPTION = ('Send books from Calibre to KOReader wirelessly, over the internet: '
                      'Kindle, Kobo, PocketBook and Android e-readers, no cable or shared '
                      'Wi-Fi. Not affiliated with Amazon or the KOReader project.')

try:
    from calibre.customize import InterfaceActionBase
except ImportError:  # Imported by the unit tests, outside Calibre.
    InterfaceActionBase = None


if InterfaceActionBase is not None:

    class ToKindlePlugin(InterfaceActionBase):
        name = PLUGIN_NAME
        description = PLUGIN_DESCRIPTION
        supported_platforms = ['windows', 'osx', 'linux']
        author = 'toKindle'
        version = PLUGIN_VERSION
        # Provisional: Qt 6 (calibre 6) is the oldest base this code targets.
        # Set it for real after testing the oldest version we support
        # (spec section 12).
        minimum_calibre_version = (6, 0, 0)

        actual_plugin = 'calibre_plugins.tokindle.action:ToKindleAction'

        def is_customizable(self):
            return True

        def config_widget(self):
            # Imported here so the GUI code is not loaded by command line tools.
            from calibre_plugins.tokindle.config import ConfigWidget
            return ConfigWidget(self.actual_plugin_)

        def save_settings(self, config_widget):
            config_widget.save_settings()
            ac = self.actual_plugin_
            if ac is not None:
                ac.apply_settings()
