# renpy-web

Standalone browser WebAssembly core distribution packaging official Ren'Py 8.6.2 (Python 3.12 / SDL3) and Ren'Py 7.8.7 (Python 2.7 / SDL2) WebAssembly runtimes with Retrom's virtual Range Content I/O bootstrap and desktop-to-web compatibility shims.

## Contract

- Core ID: `renpy_web`
- Adapter ABI: `renpy-web-v1`
- Candidate build entry: `.github/rpg-runtime/build-candidate.sh <empty-absolute-output-dir>`
- Upstream archives are pinned by exact SHA-256 in `upstream-pins.json`. Set `RENPY_UPSTREAM_CACHE_DIR` (defaults to `<workspace>/tools/renpy-upstream-cache` when present) to reuse verified downloads.
- Builds are deterministic (`engine8.zip`, `engine7.zip`, and `renpy-web.tar.gz` normalize timestamps, owners, permissions, and file order).
