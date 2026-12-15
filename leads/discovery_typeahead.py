"""Fase 1 (alternativa) — Descubrimiento por el desplegable de páginas de la Ad Library.

Se usa cuando Meta bloquea la búsqueda por palabra clave (responde "0 resultados" o
`count` > 0 con `edges` vacíos). Escribe cada búsqueda del nicho en la caja de la Ad Library
(España → Todos los anuncios), recoge las páginas que sugiere el desplegable y abre la vista
de página (view_all_page_id) de cada una para medir sus anuncios activos, igual que el
descubrimiento normal. El resultado tiene el mismo formato que `discover`.
"""
from __future__ import annotations

import asyncio
import json
import logging
import random
import time

from .discovery_meta import LIBRARY, AdLibrary, is_candidate, parse_library_html, summarize_page

log = logging.getLogger("discovery_typeahead")


async def _page_view(lib: AdLibrary, pid: str) -> tuple[int | None, list[dict]]:
    """Vista de página; tolera el 403 inicial con reto JS que Meta resuelve recargando."""
    url = lib._url(view_all_page_id=pid, search_type="page")
    for attempt in range(3):
        await asyncio.sleep(random.uniform(3, 6))
        try:
            await lib._page.goto(url, wait_until="domcontentloaded", timeout=45000)
        except Exception as e:  # noqa: BLE001
            log.warning("goto %s: %s", pid, e)
        await lib._page.wait_for_timeout(7000)
        total, ads, captcha = parse_library_html(await lib._page.content())
        if not captcha and (ads or total == 0):
            return total, ads
        await asyncio.sleep(15 * (attempt + 1))
    raise RuntimeError("vista de página sin datos (bloqueo de Meta)")


async def discover_typeahead(cfg: dict, niche_keys: list[str], known_domains: set[str], max_pages: int,
                             errors: list, on_progress=None, max_views: int = 120,
                             brand_names: list[str] | None = None, max_seconds: int | None = None) -> dict:
    """Con `brand_names` busca esas marcas (candidatas encontradas fuera de Meta) y solo abre
    las páginas sugeridas cuyo nombre contiene la marca."""
    known = set(known_domains)
    qualified, rejected = [], []
    seen: set[str] = set()
    n_queries = views = fails = 0
    deadline = time.monotonic() + max_seconds if max_seconds else None
    timed_out = lambda: deadline is not None and time.monotonic() > deadline

    def progress():
        if on_progress:
            on_progress({"qualified": qualified, "rejected": rejected, "queries": n_queries,
                         "page_views": views, "errors": errors, "partial": True})
    async with AdLibrary(cfg["meta"]["country"], delay=(2.0, 4.0)) as lib:
        page = lib._page
        sugg: dict[str, dict] = {}

        async def on_response(r):
            if "graphql" not in r.url:
                return
            try:
                t = await r.text()
            except Exception:  # noqa: BLE001
                return
            if '"typeahead_suggestions"' in t:
                try:
                    for s in json.loads(t)["data"]["ad_library_main"]["typeahead_suggestions"]["page_results"] or []:
                        sugg.setdefault(s["page_id"], s)
                except (KeyError, TypeError, json.JSONDecodeError):
                    pass

        page.on("response", on_response)
        plan = ([("marca", b) for b in brand_names] if brand_names else
                [(k, q) for k in niche_keys for q in cfg["niches"][k]["queries"]])
        for key, q in plan:
            if True:
                if len(qualified) >= max_pages or views >= max_views or fails >= 4 or timed_out():
                    break
                n_queries += 1
                sugg.clear()
                try:
                    await page.goto(f"{LIBRARY}?country={lib.country}", wait_until="domcontentloaded", timeout=45000)
                    await page.wait_for_timeout(4000)
                    await page.get_by_text("Categoría de anuncio", exact=True).click()
                    await page.get_by_text("Todos los anuncios", exact=True).first.click()
                    box = page.locator("input[type='search']").first
                    await box.click()
                    await box.fill(q[:-1])
                    await box.press_sequentially(q[-1], delay=200)
                    await page.wait_for_timeout(5000)
                except Exception as e:  # noqa: BLE001
                    errors.append({"fase": "meta", "ref": q, "error": f"desplegable: {e}"[:200]})
                    continue
                cands = [s for s in sugg.values() if s["page_id"] not in seen]
                if brand_names:
                    norm = lambda x: "".join(c for c in x.lower() if c.isalnum())
                    cands = [s for s in cands if norm(q) in norm(s["name"]) or norm(s["name"]) in norm(q)][:3]
                log.info("%r → %s páginas sugeridas", q, len(cands))
                for s in cands:
                    if len(qualified) >= max_pages or views >= max_views or fails >= 4 or timed_out():
                        break
                    pid = s["page_id"]
                    seen.add(pid)
                    if (s.get("likes") or 0) > cfg["icp"].get("max_page_likes", 10**9):
                        rejected.append({"page_id": pid, "page_name": s["name"], "domain": None,
                                         "motivo": "marca demasiado grande", "niche": key})
                        continue
                    views += 1
                    try:
                        total, ads = await _page_view(lib, pid)
                        fails = 0
                    except Exception as e:  # noqa: BLE001
                        fails += 1
                        errors.append({"fase": "meta", "ref": pid, "error": str(e)[:200]})
                        continue
                    if not ads:
                        rejected.append({"page_id": pid, "page_name": s["name"], "domain": None,
                                         "motivo": "sin anuncios activos", "niche": key})
                        continue
                    pg = summarize_page(pid, total, ads)
                    pg.update({"niche": key, "found_with_query": q, "ig_username": s.get("ig_username"),
                               "ig_followers": s.get("ig_followers"), "page_name": pg["page_name"] or s["name"],
                               "page_likes": pg["page_likes"] or s.get("likes"),
                               "similar_pages": [], "discovered_via": "typeahead"})
                    ok, why = is_candidate(pg, cfg, known)
                    if ok:
                        qualified.append(pg)
                        known.add(pg["domain"])
                        log.info("✓ %s (%s) %s anuncios, desde %s", pg["page_name"], pg["domain"],
                                 pg["active_ads"], pg["oldest_active_ad"])
                    else:
                        rejected.append({"page_id": pid, "page_name": pg["page_name"], "domain": pg["domain"],
                                         "motivo": why, "niche": key})
                    if not ok:
                        log.info("✗ %s (%s): %s", pg["page_name"], pg["domain"], why)
                    progress()
        if timed_out():
            errors.append({"fase": "meta", "ref": "tiempo", "error": f"límite de {max_seconds}s alcanzado; descubrimiento parado con lo guardado"})
        if fails >= 4:
            errors.append({"fase": "meta", "ref": "vista de página", "error": "4 fallos seguidos; descubrimiento detenido"})
    return {"qualified": qualified, "rejected": rejected, "queries": n_queries, "page_views": views,
            "via": "typeahead"}
