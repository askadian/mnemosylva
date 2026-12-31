import hashlib
import tempfile
import time
import unittest
from datetime import datetime
from pathlib import Path

from app.connectors.base import FileMetadata
from app.connectors.local import LocalStorageConnector
from app.db import (
    create_db,
    get_connection,
    get_current_duplicate_groups,
    mark_file_deleted,
    upsert_file,
)
from app.duplicates import (
    DuplicateRemovalError,
    DuplicateScanManager,
    remove_duplicate_copies,
)
from app.hashing import HashJobManager
from app.scanning import Scanner


class TrackingConnector(LocalStorageConnector):
    def __init__(self):
        self.opened = []

    def open_file(self, path):
        self.opened.append(path)
        return super().open_file(path)


class DuplicateFinderTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.root = Path(self.temp_dir.name)
        self.db_path = str(self.root / 'index.db')
        create_db(self.db_path)

    def tearDown(self):
        self.temp_dir.cleanup()

    def _add_indexed_file(
        self,
        name,
        content,
        *,
        size=None,
        status='complete',
        digest=None,
        fingerprint=None,
    ):
        path = str(self.root / name)
        fingerprint = fingerprint or f'fingerprint-{name}'
        file_size = len(content) if size is None else size
        file_digest = hashlib.sha256(content).hexdigest() if digest is None else digest
        now = datetime.now().isoformat()
        conn = get_connection(self.db_path)
        try:
            upsert_file(
                conn.cursor(),
                FileMetadata(path, name, file_size, now, now, fingerprint),
            )
            conn.execute(
                """UPDATE files
                   SET hash = ?, hash_algorithm = 'sha256', hash_fingerprint = ?,
                       hash_status = ?
                   WHERE path = ?""",
                (file_digest, fingerprint, status, path),
            )
            conn.commit()
            return conn.execute('SELECT id FROM files WHERE path = ?', (path,)).fetchone()[0]
        finally:
            conn.close()

    def test_groups_match_content_not_names_or_same_size(self):
        content = b'same data'
        self._add_indexed_file('first.bin', content)
        self._add_indexed_file('renamed-copy.bin', content)
        self._add_indexed_file('different.bin', b'else data')
        self._add_indexed_file(
            'different-size.bin',
            content,
            size=len(content) + 1,
        )

        groups = get_current_duplicate_groups(self.db_path)

        self.assertEqual(len(groups), 1)
        self.assertEqual(groups[0]['count'], 2)
        self.assertEqual(
            {file['name'] for file in groups[0]['files']},
            {'first.bin', 'renamed-copy.bin'},
        )

    def test_empty_files_are_valid_duplicates(self):
        self._add_indexed_file('empty-a', b'')
        self._add_indexed_file('empty-b', b'')

        groups = get_current_duplicate_groups(self.db_path)

        self.assertEqual(len(groups), 1)
        self.assertEqual(groups[0]['size'], 0)
        self.assertEqual(groups[0]['reclaimable_bytes'], 0)

    def test_savings_use_one_copy_kept_formula(self):
        for name in ('a.dat', 'b.dat', 'c.dat'):
            self._add_indexed_file(name, b'12345678')
        self._add_indexed_file('same-size-other-content.dat', b'abcdefgh')

        groups = get_current_duplicate_groups(self.db_path)

        self.assertEqual(len(groups), 1)
        self.assertEqual(groups[0]['total_bytes'], 24)
        self.assertEqual(groups[0]['reclaimable_bytes'], 16)

    def test_stale_incomplete_and_deleted_hashes_are_not_matches(self):
        first = self._add_indexed_file('first', b'copy')
        second = self._add_indexed_file('second', b'copy')
        for status in ('stale', 'not_requested', 'queued', 'running', 'failed', 'cancelled'):
            conn = get_connection(self.db_path)
            try:
                conn.execute('UPDATE files SET hash_status = ? WHERE id = ?', (status, second))
                conn.commit()
            finally:
                conn.close()
            self.assertEqual(get_current_duplicate_groups(self.db_path), [], status)

        conn = get_connection(self.db_path)
        try:
            conn.execute(
                "UPDATE files SET hash_status = 'complete', hash_fingerprint = 'old-fingerprint' "
                'WHERE id = ?',
                (second,),
            )
            conn.commit()
        finally:
            conn.close()
        self.assertEqual(get_current_duplicate_groups(self.db_path), [])

        conn = get_connection(self.db_path)
        try:
            conn.execute(
                'UPDATE files SET hash_fingerprint = file_fingerprint WHERE id = ?',
                (second,),
            )
            conn.commit()
        finally:
            conn.close()
        self._add_indexed_file('third', b'copy')
        self.assertEqual(len(get_current_duplicate_groups(self.db_path)), 1)
        self.assertTrue(mark_file_deleted(self.db_path, first, datetime.now().isoformat()))
        self.assertEqual(len(get_current_duplicate_groups(self.db_path)), 1)
        self.assertEqual(
            {file['name'] for file in get_current_duplicate_groups(self.db_path)[0]['files']},
            {'second', 'third'},
        )

    def test_scan_reuses_current_hash_and_hashes_only_size_candidates(self):
        source = self.root / 'source'
        source.mkdir()
        files = {
            'a.bin': b'same',
            'b.bin': b'same',
            'c.bin': b'diff',
            'unique.bin': b'a different size',
        }
        for name, content in files.items():
            (source / name).write_bytes(content)
        connector = TrackingConnector()
        Scanner(self.db_path, connector, perf_log_path=None).scan_directory(str(source))
        conn = get_connection(self.db_path)
        try:
            first = conn.execute(
                "SELECT id, file_fingerprint FROM files WHERE name = 'a.bin'"
            ).fetchone()
            conn.execute(
                """UPDATE files
                   SET hash = ?, hash_algorithm = 'sha256', hash_fingerprint = ?,
                       hash_status = 'complete'
                   WHERE id = ?""",
                (hashlib.sha256(files['a.bin']).hexdigest(), first[1], first[0]),
            )
            conn.commit()
        finally:
            conn.close()

        hash_jobs = HashJobManager(self.db_path, connector)
        duplicate_scans = DuplicateScanManager(self.db_path, hash_jobs)
        try:
            job = duplicate_scans.start()
            deadline = time.monotonic() + 5
            while job['status'] in ('queued', 'running') and time.monotonic() < deadline:
                time.sleep(0.01)
                job = duplicate_scans.get_job(job['id'])
        finally:
            duplicate_scans.shutdown()
            hash_jobs.shutdown()

        self.assertEqual(job['status'], 'completed')
        self.assertEqual(job['total'], 3)
        self.assertEqual(job['cached'], 1)
        self.assertEqual(job['hash_required'], 2)
        self.assertEqual(set(connector.opened), {str(source / 'b.bin'), str(source / 'c.bin')})
        groups = get_current_duplicate_groups(self.db_path)
        self.assertEqual(len(groups), 1)
        self.assertEqual(groups[0]['count'], 2)

    def test_removal_requires_current_confirmed_group_and_retains_selected_copy(self):
        first_path = self.root / 'keep.dat'
        second_path = self.root / 'remove.dat'
        first_path.write_bytes(b'duplicate')
        second_path.write_bytes(b'duplicate')
        connector = LocalStorageConnector()
        now = datetime.now().isoformat()
        file_ids = []
        for path in (first_path, second_path):
            meta = connector.stat_file(str(path), path.name)
            conn = get_connection(self.db_path)
            try:
                upsert_file(conn.cursor(), meta)
                conn.execute(
                    """UPDATE files SET hash = ?, hash_algorithm = 'sha256',
                               hash_fingerprint = file_fingerprint, hash_status = 'complete'
                       WHERE path = ?""",
                    (hashlib.sha256(b'duplicate').hexdigest(), str(path)),
                )
                conn.commit()
                file_ids.append(
                    conn.execute('SELECT id FROM files WHERE path = ?', (str(path),)).fetchone()[0]
                )
            finally:
                conn.close()

        digest = hashlib.sha256(b'duplicate').hexdigest()
        with self.assertRaises(DuplicateRemovalError):
            remove_duplicate_copies(
                self.db_path, connector, digest, len(b'duplicate'), file_ids[0], [file_ids[0]]
            )
        removed = remove_duplicate_copies(
            self.db_path, connector, digest, len(b'duplicate'), file_ids[0], [file_ids[1]]
        )

        self.assertEqual(removed, [file_ids[1]])
        self.assertTrue(first_path.exists())
        self.assertFalse(second_path.exists())
        conn = get_connection(self.db_path)
        try:
            deleted = conn.execute(
                'SELECT is_deleted FROM files WHERE id = ?', (file_ids[1],)
            ).fetchone()[0]
        finally:
            conn.close()
        self.assertEqual(deleted, 1)

    def test_removal_rejects_file_changed_after_hashing(self):
        keep_path = self.root / 'keep.bin'
        changed_path = self.root / 'changed.bin'
        keep_path.write_bytes(b'identical')
        changed_path.write_bytes(b'identical')
        connector = LocalStorageConnector()
        rows = []
        for path in (keep_path, changed_path):
            meta = connector.stat_file(str(path), path.name)
            conn = get_connection(self.db_path)
            try:
                upsert_file(conn.cursor(), meta)
                conn.execute(
                    """UPDATE files SET hash = ?, hash_algorithm = 'sha256',
                               hash_fingerprint = file_fingerprint, hash_status = 'complete'
                       WHERE path = ?""",
                    (hashlib.sha256(b'identical').hexdigest(), str(path)),
                )
                conn.commit()
                rows.append(conn.execute(
                    'SELECT id FROM files WHERE path = ?', (str(path),)
                ).fetchone()[0])
            finally:
                conn.close()
        changed_path.write_bytes(b'changed!!')

        with self.assertRaises(DuplicateRemovalError):
            remove_duplicate_copies(
                self.db_path,
                connector,
                hashlib.sha256(b'identical').hexdigest(),
                len(b'identical'),
                rows[0],
                [rows[1]],
            )

        self.assertTrue(changed_path.exists())


if __name__ == '__main__':
    unittest.main()
