(function () {
  const picker = document.getElementById('gif-picker');
  const field = document.getElementById('gif_url');
  if (!picker || !field) {
    return;
  }

  const MIN_QUERY_LENGTH = 2;
  const DEBOUNCE_MS = 400;
  const MAX_RESULTS = 8;
  const THUMBNAIL_HEIGHT = '80px';

  const messages = picker.dataset;
  const openButton = document.getElementById('gif-open');
  const panel = document.getElementById('gif-panel');
  const query = document.getElementById('gif-query');
  const status = document.getElementById('gif-status');
  const results = document.getElementById('gif-results');
  const preview = document.getElementById('gif-preview');
  const previewImage = document.getElementById('gif-preview-image');
  const removeButton = document.getElementById('gif-remove');
  let timer = null;
  let latest = 0;

  function isHttpsUrl(value) {
    return typeof value === 'string' && value.indexOf('https://') === 0;
  }

  function showStatus(text) {
    status.textContent = text;
  }

  function showSelection(url) {
    field.value = url;
    previewImage.src = url;
    preview.hidden = false;
  }

  function clearSelection() {
    field.value = '';
    previewImage.removeAttribute('src');
    preview.hidden = true;
  }

  function openPanel() {
    panel.hidden = false;
    openButton.setAttribute('aria-expanded', 'true');
    query.focus();
  }

  function closePanel() {
    panel.hidden = true;
    openButton.setAttribute('aria-expanded', 'false');
  }

  function choose(gif) {
    showSelection(gif.url);
    closePanel();
    openButton.focus();
  }

  function renderResults(gifs) {
    results.replaceChildren();
    gifs.slice(0, MAX_RESULTS).forEach(function (gif) {
      if (!gif || !isHttpsUrl(gif.url)) {
        return;
      }
      const image = document.createElement('img');
      image.src = gif.url;
      image.alt = gif.title || messages.label;
      image.loading = 'lazy';
      image.className = 'rounded';
      image.style.height = THUMBNAIL_HEIGHT;
      const button = document.createElement('button');
      button.type = 'button';
      button.className = 'btn btn-outline-secondary p-1';
      button.dataset.testid = 'gif-result-' + gif.id;
      button.appendChild(image);
      button.addEventListener('click', function () {
        choose(gif);
      });
      results.appendChild(button);
    });
    showStatus(results.children.length ? '' : messages.none);
  }

  async function search(word) {
    const request = ++latest;
    results.replaceChildren();
    showStatus(messages.searching);
    let gifs;
    try {
      const response = await fetch(
        messages.searchUrl + '?q=' + encodeURIComponent(word),
        {headers: {'Accept': 'application/json'}});
      if (!response.ok) {
        throw new Error('GIF search failed: ' + response.status);
      }
      const data = await response.json();
      if (!Array.isArray(data.gifs)) {
        throw new Error('GIF search response has no gifs');
      }
      gifs = data.gifs;
    } catch (error) {
      if (request === latest) {
        showStatus(messages.unavailable);
      }
      return;
    }
    if (request === latest) {
      renderResults(gifs);
    }
  }

  openButton.addEventListener('click', function () {
    if (panel.hidden) {
      openPanel();
    } else {
      closePanel();
    }
  });

  query.addEventListener('input', function () {
    clearTimeout(timer);
    latest += 1;
    const word = query.value.trim();
    if (word.length < MIN_QUERY_LENGTH) {
      results.replaceChildren();
      showStatus('');
      return;
    }
    timer = setTimeout(function () {
      search(word);
    }, DEBOUNCE_MS);
  });

  query.addEventListener('keydown', function (event) {
    if (event.key === 'Escape') {
      closePanel();
      openButton.focus();
    } else if (event.key === 'Enter') {
      // Enter in the search box must not send the post.
      event.preventDefault();
      const word = query.value.trim();
      if (word.length >= MIN_QUERY_LENGTH) {
        clearTimeout(timer);
        search(word);
      }
    }
  });

  removeButton.addEventListener('click', function () {
    clearSelection();
    openButton.focus();
  });

  if (isHttpsUrl(field.value)) {
    showSelection(field.value);
  } else {
    clearSelection();
  }
})();
