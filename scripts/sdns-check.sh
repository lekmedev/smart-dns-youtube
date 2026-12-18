#!/usr/bin/env bash
# Kiểm chứng Smart-DNS từ máy client (macOS / Linux / WSL).
# Dùng: RELAY_IP=<ip relay> DOH_URL=https://<dot-host>/dns-query ./sdns-check.sh <domain> [vpn|direct]
#   ./sdns-check.sh xamvn.com vpn
#   ./sdns-check.sh example.com direct
# Cần: curl, python3. Không cần cài gì trên server.
set -u
DOMAIN="${1:?usage: $0 <domain> [vpn|direct]}"
MODE="${2:-vpn}"
RELAY="${RELAY_IP:-203.0.113.10}"
DOH="${DOH_URL:-https://dns.example.com/dns-query}"
UA='Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0 Safari/537.36'

fail=0

# 1) DNS: hỏi đúng resolver mà client dùng (DoH -> dnsmasq -> override)
json=$(curl -s -m 10 -H 'accept: application/dns-json' "$DOH?name=$DOMAIN&type=A")
ips=$(printf '%s' "$json" | python3 -c 'import json,sys
try: d=json.load(sys.stdin)
except Exception: sys.exit(0)
print(" ".join(a["data"] for a in d.get("Answer",[]) if a.get("type")==1))')
echo "DNS  $DOMAIN -> ${ips:-∅}"
if [ "$MODE" = vpn ]; then
  case " $ips " in *" $RELAY "*) echo "     OK (trỏ relay $RELAY)";; *) echo "     SAI (không có $RELAY)"; fail=1;; esac
else
  case " $ips " in *" $RELAY "*) echo "     SAI (direct nhưng lại trỏ relay)"; fail=1;; *) [ -n "$ips" ] && echo "     OK (IP thật)" || { echo "     SAI (không resolve)"; fail=1; };; esac
fi

# 2) HTTP: qua relay nếu vpn (--resolve bỏ qua DNS, đúng đường Traefik SNI), trực tiếp nếu direct
if [ "$MODE" = vpn ]; then
  code=$(curl -s -m 25 -o /dev/null -w '%{http_code}' --resolve "$DOMAIN:443:$RELAY" "https://$DOMAIN/" -A "$UA")
else
  code=$(curl -s -m 25 -o /dev/null -w '%{http_code}' "https://$DOMAIN/" -A "$UA")
fi
echo "HTTP $DOMAIN -> $code"
case "$code" in
  000|5*) echo "     LỖI (000 = không nối được, 5xx = lỗi server)"; fail=1;;
  *)      echo "     OK";;
esac

# 3) (chỉ vpn) thử chứng minh exit bằng chính site: youtube trả "gl" = quốc gia YouTube thấy
if [ "$MODE" = vpn ] && [ "$DOMAIN" = youtube.com ]; then
  gl=$(curl -sL -m 25 --resolve youtube.com:443:$RELAY -A "$UA" https://www.youtube.com/ | grep -o '"gl":"[A-Z]*"' | head -1)
  echo "GEO  youtube -> ${gl:-không đọc được}"
fi

[ $fail -eq 0 ] && echo "✓ Đạt" || { echo "✗ Không đạt"; exit 1; }
