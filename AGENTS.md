# AGENTS.md — bản đồ repo cho AI agent

Repo này là **cấu hình + quy trình** cho smart-DNS chọn domain đi qua VPN theo quốc gia, kèm
Private DNS (DoT/DoH) tự host. Không có app runtime; mọi thứ chạy bằng Docker.

## Bản đồ

```
README.md                          tổng quan + cách cài + giới hạn
.env.example                       mọi biến cần đặt (chép thành .env)
compose/creek-vpn-egress.yml       gluetun tunnel + nginx SNI relay (cùng netns)
compose/multi-egress.yml           ví dụ 2 egress (albania + singapore)
compose/nas-dns.yml                dnsmasq cho thiết bị trong LAN
compose/private-dns-doh.yml        DoH server (HTTP thường sau Traefik)
compose/cf-gateway-doh.yml         dnsproxy -> Cloudflare Gateway DoH (adblock upstream)
config/dnsmasq-lan.conf            template DNS ở LAN (render.sh thay placeholder)
config/dnsmasq-relay.conf          template DNS ở host relay
config/sniproxy.conf               nginx stream đọc SNI, dial qua tunnel
config/doh-server.conf             template doh-server
config/vpn-sg.env.example          override country cho egress thứ 2
traefik/dynamic-tcp.tmpl           template TCP router HostSNIRegexp + tls.passthrough
traefik/dynamic-private-dns.tmpl   template router DoT (:853) + DoH (/dns-query)
traefik/traefik-static-dot.tmpl    snippet entrypoint dot + publish 853
scripts/render.sh                  .env + template -> build/
scripts/verify.sh                  5 chặng kiểm chứng smart-DNS, exit != 0 nếu sai
scripts/verify-private-dns.sh      5 chặng kiểm chứng DoT/DoH
docs/change-country.md             đổi nước, custom WireGuard, bẫy "virtual location"
docs/pia-wireguard.md              PIA cụ thể (Gluetun không có native WG)
docs/multi-egress.md               nhiều nhóm domain → nhiều VPN
docs/private-dns.md                DoT + DoH trên VPS, firewall, client setup
docs/adblock.md                    ghép Cloudflare Gateway adblock (2 cách), dnsproxy, pitfall
panel/                             web UI (Python stdlib) gán domain -> egress/direct, render dnsmasq + Traefik
```

`build/` là output của `render.sh`, đã gitignore — không commit.

## Luồng dữ liệu

```
client --DNS--> dnsmasq (LAN) hoặc DoT :853 / DoH :443 (Traefik -> dnsmasq)
                  ├─ domain trong nhóm    -> A = RELAY_IP
                  └─ còn lại              -> upstream (1.1.1.1/8.8.8.8)
client --TLS:443--> Traefik (VPS, entrypoint websecure)
                  ├─ SNI khớp nhóm X      -> TCP passthrough -> <GROUP>_BACKEND (relay X)
                  ├─ host DoH, /dns-query -> doh-server -> dnsmasq
                  └─ SNI khác             -> HTTP routers bình thường (cert LE)
relay X (netns tunnel X) --TLS--> host thật, egress = IP quốc gia của tunnel X
```

## Quy ước bất biến

1. **Không mở rộng `HostSNIRegexp` thành `HostSNI('*')`.** TCP catch-all trên entrypoint 443
   dùng chung sẽ nuốt mọi kết nối TLS của host. Sau mỗi lần sửa rule, phải curl lại một host
   HTTPS không liên quan (ví dụ trang quản trị của bạn) để chắc chắn nó vẫn chạy.
2. **Recreate tunnel thì recreate luôn relay trong cùng một lệnh.** `network_mode: service:<x>`
   gắn với netns; tunnel chết là relay giữ netns chết và mọi request trả `000`.
3. **Relay publish trên `172.17.0.1:<port>`, không phải `127.0.0.1`.** Traefik chạy trong
   container nên `127.0.0.1` là loopback của chính nó. Mỗi nhóm một port riêng.
4. **`filter-AAAA` phải bật** trong dnsmasq, nếu không client IPv6 đi thẳng và bỏ qua relay.
5. **`listen-address=` + `bind-interfaces`** thay vì dựa vào `local-service` (mặc định chỉ trả lời
   subnet nối trực tiếp, drop im lặng client qua tailnet/VPN). Khi bật Private DNS phải thêm
   `listen-address=<DOCKER_GATEWAY>`.
6. **Bằng chứng cuối cùng là geo do service tự báo** (`"gl":"XX"` trong trang của nó), không phải
   IP API bên thứ ba. Xem `docs/change-country.md`.
7. **Sửa `.env` → luôn `./scripts/render.sh`** rồi cập nhật dynamic config của Traefik từ `build/`.
8. **Sau khi sửa dynamic config của Traefik phải kiểm tra inode** (`stat -c %i` host vs container);
   khác inode → restart/recreate Traefik, nếu không router mới không xuất hiện.

## Kiểm chứng

```bash
./scripts/render.sh && ./scripts/verify.sh
./scripts/verify-private-dns.sh        # khi PRIVATE_DNS_HOST được đặt
```

`verify.sh` kiểm 5 chặng: exit country qua proxy của tunnel → DNS trả RELAY_IP → HTTP 200 qua
Traefik → cert là của chính site (passthrough, không phải cert của bạn) → geo service báo → asset
host phụ (`i.ytimg.com`) cũng qua relay.

`verify-private-dns.sh` kiểm: A record → RELAY_IP (DNS-only) → cert DoT đúng host + verify OK →
DoT query thật trả RELAY_IP → DoH GET 200 `application/dns-message` + body chứa RELAY_IP → DoH POST 200.

## Những gì đã thử và sai (đừng thử lại)

- **Đặt DNS trên VPS**: nhà cung cấp chặn inbound 53 → client ngoài không query được, dù `dig`
  trên chính VPS vẫn trả lời. Phải kiểm bằng máy khác (`nc -vz <ip> 53`).
- **`docker run --dns <public-ip-của-host>`**: container không query được IP public của host,
  nhưng query `172.17.0.1` thì được. Test reachability từ container bằng bridge gateway.
- **Gluetun + `SERVER_COUNTRIES=<nước nhỏ>`**: list server bundled thiếu nước đó và nó lặng lẽ
  dùng server khác. Kiểm tra `docker logs` dòng `Connecting to <ip>` có khớp endpoint mong đợi.
- **yt-dlp trong container `python:slim`**: `pip install` im lặng thất bại → `yt-dlp: not found`;
  và `-o /tmp/v.%(ext)s` không quote bị dash hiểu là syntax error. Dùng `-o /tmp/v.mp4`.
- **QUIC**: không thể relay UDP 443 bằng setup này; client fallback TCP sau ~1s. Đừng cố "fix"
  bằng cách chặn UDP ở firewall — kết quả tương tự, chỉ khác là client chờ timeout.
- **DoT chết dù Traefik listen :853**: chain `DOCKER-USER` trên host (do hardening Docker sinh ra)
  thường chỉ ACCEPT 80/443 rồi DROP phần còn lại → TCP connect tới 853 timeout từ ngoài. Phải
  thêm `-I DOCKER-USER -i eth0 -p tcp --dport 853 -j ACCEPT` **và** đưa vào script re-apply sau
  reboot. Cổng 853 vẫn phải được Docker publish trong compose của Traefik.
- **DoT handshake OK nhưng Traefik báo `dial tcp 172.17.0.1:53: i/o timeout`**: INPUT/UFW chặn
  container → dnsmasq trên host. Thêm `ufw allow from <subnet traefik> to <DOCKER_GATEWAY> port 53
  proto tcp` (và `udp` cho doh-server). `sudo` có thể không dùng được (cần password) → chạy qua
  container privileged `chroot /host ufw ...` hoặc chỉnh iptables tương ứng.
- **Traefik vẫn serve config cũ / `TRAEFIK DEFAULT CERT` sau khi sửa dynamic.yml**: bind-mount file
  đơn giữ inode cũ khi tool ghi file kiểu rename. Restart/recreate Traefik.
- **`dig +tls` im lặng không in gì** dù DoT chạy: đừng dùng nó làm bằng chứng; query bằng Python
  (`ssl.wrap_socket` + DNS wire) như trong `scripts/verify-private-dns.sh`.
- **Cloudflare proxy trên hostname Private DNS**: bật proxy là port 853 chết và HTTP-01 renew fail
  → record phải DNS-only (đám mây xám).
- **`cloudflared proxy-dns` đã bị bỏ** (cloudflared 2026.2.0: "DNS Proxy is no longer
  supported") → dùng `adguard/dnsproxy --upstream=https://<id>.cloudflare-gateway.com/dns-query`.
- **Để nhiều upstream trong dnsmasq (dnsproxy + 1.1.1.1) làm adblock chập chờn**: dnsmasq hỏi song
  song, câu trả lời chưa bị chặn thắng. Chỉ để `127.0.0.1#5053`; nhớ restart dnsmasq sau khi sửa.
- **HAProxy rotator resolve tên container lúc start**: recreate một tunnel mà rotator đang trỏ tới
  nó bằng tên thì phải restart rotator để nó resolve lại IP mới.

## Việc còn mở

- Relay QUIC (UDP 443) để bỏ độ trễ fallback.
- Giới hạn resolver DoT/DoH đang mở công khai (allowlist IP / rate limit) nếu cần.
