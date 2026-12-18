#!/usr/bin/env python3
"""Smart-DNS panel — gán domain vào egress (VPN) hoặc direct.

Mức A: quản lý assignment cho các egress có sẵn (albania / singapore / direct).
Sửa state.json -> render dnsmasq (creek + NAS) + Traefik tcp routers -> reload.

Chạy: python3 app.py  (systemd user unit smart-dns-panel.service, port 8290)
"""
import ipaddress
import json
import mimetypes
import os
import re
import subprocess
import sys
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import config  # noqa: E402
import egress as egress_mod  # noqa: E402

STATE_FILE = config.STATE_FILE
TPL_DIR = config.TPL_DIR
PAGE_FILE = os.path.join(config.PANEL_DIR, "static", "index.html")
HOST_CONF = config.HOST_CONF
DNSMASQ_CONTAINER = config.DNSMASQ_CONTAINER
TRAEFIK_DYN = config.TRAEFIK_DYN
NAS_HOST = config.NAS_HOST
NAS_CONF = config.NAS_CONF
NAS_RESTART_CMD = config.NAS_RESTART_CMD

RELAY_IP = config.RELAY_IP
DOCKER_GATEWAY = config.DOCKER_GATEWAY
SNI_ROUTER_BACKEND = config.SNI_ROUTER_BACKEND
SNI_ROUTER_EXCLUDE = config.SNI_ROUTER_EXCLUDE
NAS_STATE_FILE = config.NAS_STATE_FILE
DOT_HOST = config.DOT_HOST
DOT_BACKEND = config.DOT_BACKEND
PORT = config.PORT

DIRECT_EGRESS = {
    "label": "Direct — không VPN",
    "router": None,
    "backend": None,
    "container": None,
}


def _builtin_egresses():
    """Egress khai báo sẵn trong builtin-egresses.json (cạnh app.py); thiếu file = không có."""
    try:
        with open(config.BUILTIN_EGRESSES_FILE, encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except FileNotFoundError:
        return {}
    except Exception:  # noqa: BLE001
        return {}


BUILTIN_EGRESSES = _builtin_egresses()


def get_egresses():
    out = {"direct": DIRECT_EGRESS}
    out.update(BUILTIN_EGRESSES)
    for k, v in egress_mod.load_registry().items():
        out[k] = v
    return out


MANAGED_START = "# >>> smartdns-panel managed: tcp routers (sinh tu state.json — DUNG SUA TAY)"
MANAGED_END = "# <<< smartdns-panel managed"


def ts():
    return time.strftime("%Y%m%d-%H%M%S")


def sh(cmd, timeout=60, input_text=None):
    p = subprocess.run(cmd, shell=True, input=input_text, text=True,
                       capture_output=True, timeout=timeout)
    return p.returncode, p.stdout.strip(), p.stderr.strip()


def run_cmd(args, timeout=60, input_text=None):
    """Chạy lệnh dạng list tham số, KHÔNG qua shell (chống command injection)."""
    try:
        p = subprocess.run(args, shell=False, input=input_text, text=True,
                           capture_output=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        return 124, "", "timeout"
    except OSError as e:
        return 127, "", str(e)
    return p.returncode, p.stdout.strip(), p.stderr.strip()


DOMAIN_RE = re.compile(
    r"[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?(\.[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?)*")
CONTAINER_RE = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.-]*")
MAX_BODY = 1024 * 1024
MAX_DOMAINS_PER_VERIFY = 50
PANEL_TOKEN = (config.get("PANEL_TOKEN") or "").strip()
PANEL_HOST = (config.get("PANEL_HOST") or "0.0.0.0").strip()
VERIFY_SEM = threading.BoundedSemaphore(4)


def is_valid_domain(domain):
    if not isinstance(domain, str):
        return False
    d = domain.strip().lower()
    if not d or len(d) > 253 or ".." in d:
        return False
    return bool(DOMAIN_RE.fullmatch(d))


def _prune_backups(path, keep=10):
    """Giữ lại `keep` file .bak* mới nhất cạnh `path`."""
    d = os.path.dirname(path) or "."
    base = os.path.basename(path)
    try:
        names = sorted(n for n in os.listdir(d) if n.startswith(base + ".bak"))
    except OSError:
        return
    for n in names[:-keep]:
        try:
            os.remove(os.path.join(d, n))
        except OSError:
            pass


def load_state():
    if not os.path.exists(STATE_FILE):
        # clone mới: tự tạo state rỗng để panel chạy được ngay
        st = {"services": []}
        save_state(st)
        return st
    with open(STATE_FILE, encoding="utf-8") as f:
        return json.load(f)


def save_state(state):
    if os.path.exists(STATE_FILE):
        with open(STATE_FILE, "rb") as src, open(STATE_FILE + ".bak-" + ts(), "wb") as dst:
            dst.write(src.read())
    tmp = STATE_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=2)
    os.replace(tmp, STATE_FILE)
    _prune_backups(STATE_FILE)


def validate(state):
    errs = []
    services = state.get("services")
    if not isinstance(services, list):
        return ["services phải là list"]
    seen = set()
    for i, s in enumerate(services):
        name = (s.get("name") or "").strip()
        if not name:
            errs.append(f"dòng {i+1}: thiếu tên")
        eg = s.get("egress")
        if eg not in get_egresses():
            errs.append(f"{name or i+1}: egress '{eg}' không hợp lệ")
        doms = s.get("domains") or []
        auto = (s.get("auto") or "").strip()
        if auto and not re.fullmatch(r"[a-z0-9_-]+(,[a-z0-9_-]+)*", auto):
            errs.append(f"{name or i+1}: auto '{auto}' không hợp lệ")
        if not doms and not auto:
            errs.append(f"{name or i+1}: chưa có domain")
        for d in doms:
            d = d.strip().lower()
            if not is_valid_domain(d):
                errs.append(f"{name or i+1}: domain '{d}' không hợp lệ")
            elif d in seen:
                errs.append(f"domain '{d}' bị trùng")
            seen.add(d)
    return errs


def normalise(state):
    out = []
    for s in state["services"]:
        svc = {
            "name": s["name"].strip(),
            "egress": s["egress"],
            "domains": [d.strip().lower() for d in s["domains"] if d.strip()],
        }
        auto = (s.get("auto") or "").strip()
        if auto:
            svc["auto"] = auto
        out.append(svc)
    return {"services": out}


def address_lines(state, indent=""):
    lines = []
    for s in state["services"]:
        if s["egress"] == "direct" or s.get("auto"):
            continue
        lines.append(f"# {s['name']} -> {get_egresses()[s['egress']]['label']}")
        for d in s["domains"]:
            lines.append(f"address=/{d}/{RELAY_IP}")
    if not lines:
        lines.append("# (chưa có domain nào được chuyển hướng)")
    return "\n".join(lines)


def render_dnsmasq(state, template_name):
    with open(os.path.join(TPL_DIR, template_name), encoding="utf-8") as f:
        tpl = f.read()
    tpl = tpl.replace("{{ADDRESSES}}", address_lines(state))
    tpl = tpl.replace("{{RELAY_IP}}", RELAY_IP)
    tpl = tpl.replace("{{DOCKER_GATEWAY}}", DOCKER_GATEWAY)
    if config.LAN_DNS_IP:
        tpl = tpl.replace("{{LAN_DNS_IP}}", config.LAN_DNS_IP)
    else:
        tpl = re.sub(r"^.*\{\{LAN_DNS_IP\}\}.*\n?", "", tpl, flags=re.M)
    return tpl


def render_tcp_section(state):
    """Sinh YAML cho toàn bộ `tcp:` (routers theo nhóm + dot-dns)."""
    groups = {}
    for s in state["services"]:
        eg = s["egress"]
        if eg == "direct" or s.get("auto"):
            continue
        g = groups.setdefault(eg, {"domains": [], "names": []})
        g["domains"].extend(s["domains"])
        g["names"].append(s["name"])

    egresses = get_egresses()
    routers = []
    services = []
    if DOT_HOST:
        routers += [
            f"    # DoT cho Private DNS: {DOT_HOST}:853 -> dnsmasq TCP",
            "    dot-dns:",
            "      entryPoints:",
            "        - dot",
            f"      rule: \"HostSNI(`{DOT_HOST}`)\"",
            "      tls:",
            "        certResolver: letsencrypt",
            "      service: dot-dns",
        ]
        services += [
            "    dot-dns:",
            "      loadBalancer:",
            "        servers:",
            f"          - address: \"{DOT_BACKEND}\"",
        ]
    for eg, g in groups.items():
        info = egresses[eg]
        doms = "|".join(d.replace(".", "\\\\.") for d in g["domains"])
        routers += [
            f"    # {', '.join(g['names'])} -> {info['label']}",
            f"    {info['router']}:",
            "      entryPoints:",
            "        - websecure",
            f"      rule: \"HostSNIRegexp(`(?i)^(.+\\\\.)?({doms})$`)\"",
            "      tls:",
            "        passthrough: true",
            f"      service: {info['router']}",
        ]
        services += [
            f"    {info['router']}:",
            "      loadBalancer:",
            "        servers:",
            f"          - address: \"{info['backend']}\"",
        ]
    if SNI_ROUTER_BACKEND:
        excl = SNI_ROUTER_EXCLUDE.replace("\\", "\\\\")  # escape cho YAML double-quoted
        routers += [
            "    # Mọi SNI chưa khớp router nào ở trên -> sni-router (đọc SNI, tự chọn egress).",
            "    # priority 1 để luôn thua các router theo domain; loại trừ host local của Traefik.",
            "    sni-catchall:",
            "      entryPoints:",
            "        - websecure",
            f"      rule: \"HostSNIRegexp(`(?i)^.+$`) && !HostSNIRegexp(`(?i)^(.+\\\\.)?({excl})$`)\"",
            "      priority: 1",
            "      tls:",
            "        passthrough: true",
            "      service: sni-router",
        ]
        services += [
            "    sni-router:",
            "      loadBalancer:",
            "        servers:",
            f"          - address: \"{SNI_ROUTER_BACKEND}\"",
        ]
    out = [MANAGED_START, "tcp:"]
    out += ["  routers: {}"] if not routers else ["  routers:"] + routers
    out += ["  services: {}"] if not services else ["  services:"] + services
    out.append(MANAGED_END)
    return "\n".join(out) + "\n"


def write_traefik(state):
    with open(TRAEFIK_DYN, encoding="utf-8") as f:
        cur = f.read()
    if MANAGED_START in cur:
        head = cur.split(MANAGED_START, 1)[0]
    else:
        # lần đầu: bỏ phần tcp: cũ (từ dòng 'tcp:' tới hết) rồi thay bằng managed
        idx = cur.find("\ntcp:")
        head = cur[:idx + 1] if idx != -1 else cur.rstrip("\n") + "\n"
    new = head.rstrip("\n") + "\n\n" + render_tcp_section(state)
    with open(TRAEFIK_DYN + ".bak-panel-" + ts(), "w", encoding="utf-8") as f:
        f.write(cur)
    _prune_backups(TRAEFIK_DYN)
    # ghi in-place (cùng inode) để bind-mount trong container thấy thay đổi
    with open(TRAEFIK_DYN, "w", encoding="utf-8") as f:
        f.write(new)


def write_creek_dnsmasq(state):
    content = render_dnsmasq(state, "dnsmasq-creek.conf")
    if os.path.exists(HOST_CONF):
        with open(HOST_CONF, "rb") as src, open(HOST_CONF + ".bak-panel-" + ts(), "wb") as dst:
            dst.write(src.read())
    os.makedirs(os.path.dirname(HOST_CONF) or ".", exist_ok=True)
    with open(HOST_CONF, "w", encoding="utf-8") as f:
        f.write(content)
    if not DNSMASQ_CONTAINER:
        return True, f"ghi {HOST_CONF} (không restart container)"
    _prune_backups(HOST_CONF)
    rc, out, err = run_cmd(["docker", "restart", DNSMASQ_CONTAINER], timeout=60)
    return rc == 0, (err or out)


def write_nas_dnsmasq(state):
    if not NAS_HOST:
        return True, "bỏ qua (NAS_HOST trống)"
    content = render_dnsmasq(state, "dnsmasq-nas.conf")
    remote = (
        f"cp {NAS_CONF} {NAS_CONF}.bak-panel-$(date +%Y%m%d-%H%M%S) 2>/dev/null; "
        f"cat > {NAS_CONF} && {NAS_RESTART_CMD}"
    )
    rc, out, err = run_cmd(["ssh", "-o", "ConnectTimeout=10", "-o", "BatchMode=yes",
                            NAS_HOST, remote], timeout=90, input_text=content)
    if rc != 0:
        return False, (err or out)
    if NAS_STATE_FILE:
        payload = json.dumps({"services": state["services"]}, ensure_ascii=False, indent=2)
        rc2, out2, err2 = run_cmd(["ssh", "-o", "ConnectTimeout=10", "-o", "BatchMode=yes",
                                   NAS_HOST, f"cat > {NAS_STATE_FILE}"],
                                  timeout=30, input_text=payload)
        if rc2 != 0:
            return False, (err2 or out2)
    return True, (err or out)


def apply_state(state):
    res = {}
    ok, msg = write_creek_dnsmasq(state)
    res["creek_dnsmasq"] = {"ok": ok, "msg": msg}
    ok2, msg2 = write_nas_dnsmasq(state)
    res["nas_dnsmasq"] = {"ok": ok2, "msg": msg2}
    try:
        write_traefik(state)
        res["traefik"] = {"ok": True, "msg": "dynamic.yml updated"}
    except Exception as e:  # noqa: BLE001
        res["traefik"] = {"ok": False, "msg": str(e)}
    return res


UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0 Safari/537.36")


def dns_ips(domain):
    rc, out, _ = run_cmd(["dig", "+short", "+time=3", "+tries=1", "@127.0.0.1", domain, "A"],
                         timeout=15)
    ips = []
    for x in out.splitlines():
        try:
            ips.append(str(ipaddress.ip_address(x.strip())))
        except ValueError:
            continue
    return ips


def http_code(domain, via_relay):
    cmd = ["curl", "-s", "-m", "20", "-o", "/dev/null", "-w", "%{http_code}"]
    if via_relay:
        cmd += ["--resolve", f"{domain}:443:{RELAY_IP}"]
    cmd += ["-A", UA, "--", f"https://{domain}/"]
    rc, out, _ = run_cmd(cmd, timeout=30)
    return out.strip() or "000"


def exit_geo(container):
    if not container:
        return None
    if not isinstance(container, str) or not CONTAINER_RE.fullmatch(container):
        return {"ip": None, "country": None, "city": None, "error": "container không hợp lệ"}
    rc, out, _ = run_cmd(
        ["docker", "exec", container, "wget", "-qO-", "-T", "8", "https://ipinfo.io/json"],
        timeout=25)
    try:
        d = json.loads(out)
        return {"ip": d.get("ip"), "country": d.get("country"), "city": d.get("city")}
    except Exception:  # noqa: BLE001
        return {"ip": None, "country": None, "city": None, "error": out[:200]}


def verify_service(svc):
    if not isinstance(svc, dict):
        return {"ok": False, "error": "payload phải là object", "checks": []}
    domains = svc.get("domains")
    if domains is None:
        domains = []
    if not isinstance(domains, list) or len(domains) > MAX_DOMAINS_PER_VERIFY:
        return {"ok": False, "error": "domains phải là list (tối đa 50)", "checks": []}
    for d in domains:
        if not is_valid_domain(d):
            return {"ok": False, "error": f"domain không hợp lệ: {d!r}", "checks": []}
    eg = svc.get("egress")
    via_relay = eg != "direct"
    out = {"name": svc.get("name"), "egress": eg, "checks": []}
    egresses = get_egresses()
    if eg not in egresses:
        return {"name": svc.get("name"), "egress": eg, "error": "egress không hợp lệ", "checks": []}
    all_dns_ok = True
    any_http_ok = False
    for d in domains:
        ips = dns_ips(d)
        if via_relay:
            dns_ok = RELAY_IP in ips
        else:
            dns_ok = bool(ips) and RELAY_IP not in ips
        code = http_code(d, via_relay)
        try:
            code_i = int(code)
            # 000 = không kết nối được. 3xx/4xx (301/303/400/405) là bình thường với
            # domain asset/API (ytimg, youtubei...). Chỉ 000 và 5xx coi là lỗi.
            http_ok = code_i != 0 and not (500 <= code_i < 600)
        except ValueError:
            http_ok = False
        all_dns_ok = all_dns_ok and dns_ok
        any_http_ok = any_http_ok or http_ok
        out["checks"].append({"domain": d, "dns": ips, "dns_ok": dns_ok,
                              "http": code, "http_ok": http_ok})
    all_ok = all_dns_ok and any_http_ok
    if via_relay:
        out["exit"] = exit_geo(egresses[eg].get("container"))
        if not (out["exit"] or {}).get("ip"):
            all_ok = False
    out["ok"] = all_ok
    return out




class Handler(BaseHTTPRequestHandler):
    server_version = "smartdnspanel"
    sys_version = ""

    def log_message(self, fmt, *args):
        try:
            sys.stderr.write("[panel] %s %s\n" % (time.strftime("%Y-%m-%d %H:%M:%S"), fmt % args))
            sys.stderr.flush()
        except Exception:  # noqa: BLE001
            pass

    def _authorized(self):
        if not PANEL_TOKEN:
            return True
        if self.headers.get("X-Panel-Token") == PANEL_TOKEN:
            return True
        self._json(401, {"error": "thiếu hoặc sai X-Panel-Token"})
        return False

    def _send(self, code, body, ctype="application/json; charset=utf-8"):
        data = body.encode() if isinstance(body, str) else body
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(data)

    def _json(self, code, obj):
        self._send(code, json.dumps(obj, ensure_ascii=False))

    def _page(self):
        egs = get_egresses()
        names = [f"{v['label']}" for k, v in egs.items() if k != "direct"]
        note = ("Egress có sẵn: " + ", ".join(names) + ". " if names else
                "Chưa có egress nào — tạo ở mục Egress bên dưới. ")
        note += ("Tạo egress mới: gluetun + nginx SNI relay tự động, cấp port riêng, "
                 "rồi gán domain vào ở bảng trên.")
        # đọc file mỗi request: sửa giao diện không cần restart panel
        try:
            with open(PAGE_FILE, encoding="utf-8") as f:
                html = f.read()
        except OSError as e:
            return f"<h1>thiếu giao diện</h1><p>{PAGE_FILE}: {e}</p>"
        return (html.replace("__CHIP__", f"{DOT_HOST or 'smart-dns'} · {RELAY_IP or '?'}")
                    .replace("__EGRESS_NOTE__", note))

    def do_GET(self):
        if self.path.startswith("/api/") and self.path != "/api/health" and not self._authorized():
            return
        if self.path in ("/", "/index.html"):
            return self._send(200, self._page(), "text/html; charset=utf-8")
        if self.path.startswith("/static/"):
            rel = self.path[len("/static/"):].split("?", 1)[0]
            if not rel or ".." in rel or rel.startswith("/"):
                return self._json(404, {"error": "not found"})
            fp = os.path.join(config.PANEL_DIR, "static", rel)
            try:
                with open(fp, "rb") as f:
                    data = f.read()
            except OSError:
                return self._json(404, {"error": "not found"})
            return self._send(200, data, mimetypes.guess_type(fp)[0] or "application/octet-stream")
        if self.path == "/api/state":
            try:
                st = load_state()
            except Exception as e:  # noqa: BLE001
                return self._json(500, {"error": str(e)})
            egs = get_egresses()
            return self._json(200, {"services": st.get("services", []), "egresses": egs,
                                    "relay_ip": RELAY_IP})
        if self.path == "/api/health":
            return self._json(200, {"ok": True})
        if self.path.startswith("/api/egresses"):
            reg = egress_mod.load_registry()
            out = []
            for k, v in reg.items():
                st = egress_mod._vpn_health(v.get("container", ""))
                out.append({"name": k, "label": v.get("label"), "provider": v.get("provider"),
                            "country": v.get("country"), "backend": v.get("backend"),
                            "managed": True, "status": st,
                            "exit": egress_mod.egress_exit_ip(v.get("container", "")) if st == "healthy" else None})
            return self._json(200, {"egresses": out})
        if self.path.startswith("/api/countries"):
            q = urllib.parse.urlparse(self.path).query
            provider = (urllib.parse.parse_qs(q).get("provider") or ["pia"])[0]
            if provider == "pia":
                try:
                    regs = egress_mod.pia_regions()
                    names = sorted({r["name"] for r in regs if r.get("name")})
                    return self._json(200, {"provider": "pia", "countries": names})
                except Exception as e:  # noqa: BLE001
                    return self._json(500, {"error": str(e), "countries": []})
            return self._json(200, {"provider": provider, "countries": [
                "Albania", "Argentina", "Australia", "Austria", "Belgium", "Brazil", "Bulgaria",
                "Canada", "Chile", "Colombia", "Croatia", "Cyprus", "Czech Republic", "Denmark",
                "Estonia", "Finland", "France", "Germany", "Greece", "Hong Kong", "Hungary",
                "Iceland", "India", "Indonesia", "Ireland", "Israel", "Italy", "Japan", "Latvia",
                "Lithuania", "Luxembourg", "Malaysia", "Mexico", "Netherlands", "New Zealand",
                "Norway", "Peru", "Philippines", "Poland", "Portugal", "Romania", "Serbia",
                "Singapore", "Slovakia", "Slovenia", "South Africa", "South Korea", "Spain",
                "Sweden", "Switzerland", "Taiwan", "Thailand", "Turkey", "Ukraine",
                "United Arab Emirates", "United Kingdom", "United States", "Vietnam"]})
        self._json(404, {"error": "not found"})

    def do_POST(self):
        if not self._authorized():
            return
        try:
            n = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            return self._json(400, {"error": "Content-Length không hợp lệ"})
        if n < 0 or n > MAX_BODY:
            return self._json(413, {"error": "payload quá lớn (tối đa 1 MiB)"})
        try:
            body = json.loads(self.rfile.read(n).decode() or "{}")
        except Exception as e:  # noqa: BLE001
            return self._json(400, {"error": f"json lỗi: {e}"})
        if self.path == "/api/save":
            errs = validate(body)
            if errs:
                return self._json(400, {"error": "; ".join(errs)})
            st = normalise(body)
            save_state(st)
            return self._json(200, {"ok": True, "services": st["services"], "apply": apply_state(st)})
        if self.path == "/api/egress/create":
            r = egress_mod.create_egress(body.get("name"), body.get("provider"), body.get("country"),
                                         wg_config=body.get("wg_config"))
            return self._json(200 if r.get("ok") else 400, r)
        if self.path == "/api/egress/wg-update":
            r = egress_mod.update_egress_wg(body.get("name"), body.get("wg_config"))
            return self._json(200 if r.get("ok") else 400, r)
        if self.path == "/api/egress/delete":
            st = load_state()
            r = egress_mod.delete_egress((body.get("name") or "").strip().lower(), st.get("services", []))
            if r.get("ok"):
                r["apply"] = apply_state(st)
            return self._json(200 if r.get("ok") else 400, r)
        if self.path == "/api/verify":
            if not VERIFY_SEM.acquire(blocking=False):
                return self._json(429, {"error": "đang có nhiều yêu cầu verify, thử lại sau",
                                        "ok": False, "checks": []})
            try:
                return self._json(200, verify_service(body))
            except Exception as e:  # noqa: BLE001
                return self._json(500, {"error": str(e), "ok": False, "checks": []})
            finally:
                VERIFY_SEM.release()
        self._json(404, {"error": "not found"})


if __name__ == "__main__":
    if not RELAY_IP:
        sys.exit("thiếu RELAY_IP — đặt trong panel.env (hoặc biến môi trường RELAY_IP)")
    ThreadingHTTPServer((PANEL_HOST, PORT), Handler).serve_forever()
