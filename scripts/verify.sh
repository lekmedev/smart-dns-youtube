#!/usr/bin/env bash
# Kiểm chứng từng chặng của chuỗi smart-DNS. Chạy trên host relay (VPS).
# Không in "OK" cho chặng chưa thật sự chạy.
set -uo pipefail
cd "$(dirname "$0")/.."
set -a; . ./.env; set +a

PROBE_HOST="${PROBE_HOST:-www.youtube.com}"
# Proxy HTTP của tunnel (gluetun) — nếu bật auth thì đặt đủ user:pass
VPN_PROXY_URL="${VPN_PROXY_URL:-http://127.0.0.1:8889}"
FAIL=0
say() { printf '%-46s %s\n' "$1" "$2"; }

# 1) exit country của tunnel (qua HTTP proxy của gluetun)
echo "== 1. Exit country (VPN) =="
for url in https://ipinfo.io/json https://ipwho.is/ "http://ip-api.com/json/?fields=country,countryCode,city"; do
  out=$(curl -s -m 15 -x "$VPN_PROXY_URL" "$url" 2>/dev/null | tr -d '\n' | cut -c1-120)
  say "$url" "${out:-KHONG TRA LOI}"
done

# 2) DNS trả gì cho domain đích
echo
echo "== 2. DNS =="
dns_ip="${DNS_TEST_IP:-$LAN_DNS_IP}"
ans=$(nslookup "$PROBE_HOST" "$dns_ip" 2>/dev/null | awk '/^Address: /{print $2}' | tail -1)
if [ "$ans" = "$RELAY_IP" ]; then say "dnsmasq ($dns_ip) $PROBE_HOST" "OK → $ans"; else say "dnsmasq ($dns_ip) $PROBE_HOST" "SAI → ${ans:-none} (cần $RELAY_IP)"; FAIL=1; fi
other=$(nslookup example.com "$dns_ip" 2>/dev/null | awk '/^Address: /{print $2}' | tail -1)
say "dnsmasq forward example.com" "${other:-KHONG TRA LOI}"

# 3) relay qua Traefik: HTTP code + cert của chính site
echo
echo "== 3. Relay qua Traefik:443 =="
code=$(curl -s -m 25 --resolve "$PROBE_HOST:443:$RELAY_IP" "https://$PROBE_HOST/" -o /dev/null -w '%{http_code}')
if [ "$code" = "200" ]; then say "https://$PROBE_HOST" "OK 200"; else say "https://$PROBE_HOST" "FAIL $code"; FAIL=1; fi
subj=$(echo | openssl s_client -connect "$RELAY_IP:443" -servername "$PROBE_HOST" 2>/dev/null | openssl x509 -noout -subject 2>/dev/null)
case "$subj" in
  *google*|*YouTube*) say "cert $PROBE_HOST" "OK passthrough ($subj)";;
  "") say "cert $PROBE_HOST" "KHONG LAY DUOC"; FAIL=1;;
  *) say "cert $PROBE_HOST" "CANH BAO: $subj";;
esac

# 4) geo do chính service báo (bằng chứng thật)
echo
echo "== 4. Geo service tự báo =="
gl=$(curl -s -m 25 --resolve "$PROBE_HOST:443:$RELAY_IP" "https://$PROBE_HOST/" | grep -o '"gl":"[A-Z]*"' | head -1)
say "$PROBE_HOST gl" "${gl:-khong thay}"

# 5) media host cũng phải đi qua relay
echo
echo "== 5. Media/asset host =="
thumb_code=$(curl -s -m 25 --resolve "i.ytimg.com:443:$RELAY_IP" "https://i.ytimg.com/vi/dQw4w9WgXcQ/hqdefault.jpg" -o /dev/null -w '%{http_code}')
say "i.ytimg.com" "$thumb_code"

echo
[ "$FAIL" -eq 0 ] && echo "==> TAT CA CHANG OK" || echo "==> CO CHANG FAIL (xem ở trên)"
exit "$FAIL"
