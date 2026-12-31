"""Duplicate candidate hashing and explicitly confirmed removal."""

import threading
import time
import uuid
from datetime import datetime, timezone

from app.config import MAX_HASH_BATCH
from app.db import (
    get_connection,
    get_current_duplicate_groups,
    mark_file_deleted,
    query_duplicate_hash_candidates,
)
from app.extraction import get_file_hash


def _current_hash(row: tuple) -> bool:
    return (
        row[9] == 'complete'
        and row[7] == 'sha256'
        and row[6] is not None
        and row[5] is not None
        and row[8] == row[5]
    )


class DuplicateScanManager:
    """Coordinates duplicate candidate hashing using the existing hash jobs."""

    def __init__(self, db_path: str, hash_jobs, max_batch: int = MAX_HASH_BATCH) -> None:
        self.db_path = db_path
        self.hash_jobs = hash_jobs
        self.max_batch = max_batch
        self._lock = threading.Lock()
        self._jobs: dict[str, dict] = {}
        self._cancel_events: dict[str, threading.Event] = {}
        self._threads: dict[str, threading.Thread] = {}

    def start(self) -> dict:
        with self._lock:
            if any(job['status'] in ('queued', 'running') for job in self._jobs.values()):
                raise RuntimeError('A duplicate scan is already active.')
            if self.hash_jobs.has_active_jobs():
                raise RuntimeError('Wait for active hash jobs to finish before scanning for duplicates.')

            rows = query_duplicate_hash_candidates(self.db_path)
            size_counts: dict[int, int] = {}
            for row in rows:
                size_counts[row[3]] = size_counts.get(row[3], 0) + 1
            candidates = [row for row in rows if size_counts[row[3]] > 1]
            needs_hash = [row for row in candidates if not _current_hash(row)]
            cached = len(candidates) - len(needs_hash)
            job_id = str(uuid.uuid4())
            created_at = datetime.now(timezone.utc).isoformat()
            job = {
                'id': job_id,
                'status': 'queued',
                'created_at': created_at,
                'updated_at': created_at,
                'total': len(candidates),
                'processed': cached,
                'cached': cached,
                'hash_required': len(needs_hash),
                'bytes_hashed': 0,
                'files': {
                    str(row[0]): {
                        'status': 'complete' if _current_hash(row) else 'queued',
                        'error': None,
                        'name': row[2],
                        'path': row[1],
                    }
                    for row in candidates
                },
                'error': None,
            }
            cancel_event = threading.Event()
            self._jobs[job_id] = job
            self._cancel_events[job_id] = cancel_event
            thread = threading.Thread(
                target=self._run,
                args=(job_id, [row[0] for row in needs_hash], cancel_event),
                name='duplicate-scan',
                daemon=True,
            )
            self._threads[job_id] = thread
            thread.start()
        return self.get_job(job_id)

    def get_job(self, job_id: str) -> dict | None:
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None:
                return None
            return {**job, 'files': {key: dict(value) for key, value in job['files'].items()}}

    def cancel(self, job_id: str) -> dict | None:
        with self._lock:
            job = self._jobs.get(job_id)
            event = self._cancel_events.get(job_id)
            if job is None:
                return None
            if job['status'] in ('queued', 'running'):
                event.set()
                job['updated_at'] = datetime.now(timezone.utc).isoformat()
        return self.get_job(job_id)

    def has_active_scan(self) -> bool:
        with self._lock:
            return any(job['status'] in ('queued', 'running') for job in self._jobs.values())

    def shutdown(self) -> None:
        for thread in self._threads.values():
            thread.join()

    def _update(self, job_id: str, **changes) -> None:
        with self._lock:
            self._jobs[job_id].update(changes)
            self._jobs[job_id]['updated_at'] = datetime.now(timezone.utc).isoformat()

    def _run(self, job_id: str, file_ids: list[int], cancel_event: threading.Event) -> None:
        self._update(job_id, status='running')
        try:
            for start in range(0, len(file_ids), self.max_batch):
                if cancel_event.is_set():
                    break
                batch = file_ids[start:start + self.max_batch]
                hash_job = self.hash_jobs.request_hashes(batch)
                while hash_job['status'] in ('queued', 'running'):
                    if cancel_event.is_set():
                        self.hash_jobs.cancel_job(hash_job['id'])
                    time.sleep(0.1)
                    hash_job = self.hash_jobs.get_job(hash_job['id'])
                    with self._lock:
                        job = self._jobs[job_id]
                        completed_hashes = sum(
                            item['status'] in ('completed', 'failed', 'stale', 'cancelled')
                            for item in hash_job['files'].values()
                        )
                        job['processed'] = job['cached'] + start + completed_hashes
                        for file_id, result in hash_job['files'].items():
                            job['files'][file_id] = {
                                **job['files'][file_id],
                                **result,
                            }
                        job['updated_at'] = datetime.now(timezone.utc).isoformat()
                with self._lock:
                    job = self._jobs[job_id]
                    job['processed'] = job['cached'] + start + hash_job['processed']
                    job['bytes_hashed'] += hash_job.get('bytes_hashed', 0)
                    for file_id, result in hash_job['files'].items():
                        job['files'][file_id] = {
                            **job['files'][file_id],
                            **result,
                        }
                if cancel_event.is_set():
                    break
            self._annotate_duplicate_matches(job_id)
            status = 'cancelled' if cancel_event.is_set() else 'completed'
            self._update(job_id, status=status)
        except Exception as exc:
            self._update(job_id, status='failed', error=str(exc))

    def _annotate_duplicate_matches(self, job_id: str) -> None:
        duplicate_ids = {
            file['id']
            for group in get_current_duplicate_groups(self.db_path)
            for file in group['files']
        }
        with self._lock:
            job = self._jobs[job_id]
            for file_id, outcome in job['files'].items():
                if outcome['status'] not in ('complete', 'completed'):
                    continue
                outcome['duplicate_match'] = int(file_id) in duplicate_ids


class DuplicateRemovalError(Exception):
    def __init__(
        self,
        message: str,
        removed_ids: list[int] | None = None,
        status_code: int = 409,
    ) -> None:
        super().__init__(message)
        self.removed_ids = removed_ids or []
        self.status_code = status_code


def remove_duplicate_copies(
    db_path: str,
    connector,
    digest: str,
    size: int,
    keep_id: int,
    delete_ids: list[int],
) -> list[int]:
    """Remove explicitly selected copies after rechecking each file's identity."""
    groups = get_current_duplicate_groups(db_path)
    group = next(
        (item for item in groups if item['hash'] == digest and item['size'] == size),
        None,
    )
    if group is None:
        raise DuplicateRemovalError('This duplicate group is no longer current. Scan again.')

    member_ids = {file['id'] for file in group['files']}
    if (
        keep_id not in member_ids
        or not delete_ids
        or len(set(delete_ids)) != len(delete_ids)
        or keep_id in delete_ids
        or not set(delete_ids).issubset(member_ids)
    ):
        raise DuplicateRemovalError('Choose one copy to keep and valid copies to remove.')
    if len(member_ids - set(delete_ids)) < 1:
        raise DuplicateRemovalError('At least one copy must remain in each duplicate group.')
    if not callable(getattr(connector, 'delete_file', None)):
        raise DuplicateRemovalError(
            'This storage connector does not support file removal.',
            status_code=501,
        )

    conn = get_connection(db_path)
    try:
        rows = {
            row[0]: row
            for row in conn.execute(
                """SELECT id, path, name, size, file_fingerprint, hash_fingerprint, hash
                   FROM files
                   WHERE id IN ({}) AND is_deleted = 0
                     AND hash_status = 'complete' AND hash_algorithm = 'sha256'
                     AND file_fingerprint = hash_fingerprint""".format(
                    ','.join('?' for _ in member_ids)
                ),
                list(member_ids),
            )
        }
    finally:
        conn.close()
    if set(rows) != member_ids or any(row[6] != digest for row in rows.values()):
        raise DuplicateRemovalError('Duplicate metadata changed. Scan again before removing files.')

    removed = []
    for file_id in delete_ids:
        row = rows[file_id]
        path, name, size, fingerprint = row[1], row[2], row[3], row[4]
        try:
            before = connector.stat_file(path, name)
            if before.size != size or before.fingerprint != fingerprint:
                raise DuplicateRemovalError(f'{path} changed since it was scanned.')
            actual_digest, _bytes_read = get_file_hash(connector, path)
            after = connector.stat_file(path, name)
            if (
                actual_digest != digest
                or after.size != size
                or after.fingerprint != fingerprint
                or before.fingerprint != after.fingerprint
            ):
                raise DuplicateRemovalError(f'{path} no longer matches the duplicate group.')
            connector.delete_file(path)
            removed.append(file_id)
            if not mark_file_deleted(
                db_path,
                file_id,
                datetime.now(timezone.utc).isoformat(),
            ):
                raise DuplicateRemovalError(f'{path} was removed but its index record could not be updated.')
        except DuplicateRemovalError as exc:
            raise DuplicateRemovalError(str(exc), removed, exc.status_code) from exc
        except PermissionError as exc:
            raise DuplicateRemovalError(
                f'File access denied for {path}: {exc}',
                removed,
                403,
            ) from exc
        except Exception as exc:
            raise DuplicateRemovalError(
                f'Unable to remove {path}: {exc}',
                removed,
                500,
            ) from exc
    return removed
