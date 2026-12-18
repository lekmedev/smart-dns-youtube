#!/usr/bin/env bash
# Kiểm chứng Private DNS (DoT :853 + DoH https://<host>/dns-query) từ ngoài.
# Cần .env có PRIVATE_DNS_HOST; các biến khác (DOMAINS, RELAY_IP, UPSTREAM_DNS).
# Không in OK cho chặng chưa thật sự chạy.
set -uo pipefail
cd "$(dirname "$0")/.."
set -a; . ./.env; set +a

: "${PRIVATE_DNS_HOST:?PRIVATE_DNS_HOST chưa đặt trong .env}"
PROBE_DOMAIN="${PROBE_DOMAIN:-$(printf '%s' "${DOMAINS:-youtube.com}" | awk '{print $1}')}"
DOH_URL="https://${PRIVATE_DNS_HOST}/dns-query"
FAIL=0
say() { printf '%-52s %s\n' "$1" "$2"; }

# 1) DNS record: hostname phải trỏ thẳng về RELAY_IP (KHÔNG bị Cloudflare proxy)
echo "== 1. DNS record =="
first_up="${PUBLIC_DNS:-1.1.1.1}"  # resolver công cộng để xem DNS thật; UPSTREAM_DNS có thể là 127.0.0.1#5053
ip=$(dig +short +time=5 +tries=2 @"$first_up" "$PRIVATE_DNS_HOST" 2>/dev/null | grep -E '^[0-9.]+$' | head -1)
if [ "$ip" = "$RELAY_IP" ]; then say "$PRIVATE_DNS_HOST" "OK → $ip"; else say "$PRIVATE_DNS_HOST" "SAI → ${ip:-none} (cần $RELAY_IP, DNS-only)"; FAIL=1; fi

# 2) DoT: cert của chính hostname (Let's Encrypt) + verify OK
echo
echo "== 2. DoT :853 (TLS) =="
out=$(echo | timeout 20 openssl s_client -connect "$RELAY_IP:853" -servername "$PRIVATE_DNS_HOST" 2>/dev/null)
subj=$(printf '%s' "$out" | openssl x509 -noout -subject 2>/dev/null)
verify=$(printf '%s' "$out" | grep -o 'Verify return code: [0-9]* ([a-z ]*)' | head -1)
case "$subj" in
  *"$PRIVATE_DNS_HOST"*) say "cert DoT" "OK $subj";;
  "") say "cert DoT" "KHONG LAY DUOC"; FAIL=1;;
  *) say "cert DoT" "SAI: $subj"; FAIL=1;;
esac
say "verify DoT" "${verify:-khong doc duoc}"

# 3) DoT query thật: trả RELAY_IP cho domain trong nhóm
echo
echo "== 3. DoT query =="
res=$(PROBE_DOMAIN="$PROBE_DOMAIN" PRIVATE_DNS_HOST="$PRIVATE_DNS_HOST" RELAY_IP="$RELAY_IP" python3 - <<'PY'
import os, socket, ssl, struct
host = os.environ["PRIVATE_DNS_HOST"]; relay = os.environ["RELAY_IP"]
name = os.environ["PROBE_DOMAIN"]
q = b"\x12\x34\x01\x00\x00\x01\x00\x00\x00\x00\x00\x00" + b"".join(
    bytes([len(l)]) + l.encode() for l in name.split(".")) + b"\x00\x00\x01\x00\x01"
ctx = ssl.create_default_context()
try:
    with ctx.wrap_socket(socket.create_connection((relay, 853), timeout=10), server_hostname=host) as s:
        s.sendall(struct.pack("!H", len(q)) + q)
        ln = struct.unpack("!H", s.recv(2))[0]
        r = s.recv(ln)
except Exception as e:
    print("ERROR", e); raise SystemExit(1)
i = 12
while r[i] != 0: i += 1 + r[i]
i += 5
# answer name: pointer (2 byte) hoặc chuỗi thường
if r[i] & 0xC0 == 0xC0: i += 2
else:
    while r[i] != 0: i += 1 + r[i]
    i += 1
typ, cls, ttl, rdlen = struct.unpack("!HHIH", r[i:i+10])
ip = ".".join(str(b) for b in r[i+10:i+10+rdlen]) if typ == 1 else "?"
print("rcode", r[3] & 0xF, "ip", ip)
PY
)
rc=$(printf '%s' "$res" | awk '{print $2}')
rip=$(printf '%s' "$res" | awk '{print $4}')
if [ "$rc" = "0" ] && [ "$rip" = "$RELAY_IP" ]; then say "DoT $PROBE_DOMAIN" "OK → $rip"; else say "DoT $PROBE_DOMAIN" "FAIL ($res)"; FAIL=1; fi

# 4) DoH GET: 200 + application/dns-message + đúng IP
echo
echo "== 4. DoH (HTTPS) =="
q=$(python3 - "$PROBE_DOMAIN" <<'PY'
import base64, sys
name = sys.argv[1]
q = b"\x12\x34\x01\x00\x00\x01\x00\x00\x00\x00\x00\x00" + b"".join(
    bytes([len(l)]) + l.encode() for l in name.split(".")) + b"\x00\x00\x01\x00\x01"
print(base64.urlsafe_b64encode(q).decode().rstrip("="))
PY
)
meta=$(curl -s -m 20 -H 'accept: application/dns-message' "$DOH_URL?dns=$q" -o /tmp/.doh-probe -w '%{http_code} %{content_type}')
say "GET $DOH_URL" "$meta"
case "$meta" in
  200*application/dns-message*) ;;
  *) FAIL=1;;
esac
if grep -aqF "$(printf '%s' "$RELAY_IP" | awk -F. '{printf "\\x%02x\\x%02x\\x%02x\\x%02x", $1,$2,$3,$4}')" /tmp/.doh-probe 2>/dev/null; then
  say "DoH answer" "OK chứa $RELAY_IP"
else
  # grep không hiểu escape \xNN trong một số bản → kiểm bằng python
  ok=$(RELAY_IP="$RELAY_IP" python3 - <<'PY'
import os
ip = bytes(int(x) for x in os.environ["RELAY_IP"].split("."))
print("yes" if ip in open("/tmp/.doh-probe","rb").read() else "no")
PY
)
  if [ "$ok" = "yes" ]; then say "DoH answer" "OK chứa $RELAY_IP"; else say "DoH answer" "FAIL không thấy $RELAY_IP"; FAIL=1; fi
fi
rm -f /tmp/.doh-probe

# 5) DoH POST (một số client chỉ dùng POST)
echo
echo "== 5. DoH POST =="
post=$(PROBE_DOMAIN="$PROBE_DOMAIN" python3 - <<'PY'
import sys, os
name = os.environ["PROBE_DOMAIN"]
q = b"\x12\x34\x01\x00\x00\x01\x00\x00\x00\x00\x00\x00" + b"".join(
    bytes([len(l)]) + l.encode() for l in name.split(".")) + b"\x00\x00\x01\x00\x01"
open("/tmp/.doh-q","wb").write(q)
PY
)
code=$(curl -s -m 20 -X POST -H 'content-type: application/dns-message' -H 'accept: application/dns-message' \
  --data-binary @/tmp/.doh-q "$DOH_URL" -o /dev/null -w '%{http_code}')
if [ "$code" = "200" ]; then say "POST $DOH_URL" "OK 200"; else say "POST $DOH_URL" "FAIL $code"; FAIL=1; fi
rm -f /tmp/.doh-q

echo
[ "$FAIL" -eq 0 ] && echo "==> PRIVATE DNS OK" || echo "==> CO CHANG FAIL"
exit "$FAIL"
