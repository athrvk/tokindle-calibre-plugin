"""Put the toKindle action in Calibre's main toolbar and book list menu, once.

Decision (2026-12-12): on the plugin's first start, add the action to
the main toolbar, right after Calibre's "View" button, and
to the right-click menu of the book list in the calibre library, right after
"Send to device". Do it only once: the plugin remembers that it did, and if the user
later removes either one (Preferences > Toolbars & menus), it is never added
again. The device toolbar and the device menu are never touched.

How Calibre stores this (read from Calibre 9.20, calibre.gui2.bars,
calibre.gui2.init, calibre.gui2.preferences.plugins and .toolbar):
- gprefs['action-layout-toolbar'] and gprefs['action-layout-context-menu']
  are tuples of action names (None is a separator). While unset, gprefs
  returns Calibre's default tuple for them.
- When a plugin is installed from Preferences, Calibre's own
  check_for_add_to_toolbars does list(gprefs.get(key, [])), appends the
  action name and stores tuple(...). This module does the same.
- Calibre runs every action's genesis() before it builds the toolbars
  (BarsManager in init_main_window_mixin) and the book list menu
  (build_context_menus). So a change made from genesis() needs no rebuild.

Pure Python: no calibre or Qt imports, so the unit tests run without Calibre.
"""

import traceback

TOOLBAR = 'action-layout-toolbar'
CONTEXT_MENU = 'action-layout-context-menu'
PLACED_KEY = 'placed_once'
# Calibre's own actions, as their names appear in the layouts.
SEND_TO_DEVICE = 'Send To Device'
VIEW = 'View'


def current_layout(gprefs, key):
    """The layout as a list, with Calibre's default when the pref is unset."""
    value = gprefs.get(key, [])
    if value is None:
        # Not seen in Calibre 9.20, but be safe: None also means "defaults".
        value = (getattr(gprefs, 'defaults', None) or {}).get(key) or []
    return list(value)


def with_action(layout, name, after=None):
    """The layout with name added, or None if it is already there.

    Added right after the first entry called `after` when that exists,
    otherwise at the end.
    """
    if name in layout:
        return None
    new = list(layout)
    if after is not None and after in new:
        new.insert(new.index(after) + 1, name)
    else:
        new.append(name)
    return new


def place_once(gprefs, plugin_prefs, name, log=None):
    """Add the action to both places on the first start only.

    Returns the list of layout keys that were changed ([] when there was
    nothing to do), or None when something failed. A failure is logged and
    never raised, so it cannot break Calibre's start. The "placed" flag is
    set only after both places are done (even when the action was already
    in both, for example ticked in Calibre's install question), so a failed
    attempt is retried on the next start but a user's removal is never
    undone.
    """
    try:
        if plugin_prefs.get(PLACED_KEY):
            return []
        changed = []
        for key, after in ((TOOLBAR, VIEW), (CONTEXT_MENU, SEND_TO_DEVICE)):
            new = with_action(current_layout(gprefs, key), name, after)
            if new is not None:
                gprefs[key] = tuple(new)
                changed.append(key)
        plugin_prefs[PLACED_KEY] = True
        return changed
    except Exception:
        if log is not None:
            try:
                log('toKindle: could not add the toolbar button and book list menu item:\n'
                    + traceback.format_exc())
            except Exception:
                pass
        return None
