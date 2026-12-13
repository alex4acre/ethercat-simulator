// SPDX-License-Identifier: MIT
//
// The EtherCAT chips (ESC) of the simulated devices, for the hybrid mode: frames of the real master come in on a network port,
// go through every device in line order, and go back. Only what must happen within the frame is here: addressing, registers,
// FMMUs, sync managers, EEPROM reads, working counters. State changes and mailbox answers are the app's (app/line.py): the
// master waits for those with its own timeouts.
//
//   Line::frame()    one Ethernet frame, changed in place
//   Line::outputs()  / inputs()   process data between the chips' memory and the bus images
//   Line::watch()    the outputs' watchdog: a device that gets no outputs any more leaves Op by itself, as a real one
//   Line::take() / al() / mail()  the app's side
// No allocation, no waiting and no system call in frame(), outputs(), inputs() and watch(). The caller locks.
//
// Distributed clocks: nothing is latched here, so no real clock is needed. A chip with DC takes the time the master sends past
// every device (register 0x0910, the reference clock's) and counts on from there; it reports a difference of 0 to it.
//
// Not here: PHY management, EEPROM writes.

#pragma once
#include <stdint.h>
#include <string.h>

#include <algorithm>
#include <memory>
#include <vector>

namespace esc {

typedef std::vector<uint8_t> Bytes;
const int SMS = 8, FMMUS = 8;
const uint32_t RAM = 0x0F00, SPACE = 0x10000;   // process data from RAM on: simple I/O devices have it in the digital output registers
const uint8_t SM_WRITE = 0x04, SM_DIR = 0x0C, SM_MODE = 0x03, SM_MAILBOX = 0x02, SM_WATCHDOG = 0x40;   // sync manager control byte
const uint8_t WRITTEN = 0x01, READ = 0x02, FULL = 0x08;                 // sync manager status. FULL: the mailbox holds something.
// WRITTEN goes with it until it is read, then READ. The ctrlX master watches WRITTEN (bit 0) for an answer, SOEM watches FULL.
inline void filled(uint8_t &status) { status = (status & ~READ) | WRITTEN | FULL; }
inline void emptied(uint8_t &status) { status = (status & ~(WRITTEN | FULL)) | READ; }

inline uint16_t u16(const uint8_t *p) { return p[0] | p[1] << 8; }
inline uint32_t u32(const uint8_t *p) { return p[0] | p[1] << 8 | p[2] << 16 | uint32_t(p[3]) << 24; }
inline void put16(uint8_t *p, uint16_t v) { p[0] = v; p[1] = v >> 8; }
inline int64_t i64(const uint8_t *p) { return int64_t(uint64_t(u32(p)) | uint64_t(u32(p + 4)) << 32); }
inline void put64(uint8_t *p, int64_t v) { for (int i = 0; i < 8; i++) p[i] = uint64_t(v) >> 8 * i; }

inline void copy_bits(uint8_t *to, uint32_t to_bit, const uint8_t *from, uint32_t from_bit, uint32_t n) {
    if (!((to_bit | from_bit | n) & 7)) { memcpy(to + to_bit / 8, from + from_bit / 8, n / 8); return; }
    for (uint32_t i = 0; i < n; i++, to_bit++, from_bit++) {
        uint8_t m = 1 << (to_bit & 7);
        if (from[from_bit >> 3] >> (from_bit & 7) & 1) to[to_bit >> 3] |= m; else to[to_bit >> 3] &= ~m;
    }
}

struct Copy { uint32_t ram_bit, image_bit, bits; };

struct Event {                                                          // for the app
    enum Kind : uint8_t { AL = 1, DROPPED = 2, MAIL = 3 };
    uint8_t kind; uint32_t device; uint16_t value; Bytes data;          // AL: the request, data = the sync managers; MAIL: the mailbox
};

struct Chip {
    Bytes mem = Bytes(SPACE), eeprom;
    std::vector<Copy> out, in;
    Bytes last_mail;                                                    // for the master's repeat request
    bool al_request = false, dropped = false;
    uint16_t al_value = 0;
    int64_t fed = 0;                                                    // last outputs (ns)
    int64_t now = 0;
    bool dc = false, followed = false;                                  // followed: a time was received
    int64_t arrived = 0, time_at = 0, time = 0;                         // of this frame (ns); the last time received, and when
    int64_t here = 0, back = 0;                                         // ns from the port to this chip, and to the frame's way back

    uint8_t *sm(int i) { return &mem[0x800 + 8 * i]; }
    uint8_t state() const { return mem[0x130] & 0x0F; }

    void start(const Bytes &sii, bool next, bool clock = false) {
        std::fill(mem.begin(), mem.end(), 0);
        eeprom = sii;
        mem[0] = 0x11; mem[2] = 0x02; mem[4] = FMMUS; mem[5] = SMS; mem[6] = 60; mem[7] = 0x0F;   // two network ports
        put16(&mem[0x110], 0x5211 | (next ? 0x0820 : 0x0400));          // link, loop and signal of the ports
        mem[0x100] = 0x01; mem[0x130] = 1; mem[0x140] = eeprom.empty() ? 0 : eeprom[0];
        put16(&mem[0x400], 0x09C2); put16(&mem[0x410], 1000); put16(&mem[0x420], 1000); mem[0x440] = 1;   // 100 ms
        al_request = dropped = false; last_mail.clear();
        dc = clock; followed = false;
        if (dc) { mem[8] = 0x0C; mem[0x931] = 0x10; mem[0x935] = 0x0C; }   // DC, 64 bit; the chips' usual filter
    }

    // --- distributed clocks ----------------------------------------------------------------------------------------

    int64_t local() const { return arrived + here; }
    int64_t system_time() const { return followed ? time + (arrived - time_at) : local() + i64(&mem[0x920]); }
    void clock_read(uint32_t a, uint32_t n) {                           // registers that go on by themselves
        if (overlap(a, n, 0x910, 8)) put64(&mem[0x910], system_time());
        if (overlap(a, n, 0x990, 8) && (mem[0x981] & 1)) {              // the next SYNC0
            int64_t t = system_time(), start = i64(&mem[0x990]), step = u32(&mem[0x9A0]);
            if (step > 0 && t >= start) put64(&mem[0x990], start + ((t - start) / step + 1) * step);
        }
    }
    void clock_write(uint32_t a, const uint8_t *d, uint32_t n) {
        if (overlap(a, n, 0x900, 4)) {                                  // the arrival times, for the master's delay measurement
            put64(&mem[0x918], local());
            put64(&mem[0x900], uint32_t(local()));
            if (back) put64(&mem[0x904], uint32_t(arrived + back));
        }
        if (a <= 0x910 && a + n >= 0x918) {
            int64_t t = i64(d + (0x910 - a));
            followed = t != 0; time = t; time_at = arrived;             // 0: the master's reset at start-up
        }
    }

    // --- access to one address range -------------------------------------------------------------------------------

    static bool overlap(uint32_t a, uint32_t n, uint32_t b, uint32_t m) { return a < b + m && b < a + n; }

    // ctrlX DRIVE sends its actual values through a one-buffer sync manager (control 0x22), as a mailbox: a real drive fills it
    // in step with the master, between two frames. The simulated one is not in step, so its buffer always counts as filled.
    bool process_data(uint32_t at, uint32_t len) const {
        for (auto *list : {&in, &out}) for (const Copy &x : *list) if (x.ram_bit < (at + len) * 8 && at * 8 < x.ram_bit + x.bits) return true;
        return false;
    }

    // May the master do this? Outside an active sync manager the memory is free.
    bool allowed(uint32_t a, uint32_t n, bool write) {
        if (!n || a + n > SPACE) return false;
        if (a + n <= RAM) return true;
        for (int i = 0; i < SMS; i++) {
            const uint8_t *s = sm(i);
            uint32_t at = u16(s), len = u16(s + 2);
            if (!(s[6] & 1) || !len || !overlap(a, n, at, len)) continue;
            if (bool(s[4] & SM_WRITE) != write) return false;
            if ((s[4] & SM_MODE) == SM_MAILBOX && !process_data(at, len)) {
                if (bool(s[5] & FULL) == write) return false;           // written while full, or read while empty
            }
        }
        return true;
    }
    void done(uint32_t a, uint32_t n, bool write) {
        if (a + n <= RAM) return;
        for (int i = 0; i < SMS; i++) {
            uint8_t *s = sm(i);
            uint32_t end = u16(s) + u16(s + 2);
            if (!(s[6] & 1) || a >= end || a + n < end) continue;       // only the last byte counts
            if ((s[4] & SM_MODE) == SM_MAILBOX && !process_data(u16(s), u16(s + 2))) { if (write) filled(s[5]); else emptied(s[5]); }
            else if (write) fed = now;
        }
    }
    bool read_only(uint32_t a) const {
        if (dc && a >= 0x900 && a < 0xA00) return a < 0x920 || (a >= 0x92C && a < 0x930) || (a >= 0x982 && a < 0x990);
        return a < 0x10 || (a >= 0x110 && a < 0x120) || (a >= 0x130 && a < 0x200) || (a >= 0x210 && a < 0x300) || a == 0x440 ||
               (a >= 0x800 && a < 0x800 + 8 * SMS && ((a & 7) == 5 || (a & 7) == 7)) || (a >= 0x900 && a < RAM);
    }
    void store(uint32_t a, const uint8_t *d, uint32_t n) {
        if (a >= RAM) { memcpy(&mem[a], d, n); return; }
        uint8_t before[SMS];
        for (int i = 0; i < SMS; i++) before[i] = sm(i)[6];
        for (uint32_t i = 0; i < n; i++) if (a + i >= RAM || !read_only(a + i)) mem[a + i] = d[i];
        if (dc && overlap(a, n, 0x900, 0x18)) clock_write(a, d, n);
        if (overlap(a, n, 0x120, 1)) { al_request = true; al_value = u16(&mem[0x120]); }
        if (overlap(a, n, 0x503, 1)) command();
        if (overlap(a, n, 0x800, 8 * SMS)) for (int i = 0; i < SMS; i++) if (overlap(a, n, 0x800 + 8 * i, 8)) changed(i, before[i]);
    }
    void command() {                                                    // EEPROM: 4 bytes per read, there at once
        uint8_t c = mem[0x503] & 7;
        mem[0x502] = 0; mem[0x503] = c == 2 || c == 3 ? 0x20 : 0;       // writing: not acknowledged
        if (c != 1) return;
        uint64_t at = 2ULL * u32(&mem[0x504]);
        for (int i = 0; i < 4; i++) mem[0x508 + i] = at + i < eeprom.size() ? eeprom[at + i] : 0xFF;
    }
    void changed(int i, uint8_t before) {
        uint8_t *s = sm(i);
        if (!(s[6] & 1)) { s[5] = 0; s[7] = 0; return; }
        if (!(before & 1)) { s[5] = 0; s[7] = s[6] & 2; return; }
        if ((s[6] & 2) != (s[7] & 2)) {                                 // repeat request: the last answer once more
            if ((s[4] & SM_MODE) == SM_MAILBOX && !(s[4] & SM_WRITE) && !last_mail.empty() && last_mail.size() <= u16(s + 2)) {
                memcpy(&mem[u16(s)], last_mail.data(), last_mail.size()); filled(s[5]);
            }
            s[7] = (s[7] & ~2) | (s[6] & 2);
        }
    }
    bool read(uint32_t a, uint8_t *d, uint32_t n, bool merge) {
        if (!allowed(a, n, false)) return false;
        if (dc && overlap(a, n, 0x900, 0x100)) clock_read(a, n);
        if (merge) for (uint32_t i = 0; i < n; i++) d[i] |= mem[a + i]; else memcpy(d, &mem[a], n);
        done(a, n, false);
        return true;
    }
    bool write(uint32_t a, const uint8_t *d, uint32_t n) {
        if (!allowed(a, n, true)) return false;
        store(a, d, n); done(a, n, true);
        return true;
    }

    // --- logical addressing ----------------------------------------------------------------------------------------

    // One FMMU (16 bytes at f) against the datagram's logical range. true: it took part.
    bool map(const uint8_t *f, uint32_t logical, uint8_t *d, uint32_t n, bool write) {
        uint32_t start = u32(f), len = u16(f + 4), phys = u16(f + 8);
        uint32_t first = f[6] & 7, last = f[7] & 7, phys_bit = f[10] & 7;
        if (!len || len > 2048 || uint64_t(start) + len > 0xFFFFFFFFULL || uint64_t(logical) + n > 0xFFFFFFFFULL || !overlap(logical, n, start, len)) return false;
        if (!first && last == 7 && !phys_bit) {                         // whole bytes
            uint32_t a = std::max(logical, start), b = std::min(logical + n, start + len);
            return write ? this->write(phys + (a - start), d + (a - logical), b - a) : read(phys + (a - start), d + (a - logical), b - a, false);
        }
        int64_t total = int64_t(len - 1) * 8 + last - first + 1;        // bits
        if (total <= 0) return false;
        int64_t from = std::max<int64_t>(0, (int64_t(logical) - start) * 8 - first);
        int64_t to = std::min<int64_t>(total, (int64_t(logical) + n - start) * 8 - first);
        if (from >= to) return false;
        uint32_t pa = phys + (phys_bit + from) / 8, pe = phys + (phys_bit + to - 1) / 8;
        if (!allowed(pa, pe - pa + 1, write)) return false;
        uint32_t lbit = uint32_t((int64_t(start) - logical) * 8 + first + from), pbit = uint32_t(phys * 8 + phys_bit + from);
        if (write) { if (pe < RAM) return false; copy_bits(mem.data(), pbit, d, lbit, uint32_t(to - from)); }
        else copy_bits(d, lbit, mem.data(), pbit, uint32_t(to - from));
        done(pa, pe - pa + 1, write);
        return true;
    }

    // --- one datagram ----------------------------------------------------------------------------------------------

    void datagram(uint8_t cmd, uint8_t *address, uint8_t *d, uint32_t n, uint8_t *irq, uint8_t *wkc) {
        uint16_t adp = u16(address), ado = u16(address + 2);
        bool mine = false, rd = false, wr = false, merge = false;
        int count = 0;
        switch (cmd) {
        case 1: case 2: case 3: mine = adp == 0; put16(address, adp + 1); rd = cmd != 2; wr = cmd != 1; break;                  // by position
        case 4: case 5: case 6: mine = is(adp); rd = cmd != 5; wr = cmd != 4; break;                                             // by address
        case 7: case 8: case 9: mine = true; merge = true; put16(address, adp + 1); rd = cmd != 8; wr = cmd != 7; break;         // all
        case 10: case 11: case 12: {
            uint32_t logical = u32(address); bool r = false, w = false;
            for (int i = 0; i < FMMUS; i++) { const uint8_t *f = &mem[0x600 + 16 * i]; if (cmd != 10 && (f[12] & 1) && (f[11] & 2)) w |= map(f, logical, d, n, true); }
            for (int i = 0; i < FMMUS; i++) { const uint8_t *f = &mem[0x600 + 16 * i]; if (cmd != 11 && (f[12] & 1) && (f[11] & 1)) r |= map(f, logical, d, n, false); }
            count = cmd == 12 ? r + 2 * w : r + w;
            break;
        }
        case 13: mine = true; rd = adp == 0; wr = !rd; put16(address, adp + 1); break;                                           // one reads, all others write
        case 14: mine = true; rd = is(adp); wr = !rd; break;
        default: return;
        }
        if (mine && rd && wr) {                                         // the old value goes out, the new one is stored
            if (merge || n > sizeof swap) { bool w = write(ado, d, n), r = read(ado, d, n, merge); count = r + 2 * w; }
            else { memcpy(swap, d, n); bool r = read(ado, d, n, false), w = write(ado, swap, n); count = r + 2 * w; }
        } else if (mine && rd) count = read(ado, d, n, merge);
        else if (mine && wr) count = write(ado, d, n);
        if (count) put16(wkc, u16(wkc) + count);
        uint16_t event = 0;                                             // the master enables these (0x0200)
        for (int i = 0; i < SMS; i++) if (sm(i)[5] & FULL) event |= 0x100 << i;
        put16(irq, u16(irq) | (event & u16(&mem[0x200])));
    }
    uint8_t swap[1500];
    bool is(uint16_t a) const { return a == u16(&mem[0x10]) || ((mem[0x103] & 1) && a == u16(&mem[0x12])); }
};

class Line {
  public:
    std::vector<std::unique_ptr<Chip>> chips;
    uint64_t bad = 0;                                                   // frames that were no valid EtherCAT

    // One frame; n without the checksum; arrived: at the port (now: the cycle has it). false: not for us, don't send it back.
    bool frame(uint8_t *f, size_t n, int64_t now, int64_t arrived) {
        if (n < 16 || f[12] != 0x88 || f[13] != 0xA4) return false;
        size_t p = 16, end = 16 + (u16(f + 14) & 0x7FF);
        if (f[15] >> 4 != 1 || end > n) { bad++; return false; }
        for (auto &c : chips) { c->now = now; c->arrived = arrived; }
        bool more = true;
        while (more && p + 12 <= end) {
            uint16_t l = u16(f + p + 6); uint32_t len = l & 0x7FF;
            if (p + 12 + len > end) { bad++; break; }
            more = l & 0x8000;
            for (auto &c : chips) c->datagram(f[p], f + p + 2, f + p + 10, len, f + p + 8, f + p + 10 + len);
            p += 12 + len;
        }
        if (!chips.empty()) f[6] |= 0x02;                               // as the chips do: the frame was processed
        return true;
    }

    void outputs(int i, uint8_t *image) {                               // only in Op, else the module gets zeros
        Chip &c = *chips[i];
        static const uint8_t zero[64] = {0};
        for (const Copy &x : c.out) {
            if (c.state() == 8) { copy_bits(image, x.image_bit, c.mem.data(), x.ram_bit, x.bits); continue; }
            for (uint32_t at = 0; at < x.bits; at += 512) copy_bits(image, x.image_bit + at, zero, 0, std::min<uint32_t>(512, x.bits - at));
        }
    }
    void inputs(int i, const uint8_t *image) { for (const Copy &x : chips[i]->in) copy_bits(chips[i]->mem.data(), x.ram_bit, image, x.image_bit, x.bits); }

    void watch(int64_t now) {
        for (auto &p : chips) {
            Chip &c = *p;
            if (c.mem[0x130] != 8) continue;
            bool used = false;
            for (int i = 0; i < SMS; i++) { const uint8_t *s = c.sm(i); used |= (s[6] & 1) && u16(s + 2) && (s[4] & SM_WRITE) && (s[4] & SM_WATCHDOG) && (s[4] & SM_MODE) != SM_MAILBOX; }
            int64_t limit = (u16(&c.mem[0x400]) + 2) * 40LL * u16(&c.mem[0x420]);
            if (!used || !limit || now - c.fed <= limit) continue;
            c.mem[0x130] = 0x14; put16(&c.mem[0x134], 0x001B); c.mem[0x440] = 0; c.dropped = true;      // SafeOp with an error
        }
    }

    // --- the app's side --------------------------------------------------------------------------------------------

    void take(std::vector<Event> &out) {
        for (uint32_t i = 0; i < chips.size(); i++) {
            Chip &c = *chips[i];
            if (c.dropped) { c.dropped = false; out.push_back({Event::DROPPED, i, u16(&c.mem[0x130]), {}}); }
            if (c.al_request) { c.al_request = false; out.push_back({Event::AL, i, c.al_value, Bytes(c.sm(0), c.sm(0) + 8 * SMS)}); }
            uint8_t *s = c.sm(0);
            if ((s[6] & 1) && (s[4] & SM_MODE) == SM_MAILBOX && (s[4] & SM_WRITE) && (s[5] & FULL)) {
                out.push_back({Event::MAIL, i, 0, Bytes(c.mem.begin() + u16(s), c.mem.begin() + std::min<uint32_t>(SPACE, u16(s) + u16(s + 2)))});
                emptied(s[5]);
            }
        }
    }
    bool al(uint32_t i, uint16_t status, uint16_t code, int64_t now) {
        if (i >= chips.size()) return false;
        Chip &c = *chips[i];
        if ((status & 0x0F) == 8 && c.state() != 8) { c.fed = now; c.mem[0x440] = 1; }                // the watchdog starts now
        put16(&c.mem[0x130], status); put16(&c.mem[0x134], code);
        return true;
    }
    // An answer into the device's send mailbox. false: the last one was not fetched yet.
    bool mail(uint32_t i, const Bytes &b) {
        if (i >= chips.size() || b.empty()) return false;
        Chip &c = *chips[i];
        uint8_t *s = c.sm(1);
        if (!(s[6] & 1) || (s[4] & SM_MODE) != SM_MAILBOX || (s[4] & SM_WRITE) || (s[5] & FULL) || b.size() > u16(s + 2) || u16(s) + b.size() > SPACE) return false;
        memcpy(&c.mem[u16(s)], b.data(), b.size()); filled(s[5]); c.last_mail = b;
        return true;
    }
};

}  // namespace esc
