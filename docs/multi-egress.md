# Nhiều nhóm domain → nhiều VPN khác nhau

Một VPS có thể phục vụ nhiều "nhóm" domain, mỗi nhóm đi ra bằng một tunnel VPN riêng (nước riêng).
Ví dụ thực tế: YouTube → Albania, `xamvn.com` → Singapore.

## Nguyên tắc

DNS **không** cần biết nhóm nào đi đâu: mọi domain chuyển hướng đều trả về **cùng một**
`RELAY_IP` (IP VPS). Việc phân nhóm nằm ở **Traefik**: đọc SNI rồi đẩy tới SNI relay tương ứng,
mỗi relay nằm trong netns của tunnel của nó.

```
                    ┌─ SNI youtube.com  → Traefik router sdns-albania → 172.17.0.1:9444 → sniproxy-al (netns vpn-al)  → PIA Albania
client → RELAY_IP:443┤
                    └─ SNI xamvn.com    → Traefik router sdns-singapore → 172.17.0.1:9445 → sniproxy-sg (netns vpn-sg) → Surfshark SG
```

Mỗi nhóm cần 3 thứ:

1. **Tunnel** gluetun riêng (country khác) — `FIREWALL_INPUT_PORTS` phải có `443`.
2. **SNI relay** nginx `network_mode: service:<tunnel>` + publish `172.17.0.1:<port>:443`.
3. **Router Traefik** `HostSNIRegexp` khớp đúng bộ domain của nhóm, passthrough → `<port>`.

## Khai báo trong `.env`

```bash
PRIMARY_NAME=albania
DOMAINS="youtube.com youtu.be youtube-nocookie.com googlevideo.com ytimg.com yt3.ggpht.com yt4.ggpht.com youtubei.googleapis.com"
SNI_BACKEND=172.17.0.1:9444

EXTRA_GROUPS="singapore"
SINGAPORE_DOMAINS="xamvn.com"
SINGAPORE_BACKEND=172.17.0.1:9445
```

Thêm nhóm thứ ba: thêm tên vào `EXTRA_GROUPS` và khai báo `<TÊN>_DOMAINS` + `<TÊN>_BACKEND`
(tên trong `EXTRA_GROUPS` là chữ thường, biến môi trường là chữ HOA).

`./scripts/render.sh` sinh:

- `build/dnsmasq-*.conf`: mọi domain của mọi nhóm → `RELAY_IP`;
- `build/traefik-dynamic-tcp.yml`: mỗi nhóm 1 router `sdns-<tên>` + 1 service.

## Compose

`compose/multi-egress.yml` là ví dụ 2 egress. Nhóm phụ dùng thêm file env để override country:

```bash
cp config/vpn-sg.env.example config/vpn-sg.env   # SERVER_COUNTRIES=Singapore
docker compose -f compose/multi-egress.yml up -d
```

Các điểm bắt buộc khi copy thêm egress:

- `ports` của tunnel phải **khác nhau**: `172.17.0.1:9444:443`, `172.17.0.1:9445:443`, …
- `FIREWALL_INPUT_PORTS` của tunnel phải chứa `443` (để relay cùng netns bind được) — thiếu là
  relay nghe nhưng không ai vào được.
- `network_mode: "service:<tunnel>"` gắn với **netns**, không phải tên container: đổi cấu hình
  tunnel thì recreate **cả tunnel + relay trong cùng một lệnh**:

  ```bash
  docker compose -f compose/multi-egress.yml up -d --force-recreate vpn-sg sniproxy-sg
  ```

- Nếu tunnel của bạn còn được HAProxy/rotator khác trỏ tới bằng **tên container**, recreate tunnel
  làm IP nội bộ đổi → phải restart container rotator để nó resolve lại tên.

## Kiểm chứng từng nhóm

```bash
# 1) DNS trả RELAY_IP cho domain nhóm 2
nslookup xamvn.com <LAN_DNS_IP>

# 2) SNI router đúng: HTTP qua Traefik (UA đầy đủ vì Cloudflare chặn UA rỗng)
curl -s -m 25 --resolve xamvn.com:443:<RELAY_IP> \
  -A 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0 Safari/537.36' \
  -o /dev/null -w '%{http_code}\n' https://xamvn.com/

# 3) Relay đã nhận SNI (log nginx trong container relay)
docker exec sniproxy-sg tail -3 /var/log/nginx/sni.log     # phải thấy '... -> xamvn.com'

# 4) Exit country của tunnel nhóm 2
docker exec vpn-sg wget -qO- -T 8 https://ipinfo.io/json | grep -E '"(ip|city|country)"'
```

Nếu bước 2 trả `TRAEFIK DEFAULT CERT` (openssl x509 -subject) nghĩa là router chưa khớp SNI —
kiểm lại rule và nhớ restart Traefik nếu vừa sửa dynamic.yml (xem pitfall inode trong
`docs/private-dns.md`).

## Pitfall

- **Regex phải khớp chính xác bộ domain của nhóm** — không dùng `HostSNI('*')`. Một catch-all
  TCP router trên entrypoint 443 dùng chung sẽ nuốt hết TLS của mọi site khác trên VPS. Sau mỗi
  lần thêm nhóm, curl lại một site HTTPS không liên quan để chắc chắn nó vẫn 200.
- **`HostSNIRegexp` nhận cả subdomain**: pattern `^(.+\.)?(xamvn\.com)$` khớp `xamvn.com` và
  `www.xamvn.com`; dnsmasq `address=/xamvn.com/IP` cũng tự khớp subdomain (label-aligned).
- **Domain trong nhóm phải trỏ về đúng relay**: nếu thêm domain vào `DOMAINS` mà quên router,
  client sẽ nhận `RELAY_IP` nhưng Traefik không có router nào khớp SNI → rơi vào HTTP router
  mặc định → lỗi cert. Luôn chạy `./scripts/render.sh` sau khi sửa `.env` và cập nhật dynamic
  config của Traefik bằng file vừa sinh.
- **SNI relay chỉ đọc SNI, không giải mã TLS**: nó nối thẳng tới host thật qua DNS nội bộ của
  gluetun (`resolver 127.0.0.1`). Đừng đổi sang 1.1.1.1 — trong netns của một số provider
  (PIA) resolver công cộng timeout và mọi request trả `000`.
