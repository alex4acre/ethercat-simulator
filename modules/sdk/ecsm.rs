// SPDX-License-Identifier: MIT
//
// ecsm: the helper every ecat-sim device module includes (ABI 1, docs/design-0.2.md §4.3).
// No crates: JSON, base64 and process data access are here, so a module builds offline with plain rustc:
//
//     rustc --edition 2021 --target wasm32-unknown-unknown --crate-type cdylib -O -C panic=abort src/lib.rs
//
// A module includes this file (`#[path = "../../sdk/ecsm.rs"] mod ecsm;`), implements `ecsm::Device` and calls
// `ecsm::export_device!(MyDevice);`.
//
// The exports (called by the ecat-sim core only):
//   alloc(len) -> ptr                                   host-placed buffers (init JSON, cycle buffers, requests)
//   abi_version() -> 1
//   init(ptr, len) -> 0 | error code                    JSON: the device (see Config)
//   transition(from, to) -> 0 | error code              EtherCAT states 1 INIT, 2 PREOP, 4 SAFEOP, 8 OP
//   cycle(out_ptr, out_len, in_ptr, in_len, dt_us) -> 0 outputs from the master; inputs changed in place
//   mailbox(ptr, len) -> ptr << 32 | len                JSON request -> JSON answer (valid until the next call)
//   settings(ptr, len) -> 0 | error code                JSON object of changed settings
//   state() -> ptr << 32 | len                          JSON for the page
// Optional, for modules whose module.json has "tcp": [ports] (the core opens the sockets, the module gets bytes):
//   net_open(conn) -> 0 | error code                    a client connected (conn = a number for this connection)
//   net_data(conn, ptr, len) -> ptr << 32 | len         bytes received -> bytes to send (a stream: any split)
//   net_close(conn) -> 0                                the connection is gone
// The imports (the only ones a module gets): env.log(level, ptr, len), env.now_us() -> i64.

#![allow(dead_code)]

use std::collections::BTreeMap;

// --- imports ----------------------------------------------------------------------------------------------

#[link(wasm_import_module = "env")]
extern "C" {
    #[link_name = "log"]
    fn host_log(level: i32, ptr: *const u8, len: i32);
    #[link_name = "now_us"]
    fn host_now_us() -> i64;
}

pub const INFO: i32 = 1;
pub const WARN: i32 = 2;
pub const ERROR: i32 = 3;

pub fn log(level: i32, text: &str) {
    unsafe { host_log(level, text.as_ptr(), text.len() as i32) }
}

pub fn now_us() -> i64 {
    unsafe { host_now_us() }
}

// --- JSON ---------------------------------------------------------------------------------------------------

#[derive(Clone, Debug, PartialEq)]
pub enum Json {
    Null,
    Bool(bool),
    Num(f64),
    Str(String),
    Arr(Vec<Json>),
    Obj(Vec<(String, Json)>),
}

impl Json {
    pub fn get(&self, key: &str) -> &Json {
        static NULL: Json = Json::Null;
        if let Json::Obj(v) = self {
            for (k, x) in v {
                if k == key {
                    return x;
                }
            }
        }
        &NULL
    }
    pub fn as_f64(&self) -> Option<f64> {
        match self {
            Json::Num(n) => Some(*n),
            _ => None,
        }
    }
    pub fn as_i64(&self) -> Option<i64> {
        self.as_f64().map(|n| n as i64)
    }
    pub fn as_bool(&self) -> Option<bool> {
        match self {
            Json::Bool(b) => Some(*b),
            _ => None,
        }
    }
    pub fn as_str(&self) -> Option<&str> {
        match self {
            Json::Str(s) => Some(s),
            _ => None,
        }
    }
    pub fn as_arr(&self) -> &[Json] {
        match self {
            Json::Arr(v) => v,
            _ => &[],
        }
    }
    pub fn bytes(&self) -> Vec<u8> {
        self.as_arr().iter().map(|x| x.as_i64().unwrap_or(0) as u8).collect()
    }
    pub fn obj(items: Vec<(&str, Json)>) -> Json {
        Json::Obj(items.into_iter().map(|(k, v)| (k.to_string(), v)).collect())
    }
    pub fn str(s: &str) -> Json {
        Json::Str(s.to_string())
    }
    pub fn num<T: Into<f64>>(n: T) -> Json {
        Json::Num(n.into())
    }
    pub fn from_bytes(b: &[u8]) -> Json {
        Json::Arr(b.iter().map(|x| Json::Num(*x as f64)).collect())
    }

    pub fn parse(text: &str) -> Result<Json, String> {
        let mut p = Parser { s: text.as_bytes(), i: 0 };
        let v = p.value()?;
        p.ws();
        if p.i != p.s.len() {
            return Err(format!("JSON: extra text at {}", p.i));
        }
        Ok(v)
    }

    pub fn dump(&self) -> String {
        let mut out = String::new();
        self.write(&mut out);
        out
    }

    fn write(&self, o: &mut String) {
        match self {
            Json::Null => o.push_str("null"),
            Json::Bool(b) => o.push_str(if *b { "true" } else { "false" }),
            Json::Num(n) => {
                if n.fract() == 0.0 && n.abs() < 9.0e15 {
                    o.push_str(&format!("{}", *n as i64))
                } else if n.is_finite() {
                    o.push_str(&format!("{}", n))
                } else {
                    o.push_str("null")
                }
            }
            Json::Str(s) => {
                o.push('"');
                for c in s.chars() {
                    match c {
                        '"' => o.push_str("\\\""),
                        '\\' => o.push_str("\\\\"),
                        '\n' => o.push_str("\\n"),
                        '\r' => o.push_str("\\r"),
                        '\t' => o.push_str("\\t"),
                        c if (c as u32) < 0x20 => o.push_str(&format!("\\u{:04x}", c as u32)),
                        c => o.push(c),
                    }
                }
                o.push('"');
            }
            Json::Arr(v) => {
                o.push('[');
                for (i, x) in v.iter().enumerate() {
                    if i > 0 {
                        o.push(',');
                    }
                    x.write(o);
                }
                o.push(']');
            }
            Json::Obj(v) => {
                o.push('{');
                for (i, (k, x)) in v.iter().enumerate() {
                    if i > 0 {
                        o.push(',');
                    }
                    Json::Str(k.clone()).write(o);
                    o.push(':');
                    x.write(o);
                }
                o.push('}');
            }
        }
    }
}

struct Parser<'a> {
    s: &'a [u8],
    i: usize,
}

impl<'a> Parser<'a> {
    fn ws(&mut self) {
        while self.i < self.s.len() && (self.s[self.i] as char).is_ascii_whitespace() {
            self.i += 1;
        }
    }
    fn err<T>(&self, what: &str) -> Result<T, String> {
        Err(format!("JSON: {} at {}", what, self.i))
    }
    fn value(&mut self) -> Result<Json, String> {
        self.ws();
        if self.i >= self.s.len() {
            return self.err("unexpected end");
        }
        match self.s[self.i] {
            b'{' => {
                self.i += 1;
                let mut v = Vec::new();
                self.ws();
                if self.s.get(self.i) == Some(&b'}') {
                    self.i += 1;
                    return Ok(Json::Obj(v));
                }
                loop {
                    self.ws();
                    let k = match self.value()? {
                        Json::Str(k) => k,
                        _ => return self.err("key expected"),
                    };
                    self.ws();
                    if self.s.get(self.i) != Some(&b':') {
                        return self.err("':' expected");
                    }
                    self.i += 1;
                    let x = self.value()?;
                    v.push((k, x));
                    self.ws();
                    match self.s.get(self.i) {
                        Some(b',') => self.i += 1,
                        Some(b'}') => {
                            self.i += 1;
                            return Ok(Json::Obj(v));
                        }
                        _ => return self.err("',' or '}' expected"),
                    }
                }
            }
            b'[' => {
                self.i += 1;
                let mut v = Vec::new();
                self.ws();
                if self.s.get(self.i) == Some(&b']') {
                    self.i += 1;
                    return Ok(Json::Arr(v));
                }
                loop {
                    v.push(self.value()?);
                    self.ws();
                    match self.s.get(self.i) {
                        Some(b',') => self.i += 1,
                        Some(b']') => {
                            self.i += 1;
                            return Ok(Json::Arr(v));
                        }
                        _ => return self.err("',' or ']' expected"),
                    }
                }
            }
            b'"' => {
                self.i += 1;
                let mut out = String::new();
                loop {
                    let c = match self.s.get(self.i) {
                        Some(c) => *c,
                        None => return self.err("unterminated string"),
                    };
                    self.i += 1;
                    match c {
                        b'"' => return Ok(Json::Str(out)),
                        b'\\' => {
                            let e = *self.s.get(self.i).unwrap_or(&b'?');
                            self.i += 1;
                            match e {
                                b'n' => out.push('\n'),
                                b'r' => out.push('\r'),
                                b't' => out.push('\t'),
                                b'b' => out.push('\u{8}'),
                                b'f' => out.push('\u{c}'),
                                b'u' => {
                                    let h = std::str::from_utf8(self.s.get(self.i..self.i + 4).unwrap_or(b"003f"))
                                        .unwrap_or("003f");
                                    let n = u32::from_str_radix(h, 16).unwrap_or(0x3f);
                                    out.push(char::from_u32(n).unwrap_or('?'));
                                    self.i += 4;
                                }
                                e => out.push(e as char),
                            }
                        }
                        _ => {
                            // copy the run up to the next quote or backslash in one go
                            let start = self.i - 1;
                            let mut end = self.i;
                            while end < self.s.len() && self.s[end] != b'"' && self.s[end] != b'\\' {
                                end += 1;
                            }
                            // the text came in as a &str and is cut at ASCII bytes, so the run is valid UTF-8
                            out.push_str(unsafe { std::str::from_utf8_unchecked(&self.s[start..end]) });
                            self.i = end;
                        }
                    }
                }
            }
            b't' if self.s[self.i..].starts_with(b"true") => {
                self.i += 4;
                Ok(Json::Bool(true))
            }
            b'f' if self.s[self.i..].starts_with(b"false") => {
                self.i += 5;
                Ok(Json::Bool(false))
            }
            b'n' if self.s[self.i..].starts_with(b"null") => {
                self.i += 4;
                Ok(Json::Null)
            }
            _ => {
                let start = self.i;
                while self.i < self.s.len() && b"+-0123456789.eE".contains(&self.s[self.i]) {
                    self.i += 1;
                }
                let t = std::str::from_utf8(&self.s[start..self.i]).unwrap_or("");
                t.parse::<f64>().map(Json::Num).or_else(|_| self.err("bad value"))
            }
        }
    }
}

// --- base64 (data files arrive base64 in the init JSON) ----------------------------------------------------

pub fn base64_decode(text: &str) -> Vec<u8> {
    let mut table = [255u8; 256];
    for (i, c) in b"ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/".iter().enumerate() {
        table[*c as usize] = i as u8;
    }
    table[b'-' as usize] = 62;
    table[b'_' as usize] = 63;
    let src = text.as_bytes();
    let mut out = Vec::with_capacity(src.len() * 3 / 4);
    let mut quad = [0u8; 4];
    let mut n = 0;
    for &c in src {
        let v = table[c as usize];
        if v == 255 {
            continue;
        }
        quad[n] = v;
        n += 1;
        if n == 4 {
            out.push(quad[0] << 2 | quad[1] >> 4);
            out.push(quad[1] << 4 | quad[2] >> 2);
            out.push(quad[2] << 6 | quad[3]);
            n = 0;
        }
    }
    if n >= 2 {
        out.push(quad[0] << 2 | quad[1] >> 4);
    }
    if n == 3 {
        out.push(quad[1] << 4 | quad[2] >> 2);
    }
    out
}

// --- process data -----------------------------------------------------------------------------------------

/// One process data variable of the device: bit offset in the device's own slice (outputs or inputs).
#[derive(Clone, Debug)]
pub struct Var {
    pub name: String,
    pub bitoffset: usize,
    pub bitsize: usize,
    pub signed: bool,
    /// Data Layer type, e.g. "types/plc/bit"
    pub typ: String,
}

impl Var {
    /// The bytes it occupies, when it starts and ends on byte boundaries (then no bit by bit copy is needed).
    fn bytes(&self, len: usize) -> Option<core::ops::Range<usize>> {
        let (start, n) = (self.bitoffset / 8, self.bitsize / 8);
        (self.bitoffset % 8 == 0 && self.bitsize % 8 == 0 && n <= 8 && start + n <= len).then(|| start..start + n)
    }
    pub fn get(&self, buf: &[u8]) -> i64 {
        let mut v: u64 = 0;
        if let Some(r) = self.bytes(buf.len()) {
            for b in buf[r].iter().rev() {
                v = v << 8 | *b as u64;
            }
        } else {
            for i in 0..self.bitsize.min(64) {
                let b = self.bitoffset + i;
                if b / 8 < buf.len() && buf[b / 8] & (1 << (b % 8)) != 0 {
                    v |= 1 << i;
                }
            }
        }
        if self.signed && self.bitsize < 64 && self.bitsize > 0 && v & (1 << (self.bitsize - 1)) != 0 {
            v |= !0u64 << self.bitsize;
        }
        v as i64
    }
    pub fn put(&self, buf: &mut [u8], value: i64) {
        let v = value as u64;
        if let Some(r) = self.bytes(buf.len()) {
            for (i, b) in buf[r].iter_mut().enumerate() {
                *b = (v >> (8 * i)) as u8;
            }
            return;
        }
        for i in 0..self.bitsize.min(64) {
            let b = self.bitoffset + i;
            if b / 8 < buf.len() {
                if v & (1 << i) != 0 {
                    buf[b / 8] |= 1 << (b % 8);
                } else {
                    buf[b / 8] &= !(1 << (b % 8));
                }
            }
        }
    }
}

fn is_signed(t: &str) -> bool {
    ["types/plc/sint", "types/plc/int", "types/plc/dint", "types/plc/lint"].contains(&t)
}

/// Copy a variable to another of the same size, as it is (also arrays and reals).
pub fn copy(src: &Var, from: &[u8], dst: &Var, to: &mut [u8]) {
    let bits = src.bitsize.min(dst.bitsize);
    if src.bitoffset % 8 == 0 && dst.bitoffset % 8 == 0 && bits % 8 == 0 {
        let (a, b, n) = (src.bitoffset / 8, dst.bitoffset / 8, bits / 8);
        if a + n <= from.len() && b + n <= to.len() {
            to[b..b + n].copy_from_slice(&from[a..a + n]);
        }
        return;
    }
    for i in 0..bits {
        let (a, b) = (src.bitoffset + i, dst.bitoffset + i);
        if a / 8 < from.len() && b / 8 < to.len() {
            if from[a / 8] & (1 << (a % 8)) != 0 {
                to[b / 8] |= 1 << (b % 8);
            } else {
                to[b / 8] &= !(1 << (b % 8));
            }
        }
    }
}

/// The device's terminals: its machine side, which the core shows to the PLC and other apps as realtime data
/// (ecat-sim/realtime_data/from_devices and to_devices). Declare them in init, return them from
/// Device::terminals; the core copies `to` in before every cycle and `from` out after it.
#[derive(Default)]
pub struct Terminals {
    pub from_buf: Vec<u8>,
    pub to_buf: Vec<u8>,
    from: Vec<(Var, String, String)>,
    to: Vec<(Var, String, String)>,
}

impl Terminals {
    fn place(buf: &mut Vec<u8>, list: &mut Vec<(Var, String, String)>, name: &str, typ: &str, bits: usize, unit: &str, text: &str) -> Var {
        let end = list.last().map_or(0, |(v, _, _)| v.bitoffset + v.bitsize);
        // bits side by side, everything else aligned to its own size (at most 8 bytes)
        let align = if bits < 8 { 1 } else { bits.next_power_of_two().min(64) };
        let v = Var { name: name.to_string(), bitoffset: (end + align - 1) / align * align, bitsize: bits, signed: is_signed(typ), typ: typ.to_string() };
        buf.resize((v.bitoffset + bits + 7) / 8, 0);
        list.push((v.clone(), unit.to_string(), text.to_string()));
        v
    }
    /// A signal from the device to the machine (an I/O output, a drive's position).
    pub fn add_from(&mut self, name: &str, typ: &str, bits: usize, unit: &str, text: &str) -> Var {
        Self::place(&mut self.from_buf, &mut self.from, name, typ, bits, unit, text)
    }
    /// A signal from the machine to the device (an I/O input, a load torque).
    pub fn add_to(&mut self, name: &str, typ: &str, bits: usize, unit: &str, text: &str) -> Var {
        Self::place(&mut self.to_buf, &mut self.to, name, typ, bits, unit, text)
    }
    pub fn describe(&self) -> Json {
        let side = |buf: &Vec<u8>, list: &Vec<(Var, String, String)>| {
            Json::obj(vec![
                ("ptr", Json::num(buf.as_ptr() as usize as f64)),
                ("len", Json::num(buf.len() as f64)),
                ("vars", Json::Arr(list.iter().map(|(v, unit, text)| Json::obj(vec![
                    ("name", Json::str(&v.name)),
                    ("type", Json::str(&v.typ)),
                    ("bitoffset", Json::num(v.bitoffset as f64)),
                    ("bitsize", Json::num(v.bitsize as f64)),
                    ("unit", Json::str(unit)),
                    ("description", Json::str(text)),
                ])).collect())),
            ])
        };
        Json::obj(vec![("from", side(&self.from_buf, &self.from)), ("to", side(&self.to_buf, &self.to))])
    }
}

/// The device as the core describes it in init.
pub struct Config {
    pub json: Json,
    pub name: String,
    pub position: i64,
    pub outputs: Vec<Var>,
    pub inputs: Vec<Var>,
    pub settings: Json,
    pub data: BTreeMap<String, Vec<u8>>,
    pub cycle_us: i64,
    /// The device's own IP address on this core (where the core opens the ports of module.json "tcp"); "" = none.
    pub ip: String,
}

fn vars(j: &Json) -> Vec<Var> {
    j.as_arr()
        .iter()
        .map(|v| {
            let t = v.get("type").as_str().unwrap_or("");
            Var {
                name: v.get("name").as_str().unwrap_or("").to_string(),
                bitoffset: v.get("bitoffset").as_i64().unwrap_or(0) as usize,
                bitsize: v.get("bitsize").as_i64().unwrap_or(0) as usize,
                signed: is_signed(t),
                typ: t.to_string(),
            }
        })
        .collect()
}

impl Config {
    pub fn from_json(json: Json) -> Config {
        let mut data = BTreeMap::new();
        if let Json::Obj(items) = json.get("data") {
            for (k, v) in items {
                data.insert(k.clone(), base64_decode(v.as_str().unwrap_or("")));
            }
        }
        Config {
            name: json.get("name").as_str().unwrap_or("").to_string(),
            position: json.get("position").as_i64().unwrap_or(0),
            outputs: vars(json.get("outputs")),
            inputs: vars(json.get("inputs")),
            settings: json.get("settings").clone(),
            data,
            cycle_us: json.get("cycle_us").as_i64().unwrap_or(4000),
            ip: json.get("ip").as_str().unwrap_or("").to_string(),
            json,
        }
    }
    /// The variable whose name ends with suffix (names are "<device>/<pdo>.<entry>").
    pub fn output(&self, suffix: &str) -> Option<Var> {
        self.outputs.iter().find(|v| v.name.ends_with(suffix)).cloned()
    }
    pub fn input(&self, suffix: &str) -> Option<Var> {
        self.inputs.iter().find(|v| v.name.ends_with(suffix)).cloned()
    }
}

/// What a module implements.
pub trait Device: Sized {
    fn init(cfg: Config) -> Result<Self, String>;
    fn transition(&mut self, _from: i32, _to: i32) -> Result<(), String> {
        Ok(())
    }
    fn cycle(&mut self, outputs: &[u8], inputs: &mut [u8], dt_us: u32);
    /// A mailbox request: {"protocol": "SoE"|"CoE", "op": "read"|"write", "request": {...as on the Data Layer}}.
    /// Answer {"response": {...}} or {"error": "Ecat SoE: ..."}.
    fn mailbox(&mut self, req: &Json) -> Json;
    fn settings(&mut self, _changes: &Json) -> Result<(), String> {
        Ok(())
    }
    fn state(&self) -> Json {
        Json::Null
    }
    /// The device's machine side; its buffers must stay where they are after init.
    fn terminals(&self) -> Option<&Terminals> {
        None
    }
    /// TCP (module.json "tcp"): a connection opened / bytes received -> bytes to send / closed.
    fn net_open(&mut self, _conn: i32) -> Result<(), String> {
        Ok(())
    }
    fn net_data(&mut self, _conn: i32, _data: &[u8]) -> Vec<u8> {
        Vec::new()
    }
    fn net_close(&mut self, _conn: i32) {}
}

pub fn error(text: &str) -> Json {
    Json::obj(vec![("error", Json::str(text))])
}

// --- the exports ------------------------------------------------------------------------------------------

#[doc(hidden)]
pub static mut OUT: Vec<u8> = Vec::new();

#[doc(hidden)]
pub fn packed(text: String) -> i64 {
    packed_bytes(text.into_bytes())
}

#[doc(hidden)]
pub fn packed_bytes(bytes: Vec<u8>) -> i64 {
    unsafe {
        let out = &mut *std::ptr::addr_of_mut!(OUT);
        *out = bytes;
        ((out.as_ptr() as i64) << 32) | out.len() as i64
    }
}

#[doc(hidden)]
pub fn arg<'a>(ptr: i32, len: i32) -> &'a [u8] {
    unsafe { std::slice::from_raw_parts(ptr as *const u8, len as usize) }
}

#[no_mangle]
pub extern "C" fn alloc(len: i32) -> i32 {
    let mut v: Vec<u8> = vec![0; len.max(1) as usize];
    let p = v.as_mut_ptr() as i32;
    std::mem::forget(v);
    p
}

#[no_mangle]
pub extern "C" fn free(ptr: i32, len: i32) {
    unsafe { drop(Vec::from_raw_parts(ptr as *mut u8, len.max(1) as usize, len.max(1) as usize)) }
}

#[no_mangle]
pub extern "C" fn abi_version() -> i32 {
    1
}

#[macro_export]
macro_rules! export_device {
    ($t:ty) => {
        static mut DEVICE: Option<$t> = None;

        fn device() -> Option<&'static mut $t> {
            unsafe { (*std::ptr::addr_of_mut!(DEVICE)).as_mut() }
        }

        #[no_mangle]
        pub extern "C" fn init(ptr: i32, len: i32) -> i32 {
            let text = String::from_utf8_lossy(ecsm::arg(ptr, len)).into_owned();
            let json = match ecsm::Json::parse(&text) {
                Ok(j) => j,
                Err(e) => {
                    ecsm::log(ecsm::ERROR, &e);
                    return 2;
                }
            };
            match <$t as ecsm::Device>::init(ecsm::Config::from_json(json)) {
                Ok(d) => {
                    unsafe { *std::ptr::addr_of_mut!(DEVICE) = Some(d) };
                    0
                }
                Err(e) => {
                    ecsm::log(ecsm::ERROR, &e);
                    1
                }
            }
        }

        #[no_mangle]
        pub extern "C" fn transition(from: i32, to: i32) -> i32 {
            match device() {
                Some(d) => match ecsm::Device::transition(d, from, to) {
                    Ok(()) => 0,
                    Err(e) => {
                        ecsm::log(ecsm::ERROR, &e);
                        1
                    }
                },
                None => 3,
            }
        }

        #[no_mangle]
        pub extern "C" fn cycle(out_ptr: i32, out_len: i32, in_ptr: i32, in_len: i32, dt_us: i32) -> i32 {
            match device() {
                Some(d) => {
                    let outputs = ecsm::arg(out_ptr, out_len);
                    let inputs = unsafe { std::slice::from_raw_parts_mut(in_ptr as *mut u8, in_len as usize) };
                    ecsm::Device::cycle(d, outputs, inputs, dt_us as u32);
                    0
                }
                None => 3,
            }
        }

        #[no_mangle]
        pub extern "C" fn mailbox(ptr: i32, len: i32) -> i64 {
            let text = String::from_utf8_lossy(ecsm::arg(ptr, len)).into_owned();
            let answer = match (device(), ecsm::Json::parse(&text)) {
                (Some(d), Ok(req)) => ecsm::Device::mailbox(d, &req),
                (None, _) => ecsm::error("device not initialised"),
                (_, Err(e)) => ecsm::error(&e),
            };
            ecsm::packed(answer.dump())
        }

        #[no_mangle]
        pub extern "C" fn settings(ptr: i32, len: i32) -> i32 {
            let text = String::from_utf8_lossy(ecsm::arg(ptr, len)).into_owned();
            match (device(), ecsm::Json::parse(&text)) {
                (Some(d), Ok(j)) => match ecsm::Device::settings(d, &j) {
                    Ok(()) => 0,
                    Err(e) => {
                        ecsm::log(ecsm::ERROR, &e);
                        1
                    }
                },
                _ => 2,
            }
        }

        #[no_mangle]
        pub extern "C" fn state() -> i64 {
            let j = match device() {
                Some(d) => ecsm::Device::state(d),
                None => ecsm::Json::Null,
            };
            ecsm::packed(j.dump())
        }

        #[no_mangle]
        pub extern "C" fn terminals() -> i64 {
            let j = match device().and_then(|d| ecsm::Device::terminals(d)) {
                Some(t) => t.describe(),
                None => ecsm::Json::Null,
            };
            ecsm::packed(j.dump())
        }

        #[no_mangle]
        pub extern "C" fn net_open(conn: i32) -> i32 {
            match device() {
                Some(d) => match ecsm::Device::net_open(d, conn) {
                    Ok(()) => 0,
                    Err(e) => {
                        ecsm::log(ecsm::WARN, &e);
                        1
                    }
                },
                None => 3,
            }
        }

        #[no_mangle]
        pub extern "C" fn net_data(conn: i32, ptr: i32, len: i32) -> i64 {
            ecsm::packed_bytes(match device() {
                Some(d) => ecsm::Device::net_data(d, conn, ecsm::arg(ptr, len)),
                None => Vec::new(),
            })
        }

        #[no_mangle]
        pub extern "C" fn net_close(conn: i32) -> i32 {
            if let Some(d) = device() {
                ecsm::Device::net_close(d, conn);
            }
            0
        }
    };
}
