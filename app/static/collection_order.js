(function () {
  const root = document.getElementById('collection-order');
  const list = document.getElementById('collection-items');
  if (!root || !list || !root.dataset.orderUrl) {
    return;
  }

  const hint = document.getElementById('collection-order-hint');
  const status = document.getElementById('collection-order-status');
  const tokenField = root.querySelector('input[name="csrf_token"]');
  const offset = parseInt(root.dataset.offset, 10) || 0;
  let allIds;
  try {
    allIds = JSON.parse(root.dataset.allIds);
  } catch (error) {
    return;
  }
  let dragged = null;
  let before = [];
  let saving = false;

  function rows() {
    return Array.from(list.children).filter(function (row) {
      return row.dataset.postId;
    });
  }

  function pageIds() {
    return rows().map(function (row) {
      return Number(row.dataset.postId);
    });
  }

  function showStatus(text) {
    status.textContent = text;
  }

  function refreshMoveButtons() {
    rows().forEach(function (row, position) {
      const up = row.querySelector('[data-move="up"]');
      const down = row.querySelector('[data-move="down"]');
      if (up) {
        up.disabled = offset + position === 0;
      }
      if (down) {
        down.disabled = offset + position === allIds.length - 1;
      }
    });
  }

  function restore() {
    before.forEach(function (row) {
      list.appendChild(row);
    });
    refreshMoveButtons();
  }

  async function save() {
    const moved = pageIds();
    const next = allIds.slice(0, offset).concat(
      moved, allIds.slice(offset + moved.length));
    const headers = {
      'Accept': 'application/json',
      'Content-Type': 'application/json'
    };
    if (tokenField) {
      headers['X-CSRFToken'] = tokenField.value;
    }
    saving = true;
    try {
      const response = await fetch(root.dataset.orderUrl, {
        method: 'PUT',
        headers: headers,
        credentials: 'same-origin',
        body: JSON.stringify({post_ids: next})
      });
      if (!response.ok) {
        throw new Error('Saving the order failed: ' + response.status);
      }
      allIds = next;
      refreshMoveButtons();
      showStatus(root.dataset.saved);
    } catch (error) {
      restore();
      showStatus(root.dataset.failed);
    } finally {
      saving = false;
    }
  }

  function rowOf(target) {
    const row = target instanceof Element ? target.closest('li') : null;
    return row && row.parentNode === list && row.dataset.postId ? row : null;
  }

  list.addEventListener('dragstart', function (event) {
    const row = rowOf(event.target);
    if (!row || saving) {
      event.preventDefault();
      return;
    }
    dragged = row;
    before = rows();
    event.dataTransfer.effectAllowed = 'move';
    event.dataTransfer.setData('text/plain', row.dataset.postId);
    row.classList.add('opacity-50');
  });

  list.addEventListener('dragover', function (event) {
    if (!dragged) {
      return;
    }
    event.preventDefault();
    const target = rowOf(event.target);
    if (!target || target === dragged) {
      return;
    }
    const box = target.getBoundingClientRect();
    const after = event.clientY > box.top + box.height / 2;
    list.insertBefore(dragged, after ? target.nextSibling : target);
  });

  list.addEventListener('drop', function (event) {
    if (dragged) {
      event.preventDefault();
    }
  });

  list.addEventListener('dragend', function (event) {
    if (!dragged) {
      return;
    }
    dragged.classList.remove('opacity-50');
    dragged = null;
    // Escape or a drop outside the list ends the drag with no drop effect,
    // after dragover has already moved the row: put the old order back
    if (event.dataTransfer.dropEffect === 'none') {
      restore();
      return;
    }
    const changed = rows().some(function (row, position) {
      return row !== before[position];
    });
    if (changed) {
      save();
    }
  });

  rows().forEach(function (row) {
    row.draggable = true;
    // a link or an image would start its own drag instead of the row's
    row.querySelectorAll('a, img').forEach(function (element) {
      element.draggable = false;
    });
  });
  if (hint) {
    hint.hidden = false;
  }
  refreshMoveButtons();
})();
