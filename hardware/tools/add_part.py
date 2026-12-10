#!/usr/bin/env python3
"""Add a part to the ATG_ libraries (KLC layout, KiCad 10).

The part can come from:
  * LCSC/EasyEDA:  give the LCSC number (C2874697); it is downloaded with easyeda2kicad
  * SnapMagic/SnapEDA, Ultra Librarian, a manufacturer, ...: give the downloaded .zip or
    unzipped folder (KiCad format). A 3D model that came as a separate download is
    added with --model FILE.

Its pieces go where they belong:
    symbol     -> hardware/libraries/ATG_<symbol-lib>.kicad_sym
    footprint  -> hardware/libraries/ATG_<footprint-lib>.pretty/<footprint>.kicad_mod
    3D models  -> hardware/libraries/ATG_<footprint-lib>.3dshapes/<model>.step/.wrl
They are linked with portable paths (symbol Footprint field = ATG_<footprint-lib>:<footprint>,
3D model = ${KIPRJMOD}/../../libraries/...). A new library is added to every project's
library tables, and the portability check runs at the end.

Names default to the source's names for the symbol, footprint and 3D model; each one can
be overridden. Run from the repository root:

    python hardware/tools/add_part.py C2874697 --symbol-lib Transistor_FET --footprint-lib Package_TO_SOT_SMD \\
        --symbol-name BSS138 --footprint-name SOT-23 --model-name SOT-23 --dry-run
    python hardware/tools/add_part.py ~/Downloads/SSM_120_S_DV_A_TR.zip --model ~/Downloads/SSM-120-S-DV-A-TR.step \\
        --symbol-lib Connector --footprint-lib Connector --symbol-name SSM-120-S-DV-A-TR --dry-run

Needs kicad-cli from KiCad 10 (set KICAD_CLI if it is not found), and easyeda2kicad for
LCSC parts (pipx install easyeda2kicad). Close the Symbol and Footprint Editors first.
Never runs git.
"""
import argparse
import filecmp
import os
import re
import shutil
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path

PREFIX = "ATG"
URI = "${KIPRJMOD}/../../libraries/"
ROOT = Path.cwd()
HW = ROOT / "hardware"
LIBDIR = HW / "libraries"
CHECKER = HW / "tools" / "check_kicad_portability.py"
MODEL_EXTS = (".step", ".stp", ".wrl")


def fail(msg):
    sys.exit(f"ERROR: {msg}\nNothing was changed.")


def read(p):
    with open(p, encoding="utf-8", newline="") as f:
        return f.read()


def write(p, text):
    Path(p).parent.mkdir(parents=True, exist_ok=True)
    with open(p, "w", encoding="utf-8", newline="") as f:
        f.write(text)


# ---------------------------------------------------------------- s-expressions
def top_blocks(text):
    """(start, end) of every direct child list of the outermost s-expression"""
    out, depth, start, inq, k = [], 0, None, False, text.index("(") + 1
    while k < len(text):
        c = text[k]
        if inq:
            if c == "\\":
                k += 2
                continue
            if c == '"':
                inq = False
        elif c == '"':
            inq = True
        elif c == "(":
            depth += 1
            if depth == 1:
                start = k
        elif c == ")":
            if depth == 0:
                break
            if depth == 1:
                out.append((start, k + 1))
            depth -= 1
        k += 1
    return out


SYM_NAME = re.compile(r'\(symbol\s+"((?:[^"\\]|\\.)*)"')
STR = r'"((?:[^"\\]|\\.)*)"'
MODEL_HEAD = re.compile(r'\(model\s+(?:' + STR + r'|([^\s()]+))')


def symbol_blocks(text):
    res = {}
    for s, e in top_blocks(text):
        m = SYM_NAME.match(text, s)
        if m:
            res[m.group(1)] = text[s:e]
    return res


def lib_header(text):
    """text before the first symbol (or before the closing paren of an empty library)"""
    for s, _ in top_blocks(text):
        if SYM_NAME.match(text, s):
            return text[:s]
    return text[:text.rstrip().rfind(")")]


def get_prop(block, key):
    m = re.search(r'\(property\s+"' + re.escape(key) + r'"\s+' + STR, block)
    return m.group(1) if m else None


def set_prop(block, key, value):
    pat = re.compile(r'(\(property\s+"' + re.escape(key) + r'"\s+)' + STR)
    if not pat.search(block):
        return block, False
    return pat.sub(lambda m: m.group(1) + '"' + value + '"', block, count=1), True


def rename_symbol(block, old, new):
    block = re.sub(r'(\(symbol\s+")' + re.escape(old) + r'(_\d+_\d+")',
                   lambda m: m.group(1) + new + m.group(2), block)
    return block.replace(f'(symbol "{old}"', f'(symbol "{new}"', 1)


# ---------------------------------------------------------------- tools
def find_kicad_cli():
    cands = [os.environ.get("KICAD_CLI"), shutil.which("kicad-cli"), "/usr/bin/kicad-cli",
             "/Applications/KiCad/KiCad.app/Contents/MacOS/kicad-cli"]
    pf = Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "KiCad"
    if pf.is_dir():
        cands += [str(p / "bin" / "kicad-cli.exe") for p in sorted(pf.iterdir(), reverse=True)]
    return next((c for c in cands if c and Path(c).is_file()), None)


def run(cmd, what, check=True):
    r = subprocess.run([str(c) for c in cmd], capture_output=True, text=True)
    if check and r.returncode != 0:
        fail(f"{what} failed:\n{r.stdout}{r.stderr}")
    return r


def stock_symbol_dirs():
    env = [os.environ.get(k) for k in ("KICAD10_SYMBOL_DIR", "KICAD_SYMBOL_DIR")]
    fixed = ["/usr/share/kicad/symbols", "/usr/local/share/kicad/symbols",
             "/Applications/KiCad/KiCad.app/Contents/SharedSupport/symbols",
             "/Library/Application Support/kicad/symbols"]
    pf = Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "KiCad"
    if pf.is_dir():
        fixed += [str(p / "share" / "kicad" / "symbols") for p in sorted(pf.iterdir(), reverse=True)]
    return [Path(d) for d in env + fixed if d and Path(d).is_dir()]


def lib_name(s):
    s = s.strip()
    return s if s.startswith(PREFIX + "_") else f"{PREFIX}_{s}"


def check_item_name(kind, s):
    if not s or re.search(r'[:/\\"\x00-\x1f]', s) or s != s.strip():
        fail(f"{kind} name {s!r} is not allowed (no : / \\ \" or leading/trailing spaces)")
    return s


def files_in(folder, pattern):
    """recursive glob that skips macOS zip junk"""
    return sorted(p for p in folder.rglob(pattern)
                  if p.is_file() and "__MACOSX" not in p.parts and not p.name.startswith("._"))


def pick(kind, names, chosen, flag):
    if chosen:
        if chosen not in names:
            fail(f"{kind} {chosen!r} not found; the source has: {', '.join(names) or '(none)'}")
        return chosen
    if len(names) == 1:
        return names[0]
    if not names:
        fail(f"the source has no {kind}")
    fail(f"the source has several {kind}s: {', '.join(names)}. Pick one with {flag}.")


# ---------------------------------------------------------------- arguments
ap = argparse.ArgumentParser(
    description="Add a part (LCSC number, or a downloaded .zip/folder in KiCad format) to the ATG_ KiCad libraries.",
    epilog="Names left out keep the source's names. Run from the repository root.")
ap.add_argument("source", help="LCSC part number (C2874697), or a downloaded .zip or folder")
ap.add_argument("--symbol-lib", required=True, metavar="CATEGORY",
                help="symbol library, e.g. Transistor_FET (ATG_ is added if missing)")
ap.add_argument("--footprint-lib", required=True, metavar="PACKAGE",
                help="footprint library, e.g. Package_TO_SOT_SMD (ATG_ is added if missing)")
ap.add_argument("--symbol-name", help="new symbol name (default: the source's, usually the part number)")
ap.add_argument("--footprint-name", help="new footprint name (default: the source's)")
ap.add_argument("--model-name", help="new 3D model file name, without extension (default: the model file's)")
ap.add_argument("--model", action="append", default=[], metavar="FILE",
                help="3D model downloaded separately: a .step/.stp/.wrl file or a zip holding one; "
                     "repeat for the .step and .wrl of one model")
ap.add_argument("--source-symbol", metavar="NAME", help="which symbol to take, if the source has several")
ap.add_argument("--source-footprint", metavar="NAME", help="which footprint to take, if the source has several")
ap.add_argument("--from", dest="src", metavar="DIR",
                help="LCSC only: use an existing easyeda2kicad download in DIR instead of downloading")
ap.add_argument("--create-libs", action="store_true",
                help="allow creating a symbol or footprint library that does not exist yet")
ap.add_argument("--use-existing-footprint", action="store_true",
                help="if the footprint name already exists in the library, link to it and skip the source's")
ap.add_argument("--no-3d", action="store_true", help="do not add a 3D model")
ap.add_argument("--vendor", action="store_true",
                help="also keep the original files in hardware/libraries/vendor/<symbol name>/")
ap.add_argument("--overwrite", action="store_true",
                help="replace a symbol, footprint or 3D model of the same name")
ap.add_argument("--dry-run", action="store_true", help="show what would happen, change nothing")
args = ap.parse_args()

SYMLIB, FPLIB = lib_name(args.symbol_lib), lib_name(args.footprint_lib)
for n in (SYMLIB, FPLIB):
    if not re.fullmatch(r"[A-Za-z0-9_.+-]+", n):
        fail(f"library name {n!r}: use letters, digits, _ . + - only (like KiCad's stock names)")
tmp = Path(tempfile.mkdtemp(prefix="add_part_"))


def safe_extract(zpath, dest):
    with zipfile.ZipFile(zpath) as z:
        for info in z.infolist():
            target = (dest / info.filename).resolve()
            if not str(target).startswith(str(dest.resolve()) + os.sep) and target != dest.resolve():
                fail(f"{zpath.name} contains an unsafe path: {info.filename}")
        z.extractall(dest)


extra_models = []
for i, m in enumerate(Path(p).expanduser() for p in args.model):
    if m.is_file() and zipfile.is_zipfile(m):          # e.g. a manufacturer's 3D-only download
        d = tmp / f"model{i}"
        safe_extract(m, d)
        inside = [f for f in files_in(d, "*") if f.suffix.lower() in MODEL_EXTS]
        if not inside:
            fail(f"--model {m}: the zip has no .step, .stp or .wrl file")
        extra_models += inside
    elif m.is_file() and m.suffix.lower() in MODEL_EXTS:
        extra_models.append(m)
    else:
        fail(f"--model {m}: not a .step, .stp or .wrl file (or a zip with one)")
if len({m.stem for m in extra_models}) > 1:
    fail("--model files must be one model (same name, e.g. X.step and X.wrl)")
if args.no_3d and extra_models:
    fail("--model and --no-3d contradict each other")

if not LIBDIR.is_dir():
    fail("run this from the repository root (the folder that contains hardware/)")
CLI = find_kicad_cli()
if not CLI:
    fail("kicad-cli not found. Install KiCad 10, or set KICAD_CLI to the kicad-cli executable.")
ver = run([CLI, "version"], "kicad-cli version").stdout.strip()
if not ver.startswith("10."):
    fail(f"kicad-cli reports version {ver!r}; this script is for KiCad 10")

sym_path = LIBDIR / f"{SYMLIB}.kicad_sym"
fp_dir = LIBDIR / f"{FPLIB}.pretty"
model_dir = LIBDIR / f"{FPLIB}.3dshapes"
new_libs = [p.name for p in (sym_path, fp_dir) if not p.exists()]
if new_libs and not args.create_libs:
    have_s = sorted(p.stem for p in LIBDIR.glob(f"{PREFIX}_*.kicad_sym"))
    have_f = sorted(p.stem for p in LIBDIR.glob(f"{PREFIX}_*.pretty"))
    fail(f"{', '.join(new_libs)} does not exist yet. Check the spelling, or add --create-libs.\n"
         f"  symbol libraries:    {', '.join(have_s) or '(none)'}\n"
         f"  footprint libraries: {', '.join(have_f) or '(none)'}\n"
         "  New names should match KiCad's stock library names (Transistor_FET, Package_TO_SOT_SMD, ...).")

PROJECTS = [p.parent for p in sorted((HW / "projects").glob("*/sym-lib-table")) if URI in read(p)]
if not PROJECTS:
    fail("no project under hardware/projects has a sym-lib-table that uses " + URI)

# ---------------------------------------------------------------- 1. source
lcsc = None
src_path = Path(args.source).expanduser()
if re.fullmatch(r"[Cc]\d+", args.source.strip()) and not src_path.exists():
    lcsc = args.source.strip().upper()
    if args.src:
        dl = Path(args.src).expanduser()
        if not dl.is_dir():
            fail(f"--from {dl}: not a folder")
    else:
        exe = shutil.which("easyeda2kicad")
        cmd = [exe] if exe else None
        if not cmd:
            import importlib.util
            if importlib.util.find_spec("easyeda2kicad"):
                cmd = [sys.executable, "-m", "easyeda2kicad"]
        if not cmd:
            fail("easyeda2kicad not found. Install it with:  pipx install easyeda2kicad")
        dl = tmp / "download"
        dl.mkdir()
        what = ["--symbol", "--footprint"] + ([] if args.no_3d else ["--3d"])
        print(f"Downloading {lcsc} with easyeda2kicad ...")
        r = run(cmd + ["--lcsc_id", lcsc, *what, "--output", dl / "part"], "easyeda2kicad", check=False)
        log = (r.stdout + r.stderr).strip()
        if r.returncode != 0 or "[ERROR]" in log:
            fail(f"easyeda2kicad could not get {lcsc}:\n{log}")
elif args.src:
    fail("--from is only for LCSC numbers; give the folder itself as the source")
elif src_path.is_dir():
    dl = src_path
elif src_path.is_file() and zipfile.is_zipfile(src_path):
    dl = tmp / "source"
    safe_extract(src_path, dl)
elif src_path.exists():
    fail(f"{src_path}: not a .zip or a folder")
else:
    fail(f"{args.source}: no such file or folder, and not an LCSC number")

syms = files_in(dl, "*.kicad_sym")
if not syms:
    lib = files_in(dl, "*.lib")
    fail(f"no .kicad_sym in {args.source}" + (" (it has an old KiCad 5 .lib: download the KiCad 6+ format instead)" if lib else ""))

# ---------------------------------------------------------------- 2. symbol
found = {}                                       # name -> (block, header)
for i, f in enumerate(syms):
    up = tmp / f"up{i}.kicad_sym"
    run([CLI, "sym", "upgrade", "--force", "--output", up, f], f"kicad-cli sym upgrade {f.name}")
    text = read(up)
    for n, b in symbol_blocks(text).items():
        found.setdefault(n, (b, lib_header(text)))
if lcsc and not args.source_symbol:
    hits = [n for n, (b, _) in found.items() if (get_prop(b, "LCSC Part") or "").upper() == lcsc]
    old_sym = pick("symbol", hits if hits else list(found), None, "--source-symbol")
else:
    old_sym = pick("symbol", list(found), args.source_symbol, "--source-symbol")
sym_block, sym_header = found[old_sym]
if re.search(r'\(extends\s', sym_block):
    fail(f"symbol {old_sym} is derived from another symbol (extends); add it with the Symbol Editor instead")

old_fp = (get_prop(sym_block, "Footprint") or "").split(":", 1)[-1]
SYMNAME = check_item_name("symbol", args.symbol_name or old_sym)

# ---------------------------------------------------------------- 3. footprint
mods = {m.stem: m for m in files_in(dl, "*.kicad_mod")}
if args.source_footprint:
    old_fp = pick("footprint", list(mods), args.source_footprint, "--source-footprint")
elif old_fp not in mods:
    old_fp = pick("footprint", list(mods), None, "--source-footprint")
fp_src = mods[old_fp]
FPNAME = check_item_name("footprint", args.footprint_name or old_fp)
fp_target = fp_dir / f"{FPNAME}.kicad_mod"

reuse_fp = False
if fp_target.exists():
    if args.use_existing_footprint:
        reuse_fp = True
    elif not args.overwrite:
        fail(f"{FPLIB}:{FPNAME} already exists. Use --footprint-name to pick another name, "
             "--use-existing-footprint to link to it, or --overwrite to replace it.")

fp_text, model_files, notes = None, {}, []
if not reuse_fp:
    one = tmp / "fp_src.pretty"
    one.mkdir()
    shutil.copyfile(fp_src, one / fp_src.name)
    up_dir = tmp / "fp_up.pretty"
    r = run([CLI, "fp", "upgrade", "--force", "--output", up_dir, one], "kicad-cli fp upgrade", check=False)
    upgraded = up_dir / fp_src.name
    if r.returncode != 0 or not upgraded.is_file():
        fail(f"kicad-cli could not convert footprint {fp_src.name}:\n{r.stdout}{r.stderr}")
    fp_text = read(upgraded)

    m = re.search(r'\(footprint\s+' + STR, fp_text)
    if not m:
        fail(f"unexpected footprint format in {upgraded}")
    fp_text = fp_text[:m.start()] + f'(footprint "{FPNAME}"' + fp_text[m.end():]
    if (get_prop(fp_text, "Value") or "").split(":")[-1] == old_fp:
        fp_text, _ = set_prop(fp_text, "Value", FPNAME)

    # ------------------------------------------------------------ 3D model
    blocks = [(s, e) for s, e in top_blocks(fp_text) if re.match(r"\(model\s", fp_text[s:])]
    ref_stem = ref_ext = None
    if blocks:
        mm = MODEL_HEAD.match(fp_text, blocks[0][0])
        ref = (mm.group(1) or mm.group(2)).replace("\\", "/")
        ref_stem, ref_ext = Path(ref).stem, Path(ref).suffix.lower()
    src_models = files_in(dl, "*")
    src_models = [f for f in src_models if f.suffix.lower() in MODEL_EXTS]
    if args.no_3d:
        files = []
    elif extra_models:
        files = extra_models
    elif ref_stem and any(f.stem == ref_stem for f in src_models):
        files = [f for f in src_models if f.stem == ref_stem]
    else:
        stems = sorted({f.stem for f in src_models})
        if len(stems) > 1:
            fail(f"the source has several 3D models ({', '.join(stems)}); pick one with --model FILE")
        files = src_models
    # keep one file per extension
    files = list({f.suffix.lower(): f for f in files}.values())

    if files:
        MODEL = check_item_name("3D model", args.model_name or files[0].stem)
        model_files = {f: model_dir / f"{MODEL}{f.suffix.lower()}" for f in files}
        exts = [f.suffix.lower() for f in files]
        use_ext = ref_ext if ref_ext in exts else next(e for e in MODEL_EXTS if e in exts)
        new_path = f"{URI}{FPLIB}.3dshapes/{MODEL}{use_ext}"
        if blocks:
            s, e = blocks[0]
            fp_text = fp_text[:s] + MODEL_HEAD.sub(lambda _: f'(model "{new_path}"', fp_text[s:e], count=1) + fp_text[e:]
            for s2, e2 in reversed(blocks[1:]):
                fp_text = fp_text[:s2].rstrip(" \t") + fp_text[e2:].lstrip("\r\n")
        else:
            end = fp_text.rstrip().rfind(")")
            fp_text = (fp_text[:end].rstrip() + f'\n\t(model "{new_path}"\n'
                       "\t\t(offset\n\t\t\t(xyz 0 0 0)\n\t\t)\n\t\t(scale\n\t\t\t(xyz 1 1 1)\n\t\t)\n"
                       "\t\t(rotate\n\t\t\t(xyz 0 0 0)\n\t\t)\n\t)\n" + fp_text[end:])
            notes.append("the footprint had no 3D model; one was added at offset 0 / rotation 0. "
                         "Check it in the Footprint Editor's 3D view and adjust if it does not sit on the pads.")
        for src, dst in model_files.items():
            if dst.exists() and not args.overwrite and not filecmp.cmp(src, dst, shallow=False):
                fail(f"{dst.relative_to(ROOT)} already exists with different content. "
                     "Use --model-name to pick another name, or --overwrite.")
    else:
        if blocks:
            for s, e in reversed(blocks):
                fp_text = fp_text[:s].rstrip(" \t") + fp_text[e:].lstrip("\r\n")
        if not args.no_3d:
            notes.append("no 3D model file in the source, so the footprint has none. "
                         "Add one with --model FILE (e.g. the STEP from the manufacturer or SnapMagic).")

# ---------------------------------------------------------------- symbol
if SYMNAME != old_sym:
    sym_block = rename_symbol(sym_block, old_sym, SYMNAME)
if get_prop(sym_block, "Value") == old_sym:
    sym_block, _ = set_prop(sym_block, "Value", SYMNAME)
sym_block, ok = set_prop(sym_block, "Footprint", f"{FPLIB}:{FPNAME}")
if not ok:
    fail(f"symbol {old_sym} has no Footprint field")

existing = {}
if sym_path.exists():
    lib_text = read(sym_path)
    existing = symbol_blocks(lib_text)
    sym_header = lib_header(lib_text)
if SYMNAME in existing and not args.overwrite:
    fail(f"{SYMLIB}:{SYMNAME} already exists. Use --symbol-name to pick another name, or --overwrite.")
items = {**existing, SYMNAME: sym_block}
merged = tmp / "merged.kicad_sym"
body = "\n\t".join(items[n] for n in sorted(items, key=str.lower))
write(merged, sym_header.rstrip() + "\n\t" + body + "\n)\n")
final_sym = tmp / f"{SYMLIB}.kicad_sym"
run([CLI, "sym", "upgrade", "--force", "--output", final_sym, merged], "kicad-cli check of the merged symbol library")
got = set(symbol_blocks(read(final_sym)))
if got != set(items):
    fail(f"kicad-cli wrote symbols {sorted(got)}, expected {sorted(items)}")

stock = SYMLIB.removeprefix(PREFIX + "_")
stock_hit = next((d / f"{stock}.kicad_sym" for d in stock_symbol_dirs()
                  if (d / f"{stock}.kicad_sym").is_file()
                  and re.search(r'\(symbol\s+"' + re.escape(SYMNAME) + r'"', read(d / f"{stock}.kicad_sym"))), None)

# ---------------------------------------------------------------- plan
rel = lambda p: p.relative_to(ROOT).as_posix()
print(f"\n{lcsc or src_path.name}:")
print(f"  symbol     {old_sym}  ->  {SYMLIB}:{SYMNAME}   ({rel(sym_path)}{', new library' if not sym_path.exists() else ''})")
if reuse_fp:
    print(f"  footprint  using the existing {FPLIB}:{FPNAME}")
else:
    print(f"  footprint  {old_fp}  ->  {FPLIB}:{FPNAME}   ({rel(fp_target)}{', new library' if not fp_dir.exists() else ''})")
    for src, dst in model_files.items():
        print(f"  3D model   {src.name}  ->  {rel(dst)}")
    if not model_files:
        print("  3D model   none")
table_adds = []
for proj in PROJECTS:
    for table, nick, uri in (("sym-lib-table", SYMLIB, f"{URI}{SYMLIB}.kicad_sym"),
                             ("fp-lib-table", FPLIB, f"{URI}{FPLIB}.pretty")):
        t = proj / table
        if not t.exists() or f'(name "{nick}")' not in read(t):
            table_adds.append((t, nick, uri))
for t, nick, _ in table_adds:
    print(f"  table      add {nick} to {rel(t)}")
for n in notes:
    print(f"\nnote: {n}")
if stock_hit:
    print(f"\nnote: KiCad's stock library already has {stock}:{SYMNAME}. If it fits, use that instead (and skip this).")

if args.dry_run:
    print("\nDry run: nothing was changed.")
    shutil.rmtree(tmp, ignore_errors=True)
    sys.exit(0)

# ---------------------------------------------------------------- write
write(sym_path, read(final_sym))
if not reuse_fp:
    write(fp_target, fp_text)
    for src, dst in model_files.items():
        dst.parent.mkdir(parents=True, exist_ok=True)
        if not (dst.exists() and dst.resolve() == src.resolve()):   # --model may point at the repo's own file
            shutil.copyfile(src, dst)
for t, nick, uri in table_adds:
    kind = "sym_lib_table" if t.name == "sym-lib-table" else "fp_lib_table"
    text = read(t) if t.exists() else f"({kind}\n  (version 7)\n)\n"
    end = text.rstrip().rfind(")")
    line = f'  (lib (name "{nick}")(type "KiCad")(uri "{uri}")(options "")(descr ""))\n'
    write(t, text[:end].rstrip("\n") + "\n" + line + text[end:])
if args.vendor:
    vdir = LIBDIR / "vendor" / SYMNAME
    shutil.copytree(dl, vdir, dirs_exist_ok=True)
    for m in extra_models:
        shutil.copyfile(m, vdir / m.name)
    print(f"original files kept in {rel(vdir)}")
shutil.rmtree(tmp, ignore_errors=True)

print("\nDone.")
if CHECKER.is_file():
    print("Running the portability check:\n")
    subprocess.run([sys.executable, str(CHECKER)])
print("\nNext: check the pin numbers against the datasheet, place the part, then commit:\n"
      "    git add hardware/libraries hardware/projects/*/sym-lib-table hardware/projects/*/fp-lib-table")
