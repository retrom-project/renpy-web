#!/usr/bin/env python3
"""Static compatibility scanner for Ren'Py game archives/directories.

Audits Ren'Py packages for known desktop-to-web compatibility patterns handled
by renpy-web (or upstream blockers), including:
  - Custom-magic or swapped (dlen, offset) RPA-3.0 archives
  - Non-canonical config.save_directory (None, backslashes, colons, traversal)
  - Bundled videos (.webm/.mp4/.mkv/.ogv/etc.) inside game/ or .rpa archives
  - Image/video filenames with non-numeric '@' modifiers (e.g. legacy @2x~ipad icons)
  - Loose .rpy + .rpyc pairs with legacy MD5 digest differences
  - config.keymap[...].remove(...) calls (cross-version default keymap drift)
  - threading.Timer / threading imports & renpy.invoke_in_thread calls
  - Bundled fonts (SFNT cmap GB2312 L1+L2 + punctuation coverage) and image fonts (BMFont/SFont/MudgeFont)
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
IMAGE_EXTS = (".png", ".jpg", ".jpeg", ".webp", ".avif", ".gif", ".bmp", ".svg", ".tga")
UNSUPPORTED_CONTAINER_EXTS = (".mpg", ".mpeg", ".m2v", ".m1v", ".vob", ".avi", ".wmv", ".asf", ".flv")
FONT_EXTS = (".ttf", ".otf", ".ttc", ".woff2")
IMAGE_FONT_EXTS = (".fnt",)
RPYC_MAGIC_86 = b"_2026-08-05"

RE_KEYMAP_REMOVE = re.compile(rb"keymap\[[^\]]+\]\.remove")
RE_THREADING_TIMER = re.compile(rb"(?:from\s+threading\s+import[^\n]*\bTimer\b|threading\.Timer\b)")
RE_INVOKE_THREAD = re.compile(rb"invoke_in_thread")
RE_SAVE_DIR_ASSIGN = re.compile(rb"save_directory\s*=\s*([^\r\n#]+)")
RE_MOVIE_CALL = re.compile(rb"(?:Movie\(|movie_cutscene|movie_start)")
RE_IMAGE_FONT_REG = re.compile(rb"register_(?:bmfont|sfont|mudgefont)\s*\(")
RE_CTYPES_IMPORT = re.compile(
    rb"(?:^|[\r\n;])\s*(?:import\s+ctypes\b|from\s+ctypes(?:\.\w+)?\s+import\b)"
    rb"|\bctypes\.(?:CDLL|WinDLL|OleDLL|PyDLL|windll|cdll|oledll|pydll|CFUNCTYPE|WINFUNCTYPE)\b"
)

_SFNT_MAGICS = (b"\x00\x01\x00\x00", b"OTTO", b"true", b"typ1")
_GB2312_CACHE = None
_SC_PUNCT_CHARS = (("\u00b7", 0x00B7), ("\u266a", 0x266A))


def gb2312_l1_l2_codepoints():
    """Return sorted list of all 6,763 GB2312 Level-1 + Level-2 hanzi codepoints."""
    global _GB2312_CACHE
    if _GB2312_CACHE is not None:
        return _GB2312_CACHE
    cps = []
    for row in range(16, 88):
        for col in range(1, 95):
            raw = bytes([0xA0 + row, 0xA0 + col])
            try:
                ch = raw.decode("gb2312")
            except UnicodeDecodeError:
                continue
            if len(ch) == 1:
                cps.append(ord(ch))
    _GB2312_CACHE = tuple(cps)
    return _GB2312_CACHE


def extract_sfnt_codepoints(data, face_index=0):
    """Extract mapped Unicode codepoints from a TTF/OTF/TTC binary (cmap format 4 & 12)."""
    if not data or len(data) < 12:
        return None
    sfnt_off = 0
    magic = data[:4]
    if magic == b"ttcf":
        num_fonts = struct.unpack_from(">I", data, 8)[0]
        if face_index < 0 or face_index >= num_fonts or 12 + (face_index + 1) * 4 > len(data):
            return None
        sfnt_off = struct.unpack_from(">I", data, 12 + face_index * 4)[0]
        if sfnt_off + 12 > len(data):
            return None
        magic = data[sfnt_off:sfnt_off + 4]
    if magic not in _SFNT_MAGICS:
        return None
    num_tables = struct.unpack_from(">H", data, sfnt_off + 4)[0]
    cmap_off = cmap_len = None
    pos = sfnt_off + 12
    for _ in range(num_tables):
        if pos + 16 > len(data):
            break
        if data[pos:pos + 4] == b"cmap":
            cmap_off, cmap_len = struct.unpack_from(">II", data, pos + 8)
            break
        pos += 16
    if cmap_off is None or cmap_len < 4 or cmap_off + 4 > len(data):
        return None
    cmap_end = min(len(data), cmap_off + cmap_len)
    cmap_buf = data[cmap_off:cmap_end]
    _ver, num_sub = struct.unpack_from(">HH", cmap_buf, 0)
    max_sub = (len(cmap_buf) - 4) // 8
    num_sub = min(num_sub, max_sub)
    best_fmt12 = None
    best_fmt12_rank = -1
    best_fmt4 = None
    best_fmt4_rank = -1
    fmt12_prios = {(3, 10): 3, (0, 4): 2, (0, 6): 1}
    fmt4_prios = {(3, 1): 6, (0, 3): 5, (0, 4): 4, (0, 2): 3, (0, 1): 2, (0, 0): 1}
    for idx in range(num_sub):
        pid, eid, rel_off = struct.unpack_from(">HHI", cmap_buf, 4 + idx * 8)
        if rel_off + 2 > len(cmap_buf):
            continue
        fmt = struct.unpack_from(">H", cmap_buf, rel_off)[0]
        if fmt == 12:
            rank = fmt12_prios.get((pid, eid), 0)
            if rank > best_fmt12_rank and rel_off + 16 <= len(cmap_buf):
                ng = struct.unpack_from(">I", cmap_buf, rel_off + 12)[0]
                if ng > 0:
                    best_fmt12 = (rel_off, ng)
                    best_fmt12_rank = rank
        elif fmt == 4:
            rank = fmt4_prios.get((pid, eid), 0)
            if rank > best_fmt4_rank and rel_off + 14 <= len(cmap_buf):
                sc2 = struct.unpack_from(">H", cmap_buf, rel_off + 6)[0]
                if sc2 >= 2:
                    best_fmt4 = (rel_off, sc2 // 2)
                    best_fmt4_rank = rank
    cps = set()
    if best_fmt12 is not None:
        sub_off, ng = best_fmt12
        base = sub_off + 16
        ng = min(ng, (len(cmap_buf) - base) // 12)
        for i in range(ng):
            sc, ec, sg = struct.unpack_from(">III", cmap_buf, base + i * 12)
            if sc <= ec <= 0x10FFFF:
                for cp in range(sc, ec + 1):
                    if sg + (cp - sc) != 0:
                        cps.add(cp)
        return cps
    if best_fmt4 is not None:
        sub_off, seg_count = best_fmt4
        sc2 = seg_count * 2
        ec_off = sub_off + 14
        sc_off = ec_off + sc2 + 2
        id_off = sc_off + sc2
        ro_off = id_off + sc2
        if ro_off + sc2 <= len(cmap_buf):
            for i in range(seg_count):
                ec = struct.unpack_from(">H", cmap_buf, ec_off + i * 2)[0]
                sc = struct.unpack_from(">H", cmap_buf, sc_off + i * 2)[0]
                if sc == 0xFFFF and ec == 0xFFFF:
                    continue
                delta = struct.unpack_from(">h", cmap_buf, id_off + i * 2)[0]
                ro_pos = ro_off + i * 2
                ro = struct.unpack_from(">H", cmap_buf, ro_pos)[0]
                for cp in range(sc, ec + 1):
                    if ro == 0:
                        gid = (cp + delta) & 0xFFFF
                    else:
                        gpos = ro_pos + ro + (cp - sc) * 2
                        if gpos + 2 > len(cmap_buf):
                            gid = 0
                        else:
                            rg = struct.unpack_from(">H", cmap_buf, gpos)[0]
                            gid = ((rg + delta) & 0xFFFF) if rg != 0 else 0
                    if gid != 0:
                        cps.add(cp)
        return cps
    return None


def audit_font_bytes(label, data):
    """Audit a font binary's format and GB2312 L1+L2 + SC punctuation coverage."""
    if not data or len(data) < 4:
        return {"path": label, "format": "unknown", "sc_full": False, "gb2312_missing": None, "missing_punct": []}
    magic = data[:4]
    if magic == b"wOF2":
        return {"path": label, "format": "woff2", "sc_full": None, "gb2312_missing": None, "missing_punct": []}
    fmt_map = {b"\x00\x01\x00\x00": "ttf", b"OTTO": "otf", b"ttcf": "ttc", b"true": "ttf", b"typ1": "otf"}
    fmt = fmt_map.get(magic, "unknown")
    cps = extract_sfnt_codepoints(data)
    if cps is None:
        return {"path": label, "format": fmt, "sc_full": False, "gb2312_missing": None, "missing_punct": []}
    gb_cps = gb2312_l1_l2_codepoints()
    gb_missing = sum(1 for cp in gb_cps if cp not in cps)
    missing_punct = [ch for ch, cp in _SC_PUNCT_CHARS if cp not in cps]
    return {
        "path": label,
        "format": fmt,
        "sc_full": (gb_missing == 0 and not missing_punct),
        "gb2312_missing": gb_missing,
        "missing_punct": missing_punct,
    }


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


def _has_non_numeric_at_modifier(relpath):
    """Return True if a media path contains '@' with any non-numeric modifier token (Ren'Py 7/8 im.py/video.py)."""
    if "@" not in relpath:
        return False
    base = relpath.rpartition(".")[0]
    extras = base.rpartition("@")[2].partition("/")[0].split(",")
    for token in extras:
        try:
            float(token)
        except Exception:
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
        "non_numeric_at_media": [],
        "bundled_fonts": [],
        "image_font_files": [],
        "image_font_registrations": [],
        "loose_rpy_rpyc_pairs": 0,
        "legacy_lf_rpyc_mismatches": 0,
        "save_directory": None,
        "noncanonical_save_directory": False,
        "keymap_remove_files": [],
        "threading_timer_files": [],
        "invoke_in_thread_files": [],
        "movie_call_files": [],
        "ctypes_import_files": [],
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
            if nl.endswith(IMAGE_EXTS) or nl.endswith(VIDEO_EXTS):
                if _has_non_numeric_at_modifier(n[5:]):
                    report["non_numeric_at_media"].append(n)

            if nl.endswith(FONT_EXTS):
                report["bundled_fonts"].append(audit_font_bytes(n, zf.read(n)))
            elif nl.endswith(IMAGE_FONT_EXTS):
                report["image_font_files"].append(n)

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
                            if (kl.endswith(IMAGE_EXTS) or kl.endswith(VIDEO_EXTS)) and _has_non_numeric_at_modifier(k):
                                report["non_numeric_at_media"].append("%s:%s" % (n, k))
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
                        if (kl.endswith(IMAGE_EXTS) or kl.endswith(VIDEO_EXTS)) and _has_non_numeric_at_modifier(k):
                            report["non_numeric_at_media"].append("%s:%s" % (n, k))
                        if kl.endswith(IMAGE_FONT_EXTS):
                            report["image_font_files"].append("%s:%s" % (n, k))
                            continue
                        is_font = kl.endswith(FONT_EXTS)
                        is_script = kl.endswith((".rpy", ".rpyc", ".py")) and not kl.startswith("tl/")
                        if not is_font and not is_script:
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
                        if is_font:
                            report["bundled_fonts"].append(audit_font_bytes("%s:%s" % (n, k), raw))
                            continue
                        is_rpyc = kl.endswith(".rpyc")
                        blob = _extract_rpyc_slot1(raw) if is_rpyc else raw
                        _scan_script_blob(report, "%s:%s" % (n, k), blob, is_rpyc)

    report["bundled_videos"] = sorted(report["bundled_videos"])
    report["unsupported_container_videos"] = sorted(report["unsupported_container_videos"])
    report["non_numeric_at_media"] = sorted(set(report["non_numeric_at_media"]))
    report["bundled_fonts"] = sorted(report["bundled_fonts"], key=lambda x: x["path"])
    report["image_font_files"] = sorted(set(report["image_font_files"]))
    report["image_font_registrations"] = sorted(set(report["image_font_registrations"]))
    report["keymap_remove_files"] = sorted(set(report["keymap_remove_files"]))
    report["threading_timer_files"] = sorted(set(report["threading_timer_files"]))
    report["invoke_in_thread_files"] = sorted(set(report["invoke_in_thread_files"]))
    report["movie_call_files"] = sorted(set(report["movie_call_files"]))
    report["ctypes_import_files"] = sorted(set(report["ctypes_import_files"]))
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
    if RE_IMAGE_FONT_REG.search(blob):
        report["image_font_registrations"].append(label)
    if RE_CTYPES_IMPORT.search(blob):
        report["ctypes_import_files"].append(label)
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
            if r["non_numeric_at_media"]:
                flags.append("non_numeric_at_media=%d" % len(r["non_numeric_at_media"]))
            if r["bundled_fonts"]:
                sc_full = sum(1 for x in r["bundled_fonts"] if x["sc_full"] is True)
                sc_non = sum(1 for x in r["bundled_fonts"] if x["sc_full"] is False)
                flags.append("fonts=%d(sc_full=%d,non_sc=%d)" % (len(r["bundled_fonts"]), sc_full, sc_non))
            if r["image_font_files"] or r["image_font_registrations"]:
                flags.append("image_fonts=%d/%d" % (len(r["image_font_files"]), len(r["image_font_registrations"])))
            if r["legacy_lf_rpyc_mismatches"]:
                flags.append("legacy_rpyc=%d/%d" % (r["legacy_lf_rpyc_mismatches"], r["loose_rpy_rpyc_pairs"]))
            if r["keymap_remove_files"]:
                flags.append("keymap_remove=%d" % len(r["keymap_remove_files"]))
            if r["threading_timer_files"]:
                flags.append("threading.Timer")
            if r["invoke_in_thread_files"]:
                flags.append("invoke_in_thread")
            if r["ctypes_import_files"]:
                flags.append("ctypes=%d" % len(r["ctypes_import_files"]))
            if r["has_steam_appid"]:
                flags.append("steam_appid")
            if r["has_live2d_dll"]:
                flags.append("live2d_dll")
            print("%s: %s" % (r["file"], ", ".join(flags) if flags else "clean"))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
