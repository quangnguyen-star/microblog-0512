// The audio of a live room: a peer mesh over the signalling relay.
//
// Everyone on stage (host, co-hosts, speakers) sends their microphone to every
// other member of the room, and a listener receives the stage. Two members
// who need a connection use the one whose user id is lower to make the offer,
// so two offers never cross. An offer or an answer is sent once, and it
// already holds the ICE candidates, which are gathered first and never for
// longer than RTC_GATHER_MS. That keeps a join inside the relay's limit of 240
// messages a minute. Nothing here can serve a room of 500 listeners with good
// audio: each speaker holds one connection per listener, as
// docs/audio-rooms.md explains.

const RTC_POLL_MS = 1000;
const RTC_GATHER_MS = 2500;
const RTC_CONNECT_MS = 20000;
const RTC_DISCONNECT_MS = 10000;
const RTC_RETRY_MAX_S = 60;
const RTC_STAGE_ROLES = ['host', 'cohost', 'speaker'];

function createRoomAudio(options) {
  const peers = new Map();
  const onStage = (role) => RTC_STAGE_ROLES.includes(role);
  const say = (text) => {
    options.status.textContent = text || '';
  };

  if (typeof RTCPeerConnection === 'undefined') {
    say(options.texts.unsupported);
    return {update: () => {}, stop: () => {}};
  }

  let token = null;
  let since = 0;
  let stopped = false;
  let pollTimer = null;
  let localStream = null;
  let micReady = null;
  let current = {status: 'live', myRole: '', members: []};
  const backoff = options.polling.backoff(RTC_POLL_MS);

  const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

  const newId = () => Array.from(
    crypto.getRandomValues(new Uint8Array(8)),
    (byte) => byte.toString(16).padStart(2, '0')
  ).join('');

  const headers = (extra) => Object.assign(
    {'Accept': 'application/json', 'X-Requested-With': 'fetch'},
    token ? {'X-Room-Token': token} : {},
    extra || {}
  );

  const roleOf = (userId) => {
    const member = current.members.find((entry) => entry.id === userId);
    return member ? member.role : '';
  };

  const send = async (kind, payload, toUserId) => {
    const body = JSON.stringify({
      kind: kind,
      payload: payload,
      to_user_id: toUserId
    });
    for (let attempt = 0; attempt < 3 && !stopped; attempt += 1) {
      const response = await fetch(options.signalUrl, {
        method: 'POST',
        headers: headers({
          'Content-Type': 'application/json',
          'X-CSRFToken': options.csrf()
        }),
        body: body,
        credentials: 'same-origin'
      });
      if (options.polling.outcome(response) === 'signed-out') {
        stop();
        options.onSignedOut(response);
        return false;
      }
      if (response.ok) {
        return true;
      }
      if (response.status !== 429) {
        return false;
      }
      const wait = options.polling.retryAfter(response) || 5;
      await sleep(Math.min(wait, RTC_RETRY_MAX_S) * 1000);
    }
    return false;
  };

  const gathered = (pc) => new Promise((resolve) => {
    if (pc.iceGatheringState === 'complete') {
      resolve();
      return;
    }
    const finish = () => {
      pc.removeEventListener('icegatheringstatechange', check);
      clearTimeout(timer);
      resolve();
    };
    const check = () => {
      if (pc.iceGatheringState === 'complete') {
        finish();
      }
    };
    const timer = setTimeout(finish, RTC_GATHER_MS);
    pc.addEventListener('icegatheringstatechange', check);
  });

  const removeAudio = (userId) => {
    const element = options.container.querySelector(
      '[data-user-id="' + userId + '"]');
    if (element) {
      element.srcObject = null;
      element.remove();
    }
  };

  const attachAudio = (userId, stream) => {
    let element = options.container.querySelector(
      '[data-user-id="' + userId + '"]');
    if (!element) {
      element = document.createElement('audio');
      element.autoplay = true;
      element.setAttribute('playsinline', '');
      element.dataset.userId = String(userId);
      element.dataset.testid = 'audio-' + userId;
      options.container.appendChild(element);
    }
    element.srcObject = stream;
    const played = element.play();
    if (played && played.catch) {
      played.catch(() => {
        options.soundButton.hidden = false;
      });
    }
  };

  const dropPeer = (userId, pc) => {
    const peer = peers.get(userId);
    if (!peer || (pc && peer.pc !== pc)) {
      return;
    }
    peers.delete(userId);
    clearTimeout(peer.watch);
    peer.pc.close();
    removeAudio(userId);
  };

  const addLocalAudio = (pc, offering) => {
    if (localStream) {
      localStream.getAudioTracks().forEach((track) => {
        pc.addTrack(track, localStream);
      });
    } else if (offering) {
      pc.addTransceiver('audio', {direction: 'recvonly'});
    }
  };

  const newPeer = (userId, theirStage) => {
    const pc = new RTCPeerConnection({
      iceServers: options.iceServers.map((url) => ({urls: url}))
    });
    const peer = {
      userId: userId,
      theirStage: theirStage,
      pc: pc,
      oid: null,
      watch: null,
      createdAt: Date.now()
    };
    peers.set(userId, peer);
    pc.ontrack = (event) => {
      attachAudio(userId, event.streams[0] || new MediaStream([event.track]));
    };
    pc.onconnectionstatechange = () => {
      clearTimeout(peer.watch);
      if (pc.connectionState === 'failed' || pc.connectionState === 'closed') {
        dropPeer(userId, pc);
      } else if (pc.connectionState === 'disconnected') {
        peer.watch = setTimeout(() => dropPeer(userId, pc), RTC_DISCONNECT_MS);
      }
    };
    return peer;
  };

  const sendOffer = async (peer) => {
    const pc = peer.pc;
    addLocalAudio(pc, true);
    await pc.setLocalDescription(await pc.createOffer());
    await gathered(pc);
    peer.oid = newId();
    await send('offer', {oid: peer.oid, sdp: pc.localDescription.sdp},
               peer.userId);
  };

  const answerOffer = async (message) => {
    const userId = message.from_user_id;
    dropPeer(userId);
    const peer = newPeer(userId, onStage(roleOf(userId)));
    const pc = peer.pc;
    await pc.setRemoteDescription({type: 'offer', sdp: message.payload.sdp});
    addLocalAudio(pc, false);
    await pc.setLocalDescription(await pc.createAnswer());
    await gathered(pc);
    await send(
      'answer',
      {oid: message.payload.oid, sdp: pc.localDescription.sdp},
      userId);
  };

  const applyAnswer = async (message) => {
    const peer = peers.get(message.from_user_id);
    if (!peer || peer.oid === null || peer.oid !== message.payload.oid
        || peer.pc.signalingState !== 'have-local-offer') {
      return;
    }
    await peer.pc.setRemoteDescription(
      {type: 'answer', sdp: message.payload.sdp});
  };

  const readable = (message) => message
    && message.payload
    && typeof message.payload.sdp === 'string'
    && typeof message.payload.oid === 'string';

  const handleMessages = async (items) => {
    const newestOffer = new Map();
    items.forEach((message, position) => {
      if (message.kind === 'offer') {
        newestOffer.set(message.from_user_id, position);
      }
    });
    const work = items.map(async (message, position) => {
      if (!readable(message)) {
        return;
      }
      const userId = message.from_user_id;
      try {
        if (message.kind === 'offer' && userId < options.me
            && newestOffer.get(userId) === position) {
          await answerOffer(message);
        } else if (message.kind === 'answer' && userId > options.me) {
          await applyAnswer(message);
        }
      } catch (failure) {
        dropPeer(userId);
      }
    });
    await Promise.all(work);
  };

  const stop = () => {
    stopped = true;
    clearTimeout(pollTimer);
    Array.from(peers.keys()).forEach((userId) => dropPeer(userId));
    if (localStream) {
      localStream.getTracks().forEach((track) => track.stop());
    }
    localStream = null;
    say('');
  };

  const pollSignals = async () => {
    const response = await fetch(options.signalUrl + '?since=' + since, {
      headers: headers(),
      credentials: 'same-origin',
      cache: 'no-store'
    });
    if ([403, 404, 409].includes(response.status) && !response.redirected) {
      stop();
      return;
    }
    const outcome = options.polling.outcome(response);
    if (outcome === 'signed-out') {
      stop();
      options.onSignedOut(response);
      return;
    }
    if (outcome === 'failed') {
      backoff.failed(options.polling.retryAfter(response));
      return;
    }
    const data = await response.json();
    backoff.succeeded();
    token = data.token || token;
    since = data.last_id;
    await handleMessages(data.items);
  };

  // A hidden tab stops asking unless it is on stage: a speaker's connections
  // still need their answers, only less often.
  const nextDelay = () => {
    const wait = backoff.delay();
    return document.hidden && onStage(current.myRole)
      ? Math.max(wait, options.polling.hiddenStageMs) : wait;
  };

  const loop = async () => {
    if (stopped) {
      return;
    }
    if (!document.hidden || onStage(current.myRole)) {
      try {
        await pollSignals();
      } catch (failure) {
        backoff.failed(0);
      }
    }
    if (!stopped) {
      pollTimer = setTimeout(loop, nextDelay());
    }
  };

  const acquireMic = async () => {
    if (!navigator.mediaDevices || !navigator.mediaDevices.getUserMedia) {
      say(options.texts.noMic);
      return;
    }
    try {
      localStream = await navigator.mediaDevices.getUserMedia({audio: true});
    } catch (failure) {
      say(options.texts.noMic);
    }
  };

  const applyMute = () => {
    const mine = current.members.find((entry) => entry.id === options.me);
    if (localStream && mine) {
      localStream.getAudioTracks().forEach((track) => {
        track.enabled = !mine.muted;
      });
    }
  };

  const reconcile = () => {
    const members = new Map(current.members.map((entry) => [entry.id, entry]));
    const iAmOnStage = onStage(current.myRole);
    Array.from(peers.keys()).forEach((userId) => {
      if (!members.has(userId)) {
        dropPeer(userId);
      }
    });
    members.forEach((member, userId) => {
      if (userId === options.me) {
        return;
      }
      const theirStage = onStage(member.role);
      const wanted = iAmOnStage || theirStage;
      let peer = peers.get(userId);
      if (peer && (!wanted || peer.theirStage !== theirStage
                   || (peer.pc.connectionState !== 'connected'
                       && Date.now() - peer.createdAt > RTC_CONNECT_MS))) {
        dropPeer(userId);
        peer = null;
      }
      if (wanted && !peer && options.me < userId) {
        const made = newPeer(userId, theirStage);
        sendOffer(made).catch(() => dropPeer(userId, made.pc));
      }
    });
  };

  const update = async (next) => {
    if (stopped) {
      return;
    }
    if (next.status !== 'live' || !next.myRole) {
      stop();
      return;
    }
    current = next;
    if (onStage(next.myRole)) {
      micReady = micReady || acquireMic();
      await micReady;
    }
    if (stopped) {
      return;
    }
    applyMute();
    reconcile();
    if (pollTimer === null) {
      pollTimer = setTimeout(loop, 0);
    }
  };

  options.soundButton.addEventListener('click', () => {
    options.container.querySelectorAll('audio').forEach((element) => {
      element.play();
    });
    options.soundButton.hidden = true;
  });

  return {update: update, stop: stop};
}

window.RoomAudio = {create: createRoomAudio};
