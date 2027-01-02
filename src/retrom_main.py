# -*- coding: utf-8 -*-
# Retrom Ren'Py Web Bootstrap (Python 2.7 and Python 3.12 compatible)
from __future__ import print_function, division, absolute_import
import sys
import os
import io
import re
import struct
import json
import errno
import atexit
import time
import unicodedata

IS_PY3 = sys.version_info[0] >= 3
_monotonic = getattr(time, "monotonic", time.time)

try:
    _TEXT_TYPE = unicode
    _STR_TYPES = (basestring,)
except NameError:
    _TEXT_TYPE = str
    _STR_TYPES = (str,)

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
_startup_yield_restores = []
_last_browser_sleep_at = [0.0]
_suppress_redundant_sleep0 = [False]
_orig_em_sleep = [None]


def _nfc_lower(s):
    low = s.lower()
    if not low:
        return low
    try:
        low.encode("ascii")
        return low
    except UnicodeError:
        if not IS_PY3 and isinstance(low, bytes):
            low = low.decode("utf-8", "replace")
        return unicodedata.normalize("NFC", low)


def _install_startup_yield_hook(obj, attr, stride=1):
    if isinstance(obj, type):
        raw = obj.__dict__.get(attr)
        if raw is None or not callable(raw) or getattr(raw, "_retrom_yield_hook", False):
            return False
        orig = raw
    else:
        orig = getattr(obj, attr, None)
        if orig is None or not callable(orig) or getattr(orig, "_retrom_yield_hook", False):
            return False
    mask = int(stride) - 1
    counter = [0]

    def _wrapped(*args, **kwargs):
        if _startup_yield_active[0]:
            if mask <= 0:
                _maybe_startup_yield()
            else:
                c = counter[0] + 1
                counter[0] = c
                if (c & mask) == 0:
                    _maybe_startup_yield()
        return orig(*args, **kwargs)

    _wrapped._retrom_yield_hook = True
    try:
        setattr(obj, attr, _wrapped)
        _startup_yield_restores.append((obj, attr, orig))
        return True
    except Exception:
        return False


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
    while _startup_yield_restores:
        obj, attr, orig = _startup_yield_restores.pop()
        try:
            setattr(obj, attr, orig)
        except Exception:
            pass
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


def _fetch_range_to_file(relpath, offset, length, out_path):
    if length <= 0:
        with open(out_path, "wb") as f:
            f.write(b"")
        return
    js = "window.__retromFetchRange(%s, %d, %d, %s)" % (
        json.dumps(relpath),
        int(offset),
        int(length),
        json.dumps(out_path),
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


def _fetch_range(relpath, offset, length):
    if length <= 0:
        return b""
    _req_counter[0] += 1
    tmp_path = "/tmp/_retrom_r_%d.bin" % _req_counter[0]
    try:
        os.makedirs("/tmp")
    except OSError:
        pass
    _fetch_range_to_file(relpath, offset, length, tmp_path)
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
    _fetch_range_to_file(relpath, 0, size, full)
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
    for idx, entry in enumerate(entries):
        if (idx & 511) == 0:
            _maybe_startup_yield()
        p = entry["path"].lstrip("/")
        if _should_skip_manifest_path(p):
            continue
        sz = int(entry["size"])
        _manifest_files[p] = sz
        _manifest_lower[_nfc_lower(p)] = p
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

    # ctypes stand-in (Emscripten Python 3.12 lacks _ctypes; desktop games often
    # import ctypes at module level and gracefully degrade when native DLLs fail)
    try:
        import ctypes
    except ImportError:
        class _CtypesArgumentError(Exception):
            pass

        def _ctypes_unavailable(*args, **kwargs):
            raise OSError("ctypes native libraries are not available in the browser")

        _array_cache = {}
        _ptr_cache = {}

        def _make_array_type(elem_cls, count):
            n = int(count)
            key = (elem_cls, n)
            cached = _array_cache.get(key)
            if cached is not None:
                return cached
            elem_size = getattr(elem_cls, "_size_", 4)

            def _arr_init(self, *args):
                vals = list(args[:n])
                if len(vals) < n:
                    vals.extend([0] * (n - len(vals)))
                self._items = vals

            arr_cls = _CtypesMeta(
                "%s_Array_%d" % (getattr(elem_cls, "__name__", "c_type"), n),
                (_CtypesData,),
                {
                    "_type_": elem_cls,
                    "_length_": n,
                    "_size_": elem_size * max(0, n),
                    "__init__": _arr_init,
                    "__len__": lambda self: n,
                    "__getitem__": lambda self, idx: self._items[idx],
                    "__setitem__": lambda self, idx, val: self._items.__setitem__(idx, val),
                    "__iter__": lambda self: iter(self._items),
                    "raw": property(lambda self: b"\x00" * (elem_size * max(0, n))),
                },
            )
            _array_cache[key] = arr_cls
            return arr_cls

        class _CtypesMeta(type):
            def __mul__(cls, count):
                return _make_array_type(cls, count)

            def __rmul__(cls, count):
                return _make_array_type(cls, count)

        def _cdata_init(self, value=None):
            if value is None:
                value = getattr(self, "_default_", None)
            self.value = value

        _CtypesData = _CtypesMeta("_CtypesData", (object,), {
            "_size_": 4,
            "_default_": 0,
            "__init__": _cdata_init,
        })

        def _struct_init(self, *args, **kwargs):
            fields = getattr(self, "_fields_", ())
            for idx, field in enumerate(fields):
                fname = field[0]
                if idx < len(args):
                    setattr(self, fname, args[idx])
                elif fname in kwargs:
                    setattr(self, fname, kwargs[fname])
                elif not hasattr(self, fname):
                    setattr(self, fname, 0)
            for k, v in kwargs.items():
                setattr(self, k, v)

        _CtypesStructure = _CtypesMeta("Structure", (_CtypesData,), {
            "_fields_": (),
            "__init__": _struct_init,
        })
        _CtypesUnion = _CtypesMeta("Union", (_CtypesStructure,), {})
        _CtypesBigEndianStructure = _CtypesMeta("BigEndianStructure", (_CtypesStructure,), {})
        _CtypesLittleEndianStructure = _CtypesMeta("LittleEndianStructure", (_CtypesStructure,), {})
        _CtypesArray = _CtypesMeta("Array", (_CtypesData,), {})

        def _make_c_type(name, size, default=0):
            return _CtypesMeta(name, (_CtypesData,), {"_size_": size, "_default_": default})

        def _pointer_type(cls):
            cached = _ptr_cache.get(cls)
            if cached is None:
                cached = _CtypesMeta(
                    "LP_%s" % getattr(cls, "__name__", "c_type"),
                    (_CtypesData,),
                    {"_type_": cls, "_size_": 4, "_default_": None, "contents": None},
                )
                _ptr_cache[cls] = cached
            return cached

        class _CtypesByRef(object):
            def __init__(self, obj, offset=0):
                self._obj = obj
                self._offset = offset
                self.contents = obj

        class _CtypesBuffer(object):
            def __init__(self, data, is_unicode=False):
                self._is_unicode = is_unicode
                self._data = data

            @property
            def raw(self):
                return self._data

            @raw.setter
            def raw(self, val):
                self._data = val

            @property
            def value(self):
                if self._is_unicode:
                    return self._data.split("\x00", 1)[0]
                return self._data.split(b"\x00", 1)[0]

            @value.setter
            def value(self, val):
                self._data = val

            def __len__(self):
                return len(self._data)

        def _create_string_buffer(init, size=None):
            if isinstance(init, int):
                return _CtypesBuffer(b"\x00" * max(0, init), False)
            raw = init if isinstance(init, bytes) else str(init).encode("utf-8", "replace")
            if size is None:
                raw = raw + b"\x00"
            else:
                raw = (raw + b"\x00" * max(0, size - len(raw)))[:size]
            return _CtypesBuffer(raw, False)

        def _create_unicode_buffer(init, size=None):
            if isinstance(init, int):
                return _CtypesBuffer("\x00" * max(0, init), True)
            text = init.decode("utf-8", "replace") if isinstance(init, bytes) else init
            if size is None:
                text = text + "\x00"
            else:
                text = (text + "\x00" * max(0, size - len(text)))[:size]
            return _CtypesBuffer(text, True)

        def _make_functype(restype, *argtypes, **kwargs):
            def _fp_init(self, *args, **kw):
                self._target = args[0] if args else None

            def _fp_call(self, *args, **kw):
                if callable(self._target):
                    return self._target(*args, **kw)
                raise OSError("ctypes native function calls are not available in the browser")

            return _CtypesMeta("CFunctionType", (_CtypesData,), {
                "_restype_": restype,
                "_argtypes_": argtypes,
                "_size_": 4,
                "__init__": _fp_init,
                "__call__": _fp_call,
            })

        class _UnavailableDLL(object):
            def __init__(self, *args, **kwargs):
                raise OSError("ctypes native libraries are not available in the browser")

        class _UnavailableLibraryLoader(object):
            def __init__(self, dlltype=_UnavailableDLL):
                self._dlltype = dlltype

            def LoadLibrary(self, name):
                raise OSError("ctypes native libraries are not available in the browser")

            def __getattr__(self, name):
                if name.startswith("__") and name.endswith("__"):
                    raise AttributeError(name)
                raise OSError("ctypes native libraries are not available in the browser")

            def __getitem__(self, name):
                raise OSError("ctypes native libraries are not available in the browser")

        ctypes_stub = types.ModuleType("ctypes")
        ctypes_stub.__path__ = []
        ctypes_stub.ArgumentError = _CtypesArgumentError
        ctypes_stub.Structure = _CtypesStructure
        ctypes_stub.Union = _CtypesUnion
        ctypes_stub.BigEndianStructure = _CtypesBigEndianStructure
        ctypes_stub.LittleEndianStructure = _CtypesLittleEndianStructure
        ctypes_stub.Array = _CtypesArray
        ctypes_stub.POINTER = _pointer_type
        ctypes_stub.pointer = lambda obj: _CtypesByRef(obj)
        ctypes_stub.byref = lambda obj, offset=0: _CtypesByRef(obj, offset)
        ctypes_stub.cast = lambda obj, typ: typ(obj) if callable(typ) else obj
        ctypes_stub.sizeof = lambda obj: getattr(obj, "_size_", getattr(type(obj), "_size_", 4))
        ctypes_stub.alignment = lambda obj: 4
        ctypes_stub.addressof = lambda obj: id(obj)
        ctypes_stub.create_string_buffer = _create_string_buffer
        ctypes_stub.create_unicode_buffer = _create_unicode_buffer
        ctypes_stub.CFUNCTYPE = _make_functype
        ctypes_stub.WINFUNCTYPE = _make_functype
        ctypes_stub.PYFUNCTYPE = _make_functype
        ctypes_stub.CDLL = _UnavailableDLL
        ctypes_stub.WinDLL = _UnavailableDLL
        ctypes_stub.OleDLL = _UnavailableDLL
        ctypes_stub.PyDLL = _UnavailableDLL
        ctypes_stub.LibraryLoader = _UnavailableLibraryLoader
        ctypes_stub.cdll = _UnavailableLibraryLoader(_UnavailableDLL)
        ctypes_stub.windll = _UnavailableLibraryLoader(_UnavailableDLL)
        ctypes_stub.oledll = _UnavailableLibraryLoader(_UnavailableDLL)
        ctypes_stub.pydll = _UnavailableLibraryLoader(_UnavailableDLL)
        ctypes_stub.pythonapi = _UnavailableLibraryLoader(_UnavailableDLL)
        ctypes_stub.DEFAULT_MODE = 0
        ctypes_stub.RTLD_LOCAL = 0
        ctypes_stub.RTLD_GLOBAL = 0
        ctypes_stub.get_errno = lambda: 0
        ctypes_stub.set_errno = lambda value: 0
        ctypes_stub.get_last_error = lambda: 0
        ctypes_stub.set_last_error = lambda value: 0
        ctypes_stub.FormatError = lambda code=0: ""
        ctypes_stub.WinError = lambda code=0, descr=None: OSError(code, descr or "ctypes unavailable")
        ctypes_stub.memmove = _ctypes_unavailable
        ctypes_stub.memset = _ctypes_unavailable
        ctypes_stub.string_at = _ctypes_unavailable
        ctypes_stub.wstring_at = _ctypes_unavailable

        for _cname, _csize, _cdef in (
            ("c_bool", 1, False),
            ("c_char", 1, b"\x00"),
            ("c_wchar", 4, "\x00"),
            ("c_byte", 1, 0),
            ("c_ubyte", 1, 0),
            ("c_short", 2, 0),
            ("c_ushort", 2, 0),
            ("c_int", 4, 0),
            ("c_uint", 4, 0),
            ("c_long", 4, 0),
            ("c_ulong", 4, 0),
            ("c_longlong", 8, 0),
            ("c_ulonglong", 8, 0),
            ("c_size_t", 4, 0),
            ("c_ssize_t", 4, 0),
            ("c_float", 4, 0.0),
            ("c_double", 8, 0.0),
            ("c_longdouble", 8, 0.0),
            ("c_char_p", 4, None),
            ("c_wchar_p", 4, None),
            ("c_void_p", 4, None),
            ("c_int8", 1, 0),
            ("c_uint8", 1, 0),
            ("c_int16", 2, 0),
            ("c_uint16", 2, 0),
            ("c_int32", 4, 0),
            ("c_uint32", 4, 0),
            ("c_int64", 8, 0),
            ("c_uint64", 8, 0),
            ("py_object", 4, None),
        ):
            setattr(ctypes_stub, _cname, _make_c_type(_cname, _csize, _cdef))

        ctypes_util_stub = types.ModuleType("ctypes.util")
        ctypes_util_stub.find_library = lambda name: None
        ctypes_util_stub.test = lambda: None
        ctypes_stub.util = ctypes_util_stub

        ctypes_win_stub = types.ModuleType("ctypes.wintypes")
        ctypes_win_stub.MAX_PATH = 260
        for _wname, _target in (
            ("BOOL", ctypes_stub.c_long),
            ("BOOLEAN", ctypes_stub.c_byte),
            ("BYTE", ctypes_stub.c_ubyte),
            ("WORD", ctypes_stub.c_ushort),
            ("DWORD", ctypes_stub.c_ulong),
            ("UINT", ctypes_stub.c_uint),
            ("INT", ctypes_stub.c_int),
            ("LONG", ctypes_stub.c_long),
            ("ULONG", ctypes_stub.c_ulong),
            ("SHORT", ctypes_stub.c_short),
            ("USHORT", ctypes_stub.c_ushort),
            ("LARGE_INTEGER", ctypes_stub.c_longlong),
            ("ULARGE_INTEGER", ctypes_stub.c_ulonglong),
            ("HANDLE", ctypes_stub.c_void_p),
            ("HWND", ctypes_stub.c_void_p),
            ("HDC", ctypes_stub.c_void_p),
            ("HMODULE", ctypes_stub.c_void_p),
            ("HINSTANCE", ctypes_stub.c_void_p),
            ("HICON", ctypes_stub.c_void_p),
            ("HBITMAP", ctypes_stub.c_void_p),
            ("HBRUSH", ctypes_stub.c_void_p),
            ("HCURSOR", ctypes_stub.c_void_p),
            ("HKEY", ctypes_stub.c_void_p),
            ("HMENU", ctypes_stub.c_void_p),
            ("LPCSTR", ctypes_stub.c_char_p),
            ("LPSTR", ctypes_stub.c_char_p),
            ("LPCWSTR", ctypes_stub.c_wchar_p),
            ("LPWSTR", ctypes_stub.c_wchar_p),
            ("LPVOID", ctypes_stub.c_void_p),
            ("LPCVOID", ctypes_stub.c_void_p),
            ("WPARAM", ctypes_stub.c_size_t),
            ("LPARAM", ctypes_stub.c_ssize_t),
            ("LRESULT", ctypes_stub.c_ssize_t),
            ("ATOM", ctypes_stub.c_ushort),
            ("COLORREF", ctypes_stub.c_ulong),
        ):
            setattr(ctypes_win_stub, _wname, _target)
        for _sname, _sfields in (
            ("RECT", (("left", ctypes_stub.c_long), ("top", ctypes_stub.c_long), ("right", ctypes_stub.c_long), ("bottom", ctypes_stub.c_long))),
            ("POINT", (("x", ctypes_stub.c_long), ("y", ctypes_stub.c_long))),
            ("SIZE", (("cx", ctypes_stub.c_long), ("cy", ctypes_stub.c_long))),
            ("SMALL_RECT", (("Left", ctypes_stub.c_short), ("Top", ctypes_stub.c_short), ("Right", ctypes_stub.c_short), ("Bottom", ctypes_stub.c_short))),
            ("FILETIME", (("dwLowDateTime", ctypes_stub.c_ulong), ("dwHighDateTime", ctypes_stub.c_ulong))),
            ("MSG", (("hWnd", ctypes_stub.c_void_p), ("message", ctypes_stub.c_uint), ("wParam", ctypes_stub.c_size_t), ("lParam", ctypes_stub.c_ssize_t), ("time", ctypes_stub.c_ulong), ("pt", ctypes_stub.c_void_p))),
        ):
            setattr(ctypes_win_stub, _sname, _CtypesMeta(_sname, (_CtypesStructure,), {"_fields_": _sfields}))
        ctypes_stub.wintypes = ctypes_win_stub

        sys.modules["ctypes"] = ctypes_stub
        sys.modules["ctypes.util"] = ctypes_util_stub
        sys.modules["ctypes.wintypes"] = ctypes_win_stub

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
            for idx, sub in enumerate(_game_files_list):
                if (idx & 511) == 0:
                    _maybe_startup_yield()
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
            font_path = _lookup_memfs_font(name)
            if font_path is not None:
                return font_path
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
                    _maybe_startup_yield()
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

            for idx, (_dir, fn) in enumerate(loader.listdirfiles()):
                if (idx & 511) == 0:
                    _maybe_startup_yield()
                loader.lower_map[_nfc_lower(fn)] = fn

    loader.index_archives = _retrom_index_archives

    orig_load_fs = loader.load_from_filesystem

    def _retrom_load_fs(name):
        font_path = _lookup_memfs_font(name)
        if font_path is not None:
            open_fn = getattr(loader, "open_file", None)
            if open_fn is not None:
                try:
                    return open_fn(font_path, "rb")
                except Exception:
                    pass
            with open(font_path, "rb") as ff:
                return _make_stream(ff.read(), name=name)
        if not renpy.config.force_archives:
            rv = orig_load_fs(name)
            if rv is not None:
                return rv
            rel = _resolve_game_rel(name)
            if rel is not None and not rel.lower().endswith((".rpa", ".rpi")):
                data = _fetch_range(rel, 0, _manifest_files[rel])
                return _make_stream(data, name=name)
        return None

    # Bounded in-memory cache for small archive members (eliminates duplicate .rpyc reads
    # during Script.load_appropriate_file and repeated small UI/script archive opens).
    _ARCHIVE_CACHE_MAX_ENTRY = 512 * 1024
    _ARCHIVE_CACHE_MAX_BYTES = 8 * 1024 * 1024
    _archive_cache = {}        # (afn, name) -> bytes
    _archive_cache_order = []  # FIFO keys
    _archive_cache_bytes = [0]

    def _retrom_load_archive(name):
        for afn, index in loader.archives:
            if name not in index:
                continue
            cache_key = (afn, name)
            cached_data = _archive_cache.get(cache_key)
            if cached_data is not None:
                return _make_stream(cached_data, name=name)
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
            data = b"".join(parts)
            if 0 < len(data) <= _ARCHIVE_CACHE_MAX_ENTRY:
                _archive_cache[cache_key] = data
                _archive_cache_order.append(cache_key)
                _archive_cache_bytes[0] += len(data)
                while _archive_cache_bytes[0] > _ARCHIVE_CACHE_MAX_BYTES and _archive_cache_order:
                    old_key = _archive_cache_order.pop(0)
                    old_val = _archive_cache.pop(old_key, None)
                    if old_val is not None:
                        _archive_cache_bytes[0] -= len(old_val)
            return _make_stream(data, name=name)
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

    # On Python 2.7 (no sys.monitoring), install temporary startup cooperative yield hooks
    # across init execution, AST stepping, image/screen preparation, ATL compile, and
    # interface initialization. All hooks are restored in _stop_startup_yielder() on the
    # first rendered frame so gameplay incurs zero overhead.
    if not IS_PY3:
        try:
            import renpy.ast as rpy_ast
            _install_startup_yield_hook(rpy_ast.UserStatement, "execute_init", stride=128)
        except Exception:
            pass
        try:
            import renpy.execution as rpy_exec
            _install_startup_yield_hook(rpy_exec.Context, "run", stride=1)
        except Exception:
            pass
        try:
            _install_startup_yield_hook(renpy, "plog", stride=32)
        except Exception:
            pass
        try:
            import renpy.display.image as rpy_img
            _install_startup_yield_hook(rpy_img, "image", stride=16)
        except Exception:
            pass
        try:
            import renpy.exports as rpy_exp
            _install_startup_yield_hook(rpy_exp, "image", stride=16)
        except Exception:
            pass
        try:
            import renpy.sl2.slast as rpy_slast
            _install_startup_yield_hook(rpy_slast.SLScreen, "analyze_screen", stride=1)
            _install_startup_yield_hook(rpy_slast.SLScreen, "prepare_screen", stride=1)
        except Exception:
            pass
        try:
            import renpy.atl as rpy_atl
            _install_startup_yield_hook(rpy_atl.RawBlock, "compile", stride=1)
        except Exception:
            pass
        try:
            import renpy.audio.audio as rpy_audio_mod
            _install_startup_yield_hook(rpy_audio_mod, "init", stride=1)
        except Exception:
            pass
        try:
            import renpy.display.core as rpy_dcore_mod
            _install_startup_yield_hook(rpy_dcore_mod.Interface, "set_mode", stride=1)
        except Exception:
            pass
        try:
            import renpy.text.font as rpy_font_mod
            _install_startup_yield_hook(rpy_font_mod, "load_fonts", stride=1)
        except Exception:
            pass

    # Bounded MEMFS ring cache for audio/video staged for Ren'Py's webaudio HTML5 decoder
    _media_cache = []      # list of (key, fn_low, out_path, size)
    _media_by_key = {}     # (name_str, size) -> out_path
    _media_by_fn = {}      # normalized audio fn -> out_path
    _media_bytes = [0]
    _MEDIA_MAX_BYTES = 64 * 1024 * 1024
    _media_seq = [0]
    _pending_audio_fetches = {}  # fn_low -> (req_id, out_path, length)

    def _alloc_media_path(name_str):
        try:
            os.makedirs("/tmp/_retrom_media")
        except OSError:
            pass
        _media_seq[0] += 1
        ext = os.path.splitext(name_str)[1] or ".bin"
        return "/tmp/_retrom_media/m_%d%s" % (_media_seq[0], ext)

    def _register_staged_media(out, size, key=None, fn_low=None):
        _media_cache.append((key, fn_low, out, size))
        if key is not None:
            _media_by_key[key] = out
        if fn_low is not None:
            _media_by_fn[fn_low] = out
        _media_bytes[0] += size
        while _media_bytes[0] > _MEDIA_MAX_BYTES and len(_media_cache) > 1:
            old_key, old_fn, old_path, old_sz = _media_cache.pop(0)
            _media_bytes[0] -= old_sz
            if old_key is not None and _media_by_key.get(old_key) == old_path:
                del _media_by_key[old_key]
            if old_fn is not None and _media_by_fn.get(old_fn) == old_path:
                del _media_by_fn[old_fn]
            try:
                os.unlink(old_path)
            except OSError:
                pass
        return out

    def _stage_media_file(file_obj):
        str_types = (str, bytes) if IS_PY3 else (basestring,)
        if isinstance(file_obj, str_types):
            p = file_obj.decode("utf-8", "replace") if (IS_PY3 and isinstance(file_obj, bytes)) else file_obj
            if p.startswith("url:"):
                return file_obj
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
                if name_str.startswith("/tmp/_retrom_media/"):
                    try:
                        file_obj.close()
                    except Exception:
                        pass
                    return name_str
                return file_obj
            pos = file_obj.tell()
            file_obj.seek(0)
            data = file_obj.read()
            file_obj.seek(pos)
            key = (name_str, len(data))
            cached = _media_by_key.get(key)
            if cached and os.path.exists(cached):
                return cached

        out = _alloc_media_path(name_str)
        with open(out, "wb") as mf:
            mf.write(data)
        fn_low = name_str.lstrip("/").lower()
        return _register_staged_media(out, len(data), key=key, fn_low=fn_low)

    _movie_channels = set()
    _derived_video_keys = set()
    _pending_video_fetches = {}
    if emscripten is not None:
        try:
            _dk_raw = _js_str(
                "(typeof window.__retromGetDerivedVideoKeys === 'function' && window.__retromGetDerivedVideoKeys()) || ''"
            )
            if _dk_raw:
                for _dk in json.loads(_dk_raw):
                    _derived_video_keys.add(_normalize_derived_video_key(_dk))
        except Exception:
            pass

    def _is_movie_channel(channel):
        try:
            ch_num = int(channel)
            if ch_num in _movie_channels:
                return True
        except Exception:
            ch_num = channel
        try:
            import renpy.audio.audio as _ra
            for _ch in getattr(_ra, "channels", {}).values():
                if getattr(_ch, "_number", None) == ch_num and getattr(_ch, "movie", 0):
                    return True
        except Exception:
            pass
        return False

    def _skip_unsupported_video(channel, filename, args, kwargs):
        name = args[0] if args else kwargs.get("name", filename)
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

    def _wrap_audio_module():
        try:
            import renpy.audio.renpysound as rps
            orig_set_video = getattr(rps, "set_video", None)
            if orig_set_video is not None and not getattr(orig_set_video, "_retrom_tracked", False):
                def _retrom_set_video(channel, video, *args, **kwargs):
                    try:
                        if video:
                            _movie_channels.add(int(channel))
                        else:
                            _movie_channels.discard(int(channel))
                    except Exception:
                        pass
                    return orig_set_video(channel, video, *args, **kwargs)
                _retrom_set_video._retrom_tracked = True
                rps.set_video = _retrom_set_video
            for fn_name in ("play", "queue"):
                orig_fn = getattr(rps, fn_name, None)
                if orig_fn is not None and not getattr(orig_fn, "_retrom_staged", False):
                    def _make_wrapper(orig):
                        def _wrapped(channel, file, *args, **kwargs):
                            if isinstance(file, _RetromUnsupportedVideo):
                                _skip_unsupported_video(channel, file.filename, args, kwargs)
                                return
                            if isinstance(file, _RetromDerivedVideo):
                                if _is_movie_channel(channel):
                                    return orig(channel, file.url, *args, **kwargs)
                                _skip_unsupported_video(channel, file.filename, args, kwargs)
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

    def _peek_game_bytes(name, limit=16, audio_fallback=True):
        clean = name.lstrip("/")
        cands = [clean]
        if audio_fallback and not clean.lower().startswith("audio/"):
            cands.insert(0, "audio/" + clean)
        for cand in cands:
            for base_dir in ("/game/", "/renpy/common/"):
                memfs_path = base_dir + cand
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
                cached_entry = _archive_cache.get((afn, matched))
                if cached_entry is not None:
                    return cached_entry[:limit]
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

    def _resolve_single_media_source(name):
        clean = name.lstrip("/")
        cands = [clean]
        if not clean.lower().startswith("audio/"):
            cands.insert(0, "audio/" + clean)
        for cand in cands:
            memfs_path = "/game/" + cand
            if os.path.isfile(memfs_path):
                return None
            rel = _resolve_game_rel(cand)
            if rel is not None and not rel.lower().endswith((".rpa", ".rpi")):
                sz = _manifest_files.get(rel, 0)
                if sz > 0:
                    return (rel, 0, sz)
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
                segs = index[matched]
                if len(segs) != 1:
                    return None
                t = segs[0]
                if len(t) == 2:
                    offset, dlen = t
                    start = b""
                elif len(t) >= 3:
                    offset, dlen, start = t[0], t[1], t[2]
                else:
                    return None
                if start:
                    return None
                rel = _resolve_game_rel(afn[6:] if afn[:6].lower() == "/game/" else afn)
                if rel is None:
                    rel = afn.lstrip("/")
                if rel in _manifest_files and dlen > 0:
                    return (rel, offset, dlen)
        return None

    # Fast header-only renpy.image_size() avoiding full-image download and CPU decode
    # when game init scripts query image dimensions for layout/scaling (e.g. bg_fit).
    _image_size_cache = {}
    try:
        orig_image_size = getattr(renpy, "image_size", None)
        if orig_image_size is None and hasattr(renpy, "exports"):
            orig_image_size = getattr(renpy.exports, "image_size", None)
        if orig_image_size is not None and not getattr(orig_image_size, "_retrom_fast_size", False):
            def _retrom_image_size(im_arg):
                try:
                    disp = renpy.easy.displayable(im_arg)
                    im_cls = getattr(getattr(renpy.display, "im", None), "Image", None)
                    if (
                        im_cls is not None
                        and type(disp) is im_cls
                        and not getattr(disp, "is_svg", False)
                        and getattr(disp, "oversample", None) is None
                        and isinstance(getattr(disp, "filename", None), _STR_TYPES)
                    ):
                        fn = disp.filename
                        if IS_PY3 and isinstance(fn, bytes):
                            fn = fn.decode("utf-8", "replace")
                        cached_sz = _image_size_cache.get(fn)
                        if cached_sz is not None:
                            return cached_sz
                        for peek_limit in (4096, 65536):
                            hdr = _peek_game_bytes(fn, peek_limit, audio_fallback=False)
                            if not hdr:
                                break
                            parsed_sz = _parse_image_header_size(hdr)
                            if parsed_sz is not None:
                                _image_size_cache[fn] = parsed_sz
                                return parsed_sz
                            if len(hdr) < peek_limit:
                                break
                except Exception:
                    pass
                return orig_image_size(im_arg)

            _retrom_image_size._retrom_fast_size = True
            if hasattr(renpy, "image_size"):
                renpy.image_size = _retrom_image_size
            if hasattr(renpy, "exports") and hasattr(renpy.exports, "image_size"):
                renpy.exports.image_size = _retrom_image_size
            try:
                import renpy.exports.displayexports as _rpy_dexp
                if hasattr(_rpy_dexp, "image_size"):
                    _rpy_dexp.image_size = _retrom_image_size
            except Exception:
                pass
    except Exception:
        pass

    try:
        import renpy.audio.audio as rpy_audio
        orig_audio_load = getattr(rpy_audio, "load", None)
        audio_not_ready = getattr(rpy_audio, "AudioNotReady", None)
        if orig_audio_load is not None and not getattr(orig_audio_load, "_retrom_video_precheck", False):
            def _retrom_audio_load(fn):
                try:
                    str_types = (str, bytes) if IS_PY3 else (basestring,)
                    if isinstance(fn, str_types):
                        fn_str = fn.decode("utf-8", "replace") if (IS_PY3 and isinstance(fn, bytes)) else fn
                        fn_low = fn_str.lstrip("/").lower()
                        dkey = _match_derived_video_key(fn_str, _derived_video_keys) if _derived_video_keys else None
                        if dkey is not None and emscripten is not None:
                            if fn_low in _unsupported_video_names:
                                return _RetromUnsupportedVideo(fn_str)
                            failed = _js_int(
                                "(typeof renpyAudio !== 'undefined' && typeof renpyAudio._retromIsVideoFailed === 'function' && renpyAudio._retromIsVideoFailed(%s)) ? 1 : 0"
                                % json.dumps(fn_str)
                            )
                            if failed:
                                _unsupported_video_names.add(fn_low)
                                return _RetromUnsupportedVideo(fn_str)
                            pending_req = _pending_video_fetches.get(dkey)
                            if pending_req is not None:
                                st = _js_int("window.__retromPollDerivedVideo(%d)" % pending_req)
                                if st == 0 and audio_not_ready is not None:
                                    return audio_not_ready
                                del _pending_video_fetches[dkey]
                                if st == 1:
                                    vurl = _js_str("window.__retromGetDerivedVideoUrl(%s)" % json.dumps(dkey))
                                    if vurl:
                                        return _RetromDerivedVideo(fn_str, dkey, vurl)
                                elif st < 0:
                                    _unsupported_video_names.add(fn_low)
                                    return _RetromUnsupportedVideo(fn_str)
                            req_id = _js_int("window.__retromRequestDerivedVideo(%s)" % json.dumps(dkey))
                            if req_id == 0:
                                vurl = _js_str("window.__retromGetDerivedVideoUrl(%s)" % json.dumps(dkey))
                                if vurl:
                                    return _RetromDerivedVideo(fn_str, dkey, vurl)
                            elif req_id > 0:
                                if audio_not_ready is not None:
                                    _pending_video_fetches[dkey] = req_id
                                    return audio_not_ready
                                while True:
                                    st = _js_int("window.__retromPollDerivedVideo(%d)" % req_id)
                                    if st == 1:
                                        vurl = _js_str("window.__retromGetDerivedVideoUrl(%s)" % json.dumps(dkey))
                                        if vurl:
                                            return _RetromDerivedVideo(fn_str, dkey, vurl)
                                        break
                                    if st < 0:
                                        break
                                    emscripten.sleep(1)
                            _unsupported_video_names.add(fn_low)
                            return _RetromUnsupportedVideo(fn_str)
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
                        elif fn_low.endswith(_AUDIO_STREAM_EXTS) and "<" not in fn_str:
                            # 1. Reuse already-staged MEMFS file immediately (avoids duplicate fetches on play+queue loop)
                            alt_low = fn_low[6:] if fn_low.startswith("audio/") else "audio/" + fn_low
                            for cand_low in (fn_low, alt_low):
                                staged = _media_by_fn.get(cand_low)
                                if staged and os.path.isfile(staged):
                                    return open(staged, "rb")
                            # 2. Poll any in-flight non-blocking background audio fetch
                            if emscripten is not None and audio_not_ready is not None:
                                pending = _pending_audio_fetches.get(fn_low)
                                if pending is not None:
                                    req_id, out_path, length = pending
                                    st = _js_int("window.__retromFetchStatus(%d)" % req_id)
                                    if st == 0:
                                        return audio_not_ready
                                    del _pending_audio_fetches[fn_low]
                                    if st == 1 and os.path.isfile(out_path):
                                        _register_staged_media(out_path, length, fn_low=fn_low)
                                        return open(out_path, "rb")
                                    try:
                                        os.unlink(out_path)
                                    except OSError:
                                        pass
                                else:
                                    src = _resolve_single_media_source(fn_str)
                                    if src is not None:
                                        rel, offset, length = src
                                        if length >= _ASYNC_AUDIO_MIN_BYTES:
                                            out_path = _alloc_media_path(fn_str)
                                            req_id = _js_int(
                                                "window.__retromFetchRange(%s, %d, %d, %s, true)"
                                                % (json.dumps(rel), int(offset), int(length), json.dumps(out_path))
                                            )
                                            if req_id == 0 and os.path.isfile(out_path):
                                                _register_staged_media(out_path, length, fn_low=fn_low)
                                                return open(out_path, "rb")
                                            if req_id > 0:
                                                _pending_audio_fetches[fn_low] = (req_id, out_path, length)
                                                return audio_not_ready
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

    # Optional Retrom TextHook + CJK font priority (zero overhead when absent)
    _init_texthook()


_TEXTHOOK_MEMFS_PATH = "/_retrom_texthook.json"
_TEXTHOOK_MAX_DYNAMIC_OUTPUTS = 65536
_CJK_FONT_CANDIDATES = (
    "/_retrom_cjk_font.ttf",
    "/_retrom_cjk_font.otf",
    "/_retrom_cjk_font.ttc",
    "/game/fonts/_retrom_cjk.ttf",
    "/game/fonts/_retrom_cjk.otf",
    "/renpy/common/_NotoSansSC-Regular.otf",
    "/renpy/common/_WenQuanYiMicroHei.woff2",
    "/renpy/common/_WenQuanYiMicroHei.ttf",
)

# Representative Simplified-Chinese-only GB2312 L1 + L2 characters + VN punctuation
# missing from Latin fonts, Japanese-only fonts, Traditional-only fonts, and Ren'Py 7
# SDK's subsetted SourceHanSansLite.ttf (missing U+9CB7, U+00B7, U+266A).
# L1 SC: 这为说们爱语体国龙风鱼烧
# L2 SC: 鲷鳄鳞鲤鹭鹤
# Punct: · (U+00B7), ♪ (U+266A)
_SC_PROBE_CODEPOINTS = (
    0x8FD9, 0x4E3A, 0x8BF4, 0x4EEC, 0x7231, 0x8BED,
    0x4F53, 0x56FD, 0x9F99, 0x98CE, 0x9C7C, 0x70E7,
    0x9CB7, 0x9CC4, 0x9CDE, 0x9CA4, 0x9E6D, 0x9E64,
    0x00B7, 0x266A,
)
_SFNT_MAGICS = (b"\x00\x01\x00\x00", b"OTTO", b"true", b"typ1")
_SFNT_MAX_CMAP_BYTES = 16 * 1024 * 1024

_EDGE_WS_RE = re.compile(u"^([\\s\\u3000]*)(.*?)([\\s\\u3000]*)$", re.S | re.U)
_OUTER_TAG_RE = re.compile(u"^(\\{[^{}]+\\})([^{}]+)(\\{/[^{}]+\\})$", re.S | re.U)

_active_texthook = [None]
_texthook_originals = {}
_cjk_font_loader_name = [None]
_cjk_font_abs_path = [None]
_retrom_memfs_font_paths = {}
_font_sc_support_cache = {}


def _unwrap_func(fn):
    return getattr(fn, "__func__", fn)


def _text_changed(a, b):
    if a is b:
        return False
    if type(a) is not type(b):
        return True
    return a != b


def _to_text(value):
    if isinstance(value, _TEXT_TYPE):
        return value
    if not IS_PY3 and isinstance(value, str):
        try:
            return value.decode("utf-8")
        except Exception:
            return value.decode("utf-8", "replace")
    return None


def _unescape_renpy_escapes(s):
    if u"\\" not in s:
        return s
    out = []
    i = 0
    n = len(s)
    while i < n:
        ch = s[i]
        if ch == u"\\" and i + 1 < n:
            nxt = s[i + 1]
            if nxt == u"n":
                out.append(u"\n")
                i += 2
                continue
            if nxt == u"t":
                out.append(u"\t")
                i += 2
                continue
            if nxt == u'"':
                out.append(u'"')
                i += 2
                continue
            if nxt == u"'":
                out.append(u"'")
                i += 2
                continue
            if nxt == u"\\":
                out.append(u"\\")
                i += 2
                continue
        out.append(ch)
        i += 1
    return u"".join(out)


def _ingest_text_map(raw_map, outputs, allow_unescape=False):
    result = {}
    if not isinstance(raw_map, dict):
        return result
    for rk, rv in raw_map.items():
        k = _to_text(rk)
        v = _to_text(rv)
        if not k or not v or v == k:
            continue
        result[k] = v
        outputs.add(v)
        if u"\r" in k or u"\r" in v:
            k_lf = k.replace(u"\r\n", u"\n").replace(u"\r", u"\n")
            v_lf = v.replace(u"\r\n", u"\n").replace(u"\r", u"\n")
            if k_lf and v_lf and k_lf != v_lf and k_lf not in result:
                result[k_lf] = v_lf
                outputs.add(v_lf)
        if allow_unescape and u"\\" in k:
            k_un = _unescape_renpy_escapes(k)
            v_un = _unescape_renpy_escapes(v)
            if k_un and v_un and k_un != k and k_un != v_un and k_un not in result:
                result[k_un] = v_un
                outputs.add(v_un)
    return result


class _RetromTextHook(object):
    def __init__(self, font_priority=False, speakers=None, by_id=None, by_text=None):
        self.font_priority = bool(font_priority)
        self.translated_outputs = set()
        self._dynamic_outputs_count = 0
        self.speakers = _ingest_text_map(speakers or {}, self.translated_outputs, allow_unescape=False)
        self.by_id = _ingest_text_map(by_id or {}, self.translated_outputs, allow_unescape=False)
        self.by_text = _ingest_text_map(by_text or {}, self.translated_outputs, allow_unescape=True)
        self.has_text_rules = bool(self.speakers or self.by_id or self.by_text)

    def note_output(self, value):
        u = _to_text(value)
        if u and u not in self.translated_outputs:
            if self._dynamic_outputs_count < _TEXTHOOK_MAX_DYNAMIC_OUTPUTS:
                self.translated_outputs.add(u)
                self._dynamic_outputs_count += 1

    def _lookup_by_id(self, entry_id, filename=None):
        if not self.by_id or not entry_id:
            return None
        eid = _to_text(entry_id)
        if not eid:
            return None
        if filename:
            fn = _to_text(filename)
            if fn:
                fn = fn.replace(u"\\", u"/").lstrip(u"/")
                mapped = self.by_id.get(fn + u"\x00" + eid)
                if mapped is not None:
                    return mapped
                if fn.startswith(u"game/"):
                    mapped = self.by_id.get(fn[5:] + u"\x00" + eid)
                    if mapped is not None:
                        return mapped
                else:
                    mapped = self.by_id.get(u"game/" + fn + u"\x00" + eid)
                    if mapped is not None:
                        return mapped
        return self.by_id.get(eid)

    def _lookup_bracket_speaker(self, core):
        if len(core) <= 2 or core[0] != u"\u3010" or core[-1] != u"\u3011":
            return None
        inner = core[1:-1]
        if not inner or u"\u3010" in inner or u"\u3011" in inner:
            return None
        im = _EDGE_WS_RE.match(inner)
        ipre, icore, ipost = im.groups() if im else (u"", inner, u"")
        if not icore:
            return None
        if inner in self.translated_outputs or icore in self.translated_outputs:
            return core
        mapped = self.speakers.get(inner)
        if mapped is None:
            mapped = self.by_text.get(inner)
        if mapped is None and icore != inner:
            sub = self.speakers.get(icore)
            if sub is None:
                sub = self.by_text.get(icore)
            if sub is not None:
                mapped = ipre + sub + ipost
        if mapped is not None:
            return u"\u3010" + mapped + u"\u3011"
        return None

    def resolve_text(self, text, entry_id=None, filename=None):
        if not self.has_text_rules or not text or not isinstance(text, _STR_TYPES):
            return text
        u = _to_text(text)
        if not u:
            return text
        if u in self.translated_outputs:
            return text

        if entry_id is not None:
            mapped_id = self._lookup_by_id(entry_id, filename=filename)
            if mapped_id is not None:
                return mapped_id

        mapped = self.by_text.get(u)
        if mapped is not None:
            return mapped

        if u"\r" in u:
            u_lf = u.replace(u"\r\n", u"\n").replace(u"\r", u"\n")
            if u_lf in self.translated_outputs:
                return text
            mapped = self.by_text.get(u_lf)
            if mapped is not None:
                return mapped

        m = _EDGE_WS_RE.match(u)
        if m is None:
            return text
        pre, core, post = m.groups()
        if not core:
            return text
        if core != u:
            if core in self.translated_outputs:
                return text
            mapped = self.by_text.get(core)
            if mapped is None and u"\r" in core:
                mapped = self.by_text.get(core.replace(u"\r\n", u"\n").replace(u"\r", u"\n"))
            if mapped is not None:
                out = pre + mapped + post
                self.note_output(out)
                return out

        bracketed = self._lookup_bracket_speaker(core)
        if bracketed is not None:
            if bracketed == core:
                return text
            out = pre + bracketed + post
            self.note_output(out)
            return out

        return text

    def resolve_speaker(self, name):
        if not self.has_text_rules or not name or not isinstance(name, _STR_TYPES):
            return name
        u = _to_text(name)
        if not u:
            return name
        if u in self.translated_outputs:
            return name

        mapped = self.speakers.get(u)
        if mapped is None:
            mapped = self.by_text.get(u)
        if mapped is not None:
            return mapped

        m = _EDGE_WS_RE.match(u)
        if m is None:
            return name
        pre, core, post = m.groups()
        if not core:
            return name
        if core != u:
            if core in self.translated_outputs:
                return name
            mapped = self.speakers.get(core)
            if mapped is None:
                mapped = self.by_text.get(core)
            if mapped is not None:
                out = pre + mapped + post
                self.note_output(out)
                return out

        bracketed = self._lookup_bracket_speaker(core)
        if bracketed is not None:
            if bracketed == core:
                return name
            out = pre + bracketed + post
            self.note_output(out)
            return out

        tm = _OUTER_TAG_RE.match(core)
        if tm is not None:
            open_tag, inner, close_tag = tm.groups()
            mapped_inner = self.resolve_speaker(inner)
            if mapped_inner != inner:
                out = pre + open_tag + mapped_inner + close_tag + post
                self.note_output(out)
                return out

        return name


def _read_texthook_raw(memfs_path=_TEXTHOOK_MEMFS_PATH):
    if emscripten is not None:
        try:
            raw = _js_str(
                "(typeof window.__retromGetTextHookJson === 'function') "
                "? String(window.__retromGetTextHookJson() || '') : ''"
            )
            if raw:
                return raw
        except Exception:
            pass
    if memfs_path and os.path.isfile(memfs_path):
        try:
            with open(memfs_path, "rb") as f:
                data = f.read()
            if data:
                return data.decode("utf-8-sig")
        except Exception:
            pass
    return ""


def _parse_texthook_json(raw):
    if not raw:
        return None
    if IS_PY3 and isinstance(raw, bytes):
        try:
            raw = raw.decode("utf-8-sig")
        except Exception:
            return None
    elif not IS_PY3 and isinstance(raw, str):
        try:
            raw = raw.decode("utf-8-sig")
        except Exception:
            return None
    if isinstance(raw, _STR_TYPES):
        raw_stripped = raw.lstrip(u"\ufeff").strip()
        if not raw_stripped or raw_stripped == u"null":
            return None
    else:
        return None
    try:
        data = json.loads(raw_stripped)
    except Exception:
        return None
    if not isinstance(data, dict):
        return None
    if data.get("version") != 1:
        return None
    hook = _RetromTextHook(
        font_priority=bool(data.get("fontPriority", False)),
        speakers=data.get("speakers"),
        by_id=data.get("byId"),
        by_text=data.get("byText"),
    )
    if not hook.has_text_rules and not hook.font_priority:
        return None
    return hook


def _lookup_memfs_font(name):
    if not _retrom_memfs_font_paths:
        return None
    s = name.decode("utf-8", "replace") if (IS_PY3 and isinstance(name, bytes)) else name
    if not isinstance(s, _STR_TYPES) or not s:
        return None
    clean = s.replace("\\", "/").lstrip("/")
    low = unicodedata.normalize("NFC", _to_text(clean).lower())
    p = _retrom_memfs_font_paths.get(low)
    if p and os.path.isfile(p):
        return p
    return None


def _register_cjk_font_candidate(candidate):
    if not candidate or not isinstance(candidate, _STR_TYPES):
        return None, None
    cand = _to_text(candidate)
    if not cand:
        return None, None
    cand = cand.strip().replace(u"\\", u"/")
    if not cand:
        return None, None
    probe_paths = []
    if cand.startswith(u"/"):
        probe_paths.append(cand)
    else:
        probe_paths.extend([
            u"/" + cand,
            u"/game/" + cand,
            u"/game/fonts/" + cand,
            u"/renpy/common/" + cand,
        ])
    abs_path = None
    for p in probe_paths:
        if os.path.isfile(p):
            abs_path = p
            break
    if abs_path is None:
        return None, None
    if abs_path.startswith(u"/renpy/common/"):
        loader_name = abs_path[len(u"/renpy/common/"):]
    elif abs_path.startswith(u"/game/"):
        loader_name = abs_path[len(u"/game/"):]
    else:
        loader_name = os.path.basename(abs_path)
    if not loader_name:
        return None, None
    aliases = [
        loader_name,
        abs_path.lstrip(u"/"),
    ]
    if not loader_name.lower().startswith(u"fonts/"):
        aliases.append(u"fonts/" + loader_name)
    for alias in aliases:
        key = unicodedata.normalize("NFC", _to_text(alias).lower())
        _retrom_memfs_font_paths[key] = abs_path
    return loader_name, abs_path


def _resolve_cjk_font(candidates=None):
    cur_loader = _cjk_font_loader_name[0]
    cur_abs = _cjk_font_abs_path[0]
    if cur_loader and cur_abs and os.path.isfile(cur_abs):
        return cur_loader, cur_abs

    probe = []
    if candidates is None:
        if emscripten is not None:
            try:
                host_path = _js_str(
                    "(typeof window.__retromGetCjkFontPath === 'function') "
                    "? String(window.__retromGetCjkFontPath() || '') : ''"
                )
                if host_path:
                    probe.append(host_path)
            except Exception:
                pass
        probe.extend(_CJK_FONT_CANDIDATES)
    else:
        probe.extend(candidates)

    for cand in probe:
        loader_name, abs_path = _register_cjk_font_candidate(cand)
        if loader_name is not None:
            _cjk_font_loader_name[0] = loader_name
            _cjk_font_abs_path[0] = abs_path
            return loader_name, abs_path
    return None, None


def _current_say_id_and_file():
    try:
        import renpy
        ctx = renpy.game.context()
        tlid = getattr(ctx, "translate_identifier", None)
        if not tlid:
            return None, None
        cur = getattr(ctx, "current", None)
        script = getattr(renpy.game, "script", None)
        if cur is None or script is None:
            return None, None
        node = script.lookup(cur)
        if node is None or type(node).__name__ != "Say":
            return None, None
        return tlid, getattr(node, "filename", None)
    except Exception:
        return None, None


def _retrom_say_menu_text_filter(text):
    orig = _texthook_originals.get("say_menu_text_filter")
    h = _active_texthook[0]
    if h is None or not h.has_text_rules or not isinstance(text, _STR_TYPES) or not text:
        return orig(text) if orig is not None else text
    tlid, fn = _current_say_id_and_file() if h.by_id else (None, None)
    translated = h.resolve_text(text, entry_id=tlid, filename=fn)
    if _text_changed(translated, text):
        if orig is not None:
            out = orig(translated)
            h.note_output(out)
            return out
        return translated
    if orig is not None:
        filtered = orig(text)
        if isinstance(filtered, _STR_TYPES) and filtered:
            return h.resolve_text(filtered, entry_id=tlid, filename=fn)
        return filtered
    return text


def _retrom_replace_text(text):
    orig = _texthook_originals.get("replace_text")
    h = _active_texthook[0]
    if h is None or not h.has_text_rules or not isinstance(text, _STR_TYPES) or not text:
        return orig(text) if orig is not None else text
    u = _to_text(text)
    if u is not None and u in h.translated_outputs:
        if orig is not None:
            out = orig(text)
            h.note_output(out)
            return out
        return text
    translated = h.resolve_text(text)
    if _text_changed(translated, text):
        if orig is not None:
            out = orig(translated)
            h.note_output(out)
            return out
        return translated
    if orig is not None:
        filtered = orig(text)
        if isinstance(filtered, _STR_TYPES) and filtered:
            return h.resolve_text(filtered)
        return filtered
    return text


def _retrom_adv_prefix_suffix(self, thing, prefix, body, suffix):
    orig = _texthook_originals["adv_prefix_suffix"]
    h = _active_texthook[0]
    if h is None or not h.has_text_rules:
        return orig(self, thing, prefix, body, suffix)
    if thing == "who":
        orig_body = body
        if isinstance(body, _STR_TYPES) and body:
            body = h.resolve_speaker(body)
        out = orig(self, thing, prefix, body, suffix)
        if isinstance(out, _STR_TYPES) and out:
            if _text_changed(body, orig_body):
                h.note_output(out)
            else:
                out = h.resolve_speaker(out)
        return out
    if thing == "what":
        orig_body = body
        was_translated = False
        tlid, fn = _current_say_id_and_file() if h.by_id else (None, None)
        if isinstance(body, _STR_TYPES) and body:
            u_body = _to_text(body)
            if u_body is not None and u_body in h.translated_outputs:
                was_translated = True
            else:
                body = h.resolve_text(body, entry_id=tlid, filename=fn)
                if _text_changed(body, orig_body):
                    was_translated = True
        out = orig(self, thing, prefix, body, suffix)
        if isinstance(out, _STR_TYPES) and out:
            if was_translated:
                h.note_output(out)
            else:
                out = h.resolve_text(out, entry_id=tlid, filename=fn)
        return out
    return orig(self, thing, prefix, body, suffix)


def _retrom_adv_call(self, *args, **kwargs):
    orig = _texthook_originals["adv_call"]
    h = _active_texthook[0]
    if h is not None and h.has_text_rules:
        tlid, fn = _current_say_id_and_file() if h.by_id else (None, None)
        if args:
            what = args[0]
            if isinstance(what, _STR_TYPES) and what:
                new_what = h.resolve_text(what, entry_id=tlid, filename=fn)
                if _text_changed(new_what, what):
                    args = (new_what,) + args[1:]
        elif "what" in kwargs:
            what = kwargs["what"]
            if isinstance(what, _STR_TYPES) and what:
                new_what = h.resolve_text(what, entry_id=tlid, filename=fn)
                if _text_changed(new_what, what):
                    kwargs = dict(kwargs)
                    kwargs["what"] = new_what
    return orig(self, *args, **kwargs)


def _retrom_adv_str(self):
    orig = _texthook_originals["adv_str"]
    rv = orig(self)
    h = _active_texthook[0]
    if h is None or not h.has_text_rules or not rv:
        return rv
    if IS_PY3:
        if isinstance(rv, str):
            return h.resolve_speaker(rv)
        return rv
    if isinstance(rv, str):
        u = _to_text(rv)
        if u:
            res = h.resolve_speaker(u)
            if _text_changed(res, u):
                return res.encode("utf-8")
    return rv


def _retrom_display_say(*args, **kwargs):
    orig = _texthook_originals["display_say"]
    h = _active_texthook[0]
    if h is not None and h.has_text_rules:
        args_list = list(args)
        kwargs_copied = False
        if len(args_list) >= 1 and isinstance(args_list[0], _STR_TYPES) and args_list[0]:
            args_list[0] = h.resolve_speaker(args_list[0])
        elif "who" in kwargs and isinstance(kwargs["who"], _STR_TYPES) and kwargs["who"]:
            new_who = h.resolve_speaker(kwargs["who"])
            if _text_changed(new_who, kwargs["who"]):
                kwargs = dict(kwargs)
                kwargs_copied = True
                kwargs["who"] = new_who

        new_what_val = None
        if len(args_list) >= 2 and isinstance(args_list[1], _STR_TYPES) and args_list[1]:
            old_what = args_list[1]
            resolved_what = h.resolve_text(old_what)
            if _text_changed(resolved_what, old_what):
                args_list[1] = resolved_what
                new_what_val = resolved_what
        elif "what" in kwargs and isinstance(kwargs["what"], _STR_TYPES) and kwargs["what"]:
            old_what = kwargs["what"]
            resolved_what = h.resolve_text(old_what)
            if _text_changed(resolved_what, old_what):
                if not kwargs_copied:
                    kwargs = dict(kwargs)
                    kwargs_copied = True
                kwargs["what"] = resolved_what
                new_what_val = resolved_what

        if new_what_val is not None and kwargs.get("dtt") is not None:
            try:
                import renpy.character as rpy_char
                if not kwargs_copied:
                    kwargs = dict(kwargs)
                kwargs["dtt"] = rpy_char.DialogueTextTags(new_what_val)
            except Exception:
                pass
        args = tuple(args_list)
    return orig(*args, **kwargs)


def _retrom_display_menu(*args, **kwargs):
    orig = _texthook_originals["display_menu"]
    h = _active_texthook[0]
    if h is not None and h.has_text_rules:
        has_pos = len(args) >= 1
        items = args[0] if has_pos else kwargs.get("items")
        if items is not None:
            try:
                new_items = []
                changed = False
                for item in items:
                    if (
                        isinstance(item, (tuple, list))
                        and len(item) >= 2
                        and isinstance(item[0], _STR_TYPES)
                        and item[0]
                    ):
                        new_label = h.resolve_text(item[0])
                        if _text_changed(new_label, item[0]):
                            changed = True
                            if isinstance(item, tuple):
                                item = (new_label,) + item[1:]
                            else:
                                item = [new_label] + item[1:]
                    new_items.append(item)
                if changed:
                    if has_pos:
                        args = (new_items,) + args[1:]
                    else:
                        kwargs = dict(kwargs)
                        kwargs["items"] = new_items
            except Exception:
                pass
    return orig(*args, **kwargs)


def _cmap_fmt12_has_cp(cmap_buf, sub_off, num_groups, cp):
    base = sub_off + 16
    avail = (len(cmap_buf) - base) // 12
    if num_groups > avail:
        num_groups = avail
    if num_groups <= 0:
        return False
    lo = 0
    hi = num_groups - 1
    while lo <= hi:
        mid = (lo + hi) >> 1
        start_c, end_c, start_g = struct.unpack_from(">III", cmap_buf, base + mid * 12)
        if cp < start_c:
            hi = mid - 1
        elif cp > end_c:
            lo = mid + 1
        else:
            return (start_g + (cp - start_c)) != 0
    return False


def _cmap_fmt4_has_cp(cmap_buf, sub_off, seg_count, cp):
    if cp < 0 or cp > 0xFFFF or seg_count <= 0:
        return False
    seg_count_x2 = seg_count * 2
    end_codes_off = sub_off + 14
    start_codes_off = end_codes_off + seg_count_x2 + 2
    id_delta_off = start_codes_off + seg_count_x2
    id_range_off = id_delta_off + seg_count_x2
    if id_range_off + seg_count_x2 > len(cmap_buf):
        return False
    lo = 0
    hi = seg_count - 1
    while lo < hi:
        mid = (lo + hi) >> 1
        ec = struct.unpack_from(">H", cmap_buf, end_codes_off + mid * 2)[0]
        if cp > ec:
            lo = mid + 1
        else:
            hi = mid
    i = lo
    ec = struct.unpack_from(">H", cmap_buf, end_codes_off + i * 2)[0]
    if cp > ec:
        return False
    sc = struct.unpack_from(">H", cmap_buf, start_codes_off + i * 2)[0]
    if cp < sc or (sc == 0xFFFF and ec == 0xFFFF):
        return False
    delta = struct.unpack_from(">h", cmap_buf, id_delta_off + i * 2)[0]
    ro_pos = id_range_off + i * 2
    ro = struct.unpack_from(">H", cmap_buf, ro_pos)[0]
    if ro == 0:
        gid = (cp + delta) & 0xFFFF
    else:
        glyph_pos = ro_pos + ro + (cp - sc) * 2
        if glyph_pos + 2 > len(cmap_buf):
            return False
        raw_gid = struct.unpack_from(">H", cmap_buf, glyph_pos)[0]
        gid = ((raw_gid + delta) & 0xFFFF) if raw_gid != 0 else 0
    return gid != 0


def _cmap_table_supports_codepoints(cmap_buf, codepoints):
    if isinstance(cmap_buf, bytearray):
        cmap_buf = bytes(cmap_buf)
    cmap_len = len(cmap_buf)
    if cmap_len < 4:
        return False
    _ver, num_sub = struct.unpack_from(">HH", cmap_buf, 0)
    max_sub = (cmap_len - 4) // 8
    if num_sub > max_sub:
        num_sub = max_sub
    best_fmt12 = None
    best_fmt12_rank = -1
    best_fmt4 = None
    best_fmt4_rank = -1
    fmt12_prios = {(3, 10): 3, (0, 4): 2, (0, 6): 1}
    fmt4_prios = {(3, 1): 6, (0, 3): 5, (0, 4): 4, (0, 2): 3, (0, 1): 2, (0, 0): 1}
    for idx in range(num_sub):
        pid, eid, rel_off = struct.unpack_from(">HHI", cmap_buf, 4 + idx * 8)
        if rel_off + 2 > cmap_len:
            continue
        fmt = struct.unpack_from(">H", cmap_buf, rel_off)[0]
        if fmt == 12:
            rank = fmt12_prios.get((pid, eid), 0)
            if rank > best_fmt12_rank and rel_off + 16 <= cmap_len:
                num_groups = struct.unpack_from(">I", cmap_buf, rel_off + 12)[0]
                if num_groups > 0:
                    best_fmt12 = (rel_off, num_groups)
                    best_fmt12_rank = rank
        elif fmt == 4:
            rank = fmt4_prios.get((pid, eid), 0)
            if rank > best_fmt4_rank and rel_off + 14 <= cmap_len:
                seg_count_x2 = struct.unpack_from(">H", cmap_buf, rel_off + 6)[0]
                seg_count = seg_count_x2 // 2
                if seg_count > 0:
                    best_fmt4 = (rel_off, seg_count)
                    best_fmt4_rank = rank
    if best_fmt12 is not None:
        sub_off, num_groups = best_fmt12
        for cp in codepoints:
            if not _cmap_fmt12_has_cp(cmap_buf, sub_off, num_groups, cp):
                return False
        return True
    if best_fmt4 is not None:
        sub_off, seg_count = best_fmt4
        for cp in codepoints:
            if not _cmap_fmt4_has_cp(cmap_buf, sub_off, seg_count, cp):
                return False
        return True
    return False


def _sfnt_stream_supports_codepoints(stream, codepoints=_SC_PROBE_CODEPOINTS, face_index=0):
    try:
        stream.seek(0)
        hdr = stream.read(12)
        if isinstance(hdr, bytearray):
            hdr = bytes(hdr)
        if not hdr or len(hdr) < 12:
            return False
        magic = hdr[:4]
        if magic == b"ttcf":
            num_fonts = struct.unpack_from(">I", hdr, 8)[0]
            if face_index < 0 or face_index >= num_fonts:
                return False
            stream.seek(12 + face_index * 4)
            off_bytes = stream.read(4)
            if isinstance(off_bytes, bytearray):
                off_bytes = bytes(off_bytes)
            if not off_bytes or len(off_bytes) < 4:
                return False
            sfnt_off = struct.unpack_from(">I", off_bytes, 0)[0]
            stream.seek(sfnt_off)
            hdr = stream.read(12)
            if isinstance(hdr, bytearray):
                hdr = bytes(hdr)
            if not hdr or len(hdr) < 12:
                return False
            magic = hdr[:4]
        if magic not in _SFNT_MAGICS:
            return False
        num_tables = struct.unpack_from(">H", hdr, 4)[0]
        if num_tables <= 0 or num_tables > 4096:
            return False
        dir_bytes = stream.read(num_tables * 16)
        if isinstance(dir_bytes, bytearray):
            dir_bytes = bytes(dir_bytes)
        if not dir_bytes:
            return False
        actual_tables = len(dir_bytes) // 16
        cmap_off = None
        cmap_len = 0
        for i in range(actual_tables):
            pos = i * 16
            if dir_bytes[pos:pos + 4] == b"cmap":
                cmap_off, cmap_len = struct.unpack_from(">II", dir_bytes, pos + 8)
                break
        if cmap_off is None or cmap_len < 4 or cmap_len > _SFNT_MAX_CMAP_BYTES:
            return False
        stream.seek(cmap_off)
        cmap_buf = stream.read(cmap_len)
        if not cmap_buf or len(cmap_buf) < 4:
            return False
        return _cmap_table_supports_codepoints(cmap_buf, codepoints)
    except Exception:
        return False


def _sfnt_bytes_supports_codepoints(data, codepoints=_SC_PROBE_CODEPOINTS, face_index=0):
    if isinstance(data, bytearray):
        data = bytes(data)
    if not data:
        return False
    return _sfnt_stream_supports_codepoints(io.BytesIO(data), codepoints=codepoints, face_index=face_index)


def _split_font_face_index(fn_text):
    face_index = 0
    load_fn = fn_text
    if u"@" in fn_text:
        idx_part, rest = fn_text.split(u"@", 1)
        if idx_part and idx_part.isdigit() and rest:
            face_index = int(idx_part)
            load_fn = rest
    return face_index, load_fn


def _font_supports_sc(fn):
    if not isinstance(fn, _STR_TYPES) or not fn:
        return False
    fn_text = _to_text(fn)
    if not fn_text:
        return False
    active_cjk = _cjk_font_loader_name[0]
    if active_cjk and not _text_changed(fn_text, active_cjk):
        return True
    cached = _font_sc_support_cache.get(fn_text)
    if cached is not None:
        return cached
    face_index, load_fn = _split_font_face_index(fn_text)
    if load_fn.lower().endswith(u".woff2"):
        _font_sc_support_cache[fn_text] = False
        return False
    supported = False
    font_file = None
    try:
        import renpy.loader as rpy_loader
        loader_fn = getattr(rpy_loader, "load", None)
        if loader_fn is not None:
            try:
                font_file = loader_fn(load_fn, directory="fonts")
            except TypeError:
                font_file = loader_fn(load_fn)
            if font_file is not None:
                supported = _sfnt_stream_supports_codepoints(
                    font_file, _SC_PROBE_CODEPOINTS, face_index=face_index
                )
    except Exception:
        supported = False
    finally:
        if font_file is not None:
            close_fn = getattr(font_file, "close", None)
            if callable(close_fn):
                try:
                    close_fn()
                except Exception:
                    pass
    _font_sc_support_cache[fn_text] = supported
    return supported


def _resolve_font_alias(fn):
    try:
        import renpy
        fnm = getattr(renpy.config, "font_name_map", None)
        if isinstance(fnm, dict) and fn in fnm:
            return fnm[fn]
    except Exception:
        pass
    return fn


def _resolve_font_replacement(fn, bold, italics):
    try:
        import renpy
        frm = getattr(renpy.config, "font_replacement_map", None)
        if isinstance(frm, dict):
            return frm.get((fn, bold, italics), (fn, bold, italics))
    except Exception:
        pass
    return (fn, bold, italics)


def _is_registered_image_font(fn, size=None, bold=False, italics=False):
    try:
        import renpy.text.font as rpy_font
    except Exception:
        return False
    image_fonts = getattr(rpy_font, "image_fonts", None)
    rep_fn, rep_bold, rep_italics = _resolve_font_replacement(fn, bold, italics)
    if size is not None:
        if isinstance(image_fonts, dict) and (rep_fn, size, rep_bold, rep_italics) in image_fonts:
            return True
        return False
    names = getattr(rpy_font, "image_font_names", None)
    if names and (fn in names or rep_fn in names):
        return True
    if isinstance(image_fonts, dict):
        for key in image_fonts:
            if isinstance(key, tuple) and len(key) >= 1 and (key[0] == fn or key[0] == rep_fn):
                return True
    return False


def _should_preserve_font(fn, size=None, bold=False, italics=False):
    if not isinstance(fn, _STR_TYPES) or not fn:
        return True
    fn_text = _to_text(fn)
    if not fn_text:
        return True
    target_fn = _cjk_font_loader_name[0]
    if target_fn and not _text_changed(fn_text, target_fn):
        return True
    if u"twemoji" in fn_text.lower():
        return True
    if size is None:
        aliased = _resolve_font_alias(fn)
        if not isinstance(aliased, _STR_TYPES) or not aliased:
            return True
        if aliased != fn:
            fn = aliased
            fn_text = _to_text(fn)
            if not fn_text or u"twemoji" in fn_text.lower():
                return True
            if target_fn and not _text_changed(fn_text, target_fn):
                return True
    rep_fn, _rep_bold, _rep_italics = _resolve_font_replacement(fn, bold, italics)
    if not isinstance(rep_fn, _STR_TYPES) or not rep_fn:
        return True
    rep_text = _to_text(rep_fn)
    if rep_text and u"twemoji" in rep_text.lower():
        return True
    if target_fn and rep_text and not _text_changed(rep_text, target_fn):
        return True
    if _is_registered_image_font(fn, size=size, bold=bold, italics=italics):
        return True
    if _font_supports_sc(rep_fn):
        return True
    return False


def _retrom_get_font(fn, size, bold, italics, *args, **kwargs):
    orig = _texthook_originals["get_font"]
    target_fn = _cjk_font_loader_name[0]
    h = _active_texthook[0]
    if (
        h is not None
        and h.font_priority
        and target_fn
        and isinstance(fn, _STR_TYPES)
        and fn
        and not _should_preserve_font(fn, size=size, bold=bold, italics=italics)
    ):
        try:
            return orig(target_fn, size, bold, italics, *args, **kwargs)
        except Exception:
            pass
    return orig(fn, size, bold, italics, *args, **kwargs)


def _apply_cjk_font_styles(rebuild=False):
    cjk_font = _cjk_font_loader_name[0]
    if not cjk_font:
        return
    try:
        import renpy
    except Exception:
        return
    try:
        store = getattr(renpy, "store", None)
        style_ns = getattr(store, "style", None) if store is not None else None
        default_style = getattr(style_ns, "default", None) if style_ns is not None else None
        if default_style is not None:
            cur_default = getattr(default_style, "font", None)
            if cur_default is None or (
                isinstance(cur_default, _STR_TYPES)
                and cur_default
                and not _should_preserve_font(cur_default)
            ):
                default_style.font = cjk_font
    except Exception:
        pass
    try:
        store = getattr(renpy, "store", None)
        gui_ns = getattr(store, "gui", None) if store is not None else None
        if gui_ns is not None:
            gui_dict = getattr(gui_ns, "__dict__", None)
            names = list(gui_dict.keys()) if isinstance(gui_dict, dict) else dir(gui_ns)
            for attr in names:
                if attr.startswith("_"):
                    continue
                if attr == "font" or attr.endswith("_font"):
                    try:
                        cur_val = getattr(gui_ns, attr, None)
                    except Exception:
                        continue
                    if cur_val is None and attr == "system_font":
                        try:
                            setattr(gui_ns, attr, cjk_font)
                        except Exception:
                            pass
                    elif isinstance(cur_val, _STR_TYPES) and cur_val:
                        if not _should_preserve_font(cur_val):
                            try:
                                setattr(gui_ns, attr, cjk_font)
                            except Exception:
                                pass
    except Exception:
        pass
    if rebuild:
        try:
            style_mod = getattr(renpy, "style", None)
            if style_mod is not None and hasattr(style_mod, "rebuild"):
                style_mod.rebuild()
        except Exception:
            pass


def _retrom_change_language(*args, **kwargs):
    orig = _texthook_originals["change_language"]
    rv = orig(*args, **kwargs)
    h = _active_texthook[0]
    if h is not None and h.font_priority and _cjk_font_loader_name[0]:
        _apply_cjk_font_styles(rebuild=True)
    return rv


def _retrom_texthook_on_language_change():
    h = _active_texthook[0]
    if h is not None and h.font_priority and _cjk_font_loader_name[0]:
        _apply_cjk_font_styles(rebuild=False)


def _install_cjk_font_priority():
    cjk_font, _abs_path = _resolve_cjk_font()
    if cjk_font is None:
        return False
    try:
        import renpy
    except Exception:
        return False
    try:
        import renpy.text.font as rpy_font
        cur_get_font = getattr(rpy_font, "get_font", None)
        if cur_get_font is not None and _unwrap_func(cur_get_font) is not _retrom_get_font:
            _texthook_originals["get_font"] = cur_get_font
            rpy_font.get_font = _retrom_get_font
            if getattr(rpy_font, "font_cache", None):
                free_mem = getattr(rpy_font, "free_memory", None)
                if callable(free_mem):
                    free_mem()
    except Exception:
        pass

    _apply_cjk_font_styles(rebuild=False)

    try:
        cbs = getattr(renpy.config, "change_language_callbacks", None)
        if isinstance(cbs, list) and _retrom_texthook_on_language_change not in cbs:
            cbs.append(_retrom_texthook_on_language_change)
    except Exception:
        pass

    try:
        import renpy.translation as rpy_tl
        cur_cl = getattr(rpy_tl, "change_language", None)
        if cur_cl is not None and _unwrap_func(cur_cl) is not _retrom_change_language:
            _texthook_originals["change_language"] = cur_cl
            rpy_tl.change_language = _retrom_change_language
            if hasattr(renpy, "exports") and getattr(renpy.exports, "change_language", None) is cur_cl:
                renpy.exports.change_language = _retrom_change_language
            if getattr(renpy, "change_language", None) is cur_cl:
                renpy.change_language = _retrom_change_language
    except Exception:
        pass

    return True


def _install_texthook_runtime_hooks():
    h = _active_texthook[0]
    if h is None:
        return
    try:
        import renpy
    except Exception:
        return

    if h.has_text_rules:
        # 1. Chain say_menu_text_filter (dialogue + menu items before tokenization)
        try:
            cur_filter = getattr(renpy.config, "say_menu_text_filter", None)
            if _unwrap_func(cur_filter) is not _retrom_say_menu_text_filter:
                _texthook_originals["say_menu_text_filter"] = cur_filter
                renpy.config.say_menu_text_filter = _retrom_say_menu_text_filter
                if cur_filter is None and hasattr(renpy.config, "use_menu_text_filter"):
                    renpy.config.use_menu_text_filter = True
        except Exception:
            pass

        # 2. Wrap ADVCharacter (prefix_suffix, __call__, __str__) and display_say
        #    Note: On Python 2.7 (Ren'Py 7), getattr(cls, method_name) returns an
        #    unbound instancemethod whose __func__ is the underlying function.
        #    Always compare and store the unwrapped function to stay idempotent
        #    across repeated hook passes (post_init / config.post_init / after_load).
        try:
            import renpy.character as rpy_char
            adv_cls = getattr(rpy_char, "ADVCharacter", None)
            if adv_cls is not None:
                cur_ps = _unwrap_func(getattr(adv_cls, "prefix_suffix", None))
                if cur_ps is not None and cur_ps is not _retrom_adv_prefix_suffix:
                    _texthook_originals["adv_prefix_suffix"] = cur_ps
                    adv_cls.prefix_suffix = _retrom_adv_prefix_suffix

                cur_call = _unwrap_func(getattr(adv_cls, "__call__", None))
                if cur_call is not None and cur_call is not _retrom_adv_call:
                    _texthook_originals["adv_call"] = cur_call
                    adv_cls.__call__ = _retrom_adv_call

                cur_str = _unwrap_func(getattr(adv_cls, "__str__", None))
                if cur_str is not None and cur_str is not _retrom_adv_str:
                    _texthook_originals["adv_str"] = cur_str
                    adv_cls.__str__ = _retrom_adv_str

            cur_ds = getattr(rpy_char, "display_say", None)
            if cur_ds is not None and _unwrap_func(cur_ds) is not _retrom_display_say:
                _texthook_originals["display_say"] = cur_ds
                rpy_char.display_say = _retrom_display_say
                if hasattr(renpy, "exports") and getattr(renpy.exports, "display_say", None) is cur_ds:
                    renpy.exports.display_say = _retrom_display_say
                if getattr(renpy, "display_say", None) is cur_ds:
                    renpy.display_say = _retrom_display_say
        except Exception:
            pass

        # 3. Wrap display_menu (preserves choice return values while translating captions)
        try:
            exports = getattr(renpy, "exports", None)
            cur_dm = getattr(exports, "display_menu", None) if exports is not None else None
            if cur_dm is not None and _unwrap_func(cur_dm) is not _retrom_display_menu:
                _texthook_originals["display_menu"] = cur_dm
                exports.display_menu = _retrom_display_menu
                if getattr(renpy, "display_menu", None) is cur_dm:
                    renpy.display_menu = _retrom_display_menu
                try:
                    import renpy.exports.menuexports as rpy_menuexports
                    if getattr(rpy_menuexports, "display_menu", None) is cur_dm:
                        rpy_menuexports.display_menu = _retrom_display_menu
                except Exception:
                    pass
                store = getattr(renpy, "store", None)
                if store is not None and getattr(store, "menu", None) is cur_dm:
                    store.menu = _retrom_display_menu
        except Exception:
            pass

        # 4. Chain config.replace_text (UI screens / textbuttons / fallback)
        try:
            cur_rt = getattr(renpy.config, "replace_text", None)
            if _unwrap_func(cur_rt) is not _retrom_replace_text:
                _texthook_originals["replace_text"] = cur_rt
                renpy.config.replace_text = _retrom_replace_text
        except Exception:
            pass

    if h.font_priority:
        _install_cjk_font_priority()

    try:
        after_load = getattr(renpy.config, "after_load_callbacks", None)
        if isinstance(after_load, list) and _retrom_texthook_after_load not in after_load:
            after_load.append(_retrom_texthook_after_load)
    except Exception:
        pass


def _retrom_texthook_post_init():
    _install_texthook_runtime_hooks()


def _retrom_config_post_init():
    orig = _texthook_originals.get("config_post_init")
    rv = orig() if orig is not None else None
    _install_texthook_runtime_hooks()
    return rv


def _retrom_texthook_after_load():
    _install_texthook_runtime_hooks()


def _init_texthook():
    raw = _read_texthook_raw()
    hook = _parse_texthook_json(raw)
    if hook is None:
        return False
    _active_texthook[0] = hook
    if hook.font_priority:
        _resolve_cjk_font()
    try:
        import renpy
        post_init = getattr(renpy.game, "post_init", None)
        if isinstance(post_init, list) and _retrom_texthook_post_init not in post_init:
            post_init.append(_retrom_texthook_post_init)
        cur_cpi = getattr(renpy.config, "post_init", None)
        if cur_cpi is not None and _unwrap_func(cur_cpi) is not _retrom_config_post_init:
            _texthook_originals["config_post_init"] = cur_cpi
            renpy.config.post_init = _retrom_config_post_init
    except Exception:
        pass
    return True


_SAVE_ROOT_PREFIX = "/home/web_user/.renpy/"

_VIDEO_PRECHECK_EXTS = (
    ".mpg", ".mpeg", ".m2v", ".m1v", ".vob",
    ".avi", ".wmv", ".asf", ".flv", ".mkv",
    ".webm", ".mp4", ".m4v", ".ogv", ".mov",
)

_AUDIO_STREAM_EXTS = (
    ".ogg", ".oga", ".opus", ".mp3", ".wav", ".flac", ".m4a", ".aac",
)
_ASYNC_AUDIO_MIN_BYTES = 64 * 1024


def _byte_at(data, index):
    v = data[index]
    return v if isinstance(v, int) else ord(v)


def _read_isobmff_box(data, pos, end):
    if pos + 8 > end:
        return None
    size = struct.unpack(">I", data[pos:pos + 4])[0]
    btype = data[pos + 4:pos + 8]
    hdr_len = 8
    if size == 1:
        if pos + 16 > end:
            return None
        size = struct.unpack(">Q", data[pos + 8:pos + 16])[0]
        hdr_len = 16
    elif size == 0:
        size = end - pos
    if size < hdr_len or pos + size > end:
        return None
    return (btype, pos + hdr_len, pos + size)


def _parse_avif_ispe_size(data):
    n = len(data)
    if n < 16 or data[4:8] != b"ftyp" or data[8:12] not in (b"avif", b"avis", b"mif1", b"msf1"):
        return None
    pos = 0
    meta_start = None
    meta_end = None
    while pos < n:
        box = _read_isobmff_box(data, pos, n)
        if box is None:
            return None
        btype, c_start, c_end = box
        if btype == b"meta":
            meta_start = c_start + 4
            meta_end = c_end
            break
        pos = c_end
    if meta_start is None or meta_start > meta_end:
        return None
    pitm_id = None
    ipco_bounds = None
    ipma_bounds = []
    pos = meta_start
    while pos < meta_end:
        box = _read_isobmff_box(data, pos, meta_end)
        if box is None:
            return None
        btype, c_start, c_end = box
        if btype == b"pitm" and c_start + 6 <= c_end:
            ver = _byte_at(data, c_start)
            if ver == 0:
                pitm_id = struct.unpack(">H", data[c_start + 4:c_start + 6])[0]
            elif c_start + 8 <= c_end:
                pitm_id = struct.unpack(">I", data[c_start + 4:c_start + 8])[0]
        elif btype == b"iprp":
            p2 = c_start
            while p2 < c_end:
                box2 = _read_isobmff_box(data, p2, c_end)
                if box2 is None:
                    return None
                t2, s2, e2 = box2
                if t2 == b"ipco":
                    ipco_bounds = (s2, e2)
                elif t2 == b"ipma":
                    ipma_bounds.append((s2, e2))
                p2 = e2
        pos = c_end
    if ipco_bounds is None:
        return None
    ispe_by_idx = {}
    transform_indices = set()
    p3, e3 = ipco_bounds
    prop_idx = 0
    while p3 < e3:
        box3 = _read_isobmff_box(data, p3, e3)
        if box3 is None:
            return None
        t3, s3, next_p3 = box3
        prop_idx += 1
        if t3 == b"ispe" and s3 + 12 <= next_p3:
            w, h = struct.unpack(">II", data[s3 + 4:s3 + 12])
            if w > 0 and h > 0:
                ispe_by_idx[prop_idx] = (w, h)
        elif t3 in (b"irot", b"imir", b"clap"):
            transform_indices.add(prop_idx)
        p3 = next_p3
    if not ispe_by_idx:
        return None
    if pitm_id is not None and ipma_bounds:
        primary_props = []
        for m_start, m_end in ipma_bounds:
            if m_start + 8 > m_end:
                continue
            ver = _byte_at(data, m_start)
            flags = (_byte_at(data, m_start + 1) << 16) | (_byte_at(data, m_start + 2) << 8) | _byte_at(data, m_start + 3)
            entry_count = struct.unpack(">I", data[m_start + 4:m_start + 8])[0]
            mp = m_start + 8
            for _ in range(entry_count):
                if ver < 1:
                    if mp + 3 > m_end:
                        break
                    item_id = struct.unpack(">H", data[mp:mp + 2])[0]
                    mp += 2
                else:
                    if mp + 5 > m_end:
                        break
                    item_id = struct.unpack(">I", data[mp:mp + 4])[0]
                    mp += 4
                assoc_count = _byte_at(data, mp)
                mp += 1
                for _ in range(assoc_count):
                    if flags & 1:
                        if mp + 2 > m_end:
                            break
                        pidx = struct.unpack(">H", data[mp:mp + 2])[0] & 0x7FFF
                        mp += 2
                    else:
                        if mp + 1 > m_end:
                            break
                        pidx = _byte_at(data, mp) & 0x7F
                        mp += 1
                    if item_id == pitm_id:
                        primary_props.append(pidx)
        if primary_props:
            for pidx in primary_props:
                if pidx in transform_indices:
                    return None
            for pidx in primary_props:
                if pidx in ispe_by_idx:
                    return ispe_by_idx[pidx]
            return None
    if transform_indices:
        return None
    unique_sizes = set(ispe_by_idx.values())
    if len(unique_sizes) == 1:
        return next(iter(unique_sizes))
    return None


def _parse_image_header_size(data):
    """Parse (width, height) from image container headers without decoding pixels."""
    if not data:
        return None
    if isinstance(data, bytearray):
        data = bytes(data)
    n = len(data)
    # PNG: signature + IHDR
    if n >= 24 and data[:8] == b"\x89PNG\r\n\x1a\n" and data[12:16] == b"IHDR":
        w, h = struct.unpack(">II", data[16:24])
        return (w, h) if w > 0 and h > 0 else None
    # GIF87a / GIF89a
    if n >= 10 and data[:6] in (b"GIF87a", b"GIF89a"):
        w, h = struct.unpack("<HH", data[6:10])
        return (w, h) if w > 0 and h > 0 else None
    # BMP
    if n >= 26 and data[:2] == b"BM":
        dib_size = struct.unpack("<I", data[14:18])[0]
        if dib_size >= 40:
            w, h = struct.unpack("<ii", data[18:26])
            return (w, abs(h)) if w > 0 and h != 0 else None
        if dib_size == 12:
            w, h = struct.unpack("<HH", data[18:22])
            return (w, h) if w > 0 and h > 0 else None
        return None
    # WebP (VP8X / VP8L / VP8 )
    if n >= 30 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        tag = data[12:16]
        if tag == b"VP8X":
            flags = _byte_at(data, 20)
            if flags & 0x08:  # EXIF metadata present: fall back to decoder
                return None
            w = 1 + (_byte_at(data, 24) | (_byte_at(data, 25) << 8) | (_byte_at(data, 26) << 16))
            h = 1 + (_byte_at(data, 27) | (_byte_at(data, 28) << 8) | (_byte_at(data, 29) << 16))
            return (w, h) if w > 0 and h > 0 else None
        if tag == b"VP8L" and _byte_at(data, 20) == 0x2F:
            bits = struct.unpack("<I", data[21:25])[0]
            w = (bits & 0x3FFF) + 1
            h = ((bits >> 14) & 0x3FFF) + 1
            return (w, h) if w > 0 and h > 0 else None
        if tag == b"VP8 " and data[23:26] == b"\x9d\x01\x2a":
            w, h = struct.unpack("<HH", data[26:30])
            w &= 0x3FFF
            h &= 0x3FFF
            return (w, h) if w > 0 and h > 0 else None
        return None
    # JPEG
    if n >= 4 and data[:2] == b"\xff\xd8":
        pos = 2
        while pos + 2 <= n:
            if _byte_at(data, pos) != 0xFF:
                return None
            while pos < n and _byte_at(data, pos) == 0xFF:
                pos += 1
            if pos >= n:
                return None
            marker = _byte_at(data, pos)
            pos += 1
            if marker == 0xD9 or marker == 0xDA:  # EOI / SOS
                return None
            if marker == 0x01 or (0xD0 <= marker <= 0xD8):
                continue
            if pos + 2 > n:
                return None
            seg_len = struct.unpack(">H", data[pos:pos + 2])[0]
            if seg_len < 2:
                return None
            if marker in (0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF):
                if pos + 7 > n:
                    return None
                h, w = struct.unpack(">HH", data[pos + 3:pos + 7])
                return (w, h) if w > 0 and h > 0 else None
            pos += seg_len
        return None
    # AVIF / HEIF (ISO BMFF)
    if n >= 16 and data[4:8] == b"ftyp":
        return _parse_avif_ispe_size(data)
    return None


class _RetromUnsupportedVideo(object):
    def __init__(self, filename):
        self.name = filename
        self.filename = filename

    def close(self):
        pass


class _RetromDerivedVideo(object):
    def __init__(self, filename, key, url):
        self.name = filename
        self.filename = filename
        self.key = key
        self.url = url

    def close(self):
        pass


def _normalize_derived_video_key(raw):
    if IS_PY3 and isinstance(raw, bytes):
        text = raw.decode("utf-8", "replace")
    elif not IS_PY3 and isinstance(raw, str):
        text = raw.decode("utf-8", "replace")
    else:
        text = raw
    text = text.replace("\\", "/").lstrip("/")
    return unicodedata.normalize("NFC", _TEXT_TYPE(text)).lower()


def _match_derived_video_key(filename, keys):
    if not keys:
        return None
    norm = _normalize_derived_video_key(filename)
    if not norm:
        return None
    if not norm.startswith("audio/"):
        audio_cand = "audio/" + norm
        if audio_cand in keys:
            return audio_cand
    if norm in keys:
        return norm
    if norm.startswith("game/") and norm[5:] in keys:
        return norm[5:]
    return None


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
        if not IS_PY3 and _startup_yield_active[0]:
            import __builtin__ as _bi
            orig_import = _bi.__import__
            imp_count = [0]

            def _yielding_import(*args, **kwargs):
                c = imp_count[0] + 1
                imp_count[0] = c
                if (c & 3) == 0:
                    _maybe_startup_yield()
                return orig_import(*args, **kwargs)

            _bi.__import__ = _yielding_import
            try:
                _orig_import_all()
            finally:
                _bi.__import__ = orig_import
        else:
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
