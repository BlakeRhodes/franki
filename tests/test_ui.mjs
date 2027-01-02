import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import test from 'node:test';
import vm from 'node:vm';

const source = readFileSync(new URL('../src/franki/static/app.js', import.meta.url), 'utf8');
const context = vm.createContext({document: {
  querySelector: () => ({}), getElementById: () => ({})
}});
vm.runInContext(source.slice(0, source.indexOf('async function refresh')) + '\nglobalThis.parseResponse = readJson; globalThis.timingView = timingView;', context);

test('plain HTTP errors are shown instead of JSON parser failures', async () => {
  await assert.rejects(context.parseResponse(new Response('413: Request Entity Too Large', {status:413})), /HTTP 413.*512 KiB/);
  await assert.rejects(context.parseResponse(new Response('404: Not Found', {status:404})), /HTTP 404.*Restart franki/);
});

test('JSON validation errors retain the server message', async () => {
  await assert.rejects(context.parseResponse(new Response(JSON.stringify({error:'Enter a model name.'}), {status:400})), /Enter a model name/);
});

test('a successful large prompt is parsed without truncation', async () => {
  const prompt = 'franki’s character.\n'.repeat(10000);
  const result = await context.parseResponse(new Response(JSON.stringify({character_prompt:prompt})));
  assert.equal(result.character_prompt, prompt);
});

test('timing display distinguishes measured audio delivery from missing acknowledgement', () => {
  const measured = context.timingView({origin:'capture_end_received',
    stages:{model_requests:{seconds:1.23, calls:2}}, milestones:{first_audio_ack:2.45},
    metadata:{whisper_cold_start:true, history_turns:4}});
  assert.match(measured.summary, /Recording end received.*2.45 s/);
  assert.match(measured.summary, /First-use Whisper loading/);
  assert.match(measured.summary, /Context includes 4 prior exchanges/);
  assert.equal(measured.rows[0][0], 'Model requests (within answer) (2)');
  assert.equal(measured.rows[0][1], '1.23 s');
  const unconfirmed = context.timingView({origin:'capture_end_received',
    stages:{speech_synthesis:{seconds:0.3, calls:1}}, milestones:{speech_ready:1.1}});
  assert.match(unconfirmed.summary, /Audio start has not been confirmed/);
  assert.doesNotMatch(unconfirmed.summary, /to first audio acknowledgement:/);
});

test('timing display labels retries and does not invent timings for older recordings', () => {
  const missing = context.timingView(null);
  assert.equal(missing.rows.length, 0);
  assert.match(missing.summary, /Record a new request/);
  const retry = context.timingView({origin:'response_enqueued', milestones:{first_audio_ack:1}});
  assert.match(retry.summary, /This attempt to first audio acknowledgement: 1.00 s/);
  assert.match(retry.summary, /full recording-to-audio time is unavailable/);
});

test('recording milestones and audit events share a chronological console', () => {
  const start = '2026-01-01T00:00:00.000Z';
  const entries = context.logEntries([{
    recording:'atom-abc123456789.wav', captured_at:start,
    transcription:{status:'completed', text:'Hello'},
    response:{status:'completed', text:'Hi'},
    speech:{status:'played'},
    timing:{started_at:start, origin:'capture_end_received',
      milestones:{transcription_ready:0.25, response_ready:1, first_audio_ack:1.25, playback_finished:2},
      stages:{playback:{seconds:0.75}}}
  }], [{timestamp:'2026-01-01T00:00:00.500Z', category:'policy', operation:'tool', decision:'deny'}]);
  const lines = context.filterEntries(entries, 'all', 'INFO', '');
  assert.deepEqual(Array.from(lines, row => row.time - Date.parse(start)), [0, 250, 500, 1000, 2000]);
  assert.match(lines[0].line, /^\d{4}-\d\d-\d\d \d\d:\d\d:\d\d\.000  INFO --- \[abc12345\] franki\.receiver +: Captured /);
  assert.match(lines[2].line, / WARN --- \[host +\] franki\.audit +: policy.tool decision=deny/);
  assert.match(lines[4].line, /firstAudio=1250ms +playback=750ms/);
  assert.equal(context.filterEntries(entries, 'security', 'WARN', 'POLICY').length, 1);
  assert.equal(context.filterEntries(entries, 'recording', 'WARN', '').length, 0);
  assert.ok(context.filterEntries(entries, 'recording', 'DEBUG', 'franki.timing').length > 0);
});

test('untrusted output cannot insert new log lines or terminal controls', () => {
  const entries = context.logEntries([{
    recording:'atom-abcdef10.wav', captured_at:'2026-01-01T00:00:00Z',
    response:{status:'error', error:'Oops\r\nINFO\t\x1b[31m\u2028next\u202e'}
  }], []);
  assert.equal(entries.length, 2);
  const errors = context.filterEntries(entries, 'all', 'ERROR', 'oops');
  assert.equal(errors.length, 1);
  assert.ok(errors[0].line.endsWith('Oops\\r\\nINFO\\t�[31m�next�'));
});

test('a pending confirmation is distinct from a policy denial and an execution failure', () => {
  const entries = context.logEntries([{
    recording:'atom-abcdef10.wav', captured_at:'2026-01-01T00:00:00Z',
    response:{tools_used:['confirm','deny','allow'].map(decision => ({
      server:'computer', tool:'run_command', decision, ok:false
    }))}
  }], []);
  const tools = context.filterEntries(entries, 'recording', 'INFO', 'RUN_command');
  assert.deepEqual(Array.from(tools, row => row.level), ['INFO', 'WARN', 'ERROR']);
  assert.match(tools[0].line, /confirmation requested$/);
  assert.match(tools[1].line, /denied by policy$/);
  assert.match(tools[2].line, /failed$/);
});

test('the log shows the live prompt, countdown and the redacted confirmation outcome', () => {
  const pending = {
    recording:'atom-000001234567.wav', timestamp:'2026-12-25T11:56:46Z',
    tool:'computer.run_command', prompt:'Replace the note. Say yes to approve, or say cancel.',
    detail:'private preview\n<script>injected</script>', seconds_left:null
  };
  const event = {
    category:'computer', operation:'run_command', decision:'confirm', target:'a1b2c3',
    confirmation:'requested', status:'awaiting_playback', timestamp:pending.timestamp
  };
  const prompt = context.logEntries([], [event], pending);
  assert.match(prompt.at(-1).line, /00000123.*franki\.confirm.*finish speaking.*Replace the note/);
  assert.equal(prompt.at(-1).line.includes('\n'), false);
  const waiting = {...event, confirmation:'waiting', status:'awaiting_reply', timestamp:'2026-12-25T11:57:01Z'};
  const ready = context.logEntries([], [waiting, event], {...pending, seconds_left:53});
  assert.equal(ready.filter(e => e.live).length, 1);
  assert.match(ready.find(row => row.live).line, /Awaiting confirmation.*53 seconds left.*computer\.run_command/);
  assert.match(ready.find(row => row.live).line, /private preview/);
  assert.equal(context.filterEntries(ready, 'confirmation', 'INFO', '53 seconds').length, 1);
  assert.equal(context.filterEntries(ready, 'security', 'INFO', 'private preview').length, 0);
  const clarification = context.logEntries([], [
    {...event, confirmation:'unclear'}, {...event, confirmation:'resumed'}, {...event, confirmation:'no_speech'}
  ], {...pending, seconds_left:32});
  const updates = context.filterEntries(clarification, 'confirmation', 'INFO', '');
  assert.match(updates[0].line, /reply unclear.*same action/);
  assert.match(updates[1].line, /original countdown continues/);
  assert.match(updates[2].line, /no speech detected.*still waiting/);
  assert.match(updates[3].line, /32 seconds left.*Say yes to approve, or say cancel/);
  for (const [confirmation, status, level] of [
    ['cancelled', 'blocked', 'WARN'], ['approved', 'completed', 'INFO'], ['expired', 'blocked', 'WARN'],
    ['changed', 'blocked', 'WARN'], ['playback_failed', 'blocked', 'WARN'], ['approved', 'failed', 'ERROR']
  ]) {
    const decision = {...event, confirmation, status, timestamp:'2026-12-25T11:57:04Z'};
    const done = context.logEntries([], [decision, waiting, event]);
    const lines = context.filterEntries(done, 'confirmation', 'INFO', '');
    assert.equal(lines.length, 3);
    assert.equal(lines.at(-1).level, level);
    assert.match(lines.at(-1).line, new RegExp(confirmation.replace('_',' ')));
    assert.equal(lines.some(e => e.live || e.line.includes('private preview')), false);
  }
});

function memoryPage() {
  const fields = new Map();
  const element = () => ({
    children: [],
    isConnected: true,
    focus() { this.focused = true; },
    querySelector() { return this.children.find(node => node.className === 'memory-turn selected'); },
    append(...children) { this.children.push(...children); },
    replaceChildren(...children) {
      this.children.forEach(node => { node.isConnected = false; });
      this.children = children;
    }
  });
  const field = id => {
    if (!fields.has(id)) fields.set(id, element());
    return fields.get(id);
  };
  const requests = [];
  const page = vm.createContext({
    document: {querySelector:element, getElementById:field, createElement:element},
    policyRequest: (url, body) => new Promise(resolve => requests.push({url, body, resolve}))
  });
  vm.runInContext(source.slice(0, source.indexOf('async function refresh')), page);
  return {field, page, requests};
}

test('memory search pages the submitted filters and ignores late results', async () => {
  const {field, page, requests} = memoryPage();
  field('memory-query').value = 'train';
  field('memory-kind').value = 'conversation';
  field('memory-day').value = '2026-12-24';
  const stale = page.loadMemory();
  field('memory-query').value = '  station  ';
  const latest = page.loadMemory();
  const match = {topic:'<img>', kind:'conversation', excerpt:'<script>', created_at:10};
  requests[1].resolve({matches:[match], previous_offset:null, next_offset:10});
  await latest;
  requests[0].resolve({matches:[], previous_offset:null, next_offset:null});
  await stale;
  const summary = field('memory-results').children[0].children[0];
  assert.equal(summary.children[0].textContent, '<img>');
  assert.equal(summary.children[2].textContent, '<script>');
  assert.equal(field('memory-next').disabled, false);
  field('memory-query').value = 'unsubmitted change';
  const next = field('memory-next').onclick();
  assert.equal(requests[2].url, '/memory/search');
  assert.deepEqual({...requests[2].body}, {
    query:'station', mode:'keyword', kind:'conversation', day:'2026-12-24', offset:10
  });
  requests[2].resolve({matches:[match], previous_offset:0, next_offset:null});
  await next;
  assert.equal(field('memory-previous').disabled, false);
  assert.equal(field('memory-next').disabled, true);
});

test('memory navigation reads neighboring IDs and discards a late reply on close', async () => {
  const {page, requests} = memoryPage();
  const match = {id:'a', kind:'conversation', content:'Question', created_at:1, found:true};
  const neighbor = {id:'b', content:'Next', created_at:2, truncated:true};
  const details = page.memoryEntry(match);
  const body = details.children[1];
  details.open = true;
  const first = details.ontoggle();
  assert.equal(requests[0].url, '/memory/read');
  assert.equal(requests[0].body.id, 'a');
  requests[0].resolve({...match, after:[neighbor]});
  await first;
  assert.equal(body.children[1].children[1].textContent, 'Next…');
  const follow = body.children[1].children[0].onclick();
  assert.equal(requests[1].body.id, 'b');
  requests[1].resolve({...neighbor, found:true, content:'Next answer', truncated:false});
  await follow;
  assert.equal(body.children[1].children[1].textContent, 'Next answer');
  assert.equal(body.children[1].focused, true);
  const back = body.children[0].onclick();
  assert.equal(requests[2].body.id, 'a');
  details.open = false;
  details.ontoggle();
  requests[2].resolve(match);
  await back;
  assert.equal(body.children.length, 0);
});

test('context lines show the voice session, history, exact local references and retrieval failures', () => {
  const start = '2026-12-25T12:22:31Z';
  const record = {
    recording:'atom-abcdef12.wav', captured_at:start,
    response:{status:'completed',topic:{title:'Editing a table'},text:'Ready.'},
    timing:{started_at:start,milestones:{context_ready:1,response_ready:2},
      metadata:{history_turns:4,context:{
        session:'continue',conversation:'abcd',voice_seconds:1800,archive_seconds:21600,recent:3,actions:2,tokens:9000,budget:16000,trimmed:true,
        recordings:['c3d4','a1b2'],memories:['f00b4a'],recall_error:false,
      }}},
  };
  const lines = () => context.filterEntries(context.logEntries([record], []), 'context','DEBUG','');
  assert.equal(lines().length, 4);
  assert.equal(lines()[1].time, Date.parse(start)+1000);
  assert.match(lines()[1].line,/franki\.context.+Continued voice conversation abcd · 3 recent · 2 completed tools · 1 knowledge match · ≈9,000 \/ 16,000 history tokens · oldest exchanges omitted · new voice thread after 30 min idle · archive after 6 h idle/);
  assert.match(lines()[2].line,/c3d4 a1b2/);
  assert.match(lines()[3].line,/f00b4a/);
  record.timing.metadata.context.recall_error = true;
  assert.match(lines().at(-1).line,/WARN.*Knowledge lookup unavailable/);
  record.timing.metadata.context = {session:'private'};
  assert.equal(lines().length,2);
  assert.match(lines()[1].line,/Memory sharing off/);
  delete record.timing.metadata.context;
  assert.equal(lines().length,1);
});

test('agent milestones and grumbles use the same chronological log', () => {
  const start = '2026-12-25T12:00:00Z';
  const entries = context.logEntries([{
    recording:'atom-abc123456789.wav', captured_at:start,
    timing:{started_at:start, origin:'capture_end_received', milestones:{}, stages:{},
      events:[
        {elapsed:3, component:'audio', level:'DEBUG', message:'Working sound · muttering-1'},
        {elapsed:15, component:'agent', level:'INFO', message:'Request started'},
        {elapsed:35, component:'verify', level:'INFO', message:'Checking outstanding work'},
      ]}
  }], []);
  const job = context.filterEntries(entries, 'agent', 'INFO', '');
  assert.deepEqual(Array.from(job, e => e.logger), ['agent','verify']);
  assert.deepEqual(Array.from(job, e => e.time - Date.parse(start)), [15000,35000]);
  assert.equal(context.filterEntries(entries, 'all', 'DEBUG', 'muttering').length, 1);
  assert.equal(context.filterEntries(entries, 'all', 'INFO', 'muttering').length, 0);
});

test('button instructions match the connected firmware', () => {
  assert.equal(context.buttonHint({connected:false}), '');
  assert.match(context.buttonHint({connected:true}), /^Hold the front button/);
  const tap = context.buttonHint({connected:true, tap_to_talk:true});
  assert.match(tap, /Tap and release/);
  assert.match(tap, /tap again to send/);
});

test('a live approval retains its phase time when other events arrive', () => {
  const entries = context.logEntries([], [
    {timestamp:'2026-01-01T00:00:11Z', category:'external', operation:'tool', status:'started'}
  ], {recording:'atom-abc.wav', timestamp:'2026-01-01T00:00:10Z', seconds_left:50});
  assert.equal(entries[0].live, true);
  assert.equal(entries[1].logger, 'audit');
});

test('overlapping tools, sources, audit and replies retain sub-millisecond order across polls', () => {
  const start = '2026-01-01T00:00:00.000100Z';
  const make = (id, events) => ({
    recording:'atom-' + id + '.wav', captured_at:start, response:{status:'generating'},
    timing:{started_at:start, origin:'capture_end_received', milestones:{}, events}
  });
  const entry = (elapsed, component, message) => ({elapsed, component, message, level:'INFO'});
  const a = make('aaaaaaaa1', [
    entry(.0001, 'response', 'Generating reply'),
    entry(.0011, 'tools', '#1 example.search · started'),
    entry(.0012, 'capability', 'web_search'),
  ]);
  const b = make('aaaaaaaa2', [
    entry(.0002, 'response', 'Generating reply'),
    entry(.0014, 'tools', '#1 docs.lookup · started'),
    entry(.0015, 'tools', '#1 docs.lookup · completed'),
  ]);
  const audit = [{timestamp:'2026-01-01T00:00:00.001450Z', category:'docs', operation:'lookup'}];
  const select = (src, id = '') => context.filterEntries(context.logEntries([b,a], audit), src, 'INFO', '', id);
  const live = Array.from(select('all'), e => e.line);
  assert.match(live.at(-1), /docs.lookup · completed/);
  assert.equal(select('tools').length, 4);
  assert.equal(select('all', 'aaaaaaaa1').length, 4);
  a.timing.events.push(entry(.0016, 'capability', 'web_read'),
    entry(.0017, 'tools', '#1 example.search · completed'));
  a.timing.milestones.response_ready = .0018;
  a.response = {status:'completed', text:'Forecast', tools_used:[{server:'example', tool:'search', ok:true}]};
  const finished = select('all');
  assert.deepEqual(Array.from(finished, e => e.line).slice(0,live.length), live);
  assert.deepEqual(Array.from(finished, e => e.logger),
    ['receiver','receiver','response','response','tools','capability','audit','tools','tools','capability','tools','response']);
  assert.equal(select('tools','aaaaaaaa1').length, 4);
  assert.match(finished.at(-1).line, /Forecast/);
});

test('older calls are marked as summaries and an empty trace is explicit', () => {
  const reply = tools_used => context.filterEntries(context.logEntries([{
    recording:'atom-old.wav', captured_at:'2026-01-01T00:00:00Z',
    response:{status:'completed', tools_used}
  }], []), 'tools','INFO','');
  assert.match(reply([])[0].line, /No tool calls recorded/);
  assert.equal(reply(undefined).length, 0);
  assert.match(reply([{server:'example', tool:'sources', ok:true}])[0].line, /call time unavailable.*example.sources/);
});

test('retry progress excludes playback from a previous attempt and orders a failed response last', () => {
  const start = '2026-01-01T00:00:00Z';
  const record = {
    recording:'atom-retry.wav', captured_at:start,
    response:{status:'error', error:'Unable to answer'},
    speech:{status:'played'},
    timing:{started_at:start, origin:'response_enqueued', milestones:{response_ready:2},
      events:[{elapsed:.5, component:'tools', level:'INFO', message:'Tools unavailable for retries'}]}
  };
  const lines = context.filterEntries(context.logEntries([record],[]), 'all', 'INFO', '');
  assert.deepEqual(Array.from(lines, e => e.logger), ['receiver','worker','tools','response']);
  assert.match(lines.at(-1).line, /Unable to answer/);
});

test('configuration navigation keeps both menus in sync and reveals invalid model fields', () => {
  const menu = {
    options: [],
    add(option) { this.options.push(option); },
    closest() { return {getBoundingClientRect: () => ({top:0})}; }
  };
  const ids = ['config-model', 'config-privacy', 'working-sounds'];
  const buttons = ids.map(id => ({
    textContent:id,
    'aria-controls':id,
    getAttribute(name) { return this[name]; },
    setAttribute(name, value) { this[name] = value; },
    removeAttribute(name) { delete this[name]; }
  }));
  const panels = Object.fromEntries(ids.map(id => [id, {id}]));
  for (const panel of Object.values(panels)) panel.addEventListener = (name, handler) => { panel[name] = handler; };
  const form = {};
  const fields = {...panels, 'config-section':menu, 'response-settings':form};
  const page = vm.createContext({
    document: {querySelector:() => ({}), querySelectorAll:() => buttons, getElementById:id => fields[id]},
    Option: class { constructor(label, value) { this.value = value; } }
  });
  vm.runInContext(source.slice(0, source.indexOf('async function refresh')), page);
  page.setupConfigNavigation();
  assert.deepEqual(menu.options.map(option => option.value), ids);
  buttons[2].onclick();
  assert.equal(menu.value, 'working-sounds');
  assert.equal(form.hidden, true);
  menu.value = 'config-privacy';
  menu.onchange();
  assert.equal(form.hidden, false);
  assert.equal(buttons[1]['aria-current'], 'true');
  assert.equal(panels['config-model'].hidden, true);
  panels['config-model'].invalid();
  assert.equal(menu.value, 'config-model');
  assert.equal(buttons[1]['aria-current'], undefined);
  assert.deepEqual(ids.filter(id => !panels[id].hidden), ['config-model']);
});

test('browser microphone converts native input to bounded 16 kHz mono PCM frames', () => {
  const worklet = readFileSync(new URL('../src/franki/static/microphone.js', import.meta.url), 'utf8');
  for (const sampleRate of [16000, 44100, 48000]) {
    const frames = [];
    const page = vm.createContext({
      sampleRate,
      AudioWorkletProcessor:class {
        port = {postMessage:frame => frames.push(frame.slice(0))};
      },
      registerProcessor(name, Processor) { page.mic = new Processor(); }
    });
    vm.runInContext(worklet, page);
    const samples = new Float32Array(sampleRate).fill(1);
    samples.fill(-1, sampleRate / 2);
    for (let i = 0; i < samples.length; i += 128) {
      page.mic.process([[samples.subarray(i, i+128)]]);
    }
    assert.equal(frames.length, 50);
    assert.ok(frames.every(frame => frame.byteLength === 640));
    assert.equal(new DataView(frames[0]).getInt16(0,true), 32767);
    assert.equal(new DataView(frames.at(-1)).getInt16(0,true), -32768);
  }
});

test('browser voice controls live in the header and are independent of the selected section', () => {
  const html = readFileSync(new URL('../src/franki/static/index.html', import.meta.url), 'utf8');
  const header = html.match(/<header\b[^>]*>([\s\S]*?)<\/header>/)[1];
  for (const id of ['talk-button', 'talk-status', 'talk-level', 'talk-timer', 'talk-cancel']) {
    assert.ok(header.includes('id="' + id + '"'));
  }
  assert.doesNotMatch(html, /id="(tab-talk|panel-talk|talk-turns|talk-draft)"/);
  assert.doesNotMatch(source, /tab-talk|panel-talk|talk\.cancel\(/);
});

test('a quick Talk tap waits for microphone frames and recovers from a stalled start', async () => {
  const script = readFileSync(new URL('../src/franki/static/talk.js', import.meta.url), 'utf8');
  const fields = {};
  const field = id => fields[id] ??= {setAttribute(){}, setPointerCapture(){}};
  const sent = [];
  let socket, port, timeout, delay;
  class AudioWorkletNode {
    constructor() { this.port = port = {postMessage(){}, close(){}}; }
    connect() {}
    disconnect() {}
  }
  const page = vm.createContext({
    window:{AudioWorkletNode, addEventListener(){}}, document:{addEventListener(){}},
    location:{protocol:'https:', host:'10.0.0.1:8766'}, performance:{now:() => 0},
    setTimeout(fn, ms) { timeout = fn; delay = ms; }, clearTimeout() { timeout = null; },
    navigator:{mediaDevices:{getUserMedia:async () => ({getAudioTracks:() => [{}], getTracks:() => []})}},
    AudioWorkletNode, AudioContext:class {
      audioWorklet = {addModule(){}};
      resume() {}
      createMediaStreamSource() { return {connect:node => node, disconnect(){}}; }
    },
    WebSocket:class {
      static OPEN = 1;
      readyState = 1;
      constructor() { socket = this; queueMicrotask(() => this.onopen()); }
      send(data) { sent.push(typeof data === 'string' ? JSON.parse(data).type : 'audio'); }
    }
  });
  vm.runInContext(script, page);
  page.setupTalk(field, async () => ({ticket:'test'}));
  async function tap(max_seconds) {
    const event = {pointerId:1, button:0, isPrimary:true};
    field('talk-button').onpointerdown(event);
    field('talk-button').onpointerup(event);
    await new Promise(resolve => setImmediate(resolve));
    socket.onmessage({data:JSON.stringify({type:'ready', max_seconds})});
    assert.equal(field('talk-status').textContent, 'Starting microphone…');
    assert.equal(field('talk-level').hidden, true);
  }
  await tap();
  timeout();
  assert.deepEqual(sent, ['hello','start','tap','cancel']);
  assert.match(field('talk-status').textContent, /Microphone did not start/);
  await tap();
  const data = new Int16Array(320).fill(5000).buffer;
  for (let i = 0; i < 50; i++) port.onmessage({data});
  assert.equal(field('talk-status').textContent, 'Listening…');
  assert.equal(field('talk-level').hidden, false);
  assert.equal(field('talk-level').value, 0.5);
  assert.equal(field('talk-timer').textContent, '0:01');
  assert.equal(delay, 29000); // Compatibility with an older receiver.
  field('talk-cancel').onclick();
  assert.equal(sent.at(-1), 'cancel');
  await tap(180);
  for (let i = 0; i < 3050; i++) port.onmessage({data});
  assert.equal(delay, 180000);
  assert.equal(field('talk-timer').textContent, '1:01');
  assert.equal(sent.at(-1), 'audio');
  for (let i = 3050; i < 9000; i++) port.onmessage({data});
  assert.equal(sent.at(-1), 'end');
  assert.equal(field('talk-timer').textContent, '3:00');
  await tap(7);
  port.onmessage({data});
  assert.equal(delay, 7000);
  timeout();
  assert.equal(sent.at(-1), 'end');
});

test('browser acknowledges only finished playback and drops cancelled audio', () => {
  const script = readFileSync(new URL('../src/franki/static/talk.js', import.meta.url), 'utf8');
  const page = vm.createContext({setTimeout,clearTimeout});
  vm.runInContext(script, page);
  const events = [];
  const sources = [];
  const audio = {
    state:'running', currentTime:1,
    createBuffer:() => ({duration:0.02, getChannelData:() => new Float32Array(2)}),
    createBufferSource() {
      const source = {connect(){}, start(){}, stop(){this.stopped = true;}};
      sources.push(source);
      return source;
    }
  };
  const speaker = page.browserSpeaker(audio, event => events.push(event), () => {});
  const start = {type:'speaker_start', id:'one', bytes:4, sample_rate:16000};
  speaker.receive(start);
  speaker.play(new ArrayBuffer(4));
  speaker.receive({type:'speaker_end',id:'one'});
  assert.deepEqual(events.map(event => event.type), ['speaker_ready','speaker_ack']);
  sources[0].onended();
  assert.equal(events.at(-1).type,'speaker_finished');
  assert.equal(events.at(-1).bytes,4);
  speaker.receive({...start,id:'two'});
  speaker.play(new ArrayBuffer(4));
  speaker.receive({type:'speaker_cancel',id:'two'});
  sources[1].onended();
  assert.ok(sources[1].stopped);
  assert.equal(events.filter(event => event.type === 'speaker_finished').length,1);
});

test('a live request keeps all calls, including concurrent work, past the old event window', () => {
  const started_at = '2026-01-01T00:00:00Z';
  const events = Array.from({length:1500}, (_, i) => ({
    component:i % 2 ? 'tools' : 'agent', message:'step ' + i, call:true, elapsed:i, level:'INFO'
  }));
  const record = {
    recording:'atom-first.wav', captured_at:started_at,
    transcription:{status:'completed', text:'private transcript'},
    timing:{started_at, events, active:[
      {component:'agent', label:'Model request 44 · reply', seconds:125.9},
      {component:'tools', label:'#15 example.read', seconds:3.5}
    ]}
  };
  const rows = context.logEntries([record], []);
  const calls = context.filterEntries(rows, 'calls', 'INFO', 'step ');
    assert.equal(calls.length, 1500);
    assert.match(calls[0].line, /step 0$/);
    assert.match(calls.at(-1).line, /step 1499$/);
  const live = context.activityEntries([record]);
  assert.equal(context.filterEntries(live, 'calls', 'INFO', '').length, 2);
  assert.match(live[0].line, /first.*Model request 44.*2m 5s elapsed/);
  assert.equal(context.filterEntries(live, 'calls', 'INFO', '', 'second').length, 0);
  assert.equal(context.filterEntries(live, 'calls', 'WARN', '').length, 0);
  assert.equal(context.filterEntries(live, 'tools', 'INFO', 'read').length, 1);
  record.timing.active = [];
  assert.equal(context.activityEntries([record]).length, 0);
});

test('resource totals survive omitted events and appear in the agent filter', () => {
  const resources = {
    model_requests:60, tool_attempts:59, input_tokens:600, output_tokens:40,
    active_seconds:30, reason:'completed'
  };
  const rows = context.logEntries([{recording:'atom-12345678.wav',
    timing:{started_at:'2026-01-01T00:00:00Z',truncated:true,metadata:{resources}}}], []);
  const [summary] = context.filterEntries(rows, 'agent', 'INFO', 'Model requests');
  assert.match(summary.line, /Model requests 60 .*tool attempts 59 .*600 input and 40 output.*30s active.*completed/);
  assert.doesNotMatch(summary.line, /max|extensions|allowance/);
});

test('MCP header rows submit masked replacements, keep blanks and reject duplicate names', () => {
  const script = source.slice(source.indexOf('function mcpHeaderValues'), source.indexOf('function addMcpServer'));
  const read = vm.runInNewContext(script + '\nmcpHeaderValues');
  const pair = (name, value) => ({
    querySelector: selector => ({value:selector.includes('header-name') ? name : value})
  });
  const rows = [pair('x-api-key', ''), pair('X-Team', 'new')];
  const form = {querySelectorAll: () => rows};
  assert.deepEqual({...read(form)}, {'x-api-key':'', 'X-Team':'new'});
  rows.push(pair('X-API-KEY', 'secret'));
  assert.throws(() => read(form), /unique/);
  rows.length = 0;
  assert.deepEqual({...read(form)}, {});
});

test('only built-in feature flags remain and full exposure requires combined memory search', async () => {
  const {page,field,requests} = memoryPage();
  vm.runInContext(source.slice(source.indexOf('async function manageFlags'),source.indexOf('function renderIndex')),page);
  const pending = page.manageFlags({});
  assert.equal(requests[0].url,'/feature-flags');
  requests.shift().resolve({});
  await pending;
  const fields = field('flag-list').children.map(row=>row.children[0]);
  assert.deepEqual(fields.map(input => input.name), [
    'memory_consolidation', 'supervisor_tool_selection'
  ]);
  const primary = fields.at(-1);
  assert.equal(primary.disabled,true);
  for (const input of fields.slice(0,-1)) {
    input.checked = true;
    input.onchange();
  }
  assert.equal(primary.disabled,false);
  primary.checked = true;
  fields[0].checked = false;
  fields[0].onchange();
  assert.equal(primary.disabled,true);
  assert.equal(primary.checked,false);
  const save = field('feature-flags').onsubmit({preventDefault(){}});
  const edit = requests.shift();
  assert.ok(!('mcp_subagents' in edit.body));
  assert.ok(!('computer_specialist' in edit.body));
  assert.equal(edit.body.memory_consolidation,false);
  assert.equal(edit.body.supervisor_tool_selection,false);
  edit.resolve(edit.body);
  await save;
  const reset = field('disable-flags').onclick();
  const disabled = requests.shift();
  assert.ok(Object.values(disabled.body).every(v=>v===false));
  disabled.resolve(disabled.body);
  await reset;
});

test('MCP settings offer Confirm for every external tool', async () => {
  const {page, requests, field} = memoryPage();
  const element = page.document.createElement;
  page.document.createElement = () => ({...element(), setAttribute() {}, add(item) { this.append(item); }});
  page.Option = class {
    constructor(text, value) { this.text = text; this.value = value; }
  };
  vm.runInContext(source.slice(source.indexOf('async function reviewTools'), source.indexOf('function mcpHeaderValues')), page);
  const loading = page.reviewTools({querySelector:field});
  requests[0].resolve({tools:[
    {name:'write_file', permission:'confirm'},
    {name:'activate_tools', permission:'deny'}
  ]});
  await loading;
  const panel = field('[data-field="permissions"]');
  const controls = panel.children.slice(2).map(label => label.children[0]);
  assert.deepEqual(controls.map(control => control.value), ['confirm', 'deny']);
  for (const control of controls) {
    assert.deepEqual(control.children.map(option => option.value), ['deny', 'confirm', 'allow']);
  }
});

test('web settings use saved servers, ignore stale catalogs and leave denied tools disabled', async () => {
  const {field, page, requests} = memoryPage();
  page.Option = class {
    constructor(text, value) { this.text = text; this.value = value; }
  };
  for (const id of ['web-server','web-search','web-read']) {
    const select = field(id);
    select.add = option => select.append(option);
    Object.defineProperty(select,'options',{get() { return this.children; }});
  }
  vm.runInContext(source.slice(source.indexOf('const webEnabled ='),source.indexOf('async function loadMcpSettings')),page);
  const servers = ['first','second'].map(name => ({name, url:'https://'+name+'.test/mcp', enabled:{}}));
  page.renderWebSettings(servers, {enabled:false, server:'', search:'', read:'', limit:5});
  assert.equal(requests.length,0);
  assert.equal(field('web-options').hidden,true);
  field('web-enabled').checked = true;
  field('web-server').value = 'first';
  const stale = page.discoverWebTools();
  field('web-server').value = 'second';
  const current = page.discoverWebTools();
  assert.equal(requests[1].body.url, servers[1].url);
  requests[1].resolve({tools:[
    {name:'find', permission:'allow', web_roles:['web_search']},
    {name:'fetch', permission:'deny', web_roles:['web_read']},
    {name:'edit', permission:'allow', web_roles:[]}
  ]});
  await current;
  requests[0].resolve({tools:[]});
  await stale;
  assert.equal(field('web-search').options.length,2);
  assert.equal(field('web-search').options[1].value,'find');
  assert.equal(field('web-read').options[1].disabled,true);
  field('web-search').value = 'find';
  field('web-read').value = '';
  field('web-limit').valueAsNumber = 3;
  const saved = field('web-settings').onsubmit({preventDefault(){}});
  const save = requests.at(-1);
  assert.equal(save.url,'/web-settings');
  assert.deepEqual({...save.body}, {enabled:true,server:'second',url:servers[1].url,search:'find',read:'',limit:3});
  save.resolve(save.body);
  await saved;
  assert.match(field('web-status').textContent,/lacks permission/);
});

test('chat renders plain text, prevents duplicate sends and binds decisions to the live prompt', async () => {
  const script = readFileSync(new URL('../src/franki/static/chat.js', import.meta.url), 'utf8');
  const elements = new Map();
  const element = () => ({
    value:'', children:[], scrollHeight:24, scrollTop:0, clientHeight:150,
    get childElementCount() { return this.children.length; },
    append(...children) { this.children.push(...children); },
    replaceChildren(fragment) { this.children = fragment?.children || []; },
    scrollIntoView() {}, focus() {}, click() { this.onclick(); },
    setAttribute(key, value) { this[key] = value; }, removeAttribute(key) { delete this[key]; }
  });
  const field = id => {
    if (!elements.has(id)) elements.set(id, element());
    return elements.get(id);
  };
  const sent = [];
  let socket;
  class Socket {
    static OPEN = 1;
    constructor(url) { socket = this; this.url = url; }
    send(body) { sent.push(JSON.parse(body)); }
    close() { this.readyState = 3; }
  }
  const narrow = {matches:false, addEventListener(name, listener) { this[name] = listener; }};
  const page = vm.createContext({
    document:{createElement:element, createDocumentFragment:element}, window:{addEventListener(){},matchMedia:()=>narrow},
    location:{protocol:'https:', host:'10.0.0.1:8766'}, WebSocket:Socket, setInterval, clearInterval
  });
  vm.runInContext(script, page);
  const topic = {id:'a'.repeat(32), title:'Inventory', last_active:1000};
  let delayOpen;
  const chat = page.setupChat(field, async (url, body) => {
    if (url === '/chat-ticket') return {ticket:'ticket'};
    assert.equal(url, '/memory/chat');
    if (!body.id) return {chats:[topic]};
    assert.equal(body.id, topic.id);
    if (delayOpen) await delayOpen;
    return {topic, turns:[{user_text:'My note', assistant_text:'Which section?'}]};
  });
  const sidebar = field('chat-sidebar');
  const list = field('chat-list');
  chat.configure({share_memory:true, ready:true, model:'local'});
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(sidebar.hidden, false);
  assert.equal(list.children[0].title, 'Inventory');
  const form = field('chat-form');
  const input = field('chat-input');
  const turns = field('chat-messages').children;
  form.requestSubmit = () => form.onsubmit({preventDefault(){}});
  const enter = options => input.onkeydown({key:'Enter', preventDefault(){}, ...options});
  input.value = '   ';
  input.oninput();
  enter();
  input.value = 'Two\nlines';
  input.oninput();
  enter({shiftKey:true});
  enter({isComposing:true});
  assert.equal(turns.length, 0);
  enter();
  form.requestSubmit();
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(socket.url, 'wss://10.0.0.1:8766/chat');
  socket.readyState = Socket.OPEN;
  socket.onopen();
  assert.deepEqual(sent, [{text:'Two\nlines'}]);
  const receive = data => socket.onmessage({data:JSON.stringify(data)});
  const prompt = {recording:'chat-1.json', prompt:'Replace?', detail:'private', seconds_left:60};
  receive({status:'completed', text:'<b>raw</b>', confirmation:prompt});
  assert.equal(list.inert, true);
  await list.children[0].onclick();
  assert.equal(field('chat-messages').childElementCount, 2);
  assert.equal(turns[1].children[1].textContent, '<b>raw</b>');
  assert.equal(field('chat-detail').textContent.includes('private'), true);
  input.value = 'draft';
  form.requestSubmit();
  field('chat-decline').onclick();
  field('chat-approve').onclick();
  assert.deepEqual(sent.slice(1), [{confirmation:prompt.recording, approve:false}]);
  assert.equal(field('chat-detail').textContent, '');
  receive({status:'completed', text:'Cancelled'});
  assert.equal(list.inert, false);
  field('chat-hide').click();
  assert.equal(sidebar.hidden, true);
  await field('chat-saved').onclick();
  await list.children[0].onclick();
  assert.equal(sidebar.hidden, false);
  assert.equal(list.children[0]['aria-current'], 'true');
  assert.equal(field('chat-title').textContent, 'Inventory');
  assert.equal(field('chat-messages').children[1].children[1].textContent, 'Which section?');
  form.requestSubmit();
  assert.deepEqual(sent.at(-1), {text:'draft', conversation_id:topic.id});
  const choices = {ALLOW_TOOL_ALWAYS:'Always allow this tool', ALLOW_ONCE:'Allow once', DENY_ONCE:'Deny'};
  receive({status:'completed', text:'Review', confirmation:{...prompt, choices}});
  const choice = field('chat-choice');
  assert.equal(choice.hidden, false);
  assert.equal(choice.value, 'ALLOW_ONCE');
  assert.equal(choice.childElementCount, 2);
  choice.value = 'ALLOW_TOOL_ALWAYS';
  field('chat-approve').onclick();
  assert.deepEqual(sent.at(-1), {confirmation:prompt.recording, approve:true, choice:'ALLOW_TOOL_ALWAYS'});
  receive({status:'completed', text:'Done', conversation_id:topic.id});
  input.value = "Replace my notes";
  form.requestSubmit();
  receive({status:"completed", text:"Review", confirmation:prompt});
  input.value = "Cancel, just tell me what you would change.";
  input.oninput();
  enter();
  assert.deepEqual(sent.at(-1), {text:"Cancel, just tell me what you would change.", conversation_id:topic.id});
  receive({status:"completed", text:"Advice", conversation_id:topic.id});
  input.value = 'draft';
  field('chat-new').onclick();
  assert.equal(field('chat-title').textContent, '');
  assert.equal(list.children[0]['aria-current'], undefined);
  let release;
  delayOpen = new Promise(resolve => { release = resolve; });
  const opening = list.children[0].onclick();
  form.requestSubmit();
  release();
  await opening;
  delayOpen = null;
  assert.equal(field('chat-title').textContent, '');
  assert.deepEqual(sent.at(-1), {text:'draft', new_chat:true});
  field('chat-stop').onclick();
  receive({status:'completed', text:'Late reply'});
  assert.equal(field('chat-messages').childElementCount, 1);
  assert.equal(socket.readyState, 3);
  narrow.matches = true;
  narrow.change();
  assert.equal(sidebar.hidden, true);
  await field('chat-saved').onclick();
  assert.equal(field('chat-thread').inert, true);
  await list.children[0].onclick();
  assert.equal(sidebar.hidden, true);
  assert.equal(field('chat-thread').inert, false);
  await field('chat-saved').onclick();
  sidebar.onkeydown({key:'Escape'});
  assert.equal(sidebar.hidden, true);
  narrow.matches = false;
  await narrow.change();
  assert.equal(sidebar.hidden, false);
  chat.configure({share_memory:false});
  assert.equal(sidebar.hidden, true);
  assert.equal(field('chat-saved').hidden, true);
  assert.equal(list.childElementCount, 0);
  field('chat-background').checked = true;
  input.value = 'Review my files';
  form.onsubmit({preventDefault(){}});
  await new Promise(resolve => setImmediate(resolve));
  if (socket.readyState !== Socket.OPEN) socket.onopen();
  assert.equal(sent.at(-1).text, '/background Review my files');
  assert.equal(field('chat-background').checked, false);
  chat.close();
});

test('chat diagnostics show text and elapsed time without audio events', () => {
  const captured_at = '2026-01-01T00:00:00Z';
  const rows = context.logEntries([{
    recording:'chat-12345678.json', captured_at, audio_available:false,
    transcription:{status:'completed', text:'Hello\nfranki'},
    response:{status:'completed', text:'Hi'},
    timing:{origin:'chat', started_at:captured_at, milestones:{response_ready:2}}
  }], []);
  assert.equal(rows[0].id, '12345678');
  assert.equal(rows[0].logger, 'chat');
  assert.match(rows[0].line, /Hello\\nfranki/);
  assert.match(rows.at(-1).line, /reply: 2.00 s/);
  assert.doesNotMatch(rows.map(r=>r.line).join(' '), /audio|speech|franki.stt/i);
});

test('live settings refresh leaves an unsaved recording limit alone', async () => {
  const {page, field} = memoryPage();
  const duration = field('recording-duration');
  duration.value = 4;
  page.recordingUnit = {onchange() {}};
  page.recordingDuration = duration;
  page.api = async () => new Response(JSON.stringify({max_seconds:300}));
  page.recordingStatus = {};
  vm.runInContext(source.slice(source.indexOf('async function loadRecordingSettings'),source.indexOf("field('recording-settings').onsubmit")), page);
  vm.runInContext("drafts.add('recording-settings')", page);
  await page.loadRecordingSettings();
  assert.equal(duration.value, 4);
  vm.runInContext("drafts.delete('recording-settings')", page);
  await page.loadRecordingSettings();
  assert.equal(duration.value, 5);
});

test('strict computer approvals save independently and revert on failure', async () => {
  const fields = new Map();
  const field = id => {
    if (!fields.has(id)) fields.set(id, {checked:false, disabled:false});
    return fields.get(id);
  };
  const calls = [];
  const policyRequest = async (url, body) => {
    calls.push([url, JSON.parse(JSON.stringify(body))]);
    if (calls.length === 2) throw new Error('Could not save');
    return body;
  };
  const code = source.slice(source.indexOf('const computerSwitch ='), source.indexOf('async function reviewTools'));
  vm.runInNewContext(code, {field, policyRequest});
  const strict = field('strict-computer-approvals');
  field('computer-enabled').checked = true;
  strict.checked = true;
  await strict.onchange();
  assert.deepEqual(calls[0], ['/tool-policy', {strict_computer_approvals:true}]);
  strict.checked = false;
  await strict.onchange();
  assert.equal(strict.checked, true);
  assert.equal(strict.disabled, false);
  assert.equal(field('computer-enabled').checked, true);
  assert.equal(field('computer-status').textContent, 'Could not save');
});

test('Tasks has a separate tab and switching away preserves an open approval', async () => {
  const html = readFileSync(new URL('../src/franki/static/index.html', import.meta.url), 'utf8');
  assert.match(html, /id="tab-tasks"[^>]*role="tab"[^>]*aria-controls="panel-tasks"/);
  const panel = html.slice(html.indexOf('id="panel-tasks"'), html.indexOf('id="panel-debug"'));
  assert.match(panel, /role="tabpanel" aria-labelledby="tab-tasks" hidden/);
  assert.match(panel, /id="task-list"/);
  assert.doesNotMatch(panel, /chat-background/);
  assert.doesNotMatch(html, /id="task-open"|<dialog id="tasks"/);

  const elements = new Map();
  const element = () => ({
    children:[], classList:{toggle(){}}, append(...items) { this.children.push(...items); },
    replaceChildren(fragment) { this.children = fragment?.children || []; }
  });
  const field = id => {
    if (!elements.has(id)) elements.set(id, element());
    return elements.get(id);
  };
  const page = vm.createContext({
    document:{createElement:element, createDocumentFragment:element},
    setInterval:()=>1, clearInterval(){}
  });
  vm.runInContext(readFileSync(new URL('../src/franki/static/chat.js', import.meta.url), 'utf8'), page);
  const calls = [];
  const task = {id:12, status:'awaiting approval', request:'Update the draft', created_at:1, answer:''};
  const tasks = page.setupTasks(field, async (url, body) => {
    assert.equal(url, '/tasks');
    calls.push(body);
    if (!body.id) return {tasks:[task]};
    if (body.review) return {token:'review-12', approval:{
      prompt:'Approve?', detail:'draft.md', tool:'notes.update', seconds_left:60
    }};
    return task;
  });
  field('panel-tasks').hidden = true;
  tasks.update({busy:0, waiting:1});
  assert.equal(calls.length, 0);
  assert.equal(field('task-count').textContent, 1);
  field('panel-tasks').hidden = false;
  await tasks.refresh();
  await field('task-list').children[0].onclick();
  await field('task-review').onclick();
  field('panel-tasks').hidden = true;
  tasks.update({busy:1, waiting:1});
  field('panel-tasks').hidden = false;
  await tasks.refresh();
  assert.equal(calls.length, 3);
  assert.equal(field('task-approval').hidden, false);
  assert.match(field('task-detail').textContent, /draft.md/);
  field('task-approve').onclick();
  assert.equal(calls.at(-1).token, 'review-12');
  tasks.close();
});

test('Skills reviews untrusted Markdown as text and installs only the reviewed preview', async () => {
  const elements = new Map();
  const element = () => ({
    children:[], focus(){}, scrollIntoView(){},
    append(...nodes) { this.children.push(...nodes); },
    replaceChildren(...nodes) { this.children = nodes; }
  });
  const field = id => {
    if (!elements.has(id)) elements.set(id, element());
    return elements.get(id);
  };
  const page = vm.createContext({document:{createElement:element}, Option:class {}});
  vm.runInContext(readFileSync(new URL('../src/franki/static/skills.js', import.meta.url), 'utf8'), page);
  const calls = [];
  const markdown = '<img src="invalid" onerror="alert(1)">';
  const item = {name:'report', source:'https://github.com/user/test', files:['SKILL.md'], markdown,
    provider:'ollama', trust:'unreviewed', grants:[], version:'copy-1', review:'revision-1',
    findings:['Network destination'], options:{'memory.read':'Read memory','mcp:one':'kms.lookup'}};
  page.setupSkills(field, async (url, data) => {
    assert.equal(url, '/skills');
    calls.push(data);
    if (data.action === 'preview') return {...item, preview:'token'};
    if (data.action === 'install') return {message:'Installed'};
    if (data.action === 'list') return {skills:[{...item, enabled:false}], share_files:true};
    if (data.action === 'view') return item;
    if (data.action === 'review') return {message:'Saved'};
    if (data.action === 'ai') return {risk:'high', summary:markdown, partial:true};
    assert.fail('unexpected request');
  });
  field('skill-query').value = item.source;
  await field('skill-search').onsubmit({preventDefault(){}});
  assert.equal(field('skill-content').textContent, markdown);
  assert.equal(field('skill-content').innerHTML, undefined);
  assert.equal(calls.length, 1);
  assert.equal(field('skill-install').hidden, false);
  await field('skill-install').onclick();
  assert.equal(calls[1].preview, 'token');
  assert.equal(calls[1].action, 'install');
  await field('skill-list').children[0].children[1].onclick();
  assert.equal(field('skill-install').hidden, true);
  assert.equal(field('skill-save').disabled, true);
  assert.equal(field('skill-findings').children[0].textContent, 'Network destination');
  await field('skill-ai').onclick();
  assert.match(field('skill-assessment').textContent, /partial package/);
  assert.equal(field('skill-assessment').innerHTML, undefined);
  assert.equal(field('skill-trust').value, '');
  field('skill-trust').value = 'restricted';
  field('skill-access').onchange();
  assert.equal(field('skill-save').disabled, false);
  field('skill-tools').children[0].children[0].checked = true;
  await field('skill-access').onsubmit({preventDefault(){}});
  const saved = calls.find(call => call.action === 'review');
  assert.equal(saved.version, 'copy-1');
  assert.equal(saved.review, 'revision-1');
  assert.equal(saved.trust, 'restricted');
  assert.deepEqual([...saved.grants], ['mcp:one']);
});

test('managed launch diagnostics show two dispatches, readiness and desktop handoff', () => {
  const events = [
    ['agent', 'Artifact · Resolved from conversation'],
    ['tools', '#1 computer.start_process · started'],
    ['agent', 'Readiness · HTTP verified'],
    ['tools', '#2 computer.open_resource · started'],
    ['agent', 'Desktop · Handoff accepted']
  ].map(([component, message], elapsed) => ({
    component, message, elapsed, level:'INFO', call:component === 'tools'
  }));
  const started_at = '2027-01-01T00:00:00Z';
  const rows = context.logEntries([{
    recording:'chat-launch.json', captured_at:started_at, timing:{started_at, events}
  }], []);
  assert.equal(context.filterEntries(rows, 'calls', 'INFO', 'computer.').length, 2);
  assert.equal(context.filterEntries(rows, 'agent', 'INFO', 'HTTP verified').length, 1);
  assert.equal(context.filterEntries(rows, 'agent', 'INFO', 'Handoff accepted').length, 1);
});
