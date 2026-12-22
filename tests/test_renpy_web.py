#!/usr/bin/env python3
"""Unit and build verification tests for renpy-web."""

import ast
import hashlib
import importlib.util
import os
import pickle
import subprocess
import sys
import tempfile
import threading
import types
import unittest
import zipfile

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(REPO_ROOT, "src"))
sys.path.insert(0, os.path.join(REPO_ROOT, "scripts"))

import retrom_main
import engine_patches


class TestSaveDirectoryCanonicalization(unittest.TestCase):
    def test_sanitize_save_relpath_cases(self):
        self.assertEqual(retrom_main._sanitize_save_relpath(None), "_default")
        self.assertEqual(retrom_main._sanitize_save_relpath(""), "_default")
        self.assertEqual(retrom_main._sanitize_save_relpath("///"), "_default")
        self.assertEqual(retrom_main._sanitize_save_relpath(".."), "_default")
        self.assertEqual(retrom_main._sanitize_save_relpath("game\\saves"), "game/saves")
        self.assertEqual(retrom_main._sanitize_save_relpath("C:\\foo:bar\\../baz"), "C_/foo_bar/baz")
        self.assertEqual(retrom_main._sanitize_save_relpath("NoctellaObservatory-GalGod"), "NoctellaObservatory-GalGod")
        self.assertEqual(retrom_main._sanitize_save_relpath("The_White_Night_In_Late_Summer-1683079566"), "The_White_Night_In_Late_Summer-1683079566")
        self.assertEqual(retrom_main._sanitize_save_relpath("RunawayDemonBride"), "RunawayDemonBride")

    def test_canonical_savedir_prefix(self):
        self.assertEqual(retrom_main._canonical_savedir(None), "/home/web_user/.renpy/_default")
        self.assertEqual(retrom_main._canonical_savedir("game\\saves"), "/home/web_user/.renpy/game/saves")
        self.assertEqual(retrom_main._canonical_savedir("RunawayDemonBride"), "/home/web_user/.renpy/RunawayDemonBride")

    def test_path_to_saves_is_top_level_picklable_and_installed_post_backup(self):
        # Must be picklable across pickle protocols (Ren'Py Backup.backup() pickles renpy.__main__ attrs)
        for proto in range(0, pickle.HIGHEST_PROTOCOL + 1):
            blob = pickle.dumps(retrom_main._retrom_path_to_saves, protocol=proto)
            self.assertIs(pickle.loads(blob), retrom_main._retrom_path_to_saves)
        self.assertEqual(retrom_main._retrom_path_to_saves("/game", "game\\saves"), "/home/web_user/.renpy/game/saves")
        # Ensure main() does NOT mutate renpy_entry.path_to_saves before renpy.import_all() / Backup.backup()
        src_path = os.path.join(REPO_ROOT, "src", "retrom_main.py")
        with open(src_path, "r", encoding="utf-8") as f:
            source = f.read()
        main_body = source.split("def main():", 1)[1]
        self.assertNotIn("renpy_entry.path_to_saves", main_body)
        self.assertIn("renpy.__main__.path_to_saves = _retrom_path_to_saves", source.split("def main():", 1)[0])


class TestSwappedRpaDetection(unittest.TestCase):
    def test_standard_rpa_left_unchanged(self):
        hdr = b"RPA-3.0 00000000000003e8 12345678\n"  # idx_off = 1000
        idx = {
            "a.rpyc": [(34, 200, b"")],
            "b.rpyc": [(234, 300, b"")],
            "c.rpyc": [(534, 466, b"")],
        }
        out = retrom_main._maybe_fix_swapped_rpa_index(idx, hdr)
        self.assertEqual(out, idx)

    def test_swapped_rpa_detected_and_fixed(self):
        hdr = b"RPA-3.0 00000000000003e8 12345678\n"  # idx_off = 1000
        # Tuples stored as (dlen, offset, start)
        swapped = {
            "a.rpyc": [(200, 34, b"")],
            "b.rpyc": [(300, 234, b"")],
            "c.rpyc": [(466, 534, b"")],
        }
        out = retrom_main._maybe_fix_swapped_rpa_index(swapped, hdr)
        self.assertEqual(
            out,
            {
                "a.rpyc": [(34, 200, b"")],
                "b.rpyc": [(234, 300, b"")],
                "c.rpyc": [(534, 466, b"")],
            },
        )

    def test_single_file_standard_rpa_preserved(self):
        hdr = b"RPA-3.0 00000000000008e3 12345678\n"  # idx_off = 2275
        idx = {"only.rpyc": [(51, 2224, b"")]}
        out = retrom_main._maybe_fix_swapped_rpa_index(idx, hdr)
        self.assertEqual(out, idx)


class TestThreadingCompat(unittest.TestCase):
    def test_compat_timer_installed_when_missing(self):
        fake_threading = types.ModuleType("threading")

        class FakeEvent(object):
            def __init__(self):
                self._flag = False

            def set(self):
                self._flag = True

            def is_set(self):
                return self._flag

        class FakeThread(object):
            def __init__(self, target=None):
                self._target = target

            def start(self):
                raise RuntimeError("can't start new thread")

        fake_threading.Event = FakeEvent
        fake_threading.Thread = FakeThread
        fake_threading.current_thread = lambda: "main"

        orig_threading = sys.modules["threading"]
        sys.modules["threading"] = fake_threading
        try:
            retrom_main._install_web_compat()
            self.assertTrue(hasattr(fake_threading, "Timer"))
            self.assertTrue(hasattr(fake_threading, "Semaphore"))
            self.assertTrue(hasattr(fake_threading, "BoundedSemaphore"))
            self.assertEqual(fake_threading.active_count(), 1)
            self.assertEqual(fake_threading.activeCount(), 1)

            called = []
            t = fake_threading.Timer(0, lambda x, y=0: called.append((x, y)), [10], {"y": 20})
            t.start()
            self.assertEqual(called, [(10, 20)])

            called2 = []
            t2 = fake_threading.Timer(0, lambda: called2.append(1))
            t2.cancel()
            t2.start()
            self.assertEqual(called2, [])
        finally:
            sys.modules["threading"] = orig_threading


class TestUnsupportedVideoHeaderDetection(unittest.TestCase):
    def test_identifies_browser_unsupported_containers(self):
        # MPEG-1/2 PS (铜刀银剑 gui/main_menu.mpg, Singing Iris mov1.mpg, 海蓝星之梦 .mpeg)
        self.assertTrue(retrom_main._is_browser_unsupported_video_header(b"\x00\x00\x01\xba\x21\x00\x01\x00"))
        # MPEG-1/2 ES
        self.assertTrue(retrom_main._is_browser_unsupported_video_header(b"\x00\x00\x01\xb3\x28\x01\xe0\x00"))
        # RIFF AVI
        self.assertTrue(retrom_main._is_browser_unsupported_video_header(b"RIFF\x12\x34\x56\x78AVI LIST"))
        # ASF / WMV
        self.assertTrue(retrom_main._is_browser_unsupported_video_header(b"\x30\x26\xb2\x75\x8e\x66\xcf\x11\xa6\xd9"))
        # FLV
        self.assertTrue(retrom_main._is_browser_unsupported_video_header(b"FLV\x01\x05\x00\x00\x00\x09"))

    def test_preserves_browser_playable_containers(self):
        # WebM / Matroska EBML
        self.assertFalse(retrom_main._is_browser_unsupported_video_header(b"\x1a\x45\xdf\xa3\x9f\x42\x86\x81"))
        # MP4 ISOM
        self.assertFalse(retrom_main._is_browser_unsupported_video_header(b"\x00\x00\x00\x1cftypisom\x00\x00\x02\x00"))
        # Ogg Theora/Vorbis
        self.assertFalse(retrom_main._is_browser_unsupported_video_header(b"OggS\x00\x02\x00\x00\x00\x00\x00\x00"))
        # RIFF WAVE (audio, not AVI)
        self.assertFalse(retrom_main._is_browser_unsupported_video_header(b"RIFF\x12\x34\x56\x78WAVEfmt "))
        # Empty / None
        self.assertFalse(retrom_main._is_browser_unsupported_video_header(b""))
        self.assertFalse(retrom_main._is_browser_unsupported_video_header(None))


class TestStartupCooperativeYielder(unittest.TestCase):
    def test_startup_yielder_yields_periodically_and_stops_cleanly(self):
        sleeps = []
        fake_clock = [0.0]

        class FakeEmscripten(object):
            def sleep(self, ms):
                sleeps.append(ms)
                fake_clock[0] += 0.004

        orig_em = retrom_main.emscripten
        orig_mono = retrom_main._monotonic
        retrom_main.emscripten = FakeEmscripten()
        retrom_main._monotonic = lambda: fake_clock[0]
        try:
            retrom_main._stop_startup_yielder()
            retrom_main._start_startup_yielder()
            self.assertTrue(retrom_main._startup_yield_active[0])
            if hasattr(sys, "monitoring"):
                self.assertIsNotNone(retrom_main._startup_yield_tool_id[0])

            def step():
                fake_clock[0] += 0.0002

            # Run enough Python calls to cross multiple 512-call / 80ms intervals
            for _ in range(2048):
                step()

            self.assertGreaterEqual(len(sleeps), 3)
            self.assertTrue(all(ms == 1 for ms in sleeps))

            # Explicit _maybe_startup_yield obeys 80ms interval and yields when due
            before = len(sleeps)
            fake_clock[0] += 0.100
            self.assertTrue(retrom_main._maybe_startup_yield())
            self.assertEqual(len(sleeps), before + 1)

            # Stopping disables all monitoring and future yields (0 gameplay overhead)
            retrom_main._stop_startup_yielder()
            self.assertFalse(retrom_main._startup_yield_active[0])
            self.assertIsNone(retrom_main._startup_yield_tool_id[0])
            stopped_count = len(sleeps)
            for _ in range(2048):
                step()
            fake_clock[0] += 1.0
            self.assertFalse(retrom_main._maybe_startup_yield())
            self.assertEqual(len(sleeps), stopped_count)
        finally:
            retrom_main._stop_startup_yielder()
            retrom_main.emscripten = orig_em
            retrom_main._monotonic = orig_mono

    def test_startup_yielder_helpers_are_picklable(self):
        for fn in (
            retrom_main._retrom_noop_method,
            retrom_main._install_emscripten_sleep_hook,
            retrom_main._maybe_startup_yield,
            retrom_main._note_startup_yielded,
            retrom_main._on_monitoring_py_start,
            retrom_main._start_startup_yielder,
            retrom_main._stop_startup_yielder,
        ):
            blob = pickle.dumps(fn)
            self.assertIs(pickle.loads(blob), fn)

    def test_web_skips_window_icon_and_stops_yielder_after_first_frame(self):
        self.assertIsNone(retrom_main._retrom_noop_method(object()))
        src_path = os.path.join(REPO_ROOT, "src", "retrom_main.py")
        with open(src_path, "r", encoding="utf-8") as f:
            source = f.read()
        self.assertIn("rpy_dcore.Interface.set_icon = _retrom_noop_method", source)
        self.assertIn("rpy_dcore.Interface.after_first_frame = _retrom_after_first_frame", source)
        self.assertNotIn("rpy_dcore.Interface.start = _retrom_iface_start", source)
        self.assertNotIn("rpy_presplash.end = _retrom_presplash_end", source)

    def test_emscripten_sleep_dedup_suppresses_redundant_post_raf_sleep0(self):
        calls = []
        fake_clock = [10.0]

        class FakeEmscripten(object):
            def sleep(self, ms):
                calls.append(ms)
                fake_clock[0] += 0.0167 if ms == 0 else 0.004

        orig_em = retrom_main.emscripten
        orig_mono = retrom_main._monotonic
        orig_saved = retrom_main._orig_em_sleep[0]
        orig_last = retrom_main._last_browser_sleep_at[0]
        orig_sup = retrom_main._suppress_redundant_sleep0[0]

        retrom_main.emscripten = FakeEmscripten()
        retrom_main._monotonic = lambda: fake_clock[0]
        retrom_main._orig_em_sleep[0] = None
        retrom_main._last_browser_sleep_at[0] = 0.0
        retrom_main._suppress_redundant_sleep0[0] = False
        try:
            retrom_main._install_emscripten_sleep_hook()

            # 1. draw_screen() sleep(0) is NEVER suppressed (waits for rAF and stamps clock)
            retrom_main.emscripten.sleep(0)
            self.assertEqual(calls, [0])

            # 2. Immediate event_poll() sleep(0) within 8ms cooldown IS suppressed (0ms clamp)
            retrom_main._suppress_redundant_sleep0[0] = True
            fake_clock[0] += 0.0005
            retrom_main.emscripten.sleep(0)
            self.assertEqual(calls, [0])

            # 3. event_wait() sleep(1) is NEVER suppressed (keeps idle polling responsive)
            retrom_main.emscripten.sleep(1)
            self.assertEqual(calls, [0, 1])

            # 4. After >= 8ms without a sleep, event_poll() sleep(0) yields again (no hang)
            fake_clock[0] += 0.010
            retrom_main.emscripten.sleep(0)
            self.assertEqual(calls, [0, 1, 0])
        finally:
            retrom_main.emscripten = orig_em
            retrom_main._monotonic = orig_mono
            retrom_main._orig_em_sleep[0] = orig_saved
            retrom_main._last_browser_sleep_at[0] = orig_last
            retrom_main._suppress_redundant_sleep0[0] = orig_sup


class TestPython2SyntaxCompat(unittest.TestCase):
    def test_retrom_main_avoids_py3_only_syntax(self):
        src_path = os.path.join(REPO_ROOT, "src", "retrom_main.py")
        with open(src_path, "r", encoding="utf-8") as f:
            source = f.read()
        tree = ast.parse(source, filename=src_path)
        for node in ast.walk(tree):
            self.assertNotIsInstance(node, ast.JoinedStr, "f-strings break Python 2.7 (renpy7)")
            self.assertNotIsInstance(node, ast.AnnAssign, "variable annotations break Python 2.7")
            self.assertNotIsInstance(node, ast.Nonlocal, "nonlocal breaks Python 2.7")
            if isinstance(node, ast.FunctionDef):
                self.assertIsNone(node.returns, "return annotations break Python 2.7")
                for arg in node.args.args:
                    self.assertIsNone(arg.annotation, "arg annotations break Python 2.7")


class TestDeterministicBuildAndPatches(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmpdir = tempfile.mkdtemp(prefix="renpy-web-test-")
        res = subprocess.run(
            ["node", os.path.join(REPO_ROOT, "scripts", "build.mjs"), "--output", cls.tmpdir],
            capture_output=True,
            text=True,
            check=True,
        )
        cls.build_stdout = res.stdout

    @classmethod
    def tearDownClass(cls):
        import shutil
        shutil.rmtree(cls.tmpdir, ignore_errors=True)

    def test_engine8_and_engine7_patched_files_valid(self):
        for rel_zip, is_r8 in [("renpy8/engine8.zip", True), ("renpy7/engine7.zip", False)]:
            zpath = os.path.join(self.tmpdir, rel_zip)
            self.assertTrue(os.path.isfile(zpath), "Missing %s" % rel_zip)
            with zipfile.ZipFile(zpath, "r") as zf:
                # 1. _audio.js syntax check via node --check & semantic assertions
                audio_js = zf.read("renpy/common/_audio.js").decode("utf-8-sig")
                self.assertNotIn("Videos must not be stored in game.zip.", audio_js)
                self.assertIn("URL.createObjectURL", audio_js)
                self.assertIn("URL.revokeObjectURL", audio_js)
                self.assertIn("_retromHandleVideoError", audio_js)
                self.assertIn("_retromParkUnsupportedVideo", audio_js)
                self.assertIn("_retromSkipUnsupportedVideo", audio_js)
                self.assertIn("_retromIsVideoFailed", audio_js)
                tmp_js = os.path.join(self.tmpdir, "check_%s.js" % ("8" if is_r8 else "7"))
                with open(tmp_js, "w", encoding="utf-8") as f:
                    f.write(audio_js)
                chk = subprocess.run(["node", "--check", tmp_js], capture_output=True, text=True)
                self.assertEqual(chk.returncode, 0, "node --check failed for %s: %s" % (rel_zip, chk.stderr))

                # 2. webaudio.py syntax & renpyAudio guard
                webaudio_py = zf.read("renpy/audio/webaudio.py").decode("utf-8-sig")
                ast.parse(webaudio_py, filename="webaudio.py")
                self.assertIn("typeof renpyAudio !== 'undefined'", webaudio_py)
                self.assertNotIn('emscripten.run_script("renpyAudio.', webaudio_py)

                # 3. 00keymap.rpy _keymap_list.remove never raises ValueError
                keymap_rpy = zf.read("renpy/common/00keymap.rpy").decode("utf-8-sig")
                self.assertNotIn("if config.developer:\n                    raise", keymap_rpy)

                # 4. script.py syntax & legacy digest + fallback
                script_py = zf.read("renpy/script.py").decode("utf-8-sig")
                ast.parse(script_py, filename="script.py")
                self.assertIn("_rpy_valid_digests", script_py)
                self.assertIn("del renpy.parser.parse_errors[_prev_pe:]", script_py)

                # 5. main.py included and matches src/retrom_main.py
                with open(os.path.join(REPO_ROOT, "src", "retrom_main.py"), "rb") as f:
                    expected_main = f.read()
                self.assertEqual(zf.read("main.py"), expected_main)

    def test_patched_audio_js_video_behavior(self):
        harness = r"""
const fs = require('fs');
const vm = require('vm');
const assert = require('assert');

const audioJs = fs.readFileSync(process.argv[2], 'utf8');
const revoked = [];
const warnings = [];
let createdBlobs = 0;
let readCalls = 0;
let playMode = 'ok';

const makeGain = () => ({ gain: { value: 1, setValueAtTime() {}, linearRampToValueAtTime() {}, cancelScheduledValues() {} }, connect() {}, disconnect() {} });
const makePanner = () => ({ pan: { value: 0, setValueAtTime() {}, linearRampToValueAtTime() {}, cancelScheduledValues() {} }, connect() {}, disconnect() {} });

const sandbox = {
  console: { log() {}, info() {}, warn(...a) { warnings.push(a.join(' ')); }, debug() {} },
  window: { location: 'http://localhost/' },
  speechSynthesis: { getVoices: () => [], cancel() {}, speak() {} },
  HTMLVideoElement: { prototype: {} },
  AudioContext: class {
    constructor() { this.state = 'running'; this.currentTime = 0; this.destination = { channelCount: 2 }; }
    createGain() { return makeGain(); }
    createStereoPanner() { return makePanner(); }
    createMediaElementSource() { return { connect() {}, disconnect() {} }; }
    decodeAudioData(buf, ok) { ok({ duration: 1 }); }
    resume() { return Promise.resolve(); }
  },
  Blob: class { constructor(parts, opts) { this.parts = parts; this.type = opts && opts.type || ''; } },
  URL: Object.assign(function(u) { return new global.URL(u); }, {
    createObjectURL(blob) { createdBlobs += 1; return `blob:test/${createdBlobs}:${blob.type}`; },
    revokeObjectURL(u) { revoked.push(u); },
  }),
  FS: { readFile(p) { readCalls += 1; if (p === '/missing.webm') throw new Error('ENOENT'); return new Uint8Array([1, 2, 3, 4]); } },
  Module: { print() {} },
  setTimeout,
  clearTimeout,
  performance: { now: () => 0 },
  document: {
    body: {
      children: [],
      appendChild(el) { el.parentElement = this; this.children.push(el); },
      removeChild(el) { el.parentElement = null; },
      addEventListener() {},
      removeEventListener() {},
    },
    createElement(tag) {
      const listeners = {};
      const attrs = {};
      const el = {
        tag,
        style: {},
        muted: false,
        loop: false,
        currentTime: 0,
        parentElement: null,
        get src() { return attrs.src || ''; },
        set src(v) { attrs.src = String(v); },
        getAttribute(k) { return Object.prototype.hasOwnProperty.call(attrs, k) ? attrs[k] : null; },
        removeAttribute(k) { delete attrs[k]; },
        addEventListener(ev, fn) { (listeners[ev] ||= []).push(fn); },
        emit(ev, payload) { for (const fn of (listeners[ev] || [])) fn(payload || {}); },
        pause() {},
        load() {},
        play() {
          if (playMode === 'ok') return Promise.resolve();
          if (playMode === 'unsupported') {
            const err = new Error('unsupported'); err.name = 'NotSupportedError';
            return Promise.reject(err);
          }
          if (playMode === 'autoplay_then_muted') {
            if (!el.muted) { const err = new Error('blocked'); err.name = 'NotAllowedError'; return Promise.reject(err); }
            return Promise.resolve();
          }
          return Promise.resolve();
        },
      };
      return el;
    },
  },
};
sandbox.globalThis = sandbox;
vm.createContext(sandbox);
vm.runInContext(audioJs, sandbox);
// Minimal filter stub (normally in _audio_filter.js)
sandbox.renpyAudio.getFilter = () => null;
sandbox.renpyAudio.connectFilter = () => {};
sandbox.renpyAudio.disconnectFilter = () => {};

(async () => {
  const ra = sandbox.renpyAudio;
  // 1. Staged MEMFS video queues cleanly via Blob URL and stops cleanly with revocation
  ra.set_video(0, 1, false, 'Click');
  ra.queue(0, '/tmp/_retrom_media/m_1.webm', 'movies/op.webm', false, 0, false, 0, -1, 1.0, 0, null);
  assert.strictEqual(ra.queue_depth(0), 1);
  assert.strictEqual(createdBlobs, 1);
  ra.stop(0);
  assert.strictEqual(ra.queue_depth(0), 0);
  assert.strictEqual(revoked.length, 1);
  assert.ok(revoked[0].startsWith('blob:test/1:video/webm'));

  // 2. Unsupported codec (e.g. .mkv NotSupportedError) degrades gracefully and empties channel
  playMode = 'unsupported';
  ra.queue(0, '/tmp/_retrom_media/m_2.mkv', 'movies/OP.mkv', false, 0, false, 0, -1, 1.0, 0, null);
  await new Promise(r => setImmediate(r));
  await new Promise(r => setImmediate(r));
  assert.strictEqual(ra.queue_depth(0), 0);
  assert.strictEqual(revoked.length, 2);

  // 3. NotAllowedError retries muted without crashing
  playMode = 'autoplay_then_muted';
  ra.queue(0, '/tmp/_retrom_media/m_3.webm', 'video/logo.webm', false, 0, false, 0, -1, 1.0, 0, null);
  await new Promise(r => setImmediate(r));
  await new Promise(r => setImmediate(r));
  assert.strictEqual(ra.queue_depth(0), 1);
  ra.stop(0);
  assert.strictEqual(ra.queue_depth(0), 0);
  assert.strictEqual(revoked.length, 3);

  // 4. Looping unsupported video parks silent sentinel (queue_depth=2) to prevent infinite Channel.periodic retries
  playMode = 'unsupported';
  const warnsBeforeLoop = warnings.length;
  const blobsBeforeLoop = createdBlobs;
  const readsBeforeLoop = readCalls;
  ra.set_video(1, 1, true, 'Click');
  ra.queue(1, '/tmp/_retrom_media/m_4.mpg', 'gui/main_menu.mpg', false, 0, false, 0, -1, 1.0, 0, null);
  await new Promise(r => setImmediate(r));
  await new Promise(r => setImmediate(r));
  assert.strictEqual(ra.queue_depth(1), 2);
  assert.strictEqual(ra.playing_name(1), 'gui/main_menu.mpg');
  assert.strictEqual(ra.get_pos(1), 0);
  assert.strictEqual(ra.video_ready(1), false);
  assert.strictEqual(ra._retromIsVideoFailed('gui/main_menu.mpg'), true);
  assert.strictEqual(warnings.length, warnsBeforeLoop + 1);
  assert.strictEqual(revoked.length, 4);

  // Re-queuing the already-failed looping video does zero FS reads, zero Blobs, zero extra warnings
  ra.queue(1, '/tmp/_retrom_media/m_4.mpg', 'gui/main_menu.mpg', false, 0, false, 0, -1, 1.0, 0, null);
  assert.strictEqual(ra.queue_depth(1), 2);
  assert.strictEqual(createdBlobs, blobsBeforeLoop + 1);
  assert.strictEqual(readCalls, readsBeforeLoop + 1);
  assert.strictEqual(warnings.length, warnsBeforeLoop + 1);

  // Stopping channel clears sentinel cleanly
  ra.stop(1);
  assert.strictEqual(ra.queue_depth(1), 0);

  // 5. Python-side pre-skip (_retromSkipUnsupportedVideo): parks depth=2 when looping, depth=0 when one-shot
  const warnsBeforePreSkip = warnings.length;
  ra.set_video(2, 1, true, 'Click');
  ra._retromSkipUnsupportedVideo(2, 'gui/bg_loop.mpg');
  assert.strictEqual(ra.queue_depth(2), 2);
  assert.strictEqual(ra._retromIsVideoFailed('gui/bg_loop.mpg'), true);
  assert.strictEqual(warnings.length, warnsBeforePreSkip);
  ra.stop(2);
  assert.strictEqual(ra.queue_depth(2), 0);

  ra.set_video(3, 1, false, 'Click');
  ra._retromSkipUnsupportedVideo(3, 'movies/cutscene.mpg');
  assert.strictEqual(ra.queue_depth(3), 0);
  assert.strictEqual(ra._retromIsVideoFailed('movies/cutscene.mpg'), true);
  assert.strictEqual(warnings.length, warnsBeforePreSkip);
})().catch(err => { console.error(err); process.exit(1); });
"""
        harness_path = os.path.join(self.tmpdir, "test_audio_harness.js")
        with open(harness_path, "w", encoding="utf-8") as f:
            f.write(harness)
        for rel_zip, tag in [("renpy8/engine8.zip", "8"), ("renpy7/engine7.zip", "7")]:
            with zipfile.ZipFile(os.path.join(self.tmpdir, rel_zip), "r") as zf:
                audio_js = zf.read("renpy/common/_audio.js").decode("utf-8-sig")
            js_path = os.path.join(self.tmpdir, "runtime_audio_%s.js" % tag)
            with open(js_path, "w", encoding="utf-8") as f:
                f.write(audio_js)
            res = subprocess.run(["node", harness_path, js_path], capture_output=True, text=True)
            self.assertEqual(res.returncode, 0, "Audio harness failed for %s:\n%s\n%s" % (rel_zip, res.stdout, res.stderr))

    def test_build_is_deterministic(self):
        tmpdir2 = tempfile.mkdtemp(prefix="renpy-web-det-")
        try:
            subprocess.run(
                ["node", os.path.join(REPO_ROOT, "scripts", "build.mjs"), "--output", tmpdir2],
                capture_output=True,
                text=True,
                check=True,
            )
            with open(os.path.join(self.tmpdir, "build.json"), "rb") as f1, open(
                os.path.join(tmpdir2, "build.json"), "rb"
            ) as f2:
                self.assertEqual(f1.read(), f2.read())
        finally:
            import shutil
            shutil.rmtree(tmpdir2, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
