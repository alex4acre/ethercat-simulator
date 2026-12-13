// SPDX-License-Identifier: MIT
//
// The network port of the hybrid mode (from ecat-echo 0.1.1, tested on the X3): EtherCAT frames in and out of a raw socket.
// open() and close() are for an ordinary thread; receive() and send() never wait and are called from the scheduler task.
// The delay is from the kernel's receive time stamp until send() is back.

#pragma once
#include <arpa/inet.h>
#include <ctype.h>
#include <errno.h>
#include <linux/if_packet.h>
#include <net/if.h>
#include <stdint.h>
#include <stdio.h>
#include <string.h>
#include <sys/socket.h>
#include <time.h>
#include <unistd.h>

#include <string>

class Port {
    static const int BINS = 9;                                          // the last one: longer than all of these (us)
    static const int FLOOD = 20000;                                     // frames in a second: that is no EtherCAT master
    static const int64_t OLD_NS = 20000000;                             // waited longer (SERVICE): the master gave it up
    int fd = -1;
    alignas(64) uint8_t data[2048];
    int64_t stamp = 0, second = 0, last = 0;
    int count = 0;

    static int64_t now(clockid_t c) { timespec t; clock_gettime(c, &t); return t.tv_sec * 1000000000LL + t.tv_nsec; }

  public:
    static const int PER_CYCLE = 32;                                    // frames one cycle takes at most: it always ends
    std::string name;
    struct Values { uint64_t frames = 0, old = 0, send_errors = 0, hist[BINS] = {0}; int64_t sum = 0, max = 0, gap_max = 0; uint32_t largest = 0; bool flood = false; int bad = 0; } v;

    Port() = default;
    Port(const Port &) = delete;
    ~Port() { close(); }
    bool is_open() const { return fd >= 0; }
    uint8_t *frame() { return data; }

    static bool name_ok(const std::string &p) {
        if (p.empty() || p.size() >= IFNAMSIZ) return false;
        for (char c : p) if (!isalnum((unsigned char)c) && c != '.' && c != '-' && c != '_') return false;
        return true;
    }
    std::string open(const std::string &port) {                         // "" or why not
        close(); v = Values(); last = 0; name = port; second = now(CLOCK_MONOTONIC); count = 0;
        auto no = [&](const char *what) { int e = errno; std::string s = port + ": " + what + ": " + strerror(e) + " (errno " + std::to_string(e) + ")"; close(); return s; };
        if (!name_ok(port)) return "bad port name";
        fd = socket(AF_PACKET, SOCK_RAW | SOCK_CLOEXEC, 0);             // protocol 0: nothing until bind
        if (fd < 0) return no("opening a raw socket");
        int index = if_nametoindex(port.c_str()), on = 1;
        if (!index) return no("no such port");
        packet_mreq pm; memset(&pm, 0, sizeof pm); pm.mr_ifindex = index; pm.mr_type = PACKET_MR_PROMISC;
        if (setsockopt(fd, SOL_PACKET, PACKET_ADD_MEMBERSHIP, &pm, sizeof pm)) return no("receiving all addresses");
        setsockopt(fd, SOL_PACKET, PACKET_QDISC_BYPASS, &on, sizeof on);   // straight to the driver
        if (setsockopt(fd, SOL_SOCKET, SO_TIMESTAMPNS, &on, sizeof on)) return no("time stamps");
        sockaddr_ll a; memset(&a, 0, sizeof a); a.sll_family = AF_PACKET; a.sll_protocol = htons(0x88A4); a.sll_ifindex = index;
        if (bind(fd, (sockaddr *)&a, sizeof a)) return no("binding the port");
        return "";
    }
    void close() { if (fd >= 0) ::close(fd); fd = -1; }

    // The next frame in frame(): its length, 0: skip it, -1: none there.
    int receive() {
        if (fd < 0 || v.flood || v.bad) return -1;
        iovec io = {data, sizeof data};
        alignas(cmsghdr) char ctl[256];
        sockaddr_ll from; msghdr m; memset(&m, 0, sizeof m);
        m.msg_name = &from; m.msg_namelen = sizeof from; m.msg_iov = &io; m.msg_iovlen = 1; m.msg_control = ctl; m.msg_controllen = sizeof ctl;
        ssize_t n = recvmsg(fd, &m, MSG_DONTWAIT);
        if (n < 0) {                                                    // ENETDOWN: the port is off, wait until it is back
            if (errno != EAGAIN && errno != EWOULDBLOCK && errno != EINTR && errno != ENETDOWN) v.bad = errno;
            return -1;
        }
        int64_t t = now(CLOCK_MONOTONIC);
        if (t - second > 1000000000LL) { second = t; count = 0; }
        if (++count > FLOOD) { v.flood = true; return -1; }
        if (from.sll_pkttype == PACKET_OUTGOING || (m.msg_flags & MSG_TRUNC)) return 0;
        stamp = 0;
        for (cmsghdr *c = CMSG_FIRSTHDR(&m); c; c = CMSG_NXTHDR(&m, c))
            if (c->cmsg_level == SOL_SOCKET && c->cmsg_type == SCM_TIMESTAMPNS) { timespec s; memcpy(&s, CMSG_DATA(c), sizeof s); stamp = s.tv_sec * 1000000000LL + s.tv_nsec; }
        if (stamp) { int64_t age = now(CLOCK_REALTIME) - stamp; if (age > OLD_NS && age < 1000000000000LL) { v.old++; return 0; } }
        if (last && t - last > v.gap_max) v.gap_max = t - last;
        last = t;
        return int(n);
    }
    int64_t arrived() const {                                           // of the last frame, CLOCK_MONOTONIC
        int64_t t = now(CLOCK_MONOTONIC), age = stamp ? now(CLOCK_REALTIME) - stamp : 0;
        return age > 0 && age < OLD_NS ? t - age : t;
    }
    void send(int n) {
        static const int64_t limits[BINS - 1] = {50, 100, 250, 500, 1000, 2000, 4000, 10000};
        if (::send(fd, data, n, MSG_DONTWAIT) != n) v.send_errors++;
        v.frames++; if (uint32_t(n) > v.largest) v.largest = n;
        int64_t d = stamp ? now(CLOCK_REALTIME) - stamp : -1;
        if (d < 0 || d > 1000000000LL) return;                          // no time stamp, or the clock was set
        v.sum += d; if (d > v.max) v.max = d;
        int b = 0; while (b < BINS - 1 && d > limits[b] * 1000) b++;
        v.hist[b]++;
    }
    static std::string text(const std::string &name, const Values &v) { // the JSON fields
        char b[400];
        snprintf(b, sizeof b, "\"port\":\"%s\",\"error\":\"%s\",\"frames\":%llu,\"old\":%llu,\"send_errors\":%llu,\"largest\":%u,\"avg_us\":%.1f,\"max_us\":%.1f,\"gap_max_us\":%.1f,\"hist\":[",
                 name.c_str(), v.flood ? "stopped: more than 20000 frames in a second, is the cable in a switch?" : v.bad ? ("stopped: receiving failed, errno " + std::to_string(v.bad)).c_str() : "",
                 (unsigned long long)v.frames, (unsigned long long)v.old, (unsigned long long)v.send_errors, v.largest, v.frames ? v.sum / 1000.0 / v.frames : 0.0, v.max / 1000.0, v.gap_max / 1000.0);
        std::string s = b;
        for (int i = 0; i < BINS; i++) s += (i ? "," : "") + std::to_string(v.hist[i]);
        return s + "]";
    }
};
