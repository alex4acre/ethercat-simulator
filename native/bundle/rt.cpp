// SPDX-License-Identifier: MIT
//
// ecat-sim's realtime part: a Celix bundle in rexroth-automationcore. It owns the realtime areas and runs the
// device modules' cycle in an own scheduler task; everything else (bus, pages, parameters, compiling) is the app's,
// which talks to it over one Data Layer method node, "ecat-sim-rt/call": uint8 array in, uint8 array out.
//
// A crash in here is a crash of the automation core, so:
//  - modules are WebAssembly, run by wasmtime's runtime without its compiler: step budget, memory limit, and
//    explicit checks instead of signal handlers (signals_based_traps off; we must not handle MOTION's signals)
//  - every request is bounds checked (Reader), bad ones answer an error
//  - the cycle takes no lock it would have to wait for: a device the app is busy with keeps its last inputs
//  - everything is prepared outside the cycle (modules, instances, areas, device table); the callable is offered to
//    the scheduler last, and a module gets hardly any new memory within the cycle (GROWTH)
//  - the callable asks for the hardware watchdog too, and does nothing until the app has set the task's watchdog, read it
//    back and armed it (request 13)
//  - cycles longer than the cycle time stop the devices, not the task: a task the scheduler has to stop is a system
//    error (F6) that stops MOTION's axes too
//
// In hybrid mode the same cycle answers the real master's frames on a network port (port.h, esc.h) at every tick of the task,
// and runs the devices every few ticks.
//
// Request: u8 op, then the op's fields (little endian). Answer: u8 ok, then the result or the error text.

#include <pthread.h>
#include <string.h>
#include <time.h>

#include <algorithm>
#include <atomic>
#include <chrono>
#include <map>
#include <memory>
#include <mutex>
#include <stdexcept>
#include <string>
#include <thread>
#include <vector>

#include <wasm.h>
#include <wasmtime.h>

#include "celix/BundleActivator.h"
#include "comm/datalayer/datalayer.h"
#include "common/scheduler/callable_configurations_generated.h"
#include "common/scheduler/i_scheduler4.h"
#include "common/scheduler/state2_generated.h"

#include "line_io.h"
#include "port.h"

using namespace common::scheduler;
using comm::datalayer::DlResult;
using comm::datalayer::Variant;

namespace ecatsim {

const char *const NODE = "ecat-sim-rt/call";
const char *const FACTORY = "ecat-sim-rt";
const char *const TASK = "ecatsim";
const char *const BOOT_NAME = "EtherCAT Simulator";
const uint64_t BOOT_MS = 60000;                  // the scheduler goes on by itself after this
const size_t WASM_STACK = 64 * 1024;             // a scheduler task has 128 KB
const uint64_t MEMORY_LIMIT = 32 * 1024 * 1024;  // as app/wasmhost.py
const uint64_t GROWTH = 512 * 1024;              // what a module may still take within the cycle
const uint32_t TRIP = 3;                         // cycles in a row longer than the cycle time
enum Area { INPUT, OUTPUT, FROM_DEVICES, TO_DEVICES, AREAS };

inline int64_t now_ns() { timespec t; clock_gettime(CLOCK_MONOTONIC, &t); return t.tv_sec * 1000000000LL + t.tv_nsec; }

// --- a module instance ------------------------------------------------------------------------------------------

std::string take(wasmtime_error_t *e) {
    wasm_name_t m; wasmtime_error_message(e, &m); std::string s(m.data, m.size);
    wasm_byte_vec_delete(&m); wasmtime_error_delete(e); return s;
}
std::string take(wasm_trap_t *t) {
    wasm_message_t m; wasm_trap_message(t, &m); std::string s(m.data, m.size ? strnlen(m.data, m.size) : 0);
    wasm_byte_vec_delete(&m); wasm_trap_delete(t); return s;
}

struct Instance {
    std::mutex lock;                              // one call at a time; the cycle only tries it
    wasmtime_store_t *store = nullptr;
    wasmtime_context_t *ctx = nullptr;
    wasmtime_instance_t inst;
    wasmtime_memory_t mem;
    std::map<std::string, wasmtime_func_t> funcs;
    std::mutex log_lock;
    std::vector<std::pair<int32_t, std::string>> log;

    size_t touched = 0;                           // memory that is really there (no page fault in the cycle)

    void prepare() { wasmtime_store_limiter(store, MEMORY_LIMIT, -1, -1, -1, -1); }
    void ready() {                                // after every call from outside: ready for the cycle again
        size_t n = wasmtime_memory_data_size(ctx, &mem);
        uint8_t *b = wasmtime_memory_data(ctx, &mem);
        for (; touched < n; touched += 4096) { volatile uint8_t *q = b + touched; *q = *q; }
        wasmtime_store_limiter(store, std::min<uint64_t>(n + GROWTH, MEMORY_LIMIT), -1, -1, -1, -1);
    }

    ~Instance() { if (store) wasmtime_store_delete(store); }

    uint8_t *span(uint32_t ptr, uint32_t n) {
        if (uint64_t(ptr) + n > wasmtime_memory_data_size(ctx, &mem)) throw Failure("outside the module's memory");
        return wasmtime_memory_data(ctx, &mem) + ptr;
    }
    uint64_t call(const std::string &name, uint64_t fuel, const std::vector<int32_t> &args) {
        auto f = funcs.find(name);
        if (f == funcs.end()) throw Failure("no export " + name);
        std::vector<wasmtime_val_t> a(args.size());
        for (size_t i = 0; i < args.size(); i++) { a[i].kind = WASMTIME_I32; a[i].of.i32 = args[i]; }
        wasm_functype_t *ty = wasmtime_func_type(ctx, &f->second);
        size_t nres = wasm_functype_results(ty)->size; wasm_functype_delete(ty);
        if (nres > 1) throw Failure("bad export " + name);
        wasmtime_val_t r; memset(&r, 0, sizeof r);
        if (auto *e = wasmtime_context_set_fuel(ctx, fuel)) throw Failure(take(e));
        wasm_trap_t *trap = nullptr;
        if (auto *e = wasmtime_func_call(ctx, &f->second, a.data(), a.size(), &r, nres, &trap)) throw Failure(take(e));
        if (trap) throw Failure(take(trap));
        return r.kind == WASMTIME_I64 ? uint64_t(r.of.i64) : uint64_t(int64_t(r.of.i32));
    }
};

wasm_trap_t *host_log(void *env, wasmtime_caller_t *caller, const wasmtime_val_t *a, size_t, wasmtime_val_t *, size_t) {
    Instance *in = (Instance *)env;
    wasmtime_extern_t m;
    if (!wasmtime_caller_export_get(caller, "memory", 6, &m) || m.kind != WASMTIME_EXTERN_MEMORY) return nullptr;
    wasmtime_context_t *c = wasmtime_caller_context(caller);
    uint32_t p = a[1].of.i32, n = a[2].of.i32; if (n > 4000) n = 4000;
    if (uint64_t(p) + n > wasmtime_memory_data_size(c, &m.of.memory)) return nullptr;
    std::unique_lock<std::mutex> l(in->log_lock, std::try_to_lock);
    if (l && in->log.size() < 200) in->log.emplace_back(a[0].of.i32, std::string((char *)wasmtime_memory_data(c, &m.of.memory) + p, n));
    return nullptr;
}
wasm_trap_t *host_now(void *, wasmtime_caller_t *, const wasmtime_val_t *, size_t, wasmtime_val_t *r, size_t) {
    r[0].kind = WASMTIME_I64; r[0].of.i64 = now_ns() / 1000; return nullptr;
}

struct Use {                                      // a call from outside the cycle
    Instance &in; std::lock_guard<std::mutex> l;
    explicit Use(Instance &i) : in(i), l(i.lock) { in.prepare(); }
    ~Use() { in.ready(); }
};

// --- the bus cycle -----------------------------------------------------------------------------------------------

struct Device {
    std::shared_ptr<Instance> inst;
    wasmtime_func_t func;
    wasmtime_val_t args[5];
    uint32_t out_ptr, out_len, in_ptr, in_len, out_off, in_off, from_ptr, from_len, from_off, to_ptr, to_len, to_off;
    uint64_t fuel;
    int32_t line = -1;                            // hybrid: which of the line's devices
    int32_t status = 0;                           // as native/cycle.c: 0 running, 1 trap, 2 error
    uint32_t skipped = 0;
};

struct Memory {
    std::shared_ptr<comm::datalayer::IMemoryOwner> owner;
    uint32_t revision = 0;
    Bytes image, seen;                            // seen: the area's content at the last change (to_devices)
};

// Where the cycle is, for the day it doesn't come back: the scheduler's watchdog cancels the task then, and the last mark stays.
// Read without any lock. No destructor clears it: a cancelled thread runs those too.
struct Trace {
    enum Step { NONE, START, RECEIVE, ANSWER, SEND, WATCH, READ_AREAS, DEVICE, WRITE_AREAS, END };
    std::atomic<uint32_t> at{0}, cut_at{0}, cuts{0};                    // step << 16 | which frame or device
    std::atomic<uint64_t> tick{0}, cut_tick{0};
    std::atomic<int64_t> since{0};
    void mark(Step s, uint32_t i = 0) { at.store(uint32_t(s) << 16 | (i & 0xFFFF), std::memory_order_relaxed); }
    void begin(int64_t now) {
        if (uint32_t last = at.load(std::memory_order_relaxed)) { cut_at = last; cut_tick = tick.load(); cuts++; }
        tick++; since = now; mark(START);
    }
    std::string text(int64_t now) const {
        uint32_t a = at, c = cut_at;
        return "{\"step\":" + std::to_string(a >> 16) + ",\"index\":" + std::to_string(a & 0xFFFF) + ",\"tick\":" + std::to_string(tick) +
            ",\"age_us\":" + std::to_string(since ? (now - since) / 1000 : 0) + ",\"cuts\":" + std::to_string(cuts) +
            ",\"cut_step\":" + std::to_string(c >> 16) + ",\"cut_index\":" + std::to_string(c & 0xFFFF) + ",\"cut_tick\":" + std::to_string(cut_tick) + "}";
    }
};

struct Bus {
    Trace trace;
    std::timed_mutex lock;                              // images and device table; held for copies only, the cycle tries it
    Memory area[AREAS];
    std::vector<Device> devices;
    bool running = false;
    int64_t period = 0;                           // ns; 0: no check
    uint32_t late = 0;
    std::atomic<bool> armed{false};                           // the watchdog was confirmed
    esc::Line line;                               // hybrid mode: chips and port
    Port port;
    uint32_t every = 1, tick = 0;                 // the devices run every so many ticks
    bool tripped = false;                         // TRIP cycles in a row too long: no device runs until armed again
    // statistics
    uint64_t cycles = 0, busy = 0, rt_errors = 0, sum_ns = 0;
    int64_t max_ns = 0, last = 0, gap_max = 0;
    uint32_t hist[8] = {0};                       // run time: < 50, 100, 200, 500, 1000, 2000, 4000 us, more
    uint64_t device_skips = 0;

    void cycle() {
        int64_t t0 = now_ns();
        trace.begin(t0);
        locked(t0);                               // the lock is free again before the mark goes
        trace.mark(Trace::NONE);
    }
    void locked(int64_t t0) {
        std::unique_lock<std::timed_mutex> l(lock, std::try_to_lock);
        if (!l) { busy++; return; }
        if (!armed) return;
        if (!port.is_open()) devices_cycle();
        else if (!tripped) {
            for (int i = 0; i < Port::PER_CYCLE; i++) {
                trace.mark(Trace::RECEIVE, i);
                int n = port.receive();
                if (n < 0) break;
                trace.mark(Trace::ANSWER, i);
                if (n && line.frame(port.frame(), n, t0, port.arrived())) { trace.mark(Trace::SEND, i); port.send(n); }
            }
            trace.mark(Trace::WATCH);
            line.watch(t0);
            if (++tick >= every) { tick = 0; devices_cycle(); }
        }
        trace.mark(Trace::END);
        cycles++;
        int64_t t1 = now_ns(), d = t1 - t0;
        late = period && d > period ? late + 1 : 0;
        if (late >= TRIP) tripped = true;
        sum_ns += d; if (d > max_ns) max_ns = d;
        if (last && t0 - last > gap_max) gap_max = t0 - last;
        last = t0;
        static const int64_t lim[7] = {50000, 100000, 200000, 500000, 1000000, 2000000, 4000000};
        int i = 0; while (i < 7 && d >= lim[i]) i++;
        hist[i]++;
    }
    void devices_cycle() {
        uint8_t *p;
        trace.mark(Trace::READ_AREAS);
        Memory &to = area[TO_DEVICES], &out = area[OUTPUT];
        if (to.owner && read(to, p)) {            // unchanged: values the app set stay
            if (memcmp(p, to.seen.data(), to.seen.size())) { memcpy(to.seen.data(), p, to.seen.size()); to.image = to.seen; }
            to.owner->endAccess();
        }
        if (out.owner && read(out, p)) { memcpy(out.image.data(), p, out.image.size()); out.owner->endAccess(); }
        if (running && !tripped) for (Device &d : devices) {
            trace.mark(Trace::DEVICE, &d - devices.data());
            if (d.line < 0) { if (!d.status) step(d); continue; }
            if (line.chips[d.line]->state() < 4) continue;                      // no process data below SafeOp
            line.outputs(d.line, area[OUTPUT].image.data());
            if (!d.status) step(d);
            line.inputs(d.line, area[INPUT].image.data());
        }
        trace.mark(Trace::WRITE_AREAS);
        for (int k : {INPUT, FROM_DEVICES}) {
            Memory &a = area[k];
            if (a.owner && read(a, p)) { memcpy(p, a.image.data(), a.image.size()); a.owner->endAccess(); }
        }
    }
    bool read(Memory &m, uint8_t *&p) {
        if (comm::datalayer::STATUS_SUCCEEDED(m.owner->beginAccess(p, m.revision))) return true;
        rt_errors++; return false;
    }
    void step(Device &d) {
        std::unique_lock<std::mutex> l(d.inst->lock, std::try_to_lock);
        if (!l) { d.skipped++; device_skips++; return; }
        wasmtime_context_t *c = d.inst->ctx;
        uint8_t *base = wasmtime_memory_data(c, &d.inst->mem);
        memcpy(base + d.out_ptr, area[OUTPUT].image.data() + d.out_off, d.out_len);
        if (d.to_len) memcpy(base + d.to_ptr, area[TO_DEVICES].image.data() + d.to_off, d.to_len);
        wasmtime_val_t r; wasm_trap_t *trap = nullptr;
        wasmtime_error_t *e = wasmtime_context_set_fuel(c, d.fuel);
        if (!e) e = wasmtime_func_call(c, &d.func, d.args, 5, &r, 1, &trap);
        if (e) { wasmtime_error_delete(e); d.status = 2; return; }
        if (trap) { wasm_trap_delete(trap); d.status = 1; return; }
        base = wasmtime_memory_data(c, &d.inst->mem);
        memcpy(area[INPUT].image.data() + d.in_off, base + d.in_ptr, d.in_len);
        if (d.from_len) memcpy(area[FROM_DEVICES].image.data() + d.from_off, base + d.from_ptr, d.from_len);
    }
};

struct Hold {                                     // the bus for a request: never longer than this, or a hanging cycle blocks the Data Layer too
    std::unique_lock<std::timed_mutex> l;
    explicit Hold(Bus &b) : l(b.lock, std::chrono::milliseconds(300)) { if (!l) throw Failure("the bus cycle doesn't come back"); }
};

class Task : public ICallable {
    std::shared_ptr<Bus> bus;
    fbs2::CurrentState state = fbs2::CurrentState_SERVICE;
  public:
    explicit Task(std::shared_ptr<Bus> b) : bus(std::move(b)) {}
    SchedEventResponse execute(const SchedEventType &type, const SchedEventPhase &phase, Variant &param) override {
        switch (type) {
        case SchedEventType::SCHED_EVENT_TICK: bus->cycle(); break;
        case SchedEventType::SCHED_EVENT_SWITCH_TO_SERVICE: if (phase == SchedEventPhase::SCHED_EVENT_PHASE_EXECUTE) state = fbs2::CurrentState_SERVICE; break;
        case SchedEventType::SCHED_EVENT_SWITCH_TO_SETUP: if (phase == SchedEventPhase::SCHED_EVENT_PHASE_EXECUTE) state = fbs2::CurrentState_SETUP; break;
        case SchedEventType::SCHED_EVENT_SWITCH_TO_OPERATING: if (phase == SchedEventPhase::SCHED_EVENT_PHASE_EXECUTE) state = fbs2::CurrentState_OPERATING; break;
        case SchedEventType::SCHED_EVENT_GET_CURRENT_STATE: {
            flatbuffers::FlatBufferBuilder b; b.Finish(fbs2::CreateState(b, state)); param.copyFlatbuffers(b); break;
        }
        default: break;
        }
        return SchedEventResponse::SCHED_EVENT_RESP_OKAY;
    }
};

class Factory : public ICallableFactory2 {
    std::shared_ptr<Bus> bus;
    uint32_t us;
  public:
    Factory(std::shared_ptr<Bus> b, uint32_t u) : bus(std::move(b)), us(u) {}
    std::shared_ptr<ICallable> createCallable(const Variant &) override { return std::make_shared<Task>(bus); }
    SchedStatus destroyCallable(const std::shared_ptr<ICallable> &) override { return SchedStatus::SCHED_S_OK; }
    SchedStatus getCallableArguments(std::vector<std::string> &) override { return SchedStatus::SCHED_S_OK; }
    void getFactoryDescription(std::vector<std::string> &d) const override { d.push_back("EtherCAT Simulator: the bus cycle"); }
    void getCallableConfigurations(Variant &out) const override {
        flatbuffers::FlatBufferBuilder b;
        auto task = fbs::CreateTaskSpecsDirect(b, TASK, "mid", ("cyclic/us/" + std::to_string(us)).c_str(), nullptr);
        std::vector<flatbuffers::Offset<fbs::CallableConfiguration>> all{
            fbs::CreateCallableConfigurationDirect(b, "bus-cycle", 0, nullptr, fbs::CallableWdgConfig_WDG_HW_TASK, task)};
        b.Finish(fbs::CreateCallableConfigurationsDirect(b, &all));
        out.copyFlatbuffers(b);
    }
};

// --- the bundle's component: the app's requests ------------------------------------------------------------------

class Component : public comm::datalayer::IProviderNode {
    comm::datalayer::IDataLayerFactory *dl = nullptr;
    IScheduler4 *sched = nullptr;
    comm::datalayer::IProvider *provider = nullptr;
    wasm_engine_t *engine = nullptr;
    std::mutex requests;                          // tables below; not held during a module call
    std::map<uint32_t, wasmtime_module_t *> modules;
    std::map<uint32_t, std::shared_ptr<Instance>> instances;
    uint32_t next_id = 1;
    std::shared_ptr<Bus> bus = std::make_shared<Bus>();
    std::shared_ptr<ICallableFactory2> factory;
    std::thread worker;
    std::mutex state_lock;                        // sched_state: "off", "busy", "ok" or "failed <code>"
    std::string sched_state = "off";
    std::string boot = "none";                    // the scheduler's wait at boot: "held", "released" or "failed <code>"
    const int64_t session = now_ns();             // another one: the automation core was restarted, all is gone
    void state(const std::string &s) { std::lock_guard<std::mutex> l(state_lock); sched_state = s; }
    std::string state() { std::lock_guard<std::mutex> l(state_lock); return sched_state; }

  public:
    void set_dl(comm::datalayer::IDataLayerFactory *s) { if (s) dl = s; }
    void unset_dl(comm::datalayer::IDataLayerFactory *) {}
    void set_sched(IScheduler4 *s) { if (s) sched = s; }
    void unset_sched(IScheduler4 *) {}

    celix_status_t init() { return CELIX_SUCCESS; }
    celix_status_t start() {
        wasm_config_t *c = wasm_config_new();     // must match the app's compiler settings (app/wasmhost.py)
        wasmtime_config_consume_fuel_set(c, true);
        wasmtime_config_signals_based_traps_set(c, false);
        wasmtime_config_memory_init_cow_set(c, false);
        wasmtime_config_memory_reservation_set(c, MEMORY_LIMIT);
        wasmtime_config_memory_guard_size_set(c, 0);
        wasmtime_config_memory_reservation_for_growth_set(c, 0);
        wasmtime_config_max_wasm_stack_set(c, WASM_STACK);
        engine = wasm_engine_new_with_config(c);
        if (!engine) return CELIX_BUNDLE_EXCEPTION;
        provider = dl->createProvider();
        provider->registerNode(NODE, this);
        hold_boot();                              // before the app can ask
        return comm::datalayer::STATUS_SUCCEEDED(provider->start()) ? CELIX_SUCCESS : CELIX_BUNDLE_EXCEPTION;
    }
    celix_status_t stop() {
        if (worker.joinable()) worker.join();
        release_boot();
        schedule(0);
        provider->unregisterNode(NODE);
        std::lock_guard<std::mutex> l(requests);
        try { clear(); } catch (const Failure &) {}    // a hanging cycle still uses it
        provider->stop(); delete provider; provider = nullptr;
        wasm_engine_delete(engine); engine = nullptr;
        return CELIX_SUCCESS;
    }
    celix_status_t deinit() { return CELIX_SUCCESS; }

  private:
    // When ctrlX starts, the scheduler waits before OPERATING (the tasks run already) until the app says the bus is up (request 19),
    // BOOT_MS at most: else MOTION gives up on the fieldbus before the line answers. Started later, this has no effect.
    void hold_boot() {
        SchedStatus r = SchedStatus::SCHED_E_WOULD_BLOCK;
        for (int i = 0; i < 20 && r == SchedStatus::SCHED_E_WOULD_BLOCK; i++) {
            if (i) std::this_thread::sleep_for(std::chrono::milliseconds(10));
            r = sched->registerBootupWaitstateComponent(SchedState::SCHED_STATE_OPERATING, BOOT_NAME, BOOT_MS);
        }
        boot = r == SchedStatus::SCHED_S_OK ? "held" : "failed " + std::to_string(int(r));
    }
    void release_boot() {
        if (boot != "held") return;
        SchedStatus r = SchedStatus::SCHED_E_WOULD_BLOCK;
        for (int i = 0; i < 20 && r == SchedStatus::SCHED_E_WOULD_BLOCK; i++) {
            if (i) std::this_thread::sleep_for(std::chrono::milliseconds(10));
            r = sched->unregisterBootupWaitstateComponent(SchedState::SCHED_STATE_OPERATING, BOOT_NAME);
        }
        if (r != SchedStatus::SCHED_E_WOULD_BLOCK) boot = "released";
    }
    void schedule(uint32_t us) {
        if (us && factory) { state("ok"); return; }   // in already: the cycle time is a setting of the task
        if (factory) { sched->unregisterCallableFactory(factory, true); factory.reset(); }
        bus->armed = false;
        if (!us) { state("off"); return; }
        auto f = std::make_shared<Factory>(bus, us);
        SchedStatus s = sched->registerCallableFactory(std::shared_ptr<ICallableFactory2>(f), FACTORY);
        if (s == SchedStatus::SCHED_S_OK) { factory = f; state("ok"); } else state("failed " + std::to_string(int(s)));
    }
    void clear() {                                // the areas and everything of the app's last run
        Hold l(*bus);
        bus->running = false;
        bus->devices.clear();
        bus->line.chips.clear();                  // the port stays open: the real devices in front go on working
        for (Memory &m : bus->area) {
            if (m.owner) dl->deleteMemorySync(m.owner);
            m = Memory();
        }
        instances.clear();
        for (auto &m : modules) wasmtime_module_delete(m.second);
        modules.clear();
    }
    std::shared_ptr<Instance> instance(uint32_t id) {
        std::lock_guard<std::mutex> l(requests);
        auto i = instances.find(id);
        if (i == instances.end()) throw Failure("no such instance");
        return i->second;
    }
    std::shared_ptr<Instance> create(wasmtime_module_t *module) {
        auto in = std::make_shared<Instance>();
        in->store = wasmtime_store_new(engine, nullptr, nullptr);
        in->ctx = wasmtime_store_context(in->store);
        wasmtime_store_limiter(in->store, MEMORY_LIMIT, -1, -1, -1, -1);
        wasmtime_linker_t *link = wasmtime_linker_new(engine);
        std::unique_ptr<wasmtime_linker_t, void (*)(wasmtime_linker_t *)> guard(link, wasmtime_linker_delete);
        wasm_valtype_t *p3[3] = {wasm_valtype_new(WASM_I32), wasm_valtype_new(WASM_I32), wasm_valtype_new(WASM_I32)};
        wasm_valtype_t *r1[1] = {wasm_valtype_new(WASM_I64)};
        wasm_valtype_vec_t ps, rs, none1, none2;
        wasm_valtype_vec_new(&ps, 3, p3); wasm_valtype_vec_new_empty(&none1);
        wasm_functype_t *tlog = wasm_functype_new(&ps, &none1);
        wasm_valtype_vec_new_empty(&none2); wasm_valtype_vec_new(&rs, 1, r1);
        wasm_functype_t *tnow = wasm_functype_new(&none2, &rs);
        wasmtime_error_t *e = wasmtime_linker_define_func(link, "env", 3, "log", 3, tlog, host_log, in.get(), nullptr);
        if (!e) e = wasmtime_linker_define_func(link, "env", 3, "now_us", 6, tnow, host_now, nullptr, nullptr);
        wasm_functype_delete(tlog); wasm_functype_delete(tnow);
        if (!e) e = wasmtime_context_set_fuel(in->ctx, 50000000);
        wasm_trap_t *trap = nullptr;
        if (!e) e = wasmtime_linker_instantiate(link, in->ctx, module, &in->inst, &trap);
        if (e) throw Failure(take(e));
        if (trap) throw Failure(take(trap));
        char *name; size_t n; wasmtime_extern_t x; bool memory = false;
        for (size_t i = 0; wasmtime_instance_export_nth(in->ctx, &in->inst, i, &name, &n, &x); i++) {
            if (x.kind == WASMTIME_EXTERN_FUNC) in->funcs[std::string(name, n)] = x.of.func;
            else if (x.kind == WASMTIME_EXTERN_MEMORY) { in->mem = x.of.memory; memory = true; }
        }
        if (!memory) throw Failure("the module has no memory");
        in->ready();
        return in;
    }

    Bytes handle(Reader r) {
        Writer w; w.put<uint8_t>(1);
        switch (r.get<uint8_t>()) {
        case 1: { std::lock_guard<std::mutex> l(requests); clear(); break; }                      // reset
        case 2: {                                                                                 // module: cwasm -> id
            Bytes b = r.bytes(); wasmtime_module_t *m = nullptr;
            if (auto *e = wasmtime_module_deserialize(engine, b.data(), b.size(), &m)) throw Failure(take(e));
            std::lock_guard<std::mutex> l(requests); modules[next_id] = m; w.put<uint32_t>(next_id++); break;
        }
        case 3: {                                                                                 // instance: module -> id
            std::lock_guard<std::mutex> l(requests);
            auto m = modules.find(r.get<uint32_t>()); if (m == modules.end()) throw Failure("no such module");
            instances[next_id] = create(m->second); w.put<uint32_t>(next_id++); break;
        }
        case 4: {                                          // call: instance, fuel, name, i32 args, flags, data -> value, fuel left, data
            auto in = instance(r.get<uint32_t>()); uint64_t fuel = r.get<uint64_t>(); std::string name = r.text();
            std::vector<int32_t> args(r.get<uint8_t>()); for (auto &a : args) a = r.get<int32_t>();
            uint8_t flags = r.get<uint8_t>(); Bytes data = r.bytes();
            Use use(*in);
            uint32_t p = 0, n = data.empty() ? 1 : data.size();
            if (flags & 1) {                               // data goes to the module: pointer and length are its last arguments
                p = uint32_t(in->call("alloc", 50000000, {int32_t(n)}));
                memcpy(in->span(p, data.size()), data.data(), data.size());
                args.push_back(p); args.push_back(data.size());
            }
            uint64_t v = in->call(name, fuel, args), left = 0;
            wasmtime_error_t *e = wasmtime_context_get_fuel(in->ctx, &left); if (e) wasmtime_error_delete(e);
            w.put<uint64_t>(v); w.put<uint64_t>(left);
            if (flags & 2) w.bytes(in->span(v >> 32, uint32_t(v)), uint32_t(v)); else w.bytes("", 0);   // packed pointer, length
            if ((flags & 5) == 5 && in->funcs.count("free")) in->call("free", 50000000, {int32_t(p), int32_t(n)});
            break;
        }
        case 5: { auto in = instance(r.get<uint32_t>()); uint32_t p = r.get<uint32_t>(), n = r.get<uint32_t>();   // read memory
                  std::lock_guard<std::mutex> l(in->lock); w.bytes(in->span(p, n), n); break; }
        case 6: { auto in = instance(r.get<uint32_t>()); uint32_t p = r.get<uint32_t>(); Bytes b = r.bytes();     // write memory
                  std::lock_guard<std::mutex> l(in->lock); memcpy(in->span(p, b.size()), b.data(), b.size()); break; }
        case 7: {                                                                                 // area: index, address, size, revision, map
            uint8_t k = r.get<uint8_t>(); if (k >= AREAS) throw Failure("no such area");
            std::string address = r.text(); uint32_t size = r.get<uint32_t>(), rev = r.get<uint32_t>(); Bytes map = r.bytes(), image = r.bytes();
            if (image.size() != size || !size) throw Failure("bad size");
            Memory m; m.revision = rev; m.image = image; m.seen.assign(size, 0);
            if (address.empty()) { Hold l(*bus); bus->area[k] = m; break; }     // hybrid: the area is the real master's
            auto type = k == INPUT || k == FROM_DEVICES ? comm::datalayer::MemoryType_Input : comm::datalayer::MemoryType_Output;
            DlResult e = dl->createMemorySync(m.owner, address, provider, size, type);
            if (comm::datalayer::STATUS_FAILED(e)) throw Failure("creating " + address + ": " + e.toString());
            Variant v; v.setType(comm::datalayer::VariantType::FLATBUFFERS, map.size()); v.copyRaw(map.data(), map.size());
            e = m.owner->setMemoryMap(v);
            if (comm::datalayer::STATUS_FAILED(e)) { dl->deleteMemorySync(m.owner); throw Failure("map of " + address + ": " + e.toString()); }
            Hold l(*bus); bus->area[k] = m; break;
        }
        case 8: {                                                                                 // the device table
            std::vector<Device> all(r.get<uint32_t>() & 0xFFFF);
            uint32_t us = r.get<uint32_t>();
            for (Device &d : all) {
                d.inst = instance(r.get<uint32_t>()); d.fuel = r.get<uint64_t>();
                for (uint32_t *f : {&d.out_ptr, &d.out_len, &d.in_ptr, &d.in_len, &d.out_off, &d.in_off, &d.from_ptr, &d.from_len, &d.from_off, &d.to_ptr, &d.to_len, &d.to_off})
                    *f = r.get<uint32_t>();
                std::lock_guard<std::mutex> l(d.inst->lock);
                auto f = d.inst->funcs.find("cycle"); if (f == d.inst->funcs.end()) throw Failure("no export cycle");
                d.func = f->second;
                uint32_t a[5] = {d.out_ptr, d.out_len, d.in_ptr, d.in_len, us};
                for (int i = 0; i < 5; i++) { d.args[i].kind = WASMTIME_I32; d.args[i].of.i32 = a[i]; }
                d.inst->span(d.out_ptr, d.out_len); d.inst->span(d.in_ptr, d.in_len);
                d.inst->span(d.from_ptr, d.from_len); d.inst->span(d.to_ptr, d.to_len);
                auto fits = [&](int k, uint32_t off, uint32_t n) { return !n || uint64_t(off) + n <= bus->area[k].image.size(); };
                if (!fits(OUTPUT, d.out_off, d.out_len) || !fits(INPUT, d.in_off, d.in_len) || !fits(FROM_DEVICES, d.from_off, d.from_len) || !fits(TO_DEVICES, d.to_off, d.to_len))
                    throw Failure("a device lies outside the bus images");
            }
            Hold l(*bus); bus->devices.swap(all); break;
        }
        case 9: {                          // sync: running, patches (area, offset, bytes) -> the images, device status
            uint8_t run = r.get<uint8_t>(); uint32_t n = r.get<uint32_t>();
            struct Patch { uint8_t k; uint32_t off; Bytes b; }; std::vector<Patch> patches;
            for (uint32_t i = 0; i < n; i++) { Patch p; p.k = r.get<uint8_t>(); p.off = r.get<uint32_t>(); p.b = r.bytes(); patches.push_back(std::move(p)); }
            size_t total = 64; for (Memory &m : bus->area) total += m.image.size() + 4;   // sizes change through the app only
            w.b.reserve(total + 8 * bus->devices.size());
            Hold l(*bus);
            bus->running = run;
            for (Patch &p : patches) {
                if (p.k >= AREAS || uint64_t(p.off) + p.b.size() > bus->area[p.k].image.size()) throw Failure("bad patch");
                memcpy(bus->area[p.k].image.data() + p.off, p.b.data(), p.b.size());
            }
            for (Memory &m : bus->area) w.bytes(m.image.data(), m.image.size());
            w.put<uint32_t>(bus->devices.size()); for (Device &d : bus->devices) { w.put<int32_t>(d.status); w.put<uint32_t>(d.skipped); }
            break;
        }
        case 10: {                                                                                // scheduler: cycle time in us, 0 = out
            uint32_t us = r.get<uint32_t>();
            std::lock_guard<std::mutex> l(requests);
            if (state() == "busy") throw Failure("the scheduler has not answered yet");
            if (worker.joinable()) worker.join();
            state("busy"); worker = std::thread([this, us] { schedule(us); }); break;
        }
        case 11: {                                                                                // statistics; 1 = and start again
            struct { uint64_t cycles, busy, skips, rt_errors, sum; int64_t max, gap; bool tripped; uint32_t hist[8]; } c;
            uint8_t again = r.get<uint8_t>();
            {
                Hold l(*bus); Bus &b = *bus;
                c = {b.cycles, b.busy, b.device_skips, b.rt_errors, b.sum_ns, b.max_ns, b.gap_max, b.tripped, {}}; memcpy(c.hist, b.hist, sizeof c.hist);
                if (again) { b.cycles = b.busy = b.device_skips = b.rt_errors = b.sum_ns = 0; b.max_ns = b.last = b.gap_max = 0; memset(b.hist, 0, sizeof b.hist); }
            }
            std::string s = "{\"sched\":\"" + state() + "\",\"boot\":\"" + boot + "\",\"session\":" + std::to_string(session) + ",\"tripped\":" + (c.tripped ? "true" : "false") +
                ",\"cycles\":" + std::to_string(c.cycles) + ",\"busy\":" + std::to_string(c.busy) +
                ",\"device_skips\":" + std::to_string(c.skips) + ",\"rt_errors\":" + std::to_string(c.rt_errors) +
                ",\"avg_us\":" + std::to_string(c.cycles ? c.sum / c.cycles / 1000.0 : 0) + ",\"max_us\":" + std::to_string(c.max / 1000) +
                ",\"gap_max_us\":" + std::to_string(c.gap / 1000) + ",\"hist\":[";
            for (int i = 0; i < 8; i++) s += (i ? "," : "") + std::to_string(c.hist[i]);
            s += "]}"; w.bytes(s.data(), s.size());
            break;
        }
        case 12: { auto in = instance(r.get<uint32_t>()); std::lock_guard<std::mutex> l(in->log_lock);             // the module's log
                   w.put<uint32_t>(in->log.size()); for (auto &x : in->log) { w.put<int32_t>(x.first); w.bytes(x.second.data(), x.second.size()); } in->log.clear(); break; }
        case 13: {                                                                                // arm: the cycle time in us to check against
            uint32_t us = r.get<uint32_t>();
            Hold l(*bus); bus->period = us * 1000LL; bus->late = 0; bus->tripped = false; bus->armed = true; break;
        }
        case 14: {                         // hybrid: port ("" = off), ticks per device cycle, the chips, then per device of the table its chip
            std::string port = r.text(); uint32_t every = r.get<uint32_t>();
            if (port.empty()) { Hold l(*bus); bus->port.close(); bus->line.chips.clear(); for (Device &d : bus->devices) d.line = -1; break; }
            if (!every || every > 1000) throw Failure("bad device cycle");
            esc::Line line; size_t out, in, n;
            { Hold l(*bus); out = bus->area[OUTPUT].image.size(); in = bus->area[INPUT].image.size(); n = bus->devices.size(); }
            line_io::setup(line, r, out, in);
            std::vector<uint32_t> at(r.get<uint32_t>() & 0xFFFF);
            for (auto &x : at) { x = r.get<uint32_t>(); if (x >= line.chips.size()) throw Failure("no such device on the line"); }
            if (at.size() != n) throw Failure("another device table");
            Hold l(*bus);
            if (!bus->port.is_open() || bus->port.name != port || bus->port.v.flood || bus->port.v.bad) { std::string e = bus->port.open(port); if (!e.empty()) throw Failure(e); }
            bus->line.chips.swap(line.chips); bus->line.bad = 0; bus->every = every; bus->tick = 0;
            for (size_t i = 0; i < n; i++) bus->devices[i].line = at[i];
            break;
        }
        case 15: { w.b.reserve(4096); Hold l(*bus); line_io::take(bus->line, w); break; }     // what the master wants
        case 16: { w.b.reserve(256); Hold l(*bus); line_io::give(bus->line, r, w, now_ns()); break; }     // answers
        case 17: {                                                                                // the port's statistics; 1 = and start again
            uint8_t again = r.get<uint8_t>(); Port::Values v; std::string name; uint64_t bad; bool open;
            {
                Hold l(*bus); Port &p = bus->port;
                v = p.v; name = p.name; bad = bus->line.bad; open = p.is_open();
                if (again) { bool f = p.v.flood; int b = p.v.bad; p.v = Port::Values(); p.v.flood = f; p.v.bad = b; bus->line.bad = 0; }
            }
            std::string s = "{\"open\":" + std::string(open ? "true" : "false") + ",\"bad\":" + std::to_string(bad) + "," + Port::text(name, v) + "}";
            w.bytes(s.data(), s.size()); break;
        }
        case 18: { std::string s = bus->trace.text(now_ns()); w.bytes(s.data(), s.size()); break; }      // where the cycle is: takes no lock
        case 19: release_boot(); w.bytes(boot.data(), boot.size()); break;
        default: throw Failure("unknown request");
        }
        return w.b;
    }

    // IProviderNode
    void onWrite(const std::string &, const Variant *data, const ResponseCallback &cb) override {
        Bytes a;
        try {
            if (!data || data->getType() != comm::datalayer::VariantType::ARRAY_OF_UINT8) throw Failure("a uint8 array is expected");
            a = handle(Reader{data->getData(), data->getData() + data->getSize()});
        } catch (const std::exception &e) { std::string s = std::string("\0", 1) + e.what(); a.assign(s.begin(), s.end()); }
        Variant v; v.setValue(a); cb(DlResult::DL_OK, &v);
    }
    void onCreate(const std::string &, const Variant *, const ResponseCallback &cb) override { cb(DlResult::DL_UNSUPPORTED, nullptr); }
    void onRemove(const std::string &, const ResponseCallback &cb) override { cb(DlResult::DL_UNSUPPORTED, nullptr); }
    void onRead(const std::string &, const Variant *, const ResponseCallback &cb) override { cb(DlResult::DL_UNSUPPORTED, nullptr); }
    void onMetadata(const std::string &, const ResponseCallback &cb) override { cb(DlResult::DL_UNSUPPORTED, nullptr); }
    void onBrowse(const std::string &, const ResponseCallback &cb) override { Variant v; v.setValue(std::vector<std::string>()); cb(DlResult::DL_OK, &v); }
};

class Activator {
  public:
    explicit Activator(const std::shared_ptr<celix::dm::DependencyManager> &mng) {
        auto &c = mng->createComponent<Component>().setCallbacks(&Component::init, &Component::start, &Component::stop, &Component::deinit);
        c.createServiceDependency<comm::datalayer::IDataLayerFactory>(IDATALAYER_FACTORY_INTERFACE_NAME).setVersionRange(IDATALAYER_CONSUMER_RANGE)
            .setRequired(true).setCallbacks(&Component::set_dl, &Component::unset_dl);
        c.createServiceDependency<IScheduler4>(COMMON_SCHED_CPP_INTERFACE_NAME).setVersionRange(COMMON_SCHED_CPP_INTERFACE_DEFAULT_CONSUMER_RANGE)
            .setRequired(true).setCallbacks(&Component::set_sched, &Component::unset_sched);
    }
};

}  // namespace ecatsim

CELIX_GEN_CXX_BUNDLE_ACTIVATOR(ecatsim::Activator)
