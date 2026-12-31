"""Flask routes for browsing, searching, and controlling the file index."""

import csv
import io
import os
from datetime import datetime, timezone

from flask import Blueprint, Response, current_app, jsonify, redirect, render_template, request, url_for

from app.db import (
    clear_index,
    create_db,
    get_current_duplicate_groups,
    get_file_details,
    get_file_for_refresh,
    get_connection,
    mark_file_deleted,
    query_files,
    upsert_file,
)
from app.duplicates import DuplicateRemovalError, remove_duplicate_copies
from app.extraction import enrich_file_row, format_size
from app.performance import load_perf_entries, summarize_perf_entries
from app.search import list_file_types, normalize_sort

web_bp = Blueprint('web', __name__)


def _get_scanner():
    return current_app.extensions['scanner']


def _get_hash_jobs():
    return current_app.extensions['hash_jobs']


def _get_duplicate_scans():
    return current_app.extensions['duplicate_scans']


def _duplicate_page_context(removal: bool = False) -> dict:
    query = request.args.get('q', '').strip().casefold()
    min_size = request.args.get('min_size', 0, type=int)
    max_size = request.args.get('max_size', 0, type=int)
    sort = request.args.get('sort', 'savings')
    direction = request.args.get('dir', 'desc')
    if sort not in ('savings', 'size', 'copies', 'name'):
        sort = 'savings'
    if direction not in ('asc', 'desc'):
        direction = 'desc'
    page = max(1, request.args.get('page', 1, type=int))
    groups = get_current_duplicate_groups(current_app.config['DB_PATH'])
    if query:
        groups = [
            group for group in groups
            if any(
                query in file['name'].casefold() or query in file['path'].casefold()
                for file in group['files']
            )
        ]
    if min_size:
        groups = [group for group in groups if group['size'] >= min_size]
    if max_size:
        groups = [group for group in groups if group['size'] <= max_size]
    sort_keys = {
        'savings': lambda group: group['reclaimable_bytes'],
        'size': lambda group: group['size'],
        'copies': lambda group: group['count'],
        'name': lambda group: group['files'][0]['name'].casefold(),
    }
    groups.sort(key=sort_keys[sort], reverse=direction == 'desc')
    total_groups = len(groups)
    per_page = 50
    total_pages = max(1, (total_groups + per_page - 1) // per_page)
    page = min(page, total_pages)
    visible_groups = groups[(page - 1) * per_page:page * per_page]
    return {
        'groups': visible_groups,
        'group_count': total_groups,
        'duplicate_file_count': sum(group['count'] for group in groups),
        'reclaimable_bytes': sum(group['reclaimable_bytes'] for group in groups),
        'page': page,
        'total_pages': total_pages,
        'query': request.args.get('q', '').strip(),
        'min_size': min_size or '',
        'max_size': max_size or '',
        'sort': sort,
        'direction': direction,
        'removal': removal,
        'format_size': format_size,
    }


@web_bp.route('/status')
def status():
    scanner = _get_scanner()
    return jsonify(scanner.get_status())


@web_bp.route('/')
def index():
    page = max(1, request.args.get('page', 1, type=int))
    show_junk = request.args.get('show_junk', '0') == '1'
    show_deleted = request.args.get('show_deleted', '0') == '1'
    search_query = request.args.get('q', '').strip()
    sort, direction = normalize_sort(
        request.args.get('sort', 'modified'),
        request.args.get('dir', 'desc'),
    )

    raw_files, total, total_pages, page = query_files(
        db_path=current_app.config['DB_PATH'],
        show_junk=show_junk,
        search_query=search_query or None,
        sort=sort,
        direction=direction,
        page=page,
        per_page=current_app.config['PER_PAGE'],
        show_deleted=show_deleted,
    )

    files = [
        enrich_file_row(
            file_id, name, path, size, modified, file_hash, hash_status,
            hash_error, is_deleted, deleted_at
        )
        for (
            file_id, name, path, size, modified, file_hash, hash_status,
            hash_error, is_deleted, deleted_at
        ) in raw_files
    ]

    scanner = _get_scanner()
    meta = scanner.get_metadata()
    types = list_file_types(meta)
    scan_status = scanner.get_status()

    return render_template(
        'index.html',
        files=files,
        meta=meta,
        types=types,
        page=page,
        total_pages=total_pages,
        total=total,
        show_junk=show_junk,
        show_deleted=show_deleted,
        search_query=search_query,
        sort=sort,
        direction=direction,
        scanning=scan_status['scanning'],
        progress_count=scan_status['file_count'],
        progress_dir=scan_status['current_dir'],
    )


@web_bp.route('/action', methods=['POST'])
def action():
    action_type = request.form.get('action')
    demo = 'demo' in request.form
    scan_dir = request.form.get('scan_dir') or current_app.config['SCAN_DIR']
    db_path = current_app.config['DB_PATH']
    scanner = _get_scanner()
    hash_jobs = _get_hash_jobs()
    duplicate_scans = _get_duplicate_scans()

    if action_type == 'initialize':
        if scanner.is_scanning() or hash_jobs.has_active_jobs() or duplicate_scans.has_active_scan():
            return 'Wait for active scans and hash jobs to finish before initializing.', 409
        if 'clear' in request.form:
            clear_index(db_path)
        create_db(db_path)
    elif action_type == 'scan':
        if hash_jobs.has_active_jobs() or duplicate_scans.has_active_scan():
            return 'Wait for active hash jobs to finish before starting a scan.', 409
        scanner.start_scan(scan_dir, demo_mode=demo)
    elif action_type == 'stop':
        scanner.stop_scan()

    return redirect(url_for('web.index'))


@web_bp.route('/api/hash-jobs', methods=['POST'])
def request_hashes():
    scanner = _get_scanner()
    if scanner.is_scanning() or _get_duplicate_scans().has_active_scan():
        return jsonify({'error': 'Wait for the active scan to finish before hashing files.'}), 409

    payload = request.get_json(silent=True)
    file_ids = payload.get('file_ids') if isinstance(payload, dict) else None
    if not isinstance(file_ids, list):
        return jsonify({'error': 'JSON body must include a file_ids array.'}), 400

    try:
        job = _get_hash_jobs().request_hashes(file_ids)
    except ValueError as exc:
        return jsonify({'error': str(exc)}), 400
    except LookupError as exc:
        return jsonify({'error': str(exc)}), 404
    except RuntimeError as exc:
        return jsonify({'error': str(exc)}), 409
    return jsonify(job), 202


@web_bp.route('/api/hash-jobs/<job_id>', methods=['GET'])
def hash_job_status(job_id: str):
    job = _get_hash_jobs().get_job(job_id)
    if job is None:
        return jsonify({'error': 'Hash job not found.'}), 404
    return jsonify(job)


@web_bp.route('/api/hash-jobs/<job_id>/cancel', methods=['POST'])
def cancel_hash_job(job_id: str):
    if _get_duplicate_scans().has_active_scan():
        return jsonify({'error': 'Cancel the duplicate scan instead of its active hash batch.'}), 409
    job = _get_hash_jobs().cancel_job(job_id)
    if job is None:
        return jsonify({'error': 'Hash job not found.'}), 404
    return jsonify(job), 202


@web_bp.route('/api/files/<int:file_id>', methods=['GET'])
def file_details(file_id: int):
    details = get_file_details(current_app.config['DB_PATH'], file_id)
    if details is None:
        return jsonify({'error': 'Indexed file not found.'}), 404
    return jsonify(details)


@web_bp.route('/api/files/<int:file_id>/refresh', methods=['POST'])
def refresh_file(file_id: int):
    scanner = _get_scanner()
    hash_jobs = _get_hash_jobs()
    if scanner.is_scanning() or hash_jobs.has_active_jobs() or _get_duplicate_scans().has_active_scan():
        return jsonify({'error': 'Wait for active scans and hash jobs to finish before refreshing a file.'}), 409

    payload = request.get_json(silent=True)
    hash_selected = payload.get('hash_selected', False) if isinstance(payload, dict) else False
    if not isinstance(hash_selected, bool):
        return jsonify({'error': 'hash_selected must be a boolean.'}), 400

    db_path = current_app.config['DB_PATH']
    indexed_file = get_file_for_refresh(db_path, file_id)
    if indexed_file is None:
        return jsonify({'error': 'Indexed file not found.'}), 404
    path, name = indexed_file

    try:
        file_meta = scanner.connector.stat_file(path, name)
    except FileNotFoundError:
        deleted_at = datetime.now(timezone.utc).isoformat()
        if not mark_file_deleted(db_path, file_id, deleted_at):
            return jsonify({'error': 'Indexed file not found.'}), 404
        return jsonify(get_file_details(db_path, file_id))
    except PermissionError as exc:
        return jsonify({'error': f'File access denied: {exc}'}), 403
    except OSError as exc:
        return jsonify({'error': f'Unable to refresh file metadata: {exc}'}), 500

    conn = get_connection(db_path)
    try:
        upsert_file(conn.cursor(), file_meta)
        conn.commit()
    finally:
        conn.close()

    details = get_file_details(db_path, file_id)
    if details is None:
        return jsonify({'error': 'Indexed file not found after refresh.'}), 404
    details['hash_job'] = None
    if hash_selected:
        try:
            details['hash_job'] = hash_jobs.request_hashes([file_id])
        except (ValueError, LookupError, RuntimeError) as exc:
            return jsonify({'error': f'Metadata refreshed, but hashing could not be queued: {exc}'}), 409
    return jsonify(details)


@web_bp.route('/duplicates')
def duplicates():
    return render_template('duplicates.html', **_duplicate_page_context())


@web_bp.route('/duplicates/removal')
def duplicate_removal():
    return render_template(
        'duplicate_removal.html',
        **_duplicate_page_context(removal=True),
    )


@web_bp.route('/api/duplicates', methods=['GET'])
def duplicate_groups():
    return jsonify(get_current_duplicate_groups(current_app.config['DB_PATH']))


@web_bp.route('/api/duplicates/scan', methods=['POST'])
def start_duplicate_scan():
    if _get_scanner().is_scanning():
        return jsonify({'error': 'Wait for the active file scan to finish before checking duplicates.'}), 409
    try:
        job = _get_duplicate_scans().start()
    except RuntimeError as exc:
        return jsonify({'error': str(exc)}), 409
    return jsonify(job), 202


@web_bp.route('/api/duplicates/scans/<job_id>', methods=['GET'])
def duplicate_scan_status(job_id: str):
    job = _get_duplicate_scans().get_job(job_id)
    if job is None:
        return jsonify({'error': 'Duplicate scan not found.'}), 404
    return jsonify(job)


@web_bp.route('/api/duplicates/scans/<job_id>/cancel', methods=['POST'])
def cancel_duplicate_scan(job_id: str):
    job = _get_duplicate_scans().cancel(job_id)
    if job is None:
        return jsonify({'error': 'Duplicate scan not found.'}), 404
    return jsonify(job), 202


@web_bp.route('/duplicates/export.csv')
def export_duplicate_groups():
    groups = get_current_duplicate_groups(current_app.config['DB_PATH'])
    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow(('SHA-256', 'File count', 'Size each (bytes)', 'Group total (bytes)',
                     'Estimated reclaimable (bytes)', 'Path'))
    for group in groups:
        for file in group['files']:
            writer.writerow((
                group['hash'], group['count'], group['size'], group['total_bytes'],
                group['reclaimable_bytes'], file['path'],
            ))
    return Response(
        output.getvalue(),
        mimetype='text/csv; charset=utf-8',
        headers={'Content-Disposition': 'attachment; filename="mnemosylva-duplicates.csv"'},
    )


@web_bp.route('/api/duplicates/remove', methods=['POST'])
def remove_duplicate_group():
    if (
        _get_scanner().is_scanning()
        or _get_hash_jobs().has_active_jobs()
        or _get_duplicate_scans().has_active_scan()
    ):
        return jsonify({'error': 'Wait for active scans or hash jobs to finish before removing files.'}), 409
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict) or payload.get('confirmed') is not True:
        return jsonify({'error': 'Explicit confirmation is required to remove duplicate files.'}), 400
    digest = payload.get('hash')
    size = payload.get('size')
    keep_id = payload.get('keep_id')
    delete_ids = payload.get('delete_ids')
    if (
        not isinstance(digest, str)
        or len(digest) != 64
        or not isinstance(size, int)
        or isinstance(size, bool)
        or not isinstance(keep_id, int)
        or isinstance(keep_id, bool)
        or not isinstance(delete_ids, list)
        or any(not isinstance(file_id, int) or isinstance(file_id, bool) for file_id in delete_ids)
    ):
        return jsonify({'error': 'A SHA-256 group, keep_id, and delete_ids array are required.'}), 400
    try:
        removed_ids = remove_duplicate_copies(
            current_app.config['DB_PATH'],
            _get_scanner().connector,
            digest,
            size,
            keep_id,
            delete_ids,
        )
    except DuplicateRemovalError as exc:
        return jsonify({'error': str(exc), 'removed_ids': exc.removed_ids}), exc.status_code
    return jsonify({'removed_ids': removed_ids})


@web_bp.route('/performance')
def performance():
    log_path = current_app.config['PERF_LOG_PATH']
    entries = load_perf_entries(log_path)
    summary = summarize_perf_entries(entries)
    return render_template(
        'performance.html',
        entries=entries,
        summary=summary,
        log_path=log_path,
        format_size=format_size,
    )


@web_bp.route('/performance/raw')
def performance_raw():
    log_path = current_app.config['PERF_LOG_PATH']
    if not log_path or not os.path.exists(log_path):
        return Response('', mimetype='text/plain; charset=utf-8')
    with open(log_path, 'r', encoding='utf-8') as f:
        content = f.read()
    return Response(content, mimetype='text/plain; charset=utf-8')

