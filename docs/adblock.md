# Kết hợp với Cloudflare Gateway (chặn quảng cáo)

Cloudflare Zero Trust có **DNS location** (dạng `https://<id>.cloudflare-gateway.com/dns-query` hoặc
DoT `<id>.cloudflare-gateway.com:853`) với policy lọc quảng cáo / phân loại nội dung / blocklist
riêng. Setup smart-DNS của repo này chỉ làm nhiệm vụ **chọn domain đi qua VPN**, không lọc gì.
Có hai cách ghép hai thứ lại.

## Cách A — creek đứng trước, Cloudflare Gateway làm upstream (đã dựng thực tế)

Client vẫn dùng Private DNS của creek (`dns.example.com` / `LAN_DNS_IP`). dnsmasq trả lời các domain
smart-DNS bằng `RELAY_IP`; **mọi domain còn lại** được chuyển tiếp qua một proxy DoH nhỏ tới
Cloudflare Gateway → policy chặn quảng cáo của Gateway được áp dụng.

```
client ──DNS──> dnsmasq (creek / NAS)
                  ├─ youtube.com, xamvn.com, ... -> A = RELAY_IP   (smart-DNS, không qua CF)
                  └─ còn lại -> 127.0.0.1#5053 (dnsproxy) ──DoH──> <id>.cloudflare-gateway.com
                                                                     └─ lọc ads -> 1.1.1.1
```

### Thành phần

- `compose/cf-gateway-doh.yml`: container `cf-doh-proxy` (`adguard/dnsproxy`), `network_mode: host`,
  bind `127.0.0.1:5053`, `--upstream=https://<id>.cloudflare-gateway.com/dns-query`, `--cache`.
- dnsmasq: `UPSTREAM_DNS="127.0.0.1#5053"` (chỉ **một** upstream — xem cảnh báo dưới).

### Các bước

```bash
# .env
CF_GATEWAY_DOH=https://<location-id>.cloudflare-gateway.com/dns-query
UPSTREAM_DNS="127.0.0.1#5053"

./scripts/render.sh
docker compose --env-file .env -f compose/cf-gateway-doh.yml up -d
# cập nhật build/dnsmasq-*.conf vào chỗ dnsmasq đang đọc rồi restart dnsmasq
docker restart yt-dns
```

Làm y hệt cho máy chạy dnsmasq trong LAN (NAS): thêm container `cf-doh-proxy` trên NAS, đổi
`server=` của dnsmasq NAS sang `127.0.0.1#5053`, restart. Hai máy độc lập nhau — creek chết không
kéo LAN DNS chết theo.

### Kiểm chứng

```bash
# domain bị Gateway chặn phải trả 0.0.0.0 (hoặc NXDOMAIN theo policy)
dig +short @<DNS_IP> googleads.g.doubleclick.net     # -> 0.0.0.0

# domain smart-DNS vẫn ra RELAY_IP (override thắng Gateway)
dig +short @<DNS_IP> youtube.com                      # -> RELAY_IP
dig +short @<DNS_IP> xamvn.com                        # -> RELAY_IP

# domain thường vẫn phân giải
dig +short @<DNS_IP> example.com

# qua DoT/DoH cũng phải bị chặn (nếu dùng Private DNS)
./scripts/verify-private-dns.sh
```

### Pitfall

- **`cloudflared proxy-dns` đã bị bỏ** từ cloudflared 2026.2.0 (`DNS Proxy is no longer
  supported`). Dùng `adguard/dnsproxy` (nhận thẳng URL DoH) hoặc `dnscrypt-proxy` (stamp) — đừng
  dùng image cloudflared mới cho việc này.
- **Đừng để nhiều upstream trong dnsmasq** (`127.0.0.1#5053` + `1.1.1.1`). dnsmasq hỏi song song
  các server và lấy câu trả lời nhanh nhất → câu trả lời chưa bị chặn của 1.1.1.1 thắng → adblock
  lúc được lúc không. Chỉ để một upstream.
- **dnsmasq chỉ đọc `server=` lúc khởi động** → sửa config phải `docker restart` container.
- **Phụ thuộc Cloudflare Gateway**: Gateway chết/mất mạng thì DNS phân giải domain thường chết theo
  (override vẫn còn vì nằm trong dnsmasq). `--cache` của dnsproxy đỡ được phần đã cache.
- **Quyền riêng tư**: query không thuộc smart-DNS sẽ đi qua Cloudflare Gateway (Cloudflare thấy).
  Đây là đánh đổi của việc dùng policy lọc của họ.
- **DNS location của Cloudflare Gateway cũng nhận plain DNS** (IPv4 resolver riêng của location,
  xem dashboard) — khi đó có thể trỏ thẳng `UPSTREAM_DNS` vào IP đó, không cần dnsproxy. Dùng URL
  DoH như trên thì không cần copy IP và query được mã hoá tới Gateway.
- **NAS dùng `restart: unless-stopped` sẽ không tự lên sau khi DSM shutdown** (DSM stop container
  qua API → coi là user stop). Với container hạ tầng trên NAS đặt `restart: always`.

## Cách B — Cloudflare Gateway đứng trước, creek làm override

Client đặt Private DNS = `<id>.cloudflare-gateway.com` (DoT/DoH của Gateway). Trong Zero Trust →
Gateway → DNS policies, thêm rule **Override** cho từng domain smart-DNS trả về `RELAY_IP`; các
domain còn lại để Gateway lọc như bình thường. Khi đó creek chỉ còn là SNI relay + Traefik, có thể
tắt DoT/DoH của creek.

```
client ──Private DNS──> Cloudflare Gateway
                          ├─ youtube.com / xamvn.com -> Override: A = RELAY_IP
                          └─ còn lại -> policy lọc ads -> 1.1.1.1
client ──TLS:443──> RELAY_IP (Traefik -> SNI relay -> VPN)
```

Ưu: không mở resolver công khai trên VPS, mọi thứ nằm trong Zero Trust.
Nhược: phải cấu hình rule Override trong dashboard Cloudflare (không nằm trong repo này), và giới
hạn số domain/rule của plan; đổi nhóm domain phải sửa cả `.env` lẫn rule CF.

## Chọn cách nào?

| | Cách A (creek trước) | Cách B (CF trước) |
|---|---|---|
| Cấu hình | toàn bộ trong repo, không cần đụng dashboard CF | thêm rule Override trong Zero Trust |
| Resolver công khai | creek mở DoT/DoH (có thể giới hạn firewall) | chỉ Cloudflare public |
| Đổi domain/nhóm | sửa `.env` + render | sửa `.env` **và** rule CF |
| Phụ thuộc | CF Gateway cho domain thường | CF cho tất cả (kể cả override) |

Cách A đang được dùng thực tế (creek `dns.example.com` + `cf-doh-proxy`), vì mọi thứ nằm trong
repo và không cần quyền Zero Trust API.
