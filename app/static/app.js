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
  return Array.from(document.querySelectorAll('.hash-select:checked'))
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
