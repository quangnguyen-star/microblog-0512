(function () {
  const script = document.currentScript;
  const fallback = script && script.dataset.fallback;
  if (!fallback) {
    return;
  }

  // An image marked data-load-deadline that is still loading after this long
  // gets the fallback, so a stalled request cannot change the page long after
  // the rest of it has settled.
  const LOAD_DEADLINE_MS = 5000;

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

  document.querySelectorAll('img[data-load-deadline]').forEach(function (image) {
    setTimeout(function () {
      if (!image.complete) {
        swap(image);
      }
    }, LOAD_DEADLINE_MS);
  });

  // An image that failed before this deferred script ran fired its error
  // event with nobody listening.
  document.querySelectorAll('img').forEach(function (image) {
    if (image.complete && image.currentSrc && image.naturalWidth === 0) {
      swap(image);
    }
  });
})();
