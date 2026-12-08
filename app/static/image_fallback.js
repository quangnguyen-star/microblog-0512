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
})();
