// SPDX-License-Identifier: MIT
//
// cia402: a CoE servo drive (CiA 402 / IEC 61800-7-201), as an ecat-sim device module (ABI 1).
//
// The object dictionary comes from the drive's ESI or parameter file (data "coe", sdk/coe.rs). An axis is there for every
// control word: 0x6040, and 0x800 further for each next axis (0x6840, ..), as in CiA 402 and ETG.6010.
// Every object below is used where the ENI puts it: in the process data, or by SDO when it is not mapped.
//   States: control word 0x6040 -> status word 0x6041, one state change per cycle. Fault reset is the rising edge of bit 7.
//   Modes 0x6060: 8 cyclic position, 9 cyclic velocity, 10 cyclic torque, 6 homing. Others are not taken over (0x6061 stays).
//   No load model: the actual position is the target of this cycle (cyclic position), the integrated target velocity (cyclic
//     velocity) or stands still (cyclic torque). Homing ends at once, the position is then the home offset 0x607C.
//   Software limits 0x607D (minimum < maximum) hold the position there, status bit 11.
//   Below Op the outputs don't count: the axes are off.
//   Terminals per axis: position, velocity, enabled to the machine, in the drive's own units; the torque comes from it.
// Not there: profile modes, touch probe, emergency messages, the safety module's objects and process data (stay 0).

#[path = "../../sdk/ecsm.rs"]
#[macro_use]
mod ecsm;
#[path = "../../sdk/coe.rs"]
mod coe;

use coe::{Coe, Slot};
use ecsm::{Config, Device, Json, Terminals, Var};

#[derive(Clone, Copy, PartialEq)]
enum State {
    SwitchOnDisabled,
    ReadyToSwitchOn,
    SwitchedOn,
    OperationEnabled,
    QuickStop,
    Fault,
}

impl State {
    fn bits(self) -> i64 {
        match self {
            State::SwitchOnDisabled => 0x40,
            State::ReadyToSwitchOn => 0x21,
            State::SwitchedOn => 0x23,
            State::OperationEnabled => 0x27,
            State::QuickStop => 0x07,
            State::Fault => 0x08,
        }
    }

    fn name(self) -> &'static str {
        match self {
            State::SwitchOnDisabled => "switch on disabled",
            State::ReadyToSwitchOn => "ready to switch on",
            State::SwitchedOn => "switched on",
            State::OperationEnabled => "operation enabled",
            State::QuickStop => "quick stop active",
            State::Fault => "fault",
        }
    }

    /// The next state for a control word (faults are handled before).
    fn next(self, cw: i64, stay_in_quick_stop: bool) -> State {
        use State::*;
        if cw & 0x02 == 0 {
            return SwitchOnDisabled;                                    // disable voltage
        }
        if cw & 0x04 == 0 {
            return match self {                                         // quick stop
                OperationEnabled => QuickStop,
                QuickStop if stay_in_quick_stop => QuickStop,
                _ => SwitchOnDisabled,
            };
        }
        match (self, cw & 0x0F) {
            (QuickStop, 0x0F) if stay_in_quick_stop => OperationEnabled,
            (QuickStop, _) => if stay_in_quick_stop { QuickStop } else { SwitchOnDisabled },
            (SwitchOnDisabled, 0x06 | 0x0E) => ReadyToSwitchOn,
            (SwitchOnDisabled, _) => SwitchOnDisabled,
            (_, 0x06 | 0x0E) => ReadyToSwitchOn,
            (ReadyToSwitchOn, _) => SwitchedOn,
            (_, 0x0F) => OperationEnabled,
            _ => SwitchedOn,
        }
    }
}

struct Slots {
    control: Slot,
    status: Slot,
    mode: Option<Slot>,
    mode_display: Option<Slot>,
    error: Option<Slot>,
    quick_stop_option: Option<Slot>,
    target_position: Option<Slot>,
    position_offset: Option<Slot>,
    target_velocity: Option<Slot>,
    velocity_offset: Option<Slot>,
    target_torque: Option<Slot>,
    home_offset: Option<Slot>,
    limit_min: Option<Slot>,
    limit_max: Option<Slot>,
    position: Option<Slot>,
    velocity: Option<Slot>,
    torque: Option<Slot>,
    position_demand: Vec<Slot>,     // 0x6062, 0x6063, 0x60FC: the same value without a load model
    velocity_demand: Vec<Slot>,     // 0x606B, 0x6069
    torque_demand: Option<Slot>,
}

struct Out {
    position: Var,
    velocity: Var,
    enabled: Var,
    torque: Var,
}

struct Axis {
    s: Slots,
    out: Out,
    state: State,
    cw: i64,
    sw: i64,
    mode: i64,
    error: i64,
    pos: f64,                       // cyclic velocity adds fractions
    vel: i64,
    homed: bool,
    started: bool,
    inject: i64,                    // fault of the settings, 0 = none
}

struct Drive {
    coe: Coe,
    axes: Vec<Axis>,
    rest: Vec<Slot>,                // mapped inputs nothing here computes: their dictionary value
    error_register: Option<Slot>,
    terminals: Terminals,
    power: bool,
    al: i32,
    cycles: u64,
}

const UNDERVOLTAGE: i64 = 0x3220;

/// "8611" -> every axis, "2:8611" -> axis 2 (from 1); "" -> none.
fn parse_fault(text: &str) -> Result<(Option<usize>, i64), String> {
    let t = text.trim();
    if t.is_empty() {
        return Ok((None, 0));
    }
    let bad = || format!("Fault {t:?}: an error code in hex is expected, e.g. 8611 or 2:8611");
    let (axis, code) = match t.split_once(':') {
        Some((a, c)) => (Some(a.trim().parse::<usize>().ok().filter(|a| *a > 0).ok_or_else(bad)?), c.trim()),
        None => (None, t),
    };
    let code = u16::from_str_radix(code.trim_start_matches("0x"), 16).map_err(|_| bad())?;
    Ok((axis, code as i64))
}

impl Axis {
    fn new(coe: &Coe, n: u16, name: &str, t: &mut Terminals, prefix: &str) -> Result<Axis, String> {
        let s = |index: u16, sub: u8| coe.slot(index + 0x800 * n, sub);
        let need = |index: u16, what: &str| s(index, 0).ok_or(format!("the object dictionary has no {what} 0x{:04X}", index + 0x800 * n));
        let all = |list: &[u16]| list.iter().filter_map(|i| s(*i, 0)).collect();
        let slots = Slots {
            control: need(0x6040, "control word")?,
            status: need(0x6041, "status word")?,
            mode: s(0x6060, 0),
            mode_display: s(0x6061, 0),
            error: s(0x603F, 0),
            quick_stop_option: s(0x605A, 0),
            target_position: s(0x607A, 0),
            position_offset: s(0x60B0, 0),
            target_velocity: s(0x60FF, 0),
            velocity_offset: s(0x60B1, 0),
            target_torque: s(0x6071, 0),
            home_offset: s(0x607C, 0),
            limit_min: s(0x607D, 1),
            limit_max: s(0x607D, 2),
            position: s(0x6064, 0),
            velocity: s(0x606C, 0),
            torque: s(0x6077, 0),
            position_demand: all(&[0x6062, 0x6063, 0x60FC]),
            velocity_demand: all(&[0x606B, 0x6069]),
            torque_demand: s(0x6074, 0),
        };
        let real = "types/plc/lreal";
        let text = |what: &str, object: u16| format!("{name}: {what} (0x{:04X})", object + 0x800 * n);
        let out = Out {
            position: t.add_from(&format!("{prefix}Position"), real, 64, "", &text("actual position in the drive's position units", 0x6064)),
            velocity: t.add_from(&format!("{prefix}Velocity"), real, 64, "", &text("actual velocity in the drive's position units per second", 0x606C)),
            enabled: t.add_from(&format!("{prefix}Enabled"), "types/plc/bit", 1, "", &text("operation enabled, the axis has torque", 0x6041)),
            torque: t.add_to(&format!("{prefix}Torque"), real, 64, "%", &text("torque the machine loads the axis with, of the rated torque", 0x6077)),
        };
        Ok(Axis { s: slots, out, state: State::SwitchOnDisabled, cw: 0, sw: 0, mode: 0, error: 0, pos: 0.0, vel: 0, homed: false, started: false, inject: 0 })
    }

    fn off(&mut self) {
        if self.state != State::Fault {
            self.state = State::SwitchOnDisabled;
        }
        self.cw = 0;
        self.vel = 0;
    }

    fn cycle(&mut self, coe: &mut Coe, out: &[u8], inp: &mut [u8], op: bool, power: bool, t: &mut Terminals, dt: f64) {
        let s = &self.s;
        let get = |coe: &Coe, slot: &Option<Slot>| slot.as_ref().map_or(0, |x| coe.get(x, out));
        if !self.started {
            self.started = true;
            // where the axis stands: the parameter file's 0x6064
            self.pos = s.position.as_ref().map_or(0, |x| coe.get(x, out)) as f64;
            self.mode = get(coe, &s.mode_display);
        }
        let cw = if op { coe.get(&s.control, out) } else { 0 };
        let rising = cw & !self.cw;
        self.cw = cw;

        // state
        let trip = if self.inject != 0 { self.inject } else if !power && self.state == State::OperationEnabled { UNDERVOLTAGE } else { 0 };
        if trip != 0 && self.state != State::Fault {
            self.state = State::Fault;
            self.error = trip;
        } else if self.state == State::Fault {
            if rising & 0x80 != 0 && self.inject == 0 {
                self.state = State::SwitchOnDisabled;
                self.error = 0;
            }
        } else {
            let stay = matches!(get(coe, &s.quick_stop_option), 5..=8);
            self.state = if power { self.state.next(cw, stay) } else { State::SwitchOnDisabled };
        }
        let wanted = get(coe, &s.mode);
        if s.mode.is_none() {
            self.mode = 8;
        } else if [6, 8, 9, 10].contains(&wanted) && wanted != self.mode {
            self.mode = wanted;
            self.homed = false;
        }

        // motion
        let before = self.pos;
        let enabled = self.state == State::OperationEnabled;
        let moving = enabled && cw & 0x100 == 0;                        // bit 8: halt
        let (mut status, mut demand_torque) = (0, 0);
        self.vel = 0;
        if moving {
            match self.mode {
                8 => if s.target_position.is_some() {
                    self.pos = (get(coe, &s.target_position) + get(coe, &s.position_offset)) as f64;
                    status |= 0x1000;                                   // follows the command value
                },
                9 => {
                    self.vel = get(coe, &s.target_velocity) + get(coe, &s.velocity_offset);
                    self.pos += self.vel as f64 * dt;
                    status |= 0x1000;
                }
                10 => {
                    demand_torque = get(coe, &s.target_torque);
                    status |= 0x1000;
                }
                6 => {
                    if rising & 0x10 != 0 {
                        self.pos = get(coe, &s.home_offset) as f64;
                        self.homed = true;
                    }
                    if self.homed {
                        status |= 0x1400;                               // reached, homing attained
                    }
                }
                _ => {}
            }
        }
        let (lo, hi) = (get(coe, &s.limit_min), get(coe, &s.limit_max));
        if moving && self.mode != 6 && lo < hi && !(lo as f64..=hi as f64).contains(&self.pos) {
            self.pos = self.pos.clamp(lo as f64, hi as f64);
            if self.mode == 9 {
                self.vel = 0;
            }
            status |= 0x0800;
        }
        // a 32 bit position runs over; the velocity doesn't jump there
        self.pos = wrap(self.pos);
        if self.mode == 8 && moving && dt > 0.0 {
            self.vel = (wrap(self.pos - before) / dt).round() as i64;
        }

        self.sw = self.state.bits() | 0x0200 | if power { 0x10 } else { 0 } | status;  // bit 9: remote
        let (pos, vel) = (self.pos.floor() as i64, self.vel.clamp(i32::MIN as i64, i32::MAX as i64));
        let load = f64::from_bits(self.out.torque.get(&t.to_buf) as u64) * 10.0;        // % -> 0.1 %
        let load = if load.is_nan() { 0 } else { load.round().clamp(-32767.0, 32767.0) as i64 };
        coe.set(&s.status, self.sw, inp);
        for (slot, v) in [(&s.mode_display, self.mode), (&s.error, self.error), (&s.position, pos), (&s.velocity, vel), (&s.torque, load), (&s.torque_demand, demand_torque)] {
            if let Some(x) = slot {
                coe.set(x, v, inp);
            }
        }
        for (list, v) in [(&s.position_demand, pos), (&s.velocity_demand, vel)] {
            for x in list {
                coe.set(x, v, inp);
            }
        }
        self.show(t);
    }

    fn show(&self, t: &mut Terminals) {
        self.out.position.put(&mut t.from_buf, self.pos.to_bits() as i64);
        self.out.velocity.put(&mut t.from_buf, (self.vel as f64).to_bits() as i64);
        self.out.enabled.put(&mut t.from_buf, (self.state == State::OperationEnabled) as i64);
    }
}

/// Into the range of a 32 bit integer, running over at its ends.
fn wrap(x: f64) -> f64 {
    const ALL: f64 = 4294967296.0;
    if (-ALL / 2.0..ALL / 2.0).contains(&x) { x } else { x - ((x + ALL / 2.0) / ALL).floor() * ALL }
}

impl Drive {
    fn apply(&mut self, s: &Json) -> Result<(), String> {
        if let Some(text) = s.get("fault").as_str() {
            let (axis, code) = parse_fault(text)?;
            if axis.map_or(false, |a| a > self.axes.len()) {
                return Err(format!("Fault {text:?}: the drive has {} axes", self.axes.len()));
            }
            for (i, a) in self.axes.iter_mut().enumerate() {
                a.inject = if axis.map_or(true, |n| n == i + 1) { code } else { 0 };
            }
        }
        if let Some(b) = s.get("power").as_bool() {
            self.power = b;
        }
        Ok(())
    }
}

impl Device for Drive {
    fn init(cfg: Config) -> Result<Self, String> {
        let coe = Coe::new(&cfg, "coe")?.ok_or("no object dictionary for this drive")?;
        let numbers: Vec<u16> = (0..8).filter(|n| coe.slot(0x6040 + 0x800 * n, 0).is_some()).collect();
        if numbers.is_empty() {
            return Err("the object dictionary has no control word (0x6040): not a CiA 402 drive".into());
        }
        let mut t = Terminals::default();
        let mut axes = Vec::new();
        for n in &numbers {
            let prefix = if numbers.len() > 1 { format!("Axis{}_", n + 1) } else { String::new() };
            axes.push(Axis::new(&coe, *n, &cfg.name, &mut t, &prefix)?);
        }
        let live = [0x603F, 0x6041, 0x6061, 0x6062, 0x6063, 0x6064, 0x6069, 0x606B, 0x606C, 0x6074, 0x6077, 0x60FC];
        let rest = coe.mapped_inputs().into_iter()
            .filter(|(i, _)| *i != 0x1001 && !(*i >= 0x6000 && *i < 0xA000 && live.contains(&(0x6000 + (i - 0x6000) % 0x800))))
            .filter_map(|(i, s)| coe.slot(i, s)).collect();
        let mut d = Drive { error_register: coe.slot(0x1001, 0), coe, axes, rest, terminals: t, power: true, al: 1, cycles: 0 };
        d.apply(&cfg.settings)?;
        ecsm::log(ecsm::INFO, &format!("{}: {} axes, {} CoE objects", cfg.name, d.axes.len(), d.coe.objects.len()));
        Ok(d)
    }

    fn transition(&mut self, from: i32, to: i32) -> Result<(), String> {
        self.coe.transition(from, to);
        self.al = to;
        if to != 8 {
            for a in &mut self.axes {
                a.off();
                a.show(&mut self.terminals);
            }
        }
        Ok(())
    }

    fn cycle(&mut self, out: &[u8], inp: &mut [u8], dt_us: u32) {
        if self.al < 4 {
            return;                                                     // the inputs keep their last values
        }
        self.cycles += 1;
        for a in &mut self.axes {
            a.cycle(&mut self.coe, out, inp, self.al == 8, self.power, &mut self.terminals, dt_us as f64 / 1e6);
        }
        for s in &self.rest {
            let v = self.coe.get(s, out);
            self.coe.set(s, v, inp);
        }
        if let Some(s) = &self.error_register {
            let any = self.axes.iter().any(|a| a.state == State::Fault);
            self.coe.set(s, any as i64, inp);
        }
        self.coe.cycle(out, inp);
    }

    fn mailbox(&mut self, req: &Json) -> Json {
        self.coe.mailbox(req)
    }

    fn settings(&mut self, changes: &Json) -> Result<(), String> {
        self.apply(changes)
    }

    fn terminals(&self) -> Option<&Terminals> {
        Some(&self.terminals)
    }

    fn state(&self) -> Json {
        Json::obj(vec![
            ("coe_objects", Json::num(self.coe.objects.len() as f64)),
            ("cycles", Json::num(self.cycles as f64)),
            ("axes", Json::Arr(self.axes.iter().map(|a| Json::obj(vec![
                ("state", Json::str(a.state.name())),
                ("control_word", Json::num(a.cw as f64)),
                ("status_word", Json::num(a.sw as f64)),
                ("mode", Json::num(a.mode as f64)),
                ("position", Json::num(a.pos)),
                ("velocity", Json::num(a.vel as f64)),
                ("error_code", Json::num(a.error as f64)),
            ])).collect())),
        ])
    }
}

export_device!(Drive);
