#!/usr/bin/env python3
"""Add an LCSC/EasyEDA part to the ATG_ libraries (KLC layout, KiCad 10).

Downloads the part with easyeda2kicad and puts its pieces where they belong:
    symbol     -> hardware/libraries/ATG_<symbol-lib>.kicad_sym
    footprint  -> hardware/libraries/ATG_<footprint-lib>.pretty/<footprint>.kicad_mod
    3D models  -> hardware/libraries/ATG_<footprint-lib>.3dshapes/<model>.wrl/.step
It links them with portable paths (symbol Footprint field = ATG_<footprint-lib>:<footprint>,
3D model = ${KIPRJMOD}/../../libraries/...), adds any new library to every project's
library tables, and runs the portability check.

Names default to what EasyEDA calls the symbol, footprint and 3D model; each one can be
overridden. Run from the repository root:

    python hardware/tools/add_part.py C2874697 --symbol-lib Transistor_FET --footprint-lib Package_TO_SOT_SMD --dry-run
    python hardware/tools/add_part.py C2874697 --symbol-lib Transistor_FET --footprint-lib Package_TO_SOT_SMD \\
        --symbol-name BSS138 --footprint-name SOT-23 --model-name SOT-23 --create-libs

Needs easyeda2kicad (pipx install easyeda2kicad) and kicad-cli from KiCad 10 (set
KICAD_CLI if it is not found). Close the Symbol and Footprint Editors first. Never runs git.
"""
import argparse
import filecmp
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

PREFIX = "ATG"
URI = "${KIPRJMOD}/../../libraries/"
ROOT = Path.cwd()
HW = ROOT / "hardware"
LIBDIR = HW / "libraries"
CHECKER = HW / "tools" / "check_kicad_portability.py"
MODEL_EXTS = (".wrl", ".step", ".stp")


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


# ---------------------------------------------------------------- arguments
ap = argparse.ArgumentParser(
    description="Add an LCSC/EasyEDA part to the ATG_ KiCad libraries.",
    epilog="Names left out keep EasyEDA's names. Run from the repository root.")
ap.add_argument("lcsc_id", help="LCSC part number, e.g. C2874697")
ap.add_argument("--symbol-lib", required=True, metavar="CATEGORY",
                help="symbol library, e.g. Transistor_FET (ATG_ is added if missing)")
ap.add_argument("--footprint-lib", required=True, metavar="PACKAGE",
                help="footprint library, e.g. Package_TO_SOT_SMD (ATG_ is added if missing)")
ap.add_argument("--symbol-name", help="symbol name (default: EasyEDA's, usually the part number)")
ap.add_argument("--footprint-name", help="footprint name (default: EasyEDA's package name)")
ap.add_argument("--model-name", help="3D model file name, without extension (default: EasyEDA's)")
ap.add_argument("--from", dest="src", metavar="DIR",
                help="use an existing easyeda2kicad download in DIR instead of downloading")
ap.add_argument("--create-libs", action="store_true",
                help="allow creating a symbol or footprint library that does not exist yet")
ap.add_argument("--use-existing-footprint", action="store_true",
                help="if the footprint name already exists in the library, link to it and skip the download's")
ap.add_argument("--no-3d", action="store_true", help="do not add a 3D model")
ap.add_argument("--vendor", action="store_true",
                help="also keep the raw download in hardware/libraries/vendor/<symbol name>/")
ap.add_argument("--overwrite", action="store_true",
                help="replace a symbol, footprint or 3D model of the same name")
ap.add_argument("--dry-run", action="store_true", help="show what would happen, change nothing")
args = ap.parse_args()

lcsc = args.lcsc_id.strip().upper()
if not re.fullmatch(r"C\d+", lcsc):
    fail(f"{args.lcsc_id!r} does not look like an LCSC part number (C followed by digits)")
SYMLIB, FPLIB = lib_name(args.symbol_lib), lib_name(args.footprint_lib)
for n in (SYMLIB, FPLIB):
    if not re.fullmatch(r"[A-Za-z0-9_.+-]+", n):
        fail(f"library name {n!r}: use letters, digits, _ . + - only (like KiCad's stock names)")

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

# projects whose tables already use the shared libraries folder
PROJECTS = [p.parent for p in sorted((HW / "projects").glob("*/sym-lib-table"))
            if URI in read(p)]
if not PROJECTS:
    fail("no project under hardware/projects has a sym-lib-table that uses " + URI)

tmp = Path(tempfile.mkdtemp(prefix="add_part_"))

# ---------------------------------------------------------------- 1. download
if args.src:
    dl = Path(args.src).expanduser()
    if not dl.is_dir():
        fail(f"--from {dl}: not a folder")
else:
    exe = shutil.which("easyeda2kicad")
    cmd = [exe] if exe else None
    if not cmd:
        try:
            import importlib.util
            if importlib.util.find_spec("easyeda2kicad"):
                cmd = [sys.executable, "-m", "easyeda2kicad"]
        except Exception:
            pass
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

syms = sorted(dl.glob("*.kicad_sym"))
if not syms:
    fail(f"no .kicad_sym in {dl}")

# ---------------------------------------------------------------- 2. symbol
src_sym = None
for f in syms:                       # easyeda files may hold earlier imports too: pick by LCSC Part
    up = tmp / f"up_{f.stem}.kicad_sym"
    run([CLI, "sym", "upgrade", "--force", "--output", up, f], f"kicad-cli sym upgrade {f.name}")
    text = read(up)
    blocks = symbol_blocks(text)
    hit = [n for n, b in blocks.items() if (get_prop(b, "LCSC Part") or "").upper() == lcsc]
    if not hit and len(blocks) == 1 and len(syms) == 1:
        hit = list(blocks)
    if len(hit) > 1:
        fail(f"{f.name} has several symbols for {lcsc}: {', '.join(hit)}")
    if hit:
        src_sym, sym_header = (hit[0], blocks[hit[0]]), lib_header(text)
        break
if not src_sym:
    fail(f"no symbol for {lcsc} found in {', '.join(f.name for f in syms)}")
old_sym, sym_block = src_sym

old_fp_ref = get_prop(sym_block, "Footprint") or ""
old_fp = old_fp_ref.split(":", 1)[-1]
SYMNAME = check_item_name("symbol", args.symbol_name or old_sym)

# ---------------------------------------------------------------- 3. footprint
pretties = sorted(dl.glob("*.pretty"))
fp_src = next((p / f"{old_fp}.kicad_mod" for p in pretties if (p / f"{old_fp}.kicad_mod").is_file()), None)
if fp_src is None:
    mods = [m for p in pretties for m in p.glob("*.kicad_mod")]
    if len(mods) == 1:
        fp_src = mods[0]
        old_fp = fp_src.stem
if fp_src is None:
    fail(f"footprint {old_fp!r} (from the symbol's Footprint field) not found in {dl}")
FPNAME = check_item_name("footprint", args.footprint_name or old_fp)
fp_target = fp_dir / f"{FPNAME}.kicad_mod"

reuse_fp = False
if fp_target.exists():
    if args.use_existing_footprint:
        reuse_fp = True
    elif not args.overwrite:
        fail(f"{FPLIB}:{FPNAME} already exists. Use --footprint-name to pick another name, "
             "--use-existing-footprint to link to it, or --overwrite to replace it.")

fp_text = model_files = None
MODEL = None
if not reuse_fp:
    up_dir = tmp / "fp_up.pretty"
    one = tmp / "fp_src.pretty"
    one.mkdir()
    shutil.copyfile(fp_src, one / fp_src.name)
    r = run([CLI, "fp", "upgrade", "--force", "--output", up_dir, one], "kicad-cli fp upgrade", check=False)
    upgraded = up_dir / fp_src.name
    if r.returncode != 0 or not upgraded.is_file():
        fail(f"kicad-cli could not convert footprint {fp_src.name}:\n{r.stdout}{r.stderr}")
    fp_text = read(upgraded)

    # name: (footprint "lib:OLD" ...) -> (footprint "NEW"; Value field follows if it was the old name
    m = re.search(r'\(footprint\s+' + STR, fp_text)
    if not m:
        fail(f"unexpected footprint format in {upgraded}")
    fp_text = fp_text[:m.start()] + f'(footprint "{FPNAME}"' + fp_text[m.end():]
    if (get_prop(fp_text, "Value") or "").split(":")[-1] == old_fp:
        fp_text, _ = set_prop(fp_text, "Value", FPNAME)

    # 3D model
    models = [(s, e) for s, e in top_blocks(fp_text) if re.match(r"\(model\s", fp_text[s:])]
    shapes = [d for d in dl.glob("*.3dshapes") if d.is_dir()]
    if models:
        s, e = models[0]
        mm = re.match(r'\(model\s+(?:' + STR + r'|([^\s()]+))', fp_text[s:e])
        old_model_path = mm.group(1) or mm.group(2)
        old_model = Path(old_model_path.replace("\\", "/")).stem
        ext = Path(old_model_path).suffix.lower() or ".wrl"
        files = [f for d in shapes for f in d.iterdir()
                 if f.stem == old_model and f.suffix.lower() in MODEL_EXTS]
        if args.no_3d or not files:
            if not args.no_3d:
                print(f"note: no 3D model file for {old_model!r} in the download; footprint added without one")
            for s2, e2 in reversed(models):
                fp_text = fp_text[:s2].rstrip(" \t") + fp_text[e2:].lstrip("\r\n")  # drop dangling path
        else:
            MODEL = check_item_name("3D model", args.model_name or old_model)
            model_files = {f: model_dir / f"{MODEL}{f.suffix.lower()}" for f in files}
            exts = {f.suffix.lower() for f in files}
            use_ext = ext if ext in exts else sorted(exts)[0]
            new_path = f"{URI}{FPLIB}.3dshapes/{MODEL}{use_ext}"
            fp_text = fp_text[:s] + re.sub(r'\(model\s+(?:' + STR + r'|[^\s()]+)',
                                           lambda _: f'(model "{new_path}"', fp_text[s:e], count=1) + fp_text[e:]
            for src, dst in model_files.items():
                if dst.exists() and not args.overwrite and not filecmp.cmp(src, dst, shallow=False):
                    fail(f"{dst.relative_to(ROOT)} already exists with different content. "
                         "Use --model-name to pick another name, or --overwrite.")

# symbol: rename, link footprint, Value follows the name if it was the old name
sym_block = rename_symbol(sym_block, old_sym, SYMNAME) if SYMNAME != old_sym else sym_block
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

# stock library hint (KLC: use KiCad's own parts when they exist)
stock_hits = [d / f"{args.symbol_lib.removeprefix(PREFIX + '_')}.kicad_sym" for d in stock_symbol_dirs()]
stock_hit = next((p for p in stock_hits if p.is_file() and re.search(
    r'\(symbol\s+"' + re.escape(SYMNAME) + r'"', read(p))), None)

# ---------------------------------------------------------------- plan
rel = lambda p: p.relative_to(ROOT).as_posix()
print(f"\n{lcsc}:")
print(f"  symbol     {old_sym}  ->  {SYMLIB}:{SYMNAME}   ({rel(sym_path)}{', new library' if not sym_path.exists() else ''})")
if reuse_fp:
    print(f"  footprint  using the existing {FPLIB}:{FPNAME}")
else:
    print(f"  footprint  {old_fp}  ->  {FPLIB}:{FPNAME}   ({rel(fp_target)}{', new library' if not fp_dir.exists() else ''})")
    if model_files:
        for src, dst in model_files.items():
            print(f"  3D model   {src.name}  ->  {rel(dst)}")
    else:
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
if stock_hit:
    print(f"\nnote: KiCad's stock library already has {stock_hit.stem}:{SYMNAME}. "
          "If it fits, use that instead (and skip this).")

if args.dry_run:
    print("\nDry run: nothing was changed.")
    shutil.rmtree(tmp, ignore_errors=True)
    sys.exit(0)

# ---------------------------------------------------------------- write
write(sym_path, read(final_sym))
if not reuse_fp:
    write(fp_target, fp_text)
    for src, dst in (model_files or {}).items():
        dst.parent.mkdir(parents=True, exist_ok=True)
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
    print(f"raw download kept in {rel(vdir)}")
shutil.rmtree(tmp, ignore_errors=True)

print("\nDone.")
if CHECKER.is_file():
    print("Running the portability check:\n")
    subprocess.run([sys.executable, str(CHECKER)])
print("\nNext: check the pin numbers against the datasheet, place the part, then commit:\n"
      "    git add hardware/libraries hardware/projects/*/sym-lib-table hardware/projects/*/fp-lib-table")
