(function () {
  document.querySelectorAll('[data-counter-for]').forEach(function (counter) {
    const field = document.getElementById(counter.dataset.counterFor);
    if (!field) {
      return;
    }

    function update() {
      counter.textContent = field.value.length + ' / ' + field.maxLength;
    }

    field.addEventListener('input', update);
    update();
  });
})();
