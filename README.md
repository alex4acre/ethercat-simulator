# EtherCAT Simulator

Stands in for the EtherCAT master's Data Layer tree and logs every access.

**0.1.0 is a probe:** it serves a read-only recording of a real master (X3 at .22, 2026-12-10: 3 devices -
XCS2 SoE drive 1001, XB_EC_12 1002, Elmo Titan 1003) at the master's own Data Layer addresses, owns the master's two
realtime areas with the recorded memory maps, and logs every access (reads with their arguments, writes, metadata,
browse, and changes of the output process data). Its purpose: see what MOTION (axis profiles) and the PLC do with
the master, so the simulator can answer it.

**0.1.2: the SoE drive behaves** (`app/soe_drive.py`, from the ctrlX DRIVE functions manual ch. 8.3 and S-0-0099/0134/0135):
procedure commands (attribute bit 19) acknowledge in the data status (write 3 -> 7 in process -> 3 executed, command
change bit set; write 0 -> 0, bit cleared), the status word follows the control word (Ab 10 / AF 11, "follows command
values", operation mode), the actual position follows the command position in AF, diagnostic number A0012/A0010/A0102.
The drive's parameters come from its .par file (`tools/par_to_soe.py`): value, attribute, name, unit, min, max.
Other devices and protocols (CoE, EoE, AoE) answer as the recorded master did.

**0.2.0: the core builds the bus from the ENI, devices are WebAssembly modules.** Process image, memory maps, master
variables, device configuration and online info are generated from the ENI/ini the way the real master lays them out.
Every device is simulated by a module (`.ecsm` = zip with `module.json` + `module.wasm` + data), precompiled and
instantiated before OP and run by wasmtime (native C loop over all devices per cycle). Built in: `soe-servo` (Rust,
`modules/soe-servo`, reads the device's .par file). Devices without a module answer as the recording did. The page
shows the bus, one folding box per device (module choice, status, settings, data upload, module state) and the uploaded
modules. Permissions: `ecat-sim.web.r` (read), `.rw` (settings, inputs), `.rw.modules` (modules, ENI, data files).

**0.2.1: it takes ENI downloads like the master.** `admin/fieldbus_status/master_state` runs the state machine
(init/preop/safeop/op; process data stops below safeop). `admin/fieldbus_config` accepts an ENI/ini only in init;
the checksum follows, and the next op restarts the simulator on the new bus. So I/O Engineering (and io-config) can
download to it as to the real master.

**Bus source** (Bus section buttons): by default the master's own files in the active configuration,
`comm.ethercat.master/config/ethercatmaster/ethercat.xml` + `.ini` (where I/O Engineering downloads land). Downloads and
"Upload ENI" are saved there; the files they replace are kept in `ecat-sim/bus-backup/<stamp>-ethercat.*`. Without
them: an ENI uploaded with 0.2.0 (`ecat-sim/bus/eni.xml`), then the built-in bus (`app/data/default-eni.*`, the X3 .22
XCS2). "Built-in bus" forces the built-in one; "Configured bus" goes back.

**0.3.0: DRIVE Connect can see the simulated SoE drives.** soe-servo (since 1.1.0) speaks S/IP, the
protocol DRIVE Connect uses for real drives (TCP 35021). Each device gets its own address on the ctrlX's loopback
(position 0 = `127.0.1.1`), so it isn't reachable from the network: S/IP has no login. Reads and writes work on the
drive's parameters, and S-0-0051, S-0-0135 and the other values DRIVE Connect polls are live. The device's box shows the
address and a connection file for DRIVE Connect (Download). Put it there only while the simulator runs: an entry nobody answers blocked DRIVE Connect's drive list for about
8 minutes (seen 2026-12-11), real drives included. Tested on the X3 on 2026-12-11 with two simulated drives; the protocol before that with
`tools/sip_probe.py` on a VM.

**0.3.1: section "DRIVE Connect" on the page** (`www/driveconnect.js`). **Connect** saves one connection file per simulated
drive in DRIVE Connect's folder, deletes those of drives no longer on the bus, and starts DRIVE Connect's scan; the table
shows which drives it lists. **Remove** deletes them and scans again: press it before going back to the real master. The
page does this with the user's own ctrlX login and touches only files named `ecat-sim-*.json`. Press Connect again after
adding a drive. Also built in: soe-servo 1.1.1 (units of UTF-8 .par files).

**0.4.0: EtherCAT states like the master.** The page has Init, PreOp, SafeOp and Op buttons for the master and for each
device (in its box); the same through the Data Layer with `admin/fieldbus_status/master_state` and
`device_access/slave_state`. The devices follow the master, one step at a time; a single device can be lower than the
master, not higher. SafeOp: inputs work, the drives ignore the outputs. Below SafeOp: no process data. Init: no mailbox,
so no SoE/CoE and no DRIVE Connect. soe-servo 1.2.0 also shows the limits of bit values and lists.

**0.10.0: servo drives in Hybrid.** SoE drives (ctrlX DRIVE) and devices with distributed clocks can be simulated behind real
ones, with the same ENI as for the real drive: parameters over the mailbox from the .par file, and a clock that follows the time
the master sends. DRIVE Connect reaches them as in Simulated (connection files). CoE drives need no clock to run but are not tried
in Hybrid yet.

**0.9.0: three modes (box "Mode" on the page).** *Simulated*: the simulator takes over EtherCAT as before; the EtherCAT Master
app must be disabled. *Hybrid*: the real EtherCAT master runs the line; its first devices are real, the last ones are
simulated and answer on a second network port (X3: cable from the last real device into XF10). *Off*: no EtherCAT, no scheduler
callable, port closed. "Change mode" does it all with the user's ctrlX login: checks that the axes are off, SERVICE, mode,
EtherCAT Master app enabled or disabled, back to the state before. A new installation starts in Off; one from before 0.9.0 stays
Simulated. Limits of Hybrid: the simulated devices must be the last
ones, and the ENI in the EtherCAT master must hold all devices, real and simulated. Design: docs/design-0.2.md §13.

**0.8.0: CoE servo drives (CiA 402), e.g. Elmo.** New module `cia402`, picked for every device with a control word 0x6040 in its
process data, with all its axes. Upload the drive's ESI in its box; values the ESI leaves empty (encoder resolution, rated torque,
supported modes, ...) are filled in, marked `"assumed"` in the parameter file and can be edited there. MOTION enables, moves, homes
and resets such axes (axis profile type CANopen_over_Ethercat; tried on the PC bench with the Elmo Titanium's two axes, not with a
real Elmo). Settings: main power, fault with an error code.

**0.7.0: CoE for I/O devices.** Upload a device's ESI file (.xml) in its box ("Object dictionary (CoE)"): the device then answers
the CoE nodes `device_access/coe/...` (object list, descriptions, SDO read and write), as the real module does. The app makes a
parameter file from the ESI and the ENI's startup parameters; Download it, change values and upload it again (.json). The ESI
is optional: without it the device has no CoE and its I/O works the same.

**0.6.0: run by the ctrlX scheduler.** The simulated devices and the realtime areas are in a realtime bundle that the
Automation Core loads from this snap; the scheduler runs it in the task `ecatsim`, after MOTION's `ctrlXAutomation`. The
first installation of a version with the bundle restarts the Automation Core (MOTION, PLC): install it with the axes off.
If the axes can't reset afterwards, confirm the errors and switch to Service and back to Operating.
"Status" on the page shows the run time, whether the task runs, and the reason if the app falls back to its own timer.

**0.5.0: I/O and the machine side.** New module `generic-io`: any Rexroth I/O device in the ENI, with whatever channels
it has there. What is wired to the devices on a real machine is now realtime data of the app's own, for a PLC program
(or any app) that simulates the machine, below `fieldbuses/simulation/machine/instances/ecatsim/realtime_data` (0.5.2; the form of
the master's address, so that PLC Engineering can make one module per device; 0.5.0 had them in `ecat-sim/realtime_data`):

| Area | PLC | Contents |
| --- | --- | --- |
| `.../input` | reads | I/O output channels; per drive `Position`, `Velocity` (LREAL, units of its .par), `Enabled`, `Following` |
| `.../output` | writes | I/O input channels; per drive `Torque` (LREAL, % as S-0-0084) |

Output: machine program -> EtherCAT output -> simulated device -> `input` -> simulation program. Input: simulation
program -> `output` -> simulated device -> EtherCAT input -> machine program. The simulator only carries the values;
the logic is in the PLC. Names are `<device>/<channel>` as in the ENI; nothing has to be added to the ENI for them, and
they change when the bus changes. Single values are also nodes (`.../input/data/...`, `.../output/data/...`). `Simulator/Valid` is on while process data is exchanged. They are also
on the page ("Machine side"). In SafeOp and below the outputs are off there. A device's own status (supply voltages,
`Periphery_voltage_ok`, `Error`, overload bits) is not wired: it reports a healthy device, or per its settings
"Periphery supply present" and "Error". Measured on the VM with the real library (4 ms cycle): output 7 ms, input
4 ms on average; single values up to 49 ms while the VM was busy (the app's loop is not hard realtime).

**It replaces the EtherCAT master app.** Only one app can own the master's paths: install it only on a ctrlX where
the EtherCAT master app is NOT installed.

The realtime areas need the `datalayer-shm` plug. The page shows whether ctrlX connected it at install ("Realtime plug").
If not (connecting it by hand needs SSH: `sudo snap connect ecat-sim:datalayer-shm rexroth-automationcore:datalayer-shm`),
the app still serves and logs every Data Layer access, only without the realtime areas.

**Report** (button on the page, `GET /ecat-sim/api/v1/report`): one JSON file with the plug and area status, every access,
calls per node, what was written (nodes, SoE parameters, CoE objects), both process images and a snapshot of MOTION's
side read at that moment (`axisprofile/...`, `motion/axs/...`, `motion/cfg`, `motion/state/opstate`). Also saved in
`$SNAP_COMMON/logs/report-*.json`.

A ctrlX CORE app (snap, core24, Python 3.12 in the snap), made from ctrlx-baseline (version in `.baseline`).

- **Web UI / REST:** `https://<ctrlx>/ecat-sim` (sidebar entry "EtherCAT Simulator"); REST under `/ecat-sim/api/v1`, protected by the ctrlX proxy (bearer token).
- **Data Layer:** the recorded `fieldbuses/ethercat/master/...` tree and its 73 types; own nodes `ecat-sim/state` (JSON string), `ecat-sim/accesses` (uint64).
- **Settings:** `ecat-sim/config.json` in the app data of the active configuration (`cycle_ms`, default null = the cycle time of the scheduler task ctrlXAutomation, else the ENI's, each cycle started by the scheduler (own task `ecatsim`); a number = own timer; `bus_source` `configuration` or `builtin`). Device choices in `ecat-sim/devices.json`, per-device files in `ecat-sim/devices/<name>/`, uploaded modules in `ecat-sim/modules/`; compiled modules in `$SNAP_COMMON/compiled` (not in the configuration).
- **Access log:** `$SNAP_COMMON/logs/access-<start>.jsonl`, one JSON object per access; Download button on the page.

## Layout

| Path | What |
| --- | --- |
| `app/__init__.py` | the app's identity: name, title, environment prefix, development port |
| `app/main.py` | start-up: app data folder, Data Layer (or the fake), nodes, web server |
| `app/core.py` | settings, the simulated master, the access log file |
| `app/sim.py` | the simulated master's answers (recorded values, SoE/CoE/online info from the recorded devices, process images) and the access log; no Data Layer library needed |
| `app/dlnodes.py` | Sim on the Data Layer: types, nodes, catch-all, realtime areas, cyclic copy |
| `app/shm.py` | realtime memory owner through the library's C API (ctypes), process image values |
| `app/recording.py`, `app/data/master.jsonl` | the recording the app serves |
| `recordings/<device-date>/` | raw read-only recordings (REST, Data Layer client, drive dumps, the running ENI/ini) |
| `app/soe_drive.py` | the 0.1.2 SoE drive in Python (fallback when wasmtime is missing) |
| `app/eni.py`, `app/master.py`, `app/fbs.py` | ENI/ini parser; the master's layout, configuration and online info from it; flatbuffer builders |
| `app/wasmhost.py`, `app/devices.py` | WebAssembly host (packages, compile cache, instances, cycle loop); devices and their modules |
| `app/machine.py` | the machine side: layout and nodes of `from_devices` and `to_devices` from the modules' terminals |
| `app/devnet.py`, `tools/sip_probe.py` | TCP ports for the modules, one address per device; stand-alone S/IP probe (a drive for DRIVE Connect from a VM) |
| `app/rtbundle.py`, `native/bundle/` | the realtime bundle: the device modules and the realtime areas inside the Automation Core, run by the ctrlX scheduler in the task `ecatsim`; `app/wasmhost.py` + `app/dlnodes.py` on an own timer are the fallback. Before a build: `tools/rt_deps.sh` (Rexroth's realtime SDK, on request only, not in git) |
| `native/cycle.c` | the native cycle loop (`app/_cycle.so`) |
| `app/coe.py`, `app/xmlsafe.py` | CoE parameter files: from an ESI and the ENI's startup writes, checked, and the form the modules get |
| `modules/` | `sdk/ecsm.rs` (module helper, no crates), `sdk/coe.rs` (CoE object dictionary for any module), `soe-servo/`, `cia402/`, `generic-io/`, `build.sh` (compiles in the 24.04 container with rustc-1.97, zips to `app/data/modules`) |
| `app/data/` | built-in bus (`default-eni.*`), modules, default device files (XCS2 .par) |
| `tools/` | recording tools: `ecat_record.py` (REST), `dl_record.py` + `dl_json.py` (Data Layer client, run in a 24.04 container), `drive_dump.py` (SoE/CoE over the bus), `par_to_soe.py` (SoE parameters from a .par file), `args_record.py` (device calls), `make_recording.py` (merge -> app/data/master.jsonl) |
| `app/provider.py` | the app's own Data Layer nodes |
| `app/fake.py` | the simulated ctrlX for development; demo accesses for the page |
| `app/web.py` | REST routes |
| `app/framework/`, `www/framework/`, `tests/framework/` | **ctrlx-baseline framework: don't edit here** (change ctrlx-baseline, then `check.py --sync-framework`) |
| `www/` | the UI (plain HTML/JS/CSS, no build step) |
| `configs/package-assets/ecat-sim.package-manifest.json` | proxy mapping, sidebar menu, app data folder, configuration load/save hooks |
| `snap/snapcraft.yaml` | snap definition; `deps` part = third-party libraries only, so code-only rebuilds are fast |
| `deb/` | the ctrlx-datalayer .deb whose `libcomm_datalayer.so` is bundled |

## Develop

    ECAT_SIM_FAKE=1 python3 -m app.main          # http://127.0.0.1:12387/ecat-sim/?token=dev
    python3 -m unittest -q                       # unit tests against the fake (app + framework; wasmtime wheel unzipped in .dev/wasmtime-x86_64)
    modules/build.sh                             # rebuild the built-in modules (container smtest)
    python3 tests/ui/ui_check.py <folder>        # headless Firefox check (see the file for set-up)
    ctrlx-baseline/tools/dl_container.sh check . # real Data Layer library (Ubuntu 24.04 container)

## Check, build and install

    ctrlx-baseline/tools/check.py .              # against the baseline (build.sh runs it too)
    ctrlx-baseline/tools/build.sh amd64          # ctrlX COREvirtual; arm64 for ctrlX CORE X3/X5/X7 (foreground)

Bump `version` in `snap/snapcraft.yaml` and `pyproject.toml` for every build you install.
Install: ctrlX web UI → Settings → Apps → enable "Allow installation from unknown source" → Install from file.
Logs: `sudo snap logs -f ecat-sim` over SSH (app output does not always reach the web Logbook).

## Making a new recording (all read-only)

    python3 tools/ecat_record.py https://<ctrlx> recordings/<x>/rest.txt
    # paths.json from rest.txt (nodes, types, areas), then in the 24.04 container (smtest):
    python3 dl_record.py paths.json dl.jsonl && python3 dl_json.py dl.jsonl rest.txt
    python3 tools/drive_dump.py https://<ctrlx> recordings/<x>/drives.txt <SoE dictionary.xml> 0:soe 1:coe 2:coe
    python3 tools/make_recording.py recordings/<x>
