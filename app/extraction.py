"""Metadata extraction, hashing, and display formatting helpers."""

import hashlib
import os
from collections.abc import Callable

from app.connectors.base import StorageConnector
from app.config import HASH_CHUNK_SIZE


class HashCancelledError(Exception):
    """Raised when an in-progress file hash is cancelled."""


def get_file_hash(
    connector: StorageConnector,
    path: str,
    verbose: bool = False,
    *,
    chunk_size: int = HASH_CHUNK_SIZE,
    should_cancel: Callable[[], bool] | None = None,
) -> tuple[str, int]:
    """Return a SHA-256 digest and bytes read, using bounded reads."""
    if chunk_size <= 0:
        raise ValueError('chunk_size must be greater than zero')

    digest = hashlib.sha256()
    bytes_read = 0
    try:
        with connector.open_file(path) as f:
            while True:
                if should_cancel is not None and should_cancel():
                    raise HashCancelledError(f'Hashing cancelled for {path}')
                chunk = f.read(chunk_size)
                if not chunk:
                    break
                digest.update(chunk)
                bytes_read += len(chunk)
    except Exception as exc:
        if verbose:
            print(f"Hashing failed for {path}: {exc}")
        raise
    return digest.hexdigest(), bytes_read


def extract_extension(name: str) -> str:
    """Return the lowercased file extension (including leading dot) for a filename."""
    return os.path.splitext(name)[1].lower()


def extract_dirname(path: str) -> str:
    """Return the parent directory path for a file path."""
    return os.path.dirname(path)


def format_size(size: int | None) -> str:
    """Convert bytes to a human-readable string."""
    if size is None:
        return '—'
    if size < 1024:
        return f'{size} B'
    elif size < 1024 * 1024:
        return f'{size / 1024:.1f} KB'
    elif size < 1024 * 1024 * 1024:
        return f'{size / (1024 * 1024):.1f} MB'
    else:
        return f'{size / (1024 * 1024 * 1024):.1f} GB'


def enrich_file_row(
    file_id: int,
    name: str,
    path: str,
    size: int | None,
    modified: str,
    file_hash: str | None,
    hash_status: str,
    hash_error: str | None,
    is_deleted: bool,
    deleted_at: str | None,
) -> tuple:
    """Build the enriched tuple expected by the index template.

    Returns the display tuple consumed by the file index template.
    """
    return (
        name,
        path,
        size,
        format_size(size),
        modified,
        extract_extension(name),
        extract_dirname(path),
        file_id,
        hash_status,
        file_hash,
        hash_error,
        is_deleted,
        deleted_at,
    )
