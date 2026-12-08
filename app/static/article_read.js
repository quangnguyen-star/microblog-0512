const ARTICLE_READ_THRESHOLD = 0.6;

function initializeArticleRead() {
  const article = document.querySelector('[data-read-endpoint]');
  if (!article) {
    return;
  }
  let sent = false;

  // The share of the article that has come up past the bottom of the window.
  const progress = () => {
    const box = article.getBoundingClientRect();
    if (box.height <= 0) {
      return 0;
    }
    return Math.min(Math.max((window.innerHeight - box.top) / box.height, 0), 1);
  };

  // The page is cached for every reader, so it holds no CSRF token: the
  // token of this reader's own session is asked for just before the beacon.
  const sendRead = () => {
    fetch(article.dataset.tokenEndpoint, {
      credentials: 'same-origin',
      cache: 'no-store'
    })
      .then((issued) => issued.json())
      .then((issued) => fetch(article.dataset.readEndpoint, {
        method: 'POST',
        credentials: 'same-origin',
        keepalive: true,
        headers: {'X-CSRFToken': issued.csrf_token}
      }))
      .catch(() => {});
  };

  const check = () => {
    if (sent || progress() < ARTICLE_READ_THRESHOLD) {
      return;
    }
    sent = true;
    window.removeEventListener('scroll', check);
    window.removeEventListener('resize', check);
    sendRead();
  };

  window.addEventListener('scroll', check, {passive: true});
  window.addEventListener('resize', check);
  check();
}

document.addEventListener('DOMContentLoaded', initializeArticleRead);
