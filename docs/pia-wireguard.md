# PIA (Private Internet Access) — Albania và WireGuard

## Kết luận ngắn

- PIA **có** server Albania thật: `31.171.155.x`, AS197706 Keminet (Tirana). Cả `ipinfo`, `ip-api`,
  `ipwho.is` đều nói `AL` — khác Surfshark Albania (exit IP bị `ipinfo`/Cloudflare đọc là `HR`).
- **YouTube vẫn trả `"gl":"US"`** với IP Albania thật. YouTube không vận hành ở Albania nên không có
  catalogue nước này; nó fallback US. Đổi VPN provider không sửa được điều đó.
- Với dịch vụ **có** catalogue Albania, PIA là lựa chọn đúng (IP thật, geo nhất quán).

## Gluetun + PIA: OpenVPN hỏng, WireGuard phải tự dựng

- `VPN_SERVICE_PROVIDER=private internet access` + `VPN_TYPE=openvpn` → `TLS key negotiation failed`
  với cả Albania và Netherlands từ VPS này (endpoint UDP 8080 không bắt tay được).
- Gluetun **không** hỗ trợ native PIA WireGuard (wiki: "native support cannot be added").
  Phải lấy config qua API rồi dùng `VPN_SERVICE_PROVIDER=custom`.

## Luồng lấy WireGuard config (đã chạy thật)

```bash
# 1) keypair
PRIV=$(wg genkey); PUB=$(echo "$PRIV" | wg pubkey)

# 2) token (dùng username/password VPN, dạng p1234567)
curl -sk -X POST https://www.privateinternetaccess.com/api/client/v2/token \
  -d "username=$PIA_USER" -d "password=$PIA_PASSWORD"      # -> {"token": "..."}

# 3) server WG của region
curl -s https://serverlist.piaservers.net/vpninfo/servers/v6 | head -1
#   -> regions[].servers.wg[0].ip   (Albania: 31.171.155.158)

# 4) đăng ký pubkey
curl -sk -G "https://<wg-ip>:1337/addKey" \
  --data-urlencode "pt=$TOKEN" --data-urlencode "pubkey=$PUB" --data-urlencode "username=$PIA_USER"
#   -> server_key (pubkey của server), server_ip, server_port (1337), peer_ip (10.38.x.y/32)
```

Sau đó:

```
VPN_SERVICE_PROVIDER=custom
VPN_TYPE=wireguard
VPN_ENDPOINT_IP=<server_ip>
VPN_ENDPOINT_PORT=1337
WIREGUARD_PUBLIC_KEY=<server_key>
WIREGUARD_PRIVATE_KEY=<PRIV>
WIREGUARD_ADDRESSES=<peer_ip>/32
```

Script trong repo làm hết các bước trên:

```bash
PIA_USER=p... PIA_PASSWORD=... ./scripts/pia-wg-config.sh Albania
# -> build/pia-albania.env  (env_file cho compose/creek-vpn-egress.yml)
```

## Kiểm chứng đã chạy

```
[ip getter] Public IP address is 31.171.155.130 (Albania, Tirana, Tirana - ...)
ipinfo: 31.171.155.130 AL Tirana AS197706 Keminet SHPK
youtube: "gl":"US"
```

## Ghi chú

- Mỗi lần `addKey` cấp một `peer_ip` mới cho cùng key — chạy lại script là bình thường.
- Key gắn với account PIA; `build/` đã gitignore, không commit.
- PIA cho phép nhiều thiết bị (không giới hạn cứng như Nord), nên có thể chạy song song nhiều region.
- **PIA ra IPv6**: dù netns chỉ có IPv4 (`ip -6 addr` = `::1`), YouTube báo `remoteHost` là IPv6
  `2a0e:4201:...` (GSL Networks). `ip-api` đọc IP đó là `AL`, `ipwho.is` đọc là `NL` — lại là bất
  nhất quán geo. Không ảnh hưởng việc relay (relay vẫn dial IPv4), nhưng đừng dùng `remoteHost`
  làm bằng chứng.
- `videoplayback` fetch bằng `curl` trả `403` kể cả khi mọi thứ đúng: URL cần PO token/session của
  player thật. Đừng coi 403 đó là relay hỏng — kiểm bằng trang watch (200) + asset host.
