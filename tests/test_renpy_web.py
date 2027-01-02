#!/usr/bin/env python3
"""Unit and build verification tests for renpy-web."""

import ast
import hashlib
import importlib.util
import io
import json
import os
import pickle
import struct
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
            retrom_main._nfc_lower,
            retrom_main._install_startup_yield_hook,
            retrom_main._install_emscripten_sleep_hook,
            retrom_main._maybe_startup_yield,
            retrom_main._note_startup_yielded,
            retrom_main._on_monitoring_py_start,
            retrom_main._start_startup_yielder,
            retrom_main._stop_startup_yielder,
        ):
            blob = pickle.dumps(fn)
            self.assertIs(pickle.loads(blob), fn)

    def test_startup_yield_hook_wraps_class_and_module_and_restores_on_stop(self):
        sleeps = []
        fake_clock = [0.0]

        class FakeEmscripten(object):
            def sleep(self, ms):
                sleeps.append(ms)
                fake_clock[0] += 0.002

        class FakeContext(object):
            def __init__(self):
                self.ran = 0

            def run(self, node):
                self.ran += 1
                fake_clock[0] += 0.050
                return node

        class FakeMod(object):
            calls = 0

        def fake_plog(level, msg):
            FakeMod.calls += 1
            fake_clock[0] += 0.030

        FakeMod.plog = fake_plog
        orig_ctx_run = FakeContext.__dict__["run"]
        orig_em = retrom_main.emscripten
        orig_mono = retrom_main._monotonic
        retrom_main.emscripten = FakeEmscripten()
        retrom_main._monotonic = lambda: fake_clock[0]
        try:
            retrom_main._stop_startup_yielder()
            retrom_main._start_startup_yielder()
            self.assertTrue(retrom_main._install_startup_yield_hook(FakeContext, "run", stride=1))
            self.assertTrue(retrom_main._install_startup_yield_hook(FakeMod, "plog", stride=2))
            self.assertIsNot(FakeContext.__dict__["run"], orig_ctx_run)
            self.assertIsNot(FakeMod.plog, fake_plog)

            ctx = FakeContext()
            for i in range(4):
                self.assertEqual(ctx.run(i), i)
            for _ in range(6):
                FakeMod.plog(1, "x")
            self.assertEqual(ctx.ran, 4)
            self.assertEqual(FakeMod.calls, 6)
            self.assertEqual(len(sleeps), 3)

            # Stopping restores every wrapped class method and module function cleanly
            retrom_main._stop_startup_yielder()
            self.assertIs(FakeContext.__dict__["run"], orig_ctx_run)
            self.assertIs(FakeMod.plog, fake_plog)
            self.assertEqual(retrom_main._nfc_lower("Game/Voice/A01.OGG"), "game/voice/a01.ogg")
            self.assertEqual(retrom_main._nfc_lower("Game/Cafe\u0301.png"), "game/caf\u00e9.png")
        finally:
            retrom_main._stop_startup_yielder()
            retrom_main.emscripten = orig_em
            retrom_main._monotonic = orig_mono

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
            if hasattr(ast, "NamedExpr"):
                self.assertNotIsInstance(node, ast.NamedExpr, "walrus operator breaks Python 2.7")
            self.assertNotIsInstance(node, ast.YieldFrom, "yield from breaks Python 2.7")
            self.assertNotIsInstance(node, ast.AsyncFunctionDef, "async def breaks Python 2.7")
            self.assertNotIsInstance(node, ast.Await, "await breaks Python 2.7")
            if isinstance(node, ast.Raise):
                self.assertIsNone(node.cause, "raise ... from ... breaks Python 2.7")
            if isinstance(node, ast.FunctionDef):
                self.assertIsNone(node.returns, "return annotations break Python 2.7")
                self.assertEqual(node.args.kwonlyargs, [], "keyword-only args break Python 2.7")
                for arg in node.args.args:
                    self.assertIsNone(arg.annotation, "arg annotations break Python 2.7")


class TestRetromTextHookAndCjkFont(unittest.TestCase):
    def setUp(self):
        self._saved_em = retrom_main.emscripten
        self._saved_hook = retrom_main._active_texthook[0]
        self._saved_origs = dict(retrom_main._texthook_originals)
        self._saved_loader = retrom_main._cjk_font_loader_name[0]
        self._saved_abs = retrom_main._cjk_font_abs_path[0]
        self._saved_memfs = dict(retrom_main._retrom_memfs_font_paths)
        self._saved_sc_cache = dict(retrom_main._font_sc_support_cache)
        self._saved_modules = {
            k: sys.modules.get(k)
            for k in (
                "renpy",
                "renpy.game",
                "renpy.config",
                "renpy.store",
                "renpy.character",
                "renpy.exports",
                "renpy.exports.menuexports",
                "renpy.text",
                "renpy.text.font",
                "renpy.translation",
                "renpy.style",
                "renpy.loader",
            )
        }
        self._reset_hook_state()

    def tearDown(self):
        retrom_main.emscripten = self._saved_em
        retrom_main._active_texthook[0] = self._saved_hook
        retrom_main._texthook_originals.clear()
        retrom_main._texthook_originals.update(self._saved_origs)
        retrom_main._cjk_font_loader_name[0] = self._saved_loader
        retrom_main._cjk_font_abs_path[0] = self._saved_abs
        retrom_main._retrom_memfs_font_paths.clear()
        retrom_main._retrom_memfs_font_paths.update(self._saved_memfs)
        retrom_main._font_sc_support_cache.clear()
        retrom_main._font_sc_support_cache.update(self._saved_sc_cache)
        for k, v in self._saved_modules.items():
            if v is None:
                sys.modules.pop(k, None)
            else:
                sys.modules[k] = v

    def _reset_hook_state(self):
        retrom_main.emscripten = None
        retrom_main._active_texthook[0] = None
        retrom_main._texthook_originals.clear()
        retrom_main._cjk_font_loader_name[0] = None
        retrom_main._cjk_font_abs_path[0] = None
        retrom_main._retrom_memfs_font_paths.clear()
        retrom_main._font_sc_support_cache.clear()

    def _install_fake_renpy(self, is_renpy8=True):
        renpy_mod = types.ModuleType("renpy")
        game_mod = types.ModuleType("renpy.game")
        config_mod = types.ModuleType("renpy.config")
        store_mod = types.ModuleType("renpy.store")
        char_mod = types.ModuleType("renpy.character")
        exports_mod = types.ModuleType("renpy.exports")
        menuexports_mod = types.ModuleType("renpy.exports.menuexports")
        text_mod = types.ModuleType("renpy.text")
        font_mod = types.ModuleType("renpy.text.font")
        tl_mod = types.ModuleType("renpy.translation")
        style_mod = types.ModuleType("renpy.style")
        loader_mod = types.ModuleType("renpy.loader")

        class Say(object):
            def __init__(self, filename="game/script.rpy"):
                self.filename = filename

        class Menu(object):
            def __init__(self, filename="game/script.rpy"):
                self.filename = filename

        class FakeContext(object):
            def __init__(self):
                self.translate_identifier = None
                self.current = None

        class FakeScript(object):
            def __init__(self):
                self.nodes = {}

            def lookup(self, name):
                return self.nodes.get(name)

        ctx = FakeContext()
        script = FakeScript()
        game_mod.post_init = []
        game_mod.context = lambda: ctx
        game_mod.script = script

        config_mod.say_menu_text_filter = None
        if is_renpy8:
            config_mod.use_menu_text_filter = True
        config_mod.replace_text = None
        config_mod.after_load_callbacks = []
        config_mod.change_language_callbacks = []
        config_mod.font_replacement_map = {}
        config_mod.font_name_map = {}
        config_mod.force_archives = False
        config_mod.post_init_calls = []

        def fake_config_post_init():
            config_mod.post_init_calls.append("ran")

        config_mod.post_init = fake_config_post_init

        class FakeStyleObj(object):
            def __init__(self, font="DejaVuSans.ttf"):
                self.font = font

        class FakeStyleNS(object):
            def __init__(self):
                self.default = FakeStyleObj("GameJP.ttf")

        class FakeGuiNS(object):
            def __init__(self):
                self.text_font = "GameJP.ttf"
                self.name_text_font = "GameNameJP.ttf"
                self.interface_text_font = "GameUI.ttf"
                self.system_font = None
                self.emoji_font = "TwemojiCOLRv0.woff2"
                self.text_size = 24

        store_mod.style = FakeStyleNS()
        store_mod.gui = FakeGuiNS()

        style_mod.rebuilds = []
        style_mod.rebuild = lambda: style_mod.rebuilds.append(1)

        class FakeDTT(object):
            def __init__(self, text):
                self.text = text

        say_records = []

        def fake_display_say(who, what, show_function=None, interact=True, dtt=None, **kwargs):
            say_records.append((who, what, dtt.text if dtt is not None else None))
            return (who, what)

        class FakeADVCharacter(object):
            def __init__(self, name=None, who_prefix="", who_suffix="", what_prefix="", what_suffix=""):
                self.name = name
                self.who_prefix = who_prefix
                self.who_suffix = who_suffix
                self.what_prefix = what_prefix
                self.what_suffix = what_suffix

            def __str__(self):
                return str(self.name or "")

            def prefix_suffix(self, thing, prefix, body, suffix):
                return prefix + body + suffix

            def __call__(self, what, interact=True, _call_done=True, multiple=None, **kwargs):
                who = self.name
                if who is not None:
                    who = self.prefix_suffix("who", self.who_prefix, who, self.who_suffix)
                what = self.prefix_suffix("what", self.what_prefix, what, self.what_suffix)
                dtt = FakeDTT(what)
                return char_mod.display_say(who, what, None, interact=interact, dtt=dtt)

        char_mod.DialogueTextTags = FakeDTT
        char_mod.ADVCharacter = FakeADVCharacter
        char_mod.display_say = fake_display_say
        char_mod.say_records = say_records

        menu_records = []

        def fake_display_menu(items, **kwargs):
            menu_records.append(list(items))
            for _label, val in items:
                if val is not None:
                    return val
            return None

        menuexports_mod.display_menu = fake_display_menu
        exports_mod.display_menu = fake_display_menu
        exports_mod.display_say = fake_display_say
        exports_mod.menuexports = menuexports_mod
        store_mod.menu = fake_display_menu
        renpy_mod.display_menu = fake_display_menu
        renpy_mod.display_say = fake_display_say
        menuexports_mod.menu_records = menu_records

        font_calls = []
        font_fail_on = set()
        font_mod.image_fonts = {}
        font_mod.image_font_names = set()
        font_mod.font_cache = {"stale": True}
        font_mod.free_calls = []

        def fake_free_memory():
            font_mod.font_cache.clear()
            font_mod.free_calls.append(1)

        if is_renpy8:
            def fake_get_font(fn, size, bold, italics, outline, antialias, vertical, hinting, scale, shaper, instance, axis, features):
                if fn in font_fail_on:
                    raise RuntimeError("font fail: %s" % fn)
                rec = (fn, size, bold, italics, outline, antialias, vertical, hinting, scale, shaper, instance, axis, features)
                font_calls.append(rec)
                return rec
        else:
            def fake_get_font(fn, size, bold, italics, outline, antialias, vertical, hinting, scale, shaper, instance, axis):
                if fn in font_fail_on:
                    raise RuntimeError("font fail: %s" % fn)
                rec = (fn, size, bold, italics, outline, antialias, vertical, hinting, scale, shaper, instance, axis)
                font_calls.append(rec)
                return rec

        font_mod.get_font = fake_get_font
        font_mod.free_memory = fake_free_memory
        font_mod.font_calls = font_calls
        font_mod.font_fail_on = font_fail_on

        tl_mod.calls = []

        def fake_change_language(lang, force=False):
            tl_mod.calls.append(lang)
            # Simulate language reset restoring original game fonts
            store_mod.style.default.font = "GameJP.ttf"
            store_mod.gui.text_font = "GameJP.ttf"
            for cb in config_mod.change_language_callbacks:
                cb()

        tl_mod.change_language = fake_change_language
        exports_mod.change_language = fake_change_language
        renpy_mod.change_language = fake_change_language

        renpy_mod.game = game_mod
        renpy_mod.config = config_mod
        renpy_mod.store = store_mod
        renpy_mod.character = char_mod
        renpy_mod.exports = exports_mod
        renpy_mod.text = text_mod
        text_mod.font = font_mod
        renpy_mod.translation = tl_mod
        renpy_mod.style = style_mod
        renpy_mod.loader = loader_mod

        for name, mod in (
            ("renpy", renpy_mod),
            ("renpy.game", game_mod),
            ("renpy.config", config_mod),
            ("renpy.store", store_mod),
            ("renpy.character", char_mod),
            ("renpy.exports", exports_mod),
            ("renpy.exports.menuexports", menuexports_mod),
            ("renpy.text", text_mod),
            ("renpy.text.font", font_mod),
            ("renpy.translation", tl_mod),
            ("renpy.style", style_mod),
            ("renpy.loader", loader_mod),
        ):
            sys.modules[name] = mod

        return renpy_mod, Say, Menu

    def test_texthook_helpers_are_picklable(self):
        for fn in (
            retrom_main._retrom_texthook_post_init,
            retrom_main._retrom_config_post_init,
            retrom_main._retrom_texthook_after_load,
            retrom_main._retrom_texthook_on_language_change,
            retrom_main._retrom_say_menu_text_filter,
            retrom_main._retrom_replace_text,
            retrom_main._retrom_adv_prefix_suffix,
            retrom_main._retrom_adv_call,
            retrom_main._retrom_adv_str,
            retrom_main._retrom_display_say,
            retrom_main._retrom_display_menu,
            retrom_main._retrom_get_font,
            retrom_main._retrom_change_language,
        ):
            for proto in range(0, pickle.HIGHEST_PROTOCOL + 1):
                blob = pickle.dumps(fn, protocol=proto)
                self.assertIs(pickle.loads(blob), fn)

    def test_transport_and_parsing_zero_overhead_when_absent(self):
        renpy_mod, _Say, _Menu = self._install_fake_renpy(is_renpy8=True)
        # Missing JS hook and missing MEMFS file -> zero hooks installed
        self.assertEqual(retrom_main._read_texthook_raw(memfs_path="/nonexistent/_retrom_texthook.json"), "")
        self.assertIsNone(retrom_main._parse_texthook_json(""))
        self.assertIsNone(retrom_main._parse_texthook_json("null"))
        self.assertIsNone(retrom_main._parse_texthook_json("{bad json"))
        self.assertIsNone(retrom_main._parse_texthook_json('{"version": 2, "fontPriority": true}'))
        self.assertIsNone(
            retrom_main._parse_texthook_json('{"version": 1, "fontPriority": false, "speakers": {}, "byId": {}, "byText": {}}')
        )

        self.assertFalse(retrom_main._init_texthook())
        self.assertEqual(renpy_mod.game.post_init, [])
        self.assertIsNone(renpy_mod.config.say_menu_text_filter)
        self.assertIsNone(renpy_mod.config.replace_text)

    def test_transport_js_priority_and_memfs_fallback(self):
        with tempfile.NamedTemporaryFile(delete=False) as tf:
            tf.write(
                b'\xef\xbb\xbf{"version":1,"fontPriority":true,"speakers":{"\xe3\x81\x82\xe3\x81\x8b\xe3\x81\xad":"\xe8\x8c\x9c"},"byId":{},"byText":{"\xe3\x81\x93\xe3\x82\x93\xe3\x81\xab\xe3\x81\xa1\xe3\x81\xaf":"\xe4\xbd\xa0\xe5\xa5\xbd"}}'
            )
            memfs_path = tf.name
        try:
            # 1. MEMFS fallback (including UTF-8 BOM)
            raw = retrom_main._read_texthook_raw(memfs_path=memfs_path)
            hook = retrom_main._parse_texthook_json(raw)
            self.assertIsNotNone(hook)
            self.assertTrue(hook.font_priority)
            self.assertEqual(hook.resolve_speaker("あかね"), "茜")
            self.assertEqual(hook.resolve_text("こんにちは"), "你好")

            # 2. JS hook takes priority over MEMFS when available
            class FakeEm(object):
                def run_script_string(self, code):
                    if "__retromGetTextHookJson" in code:
                        return '{"version":1,"fontPriority":false,"speakers":{},"byId":{},"byText":{"Hello":"你好JS"}}'
                    return ""

            retrom_main.emscripten = FakeEm()
            raw2 = retrom_main._read_texthook_raw(memfs_path=memfs_path)
            hook2 = retrom_main._parse_texthook_json(raw2)
            self.assertIsNotNone(hook2)
            self.assertFalse(hook2.font_priority)
            self.assertEqual(hook2.resolve_text("Hello"), "你好JS")
        finally:
            os.unlink(memfs_path)

    def test_resolution_rules_and_double_translation_guard(self):
        hook = retrom_main._RetromTextHook(
            font_priority=True,
            speakers={"あかね": "茜", "Alice": "爱丽丝"},
            by_id={
                "script.rpy\x00start_1": "按ID翻译的台词",
                "solo_2": "单文件ID台词",
            },
            by_text={
                "こんにちは": "你好",
                "A": "B",
                "B": "C",
                'He said \\"Hi\\"\\nBye': '他说\\"嗨\\"\\n再见',
                "Line1\r\nLine2": "第一行\r\n第二行",
                "Alice": "文本表爱丽丝",
            },
        )

        # Exact match + whitespace preservation (including full-width space)
        self.assertEqual(hook.resolve_text("こんにちは"), "你好")
        self.assertEqual(hook.resolve_text("  こんにちは\n"), "  你好\n")
        self.assertEqual(hook.resolve_text("\u3000こんにちは\u3000"), "\u3000你好\u3000")

        # byId lookup (game/ stripped, relative, and bare)
        self.assertEqual(hook.resolve_text("こんにちは", entry_id="start_1", filename="game/script.rpy"), "按ID翻译的台词")
        self.assertEqual(hook.resolve_text("こんにちは", entry_id="start_1", filename="script.rpy"), "按ID翻译的台词")
        self.assertEqual(hook.resolve_text("unknown", entry_id="solo_2", filename="other.rpy"), "单文件ID台词")

        # Escaped quotes / \n and CRLF normalization
        self.assertEqual(hook.resolve_text('He said "Hi"\nBye'), '他说"嗨"\n再见')
        self.assertEqual(hook.resolve_text("Line1\nLine2"), "第一行\n第二行")

        # Speaker lookup prioritizes speakers over byText, handles 【speaker】 & outer tags
        self.assertEqual(hook.resolve_speaker("Alice"), "爱丽丝")
        self.assertEqual(hook.resolve_speaker("【あかね】"), "【茜】")
        self.assertEqual(hook.resolve_speaker("  【あかね】 "), "  【茜】 ")
        self.assertEqual(hook.resolve_speaker("{color=#ff88aa}あかね{/color}"), "{color=#ff88aa}茜{/color}")
        self.assertEqual(hook.resolve_text("【あかね】"), "【茜】")

        # Double-translation guard: A -> B, passing B or " B " must NOT become C
        first = hook.resolve_text("A")
        self.assertEqual(first, "B")
        self.assertEqual(hook.resolve_text(first), "B")
        self.assertEqual(hook.resolve_text("  B  "), "  B  ")
        # Already-translated bracketed speaker must not re-translate
        self.assertEqual(hook.resolve_speaker("【茜】"), "【茜】")

    def test_layered_runtime_hooks_dialogue_menu_ui_and_after_load(self):
        renpy_mod, Say, Menu = self._install_fake_renpy(is_renpy8=True)
        # Pre-existing game filters (installed during game init)
        game_say_filter_calls = []
        game_replace_calls = []

        def game_say_filter(s):
            game_say_filter_calls.append(s)
            return s.replace("...", "…")

        def game_replace_text(s):
            game_replace_calls.append(s)
            return s.replace("--", "—")

        renpy_mod.config.say_menu_text_filter = game_say_filter
        renpy_mod.config.replace_text = game_replace_text

        payload = {
            "version": 1,
            "fontPriority": False,
            "speakers": {"あかね": "茜"},
            "byId": {"script.rpy\x00say_1": "同文异译一", "script.rpy\x00say_2": "同文异译二"},
            "byText": {
                "{i}おはよう{/i}...": "{i}早上好{/i}...",
                "直接呼び出し": "直接调用",
                "選択肢A": "选项A",
                "選択肢B": "选项B",
                "Start": "开始",
                "开始": "SHOULD_NOT_DOUBLE_TRANSLATE",
                "「セリフ」": "「台词」",
            },
        }

        class FakeEm(object):
            def run_script_string(self, code):
                if "__retromGetTextHookJson" in code:
                    return json.dumps(payload)
                return ""

        retrom_main.emscripten = FakeEm()
        self.assertTrue(retrom_main._init_texthook())
        self.assertIn(retrom_main._retrom_texthook_post_init, renpy_mod.game.post_init)

        # Simulate Ren'Py post_init phase
        for cb in list(renpy_mod.game.post_init):
            cb()
        renpy_mod.config.post_init()

        # 1. say_menu_text_filter translates tagged dialogue BEFORE tokenization AND preserves game filter
        ctx = renpy_mod.game.context()
        renpy_mod.game.script.nodes["n1"] = Say("game/script.rpy")
        ctx.current = "n1"
        ctx.translate_identifier = "say_1"
        self.assertEqual(renpy_mod.config.say_menu_text_filter("同じ台詞"), "同文异译一")
        ctx.translate_identifier = None
        filtered = renpy_mod.config.say_menu_text_filter("{i}おはよう{/i}...")
        self.assertEqual(filtered, "{i}早上好{/i}…")
        self.assertIn("{i}早上好{/i}...", game_say_filter_calls)

        # byId is NOT applied when current node is a Menu
        renpy_mod.game.script.nodes["m1"] = Menu("game/script.rpy")
        ctx.current = "m1"
        ctx.translate_identifier = "say_1"
        self.assertEqual(renpy_mod.config.say_menu_text_filter("選択肢A"), "选项A")
        ctx.translate_identifier = None

        # 2. ADVCharacter.__call__ + prefix_suffix translates who/what without mutating character.name
        akane = renpy_mod.character.ADVCharacter(
            name="あかね", who_prefix="【", who_suffix="】", what_prefix="「", what_suffix="」"
        )
        akane("直接呼び出し")
        self.assertEqual(akane.name, "あかね")  # NEVER mutated (save-safe!)
        self.assertEqual(str(akane), "茜")
        self.assertEqual(renpy_mod.character.say_records[-1], ("【茜】", "「直接调用」", "「直接调用」"))

        # Quoted what_prefix/what_suffix fallback match
        akane("セリフ")
        self.assertEqual(renpy_mod.character.say_records[-1], ("【茜】", "「台词」", "「台词」"))

        # Direct display_say call updates dtt cleanly
        dtt = renpy_mod.character.DialogueTextTags("直接呼び出し")
        renpy_mod.character.display_say("あかね", "直接呼び出し", None, dtt=dtt)
        self.assertEqual(renpy_mod.character.say_records[-1], ("茜", "直接调用", "直接调用"))

        # 3. Menus: display_menu & store.menu translate captions while keeping return values intact
        ret_val = renpy_mod.store.menu([("選択肢A", "ret_a"), ("選択肢B", "ret_b"), ("見出し", None)])
        self.assertEqual(ret_val, "ret_a")
        self.assertEqual(
            renpy_mod.exports.menuexports.menu_records[-1],
            [("选项A", "ret_a"), ("选项B", "ret_b"), ("見出し", None)],
        )

        # 4. UI screens / replace_text chains game filter and prevents double translation
        ui_out = renpy_mod.config.replace_text("Start")
        self.assertEqual(ui_out, "开始")
        self.assertEqual(renpy_mod.config.replace_text(ui_out), "开始")
        self.assertEqual(renpy_mod.config.replace_text("Untranslated--UI"), "Untranslated—UI")

        # 5. after_load_callbacks is registered and idempotent (re-attaches if reset)
        self.assertIn(retrom_main._retrom_texthook_after_load, renpy_mod.config.after_load_callbacks)
        renpy_mod.config.replace_text = game_replace_text  # simulate load resetting config
        for cb in list(renpy_mod.config.after_load_callbacks):
            cb()
        self.assertIs(renpy_mod.config.replace_text, retrom_main._retrom_replace_text)
        self.assertEqual(renpy_mod.config.replace_text("Start"), "开始")

        # 6. Python 2.7 unbound-method simulation: getattr(ADVCharacter, "__call__")
        #    returns a fresh wrapper object with .__func__ pointing to the function.
        #    Repeated hook passes must remain idempotent and never recurse infinitely.
        class _Py2UnboundMethod(object):
            def __init__(self, fn):
                self.__func__ = fn

            def __call__(self, *args, **kwargs):
                return self.__func__(*args, **kwargs)

        class _Py2AdvMeta(type):
            def __getattribute__(cls, name):
                val = super(_Py2AdvMeta, cls).__getattribute__(name)
                if name in ("__call__", "prefix_suffix", "__str__") and callable(val):
                    return _Py2UnboundMethod(val)
                return val

        class _Py2ADVCharacter(metaclass=_Py2AdvMeta):
            def __init__(self, name):
                self.name = name
                self.calls = []

            def prefix_suffix(self, thing, prefix, body, suffix):
                return "%s%s%s" % (prefix, body, suffix)

            def __call__(self, what, *args, **kwargs):
                self.calls.append((self.prefix_suffix("who", "[", self.name, "]"), what))
                return what

            def __str__(self):
                return self.name

        renpy_mod.character.ADVCharacter = _Py2ADVCharacter
        retrom_main._texthook_originals.pop("adv_call", None)
        retrom_main._texthook_originals.pop("adv_prefix_suffix", None)
        retrom_main._texthook_originals.pop("adv_str", None)
        # Install three times (simulating config.post_init + post_init + after_load)
        retrom_main._install_texthook_runtime_hooks()
        retrom_main._install_texthook_runtime_hooks()
        retrom_main._install_texthook_runtime_hooks()
        py2_char = _Py2ADVCharacter("あかね")
        self.assertEqual(py2_char("直接呼び出し"), "直接调用")
        self.assertEqual(py2_char.calls[-1], ("[茜]", "直接调用"))
        self.assertEqual(str(py2_char), "茜")

    def test_cjk_font_priority_renpy8_and_renpy7(self):
        with tempfile.TemporaryDirectory(prefix="renpy-cjk-font-") as td:
            host_ttf = os.path.join(td, "_retrom_cjk_font.ttf")
            common_dir = os.path.join(td, "renpy", "common")
            os.makedirs(common_dir)
            builtin_woff2 = os.path.join(common_dir, "_WenQuanYiMicroHei.woff2")
            with open(host_ttf, "wb") as f:
                f.write(b"FAKE_TTF")
            with open(builtin_woff2, "wb") as f:
                f.write(b"FAKE_WOFF2")

            # Priority order: host font beats built-in font
            loader_name, abs_path = retrom_main._resolve_cjk_font(candidates=[host_ttf, builtin_woff2])
            self.assertEqual(loader_name, "_retrom_cjk_font.ttf")
            self.assertEqual(abs_path, host_ttf)
            self.assertEqual(retrom_main._lookup_memfs_font("_retrom_cjk_font.ttf"), host_ttf)
            self.assertEqual(retrom_main._lookup_memfs_font("/_retrom_cjk_font.ttf"), host_ttf)
            self.assertEqual(retrom_main._lookup_memfs_font("fonts/_retrom_cjk_font.ttf"), host_ttf)

            # Test Ren'Py 8 (13-arg get_font) AND Ren'Py 7 (12-arg get_font)
            for is_r8 in (True, False):
                self._reset_hook_state()
                renpy_mod, _Say, _Menu = self._install_fake_renpy(is_renpy8=is_r8)
                retrom_main._resolve_cjk_font(candidates=[host_ttf if not is_r8 else builtin_woff2])
                retrom_main._active_texthook[0] = retrom_main._RetromTextHook(font_priority=True)
                retrom_main._install_texthook_runtime_hooks()

                expected_font = "_WenQuanYiMicroHei.woff2" if is_r8 else "_retrom_cjk_font.ttf"
                # Style + gui updated, emoji font preserved
                self.assertEqual(renpy_mod.store.style.default.font, expected_font)
                self.assertEqual(renpy_mod.store.gui.text_font, expected_font)
                self.assertEqual(renpy_mod.store.gui.name_text_font, expected_font)
                self.assertEqual(renpy_mod.store.gui.interface_text_font, expected_font)
                self.assertEqual(renpy_mod.store.gui.system_font, expected_font)
                self.assertEqual(renpy_mod.store.gui.emoji_font, "TwemojiCOLRv0.woff2")
                self.assertEqual(renpy_mod.text.font.free_calls, [1])

                # get_font routes JP/Latin fonts to CJK font preserving bold/italics
                if is_r8:
                    res = renpy_mod.text.font.get_font(
                        "NotoSansJP.ttf", 28, True, True, 0, True, False, "auto", 1.0, "harfbuzz", None, None, None
                    )
                    self.assertEqual(res[0], expected_font)
                    self.assertEqual((res[1], res[2], res[3]), (28, True, True))
                    # Twemoji is NOT overridden
                    emo = renpy_mod.text.font.get_font(
                        "TwemojiCOLRv0.woff2", 28, False, False, 0, True, False, "auto", 1.0, "harfbuzz", None, None, None
                    )
                    self.assertEqual(emo[0], "TwemojiCOLRv0.woff2")
                    # Fallback to original font if CJK load fails
                    renpy_mod.text.font.font_fail_on.add(expected_font)
                    fb = renpy_mod.text.font.get_font(
                        "GameJP.ttf", 24, False, False, 0, True, False, "auto", 1.0, "harfbuzz", None, None, None
                    )
                    self.assertEqual(fb[0], "GameJP.ttf")
                else:
                    res = renpy_mod.text.font.get_font(
                        "DejaVuSans.ttf", 26, True, False, 0, True, False, "auto", 1.0, "freetype", None, None
                    )
                    self.assertEqual(res[0], expected_font)
                    self.assertEqual((res[1], res[2], res[3]), (26, True, False))
                    emo = renpy_mod.text.font.get_font(
                        "TwemojiCOLRv0.ttf", 26, False, False, 0, True, False, "auto", 1.0, "freetype", None, None
                    )
                    self.assertEqual(emo[0], "TwemojiCOLRv0.ttf")

                # Language change re-applies CJK font styles cleanly
                renpy_mod.translation.change_language("japanese")
                self.assertEqual(renpy_mod.store.style.default.font, expected_font)
                self.assertEqual(renpy_mod.store.gui.text_font, expected_font)

            # fontPriority=False leaves fonts untouched
            self._reset_hook_state()
            renpy_mod, _Say, _Menu = self._install_fake_renpy(is_renpy8=True)
            retrom_main._active_texthook[0] = retrom_main._RetromTextHook(
                font_priority=False, by_text={"a": "b"}
            )
            retrom_main._install_texthook_runtime_hooks()
            self.assertEqual(renpy_mod.store.style.default.font, "GameJP.ttf")
            self.assertEqual(renpy_mod.store.gui.text_font, "GameJP.ttf")
            self.assertIsNot(renpy_mod.text.font.get_font, retrom_main._retrom_get_font)

            # Host override via window.__retromGetCjkFontPath() works and beats default candidates
            self._reset_hook_state()
            custom_otf = os.path.join(td, "custom_cjk.otf")
            with open(custom_otf, "wb") as f:
                f.write(b"FAKE_OTF")

            class FakeEmFont(object):
                def run_script_string(self, code):
                    if "__retromGetCjkFontPath" in code:
                        return custom_otf
                    return ""

            retrom_main.emscripten = FakeEmFont()
            ln, ap = retrom_main._resolve_cjk_font()
            self.assertEqual(ln, "custom_cjk.otf")
            self.assertEqual(ap, custom_otf)
            self.assertEqual(retrom_main._lookup_memfs_font("custom_cjk.otf"), custom_otf)
            self.assertEqual(retrom_main._lookup_memfs_font("fonts/custom_cjk.otf"), custom_otf)

            # Graceful no-op when no CJK font exists on MEMFS (e.g. Ren'Py 7 without host font)
            self._reset_hook_state()
            renpy_mod, _Say, _Menu = self._install_fake_renpy(is_renpy8=False)
            ln_none, ap_none = retrom_main._resolve_cjk_font(candidates=["/nonexistent/_retrom_cjk_font.ttf"])
            self.assertIsNone(ln_none)
            self.assertIsNone(ap_none)

    @staticmethod
    def _build_sfnt_with_cmap(codepoints, fmt=12, magic=b"\x00\x01\x00\x00", use_range_offset=False):
        cps = sorted(set(int(c) for c in codepoints))
        if fmt == 12:
            groups = []
            gid = 1
            for cp in cps:
                if groups and cp == groups[-1][1] + 1:
                    sc, _ec, sg = groups[-1]
                    groups[-1] = (sc, cp, sg)
                else:
                    groups.append((cp, cp, gid))
                gid += 1
            sub_len = 16 + 12 * len(groups)
            sub = bytearray(struct.pack(">HHIII", 12, 0, sub_len, 0, len(groups)))
            for sc, ec, sg in groups:
                sub.extend(struct.pack(">III", sc, ec, sg))
            cmap = struct.pack(">HH", 0, 1) + struct.pack(">HHI", 3, 10, 12) + bytes(sub)
        elif fmt == 4:
            bmp = [cp for cp in cps if 0 <= cp <= 0xFFFE]
            segs = []
            for cp in bmp:
                if segs and cp == segs[-1][1] + 1:
                    segs[-1] = (segs[-1][0], cp)
                else:
                    segs.append((cp, cp))
            segs.append((0xFFFF, 0xFFFF))
            seg_count = len(segs)
            end_codes = []
            start_codes = []
            id_deltas = []
            id_range_offsets = []
            glyph_array = []
            gid = 1
            for i, (sc, ec) in enumerate(segs):
                end_codes.append(ec)
                start_codes.append(sc)
                if sc == 0xFFFF and ec == 0xFFFF:
                    id_deltas.append(1)
                    id_range_offsets.append(0)
                elif use_range_offset:
                    id_deltas.append(0)
                    # Offset from idRangeOffset[i] to start of this segment's glyphIdArray slice
                    offset_bytes = (seg_count - i) * 2 + len(glyph_array) * 2
                    id_range_offsets.append(offset_bytes)
                    for _cp in range(sc, ec + 1):
                        glyph_array.append(gid)
                        gid += 1
                else:
                    delta = (gid - sc) & 0xFFFF
                    if delta >= 0x8000:
                        delta -= 0x10000
                    id_deltas.append(delta)
                    id_range_offsets.append(0)
                    gid += (ec - sc + 1)
            sub_body = (
                b"".join(struct.pack(">H", v) for v in end_codes)
                + struct.pack(">H", 0)
                + b"".join(struct.pack(">H", v) for v in start_codes)
                + b"".join(struct.pack(">h", v) for v in id_deltas)
                + b"".join(struct.pack(">H", v) for v in id_range_offsets)
                + b"".join(struct.pack(">H", v) for v in glyph_array)
            )
            sub_len = 14 + len(sub_body)
            sub = struct.pack(">HHHHHHH", 4, sub_len, 0, seg_count * 2, 0, 0, 0) + sub_body
            cmap = struct.pack(">HH", 0, 1) + struct.pack(">HHI", 3, 1, 12) + sub
        else:
            raise ValueError("Unsupported test cmap fmt: %r" % (fmt,))
        sfnt_hdr = magic + struct.pack(">HHHH", 1, 16, 0, 0)
        cmap_off = 12 + 16
        table_dir = b"cmap" + struct.pack(">III", 0, cmap_off, len(cmap))
        return sfnt_hdr + table_dir + cmap

    @classmethod
    def _build_ttc_with_cmaps(cls, font_codepoints_list):
        num = len(font_codepoints_list)
        ttc_hdr_size = 12 + 4 * num
        face_offsets = []
        cmap_blobs = []
        # Layout: [ttc header][face headers + dirs][cmap tables]
        sfnt_block_size = 12 + 16
        cmap_cursor = ttc_hdr_size + num * sfnt_block_size
        sfnt_blocks = []
        for idx, cps in enumerate(font_codepoints_list):
            face_off = ttc_hdr_size + idx * sfnt_block_size
            face_offsets.append(face_off)
            sfnt = cls._build_sfnt_with_cmap(cps, fmt=12, magic=b"\x00\x01\x00\x00")
            cmap = sfnt[28:]
            hdr = sfnt[:12] + b"cmap" + struct.pack(">III", 0, cmap_cursor, len(cmap))
            sfnt_blocks.append(hdr)
            cmap_blobs.append(cmap)
            cmap_cursor += len(cmap)
        ttc_hdr = b"ttcf" + struct.pack(">HHI", 1, 0, num) + b"".join(struct.pack(">I", o) for o in face_offsets)
        return ttc_hdr + b"".join(sfnt_blocks) + b"".join(cmap_blobs)

    def test_cjk_font_candidates_prioritize_noto_and_drop_source_han_lite(self):
        cands = retrom_main._CJK_FONT_CANDIDATES
        self.assertIn("/renpy/common/_NotoSansSC-Regular.otf", cands)
        self.assertNotIn("/renpy/common/_SourceHanSansLite.ttf", cands)
        self.assertLess(
            cands.index("/renpy/common/_NotoSansSC-Regular.otf"),
            cands.index("/renpy/common/_WenQuanYiMicroHei.woff2"),
        )
        self.assertLess(
            cands.index("/renpy/common/_NotoSansSC-Regular.otf"),
            cands.index("/renpy/common/_WenQuanYiMicroHei.ttf"),
        )

    def test_sfnt_cmap_parser_and_font_supports_sc(self):
        full_cps = list(retrom_main._SC_PROBE_CODEPOINTS) + [0x0041, 0x4E00]
        subset_no_diao = [cp for cp in full_cps if cp != 0x9CB7]  # missing 鲷
        subset_no_dot = [cp for cp in full_cps if cp != 0x00B7]   # missing ·
        subset_no_note = [cp for cp in full_cps if cp != 0x266A]  # missing ♪
        latin_only = list(range(0x20, 0x7F))

        # 1. Format 12 (OTF)
        full_otf = self._build_sfnt_with_cmap(full_cps, fmt=12, magic=b"OTTO")
        lite_ttf = self._build_sfnt_with_cmap(subset_no_diao, fmt=12, magic=b"\x00\x01\x00\x00")
        self.assertTrue(retrom_main._sfnt_bytes_supports_codepoints(full_otf))
        self.assertFalse(retrom_main._sfnt_bytes_supports_codepoints(lite_ttf))

        # 2. Format 4 (idRangeOffset == 0 and idRangeOffset != 0)
        full_fmt4_delta = self._build_sfnt_with_cmap(full_cps, fmt=4, use_range_offset=False)
        full_fmt4_array = self._build_sfnt_with_cmap(full_cps, fmt=4, use_range_offset=True)
        no_dot_fmt4 = self._build_sfnt_with_cmap(subset_no_dot, fmt=4, use_range_offset=False)
        no_note_fmt4 = self._build_sfnt_with_cmap(subset_no_note, fmt=4, use_range_offset=True)
        self.assertTrue(retrom_main._sfnt_bytes_supports_codepoints(full_fmt4_delta))
        self.assertTrue(retrom_main._sfnt_bytes_supports_codepoints(full_fmt4_array))
        self.assertFalse(retrom_main._sfnt_bytes_supports_codepoints(no_dot_fmt4))
        self.assertFalse(retrom_main._sfnt_bytes_supports_codepoints(no_note_fmt4))

        # 3. TTC collection with face 0 Latin-only and face 1 full SC
        ttc_bytes = self._build_ttc_with_cmaps([latin_only, full_cps])
        self.assertFalse(retrom_main._sfnt_bytes_supports_codepoints(ttc_bytes, face_index=0))
        self.assertTrue(retrom_main._sfnt_bytes_supports_codepoints(ttc_bytes, face_index=1))
        self.assertFalse(retrom_main._sfnt_bytes_supports_codepoints(ttc_bytes, face_index=2))

        # 4. Non-SFNT / woff2 / corrupt safely return False
        self.assertFalse(retrom_main._sfnt_bytes_supports_codepoints(b"wOF2\x00\x01\x00\x00" + b"\x00" * 64))
        self.assertFalse(retrom_main._sfnt_bytes_supports_codepoints(b"info face=Juliamo"))
        self.assertFalse(retrom_main._sfnt_bytes_supports_codepoints(b""))

        # 5. _font_supports_sc integration with renpy.loader.load, caching, stream close, and active woff2
        renpy_mod, _Say, _Menu = self._install_fake_renpy(is_renpy8=False)
        font_store = {
            "NotoSansCJKsc-Medium.otf": full_otf,
            "SourceHanSansLite.ttf": lite_ttf,
            "Collection.ttc": ttc_bytes,
            "Other.woff2": b"wOF2\x00\x01\x00\x00",
        }
        load_counts = {}
        closed_streams = []

        class TrackingBytesIO(io.BytesIO):
            def __init__(self, data, name):
                super(TrackingBytesIO, self).__init__(data)
                self._name = name

            def close(self):
                closed_streams.append(self._name)
                super(TrackingBytesIO, self).close()

        def fake_loader_load(name, directory=None):
            self.assertEqual(directory, "fonts")
            load_counts[name] = load_counts.get(name, 0) + 1
            if name not in font_store:
                raise IOError("Not found: %s" % name)
            return TrackingBytesIO(font_store[name], name)

        renpy_mod.loader.load = fake_loader_load

        self.assertTrue(retrom_main._font_supports_sc("NotoSansCJKsc-Medium.otf"))
        self.assertTrue(retrom_main._font_supports_sc("NotoSansCJKsc-Medium.otf"))
        self.assertEqual(load_counts["NotoSansCJKsc-Medium.otf"], 1)  # cached
        self.assertIn("NotoSansCJKsc-Medium.otf", closed_streams)

        self.assertFalse(retrom_main._font_supports_sc("SourceHanSansLite.ttf"))
        self.assertFalse(retrom_main._font_supports_sc("0@Collection.ttc"))
        self.assertTrue(retrom_main._font_supports_sc("1@Collection.ttc"))
        self.assertFalse(retrom_main._font_supports_sc("Other.woff2"))
        self.assertNotIn("Other.woff2", load_counts)  # woff2 skipped without reading

        # Active CJK loader font returns True even if .woff2
        retrom_main._cjk_font_loader_name[0] = "_WenQuanYiMicroHei.woff2"
        self.assertTrue(retrom_main._font_supports_sc("_WenQuanYiMicroHei.woff2"))

    def test_font_priority_preserves_image_fonts_and_full_sc_fonts(self):
        full_cps = list(retrom_main._SC_PROBE_CODEPOINTS) + [0x0041, 0x4E00]
        subset_no_diao = [cp for cp in full_cps if cp != 0x9CB7]
        latin_only = list(range(0x20, 0x7F))

        full_sc_otf = self._build_sfnt_with_cmap(full_cps, fmt=12, magic=b"OTTO")
        lite_ttf = self._build_sfnt_with_cmap(subset_no_diao, fmt=4, magic=b"\x00\x01\x00\x00")
        jp_ttf = self._build_sfnt_with_cmap(latin_only + [0x3042, 0x3044], fmt=4)
        ttc_bytes = self._build_ttc_with_cmaps([latin_only, full_cps])

        with tempfile.TemporaryDirectory(prefix="renpy-font-priority-") as td:
            common_dir = os.path.join(td, "renpy", "common")
            os.makedirs(common_dir)
            bundled_noto = os.path.join(common_dir, "_NotoSansSC-Regular.otf")
            with open(bundled_noto, "wb") as f:
                f.write(full_sc_otf)

            for is_r8 in (False, True):
                self._reset_hook_state()
                renpy_mod, _Say, _Menu = self._install_fake_renpy(is_renpy8=is_r8)

                font_files = {
                    "NotoSansCJKsc-Medium.otf": full_sc_otf,
                    "SourceHanSansLite.ttf": lite_ttf,
                    "NotoSansJP.ttf": jp_ttf,
                    "JULIAMO.TTF": jp_ttf,
                    "Collection.ttc": ttc_bytes,
                }
                renpy_mod.loader.load = lambda name, directory=None: io.BytesIO(font_files[name])

                # Register BMFont (Amrilato's juliamo_mask.fnt pattern) + font_replacement_map
                renpy_mod.text.font.image_fonts[("juliamo_mask.fnt", 24, False, False)] = object()
                renpy_mod.config.font_replacement_map[("juliamo_alias", True, False)] = ("juliamo_mask.fnt", False, False)
                renpy_mod.config.font_replacement_map[("GameAliasSC.ttf", False, False)] = ("NotoSansCJKsc-Medium.otf", False, False)

                # Configure game styles with mix of full SC, BMFont, subset, JP, and emoji fonts
                renpy_mod.store.style.default.font = "NotoSansCJKsc-Medium.otf"
                renpy_mod.store.gui.text_font = "NotoSansCJKsc-Medium.otf"
                renpy_mod.store.gui.mask_font = "juliamo_mask.fnt"
                renpy_mod.store.gui.name_text_font = "NotoSansJP.ttf"
                renpy_mod.store.gui.interface_text_font = "SourceHanSansLite.ttf"
                renpy_mod.store.gui.system_font = None
                renpy_mod.store.gui.emoji_font = "TwemojiCOLRv0.woff2"

                retrom_main._resolve_cjk_font(candidates=[bundled_noto])
                retrom_main._active_texthook[0] = retrom_main._RetromTextHook(font_priority=True)
                retrom_main._install_texthook_runtime_hooks()

                # 1. Style / GUI preservation
                self.assertEqual(renpy_mod.store.style.default.font, "NotoSansCJKsc-Medium.otf")
                self.assertEqual(renpy_mod.store.gui.text_font, "NotoSansCJKsc-Medium.otf")
                self.assertEqual(renpy_mod.store.gui.mask_font, "juliamo_mask.fnt")
                self.assertEqual(renpy_mod.store.gui.emoji_font, "TwemojiCOLRv0.woff2")
                self.assertEqual(renpy_mod.store.gui.name_text_font, "_NotoSansSC-Regular.otf")
                self.assertEqual(renpy_mod.store.gui.interface_text_font, "_NotoSansSC-Regular.otf")
                self.assertEqual(renpy_mod.store.gui.system_font, "_NotoSansSC-Regular.otf")

                extra = (0, True, False, "auto", 1.0, "harfbuzz", None, None, None) if is_r8 else (0, True, False, "auto", 1.0, "freetype", None, None)

                # 2. get_font preserves registered image_fonts (direct and via font_replacement_map)
                bm = renpy_mod.text.font.get_font("juliamo_mask.fnt", 24, False, False, *extra)
                self.assertEqual(bm[0], "juliamo_mask.fnt")
                bm_alias = renpy_mod.text.font.get_font("juliamo_alias", 24, True, False, *extra)
                self.assertEqual(bm_alias[0], "juliamo_alias")

                # 3. get_font preserves full SC fonts (direct, via replacement map, and via TTC index)
                sc_res = renpy_mod.text.font.get_font("NotoSansCJKsc-Medium.otf", 28, False, False, *extra)
                self.assertEqual(sc_res[0], "NotoSansCJKsc-Medium.otf")
                sc_alias = renpy_mod.text.font.get_font("GameAliasSC.ttf", 28, False, False, *extra)
                self.assertEqual(sc_alias[0], "GameAliasSC.ttf")
                ttc_sc = renpy_mod.text.font.get_font("1@Collection.ttc", 28, False, False, *extra)
                self.assertEqual(ttc_sc[0], "1@Collection.ttc")

                # 4. get_font redirects Latin, JP, TTC non-SC face, and subsetted SourceHanSansLite
                for bad_font in ("JULIAMO.TTF", "NotoSansJP.ttf", "SourceHanSansLite.ttf", "0@Collection.ttc"):
                    res = renpy_mod.text.font.get_font(bad_font, 28, True, False, *extra)
                    self.assertEqual(res[0], "_NotoSansSC-Regular.otf", "Expected redirect for %s" % bad_font)
                    self.assertEqual((res[1], res[2], res[3]), (28, True, False))

    def test_loader_hooks_resolve_root_memfs_cjk_font_even_under_force_archives(self):
        with tempfile.TemporaryDirectory(prefix="renpy-loader-font-") as td:
            host_ttf = os.path.join(td, "_retrom_cjk_font.ttf")
            with open(host_ttf, "wb") as f:
                f.write(b"\x00\x01\x00\x00FAKE_CJK_FONT")

            renpy_mod, _Say, _Menu = self._install_fake_renpy(is_renpy8=True)
            extra_mods = (
                "renpy.pygame",
                "renpy.pygame.iostream",
                "renpy.script",
                "renpy.python",
            )
            saved_extra = {k: sys.modules.get(k) for k in extra_mods}
            try:
                pygame_mod = types.ModuleType("renpy.pygame")
                iostream_mod = types.ModuleType("renpy.pygame.iostream")

                class FakeIOBuffer(object):
                    def __init__(self, data, name=""):
                        self._bio = __import__("io").BytesIO(data)
                        self.name = name

                    def read(self, n=-1):
                        return self._bio.read(n)

                iostream_mod.IOBuffer = FakeIOBuffer
                pygame_mod.iostream = iostream_mod

                script_mod = types.ModuleType("renpy.script")

                class FakeScriptCls(object):
                    def load_appropriate_file(self, *args, **kwargs):
                        return None

                script_mod.Script = FakeScriptCls

                py_mod = types.ModuleType("renpy.python")
                py_mod.py_compile = lambda src, mode, *a, **kw: compile(src, "<test>", mode)

                sys.modules["renpy.pygame"] = pygame_mod
                sys.modules["renpy.pygame.iostream"] = iostream_mod
                sys.modules["renpy.script"] = script_mod
                sys.modules["renpy.python"] = py_mod
                renpy_mod.pygame = pygame_mod
                renpy_mod.script = script_mod
                renpy_mod.python = py_mod

                loader_mod = renpy_mod.loader
                loader_mod.walkdir = lambda path, elide=None: iter(())
                loader_mod.transfn = lambda name: (_ for _ in ()).throw(FileNotFoundError(name))
                loader_mod.open_file = lambda path, mode="rb": open(path, mode)
                loader_mod.load_from_filesystem = lambda name: None
                loader_mod.load_from_archive = lambda name: None
                loader_mod.file_open_callbacks = [loader_mod.load_from_filesystem, loader_mod.load_from_archive]

                retrom_main._install_loader_hooks()
                ln, ap = retrom_main._resolve_cjk_font(candidates=[host_ttf])
                self.assertEqual(ln, "_retrom_cjk_font.ttf")
                self.assertEqual(ap, host_ttf)

                # Even with config.force_archives = True, CJK font loads via transfn and file_open_callbacks
                renpy_mod.config.force_archives = True
                self.assertEqual(loader_mod.transfn("_retrom_cjk_font.ttf"), host_ttf)
                self.assertEqual(loader_mod.transfn("fonts/_retrom_cjk_font.ttf"), host_ttf)
                with loader_mod.load_from_filesystem("_retrom_cjk_font.ttf") as fh:
                    self.assertEqual(fh.read(), b"\x00\x01\x00\x00FAKE_CJK_FONT")
            finally:
                for k, v in saved_extra.items():
                    if v is None:
                        sys.modules.pop(k, None)
                    else:
                        sys.modules[k] = v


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

                # 5. im.py (7 & 8) and video.py (8) ignore non-numeric '@' modifiers while preserving oversample
                im_py = zf.read("renpy/display/im.py").decode("utf-8-sig")
                ast.parse(im_py, filename="im.py")
                self.assertNotIn("Unknown image modifier", im_py)
                self.assertIn("oversample = float(i)", im_py)
                if is_r8:
                    video_py = zf.read("renpy/display/video.py").decode("utf-8-sig")
                    ast.parse(video_py, filename="video.py")
                    self.assertNotIn("Unknown movie modifier", video_py)
                    self.assertIn("oversample = float(i)", video_py)

                # 6. main.py included and matches src/retrom_main.py
                with open(os.path.join(REPO_ROOT, "src", "retrom_main.py"), "rb") as f:
                    expected_main = f.read()
                self.assertEqual(zf.read("main.py"), expected_main)

                # 7. Ren'Py 8 bundles built-in CJK font _WenQuanYiMicroHei.woff2
                if is_r8:
                    self.assertIn("renpy/common/_WenQuanYiMicroHei.woff2", zf.namelist())

    def test_patched_im_and_video_ignore_non_numeric_at_modifiers(self):
        def eval_im_modifiers(src, filename):
            # Execute the exact patched '@' parsing block extracted from im.py
            anchor = 'if "@" in filename:'
            start = src.index(anchor)
            lines = src[start:].splitlines()
            block = [lines[0]]
            for line in lines[1:]:
                if line.strip() == "" or line.startswith("            "):
                    block.append(line)
                else:
                    break
            code = "\n".join(line[8:] if line.startswith("        ") else line for line in block)
            ns = {"filename": filename, "properties": {}}
            exec(compile(code, "im_at_block.py", "exec"), ns)
            return ns["properties"]

        for rel_zip in ("renpy8/engine8.zip", "renpy7/engine7.zip"):
            with zipfile.ZipFile(os.path.join(self.tmpdir, rel_zip), "r") as zf:
                im_py = zf.read("renpy/display/im.py").decode("utf-8-sig")
            # Legacy iOS icon / arbitrary '@' in filename or dir: ignored without exception
            self.assertEqual(eval_im_modifiers(im_py, "images/AppIcon-iPad72x72@2x~ipad.png"), {})
            self.assertEqual(eval_im_modifiers(im_py, "images/artist@studio/cg.png"), {})
            self.assertEqual(eval_im_modifiers(im_py, "images/empty@.png"), {})
            # Valid numeric oversampling preserved
            self.assertEqual(eval_im_modifiers(im_py, "images/ui/btn@2.png"), {"oversample": 2.0})
            self.assertEqual(eval_im_modifiers(im_py, "images/ui/btn@1.5.png"), {"oversample": 1.5})
            # Mixed numeric + unknown token: numeric applied, unknown ignored
            self.assertEqual(eval_im_modifiers(im_py, "images/ui/btn@2,legacy.png"), {"oversample": 2.0})

        with zipfile.ZipFile(os.path.join(self.tmpdir, "renpy8/engine8.zip"), "r") as zf:
            video_py = zf.read("renpy/display/video.py").decode("utf-8-sig")
        anchor = 'if "@" in filename:'
        start = video_py.index(anchor)
        lines = video_py[start:].splitlines()
        block = [lines[0]]
        for line in lines[1:]:
            if line.strip() == "" or line.startswith("            "):
                block.append(line)
            else:
                break
        vcode = "\n".join(line[8:] if line.startswith("        ") else line for line in block)
        for fn, expected in [
            ("movies/op@2x~ipad.webm", 1.0),
            ("movies/artist@studio/ed.webm", 1.0),
            ("movies/op@2.webm", 2.0),
            ("<from 1>movies/op@1.5.webm", 1.5),
        ]:
            ns = {"filename": fn, "oversample": 1.0}
            exec(compile(vcode, "video_at_block.py", "exec"), ns)
            self.assertEqual(ns["oversample"], expected, "Unexpected oversample for %s" % fn)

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
            # Verify Ren'Py 7 bundles full OFL NotoSansSC-Regular.otf (never SourceHanSansLite.ttf)
            with zipfile.ZipFile(os.path.join(self.tmpdir, "renpy7", "engine7.zip"), "r") as z7:
                names7 = z7.namelist()
                self.assertIn("renpy/common/_NotoSansSC-Regular.otf", names7)
                self.assertNotIn("renpy/common/_SourceHanSansLite.ttf", names7)
            with zipfile.ZipFile(os.path.join(self.tmpdir, "renpy8", "engine8.zip"), "r") as z8:
                self.assertIn("renpy/common/_WenQuanYiMicroHei.woff2", z8.namelist())
        finally:
            import shutil
            shutil.rmtree(tmpdir2, ignore_errors=True)

    def test_engine7_bundled_cjk_font_covers_all_gb2312_l1_l2_and_punct(self):
        spec = importlib.util.spec_from_file_location(
            "scan_games", os.path.join(REPO_ROOT, "scripts", "scan-games.py")
        )
        scan_games = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(scan_games)

        with open(os.path.join(REPO_ROOT, "upstream-pins.json"), "r", encoding="utf-8") as f:
            pins = json.load(f)
        font_pin = pins["NotoSansSC-Regular.otf"]

        with zipfile.ZipFile(os.path.join(self.tmpdir, "renpy7", "engine7.zip"), "r") as z7:
            otf_bytes = z7.read("renpy/common/_NotoSansSC-Regular.otf")

        # 1. Exact pinned provenance check
        self.assertEqual(len(otf_bytes), font_pin["sizeBytes"])
        self.assertEqual(hashlib.sha256(otf_bytes).hexdigest(), font_pin["sha256"])

        # 2. Pure-Python SFNT probe passes
        self.assertTrue(retrom_main._sfnt_bytes_supports_codepoints(otf_bytes))

        # 3. Exhaustive static coverage check: 100% of GB2312 Level-1 + Level-2 + punct (0 missing!)
        gb_cps = scan_games.gb2312_l1_l2_codepoints()
        self.assertEqual(len(gb_cps), 6763)
        font_cps = scan_games.extract_sfnt_codepoints(otf_bytes)
        self.assertIsNotNone(font_cps)
        missing_gb = [chr(cp) for cp in gb_cps if cp not in font_cps]
        self.assertEqual(missing_gb, [], "Missing GB2312 codepoints in bundled NotoSansSC: %r" % (missing_gb[:20],))

        for ch in ("\u9cb7", "\u9c7c", "\u70e7", "\u00b7", "\u266a"):  # 鲷 鱼 烧 · ♪
            self.assertIn(ord(ch), font_cps, "Missing required char %r (U+%04X)" % (ch, ord(ch)))

        audit = scan_games.audit_font_bytes("renpy/common/_NotoSansSC-Regular.otf", otf_bytes)
        self.assertEqual(audit["format"], "otf")
        self.assertTrue(audit["sc_full"])
        self.assertEqual(audit["gb2312_missing"], 0)
        self.assertEqual(audit["missing_punct"], [])

        # 4. Bundled LICENSE includes SIL OFL 1.1 notice for Noto Sans CJK SC
        with open(os.path.join(self.tmpdir, "LICENSE"), "r", encoding="utf-8") as f:
            lic_text = f.read()
        self.assertIn("Noto Sans CJK SC", lic_text)
        self.assertIn("SIL OPEN FONT LICENSE Version 1.1", lic_text)

    def test_scan_games_audits_bundled_fonts_and_image_fonts(self):
        spec = importlib.util.spec_from_file_location(
            "scan_games", os.path.join(REPO_ROOT, "scripts", "scan-games.py")
        )
        scan_games = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(scan_games)

        with zipfile.ZipFile(os.path.join(self.tmpdir, "renpy7", "engine7.zip"), "r") as z7:
            full_otf = z7.read("renpy/common/_NotoSansSC-Regular.otf")
        subset_ttf = TestRetromTextHookAndCjkFont._build_sfnt_with_cmap(
            [cp for cp in retrom_main._SC_PROBE_CODEPOINTS if cp != 0x9CB7], fmt=4
        )

        pkg_zip = os.path.join(self.tmpdir, "sample_font_audit.zip")
        with zipfile.ZipFile(pkg_zip, "w") as zf:
            zf.writestr("game/fonts/NotoSansCJKsc-Medium.otf", full_otf)
            zf.writestr("game/fonts/Subset.ttf", subset_ttf)
            zf.writestr("game/fonts/juliamo_mask.fnt", b"info face=Juliamo")
            zf.writestr("game/script.rpy", b'init python:\n    renpy.register_bmfont("juliamo_mask.fnt", 24, filename="fonts/juliamo_mask.fnt")\n')

        report = scan_games.scan_zip(pkg_zip)
        by_path = {entry["path"]: entry for entry in report["bundled_fonts"]}
        self.assertIn("game/fonts/NotoSansCJKsc-Medium.otf", by_path)
        self.assertTrue(by_path["game/fonts/NotoSansCJKsc-Medium.otf"]["sc_full"])
        self.assertEqual(by_path["game/fonts/NotoSansCJKsc-Medium.otf"]["gb2312_missing"], 0)
        self.assertIn("game/fonts/Subset.ttf", by_path)
        self.assertFalse(by_path["game/fonts/Subset.ttf"]["sc_full"])
        self.assertGreater(by_path["game/fonts/Subset.ttf"]["gb2312_missing"], 0)
        self.assertEqual(report["image_font_files"], ["game/fonts/juliamo_mask.fnt"])
        self.assertEqual(report["image_font_registrations"], ["game/script.rpy"])

    def test_scan_games_detects_non_numeric_at_media(self):
        import zlib

        spec = importlib.util.spec_from_file_location(
            "scan_games", os.path.join(REPO_ROOT, "scripts", "scan-games.py")
        )
        scan_games = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(scan_games)

        # Build a minimal valid RPA-3.0 containing both legacy '@2x~ipad' and valid '@2' images
        key = 0x12345678
        dummy = b"\x89PNG\r\n\x1a\n"
        rpa_header_placeholder = b"RPA-3.0 0000000000000000 12345678\n"
        off1 = len(rpa_header_placeholder)
        off2 = off1 + len(dummy)
        idx_off = off2 + len(dummy)
        rpa_index = {
            "images/AppIcon-iPad72x72@2x~ipad.png": [(off1 ^ key, len(dummy) ^ key, b"")],
            "images/ui/btn@2.png": [(off2 ^ key, len(dummy) ^ key, b"")],
        }
        rpa_bytes = (
            ("RPA-3.0 %016x %08x\n" % (idx_off, key)).encode("ascii")
            + dummy
            + dummy
            + zlib.compress(pickle.dumps(rpa_index, protocol=2))
        )

        pkg_zip = os.path.join(self.tmpdir, "sample_at_media.zip")
        with zipfile.ZipFile(pkg_zip, "w") as zf:
            zf.writestr("game/images/artist@studio/cg.png", dummy)
            zf.writestr("game/images/hud/icon@1.5.png", dummy)
            zf.writestr("game/movies/ed@legacy.webm", b"\x1a\x45\xdf\xa3")
            zf.writestr("game/movies/op@2.webm", b"\x1a\x45\xdf\xa3")
            zf.writestr("game/image.rpa", rpa_bytes)

        report = scan_games.scan_zip(pkg_zip)
        self.assertEqual(
            report["non_numeric_at_media"],
            [
                "game/image.rpa:images/AppIcon-iPad72x72@2x~ipad.png",
                "game/images/artist@studio/cg.png",
                "game/movies/ed@legacy.webm",
            ],
        )

    def test_startup_optimization_patches_and_pxi_exclusion(self):
        for rel_zip, is_renpy8 in [("renpy7/engine7.zip", False), ("renpy8/engine8.zip", True)]:
            with zipfile.ZipFile(os.path.join(self.tmpdir, rel_zip), "r") as zf:
                names = zf.namelist()
                self.assertFalse(
                    any(n.endswith(".pxi") for n in names),
                    "Unexpected .pxi file bundled in %s" % rel_zip,
                )
                ast_src = zf.read("renpy/ast.py").decode("utf-8-sig")
                script_src = zf.read("renpy/script.py").decode("utf-8-sig")
                atl_src = zf.read("renpy/atl.py").decode("utf-8-sig")
                main_src = zf.read("renpy/main.py").decode("utf-8-sig")

            # Patched engine8 files must parse cleanly under Python 3; engine7 ast/atl/main/script
            # also use __future__ Python-3-compatible syntax.
            for fname, src in (
                ("renpy/ast.py", ast_src),
                ("renpy/script.py", script_src),
                ("renpy/atl.py", atl_src),
                ("renpy/main.py", main_src),
            ):
                ast.parse(src, filename="%s:%s" % (rel_zip, fname))

            # 1. Lazy PyCode.bytecode property + skipped eager update_bytecode/analyze
            self.assertIn("@property\n    def bytecode(self):", ast_src)
            self.assertIn("@bytecode.setter\n    def bytecode(self, value):", ast_src)
            self.assertIn("Defer PyCode/PyExpr compilation until first execution", script_src)
            self.assertIn("Defer ATL statement analysis until first use", script_src)

            # 2. Lazy ATL compilation & parameter-preserving analysis
            self.assertIn("Defer constant ATL transform compilation until first use", atl_src)
            self.assertIn("_retrom_analyze_params", atl_src)
            self.assertIn("if self.atl.constant is None:", atl_src)
            self.assertIn("if t.atl.constant is None:", atl_src)

            # 3. Ephemeral MEMFS cache writes removed from main.py
            self.assertNotIn("slast.save_cache()", main_src)
            self.assertNotIn("pyanalysis.save_cache()", main_src)
            if is_renpy8:
                self.assertNotIn("compile_cache.save()", main_src)
            else:
                self.assertNotIn("save_bytecode()", main_src)

            # 4. Execute the extracted PyCode class to verify lazy compilation, caching, and pickle compat
            tree = ast.parse(ast_src, filename=rel_zip + ":renpy/ast.py")
            pycode_node = next(
                n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "PyCode"
            )
            compile_calls = []

            def fake_py_compile(src, mode, **kwargs):
                compile_calls.append((src, mode, kwargs))
                if not is_renpy8 and mode == "eval":
                    # engine7 strips eval source before calling py_compile (matching py_compile_eval_bytecode)
                    self.assertEqual(src, src.strip())
                code_src = src.strip() if (is_renpy8 and mode == "eval") else src
                return compile(code_src, kwargs.get("filename", "<test>"), "exec" if mode == "hide" else mode)

            fake_renpy = types.SimpleNamespace(
                game=types.SimpleNamespace(
                    exception_info="",
                    script=types.SimpleNamespace(record_pycode=True, all_pycode=[]),
                ),
                python=types.SimpleNamespace(
                    py_compile=fake_py_compile,
                    ast=ast,
                ),
                bytecode_version=1,
            )

            class FakeObject(object):
                pass

            ns = {
                "renpy": fake_renpy,
                "Object": FakeObject,
                "PyExpr": type("PyExpr", (str,), {}),
                "PY2": not is_renpy8,
                "time": __import__("time"),
                "hashlib": hashlib,
                "bchr": lambda n: bytes([n]),
                "hash32": lambda s: 12345,
                "re": __import__("re"),
                "Any": object,
                "Literal": {("eval", "exec", "hide"): str},
            }
            # Strip class annotations for engine8 FakeObject so exec succeeds without cslots
            mod_ast = ast.Module(body=[pycode_node], type_ignores=[])
            if is_renpy8:
                pycode_node.body = [
                    stmt for stmt in pycode_node.body if not isinstance(stmt, ast.AnnAssign)
                ]
            exec(compile(mod_ast, rel_zip + ":PyCode", "exec"), ns)
            PyCode = ns["PyCode"]

            # Creating or unpickling PyCode must NOT trigger py_compile eagerly
            pc_exec = PyCode("x = 1 + 2", loc=("game/test.rpy", 10), mode="exec")
            pc_eval = PyCode("  1 + 2  ", loc=("game/test.rpy", 20), mode="eval")
            self.assertEqual(compile_calls, [])

            # Pickle state must omit compiled bytecode and stay lazy after __setstate__
            state = pc_exec.__getstate__()
            pc_restored = PyCode.__new__(PyCode)
            pc_restored.__setstate__(state)
            self.assertEqual(compile_calls, [])

            # First .bytecode access compiles once and caches on _bytecode
            bc1 = pc_restored.bytecode
            self.assertIsNotNone(bc1)
            self.assertEqual(len(compile_calls), 1)
            self.assertFalse(compile_calls[0][2].get("cache", True))
            self.assertIs(pc_restored.bytecode, bc1)
            self.assertEqual(len(compile_calls), 1)

            # Eval mode works cleanly (engine7 strips whitespace just like upstream py_compile_eval_bytecode)
            bc_eval = pc_eval.bytecode
            self.assertEqual(eval(bc_eval), 3)
            self.assertEqual(len(compile_calls), 2)
            self.assertIs(pc_eval.bytecode, bc_eval)
            self.assertEqual(len(compile_calls), 2)

            # 5. Execute extracted compile_all & ATLTransformBase to verify lazy parameter-preserving analyze
            atl_tree = ast.parse(atl_src, filename=rel_zip + ":renpy/atl.py")
            compile_all_node = next(
                n for n in atl_tree.body if isinstance(n, ast.FunctionDef) and n.name == "compile_all"
            )
            atl_cls_node = next(
                n for n in atl_tree.body if isinstance(n, ast.ClassDef) and n.name == "ATLTransformBase"
            )

            class FakeAtlParent(object):
                def take_execution_state(self, t):
                    pass

            class FakeRawBlock(object):
                def __init__(self, is_const=True):
                    self.constant = None
                    self.compiled_block = None
                    self.loc = ("game/test.rpy", 1)
                    self._is_const = is_const
                    self.analyzed_with = []
                    self.compile_calls = []

                def analyze(self, params):
                    self.analyzed_with.append(params)
                    self.constant = 2 if self._is_const else 0
                    if self.constant == 2:
                        self.compiled_block = types.SimpleNamespace(statements=[])

                def compile(self, ctx):
                    self.compile_calls.append(ctx)
                    return types.SimpleNamespace(statements=[])

            class FakeSig(object):
                def __init__(self, params):
                    self.parameters = params

                def apply_defaults(self, context, scope=None):
                    pass

            atl_ns = {
                "renpy": types.SimpleNamespace(
                    object=types.SimpleNamespace(Object=FakeAtlParent),
                    ast=types.SimpleNamespace(EMPTY_PARAMETERS=FakeSig({})),
                    config=types.SimpleNamespace(atl_start_on_show=False),
                    game=types.SimpleNamespace(
                        context=lambda: types.SimpleNamespace(init_phase=True),
                        exception_info="",
                    ),
                    display=types.SimpleNamespace(
                        predict=types.SimpleNamespace(predicting=False),
                        motion=types.SimpleNamespace(null=object()),
                    ),
                ),
                "Context": lambda d: types.SimpleNamespace(context=d),
                "Interpolation": type("Interpolation", (object,), {}),
                "GLOBAL_CONST": 2,
                "compile_queue": ["stale"],
                "deep_compare": lambda a, b: a == b,
            }
            exec(compile(ast.Module(body=[compile_all_node, atl_cls_node], type_ignores=[]), rel_zip + ":atl", "exec"), atl_ns)
            ATLTransformBase = atl_ns["ATLTransformBase"]
            atl_ns["compile_all"]()
            self.assertEqual(atl_ns["compile_queue"], [])

            # Parent transform defined with parameter `x`; bound child has empty parameters.
            # Lazy analyze on child must receive parent's original Signature (not empty child params).
            raw_atl = FakeRawBlock(is_const=False)
            parent_sig = FakeSig({"x": object()})
            child_sig = FakeSig({})
            parent_t = ATLTransformBase(raw_atl, {}, parent_sig)
            self.assertIsNone(raw_atl.constant)
            self.assertEqual(atl_ns["compile_queue"], [])
            child_t = ATLTransformBase(raw_atl, {"x": 0.5}, child_sig)
            child_t.parent_transform = parent_t
            self.assertIsNone(raw_atl.constant)
            child_t.compile()
            self.assertEqual(raw_atl.analyzed_with, [parent_sig])
            self.assertEqual(len(raw_atl.compile_calls), 1)

            # Constant ATL block analyzes lazily once on first compile and reuses compiled_block
            const_atl = FakeRawBlock(is_const=True)
            ct = ATLTransformBase(const_atl, {}, None)
            self.assertIsNone(const_atl.constant)
            blk = ct.compile()
            self.assertEqual(len(const_atl.analyzed_with), 1)
            self.assertIs(blk, const_atl.compiled_block)
            self.assertEqual(const_atl.compile_calls, [])

            # take_execution_state lazily analyzes unanalyzed source transform before GLOBAL_CONST check
            take_atl = FakeRawBlock(is_const=True)
            src_t = ATLTransformBase(take_atl, {}, None)
            dst_t = ATLTransformBase(take_atl, {}, None)
            dst_t.child = None
            src_t.st = src_t.at = src_t.st_offset = src_t.at_offset = 0
            dst_t.take_execution_state(src_t)
            self.assertEqual(len(take_atl.analyzed_with), 1)
            self.assertEqual(take_atl.constant, 2)


class TestImageHeaderSizeAndStartupOptimizations(unittest.TestCase):
    @staticmethod
    def _box(btype, payload):
        return struct.pack(">I", 8 + len(payload)) + btype + payload

    def _build_avif(self, width, height, extra_props=(), thumb=None):
        ftyp = self._box(b"ftyp", b"avif\x00\x00\x00\x00avifmif1")
        ispe_primary = self._box(b"ispe", struct.pack(">III", 0, width, height))
        props = [ispe_primary]
        for pt, pp in extra_props:
            props.append(self._box(pt, pp))
        if thumb is not None:
            props.append(self._box(b"ispe", struct.pack(">III", 0, thumb[0], thumb[1])))
        ipco = self._box(b"ipco", b"".join(props))
        # ipma: version 0, flags 0, 1 or 2 items
        ipma_entries = []
        primary_assocs = bytes([1 | 0x80] + [i + 2 for i in range(len(extra_props))])
        ipma_entries.append(struct.pack(">HB", 1, len(primary_assocs)) + primary_assocs)
        if thumb is not None:
            thumb_idx = 2 + len(extra_props)
            ipma_entries.append(struct.pack(">HBB", 2, 1, thumb_idx | 0x80))
        ipma = self._box(b"ipma", struct.pack(">II", 0, len(ipma_entries)) + b"".join(ipma_entries))
        iprp = self._box(b"iprp", ipco + ipma)
        pitm = self._box(b"pitm", struct.pack(">IH", 0, 1))
        meta = self._box(b"meta", struct.pack(">I", 0) + pitm + iprp)
        return ftyp + meta

    def test_parse_image_header_size_formats_and_fallbacks(self):
        # PNG
        png = b"\x89PNG\r\n\x1a\n" + struct.pack(">I", 13) + b"IHDR" + struct.pack(">II", 1920, 1080) + b"\x08\x06\x00\x00\x00"
        self.assertEqual(retrom_main._parse_image_header_size(png), (1920, 1080))

        # GIF89a
        gif = b"GIF89a" + struct.pack("<HH", 640, 480) + b"\x00\x00\x00"
        self.assertEqual(retrom_main._parse_image_header_size(gif), (640, 480))

        # BMP (negative top-down height)
        bmp = b"BM" + b"\x00" * 12 + struct.pack("<Iii", 40, 800, -600) + b"\x00" * 10
        self.assertEqual(retrom_main._parse_image_header_size(bmp), (800, 600))

        # WebP VP8X (no EXIF)
        w, h = 3840 - 1, 2160 - 1
        vp8x = (
            b"RIFF\x00\x00\x00\x00WEBPVP8X"
            + struct.pack("<I", 10)
            + bytes([0x20, 0, 0, 0, w & 0xFF, (w >> 8) & 0xFF, (w >> 16) & 0xFF, h & 0xFF, (h >> 8) & 0xFF, (h >> 16) & 0xFF])
        )
        self.assertEqual(retrom_main._parse_image_header_size(vp8x), (3840, 2160))

        # WebP VP8X with EXIF flag -> None (safe fallback)
        vp8x_exif = vp8x[:20] + bytes([0x28]) + vp8x[21:]
        self.assertIsNone(retrom_main._parse_image_header_size(vp8x_exif))

        # WebP VP8L
        bits = (1280 - 1) | ((720 - 1) << 14)
        vp8l = b"RIFF\x00\x00\x00\x00WEBPVP8L" + struct.pack("<IBI", 10, 0x2F, bits) + b"\x00" * 10
        self.assertEqual(retrom_main._parse_image_header_size(vp8l), (1280, 720))

        # WebP VP8 lossy
        vp8 = b"RIFF\x00\x00\x00\x00WEBPVP8 " + struct.pack("<I", 10) + b"\x00\x00\x00\x9d\x01\x2a" + struct.pack("<HH", 1024, 768)
        self.assertEqual(retrom_main._parse_image_header_size(vp8), (1024, 768))

        # JPEG with APP0 + SOF2
        jpeg = (
            b"\xff\xd8"
            + b"\xff\xe0" + struct.pack(">H", 6) + b"JFIF"
            + b"\xff\xc2" + struct.pack(">HBHH", 11, 8, 1440, 2560) + b"\x03\x01\x11\x00"
        )
        self.assertEqual(retrom_main._parse_image_header_size(jpeg), (2560, 1440))

        # AVIF primary + thumbnail disambiguation
        avif = self._build_avif(2560, 1440, thumb=(320, 180))
        self.assertEqual(retrom_main._parse_image_header_size(avif), (2560, 1440))

        # AVIF with irot rotation -> None (safe fallback)
        avif_rot = self._build_avif(2560, 1440, extra_props=[(b"irot", b"\x01")])
        self.assertIsNone(retrom_main._parse_image_header_size(avif_rot))

        # Truncated / empty / unknown -> None
        self.assertIsNone(retrom_main._parse_image_header_size(avif[:20]))
        self.assertIsNone(retrom_main._parse_image_header_size(b""))
        self.assertIsNone(retrom_main._parse_image_header_size(b"not an image"))

    def test_loader_hooks_cache_small_rpyc_fast_image_size_and_nonblocking_audio(self):
        png_bytes = b"\x89PNG\r\n\x1a\n" + struct.pack(">I", 13) + b"IHDR" + struct.pack(">II", 2560, 1440) + b"\x00" * 64
        rpyc_bytes = b"RENPY RPC2" + b"\x00" * 128
        bgm_bytes = b"OggS" + b"\x11" * (128 * 1024)
        archive_blob = rpyc_bytes + png_bytes + bgm_bytes
        rpyc_off = 0
        png_off = len(rpyc_bytes)
        bgm_off = png_off + len(png_bytes)

        fetch_calls = []
        async_fetches = {}
        next_req = [100]
        temp_files = []

        def fake_fetch_range(rel, offset, length):
            fetch_calls.append((rel, offset, length))
            return archive_blob[offset:offset + length]

        class FakeEmscripten(object):
            def run_script_int(self, code):
                if "__retromFetchRange(" in code:
                    # Parse args from window.__retromFetchRange(rel, off, len, out, true)
                    inner = code.split("__retromFetchRange(", 1)[1].rsplit(")", 1)[0]
                    parts = [p.strip() for p in inner.split(",")]
                    rel = json.loads(parts[0])
                    off = int(parts[1])
                    length = int(parts[2])
                    out_path = json.loads(parts[3])
                    bg = len(parts) >= 5 and parts[4] == "true"
                    self.assert_bg_flag(bg)
                    fetch_calls.append((rel, off, length, "bg"))
                    req_id = next_req[0]
                    next_req[0] += 1
                    async_fetches[req_id] = [0, out_path, archive_blob[off:off + length]]
                    temp_files.append(out_path)
                    return req_id
                if "__retromFetchStatus(" in code:
                    req_id = int(code.split("(", 1)[1].split(")", 1)[0])
                    st, out_path, payload = async_fetches[req_id]
                    if st == 1 and not os.path.exists(out_path):
                        os.makedirs(os.path.dirname(out_path), exist_ok=True)
                        with open(out_path, "wb") as f:
                            f.write(payload)
                    return st
                return 0

            def assert_bg_flag(self, bg):
                if not bg:
                    raise AssertionError("Expected background=true for non-blocking audio fetch")

            def run_script(self, code):
                pass

            def sleep(self, ms):
                pass

        # Minimal fake renpy module graph for _install_loader_hooks()
        fake_renpy = types.ModuleType("renpy")
        fake_config = types.ModuleType("renpy.config")
        fake_config.force_archives = False
        fake_config.archives = []
        fake_loader = types.ModuleType("renpy.loader")
        fake_loader.archives = [("/game/archive.rpa", {
            "script.rpyc": [(rpyc_off, len(rpyc_bytes))],
            "images/bg/sky.png": [(png_off, len(png_bytes))],
            "audio/bgm/theme.ogg": [(bgm_off, len(bgm_bytes))],
        })]
        fake_loader.lower_map = {}
        fake_loader.load_from_filesystem = lambda name: None
        fake_loader.load_from_archive = lambda name: None
        fake_loader.file_open_callbacks = [fake_loader.load_from_filesystem, fake_loader.load_from_archive]
        fake_loader.walkdir = lambda path, elide=None: iter(())
        fake_loader.transfn = lambda name: (_ for _ in ()).throw(IOError(name))

        class FakeImage(object):
            is_svg = False
            oversample = None

            def __init__(self, filename, oversample=None):
                self.filename = filename
                self.oversample = oversample

        class FakeScaledImage(FakeImage):
            pass

        orig_image_size_calls = []

        def orig_image_size(im_arg):
            orig_image_size_calls.append(im_arg)
            return (999, 888)

        fake_easy = types.ModuleType("renpy.easy")
        fake_easy.displayable = lambda x: FakeImage(x) if isinstance(x, str) else x
        fake_im = types.ModuleType("renpy.display.im")
        fake_im.Image = FakeImage
        fake_display = types.ModuleType("renpy.display")
        fake_display.im = fake_im
        fake_dcore = types.ModuleType("renpy.display.core")
        fake_dcore.Interface = type("Interface", (object,), {})
        fake_script = types.ModuleType("renpy.script")
        fake_script.Script = type("Script", (object,), {"load_appropriate_file": lambda self, *a: None})
        fake_pygame = types.ModuleType("renpy.pygame")
        fake_iostream = types.ModuleType("renpy.pygame.iostream")
        fake_iostream.IOBuffer = lambda data, name=None: io.BytesIO(data)
        fake_audio_pkg = types.ModuleType("renpy.audio")
        fake_audio = types.ModuleType("renpy.audio.audio")
        audio_not_ready = object()
        fake_audio.AudioNotReady = audio_not_ready
        orig_audio_calls = []
        fake_audio.load = lambda fn: (orig_audio_calls.append(fn), io.BytesIO(b"fallback"))[1]
        fake_audio.init = lambda: None
        fake_rps = types.ModuleType("renpy.audio.renpysound")
        fake_rps.play = lambda ch, f, *a, **kw: f
        fake_rps.queue = lambda ch, f, *a, **kw: f
        fake_exports = types.ModuleType("renpy.exports")
        fake_exports.image_size = orig_image_size
        fake_dexp = types.ModuleType("renpy.exports.displayexports")
        fake_dexp.image_size = orig_image_size
        fake_py = types.ModuleType("renpy.python")
        fake_py.py_compile = lambda *a, **kw: None

        fake_renpy.config = fake_config
        fake_renpy.loader = fake_loader
        fake_renpy.easy = fake_easy
        fake_renpy.display = fake_display
        fake_renpy.exports = fake_exports
        fake_renpy.image_size = orig_image_size

        injected = {
            "renpy": fake_renpy,
            "renpy.config": fake_config,
            "renpy.loader": fake_loader,
            "renpy.easy": fake_easy,
            "renpy.display": fake_display,
            "renpy.display.im": fake_im,
            "renpy.display.core": fake_dcore,
            "renpy.script": fake_script,
            "renpy.pygame": fake_pygame,
            "renpy.pygame.iostream": fake_iostream,
            "renpy.audio": fake_audio_pkg,
            "renpy.audio.audio": fake_audio,
            "renpy.audio.renpysound": fake_rps,
            "renpy.exports": fake_exports,
            "renpy.exports.displayexports": fake_dexp,
            "renpy.python": fake_py,
        }
        saved_mods = {k: sys.modules.get(k) for k in injected}
        saved_manifest = dict(retrom_main._manifest_files)
        saved_lower = dict(retrom_main._manifest_lower)
        saved_fetch = retrom_main._fetch_range
        saved_em = retrom_main.emscripten
        saved_init_th = retrom_main._init_texthook
        try:
            sys.modules.update(injected)
            retrom_main._manifest_files.clear()
            retrom_main._manifest_lower.clear()
            retrom_main._manifest_files["game/archive.rpa"] = len(archive_blob)
            retrom_main._manifest_lower["game/archive.rpa"] = "game/archive.rpa"
            retrom_main._fetch_range = fake_fetch_range
            retrom_main.emscripten = FakeEmscripten()
            retrom_main._init_texthook = lambda: False

            retrom_main._install_loader_hooks()

            # 1. Duplicate .rpyc load hits archive cache on 2nd open -> only 1 fetch!
            s1 = fake_loader.load_from_archive("script.rpyc")
            s2 = fake_loader.load_from_archive("script.rpyc")
            self.assertEqual(s1.read(), rpyc_bytes)
            self.assertEqual(s2.read(), rpyc_bytes)
            self.assertEqual(len(fetch_calls), 1)

            # 2. Fast renpy.image_size parses PNG header without calling orig_image_size and caches repeat calls
            self.assertEqual(fake_renpy.image_size("images/bg/sky.png"), (2560, 1440))
            self.assertEqual(fake_renpy.image_size("images/bg/sky.png"), (2560, 1440))
            self.assertEqual(orig_image_size_calls, [])
            self.assertEqual(len(fetch_calls), 2)
            # Subclass or oversampled image falls back cleanly to orig_image_size
            self.assertEqual(fake_renpy.image_size(FakeScaledImage("images/bg/sky.png")), (999, 888))
            self.assertEqual(fake_renpy.image_size(FakeImage("images/bg/sky.png", oversample=2.0)), (999, 888))
            self.assertEqual(len(orig_image_size_calls), 2)

            # 3. Non-blocking BGM load returns AudioNotReady while pending, then reuses staged MEMFS on repeat calls
            first = fake_audio.load("audio/bgm/theme.ogg")
            self.assertIs(first, audio_not_ready)
            self.assertEqual(len(fetch_calls), 3)
            # Poll while still in flight -> still AudioNotReady, zero extra fetches
            self.assertIs(fake_audio.load("audio/bgm/theme.ogg"), audio_not_ready)
            self.assertEqual(len(fetch_calls), 3)
            # Complete background download -> returns staged file handle, and 2nd call (loop queue) reuses it!
            async_fetches[100][0] = 1
            ready_f1 = fake_audio.load("audio/bgm/theme.ogg")
            self.assertIsNot(ready_f1, audio_not_ready)
            self.assertEqual(ready_f1.read(), bgm_bytes)
            ready_f1.close()
            ready_f2 = fake_audio.load("bgm/theme.ogg")
            self.assertEqual(ready_f2.read(), bgm_bytes)
            ready_f2.close()
            self.assertEqual(len(fetch_calls), 3)
            self.assertEqual(orig_audio_calls, [])
        finally:
            for p in temp_files:
                try:
                    os.unlink(p)
                except OSError:
                    pass
            retrom_main._fetch_range = saved_fetch
            retrom_main.emscripten = saved_em
            retrom_main._init_texthook = saved_init_th
            retrom_main._manifest_files.clear()
            retrom_main._manifest_files.update(saved_manifest)
            retrom_main._manifest_lower.clear()
            retrom_main._manifest_lower.update(saved_lower)
            for k, old in saved_mods.items():
                if old is None:
                    sys.modules.pop(k, None)
                else:
                    sys.modules[k] = old

    def test_materialize_writes_directly_without_tmp_copy(self):
        tmpdir = tempfile.mkdtemp(prefix="renpy-materialize-")
        recorded = []
        payload = b"RENPY RPC2 direct payload"
        saved_manifest = dict(retrom_main._manifest_files)
        saved_mat = set(retrom_main._materialized)
        saved_em = retrom_main.emscripten
        try:
            rel_nonempty = os.path.join(tmpdir.lstrip("/"), "game/ch01.rpyc")
            rel_empty = os.path.join(tmpdir.lstrip("/"), "game/empty.rpy")

            class FakeEm(object):
                def run_script_int(self, code):
                    if "__retromFetchRange(" in code:
                        inner = code.split("__retromFetchRange(", 1)[1].rsplit(")", 1)[0]
                        parts = [p.strip() for p in inner.split(",")]
                        rel = json.loads(parts[0])
                        off = int(parts[1])
                        length = int(parts[2])
                        out_path = json.loads(parts[3])
                        recorded.append((rel, off, length, out_path))
                        with open(out_path, "wb") as f:
                            f.write(payload)
                        return 0
                    return 0

                def run_script_string(self, code):
                    return ""

                def sleep(self, ms):
                    pass

            retrom_main._manifest_files.clear()
            retrom_main._materialized.clear()
            retrom_main._manifest_files[rel_nonempty] = len(payload)
            retrom_main._manifest_files[rel_empty] = 0
            retrom_main.emscripten = FakeEm()

            out1 = retrom_main._materialize(rel_nonempty)
            self.assertEqual(out1, "/" + rel_nonempty)
            self.assertEqual(len(recorded), 1)
            self.assertEqual(recorded[0], (rel_nonempty, 0, len(payload), "/" + rel_nonempty))
            self.assertNotIn("/tmp/_retrom_r_", recorded[0][3])
            with open(out1, "rb") as f:
                self.assertEqual(f.read(), payload)

            # Repeat call hits _materialized set -> 0 extra fetches
            self.assertEqual(retrom_main._materialize(rel_nonempty), out1)
            self.assertEqual(len(recorded), 1)

            # 0-byte file creates empty target directly without calling __retromFetchRange
            out2 = retrom_main._materialize(rel_empty)
            self.assertEqual(out2, "/" + rel_empty)
            with open(out2, "rb") as f:
                self.assertEqual(f.read(), b"")
            self.assertEqual(len(recorded), 1)
        finally:
            import shutil
            shutil.rmtree(tmpdir, ignore_errors=True)
            retrom_main.emscripten = saved_em
            retrom_main._manifest_files.clear()
            retrom_main._manifest_files.update(saved_manifest)
            retrom_main._materialized.clear()
            retrom_main._materialized.update(saved_mat)


class TestDerivedVideoPlayback(unittest.TestCase):
    def test_key_normalization_and_matching(self):
        keys = {"video/mv_011.avi", "audio/movies/intro.mkv", "video/caf\u00e9.avi"}
        self.assertEqual(retrom_main._match_derived_video_key("video/MV_011.AVI", keys), "video/mv_011.avi")
        self.assertEqual(retrom_main._match_derived_video_key("/game/video\\mv_011.avi", keys), "video/mv_011.avi")
        self.assertEqual(retrom_main._match_derived_video_key("movies/intro.mkv", keys), "audio/movies/intro.mkv")
        self.assertEqual(retrom_main._match_derived_video_key("video/cafe\u0301.avi", keys), "video/caf\u00e9.avi")
        self.assertIsNone(retrom_main._match_derived_video_key("video/missing.avi", keys))
        self.assertIsNone(retrom_main._match_derived_video_key("video/mv_011.avi", set()))

    def test_derived_video_async_load_and_movie_channel_dispatch(self):
        saved_em = retrom_main.emscripten
        saved_mods = {}
        mod_names = [
            "renpy", "renpy.loader", "renpy.config", "renpy.game",
            "renpy.audio", "renpy.audio.audio", "renpy.audio.renpysound",
            "renpy.display", "renpy.display.core", "renpy.display.im",
            "renpy.pygame", "renpy.pygame.iostream",
            "renpy.script", "renpy.python",
            "renpy.easy", "renpy.exports", "renpy.revertable",
        ]
        for mn in mod_names:
            saved_mods[mn] = sys.modules.get(mn)
        saved_init_th = retrom_main._init_texthook
        try:
            poll_state = [0]
            played = []
            skipped = []
            orig_loads = []
            not_ready = object()

            class FakeEm(object):
                def run_script_string(self, code):
                    if "__retromGetDerivedVideoKeys" in code:
                        return json.dumps(["video/mv_011.avi"])
                    if "__retromGetDerivedVideoUrl" in code:
                        return "url:blob:http://localhost/clip-1"
                    return ""

                def run_script_int(self, code):
                    if "_retromIsVideoFailed" in code:
                        return 0
                    if "__retromRequestDerivedVideo" in code:
                        return 7
                    if "__retromPollDerivedVideo(7)" in code:
                        return poll_state[0]
                    return 0

                def run_script(self, code):
                    if "_retromSkipUnsupportedVideo" in code:
                        skipped.append(code)

                def sleep(self, ms):
                    pass

            renpy_mod = types.ModuleType("renpy")
            loader_mod = types.ModuleType("renpy.loader")
            loader_mod.archives = []
            loader_mod.lower_map = {}
            loader_mod.load_core = lambda name: None
            loader_mod.loadable = lambda name, directory=None: False
            loader_mod.listdirfiles = lambda common=True: []
            loader_mod.load_from_filesystem = lambda name: None
            loader_mod.load_from_archive = lambda name: None
            loader_mod.file_open_callbacks = [loader_mod.load_from_filesystem, loader_mod.load_from_archive]
            loader_mod.walkdir = lambda path, elide=None: iter(())
            loader_mod.transfn = lambda name: (_ for _ in ()).throw(IOError(name))
            config_mod = types.ModuleType("renpy.config")
            config_mod.force_archives = False
            config_mod.gamedir = "/game"
            config_mod.commondir = "/renpy/common"
            config_mod.archives = []
            game_mod = types.ModuleType("renpy.game")
            audio_pkg = types.ModuleType("renpy.audio")
            audio_mod = types.ModuleType("renpy.audio.audio")
            audio_mod.AudioNotReady = not_ready
            audio_mod.channels = {}
            audio_mod.load = lambda fn: orig_loads.append(fn) or "ORIG:" + fn
            audio_mod.init = lambda: True
            rps_mod = types.ModuleType("renpy.audio.renpysound")
            rps_mod.set_video = lambda ch, vid, *a, **kw: None
            rps_mod.play = lambda ch, f, *a, **kw: played.append(("play", ch, f, a))
            rps_mod.queue = lambda ch, f, *a, **kw: played.append(("queue", ch, f, a))
            display_mod = types.ModuleType("renpy.display")
            dcore_mod = types.ModuleType("renpy.display.core")
            dcore_mod.Interface = type("Interface", (object,), {})
            im_mod = types.ModuleType("renpy.display.im")
            pygame_mod = types.ModuleType("renpy.pygame")
            iostream_mod = types.ModuleType("renpy.pygame.iostream")
            iostream_mod.IOBuffer = lambda data, name=None: io.BytesIO(data)
            script_mod = types.ModuleType("renpy.script")
            script_mod.Script = type("Script", (object,), {"load_appropriate_file": lambda self, *a: None})
            py_mod = types.ModuleType("renpy.python")
            py_mod.py_compile = lambda *a, **kw: None
            easy_mod = types.ModuleType("renpy.easy")
            exports_mod = types.ModuleType("renpy.exports")
            rev_mod = types.ModuleType("renpy.revertable")
            rev_mod.RevertableObject = type("RevertableObject", (object,), {})

            renpy_mod.loader = loader_mod
            renpy_mod.config = config_mod
            renpy_mod.game = game_mod
            renpy_mod.audio = audio_pkg
            audio_pkg.audio = audio_mod
            audio_pkg.renpysound = rps_mod
            renpy_mod.display = display_mod
            display_mod.core = dcore_mod
            display_mod.im = im_mod
            renpy_mod.easy = easy_mod
            renpy_mod.exports = exports_mod
            renpy_mod.revertable = rev_mod

            for name, mod in [
                ("renpy", renpy_mod), ("renpy.loader", loader_mod),
                ("renpy.config", config_mod), ("renpy.game", game_mod),
                ("renpy.audio", audio_pkg), ("renpy.audio.audio", audio_mod),
                ("renpy.audio.renpysound", rps_mod), ("renpy.display", display_mod),
                ("renpy.display.core", dcore_mod), ("renpy.display.im", im_mod),
                ("renpy.pygame", pygame_mod), ("renpy.pygame.iostream", iostream_mod),
                ("renpy.script", script_mod), ("renpy.python", py_mod),
                ("renpy.easy", easy_mod), ("renpy.exports", exports_mod),
                ("renpy.revertable", rev_mod),
            ]:
                sys.modules[name] = mod

            retrom_main.emscripten = FakeEm()
            retrom_main._init_texthook = lambda: False
            retrom_main._install_loader_hooks()

            # 1. Initial load starts async Blob request and returns AudioNotReady
            r1 = audio_mod.load("video/mv_011.avi")
            self.assertIs(r1, not_ready)
            # 2. Still pending -> returns AudioNotReady
            r2 = audio_mod.load("video/mv_011.avi")
            self.assertIs(r2, not_ready)
            # 3. Materialized -> returns _RetromDerivedVideo carrying url:blob:...
            poll_state[0] = 1
            r3 = audio_mod.load("video/mv_011.avi")
            self.assertIsInstance(r3, retrom_main._RetromDerivedVideo)
            self.assertEqual(r3.url, "url:blob:http://localhost/clip-1")

            # 4. On movie channel: passes url:blob:... straight to renpysound.play without MEMFS staging
            rps_mod.set_video(3, 1, False)
            rps_mod.play(3, r3, "video/mv_011.avi")
            self.assertEqual(played, [("play", 3, "url:blob:http://localhost/clip-1", ("video/mv_011.avi",))])
            self.assertEqual(skipped, [])

            # 5. On non-movie audio channel: safely skips instead of throwing URL error in _audio.js
            rps_mod.play(0, r3, "video/mv_011.avi")
            self.assertEqual(len(played), 1)
            self.assertEqual(len(skipped), 1)

            # 6. Non-derived normal file falls through cleanly to original loader
            r4 = audio_mod.load("bgm/theme.ogg")
            self.assertEqual(r4, "ORIG:bgm/theme.ogg")
        finally:
            retrom_main.emscripten = saved_em
            retrom_main._init_texthook = saved_init_th
            for mn, old in saved_mods.items():
                if old is None:
                    sys.modules.pop(mn, None)
                else:
                    sys.modules[mn] = old


class TestCtypesCompat(unittest.TestCase):
    def test_ctypes_stub_installed_when_native_ctypes_unavailable(self):
        class BlockCtypesFinder(object):
            def find_spec(self, fullname, path=None, target=None):
                if fullname == "ctypes" or fullname.startswith("ctypes.") or fullname == "_ctypes":
                    raise ImportError("No module named '_ctypes'")
                return None

            def find_module(self, fullname, path=None):
                if fullname == "ctypes" or fullname.startswith("ctypes.") or fullname == "_ctypes":
                    raise ImportError("No module named '_ctypes'")
                return None

        saved = {
            k: sys.modules.pop(k)
            for k in list(sys.modules.keys())
            if k == "ctypes" or k.startswith("ctypes.") or k == "_ctypes"
        }
        finder = BlockCtypesFinder()
        sys.meta_path.insert(0, finder)
        try:
            retrom_main._install_web_compat()

            import ctypes
            import ctypes.util
            import ctypes.wintypes

            # Core scalar types, array factories, Structure/Union, POINTER, byref, sizeof
            val = ctypes.c_int(42)
            self.assertEqual(val.value, 42)
            arr_type = ctypes.c_int * 4
            arr = arr_type(1, 2, 3, 4)
            self.assertEqual(len(arr), 4)

            class FakeRect(ctypes.Structure):
                _fields_ = [("left", ctypes.c_long), ("top", ctypes.c_long)]

            rect = FakeRect(10, 20)
            self.assertIsNotNone(ctypes.byref(rect))
            self.assertGreaterEqual(ctypes.sizeof(ctypes.c_void_p), 4)
            self.assertIsNotNone(ctypes.POINTER(ctypes.c_int))

            buf = ctypes.create_string_buffer(16)
            self.assertEqual(len(buf.raw), 16)

            # Submodules
            self.assertIsNone(ctypes.util.find_library("SDL2"))
            self.assertTrue(hasattr(ctypes.wintypes, "RECT"))
            self.assertTrue(hasattr(ctypes.wintypes, "DWORD"))
            self.assertTrue(hasattr(ctypes.wintypes, "HWND"))

            # Native library loads and function pointers fail cleanly with OSError
            with self.assertRaises(OSError):
                ctypes.CDLL(None)
            with self.assertRaises(OSError):
                ctypes.WinDLL("user32.dll")
            with self.assertRaises(OSError):
                _ = ctypes.windll.user32
            with self.assertRaises(OSError):
                ctypes.cdll.LoadLibrary("libc.so.6")
            fn = ctypes.CFUNCTYPE(None, ctypes.c_int, ctypes.c_int)(0x1234)
            with self.assertRaises(OSError):
                fn(0, 0)
            wfn = ctypes.WINFUNCTYPE(None, ctypes.c_int)(0x5678)
            with self.assertRaises(OSError):
                wfn(0)
        finally:
            sys.meta_path.remove(finder)
            for k in list(sys.modules.keys()):
                if k == "ctypes" or k.startswith("ctypes.") or k == "_ctypes":
                    sys.modules.pop(k, None)
            sys.modules.update(saved)

    def test_scan_games_detects_ctypes_imports(self):
        spec = importlib.util.spec_from_file_location(
            "scan_games", os.path.join(REPO_ROOT, "scripts", "scan-games.py")
        )
        sg = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(sg)
        with tempfile.NamedTemporaryFile(suffix=".zip", delete=False) as tf:
            zpath = tf.name
        try:
            with zipfile.ZipFile(zpath, "w") as zf:
                zf.writestr("game/libs/border.py", "import ctypes\nlib = ctypes.CDLL(None)\n")
                zf.writestr("game/script.rpy", "label start:\n    'hi'\n")
            rep = sg.scan_zip(zpath)
            self.assertEqual(rep["ctypes_import_files"], ["game/libs/border.py"])
        finally:
            os.unlink(zpath)


if __name__ == "__main__":
    unittest.main()
