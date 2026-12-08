const POST_EXT_ABORT_MS = 70000;
const POST_EXT_SHOWN_STATUSES = [403, 404, 429];

(function () {
  if (window.postExtLoaded) {
    return;
  }
  window.postExtLoaded = true;

  const translations = new WeakMap();

  const showTranslation = (container) => {
    const state = translations.get(container);
    const target = document.getElementById('post' + container.dataset.postTranslate);
    const button = container.querySelector('[data-post-ext="translate"]');
    const label = container.querySelector('[data-translate-label]');
    const translated = state.showing === 'translation';
    target.textContent = translated ? state.translation : state.original;
    label.hidden = !translated;
    button.textContent = translated
      ? container.dataset.labelOriginal
      : container.dataset.labelTranslation;
  };

  const translate = async (button) => {
    const container = button.closest('[data-post-translate]');
    const state = translations.get(container);
    if (state) {
      state.showing = state.showing === 'translation' ? 'original' : 'translation';
      showTranslation(container);
      return;
    }
    const status = container.querySelector('[data-translate-status]');
    const error = container.querySelector('[data-translate-error]');
    const token = container.querySelector('input[name="csrf_token"]');
    const fail = (message) => {
      error.textContent = message;
      error.hidden = false;
    };
    button.disabled = true;
    error.hidden = true;
    status.hidden = false;
    const controller = new AbortController();
    const timer = setTimeout(() => controller.abort(), POST_EXT_ABORT_MS);
    try {
      const response = await fetch(container.dataset.url, {
        method: 'POST',
        credentials: 'same-origin',
        headers: {
          'Content-Type': 'application/json; charset=utf-8',
          'Accept': 'application/json',
          'X-CSRFToken': token ? token.value : ''
        },
        body: JSON.stringify({
          lang: container.dataset.lang,
          csrf_token: token ? token.value : ''
        }),
        signal: controller.signal
      });
      const data = await response.json().catch(() => null);
      // Show the server's own words when the post cannot be read, is gone or
      // the hourly cap is reached, and when the page's CSRF token has expired.
      if (data && typeof data.error === 'string'
          && (data.reload === true || POST_EXT_SHOWN_STATUSES.includes(response.status))) {
        fail(data.error);
        return;
      }
      if (!response.ok || !data || typeof data.text !== 'string' || data.text === '') {
        throw new Error('Translation request failed: ' + response.status);
      }
      const target = document.getElementById('post' + container.dataset.postTranslate);
      translations.set(container, {
        original: target.textContent,
        translation: data.text,
        showing: 'translation'
      });
      showTranslation(container);
    } catch (failure) {
      fail(container.dataset.labelUnavailable);
    } finally {
      clearTimeout(timer);
      status.hidden = true;
      button.disabled = false;
    }
  };

  const reveal = async (button) => {
    const id = button.dataset.post;
    const error = button.parentElement.querySelector('[data-reveal-error]');
    button.disabled = true;
    error.hidden = true;
    try {
      const response = await fetch(button.dataset.url, {
        credentials: 'same-origin',
        headers: {'Accept': 'application/json'}
      });
      if (response.redirected) {
        // The session is gone: the sign-in page came back instead of the post.
        error.textContent = button.dataset.labelReload;
        error.hidden = false;
        button.disabled = false;
        return;
      }
      if (!response.ok) {
        throw new Error('Reveal request failed: ' + response.status);
      }
      const data = await response.json();
      if (typeof data.body !== 'string') {
        throw new Error('Reveal response has no body');
      }
      const target = document.getElementById('post' + id);
      target.textContent = data.body;
      let anchor = target;
      if (data.gif_url) {
        const wrapper = document.createElement('div');
        wrapper.className = 'mt-2';
        const image = document.createElement('img');
        image.src = data.gif_url;
        image.alt = 'GIF';
        image.loading = 'lazy';
        image.className = 'img-fluid rounded';
        image.dataset.testid = 'post-gif-' + id;
        wrapper.appendChild(image);
        anchor.after(wrapper);
        anchor = wrapper;
      }
      // The server's own rendering of the event card and the tag links,
      // escaped there; they go where the card leaves them out.
      [data.event_html, data.tags_html].forEach((html) => {
        if (html) {
          const section = document.createElement('div');
          section.innerHTML = html;
          anchor.after(section);
          anchor = section;
        }
      });
      button.hidden = true;
      document.querySelectorAll('[data-post-translate="' + id + '"]').forEach((container) => {
        container.hidden = false;
      });
      // The button the person was on is gone: move to the text it revealed.
      target.focus();
    } catch (failure) {
      error.textContent = button.dataset.labelFailed;
      error.hidden = false;
      button.disabled = false;
    }
  };

  document.addEventListener('click', (event) => {
    const button = event.target.closest('[data-post-ext]');
    if (!button || button.disabled) {
      return;
    }
    if (button.dataset.postExt === 'translate') {
      translate(button);
    } else if (button.dataset.postExt === 'reveal') {
      reveal(button);
    }
  });
})();
