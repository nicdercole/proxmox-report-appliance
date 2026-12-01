#!/usr/bin/env python3
"""Proxmox Report Appliance. Python 3.9+, standard library only."""
import argparse
import getpass
import ipaddress
import json
import os
from pathlib import Path
import re
import shutil
import smtplib
import socket
import ssl
import subprocess
import sys
import tempfile
import time
import uuid
from datetime import datetime
from email.message import EmailMessage
from zoneinfo import ZoneInfo

STATE = Path("/var/lib/pve-report-appliance")
UNITS = Path("/etc/systemd/system")
PROGRAM = Path("/usr/local/sbin/pve-report-appliance")
HOST_PROGRAM = Path("/usr/local/sbin/pvra-export")
TIMER = "pvra-mail.timer"
SERVICE = "pvra-mail.service"
DAYS = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")
SMTP_PORTS = {"starttls": 587, "tls": 465, "relay": 25}
MAX_AGE = 3 * 3600
PROBE_TIMEOUT = 30
BACKUP_LIST_BUDGET = 180
BACKUP_IDENTITY_BUDGET = 60
BACKUP_TYPES = {"vm": "qemu", "ct": "lxc", "qemu": "qemu", "lxc": "lxc", "openvz": "lxc"}


def cmd(*args, capture=True, timeout=90):
    p = subprocess.run(args, text=True, capture_output=capture, timeout=timeout,
                       env={**os.environ, "LC_ALL": "C"})
    if p.returncode:
        # Keep server replies out of configuration and mail diagnostics.
        detail = (p.stderr or "").strip().splitlines()
        raise RuntimeError(f"{args[0]} failed ({p.returncode})" + (": " + detail[-1][:250] if detail else ""))
    return (p.stdout or "").strip()


def put(path, data, mode=0o600):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as f:
        temp = Path(f.name)
        try:
            os.fchmod(f.fileno(), mode)
            f.write(data.encode("utf-8") if isinstance(data, str) else data)
            f.flush()
            os.fsync(f.fileno())
            temp.replace(path)
        finally:
            temp.unlink(missing_ok=True)


def read(path, default=None):
    if not path.exists():
        return default
    return json.loads(path.read_text(encoding="utf-8"))


def write_json(path, data):
    put(path, json.dumps(data, ensure_ascii=False) + "\n")


def info(label, default=None):
    suffix = f" [{default}]" if default is not None else ""
    return input(label + suffix + ": ").strip() or (default if default is not None else "")


def integer(label, default, low, high):
    while True:
        try:
            n = int(info(label, str(default)))
            if low <= n <= high:
                return n
        except ValueError:
            pass
        print(f"Enter a number from {low} to {high}.")


def choose(label, choices, default):
    while True:
        value = info(label + " (" + "/".join(choices) + ")", default).lower()
        match = {v.lower(): v for v in choices}
        if value in match:
            return match[value]


def yes(label):
    return info(label + " [y/N]").lower() in {"s", "si", "sì", "y", "yes"}


def pve(path, *args, timeout=PROBE_TIMEOUT):
    return json.loads(cmd("pvesh", "get", path, "--output-format", "json", *args, timeout=timeout))


def array(value):
    if not isinstance(value, list) or not all(isinstance(r, dict) for r in value):
        raise ValueError("unexpected data structure")
    return value


def probe(f):
    try:
        return {"ok": True, "data": f()}
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as e:
        print(f"Collection failure: {type(e).__name__}: {e}", file=sys.stderr)
        return {"ok": False}


def node_name():
    return socket.gethostname().split(".")[0]


def valid_id(value):
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", value):
        raise ValueError("Invalid identifier.")
    return value


def package_count():
    text = cmd("apt", "list", "--upgradable", timeout=PROBE_TIMEOUT)
    return sum(bool(re.match(r"^[A-Za-z0-9][A-Za-z0-9+.-]*/\S+\s", line)) for line in text.splitlines())


def backup_rows(node, storage, timeout):
    out = []
    rows = pve(f"/nodes/{node}/storage/{storage}/content", "--content", "backup", timeout=timeout)
    for r in array(rows):
        volid = r.get("volid") or ""
        archive = re.fullmatch(
            rf"{re.escape(storage)}:backup/(?:vzdump-(qemu|lxc|openvz)-(\d+)-.+|(vm|ct)/(\d+)/.+)",
            volid,
        )
        kind = BACKUP_TYPES.get(r.get("subtype")) or BACKUP_TYPES.get(
            (r.get("format") or "").removeprefix("pbs-"))
        vmid = r.get("vmid")
        if archive:
            file_kind = archive[1] or archive[3]
            kind = BACKUP_TYPES[file_kind]
            vmid = vmid or archive[2] or archive[4]
        v = r.get("verification")
        out.append({"id": int(vmid) if vmid else None, "type": kind, "time": r.get("ctime"),
                    "uid": r.get("guest-uid") or None, "volid": volid if archive else "",
                    "verification": v.get("state") if isinstance(v, dict) else None})
    return out


def tasks(node, task, limit):
    rows = array(pve(f"/nodes/{node}/tasks", "--typefilter", task, "--source", "archive",
                     "--limit", str(limit)))
    return [{"time": r.get("endtime") or r.get("starttime"), "status": r.get("status"),
             "id": r.get("id")} for r in rows]


def inventory(node):
    rows = array(pve("/cluster/resources"))
    fields = ("type", "vmid", "name", "status", "storage", "disk", "maxdisk", "template", "uid")
    return [{k: r[k] for k in fields if k in r} for r in rows if r.get("node") == node]


def backup_identity(volid, timeout):
    text = cmd("pvesm", "extractconfig", volid, timeout=timeout)
    for line in text.splitlines():
        if line.startswith("["):
            break
        if line.startswith("meta:"):
            match = re.search(r"(?:^|,)uid=([a-z0-9]{20})(?:,|$)", line[5:].strip())
            return match[1] if match else None
    return None


def verify_backup_identities(backups, guests, now):
    deadline = time.monotonic() + BACKUP_IDENTITY_BUDGET
    candidates = []
    for result in backups.values():
        for row in result.get("data", []):
            volid = row.pop("volid")
            key = row["type"], row["id"]
            ts = row["time"]
            if key in guests and isinstance(ts, (int, float)) and 0 < ts <= now:
                candidates.append((ts, key, volid, row))
    confirmed = set()
    for _, key, volid, row in sorted(candidates, key=lambda item: item[0], reverse=True):
        if key in confirmed:
            continue
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        if not row["uid"] and volid:
            try:
                row["uid"] = backup_identity(volid, min(5, remaining))
            except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as e:
                print(f"Backup identity could not be read: {type(e).__name__}", file=sys.stderr)
        if row["uid"] == guests[key]:
            confirmed.add(key)


def gather_backups(node, stores):
    deadline = time.monotonic() + BACKUP_LIST_BUDGET
    if not stores:
        discovered = probe(lambda: sorted({valid_id(r["storage"]) for r in array(
            pve(f"/nodes/{node}/storage", "--content", "backup", "--enabled", "1")) if r.get("storage")}))
    else:
        discovered = {"ok": True, "data": stores}
    backups = {}
    for storage in discovered.get("data", []):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            backups[storage] = {"ok": False}
        else:
            backups[storage] = probe(lambda: backup_rows(node, storage, min(90, remaining)))
    return discovered["ok"], backups


def gather(node, stores):
    snapshot = {
        "node": node, "time": int(time.time()),
        "inventory": probe(lambda: inventory(node)),
        "version": probe(lambda: pve(f"/nodes/{node}/version")["version"]),
        "packages": probe(package_count),
        "apt": probe(lambda: tasks(node, "aptupdate", 1)),
        "jobs": probe(lambda: tasks(node, "vzdump", 100)),
    }
    discovered, backups = gather_backups(node, stores)
    guests = {(r["type"], int(r["vmid"])): r["uid"] for r in snapshot["inventory"].get("data", [])
              if r.get("type") in {"qemu", "lxc"} and r.get("vmid") and r.get("uid") and not r.get("template")}
    verify_backup_identities(backups, guests, time.time())
    snapshot.update(storage_discovery=discovered, backups=backups)
    return snapshot


def ct_status(ct):
    return cmd("pct", "status", str(ct), timeout=PROBE_TIMEOUT).strip() == "status: running"


def ct_config(ct):
    raw = cmd("pct", "config", str(ct), "--current", "1", timeout=PROBE_TIMEOUT)
    return {k: v.strip() for line in raw.splitlines() if ": " in line
            for k, v in [line.split(": ", 1)]}


def inside(ct, *args, **kwargs):
    return cmd("pct", "exec", str(ct), "--", *args, **kwargs)


def publish(ct):
    host_cfg = read(Path(f"/etc/pvra-export-{ct}.json"))
    node = valid_id(node_name())
    ct_info = ct_config(ct)
    if host_cfg["node"] != node or ct_info.get("hostname") != host_cfg["hostname"] or ct_info.get("unprivileged") != "1":
        raise RuntimeError("The configured container no longer matches this node.")
    if not ct_status(ct):
        raise RuntimeError("Report container is stopped.")
    data = gather(node, host_cfg["stores"])
    with tempfile.TemporaryDirectory() as d:
        local = Path(d) / "snapshot.json"
        write_json(local, data)
        remote = STATE / ("snapshot-" + uuid.uuid4().hex)
        cmd("pct", "push", str(ct), str(local), str(remote), "--perms", "0600", timeout=PROBE_TIMEOUT)
        inside(ct, "/bin/mv", "-f", "--", str(remote), str(STATE / "snapshot.json"), timeout=PROBE_TIMEOUT)
    print(f"Snapshot published for {node} to CT {ct}.")


def install_ct(node):
    if Path("/etc/pve").is_dir():
        raise ValueError("Install the SMTP menu inside the container, not on the Proxmox node.")
    valid_id(node)
    current = read(STATE / "node.json")
    if current and current["node"] != node and read(STATE / "smtp.json"):
        raise ValueError("This container is already configured for another node. Create a fresh CT without cloning credentials.")
    put(PROGRAM, Path(__file__).read_bytes(), 0o755)
    write_json(STATE / "node.json", {"node": node})
    put(UNITS / SERVICE, "[Unit]\nDescription=Proxmox email report\n"
        "Wants=network-online.target\nAfter=network-online.target\n\n"
        "[Service]\nType=oneshot\nUMask=0077\nTimeoutStartSec=5min\n"
        f"ExecStart={PROGRAM} send\n", 0o644)
    if not (UNITS / TIMER).exists():
        save_timer("Mon *-*-* 10:00:00 Europe/Rome")
    else:
        cmd("systemctl", "daemon-reload")


def disk_size(value):
    if re.fullmatch(r"\d+", value) and 4 <= int(value) <= 64:
        return value
    raise ValueError("Disk: enter a size from 4 to 64 GiB.")


def new_ct(ct, node):
    print("Download a Debian 12 or 13 Standard template to the node first.")
    template = info("Template volume (e.g. local:vztmpl/debian-13-standard_..._amd64.tar.zst)")
    if not re.fullmatch(r"[A-Za-z0-9_.-]+:vztmpl/debian-(?:12|13)[A-Za-z0-9_.-]*\.tar\.(?:zst|gz|xz)", template):
        raise ValueError("Select a valid Debian 12/13 volume from pveam list <storage>.")
    storage = valid_id(info("Container disk storage", "local-lvm"))
    size = disk_size(info("Disk size in GiB", "8"))
    bridge = valid_id(info("Bridge", "vmbr0"))
    address = info("IPv4 address in CIDR notation or dhcp", "dhcp")
    net = f"name=eth0,bridge={bridge},ip={address}"
    if address != "dhcp":
        ipaddress.IPv4Interface(address)
        gateway = str(ipaddress.IPv4Address(info("IPv4 gateway")))
        net += f",gw={gateway}"
    vlan = info("VLAN ID (Enter for none)")
    if vlan:
        if not vlan.isdigit() or not 1 <= int(vlan) <= 4094:
            raise ValueError("Invalid VLAN.")
        net += f",tag={int(vlan)}"
    if not yes(f"Create unprivileged CT {ct} on {node}, using {storage} ({size} GiB)?"):
        return False
    cmd("pct", "create", str(ct), template, "--hostname", f"pve-reporter-{ct}",
        "--unprivileged", "1", "--cores", "1", "--memory", "512", "--rootfs", f"{storage}:{size}",
        "--net0", net, "--onboot", "1", capture=False, timeout=240)
    cmd("pct", "start", str(ct), capture=False, timeout=120)
    return True


def setup_host():
    if not Path("/etc/pve").is_dir() or not shutil.which("pct"):
        raise ValueError("Run setup-host from the Proxmox node shell.")
    node = valid_id(node_name())
    mode = choose("Installation mode", ("new", "existing"), "new")
    default_ct = int(pve("/cluster/nextid")) if mode == "new" else 109
    ct = integer("Container ID", default_ct, 100, 999999999)
    if mode == "new" and not new_ct(ct, node):
        return
    config = ct_config(ct)
    if config.get("ostype") not in {"debian", "ubuntu"} or config.get("unprivileged") != "1":
        raise ValueError("Use a dedicated unprivileged Debian or Ubuntu container.")
    hostname = valid_id(config["hostname"])
    if mode == "existing" and not yes(f"Install the appliance in dedicated CT {ct} ({hostname})?"):
        return
    if not ct_status(ct):
        raise ValueError("Start the container and rerun setup-host in existing mode.")
    stores = [valid_id(s.strip()) for s in info(
        "Backup storages, comma-separated (Enter to auto-detect)").split(",") if s.strip()]
    try:
        inside(ct, "/bin/sh", "-c", "command -v python3 >/dev/null && test -s /etc/ssl/certs/ca-certificates.crt")
    except RuntimeError:
        inside(ct, "/bin/sh", "-c", "apt-get update && DEBIAN_FRONTEND=noninteractive apt-get install -y python3 ca-certificates",
               timeout=300, capture=False)
    payload = Path(__file__).read_bytes()
    put(HOST_PROGRAM, payload, 0o755)
    cmd("pct", "push", str(ct), str(HOST_PROGRAM), "/root/pvra-installer.py", "--perms", "0600")
    inside(ct, "/usr/bin/python3", "/root/pvra-installer.py", "install-ct", node, capture=False)
    inside(ct, "/bin/rm", "-f", "/root/pvra-installer.py")
    write_json(Path(f"/etc/pvra-export-{ct}.json"), {"node": node, "hostname": hostname, "stores": list(dict.fromkeys(stores))})
    unit = f"pvra-export-{ct}"
    put(UNITS/f"{unit}.service", "[Unit]\nDescription=Export Proxmox report data to LXC\nAfter=pve-guests.service\n"
        "[Service]\nType=oneshot\nUMask=0077\nTimeoutStartSec=12min\n"
        f"ExecStart={HOST_PROGRAM} publish {ct}\n", 0o644)
    put(UNITS/f"{unit}.timer", "[Unit]\nDescription=Refresh Proxmox report data\n"
        "[Timer]\nOnCalendar=hourly\nPersistent=true\nOnBootSec=2min\n"
        "[Install]\nWantedBy=timers.target\n", 0o644)
    cmd("systemctl", "daemon-reload")
    cmd("systemctl", "start", unit + ".service", timeout=750)
    cmd("systemctl", "enable", "--now", unit + ".timer")
    print(f"Collection enabled. Enter the container with: pct enter {ct}\nThen run: pve-report-appliance")
    if hostname == "pve-monitor":
        print("The legacy pve-report-mail.timer was not changed. Disable it if you switch to this appliance.")


def stamp(ts, timezone):
    if not isinstance(ts, (float, int)) or ts <= 0:
        return "unknown time"
    return datetime.fromtimestamp(ts, timezone).strftime("%Y-%m-%d %H:%M %Z")


def render(data, node, tz="Europe/Rome", now=None, days=7):
    now = time.time() if now is None else now
    zone = ZoneInfo(tz)
    lines = [f"{node} | Proxmox Report | {stamp(now, zone)}"]
    if not data or data.get("node") != node or not 0 <= now-data.get("time", 0) <= MAX_AGE:
        return "\n".join(lines + [
            "WARNING: Node data is missing, for a different node, or more than 3 hours old.",
            "Health, backups and package updates could not be verified.", ""])
    lines.append(f"Node data collected at: {stamp(data['time'], zone)}")

    def get(key):
        value = data.get(key, {})
        return value.get("data") if value.get("ok") else None

    v = get("version")
    lines.append(f"Proxmox VE: {v if v else 'NOT VERIFIED'}")
    if v and re.match(r"^[1-8]\.", str(v)):
        lines.append("WARNING: This major Proxmox VE version is out of support.")

    lines.append("\nInventory and storage")
    inv = get("inventory")
    guests = {}
    if inv is None or not inv:
        lines.append("Inventory NOT VERIFIED.")
    for r in inv or []:
        kind = r.get("type")
        status = r.get("status", "unknown")
        if kind in {"qemu", "lxc"} and r.get("vmid") and not r.get("template"):
            guests[kind, int(r["vmid"])] = r
            lines.append(f"- {kind.upper()} {r['vmid']} {r.get('name', '')}: {status}")
        elif kind == "storage":
            ratio = f" ({100*r['disk']/r['maxdisk']:.0f}% used)" if r.get("maxdisk") and r.get("disk") is not None else ""
            lines.append(f"- Storage {r.get('storage', 'unknown')}: {status}{ratio}")
        elif kind == "node":
            lines.append(f"- Node {node}: {status}")

    cutoff = now - days * 86400
    lines.append(f"\nArchived backup jobs completed in the last {days} days")
    jobs = get("jobs")
    if jobs is None:
        lines.append("Job history NOT VERIFIED.")
    else:
        recent = [j for j in jobs if isinstance(j["time"], (int, float)) and cutoff <= j["time"] <= now]
        if not recent:
            lines.append("No archived jobs found for this period.")
        for j in recent:
            guest = f" (guest {j['id']})" if j.get("id") else ""
            lines.append(f"- {stamp(j['time'], zone)}: {j.get('status') or 'unknown result'}{guest}")
        if len(jobs) >= 100:
            lines.append("History capped at 100 jobs; older jobs may be missing.")

    lines.append(f"\nLatest backup per guest ({days}-day threshold)")
    stores = data.get("backups", {})
    readable = {k: v["data"] for k, v in stores.items() if v.get("ok")}
    failed = sorted(set(stores) - set(readable))
    if not data.get("storage_discovery") or not readable:
        lines.append("Backup copies NOT VERIFIED: no readable backup storage.")
    if failed:
        lines.append("Storage(s) NOT VERIFIED: " + ", ".join(failed))
    if readable:
        lines.append("Checked storage(s): " + ", ".join(sorted(readable)))
        by_guest = {}
        unidentified = False
        for storage, records in readable.items():
            for record in records:
                if record.get("id") is None or record.get("type") not in {"qemu", "lxc"}:
                    unidentified = True
                else:
                    key = record["type"], record["id"]
                    by_guest.setdefault(key, []).append((storage, record))
        for (kind, vmid), guest in sorted(guests.items(), key=lambda item: item[0][1]):
            uid = guest.get("uid")
            copies = [(s, r) for s, r in by_guest.get((kind, vmid), [])
                      if not (uid and r.get("uid") and r["uid"] != uid)]
            known = [(s, r) for s, r in copies if isinstance(r["time"], (int, float)) and 0 < r["time"] <= now]
            verified = [(s, r) for s, r in known if uid and r.get("uid") == uid]
            if known:
                s, r = max(verified or known, key=lambda a: a[1]["time"])
                pbsv = f", PBS verification: {r['verification']}" if r.get("verification") else ""
                desc = f"{stamp(r['time'], zone)} on {s}{pbsv}"
                if not verified:
                    desc += " | IDENTITY UNVERIFIED (type and VMID only)"
                if r["time"] < cutoff:
                    desc += " | OUTDATED"
            elif copies:
                desc = "BACKUP DATE UNKNOWN"
                if not uid or not any(r.get("uid") == uid for _, r in copies):
                    desc += " | IDENTITY UNVERIFIED (type and VMID only)"
            elif unidentified:
                desc = "NO MATCHED BACKUP ON CHECKED STORAGE; some copies lack a guest type or ID"
            else:
                desc = "NO BACKUP FOUND ON CHECKED STORAGE"
            lines.append(f"- {vmid} {guest.get('name', '')}: {desc}")
    lines.append("A listed backup does not confirm that it can be restored.")

    lines.append("\nNode updates (based on local APT indexes)")
    apt = get("apt")
    if apt:
        time_, status = apt[0].get("time"), apt[0].get("status")
        lines.append(f"Last recorded APT refresh: {stamp(time_, zone)}, {status or 'unknown result'}.")
        if not time_ or not 0 <= now-time_ <= 2*86400 or status != "OK":
            lines.append("APT index freshness is not confirmed.")
    else:
        lines.append("APT index freshness could not be verified from the task history.")
    count = get("packages")
    lines.append(f"Pending package updates: {count if count is not None else 'NOT VERIFIED'}")
    lines.append("Updates inside VMs and containers: NOT CHECKED.")
    return "\n".join(lines) + "\n"


def require_ct():
    if Path("/etc/pve").is_dir():
        raise ValueError("Open the menu inside the container, not in the node shell.")
    node = read(STATE/"node.json")
    if not node:
        raise ValueError("Appliance not installed. Run setup-host on the node first.")
    return valid_id(node["node"])


def addr(value):
    if not re.fullmatch(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*", value):
        raise ValueError(f"Invalid email address: {value}")
    return value


def smtp_host(value):
    try:
        return str(ipaddress.ip_address(value))
    except ValueError:
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9.-]*", value):
            raise ValueError("Invalid SMTP hostname or IP address.")
        return value


def smtp_menu():
    old = read(STATE/"smtp.json", {})
    host = smtp_host(info("SMTP server (Gmail: smtp.gmail.com)", old.get("host")))
    mode = choose("Transport", tuple(SMTP_PORTS), old.get("mode", "starttls"))
    port = integer("Port", old["port"] if old.get("mode") == mode else SMTP_PORTS[mode], 1, 65535)
    auth = "none" if mode == "relay" else choose("Authentication", ("password", "none"), old.get("auth", "password"))
    if mode == "relay" and not yes("Plaintext, unauthenticated relay: use only on a trusted network. Continue?"):
        return
    sender = addr(info("Sender address", old.get("sender")))
    recipients = list(dict.fromkeys(addr(x.strip()) for x in
                      info("Recipient addresses, comma-separated", ",".join(old.get("recipients", []))).split(",") if x.strip()))
    if not recipients:
        raise ValueError("Enter at least one recipient.")
    user = info("SMTP username", old.get("user") or sender) if auth == "password" else ""
    if auth == "password":
        password = getpass.getpass("SMTP password or app password (Enter to keep it if settings are unchanged): ")
        if not password and (host, mode, port, user) == (old.get("host"), old.get("mode"), old.get("port"), old.get("user")):
            password = old.get("password", "")
        if host.lower() == "smtp.gmail.com":
            password = "".join(password.split())
        if not password:
            raise ValueError("An SMTP password is required.")
    else:
        password = ""
    if is_enabled() or active():
        cmd("systemctl", "disable", "--now", TIMER)
    write_json(STATE/"smtp.json", dict(host=host, mode=mode, port=port, auth=auth, sender=sender,
               recipients=recipients, user=user, password=password))
    (STATE/"last-test.json").unlink(missing_ok=True)
    print("SMTP settings saved. Send a test before enabling the timer.")


def send_email(settings, subject, body, smtp=smtplib.SMTP, smtp_ssl=smtplib.SMTP_SSL):
    mode = settings["mode"]
    if mode not in SMTP_PORTS or (mode == "relay" and settings["auth"] != "none"):
        raise ValueError("Impostazioni SMTP non sicure o non valide.")
    cert = ssl.create_default_context()
    net = (settings["host"], settings["port"])
    client = smtp_ssl(*net, timeout=30, context=cert) if mode == "tls" else smtp(*net, timeout=30)
    msg = EmailMessage()
    msg["From"] = settings["sender"]
    msg["To"] = ", ".join(settings["recipients"])
    msg["Subject"] = subject
    msg.set_content(body)
    try:
        client.ehlo_or_helo_if_needed()
        if mode == "starttls":
            client.starttls(context=cert)
            client.ehlo()
        if settings["auth"] == "password":
            client.login(settings["user"], settings["password"])
        rejected = client.send_message(msg, from_addr=settings["sender"], to_addrs=settings["recipients"])
        if rejected:
            raise RuntimeError(f"SMTP accepted some recipients but rejected {len(rejected)}. Check the inboxes before retrying.")
    finally:
        try:
            client.quit()
        except (smtplib.SMTPException, OSError):
            client.close()


def config_settings():
    settings = read(STATE/"schedule.json", {})
    return settings.get("timezone", "Europe/Rome"), settings.get("days", 7)


def do_preview(node):
    tz, days = config_settings()
    return render(read(STATE/"snapshot.json"), node, tz, days=days)


def do_send(node, test=False):
    path = STATE/"smtp.json"
    if not path.exists() or path.stat().st_mode & 0o077:
        raise ValueError("Configure SMTP in the menu; the credentials file must have mode 0600.")
    try:
        mail = read(path)
        send_email(mail, ("[TEST] " if test else "") + f"[{node}] Proxmox Report", do_preview(node))
    except smtplib.SMTPResponseException as e:
        raise RuntimeError(f"The SMTP server returned code {e.smtp_code}.") from None
    except (smtplib.SMTPException, OSError) as e:
        raise RuntimeError(f"SMTP delivery is unconfirmed ({type(e).__name__}). Check the inbox before retrying.") from None
    if test:
        write_json(STATE/"last-test.json", {"time": int(time.time())})
    print("The SMTP server accepted the report. Check the recipient inbox.")


def is_enabled():
    return subprocess.run(["systemctl", "is-enabled", "--quiet", TIMER]).returncode == 0


def active():
    return subprocess.run(["systemctl", "is-active", "--quiet", TIMER]).returncode == 0


def save_timer(calendar):
    cmd("systemd-analyze", "calendar", calendar)
    put(UNITS/TIMER,
        "[Unit]\nDescription=Scheduled Proxmox email report\n"
        f"[Timer]\nOnCalendar={calendar}\nPersistent=true\nAccuracySec=1s\n"
        "[Install]\nWantedBy=timers.target\n", 0o644)
    cmd("systemctl", "daemon-reload")


def calendar_for(freq, tz, hour, day=None):
    if not re.fullmatch(r"[A-Za-z0-9_+/-]+", tz):
        raise ValueError("Enter an IANA time zone, e.g. Europe/Rome.")
    ZoneInfo(tz)
    if freq == "daily":
        prefix = "*-*-*"
    elif freq == "weekly" and day in DAYS:
        prefix = day + " *-*-*"
    elif freq == "monthly" and isinstance(day, int) and 1 <= day <= 28:
        prefix = f"*-*-{day:02d}"
    else:
        raise ValueError("Invalid frequency or day.")
    if not re.fullmatch(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]", hour):
        raise ValueError("Enter a 24-hour time as HH:MM.")
    return f"{prefix} {hour}:00 {tz}"


def schedule_menu():
    old = read(STATE/"schedule.json", {})
    freq = choose("Frequency", ("daily", "weekly", "monthly"), {"giornaliero": "daily", "settimanale": "weekly", "mensile": "monthly"}.get(
        old.get("frequency"), old.get("frequency", "weekly")))
    tz = info("IANA time zone", old.get("timezone", "Europe/Rome"))
    hour = info("Time (HH:MM)", old.get("hour", "10:00"))
    day = None
    if freq == "weekly":
        print("Mon Monday, Tue Tuesday, Wed Wednesday, Thu Thursday, Fri Friday, Sat Saturday, Sun Sunday")
        day = choose("Day of week", DAYS, old["day"] if old.get("day") in DAYS else "Mon")
    elif freq == "monthly":
        day = integer("Day of month", old["day"] if isinstance(old.get("day"), int) else 1, 1, 28)
    days = integer("Backup age threshold and job history window (days)", old.get("days", 7), 1, 365)
    calendar = calendar_for(freq, tz, hour, day)
    was_running = active()
    save_timer(calendar)
    write_json(STATE/"schedule.json", dict(timezone=tz, hour=hour, frequency=freq, day=day, days=days))
    if was_running:
        cmd("systemctl", "restart", TIMER)
    print("Schedule saved: " + calendar)


def show_state():
    s = read(STATE/"smtp.json", {})
    print(f"SMTP: {s['host']}:{s['port']} ({s['mode']}) → {', '.join(s['recipients'])}" if s else "SMTP not configured.")
    print(cmd("systemctl", "list-timers", "--all", TIMER, "--no-pager"))


def menu(node):
    while True:
        print(f"\nProxmox Report Appliance | {node}\n"
              "1  Configure SMTP and addresses\n"
              "2  Configure frequency, day, time and time zone\n"
              "3  Preview (no email sent)\n"
              "4  Send test email\n"
              "5  Enable scheduled email\n"
              "6  Disable scheduled email\n"
              "7  Show status and next report\n"
              "8  Show recent mail logs\n"
              "0  Exit")
        selection = info("Choice")
        try:
            if selection == "0":
                return
            if selection == "1":
                smtp_menu()
            elif selection == "2":
                schedule_menu()
            elif selection == "3":
                print(do_preview(node), end="")
            elif selection == "4":
                settings = read(STATE/"smtp.json", {})
                if settings and yes("Send a test email to " + ", ".join(settings["recipients"])):
                    do_send(node, test=True)
                elif not settings:
                    print("Configure SMTP first.")
            elif selection == "5":
                if not read(STATE/"last-test.json"):
                    print("Send a test email first.")
                elif yes("Did every configured recipient receive the test?"):
                    cmd("systemctl", "enable", "--now", TIMER)
                    show_state()
            elif selection == "6":
                cmd("systemctl", "disable", "--now", TIMER)
                print("Scheduled email disabled.")
            elif selection == "7":
                show_state()
            elif selection == "8":
                print(cmd("journalctl", "--unit", SERVICE, "--lines", "35", "--no-pager"))
        except (OSError, RuntimeError, ValueError, KeyError, subprocess.SubprocessError) as e:
            print(f"Operation failed: {e}")


def main():
    parser = argparse.ArgumentParser(description="Proxmox Report Appliance")
    parser.add_argument("action", choices=["setup-host", "install-ct", "publish", "menu", "preview", "send"],
                        nargs="?", default="menu")
    parser.add_argument("argument", nargs="?")
    args = parser.parse_args()
    if os.geteuid() != 0:
        sys.exit("Run as root in the appropriate console.")
    try:
        if args.action == "setup-host":
            setup_host()
        elif args.action == "install-ct":
            install_ct(valid_id(args.argument or ""))
        elif args.action == "publish":
            ct = int(args.argument or "")
            if not 100 <= ct <= 999999999:
                raise ValueError("Invalid container ID.")
            publish(ct)
        else:
            node = require_ct()
            if args.action == "send":
                do_send(node)
            elif args.action == "preview":
                print(do_preview(node), end="")
            else:
                menu(node)
    except (KeyboardInterrupt, EOFError):
        sys.exit("\nOperation cancelled.")
    except (OSError, RuntimeError, ValueError, KeyError, subprocess.SubprocessError) as e:
        sys.exit(f"Operation failed: {e}")


if __name__ == "__main__":
    main()
