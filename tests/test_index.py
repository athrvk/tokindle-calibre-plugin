"""The built zip must be readable by Calibre's plugin index.

Calibre's index (setup/plugins_mirror.py in the calibre source, read
2026-12-12) never imports a plugin. It parses the zip's root __init__.py with
ast, looks only at top-level statements, needs a top-level class whose base
is imported at top level from calibre.customize, and resolves each field from
literals, top-level literal constants, or a name imported from a .py file at
the zip root. If it fails, the plugin silently drops out of Calibre's "Get new
plugins" list and its "updates available" check.

This is a reduced copy of that logic (only the parts this plugin uses), so a
refactor that breaks the index fails here instead of after release.
"""

import ast
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
import zipfile

import support

FIELDS = ('name', 'description', 'supported_platforms', 'version', 'author',
          'minimum_calibre_version')
CALIBRE_BASE_MODULES = ('calibre.customize',)


def _children(node, kind):
    return [x for x in ast.iter_child_nodes(node) if x.__class__.__name__ == kind]


def _value(node, names, imported, zf):
    kind = node.__class__.__name__
    if kind == 'Constant':
        return node.value
    if kind in ('List', 'Tuple'):
        vals = [_value(x, names, imported, zf) for x in node.elts]
        return tuple(vals) if kind == 'Tuple' else vals
    if kind == 'Name':
        if node.id in names:
            return names[node.id]
        if node.id in imported:
            return _from_module(node.id, imported[node.id], zf)
        raise ValueError('index cannot resolve name %r' % node.id)
    raise TypeError('index cannot read a %s' % kind)


def _from_module(name, mod, zf):
    path = '/'.join(mod.split('.')) + '.py'
    if path not in zf.namelist():
        raise ValueError('index looks for %s at the zip root and it is not there' % path)
    tree = ast.parse(zf.read(path))
    for node in _children(tree, 'Assign'):
        if any(getattr(t, 'id', None) == name for t in node.targets):
            return _value(node.value, {}, {}, zf)
    raise ValueError('%s not assigned at top level of %s' % (name, path))


def index_metadata(zf):
    tree = ast.parse(zf.read('__init__.py'))
    bases, imported = set(), {}
    for node in _children(tree, 'ImportFrom'):
        if node.module in CALIBRE_BASE_MODULES:
            bases |= {a.asname or a.name for a in node.names}
        elif node.module:
            for a in node.names:
                imported[a.asname or a.name] = node.module
    if not bases:
        raise ValueError('no top-level import of a calibre plugin base class')
    names = {}
    for node in _children(tree, 'Assign'):
        for t in node.targets:
            if getattr(t, 'id', None) and t.id not in FIELDS:
                try:
                    names[t.id] = _value(node.value, {}, imported, zf)
                except (TypeError, ValueError):
                    pass
    for cls in _children(tree, 'ClassDef'):
        if not {getattr(b, 'id', None) for b in cls.bases} & bases:
            continue
        found = {}
        for node in _children(cls, 'Assign'):
            for t in node.targets:
                if getattr(t, 'id', None) in FIELDS:
                    found[t.id] = _value(node.value, names, imported, zf)
        if 'name' in found and 'author' in found:
            return found
    raise ValueError('Could not find plugin class')


class CalibreIndex(unittest.TestCase):

    def test_built_zip_parses_like_calibre_index(self):
        sys.path.insert(0, support.ROOT)
        from tokindle import version
        out = tempfile.mkdtemp()
        try:
            res = subprocess.run([sys.executable, os.path.join(support.ROOT, 'build.py'),
                                  '--out', out], capture_output=True, text=True, check=True)
            with zipfile.ZipFile(res.stdout.strip()) as zf:
                meta = index_metadata(zf)
        finally:
            shutil.rmtree(out, ignore_errors=True)
        self.assertEqual(meta['name'], 'toKindle (Send to KOReader)')
        self.assertEqual(meta['author'], 'toKindle')
        self.assertEqual(meta['version'], version.PLUGIN_VERSION)
        self.assertEqual(len(meta['version']), 3)
        self.assertTrue(meta['description'].startswith('Send books from Calibre'))
        self.assertEqual(meta['minimum_calibre_version'][0], 6)
        self.assertEqual(sorted(meta['supported_platforms']), ['linux', 'osx', 'windows'])

    def test_class_hidden_in_if_block_is_refused(self):
        # The 0.1.1 shape: the checker must reject it, or it checks nothing.
        src = ('try:\n    from calibre.customize import InterfaceActionBase\n'
               'except ImportError:\n    InterfaceActionBase = None\n'
               'if InterfaceActionBase is not None:\n'
               '    class P(InterfaceActionBase):\n        name = "x"\n        author = "y"\n')
        out = tempfile.mkdtemp()
        try:
            path = os.path.join(out, 'p.zip')
            with zipfile.ZipFile(path, 'w') as zf:
                zf.writestr('__init__.py', src)
            with zipfile.ZipFile(path) as zf:
                with self.assertRaises(ValueError):
                    index_metadata(zf)
        finally:
            shutil.rmtree(out, ignore_errors=True)


if __name__ == '__main__':
    unittest.main()
