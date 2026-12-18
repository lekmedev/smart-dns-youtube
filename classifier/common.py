#!/usr/bin/env python3
"""Shared helpers cho smart-dns-classifier + snirouter (stdlib, py3.8+).

- đọc config.env (KEY=VALUE), biến môi trường thắng file
- đọc state.json của panel để biết service nào là "auto" và egress nào
- ruleset domain (mặc định geosite:youtube của v2fly) + cache đĩa, tự refresh
"""
import json
import os
import threading
import time
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))


def load_config(path=None):
    path = path or os.environ.get("CLASSIFIER_ENV") or os.path.join(HERE, "config.env")
    cfg = {}
    if os.path.exists(path):
        with open(path, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, v = line.split("=", 1)
                cfg[k.strip()] = v.strip().strip('"').strip("'")
    cfg.update(os.environ)
    return cfg


def suffix_match(name, suffixes):
    """Label-aligned suffix match: youtube.com khớp a.youtube.com, không khớp notyoutube.com."""
    name = name.lower().rstrip(".")
    while name:
        if name in suffixes:
            return True
        i = name.find(".")
        if i == -1:
            return False
        name = name[i + 1:]
    return False


def parse_ruleset_text(text):
    """v2fly domain-list-community: mỗi dòng 1 domain, có thể 'full:x', 'domain:x',
    thuộc tính sau khoảng trắng ('ggpht.cn @cn'), bỏ regexp:/keyword:."""
    out = set()
    for line in text.splitlines():
        line = line.split("#", 1)[0].strip()
        if not line:
            continue
        tok = line.split()[0].lower()
        if tok.startswith(("regexp:", "keyword:")):
            continue
        if tok.startswith("full:"):
            tok = tok[5:]
        elif tok.startswith("domain:"):
            tok = tok[7:]
        tok = tok.rstrip(".")
        if tok:
            out.add(tok)
    return out


class Ruleset:
    """Một bộ domain (vd youtube). get() trả set suffix, tự refresh nền khi quá hạn."""

    def __init__(self, name, url, builtin, cache_dir, refresh_hours=24):
        self.name = name
        self.url = url
        self.builtin = set(d.lower().rstrip(".") for d in builtin)
        self.cache_file = os.path.join(cache_dir, name + ".txt")
        self.refresh_secs = max(300, int(refresh_hours * 3600))
        self._lock = threading.Lock()
        self._refreshing = False
        self._set = set(self.builtin)
        self._loaded_at = 0.0
        self._load_cache()
        self._maybe_refresh()

    def _load_cache(self):
        try:
            st = os.stat(self.cache_file)
            if time.time() - st.st_mtime <= self.refresh_secs:
                with open(self.cache_file, encoding="utf-8") as f:
                    self._set = self.builtin | parse_ruleset_text(f.read())
                self._loaded_at = st.st_mtime
        except OSError:
            pass

    def _maybe_refresh(self):
        if not self.url or time.time() - self._loaded_at < self.refresh_secs:
            return
        with self._lock:
            if self._refreshing or time.time() - self._loaded_at < self.refresh_secs:
                return
            self._refreshing = True
        t = threading.Thread(target=self._fetch, daemon=True)
        t.start()

    def _fetch(self):
        try:
            req = urllib.request.Request(self.url, headers={"User-Agent": "smart-dns-classifier/1"})
            with urllib.request.urlopen(req, timeout=15) as r:
                text = r.read().decode("utf-8", "replace")
            parsed = parse_ruleset_text(text)
            if parsed:
                os.makedirs(os.path.dirname(self.cache_file) or ".", exist_ok=True)
                tmp = self.cache_file + ".tmp"
                with open(tmp, "w", encoding="utf-8") as f:
                    f.write(text)
                os.replace(tmp, self.cache_file)
                self._set = self.builtin | parsed
                self._loaded_at = time.time()
        except Exception as e:  # noqa: BLE001
            print(f"[ruleset {self.name}] fetch lỗi, dùng cache/builtin: {e}", flush=True)
        finally:
            with self._lock:
                self._refreshing = False

    def get(self):
        self._maybe_refresh()
        return self._set


def load_rulesets(cfg):
    """Đọc rulesets.json (cạnh script) và trả dict name -> Ruleset."""
    path = cfg.get("RULESETS_FILE") or os.path.join(HERE, "rulesets.json")
    cache_dir = cfg.get("RULESET_CACHE") or "/tmp/smart-dns-rulesets"
    try:
        with open(path, encoding="utf-8") as f:
            spec = json.load(f)
    except OSError:
        spec = {}
    out = {}
    for name, s in spec.items():
        out[name] = Ruleset(
            name,
            s.get("url", ""),
            s.get("builtin", []),
            cache_dir,
            refresh_hours=float(s.get("refresh_hours", 24)),
        )
    return out


class Policy:
    """state.json của panel: service {name, egress, domains, auto?}."""

    def __init__(self, cfg, rulesets):
        self.state_file = cfg.get("STATE_FILE", "")
        self.rulesets = rulesets
        self._mtime = None
        self._services = []
        self._egress_cache = {}
        self._egress_mtime = None
        self.builtin_file = cfg.get("BUILTIN_EGRESSES", "")
        self.registry_file = cfg.get("EGRESS_REGISTRY", "")

    def _reload_state(self):
        if not self.state_file:
            return
        try:
            st = os.stat(self.state_file)
        except OSError:
            return
        if st.st_mtime == self._mtime:
            return
        try:
            with open(self.state_file, encoding="utf-8") as f:
                data = json.load(f)
            self._services = [s for s in (data.get("services") or []) if isinstance(s, dict)]
            self._mtime = st.st_mtime
        except Exception as e:  # noqa: BLE001
            print(f"[policy] state.json lỗi: {e}", flush=True)

    def services(self):
        self._reload_state()
        return self._services

    def auto_rulesets_active(self):
        """Các ruleset đang bật: service có auto + egress != direct. Trả set tên ruleset."""
        out = set()
        for s in self.services():
            auto = (s.get("auto") or "").strip()
            if auto and s.get("egress") not in (None, "", "direct"):
                for n in auto.split(","):
                    n = n.strip()
                    if n in self.rulesets:
                        out.add(n)
        return out

    def match_host(self, host):
        """Trả egress cho hostname (static domain hoặc auto ruleset), None = direct."""
        host = host.lower().rstrip(".")
        for s in self.services():
            doms = [d.strip().lower() for d in (s.get("domains") or []) if d.strip()]
            if suffix_match(host, set(doms)):
                return s.get("egress") or "direct"
        for s in self.services():
            auto = (s.get("auto") or "").strip()
            if not auto:
                continue
            for n in auto.split(","):
                n = n.strip()
                rs = self.rulesets.get(n)
                if rs and suffix_match(host, rs.get()):
                    return s.get("egress") or "direct"
        return None

    def _load_egress_backends(self):
        mtimes = []
        for p in (self.builtin_file, self.registry_file):
            try:
                mtimes.append((p, os.stat(p).st_mtime))
            except OSError:
                mtimes.append((p, 0))
        key = tuple(mtimes)
        if key == self._egress_mtime:
            return
        backends = {}
        for p, _ in mtimes:
            try:
                with open(p, encoding="utf-8") as f:
                    d = json.load(f)
                for name, info in d.items():
                    if isinstance(info, dict) and info.get("backend"):
                        backends[name] = info["backend"]
            except Exception:  # noqa: BLE001
                pass
        self._egress_cache = backends
        self._egress_mtime = key

    def backend_for(self, egress):
        """Địa chỉ relay (host:port) cho egress; None = direct (dial thẳng target:443)."""
        if not egress or egress == "direct":
            return None
        self._load_egress_backends()
        return self._egress_cache.get(egress)
