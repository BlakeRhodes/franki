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
  await assert.rejects(context.parseResponse(new Response('404: Not Found', {status:404})), /HTTP 404.*Restart Franki/);
});

test('JSON validation errors retain the server message', async () => {
  await assert.rejects(context.parseResponse(new Response(JSON.stringify({error:'Enter a model name.'}), {status:400})), /Enter a model name/);
});

test('a successful large prompt is parsed without truncation', async () => {
  const prompt = 'Franki’s character.\n'.repeat(10000);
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
    query:'station', kind:'conversation', day:'2026-12-24', offset:10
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

test('context lines show the route, rolling history, exact local references and retrieval failures', () => {
  const start = '2026-12-25T12:22:31Z';
  const record = {
    recording:'atom-abcdef12.wav', captured_at:start,
    response:{status:'completed',topic:{title:'Editing a table'},text:'Ready.'},
    timing:{started_at:start,milestones:{context_ready:1,response_ready:2},
      metadata:{history_turns:4,context:{
        route:'new',recent:3,topic:1,actions:2,tokens:9000,budget:300000,trimmed:true,
        recordings:['c3d4','a1b2'],memories:['f00b4a'],recall_error:false,
      }}},
  };
  const lines = () => context.filterEntries(context.logEntries([record], []), 'context','DEBUG','');
  assert.equal(lines().length, 4);
  assert.equal(lines()[1].time, Date.parse(start)+1000);
  assert.match(lines()[1].line,/franki\.context.+new topic · 3 recent · 1 older in topic · 2 completed tools · 1 memory match · ≈9,000 \/ 300,000 history tokens · oldest exchanges omitted/);
  assert.match(lines()[2].line,/c3d4 a1b2/);
  assert.match(lines()[3].line,/f00b4a/);
  record.timing.metadata.context.recall_error = true;
  assert.match(lines().at(-1).line,/WARN.*Archive search unavailable/);
  record.timing.metadata.context = {route:'disabled'};
  assert.equal(lines().length,2);
  assert.match(lines()[1].line,/Memory sharing off/);
  delete record.timing.metadata.context;
  assert.equal(lines().length,1);
});

test('agent milestones, plan counts and grumbles use the same chronological log', () => {
  const start = '2026-12-25T12:00:00Z';
  const entries = context.logEntries([{
    recording:'atom-abc123456789.wav', captured_at:start,
    timing:{started_at:start, origin:'capture_end_received', milestones:{}, stages:{},
      events:[
        {elapsed:3, component:'audio', level:'DEBUG', message:'Working sound · muttering-1'},
        {elapsed:15, component:'agent', task:'8', level:'INFO', message:'Working in the background'},
        {elapsed:27, component:'plan', task:'8', level:'INFO', message:'2 of 3 steps complete'},
        {elapsed:35, component:'verify', task:'8', level:'INFO', message:'Checking outstanding work'},
      ]}
  }], []);
  const job = context.filterEntries(entries, 'agent', 'INFO', '[8]');
  assert.deepEqual(Array.from(job, e => e.logger), ['agent','plan','verify']);
  assert.deepEqual(Array.from(job, e => e.time - Date.parse(start)), [15000,27000,35000]);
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

test('web research filter keeps research diagnostics separate from transcripts', () => {
  const started_at = '2026-12-25T12:00:00Z';
  const entries = context.logEntries([{
    recording:'atom-abc123456789.wav', captured_at:started_at,
    transcription:{status:'completed',text:'private question'},
    timing:{started_at, events:[{elapsed:2,level:'INFO',component:'web',message:'http #1 results=3'}]}
  }], []);
  const lines = context.filterEntries(entries,'web','INFO','');
  assert.equal(lines.length,1);
  assert.match(lines[0].line,/franki\.web.*results=3/);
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
    entry(.0011, 'tools', '#1 web.search · started'),
    entry(.0012, 'web', 'Direct lookup · Local weather (National Weather Service) · started'),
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
  assert.equal(select('web').length, 2);
  assert.equal(select('all', 'aaaaaaaa1').length, 4);
  a.timing.events.push(entry(.0016, 'web', 'Direct lookup · Local weather · 1 result'),
    entry(.0017, 'tools', '#1 web.search · completed'));
  a.timing.milestones.response_ready = .0018;
  a.response = {status:'completed', text:'Forecast', tools_used:[{server:'web', tool:'search', ok:true}]};
  const finished = select('all');
  assert.deepEqual(Array.from(finished, e => e.line).slice(0,live.length), live);
  assert.deepEqual(Array.from(finished, e => e.logger),
    ['receiver','receiver','response','response','tools','web','audit','tools','tools','web','tools','response']);
  assert.equal(select('web').length, 4);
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
  assert.match(reply([{server:'web', tool:'sources', ok:true}])[0].line, /call time unavailable.*web.sources/);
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

test('a live report keeps all calls, including nested work, past the old event window', () => {
  const started_at = '2026-01-01T00:00:00Z';
  const events = Array.from({length:1500}, (_, i) => ({
    component:i % 2 ? 'tools' : 'agent', message:'step ' + i, call:true, elapsed:i, level:'INFO'
  }));
  const job = {id:'job01', status:'running', stage:'collect', started:started_at};
  const record = {
    recording:'atom-first.wav', captured_at:started_at, research:job,
    transcription:{status:'completed', text:'private transcript'},
    research_timing:{started_at, events, metadata:{report_id:job.id}, active:[
      {component:'agent', label:'Model request 44 · research subagent', seconds:125.9},
      {component:'tools', label:'#15 web.read', seconds:3.5}
    ]}
  };
  const rows = context.logEntries([record], []);
  for (const source of ['reports','calls','web']) {
    const calls = context.filterEntries(rows, source, 'INFO', 'job01');
    assert.equal(calls.length, 1500);
    assert.match(calls[0].line, /step 0$/);
    assert.match(calls.at(-1).line, /step 1499$/);
  }
  const live = context.activityEntries([record]);
  assert.equal(context.filterEntries(live, 'calls', 'INFO', '').length, 2);
  assert.match(live[0].line, /first.*job01.*collect.*Model request 44.*2m 5s elapsed/);
  assert.equal(context.filterEntries(live, 'reports', 'INFO', '', 'second').length, 0);
  assert.equal(context.filterEntries(live, 'web', 'WARN', '').length, 0);
  assert.equal(context.filterEntries(live, 'tools', 'INFO', 'read').length, 1);
  record.research_timing.active = [];
  record.research.status = 'completed';
  assert.equal(context.activityEntries([record]).length, 0);
});

test('queued work and interrupted attempts remain distinct from running operations', () => {
  const started = '2026-01-01T00:00:00Z';
  const job = {id:'old', status:'queued', started};
  const record = {recording:'atom-old.wav', research:job};
  const live = context.activityEntries([record], Date.parse(started) + 113000);
  assert.match(live[0].line, /queued.*1m 53s/);
  job.status = 'interrupted';
  job.finished = '2026-01-01T00:03:00Z';
  assert.equal(context.activityEntries([record]).length, 0);
  const rows = context.logEntries([record], []);
  assert.equal(rows.length, 2);
  assert.match(rows.at(-1).line, /WARN.*interrupted/);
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

test('Files shows the newest selection and ignores stale previews after leaving', async () => {
  const nodes = new Map();
  const node = () => ({
    children: [], append(child) { this.children.push(child); },
    replaceChildren() { this.children = []; this.innerHTML = ''; },
    get firstElementChild() { return this.children[0]; },
    setAttribute(key, value) { this[key] = value; },
    click() { return this.onclick(); },
    querySelector() { return null; },
    querySelectorAll() { return []; }
  });
  const field = id => {
    if (!nodes.has(id)) nodes.set(id, node());
    return nodes.get(id);
  };
  const pending = [];
  const files = ['New', 'Old'].map(title => ({title, filename:title + '.md', size:42, created:1}));
  const view = vm.createContext({
    field, document:{createElement:node},
    policyRequest:async (path, body) => {
      if (path === '/files/list') return {files};
      assert.equal(path, '/files/read');
      return new Promise(resolve => pending.push({filename:body.filename, resolve}));
    }
  });
  vm.runInContext(source.slice(source.indexOf('let filesVersion'), source.indexOf('let memoryVersion')), view);
  await view.loadFiles();
  assert.equal(pending[0].filename, 'New.md');
  const second = field('files-list').children[1].click();
  assert.equal(pending[1].filename, 'Old.md');
  pending[1].resolve({html:'<p>Older answer</p>'});
  await second;
  assert.equal(field('file-content').innerHTML, '<p>Older answer</p>');
  assert.equal(field('file-title').textContent, 'Old');
  view.clearFiles();
  pending[0].resolve({html:'<p>New answer</p>'});
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(field('file-reader').hidden, true);
  assert.equal(field('file-content').innerHTML, '');
  assert.equal(field('file-download').onclick, null);
  files.length = 0;
  await view.loadFiles();
  assert.match(field('files-status').textContent, /No files yet/);
});

for (const method of ['deepagents', 'hybrid']) {
  test(`${method} report method loads and saves independently of source mode`, async () => {
    const html = readFileSync(new URL('../src/franki/static/index.html', import.meta.url), 'utf8');
    const selector = html.match(/<select id="web-report_method"[^>]*>([\s\S]*?)<\/select>/)[1];
    assert.match(selector, /value="managed"/);
    assert.ok(selector.includes(`value="${method}"`));
    const controls = {};
    const field = id => controls[id] ??= {addEventListener() {}, children: [], replaceChildren() {}};
    const settings = {enabled:true, share:true, mode:'direct', report_method:'managed',
      provider:'', limit:5, search_timeout:5, read_timeout:10, browser_timeout:15, resources:[]};
    for (const [key, value] of Object.entries(settings)) {
      field('web-'+key).type = {boolean:'checkbox',number:'number'}[typeof value] || 'select-one';
      if (typeof value === 'number') field('web-'+key).valueAsNumber = value;
    }
    let saved;
    const ui = vm.createContext({field, Option:class {}, policyRequest:async (path,body) => {
      assert.equal(path, '/web-settings');
      saved = body;
      return body;
    }});
    vm.runInContext(source.slice(source.indexOf('const webResources =')), ui);
    ui.showWebSettings(settings);
    assert.equal(field('web-report_method').value,'managed');
    field('web-report_method').value = method;
    await field('web-settings').onsubmit({preventDefault() {}});
    assert.equal(saved.report_method,method);
    assert.equal(saved.mode,'direct');
    assert.equal(field('web-report_method').value,method);
  });
}

test('the app has no research banner or stop button', () => {
  const html = readFileSync(new URL('../src/franki/static/index.html', import.meta.url), 'utf8');
  assert.doesNotMatch(html, /id="research-status"/);
  assert.doesNotMatch(source, /showResearch|Stop research/);
});

test('external MCP routing is independent of full exposure and resets with other flags', async () => {
  const {page,field,requests} = memoryPage();
  vm.runInContext(source.slice(source.indexOf('async function manageFlags'), source.indexOf('async function loadWebSettings')),page);
  const pending = page.manageFlags({});
  assert.equal(requests[0].url,'/feature-flags');
  requests.shift().resolve({});
  await pending;
  const fields = field('flag-list').children.map(row=>row.children[0]);
  assert.equal(fields.length,7);
  const primary = fields.at(-1);
  assert.equal(primary.disabled,true);
  for (const input of fields.slice(0,-1)) {
    input.checked = true;
    input.onchange();
  }
  assert.equal(primary.disabled,false);
  primary.checked = true;
  assert.equal(fields[0].name, 'mcp_subagents');
  fields[0].checked = false;
  fields[0].onchange();
  assert.equal(primary.checked,true);
  assert.equal(primary.disabled,false);
  fields[1].checked = false;
  fields[1].onchange();
  assert.equal(primary.checked,false);
  const save = field('feature-flags').onsubmit({preventDefault(){}});
  const edit = requests.shift();
  assert.equal(edit.body.mcp_subagents,false);
  assert.equal(edit.body.web_specialist,true);
  assert.equal(edit.body.supervisor_tool_selection,false);
  edit.resolve(edit.body);
  await save;
  const reset = field('disable-flags').onclick();
  const disabled = requests.shift();
  assert.ok(Object.values(disabled.body).every(v=>v===false));
  disabled.resolve(disabled.body);
  await reset;
});
