const assert = require('node:assert/strict');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const Module = require('node:module');

// No Electron or TEAMYRA Core in tests.
const dispatchCalls = [];
const originalLoad = Module._load;
Module._load = function (request, ...rest) {
  if (request === 'electron') return { WebContentsView: class {}, Notification: null, session: {} };
  if (request === './core-api') return { callCore: action => { dispatchCalls.push(action); return Promise.resolve({}); } };
  return originalLoad.call(this, request, ...rest);
};
const { MuseWebProvider, MUSE_SITE } = require('../src/muse-web-provider');
const { MuseAutomationAdapter, AUDIO_WIDGET_SELECTOR } = require('../src/muse-automation-adapter');
const { ChatGPTWebProvider } = require('../src/chatgpt-web-provider');
const audioFile = require('../src/chat-audio-file');
Module._load = originalLoad;
const vm = require('node:vm');

function siteTests() {
  assert.equal(MUSE_SITE.provider, 'muse-web');
  assert.equal(MUSE_SITE.workerId('web'), 'muse-normal');
  assert.equal(MUSE_SITE.workerId('team-1a2b'), 'muse-team-1a2b');
  assert.equal(MUSE_SITE.conversationUrl('e1314c4b-a0bf-4eaa-8422-fedcdc5e4e20'), 'https://muse.ai/thread/e1314c4b-a0bf-4eaa-8422-fedcdc5e4e20');
  // Meta's account check on every load passes through all of these.
  for (const host of ['muse.ai', 'auth.muse.ai', 'www.facebook.com', 'www.instagram.com', 'auth.meta.com']) {
    assert.ok(MUSE_SITE.hosts.has(host), host + ' must stay reachable');
  }
  for (const host of ['chatgpt.com', 'evilmuse.ai', 'muse.ai.example.com']) assert.ok(!MUSE_SITE.hosts.has(host), host);
  assert.ok(MUSE_SITE.promptRules.some(rule => /Secure VM/.test(rule)), 'Muse is told not to use its cloud computer');
  // ChatGPT keeps its own site and wording.
  assert.equal(ChatGPTWebProvider.prototype.site.provider, 'chatgpt-web');
  assert.equal(ChatGPTWebProvider.prototype.userActions.sign_in.kind, 'chatgpt_sign_in');
  assert.equal(MuseWebProvider.prototype.userActions.sign_in.kind, 'muse_sign_in');
  assert.match(MuseWebProvider.prototype.userActions.sign_in.message, /^This Muse account is signed out/);
}

// Ojas tasks are written on Windows (\r\n). The text box reads them back with
// \n, so the "is the text in?" check never matched, the job failed and the
// prompt sat unsent in the box.
async function sendTests() {
  const scripts = [];
  const adapter = new MuseAutomationAdapter({ isDestroyed: () => false });
  adapter.drawFrame = async () => {};
  adapter.evaluate = async source => {
    scripts.push(source);
    return source.includes('setter.call(prompt') ? { ok: true } : 'sent';
  };
  await adapter.sendTask('line one\r\nline two\rline three');
  assert.ok(scripts[0].includes(JSON.stringify('line one\nline two\nline three')), 'typed with plain \\n');
  assert.ok(!scripts[0].includes('\\r'), 'no \\r reaches the box');

  // A box that will not take the text is a page problem the job loop recovers
  // from (reload, check delivery, resend), not a failed job.
  adapter.evaluate = async () => ({ ok: false });
  await assert.rejects(adapter.sendTask('x'), error => error.code === 'TEAMYRA_PAGE_UNRESPONSIVE');
}

async function frameTests() {
  // A background view draws no frames, so Muse's message box stayed 0 px wide
  // and Send never appeared: every page call first draws a 1x1 frame.
  const calls = [];
  const webContents = {
    isDestroyed: () => false,
    executeJavaScript: async () => { calls.push('script'); return 1; },
    debugger: { isAttached: () => calls.includes('attach'), attach: () => calls.push('attach'),
      sendCommand: async (method, params) => { calls.push(method + ':' + params.clip.width + 'x' + params.clip.height); return {}; } }
  };
  const adapter = new MuseAutomationAdapter(webContents, { timeoutMs: 1000 });
  await adapter.evaluate('1');
  await adapter.evaluate('2');
  assert.deepEqual(calls, ['attach', 'Page.captureScreenshot:1x1', 'script', 'Page.captureScreenshot:1x1', 'script']);
  // A capture that never answers does not hold up the page call.
  webContents.debugger.sendCommand = () => new Promise(() => {});
  const started = Date.now();
  assert.equal(await adapter.evaluate('3'), 1);
  assert.ok(Date.now() - started < 4500);
}

async function adapterTests() {
  const adapter = new MuseAutomationAdapter({ getURL: () => 'https://muse.ai/thread/e1314c4b-a0bf-4eaa-8422-fedcdc5e4e20', getTitle: () => 'Muse' });
  assert.deepEqual(await adapter.getCurrentConversation(), {
    url: 'https://muse.ai/thread/e1314c4b-a0bf-4eaa-8422-fedcdc5e4e20', conversationId: 'e1314c4b-a0bf-4eaa-8422-fedcdc5e4e20', title: 'Muse'
  });
  const fresh = new MuseAutomationAdapter({ getURL: () => 'https://muse.ai/thread/new', getTitle: () => 'Muse' });
  assert.equal((await fresh.getCurrentConversation()).conversationId, null, 'an unsent side chat has no id yet');

  // The reply wait: right after Send the old reply is still the newest one
  // (the new user message has not rendered); it must never be taken as the
  // answer. Then the new user message shows with no reply, then the reply.
  const snaps = [
    { count: 1, text: 'old reply', messageId: 'user-1:1', generating: false },
    { count: 1, text: 'old reply', messageId: 'user-1:1', generating: false },
    { count: 1, text: '', messageId: '', generating: true },
    { count: 2, text: 'TEAMYRA_TOOL_REQUEST {"tool":"git.status","args":{}}', messageId: 'user-2:1', generating: true },
    { count: 2, text: 'TEAMYRA_TOOL_REQUEST {"tool":"git.status","args":{}}', messageId: 'user-2:1', generating: false }
  ];
  adapter.assistantSnapshot = async () => ({ challenged: false, ...(snaps.length > 1 ? snaps.shift() : snaps[0]) });
  const reply = await adapter.waitForAssistantReply({ previousCount: 1, previousText: 'old reply', previousMessageId: 'user-1:1',
    timeoutMs: 5000, pollMs: 1 });
  assert.equal(reply.text, 'TEAMYRA_TOOL_REQUEST {"tool":"git.status","args":{}}');
  assert.deepEqual(adapter.parseToolRequest(reply.text), { tool: 'git.status', args: {} });
}

// DOM-free Muse page: each message gets one scripted reply.
class FakeMuse extends MuseAutomationAdapter {
  constructor(replies) {
    super(null);
    this.replies = [...replies];
    this.sent = [];
    this.current = { count: 0, text: '', messageId: '' };
  }
  async probe() { return { promptFound: true, challenged: false, loginVisible: false }; }
  async sendTask(text) {
    this.sent.push(text);
    const turn = this.sent.length;
    this.current = { count: turn, text: this.replies.shift(), messageId: 'user-' + turn + ':1' };
    return { ok: true };
  }
  async assistantSnapshot() { return { ...this.current, generating: false, challenged: false }; }
  async lastUserMessage() { return this.sent.at(-1) || ''; }
  async stopGeneration() { return { ok: true }; }
}

async function jobLoopTests(root) {
  const fake = new FakeMuse(['TEAMYRA_TOOL_REQUEST {"tool":"filesystem.list","args":{"path":"."}}', 'The workspace has 3 entries.']);
  const provider = Object.create(MuseWebProvider.prototype);
  Object.assign(provider, {
    runtimeRoot: root, stateRoot: path.join(root, 'muse'), activeProfileId: 'web', loaded: true,
    view: { webContents: { isDestroyed: () => false } }, automation: fake, replyPollMs: 1, promptWaitMs: 5, renderWaitMs: 50,
    progressIntervalMs: 1, ensureView: () => provider.view, setInteractionLocked: async () => {},
    refreshStatus: async () => ({ workerReady: true }), createConversation: async () => {}, openConversation: async () => {},
    getCurrentConversation: async () => ({ url: 'https://muse.ai/thread/11111111-2222-3333-4444-555555555555', conversationId: '11111111-2222-3333-4444-555555555555' }),
    saveWorkerConversation: () => {}, notifyUser: () => true, toolCalls: [],
    workspaceBridge: {
      status: async () => ({ permissions: { read: true, write: true } }),
      executeInWorkspace: async (workspace, tool, args) => { provider.toolCalls.push({ tool, args }); return { ok: true, items: ['a', 'b', 'c'] }; }
    }
  });
  provider.statusFile = path.join(provider.stateRoot, 'status.json');
  fs.mkdirSync(provider.stateRoot, { recursive: true });
  const jobDir = (id, jobProvider) => {
    const dir = path.join(root, 'jobs', id);
    fs.mkdirSync(dir, { recursive: true });
    fs.writeFileSync(path.join(dir, 'spec.json'), JSON.stringify({ cwd: root, timeout: 60 }));
    fs.writeFileSync(path.join(dir, 'task.txt'), 'Count the workspace entries');
    fs.writeFileSync(path.join(dir, 'meta.json'), JSON.stringify({ provider: jobProvider, profile_id: 'web', state: 'waiting_for_desktop', created: 1 }));
    return dir;
  };
  const muse = jobDir('muse-job', 'muse-web');
  jobDir('chatgpt-job', 'chatgpt-web');
  const scan = provider.scanJobs();
  assert.deepEqual(scan.waiting.map(job => path.basename(job.dir)), ['muse-job'], 'a Muse worker takes only Muse jobs');

  await provider.runDelegatedJob(muse);
  const meta = JSON.parse(fs.readFileSync(path.join(muse, 'meta.json'), 'utf8'));
  assert.equal(meta.state, 'done', meta.last_event);
  assert.equal(meta.last_event, 'done: embedded Muse completed');
  assert.equal(fs.readFileSync(path.join(muse, 'final.txt'), 'utf8'), 'The workspace has 3 entries.');
  assert.deepEqual(provider.toolCalls, [{ tool: 'filesystem.list', args: { path: '.' } }]);
  assert.match(fake.sent[0], /^You are Teamyra Worker — Muse,/);
  assert.match(fake.sent[0], /not in your cloud computer/);
  assert.ok(fake.sent[1].startsWith('TEAMYRA_TOOL_RESULT {"tool":"filesystem.list"'));
  assert.ok(dispatchCalls.includes('scheduler.dispatch'), 'a finished job lets the queue move on');
}

// Several tabs (lanes) of one account run that account's jobs at once, each
// job in exactly one tab.
async function laneTests(root) {
  const makeTab = lane => {
    const fake = new FakeMuse(['Done one.', 'Done two.', 'Done three.']);
    const tab = Object.create(MuseWebProvider.prototype);
    Object.assign(tab, {
      lane, laneCount: 2, runtimeRoot: root, stateRoot: path.join(root, 'muse'), activeProfileId: 'web', loaded: true,
      view: { webContents: { isDestroyed: () => false } }, automation: fake, replyPollMs: 1, promptWaitMs: 5, renderWaitMs: 50,
      progressIntervalMs: 1, ensureView: () => tab.view, setInteractionLocked: async () => {}, scheduleUnload: () => {},
      refreshStatus: async () => { await new Promise(resolve => setTimeout(resolve, 5)); return { workerReady: true }; },
      createConversation: async () => {}, openConversation: async () => {},
      getCurrentConversation: async () => ({ url: 'https://muse.ai/thread/' + lane, conversationId: String(lane) }),
      saveWorkerConversation: () => {}, notifyUser: () => true,
      workspaceBridge: { status: async () => ({ permissions: { read: true } }), executeInWorkspace: async () => ({ ok: true }) }
    });
    tab.statusFile = path.join(tab.stateRoot, 'status.json');
    return { tab, fake };
  };
  fs.mkdirSync(path.join(root, 'muse'), { recursive: true });
  const job = (id, task) => {
    const dir = path.join(root, 'jobs', id);
    fs.mkdirSync(dir, { recursive: true });
    fs.writeFileSync(path.join(dir, 'spec.json'), JSON.stringify({ cwd: root, timeout: 60 }));
    fs.writeFileSync(path.join(dir, 'task.txt'), task);
    fs.writeFileSync(path.join(dir, 'meta.json'), JSON.stringify({ provider: 'muse-web', profile_id: 'web', state: 'waiting_for_desktop', created: Date.now() }));
    return dir;
  };
  const read = dir => JSON.parse(fs.readFileSync(path.join(dir, 'meta.json'), 'utf8'));
  const first = makeTab(0);
  const second = makeTab(1);
  const a = job('lane-a', 'task A');
  const b = job('lane-b', 'task B');
  // Extra tabs start only once the account's first tab reports a usable page.
  fs.writeFileSync(first.tab.statusFile, JSON.stringify({ profiles: { web: { automation_ready: true, heartbeat_at: Date.now() / 1000 } } }));
  await Promise.all([first.tab.processPendingJobsOnce(), second.tab.processPendingJobsOnce()]);
  assert.equal(read(a).state, 'done');
  assert.equal(read(b).state, 'done');
  const ran = [first, second].map(({ fake }) => fake.sent.map(text => /task ([AB])$/.exec(text)?.[1]).filter(Boolean));
  assert.deepEqual(ran.flat().sort(), ['A', 'B'], 'each job ran once');
  assert.ok(ran[0].length === 1 && ran[1].length === 1, 'the two tabs ran one job each, at the same time');

  // One waiting job and two free tabs: only one tab runs it.
  const c = job('lane-c', 'task C');
  await Promise.all([first.tab.processPendingJobsOnce(), second.tab.processPendingJobsOnce()]);
  assert.equal(read(c).state, 'done');
  const runs = [first, second].map(({ fake }) => fake.sent.filter(text => /task C$/.test(text)).length);
  assert.deepEqual(runs.sort(), [0, 1]);
  // Only the first tab writes the account's status (with its tab count).
  second.tab.writeStatus({ detail: 'from tab 2' });
  assert.ok(!fs.existsSync(second.tab.statusFile) || !/from tab 2/.test(fs.readFileSync(second.tab.statusFile, 'utf8')));
  first.tab.writeStatus({ detail: 'from tab 1' });
  assert.equal(JSON.parse(fs.readFileSync(first.tab.statusFile, 'utf8')).profiles.web.lanes, 2);
}

// --- muse.save_audio: audio Muse attaches to its replies -------------------

// Smallest bytes sniffAudio() takes as an MP3: an ID3 header, then data.
function mp3Bytes(size = 4096, seed = 1) {
  const bytes = Buffer.alloc(size);
  bytes.write('ID3', 0, 'latin1');
  for (let index = 10; index < size; index += 1) bytes[index] = (index * 31 + seed) & 0xff;
  return bytes;
}
const sha = bytes => require('node:crypto').createHash('sha256').update(bytes).digest('hex');

function audioFileTests() {
  assert.equal(audioFile.audioFormatForPath('voice/short-S2.MP3'), 'mp3');
  assert.equal(audioFile.audioFormatForPath('a.opus'), 'ogg');
  assert.equal(audioFile.audioFormatForPath('a.txt'), null);
  assert.equal(audioFile.sniffAudio(mp3Bytes()), 'mp3');
  // A bare MPEG layer III frame (no ID3), ADTS AAC, WAV, Ogg, FLAC, MP4.
  assert.equal(audioFile.sniffAudio(Buffer.from('fffb9064' + '00'.repeat(12), 'hex')), 'mp3');
  assert.equal(audioFile.sniffAudio(Buffer.from('fff15080' + '00'.repeat(12), 'hex')), 'aac');
  assert.equal(audioFile.sniffAudio(Buffer.from('RIFF\0\0\0\0WAVEfmt ', 'latin1')), 'wav');
  assert.equal(audioFile.sniffAudio(Buffer.from('OggS' + '\0'.repeat(12), 'latin1')), 'ogg');
  assert.equal(audioFile.sniffAudio(Buffer.from('fLaC' + '\0'.repeat(12), 'latin1')), 'flac');
  assert.equal(audioFile.sniffAudio(Buffer.from('\0\0\0\x20ftypM4A \0\0\0\0', 'latin1')), 'm4a');
  // An error page or a cut file is not audio.
  assert.equal(audioFile.sniffAudio(Buffer.from('<!DOCTYPE html><html>', 'latin1')), null);
  assert.equal(audioFile.sniffAudio(Buffer.from('ID3')), null);
  const hash = sha(Buffer.from('x'));
  assert.equal(audioFile.normalSha256(hash.toUpperCase()), hash);
  assert.equal(audioFile.normalSha256('sha256:' + hash), hash);
  assert.equal(audioFile.normalSha256(hash.slice(1)), null);
  assert.equal(audioFile.normalSha256(undefined), null);
}

// The page scripts of audioAttachments()/captureAudioAttachment() run against
// a small fake of Muse's page: an audio widget whose React props carry the
// file, and a Play button that makes the page's player play a blob.
async function audioCaptureTests() {
  const fileBytes = mp3Bytes(5000, 7);
  const played = [];
  class FakeMedia {
    constructor() { this.src = ''; this.muted = false; this.paused = true; this.error = null; }
    play() { played.push(this); this.paused = false; return Promise.resolve(); }
    pause() { this.paused = true; }
    get currentSrc() { return this.src; }
  }
  const button = (label, onClick) => ({ label, attrs: { 'aria-label': label }, getAttribute(name) { return this.attrs[name] ?? null; }, click: onClick });
  const widget = (label, bytesLength, missing = false) => {
    const node = { innerText: label + '\n0:00' };
    node.player = new FakeMedia();
    node.buttons = [button('Play', () => {
      // Like the page: the player gets its blob, then plays.
      node.player.src = 'blob:https://muse.ai/' + label;
      node.player.play();
    }), button('Audio options', () => {})];
    node.querySelector = selector => node.buttons.find(item => selector === 'button[aria-label="' + item.label + '"]') || null;
    node['__reactFiber$abc'] = { memoizedProps: { className: 'x' }, return: { memoizedProps: { presentation: {
      presentationMessageId: 'msg-' + label, createdAt: '2026-11-29T04:42:44.198Z', displayText: label,
      data: { audio: { path: 'sandbox://workspace/voice/' + label, label, mime: 'audio/mpeg', byteLen: bytesLength, missing } }
    } }, return: null } };
    return node;
  };
  const widgets = [widget('doc-V2.mp3', 1), widget('short-S2.mp3', fileBytes.length)];
  const fetched = [];
  const context = vm.createContext({
    document: { querySelectorAll: selector => (selector === AUDIO_WIDGET_SELECTOR ? widgets : []) },
    HTMLMediaElement: FakeMedia, Uint8Array, String, Object, Number, JSON, Promise, setTimeout,
    btoa: text => Buffer.from(text, 'latin1').toString('base64'),
    fetch: async url => {
      fetched.push(url);
      return { ok: true, status: 200, headers: { get: () => 'audio/mpeg' },
        arrayBuffer: async () => fileBytes.buffer.slice(fileBytes.byteOffset, fileBytes.byteOffset + fileBytes.length) };
    }
  });
  context.window = context;
  let muted = false;
  const mutes = [];
  const webContents = {
    isDestroyed: () => false,
    // Like Electron, results come back serialized (structured clone).
    executeJavaScript: async source => { const value = await vm.runInContext(source, context); return value === undefined ? undefined : JSON.parse(JSON.stringify(value)); },
    isAudioMuted: () => muted,
    setAudioMuted: value => { muted = value; mutes.push(value); }
  };
  const adapter = new MuseAutomationAdapter(webContents, { timeoutMs: 2000 });
  adapter.drawFrame = async () => {};
  const list = await adapter.audioAttachments();
  assert.deepEqual(list.map(item => [item.index, item.label, item.byteLen, item.path]), [
    [0, 'doc-V2.mp3', 1, 'sandbox://workspace/voice/doc-V2.mp3'],
    [1, 'short-S2.mp3', 5000, 'sandbox://workspace/voice/short-S2.mp3']
  ]);
  const captured = await adapter.captureAudioAttachment(1, { pollMs: 1 });
  assert.equal(captured.ok, true, captured.error);
  assert.deepEqual(Buffer.from(captured.base64, 'base64'), fileBytes);
  assert.equal(captured.source, 'blob');
  assert.deepEqual(fetched, ['blob:https://muse.ai/short-S2.mp3'], 'only the player blob is read');
  assert.equal(played.length, 1);
  assert.equal(played[0].muted, true, 'the player is muted');
  assert.equal(played[0].paused, true, 'playback stops after the capture');
  assert.deepEqual(mutes, [true, false], 'the page is muted for the capture, then unmuted');
  assert.equal(context.HTMLMediaElement.prototype.play, FakeMedia.prototype.play, 'play() is restored');
  assert.equal(context.__teamyraAudioCapture, undefined);
  // A page that was already muted stays muted.
  muted = true;
  mutes.length = 0;
  await adapter.captureAudioAttachment(0, { pollMs: 1 });
  assert.deepEqual(mutes, [true]);
  // No such widget; a Play button that starts no player.
  assert.match((await adapter.captureAudioAttachment(5, { pollMs: 1 })).error, /attachment not found/);
  widgets[1].buttons[0].click = () => {};
  const silent = await adapter.captureAudioAttachment(1, { timeoutMs: 30, pollMs: 1 });
  assert.match(silent.error, /started no player/);
  assert.equal(context.HTMLMediaElement.prototype.play, FakeMedia.prototype.play);
}

async function saveAudioJobTests(root) {
  const clip = mp3Bytes(6000, 3);
  const attachments = [
    { index: 0, label: 'short-S2.mp3', path: 'sandbox://workspace/old/short-S2.mp3', byteLen: 10, mime: 'audio/mpeg' },
    { index: 1, label: 'short-S2.mp3', path: 'sandbox://workspace/voice/short-S2.mp3', byteLen: clip.length, mime: 'audio/mpeg' }
  ];
  const request = args => 'Attached short-S2.mp3.\n```text\nTEAMYRA_TOOL_REQUEST ' + JSON.stringify({ tool: 'muse.save_audio', args }) + '\n```';
  const resultOf = text => JSON.parse(text.slice('TEAMYRA_TOOL_RESULT '.length, text.lastIndexOf('}') + 1)).result;
  let seq = 0;
  const run = async (replies, { spec = {}, page = {} } = {}) => {
    const fake = new FakeMuse(replies);
    fake.captures = [];
    fake.audioAttachments = async () => page.attachments || attachments;
    fake.captureAudioAttachment = async index => {
      fake.captures.push(index);
      return page.capture ? page.capture(index) : { ok: true, base64: clip.toString('base64'), type: 'audio/mpeg', source: 'blob' };
    };
    const provider = Object.create(MuseWebProvider.prototype);
    const workspace = path.join(root, 'project-' + (++seq));
    fs.mkdirSync(workspace, { recursive: true });
    Object.assign(provider, {
      runtimeRoot: root, stateRoot: path.join(root, 'muse'), activeProfileId: 'web', loaded: true,
      view: { webContents: { isDestroyed: () => false } }, automation: fake, replyPollMs: 1, promptWaitMs: 5, renderWaitMs: 50,
      progressIntervalMs: 1, ensureView: () => provider.view, setInteractionLocked: async () => {},
      refreshStatus: async () => ({ workerReady: true }), createConversation: async () => {}, openConversation: async () => {},
      getCurrentConversation: async () => ({ url: 'https://muse.ai/thread/11111111-2222-3333-4444-555555555555', conversationId: '11111111-2222-3333-4444-555555555555' }),
      saveWorkerConversation: () => {}, notifyUser: () => true, toolCalls: [],
      workspaceBridge: {
        status: async () => ({ permissions: { read: true, write: true } }),
        executeInWorkspace: async (ws, tool, args) => { provider.toolCalls.push({ tool, args }); return { ok: true }; },
        // Mirrors the core: staged under jobs/, target inside the workspace.
        saveStagedFile: async (ws, target, staged) => {
          assert.ok(path.resolve(staged).startsWith(path.join(root, 'jobs') + path.sep), 'audio is staged under jobs/');
          const file = path.resolve(ws, target);
          fs.mkdirSync(path.dirname(file), { recursive: true });
          fs.copyFileSync(staged, file);
          fs.rmSync(staged);
          return { path: file, relative_path: target, bytes: fs.statSync(file).size, backup: null };
        }
      }
    });
    provider.statusFile = path.join(provider.stateRoot, 'status.json');
    fs.mkdirSync(provider.stateRoot, { recursive: true });
    const dir = path.join(root, 'jobs', 'audio-' + seq);
    fs.mkdirSync(dir, { recursive: true });
    fs.writeFileSync(path.join(dir, 'spec.json'), JSON.stringify({ cwd: workspace, timeout: 60, ...spec }));
    fs.writeFileSync(path.join(dir, 'task.txt'), 'Make short-S2.mp3 with your TTS');
    fs.writeFileSync(path.join(dir, 'meta.json'), JSON.stringify({ provider: 'muse-web', profile_id: 'web', state: 'waiting_for_desktop', created: 1 }));
    await provider.runDelegatedJob(dir);
    return { fake, provider, workspace, dir, meta: JSON.parse(fs.readFileSync(path.join(dir, 'meta.json'), 'utf8')) };
  };

  // Muse attaches the clip and asks to save it with its SHA256: the newest
  // attachment of that name is read from the page and written; expect_files passes.
  let job = await run([request({ name: 'short-S2.mp3', path: 'voice/short-S2.mp3', sha256: sha(clip).toUpperCase() }), 'Saved voice/short-S2.mp3.'],
    { spec: { expect_files: ['voice/short-S2.mp3'] } });
  assert.equal(job.meta.state, 'done', job.meta.last_event);
  assert.match(job.fake.sent[0], /muse\.save_audio/, 'the bootstrap names the tool');
  assert.match(job.fake.sent[0], /never create public or share links/);
  assert.deepEqual(job.fake.captures, [1], 'the newest attachment with that name');
  assert.deepEqual(fs.readFileSync(path.join(job.workspace, 'voice', 'short-S2.mp3')), clip);
  const saved = resultOf(job.fake.sent[1]);
  assert.deepEqual({ ...saved, absolute_path: undefined }, {
    ok: true, path: 'voice/short-S2.mp3', absolute_path: undefined, bytes: clip.length, sha256: sha(clip), sha256_verified: true,
    format: 'mp3', attachment: 'short-S2.mp3', source_path: 'sandbox://workspace/voice/short-S2.mp3'
  });
  assert.equal(job.provider.toolCalls.length, 0, 'save_audio never goes through the text tools');
  assert.deepEqual(fs.readdirSync(path.join(job.dir, 'chat-audio')), [], 'the staged copy is gone');

  // A hash that does not match saves nothing and tells Muse the real hash.
  job = await run([request({ name: 'short-S2.mp3', path: 'short-S2.mp3', sha256: sha(Buffer.from('other')) }), 'Gave up.']);
  assert.match(resultOf(job.fake.sent[1]).error, new RegExp('SHA256 mismatch .*' + sha(clip) + '.*nothing was saved'));
  assert.ok(!fs.existsSync(path.join(job.workspace, 'short-S2.mp3')));

  // Bytes that differ from the size Muse lists, or that are not audio.
  job = await run([request({ name: 'short-S2.mp3', path: 'a.mp3', sha256: sha(clip) }), 'Gave up.'],
    { page: { attachments: [{ ...attachments[1], byteLen: 99 }] } });
  assert.match(resultOf(job.fake.sent[1]).error, /read 6000 bytes, but the chat lists 99/);
  const html = Buffer.from('<!DOCTYPE html><html>error</html>');
  job = await run([request({ name: 'short-S2.mp3', path: 'a.mp3', sha256: sha(html) }), 'Gave up.'],
    { page: { attachments: [{ ...attachments[1], byteLen: null }], capture: () => ({ ok: true, base64: html.toString('base64'), type: 'text/html' }) } });
  assert.match(resultOf(job.fake.sent[1]).error, /not an audio file \(text\/html\), not mp3/);
  assert.ok(!fs.existsSync(path.join(job.workspace, 'a.mp3')));

  // No such attachment: the error lists the ones that are there.
  job = await run([request({ name: 'doc-V2.mp3', path: 'doc-V2.mp3', sha256: sha(clip) }), 'Gave up.']);
  assert.match(resultOf(job.fake.sent[1]).error, /no audio attachment named doc-V2\.mp3 .*Audio attachments here: \["short-S2\.mp3"\]/);
  assert.deepEqual(job.fake.captures, []);

  // Bad arguments.
  for (const [args, pattern] of [
    [{ name: 'a.mp3', path: 'a.txt', sha256: sha(clip) }, /audio extension/], [{ name: 'a.mp3', sha256: sha(clip) }, /path is required/],
    [{ path: 'a.mp3' }, /sha256 is required/], [{ path: 'a.mp3', sha256: 'abc' }, /sha256 is required/],
    [{ path: 'a.mp3', sha256: sha(clip), index: 0 }, /unknown argument\(s\) index/]
  ]) {
    job = await run([request(args), 'Gave up.']);
    assert.match(resultOf(job.fake.sent[1]).error, pattern, JSON.stringify(args));
  }

  // A read-only job cannot write files.
  job = await run([request({ name: 'short-S2.mp3', path: 'short-S2.mp3', sha256: sha(clip) }), 'Could not save.'], { spec: { write: false } });
  assert.match(resultOf(job.fake.sent[1]).error, /read-only/);
  assert.deepEqual(job.fake.captures, []);

  // A final answer while an expected .mp3 is missing: the reminder names the tool.
  job = await run(['Here is your clip (attached).', request({ name: 'doc-V2.mp3', path: 'out/doc-V2.mp3', sha256: sha(clip) }), 'Saved.'],
    { spec: { expect_files: ['out/doc-V2.mp3'] }, page: { attachments: [{ ...attachments[1], label: 'doc-V2.mp3' }] } });
  assert.equal(job.meta.state, 'done', job.meta.last_event);
  assert.ok(job.fake.sent[1].includes(JSON.stringify({ tool: 'muse.save_audio', args: { name: 'doc-V2.mp3', path: 'out/doc-V2.mp3', sha256: '<sha256>' } })),
    'the reminder shows the request for the missing file');
  assert.deepEqual(fs.readFileSync(path.join(job.workspace, 'out', 'doc-V2.mp3')), clip);

  // ChatGPT has no audio tool.
  assert.equal(ChatGPTWebProvider.prototype.site.audioTool, undefined);
}

async function main() {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'teamyra-muse-'));
  try {
    siteTests();
    audioFileTests();
    await audioCaptureTests();
    await saveAudioJobTests(fs.mkdtempSync(path.join(os.tmpdir(), 'teamyra-muse-audio-')));
    await frameTests();
    await sendTests();
    await adapterTests();
    await jobLoopTests(root);
    await laneTests(fs.mkdtempSync(path.join(os.tmpdir(), 'teamyra-muse-lanes-')));
  } finally {
    fs.rmSync(root, { recursive: true, force: true });
  }
  console.log('muse web agent site, reply detection and job loop tests passed');
}

main().catch(error => { console.error(error); process.exitCode = 1; });
