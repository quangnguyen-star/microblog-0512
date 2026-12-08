// The page's CSRF token, which base.html puts in a meta tag for a signed-in
// reader. A script that posts without a form sends it back as X-CSRFToken.
function csrfToken() {
  const meta = document.querySelector('meta[name="csrf-token"]');
  return meta ? meta.content : '';
}
