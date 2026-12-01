# Deployment guide

## 1. Prepare the Proxmox node

You need root access to the node shell, Proxmox VE's `pct`, `pvesh` and systemd, and Python 3.9 or later. For a new container, download a Debian 12 or 13 Standard LXC template first. An existing container must be a dedicated unprivileged Debian or Ubuntu LXC, running on the node being monitored. It needs outbound access to the chosen SMTP server and, if Python or CA certificates have to be installed, to its package repositories.

The appliance associates one local container with one node. Deploy a fresh instance per node. Do not use a preconfigured container as a template, or move it to another node and expect the original exporter to follow it.

## 2. Install

Copy the project script to `/root/pve-report-appliance.py` on the node. If you do not use SSH, paste the file into a text editor from the node's web **Shell**.

```bash
python3 /root/pve-report-appliance.py setup-host
```

- **new:** The installer suggests an available cluster-wide CTID and asks for the template volume, disk storage, disk size, bridge, DHCP or static IPv4, and an optional VLAN. It creates a 1-vCPU, 512-MiB, unprivileged LXC with start-on-boot enabled. The disk size defaults to 8 GiB. You confirm before creation.
- **existing:** Select a dedicated, running container. The installer asks before adding the appliance.
- **backup stores:** Enter comma-separated storage IDs, or press Enter to discover enabled backup-capable storage for this node. Use explicit storage IDs if you only want to inspect a particular datastore. The first export runs during setup; later exports run roughly hourly.

If the dependency setup fails after a new CT was created, fix the container's network or package access, then rerun the installer in **existing** mode with the same CTID. The installer does not destroy a partially created CT.

## 3. Configure and test SMTP

From the node shell, run `pct enter CTID` with the actual container ID. Then run `pve-report-appliance` **inside the container**.

| Setting | Gmail example | Other providers |
| --- | --- | --- |
| Server | `smtp.gmail.com` | Provider's SMTP hostname |
| Transport | `starttls` | `starttls`, implicit `tls`, or `relay` |
| Port | `587` | Common defaults are 587 for STARTTLS, 465 for implicit TLS, and 25 for a trusted local relay |
| Authentication | `password` | Username/password for TLS, or `none` for a provider that allows it |
| Sender | Your Gmail address | An address your provider authorizes |
| Recipient | Your chosen address | One or more comma-separated addresses |

Gmail password authentication generally requires a [Google app password](https://support.google.com/mail/answer/185833) and 2-Step Verification. App passwords may be unavailable on managed or protected accounts. A server that requires OAuth2 is not supported. STARTTLS and implicit TLS validate the SMTP certificate using the container's trust store. For an internal CA, install its public CA certificate in the container's trust store. Use plaintext `relay` only on a trusted network; the appliance does not send SMTP credentials with this mode.

1. Choose **1** and enter server, transport, port, authentication, sender, and recipients.
2. Choose **2** for daily, weekly, or monthly delivery. Enter a 24-hour time and an IANA time zone, such as `Europe/Rome`. Monthly schedules support days 1–28. You can also set the backup freshness threshold and task-history window. The default is 7 days.
3. Choose **3** to preview the report without sending.
4. Choose **4** to send a test email. Check every recipient's inbox, including spam. SMTP acceptance alone does not confirm delivery.
5. Choose **5** and confirm receipt to enable the schedule. Use **7** to check the next run. Option **6** disables delivery, and **8** shows recent mail logs.

Changing SMTP settings or recipient addresses disables the active schedule until you send another test and enable it again.

## 4. Interpret the report

- **Backup jobs** show archived task results, which can include a mixed outcome when one job covers multiple guests. **Latest backup per guest** checks the guest type and VMID and prefers the newest archive whose guest UID matches. An archive with a different UID is excluded. When a UID is missing or could not be read, a type-and-VMID match is marked **IDENTITY UNVERIFIED**. The report marks storages it could not check within the collection time limit as unverified. Backup presence is not a restore test.
- **Pending package updates** counts packages on the Proxmox host using the existing APT indexes. It includes the host's Debian packages, not just Proxmox packages. If APT history cannot establish a recent successful refresh, the report notes that. No guest patch state is collected.
- If the data is absent or older than three hours, the report says it could not verify the node. If the node or CT is down, there is no immediate outbound alert. The systemd timer can catch up after downtime.

## Troubleshooting

| Symptom | Check |
| --- | --- |
| No or stale node data | On the **node**, run `systemctl status pvra-export-CTID.service` and `journalctl -u pvra-export-CTID.service -n 35 --no-pager`, replacing `CTID` with the container ID. Check that the designated CT is running and local. |
| No backup storage found | Check that the datastore is enabled on this node and supports backup content. Rerun setup in **existing** mode and specify the desired storage IDs if needed. |
| SMTP authentication rejected | Verify username, app password if needed, transport, and port. Test again from the menu. Do not paste credentials into an issue. |
| SMTP accepted but nothing arrived | Check spam, mail quarantine, and recipient restrictions before retrying. |
| Wrong next run | In the **container**, choose **7** and review the schedule/time zone in option **2**. |
| Two reports arrive | After the new test succeeds, disable the earlier `pve-report-mail.timer` in the old container before enabling the new timer. |

## Configuration and privacy

The project archive contains source and examples only. SMTP credentials and recipient settings are written inside each container with mode `0600`; they are not shipped with the source. Backups or clones of a configured LXC can contain credentials. Keep them protected, configure each new instance separately, and redact hostnames, recipients, credentials, and infrastructure details from troubleshooting output you intend to share publicly.
