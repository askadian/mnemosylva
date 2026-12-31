const scanButton = document.getElementById('start-duplicate-scan');
const cancelButton = document.getElementById('cancel-duplicate-scan');
const progressBar = document.getElementById('duplicate-progress');
const scanStatus = document.getElementById('duplicate-scan-status');
const outcomesPanel = document.getElementById('duplicate-hash-outcomes');
const outcomesList = document.getElementById('duplicate-hash-outcome-list');
const removalStatus = document.getElementById('removal-status');
let activeDuplicateJobId = null;
let scanFinished = false;

async function pollDuplicateScan(jobId) {
  activeDuplicateJobId = jobId;
  scanFinished = false;
  scanButton.disabled = true;
  cancelButton.hidden = false;
  progressBar.hidden = false;
  while (true) {
    const response = await fetch(`/api/duplicates/scans/${encodeURIComponent(jobId)}`);
    const job = await response.json();
    if (!response.ok) throw new Error(job.error || 'Unable to read duplicate scan status.');
    progressBar.max = Math.max(job.total, 1);
    progressBar.value = job.processed;
    scanStatus.textContent =
      `${job.status}: ${job.processed}/${job.total} candidates ` +
      `(${job.cached} cached, ${job.hash_required} to hash)`;
    if (['completed', 'failed', 'cancelled'].includes(job.status)) {
      if (job.error) scanStatus.textContent += ` — ${job.error}`;
      activeDuplicateJobId = null;
      cancelButton.hidden = true;
      cancelButton.disabled = false;
      outcomesList.replaceChildren();
      Object.values(job.files).forEach(file => {
        const item = document.createElement('li');
        const matchStatus = file.duplicate_match === true
          ? 'confirmed duplicate'
          : file.duplicate_match === false
            ? 'no confirmed match'
            : '';
        item.textContent = `${file.name} (${file.path}) — ${file.status}` +
          (matchStatus ? `; ${matchStatus}` : '') +
          (file.error ? `: ${file.error}` : '');
        outcomesList.append(item);
      });
      outcomesPanel.hidden = Object.keys(job.files).length === 0;
      if (job.status === 'completed' || job.status === 'cancelled') {
        scanFinished = true;
        scanButton.textContent = 'Refresh results';
        scanButton.disabled = false;
        if (job.status === 'completed') {
          scanStatus.textContent += ` — ${job.bytes_hashed.toLocaleString()} bytes read`;
        }
      } else {
        scanButton.textContent = 'Try scan again';
        scanButton.disabled = false;
      }
      return;
    }
    await new Promise(resolve => setTimeout(resolve, 500));
  }
}

if (scanButton) {
  scanButton.addEventListener('click', async () => {
    if (scanFinished) {
      window.location.reload();
      return;
    }
    scanButton.disabled = true;
    scanStatus.textContent = 'Preparing size-matched candidates…';
    outcomesPanel.hidden = true;
    try {
      const response = await fetch('/api/duplicates/scan', { method: 'POST' });
      const job = await response.json();
      if (!response.ok) throw new Error(job.error || 'Unable to start duplicate scan.');
      await pollDuplicateScan(job.id);
    } catch (error) {
      scanStatus.textContent = error.message;
      scanButton.disabled = false;
      cancelButton.hidden = true;
    }
  });
}

if (cancelButton) {
  cancelButton.addEventListener('click', async () => {
    cancelButton.disabled = true;
    try {
      if (!activeDuplicateJobId) return;
      const response = await fetch(
        `/api/duplicates/scans/${encodeURIComponent(activeDuplicateJobId)}/cancel`,
        { method: 'POST' }
      );
      const result = await response.json();
      if (!response.ok) throw new Error(result.error || 'Unable to cancel scan.');
      scanStatus.textContent = 'Cancellation requested…';
    } catch (error) {
      scanStatus.textContent = 'Unable to cancel duplicate scan.';
      cancelButton.disabled = false;
    }
  });
}

document.querySelectorAll('.copy-path').forEach(button => {
  button.addEventListener('click', async () => {
    try {
      await navigator.clipboard.writeText(button.dataset.path);
      button.textContent = 'Copied';
    } catch (error) {
      button.textContent = 'Copy failed';
    }
  });
});

if (removalStatus) {
  document.getElementById('remove-selected-copies').addEventListener('click', async () => {
    const selectedGroups = [];
    let selectionError = '';
    document.querySelectorAll('.duplicate-group').forEach(group => {
      const deleteIds = Array.from(group.querySelectorAll('.remove-copy:checked'))
        .map(input => Number(input.value));
      if (!deleteIds.length) return;
      const keep = group.querySelector('.keep-copy:checked');
      if (!keep || deleteIds.includes(Number(keep.value))) {
        selectionError = 'For each selected group, choose exactly one different copy to keep.';
        return;
      }
      selectedGroups.push({
        element: group,
        hash: group.dataset.hash,
        keepId: Number(keep.value),
        deleteIds
      });
    });
    if (selectionError) {
      removalStatus.textContent = selectionError;
      return;
    }
    if (!selectedGroups.length) {
      removalStatus.textContent = 'Select at least one copy to remove.';
      return;
    }

    const askEach = document.getElementById('ask-each-group').checked;
    if (!askEach && !window.confirm(`Permanently remove selected files from ${selectedGroups.length} duplicate group(s)?`)) {
      return;
    }
    const button = document.getElementById('remove-selected-copies');
    button.disabled = true;
    const removedIds = [];
    for (const group of selectedGroups) {
      const paths = Array.from(group.element.querySelectorAll('.remove-copy:checked'))
        .filter(input => group.deleteIds.includes(Number(input.value)))
        .map(input => input.closest('li').querySelector('small').textContent);
      if (askEach && !window.confirm(`Remove ${group.deleteIds.length} file(s) from this group?\n\n${paths.join('\n')}\n\nThe chosen keep-copy will remain.`)) {
        break;
      }
      try {
        const response = await fetch('/api/duplicates/remove', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({
            confirmed: true,
            hash: group.hash,
            size: Number(group.element.dataset.size),
            keep_id: group.keepId,
            delete_ids: group.deleteIds
          })
        });
        const result = await response.json();
        removedIds.push(...(result.removed_ids || []));
        if (!response.ok) {
          removalStatus.textContent =
            `${result.error || 'Removal failed.'} ${removedIds.length} file(s) removed before the error.`;
          window.location.reload();
          return;
        }
      } catch (error) {
        removalStatus.textContent = `Removal request failed: ${error.message}`;
        button.disabled = false;
        return;
      }
    }
    removalStatus.textContent = `${removedIds.length} file(s) removed.`;
    window.location.reload();
  });
}
