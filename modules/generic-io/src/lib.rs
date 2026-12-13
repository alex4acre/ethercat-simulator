// SPDX-License-Identifier: MIT
//
// generic-io: an I/O device with whatever channels the ENI gives it, as an ecat-sim device module (ABI 1).
//
// Every output channel goes to the machine side as it is, every input channel comes from there (the terminals:
// app/machine.py: from_devices and to_devices). No logic in between.
//   Op: outputs and inputs work. SafeOp: inputs work, the outputs are off (0). Below SafeOp: outputs off, inputs keep
//   their last values.
// CoE: with an object dictionary (the device's ESI or parameter file, sdk/coe.rs) the device answers SDO and SDO
// information requests; without one it has no CoE, everything else works the same.
// What the device says about itself is not a terminal: supply voltages and currents, "voltage ok", error and
// overload bits, the DC cycle counter. Those come from the settings, as a healthy device sends them (the values of the
// XB-EC-12 recorded on .22, 2026-12-10: 23986 mV, Periphery_voltage_ok 1, all others 0).

#[path = "../../sdk/ecsm.rs"]
#[macro_use]
mod ecsm;
#[path = "../../sdk/coe.rs"]
mod coe;

use ecsm::{Config, Device, Json, Terminals, Var};

#[derive(Clone, Copy, PartialEq)]
enum Status {
    VoltageOk,
    Error,
    PeripheryVoltage,   // mV
    LogicVoltage,       // mV
    PeripheryUnder,
    Counter,
    Zero,
}

struct Io {
    outputs: Vec<(Var, Var)>,       // process data, terminal
    inputs: Vec<(Var, Var)>,
    status: Vec<(Var, Status)>,
    terminals: Terminals,
    supply: bool,
    error: bool,
    al: i32,
    cycles: u64,
    coe: Option<coe::Coe>,
}

/// Whether an input is the device's own status and not a channel: by its name, as Rexroth's ESI files name them.
fn status_of(name: &str) -> Option<Status> {
    let entry = name.rsplit('.').next().unwrap_or(name);
    Some(match entry {
        "Periphery_voltage_ok" => Status::VoltageOk,
        "Error" => Status::Error,
        "UP_Voltage" => Status::PeripheryVoltage,
        "UL_Voltage" => Status::LogicVoltage,
        "UP_Undervoltage" => Status::PeripheryUnder,
        "DC_Cycle_Counter" => Status::Counter,
        "UP_Current" | "UL_Current" | "UL_Undervoltage" => Status::Zero,
        _ if entry.ends_with("_Overvoltage") || entry.ends_with("_Overcurrent") || entry.ends_with("_Range_limit_active") => Status::Zero,
        _ => return None,
    })
}

impl Io {
    fn apply(&mut self, s: &Json) {
        if let Some(b) = s.get("supply").as_bool() {
            self.supply = b;
        }
        if let Some(b) = s.get("error").as_bool() {
            self.error = b;
        }
    }
}

impl Device for Io {
    fn init(cfg: Config) -> Result<Self, String> {
        let mut t = Terminals::default();
        let short = |v: &Var| v.name.splitn(2, '/').last().unwrap_or("").to_string();
        let outputs = cfg
            .outputs
            .iter()
            .map(|v| (v.clone(), t.add_from(&short(v), &v.typ, v.bitsize, "", &format!("{}: output", cfg.name))))
            .collect();
        let (mut inputs, mut status) = (Vec::new(), Vec::new());
        for v in &cfg.inputs {
            match status_of(&v.name) {
                Some(s) => status.push((v.clone(), s)),
                None => inputs.push((v.clone(), t.add_to(&short(v), &v.typ, v.bitsize, "", &format!("{}: input", cfg.name)))),
            }
        }
        let mut io = Io { outputs, inputs, status, terminals: t, supply: true, error: false, al: 1, cycles: 0, coe: coe::Coe::new(&cfg, "coe")? };
        io.apply(&cfg.settings);
        ecsm::log(ecsm::INFO, &format!("{}: {} outputs, {} inputs, {} status values, {}", cfg.name, io.outputs.len(), io.inputs.len(), io.status.len(),
            io.coe.as_ref().map_or("no object dictionary".to_string(), |c| format!("{} CoE objects", c.objects.len()))));
        Ok(io)
    }

    fn transition(&mut self, from: i32, to: i32) -> Result<(), String> {
        if let Some(c) = &mut self.coe {
            c.transition(from, to);
        }
        self.al = to;
        if to != 8 {
            self.terminals.from_buf.fill(0);
        }
        Ok(())
    }

    fn cycle(&mut self, out: &[u8], inp: &mut [u8], _dt_us: u32) {
        if self.al < 4 {
            return;
        }
        self.cycles += 1;
        if self.al == 8 {
            for (v, t) in &self.outputs {
                ecsm::copy(v, out, t, &mut self.terminals.from_buf);
            }
        }
        for (v, t) in &self.inputs {
            ecsm::copy(t, &self.terminals.to_buf, v, inp);
        }
        for (v, s) in &self.status {
            v.put(inp, match s {
                Status::VoltageOk => self.supply as i64,
                Status::Error => self.error as i64,
                Status::PeripheryVoltage => if self.supply { 24000 } else { 0 },
                Status::LogicVoltage => 24000,
                Status::PeripheryUnder => !self.supply as i64,
                Status::Counter => self.cycles as i64,
                Status::Zero => 0,
            });
        }
        if let Some(c) = &mut self.coe {
            c.cycle(out, inp);
        }
    }

    fn mailbox(&mut self, req: &Json) -> Json {
        self.coe.as_mut().map_or_else(coe::none, |c| c.mailbox(req))
    }

    fn settings(&mut self, changes: &Json) -> Result<(), String> {
        self.apply(changes);
        Ok(())
    }

    fn terminals(&self) -> Option<&Terminals> {
        Some(&self.terminals)
    }

    fn state(&self) -> Json {
        Json::obj(vec![
            ("outputs", Json::num(self.outputs.len() as f64)),
            ("inputs", Json::num(self.inputs.len() as f64)),
            ("status_values", Json::num(self.status.len() as f64)),
            ("coe_objects", Json::num(self.coe.as_ref().map_or(0, |c| c.objects.len()) as f64)),
            ("cycles", Json::num(self.cycles as f64)),
        ])
    }
}

export_device!(Io);
