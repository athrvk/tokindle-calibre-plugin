#!/usr/bin/env python3
"""Build the Calibre plugin zip: dist/tokindle-calibre-<version>.zip.

The zip holds the contents of tokindle/ at its root, plus the empty
plugin-import-name-tokindle.txt file that makes Calibre import the package
as calibre_plugins.tokindle, plus LICENSE and README.md.

Usage: python build.py [--out DIR]
"""

import argparse
import os
import sys
import zipfile

ROOT = os.path.dirname(os.path.abspath(__file__))
PKG = os.path.join(ROOT, 'tokindle')
IMPORT_NAME_FILE = 'plugin-import-name-tokindle.txt'
EXTRA_FILES = ('LICENSE', 'NOTICE', 'README.md')
# Fixed timestamp so the same source gives the same zip bytes.
FIXED_DATE = (2026, 1, 1, 0, 0, 0)
SKIP_DIRS = {'__pycache__'}
SKIP_SUFFIXES = ('.pyc', '.pyo')


def read_version():
    ns = {}
    with open(os.path.join(PKG, 'version.py'), encoding='utf-8') as f:
        exec(compile(f.read(), 'version.py', 'exec'), ns)
    return ns['version_string']()


def package_files():
    out = []
    for dirpath, dirnames, filenames in os.walk(PKG):
        dirnames[:] = sorted(d for d in dirnames if d not in SKIP_DIRS)
        for name in sorted(filenames):
            if name.endswith(SKIP_SUFFIXES):
                continue
            full = os.path.join(dirpath, name)
            arc = os.path.relpath(full, PKG).replace(os.sep, '/')
            out.append((full, arc))
    return out


def _add(zf, arcname, data):
    info = zipfile.ZipInfo(arcname, date_time=FIXED_DATE)
    info.compress_type = zipfile.ZIP_DEFLATED
    info.external_attr = 0o644 << 16
    zf.writestr(info, data)


def build(out_dir):
    version = read_version()
    os.makedirs(out_dir, exist_ok=True)
    target = os.path.join(out_dir, 'tokindle-calibre-%s.zip' % version)
    with zipfile.ZipFile(target, 'w') as zf:
        for full, arc in package_files():
            with open(full, 'rb') as f:
                _add(zf, arc, f.read())
        _add(zf, IMPORT_NAME_FILE, b'')
        for name in EXTRA_FILES:
            with open(os.path.join(ROOT, name), 'rb') as f:
                _add(zf, name, f.read())
    return target


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument('--out', default=os.path.join(ROOT, 'dist'), help='output folder')
    args = p.parse_args(argv)
    target = build(args.out)
    print(target)
    return 0


if __name__ == '__main__':
    sys.exit(main())
