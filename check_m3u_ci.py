#!/usr/bin/env python3
"""Health-check curado para Mekiem TV Data (ejecución local desde Chile y GitHub Actions).

Revisa fuentes públicas legales definidas en sources_config.json (excluyendo
la propia lista generada), filtra categorías globales a señales relevantes para
Chile / España / LATAM / español, descarta URLs con placeholders literales
(p. ej. [DEVICE_ID], [IP]), deduplica URLs triviales (?PlaylistM3UCL), y:
  - En ejecución LOCAL (Chile): conserva estrictamente los canales OK (200/206 + HLS válido).
  - En GITHUB_ACTIONS=true (EE. UU./EU): conserva OK + señales chilenas marcadas GEO/403
    para no perder canales chilenos geobloqueados al verificar desde fuera de Chile.
"""

from __future__ import annotations

import concurrent.futures
import datetime as dt
import json
import os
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
WORKERS = 24
ATTR_RE = re.compile(r'([a-zA-Z0-9_-]+)="([^"]*)"')
PLACEHOLDER_RE = re.compile(r"\[(?:DEVICE_ID|IP|UA|IFA_TYPE|APP_BUNDLE|LMT|DNS|US_PRIVACY|CACHEBUST)\]", re.IGNORECASE)
GEO_MARKER = "Ⓖ"

TARGET_ROLES = {
    "primary_chile_hd",
    "chile_curated",
    "chile_extended",
    "chile_backup",
    "chile_cultural_university",
    "spain_tdt",
    "news_global",
    "documentary_global",
    "movies_global",
}

SPANISH_COUNTRIES = {
    "CL", "ES", "AR", "MX", "CO", "PE", "UY", "EC", "BO", "PY", "VE",
    "CR", "PA", "DO", "GT", "HN", "SV", "NI", "CU", "PR",
}

SPANISH_KEYWORDS = (
    "español", "espanol", "spanish", "latino", "latam", "chile", "tvn",
    "canal 13", "mega", "chilevision", "chilevisión", "dw español",
    "rtve", "euronews", "france 24", "noticias", "noticiero", "24 horas",
    "telesur", "cine", "documental", "cultura", "tv senado", "biobio",
    "bio bio", "uchile", "utalca", "tvu", "tv+", "meganoticias", "t13",
)

GROUP_BY_CATEGORY_HINT = {
    "NOTICIAS": "Noticias",
    "DOCUMENTALES": "Documentales",
    "CINE_GRATIS": "Cine Gratis",
}

CHILE_ROLES = {
    "primary_chile_hd",
    "chile_curated",
    "chile_extended",
    "chile_backup",
}


@dataclass
class Entry:
    source_id: str
    role: str
    priority: int
    country_hint: str
    category_hint: str
    extinf: str
    extra_lines: List[str]
    name: str
    group: str
    tvg_id: str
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


def canonical_url(url: str) -> str:
    """Normaliza parámetros triviales (como ?PlaylistM3UCL) para deduplicar."""
    cleaned = re.sub(r"([?&])PlaylistM3UCL(?:&|$)", r"\1", url.strip(), flags=re.IGNORECASE)
    return cleaned.rstrip("?&").lower()


def is_spanish_relevant(entry: Entry) -> bool:
    if entry.country_hint in SPANISH_COUNTRIES:
        return True
    low_id = entry.tvg_id.lower()
    for cc in SPANISH_COUNTRIES:
        tag = f".{cc.lower()}"
        if low_id.endswith(tag) or f"{tag}@" in low_id:
            return True
    low_name = entry.name.lower()
    for cc in SPANISH_COUNTRIES:
        if f"[{cc}]" in entry.name.upper():
            return True
    low_group = entry.group.lower()
    return any(kw in low_name or kw in low_group for kw in SPANISH_KEYWORDS)


def inject_attr(extinf: str, attr_name: str, attr_value: str) -> str:
    if not attr_value or f'{attr_name.lower()}="' in extinf.lower():
        return extinf
    comma = find_title_comma(extinf)
    if comma >= 0:
        return f'{extinf[:comma]} {attr_name}="{attr_value}"{extinf[comma:]}'
    return extinf


def parse_m3u(content: str, source_id: str, role: str, priority: int, country_hint: str, category_hint: str) -> List[Entry]:
    entries: List[Entry] = []
    extinf: Optional[str] = None
    extra: List[str] = []
    name = ""
    group = ""
    tvg_id = ""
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
            group = attrs.get("group-title", "")
            tvg_id = attrs.get("tvg-id", "")
            name = title or attrs.get("tvg-name", "") or tvg_id or "Sin nombre"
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
            if PLACEHOLDER_RE.search(line):
                extinf = None
                extra = []
                continue
            fixed = inject_attr(extinf, "tvg-country", country_hint)
            if not group and category_hint in GROUP_BY_CATEGORY_HINT:
                group = GROUP_BY_CATEGORY_HINT[category_hint]
                fixed = inject_attr(fixed, "group-title", group)
            is_geo = GEO_MARKER in name or "geo-blocked" in name.lower()
            entries.append(
                Entry(
                    source_id=source_id,
                    role=role,
                    priority=priority,
                    country_hint=country_hint,
                    category_hint=category_hint,
                    extinf=fixed,
                    extra_lines=extra,
                    name=name,
                    group=group,
                    tvg_id=tvg_id,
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
    is_ci = os.environ.get("GITHUB_ACTIONS", "").lower() == "true"
    mode = "GITHUB_ACTIONS (OK + GEO chileno)" if is_ci else "LOCAL/CHILE (solo OK)"
    print(f"Modo de ejecución: {mode}")

    cfg = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
    sources = [
        s for s in cfg.get("channel_sources", [])
        if s.get("role") in TARGET_ROLES and s.get("url", "").startswith("http")
    ]

    all_entries: List[Entry] = []
    seen_canon = set()
    source_stats: Dict[str, Dict[str, int]] = {}

    for src in sorted(sources, key=lambda x: x.get("priority", 99)):
        sid = src["id"]
        role = src.get("role", "")
        country_hint = src.get("country_hint", "")
        category_hint = src.get("category_hint", "")
        try:
            text = fetch_text(src["url"])
            parsed = parse_m3u(text, sid, role, int(src.get("priority", 99)), country_hint, category_hint)
            raw_count = len(parsed)

            # Pre-filter global/multi-country lists to CL/ES/LATAM/Spanish before probing
            if role in {"chile_cultural_university", "news_global", "documentary_global", "movies_global"}:
                parsed = [e for e in parsed if is_spanish_relevant(e)]

            added = 0
            for e in parsed:
                key = canonical_url(e.url)
                if key not in seen_canon:
                    seen_canon.add(key)
                    all_entries.append(e)
                    added += 1

            source_stats[sid] = {
                "raw": raw_count,
                "filtered": len(parsed),
                "queued": added,
                "ok": 0,
                "geo_kept": 0,
                "failed": 0,
            }
            print(f"[{sid}] {raw_count} leídas -> {len(parsed)} relevantes -> {added} únicas en cola")
        except Exception as exc:
            print(f"[{sid}] ERROR descargando: {exc}")
            source_stats[sid] = {"raw": 0, "filtered": 0, "queued": 0, "ok": 0, "geo_kept": 0, "failed": 0, "error": str(exc)[:120]}  # type: ignore[dict-item]

    print(f"\nVerificando {len(all_entries)} URLs únicas ({WORKERS} hilos, timeout {TIMEOUT_S:.1f}s)...")
    ssl_ctx = ssl.create_default_context()
    counts = {"OK": 0, "GEO_403": 0, "NOT_FOUND": 0, "TIMEOUT": 0, "INVALID_HLS": 0, "ERROR": 0}
    kept: List[tuple[Entry, str, int]] = []
    done = 0

    with concurrent.futures.ThreadPoolExecutor(max_workers=WORKERS) as pool:
        futs = [pool.submit(check_one, e, ssl_ctx) for e in all_entries]
        for fut in concurrent.futures.as_completed(futs):
            entry, status, _code, ms = fut.result()
            counts[status] = counts.get(status, 0) + 1
            done += 1
            if status == "OK":
                kept.append((entry, "OK", ms))
                source_stats[entry.source_id]["ok"] += 1
            elif is_ci and entry.role in CHILE_ROLES and (status == "GEO_403" or entry.is_geo_hint):
                kept.append((entry, "GEO", ms))
                source_stats[entry.source_id]["geo_kept"] += 1
            else:
                source_stats[entry.source_id]["failed"] += 1
            if done % 50 == 0 or done == len(all_entries):
                print(
                    f"\rProgreso: {done}/{len(all_entries)} | OK: {counts['OK']} | 403: {counts['GEO_403']} | "
                    f"404: {counts['NOT_FOUND']} | Timeout: {counts['TIMEOUT']} | Error: {counts['ERROR'] + counts['INVALID_HLS']}",
                    end="",
                    flush=True,
                )

    kept.sort(key=lambda item: (item[0].priority, 0 if item[1] == "OK" else 1, item[2]))

    now_iso = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    lines = [
        "#EXTM3U",
        f"# Mekiem TV - canales_probados.m3u ({now_iso} | modo={ 'ci' if is_ci else 'local_cl' })",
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
        "mode": "ci" if is_ci else "local_cl",
        "total_checked": len(all_entries),
        "kept_total": len(kept),
        "counts": counts,
        "sources": source_stats,
    }
    OUT_STATUS.write_text(json.dumps(summary, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print(f"\n\nListo: {len(kept)}/{len(all_entries)} conservados -> {OUT_M3U.name}")
    print(json.dumps(counts, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
