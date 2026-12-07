(function () {
  function startCountdown(element) {
    let left = parseInt(element.dataset.secondsLeft, 10);
    if (Number.isNaN(left)) {
      return;
    }
    const label = element.textContent.replace(/\d+/, '{n}');
    const draw = () => {
      element.textContent = left > 0
        ? label.replace('{n}', String(left))
        : element.dataset.expiredText;
    };
    draw();
    if (left <= 0) {
      return;
    }
    const timer = setInterval(() => {
      left -= 1;
      draw();
      if (left <= 0) {
        clearInterval(timer);
      }
    }, 1000);
  }

  document.querySelectorAll('[data-countdown]').forEach(startCountdown);

  // Each look is a page reload, so when a wait began is kept in sessionStorage
  // under the path of the page. A record not touched for a few looks belongs
  // to a wait that ended, and a page that is not waiting forgets it.
  const waitKey = 'practice-wait:' + window.location.pathname;

  function waitStartedAt(lookGap) {
    const now = Date.now();
    let started = now;
    try {
      const saved = JSON.parse(window.sessionStorage.getItem(waitKey));
      if (saved && now - saved.seen <= lookGap) {
        started = saved.started;
      }
      window.sessionStorage.setItem(
        waitKey, JSON.stringify({ started: started, seen: now }));
    } catch (error) {
      return now;
    }
    return started;
  }

  function forgetWait() {
    try {
      window.sessionStorage.removeItem(waitKey);
    } catch (error) {
      return;
    }
  }

  const waiting = document.querySelectorAll('[data-reload-after]');
  if (waiting.length === 0) {
    forgetWait();
  }
  waiting.forEach(function (element) {
    const seconds = parseInt(element.dataset.reloadAfter, 10);
    if (!(seconds > 0)) {
      return;
    }
    const cap = parseInt(element.dataset.reloadCap, 10);
    const lookGap = (seconds * 3 + 15) * 1000;
    if (cap > 0 && Date.now() - waitStartedAt(lookGap) >= cap * 1000) {
      if (element.dataset.stalledText) {
        element.textContent = element.dataset.stalledText;
      }
      return;
    }
    setTimeout(() => window.location.reload(), seconds * 1000);
  });

  document.addEventListener('submit', function (event) {
    const form = event.target;
    if (event.defaultPrevented || !form.dataset || !form.dataset.working) {
      return;
    }
    const status = document.getElementById(form.dataset.working);
    if (status) {
      status.hidden = false;
    }
  });

  window.addEventListener('pageshow', function () {
    document.querySelectorAll('form[data-working]').forEach(function (form) {
      const status = document.getElementById(form.dataset.working);
      if (status) {
        status.hidden = true;
      }
    });
  });
})();
