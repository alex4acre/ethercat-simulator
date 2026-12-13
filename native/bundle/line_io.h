// SPDX-License-Identifier: MIT
//
// The bytes between the app (app/line.py) and the simulated line (esc.h), little endian.

#pragma once
#include <stdint.h>
#include <string.h>

#include <stdexcept>
#include <string>
#include <vector>

#include "esc.h"

typedef std::vector<uint8_t> Bytes;
struct Failure : std::runtime_error { using std::runtime_error::runtime_error; };

struct Reader {
    const uint8_t *p, *end;
    template <typename T> T get() {
        if (size_t(end - p) < sizeof(T)) throw Failure("request too short");
        T v; memcpy(&v, p, sizeof(T)); p += sizeof(T); return v;
    }
    Bytes bytes() { uint32_t n = get<uint32_t>(); if (size_t(end - p) < n) throw Failure("request too short"); Bytes b(p, p + n); p += n; return b; }
    std::string text() { Bytes b = bytes(); return std::string(b.begin(), b.end()); }
};
struct Writer {
    Bytes b;
    template <typename T> void put(T v) { const uint8_t *q = (const uint8_t *)&v; b.insert(b.end(), q, q + sizeof(T)); }
    void bytes(const void *q, size_t n) { put<uint32_t>(n); if (n) b.insert(b.end(), (const uint8_t *)q, (const uint8_t *)q + n); }
};

namespace line_io {

const uint32_t DEVICES = 200, COPIES = 16;
const int64_t HOP_NS = 500;                      // from one chip to the next, as on a short cable

// u32 devices; each: EEPROM bytes, u8 1 = with distributed clocks, u32 copies; each: u8 1 = output, u32 bit in the chip's memory, u32 bit in the image, u32 bits
inline void setup(esc::Line &line, Reader &r, size_t out_bytes, size_t in_bytes) {
    uint32_t n = r.get<uint32_t>(); if (n > DEVICES) throw Failure("too many devices");
    std::vector<std::unique_ptr<esc::Chip>> all;
    for (uint32_t i = 0; i < n; i++) {
        auto c = std::make_unique<esc::Chip>();
        esc::Bytes rom = r.bytes();
        c->start(rom, i + 1 < n, r.get<uint8_t>());
        c->here = i * HOP_NS; c->back = i + 1 < n ? (2 * (n - 1) - i) * HOP_NS : 0;
        uint32_t m = r.get<uint32_t>(); if (m > COPIES) throw Failure("too many process data ranges");
        for (uint32_t k = 0; k < m; k++) {
            uint8_t out = r.get<uint8_t>(); esc::Copy x;
            x.ram_bit = r.get<uint32_t>(); x.image_bit = r.get<uint32_t>(); x.bits = r.get<uint32_t>();
            if (x.ram_bit < esc::RAM * 8 || uint64_t(x.ram_bit) + x.bits > esc::SPACE * 8 || uint64_t(x.image_bit) + x.bits > (out ? out_bytes : in_bytes) * 8ULL)
                throw Failure("process data outside the memory");
            (out ? c->out : c->in).push_back(x);
        }
        all.push_back(std::move(c));
    }
    line.chips.swap(all);
}
inline void take(esc::Line &line, Writer &w) {
    std::vector<esc::Event> e; line.take(e);
    w.put<uint32_t>(e.size());
    for (auto &x : e) { w.put<uint8_t>(x.kind); w.put<uint32_t>(x.device); w.put<uint16_t>(x.value); w.bytes(x.data.data(), x.data.size()); }
}
// u32 actions; each: u8 1, u32 device, u16 AL status, u16 code  or  u8 2, u32 device, mailbox bytes -> one byte each: done
inline void give(esc::Line &line, Reader &r, Writer &w, int64_t now) {
    uint32_t n = r.get<uint32_t>();
    for (uint32_t i = 0; i < n; i++) {
        uint8_t kind = r.get<uint8_t>(); uint32_t d = r.get<uint32_t>();
        if (kind == 1) { uint16_t s = r.get<uint16_t>(), c = r.get<uint16_t>(); w.put<uint8_t>(line.al(d, s, c, now)); }
        else if (kind == 2) { Bytes b = r.bytes(); w.put<uint8_t>(line.mail(d, b)); }
        else throw Failure("unknown action");
    }
}

}  // namespace line_io
