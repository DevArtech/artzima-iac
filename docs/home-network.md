# Home network (since 2026-12-01)

On 2026-12-01 the home network changed. An **ASUS RT-BE59** is now the home router. The Xfinity gateway is
only a modem. The Firewalla is still the **lab** router, now a client of the ASUS.

Real addresses are private. This public copy uses documentation addresses: `198.51.100.x` is the home
network, `192.0.2.x` is the lab. The private copy (`make private-prepare`, then
`.private/runtime/docs/home-network.md`) has the real ones. Never write MAC addresses, the Wi-Fi password
or public IPs in this repo.

## Topology

```mermaid
flowchart LR
  net(("Internet")) --- xb["Xfinity XB8<br/>BRIDGE mode: modem only, its Wi-Fi off"]
  xb -- "gateway LAN port to ASUS WAN port" --> asus["ASUS RT-BE59 (home router)<br/>198.51.100.1: DHCP + Wi-Fi"]
  asus --- home["Home devices<br/>phones, TV, workstation"]
  asus --- spark["DGX Spark (cable, reserved)<br/>Wi-Fi = backup"]
  asus --- bambu["Bambu printer (reserved)"]
  asus -- "ASUS LAN port to Firewalla WAN port" --> fw["Firewalla Purple SE (lab router)<br/>WAN 198.51.100.112 (reserved)<br/>LAN 192.0.2.1"]
  fw --- lab["Lab switch: hosts, nodes, pbs, NAS"]
```

## Fixed addresses

| What | Address | Set where |
|---|---|---|
| ASUS (home router, DHCP, Wi-Fi) | `198.51.100.1` (home subnet `198.51.100.0/24`) | the ASUS itself |
| Firewalla WAN (the door and the WireGuard endpoint) | `198.51.100.112` | reserved in the ASUS |
| DGX Spark, cable port | reserved, DHCP on the Spark | reserved in the ASUS |
| Bambu printer | reserved | reserved in the ASUS |
| Firewalla LAN (the lab gateway) | `192.0.2.1` | the Firewalla |
| Lab hosts, nodes, pbs, NAS | static, `192.0.2.x` ([addresses](addresses.md)) | static, not the ASUS |

## Reservations

Three, all in the ASUS: *LAN → DHCP Server → Manually Assigned IP*, chosen by MAC.

1. **Firewalla WAN** (its WAN MAC, shown in the Firewalla app under the WAN port).
2. **DGX Spark cable port** (the Spark's wired MAC). Its Wi-Fi is a backup and has its own address.
3. **Bambu printer** (its MAC, in the printer's network screen).

The old Xfinity reserved-IP rows for lab machines are obsolete: the gateway is a modem now. Nothing in the
repo depends on them.

## DNS: where it goes and what fails open

- The ASUS *WAN → Internet Connection → WAN DNS Setting* is manual. **Server 1** = the Firewalla WAN address.
  **Server 2** = `94.140.14.14` (AdGuard's public resolver).
- Server 1 is a narrow door on the Firewalla: UDP and TCP 53 from the home subnet only, forwarded to AdGuard
  Home in the lab ([adguard](adguard.md)). Nothing else is open on the Firewalla WAN address.
- **Fails open.** If the lab, the cluster or the Firewalla is down, the ASUS asks server 2. The house keeps
  working, still ad-filtered.
- **The lab never depends on AdGuard.** The Firewalla's own upstream DNS is `9.9.9.9` and `1.1.1.1`, and the
  lab's DHCP hands out the Firewalla.

## WireGuard from the workstation

The profile `workstation` must say `Endpoint = <Firewalla WAN address>:51820`. After any change of the
Firewalla WAN address (it changed once during the swap):

1. Edit the endpoint in the WireGuard profile on the workstation and re-activate it.
2. Flush the Windows DNS cache: `ipconfig /flushdns`.
3. Expect the Cloudflare tunnel pods to drop for a few minutes. They come back by themselves.

## ASUS Wi-Fi note

The 5 GHz band is set to **80 MHz** and **DFS off**. With DFS on, some devices were refused with
*Access point temporarily full*. If a device cannot join, check these two first.

## If the ASUS dies

[Rollback runbook](disaster-recovery.md#p6-home-network-rollback-asus-down-or-replaced). The lab keeps
running throughout; only the home side changes.
