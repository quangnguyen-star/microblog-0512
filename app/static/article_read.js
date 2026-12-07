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

  const check = () => {
    if (sent || progress() < ARTICLE_READ_THRESHOLD) {
      return;
    }
    sent = true;
    window.removeEventListener('scroll', check);
    window.removeEventListener('resize', check);
    fetch(article.dataset.readEndpoint, {
      method: 'POST',
      credentials: 'same-origin',
      keepalive: true
    }).catch(() => {});
  };

  window.addEventListener('scroll', check, {passive: true});
  window.addEventListener('resize', check);
  check();
}

document.addEventListener('DOMContentLoaded', initializeArticleRead);
