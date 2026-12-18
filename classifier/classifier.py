#!/usr/bin/env python3
"""Smart-DNS classifier — DNS forwarder biết phân loại hostname.

dnsmasq (server=127.0.0.1#5054) -> classifier -> cf-doh-proxy (127.0.0.1#5053)

Với service "auto" đang bật (egress != direct):
  - query name khớp ruleset (vd youtube) -> trả A = RELAY_IP (và rỗng cho AAAA/HTTPS)
  - query name khác nhưng CNAME chain của câu trả lời trỏ vào ruleset -> cũng trả RELAY_IP
  - còn lại: trả nguyên câu trả lời upstream
Nhờ vậy domain mới (vd rr12---sn-xxx.googlevideo.com, yt3.ggpht.com, ...) được
route ngay từ request đầu mà không cần danh sách tĩnh.
"""
import asyncio
import os
import socket
import struct
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import common  # noqa: E402

RELAY_TTL = 60


def parse_question(data):
    if len(data) < 12:
        raise ValueError("short packet")
    i = 12
    labels = []
    while True:
        if i >= len(data):
            raise ValueError("truncated qname")
        n = data[i]
        if n == 0:
            i += 1
            break
        if n & 0xC0:
            raise ValueError("compressed qname in question")
        labels.append(data[i + 1:i + 1 + n].decode("ascii", "ignore"))
        i += 1 + n
        if len(labels) > 30:
            raise ValueError("qname too deep")
    if i + 4 > len(data):
        raise ValueError("truncated qtype")
    qtype, qclass = struct.unpack("!HH", data[i:i + 4])
    return ".".join(labels).lower(), qtype, qclass, i + 4


def read_name(data, off):
    labels = []
    jumped = False
    ret = off
    hops = 0
    while True:
        if off >= len(data):
            raise ValueError("name out of range")
        n = data[off]
        if n == 0:
            off += 1
            break
        if (n & 0xC0) == 0xC0:
            if off + 1 >= len(data):
                raise ValueError("bad pointer")
            ptr = ((n & 0x3F) << 8) | data[off + 1]
            if not jumped:
                ret = off + 2
            jumped = True
            off = ptr
            hops += 1
            if hops > 20:
                raise ValueError("pointer loop")
        else:
            labels.append(data[off + 1:off + 1 + n].decode("ascii", "ignore"))
            off += 1 + n
    return ".".join(labels).lower(), (ret if jumped else off)


def extract_cnames(resp):
    out = []
    try:
        qd, an = struct.unpack("!HH", resp[4:8])
        off = 12
        for _ in range(qd):
            _, off = read_name(resp, off)
            off += 4
        for _ in range(an):
            _, off = read_name(resp, off)
            if off + 10 > len(resp):
                break
            rtype, _rclass, _ttl, rdlen = struct.unpack("!HHIH", resp[off:off + 10])
            off += 10
            if rtype == 5 and rdlen and off + rdlen <= len(resp):
                try:
                    name, _ = read_name(resp, off)
                    out.append(name)
                except ValueError:
                    pass
            off += rdlen
    except Exception:  # noqa: BLE001
        pass
    return out


def synth_response(query, qtype, qend, relay_ip, ttl=RELAY_TTL):
    qflags = struct.unpack("!H", query[2:4])[0]
    flags = 0x8080 | (qflags & 0x0100)  # QR + RA, giữ RD
    question = query[12:qend]
    if qtype == 1:  # A
        hdr = query[:2] + struct.pack("!HHHHH", flags, 1, 1, 0, 0)
        ans = b"\xc0\x0c" + struct.pack("!HHIH", 1, 1, ttl, 4) + socket.inet_aton(relay_ip)
        return hdr + question + ans
    # AAAA / HTTPS(SVCB) / ... : rỗng để client dùng A (tránh lộ IP thật/hint)
    hdr = query[:2] + struct.pack("!HHHHH", flags, 1, 0, 0, 0)
    return hdr + question


class Classifier:
    def __init__(self, cfg):
        self.relay_ip = cfg.get("RELAY_IP", "")
        if not self.relay_ip:
            raise SystemExit("RELAY_IP chưa cấu hình")
        up = cfg.get("CLASSIFIER_UPSTREAM", "127.0.0.1:5053")
        self.up_host, self.up_port = up.rsplit(":", 1)
        self.up_port = int(self.up_port)
        self.rulesets = common.load_rulesets(cfg)
        self.policy = common.Policy(cfg, self.rulesets)
        self.stats = {"override": 0, "pass": 0, "cname": 0}

    def active_suffixes(self):
        active = self.policy.auto_rulesets_active()
        if not active:
            return set()
        out = set()
        for n in active:
            out |= self.rulesets[n].get()
        return out

    async def forward_udp(self, data, timeout=4.0):
        loop = asyncio.get_running_loop()
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.setblocking(False)
        try:
            await loop.sock_sendto(s, data, (self.up_host, self.up_port))
            return await asyncio.wait_for(loop.sock_recv(s, 4096), timeout)
        finally:
            s.close()

    async def forward_tcp(self, data, timeout=4.0):
        reader, writer = await asyncio.wait_for(
            asyncio.open_connection(self.up_host, self.up_port), timeout)
        try:
            writer.write(struct.pack("!H", len(data)) + data)
            await writer.drain()
            hdr = await asyncio.wait_for(reader.readexactly(2), timeout)
            n = struct.unpack("!H", hdr)[0]
            return await asyncio.wait_for(reader.readexactly(n), timeout)
        finally:
            writer.close()

    async def resolve(self, data):
        try:
            qname, qtype, _qclass, qend = parse_question(data)
        except Exception:  # noqa: BLE001
            return None
        suffixes = self.active_suffixes()
        if suffixes and common.suffix_match(qname, suffixes):
            self.stats["override"] += 1
            return synth_response(data, qtype, qend, self.relay_ip)
        try:
            resp = await self.forward_udp(data)
        except Exception:  # noqa: BLE001
            return None
        if resp and len(resp) >= 4 and (resp[2] & 0x02):  # TC -> thử TCP
            try:
                resp = await self.forward_tcp(data)
            except Exception:  # noqa: BLE001
                pass
        if resp and suffixes:
            for cname in extract_cnames(resp):
                if common.suffix_match(cname, suffixes):
                    self.stats["cname"] += 1
                    return synth_response(data, qtype, qend, self.relay_ip)
        self.stats["pass"] += 1
        return resp


class UDPProto(asyncio.DatagramProtocol):
    def __init__(self, app):
        self.app = app
        self.transport = None

    def connection_made(self, transport):
        self.transport = transport

    def datagram_received(self, data, addr):
        asyncio.create_task(self._handle(data, addr))

    async def _handle(self, data, addr):
        resp = await self.app.resolve(data)
        if resp:
            try:
                self.transport.sendto(resp, addr)
            except Exception:  # noqa: BLE001
                pass


def main():
    cfg = common.load_config()
    listen = cfg.get("CLASSIFIER_LISTEN", "127.0.0.1:5054")
    lhost, lport = listen.rsplit(":", 1)
    lport = int(lport)
    app = Classifier(cfg)

    async def main_async():
        loop = asyncio.get_running_loop()
        await loop.create_datagram_endpoint(lambda: UDPProto(app), local_addr=(lhost, lport))

        async def handle_tcp(reader, writer):
            try:
                while True:
                    hdr = await asyncio.wait_for(reader.readexactly(2), 15)
                    n = struct.unpack("!H", hdr)[0]
                    data = await asyncio.wait_for(reader.readexactly(n), 15)
                    resp = await app.resolve(data)
                    if not resp:
                        break
                    writer.write(struct.pack("!H", len(resp)) + resp)
                    await writer.drain()
            except Exception:  # noqa: BLE001
                pass
            finally:
                try:
                    writer.close()
                except Exception:  # noqa: BLE001
                    pass

        server = await asyncio.start_server(handle_tcp, lhost, lport)
        print(f"[classifier] DNS {lhost}:{lport} udp+tcp -> {app.up_host}:{app.up_port} "
              f"relay={app.relay_ip}", flush=True)
        async with server:
            await server.serve_forever()

    asyncio.run(main_async())


if __name__ == "__main__":
    main()
