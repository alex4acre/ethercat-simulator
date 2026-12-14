# ecat-sim 0.2: EtherCAT core + WebAssembly device modules

Status: **agreed 2026-12-11** (user: "lets do it"); updated the same day with the spike results (§10) and the
user's point: compile and create everything before OP. Nothing of 0.2 itself is built yet.

## 1. Goal

ecat-sim stands in for the EtherCAT master on a ctrlX CORE, so that MOTION, the PLC and other apps see a bus
with drives and I/O that don't exist. 0.1.2 proved it on the X3 at .22: MOTION booted the axis profile, cleared
the drive error with S-0-0099, enabled the simulated XCS2 and moved the axis.

0.1.2 has two limits this design removes:

- **It can only replay the bus it recorded.** The master's answers (device list, config info, variable lists,
  process image layout) are a recording of the real bus on .22.
- **Device behaviour is built into the app.** Each new device type, firmware or behaviour would need a new
  build.

0.2 splits the app in two:

- the **core**, which only simulates the EtherCAT interface and builds every answer from an ENI;
- **device modules**, one WebAssembly program per device profile. Each module gets the device's own data (.par,
  ESI) and settings, and runs sandboxed.

The longer aim (from 2026-12-11): emulate a whole system, so a drive can be commissioned and the machine run with
real limits, later with simple physics, before hardware exists.

**Out of scope for 0.2:**
- the EtherCAT wire (frames, timing, real devices);
- S/IP, i.e. DRIVE Connect and DRIVE Engineering talking to a simulated drive (added in 0.3.0,
  see §4.3 and §12);
- several masters (instances).

## 2. Overview

```
 MOTION / PLC / apps
        |  Data Layer (fieldbuses/ethercat/master/instances/ethercatmaster/...)
        |  realtime areas input / output (shared memory, 4 ms)
+-------v--------------------------------------------------------------+
| ecat-sim CORE (Python, part of the app; changes rarely)              |
|  - master tree + types, master and device state machines             |
|  - bus from the ENI: devices, addresses, process image layout        |
|  - answers master calls (slave_config_info, slave_status, ...)       |
|  - routes mailbox calls (SoE, CoE) to the device's module            |
|  - every cycle: output image -> modules -> input image               |
|  - access log, report, page, storage                                 |
|                                                                      |
|  WebAssembly host (wasmtime): one sandboxed instance per device      |
|   +-------------------+ +-------------------+ +--------------------+ |
|   | soe-servo.wasm    | | io-coupler.wasm   | | my-gripper.wasm    | |
|   | + XCS2 .par       | | + XB-EC-12/XI ESI | | (AI-written, any   | |
|   | + settings        | | + settings        | |  device)           | |
|   +-------------------+ +-------------------+ +--------------------+ |
+----------------------------------------------------------------------+
```

The rule is **code per profile, data per device:**
- one `soe-servo.wasm` serves every SoE ServoDrive;
- the XCS2 is that module plus its .par;
- a firmware change or another ctrlX DRIVE means a new .par, not new code;
- a new behaviour means a new or updated `.wasm`, uploaded on the page;
- the app itself is rebuilt only when the core changes.

## 3. The core

### 3.1 The bus comes from an ENI

The bus is defined by an ENI (the same file I/O Engineering or io-config writes, the file the real master runs).
It is uploaded on the page, or taken over from the running master before it is switched off.

From the ENI the core builds:

| What | From the ENI | Checked against the 0.1.2 recordings |
| --- | --- | --- |
| Devices, positions, addresses | `Slave/Info` (Name, PhysAddr, AutoIncAddr, VendorId, ProductCode, RevisionNo) | slave_address_mapping, slave_config_info |
| Process image layout | `ProcessImage/Inputs|Outputs/Variable` (Name, DataType, BitSize, BitOffs) + the 9 `Master/...` variables | realtime areas info/map: 103/103 and 63/63 matched on 12-09 |
| Per-device PDO ranges | `ProcessData/Send|Recv` (BitStart, BitLength) | slave_config_info processDataIn/Out |
| Mailbox protocols | `Mailbox` (CoE, SoE, EoE, FoE) | slave_config_info mbxProtocols |
| Startup parameters | `InitCmds` (CoE SDO writes, SoE IDN writes per transition) | passed to the module at the PS / SO transitions |
| Cycle time | ENI/ini `CycleTimeUs` | Master/Task.CycleTime |

**The 0.1.2 recordings become regression tests.** The core, fed `master-22-1210.xml` (3 devices) and
`master-22-1211.xml` (XCS2 only), must give the same answers the real master gave. Each difference is either fixed
or listed as known.

### 3.2 What stays recorded

These come from the master and don't depend on the bus, so the core keeps them as recorded data shipped with the
app:
- the master's type schemas (73 types, bfbs);
- the node tree's metadata and operations;
- the fixed nodes.

They belong to the EtherCAT master version that was recorded, 1.18+ on .22.

### 3.3 Master calls the core answers itself

These are the calls seen in the 0.1.x logs:
- `slave_address_mapping`;
- `slave_config_info`;
- `slave_status`;
- `slave_online_info`;
- `master_status`;
- `admin/fieldbus_status/...`;
- `distributed_clock/config_info|online_info`;
- `slave_variables/config_info` (served on write);
- `coe/profile_channel_info`;
- the realtime areas.

Addressing works as on the real master: `fixedphysical` and `autoincrement`, the address either at the top level or
inside `addressedRequest`.

### 3.4 Mailbox routing

| Call | Goes to | If the module doesn't support it |
| --- | --- | --- |
| `soe/parameter` read/write (all elements) | module `mailbox` | `Ecat SoE: Does not exist` |
| `coe/sdo`, `coe/object_dictionary_list`, `coe/object_description`, `coe/entry_description` | module `mailbox` | `Ecat CoE: ...` as the real master |
| `eoe/*`, `foe/*`, `aoe/*`, `voe/*` | module `mailbox` if it declares the protocol | `Ecat <x>oE: Protocol not supported` |

The error texts are the real master's, so clients react as they would on a real bus.

### 3.5 State machines and failure

- **The master** goes INIT → PREOP → SAFEOP → OP, as requested through `master_status`. The ENI's InitCmds go to
  the modules at each transition (e.g. SoE IDN writes in PS).
- **A module that fails** (trap, step budget used up, error at init) puts its device in the state a lost device has
  on the real master:
  - not OP;
  - its inputs frozen;
  - `slave_status` reports the error.

  The rest of the bus keeps running. The page shows the reason and offers **Restart device**. How MOTION reacts to
  a device dropping off is to be observed on .22.

### 3.6 Before OP: compile, load, create (nothing of this in the cycle)

Compiling a module takes about 1.2 s on the X3 (spike, §10). So the core does all of it before the bus runs:

| When | What | X3 cost (spike) |
| --- | --- | --- |
| module upload, app start | compile `module.wasm` once, store the machine code next to it in the app data (`module.cwasm`, keyed by module version + wasmtime version + CPU) | ~1.2 s per module |
| INIT (bus file loaded) | load the stored machine code | < 1 ms per module |
| INIT → PREOP | create one instance per device, `init` with its data and settings, allocate its buffers, prepare the cycle call | ~2.5 ms per device |
| PREOP → SAFEOP → OP | `transition` (the ENI's InitCmds), then the cycle starts | |
| OP | only `cycle` calls; nothing is compiled, created or allocated | see §3.7 |

A wasmtime upgrade or a different CPU invalidates the stored machine code. It is then compiled again at app start,
never during OP.

### 3.7 The cycle

Every cycle (default: the cycle time of the scheduler task ctrlXAutomation, read again every 5 s; else the ENI's):
1. Read the output area (what MOTION and the PLC wrote).
2. For each running device, call `cycle(outputs, inputs, dt)` with that device's own slice of the image (its PDO
   range from the ENI).
3. Write the input area.

**Step 2 runs in C, not Python** (`native/cycle.c` from the spike, compiled for the target in the snap build).
Python makes one call per cycle. The C loop, per device:
- copies the device's outputs into the module;
- sets its step budget;
- calls `cycle` through wasmtime's C library;
- copies the inputs back.

A trap marks only that device failed. With the Python loop, wasmtime-py's glue cost 125–155 µs per device on the
X3, which limited a 4 ms cycle to about 10–15 devices.

## 4. Device modules

### 4.1 Module file

One upload, `<name>-<version>.ecsm` (a zip):

```
module.json        description (below)
module.wasm        the code
data/...           optional default data (e.g. a default .par, ESI files)
README.md          optional: what the module simulates, its settings
```

`module.json`:

```json
{
  "name": "soe-servo",
  "version": "1.0.0",
  "abi": 1,
  "title": "SoE ServoDrive (ctrlX DRIVE, IndraDrive)",
  "matches": [{"vendorId": 36, "protocols": ["SoE"]}],
  "mailbox": ["SoE"],
  "data": [{"key": "par", "title": "Parameter file", "types": [".par"], "per": "device", "required": true}],
  "settings": [
    {"key": "physics", "title": "Physics", "type": "bool", "default": false,
     "note": "Off: actual position = command position. On: load model below."},
    {"key": "inertia", "title": "Load inertia", "type": "float", "unit": "kg m²", "default": 0.001},
    {"key": "friction", "title": "Viscous friction", "type": "float", "unit": "Nm s/rad", "default": 0.0001},
    {"key": "command_ms", "title": "Command execution time", "type": "float", "unit": "ms", "default": 100}
  ]
}
```

The page builds each device's settings table from `settings`.

### 4.2 Assigning modules to devices

- **Automatically:** for each ENI device, the core picks the module whose `matches` fits the device's identity
  (vendor, product, revision, protocols). The most specific match wins.
- **By hand:** the page can assign a module to a device.
- **Unassigned devices** stay on the bus as "no module". The master answers for them, their process data stays 0,
  and mailbox calls get `Protocol not supported`.

### 4.3 Module interface (ABI 1)

Buffers pass as (pointer, length) in the module's memory. The module exports `alloc`/`free` so the host can place
them.

**The module exports:**

| Function | When | In | Out |
| --- | --- | --- | --- |
| `abi_version() -> i32` | load | | 1 |
| `init(cfg) -> i32` | device start | JSON: device identity, ENI device section (PDOs, InitCmds), process data layout, settings, data files (bytes) | 0 or error code; message via `log` |
| `transition(from, to) -> i32` | state changes | ESM states | 0 or error |
| `cycle(out_ptr, out_len, in_ptr, in_len, dt_us) -> i32` | every cycle in SAFEOP/OP | outputs (read) | inputs (written in place) |
| `mailbox(req) -> resp` | each SoE/CoE call | JSON request (as on the Data Layer) | JSON response or `{"error": "Ecat SoE: ..."}` |
| `settings(json) -> i32` | a setting changes on the page | new settings | 0 or error |
| `state() -> json` | the page polls (≤ 2/s) | | what the page shows: values, parameters, physics state |

**The host gives the module exactly two imports:**
- `log(level, ptr, len)`: into the access log;
- `now_us() -> i64`: monotonic time.

There is no WASI: no files, no network (but see "Network ports" below), no clock beyond `now_us`, no randomness, no environment. A module can only
change its own device's inputs and its own answers.

**As built (0.2.0, `modules/sdk/ecsm.rs`):**
- `alloc(len) -> ptr` (and optional `free(ptr, len)`): the host places `init`/`mailbox`/`settings` input and
  the two cycle buffers with it.
- `mailbox(ptr, len)` and `state()` return an `i64`: pointer << 32 | length of the JSON answer, valid until the
  next call.
- A mailbox request is `{"protocol": "SoE", "op": "read" | "write", "request": {...}}`, the request as it comes
  over the Data Layer. The answer is `{"response": {...}}` or `{"error": "Ecat SoE: ..."}`.
- Data files reach `init` base64 encoded in its JSON (`"data": {"par": "..."}`). The process data variables come
  with bit offsets relative to the device's own slice.
- Step budgets: `init` 2 000 000 000 (once, before OP; soe-servo parses the .22 XCS2 .par in 91 M steps, about
  20 ms on the VM). `mailbox`/`settings`/`state` 50 000 000. `cycle` from `cycle_steps` in `module.json`
  (soe-servo: 20 000), capped at 200 000.
- An import call costs a trip into Python (about 30 µs). soe-servo calls `now_us` only while a command runs.
- The compiled machine code is cached in the snap's common folder (`compiled/`), not in the configuration.

**Network ports (0.3.0; optional, ABI still 1):** the core opens TCP ports for a module and passes raw bytes. It
doesn't know the protocol (user's decision: "the module, not the sim itself").
- `module.json`: `"tcp": [35021]`, up to 4 ports, 1024..65535. With ports, the module must export all three:
  `net_open(conn) -> i32` (0 = accept), `net_data(conn, ptr, len) -> i64` (bytes to send back, pointer << 32 | length) and
  `net_close(conn)`. TCP is a stream: a request can arrive in pieces, so the module collects them.
- Address per device: `127.0.<1 + pos / 250>.<1 + pos % 250>`, given to the module as `"ip"` in `init`. Loopback only.
- At most 8 connections per port. Module calls run under the simulator's lock, with the mailbox step budget.
- `state()` may return `"files": [{"name", "title", "note", "text"}]`: the page offers them as downloads.
- The sandbox is unchanged: a module only sees bytes from connections to its own device and can't open any itself.

The process data passes as raw bytes, the device's own slice laid out by the ENI. Mailbox calls and `init`/`state`
pass JSON, because they are rare and easy to debug.

### 4.4 Sandbox and limits

| Limit | Value | On violation |
| --- | --- | --- |
| Memory per instance | 32 MB | instance trap → device failed |
| Steps per `cycle` | wasmtime "fuel", 10 000 steps for the spike's test module (200 000 steps took 12.5 ms on the X3); per module from `module.json` (`cycle_steps`), capped by the core | device failed |
| Steps per `mailbox` / `init` / `state` | generous (≈ 50 ms) | call answers an error; repeated → failed |
| Imports | `log`, `now_us` only | a module needing anything else does not load |

**Why this answers "I can't vet AI-written modules":** what a module can do is limited by the runtime, not by
reviewing its code. The worst a bad module can do is simulate its own device wrongly. It can't reach:
- the Data Layer;
- other devices;
- the controller's files;
- the network.

### 4.5 Writing modules

Modules are written in Rust and compiled with `cargo build --target wasm32-unknown-unknown`. AssemblyScript or C
work too, as long as the exports match. A small Rust helper crate (`ecat-sim-module`) gives:
- the exports;
- JSON and buffer handling;
- typed access to the process data by variable name.

With it, a module is mostly its behaviour. Modules are tested on the VM with the same wasmtime the app uses, so
there is no snap build for module work.

### 4.6 EtherCAT states (0.4.0)

- The core keeps the master's state and one per device (`sim.al`). A module hears every single step through
  `transition(from, to)`; soe-servo ignores the outputs in SafeOp and leaves the inputs alone below it.
- The core itself refuses SoE/CoE for a device in Init, drops its TCP connections and refuses new ones.
- `slave_online_info.alStatus`, `slave_state`, `Master/States.*` and the WkcValid bits follow.
- Every rebuild of the bus (module, ENI, data file) starts in Op again.

### 4.7 Terminals: the machine side (0.5.0)

User's decision 2026-12-11: the simulator stays a simulator of the bus and its devices. It has no rules and no links
between devices; it exposes the devices' terminals in realtime and the machine's behaviour is programmed outside (PLC or another app).

- Optional export `terminals() -> i64` (JSON, pointer << 32 | length; ABI still 1), called once after `init`:
  `{"from": {"ptr", "len", "vars": [{"name", "type", "bitoffset", "bitsize", "unit", "description"}]}, "to": {...}}`.
  `from` = the device to the machine, `to` = the machine to the device. The buffers lie in the module's memory and stay
  where they are; the host checks them (inside the memory, at most 64 KB each, variables inside the buffer).
- The native loop copies `to` in before each `cycle` and `from` out after it. After a state change `from` is copied
  too, because below SafeOp there are no cycles.
- `app/machine.py` joins all devices into two areas (each device on an 8 byte boundary, names
  `<device>/<terminal>`): `from_devices` (type Input, address
  `fieldbuses/simulation/machine/instances/ecatsim/realtime_data/input`) and `to_devices` (type Output, `.../output`; 0.5.2,
  before: `ecat-sim/realtime_data/...`). Address, names and references have the form of the master's areas. The revision follows the layout.
- `to_devices`: the area's content replaces the simulator's copy whenever it changes. So values set through the nodes or
  the page stay until the PLC next changes something.

## 5. Modules shipped with the app

They are ordinary module files in the app's defaults. Uploading a newer version replaces them.

### 5.1 soe-servo: SoE ServoDrive (XCS2 first)

The behaviour proven in 0.1.2, moved to Rust:

- **Parameters** come from the device's .par (all elements: value, attribute, name, unit, min, max). Writes are kept
  per device; the page can save the device's parameters back as a .par.
- **Procedure commands** (attribute bit 19):
  - write 3: data status 7, then 3 after `command_ms`, and the command change bit (S-0-0135 bit 5) is set;
  - write 0: the status clears;
  - write 1: interrupted.

  Per functions manual R911425358, ch. 8.3.
- **S-0-0099** clears the simulated errors.
- **Status word** from the control word (S-0-0134/0135):
  - Ab (10) / AF (11);
  - bit 3 "follows command values";
  - operation mode;
  - error bit 13 when a simulated error is pending.
- **Diagnostic number** as the real drive codes it: A0012 = 0xC00A0012. 0.1.2 used 0xC009, which is wrong.
- **Physics off:** actual position = command position, actual velocity from the position change, torque 0.
- **Physics on** (0.3, see §7): position and velocity loop with the gains from the .par, the load model from the
  settings, and limits checked with the drive's F-errors.

### 5.2 generic-io (0.5.0)

One module for all I/O: the channels come from the ENI, each is a terminal (§4.7). Status values are recognised by name
(`status_of` in its `lib.rs`) and sent as a healthy device sends them. It is picked for every Rexroth device (vendor 36) no
other module fits better; others are assigned on the page.

**CoE (1.1.0, app 0.7.0).** The user uploads the device's ESI in the device's box; without it the device has no CoE and its I/O
works the same. `modules/sdk/coe.rs` answers for the module, and for cia402 (§5.3).

- Manifest: `"mailbox": ["CoE"]` and a data entry with `"kind": "coe"` (`.xml`, `.json`). For this kind the core converts and
  checks the file, the module gets a compact dictionary (format in `coe.rs`), not XML.
- **Parameter file** (`app/coe.py`, `ecat-sim-coe/1`): made once at the upload from the ESI's device with this vendor, product
  and revision (else the next lower revision, with a note) and the ENI's startup writes. JSON, one entry per line, values as
  numbers, texts or hex bytes. Stored as `devices/<name>/coe.json`; Download, edit, Upload again. The ESI itself is not kept.
- **Order of the values:** ESI default (else 0 / empty), the file's value, then the ENI's startup writes (InitCmds), which the
  module applies at every state change they belong to, as the real master sends them. Identity (0x1018) is the bus device's.
  Written values stay until the simulated bus restarts.
- **Requests:** object list (all list types), object and entry description, SDO read and write, complete access from subindex
  0 and 1; write restrictions per EtherCAT state. Objects in the process data (0x6000, 0x7000, ...) show the process data.
- **Checked against real devices:** for XB-EC-12, XI422202 and XI522001 the lists, types, lengths, access rights and names equal
  what the same modules answered on the X3 (io-config's recording), except: the lengths of name and version texts, the
  messages of 0x10F3, the reserved entries of 0x1C32/0x1C33, and the type number of two records on the XI422202.
- **Error texts:** "Protocol not supported", "Unsupported access to an object", "Attempt to read a write only object" and "Subindex
  does not exist" are the real master's; the other cases exist in its diagnostics (0C850047 to 0C85005B), their English wording is
  not confirmed.
- A file that doesn't fit the device any more (other ENI): the reason is in the device's box, the I/O runs without CoE.
- Bench (Automation Core on the PC, 2 ms, eight devices, MOTION Running): 5268 requests, median 6.6 ms, no invalid telegram. A
  request that meets the module's cycle makes that one device hold its values for the cycle (about 2 % of the requests).
- Open: an entry that is a list (`ARRAY [0..9] OF DINT`, mostly drives) is hex bytes in the parameter file; the dictionaries of
  plugged modules (slots, e.g. Elmo) are not merged in.

The earlier plan, of which the slots are still open:

### 5.2b io-coupler: XB-EC-12 with XI modules (plan)

- **Data:** the ESI files of the coupler and of the XI modules: io-config's ESIs XB-EC-12, XI110116, XI112108,
  XI211116, XI422202, XI522001, XI190202, …
- **Slots:** the ENI flattens the slots into the coupler's PDOs. The configured module list reaches the device in its
  CoE InitCmds (0xF030). The module checks it against the ESI and answers 0xF050 (detected modules) the same.
- **CoE:** the object dictionary from the ESIs with their defaults; SDO writes are kept.
- **Process data:**
  - inputs are set on the page per channel (checkbox for digital, number for analog);
  - outputs are shown;
  - setting `loopback`: output channel n → input channel n where both exist.
- **Coupler values:** UP/UL supply voltages (24.0 V) and state bits as on the real coupler (recorded on .22, 12-10).

### 5.3 cia402 (0.8.0)

A CoE servo drive with one or more axes (the Elmo Titanium: two). Details at the top of `modules/cia402/src/lib.rs`.

- **Picked** for every CoE device with 0x6040 in its process data (manifest: `"matches": [{"objects": ["0x6040"]}]`, above a vendor's
  general module, below one for exactly this product). The ESI or parameter file is required, as the .par for soe-servo.
- **Axes:** one per control word, 0x800 apart (0x6040, 0x6840, ...). MOTION uses the same offset for the profile's drive number.
- **Objects** are used where the ENI puts them, process data or SDO. The variable names don't matter.
- **States** as in CiA 402, one change per cycle; quick stop option 5 to 8 stays in quick stop, others switch off; fault reset on the
  rising edge of bit 7. Below Op the axes are off.
- **Modes:** cyclic position, velocity and torque, homing (ends at once, position = home offset). Others are not taken over. With MOTION
  only cyclic position and homing were tried. MOTION demands position mode for a normal axis (not open-loop); velocity and torque need
  their values in the process data and the axis profile. Its manual: COE_CALC_CONTROL (third-party drives) supports position mode only.
- **No load model:** the position is this cycle's target. Torque comes from the machine side. Terminals per axis: Position, Velocity,
  Enabled, Torque (`Axis1_Position`, ... with several axes), in the drive's own units.
- **Values the ESI leaves empty:** most drive ESIs give none. At the conversion subindex 0 gets the number of entries, and the CiA 402
  objects in `app/coe.py` (`DRIVE`) a usable value, marked `"assumed": true`: 20 bit encoder, position in increments, rated current 5 A
  and torque 10 Nm, ... They are not the real drive's.
- **PC bench, 2026-12-12** (real MOTION, Elmo Titanium ESI, both axes as CANopen_over_Ethercat with COE_CALC_CONTROL): boot to Running,
  enable, relative moves at the same time with exact end positions, MOTION's homing (writes 0x607C, 0x6060 = 6, back to 8), absolute
  move, fault on axis 1 while axis 2 goes on, reset; no invalid telegram. 31 us per cycle on average for the bus of three devices.
  MOTION reads 0x1000, 0x100A, 0x6060, 0x6061, 0x6502, 0x60D5 to 0x60D8 and tries 0x60CA and 0x2C82:2, which the Elmo doesn't have.
  New axes need a save and Service -> Operating: the profile reads the drive only then.
- **Not there:** profile modes, touch probe, emergency messages, the safety module (its process data stays 0), objects of plugged
  modules (the Elmo's PDO mappings 0x1600, 0x1A00, ...: the ENI's startup writes to them are logged as not existing).
- **Not compared with a real Elmo.**

## 6. Storage

Everything is in the app's data in the active configuration, so it is saved and loaded with ctrlX configurations
and backups, as the baseline asks:

```
ecat-sim/
  config.json                 core settings (cycle, bus_source)
  bus/eni.xml, bus/eni.ini    the bus uploaded with 0.2.0 (fallback)
  bus-backup/                 ENI/ini replaced by a download or upload (0.2.1)
  modules/<name>/<version>/   module.json, module.wasm, data/
  devices.json                per device (by ENI name): module, version, settings
  devices/<name>/             per-device data (.par) and the parameters written at runtime
```

**As built (0.2.1):** the bus is by default the master's own `comm.ethercat.master/config/ethercatmaster/ethercat.xml`
+ `.ini` in the active configuration (user's decision 2026-12-11: that is where I/O Engineering downloads go).
Downloads through `admin/fieldbus_config` (in init) and page uploads are written there; the next op rebuilds the bus.

## 7. Physics (0.3, inside soe-servo)

Per axis, run in 1 ms substeps inside each 4 ms cycle:

```
position loop   v_cmd = Kv · (x_cmd − x) + v_ff                  Kv: S-0-0104
velocity loop   T_cmd = Kp · (v_cmd − v) + Ki ∫(v_cmd − v) dt    Kp, Tn: S-0-0100, S-0-0101
torque limit    |T_cmd| ≤ T_max                                  S-0-0092 (bipolar torque limit)
load            J · dv/dt = T_cmd − b·v − T_coulomb·sign(v) − T_gravity
```

- **Inputs to the drive:** actual position, actual velocity and actual torque now come from the model, and the
  following error is real.
- **Limits from the .par:**
  - position limits S-0-0049/0050;
  - velocity limit S-0-0091;
  - following error monitoring S-0-0159.

  A violation raises the drive's F-error: error bit set, diagnostic number shown, the drive switches off torque as
  the real one does. S-0-0099 clears it once the cause is gone.
- **Scaling:** position units and the motor/feed constants come from the .par (S-0-0076…0079, S-0-0103, S-0-0121…0123).
- **Settings per device:** physics on/off, inertia, friction (viscous, Coulomb), gravity torque.

Coupling devices to each other (a sensor that switches at an axis position, a conveyor) is done outside, in the PLC,
through the terminals (§4.7).

## 8. The page

These are baseline 1.1 UI components; settings are shown as tables (Setting | Value | Note).

| Section | Content |
| --- | --- |
| Status | as today: core, plug, cycles, master state, errors |
| Bus | one row per ENI device: position, address, name, identity, module + version, state (OP / failed / no module), restart |
| Device (click a row) | **Parameters:** searchable table (SoE IDN or CoE index, name, value, unit, min/max), editable; **Settings:** the module's settings table; **Process data:** inputs (editable where the module allows), outputs |
| Modules | installed modules (name, version, matches, used by), upload `.ecsm`, remove |
| Bus file | upload ENI (+ ini), or "take over from the running master" |
| Access log | as today (filter, Report, Download) |

## 9. Permissions

| Permission | Allows |
| --- | --- |
| `ecat-sim.r` | see everything, download the report |
| `ecat-sim.rw` | change settings, device parameters and process inputs |
| `ecat-sim.rw.modules` | upload/remove modules, upload the ENI, assign modules |

Give `rw.modules` only to users who may change the simulated system. Thanks to the sandbox (§4.4) that is about
correctness, not about the controller's safety.

## 10. Spike before 0.2 (step 2)

**Results, round 1** (wasm-spike 0.1.0 on the X3 at .22, 2026-12-11: 4 × Cortex-A53, Python 3.12,
wasmtime 51.0.0):
- wasmtime runs in the snap; it is bundled from the arm64 wheel, adding 22 MB to the snap.
- Sandbox: the endless loop was stopped, growth past 32 MB was refused, and the module still answered after the
  trap.
- Compiling the test module took 1.18 s, which led to §3.6. Creating one instance took 2.3–2.8 ms.
- The Python loop cost 125–155 µs per device: 10 devices took 1.6 ms (p99 3.8 ms), and 30 devices (4.1 ms) don't
  fit. Round 2 therefore adds the native loop.

**Round 2** (wasm-spike 0.2.0) measures the native loop next to the Python loop, the precompiled loading, and a
runaway device among healthy ones. On the VM the native loop took 4–10 µs per device against 30–45 µs, and
precompiled loading took 0.2 ms against 12 ms compiling.

**X3 results, round 2** (2026-12-11 12:59):

| Devices | Python loop µs/device | Python mean / p99 ms | Native loop µs/device | Native mean / p99 / max ms |
| --- | --- | --- | --- | --- |
| 1 | 164 | 0.16 / 0.46 | 31 | 0.03 / 0.09 / 0.44 |
| 10 | 131 | 1.31 / 2.31 | 7.3 | 0.07 / 0.19 / 0.91 |
| 30 | 128 | 3.84 / 5.25 (158 late) | 5.4 | 0.16 / 0.32 / 0.98 |
| 60 | 127 | 7.62 / 9.32 (all late) | 5.5 | 0.33 / 0.83 / 3.56 |

- **The native loop is about 24× faster.** 60 devices need 0.33 ms of the 4 ms cycle, with one late cycle in
  1250. **Decision: the native loop.**
- Loading precompiled machine code took 1.3 ms against 1245 ms for compiling (§3.6 confirmed).
- A runaway among 5 devices: only it failed, the others kept answering, and the step budget stopped it after
  0.75 ms when called alone.
- **Open:** the cycle in which the runaway was stopped took 27 ms. That is probably wasmtime collecting the trap's
  backtrace, plus the first cycle of 5 fresh instances. A failing module may therefore cost one long cycle. For 0.2:
  switch off backtraces (`Config.wasm_backtrace`), warm each instance with one `cycle` call before OP, and measure
  again.

The spike answers four questions on the X3:
1. Does `wasmtime` (Python package, arm64 wheel) run inside the snap under ctrlX confinement, and how big is it?
2. What does one `cycle` call cost on the X3, measured with 1, 10 and 30 instances at 4 ms?
3. Do fuel limits and traps work as described (an endless loop marks the device failed, the cycle keeps time)?
4. Does a minimal Rust module work end to end: build on the VM, upload, answer one SoE read?

If wasmtime doesn't fit, the alternative is the `wasmer` Python package. If no runtime fits, the fallback is code
modules in separate processes with restricted rights, with less isolation. This would be decided then.

## 11. Plan

| Step | Content |
| --- | --- |
| 0.1.3 (optional) | 0.1.2 fixes: diagnostic prefix 0xC00A, actual velocity from position change, torque 0 |
| spike | §10 |
| 0.2.0 | core from the ENI (regression tests against the recordings), WebAssembly host, soe-servo in Rust (0.1.2 behaviour), page: bus + device + modules + bus file, storage, permissions |
| 0.2.1 | ENI download like the master (state machine, fieldbus_config in init, checksum, restart at op); default bus = master's ethercat.xml in the active configuration |
| 0.2.x | io-coupler (XB-EC-12 + XI), parameters saved as .par |
| 0.4.0 | EtherCAT states of master and devices (§4.6): page buttons, slave_state, alStatus, SafeOp/Init behaviour |
| later | physics in soe-servo |
| 0.3.0 | S/IP in soe-servo 1.1.0 for DRIVE Connect, live values (§4.3 network ports, §12) |
| 0.5.0 | generic-io 1.0.0, terminals as realtime areas for the PLC (§4.7), soe-servo 1.3.0 |
| 0.5.3 | soe-servo 1.3.1: status word bit 0 toggles every cycle (§12 point 3) |
| 0.5.4 | bus cycle started by the ctrlX scheduler (own task `ecatsim` with a watchdog, helper program), cycle time follows ctrlXAutomation (§12 point 3b) |
| 0.6.0 | the devices run in a realtime bundle in the Automation Core, in the scheduler task `ecatsim` (§12 point 3b); the 0.5.4 helper is gone |
| 0.6.1 | 0.6.0 also served the recorded `map` and `info` nodes of the areas, so MOTION got the wrong map with any bus other than the recorded one |
| 0.7.0 | CoE for I/O devices: generic-io 1.1.0, object dictionary from the ESI, parameter file (§5.2) |
| 0.8.0 | CoE servo drives: cia402 1.0.0 (§5.3) |
| 0.9.0 | Modes Simulated, Hybrid (I/O devices), Off (§13) |
| 0.10.0 | Hybrid: SoE servo drives and devices with distributed clocks (§13) |
| 0.10.1 | Hybrid: mailbox status bit 0 ("written"), which the ctrlX master polls for answers; 0.10.0 stayed in PreOp on the X3 |
| 0.10.2 | The cycle marks its steps (request 18, no lock), so a stop by the watchdog names the place; the page says that the task was stopped and resets it |
| 0.10.4 | The scheduler watchdog tolerates late cycles (CONTINUE) |
| 0.10.5 | Realtime task at 2 ms in Hybrid; ctrlX waits at boot until the line is up (Waitstate, request 19, 60 s at most); Restart master when it is stuck in Init; no false "stopped" |

## 12. Open points

-1. **The PLC on the two terminal areas (0.5.0)** is not tested on a ctrlX yet, only with a memory user of the real library on
   the VM: whether PLC Engineering offers areas under `ecat-sim/`, and the delay on the X3.

0. **EtherCAT states, not confirmed on the real master** (0.4.0): its error for SoE/CoE in Init; whether it refuses a
   device state above its own; whether Op -> Init in one request is stepped the same way; what WkcValidIn/Out do with
   one device below SafeOp (here: both false); which error a drive that was switched on shows when the bus leaves Op
   (here: none, it is just off).

1. **S/IP for DRIVE Connect: works on the X3 (0.3.0, 2026-12-11).** Measured on .22 (2026-12-11) with `tools/sip_probe.py` on
   a VM: DRIVE Connect accepts a drive from an extra connections file, reads it and writes to it, and it dials addresses
   on the ctrlX itself. With the app on the ctrlX, two drives (127.0.1.1, .2): read, write, live position. DRIVE Engineering itself is not tested.
   How S/IP differs from SoE (read from the real XCS2, `modules/soe-servo/src/sip.rs`, `tests/test_sip.py`):
   - lists and texts have no 4 byte length header;
   - IDNs are 4 bytes, so the attribute's length code and the maximum length change with them;
   - minimum and maximum are 8 bytes, filled up with 0;
   - names and units are UTF-8 (SoE: the .par's own character set).
2. **MOTION's reaction to a failed device** (§3.5): see point 3; not tried on .22.
3. **MOTION's "more than 3 invalid AT telegrams in a row"** (0C550001) is understood (2026-12-12, Rexroth's x64 MOTION with
   ecat-sim on the VM): MOTION counts a telegram as invalid when the drive's **status word is 0**; 4 cycles in a row fault the
   axis, enabled or not, and while it stays 0 a reset fails. Any single bit set is enough. Not counted: repeated data
   (simulator stopped for 1 s), a held area lock, WkcValidIn off, a bus restart, the app stopped. So neither lateness nor
   the bit 0 toggle of soe-servo 1.3.1 matters for it (the toggle stays, it does no harm).
   In the simulator the status word is 0 when a drive has no running module (no .par, module off or failed) or when its
   ENI names the status word differently (soe-servo only knows "Servodrive_profile_Status_word").
   Cycle timing (same bench): the simulator's own timer has the right rate but repeats the old position in 15-30 % of
   MOTION's cycles; started by the scheduler 1 % at 4 ms and 7 % at 2 ms (the VM is not realtime). Commanded motion is
   never affected; an axis geared to the actual position is.
3b. **The scheduler trigger** (`app/tick.py`, `native/tick.cpp`). A scheduler task waits for its callables, also for remote
   ones (bench, app.automationcore of SDK 4.6.4): in MOTION's task ctrlXAutomation a frozen simulator stopped MOTION, a
   killed one stopped it for good (no watchdog error counted); in an own task MOTION went on, but the switch to Service
   hung after a kill. Hence: own task `ecatsim` (same cycle time, priority mid) and a helper program without any
   simulation, which leaves the scheduler when the simulator ends or dies. Left over: if the helper itself is killed
   (out of memory, kill -9) its entry stays and the switch to Service hangs; a restart of the ctrlX clears it.
   Watchdog on `ecatsim` (the user's decision): type CYCLE, class F0, DISABLE, 1 error: a missed slot stops this task only,
   the bus cycle goes on with the own timer and the page says so; "automatic" entered again starts it. The app sets it
   through the Data Layer after registering; for a few ms it has the scheduler's defaults (F6, CONTINUE, 10). The PC bench
   never trips task watchdogs ("no realtime support"), so tripping, starting again, and whether it cures the hang after a
   killed helper are untested.
   The scheduler keeps a task whose settings were changed, also without callables (automatic program configuration). So
   the app sets the cycle time at every registration, and an empty `ecatsim` can stay in the task list, without effect.
   Priority, CPU core and cycle time are the task's own settings (ctrlX Scheduler page); the app gives the defaults when
   it registers. To check on a ctrlX: `ecatsim` on the same core as ctrlXAutomation, else it doesn't run after it.
   **On the X3 (0.5.4, 2026-12-12) this fails.** (a) "Can't set task priority for remote callable" (081F00A0/0C7B5012,
   sys_nice denied): the callable runs without realtime priority, its run time is 68 us on average but 3.3 ms at the
   longest, and the watchdog tripped after 21 s. (b) max-consecutive-errors 1 makes the scheduler *cancel* the task at
   the second missed cycle; that raises 081F6042, class F6 whatever our error class: all axes to ERRORSTOP, and no axis
   reset until the error is confirmed. (c) A cancelled task stays in SERVICE, also after registering again; the page then
   says "watchdog on" although the task never runs. A higher limit might avoid (b); untested, as the cancelled task
   did not run again. Use a fixed cycle time (own timer) with 0.5.4.
   Alternative, not built: no callable at all. The scheduler publishes the counter and start-time of ctrlXAutomation in
   realtime memory (`scheduler/tasks/ctrlXAutomation/info/common-data-rt/data`); the own timer can follow it.
   **0.6.0: the bus cycle as a bundle (tried 2026-12-12 on the PC bench, real Automation Core + MOTION).**
   Rexroth's realtime SDK (com.boschrexroth.sdk.control.rt 4.6.4): a callable from a Celix bundle runs in the scheduler's own
   task, so it has the priority a remote callable needs process-control for. `native/bundle/rt.cpp` owns the realtime areas
   and runs the modules with wasmtime's runtime without compiler (bundle 1.6 MB); `app/rtbundle.py` compiles the modules and
   does everything else over one node (`ecat-sim-rt/call`). Results, moving axis: old position seen in 0.2 % of the cycles
   at 4 ms and ~1 % at 2 ms (own timer 15-31 %); 14-17 us per cycle for one drive. App frozen or killed while moving: the
   axis goes on, Service/Operating works. Endless loop, memory fault, recursion, traps in a module: that device stops, the
   rest goes on. 20 000 random requests: none did harm. Steady parameter reads: 52 of 4540 cycles kept the last inputs.
   How it is used:
   - Everything is prepared outside the cycle (modules, instances, areas, device table); the callable is offered to the
     scheduler last, once, and stays while the app runs. A new cycle time is a setting of the task: registering during a
     state switch of the scheduler makes the switch fail. "automatic" follows ctrlXAutomation, a number is the task's.
   - Within the cycle a module gets at most 512 KB more memory (taking 32 MB took 11 ms); existing memory is touched before.
   - Watchdog: the bundle stops the devices after 3 cycles in a row longer than the cycle time; the task goes on and the
     page says so; setting the cycle time starts them again. The scheduler's own watchdog (CYCLE, F0, DISABLE) only
     counts: its limit is 1000 missed slots in a row, as stopping a task is an F6 (see above).
   - Automation Core restarted (the bundle's session number changed) or the bundle starts later than the app: the bus is
     built again there. Without the bundle: own timer, the page gives the reason.
   - A crash in the bundle is a crash of the Automation Core. Modules can't cause one (no signal handlers, explicit checks).
   **0.6.1 on the X3 (2026-12-12, 3 drives + I/O, 4 ms):** 54 us per cycle on average, 218 us at the longest (0.5.4: 3326),
   250.0 cycles/s, no missed time slot, no invalid telegram, `ecatsim` on the same core as ctrlXAutomation, Service/Operating
   works. Axis_1 jogged +-100 mm and continuously with an abort at 0.1 m/s: exact end positions, no skipped cycle. Cycles in
   which the app was exchanging data and the last values stayed: below 0.01 %. Not tested there: every cycle of a moving
   axis (only polled), several axes, synchronized motion, 2 ms.
   The first installation restarts the Automation Core. It left 081F60B0 (shutdown error) and 081F0042; the axes could not
   reset until the errors were confirmed (`diagnosis/confirm/all-errors`), then Service and Operating. The update from
   0.6.0 to 0.6.1 did not restart it.
4. **The master version.** The recorded types and metadata are from the master on .22. A newer master version may
   change them; the app would then need a new recording.
5. **The baseline:** the module interface is app-specific. Nothing here changes ctrlx-baseline.

## 13. Hybrid mode (0.9.0)

The real master (XF50) -> real devices -> cable -> second port (XF10). The realtime bundle answers there through a raw
socket (an app may not open one; the bundle, in the automation core, may).

| Part | Where | What |
|---|---|---|
| Frames | `native/bundle/port.h` | raw port: receive and send back every tick (1 ms) of the task `ecatsim` |
| EtherCAT chip | `native/bundle/esc.h` | one `Chip` per simulated device: registers, addressing, FMMUs, sync managers, EEPROM, outputs watchdog, working counters, distributed clocks that follow the line's time (below) |
| Process data | `native/bundle/line_io.h`, `rt.cpp` | chip memory <-> process image around the module cycle, every N ticks (bus cycle / 1 ms) |
| States, mailbox (CoE, SoE, EoE address) | `app/line.py` | the app polls: the master waits seconds for these, so they need no realtime |
| EEPROM | `app/sii.py` | made from the ENI |

- **Watchdog:** the callable does nothing until the app has set the task's watchdog and read it back (request 13).
- **Cycle time** of the task is only written in SERVICE: written in OPERATING, the scheduler's watchdog stops the task (X3,
  2026-12-13). That is one reason why the mode can only change in SERVICE.
- Off takes the callable away; the scheduler keeps the empty task until the automation core starts again.
- After a restart of the simulated devices (new module, data file) they are in Init, like devices after a power cycle: the master
  must bring them up again.
- Checked on the bench 2026-12-13 with the real automation core (x64) and SOEM as master: scan, EEPROM, SDO, Init..Op in
  milliseconds, 4415 cycles in 20 s without a short working counter, outputs watchdog -> SafeOp with code 0x1B, all changes of mode.
- **X3, 2026-12-13, with the ctrlX EtherCAT master:** one real XCS2 and five simulated I/O devices in Op, 15037 of 15037 frames back
  in 60 s, frame delay 0.68 ms on average (longest 1.74), task 33 us on average (longest 364 of 1000), values right in both directions.

### Servo drives in Hybrid (0.10.0)

- **Distributed clocks without a clock.** Nothing is latched in the simulated devices, so they need no synchronous hardware
  clock. Each cycle the master sends the reference clock's time past every device (register 0x0910); the chip takes it and
  counts on with the arrival time of the frames. It reports a difference of 0 (0x092C), answers the delay measurement
  (0x0900, 0x0904, 0x0918) with 500 ns per device, and SYNC0 (0x0990) goes on with the time. The ENI stays the one for the
  real drive. If a simulated drive is the first device with a clock, its own time is the line's.
- **SoE over the mailbox** (type 5): read and write of every element, long values in parts, the Sercos error codes. The values
  come from the module (the .par file), the same as in Simulated.
- **EoE**: the IP address from the ENI is accepted, Ethernet frames are dropped. DRIVE Connect reaches the simulated drives
  over the loopback addresses and the connection files, as in Simulated.
- **One-buffer actual values:** ctrlX DRIVE's ENI sets sync manager 3 to 0x22 (one buffer, like a mailbox). A real drive fills it
  in step with the master. The simulated one isn't in step, so the chip always lets it be read; else the working counter is short.
- **How the ctrlX master finds mailbox answers:** one bit per device in a cyclic LRD, through an FMMU on sync manager status
  0x080D **bit 0** (buffer written), not bit 3 (mailbox full). Found on the X3 2026-12-13: with bit 3 only, the drive stayed in
  PreOp with AL code 0 and SoE reads gave "Timeout", then "Response IDN mismatch". The tests now poll the same way.
- **X3, 2026-12-13, 0.10.1 with the ctrlX EtherCAT master:** real XCS2 + simulated drive + five simulated I/O devices in Op; 15178 of
  15178 frames back in 60 s; clock difference 0 throughout, measured delay 0.40 ms; parameters read through the master. MOTION
  Running; the simulated axis enabled and moved +20, +100, -120 mm (1200 mm/min), exact end positions, no invalid telegram; the real
  drive stayed off.
- **X3, 2026-12-13, same setup, the real axis:** Axis_1 (XCS2, 1001) enabled and moved +1, +9, -10 mm at 10 mm/s: moved 1.0016, 8.9986,
  -9.9997 mm, end position 0.0002 mm from the start; no jump at power on, no invalid telegram, no task error, all seven devices in Op
  afterwards, axis off again. Both drives were not enabled at the same time, and nothing was recorded cycle by cycle.
- **The "hang" was the watchdog's setting (found 2026-12-13 with 0.10.2 on the X3).** The watchdog of `ecatsim` is set to `DISABLE`:
  one late cycle and the scheduler doesn't trigger the task any more (manual R911430573, Task watchdog); the limit of 100 never counts.
  Caught at the 4th of 5 reboots: cycle 7421 began at 22:31:47.421 and ended, error count 1 at .422, "trigger action = disable".
  The first case (0.10.1, first start after the install) also has "trigger action = disable" in the log, then counted to 101 and
  cancelled: probably the same, not proven. 20 switches and the starts after 3 other reboots had no late cycle. `CONTINUE` tolerates
  late cycles and still cancels a task that really hangs, after 100 ms. DISABLE was agreed 2026-12-12: changing it needs the user's go.
- **After a reboot in Hybrid the line opens too late** (3 of 3 reboots read in the log): the axis profile gives up ("Fieldbus error status
  for 10000 ms") 1 to 2.5 s before "answering on XF10"; the master stays in Init, MOTION in Configuration. One SERVICE -> OPERATING puts it right.
  At the 4th reboot the line was in time. Way out: a Waitstate of the scheduler (`scheduler/admin/startup-config/waitstates`), as MOTION
  and the PLC register at boot.
- **After installing 0.10.2** the master stayed in Init (the line had no answers for 90 s during the update), also after a switch;
  the reboot cured it. Seen once. The old app process didn't stop within 30 s and was killed (SIGKILL): not looked into.
- The bench's emulated core doesn't trip task watchdogs (count stays 0 with a cycle that hangs for ever).
- **After such a stop** the task stays off, also after Off -> Hybrid, until its error is reset in SERVICE: PUT (type empty)
  `scheduler/tasks/ecatsim/watchdog/cyclic/error-count/reset`. No restart of the automation core needed. Since 0.10.2 the page says it and has
  a button for it. MOTION's stored errors need `diagnosis/confirm/all-errors` and SERVICE -> OPERATING.
- MOTION reads P-0-3892 at boot; the simulated drive's .par doesn't have it: one warning (0C1F0000), no effect seen.
- **CoE drives on the wire (after 0.10.2, 2026-12-13).** A two-axis Elmo Titanium as the last device. Its start-up commands write PDO
  mappings (0x1600, 0x1610, 0x1700, 0x1A00, 0x1A10, 0x1B00) that belong to plugged modules: they are in the ENI, not in the ESI's
  dictionary, and a refusal keeps the master from leaving PreOp. `SmallDictionary` in `app/line.py` takes them now (`own`).
  Bench (Automation Core + SOEM as master, seven simulated devices, 1 ms task): all 11 start-up writes accepted, OP, both axes enabled,
  asked +10000/-5000 and moved exactly that, 0 of 4621 cycles short, PreOp -> OP again OK.
  The module's own warning "startup write 0x1600:0: ... does not exist" (`modules/sdk/coe.rs`) still comes; it has no effect.
- **The same on the X3 with 0.10.3 (2026-12-13):** real XCS2 + seven simulated devices, the Elmo last (1008), its dictionary from the ESI
  uploaded on the page. All eight in OP; two MOTION axes (profile CANopen_over_Ethercat, COE_CALC_CONTROL, 1/10, 1048576) enabled and
  moved at the same time, +50/-25, -20/+30, -30/-5 mm at 1200 and 3000 mm/min, exact to the 5 decimals read, 0 invalid telegrams, task
  errors 0. The real axis stayed off. **The first start after the install stopped the task again** (error count 101, "between two cycles
  (cycle 657)"); reset recipe, then normal. So first starts after an install: stopped on 0.10.1 and 0.10.3, not on 0.10.2.
- **0.10.4: watchdog reaction CONTINUE (user's go 2026-12-13), X3.** First start after the install, 10 switches and 4 reboots: the task
  never stopped. Late cycles after the reboots: 4, 0, 1, 2, all single ("consecutive errors 1"), in the first seconds after the start; with
  DISABLE three of the four boots would have lost the line. `error-count` adds up all of them, the scheduler's limit counts those in a row:
  the page's "stopped" looks at the rise since the task last ran (after 0.10.4, not installed yet).
- **Reboot: the line opens too late every time** (4 of 4: 0.6 to 6 s after the axis profile gave up); one SERVICE -> OPERATING cures it. Open: Waitstate.
- **App update with the EtherCAT Master app running: the master stays in Init for good** (2 of 2: 0.10.2, 0.10.4), although it sees all
  devices ("valid" topology, requested state op); a switch doesn't help, disabling and enabling the EtherCAT Master app does. With the
  master app disabled during the update (0.10.3) it came up normally.
- **Real and simulated axes geared together (X3, 0.10.4, 2026-12-13).** gear-in-pos, setpoint, relative. Axis_1 (real) leading Elmo_1 1:1 and
  Elmo_2 -1:2, then Elmo_1 leading Axis_1 1:1; +1, +9, -10 mm at 10 mm/s. At the end of each move the real axis within 0.001 mm,
  the simulated ones exact, 0 invalid telegrams on all. **Late cycles:** 29 + 119, always single, nearly all while the real axis led two
  simulated ones; no effect on the bus. Likely cause: ctrlXAutomation (priority 23, same core) takes 304 us on average but up to
  846 us, and `ecatsim` (priority 29, 1 ms) needs its 51 to 438 us after it. Open: priority, core or cycle time of `ecatsim`.
- **`ecatsim` at 2 ms instead of 1 ms (X3, 0.10.4, set by hand, 2026-12-13):** the same geared moves twice: 0 late cycles (about 150 at 1 ms),
  0 invalid telegrams, same accuracy; ctrlXAutomation as loaded as before (up to 838 us). Set back to 1 ms: the devices run every 4th
  tick, so by hand they ran only every 8 ms. For good: `line.TICK_US` 2000 and `Hybrid.WATCHDOG_LIMIT` 50 (still 100 ms).
  In the same test 0.10.4 reported a false "stopped" in SERVICE (150 late cycles added up); the fix is committed, not installed.
- **0.10.5 on the X3 (2026-12-13):** 5 switches and 4 reboots normal, **MOTION Running by itself after 4 of 4 reboots** (0.10.4: 0 of 4), 0 late cycles;
  the geared moves with the real axis twice: 0 late cycles, 0 invalid telegrams, within 0.0015 mm. The master goes to OP only with the
  switch to OPERATING, so the wait at boot always lasts the full 15 s after the line answers (`Core.BOOT_WAIT`): could be shorter, not tried.
  Bench: the app never answers -> the scheduler goes on by itself after 60 s. Update with the master running: stuck in Init again (3 of 3),
  detected (`master_stuck`), cured by the button's steps (done over REST there, the button itself only tested with made-up answers).
  The wait uses `IScheduler4`; without RTTI the guard is the service's version range (1.1 or newer).
- **A new ENI in Hybrid (X3, 0.10.5, 2026-12-14):** the user's new configuration had no `ElmoSim` any more and a new `Drive3` between the
  simulated devices. The app read it, then refused ("not on the bus: ElmoSim") and the whole line was without an answer: the master saw 0
  devices. The place to change it (Change mode, column "Is") wasn't found by the user. Proposed for 0.10.6, not started: Real / Simulated
  radio buttons for each device in the Bus box with one Apply, devices that don't fit or are new marked on their line, selected devices that
  are no longer in the ENI dropped with a note; the dialog keeps only the mode and the port.
