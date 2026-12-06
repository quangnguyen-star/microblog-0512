(function () {
  const panel = document.querySelector('[data-testid="rescore-panel"]');
  const status = document.querySelector('[data-testid="rescore-status"]');
  const progress = document.querySelector('[data-testid="rescore-progress"]');
  const skipped = document.querySelector('[data-testid="rescore-skipped"]');
  const control = document.getElementById('rescore-control-form');
  const button = control ? control.querySelector('button') : null;
  if (!panel || !status || !progress || !skipped
      || !['running', 'paused'].includes(status.textContent)) {
    return;
  }
  const delay = Number(panel.dataset.pollSeconds) * 1000;
  const controls = {
    running: {
      action: 'pause', label: panel.dataset.pauseLabel,
      testid: 'rescore-pause', style: 'btn-outline-secondary'
    },
    paused: {
      action: 'resume', label: panel.dataset.resumeLabel,
      testid: 'rescore-resume', style: 'btn-outline-primary'
    }
  };

  // The one button always matches the status: Pause while the batch runs,
  // Resume while it is paused, so another admin's change leaves a control.
  function showControl(state) {
    const wanted = controls[state];
    control.hidden = !wanted;
    if (!wanted) {
      return;
    }
    button.value = wanted.action;
    button.textContent = wanted.label;
    button.dataset.testid = wanted.testid;
    button.className = 'btn ' + wanted.style;
  }

  function show(data) {
    status.textContent = data.status;
    progress.textContent = panel.dataset.progressTemplate
      .replace('{done}', data.done)
      .replace('{total}', data.total)
      .replace('{failed}', data.failed);
    skipped.textContent = data.skipped;
    if (button) {
      showControl(data.status);
    }
  }

  // The status when the answer is the JSON of a batch, false when asking
  // again cannot help (not allowed, no such batch, a page that is not JSON
  // such as the login page) and null when the next round may work.
  async function fetchStatus() {
    let response;
    try {
      response = await fetch(panel.dataset.statusUrl, {
        headers: {Accept: 'application/json'},
        credentials: 'same-origin'
      });
    } catch (error) {
      return null;
    }
    if (response.status === 403 || response.status === 404) {
      return false;
    }
    if (!response.ok) {
      return null;
    }
    const type = response.headers.get('Content-Type') || '';
    if (!type.includes('application/json')) {
      return false;
    }
    try {
      return await response.json();
    } catch (error) {
      return false;
    }
  }

  async function poll() {
    const data = await fetchStatus();
    if (data) {
      show(data);
    }
    const active = data && (data.status === 'running'
                            || data.status === 'paused');
    if (data === null || active) {
      setTimeout(poll, delay);
    }
  }

  setTimeout(poll, delay);
})();
