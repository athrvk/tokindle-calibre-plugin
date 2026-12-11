"""First-start placement in the main toolbar and book list menu (placement.py)."""

import unittest

import support  # noqa: F401
from tokindle.placement import (
    CONTEXT_MENU, PLACED_KEY, TOOLBAR, current_layout, place_once, with_action,
)

NAME = 'toKindle'

# Calibre 9.20's defaults, as read from gprefs.defaults.
DEFAULT_TOOLBAR = ('Add Books', 'Edit Metadata', None, 'Convert Books', 'View', None, 'Store',
                   'Donate', 'Fetch News', 'Help', None, 'Preferences', 'Remove Books',
                   'Choose Library', 'Save To Disk', 'Connect Share', 'Tweak ePub')
DEFAULT_CONTEXT = ('Edit Metadata', 'Send To Device', 'Save To Disk', 'Connect Share',
                   'Copy To Library', None, 'Convert Books', 'View', 'Open Folder',
                   'Show Book Details', 'Similar Books', 'Tweak ePub', None, 'Remove Books')
DEFAULT_DEVICE_TOOLBAR = ('Add Books', 'Edit Metadata', None, 'Send To Device')
DEFAULT_DEVICE_CONTEXT = ('View', 'Save To Disk', None, 'Remove Books')


class FakeJSONConfig(dict):
    """Behaves like calibre.utils.config.JSONConfig for what placement uses.

    Unset keys fall back to .defaults for [] and get(); `in` is False for
    them. Every write is counted, as a write would rewrite gui.json.
    """

    def __init__(self, defaults=None, **stored):
        dict.__init__(self, **stored)
        self.defaults = dict(defaults or {})
        self.writes = []

    def __getitem__(self, key):
        try:
            return dict.__getitem__(self, key)
        except KeyError:
            return self.defaults[key]

    def get(self, key, default=None):
        try:
            return dict.__getitem__(self, key)
        except KeyError:
            return self.defaults.get(key, default)

    def __setitem__(self, key, value):
        self.writes.append(key)
        dict.__setitem__(self, key, value)


def fake_gprefs(**stored):
    return FakeJSONConfig({
        TOOLBAR: DEFAULT_TOOLBAR,
        CONTEXT_MENU: DEFAULT_CONTEXT,
        'action-layout-toolbar-device': DEFAULT_DEVICE_TOOLBAR,
        'action-layout-context-menu-device': DEFAULT_DEVICE_CONTEXT,
    }, **stored)


def fake_plugin_prefs(**stored):
    return FakeJSONConfig({PLACED_KEY: False, 'token': None}, **stored)


class Placement(unittest.TestCase):

    def test_first_start_adds_both(self):
        g, p = fake_gprefs(), fake_plugin_prefs()
        self.assertEqual(place_once(g, p, NAME), [TOOLBAR, CONTEXT_MENU])
        bar = list(DEFAULT_TOOLBAR)
        bar.insert(bar.index('View') + 1, NAME)   # right after View
        self.assertEqual(g[TOOLBAR], tuple(bar))
        ctx = list(DEFAULT_CONTEXT)
        ctx.insert(2, NAME)   # right after Send To Device
        self.assertEqual(g[CONTEXT_MENU], tuple(ctx))
        self.assertIs(p[PLACED_KEY], True)
        # Stored as tuples, like Calibre's own check_for_add_to_toolbars.
        self.assertIsInstance(dict.__getitem__(g, TOOLBAR), tuple)
        self.assertIsInstance(dict.__getitem__(g, CONTEXT_MENU), tuple)

    def test_device_layouts_untouched(self):
        g, p = fake_gprefs(), fake_plugin_prefs()
        place_once(g, p, NAME)
        self.assertEqual(sorted(g.writes), sorted([TOOLBAR, CONTEXT_MENU]))
        self.assertNotIn('action-layout-toolbar-device', g)
        self.assertNotIn('action-layout-context-menu-device', g)
        self.assertNotIn(NAME, g['action-layout-toolbar-device'])
        self.assertNotIn(NAME, g['action-layout-context-menu-device'])

    def test_second_start_adds_nothing(self):
        g, p = fake_gprefs(), fake_plugin_prefs()
        place_once(g, p, NAME)
        g.writes, p.writes = [], []
        self.assertEqual(place_once(g, p, NAME), [])
        self.assertEqual(g.writes, [])
        self.assertEqual(p.writes, [])
        self.assertEqual(g[TOOLBAR].count(NAME), 1)
        self.assertEqual(g[CONTEXT_MENU].count(NAME), 1)

    def test_removed_by_user_is_not_added_again(self):
        g, p = fake_gprefs(), fake_plugin_prefs()
        place_once(g, p, NAME)
        # The user removes it from both in Preferences > Toolbars & menus.
        # Calibre deletes the key when the layout equals its default.
        dict.__delitem__(g, TOOLBAR)
        g[CONTEXT_MENU] = tuple(x for x in g[CONTEXT_MENU] if x != NAME and x != 'View')
        g.writes = []
        self.assertEqual(place_once(g, p, NAME), [])
        self.assertEqual(g.writes, [])
        self.assertNotIn(NAME, g[TOOLBAR])
        self.assertNotIn(NAME, g[CONTEXT_MENU])

    def test_removed_from_one_place_only(self):
        g, p = fake_gprefs(), fake_plugin_prefs()
        place_once(g, p, NAME)
        g[TOOLBAR] = tuple(x for x in g[TOOLBAR] if x != NAME)
        g.writes = []
        self.assertEqual(place_once(g, p, NAME), [])
        self.assertEqual(g.writes, [])
        self.assertNotIn(NAME, g[TOOLBAR])
        self.assertIn(NAME, g[CONTEXT_MENU])

    def test_already_present_gives_no_duplicate(self):
        # For example ticked in Calibre's own install question.
        toolbar = ('Add Books', NAME, 'View')
        ctx = ('Edit Metadata', 'Send To Device', 'View', NAME)
        g = fake_gprefs(**{TOOLBAR: toolbar, CONTEXT_MENU: ctx})
        p = fake_plugin_prefs()
        self.assertEqual(place_once(g, p, NAME), [])
        self.assertEqual(g.writes, [])
        self.assertEqual(g[TOOLBAR], toolbar)
        self.assertEqual(g[CONTEXT_MENU], ctx)
        # Still recorded, so a later removal by the user sticks.
        self.assertIs(p[PLACED_KEY], True)

    def test_present_in_one_place_only(self):
        g = fake_gprefs(**{TOOLBAR: DEFAULT_TOOLBAR + (NAME,)})
        p = fake_plugin_prefs()
        self.assertEqual(place_once(g, p, NAME), [CONTEXT_MENU])
        self.assertEqual(g[TOOLBAR].count(NAME), 1)
        self.assertEqual(g[CONTEXT_MENU].count(NAME), 1)

    def test_unset_pref_materializes_defaults(self):
        g, p = fake_gprefs(), fake_plugin_prefs()
        self.assertNotIn(TOOLBAR, g)
        self.assertNotIn(CONTEXT_MENU, g)
        place_once(g, p, NAME)
        # The stored value is the full default list plus ours, not just ours.
        self.assertEqual(tuple(x for x in dict.__getitem__(g, TOOLBAR) if x != NAME),
                         DEFAULT_TOOLBAR)
        self.assertEqual(tuple(x for x in dict.__getitem__(g, CONTEXT_MENU) if x != NAME),
                         DEFAULT_CONTEXT)

    def test_none_pref_materializes_defaults(self):
        g = fake_gprefs(**{TOOLBAR: None, CONTEXT_MENU: None})
        p = fake_plugin_prefs()
        place_once(g, p, NAME)
        self.assertEqual(g[TOOLBAR].count(NAME), 1)
        self.assertEqual(len(g[TOOLBAR]), len(DEFAULT_TOOLBAR) + 1)
        self.assertEqual(g[CONTEXT_MENU].count(NAME), 1)
        self.assertEqual(len(g[CONTEXT_MENU]), len(DEFAULT_CONTEXT) + 1)

    def test_context_menu_without_send_to_device_appends(self):
        ctx = ('Edit Metadata', None, 'Remove Books')
        g = fake_gprefs(**{CONTEXT_MENU: ctx})
        place_once(g, fake_plugin_prefs(), NAME)
        self.assertEqual(g[CONTEXT_MENU], ctx + (NAME,))

    def test_toolbar_without_view_appends(self):
        bar = ('Add Books', None, 'Connect Share')
        g = fake_gprefs(**{TOOLBAR: bar})
        place_once(g, fake_plugin_prefs(), NAME)
        self.assertEqual(g[TOOLBAR], bar + (NAME,))

    def test_empty_layouts(self):
        g = fake_gprefs(**{TOOLBAR: (), CONTEXT_MENU: []})
        place_once(g, fake_plugin_prefs(), NAME)
        self.assertEqual(g[TOOLBAR], (NAME,))
        self.assertEqual(g[CONTEXT_MENU], (NAME,))

    def test_exception_is_swallowed_and_logged(self):
        class Broken(FakeJSONConfig):
            def __setitem__(self, key, value):
                raise OSError('disk full')
        g = Broken({TOOLBAR: DEFAULT_TOOLBAR, CONTEXT_MENU: DEFAULT_CONTEXT})
        p = fake_plugin_prefs()
        logged = []
        self.assertIsNone(place_once(g, p, NAME, log=logged.append))
        self.assertEqual(len(logged), 1)
        self.assertIn('disk full', logged[0])
        self.assertIn('toKindle', logged[0])
        # Not marked as placed, so the next start tries again.
        self.assertNotIn(PLACED_KEY, p)

    def test_exception_without_log_and_broken_log(self):
        class Broken(FakeJSONConfig):
            def get(self, key, default=None):
                raise RuntimeError('boom')
        g = Broken({})
        self.assertIsNone(place_once(g, fake_plugin_prefs(), NAME))

        def bad_log(text):
            raise ValueError('log failed')
        self.assertIsNone(place_once(g, fake_plugin_prefs(), NAME, log=bad_log))

    def test_failure_half_way_retries_without_duplicate(self):
        class FailContext(FakeJSONConfig):
            fail = True

            def __setitem__(self, key, value):
                if key == CONTEXT_MENU and self.fail:
                    raise OSError('locked')
                FakeJSONConfig.__setitem__(self, key, value)
        g = FailContext({TOOLBAR: DEFAULT_TOOLBAR, CONTEXT_MENU: DEFAULT_CONTEXT})
        p = fake_plugin_prefs()
        self.assertIsNone(place_once(g, p, NAME, log=lambda t: None))
        self.assertNotIn(PLACED_KEY, p)
        g.fail = False
        self.assertEqual(place_once(g, p, NAME), [CONTEXT_MENU])
        self.assertEqual(g[TOOLBAR].count(NAME), 1)
        self.assertEqual(g[CONTEXT_MENU].count(NAME), 1)
        self.assertIs(p[PLACED_KEY], True)

    def test_helpers(self):
        g = fake_gprefs()
        self.assertEqual(current_layout(g, TOOLBAR), list(DEFAULT_TOOLBAR))
        self.assertEqual(current_layout(g, 'action-layout-unknown'), [])
        self.assertIsNone(with_action(['a', NAME], NAME))
        self.assertEqual(with_action(['a', 'b'], NAME, after='a'), ['a', NAME, 'b'])
        self.assertEqual(with_action(['a', 'b'], NAME, after='zzz'), ['a', 'b', NAME])


if __name__ == '__main__':
    unittest.main()
