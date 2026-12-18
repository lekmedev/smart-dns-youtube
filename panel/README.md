# Smart-DNS panel

Web UI nhỏ (Python stdlib, không dependency) quản lý smart-DNS:

- **Mức A — gán domain vào egress có sẵn** (`albania`, `singapore`, `direct` hoặc egress trong
  `builtin-egresses.json`): thêm/sửa service, Lưu → render lại dnsmasq (host + NAS nếu có) và
  router TCP Traefik.
- **Mức B — tạo egress mới từ UI**: nhập tên + provider (`pia` | `surfshark`) + quốc gia → panel
  tạo thư mục `EGRESS_DIR/<name>/` với gluetun tunnel + nginx SNI relay (netns của tunnel), cấp
  port relay kế tiếp (từ `BASE_PORT`), publish trên `<DOCKER_GATEWAY>:<port>:443`, chờ healthy,
  lưu `egresses.json`. Xoá egress: từ chối nếu đang có service dùng; ngược lại `compose down` +
  gỡ thư mục + render lại Traefik.
- **Kiểm chứng** từng service: DNS (`dig @127.0.0.1`) → HTTP qua relay (`curl --resolve`) → exit
  IP (`docker exec <vpn> wget ipinfo.io`).

## Files

| File | Việc |
|---|---|
| `app.py` | HTTP server + API (`/api/state`, `/api/save`, `/api/verify`, `/api/egresses`, `/api/countries`, `/api/egress/create`, `/api/egress/delete`) |
| `config.py` | đọc `panel.env` (cạnh `app.py`) / biến môi trường — mọi đường dẫn, IP, host, tên container nằm ở đây |
| `egress.py` | tạo/xoá egress: gluetun compose + SNI relay, PIA custom WG (token → serverlist → addKey), Surfshark creds |
| `templates/dnsmasq-creek.conf`, `templates/dnsmasq-nas.conf` | base config, `{{ADDRESSES}}` thay bằng `address=/<domain>/<RELAY_IP>` (domain `direct` bỏ qua) |
| `panel.env.example` | mẫu cấu hình → copy thành `panel.env` rồi sửa |
| `builtin-egresses.example.json` | mẫu khai báo egress có sẵn → copy thành `builtin-egresses.json` |
| `state.example.json` | dữ liệu ban đầu (tuỳ chọn — thiếu `state.json` panel tự tạo rỗng) |
| `smart-dns-panel.service` | systemd **user** unit (port 8290, `%h` = home của user chạy unit) |

## Chạy

```bash
cd ~/apps/smart-dns-panel
cp panel.env.example panel.env && $EDITOR panel.env      # điền RELAY_IP, HOST_CONF, TRAEFIK_DYN, ...
cp builtin-egresses.example.json builtin-egresses.json   # nếu đã có tunnel sẵn (sửa lại cho khớp)
cp state.example.json state.json                         # tuỳ chọn; thiếu thì tự tạo rỗng
mkdir -p ~/.config/systemd/user && cp smart-dns-panel.service ~/.config/systemd/user/
systemctl --user daemon-reload && systemctl --user enable --now smart-dns-panel
curl -s http://127.0.0.1:8290/api/health
```

Panel **không có auth** — đặt sau Traefik `forwardAuth` (dashauth) hoặc chỉ nghe nội bộ.

## Cấu hình (`panel.env` / biến môi trường)

| Khoá | Mặc định | Ý nghĩa |
|---|---|---|
| `RELAY_IP` | (bắt buộc) | IP công khai của VPS chạy Traefik + relay; DNS trả IP này |
| `DOCKER_GATEWAY` | `172.17.0.1` | địa chỉ host mà relay publish port và Traefik dial tới |
| `DOT_HOST` | trống | hostname DoT (vd `dns.example.com`); trống = không sinh router `dot-dns` |
| `DOT_BACKEND` | `<DOCKER_GATEWAY>:53` | dnsmasq TCP mà router DoT trỏ tới |
| `PANEL_PORT` | `8290` | cổng HTTP của panel (bind 0.0.0.0) |
| `HOST_CONF` | `~/apps/yt-albania/dnsmasq.conf` | file dnsmasq trên máy này (ghi đè mỗi lần Lưu) |
| `DNSMASQ_CONTAINER` | `yt-dns` | container restart sau khi ghi `HOST_CONF`; trống = không restart |
| `TRAEFIK_DYN` | `~/apps/traefik/dynamic.yml` | dynamic config của Traefik (file provider) |
| `NAS_HOST` | trống | `user@host` của máy dnsmasq thứ hai; trống = bỏ qua |
| `NAS_CONF` | `/volume1/docker/yt-dns/dnsmasq.conf` | file dnsmasq trên máy thứ hai |
| `NAS_RESTART_CMD` | `sudo -n /usr/local/bin/docker restart yt-dns` | lệnh restart dnsmasq trên máy thứ hai |
| `EGRESS_DIR` | `~/apps/smart-dns-egress` | nơi chứa các egress tạo từ UI |
| `REGISTRY` | `<panel>/egresses.json` | registry egress tạo từ UI (tự sinh) |
| `PROVIDERS_ENV` | `<panel>/providers.env` | `PIA_USER=...`, `PIA_PASSWORD=...` (chmod 600, KHÔNG commit) |
| `SURFSHARK_ENV` | `~/apps/vpnproxy/.env` | nguồn `WIREGUARD_PRIVATE_KEY`, `WIREGUARD_ADDRESSES` cho provider Surfshark |
| `PIA_REGIONS_CACHE` | `<panel>/pia-regions.json` | cache danh sách region PIA |
| `BUILTIN_EGRESSES_FILE` | `<panel>/builtin-egresses.json` | egress khai báo sẵn: `{name: {label, router, backend, container}}` |
| `BASE_PORT` | `9450` | port relay đầu tiên cấp cho egress mới |

`direct` luôn có sẵn (không cần khai báo) và không sinh router Traefik.

`builtin-egresses.json` mẫu:

```json
{"albania": {"label": "Albania (PIA) — vpn-al", "router": "yt-albania",
             "backend": "172.17.0.1:9444", "container": "vpn-al"}}
```

## Ghi chú kỹ thuật

- `dynamic.yml` ghi **in-place** (cùng inode) để bind-mount trong Traefik thấy thay đổi; phần
  `tcp:` nằm giữa 2 marker `# >>> smartdns-panel managed` … `# <<< smartdns-panel`.
- dnsmasq chỉ đọc `server=`/`address=` lúc khởi động → panel restart container dnsmasq sau khi ghi.
- Sau khi tạo egress, Traefik cần ~1-2s reload router mới; verify ngay sau khi lưu có thể ra `000`
  một lần rồi đúng.
- PIA chặn User-Agent mặc định của `urllib` (403) → phải đặt UA kiểu `Mozilla/5.0`.
- `/api/verify`: service đạt khi **mọi domain DNS đúng** và **ít nhất một domain HTTP trả lời**
  (HTTP 000 ở apex của domain asset như googlevideo/ytimg là bình thường; 3xx/4xx tính là đạt).
- Nút "Lưu & áp dụng" chặn lưu danh sách rỗng (tránh xoá sạch định tuyến do nhầm).
