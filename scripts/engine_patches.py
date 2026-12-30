#!/usr/bin/env python3
"""Deterministic compatibility patches applied to upstream Ren'Py 7/8 engine zips."""


def _replace_once(text, old, new, label):
    count = text.count(old)
    if count != 1:
        raise RuntimeError(
            "Expected exactly 1 match for %s, found %d" % (label, count)
        )
    return text.replace(old, new, 1)


def patch_audio_js(text, is_renpy8):
    # 1. Inject small video MIME & error-recovery helpers right after renpyAudio = ...;
    helpers = """
let _retromVideoMime = (file, name) => {
    const candidate = String(name || file || '').replace(/^<[^>]*>/, '').toLowerCase();
    if (candidate.endsWith('.webm')) return 'video/webm';
    if (candidate.endsWith('.mp4') || candidate.endsWith('.m4v')) return 'video/mp4';
    if (candidate.endsWith('.ogv') || candidate.endsWith('.ogg')) return 'video/ogg';
    return '';
};

let _retromFailedVideos = new Set();

let _retromVideoKey = (file, name) => {
    return String(name || file || '').replace(/^<[^>]*>/, '').toLowerCase();
};

let _retromParkUnsupportedVideo = (c, name, key) => {
    c.is_playing = false;
    c.frame_ready = false;
    if (c.video_el !== null) {
        try {
            c.video_el.pause();
            c.video_el.removeAttribute('src');
            c.video_el.load();
        } catch (e) {
        }
        if (c.media_source) {
            try {
                c.media_source.disconnect();
            } catch (e) {
            }
            c.media_source = null;
        }
        c.video_size = null;
        if (c.video_el.parentElement) {
            c.video_el.parentElement.removeChild(c.video_el);
        }
        c.video_el = null;
    }
    const revokeItem = (q) => {
        if (q && q._blob_url) {
            try {
                URL.revokeObjectURL(q._blob_url);
            } catch (e) {
            }
            q._blob_url = null;
        }
    };
    revokeItem(c.playing);
    revokeItem(c.queued);
    c.playing = {
        name: name || '',
        start: 0,
        started: 0,
        _unsupported: true,
        _video_key: key || '',
        draw_stats: [0, 0, 0, 0],
        file_stats: [0, 0, 0, 0],
    };
    c.queued = null;
};

let _retromHandleVideoError = (c, target_q, err) => {
    const vkey = target_q ? (target_q._video_key || _retromVideoKey(target_q._file, target_q.name)) : '';
    const firstFailure = !vkey || !_retromFailedVideos.has(vkey);
    if (vkey) {
        _retromFailedVideos.add(vkey);
    }
    if (firstFailure) {
        console.warn('Video playback failed, skipping:', target_q && target_q.name, err);
    }
    c.is_playing = false;
    if (c.playing !== null && (target_q == null || c.playing === target_q)) {
        if (c.loop) {
            _retromParkUnsupportedVideo(c, target_q ? target_q.name : (c.playing && c.playing.name), vkey);
            return;
        }
        if (c.queued !== null && vkey && (c.queued._video_key || _retromVideoKey(c.queued._file, c.queued.name)) === vkey) {
            if (c.queued._blob_url) {
                try {
                    URL.revokeObjectURL(c.queued._blob_url);
                } catch (e) {
                }
                c.queued._blob_url = null;
            }
            c.queued = null;
        }
        video_stop(c);
        video_start(c);
    }
};

renpyAudio._retromIsVideoFailed = (name) => {
    const vkey = _retromVideoKey('', name);
    return !!(vkey && _retromFailedVideos.has(vkey));
};

renpyAudio._retromSkipUnsupportedVideo = (channel, name) => {
    const c = get_channel(channel);
    const vkey = _retromVideoKey('', name);
    const firstFailure = !vkey || !_retromFailedVideos.has(vkey);
    if (vkey) {
        _retromFailedVideos.add(vkey);
    }
    if (firstFailure && typeof console !== 'undefined' && console.info) {
        console.info('Skipping browser-unsupported video:', name);
    }
    if (c.loop) {
        _retromParkUnsupportedVideo(c, name, vkey);
    } else {
        c.queued = null;
        video_stop(c);
    }
};
"""
    if is_renpy8:
        text = _replace_once(
            text,
            "renpyAudio = {};",
            "renpyAudio = {};\n" + helpers,
            "audio.js8 init anchor",
        )
    else:
        text = _replace_once(
            text,
            "renpyAudio = { };",
            "renpyAudio = { };\n" + helpers,
            "audio.js7 init anchor",
        )

    # 2. video_start: handle codec/autoplay errors without unhandled rejections or stalls
    if is_renpy8:
        old_vstart = """    c.video_el.src = p.url;
    c.video_el.play().then(() => {
        // TODO?
    }).catch((e) => {
        switch (e.name) {
            case 'NotAllowedError':
                // Autoplay not allowed until user interacts with page unless video is muted
                console.warn('Playing video as muted to prevent autoplay blocking');
                c.video_el.muted = true;
                c.video_el.play().then(() => {
                    // TODO?
                }).catch((e) => {
                    console.warn('Video is NOT playing even when muted', e.name);
                    renpyAudio.videoPlayPrompt(renpyAudio._web_video_prompt, c.video_el);
                });
                break;

            case 'AbortError':
                // Happens when user interacts while video playback is starting
                break;

            default:
                Module.print(`Cannot play ${p.name} ([${e.name}] ${e})`);
                throw e;
        }
    });"""
    else:
        old_vstart = """    c.video_el.src = p.url;
    c.video_el.play().then(() => {
        // TODO?
    }).catch((e) => {
        switch (e.name) {
            case 'NotAllowedError':
                // Autoplay not allowed until user interacts with page unless video is muted
                console.warn('Playing video as muted to prevent autoplay blocking');
                c.video_el.muted = true;
                c.video_el.play().then(() => {
                    // TODO?
                }).catch( (e) => {
                    console.warn('Video is NOT playing even when muted', e.name);
                    renpyAudio.videoPlayPrompt(renpyAudio._web_video_prompt, c.video_el);
                });
                break;

            case 'AbortError':
                // Happens when user interacts while video playback is starting
                break;

            default:
                Module.print(`Cannot play ${p.name} ([${e.name}] ${e})`);
                throw e;
        }
    });"""

    new_vstart = """    const playing_q = p;
    c.video_el.src = p.url;
    c.video_el.play().then(() => {
        // TODO?
    }).catch((e) => {
        if (c.playing !== playing_q) {
            return;
        }
        switch (e.name) {
            case 'NotAllowedError':
                // Autoplay not allowed until user interacts with page unless video is muted
                console.warn('Playing video as muted to prevent autoplay blocking');
                c.video_el.muted = true;
                c.video_el.play().then(() => {
                    // TODO?
                }).catch((e2) => {
                    if (c.playing !== playing_q) {
                        return;
                    }
                    if (e2.name === 'NotAllowedError') {
                        console.warn('Video is NOT playing even when muted', e2.name);
                        renpyAudio.videoPlayPrompt(renpyAudio._web_video_prompt, c.video_el);
                    } else if (e2.name !== 'AbortError') {
                        _retromHandleVideoError(c, playing_q, e2);
                    }
                });
                break;

            case 'AbortError':
                // Happens when user interacts while video playback is starting
                break;

            default:
                _retromHandleVideoError(c, playing_q, e);
                break;
        }
    });"""
    text = _replace_once(text, old_vstart, new_vstart, "audio.js video_start")

    # 3. video_pause in renpy7: guard null p
    if not is_renpy8:
        old_vpause = """let video_pause = (c) => {
    const p = c.playing;
    if (p.started === null) {
        return;
    }"""
        new_vpause = """let video_pause = (c) => {
    const p = c.playing;
    if (p === null) {
        c.paused = true;
        c.video_el?.pause();
        return;
    }
    if (p.started === null) {
        return;
    }"""
        text = _replace_once(text, old_vpause, new_vpause, "audio.js7 video_pause")

    # 4. video_stop: avoid spurious error from src='', revoke blob URLs, guard stats/teardown
    old_vstop = """let video_stop = (c) => {
    if (c.video_el !== null) {
        c.video_el.src = '';
    }

    if (c.playing !== null) {
        const q = c.playing;
        // FIXME Update debug stats for WebGL version
        if (DEBUG_OUT) {
            const period = q.period_stats[1] > 0 ? q.period_stats[0] / q.period_stats[1] : 0;
            const fetch = q.fetch_stats[1] > 0 ? q.fetch_stats[0] / q.fetch_stats[1] : 0;
            const draw = q.draw_stats[1] > 0 ? q.draw_stats[0] / q.draw_stats[1] : 0;
            const blob = q.blob_stats[1] > 0 ? q.blob_stats[0] / q.blob_stats[1] : 0;
            const array = q.array_stats[1] > 0 ? q.array_stats[0] / q.array_stats[1] : 0;
            const file = q.file_stats[1] > 0 ? q.file_stats[0] / q.file_stats[1] : 0;
            console.debug(`period=${period} (${q.period_stats[1]})`,
                `fetch=${fetch} (${q.fetch_stats[1]})`,
                `draw=${draw} (${q.draw_stats[1]})`,
                `blob=${blob} (${q.blob_stats[1]})`,
                `array=${array} (${q.array_stats[1]})`,
                `file=${file} (${q.file_stats[1]})`);
        }

        // Always show FPS in console
        const draw_fps = q.draw_stats[1] > 1 ? q.draw_stats[1] * 1000.0 / (q.draw_stats[3] - q.draw_stats[2]) : 0;
        const file_fps = q.file_stats[1] > 1 ? q.file_stats[1] * 1000.0 / (q.file_stats[3] - q.file_stats[2]) : 0;
        console.debug(`draw_fps=${draw_fps.toFixed(1)}`,
            `renpy_fps=${file_fps.toFixed(1)}`);
    }

    c.playing = c.queued;
    c.queued = null;

    if (c.playing == null && c.video_el !== null) {
        // Channel is not used anymore, release resources
        c.media_source.disconnect();
        c.media_source = null;

        c.video_size = null;

        c.video_el.parentElement.removeChild(c.video_el);
        c.video_el = null;
    }
};"""

    new_vstop = """let video_stop = (c) => {
    if (c.video_el !== null) {
        try {
            c.video_el.pause();
            c.video_el.removeAttribute('src');
            c.video_el.load();
        } catch (e) {
        }
    }

    if (c.playing !== null) {
        const q = c.playing;
        if (q._blob_url) {
            try {
                URL.revokeObjectURL(q._blob_url);
            } catch (e) {
            }
            q._blob_url = null;
        }
        if (q.draw_stats && q.file_stats) {
            // Always show FPS in console
            const draw_fps = q.draw_stats[1] > 1 ? q.draw_stats[1] * 1000.0 / (q.draw_stats[3] - q.draw_stats[2]) : 0;
            const file_fps = q.file_stats[1] > 1 ? q.file_stats[1] * 1000.0 / (q.file_stats[3] - q.file_stats[2]) : 0;
            console.debug(`draw_fps=${draw_fps.toFixed(1)}`,
                `renpy_fps=${file_fps.toFixed(1)}`);
        }
    }

    c.playing = c.queued;
    c.queued = null;

    if (c.playing == null && c.video_el !== null) {
        // Channel is not used anymore, release resources
        if (c.media_source) {
            try {
                c.media_source.disconnect();
            } catch (e) {
            }
            c.media_source = null;
        }

        c.video_size = null;

        if (c.video_el.parentElement) {
            c.video_el.parentElement.removeChild(c.video_el);
        }
        c.video_el = null;
    }
};"""
    text = _replace_once(text, old_vstop, new_vstop, "audio.js video_stop")

    # 5. renpyAudio.queue: support bundled/RPA videos staged in MEMFS via Blob URLs
    old_queue_hdr = """    if (file.startsWith('url:')) {
        const url = new URL(file.slice(4), window.location);
        if (!c.video) {
            throw new Error('URL resources are only supported for videos');
        }"""
    if is_renpy8:
        read_video_bytes = """                if (array !== null && array !== undefined) {
                    vbytes = new Uint8Array(array);
                } else {
                    vbytes = FS.readFile(file);
                }"""
    else:
        read_video_bytes = """                vbytes = FS.readFile(file);"""
    new_queue_hdr = """    if (file.startsWith('url:') || c.video) {
        const _vkey = _retromVideoKey(file, name);
        if (c.video && _vkey && _retromFailedVideos.has(_vkey)) {
            if (c.loop) {
                _retromParkUnsupportedVideo(c, name, _vkey);
            }
            return;
        }
        let url;
        let _blob_url = null;
        if (file.startsWith('url:')) {
            url = new URL(file.slice(4), window.location);
            if (!c.video) {
                throw new Error('URL resources are only supported for videos');
            }
        } else {
            let vbytes;
            try {
""" + read_video_bytes + """
            } catch (e) {
                console.warn('Cannot read staged video file:', file, e);
                return;
            }
            const mime = _retromVideoMime(file, name);
            _blob_url = URL.createObjectURL(new Blob([vbytes], mime ? { type: mime } : undefined));
            url = _blob_url;
        }"""
    text = _replace_once(text, old_queue_hdr, new_queue_hdr, "audio.js queue url/video branch")

    # Attach _blob_url, _video_key, _file to video q object
    if is_renpy8:
        text = _replace_once(
            text,
            "            url: url,\n            name: name,",
            "            url: url,\n            _blob_url: _blob_url,\n            _video_key: _vkey,\n            _file: file,\n            name: name,",
            "audio.js8 video q _blob_url",
        )
        text = _replace_once(
            text,
            """            c.video_el.addEventListener('error', function (e) {

            });""",
            """            c.video_el.addEventListener('error', function (e) {
                if (!c.video_el || !c.video_el.getAttribute('src') || c.playing === null) {
                    return;
                }
                _retromHandleVideoError(c, c.playing, c.video_el.error || e);
            });""",
            "audio.js8 video error listener",
        )
        text = _replace_once(
            text,
            """        video_start(c);
        return;
    } else if (c.video) {
        throw new Error('Videos must not be stored in game.zip.');
    }""",
            """        video_start(c);
        return;
    }""",
            "audio.js8 remove game.zip video throw",
        )
    else:
        text = _replace_once(
            text,
            "             url: url,\n             name : name,",
            "             url: url,\n             _blob_url: _blob_url,\n             _video_key: _vkey,\n             _file: file,\n             name : name,",
            "audio.js7 video q _blob_url",
        )
        text = _replace_once(
            text,
            """            c.video_el.addEventListener('error', function(e) {

            });""",
            """            c.video_el.addEventListener('error', function(e) {
                if (!c.video_el || !c.video_el.getAttribute('src') || c.playing === null) {
                    return;
                }
                _retromHandleVideoError(c, c.playing, c.video_el.error || e);
            });""",
            "audio.js7 video error listener",
        )

    # 6. queue_depth: report full depth (2) for parked unsupported looping videos so
    # Channel.periodic() stops re-loading and re-queuing them every tick.
    text = _replace_once(
        text,
        """    if (c.playing !== null) {
        rv += 1;
    }""",
        """    if (c.playing !== null) {
        if (c.playing._unsupported) {
            return 2;
        }
        rv += 1;
    }""",
        "audio.js queue_depth unsupported sentinel",
    )

    # 7. Guard c.video_el in get_pos and videoPlayPrompt catch
    text = _replace_once(
        text,
        """        if (c.video) {
            rv += c.video_el.currentTime - p.started;
        } else {""",
        """        if (c.video) {
            if (c.video_el) {
                rv += c.video_el.currentTime - p.started;
            }
        } else {""",
        "audio.js get_pos guard",
    )

    text = _replace_once(
        text,
        """                    console.warn('Cannot play video after interaction, giving up', e.name);
                    throw e;""",
        """                    console.warn('Cannot play video after interaction, giving up', e.name);""",
        "audio.js videoPlayPrompt catch",
    )

    return text


def patch_webaudio_py(text):
    text = _replace_once(
        text,
        '    emscripten.run_script("renpyAudio.{}.apply(null, {});".format(function, dumps(args)))',
        '    emscripten.run_script("if (typeof renpyAudio !== \'undefined\' && typeof renpyAudio.{0} === \'function\') renpyAudio.{0}.apply(null, {1});".format(function, dumps(args)))',
        "webaudio.py call guard",
    )
    text = _replace_once(
        text,
        '    return emscripten.run_script_int("renpyAudio.{}.apply(null, {});".format(function, dumps(args)))',
        '    return emscripten.run_script_int("(typeof renpyAudio !== \'undefined\' && typeof renpyAudio.{0} === \'function\') ? (renpyAudio.{0}.apply(null, {1}) | 0) : 0".format(function, dumps(args)))',
        "webaudio.py call_int guard",
    )
    text = _replace_once(
        text,
        '    rv = emscripten.run_script_string("renpyAudio.{}.apply(null, {});".format(function, dumps(args)))',
        '    rv = emscripten.run_script_string("(typeof renpyAudio !== \'undefined\' && typeof renpyAudio.{0} === \'function\') ? String(renpyAudio.{0}.apply(null, {1})) : \'\'".format(function, dumps(args)))',
        "webaudio.py call_str guard",
    )
    text = _replace_once(
        text,
        '    return emscripten.run_script_int("renpyAudio.queue_depth({})".format(channel))',
        '    return emscripten.run_script_int("(typeof renpyAudio !== \'undefined\' && typeof renpyAudio.queue_depth === \'function\') ? (renpyAudio.queue_depth({}) | 0) : 0".format(channel))',
        "webaudio.py queue_depth guard",
    )
    # Guard filter allocation/deallocation scripts (4-space indent; leave 8-space load_script() calls untouched)
    count = text.count("\n    emscripten.run_script(js)\n")
    if count != 2:
        raise RuntimeError(
            "Expected 2 filter emscripten.run_script(js) calls in webaudio.py, found %d" % count
        )
    text = text.replace(
        "\n    emscripten.run_script(js)\n",
        '\n    emscripten.run_script("if (typeof renpyAudio !== \'undefined\') { " + js + " }")\n',
    )
    return text


def patch_keymap_rpy(text):
    old = """    class _keymap_list(_list):

        def remove(self, a):
            try:
                _list.remove(self, a)
            except ValueError:
                if config.developer:
                    raise
                pass"""
    new = """    class _keymap_list(_list):

        def remove(self, a):
            try:
                _list.remove(self, a)
            except ValueError:
                pass"""
    return _replace_once(text, old, new, "00keymap.rpy _keymap_list.remove")


def patch_script_py(text, is_renpy8):
    if is_renpy8:
        text = _replace_once(
            text,
            "            rpydigest = None",
            "            rpydigest = None\n            _rpy_valid_digests = ()",
            "script.py8 init _rpy_valid_digests",
        )
        old_digest = """                with open(rpyfn, "rb") as f:
                    rpydigest = hashlib.md5(f.read() + RPYC_MAGIC).digest()"""
        new_digest = """                with open(rpyfn, "rb") as f:
                    _rpy_raw = f.read()
                    _rpy_lf = _rpy_raw.replace(b"\\r\\n", b"\\n").replace(b"\\r", b"\\n")
                    rpydigest = hashlib.md5(_rpy_raw + RPYC_MAGIC).digest()
                    _rpy_valid_digests = (
                        rpydigest,
                        hashlib.md5(_rpy_raw).digest(),
                        hashlib.md5(_rpy_lf).digest(),
                        hashlib.md5(_rpy_lf + RPYC_MAGIC).digest(),
                    )"""
        old_cmp = "                    if rpydigest == rpycdigest and not force_compile:"
        new_cmp = "                    if (rpycdigest in _rpy_valid_digests) and not force_compile:"
        old_fallback = """                if data is None:
                    data, stmts = self.load_file(dir, fn + source)"""
        new_fallback = """                if data is None:
                    _prev_pe = len(renpy.parser.parse_errors)
                    try:
                        data, stmts = self.load_file(dir, fn + source)
                    except Exception:
                        data, stmts = None, None
                    if data is None or len(renpy.parser.parse_errors) > _prev_pe:
                        try:
                            _fb_data, _fb_stmts = self.load_file(dir, fn + compiled)
                            if _fb_data is not None:
                                del renpy.parser.parse_errors[_prev_pe:]
                                data, stmts = _fb_data, _fb_stmts
                        except Exception:
                            pass"""
    else:
        text = _replace_once(
            text,
            "            rpydigest = None",
            "            rpydigest = None\n            _rpy_valid_digests = ()",
            "script.py7 init _rpy_valid_digests",
        )
        old_digest = """                with open(rpyfn, "rb") as f:
                    rpydigest = hashlib.md5(f.read()).digest()"""
        new_digest = """                with open(rpyfn, "rb") as f:
                    _rpy_raw = f.read()
                    _rpy_lf = _rpy_raw.replace(b"\\r\\n", b"\\n").replace(b"\\r", b"\\n")
                    rpydigest = hashlib.md5(_rpy_raw).digest()
                    _rpy_valid_digests = (
                        rpydigest,
                        hashlib.md5(_rpy_lf).digest(),
                    )"""
        old_cmp = "                    if rpydigest == rpycdigest and not force_compile:"
        new_cmp = "                    if (rpycdigest in _rpy_valid_digests) and not force_compile:"
        old_fallback = """                if data is None:
                    data, stmts = self.load_file(dir, fn + source)"""
        new_fallback = """                if data is None:
                    _prev_pe = len(renpy.parser.parse_errors)
                    try:
                        data, stmts = self.load_file(dir, fn + source)
                    except Exception:
                        data, stmts = None, None
                    if data is None or len(renpy.parser.parse_errors) > _prev_pe:
                        try:
                            _fb_data, _fb_stmts = self.load_file(dir, fn + compiled)
                            if _fb_data is not None:
                                del renpy.parser.parse_errors[_prev_pe:]
                                data, stmts = _fb_data, _fb_stmts
                        except Exception:
                            pass"""

    text = _replace_once(text, old_digest, new_digest, "script.py digest")
    text = _replace_once(text, old_cmp, new_cmp, "script.py digest compare")
    text = _replace_once(text, old_fallback, new_fallback, "script.py rpyc fallback")

    # Skip eager boot-time compilation of all PyCode/PyExpr objects and full-script
    # ATL analysis: PyCode.bytecode compiles lazily on first execution and
    # ATLTransformBase analyzes/compiles lazily on first use.
    if is_renpy8:
        old_update = '''    def update_bytecode(self, expressions: renpy.parser.ExpressionsList | None = None):
        """
        Compiles the PyCode objects in self.all_pycode, updating the
        cache. Clears out self.all_pycode.
        """

        if expressions is not None:
            for expr, context in expressions:
                if context == "unknown":
                    mode = "eval"
                else:
                    mode = context

                try:
                    renpy.python.py_compile(expr, mode)
                except SyntaxError as e:
                    # Errors in other expressions are reported if and when the expression is evaluated.
                    if context == "unknown" or not expr.strict:
                        continue

                    assert e.filename is not None
                    assert e.lineno is not None
                    pem = renpy.parser.ParseError(
                        e.msg,
                        e.filename,
                        e.lineno,
                        e.offset,
                        e.text,
                        e.end_lineno,
                        e.end_offset,
                    )

                    renpy.parser.parse_errors.append(pem.message)

        # Update all of the PyCode objects in the system with the loaded
        # bytecode.

        for i in self.all_pycode:
            try:
                i.bytecode = renpy.python.py_compile(
                    i.source,
                    i.mode,
                    filename=i.filename,
                    lineno=i.linenumber,
                    py=i.py,
                    hashcode=i.hashcode,
                    column=i.col_offset,
                )

            except SyntaxError as e:
                assert e.filename is not None
                assert e.lineno is not None
                pem = renpy.parser.ParseError(
                    e.msg,
                    e.filename,
                    e.lineno,
                    e.offset + i.col_offset,
                    e.text,
                    e.end_lineno,
                    e.end_offset + i.col_offset,
                )

                renpy.parser.parse_errors.append(pem.message)

        self.all_pycode = []'''
        new_update = '''    def update_bytecode(self, expressions: renpy.parser.ExpressionsList | None = None):
        """
        Defer PyCode/PyExpr compilation until first execution (lazy PyCode.bytecode).
        """

        self.all_pycode = []'''
        old_analyze = '''    def analyze(self):
        """
        Analyzes all statements that need analysis.
        """

        for i in self.need_analysis:
            i.analyze()

        self.need_analysis = []'''
        new_analyze = '''    def analyze(self):
        """
        Defer ATL statement analysis until first use in ATLTransformBase.
        """

        self.need_analysis = []'''
    else:
        old_update = '''    def update_bytecode(self):
        """
        Compiles the PyCode objects in self.all_pycode, updating the
        cache. Clears out self.all_pycode.
        """

        renpy.python.compile_warnings = [ ]

        for i in self.all_pyexpr:
            try:
                renpy.python.py_compile(i, 'eval')
            except Exception:
                pass

        self.all_pyexpr = [ ]

        # Update all of the PyCode objects in the system with the loaded
        # bytecode.

        for i in self.all_pycode:

            key = i.get_hash() + MAGIC

            flags = renpy.python.file_compiler_flags.get(i.location[0], 0)
            if flags:
                if flags == __future__.division.compiler_flag:
                    # avoid triggering a recompile
                    key += b"_py3"
                else:
                    key += b"_flags" + str(flags).encode("utf-8")

            warnings_key = ("warnings", key)

            code = self.bytecode_oldcache.get(key, None)

            if code is None:

                self.bytecode_dirty = True

                old_ei = renpy.game.exception_info
                renpy.game.exception_info = "While compiling python block starting at line %d of %s." % (i.location[1], i.location[0])

                try:

                    if i.mode == 'exec':
                        code = renpy.python.py_compile_exec_bytecode(i.source, filename=i.location[0], lineno=i.location[1], py=i.py)
                    elif i.mode == 'hide':
                        code = renpy.python.py_compile_hide_bytecode(i.source, filename=i.location[0], lineno=i.location[1], py=i.py)
                    elif i.mode == 'eval':
                        code = renpy.python.py_compile_eval_bytecode(i.source, filename=i.location[0], lineno=i.location[1], py=i.py)

                except SyntaxError as e:

                    text = e.text

                    if text is None:
                        text = ''

                    pem = renpy.parser.ParseError(
                        filename=e.filename,
                        number=e.lineno,
                        msg=e.msg,
                        line=text,
                        pos=e.offset)

                    renpy.parser.parse_errors.append(pem.message)

                    continue

                renpy.game.exception_info = old_ei

                if renpy.python.compile_warnings:
                    self.bytecode_newcache[warnings_key] = renpy.python.compile_warnings
                    renpy.python.compile_warnings = [ ]

            else:

                if warnings_key in self.bytecode_oldcache:
                    self.bytecode_newcache[warnings_key] = self.bytecode_oldcache[warnings_key]

            self.bytecode_newcache[key] = code
            i.bytecode = marshal.loads(code) # type: ignore

        self.all_pycode = [ ]'''
        new_update = '''    def update_bytecode(self):
        """
        Defer PyCode/PyExpr compilation until first execution (lazy PyCode.bytecode).
        """

        renpy.python.compile_warnings = [ ]
        self.all_pyexpr = [ ]
        self.all_pycode = [ ]'''
        old_analyze = '''    def analyze(self):
        """
        Analyzes all statements that need analysis.
        """

        for i in self.need_analysis:
            i.analyze()

        self.need_analysis = [ ]'''
        new_analyze = '''    def analyze(self):
        """
        Defer ATL statement analysis until first use in ATLTransformBase.
        """

        self.need_analysis = [ ]'''

    text = _replace_once(text, old_update, new_update, "script.py lazy update_bytecode")
    text = _replace_once(text, old_analyze, new_analyze, "script.py lazy analyze")
    return text


def patch_ast_py(text, is_renpy8):
    """Compile PyCode.bytecode lazily on first execution instead of eagerly at boot."""
    if is_renpy8:
        old_cls = """    mode: Literal["eval", "exec", "hide"] = "eval"
    bytecode: bytes | None
    py: int = 3
    hashcode: int"""
        new_cls = """    mode: Literal["eval", "exec", "hide"] = "eval"
    _bytecode: Any = None
    py: int = 3
    hashcode: int

    @property
    def bytecode(self):
        bc = self._bytecode
        if bc is not None:
            return bc
        src = self.source
        if src is None:
            return None
        bc = renpy.python.py_compile(
            src,
            self.mode,
            filename=self.filename,
            lineno=self.linenumber,
            py=self.py,
            hashcode=self.hashcode,
            column=self.col_offset,
            cache=False,
        )
        self._bytecode = bc
        return bc

    @bytecode.setter
    def bytecode(self, value):
        self._bytecode = value"""
        text = _replace_once(text, old_cls, new_cls, "ast.py8 PyCode lazy bytecode")
        text = _replace_once(
            text,
            "        self.hashcode = hashcode\n        self.bytecode = None",
            "        self.hashcode = hashcode\n        self._bytecode = None",
            "ast.py8 PyCode.__setstate__ _bytecode",
        )
        text = _replace_once(
            text,
            "        # This will be initialized later on, after we are serialized.\n        self.bytecode = None",
            "        # This will be initialized lazily on first execution.\n        self._bytecode = None",
            "ast.py8 PyCode.__init__ _bytecode",
        )
    else:
        old_slots = """    __slots__ = [
        'source',
        'location',
        'mode',
        'bytecode',
        'hash',
        'py',
        ]"""
        new_slots = """    __slots__ = [
        'source',
        'location',
        'mode',
        '_bytecode',
        'hash',
        'py',
        ]

    @property
    def bytecode(self):
        bc = self._bytecode
        if bc is not None:
            return bc
        src = self.source
        if src is None:
            return None
        if self.mode == 'eval' and hasattr(src, 'strip'):
            src = src.strip()
        old_ei = renpy.game.exception_info
        renpy.game.exception_info = "While compiling python block starting at line %d of %s." % (self.location[1], self.location[0])
        try:
            bc = renpy.python.py_compile(src, self.mode, filename=self.location[0], lineno=self.location[1], cache=False, py=self.py)
        finally:
            renpy.game.exception_info = old_ei
        self._bytecode = bc
        return bc

    @bytecode.setter
    def bytecode(self, value):
        self._bytecode = value"""
        text = _replace_once(text, old_slots, new_slots, "ast.py7 PyCode lazy bytecode")
        text = _replace_once(
            text,
            "            (_, self.source, self.location, self.mode, self.py) = state\n\n        self.bytecode = None",
            "            (_, self.source, self.location, self.mode, self.py) = state\n\n        self._bytecode = None",
            "ast.py7 PyCode.__setstate__ _bytecode",
        )
        text = _replace_once(
            text,
            "        # This will be initialized later on, after we are serialized.\n        self.bytecode = None",
            "        # This will be initialized lazily on first execution.\n        self._bytecode = None",
            "ast.py7 PyCode.__init__ _bytecode",
        )
    return text


def patch_atl_py(text, is_renpy8):
    """Defer ATL analysis and constant-block compilation until first transform use."""
    if is_renpy8:
        old_compile_all = '''def compile_all():
    """
    Called after the init phase is finished and transforms are compiled,
    to compile all constant transforms.
    """

    global compile_queue

    for i in compile_queue:
        if i.atl.constant == GLOBAL_CONST:
            i.compile()

    compile_queue = []'''
        new_compile_all = '''def compile_all():
    """
    Defer constant ATL transform compilation until first use.
    """

    global compile_queue

    compile_queue = []'''
        old_init = """        if renpy.game.context().init_phase:
            compile_queue.append(self)"""
        new_init = """        if atl is not None and getattr(atl, "_retrom_analyze_params", None) is None:
            atl._retrom_analyze_params = parameters"""
        old_take = """        if t.atl.constant != GLOBAL_CONST:
            block = self.get_block()"""
        new_take = """        if t.atl.constant is None:
            t.atl.analyze(getattr(t.atl, "_retrom_analyze_params", t.parameters))
        if t.atl.constant != GLOBAL_CONST:
            block = self.get_block()"""
        old_compile = """    def compile(self):
        \"\"\"
        Compiles the ATL code into a block. As necessary, updates the
        properties.
        \"\"\"

        constant = self.atl.constant == GLOBAL_CONST"""
        new_compile = """    def compile(self):
        \"\"\"
        Compiles the ATL code into a block. As necessary, updates the
        properties.
        \"\"\"

        if self.atl.constant is None:
            self.atl.analyze(getattr(self.atl, "_retrom_analyze_params", self.parameters))

        constant = self.atl.constant == GLOBAL_CONST"""
    else:
        old_compile_all = '''def compile_all():
    """
    Called after the init phase is finished and transforms are compiled,
    to compile all constant transforms.
    """

    global compile_queue

    for i in compile_queue:

        if i.atl.constant == GLOBAL_CONST:
            i.compile()

    compile_queue = [ ]'''
        new_compile_all = '''def compile_all():
    """
    Defer constant ATL transform compilation until first use.
    """

    global compile_queue

    compile_queue = [ ]'''
        old_init = """        if renpy.game.context().init_phase:
            compile_queue.append(self)"""
        new_init = """        if atl is not None and getattr(atl, "_retrom_analyze_params", None) is None:
            atl._retrom_analyze_params = parameters"""
        old_take = """        if t.atl.constant != GLOBAL_CONST:

            block = self.get_block()"""
        new_take = """        if t.atl.constant is None:
            t.atl.analyze(getattr(t.atl, "_retrom_analyze_params", t.parameters))

        if t.atl.constant != GLOBAL_CONST:

            block = self.get_block()"""
        old_compile = """    def compile(self): # @ReservedAssignment
        \"\"\"
        Compiles the ATL code into a block. As necessary, updates the
        properties.
        \"\"\"

        constant = (self.atl.constant == GLOBAL_CONST)"""
        new_compile = """    def compile(self): # @ReservedAssignment
        \"\"\"
        Compiles the ATL code into a block. As necessary, updates the
        properties.
        \"\"\"

        if self.atl.constant is None:
            self.atl.analyze(getattr(self.atl, "_retrom_analyze_params", self.parameters))

        constant = (self.atl.constant == GLOBAL_CONST)"""

    text = _replace_once(text, old_compile_all, new_compile_all, "atl.py lazy compile_all")
    text = _replace_once(text, old_init, new_init, "atl.py ATLTransformBase.__init__")
    text = _replace_once(text, old_take, new_take, "atl.py take_execution_state lazy analyze")
    text = _replace_once(text, old_compile, new_compile, "atl.py ATLTransformBase.compile lazy analyze")
    return text


def patch_main_py(text, is_renpy8):
    """Skip writing ephemeral MEMFS .rpyb cache files discarded on browser reload."""
    if is_renpy8:
        old = '''    if not restart:
        renpy.sl2.slast.save_cache()
        log_clock("Save screen analysis")

        renpy.pyanalysis.save_cache()
        log_clock("Save pyanalysis")

        renpy.python.compile_cache.save()
        log_clock("Save bytecode")'''
        new = '''    # Ephemeral browser MEMFS caches are discarded on reload; skip writing them.'''
    else:
        old = '''    if not restart:
        renpy.sl2.slast.save_cache()
        log_clock("Save screen analysis")

    # Prepare the screens.
    renpy.display.screen.prepare_screens()

    log_clock("Prepare screens")

    if not restart:
        renpy.pyanalysis.save_cache()
        log_clock("Save pyanalysis.")

        renpy.game.script.save_bytecode()
        log_clock("Save bytecode.")'''
        new = '''    # Prepare the screens.
    renpy.display.screen.prepare_screens()

    log_clock("Prepare screens")'''
    return _replace_once(text, old, new, "main.py%d skip ephemeral cache writes" % (8 if is_renpy8 else 7))


def patch_im_py(text, is_renpy8):
    """Ignore unknown non-numeric '@' filename modifiers instead of crashing legacy games."""
    if is_renpy8:
        old = """        if "@" in filename:
            base = filename.rpartition(".")[0]
            extras = base.rpartition("@")[2].partition("/")[0].split(",")

            for i in extras:
                try:
                    oversample = float(i)
                    properties.setdefault("oversample", oversample)
                except Exception:
                    raise Exception(f"Unknown image modifier {i!r} in {filename!r}.")"""
        new = """        if "@" in filename:
            base = filename.rpartition(".")[0]
            extras = base.rpartition("@")[2].partition("/")[0].split(",")

            for i in extras:
                try:
                    oversample = float(i)
                    properties.setdefault("oversample", oversample)
                except Exception:
                    pass"""
    else:
        old = """        if "@" in filename:
            base = filename.rpartition(".")[0]
            extras = base.rpartition("@")[2].partition("/")[0].split(",")

            for i in extras:
                try:
                    oversample = float(i)
                    properties.setdefault('oversample', oversample)
                except Exception:
                    raise Exception("Unknown image modifier %r in %r." % (i, filename))"""
        new = """        if "@" in filename:
            base = filename.rpartition(".")[0]
            extras = base.rpartition("@")[2].partition("/")[0].split(",")

            for i in extras:
                try:
                    oversample = float(i)
                    properties.setdefault('oversample', oversample)
                except Exception:
                    pass"""
    return _replace_once(text, old, new, "im.py%d unknown image modifier" % (8 if is_renpy8 else 7))


def patch_video_py(text):
    """Ignore unknown non-numeric '@' movie filename modifiers instead of crashing."""
    old = """            for i in extras:
                try:
                    oversample = float(i)
                except Exception:
                    raise Exception("Unknown movie modifier %r in %r." % (i, filename))"""
    new = """            for i in extras:
                try:
                    oversample = float(i)
                except Exception:
                    pass"""
    return _replace_once(text, old, new, "video.py8 unknown movie modifier")


def apply_engine_patches(entries, is_renpy8):
    """Apply all deterministic compatibility patches to an engine zip entries dict (rel -> bytes)."""
    targets = {
        "renpy/common/_audio.js": lambda t: patch_audio_js(t, is_renpy8),
        "renpy/audio/webaudio.py": patch_webaudio_py,
        "renpy/common/00keymap.rpy": patch_keymap_rpy,
        "renpy/ast.py": lambda t: patch_ast_py(t, is_renpy8),
        "renpy/atl.py": lambda t: patch_atl_py(t, is_renpy8),
        "renpy/main.py": lambda t: patch_main_py(t, is_renpy8),
        "renpy/script.py": lambda t: patch_script_py(t, is_renpy8),
        "renpy/display/im.py": lambda t: patch_im_py(t, is_renpy8),
    }
    if is_renpy8:
        targets["renpy/display/video.py"] = patch_video_py
    for rel, fn in targets.items():
        if rel not in entries:
            raise RuntimeError("Missing expected upstream file %s in engine zip" % rel)
        raw = entries[rel]
        bom = b"\xef\xbb\xbf" if raw.startswith(b"\xef\xbb\xbf") else b""
        body = raw[len(bom):].decode("utf-8")
        patched = fn(body)
        entries[rel] = bom + patched.encode("utf-8")
    return entries
