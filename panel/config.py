#!/usr/bin/env python3
"""Cấu hình Smart-DNS panel — đọc từ biến môi trường, rồi tới panel.env (cạnh app.py).

Thứ tự ưu tiên: biến môi trường > panel.env > mặc định.
Mọi đường dẫn/host/IP phụ thuộc máy nằm ở đây, không hardcode trong app.py / egress.py.
"""
import os

HERE = os.path.dirname(os.path.abspath(__file__))
HOME = os.path.expanduser("~")


def _load_env_file(path):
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


_ENV_FILE = os.environ.get("PANEL_ENV") or os.path.join(HERE, "panel.env")
_FILE = _load_env_file(_ENV_FILE)


def get(key, default=""):
    # biến môi trường thắng, kể cả khi đặt rỗng (rỗng = tắt tính năng đó)
    if key in os.environ:
        return os.environ[key]
    if key in _FILE:
        return _FILE[key]
    return default


# --- Đường dẫn ---------------------------------------------------------------
PANEL_DIR = get("PANEL_DIR", HERE)
STATE_FILE = get("STATE_FILE", os.path.join(PANEL_DIR, "state.json"))
TPL_DIR = os.path.join(PANEL_DIR, "templates")
# dnsmasq trên chính máy chạy panel (container DNSMASQ_CONTAINER sẽ được restart sau khi ghi)
HOST_CONF = get("HOST_CONF", os.path.join(HOME, "apps/yt-albania/dnsmasq.conf"))
DNSMASQ_CONTAINER = get("DNSMASQ_CONTAINER", "yt-dns")
# dynamic config của Traefik (file provider) — block `tcp:` managed được ghi in-place
TRAEFIK_DYN = get("TRAEFIK_DYN", os.path.join(HOME, "apps/traefik/dynamic.yml"))
# dnsmasq thứ hai (NAS/LAN box) — để trống NAS_HOST là bỏ qua
NAS_HOST = get("NAS_HOST", "")
NAS_CONF = get("NAS_CONF", "/volume1/docker/yt-dns/dnsmasq.conf")
NAS_RESTART_CMD = get("NAS_RESTART_CMD", "sudo -n /usr/local/bin/docker restart yt-dns")
# classifier trên NAS đọc state.json tại đây (panel đẩy sang mỗi lần lưu)
NAS_STATE_FILE = get("NAS_STATE_FILE", "/volume1/docker/smart-dns-classifier/state.json")
# thư mục + file của egress tạo từ UI
EGRESS_DIR = get("EGRESS_DIR", os.path.join(HOME, "apps/smart-dns-egress"))
REGISTRY = get("REGISTRY", os.path.join(PANEL_DIR, "egresses.json"))
PROVIDERS_ENV = get("PROVIDERS_ENV", os.path.join(PANEL_DIR, "providers.env"))
SURFSHARK_ENV = get("SURFSHARK_ENV", os.path.join(HOME, "apps/vpnproxy/.env"))
PIA_REGIONS_CACHE = get("PIA_REGIONS_CACHE", os.path.join(PANEL_DIR, "pia-regions.json"))
BUILTIN_EGRESSES_FILE = get("BUILTIN_EGRESSES_FILE",
                            os.path.join(PANEL_DIR, "builtin-egresses.json"))

# --- Mạng --------------------------------------------------------------------
RELAY_IP = get("RELAY_IP", "")
LAN_DNS_IP = get("LAN_DNS_IP", "")
DOCKER_GATEWAY = get("DOCKER_GATEWAY", "172.17.0.1")
DOT_HOST = get("DOT_HOST", "")
DOT_BACKEND = get("DOT_BACKEND", f"{DOCKER_GATEWAY}:53")
PORT = int(get("PANEL_PORT", "8290"))
# SNI router catch-all (Traefik -> sni-router). Rỗng = tắt catch-all.
SNI_ROUTER_BACKEND = get("SNI_ROUTER_BACKEND", "172.17.0.1:9451")
# regex các host Traefik tự kết thúc TLS (không đẩy qua catch-all)
SNI_ROUTER_EXCLUDE = get("SNI_ROUTER_EXCLUDE", r"8biz\.net|weup\.edu\.vn")
BASE_PORT = int(get("BASE_PORT", "9450"))
