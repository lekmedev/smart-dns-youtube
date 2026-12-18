# Smart-DNS: chọn domain đi qua VPN theo quốc gia

Thiết bị (TV, điện thoại, console) **chỉ cần đổi DNS server** là request tới các domain chỉ định
(ở đây: YouTube) đi ra bằng IP của một quốc gia khác. Không cần cài app, không cần proxy trên
từng máy.

Hỗ trợ:

- **nhiều nhóm domain, mỗi nhóm một VPN/quốc gia riêng** (ví dụ YouTube → Albania, `xamvn.com`
  → Singapore);
- **Private DNS (DoT + DoH)** tự host trên chính VPS — điện thoại nhập một hostname là dùng được
  mọi nơi thay vì phải trỏ DNS vào IP LAN;
- **chặn quảng cáo** bằng cách chuyển tiếp domain không thuộc smart-DNS sang Cloudflare Gateway
  (Zero Trust DNS location) — xem [`docs/adblock.md`](docs/adblock.md).

## Ý tưởng

DNS chỉ đổi tên thành IP, không chuyển traffic. Cách hoạt động thật:

1. DNS trả về **IP của relay** cho các domain cần chuyển hướng.
2. Relay listen `:443`, đọc **SNI** trong ClientHello rồi nối thẳng tới host thật **qua tunnel
   VPN của quốc gia đã chọn** — SNI passthrough, không giải mã TLS, không cần chứng chỉ.

Đây đúng là cách các dịch vụ "Smart DNS" thương mại làm.

```
TV ──DNS──> dnsmasq (LAN, hoặc DoT/DoH) ──> "youtube.com = <RELAY_IP>"
   │
   └──TLS:443──> Traefik (VPS) ──HostSNIRegexp youtube──> nginx stream relay
                                                           │ (netns của tunnel)
                                                           └──> VPN <country> ──> YouTube

Thêm nhóm khác: cùng RELAY_IP:443, Traefik đọc SNI rồi đẩy tới relay của nhóm đó.
```

## Thành phần

| File | Việc |
|---|---|
| `compose/creek-vpn-egress.yml` | Gluetun tunnel tới quốc gia đích + nginx SNI relay chạy trong netns của tunnel |
| `compose/multi-egress.yml` | Ví dụ 2 egress (albania + singapore) — pattern để nhân bản |
| `compose/nas-dns.yml` | dnsmasq làm DNS server cho thiết bị trong LAN |
| `compose/private-dns-doh.yml` | DoH server (HTTP thường, sau Traefik) |
| `compose/cf-gateway-doh.yml` | dnsproxy → Cloudflare Gateway DoH (chặn quảng cáo cho phần domain không chuyển hướng) |
| `config/dnsmasq-relay.conf` | DNS đặt trên host relay (khi port 53 mở) |
| `config/dnsmasq-lan.conf` | DNS đặt trên máy trong LAN (khi VPS bị chặn 53) |
| `config/sniproxy.conf` | nginx stream: đọc SNI, dial qua tunnel |
| `config/doh-server.conf` | template cấu hình doh-server |
| `config/vpn-sg.env.example` | override `SERVER_COUNTRIES` cho egress thứ 2 |
| `traefik/dynamic-tcp.tmpl` | template TCP router `HostSNIRegexp` + `tls.passthrough` (render ra 1 router/nhóm) |
| `traefik/dynamic-private-dns.tmpl` | template router DoT (:853) + DoH (/dns-query) |
| `traefik/traefik-static-dot.tmpl` | snippet entrypoint `dot` + publish port 853 |
| `scripts/render.sh` | render mọi config từ `.env` vào `build/` |
| `scripts/pia-wg-config.sh` | lấy WireGuard config của PIA cho 1 region (Gluetun không có native PIA WG) |
| `scripts/verify.sh` | kiểm chứng chuỗi smart-DNS (exit country, SNI relay, cert, geo của service) |
| `scripts/verify-private-dns.sh` | kiểm chứng DoT + DoH (DNS record, cert, query thật, GET/POST) |
| `panel/` | web UI gán domain vào egress có sẵn (albania / singapore / direct), tự render dnsmasq + Traefik và verify |

## Cài đặt

```bash
git clone <repo> && cd <repo>
cp .env.example .env && $EDITOR .env      # RELAY_IP, LAN_DNS_IP, SNI_BACKEND, DOMAINS, ...
./scripts/render.sh                       # -> build/*.conf, build/traefik-*.yml

# 1) VPS: tunnel + relay (cùng stack với gluetun)
docker compose -f compose/creek-vpn-egress.yml up -d

# 2) Traefik: gộp build/traefik-dynamic-tcp.yml vào dynamic config (file provider)
#    file provider watch: true thì tự reload — nhưng xem pitfall inode bên dưới

# 3) DNS cho thiết bị trong LAN
docker compose -f compose/nas-dns.yml up -d

# 4) Kiểm chứng
./scripts/verify.sh
```

Sau đó đặt DNS của TV/điện thoại = `LAN_DNS_IP`.

### Thêm nhóm domain thứ hai (VPN khác)

Xem chi tiết [`docs/multi-egress.md`](docs/multi-egress.md). Tóm tắt: khai báo `EXTRA_GROUPS` +
`<TÊN>_DOMAINS` + `<TÊN>_BACKEND` trong `.env`, `./scripts/render.sh`, thêm tunnel + relay + port
publish mới (xem `compose/multi-egress.yml`).

### Private DNS (DoT + DoH) — dùng ngoài LAN

Xem chi tiết [`docs/private-dns.md`](docs/private-dns.md). Tóm tắt:

```bash
# .env: PRIVATE_DNS_HOST=dns.example.com (A record → RELAY_IP, DNS-only, KHÔNG proxy CF)
./scripts/render.sh
# Traefik: thêm entrypoint dot :853 (traefik/traefik-static-dot.tmpl), publish 853
#          gộp build/traefik-dynamic-private-dns.yml vào dynamic config
docker compose -f compose/private-dns-doh.yml up -d
./scripts/verify-private-dns.sh
```

Client: Android → DNS riêng tư `dns.example.com`; Chrome → `https://dns.example.com/dns-query`.

### Chặn quảng cáo (Cloudflare Gateway)

Xem [`docs/adblock.md`](docs/adblock.md). Tóm tắt: `CF_GATEWAY_DOH=https://<id>.cloudflare-gateway.com/dns-query`,
`UPSTREAM_DNS="127.0.0.1#5053"`, `docker compose --env-file .env -f compose/cf-gateway-doh.yml up -d`,
restart dnsmasq. Chỉ để **một** upstream trong dnsmasq.

## Kiểm chứng (bắt buộc trước khi báo xong)

```bash
./scripts/verify.sh               # chuỗi smart-DNS
./scripts/verify-private-dns.sh   # DoT + DoH (nếu dùng)
```

Kiểm tay nhanh:

```bash
nslookup www.youtube.com <LAN_DNS_IP>            # phải trả RELAY_IP
curl -s -m 25 --resolve www.youtube.com:443:<RELAY_IP> https://www.youtube.com/ -o /dev/null -w '%{http_code}\n'
echo | openssl s_client -connect <RELAY_IP>:443 -servername www.youtube.com 2>/dev/null \
  | openssl x509 -noout -subject                  # cert của chính site, KHÔNG phải cert của bạn
curl -s -m 25 --resolve www.youtube.com:443:<RELAY_IP> https://www.youtube.com/ | grep -o '"gl":"[A-Z]*"'
```

`"gl"` là quốc gia **YouTube** nhận — đây mới là bằng chứng; IP API bên thứ ba chỉ để tham khảo.

## Auto mode: classifier DNS + SNI router (không cần liệt kê domain)

Bật **Auto** cho một service trong panel (`"auto": "youtube"` trong `state.json`) thì panel
**không** sinh `address=/domain/RELAY_IP` tĩnh nữa. Thay vào đó:

1. `classifier.py` (DNS, `127.0.0.1:5054`) nằm giữa dnsmasq và cf-doh-proxy. Nó soi **tên truy
   vấn** và **chuỗi CNAME** trong câu trả lời; khớp ruleset (geosite:youtube của v2fly, tự fetch
   + cache 24h, kèm builtin) thì trả `A = RELAY_IP` (và rỗng cho AAAA/HTTPS để client dùng A).
   Domain lạ như `rr12---sn-xxx.googlevideo.com` hay `yt3.ggpht.com` được route **ngay từ
   request đầu** — hết cảnh thiếu domain.
2. Traefik có TCP router catch-all (`sni-catchall`, `priority: 1`) bắt mọi SNI trừ host Traefik
   tự kết thúc TLS (`SNI_ROUTER_EXCLUDE`, mặc định `8biz\.net|weup\.edu\.vn`) → `sni-router`.
3. `snirouter.py` (`172.17.0.1:9451`) đọc SNI, tra `state.json` (service thường theo `domains`,
   service auto theo ruleset), rồi nối vào **relay của egress** (vd `172.17.0.1:9444`) hoặc dial
   thẳng `sni:443` nếu direct.

Điều kiện tiên quyết: service auto phải có `egress != direct` — nếu để `direct`, classifier trả
DNS thật (passthrough) và traffic không đi qua relay.

Cài đặt (creek): `classifier/` → `~/apps/smart-dns-classifier/`, 2 unit trong
`classifier/systemd/` → `~/.config/systemd/user/`, `dnsmasq` dùng `server=127.0.0.1#5054`,
ufw mở `172.18.0.0/16 → 172.17.0.1:9451/tcp` (Traefik bridge → sni-router; port không publish
nên bị INPUT drop nếu thiếu rule). NAS chạy `python:3.12-alpine --network host` cùng script,
`config.env` trỏ `STATE_FILE=/app/state.json`, `CLASSIFIER_UPSTREAM=127.0.0.1:5053`; panel đẩy
`state.json` sang `NAS_STATE_FILE` mỗi lần lưu.

Kiểm chứng: `dig @127.0.0.1 rr1---sn-abc.googlevideo.com` → `RELAY_IP`;
`curl --resolve www.youtube.com:443:<RELAY_IP> https://www.youtube.com/` → 200 + `"gl":"US"`;
`curl --resolve example.com:443:<RELAY_IP> https://example.com/` → 200 (router dial thẳng);
`https://smartdns.8biz.net` vẫn 302/200 (catch-all không đè host local); journal
`smart-dns-snirouter` in `sni=... egress=... -> backend`.

## Domain set cho YouTube

```
youtube.com  youtu.be  youtube-nocookie.com  googlevideo.com
ytimg.com  yt3.ggpht.com  yt4.ggpht.com  youtubei.googleapis.com
```

Thiếu `googlevideo.com` thì trang load từ quốc gia đích nhưng **luồng video vẫn đi từ IP nhà**.
Bằng chứng đúng: URL `videoplayback` chứa `ip=<exit-ip>` của tunnel.

## Giới hạn đã biết

- **Resolver công cộng bên trong netns của provider có thể chết.** `resolver 1.1.1.1` trong nginx
  stream timeout khi egress là PIA → mọi request trả `000` dù tunnel vẫn healthy. Dùng DNS nội bộ
  của gluetun (`resolver 127.0.0.1`), nó proxy qua DoT và luôn thông.
- **Location "virtual" không phải quốc gia service thấy.** Albania của Surfshark host ở Croatia:
  `ip-api`/`ipwho.is` nói AL, Cloudflare/ipinfo nói HR, YouTube trả `GL=US` vì không có catalogue
  Albania. Luôn kiểm tra geo của chính service trước khi hứa "mở khoá nội dung nước X".
- **QUIC (UDP 443) không qua relay** → client thử rồi fallback TCP, chậm ~1s lúc mở video.
- **Toàn bộ băng thông media chảy qua VPS relay** — video là lưu lượng thật.
- **Nhiều VPS chặn inbound 53** (chống open resolver) → DNS phải nằm ở máy trong LAN, trả về IP VPS.
- **`network_mode: service:<vpn>`** gắn với netns chứ không phải tên: recreate tunnel thì phải
  recreate luôn relay trong cùng lệnh, nếu không relay giữ netns đã chết và mọi request trả `000`.
- **dnsmasq mặc định `local-service`** chỉ trả lời subnet nối trực tiếp → client qua tailnet bị drop
  im lặng. Dùng `listen-address=` + `bind-interfaces`.
- **DNS không định tuyến**: thiết bị vẫn phải kết nối được tới `RELAY_IP:443`.
- **Firewall hai lớp cho Private DNS**: `DOCKER-USER` (thường chỉ mở 80/443) phải thêm 853; và
  INPUT/UFW phải cho subnet container query `DOCKER_GATEWAY:53` TCP+UDP. Chi tiết + triệu chứng
  trong [`docs/private-dns.md`](docs/private-dns.md).
- **Sửa dynamic config của Traefik có thể không có tác dụng** nếu file bị ghi bằng cách tạo inode
  mới (bind-mount đơn giữ inode cũ) → restart/recreate Traefik. Xem `docs/private-dns.md`.

## Panel quản lý (tuỳ chọn)

`panel/` là UI nhỏ: thêm/sửa service (tên + danh sách domain), chọn `albania` / `singapore` /
`direct`, bấm Lưu → panel ghi dnsmasq (host + NAS nếu khai báo), restart dnsmasq, cập nhật router
TCP Traefik; nút Kiểm chứng chạy DNS → HTTP → exit IP.

Không cần sửa code khi mang sang máy khác: `cp panel/panel.env.example panel/panel.env` rồi điền
`RELAY_IP`, `HOST_CONF`, `TRAEFIK_DYN`, (tuỳ chọn) `DOT_HOST`, `NAS_HOST`; khai báo egress có sẵn
trong `panel/builtin-egresses.json` (mẫu: `builtin-egresses.example.json`); copy
`panel/smart-dns-panel.service` vào `~/.config/systemd/user/` (dùng `%h`). Thiếu `state.json`
panel tự tạo rỗng, thiếu `NAS_HOST` thì bỏ qua bước NAS. Xem [`panel/README.md`](panel/README.md).

## Đổi quốc gia

Xem [`docs/change-country.md`](docs/change-country.md).
PIA (WireGuard qua API, vì Gluetun không hỗ trợ native): [`docs/pia-wireguard.md`](docs/pia-wireguard.md).

## Đã thử với 2 nhà cung cấp, Albania

| Provider | Exit IP Albania thật? | YouTube `gl` |
|---|---|---|
| Surfshark (`al-tia`, location "virtual") | Không — `ipinfo`/Cloudflare đọc là `HR` | `US` |
| PIA (`31.171.155.x`, Keminet Tirana) | Có — mọi geo DB đều `AL` | `US` |

YouTube không vận hành ở Albania → không có catalogue Albania, fallback US. Muốn nội dung nước X
thì phải chọn nước mà service đó thật sự phục vụ.

## Ghi chú triển khai thực tế

Bản đang chạy: xem `AGENTS.md` (đường dẫn file live, tên container, các bẫy đã gặp).
