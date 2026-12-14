#!/usr/bin/env python3
"""Move arraypcb's own libraries into the shared ATG_ libraries (KLC layout, KiCad 10).

Before: hardware/projects/arraypcb/{Symbols, Footprints, 3D_Models} with project-local
nicknames (easyeda2kicad, MotherBoard, MIC4127YML-TR, SSM-120-..., Original).
After:  everything the schematic and the PCB use lives in hardware/libraries/ATG_*, both
projects have the same library tables, and the local folders are gone.

What it does (nothing else; the board's copper, placement and nets are not touched):
  symbols    74HC595D,118            -> ATG_74xx            (new)
             CC0805KRX7R9BB104       -> ATG_Device          (new)
             transducer (was the stock Device:Speaker_Ultrasound)
                                     -> ATG_Device:<TR_SYMBOL> (new, same drawing and pins)
             MIC4127YML-TR           -> ATG_Driver_FET      (already there, same pins)
             SSM-120-X-DV-A-K-XX     -> ATG_Connector       (already there, same pins)
  footprints C0805                   -> ATG_Capacitor_SMD   (new)
             SOIC-16_L9.9-W3.9-P1.27-LS6.0-BL -> ATG_Package_SO (new)
             TRANSDUCER              -> ATG_Buzzer_Beeper:<TR_FOOTPRINT> (new, no 3D model)
             MLF-8_ML_MCH-M          -> ATG_Package_DFN_QFN (replaces the copy there: same pads, adds its 3D model)
             SMC_L6.9-W5.9-LS7.9-BI  -> ATG_Diode_SMD       (already there, same pads)
  3D models  3D_Models/*             -> ATG_<lib>.3dshapes/
  schematic  lib_id, embedded symbol cache, Footprint fields renamed to the ATG_ names;
             transducers get the new footprint (the one the PCB already uses) and value
  PCB        footprint library links and 3D model paths renamed to the ATG_ names
  tables     identical sym-lib-table / fp-lib-table for fpgapcb and arraypcb
  removed    arraypcb/Symbols, arraypcb/Footprints, arraypcb/3D_Models, and the unused
             loose BGA-256_...kicad_mod in both project folders

Run from the repository root with KiCad closed:
    python arraypcb_libraries.py --dry-run
    python arraypcb_libraries.py
Needs kicad-cli from KiCad 10 (set KICAD_CLI if it is not found). Never runs git;
undo with:  git checkout -- hardware && git clean -fd hardware/libraries
"""
import collections
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

# ---------------------------------------------------------------- names you may change
TR_SYMBOL = "Transducer_Ultrasonic_40kHz"             # ATG_Device:<this>
TR_VALUE = "40kHz 10mm Ultrasonic Transducer"         # Value shown on the schematic / BOM
TR_DESCRIPTION = "Ultrasonic transducer, 40 kHz, 10 mm diameter, 2 pins"
TR_FOOTPRINT = "Transducer_Ultrasonic_D10.0mm_P5.00mm"  # ATG_Buzzer_Beeper:<this>

# ---------------------------------------------------------------- layout
DRY = "--dry-run" in sys.argv
ROOT = Path.cwd()
HW = ROOT / "hardware"
LIBDIR = HW / "libraries"
ARR = HW / "projects" / "arraypcb"
FPGA = HW / "projects" / "fpgapcb"
PROJECTS = [FPGA, ARR]
URI = "${KIPRJMOD}/../../libraries/"
SCH_ROOT = ARR / "main_array_board.kicad_sch"
PCB = ARR / "main_array_board.kicad_pcb"
LOOSE = "BGA-256_17.0x17.0mm_Layout16x16_P1.0mm_Ball0.5mm_Pad0.4mm_NSMD.kicad_mod"

TR_OLD = "Device:Speaker_Ultrasound"
# schematic lib_id -> (ATG library, symbol name, Footprint field in the library symbol)
SYMBOLS = {
    TR_OLD: ("ATG_Device", TR_SYMBOL, f"ATG_Buzzer_Beeper:{TR_FOOTPRINT}"),
    "easyeda2kicad:CC0805KRX7R9BB104": ("ATG_Device", "CC0805KRX7R9BB104", "ATG_Capacitor_SMD:C0805"),
    "easyeda2kicad:74HC595D,118": ("ATG_74xx", "74HC595D,118",
                                   "ATG_Package_SO:SOIC-16_L9.9-W3.9-P1.27-LS6.0-BL"),
    "MIC4127YML-TR:MIC4127YML-TR": ("ATG_Driver_FET", "MIC4127YML-TR", None),        # existing
    "SSM-120-X-DV-A-K-XX:SSM-120-X-DV-A-K-XX": ("ATG_Connector", "SSM-120-X-DV-A-K-XX", None),  # existing
}
# footprints: old reference (PCB and/or schematic) -> new reference
FP_MAP = {
    "MotherBoard:TRANSDUCER": f"ATG_Buzzer_Beeper:{TR_FOOTPRINT}",
    "easyeda2kicad:C0805": "ATG_Capacitor_SMD:C0805",
    "easyeda2kicad:SOIC-16_L9.9-W3.9-P1.27-LS6.0-BL": "ATG_Package_SO:SOIC-16_L9.9-W3.9-P1.27-LS6.0-BL",
    "MotherBoard:MLF-8_ML_MCH-M": "ATG_Package_DFN_QFN:MLF-8_ML_MCH-M",
    "MotherBoard:SMC_L6.9-W5.9-LS7.9-BI": "ATG_Diode_SMD:SMC_L6.9-W5.9-LS7.9-BI",
    "SSM-120-X-DV-A-K-XX:SAMTEC_SSM-120-X-DV-A-K-XX": "ATG_Connector:SAMTEC_SSM-120-X-DV-A-K-XX",
    "MLF-8_ML_MCH": "ATG_Package_DFN_QFN:MLF-8_ML_MCH",
}
# footprint files to write: (source in arraypcb/Footprints, new library, new name, model file or None)
FP_FILES = [
    ("MotherBoard.pretty/TRANSDUCER.kicad_mod", "ATG_Buzzer_Beeper", TR_FOOTPRINT, None),
    ("easyeda2kicad.pretty/C0805.kicad_mod", "ATG_Capacitor_SMD", "C0805", "C0805_L2.0-W1.3-H1.3.wrl"),
    ("easyeda2kicad.pretty/SOIC-16_L9.9-W3.9-P1.27-LS6.0-BL.kicad_mod", "ATG_Package_SO",
     "SOIC-16_L9.9-W3.9-P1.27-LS6.0-BL", "SOIC-16_L9.9-W3.9-H1.8-LS6.0-P1.27.wrl"),
    ("MotherBoard.pretty/MLF-8_ML_MCH-M.kicad_mod", "ATG_Package_DFN_QFN", "MLF-8_ML_MCH-M",
     "MLF-8_2x2_MIC4127.wrl"),
]
# 3D_Models file -> ATG library (.3dshapes); files already there with the same name are kept
MODELS = {
    "C0805_L2.0-W1.3-H1.3.step": "ATG_Capacitor_SMD",
    "C0805_L2.0-W1.3-H1.3.wrl": "ATG_Capacitor_SMD",
    "SOIC-16_L9.9-W3.9-H1.8-LS6.0-P1.27.step": "ATG_Package_SO",
    "SOIC-16_L9.9-W3.9-H1.8-LS6.0-P1.27.wrl": "ATG_Package_SO",
    "MLF-8_2x2_MIC4127.wrl": "ATG_Package_DFN_QFN",
    "SMC_L6.9-W5.9-H2.1-LS7.9.wrl": "ATG_Diode_SMD",
    "SSM-120-S-DV-A-TR.stp": "ATG_Connector",
}
# 3D model paths on the PCB: old path -> new path (matched on the path string)
PCB_MODELS = {f"${{KIPRJMOD}}/3D_Models/{f}": f"{URI}{lib}.3dshapes/{f}" for f, lib in MODELS.items()}
PCB_MODEL_SUFFIX = {   # absolute paths left in the PCB by other machines, matched on the file name
    "SMC_L6.9-W5.9-H2.1-LS7.9.step": f"{URI}ATG_Diode_SMD.3dshapes/SMC_L6.9-W5.9-H2.1-LS7.9.step",
}
OLD_NICKS = {"easyeda2kicad", "MotherBoard", "MIC4127YML-TR", "SSM-120-X-DV-A-K-XX",
             "SSM-120-S-DV-A-TR", "Original"}


# ---------------------------------------------------------------- helpers
def fail(msg):
    sys.exit(f"ERROR: {msg}\nNothing was changed.")


def read(p):
    with open(p, encoding="utf-8", newline="") as f:
        return f.read()


def write(p, text):
    Path(p).parent.mkdir(parents=True, exist_ok=True)
    with open(p, "w", encoding="utf-8", newline="") as f:
        f.write(text)


def block_end(text, start):
    """index just past the s-expression that opens at text[start] == '('"""
    depth, inq, k = 0, False, start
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
        elif c == ")":
            depth -= 1
            if depth == 0:
                return k + 1
        k += 1
    raise ValueError("unbalanced s-expression")


def children(text, start=None):
    """(start, end) of the direct child lists of the s-expression at start (default: outermost)"""
    s = text.index("(") if start is None else start
    end = block_end(text, s)
    out, k, inq = [], s + 1, False
    while k < end - 1:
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
            e = block_end(text, k)
            out.append((k, e))
            k = e
            continue
        k += 1
    return out


SYM = re.compile(r'\(symbol\s+"((?:[^"\\]|\\.)*)"')
STR = r'"((?:[^"\\]|\\.)*)"'


def symbol_blocks(text, start=None):
    res = {}
    for s, e in children(text, start):
        m = SYM.match(text, s)
        if m:
            res[m.group(1)] = (s, e)
    return res


def lib_header(text):
    for s, _ in children(text):
        if SYM.match(text, s):
            return text[:s]
    return text[:text.rstrip().rfind(")")]


def set_prop(block, key, value):
    pat = re.compile(r'(\(property\s+"' + re.escape(key) + r'"\s+)' + STR)
    if not pat.search(block):
        raise ValueError(f"no {key} field")
    return pat.sub(lambda m: m.group(1) + '"' + value + '"', block, count=1)


def rename_symbol(block, old, new):
    block = re.sub(r'(\(symbol\s+")' + re.escape(old) + r'(_\d+_\d+")', lambda m: m.group(1) + new + m.group(2), block)
    return re.sub(r'^\(symbol\s+"' + re.escape(old) + '"', lambda _: f'(symbol "{new}"', block, count=1)


def pins(block):
    """{number: (type, x, y, angle)} with numbers normalised"""
    res = {}
    for m in re.finditer(r'\(pin\s+(\w+)\s+\w+\s*\(at\s+([-\d.]+)\s+([-\d.]+)(?:\s+([-\d.]+))?\)', block):
        e = block_end(block, m.start())
        num = re.search(r'\(number\s+' + STR, block[m.start():e]).group(1)
        res[num] = (m.group(1), float(m.group(2)), float(m.group(3)), float(m.group(4) or 0))
    return res


def find_cli():
    cands = [os.environ.get("KICAD_CLI"), shutil.which("kicad-cli"), "/usr/bin/kicad-cli",
             "/Applications/KiCad/KiCad.app/Contents/MacOS/kicad-cli"]
    pf = Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "KiCad"
    if pf.is_dir():
        cands += [str(p / "bin" / "kicad-cli.exe") for p in sorted(pf.iterdir(), reverse=True)]
    return next((c for c in cands if c and Path(c).is_file()), None)


def cli(*args):
    r = subprocess.run([CLI, *map(str, args)], capture_output=True, text=True)
    if r.returncode != 0:
        fail(f"kicad-cli {' '.join(map(str, args))} failed:\n{r.stdout}{r.stderr}")
    return r


def erc_counts():
    out = Path(tempfile.mkdtemp()) / "erc.json"
    subprocess.run([CLI, "sch", "erc", "--format", "json", "--severity-all", "--output", str(out), str(SCH_ROOT)],
                   capture_output=True, text=True)
    if not out.exists():
        return None
    c = collections.Counter()
    for sheet in json.loads(read(out)).get("sheets", []):
        for v in sheet.get("violations", []):
            t = v.get("type", "")
            if "lib" in t or "footprint" in t:
                c[t] += 1
    return c


def rel(p):
    return Path(p).relative_to(ROOT).as_posix()


# ---------------------------------------------------------------- preconditions
if not LIBDIR.is_dir() or not ARR.is_dir():
    fail("run this from the repository root (the folder that contains hardware/)")
if not (ARR / "Symbols").is_dir():
    print("arraypcb/Symbols is gone already: nothing to do.")
    sys.exit(0)
CLI = find_cli()
if not CLI:
    fail("kicad-cli not found. Install KiCad 10, or set KICAD_CLI to the kicad-cli executable.")
ver = cli("version").stdout.strip()
if not ver.startswith("10."):
    fail(f"kicad-cli reports version {ver!r}; this script is for KiCad 10")
for f, *_ in FP_FILES:
    if not (ARR / "Footprints" / f).is_file():
        fail(f"expected {rel(ARR / 'Footprints' / f)}")
for f in MODELS:
    if not (ARR / "3D_Models" / f).is_file():
        fail(f"expected {rel(ARR / '3D_Models' / f)}")
for lib, name in [("ATG_Driver_FET", "MIC4127YML-TR"), ("ATG_Connector", "SSM-120-X-DV-A-K-XX")]:
    if name not in symbol_blocks(read(LIBDIR / f"{lib}.kicad_sym")):
        fail(f"{lib} has no symbol {name}")
for ref in ["ATG_Diode_SMD:SMC_L6.9-W5.9-LS7.9-BI", "ATG_Connector:SAMTEC_SSM-120-X-DV-A-K-XX",
            "ATG_Package_DFN_QFN:MLF-8_ML_MCH"]:
    lib, name = ref.split(":")
    if not (LIBDIR / f"{lib}.pretty" / f"{name}.kicad_mod").is_file():
        fail(f"expected footprint {ref}")

SHEETS = sorted(ARR.glob("*.kicad_sch"))
sch_text = {p: read(p) for p in SHEETS}
pcb_text = read(PCB)
tmp = Path(tempfile.mkdtemp(prefix="arraypcb_"))
notes = []

# every lib_id the schematics use must be mapped, stock, or power
used = collections.Counter(m for t in sch_text.values() for m in re.findall(r'\(lib_id\s+"([^"]*)"\)', t))
for ref in used:
    if ref.split(":")[0] in OLD_NICKS and ref not in SYMBOLS:
        fail(f"the schematics use {ref}, which this script does not know where to put")

# ---------------------------------------------------------------- 1. symbols
caches = collections.defaultdict(list)      # old lib_id -> [cached block text]
for p, t in sch_text.items():
    ls = re.search(r'\(lib_symbols', t)
    if not ls:
        continue
    for name, (s, e) in symbol_blocks(t, ls.start()).items():
        caches[name].append(t[s:e])

lib_texts = {lib: read(LIBDIR / f"{lib}.kicad_sym") for lib in {v[0] for v in SYMBOLS.values()}
             if (LIBDIR / f"{lib}.kicad_sym").exists()}
additions = collections.defaultdict(dict)    # lib -> {name: block}
for old, (lib, name, fp) in SYMBOLS.items():
    if old not in caches:
        if old in used:
            fail(f"{old} is used but not in any schematic's symbol cache")
        continue
    norm = {" ".join(b.split()) for b in caches[old]}
    if len(norm) > 1:
        notes.append(f"{old}: the sheets carry {len(norm)} different cached copies; the first one was used")
    blk = caches[old][0]
    if fp is None:                           # existing ATG symbol: must have the same pins
        existing = lib_texts[lib]
        s, e = symbol_blocks(existing)[name]
        if pins(existing[s:e]) != pins(blk):
            fail(f"{lib}:{name} does not have the same pins as the {old} placed in the schematic")
        continue
    if lib in lib_texts and name in symbol_blocks(lib_texts[lib]):
        fail(f"{lib} already has a symbol {name}")
    old_name = old.split(":", 1)[1]
    b = re.sub(r'^\(symbol\s+"' + re.escape(old) + '"', lambda _: f'(symbol "{old_name}"', blk, count=1)
    b = rename_symbol(b, old_name, name)
    b = set_prop(b, "Footprint", fp)
    if old == TR_OLD:
        b = set_prop(b, "Value", TR_VALUE)
        b = set_prop(b, "Description", TR_DESCRIPTION)
    additions[lib][name] = b

final_libs = {}                              # lib -> validated text
for lib, items in additions.items():
    if lib in lib_texts:
        text = lib_texts[lib]
        blocks = {n: text[s:e] for n, (s, e) in symbol_blocks(text).items()}
        header = lib_header(text)
    else:
        blocks = {}
        header = '(kicad_symbol_lib\n\t(version 20251024)\n\t(generator "kicad_symbol_editor")\n\t(generator_version "10.0")\n'
    blocks.update(items)
    merged = tmp / f"merged_{lib}.kicad_sym"
    write(merged, header.rstrip() + "\n\t" + "\n\t".join(blocks[n] for n in sorted(blocks, key=str.lower)) + "\n)\n")
    out = tmp / f"{lib}.kicad_sym"
    cli("sym", "upgrade", "--force", "--output", out, merged)
    got = symbol_blocks(read(out))
    if set(got) != set(blocks):
        fail(f"{lib}: kicad-cli wrote {sorted(got)}, expected {sorted(blocks)}")
    final_libs[lib] = read(out)


def library_block(lib, name):
    text = final_libs.get(lib) or lib_texts[lib]
    s, e = symbol_blocks(text)[name]
    return text[s:e]


# ---------------------------------------------------------------- 2. footprints
fp_out = {}                                  # path -> text
for src, lib, name, model in FP_FILES:
    t = read(ARR / "Footprints" / src)
    m = re.search(r'\(footprint\s+' + STR, t)
    old_name = m.group(1)
    t = t[:m.start()] + f'(footprint "{name}"' + t[m.end():]
    t = re.sub(r'(\(property\s+"Value"\s+)"' + re.escape(old_name) + '"', lambda mm: mm.group(1) + f'"{name}"', t, count=1)
    kids = children(t)
    drop = []
    for s, e in kids:
        head = t[s:s + 40]
        if head.startswith("(embedded_files"):
            drop.append((s, e))
        elif head.startswith("(model"):
            path = re.match(r'\(model\s+' + STR, t[s:e]).group(1)
            if model and path.endswith("/" + model):
                continue
            drop.append((s, e))           # missing, embedded, or not wanted (transducer: no 3D for now)
    for s, e in reversed(drop):
        t = t[:s].rstrip(" \t") + t[e:].lstrip("\r\n")
    if model:
        t = re.sub(r'(\(model\s+)"[^"]*/' + re.escape(model) + '"',
                   lambda mm: mm.group(1) + f'"{URI}{lib}.3dshapes/{model}"', t, count=1)
    if lib == "ATG_Buzzer_Beeper" and "(descr" not in t:
        t = t.replace('\t(layer "F.Cu")\n', f'\t(layer "F.Cu")\n\t(descr "{TR_DESCRIPTION}")\n\t(tags "ultrasonic transducer 40kHz")\n', 1)
    dst = LIBDIR / f"{lib}.pretty" / f"{name}.kicad_mod"
    if dst.exists() and lib != "ATG_Package_DFN_QFN":
        fail(f"{rel(dst)} already exists")
    fp_out[dst] = t

model_out = {}                               # dst -> src
for f, lib in MODELS.items():
    dst = LIBDIR / f"{lib}.3dshapes" / f
    if dst.exists():
        continue
    model_out[dst] = ARR / "3D_Models" / f

# ---------------------------------------------------------------- 3. schematics
INST = re.compile(r'\(symbol\s*\(lib_id\s+"([^"]*)"\)')
new_sch = {}
counts = collections.Counter()
for p, t in sch_text.items():
    # (a) cache: replace each mapped cached symbol with the library copy (exact match = no ERC mismatch)
    ls = re.search(r'\(lib_symbols', t)
    if ls:
        for name, (s, e) in sorted(symbol_blocks(t, ls.start()).items(), key=lambda kv: -kv[1][0]):
            if name in SYMBOLS:
                lib, sym, _ = SYMBOLS[name]
                blk = library_block(lib, sym)
                blk = re.sub(r'^\(symbol\s+"' + re.escape(sym) + '"', lambda _: f'(symbol "{lib}:{sym}"', blk, count=1)
                t = t[:s] + blk.replace("\n", "\n\t") + t[e:]
                counts["cached symbols"] += 1
    # (b) placed symbols
    out, k = [], 0
    for m in INST.finditer(t):
        if m.group(1) not in SYMBOLS:
            continue
        s, e = m.start(), block_end(t, m.start())
        b = t[s:e]
        lib, sym, _ = SYMBOLS[m.group(1)]
        b = b.replace(f'(lib_id "{m.group(1)}")', f'(lib_id "{lib}:{sym}")', 1)
        if m.group(1) == TR_OLD:
            b = re.sub(r'(\(property\s+"Footprint"\s+)"[^"]*"', lambda mm: mm.group(1) + f'"ATG_Buzzer_Beeper:{TR_FOOTPRINT}"', b, count=1)
            b = re.sub(r'(\(property\s+"Value"\s+)"Speaker_Ultrasound"', lambda mm: mm.group(1) + f'"{TR_VALUE}"', b, count=1)
        out.append(t[k:s] + b)
        k = e
        counts["placed symbols"] += 1
    t = "".join(out) + t[k:]
    # (c) Footprint fields that still name an old library
    def fpfix(mm):
        new = FP_MAP.get(mm.group(2))
        if new:
            counts["footprint fields"] += 1
            return mm.group(1) + f'"{new}"'
        return mm.group(0)
    t = re.sub(r'(\(property\s+"Footprint"\s+)"([^"]*)"', fpfix, t)
    left = [r for r in re.findall(r'\(lib_id\s+"([^"]*)"\)', t) if r.split(":")[0] in OLD_NICKS]
    left += [r for r in re.findall(r'\(property\s+"Footprint"\s+"([^"]*)"', t) if r.split(":")[0] in OLD_NICKS]
    if left:
        fail(f"{p.name} would still use {sorted(set(left))}")
    if t != sch_text[p]:
        new_sch[p] = t

# ---------------------------------------------------------------- 4. PCB
def pcb_fp(mm):
    new = FP_MAP.get(mm.group(1))
    if new:
        counts["PCB footprint links"] += 1
        return f'(footprint "{new}"'
    return mm.group(0)


new_pcb = re.sub(r'\(footprint\s+"([^"]*)"', pcb_fp, pcb_text)


def pcb_model(mm):
    path = mm.group(1)
    new = PCB_MODELS.get(path) or next((v for k, v in PCB_MODEL_SUFFIX.items() if path.replace("\\", "/").endswith("/" + k)), None)
    if new:
        counts["PCB 3D model paths"] += 1
        return f'(model "{new}"'
    return mm.group(0)


new_pcb = re.sub(r'\(model\s+"([^"]*)"', pcb_model, new_pcb)
pcb_left = sorted(set(re.findall(r'\(footprint\s+"((?:' + "|".join(map(re.escape, OLD_NICKS)) + r'):[^"]*)"', new_pcb)))
pcb_models_left = sorted(set(m for m in re.findall(r'\(model\s+"([^"]*)"', new_pcb)
                             if not m.startswith(URI) and not m.startswith("kicad-embed://") and not m.startswith("${KICAD")))

# ---------------------------------------------------------------- 5. tables
LIB_RE = re.compile(r'\(lib\s+\(name\s+"([^"]+)"\)\s*\(type\s+"[^"]+"\)\s*\(uri\s+"([^"]+)"\)')
sym_libs, fp_libs = set(), set()
for proj in PROJECTS:
    for n, _ in LIB_RE.findall(read(proj / "sym-lib-table")):
        if n.startswith("ATG_"):
            sym_libs.add(n)
    for n, _ in LIB_RE.findall(read(proj / "fp-lib-table")):
        if n.startswith("ATG_"):
            fp_libs.add(n)
sym_libs |= {v[0] for v in SYMBOLS.values()}
fp_libs |= {v.split(":")[0] for v in FP_MAP.values()}
for n in sorted(sym_libs):
    if not (LIBDIR / f"{n}.kicad_sym").exists() and n not in final_libs:
        fail(f"table entry {n} has no hardware/libraries/{n}.kicad_sym")
for n in sorted(fp_libs):
    if not (LIBDIR / f"{n}.pretty").is_dir() and not any(d.parent.name == f"{n}.pretty" for d in fp_out):
        fail(f"table entry {n} has no hardware/libraries/{n}.pretty")
sym_table = "(sym_lib_table\n  (version 7)\n" + "".join(
    f'  (lib (name "{n}")(type "KiCad")(uri "{URI}{n}.kicad_sym")(options "")(descr ""))\n' for n in sorted(sym_libs)) + ")\n"
fp_table = "(fp_lib_table\n  (version 7)\n" + "".join(
    f'  (lib (name "{n}")(type "KiCad")(uri "{URI}{n}.pretty")(options "")(descr ""))\n' for n in sorted(fp_libs)) + ")\n"

# ---------------------------------------------------------------- 6. removals
remove = [ARR / "Symbols", ARR / "Footprints", ARR / "3D_Models"]
everything = "".join(sch_text.values()) + pcb_text + "".join(read(p / t) for p in PROJECTS for t in ("sym-lib-table", "fp-lib-table"))
for proj in PROJECTS:
    loose = proj / LOOSE
    if loose.exists() and Path(LOOSE).stem not in everything:
        remove.append(loose)

# ---------------------------------------------------------------- plan
print(f"kicad-cli {ver}\n\nSymbols:")
for old, (lib, name, fp) in SYMBOLS.items():
    print(f"  {old:42s} -> {lib}:{name}{'' if fp else '   (already there)'}")
print("\nFootprints:")
for dst in fp_out:
    print(f"  {rel(dst)}{'   (replaced: same pads, adds the 3D model the PCB uses)' if dst.exists() else ''}")
print("  hardware/libraries/ATG_Diode_SMD.pretty/SMC_L6.9-W5.9-LS7.9-BI.kicad_mod   (already there)")
print("\n3D models:")
for dst, src in model_out.items():
    print(f"  {src.name} -> {rel(dst)}")
for f, lib in MODELS.items():
    if (LIBDIR / f"{lib}.3dshapes" / f).exists():
        print(f"  {f}: {lib}.3dshapes already has it")
print(f"\nSchematics: {len(new_sch)} file(s) changed; " + ", ".join(f"{v} {k}" for k, v in counts.items() if not k.startswith("PCB")))
print(f"PCB: " + ", ".join(f"{v} {k[4:]}" for k, v in counts.items() if k.startswith("PCB")))
print(f"\nTables (both projects): {len(sym_libs)} symbol, {len(fp_libs)} footprint libraries, all ATG_")
print("\nRemoved:")
for r in remove:
    print(f"  {rel(r)}")
if pcb_left:
    notes.append("the PCB still links " + ", ".join(pcb_left) + ". Those footprints differ from the schematic's "
                 "(see below); Update PCB from Schematic will swap them.")
if pcb_models_left:
    notes.append("PCB 3D model paths not in the repo (left as they are): " + ", ".join(pcb_models_left))
for n in notes:
    print(f"\nnote: {n}")

if DRY:
    print("\nDry run: nothing was changed.")
    shutil.rmtree(tmp, ignore_errors=True)
    sys.exit(0)

# ---------------------------------------------------------------- write
print("\nERC before ...")
before = erc_counts()
for lib, text in final_libs.items():
    write(LIBDIR / f"{lib}.kicad_sym", text)
for dst, text in fp_out.items():
    write(dst, text)
for dst, src in model_out.items():
    dst.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(src, dst)
for p, t in new_sch.items():
    write(p, t)
write(PCB, new_pcb)
for proj in PROJECTS:
    write(proj / "sym-lib-table", sym_table)
    write(proj / "fp-lib-table", fp_table)
for r in remove:
    shutil.rmtree(r) if r.is_dir() else r.unlink()
shutil.rmtree(tmp, ignore_errors=True)

print("ERC after ...")
after = erc_counts()
if before is None or after is None:
    print("  (ERC did not run)")
else:
    for t in sorted(set(before) | set(after)):
        flag = "   <-- MORE THAN BEFORE" if after[t] > before[t] else ""
        print(f"  {t:28s} {before[t]:5d} -> {after[t]:5d}{flag}")
    if not before and not after:
        print("  no library-related findings before or after")

checker = HW / "tools" / "check_kicad_portability.py"
if checker.is_file():
    print("\nPortability check:\n", flush=True)
    subprocess.run([sys.executable, str(checker)])
print("\nDone. Next: open main_array_board.kicad_pro and read the notes in the chat before running "
      "Update PCB from Schematic.")
