# Hardware (KiCad 10)

Everything here opens the same way on every teammate's machine, on Windows, macOS and
Linux, wherever the repo is cloned. Please keep it that way.

## Requirements

- **KiCad 10 only.** The files are saved in KiCad 10 format; older versions cannot open them.
- Nothing to set up in KiCad: every custom library is in the projects' own library tables.
  Do not add our libraries to your global tables and do not set path variables.

## Layout

```
hardware/
├── libraries/
│   ├── ATG_<Category>.kicad_sym     symbols, one library per category
│   ├── ATG_<Package>.pretty/        footprints, one library per package type
│   ├── ATG_<Package>.3dshapes/      3D models for the footprint library of the same name
│   └── vendor/<PartNumber>/         original downloads (zips, datasheets, licences); KiCad does not use these
├── lib/                             old library folder, no longer used; safe to delete
├── projects/
│   ├── fpgapcb/                     main_fpga_board_link.kicad_pro (slave.kicad_sch is a second root sheet)
│   ├── arraypcb/                    main_array_board.kicad_pro
│   ├── arrayboard/                  arrayboard_pcb.kicad_pcb
│   └── KiCad/                       old experiments (not maintained)
└── tools/
    └── check_kicad_portability.py
```

Each project sits **exactly two levels below `hardware/`** (`hardware/projects/<name>/`);
all library paths rely on that. Each project folder holds `<name>.kicad_pro`,
`<name>.kicad_sch` (the root sheet) and `<name>.kicad_pcb` with the **same `<name>`**.

## Library conventions

These follow the [KiCad Library Convention (KLC)](https://klc.kicad.org/), the rules
KiCad's own libraries use.

- **Library names** are `ATG_` + the name of the matching KiCad stock library:

  | Symbols | Footprints |
  |---|---|
  | `ATG_74xx`, `ATG_Connector`, `ATG_Diode`, `ATG_Driver_FET`, `ATG_FPGA_Lattice`, `ATG_Interface_LineDriver`, `ATG_Interface_LineReceiver`, `ATG_Memory_Flash`, `ATG_Oscillator`, `ATG_Power_Protection`, `ATG_Regulator_Switching` | `ATG_Connector`, `ATG_Diode_SMD`, `ATG_Oscillator`, `ATG_Package_BGA`, `ATG_Package_DFN_QFN`, `ATG_Package_QFP`, `ATG_Package_SO`, `ATG_Package_TO_SOT_SMD` |

  Need a new category? Use the KiCad stock library name for it (e.g. `ATG_Sensor_Temperature`).
- **Symbol name** = the manufacturer part number. **Footprint name** = the package.
- **3D models** go in `ATG_<Package>.3dshapes/`, next to `ATG_<Package>.pretty/`.
- **Every path** in a library table or a footprint's 3D model is written as
  `${KIPRJMOD}/../../libraries/...`. Never `C:/Users/...`, `/home/...` or your own variables.
- **Check KiCad's stock libraries first.** Only add a part here if KiCad does not have it.

## Adding a part

1. Download it **outside the repo**, e.g. `easyeda2kicad --full --lcsc_id=<id> --output /tmp/newpart/newpart`,
   or from the manufacturer / SnapEDA / Ultra Librarian.
2. **Symbol:** Symbol Editor, select the `ATG_` library, *File → Import → Symbol…*, pick the
   downloaded `.kicad_sym`. Rename it to the part number if needed and save.
3. **Footprint:** Footprint Editor, *File → Import → Footprint from KiCad File…*, then
   *Save As* into the right `ATG_<Package>` library.
4. **3D model:** copy the `.step`/`.wrl` into `libraries/ATG_<Package>.3dshapes/`, then in the
   footprint's properties set the model to
   `${KIPRJMOD}/../../libraries/ATG_<Package>.3dshapes/<file>`.
5. Set the symbol's **Footprint** field to `ATG_<Package>:<footprint>`.
6. Optional: keep the original download in `libraries/vendor/<PartNumber>/`.
7. Run the check (it must report `0 error(s)`):

   ```bash
   python hardware/tools/check_kicad_portability.py
   ```

KiCad's editors write everything in the current format, so do not paste downloaded
`.kicad_sym` text into an `ATG_` file by hand.

## What is not committed

See the root `.gitignore`: backups (`*-backups/`, `*.bak`), autosaves, lock files (`*.lck`),
per-user view settings (`*.kicad_prl`), `fp-info-cache` and `.history/`.
KiCad recreates all of these.
