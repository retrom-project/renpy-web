#!/usr/bin/env python3
"""Unit and build verification tests for renpy-web."""

import ast
import hashlib
import importlib.util
import json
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

                # 5. main.py included and matches src/retrom_main.py
                with open(os.path.join(REPO_ROOT, "src", "retrom_main.py"), "rb") as f:
                    expected_main = f.read()
                self.assertEqual(zf.read("main.py"), expected_main)

                # 6. Ren'Py 8 bundles built-in CJK font _WenQuanYiMicroHei.woff2
                if is_r8:
                    self.assertIn("renpy/common/_WenQuanYiMicroHei.woff2", zf.namelist())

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
            # Verify Ren'Py 7 bundles built-in CJK fallback font from the Ren'Py 7 SDK
            with zipfile.ZipFile(os.path.join(self.tmpdir, "renpy7", "engine7.zip"), "r") as z7:
                self.assertIn("renpy/common/_SourceHanSansLite.ttf", z7.namelist())
            with zipfile.ZipFile(os.path.join(self.tmpdir, "renpy8", "engine8.zip"), "r") as z8:
                self.assertIn("renpy/common/_WenQuanYiMicroHei.woff2", z8.namelist())
        finally:
            import shutil
            shutil.rmtree(tmpdir2, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
