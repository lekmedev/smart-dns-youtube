#!/usr/bin/env python3
"""Tạo/xoá egress (tunnel gluetun + SNI relay nginx) từ panel — Mức B.

Mỗi egress = 1 thư mục ~/apps/smart-dns-egress/<name>/ với:
  docker-compose.yml   vpn-<name> (gluetun) + sniproxy-<name> (nginx, network_mode service:vpn-<name>)
  vpn.env              provider/creds/country
  sniproxy/nginx.conf  SNI relay (resolver 127.0.0.1 = DNS nội bộ gluetun)
Port relay cấp phát từ BASE_PORT (9450), publish trên DOCKER_GATEWAY:<port>:443.

Provider:
  surfshark — dùng WireGuard creds trong ~/apps/vpnproxy/.env + SERVER_COUNTRIES
  pia       — custom WireGuard: token + serverlist + addKey (Gluetun không có native PIA WG)
"""
import json
import os
import re
import shutil
import socket
import ssl
import subprocess
import time
import urllib.parse
import urllib.request

HOME = os.path.expanduser("~")
import config  # noqa: E402

EGRESS_DIR = config.EGRESS_DIR
REGISTRY = config.REGISTRY
PROVIDERS_ENV = config.PROVIDERS_ENV
SURFSHARK_ENV = config.SURFSHARK_ENV
PIA_REGIONS_CACHE = config.PIA_REGIONS_CACHE
DOCKER_GATEWAY = config.DOCKER_GATEWAY
BASE_PORT = config.BASE_PORT
NAME_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,20}$")


def sh(cmd, timeout=120, input_text=None):
    p = subprocess.run(cmd, shell=True, input=input_text, text=True,
                       capture_output=True, timeout=timeout)
    return p.returncode, p.stdout.strip(), p.stderr.strip()


def _read_env(path):
    out = {}
    if not os.path.exists(path):
        return out
    with open(path, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            out[k.strip()] = v.strip().strip('"').strip("'")
    return out


def load_registry():
    if not os.path.exists(REGISTRY):
        return {}
    with open(REGISTRY, encoding="utf-8") as f:
        return json.load(f)


def save_registry(reg):
    tmp = REGISTRY + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(reg, f, ensure_ascii=False, indent=2)
    os.replace(tmp, REGISTRY)


def used_ports(reg):
    ports = set()
    for e in reg.values():
        b = e.get("backend") or ""
        if ":" in b:
            try:
                ports.add(int(b.rsplit(":", 1)[1]))
            except ValueError:
                pass
    rc, out, _ = sh("docker ps --format '{{.Ports}}'", timeout=20)
    for m in re.finditer(re.escape(DOCKER_GATEWAY) + r":(\d+)->443", out):
        ports.add(int(m.group(1)))
    return ports


def next_port(reg):
    ports = used_ports(reg)
    p = BASE_PORT
    while p in ports:
        p += 1
    return p


NGINX_CONF = """worker_processes auto;
error_log /var/log/nginx/error.log warn;
pid /var/run/nginx.pid;

events { worker_connections 2048; }

stream {
    resolver 127.0.0.1 valid=60s ipv6=off;
    resolver_timeout 5s;
    log_format sni '$remote_addr -> $ssl_preread_server_name';
    access_log /var/log/nginx/sni.log sni;

    server {
        listen 443;
        ssl_preread on;
        proxy_pass $ssl_preread_server_name:443;
        proxy_connect_timeout 10s;
        proxy_timeout 900s;
        proxy_buffer_size 16k;
    }
}
"""

COMPOSE_TPL = """services:
  vpn-{name}:
    image: qmcgaw/gluetun:latest
    container_name: vpn-{name}
    restart: unless-stopped
    cap_add:
      - NET_ADMIN
    devices:
      - /dev/net/tun:/dev/net/tun
    env_file:
      - ./vpn.env
    environment:
      FIREWALL_INPUT_PORTS: "443"
      TZ: Asia/Ho_Chi_Minh
    ports:
      - "{gateway}:{port}:443"

  sniproxy-{name}:
    image: nginx:alpine
    container_name: sniproxy-{name}
    restart: unless-stopped
    network_mode: "service:vpn-{name}"
    depends_on:
      - vpn-{name}
    volumes:
      - ./sniproxy/nginx.conf:/etc/nginx/nginx.conf:ro
"""


def _pia_token(user, password):
    data = urllib.parse.urlencode({"username": user, "password": password}).encode()
    req = urllib.request.Request(
        "https://www.privateinternetaccess.com/api/client/v2/token", data=data)
    # PIA chặn UA mặc định của urllib (403) — phải đặt UA giống curl/browser
    req.add_header("User-Agent", "Mozilla/5.0")
    with urllib.request.urlopen(req, timeout=25) as r:
        return json.loads(r.read().decode()).get("token", "")


def pia_regions(force=False):
    """Danh sách region PIA: [{id, name, country, wg_ip}] (cache file)."""
    if not force and os.path.exists(PIA_REGIONS_CACHE):
        with open(PIA_REGIONS_CACHE, encoding="utf-8") as f:
            return json.load(f)
    req = urllib.request.Request("https://serverlist.piaservers.net/vpninfo/servers/v6")
    req.add_header("User-Agent", "Mozilla/5.0")
    with urllib.request.urlopen(req, timeout=30) as r:
        raw = r.read().decode().splitlines()[0]
    d = json.loads(raw)
    out = []
    for reg in d.get("regions", []):
        wg = reg.get("servers", {}).get("wg") or []
        if not wg:
            continue
        out.append({
            "id": reg.get("id"),
            "name": reg.get("name") or reg.get("id"),
            "country": reg.get("country") or reg.get("name"),
            "wg_ip": wg[0]["ip"],
        })
    with open(PIA_REGIONS_CACHE, "w", encoding="utf-8") as f:
        json.dump(out, f)
    return out


def _find_pia_region(country):
    q = country.strip().lower()
    regs = pia_regions()
    exact = [r for r in regs
             if r["id"].lower() == q or r["name"].lower() == q or (r["country"] or "").lower() == q]
    if exact:
        return exact[0]
    part = [r for r in regs
            if q in r["id"].lower() or q in r["name"].lower() or q in (r["country"] or "").lower()]
    if part:
        return part[0]
    return None


def _pia_addkey(ip, token, pubkey, user):
    qs = urllib.parse.urlencode({"pt": token, "pubkey": pubkey, "username": user})
    url = f"https://{ip}:1337/addKey?{qs}"
    ctx = ssl._create_unverified_context()  # cert của server IP tự ký
    req = urllib.request.Request(url)
    req.add_header("User-Agent", "Mozilla/5.0")
    with urllib.request.urlopen(req, timeout=25, context=ctx) as r:
        return json.loads(r.read().decode())


WG_KEY_RE = re.compile(r"^[A-Za-z0-9+/]{42}[AEIMQUYcgkosw048]=$")


def parse_wg_config(text):
    """Parse nội dung file wg-quick .conf (dán vào) -> dict các trường cần cho gluetun.

    Raise ValueError nếu thiếu/sai trường bắt buộc.
    """
    iface, peer = {}, {}
    section = None
    for raw in (text or "").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or line.startswith(";"):
            continue
        if line.startswith("[") and line.endswith("]"):
            section = line[1:-1].strip().lower()
            continue
        if "=" not in line:
            continue
        k, v = line.split("=", 1)
        k = k.strip().lower()
        v = v.strip()
        if section == "interface":
            iface[k] = v
        elif section == "peer":
            peer[k] = v
    priv = iface.get("privatekey", "").strip()
    addr = iface.get("address", "").strip()
    pub = peer.get("publickey", "").strip()
    endpoint = peer.get("endpoint", "").strip()
    psk = peer.get("presharedkey", "").strip()
    mtu = iface.get("mtu", "").strip()
    if not priv or not WG_KEY_RE.match(priv):
        raise ValueError("PrivateKey thiếu hoặc không đúng dạng base64 (44 ký tự, kết thúc =)")
    if not pub or not WG_KEY_RE.match(pub):
        raise ValueError("PublicKey (trong [Peer]) thiếu hoặc không đúng dạng base64")
    if not addr:
        raise ValueError("Address trong [Interface] trống (vd 10.0.0.2/32)")
    if psk and not WG_KEY_RE.match(psk):
        raise ValueError("PresharedKey không đúng dạng base64")
    if not endpoint or ":" not in endpoint:
        raise ValueError("Endpoint trong [Peer] phải dạng host:port")
    host, _, port_s = endpoint.rpartition(":")
    host = host.strip("[]")
    if host.startswith("[") and host.endswith("]"):
        host = host[1:-1]
    try:
        port = int(port_s)
        if not (1 <= port <= 65535):
            raise ValueError
    except ValueError:
        raise ValueError(f"Endpoint port không hợp lệ: {endpoint}")
    return {"private_key": priv, "addresses": addr, "public_key": pub,
            "preshared_key": psk, "endpoint_host": host, "endpoint_port": port,
            "mtu": mtu}


def _resolve_ipv4(host):
    """Gluetun custom WG cần VPN_ENDPOINT_IP là IP — resolve hostname nếu cần."""
    if re.fullmatch(r"[0-9.]+", host):
        return host
    try:
        infos = socket.getaddrinfo(host, None, socket.AF_INET)
        if infos:
            return infos[0][4][0]
    except OSError as e:
        raise ValueError(f"không resolve được endpoint '{host}': {e}")
    raise ValueError(f"không resolve được endpoint '{host}' ra IPv4")


def wg_env_lines(cfg):
    """Sinh block env cho gluetun từ dict của parse_wg_config."""
    ip = _resolve_ipv4(cfg["endpoint_host"])
    addrs = ",".join(a.strip() for a in cfg["addresses"].split(",") if a.strip())
    lines = [
        "# WireGuard config (dán bởi người dùng, tạo bởi smart-dns-panel)",
        "VPN_SERVICE_PROVIDER=custom",
        "VPN_TYPE=wireguard",
        f"VPN_ENDPOINT_IP={ip}",
        f"VPN_ENDPOINT_PORT={cfg['endpoint_port']}",
        f"WIREGUARD_PUBLIC_KEY={cfg['public_key']}",
        f"WIREGUARD_PRIVATE_KEY={cfg['private_key']}",
        f"WIREGUARD_ADDRESSES={addrs}",
    ]
    if cfg.get("preshared_key"):
        lines.append(f"WIREGUARD_PRESHARED_KEY={cfg['preshared_key']}")
    if cfg.get("mtu"):
        lines.append(f"WIREGUARD_MTU={cfg['mtu']}")
    return lines

def _write_egress_files(name, env_lines, port):
    d = os.path.join(EGRESS_DIR, name)
    os.makedirs(os.path.join(d, "sniproxy"), exist_ok=True)
    with open(os.path.join(d, "docker-compose.yml"), "w", encoding="utf-8") as f:
        f.write(COMPOSE_TPL.format(name=name, port=port, gateway=DOCKER_GATEWAY))
    with open(os.path.join(d, "vpn.env"), "w", encoding="utf-8") as f:
        f.write("\n".join(env_lines) + "\n")
    os.chmod(os.path.join(d, "vpn.env"), 0o600)
    with open(os.path.join(d, "sniproxy", "nginx.conf"), "w", encoding="utf-8") as f:
        f.write(NGINX_CONF)
    return d


def _vpn_health(container):
    rc, out, _ = sh(f"docker inspect --format '{{{{.State.Health.Status}}}}' {container}", timeout=20)
    if rc != 0:
        rc2, out2, _ = sh(f"docker inspect --format '{{{{.State.Status}}}}' {container}", timeout=20)
        return out2.strip() or "missing"
    return out.strip()


def egress_exit_ip(container):
    rc, out, _ = sh(f"docker exec {container} wget -qO- -T 8 https://ipinfo.io/json", timeout=25)
    try:
        d = json.loads(out)
        return {"ip": d.get("ip"), "country": d.get("country"), "city": d.get("city")}
    except Exception:  # noqa: BLE001
        return None


def create_egress(name, provider, country, wg_config=None, wait_s=75):
    name = (name or "").strip().lower()
    provider = (provider or "").strip().lower()
    country = (country or "").strip()
    if not NAME_RE.match(name):
        return {"ok": False, "error": "tên egress: chỉ a-z, 0-9, dấu -, tối đa 21 ký tự"}
    if name in ("albania", "singapore", "direct"):
        return {"ok": False, "error": f"'{name}' là egress có sẵn (built-in)"}
    if provider not in ("pia", "surfshark", "wg"):
        return {"ok": False, "error": "provider phải là pia, surfshark hoặc wg"}
    if provider != "wg" and not country:
        return {"ok": False, "error": "thiếu quốc gia"}
    reg = load_registry()
    if name in reg:
        return {"ok": False, "error": f"egress '{name}' đã tồn tại"}

    port = next_port(reg)
    if provider == "wg":
        try:
            cfg = parse_wg_config(wg_config)
            env_lines = wg_env_lines(cfg)
        except ValueError as e:
            return {"ok": False, "error": str(e)}
        label_country = country or cfg["endpoint_host"]
        label_provider = "WireGuard"
    elif provider == "pia":
        prov = _read_env(PROVIDERS_ENV)
        user = prov.get("PIA_USER", "")
        pw = prov.get("PIA_PASSWORD", "")
        if not user or not pw:
            return {"ok": False, "error": "thiếu PIA_USER/PIA_PASSWORD trong providers.env"}
        try:
            token = _pia_token(user, pw)
            if not token:
                return {"ok": False, "error": "PIA: không lấy được token"}
            region = _find_pia_region(country)
            if not region:
                return {"ok": False, "error": f"PIA: không tìm thấy quốc gia '{country}'"}
            rc, priv, err = sh("wg genkey", timeout=15)
            if rc != 0 or not priv:
                return {"ok": False, "error": f"wg genkey lỗi: {err}"}
            rc, pub, err = sh("wg pubkey", timeout=15, input_text=priv)
            if rc != 0 or not pub:
                return {"ok": False, "error": f"wg pubkey lỗi: {err}"}
            ak = _pia_addkey(region["wg_ip"], token, pub.strip(), user)
            if ak.get("status") != "OK":
                return {"ok": False, "error": f"PIA addKey thất bại: {ak}"}
        except Exception as e:  # noqa: BLE001
            return {"ok": False, "error": f"PIA lỗi: {e}"}
        env_lines = [
            "# PIA custom WireGuard (tạo bởi smart-dns-panel)",
            "VPN_SERVICE_PROVIDER=custom",
            "VPN_TYPE=wireguard",
            f"VPN_ENDPOINT_IP={region['wg_ip']}",
            f"VPN_ENDPOINT_PORT={ak.get('server_port', 1337)}",
            f"WIREGUARD_PUBLIC_KEY={ak['server_key']}",
            f"WIREGUARD_PRIVATE_KEY={priv.strip()}",
            f"WIREGUARD_ADDRESSES={ak['peer_ip']}/32",
        ]
        label_country = region["country"]
        label_provider = "PIA"
    else:  # surfshark
        ss = _read_env(SURFSHARK_ENV)
        if not ss.get("WIREGUARD_PRIVATE_KEY"):
            return {"ok": False, "error": "thiếu Surfshark WireGuard creds trong ~/apps/vpnproxy/.env"}
        env_lines = [
            "# Surfshark WireGuard (tạo bởi smart-dns-panel)",
            "VPN_SERVICE_PROVIDER=surfshark",
            f"VPN_TYPE={ss.get('VPN_TYPE', 'wireguard')}",
            f"WIREGUARD_PRIVATE_KEY={ss['WIREGUARD_PRIVATE_KEY']}",
        ]
        if ss.get("WIREGUARD_ADDRESSES"):
            env_lines.append(f"WIREGUARD_ADDRESSES={ss['WIREGUARD_ADDRESSES']}")
        env_lines.append(f"SERVER_COUNTRIES={country}")
        label_country = country
        label_provider = "Surfshark"

    d = _write_egress_files(name, env_lines, port)
    rc, out, err = sh(f"cd {d} && docker compose up -d", timeout=180)
    if rc != 0:
        sh(f"cd {d} && docker compose down", timeout=120)
        return {"ok": False, "error": f"docker compose up lỗi: {err or out}"}

    container = f"vpn-{name}"
    status = "starting"
    deadline = time.time() + wait_s
    while time.time() < deadline:
        time.sleep(3)
        status = _vpn_health(container)
        if status == "healthy":
            break
        if status in ("unhealthy", "exited", "missing"):
            break
    if status != "healthy":
        rc, logs, _ = sh(f"docker logs {container} --tail 12 2>&1", timeout=20)
        sh(f"cd {d} && docker compose down", timeout=120)
        return {"ok": False, "error": f"tunnel không healthy ({status}): {logs[-500:]}"}

    entry = {
        "label": f"{label_country} ({label_provider}) — vpn-{name}",
        "router": f"sdns-{name}",
        "backend": f"{DOCKER_GATEWAY}:{port}",
        "container": container,
        "relay": f"sniproxy-{name}",
        "provider": provider,
        "country": country,
        "managed": True,
        "dir": d,
    }
    reg[name] = entry
    save_registry(reg)
    return {"ok": True, "egress": entry, "exit": egress_exit_ip(container)}


def update_egress_wg(name, wg_config, wait_s=75):
    """Thay config WireGuard (dán mới) cho egress đã tạo từ UI rồi recreate tunnel + relay."""
    name = (name or "").strip().lower()
    if not NAME_RE.match(name):
        return {"ok": False, "error": "tên egress không hợp lệ"}
    reg = load_registry()
    if name not in reg:
        return {"ok": False, "error": f"egress '{name}' không có trong registry (egress built-in thì sửa file compose tay)"}
    entry = reg[name]
    d = entry.get("dir") or os.path.join(EGRESS_DIR, name)
    if not os.path.isdir(d):
        return {"ok": False, "error": f"không thấy thư mục {d}"}
    try:
        cfg = parse_wg_config(wg_config)
        env_lines = wg_env_lines(cfg)
    except ValueError as e:
        return {"ok": False, "error": str(e)}
    env_path = os.path.join(d, "vpn.env")
    if os.path.exists(env_path):
        shutil.copy2(env_path, env_path + ".bak-" + time.strftime("%Y%m%d-%H%M%S"))
    with open(env_path, "w", encoding="utf-8") as f:
        f.write("\n".join(env_lines) + "\n")
    os.chmod(env_path, 0o600)
    # recreate cả hai service: netns của tunnel đổi thì relay phải tạo lại theo
    rc, out, err = sh(f"cd {d} && docker compose up -d --force-recreate", timeout=180)
    if rc != 0:
        return {"ok": False, "error": f"docker compose up lỗi: {err or out}"}
    container = entry.get("container") or f"vpn-{name}"
    status = "starting"
    deadline = time.time() + wait_s
    while time.time() < deadline:
        time.sleep(3)
        status = _vpn_health(container)
        if status == "healthy":
            break
        if status in ("unhealthy", "exited", "missing"):
            break
    if status != "healthy":
        rc, logs, _ = sh(f"docker logs {container} --tail 12 2>&1", timeout=20)
        return {"ok": False, "error": f"tunnel không healthy ({status}): {logs[-500:]}"}
    entry["provider"] = "wg"
    entry["country"] = entry.get("country") or ""
    reg[name] = entry
    save_registry(reg)
    return {"ok": True, "egress": entry, "exit": egress_exit_ip(container)}


def delete_egress(name, services):
    reg = load_registry()
    if name not in reg:
        return {"ok": False, "error": f"egress '{name}' không có trong registry"}
    used = [s["name"] for s in services if s.get("egress") == name]
    if used:
        return {"ok": False, "error": f"đang được dùng bởi service: {', '.join(used)} — đổi sang egress khác trước"}
    entry = reg[name]
    d = entry.get("dir") or os.path.join(EGRESS_DIR, name)
    rc, out, err = sh(f"cd {d} && docker compose down", timeout=180)
    if rc != 0:
        return {"ok": False, "error": f"docker compose down lỗi: {err or out}"}
    del reg[name]
    save_registry(reg)
    shutil.rmtree(d, ignore_errors=True)
    return {"ok": True}
