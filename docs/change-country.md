# Đổi quốc gia đích

## Trường hợp 1 — quốc gia có trong list của Gluetun

Chỉ cần sửa `.env`:

```
VPN_SERVICE_PROVIDER=surfshark
SERVER_COUNTRIES=Netherlands
```

rồi `docker compose -f compose/creek-vpn-egress.yml up -d --force-recreate vpn-egress yt-sniproxy`.
Gluetun tự tìm server, không cần key riêng cho từng server.

## Trường hợp 2 — quốc gia Gluetun không biết (custom WireGuard)

Gluetun giữ list server khá cũ, nhiều nước nhỏ không có (ví dụ Albania). Lấy thông số từ API
của Surfshark:

```bash
curl -s "https://api.surfshark.com/v3/server/clusters?countryCode=AL" | python3 -m json.tool | head -40
```

Cần 3 giá trị:

- `connectionName` (ví dụ `al-tia.prod.surfshark.com`) → resolve ra IP
- `pubKey` → public key của server
- port WireGuard: `51820`

Rồi đặt trong `.env`:

```
VPN_SERVICE_PROVIDER=custom
VPN_TYPE=wireguard
VPN_ENDPOINT_IP=172.216.14.179      # getent ahostsv4 al-tia.prod.surfshark.com
VPN_ENDPOINT_PORT=51820
WIREGUARD_PUBLIC_KEY=<pubKey>
WIREGUARD_PRIVATE_KEY=<key của account>   # KHÔNG commit
WIREGUARD_ADDRESSES=10.14.0.2/16
```

`docker compose ... up -d --force-recreate vpn-egress yt-sniproxy` rồi chạy `scripts/verify.sh`.

## Luôn kiểm tra geo thật trước khi hứa

Surfshark bán nhiều location "virtual": endpoint đặt tên nước A nhưng host ở nước B.

- `ip-api.com` / `ipwho.is` có thể nói AL
- `cloudflare.com/cdn-cgi/trace` / `ipinfo.io` có thể nói HR
- **YouTube** (service thật) có thể trả `GL=US` vì nó không có catalogue cho nước đó

Cái quyết định là service, không phải IP API. Kiểm tra bằng `scripts/verify.sh` mục 4.

## Nếu quốc gia đích không có catalogue

Đổi sang nước lân cận có catalogue thật (ví dụ Greece, Italy, Germany…) — nội dung sẽ đúng
vùng đó. Không có cách nào "tạo" catalogue cho một nước mà service không hỗ trợ.
