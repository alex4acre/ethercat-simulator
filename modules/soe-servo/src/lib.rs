// SPDX-License-Identifier: MIT
//
// soe-servo: a ctrlX DRIVE / IndraDrive on SoE (ServoDrive profile), as an ecat-sim device module (ABI 1).
//
// Parameters come from the device's .par file (data "par"): value, attribute, name, unit, min, max of every IDN.
// Behaviour (ctrlX DRIVE functions manual R911425358 ch. 8.3, parameter reference R911425449), checked on the
// real XCS2 at .22 with 0.1.2:
//   procedure commands (attribute bit 19): the master writes 3 = start, 1 = interrupt, 0 = clear; data status
//     7 in process -> 3 executed after command_ms (change bit S-0-0135 bit 5 set), 5 interrupted, 0 cleared
//   control word S-0-0134: bit 15 Drive On, 14 enable, 13 Halt (0 = halt), bits 8/9/11 operation mode
//   status word S-0-0135: bits 15/14 = 10 Ab / 11 AF, bits 10-8 actual mode, bit 5 change bit, bit 3 follows
//     command values; bits 12/11 (class 2/3) kept as they were at start; bit 0 toggles every cycle (the real XCS2
//     shows 0x8800/0x8801; not in the manual for this profile, every cycle is an assumption)
//   physics off: actual position = command position while following, actual velocity = commanded velocity,
//     torque from the machine side; diagnostic number A0012 (Ab) / A0010 (halt) / A0102 (position control), coded 0xC00A....
//   live parameters: what the last cycle used and produced answers instead of the .par value (Servo::live)
//   terminals (the machine side): position, velocity, enabled, following to the machine, in the .par's units and
//     decimals; the torque comes from it (0 until something writes it)
//   S/IP (TCP 35021, sip.rs): the drive's own network access, as DRIVE Connect uses it over EoE

#[path = "../../sdk/ecsm.rs"]
#[macro_use]
mod ecsm;
mod sip;

use ecsm::{Config, Device, Json, Terminals, Var};
use std::collections::BTreeMap;

const COMMAND_BIT: u32 = 1 << 19;
const EXECUTED: u8 = 0x3;
const IN_PROCESS: u8 = 0x7;
const INTERRUPTED: u8 = 0x5;
const ERROR: u8 = 0xF;

struct Param {
    attribute: u32,
    value: Option<Vec<u8>>,
    name: Vec<u8>,
    unit: Option<Vec<u8>>,
    min: Option<Vec<u8>>,
    max: Option<Vec<u8>>,
}

struct Servo {
    params: BTreeMap<u32, Param>,
    state: BTreeMap<u32, u8>,      // command idn -> data status
    started: BTreeMap<u32, i64>,   // command idn -> start time (us)
    change_bit: bool,
    command_us: i64,
    physics: bool,
    cw: Option<Var>,
    sw: Option<Var>,
    pos_cmd: Option<Var>,
    pos_act: Option<Var>,
    vel_cmd: Option<Var>,
    vel_act: Option<Var>,
    torque: Option<Var>,
    diag: Option<Var>,
    al: i32, // EtherCAT state: 1 INIT, 2 PREOP, 4 SAFEOP, 8 OP
    first_cycle: bool,
    kept_bits: i64,
    live: Live,
    plate: sip::Plate,
    sip: sip::Server,
    machine: Machine,
    cycles: u64,
    errors: Vec<String>,
}

/// What the last cycle used and produced (None: not in the process data, or no cycle yet).
#[derive(Default, Clone)]
struct Live {
    cw: Option<i64>,
    sw: Option<i64>,
    pos_cmd: Option<i64>,
    pos_act: Option<i64>,
    vel_cmd: Option<i64>,
    vel_act: Option<i64>,
    torque: Option<i64>,
    diag: Option<i64>,
    following: bool,
}

/// The machine side: terminals in engineering units.
#[derive(Default)]
struct Machine {
    t: Terminals,
    position: Option<(Var, f64)>, // terminal, raw units per unit
    velocity: Option<(Var, f64)>,
    enabled: Option<Var>,
    following: Option<Var>,
    torque: Option<(Var, f64)>,
}

impl Machine {
    fn new(params: &BTreeMap<u32, Param>, pos: bool, vel: bool, torque: bool) -> Machine {
        let scale = |idn: u32| -> Option<(f64, String)> {
            let p = params.get(&idn)?;
            let unit = p.unit.as_ref().map_or(String::new(), |u| String::from_utf8_lossy(&sip::utf8(u)).into_owned());
            Some((10f64.powi(((p.attribute >> 24) & 15) as i32), unit))
        };
        let mut m = Machine::default();
        let real = "types/plc/lreal";
        if let (true, Some((f, unit))) = (pos, scale(51)) {
            m.position = Some((m.t.add_from("Position", real, 64, &unit, "Actual position (S-0-0051)"), f));
        }
        if let (true, Some((f, unit))) = (vel, scale(535).or_else(|| scale(40))) {
            m.velocity = Some((m.t.add_from("Velocity", real, 64, &unit, "Actual velocity (S-0-0535)"), f));
        }
        m.enabled = Some(m.t.add_from("Enabled", "types/plc/bit", 1, "", "The drive has torque (AF)"));
        m.following = Some(m.t.add_from("Following", "types/plc/bit", 1, "", "The drive follows its command values"));
        if let (true, Some((f, unit))) = (torque, scale(84)) {
            m.torque = Some((m.t.add_to("Torque", real, 64, &unit, "Torque the machine loads the drive with (its S-0-0084)"), f));
        }
        m
    }

    fn show(&mut self, live: &Live, enabled: bool) {
        for (target, raw) in [(&self.position, live.pos_act), (&self.velocity, live.vel_act)] {
            if let (Some((v, f)), Some(raw)) = (target, raw) {
                v.put(&mut self.t.from_buf, (raw as f64 / f).to_bits() as i64);
            }
        }
        for (target, on) in [(&self.enabled, enabled), (&self.following, live.following)] {
            if let Some(v) = target {
                v.put(&mut self.t.from_buf, on as i64);
            }
        }
    }

    /// The torque in the drive's units, limited to what the process data variable holds.
    fn torque(&self, bits: usize) -> i64 {
        let x = self.torque.as_ref().map_or(0.0, |(v, f)| f64::from_bits(v.get(&self.t.to_buf) as u64) * f);
        let max = ((1i64 << (bits.clamp(2, 32) - 1)) - 1) as f64;
        if x.is_nan() { 0 } else { x.round().clamp(-max, max) as i64 }
    }
}

// --- .par ("SERCOS-ASCII") ------------------------------------------------------------------------------------

fn idn_number(t: &str) -> Option<u32> {
    // S-0-0017, P-0-0115, S-0-1050.0.8 (SI/SE in the high 16 bits)
    let t = t.trim();
    let b = t.as_bytes();
    if b.len() < 8 || (b[0] != b'S' && b[0] != b'P') || b[1] != b'-' || b[3] != b'-' {
        return None;
    }
    let set: u32 = (b[2] as char).to_digit(10)?;
    let rest = &t[4..];
    let mut parts = rest.split('.');
    let num: u32 = parts.next()?.parse().ok()?;
    let mut n = if b[0] == b'P' { 0x8000 } else { 0 } | (set << 12) | num;
    if let (Some(si), Some(se)) = (parts.next(), parts.next()) {
        n |= (si.parse::<u32>().ok()? << 24) | (se.parse::<u32>().ok()? << 16);
    }
    Some(n)
}

fn push_int(out: &mut Vec<u8>, v: i64, size: usize) {
    out.extend_from_slice(&v.to_le_bytes()[..size.min(8)]); // two's complement = what the drive sends
}

fn int_bytes(v: i64, size: usize) -> Vec<u8> {
    let mut out = Vec::with_capacity(size);
    push_int(&mut out, v, size);
    out
}

fn parse_int(t: &str) -> Option<i64> {
    let (neg, digits) = match t.as_bytes().first() {
        Some(b'-') => (true, &t[1..]),
        Some(b'+') => (false, &t[1..]),
        _ => (false, t),
    };
    if digits.is_empty() || !digits.bytes().all(|c| c.is_ascii_digit()) {
        return None;
    }
    let mut v: u64 = 0;
    for c in digits.bytes() {
        v = v.wrapping_mul(10).wrapping_add((c - b'0') as u64);
    }
    Some(if neg { (v as i64).wrapping_neg() } else { v as i64 })
}

/// One element as the drive stores it, appended to out.
fn element_into(out: &mut Vec<u8>, text: &str, size: usize, fmt: u32, decimals: u32) -> Option<()> {
    let t = text.trim();
    match fmt {
        6 => {
            let f: f64 = t.parse().ok()?;
            if size == 4 {
                out.extend_from_slice(&(f as f32).to_le_bytes())
            } else {
                out.extend_from_slice(&f.to_le_bytes())
            }
        }
        5 => push_int(out, idn_number(t)? as i64, size),
        0 => {
            let mut v: u64 = 0;
            for c in t.bytes() {
                match c {
                    b'0' => v <<= 1,
                    b'1' => v = (v << 1) | 1,
                    b'.' => {}
                    _ => return None,
                }
            }
            push_int(out, v as i64, size)
        }
        _ => {
            let v: i64 = if t.len() > 2 && (t.starts_with("0x") || t.starts_with("0X")) {
                u64::from_str_radix(&t[2..], 16).ok()? as i64
            } else if decimals > 0 {
                (t.parse::<f64>().ok()? * 10f64.powi(decimals as i32)).round() as i64
            } else if let Some(i) = parse_int(t) {
                i
            } else {
                t.parse::<f64>().ok()?.round() as i64
            };
            push_int(out, v, size)
        }
    }
    Some(())
}

fn element_bytes(text: &str, size: usize, fmt: u32, decimals: u32) -> Option<Vec<u8>> {
    let mut out = Vec::with_capacity(size);
    element_into(&mut out, text, size, fmt, decimals)?;
    Some(out)
}

fn text_element(t: &str) -> Vec<u8> {
    let b: Vec<u8> = t.chars().map(|c| c as u32 as u8).collect();
    let mut out = int_bytes(b.len() as i64, 2);
    push_int(&mut out, b.len() as i64, 2);
    out.extend(b);
    out
}

fn fixed_len(length: u32) -> Option<usize> {
    match length {
        1 => Some(2),
        2 => Some(4),
        3 => Some(8),
        _ => None,
    }
}

fn value_bytes(attr: u32, lines: &[&str]) -> Option<Vec<u8>> {
    let (length, fmt, dec) = ((attr >> 16) & 7, (attr >> 20) & 7, (attr >> 24) & 15);
    if let Some(n) = fixed_len(length) {
        return element_bytes(lines.first()?, n, fmt, dec);
    }
    if fmt == 4 {
        let mut head = lines.first()?.splitn(3, ' ');
        let actual: usize = head.next()?.parse().ok()?;
        let maximum: usize = head.next()?.parse().ok()?;
        let mut data: Vec<u8> = head.next().unwrap_or("").chars().map(|c| c as u32 as u8).collect();
        data.resize(actual, 0);
        let mut out = int_bytes(actual as i64, 2);
        push_int(&mut out, maximum as i64, 2);
        out.extend(data);
        return Some(out);
    }
    let elem = match length {
        4 => 1,
        5 => 2,
        6 => 4,
        7 => 8,
        _ => return None,
    };
    let actual: usize = lines.first()?.trim().parse().ok()?;
    let maximum: usize = lines.get(1)?.trim().parse().ok()?;
    let mut out = Vec::with_capacity(4 + actual);
    push_int(&mut out, actual as i64, 2);
    push_int(&mut out, maximum as i64, 2);
    for x in &lines[2..] {
        if !x.trim().is_empty() {
            element_into(&mut out, x, elem, fmt, dec)?;
        }
    }
    if out.len() != 4 + actual {
        return None;
    }
    Some(out)
}

fn parse_par(bytes: &[u8]) -> (BTreeMap<u32, Param>, Vec<String>) {
    let text: String = bytes.iter().map(|b| *b as char).collect(); // latin-1
    let mut params = BTreeMap::new();
    let mut errors = Vec::new();
    for (i, block) in text.split("\n|").enumerate() {
        if i == 0 {
            continue; // header: format, date, name, type plate, address
        }
        let lines: Vec<&str> = block.lines().map(|l| l.trim_end_matches('\r')).filter(|l| *l != "|").collect();
        let lines: Vec<&str> = if lines.first() == Some(&"") { lines[1..].to_vec() } else { lines };
        if lines.len() < 6 {
            continue;
        }
        let idn = match idn_number(lines[0]) {
            Some(n) => n,
            None => continue,
        };
        let attr = match u32::from_str_radix(lines[2].trim(), 2) {
            Ok(a) => a,
            Err(_) => continue,
        };
        let (length, fmt, dec) = ((attr >> 16) & 7, (attr >> 20) & 7, (attr >> 24) & 15);
        let limit = |t: &str| {
            if t == "--" {
                None
            } else {
                // a list's limits are those of one element
                let n = fixed_len(if (5..=7).contains(&length) { length - 4 } else { length });
                n.and_then(|n| element_bytes(t.strip_prefix("0b").unwrap_or(t), n, fmt, dec))
            }
        };
        let rest = &lines[6..];
        let value = if rest.is_empty() || rest == ["--"] { None } else { value_bytes(attr, rest) };
        if value.is_none() && !(rest.is_empty() || rest == ["--"]) {
            errors.push(lines[0].to_string());
        }
        params.insert(
            idn,
            Param {
                attribute: attr,
                value,
                name: text_element(lines[1]),
                unit: if lines[3] == "--" { None } else { Some(text_element(lines[3])) },
                min: limit(lines[4]),
                max: limit(lines[5]),
            },
        );
    }
    (params, errors)
}

// --- the device -------------------------------------------------------------------------------------------

const TEXTS: [(i64, &str); 3] = [
    (0xC00A_0010, "A0010 Drive HALT"),
    (0xC00A_0012, "A0012 Control and power sections ready for operation"),
    (0xC00A_0102, "A0102 Position mode, encoder 1"),
];

fn diag(code: u32) -> i64 {
    (0xC00A_0000u32 | code) as i64
}

impl Servo {
    fn is_command(&self, idn: u32) -> bool {
        self.params.get(&idn).map_or(false, |p| p.attribute & COMMAND_BIT != 0)
    }

    /// The parameter's value now: live from the last cycle where the process data has it, else as stored.
    fn value(&self, idn: u32) -> Option<Vec<u8>> {
        let stored = self.params.get(&idn)?.value.as_ref()?;
        let l = &self.live;
        let v = match idn {
            134 => l.cw,
            135 => l.sw,
            47 => l.pos_cmd,
            51 | 386 => l.pos_act,
            36 => l.vel_cmd,
            40 | 535 => l.vel_act,
            84 => l.torque,
            390 => l.diag,
            189 => match (l.following, l.pos_cmd, l.pos_act) {
                (true, Some(c), Some(a)) => Some(c.wrapping_sub(a)),
                (_, _, Some(_)) => Some(0),
                _ => None,
            },
            95 => {
                return Some(match TEXTS.iter().find(|(n, _)| Some(*n) == l.diag) {
                    Some((_, t)) => {
                        let mut out = int_bytes(t.len() as i64, 2);
                        out.extend_from_slice(stored.get(2..4).unwrap_or(&[100, 0])); // the maximum length stays
                        out.extend_from_slice(t.as_bytes());
                        out
                    }
                    None => stored.clone(),
                })
            }
            _ => None,
        };
        Some(match v {
            Some(v) => int_bytes(v, stored.len()),
            None => stored.clone(),
        })
    }

    fn data_state(&self, idn: u32) -> u8 {
        if self.is_command(idn) { self.state.get(&idn).copied().unwrap_or(0) } else { 0 }
    }

    fn store(&mut self, idn: u32, data: Vec<u8>) {
        if self.is_command(idn) {
            self.write_command(idn, &data);
        }
        if let Some(p) = self.params.get_mut(&idn) {
            p.value = Some(data);
        }
    }

    fn advance(&mut self) {
        if !self.state.values().any(|s| *s == IN_PROCESS) {
            return; // now_us is a call into the host: only when a command runs
        }
        let now = ecsm::now_us();
        for (idn, s) in self.state.iter_mut() {
            if *s == IN_PROCESS && now - self.started.get(idn).copied().unwrap_or(now) >= self.command_us {
                *s = EXECUTED; // no simulated errors yet: every command succeeds
                self.change_bit = true;
            }
        }
    }

    fn write_command(&mut self, idn: u32, data: &[u8]) {
        match data.first().copied().unwrap_or(0) & 3 {
            3 => {
                let s = self.state.get(&idn).copied().unwrap_or(0);
                if ![IN_PROCESS, EXECUTED, ERROR].contains(&s) {
                    self.state.insert(idn, IN_PROCESS);
                    self.started.insert(idn, ecsm::now_us());
                }
            }
            1 => {
                if self.state.get(&idn) == Some(&IN_PROCESS) {
                    self.state.insert(idn, INTERRUPTED);
                }
            }
            _ => {
                self.state.insert(idn, 0);
                self.started.remove(&idn);
                self.change_bit = self.state.values().any(|s| *s == EXECUTED || *s == ERROR);
            }
        }
    }

    fn soe(&mut self, op: &str, req: &Json) -> Json {
        let idn = req.get("idn").as_i64().unwrap_or(-1) as u32;
        let flags = req.get("elementFlags").as_str().unwrap_or("value").to_string();
        if !self.params.contains_key(&idn) {
            return ecsm::error("Ecat SoE: Does not exist");
        }
        if op == "write" {
            if flags != "value" {
                return ecsm::error("Ecat SoE: Element is write protected");
            }
            let data = req.get("data").bytes();
            self.store(idn, data);
            return Json::obj(vec![("response", Json::obj(vec![]))]);
        }
        self.advance();
        let p = &self.params[&idn];
        let data = match flags.as_str() {
            "value" => match self.value(idn) {
                Some(v) => v,
                None => return ecsm::error("Ecat SoE: Data not readable"),
            },
            "attribute" => p.attribute.to_le_bytes().to_vec(),
            "name" => p.name.clone(),
            "unit" => match &p.unit {
                Some(v) => v.clone(),
                None => return ecsm::error("Ecat SoE: No unit"),
            },
            "minValue" => match &p.min {
                Some(v) => v.clone(),
                None => return ecsm::error("Ecat SoE: No minimum input value"),
            },
            "maxValue" => match &p.max {
                Some(v) => v.clone(),
                None => return ecsm::error("Ecat SoE: No maximum input value"),
            },
            "dataState" => vec![self.data_state(idn), 0],
            _ => return ecsm::error("Ecat SoE: Element not supported"),
        };
        Json::obj(vec![(
            "response",
            Json::obj(vec![("elementFlags", Json::str(&flags)), ("data", Json::from_bytes(&data))]),
        )])
    }
}

impl Device for Servo {
    fn init(cfg: Config) -> Result<Self, String> {
        let par = cfg.data.get("par").ok_or("no parameter file (.par) for this drive")?;
        let (params, errors) = parse_par(par);
        if params.is_empty() {
            return Err("the parameter file has no parameters".into());
        }
        ecsm::log(
            ecsm::INFO,
            &format!("{}: {} parameters, {} values not readable from the .par", cfg.name, params.len(), errors.len()),
        );
        let s = &cfg.settings;
        let mut plate = sip::Plate::new(par, &cfg);
        plate.set_serial(s.get("serial").as_str().unwrap_or(""))?;
        let machine = Machine::new(
            &params,
            cfg.input(".Position_Controller_Position_actual_value").is_some(),
            cfg.input(".Velocity_controller_Velocity_actual_value").is_some(),
            cfg.input(".Torque_Force_Torque_actual_value").is_some(),
        );
        Ok(Servo {
            params,
            state: BTreeMap::new(),
            started: BTreeMap::new(),
            change_bit: false,
            command_us: (s.get("command_ms").as_f64().unwrap_or(100.0) * 1000.0) as i64,
            physics: s.get("physics").as_bool().unwrap_or(false),
            cw: cfg.output(".Servodrive_profile_Control_word"),
            sw: cfg.input(".Servodrive_profile_Status_word"),
            pos_cmd: cfg.output(".Cyclic_Position_control_Command_value"),
            pos_act: cfg.input(".Position_Controller_Position_actual_value"),
            vel_cmd: cfg.output(".Target_velocity"),
            vel_act: cfg.input(".Velocity_controller_Velocity_actual_value"),
            torque: cfg.input(".Torque_Force_Torque_actual_value"),
            diag: cfg.input(".Diagnostic_message_Number"),
            al: 1,
            first_cycle: true,
            kept_bits: 0,
            live: Live::default(),
            plate,
            sip: sip::Server::default(),
            machine,
            cycles: 0,
            errors,
        })
    }

    fn transition(&mut self, _from: i32, to: i32) -> Result<(), String> {
        self.al = to;
        if to != 8 {
            let off = Live { pos_act: self.live.pos_act, vel_act: self.live.vel_act.map(|_| 0), ..Live::default() };
            self.machine.show(&off, false); // no torque outside Op
        }
        Ok(())
    }

    fn cycle(&mut self, out: &[u8], inp: &mut [u8], _dt_us: u32) {
        self.advance();
        if self.al < 4 {
            return; // no process data below SafeOp: the inputs keep their last values
        }
        self.cycles += 1;
        let (cw_v, sw_v) = match (&self.cw, &self.sw) {
            (Some(c), Some(s)) => (c, s),
            _ => return,
        };
        let mut live = Live::default();
        if self.first_cycle {
            self.kept_bits = sw_v.get(inp) & 0x1800; // class 2/3 bits as the drive started
        }
        // SafeOp: inputs only, the drive ignores the outputs (an enabled axis is off then)
        let cw = if self.al == 8 { cw_v.get(out) } else { 0 };
        let (on, enable, run) = (cw & 0x8000 != 0, cw & 0x4000 != 0, cw & 0x2000 != 0);
        let af = on && enable;
        let mut sw = self.kept_bits | if af { 0xC000 } else { 0x8000 };
        sw |= ((cw >> 8) & 3) << 8 | ((cw >> 11) & 1) << 10;
        sw |= (self.cycles & 1) as i64; // fresh data: a master can see a repeated telegram
        if self.change_bit {
            sw |= 0x20;
        }
        let following = af && run;
        if following {
            sw |= 0x08;
        }
        sw_v.put(inp, sw);
        if let (Some(c), Some(a)) = (&self.pos_cmd, &self.pos_act) {
            let command = c.get(out);
            live.pos_cmd = Some(command);
            live.pos_act = if following {
                a.put(inp, command);
                Some(command)
            } else if self.first_cycle || self.live.pos_act.is_none() {
                Some(a.get(inp))
            } else {
                self.live.pos_act // unchanged while not following
            };
        }
        if let Some(a) = &self.vel_act {
            live.vel_cmd = self.vel_cmd.as_ref().map(|c| c.get(out));
            let v = if following { live.vel_cmd.unwrap_or(0) } else { 0 };
            live.vel_act = Some(v);
            a.put(inp, v);
        }
        if let Some(t) = &self.torque {
            let load = self.machine.torque(t.bitsize);
            live.torque = Some(load);
            t.put(inp, load);
        }
        let number = diag(if following { 0x0102 } else if af { 0x0010 } else { 0x0012 });
        if let Some(d) = &self.diag {
            d.put(inp, number);
        }
        live.cw = Some(cw);
        live.sw = Some(sw);
        live.diag = Some(number);
        live.following = following;
        self.machine.show(&live, af);
        self.live = live;
        self.first_cycle = false;
    }

    fn mailbox(&mut self, req: &Json) -> Json {
        match req.get("protocol").as_str() {
            Some("SoE") => {
                let op = req.get("op").as_str().unwrap_or("read").to_string();
                self.soe(&op, req.get("request"))
            }
            _ => ecsm::error("Ecat: Protocol not supported"),
        }
    }

    fn settings(&mut self, changes: &Json) -> Result<(), String> {
        if let Some(ms) = changes.get("command_ms").as_f64() {
            if !(0.0..=60000.0).contains(&ms) {
                return Err("command_ms must be 0..60000".into());
            }
            self.command_us = (ms * 1000.0) as i64;
        }
        if let Some(p) = changes.get("physics").as_bool() {
            self.physics = p;
        }
        if let Some(s) = changes.get("serial").as_str() {
            self.plate.set_serial(s)?;
        }
        Ok(())
    }

    fn net_open(&mut self, conn: i32) -> Result<(), String> {
        self.sip.open(conn);
        Ok(())
    }

    fn net_data(&mut self, conn: i32, data: &[u8]) -> Vec<u8> {
        self.sip_data(conn, data)
    }

    fn net_close(&mut self, conn: i32) {
        self.sip.close(conn);
    }

    fn terminals(&self) -> Option<&Terminals> {
        Some(&self.machine.t)
    }

    fn state(&self) -> Json {
        let commands: Vec<Json> = self
            .state
            .iter()
            .filter(|(_, s)| **s != 0)
            .map(|(i, s)| Json::obj(vec![("idn", Json::num(*i as f64)), ("state", Json::num(*s as f64))]))
            .collect();
        Json::obj(vec![
            ("parameters", Json::num(self.params.len() as f64)),
            ("par_errors", Json::Arr(self.errors.iter().map(|e| Json::str(e)).collect())),
            ("cycles", Json::num(self.cycles as f64)),
            ("commands", Json::Arr(commands)),
            ("physics", Json::Bool(self.physics)),
            (
                "process",
                Json::obj(vec![
                    ("control_word", self.live.cw.map_or(Json::Null, |v| Json::num(v as f64))),
                    ("status_word", self.live.sw.map_or(Json::Null, |v| Json::num(v as f64))),
                    ("following", Json::Bool(self.live.following)),
                ]),
            ),
            ("sip", self.sip.state()),
            ("files", Json::Arr(vec![self.plate.connection_file()])),
        ])
    }
}

export_device!(Servo);
