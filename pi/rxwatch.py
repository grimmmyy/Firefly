#!/usr/bin/env python3
"""rxwatch: detailed RX-V671 health log, separate from the bridge.

Writes /var/lib/rxwatch/YYYY-MM-DD.jsonl:
  minute  one line a minute: reply time, power, input, volume, traffic counts
  hidden  connections to the receiver from devices this Pi can't see
  boot    the receiver restarted (its connection counter went back)
  ticks   its internal clock lost time (the network software stalled)
  put     a command the Pi sent it
  freeze / release  within ~20 s, with every port's state and a packet capture

How "hidden" works: the first sequence number in each SYN-ACK grows by the
receiver's uptime in half-seconds for every connection it accepts or opens.
A step of k times that means k-1 connections we didn't make.
"""
import glob, json, os, re, shutil, socket, subprocess, threading, time

MAC = os.environ.get("RXWATCH_MAC", "00:a0:de:86:51:6f")
IP_FILE = "/var/lib/spotcast-user/receiver_ip"
DIR = "/var/lib/rxwatch"
RING = "/var/log/rxcap/rx.pcap*"
EVERY_S, QUIET_S = 20, 30          # probe interval; pause after a command
KEEP_DAYS, KEEP_CAPS = 60, 30

lock = threading.Lock()
tx = {}                             # packet counts for the current minute
last_put = [0.0]


def rx_ip():
    try:
        return open(IP_FILE).read().strip()
    except OSError:
        return "192.168.1.8"


def write(kind, t=None, **kw):
    t = t or time.time()
    row = {"t": round(t, 3), "when": time.strftime("%m-%d %H:%M:%S", time.localtime(t)),
           "kind": kind, **kw}
    with lock, open(time.strftime(f"{DIR}/%Y-%m-%d.jsonl", time.localtime(t)), "a") as f:
        f.write(json.dumps(row) + "\n")


class Counter:
    """Turns SYN-ACK sequence numbers into uptime, hidden connections and stalls."""

    def __init__(self):
        self.prev = None            # (time, isn)
        self.ticks = None           # (time, half-seconds of uptime)

    def feed(self, t, isn):
        """-> list of (kind, fields)"""
        p, self.prev = self.prev, (t, isn)
        if p is None or p[1] == isn:
            return []
        d = (isn - p[1]) % 2 ** 32
        if d > 2 ** 31:
            self.ticks = None
            return [("boot", {})]
        if self.ticks is None:
            self.ticks = (t, d)
            return [("uptime", {"up_s": round(d / 2)})]
        want = self.ticks[1] + 2 * (t - self.ticks[0])
        k = max(1, round(d / want))
        got = d / k
        if abs(got - want) > max(20, want * .25 / k):
            self.ticks = (t, d)
            return [("resync", {"step": d, "expected": round(want)})]
        out = []
        if k > 1:
            out.append(("hidden", {"n": k - 1, "since_s": round(t - p[0], 1)}))
        if want - got > 20:
            out.append(("ticks", {"lost_s": round((want - got) / 2, 1)}))
        self.ticks = (t, got)
        return out

    def up_s(self):
        return round(self.ticks[1] / 2 + time.time() - self.ticks[0]) if self.ticks else None


counter = Counter()


def sniff():
    while True:
        p = subprocess.Popen(["tcpdump", "-i", "eth0", "-l", "-nn", "-tt", "-A", "-s", "400",
                              f"ether host {MAC} and not port 8090"],
                             stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True,
                             errors="replace")
        t = time.time()
        for line in p.stdout:
            m = re.match(r"(\d+\.\d+) (?:IP|ARP)", line)
            if m:
                t = float(m.group(1))
                ip = rx_ip() if "ip" not in tx else tx["ip"]
                key = ("arp" if " ARP" in line else
                       "from_rx" if f"IP {ip}." in line else "to_rx")
                if ".1900:" in line:
                    key += "_ssdp"
                tx[key] = tx.get(key, 0) + 1
                s = re.search(r"IP (\S+)\.\d+ > .*Flags \[S\.\], seq (\d+)", line)
                if s and s.group(1) == ip:
                    for kind, kw in counter.feed(t, int(s.group(2))):
                        write(kind, t, **kw)
            elif 'cmd="PUT"' in line:
                last_put[0] = time.time()
                write("put", t, body=line[line.find("<YAMAHA"):].strip()[:200])
        p.wait()
        time.sleep(5)


BODY = ('<YAMAHA_AV cmd="GET"><Main_Zone><Basic_Status>GetParam'
        '</Basic_Status></Main_Zone></YAMAHA_AV>')


def ask(ip, port, data, timeout=6):
    """-> (result, ms, reply). result: ok, empty (closed without a word), or error."""
    t = time.monotonic()
    try:
        with socket.create_connection((ip, port), timeout) as s:
            s.sendall(data)
            buf = b""
            while len(buf) < 20000:
                d = s.recv(4096)
                if not d:
                    break
                buf += d
                if port == 50000 or b"</YAMAHA_AV>" in buf:
                    break
        r = "ok" if buf else "empty"
    except OSError as e:
        r, buf = type(e).__name__, b""
    return r, round((time.monotonic() - t) * 1000), buf.decode("utf-8", "replace")


def status(ip):
    r, ms, x = ask(ip, 80, (f"POST /YamahaRemoteControl/ctrl HTTP/1.1\r\nHost: {ip}\r\n"
                            f"Content-Type: text/xml\r\nContent-Length: {len(BODY)}\r\n"
                            f"Connection: close\r\n\r\n{BODY}").encode())

    def g(p):
        m = re.search(p, x)
        return m.group(1) if m else None
    v = g(r"<Lvl><Val>(-?\d+)")
    return {"r": r, "ms": ms, "power": g(r"<Power>(\w+)"), "input": g(r"<Input_Sel>([^<]+)"),
            "db": int(v) / 10 if v else None}


def deep(ip):
    """Which of the receiver's services still answer."""
    out = {}
    for port, data in ((80, f"GET / HTTP/1.0\r\nHost: {ip}\r\n\r\n"),
                       (49154, f"GET /MediaRenderer/desc.xml HTTP/1.0\r\nHost: {ip}\r\n\r\n"),
                       (50000, "@SYS:PWR=?\r\n")):
        out[str(port)] = ask(ip, port, data.encode())[0]
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.settimeout(3)
    try:
        s.sendto(b"M-SEARCH * HTTP/1.1\r\nHOST: 239.255.255.250:1900\r\nMAN: \"ssdp:discover\""
                 b"\r\nMX: 1\r\nST: upnp:rootdevice\r\n\r\n", (ip, 1900))
        s.recvfrom(2048)
        out["ssdp"] = "ok"
    except OSError as e:
        out["ssdp"] = type(e).__name__
    finally:
        s.close()
    out["ping"] = subprocess.run(["ping", "-c1", "-W2", ip],
                                 stdout=subprocess.DEVNULL).returncode == 0
    return out


def save_capture(kind, t):
    """Two minutes later, keep the raw traffic from around the moment."""
    time.sleep(120)
    d = f"{DIR}/{time.strftime('%Y%m%d-%H%M%S', time.localtime(t))}-{kind}"
    os.makedirs(d, exist_ok=True)
    for p in glob.glob(RING):
        if os.path.getmtime(p) > t - 1200:
            shutil.copy2(p, d)
    for old in sorted(x for x in glob.glob(f"{DIR}/*-*/") if os.path.isdir(x))[:-KEEP_CAPS]:
        shutil.rmtree(old, ignore_errors=True)


def main():
    os.makedirs(DIR, exist_ok=True)
    threading.Thread(target=sniff, daemon=True).start()
    time.sleep(2)
    frozen, last_ok, minute, rows, last_deep = None, None, 0, [], 0
    write("start", ip=rx_ip())
    while True:
        ip = rx_ip()
        if time.time() - last_put[0] >= QUIET_S:
            st = status(ip)
            now = time.time()
            rows.append(st)
            bad = st["r"] != "ok"
            if bad:                                   # a single lost reply isn't a freeze
                time.sleep(3)
                bad = status(ip)["r"] != "ok"
            if frozen is None or bad != frozen:
                kind = "freeze" if bad else "release"
                write(kind if frozen is not None else "initial", now, frozen=bad,
                      last_ok=last_ok, status=st, up_s=counter.up_s(), services=deep(ip))
                last_deep = now
                if frozen is not None:
                    threading.Thread(target=save_capture, args=(kind, now), daemon=True).start()
                frozen = bad
            elif frozen and now - last_deep > 1800:
                last_deep = now
                write("still-frozen", now, services=deep(ip))
            if not bad:
                last_ok = {"t": round(now), **st}
        if time.time() // 60 != minute:
            minute = time.time() // 60
            counts = dict(tx)
            tx.clear()
            if rows:
                write("minute", probes=len(rows), fail=sum(x["r"] != "ok" for x in rows),
                      max_ms=max(x["ms"] for x in rows), up_s=counter.up_s(),
                      **{k: rows[-1][k] for k in ("r", "power", "input", "db")}, pkts=counts)
            rows = []
            for old in sorted(glob.glob(f"{DIR}/*.jsonl"))[:-KEEP_DAYS]:
                os.remove(old)
        time.sleep(EVERY_S)


if __name__ == "__main__":
    main()
