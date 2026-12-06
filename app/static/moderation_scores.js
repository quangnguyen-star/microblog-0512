(function () {
  const HIGHLIGHT = ['ai-evidence-on', 'bg-warning-subtle'];

  function select(box, chosen) {
    box.querySelectorAll('button[data-criterion]').forEach(function (chip) {
      const on = chip.dataset.criterion === chosen;
      chip.setAttribute('aria-pressed', on ? 'true' : 'false');
      chip.classList.toggle('active', on);
    });
    box.querySelectorAll('mark[data-criterion]').forEach(function (mark) {
      const on = mark.dataset.criterion === chosen;
      mark.classList.toggle('bg-transparent', !on);
      HIGHLIGHT.forEach(function (name) { mark.classList.toggle(name, on); });
    });
    box.querySelectorAll('.ai-rationale').forEach(function (rationale) {
      rationale.hidden = rationale.dataset.criterion !== chosen;
    });
  }

  document.querySelectorAll('[data-ai-score]').forEach(function (box) {
    select(box, null);
    box.querySelectorAll('button[data-criterion]').forEach(function (chip) {
      chip.addEventListener('click', function () {
        const pressed = chip.getAttribute('aria-pressed') === 'true';
        select(box, pressed ? null : chip.dataset.criterion);
      });
    });
  });
})();
