# Mnemosylva Documentation

Mnemosylva – mnemo- (memory) + sylva (forest) — “forest of memory”

This document provides a comprehensive overview of the Mnemosylva application, covering its usage and technical details.

## User Guide

This guide will help you set up and use Mnemosylva to index and browse your files.

### Prerequisites

*   **Python 3:** Mnemosylva is a Python application. You'll need Python 3 installed on your system. You can download it from [python.org](https://www.python.org/).
*   **Web Browser:** A modern web browser (like Chrome, Firefox, Edge, or Safari) is needed to access the user interface.

### Setup and Running the Application

1.  **Download:** Get the `mnemosylva.py` file.
2.  **Open a Terminal or Command Prompt:** Navigate to the directory where you saved `mnemosylva.py`.
3.  **Run the Application:** Execute the script using Python:
    ```bash
    python mnemosylva.py
    ```
4.  **Access the Web Interface:**
    *   The application should automatically attempt to open a new tab in your default web browser at `http://127.0.0.1:5000`.
    *   If it doesn't open automatically, manually open your web browser and go to `http://127.0.0.1:5000`.

### Using the Web Interface

The web interface allows you to manage the file index and browse its contents.

**1. Initializing the Database:**

*   Before you can scan any files, you need to initialize the database.
*   Click the **"Initialize"** button.
*   **Optional:** If you want to start with a completely fresh index (removing any previously indexed files), check the **"Remove existing index"** box *before* clicking "Initialize".

**2. Scanning Files:**

*   Once the database is initialized, you can start scanning directories.
*   A scan indexes file metadata only; it does not read file contents to calculate hashes.
*   **Specify Directory (Optional):**
    *   By default, Mnemosylva will scan your user's home directory (e.g., `/home/youruser` on Linux, `C:\Users\youruser` on Windows - note the double backslash for Windows paths in this documentation).
    *   To scan a different directory, type its full path into the **"Directory"** text field (e.g., `/mnt/data/photos` or `D:\Documents`).
*   **Demo Mode (Optional):**
    *   If you want to do a quick test scan, check the **"Demo mode"** box. This will limit the scan to a small number of files (currently 50). This is useful for quickly seeing how the application works without waiting for a full scan of a large directory.
*   **Start Scan:** Click the **"Scan"** button.
    *   The scan will run in the background. You can continue to use the application interface, but it might be less responsive during very intensive scanning.
    *   Console output (in the terminal where you ran `python mnemosylva.py`) will show verbose progress if `VERBOSE` is enabled (which it is by default).

**3. Monitoring Scan Progress & Metadata:**

*   The **"Scan Metadata"** section on the page will update after a scan is completed or stopped. It shows:
    *   **Start:** The time the last scan started.
    *   **End:** The time the last scan finished.
    *   **File Count:** The number of files processed in the last scan.
    *   **File Types:** A summary of the different file extensions found and how many of each.

**4. Hashing Selected Files:**

*   Select one or more files using the checkboxes in the file table, then click **"Hash selected"**.
*   SHA-256 hashing runs as a background job and reads files in bounded chunks. Progress is shown in the page, and the job can be cancelled.
*   Each file shows its hash state: `not_requested`, `queued`, `running`, `complete`, `stale`, `failed`, or `cancelled`.
*   A hash can be requested programmatically by posting indexed file IDs to `POST /api/hash-jobs`:

    ```bash
    curl -X POST http://127.0.0.1:5000/api/hash-jobs \
      -H 'Content-Type: application/json' \
      -d '{"file_ids":[1,2]}'
    ```

    The response includes a job `id`. Poll `GET /api/hash-jobs/<id>` for progress and per-file outcomes, or post to `POST /api/hash-jobs/<id>/cancel` to cancel.
*   Hashing reads file contents. On mounted/cloud-backed folders this may cause downloads or provider charges.

**5. Finding and reviewing duplicate files:**

*   Open **Duplicates** and click **Scan for duplicates** when you want to check. Candidate files are grouped by size first; SHA-256 is calculated only for files that have same-size candidates. Current hashes are reused, and missing or stale hashes use the cancellable background hashing flow.
*   The results show confirmed byte-identical groups, file locations, size, copy count, and estimated reclaimable space if one copy is kept. Use the search, size filters, sort controls, or CSV export to review results. Estimated savings may differ from actual storage reclaimed because of hard links, compression, cloud versioning, or provider accounting.
*   Hashing reads file contents and may download cloud-backed files or incur provider charges. You can cancel an active duplicate scan.
*   Duplicate discovery and review never delete files.

**6. Removing duplicate copies (separate, destructive action):**

*   Open **Duplicate removal** from the finder. Select one copy to keep and explicitly check each copy to remove; nothing is selected for removal by default.
*   **Ask for confirmation before removing each duplicate group** is enabled by default. Each selected group prompts with its file paths before removal. Unchecking it asks for one confirmation for the selected batch.
*   Removal permanently deletes selected local files rather than moving them to the recycle bin. Before removal, the application rechecks each file's fingerprint and SHA-256 digest. At least one copy must remain in each group.

**7. Stopping a Scan:**

*   If a scan is taking too long or you want to halt it for any reason, click the **"Stop"** button. The scan will stop, and any files indexed up to that point will be saved.

**8. Browsing and Filtering Indexed Files:**

*   **File Table:** The main part of the page displays a table of the "Top 100 by Last Modified" files from your index. For each file, it shows:
    *   **Name:** The file name.
    *   **Path:** The full path to the file. This is a clickable link (`file://...`) that *may* open the file directly on your computer, depending on your browser's security settings and operating system configuration.
    *   **Size (bytes):** The file size.
    *   **Modified:** The date and time the file was last modified.
    *   **Status:** Whether the file is present or has been marked deleted.
*   **Refresh:** Click a row's **Refresh** action to update its metadata. If the source file is missing, its index record is retained and marked deleted. Select the row's hash checkbox before refreshing if you also want to enqueue a SHA-256 hash.
*   **Details:** Click **Details** to view the properties stored for a file. Recommendation and Summary are reserved fields and are empty for now.
*   **Deleted files:** Deleted records are hidden by default. Select **Show deleted** to view them. If a later scan finds a previously deleted file again, its record is restored to the present list.
*   **Filter by File Type:**
    *   Above the file table, you'll see buttons for each unique file extension found in the current view (e.g., `.txt`, `.jpg`, `.pdf`).
    *   Click any of these buttons to show *only* files of that type in the table.
    *   Click **"Show All"** to remove the filter and display all file types again.

**9. Shutting Down the Application:**

*   To stop the Mnemosylva application, go to the terminal or command prompt where you launched it and press `Ctrl+C`.

## Developer Guide

This section provides information for developers looking to understand, modify, or extend the Mnemosylva application.

### Core Technologies

*   **Python 3:** The application is written in Python 3.
*   **Flask:** A lightweight web framework used for UI routes, JSON APIs, and Jinja templates.
*   **SQLite3:** The `sqlite3` standard library module stores file metadata and hash state.
*   **HTML/JavaScript:** The frontend provides browsing, file selection, and hash-job progress controls.

### Project Structure

*   `mnemosylva.py`: Thin entry point that initializes the database, opens the browser, and starts the Flask app.
*   `app/`: Modular application package:
    *   `__init__.py`: Flask application factory (`create_app`).
    *   `config.py`: Default configuration constants (paths, pagination, junk filters, sort options).
    *   `connectors/`: Storage connector abstraction (`base.py`) and local filesystem connector (`local.py`).
    *   `db.py`: SQLite database setup, clearing, upserts, and paginated queries.
    *   `extraction.py`: SHA-256 hashing, path/extension extraction, and display formatting helpers.
    *   `search.py`: Parameterized filter builder, sort validation, and file type listing.
    *   `scanning.py`: Background scan thread orchestration and scan progress/metadata state (`ScanState`, `Scanner`).
    *   `hashing.py`: Bounded background SHA-256 jobs, cancellation, and per-file results.
    *   `routes.py`: Flask blueprint defining browsing, scan control, and hash-job APIs.
    *   `templates/index.html`: Jinja2 HTML template for the web UI.
    *   `static/styles.css` & `static/app.js`: Extracted stylesheet and client-side JavaScript.
*   `file_index.db`: The SQLite database file that is created/used by the application. It's not part of the source code itself but is generated at runtime.
*   `.gitignore`: Standard file for ignoring generated files (like `__pycache__`, `*.db`).
*   `README.md`: Basic readme.

### Key Code Components

*   `app/connectors/`: Discovers files and supplies metadata/fingerprints for storage backends.
*   `app/scanning.py`: Performs background metadata-only scans and records scan progress.
*   `app/db.py`: Creates/migrates the SQLite index and preserves hash state during metadata upserts.
*   `app/hashing.py`: Queues bounded, cancellable SHA-256 jobs for indexed file IDs and tracks per-file results.
*   `app/routes.py`: Serves the browser UI, scan controls, hash-job endpoints, and per-file details/refresh endpoints (`GET /api/files/<id>`, `POST /api/files/<id>/refresh`).
*   `app/performance.py` and `benchmark.py`: Record scan throughput/stage metrics and compare metadata-only with explicitly hash-enabled benchmark runs.

New scans do not read file contents. Existing hashes without a saved file fingerprint are retained but marked stale, because their currentness cannot be verified.

To compare metadata-only indexing with explicitly hashing every file in a synthetic corpus, run:

```bash
python benchmark.py --profile tiny --rows 0 --no-log --compare-hashing --tracemalloc
```

Benchmark records include the hash mode, bytes hashed, hash-stage time, and optional Python heap peak. Process peak RSS is a high-water mark, so use separate benchmark processes when comparing RSS values.

### Potential Areas for Extension or Modification

*   **Improved UI:**
    *   Separate HTML templates, CSS, and JS files instead of inline.
    *   Use a more robust frontend framework (e.g., Vue, React, or even just more structured vanilla JS).
    *   Add pagination for browsing large numbers of files.
    *   More advanced search and filtering capabilities (e.g., by name, date range, size range).
*   **Configuration File:**
    *   Move settings like `DB_PATH`, `SCAN_DIR`, `MAX_DEMO_FILES`, `VERBOSE` to an external configuration file (e.g., JSON, YAML, INI).
*   **Error Handling:**
    *   More graceful error handling and feedback in the UI (e.g., if a scan directory doesn't exist).
*   **Asynchronous Operations:**
    *   For the web app, consider using Flask with `async/await` or a framework like FastAPI if I/O-bound operations become a bottleneck beyond the current scanner thread.
*   **Database Migrations:**
    *   If the schema evolves, a simple migration system might be needed (though for its current scale, manual changes might suffice).
*   **File Content Indexing (Advanced):**
    *   Currently, it only indexes metadata. For full-text search, integrating a search engine library (e.g., Whoosh, Elasticsearch) would be a major extension.
*   **Security:**
    *   The `file://` links can be a security concern in some browsers or might not work as expected. Consider serving files through a dedicated Flask route if direct file system access is problematic (this would be a significant change).
    *   The application is designed for local use. If exposing it to a network, proper security hardening (authentication, input validation, etc.) would be critical.
*   **Packaging and Distribution:**
    *   Use `setuptools` or similar to create a proper Python package.
    *   Consider tools like PyInstaller to bundle it as a standalone executable.
