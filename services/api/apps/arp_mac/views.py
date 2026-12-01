"""REST endpoints for ARP/MAC tables, global IP/MAC search and OUI lookup."""
from __future__ import annotations

import ipaddress
import logging
import re
import threading
from collections import Counter
from math import ceil

from django.db.models import Q
from django.shortcuts import get_object_or_404
from rest_framework import status
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.core.permissions import HasCapability
from apps.devices.models import Device
from .models import ARPEntry, MACEntry
from .normalize import normalize_mac, oui_of
from .vendors import vendor_for, vendor_map as _vendor_map

logger = logging.getLogger(__name__)


def _arp_dict(e: ARPEntry, vendors: dict) -> dict:
    return {
        "id": e.id, "ip_address": e.ip_address, "mac_address": e.mac_address,
        "vendor": vendors.get(e.mac_address, ""), "interface": e.interface,
        "vlan": e.vlan, "protocol": e.protocol, "entry_type": e.entry_type,
        "age_minutes": e.age_minutes, "collected_at": e.collected_at.isoformat(),
    }


def _mac_dict(e: MACEntry, vendors: dict) -> dict:
    return {
        "id": e.id, "mac_address": e.mac_address, "vendor": vendors.get(e.mac_address, ""),
        "vlan": e.vlan, "interface": e.interface, "entry_type": e.entry_type,
        "collected_at": e.collected_at.isoformat(),
    }


class DeviceARPView(APIView):
    permission_classes = [HasCapability("device:view")]

    def get(self, request, device_id):
        device = get_object_or_404(Device, pk=device_id)
        qs = ARPEntry.objects.filter(device=device)
        search = request.query_params.get("search")
        if search:
            qs = qs.filter(Q(ip_address__icontains=search) | Q(mac_address__icontains=search))
        qs = qs.order_by("ip_address")
        vendors = _vendor_map([e.mac_address for e in qs])
        last = qs.order_by("-collected_at").values_list("collected_at", flat=True).first()
        return Response({
            "count": qs.count(),
            "last_collected": last.isoformat() if last else None,
            "results": [_arp_dict(e, vendors) for e in qs],
        })


class DeviceMACView(APIView):
    permission_classes = [HasCapability("device:view")]

    def get(self, request, device_id):
        device = get_object_or_404(Device, pk=device_id)
        qs = MACEntry.objects.filter(device=device)
        vlan = request.query_params.get("vlan")
        if vlan:
            qs = qs.filter(vlan=vlan)
        interface = request.query_params.get("interface")
        if interface:
            qs = qs.filter(interface__icontains=interface)
        search = request.query_params.get("search")
        if search:
            qs = qs.filter(mac_address__icontains=search)
        qs = qs.order_by("vlan", "mac_address")
        vendors = _vendor_map([e.mac_address for e in qs])
        last = qs.order_by("-collected_at").values_list("collected_at", flat=True).first()
        return Response({
            "count": qs.count(),
            "last_collected": last.isoformat() if last else None,
            "results": [_mac_dict(e, vendors) for e in qs],
        })


def _run_arp_collection(device, secrets: dict, username: str) -> None:
    """Background worker: collect ARP/MAC over SSH and persist the rows.

    Runs in a daemon thread so the request returns immediately — SonicOS and
    other slow-CLI devices can take well past the gunicorn worker timeout to
    walk their ARP cache.
    """
    from .collector import collect_arp_mac, store_arp_mac
    try:
        arp, mac = collect_arp_mac(device, secrets, username)
        n_arp, n_mac = store_arp_mac(device, arp, mac)
        logger.info("arp_mac: collected %s ARP / %s MAC entries for %s",
                    n_arp, n_mac, device.hostname)
    except Exception:
        logger.exception("arp_mac: background collection failed for %s", device.hostname)


class DeviceARPMACCollectView(APIView):
    """Trigger an immediate ARP/MAC collection for one device (runs async)."""
    permission_classes = [HasCapability("device:edit")]

    def post(self, request, device_id):
        device = get_object_or_404(Device, pk=device_id)
        from apps.compliance.collector import get_credentials
        from .collector import DEVICE_TYPE_MAP

        if (device.platform or "").lower() not in DEVICE_TYPE_MAP:
            return Response({"error": f"ARP/MAC collection not supported for platform '{device.platform}'."},
                            status=status.HTTP_400_BAD_REQUEST)
        profile = device.credential_profile
        username = profile.ssh_username if profile else ""
        secrets = get_credentials(device)
        if not username or not secrets.get("ssh_password"):
            return Response({"error": "No SSH credentials configured for this device."},
                            status=status.HTTP_400_BAD_REQUEST)
        # Collection runs in the background (slow devices exceed the gunicorn
        # worker timeout); mirror the config-backup / CVE-sync async pattern.
        threading.Thread(
            target=_run_arp_collection,
            args=(device, secrets, username),
            name=f"arp-collect-{device_id}",
            daemon=True,
        ).start()
        return Response({"status": "started", "device_id": device_id},
                        status=status.HTTP_202_ACCEPTED)


class NetworkSearchView(APIView):
    """Find which device(s) see a given IP or MAC — 'where is this host?'."""
    permission_classes = [HasCapability("device:view")]

    def get(self, request):
        q = (request.query_params.get("q") or "").strip()
        if not q:
            return Response({"query": "", "arp": [], "mac": []})
        mac_norm = normalize_mac(q)
        arp = (ARPEntry.objects
               .filter(Q(ip_address__icontains=q) | Q(mac_address__icontains=mac_norm) | Q(mac_address__icontains=q))
               .select_related("device").order_by("ip_address")[:200])
        mac = (MACEntry.objects
               .filter(Q(mac_address__icontains=mac_norm) | Q(mac_address__icontains=q))
               .select_related("device").order_by("mac_address")[:200])
        vendors = _vendor_map([e.mac_address for e in arp] + [e.mac_address for e in mac])

        def dev(e):
            return {"device_id": e.device_id, "device_hostname": e.device.hostname}

        return Response({
            "query": q,
            "arp": [{**_arp_dict(e, vendors), **dev(e)} for e in arp],
            "mac": [{**_mac_dict(e, vendors), **dev(e)} for e in mac],
        })


# Bound the in-Python aggregation so a pathologically large fleet can't OOM the
# worker. Current-state ARP/MAC tables are modest (a few thousand rows), so
# aggregating then sorting/slicing in Python is fine for v1 and lets every column
# sort cleanly. If a fleet's tables grow past this, move to keyset SQL (group by
# mac with a window for the preferred location) rather than raising the cap.
HOSTS_SCAN_CAP = 100_000

# Uplink/trunk ports by name: aggregates — AOS-CX lagN, Junos aeN, Cisco
# Port-channelN/PoN, ArubaOS-S TrkN (optionally with a .unit suffix) — and the
# Junos EVPN-VXLAN tunnel "vtep[.unit]" / ESI "esi[.unit]" (MACs learned
# behind another switch).
_UPLINK_PORT_RE = re.compile(
    r"^(?:(?:lag|ae|port-channel|po|trk)\d+(?:\.\d+)?|(?:vtep|esi)(?:\.\d+)?)$", re.IGNORECASE)


def is_uplink_port(port: str) -> bool:
    return bool(_UPLINK_PORT_RE.match((port or "").strip()))


def _lldp_uplink_ports() -> set[tuple[int, str]]:
    """(device_id, local_interface) pairs whose LLDP neighbour is another switch
    or router — physical uplinks the name pattern can't see (e.g. a plain 1/1/25
    or xe-0/2/0 to the core). A neighbour counts when it advertises bridge/router
    capability or matches a spane device, EXCEPT access points and phones: the
    clients behind those really are located on that switchport."""
    from apps.devices.models import LLDPNeighbor
    ports = set()
    for n in (LLDPNeighbor.objects.select_related("matched_device__role")
              .only("seen_by_id", "local_interface", "capabilities",
                    "matched_device__platform", "matched_device__role__slug")):
        caps = {c.lower() for c in (n.capabilities or [])}
        md = n.matched_device
        if caps & {"wlan-ap", "telephone"} or (md and (
                (md.platform or "").endswith("_ap")
                or (md.role and md.role.slug == "wireless-ap"))):
            continue
        if md or caps & {"bridge", "router"}:
            ports.add((n.seen_by_id, n.local_interface))
    return ports


_HOST_SORTS = {"mac", "vendor", "ip", "device", "port", "vlan", "type", "last_seen"}


def _ip_int(ip: str) -> int:
    try:
        return int(ipaddress.ip_address(ip))
    except ValueError:
        return -1


def _host_sort_key(row: dict, sort: str):
    """A consistently-typed sort key per column (empties coerce to a floor value
    so asc/desc reverse cleanly without None comparisons)."""
    if sort == "vendor":
        return (row["vendor"] or "").lower()
    if sort == "ip":
        return min((_ip_int(i) for i in row["ips"]), default=-1)
    if sort == "device":
        return (row["device"] or "").lower()
    if sort == "port":
        return (row["port"] or "").lower()
    if sort == "vlan":
        return row["vlan"] if row["vlan"] is not None else -1
    if sort == "type":
        return row["entry_type"] or ""
    if sort == "last_seen":
        return row["_last_seen_ts"]
    return row["mac"]  # default/mac


class NetworkHostsView(APIView):
    """Unified, browsable IP/MAC table — one row per MAC across the whole fleet.

    Joins ARP and MAC-table sightings by MAC so a host's L3 presence (router ARP)
    and L2 location (switchport) collapse into a single row even when they were
    seen on different devices. Includes MACs that appear only in ARP (router-
    learned, no switchport). Default-all, filtered, sorted and paginated.
    """
    permission_classes = [HasCapability("device:view")]

    def get(self, request):
        q = (request.query_params.get("q") or "").strip().lower()
        sort = request.query_params.get("sort") or "mac"
        if sort not in _HOST_SORTS:
            sort = "mac"
        order = request.query_params.get("order") or "asc"
        desc = order == "desc"
        page = max(1, _int(request.query_params.get("page"), 1))
        page_size = min(500, max(1, _int(request.query_params.get("page_size"), 100)))

        arp_rows = list(ARPEntry.objects.select_related("device")
                        .order_by("mac_address")[:HOSTS_SCAN_CAP])
        mac_rows = list(MACEntry.objects.select_related("device")
                        .order_by("mac_address")[:HOSTS_SCAN_CAP])

        vendors = _vendor_map([e.mac_address for e in arp_rows]
                              + [e.mac_address for e in mac_rows])

        lldp_uplinks = _lldp_uplink_ports()
        # MACs learned per port: a host's real edge port carries few MACs, while
        # an uplink carries everything behind it — the tie-break when a physical
        # uplink isn't recognisable by name or LLDP.
        port_macs = Counter((e.device_id, e.interface) for e in mac_rows)

        # Aggregate per MAC. Location prefers a MAC-table sighting (switchport);
        # falls back to the ARP device when a MAC only ever appears in ARP.
        hosts: dict[str, dict] = {}
        last_overall = None

        def _bump(ts):
            nonlocal last_overall
            if ts and (last_overall is None or ts > last_overall):
                last_overall = ts

        for e in arp_rows:
            h = hosts.setdefault(e.mac_address, _blank_host(e.mac_address, vendors))
            if e.ip_address not in h["ips"]:
                h["ips"].append(e.ip_address)
            # ARP is the fallback location only — don't overwrite a MAC sighting.
            if not h["_has_mac_loc"] and e.collected_at and e.collected_at > h["_arp_loc_ts"]:
                h["_arp_loc_ts"] = e.collected_at
                h["device_id"], h["device"] = e.device_id, e.device.hostname
                h["port"] = e.interface
                if e.vlan is not None:
                    h["vlan"] = e.vlan
                h["entry_type"] = h["entry_type"] or e.entry_type
            _touch_last_seen(h, e.collected_at)
            _bump(e.collected_at)

        for e in mac_rows:
            h = hosts.setdefault(e.mac_address, _blank_host(e.mac_address, vendors))
            # A MAC-table sighting is the authoritative location. Every switch
            # also sees the MAC on its uplink, so an access-port sighting beats
            # an uplink one; within the same kind, the port with the fewest MACs
            # wins (the edge, not a trunk), then the most recent.
            uplink = (is_uplink_port(e.interface)
                      or (e.device_id, e.interface) in lldp_uplinks)
            rank = 1 if uplink else 2
            fanout = port_macs[(e.device_id, e.interface)]
            if rank > h["_mac_rank"] or rank == h["_mac_rank"] and (
                    fanout < h["_mac_fanout"] or fanout == h["_mac_fanout"]
                    and e.collected_at and e.collected_at > h["_mac_loc_ts"]):
                h["_has_mac_loc"] = True
                h["_mac_rank"] = rank
                h["_mac_fanout"] = fanout
                h["_uplink"] = uplink
                h["_mac_loc_ts"] = e.collected_at or h["_mac_loc_ts"]
                h["device_id"], h["device"] = e.device_id, e.device.hostname
                h["port"] = e.interface
                h["vlan"] = e.vlan
                h["entry_type"] = e.entry_type
            _touch_last_seen(h, e.collected_at)
            _bump(e.collected_at)

        rows = list(hosts.values())
        for h in rows:
            h["ips"].sort(key=_ip_int)

        if q:
            rows = [h for h in rows if _host_matches(h, q)]
        # Hide hosts only ever seen on an uplink (no access-port location).
        if request.query_params.get("exclude_uplinks") in ("1", "true"):
            rows = [h for h in rows if not h["_uplink"]]

        rows.sort(key=lambda h: _host_sort_key(h, sort), reverse=desc)

        # Every matching row (no pagination), in the table's current sort.
        # Not "?format=" — DRF reserves that for renderer selection.
        # ?resolve=1 adds reverse-DNS hostnames (inventory-first, cached; see
        # apps.flows.dns) — for the page window only, or every row on export.
        resolve = request.query_params.get("resolve") in ("1", "true")
        export = request.query_params.get("export")
        if export in ("csv", "xlsx"):
            if resolve:
                _attach_hostnames(rows)
            return _hosts_csv(rows) if export == "csv" else _hosts_xlsx(rows)

        count = len(rows)
        num_pages = max(1, ceil(count / page_size))
        start = (page - 1) * page_size
        window = rows[start:start + page_size]
        if resolve:
            _attach_hostnames(window)

        return Response({
            "count": count,
            "page": page,
            "page_size": page_size,
            "num_pages": num_pages,
            "last_collected": last_overall.isoformat() if last_overall else None,
            "results": [_host_public(h) for h in window],
        })


_EXPORT_HEADERS = ["MAC", "Vendor", "IP Addresses", "Device", "Port", "VLAN",
                   "Type", "Last Seen (UTC)"]


# Exports resolve every row's IPs; cap the batch so a huge table can't turn one
# request into thousands of lookups (the rest fall back to the bare IP).
_EXPORT_RESOLVE_MAX = 5000


def _attach_hostnames(rows: list[dict]) -> None:
    """Set ``hostname`` on each row: the resolved names of its IPs (deduped,
    comma-joined), '' when none resolved. Best-effort — never raises."""
    from apps.flows.dns import resolve_ips

    ips = [ip for h in rows for ip in h["ips"]]
    try:
        names = resolve_ips(ips, max_ips=_EXPORT_RESOLVE_MAX)["resolved"] if ips else {}
    except Exception as exc:  # noqa: BLE001 — enrichment must not break the table
        logger.warning("hostname resolution failed: %s", exc)
        names = {}
    for h in rows:
        found = [names.get(ip) for ip in h["ips"]]
        h["hostname"] = ", ".join(dict.fromkeys(n for n, ip in zip(found, h["ips"]) if n and n != ip))


def _export_filename(ext: str) -> str:
    from datetime import date
    return f"ip-mac-hosts-{date.today():%Y%m%d}.{ext}"


def _hosts_csv(rows: list[dict]):
    import csv

    from django.http import HttpResponse

    from apps.core.audit import csv_safe

    resp = HttpResponse(content_type="text/csv")
    resp["Content-Disposition"] = f'attachment; filename="{_export_filename("csv")}"'
    w = csv.writer(resp)
    resolved = bool(rows) and "hostname" in rows[0]
    w.writerow(_headers(resolved))
    # csv_safe: ports, hostnames and vendor strings come from devices / DNS.
    for h in rows:
        cells = [h["mac"], h["vendor"], " ".join(h["ips"])]
        if resolved:
            cells.append(h["hostname"])
        cells += [h["device"], h["port"], "" if h["vlan"] is None else h["vlan"],
                  h["entry_type"], h["last_seen"] or ""]
        w.writerow([csv_safe(c) for c in cells])
    return resp


def _headers(resolved: bool) -> list[str]:
    """Export headers; "Hostname" follows "IP Addresses" when resolved."""
    return (_EXPORT_HEADERS[:3] + ["Hostname"] + _EXPORT_HEADERS[3:]) if resolved \
        else list(_EXPORT_HEADERS)


def _hosts_xlsx(rows: list[dict]):
    """Excel workbook with typed cells. Unlike CSV, Excel doesn't guess types
    here: ports like "1/1/16" are stored as text (column also formatted "@" so
    edits stay text), VLAN as a number, Last Seen as a date-time. Every text
    cell goes through write_string, so nothing is ever stored as a formula."""
    import io
    from datetime import timezone as dt_timezone

    import xlsxwriter
    from django.http import HttpResponse

    buf = io.BytesIO()
    wb = xlsxwriter.Workbook(buf, {"in_memory": True, "strings_to_formulas": False,
                                   "strings_to_urls": False, "strings_to_numbers": False})
    ws = wb.add_worksheet("IP-MAC Hosts")
    bold = wb.add_format({"bold": True, "bottom": 1})
    text = wb.add_format({"num_format": "@"})
    when = wb.add_format({"num_format": "yyyy-mm-dd hh:mm:ss"})

    def _last_seen(h):
        # Excel has no time zones — store the UTC wall time (header says so).
        ts = h["_last_seen_ts"] if h["last_seen"] else None
        return ts.astimezone(dt_timezone.utc).replace(tzinfo=None) if ts else None

    # (width, kind, value) per column, in _headers() order.
    columns = [(19, "text", lambda h: h["mac"]), (28, "text", lambda h: h["vendor"]),
               (30, "text", lambda h: " ".join(h["ips"]))]
    resolved = bool(rows) and "hostname" in rows[0]
    if resolved:
        columns.append((34, "text", lambda h: h["hostname"]))
    columns += [(26, "text", lambda h: h["device"]), (14, "text", lambda h: h["port"]),
                (7, "number", lambda h: h["vlan"]), (9, "text", lambda h: h["entry_type"]),
                (20, "datetime", _last_seen)]
    headers = _headers(resolved)

    for col, (width, kind, _get) in enumerate(columns):
        ws.set_column(col, col, width, {"text": text, "datetime": when}.get(kind))
        ws.write_string(0, col, headers[col], bold)

    for r, h in enumerate(rows, start=1):
        for col, (_w, kind, get) in enumerate(columns):
            val = get(h)
            if kind == "text":
                ws.write_string(r, col, val or "", text)
            elif val is not None:
                (ws.write_number if kind == "number" else ws.write_datetime)(
                    r, col, val, *(() if kind == "number" else (when,)))

    ws.freeze_panes(1, 0)
    ws.autofilter(0, 0, max(len(rows), 1), len(columns) - 1)
    wb.close()

    resp = HttpResponse(
        buf.getvalue(),
        content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
    resp["Content-Disposition"] = f'attachment; filename="{_export_filename("xlsx")}"'
    return resp


def _int(val, default: int) -> int:
    try:
        return int(val)
    except (TypeError, ValueError):
        return default


def _blank_host(mac: str, vendors: dict) -> dict:
    from datetime import datetime, timezone
    floor = datetime.min.replace(tzinfo=timezone.utc)
    return {
        "mac": mac, "vendor": vendors.get(mac, ""), "ips": [],
        "device_id": None, "device": "", "port": "", "vlan": None,
        "entry_type": "", "last_seen": None,
        "_last_seen_ts": floor, "_arp_loc_ts": floor, "_mac_loc_ts": floor,
        "_has_mac_loc": False, "_mac_rank": 0, "_mac_fanout": 0, "_uplink": False,
    }


def _touch_last_seen(h: dict, ts) -> None:
    if ts and ts > h["_last_seen_ts"]:
        h["_last_seen_ts"] = ts
        h["last_seen"] = ts.isoformat()


def _host_matches(h: dict, q: str) -> bool:
    if q in h["mac"].lower() or q in (h["vendor"] or "").lower():
        return True
    if q in (h["device"] or "").lower() or q in (h["port"] or "").lower():
        return True
    return any(q in ip.lower() for ip in h["ips"])


def _host_public(h: dict) -> dict:
    extra = {"hostname": h["hostname"]} if "hostname" in h else {}   # only with ?resolve=1
    return {**extra, 
        "mac": h["mac"], "vendor": h["vendor"], "ips": h["ips"],
        "device_id": h["device_id"], "device": h["device"],
        "port": h["port"], "vlan": h["vlan"],
        "entry_type": h["entry_type"], "last_seen": h["last_seen"],
        "uplink": h["_uplink"],
    }


class MACVendorView(APIView):
    permission_classes = [HasCapability("device:view")]

    def get(self, request, mac):
        oui = oui_of(mac)
        vendor = vendor_for(normalize_mac(mac)) if oui else ""
        return Response({"mac": normalize_mac(mac), "oui": oui, "vendor": vendor})
