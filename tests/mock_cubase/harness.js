// Minimal simulation of Cubase's MIDI Remote API, used to run the real bridge
// script under Node for end-to-end tests. stdin/stdout carry MIDI as text lines:
//   "sx <hex bytes>"  sysex      "cc <ch> <cc> <val>"   control change
'use strict'
const vm = require('vm'), fs = require('fs'), readline = require('readline')
const scriptPath = process.argv[2]
const log = (...a) => process.stderr.write(a.join(' ') + '\n')

const names = ['Drums', 'Bass', 'Keys']
// Mixer list of the DirectAccess "mixconsole" root: off by default (like a host without DirectAccess mixer
// channels); "mx on" lists the bank tracks with a "Selected" parameter, so selection checks can be tested.
const mixer = { on: false, selected: new Set([0]), active: 0, follow: true, armed: new Set(), noArm: false, armSync: true,
  soloed: new Set(), noSolo: false }
const executed = []
const daWrites = []           // commands executed
const actionsTriggered = []
let tempo = 120
// secondary time display in Seconds ('secs <beats per bar of the project> [<offset s>]'): every move of the
// primary cursor (Bars+Beats, 480 ticks per quarter) is mirrored there at the mock tempo; 'secs off' ends it
let secondsMode = { bpb: 4, offset: 0 }  // like a Cubase set up for NeoCP's timeline check
function mirrorSeconds(m, s) {
  const g = /^\s*(\d+)\.\s*(\d+)\.\s*(\d+)\.\s*(\d+)\s*$/.exec(String(s))
  if (!secondsMode || !g) return
  const ticks = ((+g[1] - 1) * secondsMode.bpb + (+g[2] - 1)) * 480 + (+g[3] - 1) * 120 + +g[4]
  const secs = ticks / 480 * 60 / tempo + secondsMode.offset
  const h = Math.floor(secs / 3600), mi = Math.floor(secs % 3600 / 60), sec = secs % 60
  const txt = h + ':' + String(mi).padStart(2, '0') + ':' + sec.toFixed(3).padStart(6, '0')
  const f = assigned_td().mSecondary.mTransportLocator.mOnChange
  f && f(dev, m, txt, 'Seconds')
}
// playback: while Start is on, the primary cursor advances in real time at the mock tempo (what NeoCP reads to
// check that a section was played through). "pb halt <ms>": playback stops by itself after ms; "pb loop <bars>":
// the cursor jumps back to where playback started after that many bars (like an active cycle); "pb skip <bars>
// <ms>": a forward locate by that many bars after ms; "pb off"
let headTicks = 0, playTimer = null
const playback = { halt: null, loop: null, skip: null, late: 0, lag: 0 }  // lag: the cursor display shows where playback was lag ms ago  // skip: {bars, at ms}: a forward locate during playback
function fmtTicks(ticks) {
  const bpb = (secondsMode && secondsMode.bpb) || 4
  const bar = Math.floor(ticks / (bpb * 480)), r1 = ticks % (bpb * 480)
  const beat = Math.floor(r1 / 480), r2 = r1 % 480, six = Math.floor(r2 / 120), tk = r2 % 120
  return (bar + 1) + '. ' + (beat + 1) + '. ' + (six + 1) + '. ' + tk
}
function parseTicks(s) {
  const g = /^\s*(\d+)\.\s*(\d+)\.\s*(\d+)\.\s*(\d+)\s*$/.exec(String(s))
  const bpb = (secondsMode && secondsMode.bpb) || 4
  return g ? ((+g[1] - 1) * bpb + (+g[2] - 1)) * 480 + (+g[3] - 1) * 120 + +g[4] : null
}
let playFrom = 0
function emitHead() {
  const lagTicks = playback.lag / 1000 * tempo / 60 * 480
  const txt = fmtTicks(Math.round(Math.max(playFrom, headTicks - lagTicks)))
  const pf = assigned_td().mPrimary.mTransportLocator.mOnChange; pf && pf(dev, mapping, txt, 'Bars+Beats')
  mirrorSeconds(mapping, txt)
}
function startPlayback() {
  if (playTimer) return
  const t0 = Date.now(), from = headTicks
  playFrom = from
  let last = t0
  playTimer = setInterval(() => {
    const now = Date.now()
    if (playback.halt !== null && now - t0 >= playback.halt) {
      for (const b of valueBindings) if (/\.mStart$/.test(String(b.hv.__path))) setHost(b.hv, 0)
      return
    }
    headTicks += (now - last) / 1000 * tempo / 60 * 480
    last = now
    const bpb = (secondsMode && secondsMode.bpb) || 4
    if (playback.loop !== null && headTicks - from >= playback.loop * bpb * 480) headTicks = from
    if (playback.skip && !playback.skip.done && now - t0 >= playback.skip.at) { headTicks += playback.skip.bars * bpb * 480; playback.skip.done = true }
    emitHead()
  }, 50)
}
function stopPlayback() { if (playTimer) { clearInterval(playTimer); playTimer = null } }
const valueBindings = []      // {cv, hv}
const nrpnMap = {}            // "ch:nrpn" -> cv
const hostValues = new Map()  // hv -> value
const slow = {}               // "slow <ms> <category/command>": every press of that command blocks for ms
let clockOffset = 0           // "clock <ms>": the script's wall clock (Date) is shifted by ms (negative = back)
class ShiftedDate extends Date { getTime() { return super.getTime() + clockOffset } }
const failing = new Set()     // "fail <category/command>": the next press of that command throws (host error)
const displayDelay = { min: 0, max: 0 }  // ms; "dd <min> [max]" makes Cubase send display strings late

function makeCV(name) {
  const cv = { name, value: 0, mMidiBinding: null }
  cv.mMidiBinding = {
    setInputPort() { return cv.mMidiBinding }, setOutputPort() { return cv.mMidiBinding },
    bindToControlChange14BitNRPN(ch, n) { nrpnMap[ch + ':' + n] = cv; return {} },
  }
  cv.setProcessValue = (dev, v) => {
    if (v > 0 && cv.command && failing.has(cv.command)) { failing.delete(cv.command); throw new Error('host refused ' + cv.command) }
    if (v > 0 && cv.command && slow[cv.command]) { const end = Date.now() + slow[cv.command]; while (Date.now() < end) {} }
    cv.value = v; onSurfaceChange(cv, v)
  }
  cv.getProcessValue = () => cv.value
  return cv
}
function onSurfaceChange(cv, v) {
  for (const b of valueBindings) if (b.cv === cv) setHost(b.hv, v)
  // like Cubase: Stop ends playback and recording
  if (v > 0.5 && valueBindings.some(b => b.cv === cv && /\.mStop$/.test(String(b.hv.__path))))
    for (const b of valueBindings) if (/\.(mStart|mRecord)$/.test(String(b.hv.__path))) setHost(b.hv, 0)
  if (cv.command && v > 0) {
    executed.push(cv.command)
    const cur = Math.min(...mixer.selected)
    if (cv.command === 'Project/Select Track: Next' && mixer.selected.size) selectTrack(Math.min(names.length - 1, cur + 1))
    if (cv.command === 'Project/Select Track: Prev' && mixer.selected.size) selectTrack(Math.max(0, cur - 1))
  }
}
function selectTrack(i) {
  mixer.selected = new Set([i])
  mixer.active = i
  const sel = page.mHostAccess.mTrackSelection.mMixerChannel
  sel.mOnTitleChange && sel.mOnTitleChange(dev, mapping, names[i] || 'ch')
}
function setHost(hv, v) {
  // EQ band gain has a detent at 0 dB in Cubase: values close to the middle snap to it
  if (/mBand\d\.mGain$/.test(String(hv.__path)) && Math.abs(v - 0.5) < 0.02) v = 0.5
  hostValues.set(hv, v)
  const m = /\.ch(\d+)\.mValue\.mSelected$/.exec(String(hv.__path))
  if (m && v > 0.5 && mixer.follow) selectTrack(+m[1] - 1)
  // Record Enable written through the bank also changes what DirectAccess reports ("mx armsync 0": it does not)
  const r = /\.ch(\d+)\.mValue\.mRecordEnable$/.exec(String(hv.__path))
  if (r && mixer.armSync) { if (v > 0.5) mixer.armed.add(+r[1] - 1); else mixer.armed.delete(+r[1] - 1) }
  // solo through the bank is what DirectAccess reports too ("mx solo 2" solos a track outside the bank's view)
  const so = /\.ch(\d+)\.mValue\.mSolo$/.exec(String(hv.__path))
  if (so) { if (v > 0.5) mixer.soloed.add(+so[1] - 1); else mixer.soloed.delete(+so[1] - 1) }
  if (/\.mStart$/.test(String(hv.__path))) {
    if (v > 0.5) startPlayback(); else stopPlayback()
    // "pb late <ms>": playback starts at once but Cubase reports it to the script only ms later
    if (v > 0.5 && playback.late) { setTimeout(() => notifyHost(hv, v), playback.late); return }
  }
  notifyHost(hv, v)
}
function notifyHost(hv, v) {
  for (const b of valueBindings) if (b.hv === hv) {
    if (b.cv.mOnProcessValueChange) b.cv.mOnProcessValueChange(dev, v)
    if (b.cv.mOnDisplayValueChange) {
      const cv = b.cv, txt = mockDisplay(String(hv.__path), v)
      const ms = displayDelay.min + Math.random() * (displayDelay.max - displayDelay.min)
      if (ms > 0) setTimeout(() => cv.mOnDisplayValueChange(dev, txt, 'u'), ms)
      else cv.mOnDisplayValueChange(dev, txt, 'u')
    }
  }
}

// display strings: EQ band gain in dB (-24..+24) and frequencies on a log scale (20 Hz..20 kHz) like Cubase,
// every other value as value * 100
function mockDisplay(path, v) {
  if (/mBand\d\.mGain$/.test(path)) return (v * 48 - 24).toFixed(1)
  if (/Freq$/.test(path)) return (20 * Math.pow(1000, v)).toFixed(1)
  return (v * 100).toFixed(1)
}

// generic host object: any property is a child host object, any call returns itself (chainable)
function hostObj(path) {
  const cache = {}, assigned = {}
  const target = function () {}
  const p = new Proxy(target, {
    get(t, k) {
      if (k in assigned) return assigned[k]
      if (k === 'getByIndex') return i => cache['#' + i] || (cache['#' + i] = hostObj(path + '[' + i + ']'))
      if (k === 'makeMixerBankChannel') { let n = 0; return () => { const c = hostObj(path + '.ch' + (cache.__n = (cache.__n || 0) + 1)); (p.__channels = p.__channels || []).push(c); return c } }
      if (k === 'makeInsertEffectViewer' || k === 'makeMixerBankZone') return name => cache['@' + name] || (cache['@' + name] = hostObj(path + '.' + name))
      if (k === '__path') return path
      if (k === 'accessSlotAtIndex' || /^(include|exclude|setFollow|setWrap)/.test(String(k))) return () => p
      if (k === 'makeParameterValue') return () => hostObj(path + '.param' + (cache.__pn = (cache.__pn || 0) + 1))
      if (k === 'trigger') return () => actionsTriggered.push(path)
      if (k === 'setTempoBPM') return (m, bpm) => { tempo = bpm; const f = assigned_td().mOnChangeTempoBPM; f && f(dev, m, bpm) }
      if (k === 'setTime') return (m, s) => {
        if (/mSecondary\.mTransportLocator$/.test(path) && secondsMode) {
          // the cursor set through the Seconds display: Cubase moves it there and shows it on both displays
          const g = /^\s*(?:(\d+):)?(\d+):(\d+(?:\.\d+)?)\s*$/.exec(String(s))
          if (!g) return
          const secs = (+(g[1] || 0)) * 3600 + (+g[2]) * 60 + (+g[3]) - secondsMode.offset
          const ticks = Math.round(secs * tempo / 60 * 480)
          const bpb = secondsMode.bpb
          const bar = Math.floor(ticks / (bpb * 480)), r1 = ticks % (bpb * 480)
          const beat = Math.floor(r1 / 480), r2 = r1 % 480, six = Math.floor(r2 / 120), tk = r2 % 120
          const bars = (bar + 1) + '. ' + (beat + 1) + '. ' + (six + 1) + '. ' + tk
          headTicks = ticks
          const pf = assigned_td().mPrimary.mTransportLocator.mOnChange; pf && pf(dev, m, bars, 'Bars+Beats')
          mirrorSeconds(m, bars)
          return
        }
        if (/mPrimary\.mTransportLocator$/.test(path)) { const t = parseTicks(s); if (t !== null) headTicks = t }
        const f = p.mOnChange; f && f(dev, m, s, 'Bars+Beats')
        if (/mPrimary\.mTransportLocator$/.test(path)) mirrorSeconds(m, s)
      }
      if (k === 'getRuntimeID') return () => 7
      if (k === 'getUniqueIDString') return () => 'uid-' + path
      if (k === 'increment' || k === 'decrement') return () => {}
      if (k === 'makeDirectAccess') return obj => makeDA(obj && obj.__path)
      if (k === '__channels') return assigned.__channels
      if (typeof k === 'symbol') return undefined
      return cache[k] || (cache[k] = hostObj(path + '.' + String(k)))
    },
    set(t, k, v) { assigned[k] = v; return true },
    has(t, k) { return true },
    apply() { return p },
  })
  return p
}
let tdRef = null
function assigned_td() { return tdRef }

const MIX_ROOT = 100, SELECTED_TAG = 5000, ARMED_TAG = 5001, SOLO_TAG = 5002
function makeDA(rootPath) {
  const isMix = rootPath === 'host.mMixConsole'
  const isSel = rootPath === 'host.mTrackSelection.mMixerChannel'
  const isMixChan = id => isMix && mixer.on && id > MIX_ROOT && id <= MIX_ROOT + names.length + 1
  const busIn = { 25: 'Stereo In', 29: 'Mono In' }, busOut = { 31: 'Stereo Out', 40: 'FX 1-Reverb' }
  const params = { 10: { t: 'Threshold', v: 0.5 }, 11: { t: 'Ratio', v: 0.25 },
    4101: { t: 'Input', v: 29, bus: busIn }, 4102: { t: 'Output', v: 31, bus: busOut }, 4099: { t: 'Out', v: 0, bus: busOut } }
  const nodes = { 1: { t: 'Kick', type: 'MixerChannel', kids: [2, 3, 4, 5, 7, 9], params: [4101, 4102] },
    7: { t: 'Inserts', type: 'Inserts', kids: [8, 13] }, 8: { t: '1', type: 'Slot', kids: [12], slot: 'fx' }, 13: { t: '2', type: 'Slot', kids: [], slot: 'fx' }, 12: { t: 'Pro-Q 4', type: 'Plugin', kids: [] },
    9: { t: 'Modulators', type: 'Modulators', kids: [10] }, 10: { t: '1', type: 'Slot', kids: [11], slot: 'fx' }, 11: { t: 'LFO', type: 'Plugin', kids: [] },
    5: { t: 'Sends', type: 'Sends', kids: [6] }, 6: { t: '1', type: 'Slot', kids: [], params: [4099] }, 2: { t: 'Compressor', type: 'InsertSlot', kids: [], params: [10, 11], slot: 'fx' }, 3: { t: 'EQ', type: 'ChannelEQ', kids: [] }, 4: { t: '', type: 'InstrumentSlot', kids: [], slot: 'inst' } }
  params[SELECTED_TAG] = { t: 'Selected', v: 0 }
  const fx = [{ mPluginName: 'REVerence', mPluginUID: 'ABC123', mPluginVendor: 'Steinberg', mSubCategories: 'Fx|Reverb' }, { mPluginName: 'Compressor', mPluginUID: 'CMP1', mPluginVendor: 'Steinberg', mSubCategories: 'Fx|Dynamics' }, { mPluginName: 'Broken Verb', mPluginUID: 'BRK1', mPluginVendor: 'Test', mSubCategories: 'Fx|Reverb', reject: true }]
  const inst = [{ mPluginName: 'HALion Sonic', mPluginUID: 'HS7', mPluginVendor: 'Steinberg', mSubCategories: 'Instrument|Synth|Sampler' }, { mPluginName: 'Retrologue', mPluginUID: 'RETRO2', mPluginVendor: 'Steinberg', mSubCategories: 'Instrument|Synth' }]
  return {
    activate() {}, deactivate() {},
    getBaseObjectID: () => (isMix ? MIX_ROOT : 1),
    getNumberOfChildObjects: (m, id) => (id === MIX_ROOT ? (mixer.on ? names.length + 1 : 0) : isMixChan(id) ? 0 : nodes[id].kids.length),
    getChildObjectID: (m, id, i) => (id === MIX_ROOT ? MIX_ROOT + 1 + i : nodes[id].kids[i]),
    getObjectTitle: (m, id) => (id === 1 && isSel && mixer.on ? names[mixer.active] : id === MIX_ROOT ? 'VST Mixer' : isMixChan(id) ? (names[id - MIX_ROOT - 1] || 'Stereo Out') : nodes[id].t),
    getObjectTypeName: (m, id) => (id === MIX_ROOT ? 'VST Mixer' : isMixChan(id) ? (id - MIX_ROOT - 1 < names.length ? (names[id - MIX_ROOT - 1] === 'Keys' ? 'Keys' : 'AudioChannel') : 'OutputChannel') : nodes[id].type),
    getObjectUniqueName: (m, id) => 'n' + id, getObjectUniqueIDString: (m, id) => 'u' + id,
    getNumberOfParameters: (m, id) => (id === MIX_ROOT ? 0 : isMixChan(id) ? 3 : (nodes[id].params || []).length),
    getParameterTagByIndex: (m, id, i) => (isMixChan(id) ? [SELECTED_TAG, ARMED_TAG, SOLO_TAG][i] : nodes[id].params[i]),
    getParameterTitle: (m, id, tag) => (tag === SELECTED_TAG ? 'Selected' : tag === ARMED_TAG ? 'Record Enable' : tag === SOLO_TAG ? 'Solo' : params[tag].t),
    getParameterProcessValue: (m, id, tag) => (tag === SOLO_TAG ? (() => { if (mixer.noSolo) throw new Error('unreadable'); return mixer.soloed.has(id - MIX_ROOT - 1) ? 1 : 0 })() : tag === SELECTED_TAG ? (mixer.selected.has(id - MIX_ROOT - 1) ? 1 : 0) : tag === ARMED_TAG ? (() => { if (mixer.noArm) throw new Error('unreadable'); return mixer.armed.has(id - MIX_ROOT - 1) ? 1 : 0 })() : params[tag].v),
    setParameterProcessValue: (m, id, tag, v) => { params[tag].v = v; daWrites.push([id, tag, v]) },
    setParameterDisplayValue: (m, id, tag, s) => { if (!params[tag].bus) params[tag].v = parseFloat(s) / 100 },
    getParameterDisplayValue: (m, id, tag) => params[tag].bus ? (params[tag].bus[params[tag].v] || 'No Bus') : (params[tag].v * 100).toFixed(1),
    getParameterProcessValueType: (m, id, tag) => params[tag].bus ? 'discrete' : 'continuous',
    getParameterEditLockState: (m, id, tag) => !!params[tag].locked,
    setParameterEditLockState: (m, id, tag, st) => { params[tag].locked = !!st },
    getParameterDisplayUnits: () => 'dB', getParameterDefaultProcessValue: () => 0.5,
    mPluginManager: {
      getNumberOfPluginCollections: (m, id) => (nodes[id] && nodes[id].slot ? 1 : 0), getIndexOfDefaultPluginCollection: () => 0, getIndexOfActivePluginCollection: () => 0,
      getPluginCollectionByIndex: (m, id) => ({ mName: 'All', mEntries: nodes[id].slot === 'inst' ? inst : fx }),
      trySetSlotPlugin: (m, id, uid) => {
        executed.push('load:' + id + ':' + uid)
        const e = fx.concat(inst).find(x => x.mPluginUID === uid)
        if (!e || e.reject) return false  // Cubase refuses: nothing changes
        const pid = 200 + Object.keys(nodes).length  // the slot now holds a plug-in object, as in Cubase
        nodes[pid] = { t: e.mPluginName, type: 'Plugin', kids: [] }
        nodes[id].kids = [pid]
        return true
      }, resetSlotPlugin: () => {},
    },
  }
}

let midiIn, midiOut, page, driver
const dev = {}, mapping = {}
const api = {
  mDefaults: { getAppName: () => 'MockCubase', mAppVersion: { getVersionString: () => '15.0.20' },
    getNumberOfInsertEffectSlots: () => 16, getNumberOfSendSlots: () => 8, getNumberOfQuickControls: () => 8, getMaxGainFactor: () => 4 },
  makeDeviceDriver() {
    const det = { expectInputNameContains() { return det }, expectOutputNameContains() { return det } }
    driver = {
      mPorts: { makeMidiInput: () => (midiIn = {}), makeMidiOutput: () => (midiOut = { sendMidi: (d, bytes) => out('sx ' + Buffer.from(bytes).toString('hex')) }) },
      makeDetectionUnit: () => ({ detectPortPair: () => det }),
      mSurface: { makeCustomValueVariable: makeCV, makeLabelField: () => ({}) },
      mMapping: { makePage: () => (page = {
        mHostAccess: (() => { const h = hostObj('host'); tdRef = h.mTransport.mTimeDisplay; return h })(),
        makeValueBinding(cv, hv) { valueBindings.push({ cv, hv }); return { setValueTakeOverModeJump() {} } },
        makeCommandBinding(cv, cat, cmd) { cv.command = cat + '/' + cmd; return { canPerform: () => true } },
        makeActionBinding() { return {} },
      }) },
    }
    return driver
  },
}
function out(line) { process.stdout.write(line + '\n') }

const src = fs.readFileSync(scriptPath, 'utf8')
vm.runInNewContext(src, { require: () => api, console: { log: (...a) => log(...a) }, Date: ShiftedDate },
  { filename: scriptPath })

// activation + initial host state
page.mOnActivate(dev, mapping)
const host = page.mHostAccess
const bankZone = host.mMixConsole.makeMixerBankZone('MCP Bank')
;(bankZone.__channels || []).forEach((c, i) => { if (i < names.length && c.mOnTitleChange) c.mOnTitleChange(dev, mapping, names[i]) })
const ioZone = host.mMixConsole.makeMixerBankZone('MCP IO')
;(ioZone.__channels || []).forEach((c, i) => { if (i === 0 && c.mOnTitleChange) c.mOnTitleChange(dev, mapping, 'Stereo Out') })
const sel = host.mTrackSelection.mMixerChannel
sel.mOnTitleChange && sel.mOnTitleChange(dev, mapping, 'Drums')
tdRef.mOnChangeTempoBPM && tdRef.mOnChangeTempoBPM(dev, mapping, 120)
{ const f = assigned_td().mPrimary.mTransportLocator.mOnChange; f && f(dev, mapping, '1. 1. 1.   0', 'Bars+Beats') }
mirrorSeconds(mapping, '1.1.1.0')
// like Cubase, report the states tools check before acting (record, play, cycle, automation, fader) at start
for (const vb of valueBindings) {
  const path = String(vb.hv.__path)
  if (/\.(mRecord|mRecordEnable|mStart|mCycleActive|mAutomationRead|mAutomationWrite|mMute|mSolo|mMetronomeActive)$/.test(path)) setHost(vb.hv, 0)
  else if (/\.ch\d+\.mValue\.mVolume$/.test(path)) setHost(vb.hv, 0.75)
}
let idleOn = true
setInterval(() => { if (idleOn) page.mOnIdle(dev, mapping) }, 5)

const nrpnState = {}
const rl = readline.createInterface({ input: process.stdin })
rl.on('close', () => setTimeout(() => process.exit(0), 100))
rl.on('line', line => {
  const parts = line.trim().split(' ')
  if (parts[0] === 'sx') midiIn.mOnSysex(dev, Array.from(Buffer.from(parts[1], 'hex')))
  else if (parts[0] === 'cc') {
    const ch = +parts[1], cc = +parts[2], v = +parts[3]
    const st = nrpnState[ch] || (nrpnState[ch] = {})
    if (cc === 99) st.msb = v; else if (cc === 98) st.lsb = v; else if (cc === 6) st.dmsb = v
    else if (cc === 38) {
      const cv = nrpnMap[ch + ':' + ((st.msb << 7) | st.lsb)]
      if (cv) cv.setProcessValue(dev, ((st.dmsb << 7) | v) / 16383)
    }
  } else if (parts[0] === 'dd') {
    displayDelay.min = +parts[1]; displayDelay.max = parts[2] !== undefined ? +parts[2] : +parts[1]
  } else if (parts[0] === 'mx') {
    // mx on | mx off | mx sel 0,2 (multi-selection) | mx follow 0 (MIDI Remote selection is ignored) |
    // mx name <i> <title> (rename a track, bank and DirectAccess)
    if (parts[1] === 'on' || parts[1] === 'off') mixer.on = parts[1] === 'on'
    else if (parts[1] === 'sel') mixer.selected = new Set(parts[2].split(',').filter(x => x !== '').map(Number))
    else if (parts[1] === 'follow') mixer.follow = parts[2] !== '0'
    else if (parts[1] === 'arm') mixer.armed = new Set(parts[2].split(',').filter(x => x !== '').map(Number))
    else if (parts[1] === 'armsync') mixer.armSync = parts[2] !== '0'
    else if (parts[1] === 'noarm') mixer.noArm = parts[2] !== '0'  // Record Enable not readable
    else if (parts[1] === 'solo') mixer.soloed = new Set(parts[2].split(',').filter(x => x !== '').map(Number))
    else if (parts[1] === 'nosolo') mixer.noSolo = parts[2] !== '0'  // Solo not readable
    else if (parts[1] === 'active') mixer.active = +parts[2]  // the channel behind root "selected"

    else if (parts[1] === 'name') {
      names[+parts[2]] = parts.slice(3).join(' ')
      const c = (bankZone.__channels || [])[+parts[2]]
      c && c.mOnTitleChange && c.mOnTitleChange(dev, mapping, names[+parts[2]])
    }
    out('ok')
  } else if (parts[0] === 'pb') {
    if (parts[1] === 'halt') playback.halt = +parts[2]
    else if (parts[1] === 'loop') playback.loop = +parts[2]
    else if (parts[1] === 'skip') playback.skip = { bars: +parts[2], at: +parts[3] }
    else if (parts[1] === 'late') playback.late = +parts[2]
    else if (parts[1] === 'lag') playback.lag = +parts[2]
    else if (parts[1] === 'off') { playback.halt = null; playback.loop = null; playback.skip = null; playback.late = 0; playback.lag = 0 }
    out('ok')
  } else if (parts[0] === 'idle') {
    // idle 0 | idle 1: stop / resume Cubase's idle callback (a busy Cubase, a modal dialog)
    idleOn = parts[1] !== '0'
    out('ok')
  } else if (parts[0] === 'slow') {
    slow[parts.slice(2).join(' ')] = +parts[1]
    out('ok')
  } else if (parts[0] === 'secs') {
    secondsMode = parts[1] === 'off' ? null : { bpb: +parts[1], offset: +(parts[2] || 0) }
    out('ok')
  } else if (parts[0] === 'clock') {
    clockOffset = +parts[1]
    out('ok')
  } else if (parts[0] === 'fail') {
    failing.add(parts.slice(1).join(' '))
    out('ok')
  } else if (parts[0] === 'q') {
    out('info ' + JSON.stringify({ executed, actionsTriggered, tempo, daWrites: daWrites.length }))
  }
})
