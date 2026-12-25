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
    metadata:{whisper_cold_start:true}});
  assert.match(measured.summary, /Recording end received.*2.45 s/);
  assert.match(measured.summary, /First-use Whisper loading/);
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
