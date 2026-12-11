"""Put the repo root on sys.path so tests can import the tokindle package."""

import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA = os.path.join(ROOT, 'tests', 'data')
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)
