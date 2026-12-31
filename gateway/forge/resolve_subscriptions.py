"""Refresh only the existing Go endpoint, ChatGPT, and its OAuth endpoint."""
import ipaddress
from pathlib import Path
import socket
import subprocess

HOSTS = ("opencode.ai", "chatgpt.com", "auth.openai.com")
UNIT = "forge-litellm.service"


def resolve(lookup):
    targets = {"127.0.0.1/32"}
    hosts = ["127.0.0.1 localhost", "::1 localhost"]
    for host in HOSTS:
        addresses = {ipaddress.ip_address(row[4][0]) for row in
                     lookup(host, 443, type=socket.SOCK_STREAM)}
        if not addresses or len(addresses) > 32 or not all(
                a.is_global and not a.is_multicast for a in addresses):
            raise ValueError("unexpected provider DNS result")
        targets.update(f"{a}/{a.max_prefixlen}" for a in addresses)
        hosts.extend(f"{a} {host}" for a in sorted(map(str, addresses)))
    return targets, "\n".join(hosts) + "\n"


def apply():
    targets, hosts = resolve(socket.getaddrinfo)
    subprocess.run(["systemctl", "--runtime", "set-property", UNIT, "IPAddressAllow=",
                    *["IPAddressAllow=" + a for a in sorted(targets)]], check=True)
    def values(key):
        return set(subprocess.check_output(["systemctl", "show", UNIT, "-p", key,
                                           "--value"], text=True).split())
    if values("IPAddressAllow") != targets or values("IPAddressDeny") != {"0.0.0.0/0", "::/0"}:
        raise SystemExit("Egress policy mismatch")
    path = Path("/run/forge-go-resolve/hosts")
    path.write_text(hosts)
    path.chmod(0o644)


if __name__ == "__main__":
    apply()
