// ── Extension filter (datalist, client-side) ─────────────────
function applyExtFilter() {
  const ext = document.getElementById('ext-input').value.trim();
  document.querySelectorAll('#file-tbody tr.file').forEach(row => {
    row.style.display = (!ext || row.dataset.ext === ext) ? '' : 'none';
  });
}

function clearExtFilter() {
  document.getElementById('ext-input').value = '';
  document.querySelectorAll('#file-tbody tr.file').forEach(row => {
    row.style.display = '';
  });
}

document.getElementById('ext-input').addEventListener('change', applyExtFilter);

// ── Live filename search (client-side, current page) ─────────
document.getElementById('search-input').addEventListener('input', function () {
  const term = this.value.toLowerCase();
  document.querySelectorAll('#file-tbody tr.file').forEach(row => {
    row.style.display = row.dataset.name.includes(term) ? '' : 'none';
  });
});

// ── Scan progress polling ─────────────────────────────────────
const banner  = document.getElementById('progress-banner');
const countEl = document.getElementById('progress-count');
const dirEl   = document.getElementById('progress-dir');

function startPolling() {
  banner.classList.add('active');
  const interval = setInterval(async () => {
    try {
      const data = await fetch('/status').then(r => r.json());
      countEl.textContent = data.file_count.toLocaleString();
      dirEl.textContent   = data.current_dir;
      if (!data.scanning) {
        clearInterval(interval);
        setTimeout(() => window.location.reload(), 800);
      }
    } catch (e) { /* server not yet ready */ }
  }, 1000);
}

if (banner.dataset.scanning === 'true') {
  startPolling();
}

// ── Explicit SHA-256 requests for selected indexed files ──────
const hashButton = document.getElementById('hash-selected');
const cancelHashButton = document.getElementById('cancel-hash-job');
const hashJobStatus = document.getElementById('hash-job-status');
const HASH_JOB_KEY = 'mnemosylva-active-hash-job';
let hashPollStarted = false;

function selectedFileIds() {
  return Array.from(document.querySelectorAll('.hash-select:checked:not(:disabled)'))
    .map(input => Number(input.value))
    .filter(fileId => Number.isInteger(fileId) && fileId > 0);
}

function updateHashSelection() {
  hashButton.disabled = hashPollStarted || selectedFileIds().length === 0;
}

document.querySelectorAll('.hash-select').forEach(input => {
  input.addEventListener('change', updateHashSelection);
});

const selectPage = document.getElementById('select-page');
selectPage.addEventListener('change', function () {
  document.querySelectorAll('.hash-select').forEach(input => {
    input.checked = selectPage.checked;
  });
  updateHashSelection();
});

async function pollHashJob(jobId) {
  if (hashPollStarted) return;
  hashPollStarted = true;
  hashButton.disabled = true;
  cancelHashButton.hidden = false;
  localStorage.setItem(HASH_JOB_KEY, jobId);

  while (true) {
    let response;
    let job;
    try {
      response = await fetch(`/api/hash-jobs/${encodeURIComponent(jobId)}`);
      job = await response.json();
    } catch (error) {
      hashJobStatus.textContent = 'Unable to retrieve hash job status.';
      hashPollStarted = false;
      return;
    }

    if (!response.ok) {
      hashJobStatus.textContent = job.error || 'Hash job not found.';
      localStorage.removeItem(HASH_JOB_KEY);
      cancelHashButton.hidden = true;
      hashPollStarted = false;
      updateHashSelection();
      return;
    }

    hashJobStatus.textContent =
      `${job.status}: ${job.processed}/${job.total} files` +
      (job.cancel_requested ? ' (cancelling)' : '');

    if (['completed', 'failed', 'cancelled'].includes(job.status)) {
      localStorage.removeItem(HASH_JOB_KEY);
      cancelHashButton.hidden = true;
      hashPollStarted = false;
      setTimeout(() => window.location.reload(), 700);
      return;
    }
    await new Promise(resolve => setTimeout(resolve, 1000));
  }
}

hashButton.addEventListener('click', async function () {
  const fileIds = selectedFileIds();
  if (!fileIds.length) return;
  hashJobStatus.textContent = 'Requesting hashes…';
  hashButton.disabled = true;
  try {
    const response = await fetch('/api/hash-jobs', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ file_ids: fileIds })
    });
    const job = await response.json();
    if (!response.ok) {
      hashJobStatus.textContent = job.error || 'Hash request failed.';
      updateHashSelection();
      return;
    }
    await pollHashJob(job.id);
  } catch (error) {
    hashJobStatus.textContent = 'Unable to submit the hash request.';
    updateHashSelection();
  }
});

cancelHashButton.addEventListener('click', async function () {
  const jobId = localStorage.getItem(HASH_JOB_KEY);
  if (!jobId) return;
  cancelHashButton.disabled = true;
  try {
    const response = await fetch(`/api/hash-jobs/${encodeURIComponent(jobId)}/cancel`, {
      method: 'POST'
    });
    const job = await response.json();
    if (!response.ok) {
      hashJobStatus.textContent = job.error || 'Unable to cancel hash job.';
      cancelHashButton.disabled = false;
      return;
    }
    hashJobStatus.textContent = 'Cancellation requested…';
  } catch (error) {
    hashJobStatus.textContent = 'Unable to cancel hash job.';
    cancelHashButton.disabled = false;
  }
});

const activeHashJob = localStorage.getItem(HASH_JOB_KEY);
if (activeHashJob) {
  pollHashJob(activeHashJob);
}
updateHashSelection();

// ── Per-file refresh and details ──────────────────────────────
const detailsDialog = document.getElementById('file-details-dialog');
const detailsList = document.getElementById('file-details-list');
const detailsError = document.getElementById('file-details-error');
const detailLabels = {
  id: 'Database ID',
  path: 'Path',
  name: 'Name',
  size: 'Size (bytes)',
  created: 'Created',
  modified: 'Modified',
  file_fingerprint: 'File fingerprint',
  hash: 'SHA-256 hash',
  hash_algorithm: 'Hash algorithm',
  hash_fingerprint: 'Hash fingerprint',
  hash_status: 'Hash status',
  hash_error: 'Hash error',
  is_deleted: 'Deleted',
  deleted_at: 'Deleted at',
  recommendation: 'Recommendation',
  summary: 'Summary'
};

function renderFileDetails(details) {
  detailsList.replaceChildren();
  Object.entries(detailLabels).forEach(([key, label]) => {
    const term = document.createElement('dt');
    term.textContent = label;
    const value = document.createElement('dd');
    const rawValue = details[key];
    value.textContent = rawValue === null || rawValue === undefined
      ? ''
      : key === 'is_deleted'
        ? (rawValue ? 'Yes' : 'No')
        : String(rawValue);
    detailsList.append(term, value);
  });
}

document.getElementById('close-file-details').addEventListener('click', function () {
  detailsDialog.close();
});

document.querySelectorAll('.details-file').forEach(button => {
  button.addEventListener('click', async function () {
    detailsError.textContent = '';
    detailsList.replaceChildren();
    document.getElementById('file-details-title').textContent = 'Loading file details…';
    detailsDialog.showModal();
    try {
      const response = await fetch(`/api/files/${encodeURIComponent(button.dataset.fileId)}`);
      const details = await response.json();
      if (!response.ok) throw new Error(details.error || 'Unable to load file details.');
      document.getElementById('file-details-title').textContent = details.name || 'File details';
      renderFileDetails(details);
    } catch (error) {
      document.getElementById('file-details-title').textContent = 'File details';
      detailsError.textContent = error.message;
    }
  });
});

document.querySelectorAll('.refresh-file').forEach(button => {
  button.addEventListener('click', async function () {
    const fileId = button.dataset.fileId;
    const row = button.closest('tr');
    const hashSelected = Boolean(row.querySelector('.hash-select')?.checked);
    hashJobStatus.textContent = 'Refreshing file metadata…';
    button.disabled = true;
    try {
      const response = await fetch(`/api/files/${encodeURIComponent(fileId)}/refresh`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ hash_selected: hashSelected })
      });
      const result = await response.json();
      if (!response.ok) throw new Error(result.error || 'Unable to refresh file.');
      if (result.is_deleted) {
        hashJobStatus.textContent = 'File is missing and has been marked deleted.';
        setTimeout(() => window.location.reload(), 900);
        return;
      }
      if (result.hash_job) {
        await pollHashJob(result.hash_job.id);
        return;
      }
      hashJobStatus.textContent = 'File metadata refreshed.';
      setTimeout(() => window.location.reload(), 700);
    } catch (error) {
      hashJobStatus.textContent = error.message;
      button.disabled = false;
    }
  });
});
