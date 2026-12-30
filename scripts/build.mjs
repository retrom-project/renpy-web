import { createHash } from 'node:crypto';
import { execFile } from 'node:child_process';
import { existsSync } from 'node:fs';
import { copyFile, mkdir, mkdtemp, readFile, rename, rm, stat, writeFile } from 'node:fs/promises';
import { homedir, tmpdir } from 'node:os';
import { join, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';
import { promisify } from 'node:util';

const root = fileURLToPath(new URL('..', import.meta.url));
const exec = promisify(execFile);
const sha256 = (bytes) => createHash('sha256').update(bytes).digest('hex');

const args = process.argv.slice(2);
let outputDir = join(root, 'dist');
for (let i = 0; i < args.length; i += 1) {
  if (args[i] === '--output' && args[i + 1]) {
    outputDir = resolve(args[i + 1]);
    i += 1;
  }
}

const pins = JSON.parse(await readFile(join(root, 'upstream-pins.json'), 'utf8'));

function resolveCacheDir() {
  if (process.env.RENPY_UPSTREAM_CACHE_DIR) {
    return resolve(process.env.RENPY_UPSTREAM_CACHE_DIR);
  }
  // Check workspace-level shared tools/ directory when running inside a PFB worktree or project/
  const candidates = [
    resolve(root, '../../../../../tools/renpy-upstream-cache'),
    resolve(root, '../../../../tools/renpy-upstream-cache'),
    resolve(root, '../../../tools/renpy-upstream-cache'),
    resolve(root, '../../tools/renpy-upstream-cache'),
    join(root, '.cache/upstream'),
  ];
  for (const cand of candidates) {
    if (existsSync(cand)) return cand;
  }
  return join(root, '.cache/upstream');
}

const cacheDir = resolveCacheDir();
await mkdir(cacheDir, { recursive: true });

const home = homedir();
const localCacheFallbacks = {
  'NotoSansSC-Regular.otf': [
    join(home, '.cache/kirikiroid2-runtime/NotoSansSC-Regular.otf'),
    join(home, '.cache/onsyuri-runtime/cjk-font.otf'),
  ],
  'NotoSansSC-Regular.LICENSE.txt': [
    join(home, '.cache/kirikiroid2-runtime/NotoSansSC-Regular.LICENSE.txt'),
    join(home, '.cache/onsyuri-runtime/FONT-OFL.txt'),
  ],
};

async function verifyLocalFile(filePath, pin) {
  if (!existsSync(filePath)) return false;
  const info = await stat(filePath);
  if (!info.isFile() || info.size !== pin.sizeBytes) return false;
  const digest = sha256(await readFile(filePath));
  return digest === pin.sha256;
}

async function ensureUpstreamFile(name, pin) {
  const target = join(cacheDir, name);
  if (await verifyLocalFile(target, pin)) {
    return target;
  }
  const tmp = `${target}.download-${process.pid}`;
  try {
    for (const fallback of localCacheFallbacks[name] ?? []) {
      if (await verifyLocalFile(fallback, pin)) {
        await copyFile(fallback, tmp);
        await rename(tmp, target);
        return target;
      }
    }
    const response = await fetch(pin.url, { headers: { 'User-Agent': 'retrom-renpy-web-builder' } });
    if (!response.ok) {
      throw new Error(`Failed to fetch ${pin.url}: HTTP ${response.status}`);
    }
    const bytes = Buffer.from(await response.arrayBuffer());
    if (bytes.length !== pin.sizeBytes) {
      throw new Error(`Size mismatch for ${name}: expected ${pin.sizeBytes}, got ${bytes.length}`);
    }
    const digest = sha256(bytes);
    if (digest !== pin.sha256) {
      throw new Error(`SHA-256 mismatch for ${name}: expected ${pin.sha256}, got ${digest}`);
    }
    await writeFile(tmp, bytes);
    await rename(tmp, target);
    return target;
  } catch (err) {
    await rm(tmp, { force: true });
    throw err;
  }
}

const upstreamPaths = {};
for (const [name, pin] of Object.entries(pins)) {
  upstreamPaths[name] = await ensureUpstreamFile(name, pin);
}

const repoLicenseText = (await readFile(join(root, 'LICENSE'), 'utf8')).replace(/\r\n/g, '\n');
const fontOflText = (await readFile(upstreamPaths['NotoSansSC-Regular.LICENSE.txt'], 'utf8'))
  .replace(/\r\n/g, '\n')
  .trim();
if (!repoLicenseText.includes(fontOflText)) {
  throw new Error('LICENSE must include the verified SIL OFL 1.1 text for NotoSansSC-Regular.otf');
}

const work = await mkdtemp(join(tmpdir(), 'renpy-web-build-'));
try {
  await mkdir(join(outputDir, 'renpy8'), { recursive: true });
  await mkdir(join(outputDir, 'renpy7'), { recursive: true });

  const pyScript = `
import os, sys, zipfile, tarfile

out_dir = sys.argv[1]
main_py_path = sys.argv[2]
scripts_dir = sys.argv[3]
web8_zip = sys.argv[4]
sdk8_tbz = sys.argv[5]
web7_zip = sys.argv[6]
sdk7_tbz = sys.argv[7]
cjk_font_otf = sys.argv[8]

sys.path.insert(0, scripts_dir)
from engine_patches import apply_engine_patches

main_py = open(main_py_path, "rb").read()
cjk_font_bytes = open(cjk_font_otf, "rb").read()

def extract_web(zip_path, dest_dir, keep_names):
    with zipfile.ZipFile(zip_path, "r") as z:
        for name in keep_names:
            data = z.read("web/" + name)
            with open(os.path.join(dest_dir, name), "wb") as f:
                f.write(data)

extract_web(web8_zip, os.path.join(out_dir, "renpy8"), ["renpy.js", "renpy.wasm", "renpy.data"])
extract_web(web7_zip, os.path.join(out_dir, "renpy7"), ["index.js", "index.wasm", "pyapp.data", "pyapp-data.js", "pythonhome.data", "pythonhome-data.js"])

def build_deterministic_engine_zip(sdk_tbz, out_zip, is_renpy8):
    entries = {}
    entries["main.py"] = main_py
    entries["game/.retrom_keep"] = b""
    if not is_renpy8:
        entries["renpy/common/_NotoSansSC-Regular.otf"] = cjk_font_bytes
    with tarfile.open(sdk_tbz, "r:bz2") as tf:
        for m in tf:
            if not m.isfile():
                continue
            parts = m.name.split("/", 1)
            if len(parts) < 2:
                continue
            rel = parts[1]
            if rel == "renpy.py":
                entries["renpy_entry.py"] = tf.extractfile(m).read()
            elif rel.startswith("renpy/"):
                if rel.endswith((".pyx", ".pxd", ".pxi", ".c", ".h", ".pyi", ".pyc", ".pyo")):
                    continue
                entries[rel] = tf.extractfile(m).read()
    apply_engine_patches(entries, is_renpy8=is_renpy8)
    with zipfile.ZipFile(out_zip, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=9) as z:
        for rel in sorted(entries.keys()):
            zi = zipfile.ZipInfo(rel, date_time=(1980, 1, 1, 0, 0, 0))
            zi.compress_type = zipfile.ZIP_DEFLATED
            zi.external_attr = (0o644 & 0xFFFF) << 16
            z.writestr(zi, entries[rel])

build_deterministic_engine_zip(sdk8_tbz, os.path.join(out_dir, "renpy8", "engine8.zip"), is_renpy8=True)
build_deterministic_engine_zip(sdk7_tbz, os.path.join(out_dir, "renpy7", "engine7.zip"), is_renpy8=False)
`;

  await exec('python3', [
    '-c',
    pyScript,
    outputDir,
    join(root, 'src/retrom_main.py'),
    join(root, 'scripts'),
    upstreamPaths['renpy-8.6.2-web.zip'],
    upstreamPaths['renpy-8.6.2-sdk.tar.bz2'],
    upstreamPaths['renpy-7.8.7-web.zip'],
    upstreamPaths['renpy-7.8.7-sdk.tar.bz2'],
    upstreamPaths['NotoSansSC-Regular.otf'],
  ], { maxBuffer: 16 * 1024 * 1024 });

  await copyFile(join(root, 'LICENSE'), join(outputDir, 'LICENSE'));

  const browserFiles = [
    'renpy7/engine7.zip',
    'renpy7/index.js',
    'renpy7/index.wasm',
    'renpy7/pyapp-data.js',
    'renpy7/pyapp.data',
    'renpy7/pythonhome-data.js',
    'renpy7/pythonhome.data',
    'renpy8/engine8.zip',
    'renpy8/renpy.data',
    'renpy8/renpy.js',
    'renpy8/renpy.wasm',
  ];
  const allFiles = ['LICENSE', ...browserFiles].sort();
  const records = [];
  for (const rel of allFiles) {
    const bytes = await readFile(join(outputDir, rel));
    records.push({ path: rel, size: bytes.length, sha256: sha256(bytes) });
  }
  const manifest = { format: 'renpy-web-v1', files: records };
  await writeFile(join(outputDir, 'build.json'), JSON.stringify(manifest, null, 2) + '\n');
  console.log(`Built renpy-web distribution (${records.length} files) at ${outputDir}`);
} finally {
  await rm(work, { recursive: true, force: true });
}
