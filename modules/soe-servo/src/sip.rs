// SPDX-License-Identifier: MIT
//
// S/IP (Sercos Internet Protocol), the drive's own network access (TCP 35021): what DRIVE Connect speaks to a
// ctrlX DRIVE over EoE. Little-endian, no length prefix: header = transaction id u32 + message type u32.
// Message layout: github.com/philippseith/gosip; checked 2026-12-11 with DRIVE Connect on .22 as the client and
// byte by byte against the real XCS2's answers (ReadEverything of every data format in its .par).
//
// Differences to the same parameter over SoE:
//   lists and texts come without the 4 length bytes; the maximum length (bytes) is the field MaxListLength
//   IDNs are 4 bytes (SoE: 2), and the attribute's length code says so
//   minimum / maximum are 8 bytes, filled up with 0
//   names and units are UTF-8 (older .par files and SoE have the drive's old character set: 0xE6 = micro;
//   newer ones, seen with AXS-V-0612, are UTF-8 already)
// The .par has no structured parameters, so the type plate (S-0-1300.x.y) is made here from the .par's header.

use crate::ecsm::{Config, Json};
use crate::{int_bytes, Servo};
use std::collections::BTreeMap;

const SERVICES: [u32; 7] = [63, 65, 69, 71, 73, 83, 87];
const MAX_DATA: usize = 0xFFFF;

// common error codes (message 67) and SERCOS service channel errors
const UNKNOWN_MESSAGE: u16 = 3;
const SERVICE_ERROR: u16 = 4;
const BAD_PDU: u16 = 6;
const NO_IDN: u32 = 0x1001;
const NO_DATA: u32 = 0x7001;
const TOO_SHORT: u32 = 0x7002;
const TOO_LONG: u32 = 0x7003;
const READ_ONLY: u32 = 0x7004;
const BELOW_MIN: u32 = 0x7006;
const ABOVE_MAX: u32 = 0x7007;
const INVALID: u32 = 0x7008;

#[derive(Default)]
pub struct Server {
    buffers: BTreeMap<i32, Vec<u8>>, // connection -> bytes not answered yet
    requests: u32,
    writes: u32,
    last_write: String,
    last_error: String,
}

impl Server {
    pub fn open(&mut self, conn: i32) {
        self.buffers.insert(conn, Vec::new());
    }
    pub fn close(&mut self, conn: i32) {
        self.buffers.remove(&conn);
    }
    pub fn state(&self) -> Json {
        Json::obj(vec![
            ("connections", Json::num(self.buffers.len() as f64)),
            ("requests", Json::num(self.requests)),
            ("writes", Json::num(self.writes)),
            ("last_write", Json::str(&self.last_write)),
            ("last_error", Json::str(&self.last_error)),
        ])
    }
}

pub fn idn_text(n: u32) -> String {
    let t = format!("{}-{}-{:04}", if n & 0x8000 != 0 { 'P' } else { 'S' }, (n >> 12) & 7, n & 0xFFF);
    if n >> 16 == 0 { t } else { format!("{}.{}.{}", t, n >> 24, (n >> 16) & 0xFF) }
}

// --- the type plate -----------------------------------------------------------------------------------------

/// Who the simulated drive is: firmware, device and motor from the .par's header, its own serial number.
pub struct Plate {
    application: String,
    firmware: String,
    device: String,
    motor: String,
    serial: String,
    default_serial: String,
    address: i64,
    ip: String,
    name: String,
}

const fn element(si: u32, se: u32) -> u32 {
    1300 | (si << 24) | (se << 16)
}
const APPLICATION: u32 = 1302 | (3 << 16);

impl Plate {
    pub fn new(par: &[u8], cfg: &Config) -> Plate {
        // header lines: format, date, application name, "firmware | device | motor | supply | serial | ...", address
        let head: String = par.iter().take(2000).map(|b| *b as char).collect();
        let lines: Vec<&str> = head.split("\n|").next().unwrap_or("").lines().map(|l| l.trim()).collect();
        let parts: Vec<&str> = lines.get(3).unwrap_or(&"").split('|').map(|p| p.trim()).collect();
        let part = |i: usize| parts.get(i).copied().unwrap_or("").to_string();
        let address = cfg.json.get("address").as_i64().unwrap_or(0);
        let default_serial = format!("SIM{:010}", address);
        Plate {
            application: lines.get(2).unwrap_or(&"").to_string(),
            firmware: part(0),
            device: part(1),
            motor: part(2),
            serial: default_serial.clone(),
            default_serial,
            address,
            ip: cfg.ip.clone(),
            name: cfg.name.clone(),
        }
    }

    /// "" = made from the EtherCAT address. Never the .par's serial: the real drive may be in DRIVE Connect too.
    pub fn set_serial(&mut self, text: &str) -> Result<(), String> {
        let t = text.trim();
        if t.len() > 40 || !t.bytes().all(|c| c.is_ascii_alphanumeric() || c == b'-' || c == b'_' || c == b'.') {
            return Err("serial: up to 40 letters, digits, '-', '_' or '.'".into());
        }
        self.serial = if t.is_empty() { self.default_serial.clone() } else { t.to_string() };
        Ok(())
    }

    /// "XCS2-W0007FBN-..." -> "XCS"
    fn type_code(&self) -> String {
        self.device.chars().take_while(|c| c.is_ascii_alphabetic()).collect()
    }

    /// (maximum length, name, text) of a type plate parameter; None: the drive does not have it.
    fn get(&self, idn: u32) -> Option<(u32, &'static str, String)> {
        const OWN: u32 = 56;
        let r = match idn {
            x if x == element(0, 1) => (OWN, "Electronic type plate DEVICE: Component name", "Drive".to_string()),
            x if x == element(0, 4) => (OWN, "Electronic type plate DEVICE: Manufacturer device name", self.device.clone()),
            x if x == element(0, 5) => (OWN, "Electronic type plate DEVICE: Vendor Device ID", self.type_code()),
            x if x == element(0, 9) => {
                (OWN, "Electronic type plate DEVICE: Manufacturer software version", self.firmware.clone())
            }
            x if x == element(0, 12) => (OWN, "Electronic type plate DEVICE: Serial Number", self.serial.clone()),
            x if x == element(20, 4) => {
                (OWN, "Electronic type plate MOTOR: Manufacturer device name", self.motor.clone())
            }
            APPLICATION => (40, "Application: Type", self.application.clone()),
            _ => return None,
        };
        if r.2.is_empty() { None } else { Some(r) }
    }

    fn idns(&self) -> Vec<u32> {
        [element(0, 1), element(0, 4), element(0, 5), element(0, 9), element(0, 12), element(20, 4), APPLICATION]
            .into_iter()
            .filter(|i| self.get(*i).is_some())
            .collect()
    }

    /// The file that makes DRIVE Connect use this drive, for the page ("files" in the module's state).
    pub fn connection_file(&self) -> Json {
        // "XCS2-W0007FBN-..." -> "XCS2-W0007"; "FWA-XD1-AXS-V-0610N-..." -> "AXS-V-0610"
        let mut hw = String::new();
        let mut digits = false;
        for (i, c) in self.device.chars().enumerate() {
            let after_dash = i > self.device.find('-').unwrap_or(usize::MAX);
            if after_dash && digits && !c.is_ascii_digit() {
                break;
            }
            digits = after_dash && c.is_ascii_digit();
            hw.push(c);
        }
        let f: Vec<&str> = self.firmware.split('-').collect();
        let fw = if f.len() > 4 {
            format!("{}-{}-{}", f[2], f[3], f[4].trim_end_matches(|c: char| c.is_ascii_alphabetic()))
        } else {
            self.firmware.clone()
        };
        let a = self.address as u32;
        let entry = Json::obj(vec![
            ("driver", Json::str("SIP")),
            (
                "properties",
                Json::obj(vec![
                    ("serial", Json::str(&format!("{}-{}", self.type_code(), self.serial))),
                    ("hw", Json::str(&hw)),
                    ("fw", Json::str(&fw)),
                    ("family", Json::str(if self.device.starts_with('X') { "ctrlXDRIVE" } else { "IndraDrive" })),
                    ("ifc", Json::str("lo")),
                    ("ip", Json::str(&self.ip)),
                    ("mac", Json::str(&format!("02:00:00:00:{:02x}:{:02x}", (a >> 8) & 0xFF, a & 0xFF))),
                ]),
            ),
        ]);
        let safe: String = self.name.chars().map(|c| if c.is_ascii_alphanumeric() { c } else { '_' }).collect();
        Json::obj(vec![
            ("title", Json::str("DRIVE Connect connection")),
            ("name", Json::str(&format!("ecat-sim-{}-{}.json", self.address, safe.trim_matches('_')))),
            (
                "note",
                Json::str(
                    "Put this file into DRIVEConnect/connections of the active configuration, then run \
                     drive/config/connections-to-drives. Do it while the simulator runs: an entry nobody answers \
                     blocks DRIVE Connect's drive list for minutes. Remove the file before ecat-sim is stopped for good.",
                ),
            ),
            ("text", Json::str(&Json::Arr(vec![entry]).dump())),
        ])
    }
}

// --- SoE form <-> S/IP form -----------------------------------------------------------------------------------

fn length_code(attr: u32) -> u32 {
    (attr >> 16) & 7
}
fn format_code(attr: u32) -> u32 {
    (attr >> 20) & 7
}
fn is_idn(attr: u32) -> bool {
    format_code(attr) == 5 && (length_code(attr) == 1 || length_code(attr) == 5)
}
fn is_list(attr: u32) -> bool {
    length_code(attr) >= 4
}

fn sip_attribute(attr: u32) -> u32 {
    if is_idn(attr) { attr + (1 << 16) } else { attr }
}

/// A name or unit (SoE form: 4 length bytes, then the .par's characters) as UTF-8.
pub fn utf8(element: &[u8]) -> Vec<u8> {
    let b = element.get(4..).unwrap_or(&[]);
    if core::str::from_utf8(b).is_ok() {
        return b.to_vec();
    }
    let mut out = String::new();
    for c in b {
        out.push(match c {
            0x00..=0x7F => *c as char,
            0xE6 => 'µ',
            0xFD => '²',
            0xF8 => '°',
            0xAA | 0xEA => 'Ω', // the .par has 0xAA
            0x84 => 'ä',
            0x94 => 'ö',
            0x81 => 'ü',
            0xF1 => '±',
            _ => '?',
        });
    }
    out.into_bytes()
}

fn widen(b: &[u8]) -> Vec<u8> {
    b.chunks_exact(2).flat_map(|c| [c[0], c[1], 0, 0]).collect()
}

/// SoE value -> (S/IP data, maximum list length in bytes)
fn to_sip(attr: u32, v: &[u8]) -> (Vec<u8>, u32) {
    let (data, max) = if is_list(attr) && v.len() >= 4 {
        (&v[4..], u16::from_le_bytes([v[2], v[3]]) as u32)
    } else {
        (v, 0)
    };
    if is_idn(attr) { (widen(data), max * 2) } else { (data.to_vec(), max) }
}

/// S/IP data -> SoE value, checked against the stored one
fn from_sip(attr: u32, data: &[u8], stored: &[u8]) -> Result<Vec<u8>, u32> {
    let narrow: Vec<u8>;
    let data = if is_idn(attr) {
        if data.len() % 4 != 0 || data.chunks_exact(4).any(|c| c[2] != 0 || c[3] != 0) {
            return Err(INVALID); // a structured IDN does not fit into the 2 bytes SoE has
        }
        narrow = data.chunks_exact(4).flat_map(|c| [c[0], c[1]]).collect();
        &narrow
    } else {
        data
    };
    if !is_list(attr) {
        return match data.len().cmp(&stored.len()) {
            std::cmp::Ordering::Less => Err(TOO_SHORT),
            std::cmp::Ordering::Greater => Err(TOO_LONG),
            _ => Ok(data.to_vec()),
        };
    }
    let max = if stored.len() >= 4 { u16::from_le_bytes([stored[2], stored[3]]) as usize } else { 0 };
    if data.len() > max {
        return Err(TOO_LONG);
    }
    if data.len() % (1 << (length_code(attr) - 4)) != 0 {
        return Err(INVALID);
    }
    let mut out = int_bytes(data.len() as i64, 2);
    out.extend(int_bytes(max as i64, 2));
    out.extend_from_slice(data);
    Ok(out)
}

fn number(b: &[u8], signed: bool) -> i128 {
    let mut v: u64 = 0;
    for (i, x) in b.iter().take(8).enumerate() {
        v |= (*x as u64) << (8 * i);
    }
    if signed && !b.is_empty() && b.len() <= 8 {
        let s = 64 - 8 * b.len() as u32;
        (((v << s) as i64) >> s) as i128
    } else {
        v as i128
    }
}

/// A parameter in S/IP form.
struct Element {
    attribute: u32,
    data: Vec<u8>,
    max_list: u32,
    name: Vec<u8>,
    unit: Option<Vec<u8>>,
    min: Option<Vec<u8>>,
    max: Option<Vec<u8>>,
}

fn eight(b: &Option<Vec<u8>>) -> [u8; 8] {
    let mut out = [0; 8];
    if let Some(b) = b {
        let n = b.len().min(8);
        out[..n].copy_from_slice(&b[..n]);
    }
    out
}

fn u32_at(b: &[u8], i: usize) -> u32 {
    u32::from_le_bytes([b[i], b[i + 1], b[i + 2], b[i + 3]])
}

fn put(out: &mut Vec<u8>, v: u32) {
    out.extend_from_slice(&v.to_le_bytes());
}
fn put16(out: &mut Vec<u8>, v: u16) {
    out.extend_from_slice(&v.to_le_bytes());
}

impl Servo {
    fn element(&self, idn: u32) -> Result<Element, u32> {
        if let Some((max_list, name, text)) = self.plate.get(idn) {
            return Ok(Element {
                attribute: if idn == APPLICATION { 0x0044_0001 } else { 0x7044_0001 },
                data: text.into_bytes(),
                max_list,
                name: name.as_bytes().to_vec(),
                unit: None,
                min: None,
                max: None,
            });
        }
        let p = self.params.get(&idn).ok_or(NO_IDN)?;
        let (data, max_list) = if idn == 17 {
            // S-0-0017, all operation data: the .par's list is the SoE one, without the structured parameters
            let mut d = Vec::with_capacity(4 * self.params.len() + 32);
            for i in self.params.keys().chain(self.plate.idns().iter()) {
                put(&mut d, *i);
            }
            let n = d.len() as u32;
            (d, n)
        } else {
            to_sip(p.attribute, &self.value(idn).ok_or(NO_DATA)?)
        };
        Ok(Element {
            attribute: sip_attribute(p.attribute),
            data,
            max_list,
            name: utf8(&p.name),
            unit: p.unit.as_ref().map(|u| utf8(u)),
            min: p.min.clone(),
            max: p.max.clone(),
        })
    }

    fn sip_write(&mut self, idn: u32, data: &[u8]) -> Result<(), u32> {
        if idn == APPLICATION && self.plate.get(idn).is_some() {
            if data.len() > 40 {
                return Err(TOO_LONG);
            }
            if data.is_empty() {
                return Err(TOO_SHORT);
            }
            self.plate.application = data.iter().map(|b| *b as char).collect();
            return Ok(());
        }
        if self.plate.get(idn).is_some() {
            return Err(READ_ONLY);
        }
        let p = self.params.get(&idn).ok_or(NO_IDN)?;
        if (p.attribute >> 28) & 7 == 7 {
            return Err(READ_ONLY); // write protected in every phase
        }
        let value = from_sip(p.attribute, data, p.value.as_ref().ok_or(NO_DATA)?)?;
        let fmt = format_code(p.attribute);
        if !is_list(p.attribute) && (fmt == 1 || fmt == 2) {
            let n = |b: &[u8]| number(b, fmt == 2);
            // as the real drive's files have it: minimum = maximum = 0 means no limits
            let limits = !matches!((&p.min, &p.max), (Some(a), Some(b)) if n(a) == 0 && n(b) == 0);
            if limits && p.min.as_ref().map_or(false, |m| n(&value) < n(m)) {
                return Err(BELOW_MIN);
            }
            if limits && p.max.as_ref().map_or(false, |m| n(&value) > n(m)) {
                return Err(ABOVE_MAX);
            }
        }
        self.store(idn, value);
        Ok(())
    }

    /// Bytes received on a connection -> the answers to every complete request in them.
    pub fn sip_data(&mut self, conn: i32, received: &[u8]) -> Vec<u8> {
        let mut buf = self.sip.buffers.remove(&conn).unwrap_or_default();
        buf.extend_from_slice(received);
        let mut out = Vec::new();
        let mut at = 0;
        while buf.len() - at >= 8 {
            let (tid, kind) = (u32_at(&buf, at), u32_at(&buf, at + 4));
            let body = at + 8;
            let mut need = match kind {
                63 | 83 => 12,
                65 => 0,
                69 | 71 | 73 | 87 => 8,
                _ => {
                    // no length in the header: the rest cannot be split into messages
                    self.exception(&mut out, tid, UNKNOWN_MESSAGE, 0, &format!("message type {}", kind));
                    at = buf.len();
                    break;
                }
            };
            if buf.len() - body < need {
                break;
            }
            if kind == 83 {
                let n = u32_at(&buf, body + 8) as usize;
                if n > MAX_DATA {
                    self.exception(&mut out, tid, BAD_PDU, 0, &format!("write of {} bytes", n));
                    at = buf.len();
                    break;
                }
                need += n;
                if buf.len() - body < need {
                    break;
                }
            }
            at = body + need;
            self.sip.requests = self.sip.requests.wrapping_add(1);
            self.request(&mut out, tid, kind, &buf[body..body + need]);
        }
        buf.drain(..at);
        self.sip.buffers.insert(conn, buf);
        out
    }

    fn exception(&mut self, out: &mut Vec<u8>, tid: u32, common: u16, specific: u32, what: &str) {
        put(out, tid);
        put(out, 67);
        put16(out, common);
        put(out, specific);
        self.sip.last_error = format!("{}: error {} 0x{:04X}", what, common, specific);
    }

    fn request(&mut self, out: &mut Vec<u8>, tid: u32, kind: u32, body: &[u8]) {
        match kind {
            63 => {
                put(out, tid);
                put(out, 64);
                put(out, 1);
                out.extend_from_slice(&body[4..12]); // busy and lease timeout as asked
                put(out, SERVICES.len() as u32);
                SERVICES.iter().for_each(|s| put(out, *s));
                return;
            }
            65 => {
                put(out, tid);
                put(out, 66);
                return;
            }
            _ => {}
        }
        let idn = u32_at(body, 4);
        if kind == 83 {
            match self.sip_write(idn, &body[12..]) {
                Ok(()) => {
                    put(out, tid);
                    put(out, 84);
                    self.sip.writes = self.sip.writes.wrapping_add(1);
                    self.sip.last_write = idn_text(idn);
                }
                Err(e) => self.exception(out, tid, SERVICE_ERROR, e, &format!("write {}", idn_text(idn))),
            }
            return;
        }
        self.advance();
        let e = match self.element(idn) {
            Ok(e) => e,
            Err(code) => {
                self.exception(out, tid, SERVICE_ERROR, code, &format!("read {}", idn_text(idn)));
                return;
            }
        };
        put(out, tid);
        put(out, kind + 1);
        if kind == 87 {
            put16(out, self.data_state(idn) as u16);
            return;
        }
        if kind == 71 {
            put(out, e.attribute);
            put(out, e.data.len() as u32);
            out.extend_from_slice(&e.data);
            return;
        }
        let everything = kind == 69;
        let mut valid = 0x02 | 0x04;
        if everything {
            valid |= 0x01 | 0x40;
        }
        for (bit, there) in [(0x08, e.unit.is_some()), (0x10, e.min.is_some()), (0x20, e.max.is_some())] {
            if there {
                valid |= bit;
            }
        }
        let unit = e.unit.unwrap_or_default();
        put16(out, valid);
        if everything {
            put16(out, self.data_state(idn) as u16);
        }
        put16(out, e.name.len() as u16);
        put(out, e.attribute);
        put16(out, unit.len() as u16);
        out.extend_from_slice(&eight(&e.min));
        out.extend_from_slice(&eight(&e.max));
        put(out, e.max_list);
        if everything {
            put(out, e.data.len() as u32);
        }
        out.extend_from_slice(&e.name);
        out.extend_from_slice(&unit);
        if everything {
            out.extend_from_slice(&e.data);
        }
    }
}
