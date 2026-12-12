// SPDX-License-Identifier: MIT
//
// The per-cycle loop over all device modules, in C: one call from Python per bus cycle instead of several
// ctypes calls per device (wasmtime-py costs ~130 us per device on the X3; see ecat-sim docs/design-0.2.md §10).
//
// No wasmtime headers needed: Python passes the addresses of the wasmtime C functions used here (taken from the
// library wasmtime-py already loaded), and every wasmtime handle is an opaque pointer prepared by Python:
//   ctx    wasmtime_context_t*        store._context()
//   func   const wasmtime_func_t*     byref(Func._func) of the module's "cycle" export
//   mem    const wasmtime_memory_t*   byref(Memory._memory) of its "memory" export
//   args   wasmtime_val_t[5]          i32 out_ptr, out_len, in_ptr, in_len, dt_us (filled once by Python)
//   res    wasmtime_val_t[1]          result buffer
//
// Per device and cycle: copy its slice of the output image into the module's memory, set the step budget, call
// cycle, copy the module's input bytes into the input image; the same for its terminals (the machine side). A trap or error marks the device failed (status 1)
// and it is skipped from then on; Python reads the status array and the error text.

#include <stddef.h>
#include <stdint.h>
#include <string.h>

typedef void *(*set_fuel_fn)(void *ctx, uint64_t fuel);
typedef void *(*func_call_fn)(void *ctx, const void *func, const void *args, size_t nargs, void *results,
                              size_t nresults, void **trap);
typedef uint8_t *(*memory_data_fn)(const void *ctx, const void *mem);
typedef void (*delete_fn)(void *);

static set_fuel_fn set_fuel;
static func_call_fn func_call;
static memory_data_fn memory_data;
static delete_fn error_delete, trap_delete;

typedef struct {
    void *ctx;
    const void *func;
    const void *mem;
    const void *args;
    void *res;
    uint32_t out_ptr, out_len, in_ptr, in_len;  // the module's buffers (offsets in its memory)
    uint32_t out_off, in_off;                   // the device's slice in the bus images (bytes)
    uint32_t from_ptr, from_len, from_off;      // terminals (the machine side): what the device gives the machine,
    uint32_t to_ptr, to_len, to_off;            // what the machine gives the device; length 0 = none
    uint64_t fuel;
    int32_t status;                             // 0 running, 1 failed (trap), 2 failed (error)
} device_t;

void cy_init(void *f_set_fuel, void *f_func_call, void *f_memory_data, void *f_error_delete, void *f_trap_delete) {
    set_fuel = (set_fuel_fn)f_set_fuel;
    func_call = (func_call_fn)f_func_call;
    memory_data = (memory_data_fn)f_memory_data;
    error_delete = (delete_fn)f_error_delete;
    trap_delete = (delete_fn)f_trap_delete;
}

size_t cy_device_size(void) { return sizeof(device_t); }

// returns the number of devices that failed in this cycle
int cy_cycle(device_t *devs, int n, const uint8_t *out_image, uint8_t *in_image, uint8_t *from_image,
             const uint8_t *to_image) {
    int failed = 0;
    for (int i = 0; i < n; i++) {
        device_t *d = &devs[i];
        if (d->status)
            continue;
        uint8_t *base = memory_data(d->ctx, d->mem);
        memcpy(base + d->out_ptr, out_image + d->out_off, d->out_len);
        if (d->to_len)
            memcpy(base + d->to_ptr, to_image + d->to_off, d->to_len);
        void *err = set_fuel(d->ctx, d->fuel);
        if (err) { error_delete(err); d->status = 2; failed++; continue; }
        void *trap = NULL;
        err = func_call(d->ctx, d->func, d->args, 5, d->res, 1, &trap);
        if (err) { error_delete(err); d->status = 2; failed++; continue; }
        if (trap) { trap_delete(trap); d->status = 1; failed++; continue; }
        base = memory_data(d->ctx, d->mem);            // the call may have grown the memory
        memcpy(in_image + d->in_off, base + d->in_ptr, d->in_len);
        if (d->from_len)
            memcpy(from_image + d->from_off, base + d->from_ptr, d->from_len);
    }
    return failed;
}
