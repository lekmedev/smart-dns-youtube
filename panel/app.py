#!/usr/bin/env python3
"""Smart-DNS panel — gán domain vào egress (VPN) hoặc direct.

Mức A: quản lý assignment cho các egress có sẵn (albania / singapore / direct).
Sửa state.json -> render dnsmasq (creek + NAS) + Traefik tcp routers -> reload.

Chạy: python3 app.py  (systemd user unit smart-dns-panel.service, port 8290)
"""
import json
import os
import re
import subprocess
import sys
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import config  # noqa: E402
import egress as egress_mod  # noqa: E402

STATE_FILE = config.STATE_FILE
TPL_DIR = config.TPL_DIR
HOST_CONF = config.HOST_CONF
DNSMASQ_CONTAINER = config.DNSMASQ_CONTAINER
TRAEFIK_DYN = config.TRAEFIK_DYN
NAS_HOST = config.NAS_HOST
NAS_CONF = config.NAS_CONF
NAS_RESTART_CMD = config.NAS_RESTART_CMD

RELAY_IP = config.RELAY_IP
DOCKER_GATEWAY = config.DOCKER_GATEWAY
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
        if not doms:
            errs.append(f"{name or i+1}: chưa có domain")
        for d in doms:
            d = d.strip().lower()
            if not re.fullmatch(r"[a-z0-9]([a-z0-9.-]*[a-z0-9])?", d):
                errs.append(f"{name or i+1}: domain '{d}' không hợp lệ")
            elif d in seen:
                errs.append(f"domain '{d}' bị trùng")
            seen.add(d)
    return errs


def normalise(state):
    out = []
    for s in state["services"]:
        out.append({
            "name": s["name"].strip(),
            "egress": s["egress"],
            "domains": [d.strip().lower() for d in s["domains"] if d.strip()],
        })
    return {"services": out}


def address_lines(state, indent=""):
    lines = []
    for s in state["services"]:
        if s["egress"] == "direct":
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
        if eg == "direct":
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
    rc, out, err = sh(f"docker restart {DNSMASQ_CONTAINER}", timeout=60)
    return rc == 0, (err or out)


def write_nas_dnsmasq(state):
    if not NAS_HOST:
        return True, "bỏ qua (NAS_HOST trống)"
    content = render_dnsmasq(state, "dnsmasq-nas.conf")
    remote = (
        f"cp {NAS_CONF} {NAS_CONF}.bak-panel-$(date +%Y%m%d-%H%M%S) 2>/dev/null; "
        f"cat > {NAS_CONF} && {NAS_RESTART_CMD}"
    )
    rc, out, err = sh(f"ssh -o ConnectTimeout=10 -o BatchMode=yes {NAS_HOST} '{remote}'",
                      timeout=90, input_text=content)
    return rc == 0, (err or out)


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


def dns_ips(domain):
    rc, out, _ = sh(f"dig +short +time=3 +tries=1 @127.0.0.1 {domain} A", timeout=15)
    return [x for x in out.splitlines() if re.fullmatch(r"[0-9.]+", x.strip())]


def http_code(domain, via_relay):
    if via_relay:
        cmd = (f"curl -s -m 20 -o /dev/null -w '%{{http_code}}' "
               f"--resolve {domain}:443:{RELAY_IP} https://{domain}/ "
               f"-A 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
               f"(KHTML, like Gecko) Chrome/131.0 Safari/537.36'")
    else:
        cmd = (f"curl -s -m 20 -o /dev/null -w '%{{http_code}}' https://{domain}/ "
               f"-A 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
               f"(KHTML, like Gecko) Chrome/131.0 Safari/537.36'")
    rc, out, _ = sh(cmd, timeout=30)
    return out.strip() or "000"


def exit_geo(container):
    if not container:
        return None
    rc, out, _ = sh(
        f"docker exec {container} wget -qO- -T 8 https://ipinfo.io/json", timeout=25)
    try:
        d = json.loads(out)
        return {"ip": d.get("ip"), "country": d.get("country"), "city": d.get("city")}
    except Exception:  # noqa: BLE001
        return {"ip": None, "country": None, "city": None, "error": out[:200]}


def verify_service(svc):
    domains = svc.get("domains") or []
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


PAGE = """<!doctype html>
<html lang="vi"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Smart-DNS · creek</title>
<style>
*{box-sizing:border-box}
:root{color-scheme:dark}
body{margin:0;font-family:-apple-system,BlinkMacSystemFont,"Segoe UI",Inter,Roboto,sans-serif;background:#0b0c10;color:#e8eaf0}
header{padding:22px 28px;border-bottom:1px solid #1c1e26;display:flex;align-items:center;justify-content:space-between;gap:16px}
h1{font-size:18px;margin:0;font-weight:600;letter-spacing:-.02em}
.sub{color:#8b90a0;font-size:12.5px;margin-top:3px}
main{padding:22px 28px;max-width:1100px;margin:0 auto}
table{width:100%;border-collapse:collapse;font-size:13.5px}
th{text-align:left;color:#8b90a0;font-weight:500;font-size:12px;padding:8px 8px;border-bottom:1px solid #1c1e26}
td{padding:8px 8px;border-bottom:1px solid #15161c;vertical-align:top}
input,select{background:#12141a;color:#e8eaf0;border:1px solid #262a36;border-radius:8px;padding:7px 9px;font-size:13px;width:100%}
input:focus,select:focus{outline:none;border-color:#4d68d8}
button{background:#4d68d8;border:0;color:#fff;border-radius:8px;padding:8px 14px;font-size:13px;font-weight:600;cursor:pointer}
button.ghost{background:#171a22;border:1px solid #2a2e3c;color:#c9cdd8;font-weight:500}
button.danger{background:#3a1d22;border:1px solid #5b2831;color:#ff9aa5;font-weight:500}
button:hover{filter:brightness(1.1)}
.bar{display:flex;gap:10px;align-items:center;margin:18px 0}
.msg{font-size:12.5px;color:#9aa0b0;white-space:pre-wrap}
.ok{color:#6ee7a8}.bad{color:#ff8a8a}
.chip{display:inline-block;padding:2px 8px;border-radius:99px;font-size:11px;background:#161922;border:1px solid #262a36;color:#9aa0b0}
.result{font-size:12px;margin-top:6px;line-height:1.5}
.dom{color:#8b90a0;font-size:12px}
footer{padding:14px 28px;color:#5d6272;font-size:11.5px;border-top:1px solid #1c1e26;margin-top:30px}
</style></head><body>
<header>
  <div><h1>Smart-DNS · định tuyến domain qua VPN</h1>
  <div class="sub">DNS trả IP relay cho domain được chọn; Traefik đọc SNI rồi đẩy qua tunnel của nhóm. Domain để <b>direct</b> đi thẳng (vẫn qua Cloudflare Gateway lọc quảng cáo).</div></div>
  <span class="chip">__CHIP__</span>
</header>
<main>
  <table><thead><tr>
    <th style="width:170px">Tên</th><th>Domain (cách nhau bởi dấu phẩy, mỗi dòng 1 service)</th><th style="width:230px">Đi qua</th><th style="width:170px"></th>
  </tr></thead><tbody id="rows"></tbody></table>
  <div class="bar">
    <button class="ghost" onclick="addRow()">+ Thêm dịch vụ</button>
    <button onclick="save()">Lưu &amp; áp dụng</button>
    <span class="msg" id="msg"></span>
  </div>
  <div class="msg">Ghi chú: lưu sẽ ghi dnsmasq creek + NAS, restart yt-dns cả hai, cập nhật router Traefik. Kiểm chứng chạy DNS → HTTP → exit IP của tunnel.</div>

  <h2 style="font-size:15px;margin:34px 0 6px;font-weight:600">Egress (tunnel VPN)</h2>
  <div class="msg" style="margin-bottom:12px">__EGRESS_NOTE__</div>
  <table><thead><tr><th>Tên</th><th>Nhãn</th><th style="width:150px">Provider</th><th style="width:180px">Trạng thái</th><th style="width:110px"></th></tr></thead><tbody id="egrows"></tbody></table>
  <div class="bar" style="flex-wrap:wrap">
    <input id="egName" placeholder="tên (a-z, 0-9, -)" style="width:170px">
    <select id="egProvider" style="width:210px" onchange="loadCountries()">
      <option value="pia">PIA</option>
      <option value="surfshark">Surfshark</option>
      <option value="wg">WireGuard config (dán vào)</option>
    </select>
    <input id="egCountry" list="egCountryList" placeholder="quốc gia (vd Japan)" style="width:230px">
    <datalist id="egCountryList"></datalist>
    <button onclick="createEgress()">+ Tạo egress</button>
    <span class="msg" id="egMsg"></span>
  </div>
  <div id="egWgWrap" style="display:none;margin:0 0 18px">
    <div class="msg" style="margin-bottom:6px">Dán nguyên nội dung file <code>.conf</code> của WireGuard (<code>[Interface]</code> PrivateKey/Address + <code>[Peer]</code> PublicKey/Endpoint, PresharedKey nếu có). Ô "quốc gia" phía trên là nhãn tuỳ chọn.</div>
    <textarea id="egWg" rows="9" spellcheck="false" placeholder="[Interface]&#10;PrivateKey = ...&#10;Address = 10.x.x.x/32&#10;&#10;[Peer]&#10;PublicKey = ...&#10;Endpoint = host:port&#10;AllowedIPs = 0.0.0.0/0" style="width:100%;background:#12141a;color:#e8eaf0;border:1px solid #262a36;border-radius:8px;padding:9px;font-size:12.5px;font-family:ui-monospace,SFMono-Regular,Menlo,monospace;resize:vertical"></textarea>
  </div>

  <h2 style="font-size:15px;margin:26px 0 6px;font-weight:600">Cập nhật WireGuard cho egress có sẵn</h2>
  <div class="msg" style="margin-bottom:8px">Dán config mới (vd gia hạn/đổi server/key) rồi Cập nhật — panel ghi lại <code>vpn.env</code>, recreate tunnel + relay và chờ healthy. Không cần xoá/tạo lại egress.</div>
  <div class="bar" style="flex-wrap:wrap;margin-top:0">
    <input id="upName" placeholder="tên egress (vd jp)" style="width:170px">
    <button onclick="updateWg()">Cập nhật WG</button>
    <span class="msg" id="upMsg"></span>
  </div>
  <textarea id="upWg" rows="6" spellcheck="false" placeholder="[Interface] ... [Peer] ..." style="width:100%;background:#12141a;color:#e8eaf0;border:1px solid #262a36;border-radius:8px;padding:9px;font-size:12.5px;font-family:ui-monospace,SFMono-Regular,Menlo,monospace;resize:vertical"></textarea>
</main>
<footer>smart-dns-panel · dữ liệu: ~/apps/smart-dns-panel/state.json · dnsmasq: ~/apps/yt-albania + NAS:/volume1/docker/yt-dns</footer>
<script>
let EGRESSES = {};
async function load(){
  const r = await fetch('/api/state'); const d = await r.json();
  EGRESSES = d.egresses; render(d.services);
}
function render(services){
  const tb = document.getElementById('rows'); tb.innerHTML='';
  services.forEach(s => tb.appendChild(row(s)));
}
function row(s){
  const tr = document.createElement('tr');
  const tdName = document.createElement('td');
  const inp = document.createElement('input'); inp.value = s.name || ''; inp.placeholder='YouTube';
  tdName.appendChild(inp);
  const tdDom = document.createElement('td');
  const ta = document.createElement('textarea'); ta.rows = 2; ta.style.cssText='width:100%;background:#12141a;color:#e8eaf0;border:1px solid #262a36;border-radius:8px;padding:7px 9px;font-size:13px;font-family:inherit;resize:vertical';
  ta.value = (s.domains||[]).join(', '); ta.placeholder='youtube.com, youtu.be, ...';
  tdDom.appendChild(ta);
  const tdEg = document.createElement('td');
  const sel = document.createElement('select');
  Object.entries(EGRESSES).forEach(([k,v])=>{ const o=document.createElement('option'); o.value=k; o.textContent=v.label; sel.appendChild(o); });
  sel.value = s.egress || 'direct';
  tdEg.appendChild(sel);
  const tdAct = document.createElement('td');
  const bV = document.createElement('button'); bV.className='ghost'; bV.textContent='Kiểm chứng';
  bV.onclick = ()=> verify({name:inp.value, egress:sel.value, domains:parseDomains(ta.value)}, tr);
  const bD = document.createElement('button'); bD.className='danger'; bD.textContent='Xoá'; bD.style.marginLeft='6px';
  bD.onclick = ()=> tr.remove();
  tdAct.appendChild(bV); tdAct.appendChild(bD);
  tr.append(tdName, tdDom, tdEg, tdAct);
  const tdRes = document.createElement('td'); tdRes.colSpan = 4; tdRes.className='result'; tr.appendChild(tdRes);
  return tr;
}
function parseDomains(v){ return v.split(/[,\\s]+/).map(x=>x.trim().toLowerCase()).filter(Boolean); }
function addRow(){ document.getElementById('rows').appendChild(row({name:'', domains:[], egress:'direct'})); }
function collect(){
  const rows = [...document.querySelectorAll('#rows tr')].filter(tr=>tr.children.length>=4 && tr.querySelector('select'));
  return rows.map(tr=>({
    name: tr.children[0].querySelector('input').value,
    domains: parseDomains(tr.children[1].querySelector('textarea').value),
    egress: tr.children[2].querySelector('select').value
  }));
}
async function save(){
  const msg = document.getElementById('msg');
  const svcs = collect();
  if(svcs.length===0 && !confirm('Không có service nào trong bảng — lưu sẽ XOÁ toàn bộ định tuyến. Tiếp tục?')) return;
  msg.textContent = 'Đang áp dụng...'; msg.className='msg';
  const r = await fetch('/api/save',{method:'POST',headers:{'content-type':'application/json'},body:JSON.stringify({services:svcs})});
  const d = await r.json();
  if(!r.ok){ msg.textContent = 'Lỗi: ' + (d.error||JSON.stringify(d)); msg.className='msg bad'; return; }
  msg.textContent = 'Đã lưu. ' + JSON.stringify(d.apply);
  msg.className = 'msg ' + (Object.values(d.apply).every(x=>x.ok) ? 'ok' : 'bad');
}
async function verify(svc, tr){
  const td = tr.children[4];
  td.textContent = 'Đang kiểm chứng...';
  const r = await fetch('/api/verify',{method:'POST',headers:{'content-type':'application/json'},body:JSON.stringify(svc)});
  const d = await r.json();
  let html = '';
  (d.checks||[]).forEach(c=>{
    html += `<div>${c.domain}: DNS ${c.dns.join(',')||'∅'} <span class="${c.dns_ok?'ok':'bad'}">${c.dns_ok?'OK':'SAI'}</span> · HTTP ${c.http} <span class="${c.http_ok?'ok':'bad'}">${c.http_ok?'OK':'LỖI'}</span></div>`;
  });
  if(d.exit) html += `<div>Exit: ${d.exit.ip||'?'} ${d.exit.country||''} ${d.exit.city||''}</div>`;
  html += `<div class="${d.ok?'ok':'bad'}">${d.ok?'✓ Đạt':'✗ Không đạt'}</div>`;
  td.innerHTML = html;
}
async function loadCountries(){
  const p = document.getElementById('egProvider').value;
  const wrap = document.getElementById('egWgWrap');
  if(wrap) wrap.style.display = (p === 'wg') ? 'block' : 'none';
  if(p === 'wg') return;
  const r = await fetch('/api/countries?provider='+p); const d = await r.json();
  const dl = document.getElementById('egCountryList'); dl.innerHTML='';
  (d.countries||[]).forEach(c=>{ const o=document.createElement('option'); o.value=c; dl.appendChild(o); });
}
async function loadEgresses(){
  const r = await fetch('/api/egresses'); const d = await r.json();
  const tb = document.getElementById('egrows'); tb.innerHTML='';
  d.egresses.forEach(e=>{
    const tr = document.createElement('tr');
    const st = e.status === 'healthy' ? `<span class="ok">healthy</span>` : `<span class="bad">${e.status}</span>`;
    const exit = e.exit && e.exit.ip ? ` · ${e.exit.ip} ${e.exit.country||''} ${e.exit.city||''}` : '';
    tr.innerHTML = `<td>${e.name}</td><td>${e.label}</td><td>${e.provider}</td><td>${st}${exit}</td>`;
    const td = document.createElement('td');
    const b = document.createElement('button'); b.className='danger'; b.textContent='Xoá';
    b.onclick = async ()=>{
      if(!confirm('Xoá egress '+e.name+'? Tunnel + relay sẽ bị gỡ.')) return;
      const rr = await fetch('/api/egress/delete',{method:'POST',headers:{'content-type':'application/json'},body:JSON.stringify({name:e.name})});
      const dd = await rr.json();
      const m = document.getElementById('egMsg');
      m.textContent = dd.ok ? 'Đã xoá '+e.name : ('Lỗi: '+(dd.error||JSON.stringify(dd)));
      m.className = 'msg ' + (dd.ok?'ok':'bad');
      loadEgresses(); load();
    };
    td.appendChild(b);
    if(e.managed){
      const bu = document.createElement('button'); bu.className='ghost'; bu.textContent='Sửa WG'; bu.style.marginRight='6px';
      bu.onclick = ()=>{ document.getElementById('upName').value = e.name; const ta=document.getElementById('upWg'); ta.focus(); ta.scrollIntoView({block:'center'}); };
      td.insertBefore(bu, b);
    }
    tr.appendChild(td);
    tb.appendChild(tr);
  });
}
async function createEgress(){
  const m = document.getElementById('egMsg');
  const prov = document.getElementById('egProvider').value;
  const body = {name:document.getElementById('egName').value, provider:prov, country:document.getElementById('egCountry').value};
  if(prov === 'wg') body.wg_config = document.getElementById('egWg').value;
  m.textContent = 'Đang tạo tunnel (có thể 30-60s)...'; m.className='msg';
  const r = await fetch('/api/egress/create',{method:'POST',headers:{'content-type':'application/json'},body:JSON.stringify(body)});
  const d = await r.json();
  if(d.ok){ m.textContent = 'Đã tạo '+body.name+' — exit '+(d.exit?d.exit.ip+' '+d.exit.country:'?'); m.className='msg ok'; document.getElementById('egName').value=''; document.getElementById('egCountry').value=''; if(prov==='wg') document.getElementById('egWg').value=''; }
  else { m.textContent = 'Lỗi: '+(d.error||JSON.stringify(d)); m.className='msg bad'; }
  loadEgresses(); load();
}
async function updateWg(){
  const m = document.getElementById('upMsg');
  const name = document.getElementById('upName').value.trim();
  const cfg = document.getElementById('upWg').value;
  if(!name){ m.textContent='Nhập tên egress cần cập nhật.'; m.className='msg bad'; return; }
  if(!cfg.trim()){ m.textContent='Dán config WireGuard mới vào ô dưới.'; m.className='msg bad'; return; }
  m.textContent = 'Đang cập nhật + recreate tunnel (có thể 30-60s)...'; m.className='msg';
  const r = await fetch('/api/egress/wg-update',{method:'POST',headers:{'content-type':'application/json'},body:JSON.stringify({name:name, wg_config:cfg})});
  const d = await r.json();
  if(d.ok){ m.textContent = 'Đã cập nhật '+name+' — exit '+(d.exit?d.exit.ip+' '+d.exit.country:'?'); m.className='msg ok'; document.getElementById('upWg').value=''; }
  else { m.textContent = 'Lỗi: '+(d.error||JSON.stringify(d)); m.className='msg bad'; }
  loadEgresses(); load();
}
load(); loadEgresses(); loadCountries();
</script></body></html>
"""


class Handler(BaseHTTPRequestHandler):
    server_version = "smartdnspanel"
    sys_version = ""

    def log_message(self, fmt, *args):
        pass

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
        return (PAGE.replace("__CHIP__", f"{DOT_HOST or 'smart-dns'} · {RELAY_IP or '?'}")
                    .replace("__EGRESS_NOTE__", note))

    def do_GET(self):
        if self.path in ("/", "/index.html"):
            return self._send(200, self._page(), "text/html; charset=utf-8")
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
        try:
            n = int(self.headers.get("Content-Length") or 0)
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
            try:
                return self._json(200, verify_service(body))
            except Exception as e:  # noqa: BLE001
                return self._json(500, {"error": str(e), "ok": False, "checks": []})
        self._json(404, {"error": "not found"})


if __name__ == "__main__":
    if not RELAY_IP:
        sys.exit("thiếu RELAY_IP — đặt trong panel.env (hoặc biến môi trường RELAY_IP)")
    ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()
