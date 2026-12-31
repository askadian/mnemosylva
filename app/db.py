"""SQLite database access layer for the Mnemosylva file index."""

import sqlite3

from app.config import VALID_SORT_COLS
from app.connectors.base import FileMetadata
from app.search import build_where_clause, normalize_sort


def get_connection(db_path: str) -> sqlite3.Connection:
    """Open a connection to the SQLite index database."""
    return sqlite3.connect(db_path)


def create_db(db_path: str) -> None:
    """Ensure the ``files`` table exists in the index database."""
    conn = get_connection(db_path)
    try:
        c = conn.cursor()
        c.execute('''CREATE TABLE IF NOT EXISTS files (
                        id INTEGER PRIMARY KEY,
                        path TEXT UNIQUE,
                        name TEXT,
                        size INTEGER,
                        created TEXT,
                        modified TEXT,
                        hash TEXT,
                        hash_algorithm TEXT,
                        hash_fingerprint TEXT,
                        file_fingerprint TEXT,
                        hash_status TEXT NOT NULL DEFAULT 'not_requested',
                        hash_error TEXT,
                        is_deleted INTEGER NOT NULL DEFAULT 0,
                        deleted_at TEXT
                    )''')
        existing_columns = {row[1] for row in c.execute('PRAGMA table_info(files)')}
        migrations = {
            'hash_algorithm': 'TEXT',
            'hash_fingerprint': 'TEXT',
            'file_fingerprint': 'TEXT',
            'hash_status': "TEXT NOT NULL DEFAULT 'not_requested'",
            'hash_error': 'TEXT',
            'is_deleted': 'INTEGER NOT NULL DEFAULT 0',
            'deleted_at': 'TEXT',
        }
        for name, definition in migrations.items():
            if name not in existing_columns:
                c.execute(f'ALTER TABLE files ADD COLUMN {name} {definition}')
        c.execute(
            'CREATE INDEX IF NOT EXISTS idx_files_live_size ON files (is_deleted, size)'
        )
        c.execute(
            "UPDATE files SET hash_status = 'stale', hash_algorithm = 'sha256' "
            "WHERE hash IS NOT NULL AND hash_status = 'not_requested'"
        )
        c.execute(
            "UPDATE files SET hash_status = 'failed', "
            "hash_error = 'Hashing was interrupted by an application restart' "
            "WHERE hash_status IN ('queued', 'running')"
        )
        conn.commit()
    finally:
        conn.close()


def clear_index(db_path: str) -> None:
    """Remove all indexed entries from the ``files`` table."""
    conn = get_connection(db_path)
    try:
        c = conn.cursor()
        c.execute("DELETE FROM files")
        conn.commit()
    finally:
        conn.close()


def upsert_file(
    cursor: sqlite3.Cursor,
    file_meta: FileMetadata,
) -> None:
    """Insert or update file metadata without discarding an existing hash."""
    cursor.execute(
        """INSERT INTO files (
               path, name, size, created, modified, file_fingerprint,
               hash, hash_algorithm, hash_fingerprint, hash_status, hash_error
           ) VALUES (?, ?, ?, ?, ?, ?, NULL, NULL, NULL, 'not_requested', NULL)
           ON CONFLICT(path) DO UPDATE SET
               name = excluded.name,
               size = excluded.size,
               created = excluded.created,
               modified = excluded.modified,
               hash_status = CASE
                   WHEN files.hash IS NOT NULL
                       AND excluded.file_fingerprint IS NOT NULL
                       AND files.hash_fingerprint = excluded.file_fingerprint THEN 'complete'
                   WHEN files.hash IS NOT NULL THEN 'stale'
                   WHEN files.file_fingerprint = excluded.file_fingerprint THEN files.hash_status
                   ELSE 'not_requested'
               END,
               hash_error = CASE
                   WHEN files.file_fingerprint = excluded.file_fingerprint THEN files.hash_error
                   ELSE NULL
               END,
               file_fingerprint = excluded.file_fingerprint,
               is_deleted = 0,
               deleted_at = NULL""",
        (
            file_meta.path,
            file_meta.name,
            file_meta.size,
            file_meta.created,
            file_meta.modified,
            file_meta.fingerprint,
        ),
    )


def get_file_for_refresh(db_path: str, file_id: int) -> tuple[str, str] | None:
    conn = get_connection(db_path)
    try:
        return conn.execute(
            'SELECT path, name FROM files WHERE id = ?',
            (file_id,),
        ).fetchone()
    finally:
        conn.close()


def mark_file_deleted(db_path: str, file_id: int, deleted_at: str) -> bool:
    """Soft-delete an indexed file while retaining its recorded metadata."""
    conn = get_connection(db_path)
    try:
        cursor = conn.execute(
            """UPDATE files
               SET is_deleted = 1, deleted_at = ?,
                   hash_status = CASE WHEN hash IS NULL THEN hash_status ELSE 'stale' END
               WHERE id = ?""",
            (deleted_at, file_id),
        )
        conn.commit()
        return cursor.rowcount == 1
    finally:
        conn.close()


def get_file_details(db_path: str, file_id: int) -> dict | None:
    conn = get_connection(db_path)
    try:
        conn.row_factory = sqlite3.Row
        row = conn.execute(
            """SELECT id, path, name, size, created, modified, file_fingerprint,
                      hash, hash_algorithm, hash_fingerprint, hash_status, hash_error,
                      is_deleted, deleted_at
               FROM files WHERE id = ?""",
            (file_id,),
        ).fetchone()
        if row is None:
            return None
        details = dict(row)
        details['is_deleted'] = bool(details['is_deleted'])
        details['recommendation'] = ''
        details['summary'] = ''
        return details
    finally:
        conn.close()


def query_hash_candidates(db_path: str, file_ids: list[int]) -> list[tuple]:
    """Fetch indexed rows eligible for an explicit hash request."""
    placeholders = ','.join('?' for _ in file_ids)
    conn = get_connection(db_path)
    try:
        return conn.execute(
            f"""SELECT id, path, name, file_fingerprint, hash_status
                FROM files WHERE id IN ({placeholders}) AND is_deleted = 0""",
            file_ids,
        ).fetchall()
    finally:
        conn.close()


def queue_hash_files(db_path: str, file_ids: list[int]) -> None:
    """Mark a validated group of indexed files queued in one transaction."""
    placeholders = ','.join('?' for _ in file_ids)
    conn = get_connection(db_path)
    try:
        cursor = conn.execute(
            f"UPDATE files SET hash_status = 'queued', hash_error = NULL "
            f"WHERE id IN ({placeholders})",
            file_ids,
        )
        if cursor.rowcount != len(file_ids):
            raise LookupError('One or more selected files are no longer indexed')
        conn.commit()
    finally:
        conn.close()


def set_hash_status(
    db_path: str,
    file_id: int,
    status: str,
    error: str | None = None,
) -> None:
    conn = get_connection(db_path)
    try:
        conn.execute(
            'UPDATE files SET hash_status = ?, hash_error = ? WHERE id = ?',
            (status, error, file_id),
        )
        conn.commit()
    finally:
        conn.close()


def save_file_hash(
    db_path: str,
    file_id: int,
    fingerprint: str,
    digest: str,
) -> bool:
    """Store a hash only if the file still matches the indexed fingerprint."""
    conn = get_connection(db_path)
    try:
        cursor = conn.execute(
            """UPDATE files
               SET hash = ?, hash_algorithm = 'sha256', hash_fingerprint = ?,
                   hash_status = 'complete', hash_error = NULL
               WHERE id = ? AND file_fingerprint = ?""",
            (digest, fingerprint, file_id, fingerprint),
        )
        conn.commit()
        return cursor.rowcount == 1
    finally:
        conn.close()


def query_duplicate_hash_candidates(db_path: str) -> list[tuple]:
    """Return only present files in size groups with at least two members."""
    conn = get_connection(db_path)
    try:
        return conn.execute(
            """WITH candidate_sizes AS (
                   SELECT size
                   FROM files
                   WHERE is_deleted = 0 AND size IS NOT NULL
                   GROUP BY size
                   HAVING COUNT(*) > 1
               )
               SELECT id, path, name, files.size, modified, file_fingerprint,
                      hash, hash_algorithm, hash_fingerprint, hash_status, hash_error
               FROM files
               JOIN candidate_sizes ON candidate_sizes.size = files.size
               WHERE is_deleted = 0
               ORDER BY files.size, id"""
        ).fetchall()
    finally:
        conn.close()


def get_current_duplicate_groups(db_path: str) -> list[dict]:
    """Return groups backed by current SHA-256 hashes for same-sized files."""
    rows = query_duplicate_hash_candidates(db_path)
    by_size: dict[int, list[tuple]] = {}
    for row in rows:
        by_size.setdefault(row[3], []).append(row)

    groups_by_key: dict[tuple[int, str], list[tuple]] = {}
    for size, size_rows in by_size.items():
        if len(size_rows) < 2:
            continue
        for row in size_rows:
            if (
                row[9] == 'complete'
                and row[7] == 'sha256'
                and row[6]
                and row[5] is not None
                and row[8] == row[5]
            ):
                groups_by_key.setdefault((size, row[6]), []).append(row)

    groups = []
    for (size, digest), members in groups_by_key.items():
        if len(members) < 2:
            continue
        groups.append({
            'hash': digest,
            'size': size,
            'count': len(members),
            'total_bytes': size * len(members),
            'reclaimable_bytes': size * (len(members) - 1),
            'files': [
                {
                    'id': row[0],
                    'path': row[1],
                    'name': row[2],
                    'size': row[3],
                    'modified': row[4],
                    'hash': row[6],
                }
                for row in members
            ],
        })
    return groups


def query_files(
    db_path: str,
    show_junk: bool,
    search_query: str | None,
    sort: str,
    direction: str,
    page: int,
    per_page: int,
    show_deleted: bool = False,
) -> tuple[list[tuple], int, int, int]:
    """Query paginated file rows matching the given filter and sort criteria.

    Returns ``(rows, total, total_pages, page)`` where ``page`` is clamped to
    ``[1, total_pages]``.
    """
    sort, direction = normalize_sort(sort, direction)
    where, params = build_where_clause(show_junk, search_query or None)
    deletion_condition = '' if show_deleted else 'is_deleted = 0'
    if deletion_condition:
        where = f'{where} AND {deletion_condition}' if where else f'WHERE {deletion_condition}'
    order_by = f"ORDER BY {VALID_SORT_COLS[sort]} {direction.upper()}"

    conn = get_connection(db_path)
    try:
        c = conn.cursor()
        c.execute(f"SELECT COUNT(*) FROM files {where}", params)
        total = c.fetchone()[0]
        total_pages = max(1, (total + per_page - 1) // per_page)
        page = min(max(1, page), total_pages)
        offset = (page - 1) * per_page

        c.execute(
            f"""SELECT id, name, path, size, modified, hash, hash_status, hash_error,
                       is_deleted, deleted_at
                FROM files {where} {order_by} LIMIT ? OFFSET ?""",
            params + [per_page, offset],
        )
        raw_files = c.fetchall()
    finally:
        conn.close()

    return raw_files, total, total_pages, page
