import os
import shutil
import subprocess
import sys
import tempfile
import unittest
import zipfile

import support

EM_DASH = chr(0x2014)


class Build(unittest.TestCase):

    def test_zip_layout(self):
        out = tempfile.mkdtemp()
        try:
            res = subprocess.run([sys.executable, os.path.join(support.ROOT, 'build.py'),
                                  '--out', out], capture_output=True, text=True, check=True)
            path = res.stdout.strip()
            self.assertTrue(os.path.basename(path).startswith('tokindle-calibre-'))
            with zipfile.ZipFile(path) as zf:
                names = set(zf.namelist())
            for required in ('__init__.py', 'action.py', 'config.py', 'client.py', 'formats.py',
                             'filename.py', 'meta.py', 'upload.py', 'pairing.py', 'messages.py',
                             'devices.py', 'version.py', 'placement.py', 'rotation.py',
                             'images/icon.png',
                             'plugin-import-name-tokindle.txt', 'LICENSE', 'NOTICE', 'README.md'):
                self.assertIn(required, names)
            self.assertFalse(any('__pycache__' in n or n.endswith('.pyc') for n in names))
            self.assertFalse(any(n.startswith('tokindle/') for n in names))
            # Same source, same bytes.
            with open(path, 'rb') as f:
                first = f.read()
            subprocess.run([sys.executable, os.path.join(support.ROOT, 'build.py'), '--out', out],
                           capture_output=True, check=True)
            with open(path, 'rb') as f:
                self.assertEqual(f.read(), first)
        finally:
            shutil.rmtree(out, ignore_errors=True)


class Style(unittest.TestCase):

    def test_no_em_dashes(self):
        bad = []
        for dirpath, dirnames, filenames in os.walk(support.ROOT):
            dirnames[:] = [d for d in dirnames if d not in ('.git', '__pycache__', 'dist')]
            for name in filenames:
                if not name.endswith(('.py', '.md', '.json', '.txt')) and name not in (
                        'LICENSE', 'NOTICE', '.gitignore', '.gitattributes'):
                    continue
                full = os.path.join(dirpath, name)
                with open(full, encoding='utf-8') as f:
                    if EM_DASH in f.read():
                        bad.append(os.path.relpath(full, support.ROOT))
        self.assertEqual(bad, [])

    def test_pure_modules_do_not_import_calibre(self):
        pure = ('client', 'devices', 'filename', 'formats', 'messages', 'meta', 'outbox',
                'pairing', 'placement', 'retry', 'rotation', 'sender', 'upload', 'version')
        for mod in pure:
            with open(os.path.join(support.ROOT, 'tokindle', mod + '.py'), encoding='utf-8') as f:
                src = f.read()
            with self.subTest(mod=mod):
                self.assertNotIn('import calibre', src)
                self.assertNotIn('from calibre', src)
                self.assertNotIn('qt.core', src)


if __name__ == '__main__':
    unittest.main()
