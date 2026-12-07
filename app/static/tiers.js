const TIER_HELP_ABORT_MS = 130000;

function initializeTierHelp(form) {
  const button = form.querySelector('[data-tier-help]');
  const notes = form.querySelector('[data-tier-notes]');
  const status = form.querySelector('[data-tier-help-status]');
  const error = form.querySelector('[data-tier-help-error]');
  const name = form.elements.namedItem('name');
  const description = form.elements.namedItem('description');
  let running = false;

  const selectedPerks = () => Array.from(
    form.querySelectorAll('input[name="perks"]:checked')
  ).map((box) => box.value);

  const noteLines = () => notes.value
    .split('\n')
    .map((line) => line.trim())
    .filter((line) => line !== '');

  const showFailure = (message) => {
    error.textContent = message || form.dataset.unavailable;
    error.hidden = false;
  };

  const ask = async () => {
    if (running) {
      return;
    }
    running = true;
    button.disabled = true;
    error.hidden = true;
    status.hidden = false;
    const controller = new AbortController();
    const timer = setTimeout(() => controller.abort(), TIER_HELP_ABORT_MS);
    const headers = {'Content-Type': 'application/json; charset=utf-8'};
    if (form.dataset.csrfToken) {
      headers['X-CSRFToken'] = form.dataset.csrfToken;
    }
    try {
      const response = await fetch(form.dataset.helpUrl, {
        method: 'POST',
        headers,
        body: JSON.stringify({perks: selectedPerks(), bullets: noteLines()}),
        signal: controller.signal
      });
      const data = await response.json().catch(() => ({}));
      if (!response.ok) {
        showFailure(data.error);
        return;
      }
      if (typeof data.name !== 'string' || typeof data.description !== 'string') {
        showFailure();
        return;
      }
      name.value = data.name;
      description.value = data.description;
    } catch (failure) {
      showFailure();
    } finally {
      clearTimeout(timer);
      running = false;
      button.disabled = false;
      status.hidden = true;
    }
  };

  button.addEventListener('click', ask);
}

document.addEventListener('DOMContentLoaded', () => {
  document.querySelectorAll('[data-tier-form]').forEach(initializeTierHelp);
});
