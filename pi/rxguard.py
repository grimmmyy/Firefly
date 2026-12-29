#!/usr/bin/env python3
"""Receiver guard: only phones (and this Pi) may hold connections with the
RX-V671 over the local network.

How: the receiver, and only the receiver, is told that each other device's
address is at the Pi (unicast ARP to its MAC). Its replies to those devices
then arrive here and are dropped. Nothing is sent to any other device and the
router is left alone. Multicast and broadcast still reach the receiver, and so
do the other devices' own packets; they just never get an answer.

rxcap.service records the redirected packets, which shows who has been trying
to talk to the receiver. `systemctl stop rxguard` restores its address table.
"""
import json, logging, os, re, signal, socket, struct, subprocess, sys, threading, time

IFACE = os.environ.get("RXGUARD_IFACE", "eth0")
RX_MAC = bytes.fromhex(os.environ.get("RXGUARD_MAC", "00a0de86516f").replace(":", ""))
NET = "192.168.1."
ROUTER = NET + "1"
PHONE = re.compile(os.environ.get(
    "RXGUARD_PHONES",
    r"iphone|phone|pixel|galaxy|z-?(flip|fold)|-s\d\d(-ultra|-plus|-fe)?(\.|$)|-a\d\d(\.|$)"),
    re.I)
EVERY_S = 10            # how often each blocked address is re-asserted
NAMES_S = 120           # how often names are looked up again
STATE = "/run/rxguard.json"
# phones already recognised, by MAC: a sleeping phone often answers no name lookup
PHONES = "/var/lib/rxguard-phones.json"
log = logging.getLogger("rxguard")


def is_phone(name):
    return bool(name and PHONE.search(name))


def targets(seen, names, own, rx_ip):
    """Addresses to redirect: every device seen that is not allowed."""
    allow = {ROUTER, rx_ip, *own}
    return sorted(ip for ip in seen
                  if ip.startswith(NET) and ip not in allow
                  and not ip.endswith((".0", ".255"))
                  and not is_phone(names.get(ip)))


def arp_frame(dst, src, op, sha, spa, tha, tpa):
    return (dst + src + b"\x08\x06" + struct.pack("!HHBBH", 1, 0x0800, 6, 4, op)
            + sha + socket.inet_aton(spa) + tha + socket.inet_aton(tpa)).ljust(60, b"\0")


def parse_arp(frame):
    """(sender mac, sender ip, target ip) or None."""
    if len(frame) < 42 or frame[12:14] != b"\x08\x06":
        return None
    return (frame[22:28], socket.inet_ntoa(frame[28:32]), socket.inet_ntoa(frame[38:42]))


def run(cmd):
    return subprocess.run(cmd, capture_output=True, text=True, timeout=20).stdout


def lookup(ip):
    """The router's name for ip, else its own mDNS name (some iPhones only
    have that one). A phone-like name wins."""
    found = []
    for cmd in (["getent", "hosts", ip], ["avahi-resolve", "-a", ip]):
        try:
            out = run(cmd).split()
        except (OSError, subprocess.SubprocessError):
            continue
        if len(out) > 1:
            found.append(out[1])
            if is_phone(out[1]):
                return out[1]
    return found[0] if found else ""


def load_phones():
    try:
        with open(PHONES) as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def own_addresses():
    return set(re.findall(r"inet (\d+\.\d+\.\d+\.\d+)", run(["ip", "-4", "addr"])))


# Replies the receiver sends to a redirected address arrive addressed to this
# Pi's MAC but another IP: drop them here so they are never passed on.
def rule(action, own_ip):
    return ["iptables", "-t", "raw", action, "PREROUTING", "-i", IFACE, "-m", "mac",
            "--mac-source", ":".join("%02x" % b for b in RX_MAC),
            "-m", "iprange", "--dst-range", NET + "2-" + NET + "254",
            "!", "-d", own_ip, "-j", "DROP"]


class Guard:
    def __init__(self):
        self.sock = socket.socket(socket.AF_PACKET, socket.SOCK_RAW, socket.htons(0x0806))
        self.sock.bind((IFACE, 0))
        self.sock.settimeout(1)
        self.mac = self.sock.getsockname()[4]
        self.own = own_addresses()
        self.own_ip = next(ip for ip in sorted(self.own) if ip.startswith(NET))
        self.seen = {}          # ip -> real MAC
        self.names = {}
        self.phones = load_phones()     # mac hex -> name
        self.blocked = []
        self.rx_ip = None
        self.stop = False

    def learn(self):
        for line in run(["ip", "-4", "neigh", "show", "dev", IFACE]).splitlines():
            p = line.split()
            if "lladdr" in p and p[-1] != "FAILED":
                mac = bytes.fromhex(p[p.index("lladdr") + 1].replace(":", ""))
                if mac == RX_MAC:
                    self.rx_ip = self.rx_ip or p[0]
                else:
                    self.seen.setdefault(p[0], mac)

    def tell(self, ip, mac):
        """Tell the receiver, and nobody else, that ip is at mac."""
        self.sock.send(arp_frame(RX_MAC, self.mac, 2, mac, ip, RX_MAC, self.rx_ip))

    def name(self, ip):
        mac = self.seen[ip].hex()
        found = lookup(ip)
        if is_phone(found):
            if self.phones.get(mac) != found:
                self.phones[mac] = found
                try:
                    with open(PHONES, "w") as f:
                        json.dump(self.phones, f)
                except OSError:
                    pass
        elif mac in self.phones:
            found = self.phones[mac]
        if found:
            self.names[ip] = found

    def refresh(self):
        self.learn()
        for ip in list(self.seen):
            self.name(ip)
        new = targets(self.seen, self.names, self.own, self.rx_ip) if self.rx_ip else []
        for ip in set(self.blocked) - set(new):
            if ip in self.seen:
                self.tell(ip, self.seen[ip])      # now allowed: put it right
        if new != self.blocked:
            log.info("blocked %d, phones allowed: %s", len(new), ", ".join(sorted(
                f"{self.names[i]} {i}" for i in self.seen if is_phone(self.names.get(i)))))
        self.blocked = new
        try:
            with open(STATE, "w") as f:
                json.dump({"receiver": self.rx_ip, "blocked": {i: self.names.get(i, "") for i in new}}, f)
        except OSError:
            pass

    def keep(self):
        last_names = 0
        while not self.stop:
            try:
                if time.time() - last_names > NAMES_S or not self.rx_ip:
                    self.refresh()
                    last_names = time.time()
                for ip in list(self.blocked):
                    self.tell(ip, self.mac)
                    time.sleep(0.05)
            except Exception as e:
                log.warning("refresh failed: %s", e)
            time.sleep(EVERY_S)

    def listen(self):
        """A broadcast lookup would teach the receiver the real address again:
        answer straight after it."""
        while not self.stop:
            try:
                p = parse_arp(self.sock.recv(128))
            except socket.timeout:
                continue
            if not p:
                continue
            mac, spa, tpa = p
            if mac == self.mac:
                continue
            again = None
            if mac == RX_MAC:
                if spa.startswith(NET):
                    self.rx_ip = spa
                if tpa in self.blocked:
                    again = tpa
            elif spa.startswith(NET):
                new = spa not in self.seen
                self.seen[spa] = mac
                if new:
                    self.name(spa)
                    if self.rx_ip and spa in targets([spa], self.names, self.own, self.rx_ip):
                        self.blocked.append(spa)
                if tpa == self.rx_ip and spa in self.blocked:
                    again = spa
            if again:
                for delay in (0.05, 0.5):
                    threading.Timer(delay, self.tell, (again, self.mac)).start()

    def restore(self):
        if self.rx_ip:
            for _ in range(3):
                for ip in self.blocked:
                    if ip in self.seen:
                        self.tell(ip, self.seen[ip])
                        time.sleep(0.02)


def main():
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    g = Guard()
    while subprocess.run(rule("-D", g.own_ip), capture_output=True).returncode == 0:
        pass
    # the drop rule must be in place before anything is redirected here
    subprocess.run(rule("-I", g.own_ip), check=True)
    signal.signal(signal.SIGTERM, lambda *a: setattr(g, "stop", True))
    signal.signal(signal.SIGINT, lambda *a: setattr(g, "stop", True))
    try:
        g.refresh()
        threading.Thread(target=g.keep, daemon=True).start()
        g.listen()
    finally:
        g.stop = True
        g.restore()
        subprocess.run(rule("-D", g.own_ip), capture_output=True)
        log.info("stopped: receiver address table restored")


if __name__ == "__main__":
    main()
