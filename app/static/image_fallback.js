(function () {
  const script = document.currentScript;
  const fallback = script && script.dataset.fallback;
  if (!fallback) {
    return;
  }

  function swap(image) {
    if (image.dataset.fallbackApplied === 'true') {
      return;
    }
    image.dataset.fallbackApplied = 'true';
    image.removeAttribute('srcset');
    image.src = fallback;
  }

  // An image error does not bubble, so it is caught on the way down.
  document.addEventListener('error', function (event) {
    if (event.target instanceof HTMLImageElement) {
      swap(event.target);
    }
  }, true);

  // An image that failed before this deferred script ran fired its error
  // event with nobody listening.
  document.querySelectorAll('img').forEach(function (image) {
    if (image.complete && image.currentSrc && image.naturalWidth === 0) {
      swap(image);
    }
  });

  // An image whose host never answers only fails when the browser gives up,
  // which can be long after the page looked finished. One still waiting at
  // the deadline gets the fallback then, so the page stops changing by a
  // known time. Lazy images have not been asked for yet and are left alone.
  const LOAD_DEADLINE_MS = 5000;
  setTimeout(function () {
    document.querySelectorAll('img').forEach(function (image) {
      if (image.loading !== 'lazy' && !image.complete) {
        swap(image);
      }
    });
  }, LOAD_DEADLINE_MS);
})();
