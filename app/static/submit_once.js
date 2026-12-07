(function () {
  function buttonsOf(form) {
    return form.querySelectorAll('button[type="submit"]');
  }

  document.addEventListener('submit', function (event) {
    const form = event.target;
    if (!form.hasAttribute || !form.hasAttribute('data-submit-once')) {
      return;
    }
    if (form.dataset.submitted === 'true') {
      event.preventDefault();
      return;
    }
    form.dataset.submitted = 'true';
    buttonsOf(form).forEach(function (button) {
      button.disabled = true;
    });
  });

  window.addEventListener('pageshow', function () {
    document.querySelectorAll('form[data-submit-once]').forEach(function (form) {
      delete form.dataset.submitted;
      buttonsOf(form).forEach(function (button) {
        button.disabled = false;
      });
    });
  });
})();
