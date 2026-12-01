# Proxmox Report Appliance

Send a scheduled email report for each Proxmox VE node from a small, unprivileged LXC container. Configure SMTP, recipients, and timing from a terminal menu. The subject and report are in English, with the Proxmox node name in both.

## What you get

- Node version, VM and container inventory, and storage usage.
- Recent backup job results and the newest backup visible for each guest on the checked storage.
- A single **pending package update count** for the host, including Debian packages. No package list and no claim about patches inside guests.
- Daily, weekly, or monthly delivery with a configurable time zone. The default is **Monday at 10:00 Europe/Rome**.
- Configurable SMTP host and port, STARTTLS or implicit TLS, optional username/password authentication, and one or more recipients.
- An email preview, a test-send option, and explicit confirmation before scheduled mail is enabled.

A small service on the Proxmox node reads the data and transfers a summary to the LXC using `pct push`. The LXC sends email; it does not need an API token, a root SSH key for the host, or an inbound port. The report does not apply updates, run backups, or start a restore.

## Quick start

1. Download a **Debian 12 or 13 Standard** container template to the Proxmox node. Use the GUI or `pveam list <storage>` to find its full volume ID after downloading it.
2. Copy `pve-report-appliance.py` to the node. In the **Proxmox node shell**, run:

   ```bash
   python3 /root/pve-report-appliance.py setup-host
   ```

3. Choose `new` to create the container or `existing` for a dedicated, running, unprivileged Debian or Ubuntu LXC. The installer prints the CTID and how to enter it. Replace `CTID` below with the number before running:

   ```bash
   pct enter CTID
   pve-report-appliance
   ```

4. In the **container** menu, use **1** to configure SMTP, **2** to set the schedule, **3** to preview, and **4** to send a test. Once every configured recipient has received the test, choose **5** to enable scheduled mail.

Read the [English deployment guide](docs/DEPLOYMENT.md) for node/container setup, SMTP examples, troubleshooting, and migration from the earlier script. See the [synthetic example report](examples/sample-report.txt).

## Scope and limitations

Run one appliance per node. A scheduled report cannot leave a node that is offline. If the export is missing or stale, the report marks checks as unverified, not healthy. A visible archive is not evidence that it can be restored. An SMTP acceptance is not evidence of inbox delivery. SMTP servers requiring OAuth2 only are not supported.

## Development status

This is an initial implementation. The automated tests use simulated Proxmox and SMTP responses; they do not prove compatibility with every storage backend, mail server, or Proxmox version. Run the tests on Linux with Python 3 and systemd tools:

```bash
python3 test_appliance.py
```

## License

See [LICENSE](LICENSE).
