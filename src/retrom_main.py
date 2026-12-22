# -*- coding: utf-8 -*-
# Retrom Ren'Py Web Bootstrap (Python 2.7 and Python 3.12 compatible)
from __future__ import print_function, division, absolute_import
import sys
import os
import io
import json
import errno
import atexit
import time
import unicodedata

IS_PY3 = sys.version_info[0] >= 3
_monotonic = getattr(time, "monotonic", time.time)

try:
    import emscripten
except ImportError:
    emscripten = None


# Cooperative main-thread yielder active ONLY during Ren'Py startup (import_all,
# script loading, init blocks, ATL/screen compilation) so heavy synchronous Python
# startup work never freezes the shared browser main thread or host toolbar.
# Automatically disabled when Interface.start() / presplash.end() runs so gameplay
# incurs zero overhead.
_STARTUP_YIELD_INTERVAL_S = 0.080
_STARTUP_YIELD_SLEEP_MS = 1
_FRAME_YIELD_COOLDOWN_S = 0.008
_startup_yield_active = [False]
_startup_yield_last = [0.0]
_startup_yield_busy = [False]
_startup_yield_tool_id = [None]
_startup_yield_calls = [0]
_last_browser_sleep_at = [0.0]
_suppress_redundant_sleep0 = [False]
_orig_em_sleep = [None]


def _retrom_noop_method(self, *args, **kwargs):
    return None


def _install_emscripten_sleep_hook():
    if emscripten is None or _orig_em_sleep[0] is not None:
        return
    orig = getattr(emscripten, "sleep", None)
    if orig is None:
        return
    _orig_em_sleep[0] = orig

    def _retrom_em_sleep(ms):
        if ms == 0 and _suppress_redundant_sleep0[0]:
            if (_monotonic() - _last_browser_sleep_at[0]) < _FRAME_YIELD_COOLDOWN_S:
                return
        orig(ms)
        _last_browser_sleep_at[0] = _monotonic()

    try:
        emscripten.sleep = _retrom_em_sleep
    except Exception:
        _orig_em_sleep[0] = None


def _maybe_startup_yield():
    if not _startup_yield_active[0] or _startup_yield_busy[0] or emscripten is None:
        return False
    now = _monotonic()
    if now - _startup_yield_last[0] < _STARTUP_YIELD_INTERVAL_S:
        return False
    _startup_yield_busy[0] = True
    try:
        emscripten.sleep(_STARTUP_YIELD_SLEEP_MS)
        return True
    except Exception:
        return False
    finally:
        _startup_yield_last[0] = _monotonic()
        _startup_yield_busy[0] = False


def _note_startup_yielded():
    if _startup_yield_active[0]:
        _startup_yield_last[0] = _monotonic()


def _on_monitoring_py_start(code, offset):
    c = _startup_yield_calls[0] + 1
    _startup_yield_calls[0] = c
    if (c & 511) == 0:
        _maybe_startup_yield()


def _start_startup_yielder():
    if _startup_yield_active[0] or emscripten is None:
        return
    _startup_yield_active[0] = True
    _startup_yield_last[0] = _monotonic()
    _startup_yield_calls[0] = 0
    mon = getattr(sys, "monitoring", None)
    if mon is not None:
        for tid in (getattr(mon, "OPTIMIZER_ID", 5), 4, 3):
            try:
                mon.use_tool_id(tid, "retrom_startup_yield")
                mon.register_callback(tid, mon.events.PY_START, _on_monitoring_py_start)
                mon.set_events(tid, mon.events.PY_START)
                _startup_yield_tool_id[0] = tid
                break
            except Exception:
                continue


def _stop_startup_yielder():
    _startup_yield_active[0] = False
    tid = _startup_yield_tool_id[0]
    if tid is not None:
        _startup_yield_tool_id[0] = None
        mon = getattr(sys, "monitoring", None)
        if mon is not None:
            try:
                mon.set_events(tid, 0)
            except Exception:
                pass
            try:
                mon.register_callback(tid, mon.events.PY_START, None)
            except Exception:
                pass
            try:
                mon.free_tool_id(tid)
            except Exception:
                pass


def _js_int(code):
    return emscripten.run_script_int(code)


def _js_str(code):
    return emscripten.run_script_string(code)


def _js_run(code):
    emscripten.run_script(code)


_req_counter = [0]
_manifest_files = {}   # canonical relpath -> size (int)
_manifest_lower = {}   # NFC-lowercased relpath -> canonical relpath
_game_files_list = []  # relpaths under game/ (stripped of "game/")
_rpa_files_list = []   # (sub, relpath, size)
_materialized = set()  # relpaths written to MEMFS
_root_initial = []     # list of materialized root relpaths outside game/


def _fetch_range(relpath, offset, length):
    if length <= 0:
        return b""
    _req_counter[0] += 1
    tmp_path = "/tmp/_retrom_r_%d.bin" % _req_counter[0]
    try:
        os.makedirs("/tmp")
    except OSError:
        pass
    js = "window.__retromFetchRange(%s, %d, %d, %s)" % (
        json.dumps(relpath),
        int(offset),
        int(length),
        json.dumps(tmp_path),
    )
    req_id = _js_int(js)
    if req_id < 0:
        err = _js_str("window.__retromLastError()")
        raise IOError("Range fetch failed for %s: %s" % (relpath, err))
    if req_id == 0:
        _maybe_startup_yield()
    else:
        while True:
            st = _js_int("window.__retromFetchStatus(%d)" % req_id)
            if st == 1:
                break
            if st < 0:
                err = _js_str("window.__retromFetchError(%d)" % req_id)
                raise IOError("Range fetch failed for %s: %s" % (relpath, err))
            emscripten.sleep(1)
        _note_startup_yielded()
    with open(tmp_path, "rb") as f:
        data = f.read()
    try:
        os.unlink(tmp_path)
    except OSError:
        pass
    return data


class _RangeFile(object):
    def __init__(self, relpath, size):
        self.relpath = relpath
        self.size = size
        self.pos = 0

    def seek(self, offset, whence=0):
        if whence == 0:
            self.pos = offset
        elif whence == 1:
            self.pos += offset
        elif whence == 2:
            self.pos = self.size + offset
        if self.pos < 0:
            self.pos = 0
        if self.pos > self.size:
            self.pos = self.size
        return self.pos

    def tell(self):
        return self.pos

    def read(self, n=-1):
        if n is None or n < 0:
            n = self.size - self.pos
        else:
            n = min(n, self.size - self.pos)
        if n <= 0:
            return b""
        data = _fetch_range(self.relpath, self.pos, n)
        self.pos += len(data)
        return data

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def close(self):
        pass


def _materialize(relpath):
    if relpath in _materialized:
        return "/" + relpath
    size = _manifest_files.get(relpath)
    if size is None:
        return None
    full = "/" + relpath
    parent = os.path.dirname(full)
    if parent and not os.path.isdir(parent):
        try:
            os.makedirs(parent)
        except OSError:
            pass
    data = _fetch_range(relpath, 0, size)
    with open(full, "wb") as f:
        f.write(data)
    _materialized.add(relpath)
    return full


def _should_skip_manifest_path(p):
    pl = p.lower()
    if pl.startswith("renpy/") or pl.startswith("lib/") or pl.startswith("common/"):
        return True
    if ".app/" in pl:
        return True
    if pl.startswith("game/cache/") or pl == "game/bytecode.rpyb":
        return True
    if pl.endswith((".exe", ".dll", ".so", ".dylib", ".sh", ".app")):
        return True
    return False


def _init_manifest():
    raw = _js_str("window.__retromGetManifestJson()")
    entries = json.loads(raw)
    try:
        os.makedirs("/game")
    except OSError:
        pass
    for entry in entries:
        p = entry["path"].lstrip("/")
        if _should_skip_manifest_path(p):
            continue
        sz = int(entry["size"])
        _manifest_files[p] = sz
        _manifest_lower[unicodedata.normalize("NFC", p.lower())] = p
        if p.lower().startswith("game/"):
            sub = p[5:]
            _game_files_list.append(sub)
            pl = sub.lower()
            if pl.endswith(".rpa") or pl.endswith(".rpi"):
                _rpa_files_list.append((sub, p, sz))
            elif (pl.startswith("python-packages/") or pl.endswith(".py")) and sz <= 4 * 1024 * 1024:
                _materialize(p)
        else:
            if sz <= 2 * 1024 * 1024:
                _materialize(p)
                _root_initial.append(p)
    # Apply any restored root overlay mutations (added/modified/deleted root files like characters/*.chr)
    _js_run("window.__retromApplyRootOverlay && window.__retromApplyRootOverlay(%s);" % json.dumps(_root_initial))


def _install_web_compat():
    import types
    import threading
    import socket

    # Python 2.5 sets compatibility (for Ren'Py 6.10 games running on 7.8.7/8.x)
    try:
        import sets
    except ImportError:
        sets_stub = types.ModuleType("sets")
        sets_stub.BaseSet = set
        sets_stub.Set = set
        sets_stub.ImmutableSet = frozenset
        sys.modules["sets"] = sets_stub

    # fcntl no-op stub (desktop single-instance file lockers such as singleton.py)
    try:
        import fcntl
    except ImportError:
        fcntl_stub = types.ModuleType("fcntl")
        fcntl_stub.LOCK_EX = 2
        fcntl_stub.LOCK_SH = 1
        fcntl_stub.LOCK_NB = 4
        fcntl_stub.LOCK_UN = 8
        fcntl_stub.F_GETFD = 1
        fcntl_stub.F_SETFD = 2
        fcntl_stub.F_GETFL = 3
        fcntl_stub.F_SETFL = 4
        fcntl_stub.FD_CLOEXEC = 1
        fcntl_stub.flock = lambda fd, op: None
        fcntl_stub.lockf = lambda fd, cmd, *args: None
        fcntl_stub.fcntl = lambda fd, cmd, arg=0: 0
        fcntl_stub.ioctl = lambda fd, req, arg=0, mutate=True: 0
        sys.modules["fcntl"] = fcntl_stub

    # ssl stand-in
    try:
        import ssl
    except ImportError:
        class SSLError(OSError):
            pass

        def unavailable(*args, **kwargs):
            raise SSLError("TLS is not available in the browser")

        stub = types.ModuleType("ssl")
        stub.SSLError = SSLError
        stub.SSLContext = unavailable
        stub.create_default_context = unavailable
        stub.wrap_socket = unavailable
        stub.HAS_SNI = False
        stub.HAS_ALPN = False
        stub.HAS_NPN = False
        stub.OPENSSL_VERSION = ""
        stub.OPENSSL_VERSION_INFO = (0, 0, 0, 0, 0)
        stub.CERT_NONE = 0
        stub.CERT_OPTIONAL = 1
        stub.CERT_REQUIRED = 2
        if IS_PY3:
            def _missing(name):
                if name.startswith("__"):
                    raise AttributeError(name)
                if name.startswith("HAS_"):
                    return False
                if name[:1].isupper() and (name.isupper() or "_" in name):
                    return 0
                return unavailable
            stub.__getattr__ = _missing
        sys.modules["ssl"] = stub

    # urllib3 emscripten stand-in (avoids Pyodide js dependency)
    em_mod = types.ModuleType("urllib3.contrib.emscripten")
    em_mod.inject_into_urllib3 = lambda: None
    em_mod.extract_from_urllib3 = lambda: None
    sys.modules["urllib3.contrib.emscripten"] = em_mod

    if IS_PY3:
        import builtins
        sys.modules.setdefault("__builtin__", builtins)
        import importlib.util

        class LegacyFinders(object):
            def find_spec(self, fullname, path=None, target=None):
                for finder in list(sys.meta_path):
                    if finder is self or hasattr(finder, "find_spec") or not hasattr(finder, "find_module"):
                        continue
                    try:
                        loader = finder.find_module(fullname, path)
                    except Exception:
                        loader = None
                    if loader is not None:
                        return importlib.util.spec_from_loader(fullname, loader)
                return None

        sys.meta_path.insert(0, LegacyFinders())

    # Python 2.7 Emscripten threading.pyo omits Timer, Semaphore, BoundedSemaphore,
    # active_count/activeCount, enumerate, and main_thread. Fill them in cleanly.
    if not hasattr(threading, "Semaphore"):
        class _CompatSemaphore(object):
            def __init__(self, value=1):
                if value < 0:
                    raise ValueError("semaphore initial value must be >= 0")
                self._value = value

            def acquire(self, blocking=True, timeout=None):
                if self._value > 0:
                    self._value -= 1
                    return True
                return False

            __enter__ = acquire

            def release(self):
                self._value += 1

            def __exit__(self, t, v, tb):
                self.release()

        threading.Semaphore = _CompatSemaphore

    if not hasattr(threading, "BoundedSemaphore"):
        class _CompatBoundedSemaphore(threading.Semaphore):
            def __init__(self, value=1):
                threading.Semaphore.__init__(self, value)
                self._initial_value = value

            def release(self):
                if self._value >= self._initial_value:
                    raise ValueError("Semaphore released too many times")
                self._value += 1

        threading.BoundedSemaphore = _CompatBoundedSemaphore

    if not hasattr(threading, "main_thread"):
        threading.main_thread = getattr(threading, "current_thread", lambda: None)
    if not hasattr(threading, "active_count"):
        threading.active_count = lambda: 1
    if not hasattr(threading, "activeCount"):
        threading.activeCount = threading.active_count
    if not hasattr(threading, "enumerate"):
        threading.enumerate = lambda: [threading.current_thread()] if hasattr(threading, "current_thread") else []

    if not hasattr(threading, "Timer"):
        class _CompatTimer(threading.Thread):
            def __init__(self, interval, function, args=None, kwargs=None):
                threading.Thread.__init__(self)
                self.interval = interval
                self.function = function
                self.args = list(args) if args is not None else []
                self.kwargs = dict(kwargs) if kwargs is not None else {}
                self.finished = threading.Event()

            def cancel(self):
                self.finished.set()

            def run(self):
                if not self.finished.is_set():
                    try:
                        self.function(*self.args, **self.kwargs)
                    finally:
                        self.finished.set()

            def start(self):
                if self.finished.is_set():
                    return
                try:
                    import renpy
                    if (
                        not renpy.game.context().init_phase
                        and getattr(renpy.display, "interface", None) is not None
                    ):
                        def _deferred():
                            if not self.finished.is_set():
                                try:
                                    self.function(*self.args, **self.kwargs)
                                finally:
                                    self.finished.set()
                            return None
                        renpy.invoke_in_main_thread(_deferred)
                        return
                except Exception:
                    pass
                if self.interval <= 0:
                    self.run()

        threading.Timer = _CompatTimer

    # Gracefully skip game-store background threads that cannot start in single-threaded WASM
    orig_start = threading.Thread.start

    def _start_or_skip(self):
        try:
            orig_start(self)
        except RuntimeError:
            target = getattr(self, "_target", None)
            owner = target if target is not None else type(self)
            mod = getattr(owner, "__module__", "")
            if not mod.startswith("store"):
                raise
            self.is_alive = lambda: False
            self.join = lambda timeout=None: None

    threading.Thread.start = _start_or_skip

    if not hasattr(socket, "AF_UNIX"):
        socket.AF_UNIX = 1
    orig_connect_ex = socket.socket.connect_ex

    def _connect_ex_or_errno(self, address):
        try:
            return orig_connect_ex(self, address)
        except OSError as e:
            return getattr(e, "errno", None) or errno.ECONNREFUSED

    socket.socket.connect_ex = _connect_ex_or_errno


def _rpa_intervals_valid(pairs, limit):
    non_empty = sorted(set((off, dlen) for off, dlen in pairs if dlen > 0))
    if not non_empty:
        return True
    prev_end = 0
    for off, dlen in non_empty:
        if off < 34 or dlen < 0 or off + dlen > limit:
            return False
        if off < prev_end:
            return False
        prev_end = off + dlen
    return True


def _maybe_fix_swapped_rpa_index(index, file_header):
    if not index or not file_header.startswith(b"RPA-3.0 "):
        return index
    try:
        idx_off = int(file_header[8:24], 16)
    except Exception:
        return index
    pairs = []
    for entries in index.values():
        for t in entries:
            if len(t) >= 2:
                pairs.append((t[0], t[1]))
    if not pairs:
        return index
    if _rpa_intervals_valid(pairs, idx_off):
        return index
    swapped_pairs = [(b, a) for a, b in pairs]
    if not _rpa_intervals_valid(swapped_pairs, idx_off):
        return index
    fixed = {}
    for k, entries in index.items():
        new_entries = []
        for t in entries:
            if len(t) == 2:
                new_entries.append((t[1], t[0]))
            elif len(t) >= 3:
                new_entries.append((t[1], t[0]) + tuple(t[2:]))
            else:
                new_entries.append(t)
        fixed[k] = new_entries
    return fixed


def _install_loader_hooks():
    import renpy
    import renpy.loader as loader

    if IS_PY3:
        from renpy.pygame.iostream import IOBuffer

        def _make_stream(data, name):
            return io.BufferedReader(IOBuffer(data, name=name))
    else:
        RWopsIO = loader.RWopsIO

        def _make_stream(data, name):
            return RWopsIO.from_buffer(data, name=name)

    orig_walkdir = loader.walkdir

    def _retrom_walkdir(path, elide=None):
        seen = set()
        for item in orig_walkdir(path, elide=elide) if elide is not None else orig_walkdir(path):
            seen.add(item)
            yield item
        norm = os.path.abspath(path).rstrip("/")
        if norm == "/game":
            for sub in _game_files_list:
                if sub not in seen:
                    seen.add(sub)
                    yield sub

    loader.walkdir = _retrom_walkdir

    def _resolve_game_rel(name):
        name_clean = name.lstrip("/")
        cand = "game/" + name_clean
        if cand in _manifest_files:
            return cand
        low = unicodedata.normalize("NFC", cand.lower())
        return _manifest_lower.get(low)

    orig_transfn = loader.transfn

    def _retrom_transfn(name):
        try:
            return orig_transfn(name)
        except Exception:
            rel = _resolve_game_rel(name)
            if rel is not None:
                pl = rel.lower()
                if pl.endswith(".rpa") or pl.endswith(".rpi"):
                    return "/" + rel
                return _materialize(rel)
            raise

    loader.transfn = _retrom_transfn

    def _retrom_index_archives():
        if IS_PY3:
            loader.arc_files.sort(reverse=True)
            loader.archives[:] = []
            renpy.config.archives[:] = []
            for stem, ext, fn in loader.arc_files:
                rel = fn.lstrip("/")
                if rel in _manifest_files:
                    f = _RangeFile(rel, _manifest_files[rel])
                elif os.path.exists(fn):
                    f = open(fn, "rb")
                else:
                    continue
                with f:
                    peek, handlers = loader.archive_handlers.spec(ext)
                    file_header = f.read(max(peek, 40))
                    for header, handler in handlers:
                        if not file_header.startswith(header):
                            continue
                        f.seek(0, 0)
                        index = handler.read_index(f)
                        index = _maybe_fix_swapped_rpa_index(index, file_header)
                        loader.archives.append((fn, index))
                        break
                renpy.config.archives.append(stem)
        else:
            if not renpy.config.archives:
                stems = []
                for sub, rel, sz in sorted(_rpa_files_list, reverse=True):
                    stem = sub.rsplit(".", 1)[0]
                    if stem not in stems:
                        stems.append(stem)
                renpy.config.archives[:] = stems
            else:
                for sub, rel, sz in sorted(_rpa_files_list, reverse=True):
                    stem = sub.rsplit(".", 1)[0]
                    if stem not in renpy.config.archives:
                        renpy.config.archives.append(stem)

            if loader.old_config_archives == renpy.config.archives:
                return
            loader.old_config_archives = renpy.config.archives[:]
            loader.lower_map.clear()
            loader.cleardirfiles()
            loader.archives = []

            max_header_length = 0
            archive_extensions = []
            for handler in loader.archive_handlers:
                for header in handler.get_supported_headers():
                    if len(header) > max_header_length:
                        max_header_length = len(header)
                for ext in handler.get_supported_extensions():
                    if ext not in archive_extensions:
                        archive_extensions.append(ext)

            for prefix in renpy.config.archives:
                for ext in archive_extensions:
                    rel = _resolve_game_rel(prefix + ext)
                    if rel is None:
                        continue
                    f = _RangeFile(rel, _manifest_files[rel])
                    with f:
                        file_header = f.read(max(max_header_length, 40))
                        for handler in loader.archive_handlers:
                            handled = False
                            for header in handler.get_supported_headers():
                                if file_header.startswith(header):
                                    f.seek(0, 0)
                                    index = handler.read_index(f)
                                    index = _maybe_fix_swapped_rpa_index(index, file_header)
                                    loader.archives.append((prefix + handler.archive_extension, index))
                                    handled = True
                                    break
                            if handled:
                                break

            for _dir, fn in loader.listdirfiles():
                loader.lower_map[unicodedata.normalize("NFC", fn.lower())] = fn

    loader.index_archives = _retrom_index_archives

    orig_load_fs = loader.load_from_filesystem

    def _retrom_load_fs(name):
        if not renpy.config.force_archives:
            rv = orig_load_fs(name)
            if rv is not None:
                return rv
            rel = _resolve_game_rel(name)
            if rel is not None and not rel.lower().endswith((".rpa", ".rpi")):
                data = _fetch_range(rel, 0, _manifest_files[rel])
                return _make_stream(data, name=name)
        return None

    def _retrom_load_archive(name):
        for afn, index in loader.archives:
            if name not in index:
                continue
            rel = _resolve_game_rel(afn[6:] if afn[:6].lower() == "/game/" else afn)
            if rel is None:
                rel = afn.lstrip("/")
            if rel not in _manifest_files:
                continue
            parts = []
            for t in index[name]:
                if len(t) == 1:
                    s = t[0]
                    parts.append(s if isinstance(s, bytes) else s.encode("latin-1"))
                elif len(t) == 2:
                    offset, dlen = t
                    parts.append(_fetch_range(rel, offset, dlen))
                else:
                    offset, dlen, start = t
                    if start:
                        parts.append(start if isinstance(start, bytes) else start.encode("latin-1"))
                    parts.append(_fetch_range(rel, offset, dlen))
            return _make_stream(b"".join(parts), name=name)
        return None

    new_cbs = []
    for cb in loader.file_open_callbacks:
        if cb is orig_load_fs:
            new_cbs.append(_retrom_load_fs)
        elif cb is loader.load_from_archive:
            new_cbs.append(_retrom_load_archive)
        else:
            new_cbs.append(cb)
    loader.file_open_callbacks[:] = new_cbs
    loader.load_from_filesystem = _retrom_load_fs
    loader.load_from_archive = _retrom_load_archive

    # Materialize loose .rpy/.rpyc/_ren.py scripts on demand before load_appropriate_file checks os.path.exists
    import renpy.script as rpy_script
    orig_load_appropriate = rpy_script.Script.load_appropriate_file

    def _retrom_load_appropriate(self, compiled, source_extensions, dir, fn, initcode):
        _maybe_startup_yield()
        if dir is not None and os.path.abspath(dir).rstrip("/") == "/game":
            for ext in [compiled] + list(source_extensions):
                rel = _resolve_game_rel(fn + ext)
                if rel is not None and rel not in _materialized:
                    _materialize(rel)
        return orig_load_appropriate(self, compiled, source_extensions, dir, fn, initcode)

    rpy_script.Script.load_appropriate_file = _retrom_load_appropriate

    # Keep cooperative startup yielding active all the way through Interface.start()
    # (fonts, cursor cache, display_start_callbacks, first-frame prep) until after_first_frame()
    # / first draw_screen() completes — matching runtime-host.ts's !started boundary with 0%
    # gameplay overhead. Also skip Interface.set_icon() on Web (browser canvas has no OS window
    # icon, avoiding multi-second CPU smoothscale freezes on large config.window_icon PNGs)
    # and deduplicate redundant same-frame emscripten.sleep(0) calls inside event_peek/
    # event_poll/event_wait immediately after draw_screen() already yielded to rAF.
    try:
        import renpy.display.core as rpy_dcore
        if hasattr(rpy_dcore.Interface, "set_icon"):
            rpy_dcore.Interface.set_icon = _retrom_noop_method

        orig_after_first = getattr(rpy_dcore.Interface, "after_first_frame", None)
        if orig_after_first is not None and not getattr(orig_after_first, "_retrom_stop_yield", False):
            def _retrom_after_first_frame(self, *args, **kwargs):
                _stop_startup_yielder()
                return orig_after_first(self, *args, **kwargs)
            _retrom_after_first_frame._retrom_stop_yield = True
            rpy_dcore.Interface.after_first_frame = _retrom_after_first_frame

        orig_draw_screen = getattr(rpy_dcore.Interface, "draw_screen", None)
        if orig_draw_screen is not None and not getattr(orig_draw_screen, "_retrom_stop_yield", False):
            def _retrom_draw_screen(self, *args, **kwargs):
                try:
                    return orig_draw_screen(self, *args, **kwargs)
                finally:
                    if _startup_yield_active[0]:
                        _stop_startup_yielder()
            _retrom_draw_screen._retrom_stop_yield = True
            rpy_dcore.Interface.draw_screen = _retrom_draw_screen

        for _ev_method in ("event_peek", "event_poll", "event_wait"):
            _orig_ev = getattr(rpy_dcore.Interface, _ev_method, None)
            if _orig_ev is not None and not getattr(_orig_ev, "_retrom_dedup_sleep", False):
                def _make_ev_wrapper(orig):
                    def _wrapped_ev(self, *args, **kwargs):
                        prev = _suppress_redundant_sleep0[0]
                        _suppress_redundant_sleep0[0] = True
                        try:
                            return orig(self, *args, **kwargs)
                        finally:
                            _suppress_redundant_sleep0[0] = prev
                    _wrapped_ev._retrom_dedup_sleep = True
                    return _wrapped_ev
                setattr(rpy_dcore.Interface, _ev_method, _make_ev_wrapper(_orig_ev))
    except Exception:
        pass

    # On Python 2.7 (no sys.monitoring), yield cooperatively at coarse init & ATL boundaries
    if not IS_PY3:
        try:
            import renpy.ast as rpy_ast
            orig_init_exec = getattr(rpy_ast.Init, "execute", None)
            if orig_init_exec is not None and not getattr(orig_init_exec, "_retrom_yield_hook", False):
                def _retrom_init_execute(self, *args, **kwargs):
                    _maybe_startup_yield()
                    return orig_init_exec(self, *args, **kwargs)
                _retrom_init_execute._retrom_yield_hook = True
                rpy_ast.Init.execute = _retrom_init_execute
        except Exception:
            pass
        try:
            import renpy.atl as rpy_atl
            orig_atl_compile = getattr(rpy_atl.RawBlock, "compile", None)
            if orig_atl_compile is not None and not getattr(orig_atl_compile, "_retrom_yield_hook", False):
                def _retrom_atl_compile(self, *args, **kwargs):
                    _maybe_startup_yield()
                    return orig_atl_compile(self, *args, **kwargs)
                _retrom_atl_compile._retrom_yield_hook = True
                rpy_atl.RawBlock.compile = _retrom_atl_compile
        except Exception:
            pass

    # Bounded MEMFS ring cache for audio/video staged for Ren'Py's webaudio HTML5 decoder
    _media_cache = []      # list of (key, out_path, size)
    _media_by_key = {}     # (name_str, size) -> out_path
    _media_bytes = [0]
    _MEDIA_MAX_BYTES = 64 * 1024 * 1024
    _media_seq = [0]

    def _stage_media_file(file_obj):
        str_types = (str, bytes) if IS_PY3 else (basestring,)
        if isinstance(file_obj, str_types):
            p = file_obj.decode("utf-8", "replace") if (IS_PY3 and isinstance(file_obj, bytes)) else file_obj
            if os.path.exists(p):
                return file_obj
            rel = _resolve_game_rel(p[6:] if p[:6].lower() == "/game/" else p)
            if rel is not None:
                name_str = p
                sz = _manifest_files[rel]
                key = (name_str, sz)
                cached = _media_by_key.get(key)
                if cached and os.path.exists(cached):
                    return cached
                data = _fetch_range(rel, 0, sz)
            else:
                return file_obj
        else:
            raw_obj = getattr(file_obj, "raw", file_obj)
            name_hint = getattr(raw_obj, "path", None) or getattr(raw_obj, "name", None) or getattr(file_obj, "name", None) or "media.bin"
            name_str = name_hint.decode("utf-8", "replace") if (IS_PY3 and isinstance(name_hint, bytes)) else str(name_hint)
            if os.path.exists(name_str):
                return file_obj
            pos = file_obj.tell()
            file_obj.seek(0)
            data = file_obj.read()
            file_obj.seek(pos)
            key = (name_str, len(data))
            cached = _media_by_key.get(key)
            if cached and os.path.exists(cached):
                return cached

        try:
            os.makedirs("/tmp/_retrom_media")
        except OSError:
            pass
        _media_seq[0] += 1
        ext = os.path.splitext(name_str)[1] or ".bin"
        out = "/tmp/_retrom_media/m_%d%s" % (_media_seq[0], ext)
        with open(out, "wb") as mf:
            mf.write(data)
        _media_cache.append((key, out, len(data)))
        _media_by_key[key] = out
        _media_bytes[0] += len(data)
        while _media_bytes[0] > _MEDIA_MAX_BYTES and len(_media_cache) > 1:
            old_key, old_path, old_sz = _media_cache.pop(0)
            _media_bytes[0] -= old_sz
            if _media_by_key.get(old_key) == old_path:
                del _media_by_key[old_key]
            try:
                os.unlink(old_path)
            except OSError:
                pass
        return out

    def _wrap_audio_module():
        try:
            import renpy.audio.renpysound as rps
            for fn_name in ("play", "queue"):
                orig_fn = getattr(rps, fn_name, None)
                if orig_fn is not None and not getattr(orig_fn, "_retrom_staged", False):
                    def _make_wrapper(orig):
                        def _wrapped(channel, file, *args, **kwargs):
                            if isinstance(file, _RetromUnsupportedVideo):
                                name = args[0] if args else kwargs.get("name", file.filename)
                                try:
                                    if emscripten is not None:
                                        _js_run(
                                            "if (typeof renpyAudio !== 'undefined' && typeof renpyAudio._retromSkipUnsupportedVideo === 'function') renpyAudio._retromSkipUnsupportedVideo(%d, %s);"
                                            % (int(channel), json.dumps(str(name)))
                                        )
                                except Exception:
                                    pass
                                try:
                                    import renpy.audio.audio as _ra
                                    for _ch in getattr(_ra, "channels", {}).values():
                                        if getattr(_ch, "_number", None) == channel and len(getattr(_ch, "loop", ())) > 1:
                                            while name in _ch.loop:
                                                _ch.loop.remove(name)
                                except Exception:
                                    pass
                                return
                            try:
                                file = _stage_media_file(file)
                            except Exception:
                                pass
                            return orig(channel, file, *args, **kwargs)
                        _wrapped._retrom_staged = True
                        return _wrapped
                    setattr(rps, fn_name, _make_wrapper(orig_fn))
        except Exception:
            pass

    _unsupported_video_names = set()

    def _peek_game_bytes(name, limit=16):
        clean = name.lstrip("/")
        cands = [clean]
        if not clean.lower().startswith("audio/"):
            cands.insert(0, "audio/" + clean)
        for cand in cands:
            memfs_path = "/game/" + cand
            if os.path.isfile(memfs_path):
                try:
                    with open(memfs_path, "rb") as mf:
                        return mf.read(limit)
                except Exception:
                    pass
            rel = _resolve_game_rel(cand)
            if rel is not None and not rel.lower().endswith((".rpa", ".rpi")):
                sz = _manifest_files.get(rel, 0)
                if sz > 0:
                    return _fetch_range(rel, 0, min(limit, sz))
        lower_map = getattr(loader, "lower_map", None)
        for cand in cands:
            lookup_names = [cand]
            if lower_map is not None:
                mapped = lower_map.get(unicodedata.normalize("NFC", cand.lower()))
                if mapped and mapped not in lookup_names:
                    lookup_names.append(mapped)
            for afn, index in loader.archives:
                matched = None
                for ln in lookup_names:
                    if ln in index:
                        matched = ln
                        break
                if matched is None:
                    continue
                rel = _resolve_game_rel(afn[6:] if afn[:6].lower() == "/game/" else afn)
                if rel is None:
                    rel = afn.lstrip("/")
                if rel not in _manifest_files:
                    continue
                parts = []
                got = 0
                for t in index[matched]:
                    if got >= limit:
                        break
                    need = limit - got
                    if len(t) == 1:
                        s = t[0]
                        b = s if isinstance(s, bytes) else s.encode("latin-1")
                        parts.append(b[:need])
                        got += len(parts[-1])
                    elif len(t) == 2:
                        offset, dlen = t
                        take = min(need, dlen)
                        if take > 0:
                            parts.append(_fetch_range(rel, offset, take))
                            got += len(parts[-1])
                    else:
                        offset, dlen, start = t
                        if start:
                            b = start if isinstance(start, bytes) else start.encode("latin-1")
                            parts.append(b[:need])
                            got += len(parts[-1])
                        need = limit - got
                        take = min(need, dlen)
                        if take > 0:
                            parts.append(_fetch_range(rel, offset, take))
                            got += len(parts[-1])
                return b"".join(parts)
        return None

    try:
        import renpy.audio.audio as rpy_audio
        orig_audio_load = getattr(rpy_audio, "load", None)
        if orig_audio_load is not None and not getattr(orig_audio_load, "_retrom_video_precheck", False):
            def _retrom_audio_load(fn):
                try:
                    str_types = (str, bytes) if IS_PY3 else (basestring,)
                    if isinstance(fn, str_types):
                        fn_str = fn.decode("utf-8", "replace") if (IS_PY3 and isinstance(fn, bytes)) else fn
                        fn_low = fn_str.lower()
                        if fn_low.endswith(_VIDEO_PRECHECK_EXTS):
                            if fn_low in _unsupported_video_names:
                                return _RetromUnsupportedVideo(fn_str)
                            if emscripten is not None:
                                failed = _js_int(
                                    "(typeof renpyAudio !== 'undefined' && typeof renpyAudio._retromIsVideoFailed === 'function' && renpyAudio._retromIsVideoFailed(%s)) ? 1 : 0"
                                    % json.dumps(fn_str)
                                )
                                if failed:
                                    _unsupported_video_names.add(fn_low)
                                    return _RetromUnsupportedVideo(fn_str)
                            hdr = _peek_game_bytes(fn_str, 16)
                            if _is_browser_unsupported_video_header(hdr):
                                _unsupported_video_names.add(fn_low)
                                return _RetromUnsupportedVideo(fn_str)
                except Exception:
                    pass
                return orig_audio_load(fn)

            _retrom_audio_load._retrom_video_precheck = True
            rpy_audio.load = _retrom_audio_load

        orig_audio_init = rpy_audio.init

        def _retrom_audio_init():
            rv = orig_audio_init()
            _wrap_audio_module()
            return rv

        rpy_audio.init = _retrom_audio_init
    except Exception:
        pass
    _wrap_audio_module()

    # Ren'Py 6.x legacy context attribute compat (Ren'Py 6.10 scripts read renpy.context().main_menu,
    # which Ren'Py 6.11+/7.x renamed to renpy.context()._main_menu on RevertableObject).
    try:
        import renpy.revertable as rpy_rev
        if not hasattr(rpy_rev.RevertableObject, "__getattr__"):
            def _retrom_rev_getattr(self, name):
                if name == "main_menu":
                    d = object.__getattribute__(self, "__dict__")
                    if "_main_menu" in d:
                        return d["_main_menu"]
                    return False
                raise AttributeError("'%s' object has no attribute '%s'" % (type(self).__name__, name))
            rpy_rev.RevertableObject.__getattr__ = _retrom_rev_getattr
    except Exception:
        pass

    # Upstream Ren'Py Web makes renpy.invoke_in_thread a silent no-op, which deadlocks
    # games that wait on a completion flag set by the worker (e.g. async asset preloaders).
    # Schedule finite workers onto Ren'Py's main-thread invoke_queue during gameplay, or
    # execute synchronously in a guarded block during init_phase.
    try:
        import renpy.exports.platformexports as rpy_plat_exports
    except Exception:
        rpy_plat_exports = None

    def _retrom_invoke_in_thread(fn, *args, **kwargs):
        def _run():
            try:
                fn(*args, **kwargs)
            except Exception:
                import traceback
                traceback.print_exc()
            try:
                renpy.exports.restart_interaction()
            except Exception:
                pass
            return None

        try:
            if (
                not renpy.game.context().init_phase
                and getattr(renpy.display, "interface", None) is not None
            ):
                renpy.invoke_in_main_thread(_run)
                return
        except Exception:
            pass
        _run()

    if rpy_plat_exports is not None and hasattr(rpy_plat_exports, "invoke_in_thread"):
        rpy_plat_exports.invoke_in_thread = _retrom_invoke_in_thread
    if hasattr(renpy, "exports") and hasattr(renpy.exports, "invoke_in_thread"):
        renpy.exports.invoke_in_thread = _retrom_invoke_in_thread
    if hasattr(renpy, "invoke_in_thread"):
        renpy.invoke_in_thread = _retrom_invoke_in_thread

    # Canonicalize save directory under /home/web_user/.renpy so host save sync always
    # captures saves cleanly even when config.save_directory is None, empty, or contains
    # Windows path separators / colons / traversal segments (e.g. "game\\saves").
    if getattr(renpy, "__main__", None) is not None:
        renpy.__main__.path_to_saves = _retrom_path_to_saves

    try:
        import renpy.savelocation as rpy_saveloc
        orig_saveloc_init = rpy_saveloc.init

        def _retrom_saveloc_init():
            cur = getattr(renpy.config, "savedir", None)
            if IS_PY3 and isinstance(cur, bytes):
                cur = cur.decode("utf-8", "replace")
            str_types = (str,) if IS_PY3 else (basestring,)
            base = _SAVE_ROOT_PREFIX
            needs_fix = (
                not cur
                or not isinstance(cur, str_types)
                or not cur.startswith(base)
                or "\\" in cur
                or ":" in cur
                or "/../" in cur
                or cur.endswith("/..")
            )
            if needs_fix:
                raw_dir = getattr(renpy.config, "save_directory", None)
                if not raw_dir and isinstance(cur, str_types) and cur.startswith(base):
                    raw_dir = cur[len(base):]
                renpy.config.savedir = _canonical_savedir(raw_dir)
            return orig_saveloc_init()

        rpy_saveloc.init = _retrom_saveloc_init
    except Exception:
        pass

    # Notify JS when Ren'Py writes or deletes a save slot (preserving exact upstream signature across Ren'Py 7/8)
    try:
        import renpy.loadsave as rpy_loadsave
        orig_save = rpy_loadsave.save

        def _retrom_save(filename, *args, **kwargs):
            rv = orig_save(filename, *args, **kwargs)
            try:
                _js_run("window.__retromOnRenpySave && window.__retromOnRenpySave(%s);" % json.dumps(str(filename)))
            except Exception:
                pass
            return rv

        rpy_loadsave.save = _retrom_save
        if getattr(renpy, "save", None) is orig_save:
            renpy.save = _retrom_save
        if hasattr(renpy, "exports") and getattr(renpy.exports, "save", None) is orig_save:
            renpy.exports.save = _retrom_save

        orig_unlink = getattr(rpy_loadsave, "unlink_save", None)
        if orig_unlink is not None:
            def _retrom_unlink_save(filename, *args, **kwargs):
                rv = orig_unlink(filename, *args, **kwargs)
                try:
                    _js_run("window.__retromOnRenpySave && window.__retromOnRenpySave(%s);" % json.dumps(str(filename)))
                except Exception:
                    pass
                return rv

            rpy_loadsave.unlink_save = _retrom_unlink_save
            if getattr(renpy, "unlink_save", None) is orig_unlink:
                renpy.unlink_save = _retrom_unlink_save
            if hasattr(renpy, "exports") and getattr(renpy.exports, "unlink_save", None) is orig_unlink:
                renpy.exports.unlink_save = _retrom_unlink_save
    except Exception:
        pass

    # Python 3 py_compile compat for Python 2 print/leading-zero syntax
    if IS_PY3:
        import re
        import renpy.python as rpy_py
        compile_py = rpy_py.py_compile
        statement = re.compile(r"^([ \t]*)print\b(?![ \t]*[(=.])[ \t]*(.*?)[ \t]*$", re.M)
        number = re.compile(r"(?<![\w.])0+([0-9]+)(?![\w.])")

        def _call(m):
            body = m.group(2)
            if body.endswith(","):
                return '%sprint(%s, end=" ")' % (m.group(1), body[:-1])
            return "%sprint(%s)" % (m.group(1), body)

        def _fix(source, e, first):
            msg = str(e.msg)
            if "print" in msg:
                return statement.sub(_call, source)
            if "leading zeros" in msg and e.lineno is not None and e.offset:
                lines = source.split("\n")
                i = e.lineno - first
                if 0 <= i < len(lines):
                    line = lines[i]
                    near = [n for n in number.finditer(line) if abs(n.start() - (e.offset - 1)) <= 2]
                    if near:
                        m = near[0]
                        digits = m.group(1)
                        literal = "0o" + digits if re.match(r"^[0-7]+$", digits) else digits.lstrip("0") or "0"
                        lines[i] = line[:m.start()] + literal + line[m.end():]
                        return "\n".join(lines)
            return None

        def _py_compile(source, mode, *args, **kwargs):
            try:
                return compile_py(source, mode, *args, **kwargs)
            except SyntaxError as e:
                if not isinstance(source, str):
                    raise
                error = e
            first = getattr(source, "linenumber", None) or kwargs.get("lineno") or (args[1] if len(args) > 1 else 1)
            fixed = source
            for _ in range(50):
                attempt = _fix(str(fixed), error, first)
                if attempt is None or attempt == str(fixed):
                    raise error
                try:
                    fixed = type(source)(attempt, source.filename, source.linenumber)
                except Exception:
                    fixed = attempt
                try:
                    return compile_py(fixed, mode, *args, **kwargs)
                except SyntaxError as e:
                    error = e
            raise error

        rpy_py.py_compile = _py_compile


_SAVE_ROOT_PREFIX = "/home/web_user/.renpy/"

_VIDEO_PRECHECK_EXTS = (
    ".mpg", ".mpeg", ".m2v", ".m1v", ".vob",
    ".avi", ".wmv", ".asf", ".flv", ".mkv",
    ".webm", ".mp4", ".m4v", ".ogv", ".mov",
)


class _RetromUnsupportedVideo(object):
    def __init__(self, filename):
        self.name = filename
        self.filename = filename

    def close(self):
        pass


def _is_browser_unsupported_video_header(hdr):
    if not hdr:
        return False
    if isinstance(hdr, bytearray):
        hdr = bytes(hdr)
    # MPEG-1/2 Program Stream (00 00 01 BA) or Elementary Video Stream (00 00 01 B3)
    if hdr.startswith(b"\x00\x00\x01\xba") or hdr.startswith(b"\x00\x00\x01\xb3"):
        return True
    # RIFF AVI container
    if len(hdr) >= 12 and hdr[:4] == b"RIFF" and hdr[8:12] == b"AVI ":
        return True
    # ASF / WMV container
    if hdr.startswith(b"\x30\x26\xb2\x75\x8e\x66\xcf\x11"):
        return True
    # Flash Video (FLV) container
    if hdr.startswith(b"FLV\x01"):
        return True
    return False


def _sanitize_save_relpath(raw):
    if raw is None:
        return "_default"
    if IS_PY3 and isinstance(raw, bytes):
        text = raw.decode("utf-8", "replace")
    else:
        text = raw
    text = text.replace("\\", "/").replace(":", "_")
    cleaned = "".join(ch for ch in text if ord(ch) >= 32 and ord(ch) != 127)
    parts = [p for p in cleaned.split("/") if p and p != "." and p != ".."]
    if not parts:
        return "_default"
    return "/".join(parts)


def _canonical_savedir(save_directory=None):
    return _SAVE_ROOT_PREFIX + _sanitize_save_relpath(save_directory)


def _retrom_path_to_saves(gamedir, save_directory=None):
    if save_directory is None:
        import renpy
        save_directory = getattr(renpy.config, "save_directory", None)
    return _canonical_savedir(save_directory)


def main():
    _install_emscripten_sleep_hook()
    _start_startup_yielder()
    atexit.register(_stop_startup_yielder)
    _install_web_compat()
    _init_manifest()

    sys.path.insert(0, "/")
    import renpy_entry
    import renpy
    import renpy.bootstrap

    _orig_import_all = renpy.import_all
    _hooks_installed = [False]

    def _retrom_import_all():
        _orig_import_all()
        if not _hooks_installed[0]:
            _hooks_installed[0] = True
            _install_loader_hooks()

    renpy.import_all = _retrom_import_all

    atexit.register(lambda: _js_run("window.__retromOnNormalExit && window.__retromOnNormalExit();") if emscripten else None)

    renpy.__main__ = renpy_entry
    renpy.bootstrap.bootstrap("/")


if __name__ == "__main__":
    main()
