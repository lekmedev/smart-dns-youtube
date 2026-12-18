# Private DNS (DoT + DoH) trên chính VPS

Thay vì bắt thiết bị trỏ DNS vào một IP LAN (`192.168.1.10`) — chỉ dùng được trong nhà — ta dựng
**DNS-over-TLS** và **DNS-over-HTTPS** tại `https://<PRIVATE_DNS_HOST>/dns-query` và
`<PRIVATE_DNS_HOST>:853`. Điện thoại/trình duyệt chỉ cần nhập **một hostname** là dùng được mọi
nơi (Wi-Fi nhà, 4G, quán cà phê), và vẫn nhận đúng các domain đã chuyển hướng qua VPN.

```
client (Private DNS = dns.example.com)
   │
   ├── DoT  :853  ──TLS──> Traefik entrypoint `dot` ──(giải mã TLS, LE)──> dnsmasq :53 TCP
   │
   └── DoH  :443  ──HTTPS─> Traefik router /dns-query ──(HTTP thường)──> doh-server :8053
                                                                              │
                                                                              └─ udp ──> dnsmasq :53
```

Cả hai đường đều kết thúc ở **cùng một dnsmasq** đang giữ danh sách `address=/<domain>/<RELAY_IP>`
— nên Private DNS thừa hưởng nguyên phần smart-DNS (YouTube → Albania, domain khác → VPN khác).

## Yêu cầu

- VPS đã có Traefik làm reverse proxy với:
  - entrypoint `web` (:80) — dùng cho **HTTP-01 challenge** của Let's Encrypt;
  - entrypoint `websecure` (:443) — nơi DoH chạy;
  - `certResolver` (ví dụ `letsencrypt`) đã hoạt động.
- dnsmasq của smart-DNS chạy trên host (hoặc bind được IP mà container Traefik gọi tới).
- Hostname public (ví dụ `dns.example.com`) trỏ **A record thẳng về `RELAY_IP`, DNS-only**.
  **Không bật proxy Cloudflare**: Cloudflare chỉ proxy HTTP/HTTPS, không mở port 853, và DoT sẽ
  chết ngay ở bước TCP connect.
- Mở được TCP **853** và **443** từ Internet vào VPS.

## Các bước

### 1. Khai báo trong `.env`

```bash
PRIVATE_DNS_HOST=dns.example.com
DOT_BACKEND=172.17.0.1:53      # dnsmasq TCP trên docker bridge gateway
DOH_LISTEN=8053                # cổng nội bộ của doh-server
DOCKER_GATEWAY=172.17.0.1
```

`scripts/render.sh` sẽ tự:

- thêm `listen-address=172.17.0.1` vào dnsmasq (để container Traefik query được);
- sinh `build/doh-server.conf`;
- sinh `build/traefik-dynamic-private-dns.yml` (router DoH + router DoT).

```bash
./scripts/render.sh
```

### 2. Traefik — config tĩnh

Thêm entrypoint `dot` vào `traefik.yml` (xem `traefik/traefik-static-dot.tmpl`) và publish port 853
trong compose của Traefik:

```yaml
entryPoints:
  dot:
    address: "0.0.0.0:853"
```

```yaml
ports:
  - "80:80"
  - "443:443"
  - "853:853"
```

### 3. Traefik — config động

Gộp nội dung `build/traefik-dynamic-private-dns.yml` vào file dynamic config đang dùng (cùng file
với `build/traefik-dynamic-tcp.yml`), hoặc mount file đó vào Traefik. Hai router:

- `doh-private`: `Host(<host>) && Path(/dns-query)` trên `websecure`, TLS do Traefik giải mã →
  `http://doh-server:8053`.
- `dot-private`: `HostSNI(<host>)` trên entrypoint `dot`, `tls.certResolver: letsencrypt` (Traefik
  giải mã TLS, KHÔNG phải passthrough) → `DOT_BACKEND` (dnsmasq TCP).

> **Vì sao DoT đi qua Traefik thay vì dựng TLS trong nginx/gluetun?** Một chỗ giữ cert (acme.json),
> tự động renew, không thêm daemon nào phải quản. Traefik v3 làm TLS termination cho TCP router
> được: chỉ cần `tls.certResolver`, không có `passthrough`.

### 4. DoH server

```bash
docker compose -f compose/private-dns-doh.yml up -d
```

`doh-server` (`satishweb/doh-server`, gốc `m13253/dns-over-https`) nói HTTP thường trong network
của Traefik; cấu hình `build/doh-server.conf` trỏ upstream về `udp:<DOCKER_GATEWAY>:53`.

### 5. Firewall — hai lớp, hay bị bỏ sót

Thiết kế này đi qua **hai đường khác nhau**, mỗi đường bị một lớp firewall riêng chặn:

**a) Port 853 từ Internet (DoT).** Docker publish port 853 nên traffic vào đi qua `DOCKER-USER`
chứ không qua `INPUT`. Nếu host có rule kiểu "chỉ cho 80/443, còn lại DROP" (rất phổ biến khi
hardening Docker), TCP connect tới `:853` sẽ **timeout** dù `ss -ltn` thấy Traefik listen.

```bash
# thêm trước rule DROP trong DOCKER-USER
iptables -I DOCKER-USER -i eth0 -p tcp --dport 853 -j ACCEPT
```

Nhớ đưa vào script re-apply sau reboot (ví dụ `docker-net-guard.sh`) chứ không chỉ chạy tay.

**b) Container → dnsmasq trên host (`:53`).** Nếu UFW/INPUT có policy DROP và chỉ ACCEPT subnet
của từng bridge đúng chiều, gói từ container Traefik (`172.18.x`) tới `172.17.0.1:53` bị DROP.
Biểu hiện:

- DoT: TLS handshake OK, cert đúng, nhưng Traefik log `dial tcp 172.17.0.1:53: i/o timeout`;
- DoH: doh-server log `DNS error from upstream udp:172.17.0.1:53: i/o timeout`, healthcheck mãi
  `starting`.

```bash
ufw allow from 172.18.0.0/16 to 172.17.0.1 port 53 proto tcp comment 'bridge DoT to dnsmasq'
ufw allow from 172.18.0.0/16 to 172.17.0.1 port 53 proto udp comment 'bridge DoH to dnsmasq'
```

(Thay `172.18.0.0/16` bằng subnet thật của network Traefik — `docker network inspect <net>`.)

### 6. Pitfall: sửa dynamic.yml thì Traefik có thể vẫn đọc bản cũ

File bind-mount kiểu `./dynamic.yml:/etc/traefik/dynamic.yml:ro` gắn với **inode**. Nếu editor/tool
ghi file kiểu "tạo file mới rồi rename" (nhiều tool làm vậy), host có nội dung mới nhưng container
vẫn trỏ inode cũ → Traefik serve bản cũ, router mới không xuất hiện, cert trả về `TRAEFIK DEFAULT
CERT`. Kiểm tra bằng `stat -c %i` trên host và trong container; nếu khác inode thì **restart/recreate
Traefik** (gián đoạn vài giây). Sửa tại chỗ (`cat new > dynamic.yml`) giữ nguyên inode.

### 7. Kiểm chứng

```bash
./scripts/verify-private-dns.sh
```

Script kiểm 5 chặng, exit != 0 nếu có chặng sai:

1. hostname resolve đúng `RELAY_IP` (bắt lỗi bật Cloudflare proxy);
2. DoT: cert đúng CN + `Verify return code: 0`;
3. DoT query thật: gửi DNS wire query qua TLS, nhận về `RELAY_IP`;
4. DoH GET: HTTP 200, `application/dns-message`, body chứa `RELAY_IP`;
5. DoH POST: HTTP 200.

Kiểm thêm từ **máy ngoài** (đừng chỉ chạy trên VPS — kết nối local đi đường khác, không qua
`DOCKER-USER`):

```bash
nc -vz <RELAY_IP> 853
curl -s -o /dev/null -w '%{http_code}\n' "https://<PRIVATE_DNS_HOST>/dns-query?dns=EjQBAAABAAAAAAAAB3lvdXR1YmUDY29tAAABAAE" \
  -H 'accept: application/dns-message'
```

## Cấu hình client

| Nền tảng | Cách nhập |
|---|---|
| Android 9+ | Cài đặt → Mạng & Internet → **DNS riêng tư** → Tên host: `dns.example.com` |
| Chrome / Edge (desktop) | Settings → Privacy → Use secure DNS → Custom: `https://dns.example.com/dns-query` |
| Firefox | `about:config` → `network.trr.mode=3`, `network.trr.uri=https://dns.example.com/dns-query` |
| Windows 11 | Settings → Network → DNS server assignment → DNS over HTTPS (template `https://dns.example.com/dns-query`) |
| iOS / iPadOS | Không có DoT native: dùng profile DoH (`.mobileconfig`, DNS Settings payload `com.apple.dnsSettings.managed`) hoặc app hỗ trợ DoH |
| Router / TV | Nếu chỉ đặt được DNS IP thường → dùng `RELAY_IP` (port 53) hoặc giữ dnsmasq trong LAN |

## Bảo mật & vận hành

- **Đây là resolver mở** nếu bạn không giới hạn: ai biết hostname đều query được, và dnsmasq
  forward ra upstream. Muốn hạn chế:
  - chặn ở firewall (chỉ allow IP nhà / tailnet / danh sách IP di động khó vì IP đổi);
  - hoặc thêm `local-service` / `interface=` cho dnsmasq (nhưng khi đó DoT/DoH từ container cũng
    phải được phép);
  - hoặc đặt rate limit (dnsdist/iptables `hashlimit`).
- **Log**: dnsmasq đang `log-queries` → mọi truy vấn qua DoT/DoH đều vào journal/log container.
  Tắt `log-queries` nếu không cần debug.
- **Cert**: Let's Encrypt HTTP-01 tự renew qua Traefik; không có cron riêng. Nếu hostname bị bật
  Cloudflare proxy thì renew sẽ fail.
- **IPv6**: dnsmasq `filter-AAAA` vẫn áp dụng → client không nhận AAAA cho domain chuyển hướng,
  nên không đi thẳng qua IPv6 bỏ relay.
- **DoT chỉ TCP/853**; một số mạng chặn 853 → client fallback sang DNS thường (Android báo "Private
  DNS không khả dụng") hoặc dùng DoH :443.

## Ghi chú triển khai thực tế

Bản đang chạy dùng một hostname riêng (không đưa vào repo); xem `AGENTS.md` để biết file live,
tên container và các bẫy đã gặp (inode bind-mount, DOCKER-USER, UFW bridge).
