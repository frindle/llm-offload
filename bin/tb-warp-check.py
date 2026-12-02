#!/usr/bin/env python3
"""tb-warp-check -- alert when Cloudflare WARP tunnels a Thunderbolt link address on this Mac.

WARP sends every private range it does not exclude into its tunnel, so a Thunderbolt link whose
subnet is missing from the WARP profile's split-tunnel excludes silently stops working: pings and ssh
over the cable time out while the link itself is up.

Convention: every Thunderbolt link subnet sits inside a block that the home device profile's
split-tunnel excludes list carries. A new link outside those blocks, or a profile edit that drops
one, is what this catches.

Check: every IPv4 address on a Thunderbolt port (networksetup hardware ports "Thunderbolt N" and the
Thunderbolt Bridge) must fall outside every route WARP installs on a utun interface. Read-only; it
changes nothing. On a hit it sends one alert per address a day via notify-operator.py (Pushover when
the Keychain has the tokens, else a desktop notification) and exits 1.

  tb-warp-check.py [--quiet]
"""
import ipaddress
import re
import subprocess
import sys
from pathlib import Path

NOTIFY = Path(__file__).resolve().parent / "notify-operator.py"


def run(cmd):
    return subprocess.run(cmd, capture_output=True, text=True, timeout=20).stdout


def thunderbolt_devices(ports_text):
    devs, port = [], None
    for line in ports_text.splitlines():
        if line.startswith("Hardware Port:"):
            port = line.split(":", 1)[1].strip()
        elif line.startswith("Device:") and port and port.startswith("Thunderbolt"):
            devs.append(line.split(":", 1)[1].strip())
    return devs


def ipv4_addresses(ifconfig_text):
    return [m.group(1) for m in re.finditer(r"^\s*inet (\d+\.\d+\.\d+\.\d+)", ifconfig_text, re.M)]


def parse_destination(dest):
    """netstat -rn destinations: '10.220/14', '10.0.16/20', '192.0.2.134', 'default'."""
    if dest == "default" or not re.match(r"^\d", dest):
        return None
    addr, _, plen = dest.partition("/")
    octets = addr.split(".")
    if len(octets) > 4 or not all(o.isdigit() for o in octets):
        return None
    octets += ["0"] * (4 - len(octets))
    try:
        return ipaddress.ip_network(f"{'.'.join(octets)}/{plen or 32}", strict=False)
    except ValueError:
        return None


def tunnel_routes(netstat_text):
    nets = []
    for line in netstat_text.splitlines():
        cols = line.split()
        if len(cols) >= 4 and any(c.startswith("utun") for c in cols[3:]):
            net = parse_destination(cols[0])
            if net is not None and not net.is_loopback:
                nets.append(net)
    return nets


def tunneled(addresses, routes):
    """[(device, address, covering route)] for each Thunderbolt address a WARP route covers."""
    hits = []
    for dev, addr in addresses:
        ip = ipaddress.ip_address(addr)
        if ip.is_link_local:
            continue
        for net in routes:
            if ip in net and net.prefixlen > 0:
                hits.append((dev, addr, str(net)))
                break
    return hits


def main(argv):
    quiet = "--quiet" in argv
    devs = thunderbolt_devices(run(["/usr/sbin/networksetup", "-listallhardwareports"])) + ["bridge0"]
    addresses = [(d, a) for d in devs for a in ipv4_addresses(run(["/sbin/ifconfig", d]))]
    routes = tunnel_routes(run(["/usr/sbin/netstat", "-rn", "-f", "inet"]))
    hits = tunneled(addresses, routes)
    if not quiet:
        print(f"thunderbolt addresses: {', '.join(f'{d} {a}' for d, a in addresses) or 'none'}")
        print(f"warp tunnel routes: {len(routes)}")
    for dev, addr, net in hits:
        msg = (f"WARP tunnels the Thunderbolt address {addr} on {dev} (inside {net}), so that link is down. "
               f"Add its subnet to the home device profile's split-tunnel excludes.")
        print(msg)
        subprocess.run([sys.executable, str(NOTIFY), "Thunderbolt link tunneled by WARP", msg,
                        "--dedupe-key", f"tb-warp-{addr}", "--dedupe-s", "86400"], timeout=60)
    return 1 if hits else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
