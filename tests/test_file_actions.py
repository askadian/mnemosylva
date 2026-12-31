import sqlite3
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

from app.connectors.base import FileMetadata
from app.db import (
    create_db,
    get_file_details,
    get_connection,
    mark_file_deleted,
    query_files,
    upsert_file,
)


class FileActionDatabaseTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.db_path = str(Path(self.temp_dir.name) / 'index.db')
        create_db(self.db_path)
        self.file = FileMetadata(
            path='/storage/report.txt',
            name='report.txt',
            size=120,
            created='2026-01-01T10:00:00',
            modified='2026-01-02T11:00:00',
            fingerprint='fingerprint-1',
        )
        conn = get_connection(self.db_path)
        try:
            upsert_file(conn.cursor(), self.file)
            conn.commit()
        finally:
            conn.close()
        self.file_id = get_file_details(self.db_path, 1)['id']

    def tearDown(self):
        self.temp_dir.cleanup()

    def test_deleted_file_is_hidden_by_default_and_available_when_requested(self):
        deleted_at = datetime.now(timezone.utc).isoformat()
        self.assertTrue(mark_file_deleted(self.db_path, self.file_id, deleted_at))

        visible_rows, visible_total, _, _ = query_files(
            self.db_path, False, None, 'name', 'asc', 1, 100
        )
        deleted_rows, deleted_total, _, _ = query_files(
            self.db_path, False, None, 'name', 'asc', 1, 100, show_deleted=True
        )

        self.assertEqual((visible_rows, visible_total), ([], 0))
        self.assertEqual(deleted_total, 1)
        self.assertEqual(deleted_rows[0][0], self.file_id)
        self.assertEqual(deleted_rows[0][-2:], (1, deleted_at))

    def test_file_details_include_all_metadata_and_empty_enrichment_fields(self):
        details = get_file_details(self.db_path, self.file_id)

        self.assertEqual(details['path'], self.file.path)
        self.assertEqual(details['file_fingerprint'], self.file.fingerprint)
        self.assertFalse(details['is_deleted'])
        self.assertIsNone(details['deleted_at'])
        self.assertEqual(details['recommendation'], '')
        self.assertEqual(details['summary'], '')

    def test_rescan_upsert_restores_soft_deleted_file_and_preserves_row_id(self):
        self.assertTrue(
            mark_file_deleted(
                self.db_path,
                self.file_id,
                datetime.now(timezone.utc).isoformat(),
            )
        )
        conn = get_connection(self.db_path)
        try:
            upsert_file(conn.cursor(), self.file)
            conn.commit()
        finally:
            conn.close()

        details = get_file_details(self.db_path, self.file_id)
        self.assertFalse(details['is_deleted'])
        self.assertIsNone(details['deleted_at'])
        self.assertEqual(details['id'], self.file_id)

    def test_schema_migration_adds_soft_delete_columns_without_losing_rows(self):
        legacy_path = str(Path(self.temp_dir.name) / 'legacy.db')
        conn = sqlite3.connect(legacy_path)
        try:
            conn.execute(
                'CREATE TABLE files (id INTEGER PRIMARY KEY, path TEXT UNIQUE, name TEXT, '
                'size INTEGER, created TEXT, modified TEXT, hash TEXT)'
            )
            conn.execute(
                "INSERT INTO files VALUES "
                "(7, '/storage/old.txt', 'old.txt', 12, '', '', NULL)"
            )
            conn.commit()
        finally:
            conn.close()

        create_db(legacy_path)

        details = get_file_details(legacy_path, 7)
        self.assertEqual(details['name'], 'old.txt')
        self.assertFalse(details['is_deleted'])
        self.assertIsNone(details['deleted_at'])


if __name__ == '__main__':
    unittest.main()
