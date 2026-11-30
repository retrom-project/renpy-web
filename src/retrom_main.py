# -*- coding: utf-8 -*-
# Retrom Ren'Py Web Bootstrap (Python 2.7 and Python 3.12 compatible)
from __future__ import print_function, division, absolute_import
import sys
import os
import io
import json
import errno
import atexit
import unicodedata

IS_PY3 = sys.version_info[0] >= 3

try:
    import emscripten
except ImportError:
    emscripten = None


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
    while req_id > 0:
        st = _js_int("window.__retromFetchStatus(%d)" % req_id)
        if st == 1:
            break
        if st < 0:
            err = _js_str("window.__retromFetchError(%d)" % req_id)
            raise IOError("Range fetch failed for %s: %s" % (relpath, err))
        emscripten.sleep(1)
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
                    file_header = f.read(peek)
                    for header, handler in handlers:
                        if not file_header.startswith(header):
                            continue
                        f.seek(0, 0)
                        index = handler.read_index(f)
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
                        file_header = f.read(max_header_length)
                        for handler in loader.archive_handlers:
                            handled = False
                            for header in handler.get_supported_headers():
                                if file_header.startswith(header):
                                    f.seek(0, 0)
                                    index = handler.read_index(f)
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
        if dir is not None and os.path.abspath(dir).rstrip("/") == "/game":
            for ext in [compiled] + list(source_extensions):
                rel = _resolve_game_rel(fn + ext)
                if rel is not None and rel not in _materialized:
                    _materialize(rel)
        return orig_load_appropriate(self, compiled, source_extensions, dir, fn, initcode)

    rpy_script.Script.load_appropriate_file = _retrom_load_appropriate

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
        while _media_bytes[0] > _MEDIA_MAX_BYTES and len(_media_cache) > 2:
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

    try:
        import renpy.audio.audio as rpy_audio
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


def main():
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
