import hashlib
import io
import os
import sqlite3
import tempfile
import threading
import time
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

from app.connectors.base import FileMetadata, StorageConnector
from app.connectors.local import LocalStorageConnector
from app.db import create_db, get_connection, upsert_file
from app.extraction import get_file_hash
from app.hashing import HashJobManager
from app.performance import measure_peak_rss_mb
from app.scanning import Scanner


class TrackingConnector(LocalStorageConnector):
    def __init__(self):
        self.opened = []

    def open_file(self, path):
        self.opened.append(path)
        return super().open_file(path)


class TrackingReader(io.BytesIO):
    def __init__(self, content):
        super().__init__(content)
        self.read_sizes = []

    def read(self, size=-1):
        self.read_sizes.append(size)
        return super().read(size)


class BlockingReader(io.BytesIO):
    def __init__(self, content):
        super().__init__(content)
        self.started = threading.Event()
        self.release = threading.Event()

    def read(self, size=-1):
        self.started.set()
        self.release.wait(timeout=3)
        return super().read(size)


class HashOnlyConnector(StorageConnector):
    def __init__(self, reader):
        self.reader = reader

    def walk(self, base_path):
        yield base_path, []

    def join_path(self, directory, name):
        return f'{directory}/{name}'

    def stat_file(self, path, name):
        return FileMetadata(path, name, 0, '', '', 'test-fingerprint')

    def open_file(self, path):
        self.reader.seek(0)
        return self.reader


class FailingHashConnector(LocalStorageConnector):
    def open_file(self, path):
        raise OSError('read denied')


class BlockingHashConnector(HashOnlyConnector):
    def stat_file(self, path, name):
        return FileMetadata(path, name, 5, '', '', 'test-fingerprint')


class OptionalHashingTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.root = Path(self.temp_dir.name)
        self.db_path = str(self.root / 'index.db')
        create_db(self.db_path)

    def tearDown(self):
        self.temp_dir.cleanup()

    def test_default_scan_indexes_metadata_without_opening_file_contents(self):
        root = self.root / 'source'
        root.mkdir()
        (root / 'document.txt').write_text('contents to hash', encoding='utf-8')
        connector = TrackingConnector()
        scanner = Scanner(self.db_path, connector, perf_log_path=None)

        result = scanner.scan_directory(str(root))

        self.assertEqual(connector.opened, [])
        self.assertEqual(result['perf']['stages']['hash_sec'], 0)
        self.assertEqual(result['perf']['bytes_hashed'], 0)
        self.assertEqual(result['perf']['mb_per_sec'], 0)
        self.assertGreater(result['perf']['indexed_mb_per_sec'], 0)
        conn = get_connection(self.db_path)
        try:
            row = conn.execute('SELECT hash, hash_status FROM files').fetchone()
        finally:
            conn.close()
        self.assertEqual(row, (None, 'not_requested'))

    def test_existing_hash_is_preserved_when_unchanged_and_marked_stale_on_change(self):
        now = datetime.now().isoformat()
        cursor = get_connection(self.db_path)
        try:
            file = FileMetadata('/source/a.txt', 'a.txt', 5, now, now, 'fingerprint-1')
            upsert_file(cursor.cursor(), file)
            cursor.execute(
                "UPDATE files SET hash = 'digest', hash_algorithm = 'sha256', "
                "hash_fingerprint = 'fingerprint-1', hash_status = 'complete' WHERE path = ?",
                (file.path,),
            )
            upsert_file(cursor.cursor(), file)
            unchanged = cursor.execute(
                'SELECT hash, hash_status FROM files WHERE path = ?', (file.path,)
            ).fetchone()
            changed = FileMetadata(file.path, file.name, 6, now, now, 'fingerprint-2')
            upsert_file(cursor.cursor(), changed)
            stale = cursor.execute(
                'SELECT hash, hash_status FROM files WHERE path = ?', (file.path,)
            ).fetchone()
            cursor.commit()
        finally:
            cursor.close()

        self.assertEqual(unchanged, ('digest', 'complete'))
        self.assertEqual(stale, ('digest', 'stale'))

    def test_legacy_hash_without_fingerprint_migrates_as_stale(self):
        legacy_db = str(self.root / 'legacy.db')
        conn = sqlite3.connect(legacy_db)
        conn.execute(
            'CREATE TABLE files (id INTEGER PRIMARY KEY, path TEXT UNIQUE, name TEXT, '
            'size INTEGER, created TEXT, modified TEXT, hash TEXT)'
        )
        conn.execute(
            "INSERT INTO files (path, name, size, created, modified, hash) "
            "VALUES ('/old/file.txt', 'file.txt', 1, '', '', 'legacy-digest')"
        )
        conn.commit()
        conn.close()

        create_db(legacy_db)

        conn = get_connection(legacy_db)
        try:
            row = conn.execute(
                'SELECT hash, hash_algorithm, hash_status FROM files'
            ).fetchone()
        finally:
            conn.close()
        self.assertEqual(row, ('legacy-digest', 'sha256', 'stale'))

    def test_hash_helper_reads_only_bounded_chunks(self):
        content = b'123456789abcdef'
        reader = TrackingReader(content)
        digest, bytes_read = get_file_hash(
            HashOnlyConnector(reader),
            '/fake/file',
            chunk_size=4,
        )

        self.assertEqual(digest, hashlib.sha256(content).hexdigest())
        self.assertEqual(bytes_read, len(content))
        self.assertTrue(all(0 < size <= 4 for size in reader.read_sizes))

    def test_hash_job_updates_only_requested_file_and_exposes_status(self):
        root = self.root / 'source'
        root.mkdir()
        first = root / 'first.txt'
        second = root / 'second.txt'
        first.write_bytes(b'first')
        second.write_bytes(b'second')
        connector = TrackingConnector()
        Scanner(self.db_path, connector, perf_log_path=None).scan_directory(str(root))
        conn = get_connection(self.db_path)
        try:
            file_ids = {
                name: file_id
                for file_id, name in conn.execute('SELECT id, name FROM files')
            }
        finally:
            conn.close()

        manager = HashJobManager(self.db_path, connector, chunk_size=2)
        try:
            job = manager.request_hashes([file_ids['first.txt']])
            deadline = time.monotonic() + 5
            while job['status'] in ('queued', 'running') and time.monotonic() < deadline:
                time.sleep(0.01)
                job = manager.get_job(job['id'])
        finally:
            manager.shutdown()

        self.assertEqual(job['status'], 'completed')
        self.assertEqual(job['files'][str(file_ids['first.txt'])]['status'], 'completed')
        conn = get_connection(self.db_path)
        try:
            rows = dict(conn.execute('SELECT name, hash_status FROM files'))
        finally:
            conn.close()
        self.assertEqual(rows, {'first.txt': 'complete', 'second.txt': 'not_requested'})
        self.assertEqual(set(connector.opened), {str(first)})

    def test_hash_job_marks_file_stale_if_it_changed_since_scan(self):
        root = self.root / 'source'
        root.mkdir()
        source = root / 'file.txt'
        source.write_bytes(b'old contents')
        connector = TrackingConnector()
        Scanner(self.db_path, connector, perf_log_path=None).scan_directory(str(root))
        conn = get_connection(self.db_path)
        try:
            file_id = conn.execute('SELECT id FROM files').fetchone()[0]
        finally:
            conn.close()

        source.write_bytes(b'new contents with another size')
        manager = HashJobManager(self.db_path, connector)
        try:
            job = manager.request_hashes([file_id])
            deadline = time.monotonic() + 5
            while job['status'] in ('queued', 'running') and time.monotonic() < deadline:
                time.sleep(0.01)
                job = manager.get_job(job['id'])
        finally:
            manager.shutdown()

        self.assertEqual(job['status'], 'failed')
        self.assertEqual(job['files'][str(file_id)]['status'], 'stale')
        self.assertIn('changed since the last scan', job['files'][str(file_id)]['error'])

    def test_hash_job_surfaces_read_errors(self):
        root = self.root / 'source'
        root.mkdir()
        (root / 'file.txt').write_bytes(b'contents')
        connector = FailingHashConnector()
        Scanner(self.db_path, connector, perf_log_path=None).scan_directory(str(root))
        conn = get_connection(self.db_path)
        try:
            file_id = conn.execute('SELECT id FROM files').fetchone()[0]
        finally:
            conn.close()

        manager = HashJobManager(self.db_path, connector)
        try:
            job = manager.request_hashes([file_id])
            deadline = time.monotonic() + 5
            while job['status'] in ('queued', 'running') and time.monotonic() < deadline:
                time.sleep(0.01)
                job = manager.get_job(job['id'])
        finally:
            manager.shutdown()

        self.assertEqual(job['status'], 'failed')
        self.assertEqual(job['files'][str(file_id)]['status'], 'failed')
        self.assertIn('read denied', job['files'][str(file_id)]['error'])

    def test_hash_job_cancellation_stops_between_chunks(self):
        reader = BlockingReader(b'contents')
        connector = BlockingHashConnector(reader)
        now = datetime.now().isoformat()
        conn = get_connection(self.db_path)
        try:
            cursor = conn.cursor()
            upsert_file(
                cursor,
                FileMetadata('/fake/file.txt', 'file.txt', 8, now, now, 'test-fingerprint'),
            )
            conn.commit()
            file_id = conn.execute('SELECT id FROM files').fetchone()[0]
        finally:
            conn.close()

        manager = HashJobManager(self.db_path, connector, chunk_size=2)
        try:
            job = manager.request_hashes([file_id])
            self.assertTrue(reader.started.wait(timeout=2))
            manager.cancel_job(job['id'])
            reader.release.set()
            deadline = time.monotonic() + 5
            job = manager.get_job(job['id'])
            while job['status'] in ('queued', 'running') and time.monotonic() < deadline:
                time.sleep(0.01)
                job = manager.get_job(job['id'])
        finally:
            reader.release.set()
            manager.shutdown()

        self.assertEqual(job['status'], 'cancelled')
        self.assertEqual(job['files'][str(file_id)]['status'], 'cancelled')

    @patch('app.performance._windows_peak_rss_bytes', return_value=16 * 1024 * 1024)
    @patch('app.performance.sys.platform', 'win32')
    def test_peak_rss_measurement_uses_windows_fallback(self, _windows_peak_rss_bytes):
        self.assertEqual(measure_peak_rss_mb(), 16)


if __name__ == '__main__':
    unittest.main()
