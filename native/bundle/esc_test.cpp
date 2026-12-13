// SPDX-License-Identifier: MIT
// esc.h for the unit tests (tests/test_line.py builds it with g++ and loads it): the bundle's requests 14 to 16 in plain C.
#include "esc.h"
#include "line_io.h"

extern "C" {
esc::Line *line_new() { return new esc::Line(); }
void line_delete(esc::Line *l) { delete l; }
int line_setup(esc::Line *l, const uint8_t *d, size_t n) {
    try { Reader r{d, d + n}; line_io::setup(*l, r, 1 << 16, 1 << 16); return 0; } catch (const std::exception &) { return 1; }
}
int line_frame(esc::Line *l, uint8_t *f, size_t n, int64_t now) { return l->frame(f, n, now, now); }
void line_outputs(esc::Line *l, int i, uint8_t *image) { l->outputs(i, image); }
void line_inputs(esc::Line *l, int i, const uint8_t *image) { l->inputs(i, image); }
void line_watch(esc::Line *l, int64_t now) { l->watch(now); }
size_t line_take(esc::Line *l, uint8_t *d, size_t n) { Writer w; line_io::take(*l, w); if (w.b.size() > n) return 0; memcpy(d, w.b.data(), w.b.size()); return w.b.size(); }
size_t line_give(esc::Line *l, const uint8_t *q, size_t m, uint8_t *d, int64_t now) {
    try { Reader r{q, q + m}; Writer w; line_io::give(*l, r, w, now); memcpy(d, w.b.data(), w.b.size()); return w.b.size(); } catch (const std::exception &) { return 0; }
}
}
