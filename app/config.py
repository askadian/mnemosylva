"""Default configuration constants for Mnemosylva."""

import os

DB_PATH = 'file_index.db'
PERF_LOG_PATH = 'performance.log'
SCAN_DIR = os.path.expanduser('~')
MAX_DEMO_FILES = 50
PER_PAGE = 100
HASH_CHUNK_SIZE = 1024 * 1024
MAX_HASH_BATCH = 500

DEFAULT_DEMO_MODE = True
DEFAULT_VERBOSE = True

JUNK_NAMES = frozenset({'RECORD', 'INSTALLER', 'REQUESTED', 'WHEEL', 'METADATA'})
JUNK_EXTENSIONS = frozenset({'.pyc', '.pyo', '.ds_store'})

VALID_SORT_COLS = {
    'name': 'name',
    'path': 'path',
    'size': 'size',
    'modified': 'modified',
}
VALID_SORT_DIRS = ('asc', 'desc')
DEFAULT_SORT_COL = 'modified'
DEFAULT_SORT_DIR = 'desc'
