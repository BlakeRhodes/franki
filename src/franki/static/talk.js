// Protocol 2, shared with the Echo. The host starts the approval clock only
// after the last sample has played, never when the audio finishes downloading.
function browserSpeaker(context, send, changed) {
  let clip;
  function stop(error = false) {
    if (!clip) return;
    const old = clip;
    clip = null;
    clearTimeout(old.timer);
    for (const source of old.sources) source.stop();
    if (error) send({type:'speaker_error', id:old.id});
    changed(null);
  }
  function receive(event) {
    if (event.type === 'speaker_start') {
      stop(true);
      clip = {...event, received:0, next:0, sources:new Set()};
      if (context.state !== 'running') return stop(true);
      changed(clip);
      send({type:'speaker_ready', id:clip.id});
    } else if (clip && event.id === clip.id) {
      if (event.type === 'speaker_cancel') stop();
      if (event.type === 'speaker_end') {
        if (clip.received !== clip.bytes) return stop(true);
        clip.ended = true;
        finish();
      }
    }
  }
  function finish() {
    if (clip?.ended && !clip.sources.size) {
      send({type:'speaker_finished', id:clip.id, bytes:clip.received});
      stop();
    }
  }
  function play(data) {
    if (!clip) return;
    const current = clip;
    if (context.state !== 'running' || !data.byteLength || data.byteLength % 2 ||
        current.received + data.byteLength > current.bytes) return stop(true);
    const pcm = new DataView(data);
    const buffer = context.createBuffer(1, data.byteLength / 2, current.sample_rate);
    const samples = buffer.getChannelData(0);
    for (let i = 0; i < samples.length; i++) samples[i] = pcm.getInt16(i * 2, true) / 32768;
    const source = context.createBufferSource();
    source.buffer = buffer;
    source.connect(context.destination);
    current.sources.add(source);
    source.onended = () => {
      current.sources.delete(source);
      if (clip === current) finish();
    };
    if (current.next <= context.currentTime) current.next = context.currentTime + 0.06;
    source.start(current.next);
    current.next += buffer.duration;
    current.received += data.byteLength;
    // Bound queued audio so the final acknowledgement stays within the host timeout.
    const ack = () => {
      if (clip === current) send({type:'speaker_ack', id:current.id, bytes:current.received});
    };
    const delay = current.next - context.currentTime - 0.2;
    if (delay > 0) current.timer = setTimeout(ack, delay * 1000);
    else ack();
  }
  return {receive, play, stop};
}

function setupTalk(field, policyRequest, images) {
  const button = field('talk-button');
  const cancel = field('talk-cancel');
  const status = field('talk-status');
  const timer = field('talk-timer');
  const level = field('talk-level');
  const recordings = new Set();
  let context, moduleReady, socket, speaker, playback, capture, press, waiting;
  let previewSource;
  let message = '';

  function stopPreview() {
    if (previewSource?.buffer) previewSource.stop();
    previewSource = null;
  }

  async function preview(load) {
    if (capture || playback || previewSource) throw new Error('Wait for browser audio to finish.');
    // Start audio on the click, without opening the microphone or a voice session.
    const audio = new AudioContext();
    const source = previewSource = audio.createBufferSource();
    try {
      const [, clip] = await Promise.all([audio.resume(), load()]);
      const buffer = await audio.decodeAudioData(clip.audio);
      if (previewSource !== source) return;
      source.buffer = buffer;
      source.connect(audio.destination);
      await new Promise(resolve => {
        source.onended = resolve;
        source.start();
      });
      if (previewSource === source) return clip.name;
    } finally {
      if (previewSource === source) previewSource = null;
      await audio.close();
    }
  }

  function render() {
    const listening = capture?.samples > 0;
    button.disabled = !!playback && !playback.working;
    button.setAttribute('aria-pressed', String(!!listening));
    field('talk-label').textContent = listening ? 'Send' : capture ? 'Starting…' : 'Talk';
    cancel.hidden = !capture;
    level.hidden = timer.hidden = !listening;
    status.textContent = capture ? listening ? 'Listening…' : 'Starting microphone…'
      : playback && !playback.working ? 'franki is speaking' : message;
  }

  function send(event) {
    if (socket?.readyState === WebSocket.OPEN) socket.send(JSON.stringify(event));
  }

  function releaseMic() {
    const active = capture;
    capture = press = null;
    if (!active) return;
    clearTimeout(active.timeout);
    active.source?.disconnect();
    if (active.node) {
      active.node.port.postMessage('stop');
      active.node.port.close();
      active.node.disconnect();
    }
    active.stream?.getTracks().forEach(track => track.stop());
    level.value = 0;
  }

  function end(discard, note) {
    const active = capture;
    if (!active) return;
    const submit = !discard && active.samples > 0;
    releaseMic();
    if (active.requested) send({type:submit ? 'end' : 'cancel'});
    message = note || (submit ? 'Transcribing…' : 'Recording cancelled');
    render();
  }

  function frame(active, data) {
    if (active !== capture || !active.receiverReady || socket?.readyState !== WebSocket.OPEN) return;
    if (socket.bufferedAmount > 64000) return end(true, 'Audio connection stalled. Try again.');
    if (!data.byteLength) return;
    socket.send(data);
    const samples = new Int16Array(data);
    const firstFrame = active.samples === 0;
    active.samples += samples.length;
    if (firstFrame) {
      clearTimeout(active.timeout);
      active.timeout = setTimeout(() => end(false), active.maxSeconds * 1000);
      render();
    }
    let peak = 0;
    for (const sample of samples) peak = Math.max(peak, Math.abs(sample));
    level.value = Math.min(1, peak / 10000);
    const seconds = Math.floor(active.samples / 16000);
    timer.textContent = Math.floor(seconds / 60) + ':' + String(seconds % 60).padStart(2, '0');
    if (active.samples >= active.maxSeconds * 16000) end(false);
  }

  function captured(recording) {
    waiting = recording;
    recordings.add(recording);
    if (recordings.size > 20) recordings.delete(recordings.values().next().value);
  }

  function result(event) {
    if (event.recording !== waiting) return;
    if (event.type === 'transcript') {
      message = event.text ? 'Thinking…' : 'No speech detected. Try again.';
    } else {
      if (images) {
        const strip = field('talk-images');
        strip.replaceChildren();
        images.inline(strip, event.images);
      }
      const states = {
        completed:'Preparing audio…',
        no_speech:'No speech detected. Try again.',
        not_configured:'Choose a reply model in franki configuration.',
        paused:'Task paused.',
        partial:'Task incomplete. Check the debug log.',
        superseded:'Superseded by a new recording.',
        cancelled:'Task cancelled.'
      };
      message = event.error || states[event.status] || 'No reply. Check the debug log.';
    }
  }

  function received(data) {
    if (data instanceof ArrayBuffer) return speaker.play(data);
    const event = JSON.parse(data);
    if (event.type.startsWith('speaker_')) return speaker.receive(event);
    if (event.type === 'ready' && capture?.requested) {
      const active = capture;
      if (active.receiverReady) return;
      clearTimeout(active.timeout);
      active.receiverReady = true;
      // Older receivers accept only 30 seconds of PCM.
      active.maxSeconds = event.max_seconds ?? 29;
      // The receiver can be ready before the phone starts delivering audio.
      active.timeout = setTimeout(() => end(true, 'Microphone did not start. Tap Talk to retry.'), 5000);
      active.source.connect(active.node).connect(context.destination);
      if (active.tap) send({type:'tap'});
    } else if (event.type === 'finish') end(false);
    else if (event.type === 'draft') return;
    else if (event.type === 'captured') captured(event.recording);
    else if (event.type === 'transcript' || event.type === 'reply') result(event);
    else if (event.type === 'error') {
      releaseMic();
      message = event.message;
    }
    render();
  }

  async function connect(active) {
    if (socket?.readyState === WebSocket.OPEN) return;
    const {ticket} = await policyRequest('/talk-ticket', {});
    if (capture !== active) return;
    const scheme = location.protocol === 'https:' ? 'wss://' : 'ws://';
    const ws = new WebSocket(scheme + location.host + '/talk', ['franki-voice', ticket]);
    socket = ws;
    ws.binaryType = 'arraybuffer';
    await new Promise((resolve, reject) => {
      ws.onopen = resolve;
      ws.onclose = () => {
        reject(new Error('Voice connection failed. Close other franki tabs and try again.'));
        if (socket !== ws) return;
        socket = null;
        const wasConnecting = capture && !capture.requested;
        releaseMic();
        waiting = null;
        speaker.stop();
        message = wasConnecting ? 'Voice connection failed. Close other franki tabs and try again.'
          : 'Voice disconnected. Tap Talk to reconnect.';
        render();
      };
      ws.onmessage = event => { if (socket === ws) received(event.data); };
    });
    send({type:'hello', protocol:2, playback:true, working_sounds:true, tap_to_talk:true});
  }

  async function start(tap) {
    if (capture || button.disabled) return;
    stopPreview();
    const active = capture = {tap, samples:0};
    timer.textContent = '0:00';
    render();
    try {
      if (!navigator.mediaDevices?.getUserMedia || !window.AudioWorkletNode) {
        throw new Error('Use localhost or trusted HTTPS in a browser with microphone support.');
      }
      if (!context) {
        context = new AudioContext();
        moduleReady = context.audioWorklet.addModule('/static/microphone.js?v=voice1');
        speaker = browserSpeaker(context, send, clip => {
          if (clip) stopPreview();
          if (!clip && playback && !playback.working && message === 'Preparing audio…') {
            message = '';
          }
          playback = clip;
          render();
        });
      }
      await Promise.all([context.resume(), moduleReady]);
      if (capture !== active) return;
      const stream = await navigator.mediaDevices.getUserMedia({
        audio:{channelCount:1, echoCancellation:true, noiseSuppression:true}
      });
      if (capture !== active) {
        stream.getTracks().forEach(track => track.stop());
        return;
      }
      active.stream = stream;
      active.timeout = setTimeout(() => end(true, 'Voice connection timed out. Try again.'), 10000);
      stream.getAudioTracks()[0].onended = () => {
        if (capture === active) end(true, 'Microphone disconnected.');
      };
      active.source = context.createMediaStreamSource(stream);
      active.node = new AudioWorkletNode(context, 'franki-microphone', {
        channelCount:1, channelCountMode:'explicit'
      });
      active.node.port.onmessage = event => frame(active, event.data);
      await connect(active);
      if (capture !== active) return;
      if (playback?.working) {
        send({type:'speaker_interrupted', id:playback.id});
        speaker.stop();
      }
      clearTimeout(active.timeout);
      active.timeout = setTimeout(() => end(true, 'The receiver did not respond. Try again.'), 5000);
      active.requested = true;
      send({type:'start', sample_rate:16000});
    } catch (error) {
      if (capture !== active) return;
      end(true, error.name === 'NotAllowedError' ? 'Allow microphone access in your browser and try again.'
        : error.name === 'NotFoundError' ? 'No microphone found. Connect one and try again.' : error.message);
    }
  }

  function down(id) {
    if (press || button.disabled) return;
    if (capture) return end(false);
    press = {id, time:performance.now()};
    start(false);
  }
  function up(id) {
    if (press?.id !== id || !capture) return;
    const held = performance.now() - press.time >= 800; // Match CaptureButton::HOLD_MS.
    press = null;
    if (held) return end(false);
    capture.tap = true;
    if (capture.receiverReady) send({type:'tap'});
  }
  button.onpointerdown = event => {
    if (event.button !== 0 || !event.isPrimary) return;
    button.setPointerCapture(event.pointerId);
    down(event.pointerId);
  };
  button.onpointerup = event => up(event.pointerId);
  button.onpointercancel = () => end(true);
  button.onlostpointercapture = event => { if (press?.id === event.pointerId) end(true); };
  button.onblur = () => { if (typeof press?.id === 'string') end(true); };
  button.oncontextmenu = event => event.preventDefault();
  button.onkeydown = event => {
    if (![' ', 'Enter'].includes(event.key)) return;
    event.preventDefault();
    if (!event.repeat) down(event.key);
  };
  button.onkeyup = event => { event.preventDefault(); up(event.key); };
  button.onclick = event => {
    if (event.detail === 0) capture ? end(false) : start(true);
  };
  cancel.onclick = () => end(true);
  document.addEventListener('keydown', event => { if (event.key === 'Escape') end(true); });
  document.addEventListener('visibilitychange', () => { if (document.hidden) end(true); });
  window.addEventListener('blur', () => { if (press && capture?.receiverReady) end(true); });
  function close() {
    stopPreview();
    end(true);
    speaker?.stop();
    socket?.close();
    if (context && context.state !== 'closed') context.close();
  }
  window.addEventListener('pagehide', close);

  function update(data) {
    if (!waiting || capture) return;
    const pending = data.confirmation;
    if (pending?.seconds_left != null && recordings.has(pending.recording)) {
      message = 'Reply here to confirm or cancel · ' + pending.seconds_left + 's left';
    } else if (message.startsWith('Reply here')) {
      message = '';
    } else if (waiting === data.last_recording) {
      if (data.speech?.status === 'played' && message === 'Preparing audio…') message = '';
      if (data.transcription?.status === 'error') {
        message = data.transcription.error;
      } else if (data.speech?.error) message = data.speech.error;
      else if (data.response?.status === 'error') message = data.response.error;
    }
    render();
  }
  return {get active() { return !!(capture || playback || (waiting && message)); }, close, update, preview};
}
