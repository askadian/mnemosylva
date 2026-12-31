"""Background, opt-in file hashing jobs."""

import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone

from app.config import HASH_CHUNK_SIZE, MAX_HASH_BATCH
from app.connectors.base import StorageConnector
from app.db import (
    get_connection,
    queue_hash_files,
    query_hash_candidates,
    save_file_hash,
    set_hash_status,
)
from app.extraction import HashCancelledError, get_file_hash


class FileChangedError(Exception):
    """Raised when a file no longer matches its indexed metadata."""


class HashJobManager:
    """Runs bounded, cancellable hash jobs against indexed file IDs."""

    def __init__(
        self,
        db_path: str,
        connector: StorageConnector,
        chunk_size: int = HASH_CHUNK_SIZE,
        max_batch: int = MAX_HASH_BATCH,
    ) -> None:
        self.db_path = db_path
        self.connector = connector
        self.chunk_size = chunk_size
        self.max_batch = max_batch
        self._lock = threading.Lock()
        self._jobs: dict[str, dict] = {}
        self._cancel_events: dict[str, threading.Event] = {}
        self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix='file-hash')

    def request_hashes(self, file_ids: list[int]) -> dict:
        if not file_ids:
            raise ValueError('file_ids must contain at least one indexed file ID')
        if len(file_ids) > self.max_batch:
            raise ValueError(f'At most {self.max_batch} files can be requested at once')
        if any(isinstance(file_id, bool) or not isinstance(file_id, int) or file_id <= 0 for file_id in file_ids):
            raise ValueError('file_ids must be positive integers')

        unique_ids = list(dict.fromkeys(file_ids))
        with self._lock:
            rows = query_hash_candidates(self.db_path, unique_ids)
            rows_by_id = {row[0]: row for row in rows}
            missing_ids = [file_id for file_id in unique_ids if file_id not in rows_by_id]
            if missing_ids:
                raise LookupError(f'Files are not indexed: {missing_ids}')
            active = [row[0] for row in rows if row[4] in ('queued', 'running')]
            if active:
                raise RuntimeError(f'Hashing is already queued or running for file IDs: {active}')

            queue_hash_files(self.db_path, unique_ids)
            job_id = str(uuid.uuid4())
            created_at = datetime.now(timezone.utc).isoformat()
            job = {
                'id': job_id,
                'status': 'queued',
                'created_at': created_at,
                'updated_at': created_at,
                'total': len(unique_ids),
                'processed': 0,
                'bytes_hashed': 0,
                'duration_sec': 0.0,
                'cancel_requested': False,
                'files': {
                    str(file_id): {'status': 'queued', 'error': None}
                    for file_id in unique_ids
                },
            }
            cancel_event = threading.Event()
            self._jobs[job_id] = job
            self._cancel_events[job_id] = cancel_event
            self._executor.submit(self._run_job, job_id, unique_ids, cancel_event)
        return self.get_job(job_id)

    def has_active_jobs(self) -> bool:
        with self._lock:
            return any(job['status'] in ('queued', 'running') for job in self._jobs.values())

    def get_job(self, job_id: str) -> dict | None:
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None:
                return None
            return {
                **job,
                'files': {key: dict(value) for key, value in job['files'].items()},
            }

    def cancel_job(self, job_id: str) -> dict | None:
        with self._lock:
            job = self._jobs.get(job_id)
            event = self._cancel_events.get(job_id)
            if job is None:
                return None
            if job['status'] not in ('completed', 'failed', 'cancelled'):
                job['cancel_requested'] = True
                job['updated_at'] = datetime.now(timezone.utc).isoformat()
                event.set()
        return self.get_job(job_id)

    def shutdown(self) -> None:
        self._executor.shutdown(wait=True, cancel_futures=False)

    def _update_file(self, job_id: str, file_id: int, status: str, error: str | None = None) -> None:
        with self._lock:
            job = self._jobs[job_id]
            item = job['files'][str(file_id)]
            if item['status'] not in ('completed', 'failed', 'stale', 'cancelled'):
                item['status'] = status
                item['error'] = error
                if status in ('completed', 'failed', 'stale', 'cancelled'):
                    job['processed'] += 1
            job['updated_at'] = datetime.now(timezone.utc).isoformat()

    def _run_job(self, job_id: str, file_ids: list[int], cancel_event: threading.Event) -> None:
        start = time.perf_counter()
        with self._lock:
            self._jobs[job_id]['status'] = 'running'
            self._jobs[job_id]['updated_at'] = datetime.now(timezone.utc).isoformat()

        for file_id in file_ids:
            if cancel_event.is_set():
                set_hash_status(self.db_path, file_id, 'cancelled', 'Cancelled by user')
                self._update_file(job_id, file_id, 'cancelled', 'Cancelled by user')
                continue

            try:
                conn = get_connection(self.db_path)
                try:
                    row = conn.execute(
                        'SELECT path, name, file_fingerprint FROM files WHERE id = ?',
                        (file_id,),
                    ).fetchone()
                finally:
                    conn.close()
                if row is None:
                    raise LookupError(f'Indexed file ID {file_id} no longer exists')
                path, name, indexed_fingerprint = row
                set_hash_status(self.db_path, file_id, 'running')

                if not indexed_fingerprint:
                    raise FileChangedError('File fingerprint is unavailable; rescan before hashing')
                before = self.connector.stat_file(path, name)
                if before.fingerprint != indexed_fingerprint:
                    raise FileChangedError('File changed since the last scan; rescan before hashing')

                digest, bytes_read = get_file_hash(
                    self.connector,
                    path,
                    chunk_size=self.chunk_size,
                    should_cancel=cancel_event.is_set,
                )
                if cancel_event.is_set():
                    raise HashCancelledError('Cancelled by user')

                after = self.connector.stat_file(path, name)
                if after.fingerprint != before.fingerprint:
                    raise FileChangedError('File changed while it was being hashed')
                if not save_file_hash(self.db_path, file_id, before.fingerprint, digest):
                    raise FileChangedError('Indexed metadata changed while hashing; rescan and retry')

                with self._lock:
                    self._jobs[job_id]['bytes_hashed'] += bytes_read
                self._update_file(job_id, file_id, 'completed')
            except HashCancelledError as exc:
                set_hash_status(self.db_path, file_id, 'cancelled', str(exc))
                self._update_file(job_id, file_id, 'cancelled', str(exc))
            except FileChangedError as exc:
                set_hash_status(self.db_path, file_id, 'stale', str(exc))
                self._update_file(job_id, file_id, 'stale', str(exc))
            except Exception as exc:
                set_hash_status(self.db_path, file_id, 'failed', str(exc))
                self._update_file(job_id, file_id, 'failed', str(exc))

        duration = time.perf_counter() - start
        with self._lock:
            job = self._jobs[job_id]
            job['duration_sec'] = round(duration, 6)
            item_statuses = {item['status'] for item in job['files'].values()}
            if 'cancelled' in item_statuses or cancel_event.is_set():
                job['status'] = 'cancelled'
            elif item_statuses.intersection({'failed', 'stale'}):
                job['status'] = 'failed'
            else:
                job['status'] = 'completed'
            job['updated_at'] = datetime.now(timezone.utc).isoformat()
