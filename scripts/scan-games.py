#!/usr/bin/env python3
"""Static compatibility scanner for Ren'Py game archives/directories.

Audits Ren'Py packages for known desktop-to-web compatibility patterns handled
by renpy-web (or upstream blockers), including:
  - Custom-magic or swapped (dlen, offset) RPA-3.0 archives
  - Non-canonical config.save_directory (None, backslashes, colons, traversal)
  - Bundled videos (.webm/.mp4/.mkv/.ogv/etc.) inside game/ or .rpa archives
  - Loose .rpy + .rpyc pairs with legacy MD5 digest differences
  - config.keymap[...].remove(...) calls (cross-version default keymap drift)
  - threading.Timer / threading imports & renpy.invoke_in_thread calls
  - Native DLL/Steam DRM indicators
"""

import hashlib
import json
import os
import pickle
import re
import struct
import sys
import zipfile
import zlib

VIDEO_EXTS = (".webm", ".mp4", ".m4v", ".ogv", ".mkv", ".mpg", ".mpeg", ".avi", ".mov", ".wmv", ".flv")
UNSUPPORTED_CONTAINER_EXTS = (".mpg", ".mpeg", ".m2v", ".m1v", ".vob", ".avi", ".wmv", ".asf", ".flv")
RPYC_MAGIC_86 = b"_2026-08-05"

RE_KEYMAP_REMOVE = re.compile(rb"keymap\[[^\]]+\]\.remove")
RE_THREADING_TIMER = re.compile(rb"(?:from\s+threading\s+import[^\n]*\bTimer\b|threading\.Timer\b)")
RE_INVOKE_THREAD = re.compile(rb"invoke_in_thread")
RE_SAVE_DIR_ASSIGN = re.compile(rb"save_directory\s*=\s*([^\r\n#]+)")
RE_MOVIE_CALL = re.compile(rb"(?:Movie\(|movie_cutscene|movie_start)")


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


def _extract_rpyc_slot1(data):
    if not data.startswith(b"RENPY RPC2"):
        return b""
    pos = 10
    while pos + 12 <= len(data):
        slot, start, length = struct.unpack("<III", data[pos:pos + 12])
        pos += 12
        if slot == 0:
            break
        if slot == 1:
            try:
                return zlib.decompress(data[start:start + length])
            except Exception:
                return b""
    return b""


def _extract_save_dir_from_bytes(blob, is_rpyc):
    if not is_rpyc:
        m = RE_SAVE_DIR_ASSIGN.search(blob)
        if m:
            return m.group(1).strip().decode("utf-8", "replace")
        return None
    # Locate save_directory assignment context in unpickled AST stream
    idx = blob.find(b"save_directory")
    if idx < 0:
        return None
    window = blob[max(0, idx - 180):min(len(blob), idx + 180)]
    for m in re.finditer(rb'("[^"\x00-\x1f]{1,120}"|\'[^\'\x00-\x1f]{1,120}\'|(?<![A-Za-z0-9_])None(?![A-Za-z0-9_]))', window):
        token = m.group(1).decode("utf-8", "replace")
        if token in ('"store.config"', '"save_directory"', '"gui/window_icon.png"'):
            continue
        return token
    return None


def _is_noncanonical_save_dir(val):
    if val is None:
        return False
    if val == "None":
        return True
    stripped = val.strip("\"'")
    if not stripped or "\\" in stripped or ":" in stripped or ".." in stripped or stripped.startswith("/"):
        return True
    return False


def scan_zip(zip_path):
    report = {
        "file": os.path.basename(zip_path),
        "rpa_count": 0,
        "swapped_rpa": [],
        "custom_magic_rpa": [],
        "bundled_videos": [],
        "unsupported_container_videos": [],
        "loose_rpy_rpyc_pairs": 0,
        "legacy_lf_rpyc_mismatches": 0,
        "save_directory": None,
        "noncanonical_save_directory": False,
        "keymap_remove_files": [],
        "threading_timer_files": [],
        "invoke_in_thread_files": [],
        "movie_call_files": [],
        "has_steam_appid": False,
        "has_live2d_dll": False,
    }

    with zipfile.ZipFile(zip_path, "r") as zf:
        names = zf.namelist()
        name_set = set(names)

        for n in names:
            nl = n.lower()
            if nl.endswith("steam_appid.txt"):
                report["has_steam_appid"] = True
            if "live2dcubismcore" in nl:
                report["has_live2d_dll"] = True
            if not nl.startswith("game/"):
                continue

            if nl.endswith(VIDEO_EXTS):
                report["bundled_videos"].append(n)
                if nl.endswith(UNSUPPORTED_CONTAINER_EXTS):
                    report["unsupported_container_videos"].append(n)

            # Detect disguised custom-magic RPA archives (.blend / .dll under game/)
            if nl.endswith((".blend", ".dll")) and zf.getinfo(n).file_size > 1024 * 1024:
                with zf.open(n) as f:
                    hdr = f.read(40)
                if re.match(rb"^.{8}[0-9a-fA-F]{16} [0-9a-fA-F]{8}\r?\n", hdr):
                    report["custom_magic_rpa"].append({"path": n, "magic": hdr[:8].decode("latin1", "replace")})
                    try:
                        nl_idx = hdr.index(b"\n")
                        hdr_str = hdr[:nl_idx].decode("ascii", "ignore").strip()
                        idx_off = int(hdr_str[8:24], 16)
                        with zf.open(n) as f2:
                            f2.seek(idx_off)
                            idx = pickle.loads(zlib.decompress(f2.read()), encoding="latin1")
                        for k in idx.keys():
                            kl = k.lower()
                            if kl.endswith(VIDEO_EXTS):
                                label = "%s:%s" % (n, k)
                                report["bundled_videos"].append(label)
                                if kl.endswith(UNSUPPORTED_CONTAINER_EXTS):
                                    report["unsupported_container_videos"].append(label)
                    except Exception:
                        pass

            # Check loose .rpy + .rpyc pairs
            if nl.endswith(".rpy") and (n + "c") in name_set:
                report["loose_rpy_rpyc_pairs"] += 1
                raw = zf.read(n)
                rpyc_tail = zf.read(n + "c")[-16:]
                md5_raw = hashlib.md5(raw).digest()
                md5_86 = hashlib.md5(raw + RPYC_MAGIC_86).digest()
                md5_lf = hashlib.md5(raw.replace(b"\r\n", b"\n").replace(b"\r", b"\n")).digest()
                if rpyc_tail != md5_86 and rpyc_tail in (md5_raw, md5_lf):
                    report["legacy_lf_rpyc_mismatches"] += 1

            # Inspect loose scripts
            if nl.endswith((".rpy", ".rpyc", ".py")) and "/tl/" not in nl:
                raw = zf.read(n)
                is_rpyc = nl.endswith(".rpyc")
                blob = _extract_rpyc_slot1(raw) if is_rpyc else raw
                _scan_script_blob(report, n, blob, is_rpyc)

            # Inspect RPA archives
            if nl.endswith(".rpa"):
                report["rpa_count"] += 1
                with zf.open(n) as f:
                    hdr = f.readline()
                    if not hdr.startswith(b"RPA-3.0 "):
                        if not hdr.startswith(b"RPA-2.0 "):
                            report["custom_magic_rpa"].append({"path": n, "magic": hdr[:8].decode("latin1", "replace")})
                        continue
                    parts = hdr.split()
                    idx_off, key = int(parts[1], 16), int(parts[2], 16)
                    f.seek(idx_off)
                    idx = pickle.loads(zlib.decompress(f.read()), encoding="latin1")
                    pairs = [(t[0] ^ key, t[1] ^ key) for v in idx.values() for t in v if len(t) >= 2]
                    std_ok = _rpa_intervals_valid(pairs, idx_off)
                    swp_ok = _rpa_intervals_valid([(b, a) for a, b in pairs], idx_off)
                    swapped = (not std_ok) and swp_ok
                    if swapped:
                        report["swapped_rpa"].append(n)
                    for k, v in idx.items():
                        kl = k.lower()
                        if kl.endswith(VIDEO_EXTS):
                            label = "%s:%s" % (n, k)
                            report["bundled_videos"].append(label)
                            if kl.endswith(UNSUPPORTED_CONTAINER_EXTS):
                                report["unsupported_container_videos"].append(label)
                        if not kl.endswith((".rpy", ".rpyc", ".py")) or kl.startswith("tl/"):
                            continue
                        chunks = []
                        for t in v:
                            a, b = t[0] ^ key, t[1] ^ key
                            off, dlen = (b, a) if swapped else (a, b)
                            st = t[2] if len(t) > 2 else b""
                            if isinstance(st, str):
                                st = st.encode("latin1")
                            if st:
                                chunks.append(st)
                            f.seek(off)
                            chunks.append(f.read(dlen))
                        raw = b"".join(chunks)
                        is_rpyc = kl.endswith(".rpyc")
                        blob = _extract_rpyc_slot1(raw) if is_rpyc else raw
                        _scan_script_blob(report, "%s:%s" % (n, k), blob, is_rpyc)

    report["bundled_videos"] = sorted(report["bundled_videos"])
    report["unsupported_container_videos"] = sorted(report["unsupported_container_videos"])
    report["keymap_remove_files"] = sorted(set(report["keymap_remove_files"]))
    report["threading_timer_files"] = sorted(set(report["threading_timer_files"]))
    report["invoke_in_thread_files"] = sorted(set(report["invoke_in_thread_files"]))
    report["movie_call_files"] = sorted(set(report["movie_call_files"]))
    return report


def _scan_script_blob(report, label, blob, is_rpyc):
    if not blob:
        return
    if RE_KEYMAP_REMOVE.search(blob):
        report["keymap_remove_files"].append(label)
    if RE_THREADING_TIMER.search(blob):
        report["threading_timer_files"].append(label)
    if RE_INVOKE_THREAD.search(blob):
        report["invoke_in_thread_files"].append(label)
    if RE_MOVIE_CALL.search(blob):
        report["movie_call_files"].append(label)
    if "options.rpy" in label.lower() and report["save_directory"] is None:
        sd = _extract_save_dir_from_bytes(blob, is_rpyc)
        if sd is not None:
            report["save_directory"] = sd
            report["noncanonical_save_directory"] = _is_noncanonical_save_dir(sd)


def main(argv):
    if len(argv) < 2:
        print("Usage: scan-games.py [--json] <zip-or-dir> [...]", file=sys.stderr)
        return 2
    as_json = False
    targets = []
    for arg in argv[1:]:
        if arg == "--json":
            as_json = True
        elif os.path.isdir(arg):
            for fn in sorted(os.listdir(arg)):
                if fn.lower().endswith(".zip"):
                    targets.append(os.path.join(arg, fn))
        else:
            targets.append(arg)

    results = [scan_zip(p) for p in targets]
    if as_json:
        print(json.dumps(results, ensure_ascii=False, indent=2))
    else:
        for r in results:
            flags = []
            if r["swapped_rpa"]:
                flags.append("swapped_rpa=%d" % len(r["swapped_rpa"]))
            if r["custom_magic_rpa"]:
                flags.append("custom_magic=%s" % ",".join(sorted(set(x["magic"].strip() for x in r["custom_magic_rpa"]))))
            if r["noncanonical_save_directory"]:
                flags.append("save_dir=%s" % r["save_directory"])
            if r["bundled_videos"]:
                flags.append("videos=%d" % len(r["bundled_videos"]))
            if r["unsupported_container_videos"]:
                flags.append("unsupported_videos=%d" % len(r["unsupported_container_videos"]))
            if r["legacy_lf_rpyc_mismatches"]:
                flags.append("legacy_rpyc=%d/%d" % (r["legacy_lf_rpyc_mismatches"], r["loose_rpy_rpyc_pairs"]))
            if r["keymap_remove_files"]:
                flags.append("keymap_remove=%d" % len(r["keymap_remove_files"]))
            if r["threading_timer_files"]:
                flags.append("threading.Timer")
            if r["invoke_in_thread_files"]:
                flags.append("invoke_in_thread")
            if r["has_steam_appid"]:
                flags.append("steam_appid")
            if r["has_live2d_dll"]:
                flags.append("live2d_dll")
            print("%s: %s" % (r["file"], ", ".join(flags) if flags else "clean"))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
