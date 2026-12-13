// SPDX-License-Identifier: MIT
//
// coe: the CoE object dictionary of a device module (SDO read/write, complete access, SDO information), next to ecsm.rs.
//
//     #[path = "../../sdk/coe.rs"]
//     mod coe;
//
// module.json: "mailbox": ["CoE"] and a data entry with "kind": "coe"; the core then takes an ESI or a parameter file for
// the device and hands over data["<key>"] as
//     {"objects": [[index, data type, object code, name, [[subindex, data type, bits, access, name, value hex, varying], ..]], ..]}
// and in the init JSON "coe_startup": [[transitions, index, subindex, complete access, data], ..]  the ENI's startup writes
//                      "coe_pdo": [[index, subindex, bits, 0 outputs / 1 inputs, bit offset], ..]  objects in the process data
// Without that data file there is no CoE: Coe::new gives None.
//
// The answers are the bytes the real master hands on (ETG.1000.6 SDO information), checked against ctrlX I/O recorded on a
// ctrlX CORE X3. The error texts seen on the real master are marked; the others are its texts in wording only.

use crate::ecsm::{self, Config, Json, Var};

const NO_PROTOCOL: &str = "Ecat CoE: Protocol not supported";                       // seen
const UNSUPPORTED: &str = "Ecat SDO: Unsupported access to an object";              // seen (padding)
const WRITE_ONLY: &str = "Ecat SDO: Attempt to read a write only object";           // seen
const READ_ONLY: &str = "Ecat SDO: Attempt to write a read only object";
const NO_OBJECT: &str = "Ecat SDO: Object does not exist in the object dictionary";
const NO_SUBINDEX: &str = "Ecat SDO: Subindex does not exist";                      // seen
const TOO_LONG: &str = "Ecat SDO: Incorrect data type (parameter too long)";
const TOO_SHORT: &str = "Ecat SDO: Incorrect data type (parameter too short)";
const RANGE: &str = "Ecat SDO: Parameter value out of range";
const STATE: &str = "Ecat SDO: No data transfer (device state)";

pub struct Entry {
    pub sub: u8,
    dtype: u16,
    pub bits: usize,
    access: u16,
    name: String,
    pub value: Vec<u8>,
    varying: bool,
    /// in the process data: inputs?, bit offset
    pdo: Option<(bool, usize)>,
}

pub struct Object {
    pub index: u16,
    dtype: u16,
    code: u8,
    name: String,
    pub entries: Vec<Entry>,
}

struct Startup {
    transitions: Vec<(i32, i32)>,
    index: u16,
    sub: u8,
    complete: bool,
    data: Vec<u8>,
}

pub struct Coe {
    pub objects: Vec<Object>,       // by index
    startup: Vec<Startup>,
    outputs: Vec<u8>,               // the process data of the last cycle
    inputs: Vec<u8>,
    al: i32,
}

fn hex(text: &str) -> Vec<u8> {
    let d: Vec<u8> = text.bytes().filter_map(|c| (c as char).to_digit(16).map(|x| x as u8)).collect();
    d.chunks_exact(2).map(|p| p[0] << 4 | p[1]).collect()
}

fn bit(buf: &[u8], at: usize) -> bool {
    buf.get(at / 8).map_or(false, |b| b & (1 << (at % 8)) != 0)
}

fn get_bits(buf: &[u8], at: usize, bits: usize) -> Vec<u8> {
    if at % 8 == 0 && bits % 8 == 0 && (at + bits) / 8 <= buf.len() {
        return buf[at / 8..(at + bits) / 8].to_vec();
    }
    let mut out = vec![0; (bits + 7) / 8];
    for i in (0..bits).filter(|i| bit(buf, at + i)) {
        out[i / 8] |= 1 << (i % 8);
    }
    out
}

fn put_bits(buf: &mut Vec<u8>, at: usize, bits: usize, value: &[u8]) {
    buf.resize(buf.len().max((at + bits + 7) / 8), 0);
    for i in (0..bits).filter(|i| bit(value, *i)) {
        buf[(at + i) / 8] |= 1 << ((at + i) % 8);
    }
}

/// A fixed size value has its size; texts and byte strings may be shorter.
fn check(e: &Entry, data: &[u8]) -> Result<(), &'static str> {
    let size = (e.bits + 7) / 8;
    if data.len() > size {
        return Err(TOO_LONG);
    }
    if data.len() < size && !e.varying {
        return Err(TOO_SHORT);
    }
    if (e.bits..8 * data.len()).any(|i| bit(data, i)) {
        return Err(RANGE);
    }
    Ok(())
}

/// One value for the cyclic part of a module: in the process data when the ENI maps it, else in the dictionary.
pub struct Slot {
    object: usize,
    entry: usize,
    stored: Var,
    mapped: Option<(bool, Var)>,    // inputs?
}

#[allow(dead_code)] // not every module has a cyclic part that uses objects
impl Coe {
    pub fn slot(&self, index: u16, sub: u8) -> Option<Slot> {
        let (object, entry) = self.find(index as i64, sub as i64).ok()?;
        let e = &self.objects[object].entries[entry];
        if e.bits == 0 || e.bits > 64 || e.varying || e.access == 0 {
            return None;
        }
        let var = |at| Var { name: String::new(), bitoffset: at, bitsize: e.bits, signed: matches!(e.dtype, 2 | 3 | 4 | 0x15), typ: String::new() };
        Some(Slot { object, entry, stored: var(0), mapped: e.pdo.map(|(inputs, at)| (inputs, var(at))) })
    }

    /// What the master commands: the outputs when the object is mapped there, else the last SDO write.
    pub fn get(&self, s: &Slot, outputs: &[u8]) -> i64 {
        match &s.mapped {
            Some((false, v)) => v.get(outputs),
            _ => s.stored.get(&self.objects[s.object].entries[s.entry].value),
        }
    }

    /// What the device reports: for SDO, and in the inputs when the object is mapped there.
    pub fn set(&mut self, s: &Slot, value: i64, inputs: &mut [u8]) {
        s.stored.put(&mut self.objects[s.object].entries[s.entry].value, value);
        if let Some((true, v)) = &s.mapped {
            v.put(inputs, value);
        }
    }

    /// The objects mapped into the inputs.
    pub fn mapped_inputs(&self) -> Vec<(u16, u8)> {
        self.objects.iter().flat_map(|o| o.entries.iter().filter(|e| matches!(e.pdo, Some((true, _)))).map(move |e| (o.index, e.sub))).collect()
    }
}

impl Coe {
    /// The dictionary in data[key]; None without one (the device has no CoE then).
    pub fn new(cfg: &Config, key: &str) -> Result<Option<Coe>, String> {
        let Some(raw) = cfg.data.get(key) else { return Ok(None) };
        let d = Json::parse(std::str::from_utf8(raw).map_err(|_| "object dictionary: not UTF-8")?)?;
        let n = |x: &[Json], i: usize| x.get(i).and_then(|v| v.as_i64()).unwrap_or(0);
        let s = |x: &[Json], i: usize| x.get(i).and_then(|v| v.as_str()).unwrap_or("").to_string();
        let mut objects: Vec<Object> = d.get("objects").as_arr().iter().map(|o| {
            let o = o.as_arr();
            Object {
                index: n(o, 0) as u16,
                dtype: n(o, 1) as u16,
                code: n(o, 2) as u8,
                name: s(o, 3),
                entries: o.get(4).map_or(&[][..], |e| e.as_arr()).iter().map(|e| {
                    let e = e.as_arr();
                    Entry { sub: n(e, 0) as u8, dtype: n(e, 1) as u16, bits: n(e, 2) as usize, access: n(e, 3) as u16, name: s(e, 4),
                            value: hex(&s(e, 5)), varying: n(e, 6) != 0, pdo: None }
                }).collect(),
            }
        }).filter(|o: &Object| !o.entries.is_empty()).collect();
        objects.sort_by_key(|o| o.index);
        let startup = cfg.json.get("coe_startup").as_arr().iter().map(|w| {
            let w = w.as_arr();
            let state = |c: char| match c { 'I' => 1, 'P' => 2, 'S' => 4, _ => 8 };
            Startup {
                transitions: w.first().map_or(&[][..], |t| t.as_arr()).iter().filter_map(|t| {
                    let mut c = t.as_str()?.chars();
                    Some((state(c.next()?), state(c.next()?)))
                }).collect(),
                index: n(w, 1) as u16,
                sub: n(w, 2) as u8,
                complete: w.get(3).and_then(|b| b.as_bool()).unwrap_or(false),
                data: hex(&s(w, 4)),
            }
        }).collect();
        let mut coe = Coe { objects, startup, outputs: Vec::new(), inputs: Vec::new(), al: 1 };
        for p in cfg.json.get("coe_pdo").as_arr() {
            let p = p.as_arr();
            if let Ok((o, e)) = coe.find(n(p, 0), n(p, 1)) {
                let e = &mut coe.objects[o].entries[e];
                if e.bits == n(p, 2) as usize {
                    e.pdo = Some((n(p, 3) != 0, n(p, 4) as usize));
                }
            }
        }
        Ok(Some(coe))
    }

    fn find(&self, index: i64, sub: i64) -> Result<(usize, usize), &'static str> {
        let o = self.objects.binary_search_by_key(&index, |o| o.index as i64).map_err(|_| NO_OBJECT)?;
        let e = self.objects[o].entries.iter().position(|e| e.sub as i64 == sub).ok_or(NO_SUBINDEX)?;
        Ok((o, e))
    }

    /// The ENI's startup writes of this state change, as the master sends them before it. `al` stays the old state for them.
    pub fn transition(&mut self, from: i32, to: i32) {
        let due: Vec<usize> = (0..self.startup.len()).filter(|i| self.startup[*i].transitions.contains(&(from, to))).collect();
        self.al = from.max(2);                              // the mailbox works from PreOp on
        for i in due {
            let w = &self.startup[i];
            let (index, sub, complete, data) = (w.index, w.sub, w.complete, w.data.clone());
            if let Err(e) = self.write(index as i64, sub as i64, complete, &data) {
                ecsm::log(ecsm::WARN, &format!("startup write 0x{index:04X}:{sub}: {e}"));
            }
        }
        self.al = to;
    }

    /// The process data of this cycle, so that the objects in it can be read. No allocation after the first cycle.
    pub fn cycle(&mut self, outputs: &[u8], inputs: &[u8]) {
        for (to, from) in [(&mut self.outputs, outputs), (&mut self.inputs, inputs)] {
            if to.len() != from.len() {
                to.resize(from.len(), 0);
            }
            to.copy_from_slice(from);
        }
    }

    fn value(&self, e: &Entry) -> Vec<u8> {
        match e.pdo {
            Some((false, at)) => get_bits(&self.outputs, at, e.bits),
            Some((true, at)) => get_bits(&self.inputs, at, e.bits),
            None => e.value.clone(),
        }
    }

    pub fn read(&self, index: i64, sub: i64, complete: bool) -> Result<Vec<u8>, &'static str> {
        let (o, e) = self.find(index, sub)?;
        let readable = |e: &Entry| e.access & 0x07 != 0;
        if !complete {
            let e = &self.objects[o].entries[e];
            return if readable(e) { Ok(self.value(e)) } else if e.access == 0 { Err(UNSUPPORTED) } else { Err(WRITE_ONLY) };
        }
        if sub > 1 {
            return Err(UNSUPPORTED);
        }
        let (mut out, mut at) = (Vec::new(), 0);
        for e in &self.objects[o].entries[e..] {
            let v = if readable(e) { self.value(e) } else { Vec::new() };
            put_bits(&mut out, at, e.bits, &v);
            at += if e.sub == 0 { 16 } else { e.bits };
            out.resize((at + 7) / 8, 0);
        }
        Ok(out)
    }

    pub fn write(&mut self, index: i64, sub: i64, complete: bool, data: &[u8]) -> Result<(), &'static str> {
        let (o, first) = self.find(index, sub)?;
        let allowed = match self.al { 8 => 0x20, 4 => 0x10, _ => 0x08 };
        let may = |e: &Entry| if e.access & 0x38 == 0 {
            Err(if e.access == 0 { UNSUPPORTED } else { READ_ONLY })
        } else if e.access & allowed == 0 {
            Err(STATE)
        } else {
            Ok(())
        };
        if !complete {
            let e = &mut self.objects[o].entries[first];
            may(e)?;
            check(e, data)?;
            e.value = data.to_vec();
            return Ok(());
        }
        if sub > 1 {
            return Err(UNSUPPORTED);
        }
        // every entry the data reaches; nothing is taken over when one of them can't be written
        let (mut at, mut new) = (0, Vec::new());
        for (i, e) in self.objects[o].entries.iter().enumerate().skip(first) {
            if at >= 8 * data.len() {
                break;
            }
            if at + e.bits > 8 * data.len() {
                return Err(TOO_SHORT);
            }
            let v = get_bits(data, at, e.bits);
            if e.access != 0 {
                match may(e) {
                    Ok(()) => new.push((i, v)),
                    // a read-only subindex 0 or entry may be sent along with the value it has
                    Err(x) if self.value(e) != v => return Err(x),
                    Err(_) => {}
                }
            }
            at += if e.sub == 0 { 16 } else { e.bits };
        }
        if 8 * data.len() >= at + 8 {
            return Err(TOO_LONG);
        }
        for (i, v) in new {
            self.objects[o].entries[i].value = v;
        }
        Ok(())
    }

    fn list(&self, bits: u16) -> Vec<u16> {
        self.objects.iter().filter(|o| bits == 0 || o.entries.iter().any(|e| e.access & bits != 0)).map(|o| o.index).collect()
    }

    /// A request of the Data Layer nodes device_access/coe/*: {"op": "read"|"write", "node": "sdo", "request": {..}}.
    pub fn mailbox(&mut self, req: &Json) -> Json {
        let r = req.get("request");
        let n = |k: &str| r.get(k).as_i64().unwrap_or(0);
        let (index, sub) = (n("objectIndex"), n("subIndex"));
        let complete = r.get("flags").as_str().map_or(false, |f| f.contains("completeAccess"));
        let data = |b: &[u8]| Json::obj(vec![("response", Json::obj(vec![("data", Json::from_bytes(b))]))]);
        let answer = match (req.get("node").as_str().unwrap_or(""), req.get("op").as_str().unwrap_or("")) {
            ("sdo", "read") => self.read(index, sub, complete).map(|v| data(&v)),
            ("sdo", "write") => self.write(index, sub, complete, &r.get("data").bytes()).map(|_| Json::obj(vec![("response", Json::obj(vec![]))])),
            ("object_dictionary_list", "read") => {
                let mut v = match r.get("listType").as_str().unwrap_or("length") {
                    "length" => [0, 0x40, 0x80, 0x100, 0x200].iter().map(|b| self.list(*b).len() as u16).collect(),
                    "all" => self.list(0),
                    "rxPDOMap" => self.list(0x40),
                    "txPDOMap" => self.list(0x80),
                    "storedForReplacement" => self.list(0x100),
                    "startupParam" => self.list(0x200),
                    _ => return ecsm::error("Ecat: Invalid parameter"),
                };
                if n("maxElements") > 0 {
                    v.truncate(n("maxElements") as usize);
                }
                Ok(Json::obj(vec![("response", Json::obj(vec![("indices", Json::Arr(v.iter().map(|i| Json::num(*i as f64)).collect()))]))]))
            }
            ("object_description", "read") => self.find(index, self.first(index)).map(|(o, _)| {
                let o = &self.objects[o];
                let mut b = vec![o.index as u8, (o.index >> 8) as u8, o.dtype as u8, (o.dtype >> 8) as u8, o.entries.last().map_or(0, |e| e.sub), o.code];
                b.extend(latin1(&o.name));
                data(&b)
            }),
            ("entry_description", "read") => self.find(index, sub).map(|(o, e)| {
                let (i, e) = (self.objects[o].index, &self.objects[o].entries[e]);
                let mut b = vec![i as u8, (i >> 8) as u8, e.sub, 0];
                for w in [e.dtype, e.bits as u16, e.access] {
                    b.extend(w.to_le_bytes());
                }
                b.extend(latin1(&e.name));
                data(&b)
            }),
            _ => Err(NO_PROTOCOL),
        };
        answer.unwrap_or_else(ecsm::error)
    }

    fn first(&self, index: i64) -> i64 {
        self.objects.binary_search_by_key(&index, |o| o.index as i64).map_or(0, |o| self.objects[o].entries[0].sub as i64)
    }
}

fn latin1(s: &str) -> Vec<u8> {
    s.chars().map(|c| if (c as u32) < 256 { c as u8 } else { b'?' }).collect()
}

/// The answer of a device without CoE.
#[allow(dead_code)]
pub fn none() -> Json {
    ecsm::error(NO_PROTOCOL)
}
