const TAG_SUMMARY_ABORT_MS = 70000;

function initializeTagSummary() {
  const root = document.getElementById('tag-summary');
  if (!root) {
    return;
  }
  const text = document.getElementById('tag-summary-text');
  const time = document.getElementById('tag-summary-time');
  const stamp = document.getElementById('tag-summary-stamp');

  const showFailure = () => {
    text.textContent = root.dataset.unavailable;
    time.hidden = true;
    root.hidden = false;
  };

  const showSummary = (data) => {
    text.textContent = data.text;
    const generated = new Date(data.generated_at);
    if (data.generated_at && !Number.isNaN(generated.getTime())) {
      stamp.dateTime = generated.toISOString();
      stamp.textContent = generated.toLocaleString(undefined, {
        dateStyle: 'medium',
        timeStyle: 'short'
      });
      time.hidden = false;
    }
    root.hidden = false;
  };

  const load = async () => {
    const controller = new AbortController();
    const timer = setTimeout(() => controller.abort(), TAG_SUMMARY_ABORT_MS);
    try {
      const response = await fetch(root.dataset.endpoint, {
        headers: {Accept: 'application/json'},
        signal: controller.signal
      });
      if (!response.ok) {
        throw new Error('Tag summary request failed: ' + response.status);
      }
      const data = await response.json();
      if (typeof data.text === 'string' && data.text !== '') {
        showSummary(data);
      } else if (data.text === null) {
        root.hidden = true;
      } else {
        throw new Error('Tag summary response has no text');
      }
    } catch (failure) {
      showFailure();
    } finally {
      clearTimeout(timer);
    }
  };

  root.hidden = false;
  load();
}

document.addEventListener('DOMContentLoaded', initializeTagSummary);
