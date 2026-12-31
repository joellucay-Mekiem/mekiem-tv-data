#!/usr/bin/env python3
"""Health-check automatizado para GitHub Actions (Mekiem TV Data).

Revisa las fuentes públicas legales definidas en sources_config.json (excluyendo
la propia lista generada), elimina enlaces muertos (404, timeout, no-HLS) y
CONSERVA los canales que responden 401/403 o vienen marcados como GEO (Ⓖ),
porque los runners de GitHub Actions corren fuera de Chile.
"""

from __future__ import annotations

import concurrent.futures
import datetime as dt
import json
import pathlib
import re
import ssl
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from typing import Dict, List, Optional

ROOT = pathlib.Path(__file__).resolve().parent
CONFIG_FILE = ROOT / "sources_config.json"
OUT_M3U = ROOT / "canales_probados.m3u"
OUT_STATUS = ROOT / "status.json"

DEFAULT_UA = "VLC/3.0.24 LibVLC/3.0.24"
TIMEOUT_S = 5.0
WORKERS = 20
ATTR_RE = re.compile(r'([a-zA-Z0-9_-]+)="([^"]*)"')
GEO_MARKER = "Ⓖ"


@dataclass
class Entry:
    source_id: str
    priority: int
    country_hint: str
    extinf: str
    extra_lines: List[str]
    name: str
    url: str
    user_agent: Optional[str] = None
    referrer: Optional[str] = None
    is_geo_hint: bool = False


def find_title_comma(line: str) -> int:
    in_quotes = False
    for i in range(8, len(line)):
        c = line[i]
        if c == '"':
            in_quotes = not in_quotes
        elif c == "," and not in_quotes:
            return i
    return line.rfind(",")


def parse_m3u(content: str, source_id: str, priority: int, country_hint: str) -> List[Entry]:
    entries: List[Entry] = []
    extinf: Optional[str] = None
    extra: List[str] = []
    name = ""
    ua: Optional[str] = None
    ref: Optional[str] = None

    for raw in content.lstrip("\ufeff").splitlines():
        line = raw.strip()
        if not line:
            continue
        low = line.lower()
        if low.startswith("#extinf:"):
            extinf = line
            extra = []
            ua = None
            ref = None
            comma = find_title_comma(line)
            meta = line[8:comma] if comma >= 0 else line[8:]
            title = line[comma + 1 :].strip() if comma >= 0 else ""
            attrs = {m.group(1).lower(): m.group(2).strip() for m in ATTR_RE.finditer(meta)}
            name = title or attrs.get("tvg-name", "") or attrs.get("tvg-id", "") or "Sin nombre"
        elif low.startswith("#extvlcopt:") and extinf is not None:
            extra.append(line)
            opt = line[11:].strip()
            if "=" in opt:
                k, v = opt.split("=", 1)
                kl = k.strip().lower()
                val = v.strip()
                if kl == "http-user-agent" and val:
                    ua = val
                elif kl in ("http-referrer", "http-referer") and val:
                    ref = val
        elif low.startswith("#"):
            continue
        elif low.startswith(("http://", "https://")) and extinf is not None:
            # Ensure country hint propagates to entries missing tvg-country
            fixed_extinf = extinf
            if country_hint and 'tvg-country="' not in extinf.lower():
                comma = find_title_comma(extinf)
                if comma >= 0:
                    fixed_extinf = f'{extinf[:comma]} tvg-country="{country_hint}"{extinf[comma:]}'
            is_geo = GEO_MARKER in name or "geo-blocked" in name.lower()
            entries.append(
                Entry(
                    source_id=source_id,
                    priority=priority,
                    country_hint=country_hint,
                    extinf=fixed_extinf,
                    extra_lines=extra,
                    name=name,
                    url=line,
                    user_agent=ua,
                    referrer=ref,
                    is_geo_hint=is_geo,
                )
            )
            extinf = None
            extra = []
            ua = None
            ref = None
    return entries


def fetch_text(url: str, timeout: float = 15.0) -> str:
    req = urllib.request.Request(url, headers={"User-Agent": DEFAULT_UA})
    ctx = ssl.create_default_context()
    with urllib.request.urlopen(req, timeout=timeout, context=ctx) as resp:
        return resp.read().decode("utf-8", errors="replace")


def check_one(entry: Entry, ssl_ctx: ssl.SSLContext) -> tuple[Entry, str, Optional[int], int]:
    headers = {"User-Agent": entry.user_agent or DEFAULT_UA}
    if entry.referrer:
        headers["Referer"] = entry.referrer
    req = urllib.request.Request(entry.url, headers=headers, method="GET")
    t0 = time.perf_counter()
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT_S, context=ssl_ctx) as resp:
            code = getattr(resp, "status", None) or resp.getcode()
            ctype = (resp.headers.get("Content-Type") or "").lower()
            sample = resp.read(1024)
            ms = int((time.perf_counter() - t0) * 1000)
            head = sample.decode("utf-8", errors="ignore").lstrip()
            if code in (200, 206):
                if ".m3u8" in entry.url.lower() and not head.startswith("#EXTM3U") and ("html" in ctype or len(sample) > 0):
                    return entry, "INVALID_HLS", code, ms
                return entry, "OK", code, ms
            return entry, "ERROR", code, ms
    except urllib.error.HTTPError as e:
        ms = int((time.perf_counter() - t0) * 1000)
        if e.code in (401, 403):
            return entry, "GEO_403", e.code, ms
        if e.code == 404:
            return entry, "NOT_FOUND", e.code, ms
        return entry, "ERROR", e.code, ms
    except (TimeoutError, urllib.error.URLError) as e:
        ms = int((time.perf_counter() - t0) * 1000)
        reason = getattr(e, "reason", e)
        if isinstance(reason, TimeoutError) or "timed out" in str(reason).lower():
            return entry, "TIMEOUT", None, ms
        return entry, "ERROR", None, ms
    except Exception:
        ms = int((time.perf_counter() - t0) * 1000)
        return entry, "ERROR", None, ms


def main() -> int:
    cfg = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
    # Only check reliable Chile/curated public sources in CI so runtime stays fast (< 2 min)
    target_roles = {"primary_chile_hd", "chile_extended", "chile_cultural_university"}
    sources = [
        s for s in cfg.get("channel_sources", [])
        if s.get("role") in target_roles and s.get("url", "").startswith("http")
    ]

    all_entries: List[Entry] = []
    seen_urls = set()
    source_stats: Dict[str, Dict[str, int]] = {}

    for src in sorted(sources, key=lambda x: x.get("priority", 99)):
        sid = src["id"]
        try:
            text = fetch_text(src["url"])
            parsed = parse_m3u(text, sid, int(src.get("priority", 99)), src.get("country_hint", ""))
            # Keep Chilean / Spanish-tagged entries from multi-country repos like Alplox
            if sid == "alplox_json_teles":
                parsed = [
                    e for e in parsed
                    if "[CL]" in e.name or "[ES]" in e.name or "[AR]" in e.name or "chile" in e.extinf.lower()
                ]
            added = 0
            for e in parsed:
                if e.url not in seen_urls:
                    seen_urls.add(e.url)
                    all_entries.append(e)
                    added += 1
            source_stats[sid] = {"fetched": len(parsed), "queued": added, "ok": 0, "geo_kept": 0}
            print(f"[{sid}] {len(parsed)} leídas, {added} únicas en cola")
        except Exception as exc:
            print(f"[{sid}] ERROR descargando: {exc}")
            source_stats[sid] = {"fetched": 0, "queued": 0, "ok": 0, "geo_kept": 0}

    ssl_ctx = ssl.create_default_context()
    counts = {"OK": 0, "GEO_403": 0, "NOT_FOUND": 0, "TIMEOUT": 0, "INVALID_HLS": 0, "ERROR": 0}
    kept: List[tuple[Entry, str, int]] = []

    with concurrent.futures.ThreadPoolExecutor(max_workers=WORKERS) as pool:
        futs = [pool.submit(check_one, e, ssl_ctx) for e in all_entries]
        for fut in concurrent.futures.as_completed(futs):
            entry, status, _code, ms = fut.result()
            counts[status] = counts.get(status, 0) + 1
            if status == "OK":
                kept.append((entry, status, ms))
                source_stats[entry.source_id]["ok"] += 1
            elif status == "GEO_403" or entry.is_geo_hint:
                # Preserve GEO/403 channels since GitHub Actions runs outside Chile
                kept.append((entry, "GEO", ms))
                source_stats[entry.source_id]["geo_kept"] += 1

    # Preserve priority order then latency
    kept.sort(key=lambda item: (item[0].priority, 0 if item[1] == "OK" else 1, item[2]))

    now_iso = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    lines = [
        "#EXTM3U",
        f"# Mekiem TV - canales_probados.m3u (generado automáticamente {now_iso})",
    ]
    for entry, status, _ms in kept:
        extinf = entry.extinf
        if status == "GEO" and GEO_MARKER not in extinf:
            extinf = f"{extinf} {GEO_MARKER}"
        lines.append(extinf)
        lines.extend(entry.extra_lines)
        lines.append(entry.url)

    OUT_M3U.write_text("\n".join(lines) + "\n", encoding="utf-8")
    summary = {
        "updated_at_utc": now_iso,
        "total_checked": len(all_entries),
        "kept_total": len(kept),
        "counts": counts,
        "sources": source_stats,
    }
    OUT_STATUS.write_text(json.dumps(summary, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print(f"\nListo: {len(kept)}/{len(all_entries)} conservados -> {OUT_M3U.name}")
    print(json.dumps(counts, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
