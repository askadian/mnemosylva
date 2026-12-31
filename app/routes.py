"""Flask routes for browsing, searching, and controlling the file index."""

import os

from flask import Blueprint, Response, current_app, jsonify, redirect, render_template, request, url_for

from app.db import clear_index, create_db, query_files
from app.extraction import enrich_file_row, format_size
from app.performance import load_perf_entries, summarize_perf_entries
from app.search import list_file_types, normalize_sort

web_bp = Blueprint('web', __name__)


def _get_scanner():
    return current_app.extensions['scanner']


def _get_hash_jobs():
    return current_app.extensions['hash_jobs']


@web_bp.route('/status')
def status():
    scanner = _get_scanner()
    return jsonify(scanner.get_status())


@web_bp.route('/')
def index():
    page = max(1, request.args.get('page', 1, type=int))
    show_junk = request.args.get('show_junk', '0') == '1'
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
    )

    files = [
        enrich_file_row(file_id, name, path, size, modified, file_hash, hash_status, hash_error)
        for file_id, name, path, size, modified, file_hash, hash_status, hash_error in raw_files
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

    if action_type == 'initialize':
        if scanner.is_scanning() or hash_jobs.has_active_jobs():
            return 'Wait for active scans and hash jobs to finish before initializing.', 409
        if 'clear' in request.form:
            clear_index(db_path)
        create_db(db_path)
    elif action_type == 'scan':
        if hash_jobs.has_active_jobs():
            return 'Wait for active hash jobs to finish before starting a scan.', 409
        scanner.start_scan(scan_dir, demo_mode=demo)
    elif action_type == 'stop':
        scanner.stop_scan()

    return redirect(url_for('web.index'))


@web_bp.route('/api/hash-jobs', methods=['POST'])
def request_hashes():
    scanner = _get_scanner()
    if scanner.is_scanning():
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
    job = _get_hash_jobs().cancel_job(job_id)
    if job is None:
        return jsonify({'error': 'Hash job not found.'}), 404
    return jsonify(job), 202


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

