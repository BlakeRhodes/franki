const drafts = new Set();
const key = document.querySelector('#key');
const status = document.querySelector('#status');
const field = id => document.getElementById(id);
const responseSettingsStatus = field('response-settings-status');
async function readJson(response) {
  const text = await response.text();
  let data;
  try {
    data = JSON.parse(text);
  } catch {
    if (response.status === 413) {
      throw new Error('HTTP 413: request exceeds the 512 KiB limit. Shorten the input and try again.');
    }
    const message = `HTTP ${response.status}${response.statusText ? `: ${response.statusText}` : ''}`;
    throw new Error(`${message}. The server did not return JSON. Restart franki and reload this page.`);
  }
  if (!response.ok) throw new Error(data?.error || `HTTP ${response.status}: ${response.statusText}`);
  if (!data || typeof data !== 'object' || Array.isArray(data)) {
    throw new Error('The server returned an unexpected response. Restart franki and reload this page.');
  }
  return data;
}
function timingView(timing) {
  if (!timing) return {summary:'Record a new request to measure response time.', rows:[]};
  const stages = timing.stages || {};
  const milestones = timing.milestones || {};
  const metadata = timing.metadata || {};
  const seconds = value => `${value.toFixed(2)} s`;
  const full = timing.origin === 'capture_end_received';
  let summary = typeof milestones.first_audio_ack === 'number'
    ? `${full ? 'Recording end received to first audio acknowledgement' : 'This attempt to first audio acknowledgement'}: ${seconds(milestones.first_audio_ack)}.`
    : 'Audio start has not been confirmed for this attempt. Showing measurements so far.';
  if (!full) summary += ' This attempt used an existing recording or transcript; a full recording-to-audio time is unavailable.';
  if (timing.origin === 'chat') summary = typeof milestones.response_ready === 'number'
    ? 'Message received to reply: ' + seconds(milestones.response_ready) + '.' : 'Chat request in progress.';
  if (metadata.whisper_cold_start) summary += ' First-use Whisper loading is included.';
  if (metadata.piper_cold_start) summary += ' First-use Piper loading is included.';
  if (Number.isInteger(metadata.history_turns)) {
    const count = metadata.history_turns;
    summary += ' Context includes ' + count + (count === 1 ? ' prior exchange.' : ' prior exchanges.');
  }
  summary += ' Substeps are included in their parent stages.';
  if (timing.origin !== 'chat') summary += ' Audio acknowledgement approximates playback start.';
  const labels = {
    transcription_queue:'Transcription queue wait', transcription:'Transcription',
    whisper_load:'Whisper loading (within transcription)', response_queue:'Response queue wait',
    conversation_context:'Conversation history and knowledge', mcp_connect:'Tool connections and discovery',
    answer_generation:'Answer generation, including tools',
    model_requests:'Model requests (within answer)', tool_calls:'Tool calls (within answer)',
    speech_queue:'Speech queue wait', speech_synthesis:'Speech synthesis',
    piper_load:'Piper loading (within synthesis)', audio_start:'Audio delivery to first acknowledgement',
    playback:'Playback, including speaking',
  };
  const rows = Object.entries(labels).filter(([name]) => stages[name]).map(([name, label]) => {
    const item = stages[name];
    const calls = name === 'model_requests' || name === 'tool_calls' ? ` (${item.calls})` : '';
    return [label + calls, seconds(item.seconds)];
  });
  return {summary, rows};
}

function toolOutcome(tool) {
  if (tool.decision === 'confirm') return 'confirmation requested';
  if (tool.decision === 'deny') return 'denied by policy';
  return tool.ok ? 'completed' : 'failed';
}

const levels = ['DEBUG', 'INFO', 'WARN', 'ERROR'];

// Each event stays on one physical line even if a transcript contains newlines,
// control characters, or text that looks like a second logger prefix.
function singleLine(value) {
  return String(value).replace(/[\r\n\t]/g, c => ({'\r':'\\r', '\n':'\\n', '\t':'\\t'})[c])
    .replace(/[\u0000-\u001f\u007f-\u009f\u2028\u2029\u202a-\u202e\u2066-\u2069]/g, '�');
}

// Date.parse drops sub-millisecond precision. Keep it for sorting, including
// when an audit event and a fast tool call share the same displayed timestamp.
function eventTime(value) {
  const fraction = /\.(\d{3})(\d+)/.exec(value);
  return Date.parse(value) + (fraction ? Number('0.' + fraction[2]) : 0);
}

function recordingId(name) {
  return name.replace(/^(atom|browser|chat)-/, '').replace(/\.(wav|json)$/, '');
}

function logTime(ms) {
  if (!Number.isFinite(ms)) return '---- -- -- --:--:--.---';
  const date = new Date(ms);
  return new Date(ms - date.getTimezoneOffset() * 60000).toISOString().slice(0, 23).replace('T', ' ');
}

function confirmationOutcome(event) {
  if (event.confirmation === 'approved') return 'approved · ' + event.status;
  return ({
    requested:event.status === 'awaiting_display' ? 'confirmation requested in Chat' : 'confirmation requested · waiting for playback',
    remembered:'tool permission saved · allow',
    permission_save_failed:'could not save tool permission',
    waiting:'prompt finished · approval window opened',
    unclear:'reply unclear · asking again about the same action',
    resumed:'prompt repeated · original countdown continues',
    no_speech:'no speech detected · still waiting for a reply',
    cancelled:'cancelled · nothing ran',
    expired:'expired · nothing ran',
    changed:'target or permissions changed · nothing ran',
    playback_failed:'prompt playback failed · nothing ran',
  })[event.confirmation] || event.confirmation;
}

function usageSummary(usage) {
  return [
    'Model requests ' + usage.model_requests, 'tool attempts ' + usage.tool_attempts,
    usage.input_tokens + ' input and ' + usage.output_tokens + ' output tokens reported',
    usage.active_seconds + 's active', usage.reason
  ].join(' · ');
}

function elapsedLabel(seconds) {
  const whole = Math.max(0, Math.floor(seconds));
  return whole < 60 ? whole + 's' : Math.floor(whole / 60) + 'm ' + whole % 60 + 's';
}

// Current operations are snapshots, never replayed as new history on each poll.
function activityEntries(records) {
  const rows = [];
  for (const record of records) {
    const id = recordingId(record.recording);
    const active = record.timing?.active || [];
    for (const {component, label, seconds} of active) {
      if (component === 'response' && active.length > 1) continue;
      if (component === 'context' && active.some(item => item.component === 'agent')) continue;
      rows.push({source:'recording', id, logger:component, level:'INFO',
        call:['agent','tools','stt','speech'].includes(component),
        line:singleLine('[' + id.slice(0,8) + '] ' + label + ' · ' + elapsedLabel(seconds) + ' elapsed')});
    }
  }
  return rows;
}

function logEntries(records, events, pending = null, notices = []) {
  const entries = [];
  function add(time, level, source, id, logger, message, live = false, call = false) {
    const stamp = logTime(time);
    const context = ' --- [' + singleLine(id || 'host').slice(0, 8).padEnd(8) + '] ';
    const component = ('franki.' + logger).padEnd(15);
    const body = singleLine(message);
    const parts = [stamp, ' ' + level.padStart(5), context, component, ' : ' + body];
    entries.push({time, level, source, id, logger, live, call, parts, line:parts.join('')});
  }
  for (const record of records) {
    const {recording, transcription:stt, response:reply, speech, timing} = record;
    const id = recordingId(recording);
    if (!record.captured_at && !timing) continue;
    const start = eventTime(timing?.started_at);
    if (record.capturing) {
      add(start, 'INFO', 'recording', id, 'receiver', 'Recording started');
      for (const event of timing.events || []) {
        add(start + event.elapsed * 1000, event.level, 'recording', id, event.component, event.message, false, event.call);
      }
      continue;
    }
    const capture = timing?.origin === 'capture_end_received' && Number.isFinite(start)
      ? start : eventTime(record.captured_at);
    const timeline = timing?.events || [];
    const has = component => timeline.some(event => event.component === component);
    const marks = timing?.milestones || {};
    const meta = timing?.metadata || {};
    const at = (key, fallback) => Number.isFinite(start) && Number.isFinite(marks[key])
      ? start + marks[key] * 1000 : fallback;
    const transcribed = at('transcription_ready', capture);
    const lastEvent = Number.isFinite(start) ? start + (timeline.at(-1)?.elapsed || 0) * 1000 : capture;
    const answered = at('response_ready', Math.max(transcribed, lastEvent));
    const played = at('playback_finished', at('speech_finished', at('first_audio_ack', at('speech_ready', answered))));
    const log = (time, level, logger, message) => add(time, level, 'recording', id, logger, message);
    const duration = Number.isFinite(meta.recording_seconds) ? ' duration=' + meta.recording_seconds.toFixed(2) + 's' : '';
    if (recording.startsWith('chat-')) {
      log(capture, 'INFO', 'chat', stt?.text || 'Message removed');
    } else {
      log(capture, 'INFO', 'receiver', (record.audio_available === false ? 'Audio removed ' : 'Captured ') + recording + duration);
      if (timing?.origin && timing.origin !== 'capture_end_received') {
        log(Number.isFinite(start) ? start : capture, 'INFO', 'worker', 'Resumed from ' + timing.origin);
      }
      if (stt?.status && !(['pending','transcribing'].includes(stt.status) && has('stt'))) {
        const level = stt.status === 'error' ? 'ERROR' : stt.status === 'no_speech' ? 'WARN' : 'INFO';
        log(transcribed, level, 'stt', [stt.status, stt.text, stt.error].filter(Boolean).join('  '));
      }
    }
    const ready = at('context_ready', answered);
    if (meta.feature_flags) {
      const enabled = Object.keys(meta.feature_flags).filter(key => meta.feature_flags[key]);
      log(ready, 'INFO', 'capability', 'Feature flags · ' + (enabled.join(', ') || 'all off') +
        (meta.routing_version ? ' · build ' + meta.routing_version : ''));
    }
    if (reply?.topic?.title) log(has('response') ? answered : ready, 'INFO', 'topic', reply.topic.title);
    if (timing?.truncated) log(start, 'WARN', 'timing', 'Earlier events omitted by an older host');
    for (const event of timeline) {
      add(start + event.elapsed * 1000, event.level, 'recording', id, event.component, event.message, false, event.call);
    }
    const usage = meta.resources;
    if (usage && usage.reason !== 'running') log(answered, 'INFO', 'agent', usageSummary(usage));
    const selection = meta.context;
    if (selection) {
      if (selection.session === 'private') {
        log(ready, 'INFO', 'context', 'Memory sharing off · no prior context sent');
      } else {
        const count = n => n.toLocaleString('en-US');
        const duration = seconds => seconds % 3600 === 0
          ? count(seconds / 3600) + ' h' : count(seconds / 60) + ' min';
        const action = {continue:'Continued', resume:'Resumed', new:'New', retry:'Retried'}[selection.session];
        const channel = selection.voice_seconds ? 'voice conversation' : 'chat';
        const parts = [
          action ? action + ' ' + channel + ' ' + selection.conversation : 'Conversation history',
          selection.recent + ' recent',
          selection.actions + (selection.actions === 1 ? ' completed tool' : ' completed tools'),
          selection.memories.length + (selection.memories.length === 1 ? ' knowledge match' : ' knowledge matches'),
          '≈' + count(selection.tokens) + ' / ' + count(selection.budget) + ' history tokens',
        ];
        if (selection.summary) parts.push('summary included');
        if (selection.semantic) parts.push('semantic search ' + selection.semantic + ' · retrieval ' + selection.retrieval_ms + ' ms');
        if (selection.trimmed) parts.push('oldest exchanges omitted');
        if (selection.summarized_changes) parts.push(selection.summarized_changes + ' earlier file changes summarized');
        if (selection.voice_seconds) parts.push('new voice thread after ' + duration(selection.voice_seconds) + ' idle');
        if (selection.archive_seconds) parts.push('archive after ' + duration(selection.archive_seconds) + ' idle');
        log(ready, 'INFO', 'context', parts.join(' · '));
        if (selection.recordings.length) log(ready, 'DEBUG', 'context',
          'Latest included recording IDs, newest first  ' + selection.recordings.join(' '));
        if (selection.memories.length) log(ready, 'DEBUG', 'context',
          'Retrieved knowledge IDs  ' + selection.memories.join(' '));
        if (selection.recall_error) log(ready, 'WARN', 'context',
          'Knowledge lookup unavailable. Used conversation history only.');
      }
    }
    // Older attempts stored only the final trace. Never date those calls as
    // if their execution time were known, or replay a new trace at reply time.
    if (!has('tools') && reply?.status === 'completed' && reply.tools_used?.length === 0) {
      log(answered, 'INFO', 'tools', 'No tool calls recorded for this reply');
    }
    for (const tool of has('tools') ? [] : reply?.tools_used || []) {
      const level = tool.decision === 'deny' ? 'WARN' : tool.ok || tool.decision === 'confirm' ? 'INFO' : 'ERROR';
      log(answered, level, 'tools', 'Reply summary · call time unavailable · ' + tool.server + '.' + tool.tool + '  ' + toolOutcome(tool));
    }
    if (!has('mcp')) {
      for (const error of reply?.tool_errors || []) log(answered, 'ERROR', 'mcp', 'Reply summary · ' + error);
    }
    const generating = (has('response') && ['pending','generating'].includes(reply?.status)) ||
      (reply?.status === 'not_configured' && timing?.status === 'response_queued');
    if (!generating && reply?.status && reply.status !== 'no_speech' && reply.confirmation !== 'requested' &&
        (reply.status !== 'not_configured' || stt?.status === 'completed')) {
      const level = reply.status === 'error' ? 'ERROR' : reply.status === 'not_configured' ? 'WARN' : 'INFO';
      log(answered, level, 'response', [reply.status, reply.model, reply.text, reply.error].filter(Boolean).join('  '));
    }
    if (has('speech') && Number.isFinite(marks.first_audio_ack)) {
      log(at('first_audio_ack'), 'INFO', 'speech', (recording.startsWith('browser-') ? 'Browser' : 'Echo') + ' acknowledged first audio');
    }
    const speaking = has('speech') && ['synthesizing','speaking'].includes(speech?.status);
    // A retry reuses the recording. Its old speech file may still be on disk.
    const stalePlayback = timing?.origin === 'response_enqueued' && !has('speech') &&
      !Number.isFinite(marks.speech_finished) && !Number.isFinite(marks.speech_ready);
    if (!stalePlayback && !speaking && speech?.status && speech.status !== 'idle') {
      const level = speech.status === 'error' ? 'ERROR' : speech.error || ['offline','superseded','needs_firmware'].includes(speech.status) ? 'WARN' : 'INFO';
      const ack = Number.isFinite(marks.first_audio_ack) ? 'firstAudio=' + Math.round(marks.first_audio_ack * 1000) + 'ms' : '';
      const playback = timing?.stages?.playback?.seconds;
      log(played, level, 'speech', [speech.status, ack, Number.isFinite(playback) && 'playback=' + Math.round(playback*1000) + 'ms', speech.error].filter(Boolean).join('  '));
    }
    if (timing) {
      const view = timingView(timing);
      log(Math.max(lastEvent, played), 'DEBUG', 'timing', view.summary);
      for (const [label, value] of view.rows) log(Math.max(lastEvent, played), 'DEBUG', 'timing', label + ' = ' + value);
    }
  }
  for (const event of events) {
    const level = event.decision === 'deny' || ['expired','cancelled','changed','playback_failed','unclear','no_speech'].includes(event.confirmation) ? 'WARN'
      : ['failed','interrupted','full','result_too_large'].includes(event.status) ? 'ERROR' : 'INFO';
    if (event.confirmation) {
      const target = event.target ? '  target=' + event.target : '';
      add(eventTime(event.timestamp), level, 'security', event.session, 'confirm',
        event.category + '.' + event.operation + '  ' + confirmationOutcome(event) + target);
      continue;
    }
    const fields = ['decision','confirmation','status','target'].filter(k => event[k]).map(k => k + '=' + event[k]);
    const detailOnly = event.decision === 'confirm' && event.status === 'pending';
    add(eventTime(event.timestamp), detailOnly ? 'DEBUG' : level, 'security', event.session, 'audit',
      [event.category + '.' + event.operation, ...fields].join(' '));
  }
  for (const note of notices) add(note.time, note.level, 'recording', note.id, 'ui', note.text);
  // Keep the active proposal at its actual phase time, even while later work runs.
  if (pending) {
    const id = recordingId(pending.recording);
    const device = pending.recording.startsWith('chat-') ? 'Chat in the original tab'
      : pending.recording.startsWith('browser-') ? 'the same browser tab' : 'the Echo';
    const state = pending.seconds_left === null
      ? pending.recording.startsWith('chat-') ? 'Sending approval to Chat' : 'Wait for ' + device + ' to finish speaking'
      : 'Awaiting confirmation · ' + pending.seconds_left + ' seconds left · Reply on ' + device;
    add(eventTime(pending.timestamp), 'INFO', 'recording', id, 'confirm',
      [state, pending.tool, pending.prompt, pending.detail].filter(Boolean).join('  '), true);
  }
  return entries.sort((a,b) => (a.time || 0) - (b.time || 0));
}

function filterEntries(entries, source, level, search, request = '') {
  const query = search.trim().toLowerCase();
  return entries.filter(entry =>
    (!request || (entry.source === 'recording' && entry.id === request)) &&
    (source === 'all' || entry.source === source || (source === 'confirmation' && entry.logger === 'confirm') ||
      (source === 'calls' && (entry.call || entry.logger === 'tools' ||
        (entry.logger === 'agent' && /model request \d+/i.test(entry.line)))) ||
      (source === 'tools' && ['tools','mcp','capability','inspection','skill'].includes(entry.logger)) ||
      (source === 'agent' && ['agent', 'audio', 'verify', 'capability', 'skill', 'inspection'].includes(entry.logger)) ||
      (source === 'context' && ['topic', 'context'].includes(entry.logger))) &&
    levels.indexOf(entry.level) >= levels.indexOf(level) &&
    (!query || entry.line.toLowerCase().includes(query)));
}

function setupConfigNavigation() {
  const configMenu = field('config-section');
  const configLinks = document.querySelectorAll('.config-links button');
  function showConfigSection(id) {
    configMenu.value = id;
    for (const button of configLinks) {
      const panel = field(button.getAttribute('aria-controls'));
      panel.hidden = panel.id !== id;
      if (panel.hidden) button.removeAttribute('aria-current');
      else button.setAttribute('aria-current', 'true');
    }
    field('response-settings').hidden = !['config-model', 'config-privacy'].includes(id);
    const layout = configMenu.closest('.config-layout');
    if (layout.getBoundingClientRect().top < 0) layout.scrollIntoView();
  }
  for (const button of configLinks) {
    const id = button.getAttribute('aria-controls');
    configMenu.add(new Option(button.textContent, id));
    button.onclick = () => showConfigSection(id);
  }
  configMenu.onchange = () => showConfigSection(configMenu.value);
  field('config-model').addEventListener('invalid', () => {
    if (field('config-model').hidden) showConfigSection('config-model');
  }, true);
}

function selectTab(selected) {
  if (selected.id === 'tab-debug') {
    if (following) loadDebugLog(0);
    requestAnimationFrame(fitLog);
  } else clearLiveProposal();
  if (selected.id === 'tab-chat') chat.refresh();
  if (selected.id === 'tab-memory') loadMemory();
  else if (!field('panel-memory').hidden) {
    ++memoryVersion;
    field('memory-search').reset();
    field('memory-results').replaceChildren();
    field('memory-status').textContent = '';
    field('memory-previous').onclick = field('memory-next').onclick = null;
  }
  if (selected.id !== 'tab-echo') {
    if (key.dataset.saved) key.value = '';
    delete key.dataset.saved;
    key.type = 'password';
    field('reveal').textContent = 'Show key';
  }
  document.querySelectorAll('[role="tab"]').forEach(tab => {
    const active = tab === selected;
    tab.setAttribute('aria-selected', String(active));
    tab.tabIndex = active ? 0 : -1;
    field(tab.getAttribute('aria-controls')).hidden = !active;
  });
  if (selected.id === 'tab-images') images.refresh();
  if (selected.id === 'tab-tasks') tasks.refresh();
  if (selected.id === 'tab-skills') skills.refresh();
}

let session;
let latestRecording;
let historyOffset = 0;
let nextOffset = null;
let expiration;
async function api(path, options = {}) {
  const response = await fetch(path, {
    ...options, redirect:'error', cache:'no-store',
    headers:{...options.headers, 'X-franki-Session':session.session, 'X-franki-CSRF':session.csrf},
  });
  if (response.status === 401) lockPage();
  return response;
}
function lockPage() {
  tasks.close();
  chat.close();
  talk.close();
  field('host-actions').hidden = field('console').hidden = true;
  window.location.reload();
}
const area = field('debug-log');
let savedRetention;
let entries = [];
let activity = [];
let following = true;
let retryAvailable = false;
let logVersion = 0;
let loadingPage = false;
let copyText = '';
const notices = [];

function notice(message, level = 'INFO') {
  const id = latestRecording && recordingId(latestRecording);
  notices.push({time:Date.now(), level, text:message, id});
  if (notices.length > 20) notices.shift();
  loadDebugLog(0, true);
}

function fitLog() {
  if (following) area.scrollTop = area.scrollHeight;
}

function clearLiveProposal() {
  if (!entries.some(item => item.live)) return;
  const top = area.scrollTop;
  entries = entries.filter(item => !item.live);
  drawLog();
  if (!following) area.scrollTop = top;
}

function recentEventsOnly(source) {
  return source === 'security' || source === 'confirmation';
}

function selectLog() {
  area.focus();
  window.getSelection().selectAllChildren(area);
}

function requestOptions(records, offset) {
  const select = field('log-request');
  select.dataset.latest = records.length ? recordingId(records[0].recording) : '';
  const choices = [['', 'All requests']];
  if (!offset && records.length) choices.push(['latest', 'Latest request']);
  for (const record of records) {
    const id = recordingId(record.recording);
    const time = logTime(eventTime(record.captured_at || record.timing?.started_at)).slice(11,19);
    const text = singleLine(record.capturing ? 'Recording…' : record.transcription?.text || record.transcription?.status || '');
    choices.push([id, [time, id.slice(0,8), text.slice(0,60)].filter(Boolean).join(' · ')]);
  }
  // Do not close an open menu on each poll.
  if (select.options.length === choices.length && choices.every(([id, label], i) =>
    select.options[i].value === id && select.options[i].label === label)) return;
  const selected = select.value;
  select.replaceChildren(...choices.map(([id, label]) => new Option(label, id)));
  select.value = choices.some(([id]) => id === selected) ? selected : '';
}

function drawLog(reposition = false) {
  const source = field('log-source').value;
  const select = field('log-request');
  select.disabled = recentEventsOnly(source);
  const request = select.disabled ? '' : select.value === 'latest' ? select.dataset.latest : select.value;
  const matches = rows => filterEntries(rows, source, field('log-level').value, field('log-search').value, request);
  const visible = matches(entries);
  const progress = field('log-activity');
  progress.textContent = following ? matches(activity).map(row => row.line).join('\n') : '';
  copyText = visible.filter(item => !item.live).map(item => item.line).join('\n');
  const text = visible.map(item => item.line).join('\n');
  const previous = area.textContent;
  if (text !== previous) {
    const spans = document.createDocumentFragment();
    const append = previous && text.startsWith(previous + '\n');
    const first = append ? previous.split('\n').length : 0;
    for (let index = first; index < visible.length; index++) {
      const item = visible[index];
      if (index) spans.append('\n');
      const names = ['stamp', item.level, 'context', 'component ' + item.logger, item.live ? 'message waiting' : 'message'];
      item.parts.forEach((part, column) => {
        const span = document.createElement('span');
        span.className = names[column];
        span.textContent = part;
        spans.append(span);
      });
    }
    if (append) area.append(spans);
    else area.replaceChildren(spans);
    area.scrollLeft = 0;
    reposition = true;
  }
  area.dataset.placeholder = entries.length ? 'No lines match these filters.' : 'No events on this page.';
  field('copy-log').disabled = !copyText;
  field('older').disabled = recentEventsOnly(source) || nextOffset === null;
  field('newer').disabled = recentEventsOnly(source) || !historyOffset;
  const page = source === 'security' ? 'Recent security events' :
    source === 'confirmation' ? 'Recent confirmations' : 'Page ' + (historyOffset / 20 + 1);
  field('debug-log-status').textContent = page + ' · ' + visible.length + (visible.length === 1 ? ' line' : ' lines');
  if (reposition) {
    area.scrollTop = following ? area.scrollHeight : 0;
  }
}

function follow(active) {
  following = active;
  const button = field('follow');
  button.setAttribute('aria-pressed', String(active));
  button.textContent = active ? 'Live' : 'Paused';
  if (!active) field('log-activity').textContent = '';
  button.title = active ? 'Pause automatic updates' : 'Return to the latest events and resume updates';
  field('retry').disabled = !active || !retryAvailable;
}

function renderSecurity(data) {
  if (!savedRetention) {
    savedRetention = data.retention;
    for (const [key, value] of Object.entries(data.retention)) field('keep-' + key).value = value;
    field('save-retention').disabled = false;
  }
  const state = field('security-status');
  state.classList.toggle('log-error', !data.audit_available);
  state.textContent = [
    data.audit_available ? 'Audit active' : 'Audit unavailable. Tool calls blocked',
    data.computer_enabled ? 'Computer enabled' : 'Computer disabled',
    data.echo_tls ? (data.echo_tls.version ? 'Echo encrypted · ' + data.echo_tls.version : 'Echo TLS required') : 'Echo audio unencrypted',
  ].join(' · ');
  field('echo-transport').textContent = data.echo_tls
    ? (data.echo_tls.version ? 'Connected over ' + data.echo_tls.version : 'Waiting for a secure connection') +
      ' · Server certificate expires ' + new Date(data.echo_tls.expires).toLocaleDateString()
    : 'Legacy receiver. Audio is unencrypted until the host and Echo are both upgraded.';
  field('echo-ca').textContent = data.echo_tls ? 'Echo CA SHA-256 · ' + data.echo_tls.ca_sha256 : '';
  const queues = Object.entries(data.queues).map(([name, count]) => name + ' ' + count + '/8');
  field('queue-status').textContent = [
    (data.used_bytes / 1048576).toFixed(1) + ' / ' + data.retention.storage_mib + ' MiB',
    ...queues
  ].join(' · ');
}

let memoryVersion = 0;
let memoryView = 'search';

function memoryLine(tag, text, className = '') {
  const node = document.createElement(tag);
  node.className = className;
  node.textContent = text;
  return node;
}

function memoryEntry(match) {
  const details = document.createElement('details');
  const summary = document.createElement('summary');
  const kind = {note:'Knowledge · ' + match.status, thread:'Conversation · ' + match.state, summary:'Summary'}[match.kind] || 'Exchange';
  const when = stamp => new Date(stamp * 1000).toLocaleString();
  summary.append(
    memoryLine('span', match.topic, 'memory-title'),
    memoryLine('span', kind + ' · ' + when(match.created_at) + (match.id ? ' · ' + match.id.slice(0,8) : ''), 'memory-meta'),
    memoryLine('span', match.excerpt, 'memory-excerpt')
  );
  const body = document.createElement('div');
  details.append(summary, body);
  async function showEntry(id, focus = false) {
    const pending = memoryLine('p', 'Loading entry…', 'hint');
    body.replaceChildren(pending);
    try {
      const thread = match.kind === 'thread' && id === match.id;
      const entry = await policyRequest(thread ? '/memory/thread' : '/memory/read', {id});
      if (!pending.isConnected) return;
      if (!entry.found) {
        pending.textContent = 'This entry is no longer available.';
        return;
      }
      body.replaceChildren();
      if (entry.id !== match.id) {
        const back = memoryLine('button', '← Back to match', 'memory-jump');
        back.onclick = () => showEntry(match.id, true);
        body.append(back);
      }
      if (thread) {
        for (const key of ['summary','purpose','tasks','entities']) {
          if (entry[key]) body.append(memoryLine('p', key.toUpperCase() + ' · ' + entry[key], 'memory-text'));
        }
      }
      if (entry.classification) body.append(memoryLine('p',entry.classification + ' · ' + entry.status +
        ' · confirmed ' + when(entry.confirmed_at),'memory-meta'));
      const turns = thread ? entry.exchanges : [...(entry.before || []), entry, ...(entry.after || [])];
      for (const turn of turns) {
        const current = turn.id === entry.id;
        const block = document.createElement('div');
        block.className = current ? 'memory-turn selected' : 'memory-turn';
        const stamp = when(turn.created_at);
        if (current) {
          block.tabIndex = -1;
          block.append(memoryLine('div', kind + ' · ' + stamp, 'memory-meta'));
        } else {
          const jump = memoryLine('button', 'Open exchange · ' + stamp, 'memory-jump');
          jump.onclick = () => showEntry(turn.id, true);
          block.append(jump);
        }
        block.append(memoryLine('div', turn.content + (turn.truncated ? '…' : ''), 'memory-text'));
        if (turn.activity) block.append(memoryLine('p',turn.activity,'memory-meta'));
        body.append(block);
      }
      for (const source of entry.sources || []) {
        const jump = memoryLine('button','Source · ' + when(source.created_at) + ' · ' + source.content,'memory-jump');
        jump.onclick = () => showEntry(source.id,true);
        body.append(jump);
      }
      if (focus) (body.querySelector('.selected') || summary).focus();
    } catch (error) { pending.textContent = error.message; }
  }
  details.ontoggle = () => {
    if (details.open) return showEntry(match.id);
    body.replaceChildren();
  };
  return details;
}

async function loadMemory(offset = 0, filters = null) {
  const version = ++memoryVersion;
  const results = field('memory-results');
  const status = field('memory-status');
  const previous = field('memory-previous');
  const next = field('memory-next');
  const search = filters || (memoryView === 'knowledge' ? {kind:'note'} : memoryView === 'conversations' ? {} : {
    query:field('memory-query').value.trim(),
    kind:field('memory-kind').value || null,
    day:field('memory-day').value || null,
    mode:field('memory-mode').value || 'keyword',
  });
  previous.disabled = next.disabled = true;
  results.replaceChildren();
  status.textContent = 'Searching…';
  try {
    const page = await policyRequest(memoryView === 'conversations' ? '/memory/conversations' : '/memory/search', {...search, offset});
    if (version !== memoryVersion) return;
    results.replaceChildren(...page.matches.map(memoryEntry));
    const filtered = search.query || search.day || search.kind;
    if (!page.matches.length) {
      status.textContent = filtered ? 'No matches. Try a broader search.' : 'No entries yet.';
    } else if (page.matches.length === 1 && !offset) {
      status.textContent = filtered ? '1 match' : '1 recent entry';
    } else {
      const range = (offset + 1) + '–' + (offset + page.matches.length);
      status.textContent = (filtered ? 'Matches ' : 'Recent entries ') + range;
    }
    if (page.fallback) status.textContent += " · Semantic search unavailable, showing keyword results.";
    previous.disabled = page.previous_offset === null;
    next.disabled = page.next_offset === null;
    previous.onclick = () => loadMemory(page.previous_offset, search);
    next.onclick = () => loadMemory(page.next_offset, search);
  } catch (error) {
    if (version === memoryVersion) status.textContent = error.message;
  }
}

async function loadDebugLog(offset, manual = false) {
  // A routine status poll must not supersede a user paging through history.
  if (loadingPage && !manual) return;
  loadingPage = manual;
  const version = ++logVersion;
  const needsPage = following || manual;
  try {
    const [page, security] = await Promise.all([
      needsPage && api('/debug-log?limit=20&offset=' + offset).then(readJson),
      api('/security').then(readJson),
    ]);
    if (version !== logVersion) return;
    renderSecurity(security);
    if (!page || (!manual && !following)) return;
    historyOffset = offset;
    nextOffset = page.next_offset;
    const pending = !offset && !field('panel-debug').hidden ? page.confirmation : null;
    const records = [...page.recordings];
    if (page.capture) records.unshift(page.capture);
    requestOptions(records, offset);
    activity = activityEntries(records);
    entries = logEntries(records, offset ? [] : security.events, pending, offset ? [] : notices);
    field('log-checked').textContent = 'Checked ' + logTime(Date.now()).slice(11,19);
    drawLog(manual);
  } catch (error) {
    if (version === logVersion) {
      clearLiveProposal();
      activity = [];
      field('log-activity').textContent = '';
      field('debug-log-status').textContent = 'Refresh failed. ' + error.message;
    }
  } finally {
    if (version === logVersion) loadingPage = false;
  }
}

function buttonHint(data) {
  if (!data.connected) return '';
  return data.tap_to_talk
    ? 'Tap and release the front button. Speak when the light turns red. Pause for about 2½ seconds or tap again to send. You can also hold the button and release to send.'
    : 'Hold the front button while speaking and release to send. Update the Echo firmware to enable tap to talk.';
}

async function refresh() {
  try {
    const proposal = chat.proposal;
    const data = await readJson(await api('/settings'));
    syncSettings(data.settings_revisions);
    talk.update(data);
    tasks.update(data.tasks);
    if (proposal === chat.proposal) chat.update(data.confirmation);
    field('active-conversation').textContent = data.conversation ?
      'Active · ' + data.conversation.title + ' · archives ' + new Date(data.conversation.expires_at*1000).toLocaleString() :
      'No active conversation';
    if (!field('panel-franki').hidden && !field('config-semantic').hidden) {
      try { renderIndex((await readJson(await api('/memory/settings'))).index); }
      catch { field('index-status').textContent = 'Unable to load index status.'; }
    }
    latestRecording = data.last_recording;
    retryAvailable = latestRecording && !data.confirmation && data.transcription?.status === 'completed' &&
      !['pending','generating'].includes(data.response?.status);
    field('retry').disabled = !following || !retryAvailable;
    if (!data.confirmation) clearLiveProposal();
    status.classList.toggle('connected', data.connected);
    status.textContent = data.connected ? 'ATOM Echo connected' : 'Waiting for ATOM Echo';
    field('echo-button').textContent = buttonHint(data);
    if (!field('panel-debug').hidden || !savedRetention) await loadDebugLog(historyOffset);
    else if (!field('panel-echo').hidden) renderSecurity(await readJson(await api('/security')));
  } catch (error) {
    clearLiveProposal();
    status.classList.remove('connected');
    status.textContent = 'Receiver unavailable';
    activity = [];
    field('log-activity').textContent = '';
    field('echo-button').textContent = '';
    field('debug-log-status').textContent = error.message;
  }
}

// Only refresh groups changed by franki. Preserve drafts, including blank credential controls.
document.addEventListener('input', event => {
  const form = event.target.form;
  if (form && field('panel-franki').contains(form)) drafts.add(form.id);
});
let revisions;
function syncSettings(next = {}) {
  const previous = revisions;
  revisions = next;
  if (!previous) return;
  const changed = (...keys) => keys.some(key => previous[key] !== next[key]);
  if (changed('working_sounds')) loadSounds();
  if (changed('recording')) loadRecordingSettings();
  if (changed('response', 'privacy')) loadResponseSettings();
  if (changed('semantic', 'conversation')) loadMemorySettings();
  if (changed('mcp_servers', 'web_search', 'computer', 'permissions')) loadMcpSettings();
  if (changed('feature_flags') && !drafts.has('feature-flags')) manageFlags();
  if (changed('retention') && !drafts.has('retention')) savedRetention = null;
}

const openaiModelOptions = field('model').innerHTML;
let modelLoadVersion = 0;

function clearInstalledModels(message = 'Choose an installed model') {
  const option = document.createElement('option');
  option.value = '';
  option.textContent = message;
  field('model').replaceChildren(option);
}

async function loadInstalledModels(selected = field('model').value) {
  const version = ++modelLoadVersion;
  const button = field('load-models');
  const url = field('ollama-url').value;
  button.disabled = true;
  clearInstalledModels('Loading installed models…');
  try {
    const query = new URLSearchParams({provider:'ollama', ollama_url:url});
    const data = await readJson(await api(`/models?${query}`));
    if (version !== modelLoadVersion || field('provider').value !== 'ollama') return;
    clearInstalledModels(data.models.length ? 'Choose an installed model' : 'No installed models found');
    field('model').append(...data.models.map(name => {
      const option = document.createElement('option');
      option.value = name;
      option.textContent = name;
      return option;
    }));
    field('model').value = data.models.includes(selected) ? selected : '';
    responseSettingsStatus.textContent = data.models.length ? 'Installed models loaded. Choose one from the dropdown.' : 'No models found on this Ollama server.';
  } catch (error) {
    if (version !== modelLoadVersion || field('provider').value !== 'ollama') return;
    clearInstalledModels('Could not load installed models');
    responseSettingsStatus.textContent = error.message;
  } finally {
    if (version === modelLoadVersion) button.disabled = false;
  }
}

key.oninput = () => { delete key.dataset.saved; };
field('generate-key').onclick = () => {
  delete key.dataset.saved;
  const bytes = crypto.getRandomValues(new Uint8Array(32));
  key.value = Array.from(bytes, byte => byte.toString(16).padStart(2, '0')).join('');
  key.type = 'password';
  field('reveal').textContent = 'Show key';
  field('pairing-status').textContent = 'New key generated. Save it to replace the current key.';
};
document.querySelector('#reveal').onclick = async () => {
  if (key.type === 'password' && !key.value) {
    try {
      const data = await policyRequest('/reveal-key', {});
      key.value = data.device_token;
      key.dataset.saved = 'true';
    } catch (error) {
      field('pairing-status').textContent = error.message;
      return;
    }
  } else if (key.type === 'text' && key.dataset.saved) {
    key.value = '';
    delete key.dataset.saved;
  }
  key.type = key.type === 'password' ? 'text' : 'password';
  document.querySelector('#reveal').textContent = key.type === 'password' ? 'Show key' : 'Hide key';
};
document.querySelector('#settings').onsubmit = async event => {
  event.preventDefault();
  try {
    const response = await api('/settings', {method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify({device_token:key.value})});
    if (response.ok) {
      key.value = '';
      key.type = 'password';
      field('reveal').textContent = 'Show key';
    }
    field('pairing-status').textContent = response.ok ? 'Pairing key saved. Update the Echo to match.' : await response.text();
  } catch { field('pairing-status').textContent = 'Could not save the pairing key.'; }
};

function showProvider() {
  const local = field('provider').value === 'ollama';
  field('ollama-fields').hidden = !local;
  field('ollama-url').disabled = !local;
  field('openai-fields').hidden = local;
  field('privacy-note').textContent = local
    ? 'Ollama receives the transcript and permitted context. Ollama cloud models may send these off-device.'
    : 'OpenAI receives the transcript and permitted context. Audio transcription stays local. API use is billed separately from ChatGPT.';
}

const recordingDuration = field('recording-duration');
const recordingUnit = field('recording-unit');
const recordingStatus = field('recording-status');
recordingUnit.onchange = () => { recordingDuration.max = 600 / Number(recordingUnit.value); };

async function loadRecordingSettings() {
  try {
    const {max_seconds} = await readJson(await api('/recording-settings'));
    if (drafts.has('recording-settings')) return;
    recordingUnit.value = max_seconds % 60 === 0 ? '60' : '1';
    recordingUnit.onchange();
    recordingDuration.value = max_seconds / Number(recordingUnit.value);
    field('save-recording').disabled = false;
  } catch (error) { recordingStatus.textContent = error.message; }
}

field('recording-settings').onsubmit = async event => {
  event.preventDefault();
  try {
    const seconds = Number(recordingDuration.value) * Number(recordingUnit.value);
    await policyRequest('/recording-settings', {max_seconds:seconds});
    drafts.delete('recording-settings');
    recordingStatus.textContent = 'Limit saved. It applies to the next recording.';
  } catch (error) { recordingStatus.textContent = error.message; }
};

const soundStatus = field('sound-status');
const soundForm = field('working-sounds');
const volumeLabel = () => { field('sound-percent').textContent = field('sound-volume').value + '%'; };
function soundValues() {
  return {enabled: field('sound-enabled').checked, volume: Number(field('sound-volume').value),
    delay: Number(field('sound-delay').value), frequency: field('sound-frequency').value};
}
async function loadSounds() {
  try {
    const data = await readJson(await api('/working-sounds'));
    if (drafts.has('working-sounds')) return;
    field('sound-enabled').checked = data.enabled;
    field('sound-volume').value = data.volume;
    field('sound-delay').value = data.delay;
    field('sound-frequency').value = data.frequency;
    volumeLabel();
    field('sound-controls').disabled = false;
    soundStatus.textContent = data.supported ? 'Changes save automatically.' :
      'Preview in this browser, or connect a compatible Echo to preview on the device.';
  } catch (error) { soundStatus.textContent = error.message; }
}
field('sound-volume').oninput = volumeLabel;
soundForm.onsubmit = event => event.preventDefault();
let soundWrites = Promise.resolve();
soundForm.onchange = () => {
  if (!soundForm.reportValidity()) return;
  const values = soundValues();
  soundWrites = soundWrites.then(async () => {
    try {
      await policyRequest('/working-sounds', values);
      if (JSON.stringify(soundValues()) === JSON.stringify(values)) drafts.delete('working-sounds');
      soundStatus.textContent = 'Working sounds saved.';
    } catch (error) { soundStatus.textContent = error.message; }
  });
};
field('preview-sound').onclick = async event => {
  if (!soundForm.reportValidity()) return;
  const button = event.currentTarget;
  button.disabled = true;
  try {
    await soundWrites;
    const result = await policyRequest('/working-sounds/preview', soundValues());
    soundStatus.textContent = 'Played ' + result.clip.replace('-', ' ') + ' on the Echo.';
  } catch (error) { soundStatus.textContent = error.message; }
  finally { button.disabled = false; }
};
field('preview-browser').onclick = async event => {
  if (!soundForm.reportValidity()) return;
  const button = event.currentTarget;
  button.disabled = true;
  try {
    const values = soundValues();
    soundStatus.textContent = 'Previewing in this browser…';
    const clip = await talk.preview(async () => {
      const response = await api('/working-sounds/preview-browser', {
        method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify(values)
      });
      if (!response.ok) await readJson(response);
      return {name:response.headers.get('X-franki-Clip'), audio:await response.arrayBuffer()};
    });
    soundStatus.textContent = clip ? 'Played ' + clip.replace('-', ' ') + ' in this browser.'
      : 'Browser preview interrupted.';
  } catch (error) { soundStatus.textContent = error.message; }
  finally { button.disabled = false; }
};

async function loadResponseSettings() {
  try {
    const response = await api('/response-settings');
    const data = await readJson(response);
    chat.configure(data);
    if (drafts.has('response-settings')) return;
    field('provider').value = data.provider;
    field('share-files').checked = data.share_files;
    field('share-commands').checked = data.share_commands;
    field('share-memory').checked = data.share_memory;
    field('save-response').disabled = false;
    field('ollama-url').value = data.ollama_url;
    field('character-prompt').value = data.character_prompt;
    field('key-status').textContent = data.api_key_set ? 'API key saved. Leave the field blank to keep it.' : 'No API key saved.';
    showProvider();
    if (data.provider === 'ollama') await loadInstalledModels(data.model);
    else {
      field('model').innerHTML = openaiModelOptions;
      field('model').value = data.model;
    }
  } catch (error) { responseSettingsStatus.textContent = `Could not load response settings. ${error.message}`; }
}

field('provider').onchange = () => {
  ++modelLoadVersion;
  field('load-models').disabled = false;
  showProvider();
  if (field('provider').value === 'openai') {
    field('model').innerHTML = openaiModelOptions;
    field('model').value = 'gpt-6.3-astra';
  } else {
    loadInstalledModels('');
  }
};

field('load-models').onclick = () => loadInstalledModels();

field('response-settings').onsubmit = async event => {
  event.preventDefault();
  const button = event.submitter;
  if (button) button.disabled = true;
  responseSettingsStatus.textContent = 'Saving…';
  try {
    const response = await api('/response-settings', {
      method:'POST', headers:{'Content-Type':'application/json'},
      body:JSON.stringify({provider:field('provider').value, model:field('model').value,
        ollama_url:field('ollama-url').disabled ? undefined : field('ollama-url').value,
        api_key:field('api-key').value,
        share_files:field('share-files').checked, share_commands:field('share-commands').checked,
        share_memory:field('share-memory').checked, clear_api_key:field('clear-api-key').checked, character_prompt:field('character-prompt').value})
    });
    const data = await readJson(response);
    drafts.delete('response-settings');
    field('api-key').value = '';
    field('clear-api-key').checked = false;
    field('key-status').textContent = data.api_key_set ? 'API key saved. Leave the field blank to keep it.' : 'No API key saved.';
    chat.configure(data);
    responseSettingsStatus.textContent = data.ready ? 'Saved for new requests.' : 'Saved. Enter an API key to enable OpenAI replies.';
    refresh();
  } catch (error) { responseSettingsStatus.textContent = error.message; }
  finally { if (button) button.disabled = false; }
};

async function policyRequest(url, body) {
  return readJson(await api(url, {
    method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify(body)
  }));
}

const computerSwitch = field('computer-enabled');
const strictApprovals = field('strict-computer-approvals');
for (const [control, key] of [[computerSwitch, 'computer_enabled'], [strictApprovals, 'strict_computer_approvals']]) {
  control.onchange = async () => {
    control.disabled = true;
    try {
      const data = await policyRequest('/tool-policy', {[key]:control.checked});
      control.checked = data[key];
      const label = control === computerSwitch ? 'Computer tools' : 'Strict approvals';
      field('computer-status').textContent = label + (control.checked ? ' enabled.' : ' disabled.');
    } catch (error) {
      control.checked = !control.checked;
      field('computer-status').textContent = error.message;
    } finally { control.disabled = false; }
  };
}

async function reviewTools(row) {
  const identity = {server:row.querySelector('[data-field="name"]').value,
                    url:row.querySelector('[data-field="url"]').value};
  const panel = row.querySelector('[data-field="permissions"]');
  panel.textContent = 'Loading tools…';
  try {
    const data = await policyRequest('/tool-catalog', identity);
    const status = document.createElement('p');
    status.setAttribute('role', 'status');
    status.textContent = 'Confirm asks before each call. You can choose Always allow at the prompt to change that tool to Allow. Servers may also request approval.';
    const save = document.createElement('button');
    save.type = 'button';
    save.textContent = 'Save permissions';
    panel.replaceChildren(save, status);
    const controls = new Map();
    for (const tool of data.tools) {
      const label = document.createElement('label');
      label.textContent = tool.name;
      const select = document.createElement('select');
      select.add(new Option('Deny', 'deny'));
      select.add(new Option('Confirm', 'confirm'));
      select.add(new Option('Allow', 'allow'));
      select.value = tool.permission;
      controls.set(tool.name, select);
      const detail = document.createElement('small');
      detail.textContent = tool.description;
      label.append(select, detail);
      panel.append(label);
    }
    save.onclick = async () => {
      save.disabled = true;
      try {
        const permissions = Object.fromEntries([...controls].map(([name, select]) => [name, select.value]));
        await policyRequest('/tool-policy', {...identity, permissions});
        const updated = await readJson(await api('/mcp-settings'));
        renderInventory(updated.servers);
        webServers = updated.servers;
        if (webEnabled.checked && webServer.value === identity.server) discoverWebTools();
        status.textContent = 'Permissions saved for ' + identity.server + '.';
      } catch (error) { status.textContent = error.message; }
      finally { save.disabled = false; }
    };
  } catch (error) { panel.textContent = error.message; }
}

function mcpHeaderValues(row) {
  const headers = Object.create(null);
  const names = new Set();
  for (const pair of row.querySelectorAll('.mcp-header')) {
    const name = pair.querySelector('[data-field="header-name"]').value;
    if (names.has(name.toLowerCase())) {
      throw new Error('Each HTTP header name must be unique, ignoring case.');
    }
    names.add(name.toLowerCase());
    headers[name] = pair.querySelector('[data-field="header-value"]').value;
  }
  return headers;
}

function addMcpServer(server = {}) {
  const row = document.createElement('fieldset');
  row.innerHTML = `<legend>MCP server</legend>
    <label>Server name<input data-field="name" required pattern="[A-Za-z][A-Za-z0-9_-]*" autocomplete="off"></label>
    <label>HTTP MCP endpoint<input data-field="url" type="url" required placeholder="http://127.0.0.1:8000/mcp"></label>
    <label>Bearer token<input data-field="token" type="password" autocomplete="off" placeholder="Optional; blank keeps the saved token"></label>
    <p data-field="token-status" class="hint"></p>
    <label class="checkbox"><input data-field="clear" type="checkbox"> Remove saved token</label>
    <div class="mcp-headers">
      <strong>Custom HTTP headers</strong>
      <p class="hint">For API keys, enter the header name the service requires, such as x-api-key. Leave a saved value blank to keep it.</p>
      <div data-field="headers"></div>
      <button data-field="add-header" type="button">Add header</button>
    </div>
    <button data-field="remove" type="button">Remove server</button>
    <button data-field="review" type="button">Review tools</button>
    <div data-field="permissions"></div>`;
  const name = row.querySelector('[data-field="name"]');
  const url = row.querySelector('[data-field="url"]');
  name.value = server.name || '';
  url.value = server.url || '';
  row.querySelector('[data-field="token-status"]').textContent = server.oauth_set
    ? 'OAuth connected. Removing the token or changing the name or URL disconnects this account.'
    : server.token_set ? 'Token saved. Re-enter the token if the name or URL changes.' : 'No token saved.';
  row.querySelector('[data-field="remove"]').onclick = () => { drafts.add('mcp-settings'); row.remove(); };
  const review = row.querySelector('[data-field="review"]');
  review.onclick = () => reviewTools(row);
  review.disabled = !server.name;
  const pairs = row.querySelector('[data-field="headers"]');
  function updateHeader(pair) {
    const key = pair.querySelector('[data-field="header-name"]');
    const value = pair.querySelector('[data-field="header-value"]');
    const saved = name.value === server.name && url.value === server.url &&
      key.value.toLowerCase() === pair.dataset.savedName;
    value.required = !saved;
    value.placeholder = saved ? 'Saved' : pair.dataset.savedName ? 'Re-enter value' : 'Enter value';
  }
  function changed() {
    drafts.add('mcp-settings');
    row.querySelector('[data-field="permissions"]').replaceChildren();
    review.disabled = true;
    for (const pair of pairs.children) updateHeader(pair);
  }
  function addHeader(savedName) {
    const pair = document.createElement('div');
    pair.className = 'mcp-header';
    pair.innerHTML = `<label>Header name<input data-field="header-name" required autocomplete="off" spellcheck="false" placeholder="x-api-key"></label>
      <label>Header value<input data-field="header-value" type="password" autocomplete="off"></label>
      <button type="button">Remove header</button>`;
    const key = pair.querySelector('[data-field="header-name"]');
    if (savedName) {
      key.value = savedName;
      pair.dataset.savedName = savedName.toLowerCase();
      updateHeader(pair);
    }
    pair.querySelector('button').onclick = () => {
      pair.remove();
      changed();
    };
    pairs.append(pair);
    if (!savedName) {
      changed();
      key.focus();
    }
  }
  for (const savedName of server.header_names || []) addHeader(savedName);
  row.querySelector('[data-field="add-header"]').onclick = () => addHeader();
  row.oninput = event => {
    if (event.target.matches('input')) changed();
  };
  field('mcp-servers').append(row);
}

function renderInventory(servers) {
  const grants = servers.flatMap(server => Object.entries(server.enabled).map(
    ([tool, permission]) => server.name + ' / ' + tool + ' (' + permission + ')'));
  field('inventory').textContent = grants.join(' · ') || 'No external tools enabled.';
}

const webEnabled = field('web-enabled');
const webServer = field('web-server');
const webStatus = field('web-status');
const webSearch = field('web-search');
const webRead = field('web-read');
let webServers = [];
let webDiscovery = 0;

function webIdentity() {
  const server = webServers.find(s => s.name === webServer.value);
  return {server:server?.name || '', url:server?.url || ''};
}

function webChoices(select, tools, role, saved) {
  select.replaceChildren(new Option(role === 'web_search' ? 'Choose a tool' : 'None', ''));
  for (const tool of tools.filter(t => t.web_roles.includes(role))) {
    const option = new Option(tool.name + ' (' + tool.permission + ')', tool.name);
    option.disabled = tool.permission === 'deny';
    select.add(option);
    if (tool.name === saved && !option.disabled) select.value = saved;
  }
}

function showWebOptions() {
  field('web-options').hidden = !webEnabled.checked;
  field('web-limit').disabled = !webEnabled.checked;
  field('web-discover').disabled = !webServer.value;
}

async function discoverWebTools() {
  const request = ++webDiscovery;
  const previous = [webSearch.value, webRead.value];
  webChoices(webSearch, [], 'web_search');
  webChoices(webRead, [], 'web_read');
  showWebOptions();
  if (!webServer.value) {
    webStatus.textContent = 'Choose a saved MCP server.';
    return;
  }
  webStatus.textContent = 'Checking compatible tools…';
  try {
    const {tools} = await policyRequest('/tool-catalog', webIdentity());
    if (request !== webDiscovery) return;
    webChoices(webSearch, tools, 'web_search', previous[0]);
    webChoices(webRead, tools, 'web_read', previous[1]);
    webStatus.textContent = webSearch.options.length === 1
      ? 'No compatible search tool found on this server.'
      : 'For disabled tools, use Review tools below, save permissions and refresh tools.';
  } catch (error) {
    if (request === webDiscovery) webStatus.textContent = error.message;
  }
}

function renderWebSettings(servers, config) {
  ++webDiscovery;
  webServers = servers;
  webEnabled.checked = config.enabled;
  webServer.replaceChildren(new Option('Choose a saved server', ''));
  for (const server of servers) webServer.add(new Option(server.name, server.name));
  webServer.value = config.server;
  const grants = servers.find(s => s.name === config.server)?.enabled || {};
  for (const [select, name] of [[webSearch, config.search], [webRead, config.read]]) {
    select.replaceChildren(new Option(name || 'None', name));
  }
  field('web-limit').value = config.limit;
  showWebOptions();
  webStatus.textContent = !config.enabled ? 'Off.' :
    !grants[config.search] || (config.read && !grants[config.read])
      ? 'A mapped tool lacks permission. Review tools below.'
      : 'Enabled for ' + config.server + '. Refresh tools to change the mapping.';
}

webEnabled.onchange = () => {
  showWebOptions();
  webStatus.textContent = 'Save to apply this change.';
  if (webEnabled.checked && webServer.value) discoverWebTools();
  else ++webDiscovery;
};
webServer.onchange = () => {
  webSearch.value = webRead.value = '';
  discoverWebTools();
};
field('web-discover').onclick = discoverWebTools;
field('web-settings').onsubmit = async event => {
  event.preventDefault();
  if (webEnabled.checked && (!webServer.value || !webSearch.value)) {
    webStatus.textContent = 'Choose a server and a permitted search tool.';
    return;
  }
  field('web-save').disabled = true;
  webStatus.textContent = 'Saving…';
  try {
    const config = await policyRequest('/web-settings', {
      ...webIdentity(), enabled:webEnabled.checked, search:webSearch.value,
      read:webRead.value, limit:field('web-limit').valueAsNumber || 5
    });
    drafts.delete('web-settings');
    renderWebSettings(webServers, config);
  } catch (error) { webStatus.textContent = error.message; }
  finally { field('web-save').disabled = false; }
};

async function loadMcpSettings() {
  try {
    const data = await readJson(await api('/mcp-settings'));
    computerSwitch.checked = data.computer_enabled;
    computerSwitch.disabled = false;
    strictApprovals.checked = data.strict_computer_approvals;
    strictApprovals.disabled = false;
    renderInventory(data.servers);
    if (!drafts.has('web-settings')) renderWebSettings(data.servers, data.web_search);
    if (drafts.has('mcp-settings')) return;
    field('mcp-servers').replaceChildren();
    data.servers.forEach(addMcpServer);
    const conflict = data.servers.find(s => ['docs','utilities','settings'].includes(s.name));
    if (conflict) {
      field('mcp-status').textContent = 'The name ' + conflict.name + ' is reserved. Rename the disabled external server and review its permissions.';
    }
  } catch (error) { field('mcp-status').textContent = error.message; }
}

field('add-mcp').onclick = () => { drafts.add('mcp-settings'); addMcpServer(); };
field('mcp-settings').onsubmit = async event => {
  event.preventDefault();
  const button = event.submitter;
  if (button) button.disabled = true;
  try {
    const servers = [...field('mcp-servers').querySelectorAll('fieldset')].map(row => ({
      name:row.querySelector('[data-field="name"]').value,
      url:row.querySelector('[data-field="url"]').value,
      token:row.querySelector('[data-field="token"]').value,
      clear_token:row.querySelector('[data-field="clear"]').checked,
      headers:mcpHeaderValues(row),
    }));
    await readJson(await api('/mcp-settings', {method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify({servers})}));
    drafts.delete('mcp-settings');
    await loadMcpSettings();
    field('mcp-status').textContent = 'Saved. Review tools to enable access.';
  } catch (error) { field('mcp-status').textContent = error.message; }
  finally { if (button) button.disabled = false; }
};

field('retention').onsubmit = async event => {
  event.preventDefault();
  const values = Object.fromEntries(Object.keys(savedRetention).map(key =>
    [key, field('keep-' + key).valueAsNumber]));
  const removes = Object.entries(values).some(([key, value]) =>
    key !== 'storage_mib' && value > 0 && (!savedRetention[key] || value < savedRetention[key]));
  if (removes && !window.confirm('Permanently remove existing and future records when they exceed the selected ages?')) return;
  field('save-retention').disabled = true;
  try {
    savedRetention = (await policyRequest('/security', values)).retention;
    drafts.delete('retention');
    field('retention-status').textContent = 'Saved. Age limits apply on the next cleanup.';
  } catch (error) { field('retention-status').textContent = error.message; }
  finally { field('save-retention').disabled = false; }
};

field('memory-search').onsubmit = event => {
  event.preventDefault();
  loadMemory();
};
field('memory-kind').onchange = () => loadMemory();

setupConfigNavigation();
const images = setupImages(field, api, policyRequest);
const talk = setupTalk(field, policyRequest, images);
const chat = setupChat(field, policyRequest, images);
const tasks = setupTasks(field, policyRequest, images);
const skills = setupSkills(field, policyRequest);

const tabs = [...document.querySelectorAll('[role="tab"]')];
tabs.forEach((tab, index) => {
  tab.onclick = () => selectTab(tab);
  tab.onkeydown = event => {
    let next;
    if (event.key === 'ArrowRight') next = (index + 1) % tabs.length;
    else if (event.key === 'ArrowLeft') next = (index + tabs.length - 1) % tabs.length;
    else if (event.key === 'Home') next = 0;
    else if (event.key === 'End') next = tabs.length - 1;
    else return;
    event.preventDefault();
    selectTab(tabs[next]);
    tabs[next].focus();
  };
});

area.addEventListener('scroll', () => {
  if (following && area.clientHeight && area.scrollHeight - area.scrollTop - area.clientHeight > 4) follow(false);
});
document.addEventListener('selectionchange', () => {
  const selection = window.getSelection();
  if (following && !selection.isCollapsed && area.contains(selection.anchorNode)) follow(false);
});
area.addEventListener('keydown', event => {
  if ((event.ctrlKey || event.metaKey) && event.key.toLowerCase() === 'a') {
    event.preventDefault();
    selectLog();
  }
});
if (window.ResizeObserver) new ResizeObserver(fitLog).observe(area);
else window.addEventListener('resize', fitLog);

field('log-wrap').onchange = event => {
  area.classList.toggle('no-wrap', !event.target.checked);
  fitLog();
};
field('log-request').onchange = () => drawLog(true);
field('log-level').onchange = () => drawLog(true);
field('log-search').oninput = () => drawLog(true);
field('log-source').onchange = async event => {
  if (recentEventsOnly(event.target.value) && historyOffset) await loadDebugLog(0, true);
  else drawLog(true);
};
field('follow').onclick = () => {
  follow(!following);
  if (following) loadDebugLog(0, true);
};
let copyTimer;
field('copy-log').onclick = async () => {
  const button = field('copy-log');
  clearTimeout(copyTimer);
  try {
    await navigator.clipboard.writeText(copyText);
    button.textContent = 'Copied';
  } catch {
    if (!entries.some(item => item.live)) selectLog();
    button.textContent = 'Copy manually';
  }
  copyTimer = setTimeout(() => { button.textContent = 'Copy'; }, 1800);
};
field('older').onclick = () => {
  if (nextOffset === null) return;
  follow(false);
  loadDebugLog(nextOffset, true);
};
field('newer').onclick = () => {
  follow(false);
  loadDebugLog(Math.max(0, historyOffset - 20), true);
};
field('retry').onclick = async () => {
  const recording = latestRecording;
  if (!window.confirm('Retry ' + recording + ' without tools? The provider may charge for this request.')) return;
  field('retry').disabled = true;
  try {
    await policyRequest('/retry-recording', {recording});
    notice('Retry queued without tool access.');
  } catch (error) { notice(error.message, 'ERROR'); }
};
field('logout').onclick = async () => {
  try { await policyRequest('/logout', {}); }
  finally { lockPage(); }
};
async function signIn(body, failure) {
  const response = await fetch('/login', {
    method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify(body), redirect:'error'
  });
  if (!response.ok) throw new Error(response.status === 429 ?
    'Too many attempts. Wait one minute.' : failure);
  session = await readJson(response);
  field('login').hidden = true;
  field('host-actions').hidden = field('console').hidden = false;
  field('chat-input').focus();
  expiration = Date.now() + session.expires_in * 1000;
  setTimeout(lockPage, session.expires_in * 1000);
  async function poll() {
    await refresh();
    const live = !document.hidden && (talk.active || following && !field('panel-debug').hidden);
    setTimeout(poll, live ? 1000 : 3000);
  }
  poll();
  loadResponseSettings();
  images.configure();
  loadSounds();
  loadMemorySettings();
  loadRecordingSettings();
  loadMcpSettings();
  manageFlags();
}

async function prepareLogin() {
  const callback = location.pathname === '/auth/callback' ? new URLSearchParams(location.search) : null;
  if (callback) history.replaceState(null, '', '/');
  const config = await readJson(await fetch('/auth', {redirect:'error'}));
  const button = field('sign-in');
  const input = field('admin-key');
  const message = field('login-status');
  const oidc = config.method === 'oidc';
  if (config.unavailable) {
    message.textContent = config.unavailable;
    return;
  }
  if (oidc) button.textContent = 'Sign in with ' + config.label;
  else if (config.method === 'admin_key') field('key-login').hidden = input.disabled = false;
  else throw new Error('Unknown sign-in method.');
  const bindingKey = 'franki-oidc';
  field('login').onsubmit = async event => {
    event.preventDefault();
    message.textContent = '';
    button.disabled = true;
    try {
      if (oidc) {
        const response = await fetch('/auth/start', {
          method:'POST', headers:{'Content-Type':'application/json'}, body:'{}', redirect:'error'
        });
        if (!response.ok) throw new Error('Sign-in provider unavailable. Try again later.');
        const {url, binding} = await readJson(response);
        sessionStorage.setItem(bindingKey, binding);
        location.assign(url);
        return;
      }
      const key = input.value.trim();
      input.value = '';
      await signIn({key}, 'Sign-in failed. Check the admin key.');
    } catch (error) { message.textContent = error.message; }
    button.disabled = false;
  };
  try {
    if (oidc && callback) {
      const binding = sessionStorage.getItem(bindingKey);
      sessionStorage.removeItem(bindingKey);
      const code = callback.get('code');
      const state = callback.get('state');
      if (!binding || !state || !code || callback.has('error')) {
        throw new Error('Sign-in cancelled or expired. Try again in this tab.');
      }
      message.textContent = 'Checking sign-in…';
      const body = {binding, state, code};
      if (callback.has('iss')) body.iss = callback.get('iss');
      await signIn(body, 'Sign-in failed. Check your access with the administrator and try again.');
    }
  } finally { button.hidden = false; }
}
prepareLogin().catch(error => { field('login-status').textContent = error.message; });
window.addEventListener('pageshow', event => {
  if (event.persisted || Date.now() >= expiration) lockPage();
});

async function manageFlags(values) {
  const controls = field('flag-controls');
  const status = field('flag-status');
  controls.disabled = true;
  status.textContent = '';
  try {
    const flags = values ? await policyRequest('/feature-flags', values)
      : await readJson(await api('/feature-flags'));
    if (values) drafts.delete('feature-flags');
    const labels = {
      memory_consolidation:'Combine memory search and retrieval',
      supervisor_tool_selection:'Show all primary capabilities to franki (requires combined memory search)'
    };
    const list = field('flag-list');
    list.replaceChildren();
    const inputs = {};
    function update() {
      const primary = inputs.supervisor_tool_selection;
      primary.disabled = !inputs.memory_consolidation.checked;
      if (primary.disabled) primary.checked = false;
    }
    for (const [key, label] of Object.entries(labels)) {
      const row = document.createElement('label');
      row.className = 'checkbox';
      const input = document.createElement('input');
      input.type = 'checkbox';
      input.name = key;
      input.checked = flags[key];
      input.onchange = update;
      inputs[key] = input;
      row.append(input, ' ' + label);
      list.append(row);
    }
    update();
    const save = reset => manageFlags(Object.fromEntries(
      Object.entries(inputs).map(([key, input]) => [key, !reset && input.checked])));
    field('feature-flags').onsubmit = event => { event.preventDefault(); return save(false); };
    field('disable-flags').onclick = () => save(true);
    if (values) status.textContent = 'Saved for new requests.';
  } catch (error) { status.textContent = error.message; }
  finally { controls.disabled = !field('flag-list').childElementCount; }
}

function renderIndex(index) {
  field('index-status').textContent = index.status + ' · ' + index.indexed + ' / ' + index.total +
    ' indexed · ' + (index.dimensions ? index.dimensions + ' dimensions' : 'Dimensions detected automatically');
  field('semantic-rebuild').disabled = index.status === 'Disabled';
}

function showConsent() {
  const url = field('semantic-url').value.trim();
  let local = false;
  try {
    const host = new URL(url).hostname;
    local = ['localhost','[::1]'].includes(host) || /^127\.\d+\.\d+\.\d+$/.test(host);
  } catch { /* Server validation runs on save. */ }
  field('semantic-history').disabled = local;
  field('semantic-consent').textContent = local ?
    'Eligible history is indexed automatically on this host.' :
    'Checking this box authorizes sending eligible past conversations and learned information to ' +
    (url || 'the selected server') + ', including during rebuilds. Changing servers requires new consent.';
}

function renderSemantic(config) {
  field('semantic-enabled').checked = config.enabled;
  field('semantic-provider').value = config.provider;
  field('semantic-url').value = config.url;
  field('semantic-model').value = config.model;
  field('semantic-key').value = '';
  field('semantic-key').placeholder = config.api_key_set ? 'Saved · leave blank to keep' : 'Optional';
  field('semantic-clear').checked = false;
  field('semantic-history').checked = config.historical;
  showConsent();
  if (config.authorized_at) field('semantic-consent').textContent +=
    ' Authorized ' + new Date(config.authorized_at*1000).toLocaleString() + '.';
}

async function loadMemorySettings() {
  try {
    const data = await readJson(await api('/memory/settings'));
    if (!drafts.has('config-conversation')) {
      field('timeout-duration').value = data.conversation.duration;
      field('timeout-unit').value = data.conversation.unit;
    }
    if (!drafts.has('config-semantic')) renderSemantic(data.semantic);
    renderIndex(data.index);
  } catch (error) { field('semantic-status').textContent = field('timeout-status').textContent = error.message; }
}

field('config-conversation').onsubmit = async event => {
  event.preventDefault();
  try {
    await policyRequest('/memory/settings/timeout', {
      duration:Number(field('timeout-duration').value),unit:field('timeout-unit').value
    });
    drafts.delete('config-conversation');
    field('timeout-status').textContent = 'Duration saved.';
    refresh();
  } catch (error) { field('timeout-status').textContent = error.message; }
};

for (const id of ['semantic-provider','semantic-url']) field(id).oninput = () => {
  field('semantic-history').checked = false;
  field('semantic-key').value = field('semantic-key').placeholder = '';
  field('embedding-models').replaceChildren();
  showConsent();
};

async function semanticAction(action) {
  const status = field('semantic-status');
  const url = field('semantic-url').value.trim().replace(/\/+$/, '');
  const body = {
    enabled:field('semantic-enabled').checked,provider:field('semantic-provider').value,
    model:field('semantic-model').value.trim(),url,api_key:field('semantic-key').value,
    clear_api_key:field('semantic-clear').checked,historical:field('semantic-history').checked,
    destination:url
  };
  status.textContent = 'Working…';
  try {
    const data = await policyRequest('/memory/settings/' + action, action === 'rebuild' ? {} : body);
    if (action === 'models') {
      field('embedding-models').replaceChildren(...data.models.map(name => new Option(name,name)));
      status.textContent = data.models.length + ' models loaded. Select an embedding model or enter its name.';
      field('semantic-model').focus();
    } else if (action === 'test') {
      status.textContent = 'Connection successful · ' + data.dimensions + ' dimensions';
    } else {
      if (action === 'semantic') { drafts.delete('config-semantic'); renderSemantic(data.semantic); }
      renderIndex(data.index);
      status.textContent = action === 'rebuild' ? 'Rebuilding the saved index.' : 'Semantic search settings saved.';
    }
  } catch (error) { status.textContent = error.message; }
}

for (const action of ['models','test','rebuild']) {
  field('semantic-' + action).onclick = () => semanticAction(action);
}
field('config-semantic').onsubmit = event => {
  event.preventDefault();
  semanticAction('semantic');
};

for (const button of document.querySelectorAll('#memory-views button')) {
  button.onclick = () => {
    for (const tab of button.parentElement.children) tab.setAttribute('aria-pressed',String(button === tab));
    memoryView = button.value;
    field('memory-search').hidden = memoryView !== 'search';
    loadMemory();
  };
}
