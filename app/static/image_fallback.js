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

  // An avatar is the small gravatar picture beside a name, which the page
  // renders from User.avatar(). Recognising it by its address leaves the
  // markup of posts alone, and keeps content images (post GIFs, covers,
  // message pictures) out of the deadline below.
  const AVATAR_HOST = 'gravatar.com';
  const AVATAR_PATH = '/avatar/';

  function isAvatar(image) {
    let address;
    try {
      address = new URL(image.getAttribute('src') || '', document.baseURI);
    } catch (error) {
      return false;
    }
    return (address.hostname === AVATAR_HOST
      || address.hostname.endsWith('.' + AVATAR_HOST))
      && address.pathname.startsWith(AVATAR_PATH);
  }

  // An avatar whose host never answers only fails when the browser gives up,
  // which can be long after the page looked finished. One still waiting at
  // the deadline gets the fallback then, so the page stops changing by a
  // known time. Only avatars are held to it: a content image may be a large
  // GIF that a slow connection is still downloading, and that must keep
  // loading. Lazy images have not been asked for yet and are left alone.
  const AVATAR_DEADLINE_MS = 5000;
  setTimeout(function () {
    document.querySelectorAll('img').forEach(function (image) {
      if (isAvatar(image) && image.loading !== 'lazy' && !image.complete) {
        swap(image);
      }
    });
  }, AVATAR_DEADLINE_MS);
})();
