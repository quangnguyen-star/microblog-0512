const ROOM_POLL_FALLBACK_MS = 2000;
const ROOM_LIST_POLL_FALLBACK_MS = 5000;
const ROOM_BACKOFF_MAX_MS = 60000;
const ROOM_HIDDEN_STAGE_MS = 15000;
const ROOM_KEEPALIVE_MS = 600000;
const ROOM_RECAP_RELOADS_MAX = 10;
const ROOM_REJOIN_MS = 15000;
const ROOM_STAGE_ROLES = ['host', 'cohost', 'speaker'];
const ROOM_TAGS = new Set([
  'a', 'bdi', 'button', 'div', 'h2', 'li', 'nav', 'p', 'section', 'span',
  'ul'
]);
const ROOM_ATTRIBUTES = new Set([
  'class', 'id', 'href', 'title', 'style', 'type', 'form', 'formaction',
  'name', 'value'
]);
const ROOM_ATTRIBUTE_PREFIXES = ['data-', 'aria-'];
const ROOM_URL_ATTRIBUTES = ['href', 'formaction'];
const ROOM_PATH = /^\/(?![\/\\])/;
const ROOM_JSON_HEADERS = {
  'Accept': 'application/json',
  'X-Requested-With': 'fetch'
};

// Builds the DOM of a node tree from app/main/room_trees.py. Text goes in
// through textContent and text nodes only, so nothing a user wrote is ever
// read as markup. An attribute must be one the trees use, and an address must
// be a path of this site: one slash, not followed by a slash or a backslash,
// which a browser would read as another host.
function roomAttributeAllowed(name) {
  return ROOM_ATTRIBUTES.has(name)
    || ROOM_ATTRIBUTE_PREFIXES.some((prefix) => name.startsWith(prefix));
}

function buildNode(spec) {
  if (typeof spec === 'string') {
    return document.createTextNode(spec);
  }
  if (!spec || !ROOM_TAGS.has(spec.tag)) {
    return document.createDocumentFragment();
  }
  const element = document.createElement(spec.tag);
  Object.keys(spec.attrs || {}).forEach((name) => {
    const value = spec.attrs[name];
    if (!roomAttributeAllowed(name)) {
      return;
    }
    if (ROOM_URL_ATTRIBUTES.includes(name)
        && !ROOM_PATH.test(String(value))) {
      return;
    }
    element.setAttribute(name, value === true ? '' : String(value));
  });
  const children = spec.children || [];
  if (children.length === 1 && typeof children[0] === 'string') {
    element.textContent = children[0];
  } else {
    children.forEach((child) => element.appendChild(buildNode(child)));
  }
  return element;
}

function showNodes(target, nodes, version) {
  if (target.dataset.version === version) {
    return;
  }
  const top = target.scrollTop;
  const pinned = target.scrollHeight - top <= target.clientHeight + 4;
  while (target.firstChild) {
    target.removeChild(target.firstChild);
  }
  nodes.forEach((spec) => target.appendChild(buildNode(spec)));
  target.dataset.version = version;
  target.scrollTop = pinned ? target.scrollHeight : top;
}

function roomRetryAfter(response) {
  const seconds = Number(response.headers.get('Retry-After'));
  return Number.isFinite(seconds) && seconds > 0
    ? Math.min(seconds, ROOM_BACKOFF_MAX_MS / 1000) : 0;
}

// What a poll's answer means: a session that ended is answered with the
// sign-in page, which is not JSON (and was reached through a redirect).
function roomOutcome(response) {
  if (response.redirected
      || (response.ok && !(response.headers.get('Content-Type') || '')
        .includes('application/json'))) {
    return 'signed-out';
  }
  return response.ok ? 'ok' : 'failed';
}

// The wait before the next poll: the base interval while polls succeed, and
// after failures twice as long each time (with jitter, up to a minute), and
// never less than the Retry-After the server asked for.
function roomBackoff(base) {
  let failures = 0;
  let retryAfter = 0;
  return {
    succeeded: () => {
      failures = 0;
      retryAfter = 0;
    },
    failed: (seconds) => {
      failures += 1;
      retryAfter = seconds || 0;
    },
    delay: () => {
      if (failures === 0) {
        return base;
      }
      const step = Math.min(base * Math.pow(2, failures), ROOM_BACKOFF_MAX_MS);
      return Math.max(step * (0.5 + Math.random() / 2), retryAfter * 1000);
    }
  };
}

// Sends the user to sign in and back to the page they were on. The address
// to come back to is the page's own, never the address of the poll that found
// the session over.
function roomSignIn(loginUrl) {
  const here = window.location.pathname + window.location.search;
  window.location.href = loginUrl + '?next=' + encodeURIComponent(here);
}

// Whether a poll is due now. A hidden tab stops asking, except for the host,
// co-hosts and speakers, and except for one slow poll now and then that keeps
// the page's CSRF token fresh: the token lasts an hour, and a listener whose
// tab has been hidden for longer still has to be able to leave when it closes.
function roomPollDue(hidden, onStage, lastPolledAt, now) {
  return !hidden || onStage || now - lastPolledAt >= ROOM_KEEPALIVE_MS;
}

function roomRemember(key, value) {
  try {
    window.sessionStorage.setItem(key, value);
    return true;
  } catch (failure) {
    return false;
  }
}

function roomRecall(key) {
  try {
    return window.sessionStorage.getItem(key);
  } catch (failure) {
    return null;
  }
}

function roomForget(key) {
  try {
    window.sessionStorage.removeItem(key);
  } catch (failure) {
    // Nothing was kept, so there is nothing to forget.
  }
}

function initializeRoomList() {
  const list = document.getElementById('room-list');
  if (!list) {
    return;
  }
  const offline = document.getElementById('room-list-offline');
  const backoff = roomBackoff(
    Number(list.dataset.pollMs) || ROOM_LIST_POLL_FALLBACK_MS);
  let stopped = false;

  const refresh = async () => {
    try {
      const response = await fetch(list.dataset.url, {
        headers: ROOM_JSON_HEADERS,
        credentials: 'same-origin',
        cache: 'no-store'
      });
      const outcome = roomOutcome(response);
      if (outcome === 'signed-out') {
        stopped = true;
        roomSignIn(list.dataset.loginUrl);
        return;
      }
      if (outcome === 'failed') {
        backoff.failed(roomRetryAfter(response));
        offline.hidden = false;
        return;
      }
      const data = await response.json();
      backoff.succeeded();
      if (data.reload) {
        stopped = true;
        window.location.reload();
        return;
      }
      showNodes(list, data.nodes, data.version);
      offline.hidden = true;
    } catch (failure) {
      backoff.failed(0);
      offline.hidden = false;
    }
  };

  const schedule = () => {
    setTimeout(async () => {
      if (stopped) {
        return;
      }
      if (!document.hidden) {
        await refresh();
      }
      if (!stopped) {
        schedule();
      }
    }, backoff.delay());
  };

  schedule();
}

function initializeRoom() {
  const root = document.getElementById('room-root');
  if (!root) {
    return;
  }
  const roomId = root.dataset.roomId;
  const notice = document.getElementById('room-notice');
  const offline = document.getElementById('room-offline');
  const panel = document.getElementById('room-panel');
  const chatLog = document.getElementById('room-chat-log');
  const audioSection = document.querySelector('[data-testid="room-audio"]');
  const backoff = roomBackoff(
    Number(root.dataset.pollMs) || ROOM_POLL_FALLBACK_MS);
  const open = root.dataset.status === 'live'
    || root.dataset.status === 'scheduled';
  const leftKey = 'room-left-' + roomId;
  let audio = null;
  let stopped = false;
  let navigating = false;
  let lastPolled = 0;

  const onStage = () => ROOM_STAGE_ROLES.includes(root.dataset.myRole);

  const reloadPage = () => {
    navigating = true;
    window.location.reload();
  };

  const signedOut = () => {
    stopped = true;
    navigating = true;
    if (audio) {
      audio.stop();
    }
    roomSignIn(root.dataset.loginUrl);
  };

  const showNotice = (message, failed) => {
    notice.textContent = message;
    notice.className = failed ? 'alert alert-danger' : 'alert alert-success';
    notice.setAttribute('role', failed ? 'alert' : 'status');
    notice.hidden = false;
  };

  const startAudio = () => {
    if (!audioSection || !window.RoomAudio) {
      return;
    }
    let iceServers = [];
    try {
      iceServers = JSON.parse(root.dataset.iceServers || '[]');
    } catch (failure) {
      iceServers = [];
    }
    audio = window.RoomAudio.create({
      signalUrl: root.dataset.signalUrl,
      me: Number(root.dataset.me),
      iceServers: iceServers,
      csrf: () => root.dataset.csrf || '',
      container: document.getElementById('room-audio'),
      status: document.getElementById('room-audio-status'),
      soundButton: document.getElementById('room-audio-start'),
      polling: {
        backoff: roomBackoff,
        outcome: roomOutcome,
        retryAfter: roomRetryAfter,
        hiddenStageMs: ROOM_HIDDEN_STAGE_MS
      },
      onSignedOut: signedOut,
      texts: {
        noMic: audioSection.dataset.noMic,
        unsupported: audioSection.dataset.unsupported
      }
    });
  };

  const applyState = (data) => {
    if (data.status !== root.dataset.status
        || data.my_role !== root.dataset.myRole) {
      reloadPage();
      return;
    }
    if (data.csrf) {
      root.dataset.csrf = data.csrf;
      const fields = document.querySelectorAll('input[name="csrf_token"]');
      fields.forEach((field) => {
        field.value = data.csrf;
      });
    }
    if (panel) {
      showNodes(panel, data.panel, data.panel_version);
    }
    if (chatLog) {
      showNodes(chatLog, data.chat, data.chat_version);
    }
    if (audio) {
      audio.update({
        status: data.status,
        myRole: data.my_role,
        members: data.members
      });
    }
  };

  const poll = async () => {
    lastPolled = Date.now();
    try {
      const response = await fetch(root.dataset.stateUrl, {
        headers: ROOM_JSON_HEADERS,
        credentials: 'same-origin',
        cache: 'no-store'
      });
      if (response.status === 404 && !response.redirected) {
        stopped = true;
        navigating = true;
        window.location.href = root.dataset.liveUrl;
        return;
      }
      const outcome = roomOutcome(response);
      if (outcome === 'signed-out') {
        signedOut();
        return;
      }
      if (outcome === 'failed') {
        backoff.failed(roomRetryAfter(response));
        offline.hidden = false;
        return;
      }
      const data = await response.json();
      backoff.succeeded();
      applyState(data);
      offline.hidden = true;
    } catch (failure) {
      backoff.failed(0);
      offline.hidden = false;
    }
  };

  // A hidden tab stops asking, except for the host, co-hosts and speakers,
  // whose polls keep the room attended and their connections answered, only
  // less often.
  const nextDelay = () => {
    const wait = backoff.delay();
    return document.hidden && onStage()
      ? Math.max(wait, ROOM_HIDDEN_STAGE_MS) : wait;
  };

  const schedule = () => {
    setTimeout(async () => {
      if (stopped) {
        return;
      }
      if (roomPollDue(document.hidden, onStage(), lastPolled, Date.now())) {
        await poll();
      }
      if (!stopped) {
        schedule();
      }
    }, nextDelay());
  };

  const submitAction = async (form, submitter) => {
    const url = submitter && submitter.formAction
      ? submitter.formAction : form.action;
    const body = new FormData(form);
    if (submitter && submitter.name) {
      body.append(submitter.name, submitter.value);
    }
    if (submitter) {
      submitter.disabled = true;
    }
    try {
      const response = await fetch(url, {
        method: 'POST',
        body: body,
        headers: ROOM_JSON_HEADERS,
        credentials: 'same-origin'
      });
      let data = {};
      try {
        data = await response.json();
      } catch (failure) {
        data = {};
      }
      if (!response.ok) {
        showNotice(data.message || data.error || root.dataset.failed, true);
        return;
      }
      if (!form.hasAttribute('data-quiet') && data.message) {
        showNotice(data.message, false);
      }
      if (submitter && submitter.hasAttribute('data-reload')) {
        reloadPage();
        return;
      }
      if (form.id !== 'room-actions') {
        form.reset();
      }
      await poll();
    } catch (failure) {
      showNotice(root.dataset.failed, true);
    } finally {
      if (submitter) {
        submitter.disabled = false;
      }
    }
  };

  document.addEventListener('submit', (event) => {
    const form = event.target;
    if (!(form instanceof HTMLFormElement)
        || !form.hasAttribute('data-room-form')) {
      return;
    }
    event.preventDefault();
    submitAction(form, event.submitter);
  });

  // Closing the tab or leaving the page stops the audio, and a listener also
  // leaves the room, so that a closed tab does not keep a place in the 500
  // and does not keep every speaker offering it a connection. The beacon
  // posts the same leave the button does, with the page's CSRF token. A
  // browser that crashes sends nothing: it stays in the room until the room
  // ends. The page's own reloads are not leaving. A listener who reloads
  // comes back in below.
  window.addEventListener('pagehide', () => {
    if (navigating) {
      return;
    }
    if (audio) {
      audio.stop();
    }
    if (root.dataset.myRole === 'listener' && root.dataset.leaveUrl
        && navigator.sendBeacon) {
      const body = new FormData();
      body.append('csrf_token', root.dataset.csrf || '');
      body.append('via', 'beacon');
      if (navigator.sendBeacon(root.dataset.leaveUrl, body)) {
        roomRemember(leftKey, String(Date.now()));
      }
    }
  });

  window.addEventListener('pageshow', (event) => {
    if (event.persisted) {
      reloadPage();
    }
  });

  document.addEventListener('visibilitychange', () => {
    if (!document.hidden && !stopped && open) {
      poll();
    }
  });

  const input = document.getElementById('chat-body');
  const count = document.getElementById('chat-count');
  if (input && count) {
    const limit = Number(count.dataset.limit);
    const showCount = () => {
      const length = Array.from(input.value).length;
      count.textContent = length + ' / ' + limit;
      count.classList.toggle('text-danger', length > limit);
    };
    input.addEventListener('input', showCount);
    input.form.addEventListener('reset', () => setTimeout(showCount, 0));
    showCount();
  }

  // A recap that is still being made reloads the ended page every so often,
  // a few times only: a recap that does not come is then said to be
  // unavailable.
  const recap = document.getElementById('room-recap');
  if (recap && recap.dataset.reloadAfter) {
    const key = 'room-recap-reloads-' + roomId;
    const done = Number(roomRecall(key)) || 0;
    const counted = done < ROOM_RECAP_RELOADS_MAX
      && roomRemember(key, String(done + 1));
    if (counted) {
      setTimeout(reloadPage, Number(recap.dataset.reloadAfter) * 1000);
    } else {
      const said = recap.querySelector('[data-testid="recap-unavailable"]');
      if (said && recap.dataset.unavailable) {
        said.textContent = recap.dataset.unavailable;
      }
    }
  }

  if (chatLog) {
    chatLog.scrollTop = chatLog.scrollHeight;
  }

  const joinButton = document.querySelector('[data-testid="join-room"]');
  const left = Number(roomRecall(leftKey));
  roomForget(leftKey);
  if (open) {
    if (root.dataset.status === 'live' && root.dataset.myRole) {
      startAudio();
    }
    poll().then(schedule);
    if (left && Date.now() - left < ROOM_REJOIN_MS && joinButton
        && !root.dataset.myRole && root.dataset.status === 'live') {
      submitAction(document.getElementById('room-actions'), joinButton);
    }
  }
}

document.addEventListener('DOMContentLoaded', initializeRoomList);
document.addEventListener('DOMContentLoaded', initializeRoom);
