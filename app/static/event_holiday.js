(function () {
  const slot = document.getElementById('event-holiday-slot');
  const date = document.getElementById('date');
  if (!slot || !date) {
    return;
  }
  const country = document.getElementById('country');
  let timer = null;
  let latest = 0;

  function show(message) {
    const current = slot.querySelector('[data-testid="event-holiday"]');
    if (!message) {
      if (current) {
        current.remove();
      }
      return;
    }
    const line = current || document.createElement('p');
    line.className = 'alert alert-warning';
    line.setAttribute('data-testid', 'event-holiday');
    line.textContent = message;
    if (!current) {
      slot.appendChild(line);
    }
  }

  async function refresh() {
    const ticket = ++latest;
    const code = country ? country.value : slot.dataset.country;
    if (!date.value || !code) {
      show(null);
      return;
    }
    const query = new URLSearchParams({date: date.value, country: code});
    let message = null;
    try {
      const response = await fetch(slot.dataset.url + '?' + query.toString(), {
        headers: {Accept: 'application/json'}
      });
      if (response.ok) {
        const data = await response.json();
        if (typeof data.message === 'string') {
          message = data.message;
        }
      }
    } catch (error) {
      message = null;
    }
    if (ticket === latest) {
      show(message);
    }
  }

  function schedule() {
    clearTimeout(timer);
    timer = setTimeout(refresh, 300);
  }

  date.addEventListener('input', schedule);
  date.addEventListener('change', schedule);
  if (country) {
    country.addEventListener('change', schedule);
  }
})();
