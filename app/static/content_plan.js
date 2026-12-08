function initializeContentPlan() {
  const form = document.getElementById('plan-form');
  if (!form || typeof fetch !== 'function') {
    return;
  }
  const button = document.getElementById('plan-submit');
  const working = document.getElementById('plan-working');
  const error = document.getElementById('plan-error');
  // The server allows Gemini 60 seconds a call and asks again once for an
  // answer of the wrong shape, so the page waits longer than both.
  const abortMs = Number(form.dataset.timeoutMs) || 130000;
  let running = false;

  const setRunning = (value) => {
    running = value;
    button.disabled = value;
    working.hidden = !value;
  };

  const showError = (message) => {
    error.textContent = message;
    error.hidden = false;
  };

  const messageOf = async (response) => {
    try {
      const page = new DOMParser().parseFromString(
        await response.text(), 'text/html');
      const box = page.querySelector(
        '[data-testid="plan-error"], [data-testid="csrf-error"]');
      return (box && box.textContent.trim()) || form.dataset.failed;
    } catch (failure) {
      return form.dataset.failed;
    }
  };

  const submit = async (event) => {
    event.preventDefault();
    if (running) {
      return;
    }
    setRunning(true);
    error.hidden = true;
    const controller = new AbortController();
    const timer = setTimeout(() => controller.abort(), abortMs);
    try {
      const response = await fetch(form.getAttribute('action'), {
        method: 'POST',
        body: new FormData(form),
        credentials: 'same-origin',
        signal: controller.signal
      });
      if (response.ok && response.redirected) {
        window.location.assign(response.url);
        return;
      }
      showError(await messageOf(response));
    } catch (failure) {
      showError(form.dataset.failed);
    } finally {
      clearTimeout(timer);
    }
    setRunning(false);
  };

  form.addEventListener('submit', submit);
  window.addEventListener('pageshow', (event) => {
    if (event.persisted) {
      setRunning(false);
    }
  });
}

document.addEventListener('DOMContentLoaded', initializeContentPlan);
