"""Mnemosylva Flask application factory."""

from __future__ import annotations

from typing import TYPE_CHECKING

from app import config as default_config
from app.connectors import LocalStorageConnector, StorageConnector
from app.duplicates import DuplicateScanManager
from app.hashing import HashJobManager
from app.scanning import ScanState, Scanner

if TYPE_CHECKING:
    from flask import Flask


def create_app(
    config_overrides: dict | None = None,
    connector: StorageConnector | None = None,
) -> Flask:
    """Create and configure the Mnemosylva Flask application."""
    from flask import Flask

    from app.routes import web_bp

    app = Flask(__name__)
    app.config.from_object(default_config)

    if config_overrides:
        app.config.update(config_overrides)

    storage_connector = connector if connector is not None else LocalStorageConnector()
    scan_state = ScanState(
        demo_mode=app.config['DEFAULT_DEMO_MODE'],
        verbose=app.config['DEFAULT_VERBOSE'],
    )
    app.extensions['scanner'] = Scanner(
        db_path=app.config['DB_PATH'],
        connector=storage_connector,
        state=scan_state,
        max_demo_files=app.config['MAX_DEMO_FILES'],
        perf_log_path=app.config['PERF_LOG_PATH'],
    )
    app.extensions['hash_jobs'] = HashJobManager(
        db_path=app.config['DB_PATH'],
        connector=storage_connector,
        max_batch=app.config['MAX_HASH_BATCH'],
    )
    app.extensions['duplicate_scans'] = DuplicateScanManager(
        db_path=app.config['DB_PATH'],
        hash_jobs=app.extensions['hash_jobs'],
        max_batch=app.config['MAX_HASH_BATCH'],
    )

    app.register_blueprint(web_bp)
    return app
