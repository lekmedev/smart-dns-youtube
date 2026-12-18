#!/usr/bin/env python3
"""Smart-DNS SNI router — service ở giữa: đọc SNI trong ClientHello (không giải mã TLS),
tra policy (state.json panel), rồi đẩy sang relay của egress tương ứng hoặc dial thẳng.

Traefik catch-all TCP router (mọi SNI trừ host local) -> 172.17.0.1:9451 -> đây.
- SNI khớp service có egress != direct -> nối vào backend của egress đó (nginx relay
  trong netns VPN, vd 172.17.0.1:9444 cho vpn-al); nginx tự đọc SNI và dial qua tunnel.
- Không khớp / egress direct -> dial thẳng <sni>:443 từ creek.
"""
import asyncio
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import common  # noqa: E402


def parse_sni(data):
    """Trả SNI (lowercase) từ TLS ClientHello record, None nếu không có."""
    if len(data) < 5 or data[0] != 0x16:
        return None
    p = 5
    if len(data) < p + 4 or data[p] != 0x01:  # handshake type client_hello
        return None
    q = p + 4 + 2 + 32  # version + random
    if q >= len(data):
        return None
    sid_len = data[q]
    q += 1 + sid_len
    if q + 2 > len(data):
        return None
    cs_len = int.from_bytes(data[q:q + 2], "big")
    q += 2 + cs_len
    if q >= len(data):
        return None
    comp_len = data[q]
    q += 1 + comp_len
    if q + 2 > len(data):
        return None
    ext_total = int.from_bytes(data[q:q + 2], "big")
    q += 2
    end = min(len(data), q + ext_total)
    while q + 4 <= end:
        etype = int.from_bytes(data[q:q + 2], "big")
        elen = int.from_bytes(data[q + 2:q + 4], "big")
        q += 4
        if etype == 0 and q + 2 <= len(data):
            r = q + 2  # bỏ list length
            stop = min(len(data), q + elen)
            while r + 3 <= stop:
                ntype = data[r]
                nlen = int.from_bytes(data[r + 1:r + 3], "big")
                if ntype == 0 and r + 3 + nlen <= len(data):
                    return data[r + 3:r + 3 + nlen].decode("ascii", "ignore").lower()
                r += 3 + nlen
        q += elen
    return None


async def read_client_hello(reader, timeout=8.0):
    """Đọc record(s) đầu tiên cho tới khi có SNI. Trả (bytes, sni) hoặc (bytes, None)."""
    data = b""
    try:
        while len(data) < 5:
            chunk = await asyncio.wait_for(reader.read(4096), timeout)
            if not chunk:
                return data, None
            data += chunk
        if data[0] != 0x16:
            return data, None
        for _ in range(3):
            need = 5 + int.from_bytes(data[3:5], "big")
            while len(data) < need:
                chunk = await asyncio.wait_for(reader.read(need - len(data)), timeout)
                if not chunk:
                    break
                data += chunk
            sni = parse_sni(data)
            if sni or len(data) < need:
                return data, sni
            # record kế tiếp (ClientHello trải nhiều record)
            extra = await asyncio.wait_for(reader.read(4096), timeout)
            if not extra:
                break
            data += extra
    except Exception:  # noqa: BLE001
        pass
    return data, parse_sni(data)


async def pipe(src, dst):
    try:
        while True:
            chunk = await src.read(65536)
            if not chunk:
                break
            dst.write(chunk)
            await dst.drain()
    except Exception:  # noqa: BLE001
        pass
    finally:
        try:
            dst.close()
        except Exception:  # noqa: BLE001
            pass


class Router:
    def __init__(self, cfg):
        self.rulesets = common.load_rulesets(cfg)
        self.policy = common.Policy(cfg, self.rulesets)

    async def handle(self, reader, writer):
        buf, sni = await read_client_hello(reader)
        if not buf:
            writer.close()
            return
        if not sni:
            print("[router] không đọc được SNI -> đóng", flush=True)
            writer.close()
            return
        egress = self.policy.match_host(sni)
        backend = self.policy.backend_for(egress)
        target = backend or f"{sni}:443"
        if ":" in target:
            host, port = target.rsplit(":", 1)
            port = int(port)
        else:
            host, port = target, 443
        try:
            up_reader, up_writer = await asyncio.wait_for(asyncio.open_connection(host, port), 12)
        except Exception as e:  # noqa: BLE001
            print(f"[router] {sni} egress={egress or 'direct'} -> {target} LỖI: {e}", flush=True)
            writer.close()
            return
        print(f"[router] {sni} egress={egress or 'direct'} -> {target}", flush=True)
        try:
            up_writer.write(buf)
            await up_writer.drain()
        except Exception:  # noqa: BLE001
            writer.close()
            return
        await asyncio.gather(pipe(reader, up_writer), pipe(up_reader, writer))


def main():
    cfg = common.load_config()
    listen = cfg.get("ROUTER_LISTEN", "172.17.0.1:9451")
    lhost, lport = listen.rsplit(":", 1)
    lport = int(lport)
    router = Router(cfg)

    async def main_async():
        server = await asyncio.start_server(router.handle, lhost, lport)
        print(f"[router] SNI router {lhost}:{lport}", flush=True)
        async with server:
            await server.serve_forever()

    asyncio.run(main_async())


if __name__ == "__main__":
    main()
