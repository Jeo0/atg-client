#!/usr/bin/env python3
"""Check that the KiCad projects in hardware/projects open the same way on every machine.

Run from anywhere:   python hardware/tools/check_kicad_portability.py
Exit code 0 = no errors (warnings are informational), 1 = something will break for a teammate.

Checks:
  * project sym-lib-table / fp-lib-table entries: no absolute paths, no per-user
    environment variables, every ${KIPRJMOD} path exists, no duplicate nicknames
  * 3D model paths in hardware/libraries footprints: no absolute paths / per-user vars,
    and the referenced file exists
  * every symbol / footprint the schematics reference is either in the project tables
    (and the symbol / footprint exists in that library) or is a KiCad stock library
  * no stale lock files committed next to the project
"""
import os
import re
import subprocess
import sys
from pathlib import Path

HW = Path(__file__).resolve().parent.parent          # .../hardware
PROJECTS = HW / "projects"
LIBRARIES = HW / "libraries"
LEGACY_DIRS = {"KiCad"}                               # old experiments, not checked by default

# Variables that KiCad itself defines on every install. Anything else is per-user.
ALLOWED_VARS = re.compile(r"^(KIPRJMOD|KICAD\d*_(SYMBOL|FOOTPRINT|3DMODEL|TEMPLATE)_DIR|KICAD\d*_3RD_PARTY)$")
LIB_RE = re.compile(r'\(lib\s+\(name\s+"([^"]+)"\)\s*\(type\s+"([^"]+)"\)\s*\(uri\s+"([^"]+)"\)')
VAR_RE = re.compile(r"\$\{([^}]+)\}")
ABS_RE = re.compile(r'^([A-Za-z]:[\\/]|/|~|\\\\)')

errors, warnings = [], []


def err(msg):
    errors.append(msg)


def warn(msg):
    warnings.append(msg)


def rel(p):
    try:
        return Path(p).resolve().relative_to(HW.parent).as_posix()
    except ValueError:
        return str(p)


def tracked_files(folder, pattern):
    """Files matching pattern in folder that git tracks (KiCad creates *.lck while a project is open)."""
    try:
        out = subprocess.run(["git", "ls-files", "-z", "--", pattern], cwd=folder,
                             capture_output=True, check=True).stdout.decode()
    except (OSError, subprocess.CalledProcessError):
        return []
    return [folder / f for f in out.split("\0") if f and "/" not in f]


def expand(uri, prjdir):
    """Expand ${KIPRJMOD}; return None if the uri uses any other variable."""
    if any(v != "KIPRJMOD" for v in VAR_RE.findall(uri)):
        return None
    return Path(os.path.normpath(uri.replace("${KIPRJMOD}", str(prjdir))))


def check_path_string(where, uri):
    for var in VAR_RE.findall(uri):
        if not ALLOWED_VARS.match(var):
            err(f"{where}: uses per-user variable ${{{var}}} in '{uri}' (use ${{KIPRJMOD}}/../../libraries/...)")
    if ABS_RE.match(uri):
        err(f"{where}: absolute path '{uri}' (use ${{KIPRJMOD}}/../../libraries/...)")


def read_table(path, prjdir):
    libs = {}
    if not path.exists():
        return libs
    for name, typ, uri in LIB_RE.findall(path.read_text(encoding="utf-8")):
        where = rel(path)
        if name in libs:
            err(f"{where}: duplicate nickname '{name}'")
        check_path_string(where, uri)
        target = expand(uri, prjdir)
        if target is not None and not ABS_RE.match(uri) and not target.exists():
            err(f"{where}: '{name}' -> '{uri}' does not exist")
        libs[name] = target
    return libs


def stock_dirs(kind):
    """Locate KiCad's stock symbol/footprint folders, if KiCad is installed here."""
    env = [v for k, v in os.environ.items() if re.match(rf"KICAD\d*_{kind}_DIR$", k)]
    sub = "symbols" if kind == "SYMBOL" else "footprints"
    guesses = [f"/usr/share/kicad/{sub}", f"/usr/local/share/kicad/{sub}",
               f"/Applications/KiCad/KiCad.app/Contents/SharedSupport/{sub}",
               f"/var/lib/flatpak/app/org.kicad.KiCad/current/active/files/share/kicad/{sub}",
               os.path.expanduser(f"~/.local/share/flatpak/app/org.kicad.KiCad/current/active/files/share/kicad/{sub}")]
    pf = os.environ.get("ProgramFiles", r"C:\Program Files")
    guesses += [str(p / "share" / "kicad" / sub) for p in sorted(Path(pf, "KiCad").glob("*"))] if Path(pf, "KiCad").exists() else []
    return [Path(d) for d in env + guesses if Path(d).is_dir()]


SYM_STOCK = stock_dirs("SYMBOL")
FP_STOCK = stock_dirs("FOOTPRINT")


def is_stock(nick, kind):
    dirs = SYM_STOCK if kind == "sym" else FP_STOCK
    if not dirs:
        return None                                   # unknown: KiCad not installed here
    suffix = ".kicad_sym" if kind == "sym" else ".pretty"
    return any((d / f"{nick}{suffix}").exists() for d in dirs)


def symbols_in(lib_file):
    text = lib_file.read_text(encoding="utf-8")
    return set(re.findall(r'^\s*\(symbol\s+"([^"]+)"', text, re.M))


def footprints_in(fp_dir):
    return {p.stem for p in fp_dir.glob("*.kicad_mod")}


def check_project(pro):
    prjdir = pro.parent
    syms = read_table(prjdir / "sym-lib-table", prjdir)
    fps = read_table(prjdir / "fp-lib-table", prjdir)

    for lck in tracked_files(prjdir, "*.lck"):
        err(f"{rel(lck)}: lock file is committed; teammates will see 'file is already open' (git rm --cached it)")

    sym_refs, fp_refs, unverified = {}, {}, set()
    for sch in prjdir.glob("*.kicad_sch"):
        text = sch.read_text(encoding="utf-8")
        # only placed symbols (lib_id), not the embedded lib_symbols cache
        for nick, item in re.findall(r'\(lib_id\s+"([^":]+):([^"]+)"\)', text):
            sym_refs.setdefault((nick, item), sch.name)
        for nick, item in re.findall(r'\(property\s+"Footprint"\s+"([^":]+):([^"]+)"', text):
            fp_refs.setdefault((nick, item), sch.name)

    for (nick, item), sch in sorted(sym_refs.items()):
        if nick in syms:
            lib = syms[nick]
            if lib is not None and lib.exists() and item not in symbols_in(lib):
                err(f"{rel(prjdir)}/{sch}: symbol '{nick}:{item}' not found in {rel(lib)}")
        else:
            stock = is_stock(nick, "sym")
            if stock is False:
                err(f"{rel(prjdir)}/{sch}: symbol library '{nick}' is not in the project sym-lib-table nor a KiCad stock library")
            elif stock is None:
                unverified.add(nick)

    for (nick, item), sch in sorted(fp_refs.items()):
        if nick in fps:
            lib = fps[nick]
            if lib is not None and lib.exists() and item not in footprints_in(lib):
                err(f"{rel(prjdir)}/{sch}: footprint '{nick}:{item}' not found in {rel(lib)}")
        else:
            stock = is_stock(nick, "fp")
            if stock is False:
                err(f"{rel(prjdir)}/{sch}: footprint library '{nick}' is not in the project fp-lib-table nor a KiCad stock library")
            elif stock is None:
                unverified.add(nick)
    if unverified:
        warn(f"{rel(prjdir)}: assuming these are KiCad stock libraries: {', '.join(sorted(unverified))}")


def check_models():
    fake_prj = PROJECTS / "_any_project"              # every project sits at hardware/projects/<name>/
    for mod in LIBRARIES.rglob("*.kicad_mod"):
        for quoted, bare in re.findall(r'\(model\s+(?:"([^"]+)"|([^\s()"]+))', mod.read_text(encoding="utf-8")):
            uri = quoted or bare
            where = rel(mod)
            check_path_string(where, uri)
            if "${" not in uri and not ABS_RE.match(uri):
                if not (mod.parent / uri).exists():
                    warn(f"{where}: 3D model '{uri}' is not in the repo (no 3D view for this footprint)")
                continue
            target = expand(uri, fake_prj)
            if target is not None and not ABS_RE.match(uri) and not target.exists():
                err(f"{where}: 3D model '{uri}' does not exist")


def main():
    include_legacy = "--all" in sys.argv
    pros = [p for p in PROJECTS.rglob("*.kicad_pro")
            if not p.name.startswith("_autosave")
            and ".history" not in p.parts
            and (include_legacy or p.relative_to(PROJECTS).parts[0] not in LEGACY_DIRS)]
    for pro in sorted(pros):
        check_project(pro)
    check_models()

    if not (SYM_STOCK or FP_STOCK):
        warnings.insert(0, "KiCad install not found here, so stock library names were not verified")
    seen = set()
    for w in warnings:
        if w not in seen:
            seen.add(w)
            print(f"warning: {w}")
    for e in errors:
        print(f"ERROR:   {e}")
    print(f"\nChecked {len(pros)} project(s): {len(errors)} error(s), {len(seen)} warning(s).")
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(main())
