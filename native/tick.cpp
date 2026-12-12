// SPDX-License-Identifier: MIT
//
// ecat-sim-tick: the bus cycle's trigger from the ctrlX scheduler, a program of its own started by app/tick.py.
//
// It offers a "remote callable" to the scheduler (manual ctrlX OS, chapter Remote callables; SDK sample
// scheduler.remote). The scheduler creates the task "ecatsim" for it and calls execute() here once per task cycle;
// execute() writes one byte to a pipe the simulator waits on, and returns at once.
//
// Why a program of its own, and an own task: a scheduler task waits for its callables, also for those in another
// process. Measured on the PC bench: a frozen process stops its task, and after one that died the task never runs
// again and the switch to Service hangs. So nothing of the simulation is in here. When the simulator freezes the
// pipe just fills up; when it dies stdin closes, and this program leaves the scheduler in an orderly way.
//
// stdin   "cycle <us>\n"  (again) in the scheduler, in a task of that cycle time;  "off\n"  out of it;  end: exit
// stdout  one line per command: "ok" or the reason it failed
// argv[1] file descriptor for the ticks (a pipe, non-blocking)

#include <errno.h>
#include <fcntl.h>
#include <poll.h>
#include <signal.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/signalfd.h>
#include <unistd.h>

#include <memory>
#include <string>
#include <vector>

#include "comm/datalayer/datalayer.h"
#include "comm/datalayer/datalayer_system.h"
#include "common/scheduler/callable_configurations_generated.h"
#include "common/scheduler/i_scheduler4.h"
#include "common/scheduler/scheduler_remote_system.h"

using namespace common::scheduler;

namespace {

const char *const FACTORY = "ecat-sim";   // in scheduler/callables-pool
const char *const TASK = "ecatsim";       // 15 characters at most
int tick_fd = -1;

class Trigger : public ICallable {
  public:
    SchedEventResponse execute(const SchedEventType &type, const SchedEventPhase &, comm::datalayer::Variant &) override {
        if (type == SchedEventType::SCHED_EVENT_TICK) {
            char c = 1;
            (void)!write(tick_fd, &c, 1);     // full (simulator behind) or closed: nothing to do here
        }
        return SchedEventResponse::SCHED_EVENT_RESP_OKAY;
    }
};

class Factory : public ICallableFactory2 {
  public:
    explicit Factory(int us) : cycle_us(us) {}

    void getFactoryDescription(std::vector<std::string> &d) const override {
        d.push_back("EtherCAT Simulator: one bus cycle per call");
    }

    // Same cycle time as MOTION's task and a lower priority: starts with it and runs when it is done, after the
    // drives' outputs are written. No watchdog: without calls the bus cycle goes on with its own timer.
    void getCallableConfigurations(comm::datalayer::Variant &out) const override {
        flatbuffers::FlatBufferBuilder b;
        std::string type = "cyclic/us/" + std::to_string(cycle_us);
        auto task = fbs::CreateTaskSpecsDirect(b, TASK, "mid", type.c_str(), nullptr);
        auto c = fbs::CreateCallableConfigurationDirect(b, "bus-cycle", 0, nullptr, fbs::CallableWdgConfig_WDG_NONE,
                                                        task);
        std::vector<flatbuffers::Offset<fbs::CallableConfiguration>> all{c};
        b.Finish(fbs::CreateCallableConfigurationsDirect(b, &all));
        out.copyFlatbuffers(b);
    }

    SchedStatus getCallableArguments(std::vector<std::string> &) override { return SchedStatus::SCHED_S_OK; }
    std::shared_ptr<ICallable> createCallable(const comm::datalayer::Variant &) override {
        return std::make_shared<Trigger>();
    }
    SchedStatus destroyCallable(const std::shared_ptr<ICallable> &) override { return SchedStatus::SCHED_S_OK; }

  private:
    const int cycle_us;
};

struct Scheduler {
    comm::datalayer::DatalayerSystem dl{""};              // $SNAP_DATA/.datalayer
    std::unique_ptr<SchedulerRemoteSystem> remote;
    std::shared_ptr<ICallableFactory2> factory;
    std::unique_ptr<comm::datalayer::IClient> client;

    Scheduler() {
        dl.start(false);
        client.reset(dl.factory()->createClient(DL_IPC));
        remote = std::make_unique<SchedulerRemoteSystem>(dl.factory5());
    }
    // The watchdog (set by app/tick.py) goes too: an empty task needs none, and a tripped one starts afresh.
    void off() {
        client->removeSync(std::string("scheduler/tasks/") + TASK + "/watchdog/cyclic");
        if (factory)
            remote->unregisterCallableFactory(factory, true);       // with its entry in the task
        factory.reset();
    }
    std::string on(int us) {
        off();
        factory = std::make_shared<Factory>(us);
        auto r = remote->registerCallableFactory(factory, FACTORY);
        if (r == SchedStatus::SCHED_S_OK)
            return "ok";
        factory.reset();
        return getSchedStatusAsString(r);
    }
};

std::string command(Scheduler &s, const std::string &line) {
    int us = 0;
    if (line == "off") {
        s.off();
        return "ok";
    }
    if (sscanf(line.c_str(), "cycle %d", &us) == 1 && us > 0)
        return s.on(us);
    return "unknown command";
}

}  // namespace

int main(int argc, char **argv) {
    tick_fd = argc > 1 ? atoi(argv[1]) : -1;
    if (tick_fd < 0)
        return 2;
    fcntl(tick_fd, F_SETFL, fcntl(tick_fd, F_GETFL) | O_NONBLOCK);

    // blocked before any thread starts: signals are only read below, so they can't end the program half way
    sigset_t stop;
    sigemptyset(&stop);
    for (int s : {SIGTERM, SIGINT, SIGHUP})
        sigaddset(&stop, s);
    sigprocmask(SIG_BLOCK, &stop, nullptr);
    signal(SIGPIPE, SIG_IGN);
    int sfd = signalfd(-1, &stop, SFD_CLOEXEC);

    Scheduler s;
    std::string buffer;
    pollfd fds[2] = {{0, POLLIN, 0}, {sfd, POLLIN, 0}};
    for (;;) {
        if (poll(fds, 2, -1) < 0 && errno != EINTR)
            break;
        if (fds[1].revents)
            break;                                           // the app is being stopped
        if (!fds[0].revents)
            continue;
        char chunk[256];
        ssize_t n = read(0, chunk, sizeof chunk);
        if (n <= 0)
            break;                                           // the simulator ended or died
        buffer.append(chunk, n);
        for (size_t e; (e = buffer.find('\n')) != std::string::npos; buffer.erase(0, e + 1)) {
            std::string answer = command(s, buffer.substr(0, e)) + "\n";
            (void)!write(1, answer.data(), answer.size());
        }
    }
    s.off();
    s.remote.reset();
    s.client.reset();
    s.dl.stop(false);
    return 0;
}
