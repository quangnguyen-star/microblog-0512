const AI_IMPROVE_ABORT_MS = 70000;

function initializeAiImprove() {
  const root = document.getElementById('ai-improve');
  const draft = document.getElementById('post');
  if (!root || !draft) {
    return;
  }
  const button = document.getElementById('ai-improve-button');
  const status = document.getElementById('ai-improve-status');
  const error = document.getElementById('ai-improve-error');
  const result = document.getElementById('ai-improve-result');
  const suggestion = document.getElementById('ai-improve-suggestion');
  const useButton = document.getElementById('ai-improve-use');
  const discardButton = document.getElementById('ai-improve-discard');
  let running = false;

  const refreshButton = () => {
    button.disabled = running || draft.value.trim() === '';
  };

  const showFailure = () => {
    result.hidden = true;
    error.hidden = false;
  };

  const improve = async () => {
    if (button.disabled) {
      return;
    }
    running = true;
    error.hidden = true;
    result.hidden = true;
    status.hidden = false;
    refreshButton();
    const controller = new AbortController();
    const timer = setTimeout(() => controller.abort(), AI_IMPROVE_ABORT_MS);
    try {
      const response = await fetch(root.dataset.endpoint, {
        method: 'POST',
        headers: {
          'Content-Type': 'application/json; charset=utf-8',
          'X-CSRFToken': csrfToken()
        },
        body: JSON.stringify({text: draft.value}),
        signal: controller.signal
      });
      if (!response.ok) {
        throw new Error('AI improve request failed: ' + response.status);
      }
      const data = await response.json();
      if (typeof data.text !== 'string' || data.text === '') {
        throw new Error('AI improve response has no text');
      }
      suggestion.textContent = data.text;
      result.hidden = false;
    } catch (failure) {
      showFailure();
    } finally {
      clearTimeout(timer);
      running = false;
      status.hidden = true;
      refreshButton();
    }
  };

  button.addEventListener('click', improve);
  draft.addEventListener('input', refreshButton);
  useButton.addEventListener('click', () => {
    draft.value = suggestion.textContent;
    draft.dispatchEvent(new Event('input', {bubbles: true}));
    result.hidden = true;
    draft.focus();
  });
  discardButton.addEventListener('click', () => {
    result.hidden = true;
  });
  refreshButton();
}

document.addEventListener('DOMContentLoaded', initializeAiImprove);
