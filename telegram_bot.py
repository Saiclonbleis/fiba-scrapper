import hashlib
import html
import json
import os
import re
import threading
import time
import uuid
import xml.etree.ElementTree as ET
from datetime import datetime
from pathlib import Path

import httpx
from dotenv import load_dotenv
import polymarket_executor as pe

load_dotenv()

TG_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN")
TG_CHAT_ID = str(os.getenv("TELEGRAM_CHAT_ID", "")).strip()

if not TG_TOKEN or not TG_CHAT_ID:
    raise RuntimeError("Faltan TELEGRAM_BOT_TOKEN o TELEGRAM_CHAT_ID en el archivo .env")

TG_API = f"https://api.telegram.org/bot{TG_TOKEN}"

# ==========================================
# CONFIGURACIÓN GENERAL Y FEEDS RSS
# ==========================================
PENDING_PROPOSALS: dict[str, dict] = {}
RSS_POLL_INTERVAL_SECONDS = 120      # Loop base cada 2 minutos
SLATE_SYNC_INTERVAL_SECONDS = 1800   # Auto-sync cada 30 minutos

RSS_FEEDS = [
    ("Eurohoops_EuroCup", "https://www.eurohoops.net/en/eurocup/feed/", 120),
    ("Eurohoops_EuroLeague", "https://www.eurohoops.net/en/euroleague/feed/", 120),
    (
        "BasketNews_FIBA",
        "https://news.google.com/rss/search?q=site:basketnews.com+intitle:(EuroLeague+OR+EuroCup+OR+\"Injury+Report\")&hl=en-US&gl=US&ceid=US:en",
        600,
    ),
]
FEED_NEXT_ALLOWED: dict[str, float] = {}

NBA_NOISE_WORDS = (
    "nba", "lakers", "warriors", "knicks", "bulls", "nuggets", "pelicans",
    "celtics", "spurs", "grizzlies", "mavericks", "clippers", "bucks",
    "sixers", "76ers", "raptors", "rockets", "thunder", "timberwolves",
    "cavaliers", "pacers", "hornets", "wizards", "pistons", "blazers",
    "lebron", "bronny", "stephen curry", "demar derozan", "josh hart",
    "karl-anthony towns",
)

BASE_DIR = Path(__file__).parent
SEEN_RSS_FILE = BASE_DIR / "seen_rss_news.json"
SLATE_FILE = BASE_DIR / "baseline_slate.json"

RSS_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36",
    "Accept": "application/rss+xml, application/xml, text/xml, */*",
}


# ==========================================
# HELPERS DE TELEGRAM
# ==========================================
def tg_post(method: str, payload: dict, timeout: int = 35) -> dict:
    resp = httpx.post(f"{TG_API}/{method}", json=payload, timeout=timeout)
    resp.raise_for_status()
    return resp.json()


def _split_text_chunks(text: str, max_len: int = 3800) -> list[str]:
    if len(text) <= max_len:
        return [text]
    chunks, current = [], []
    curr_len = 0
    for block in text.split("\n\n"):
        if curr_len + len(block) + 2 > max_len and current:
            chunks.append("\n\n".join(current))
            current = [block]
            curr_len = len(block)
        else:
            current.append(block)
            curr_len += len(block) + 2
    if current:
        chunks.append("\n\n".join(current))
    return chunks


def send_message(text: str, reply_markup: dict | None = None) -> None:
    chunks = _split_text_chunks(text)
    for i, chunk in enumerate(chunks):
        payload = {
            "chat_id": TG_CHAT_ID,
            "text": chunk,
            "parse_mode": "HTML",
        }
        if reply_markup and i == len(chunks) - 1:
            payload["reply_markup"] = reply_markup
        tg_post("sendMessage", payload)


def edit_message(chat_id: str, message_id: int, text: str) -> None:
    tg_post(
        "editMessageText",
        {
            "chat_id": chat_id,
            "message_id": message_id,
            "text": text,
            "parse_mode": "HTML",
        },
    )


def answer_callback(callback_id: str, text: str = "") -> None:
    tg_post("answerCallbackQuery", {"callback_query_id": callback_id, "text": text})


# ==========================================
# SINCRONIZACIÓN DE SLATE Y FORMATEO DE CUOTAS
# ==========================================
def sync_baseline_slate(client, only_target_leagues: bool = True, force_refresh_eu: bool = False) -> tuple[int, int]:
    existing = []
    if SLATE_FILE.exists():
        try:
            existing = json.loads(SLATE_FILE.read_text(encoding="utf-8"))
        except Exception:
            existing = []

    by_pair = {
        frozenset([pe.canonical_club(m["home"]), pe.canonical_club(m["away"])]): m
        for m in existing
        if "home" in m and "away" in m
    }
    matches = pe.list_all_match_quotas(
        client,
        only_target_leagues=only_target_leagues,
        force_refresh_eu=force_refresh_eu,
    )

    added = 0
    for m in matches:
        pair_key = frozenset([m["home"]["canon"], m["away"]["canon"]])
        entry = {
            "match_id": m["slug"],
            "league": m["league"],
            "home": m["home"]["team"],
            "away": m["away"]["team"],
            "home_fair_prob": m["home"]["fair_prob"],
            "sources": m["sources"],
        }
        if pair_key not in by_pair:
            added += 1
        by_pair[pair_key] = entry

    updated = list(by_pair.values())
    SLATE_FILE.write_text(json.dumps(updated, indent=2, ensure_ascii=False), encoding="utf-8")
    return added, len(updated)


def find_side_by_team(client, team_query: str, only_target_leagues: bool = False) -> tuple[dict, dict] | None:
    q = team_query.strip().lower()
    q_canon = pe.canonical_club(team_query)
    matches = pe.list_all_match_quotas(client, only_target_leagues=only_target_leagues)
    for m in matches:
        for side in (m["home"], m["away"]):
            if q in side["team"].lower() or q_canon == side["canon"]:
                return m, side
    for m in matches:
        if q in m["question"].lower():
            return m, m["home"]
    return None


def _format_side_line(side: dict) -> str:
    refs = []
    if side.get("poly_implied_odds"):
        refs.append(f"Poly <code>{side['poly_implied_odds']:.2f}</code>")
    if side.get("pinnacle_odds"):
        refs.append(f"Pin <code>{side['pinnacle_odds']:.2f}</code>")

    other_eu = [b for b in side.get("eu_books", []) if b["key"] != "pinnacle"][:3]
    for b in other_eu:
        refs.append(f"{html.escape(b['title'])} <code>{b['odds']:.2f}</code>")

    refs_line = " | ".join(refs) if refs else "Sin casas EU cargadas"

    return (
        f"• <b>{html.escape(side['team'])}</b>: Prob <code>{side['fair_prob']:.1%}</code> | "
        f"Justa <code>{side['cuota_justa']:.2f}</code> | <b>Mín Bet365: <code>{side['cuota_minima']:.2f}</code></b>\n"
        f"   ↳ {refs_line}"
    )


def format_all_quotas_message(matches: list[dict], title_prefix: str) -> str:
    if not matches:
        return f"No hay partidos Moneyline abiertos ahora para <b>{html.escape(title_prefix)}</b>."

    credits = matches[0].get("eu_remaining_credits")
    cache_tag = "caché 20m" if matches[0].get("eu_from_cache") else "en vivo"
    credits_line = f"\n<i>Créditos The Odds API: {credits}/500 ({cache_tag})</i>" if credits is not None else ""

    blocks = [
        f"🏀 <b>COMPARATIVO DE CUOTAS Y MÍNIMO BET365 — {html.escape(title_prefix)}</b>\n"
        f"<i>Consenso sin vig (mediana) + {pe.DEFAULT_EV_MIN:.0%} EV mín | Kelly {pe.DEFAULT_KELLY_FRACTION:.2f}x</i>{credits_line}"
    ]

    for m in matches:
        src_label = ", ".join(m.get("sources") or [])
        block = (
            f"<b>[{html.escape(m['league'])}] {html.escape(m['question'])}</b>\n"
            f"<i>Fuentes: {html.escape(src_label)}</i>\n"
            f"{_format_side_line(m['home'])}\n"
            f"{_format_side_line(m['away'])}"
        )
        blocks.append(block)

    return "\n\n".join(blocks)


def process_bet365_alert(
    client,
    team_to_buy: str,
    fair_prob: float,
    origen_edge: str = "Noticia",
    news_text: str = "",
    only_target_leagues: bool = False,
) -> None:
    found = find_side_by_team(client, team_to_buy, only_target_leagues=only_target_leagues)
    if found:
        match_obj, side_obj = found
        partido_label = match_obj["question"]
        liga_label = match_obj["league"]
        equipo_label = side_obj["team"]
        ref_prob = side_obj["fair_prob"]
        ref_min = side_obj["cuota_minima"]
        best_eu = side_obj.get("best_eu")
        eu_hint = f" | Mejor EU actual: {best_eu['title']} {best_eu['odds']:.2f}" if best_eu else ""
    else:
        partido_label = team_to_buy
        liga_label = "FIBA"
        equipo_label = team_to_buy
        ref_prob = None
        ref_min = None
        eu_hint = ""

    pricing = pe.calc_bet365_pricing(fair_prob)
    proposal_id = uuid.uuid4().hex[:10]

    PENDING_PROPOSALS[proposal_id] = {
        "fecha": datetime.now().strftime("%Y-%m-%d %H:%M"),
        "liga": liga_label,
        "partido": partido_label,
        "equipo": equipo_label,
        "origen_edge": origen_edge,
        "fair_prob": pricing["fair_prob"],
        "cuota_justa": pricing["cuota_justa"],
        "cuota_minima": pricing["cuota_minima"],
        "kelly_pct": pricing["kelly_pct_at_min"],
        "created_at": time.time(),
    }

    noticia_bloque = f"📰 <i>{html.escape(news_text)}</i>\n\n" if news_text else ""
    ref_line = (
        f"📊 <b>Consenso previo:</b> {ref_prob:.1%} (Mín previa: {ref_min:.2f}{html.escape(eu_hint)})\n"
        if ref_prob is not None
        else ""
    )

    msg = (
        f"🚨 <b>ALERTA BET365 ({html.escape(liga_label)})</b>\n"
        f"{noticia_bloque}"
        f"🏀 <b>Partido:</b> {html.escape(partido_label)}\n"
        f"🎯 <b>Apostar a:</b> {html.escape(equipo_label)} (Moneyline)\n"
        f"{ref_line}"
        f"🧠 <b>Nueva prob. justa:</b> <code>{pricing['fair_prob']:.1%}</code>\n"
        f"⚖️ <b>Cuota Justa:</b> <code>{pricing['cuota_justa']:.2f}</code>\n"
        f"✅ <b>CUOTA MÍNIMA BET365 (+{pe.DEFAULT_EV_MIN:.0%} EV):</b> <code>{pricing['cuota_minima']:.2f}</code>\n"
        f"📐 <b>Stake sugerido (en mín.):</b> <code>{pricing['kelly_pct_at_min']:.2f}%</code> del bankroll"
    )

    keyboard = {
        "inline_keyboard": [
            [
                {"text": "✅ Aposté en Bet365", "callback_data": f"log:{proposal_id}"},
                {"text": "❌ Descartar", "callback_data": f"pass:{proposal_id}"},
            ]
        ]
    }
    send_message(msg, reply_markup=keyboard)


# ==========================================
# POLLER DE NOTICIAS RSS Y SYNC EN BACKGROUND
# ==========================================
def _strip_html(raw: str) -> str:
    clean = re.sub(r"<[^>]+>", " ", raw or "")
    return re.sub(r"\s+", " ", html.unescape(clean)).strip()


def _load_seen_rss() -> set[str]:
    if not SEEN_RSS_FILE.exists():
        return set()
    try:
        return set(json.loads(SEEN_RSS_FILE.read_text(encoding="utf-8")))
    except Exception:
        return set()


def _save_seen_rss(seen: set[str]) -> None:
    SEEN_RSS_FILE.write_text(json.dumps(list(seen)[-500:], indent=2), encoding="utf-8")


def _fetch_article_body_text(url: str) -> str:
    """Descarga el texto limpio del artículo cuando es un parte diario agrupado (Injury Report)."""
    if not url:
        return ""
    try:
        resp = httpx.get(url, headers=RSS_HEADERS, timeout=15, follow_redirects=True)
        if resp.status_code != 200:
            return ""
        body = re.sub(r"<(script|style)[^>]*>.*?</\1>", " ", resp.text, flags=re.S | re.I)
        blocks = re.findall(r"<(?:p|li|h2|h3|tr)[^>]*>(.*?)</(?:p|li|h2|h3|tr)>", body, flags=re.S | re.I)
        lines = [_strip_html(b) for b in blocks if len(_strip_html(b)) > 15]
        return "\n".join(lines[:140])
    except Exception as e:
        print(f"[RSS WARN] No se pudo leer cuerpo de {url}: {e}")
        return ""


def _fetch_rss_items(source_name: str, url: str) -> list[dict]:
    items = []
    try:
        resp = httpx.get(url, headers=RSS_HEADERS, timeout=15, follow_redirects=True)
        if resp.status_code == 429:
            FEED_NEXT_ALLOWED[source_name] = time.time() + 1200
            return []
        resp.raise_for_status()
        xml_text = resp.text.lstrip("\ufeff \t\r\n")
        root = ET.fromstring(xml_text)

        for item in root.findall(".//item")[:20]:
            title = _strip_html(item.findtext("title", ""))
            title_low = title.lower()

            # Descartar ruido NBA antes de loguear o procesar
            if any(re.search(rf"\b{re.escape(w)}\b", title_low) for w in NBA_NOISE_WORDS):
                continue

            desc = _strip_html(item.findtext("description", ""))
            link = (item.findtext("link") or "").strip()
            guid = (item.findtext("guid") or link or title).strip()
            if not guid:
                continue

            full_text = f"[{source_name}] {title}. {desc}".strip()
            item_id = f"{source_name}:{guid}"

            # Si es un parte diario reutilizable, descargar el HTML y versionar por hash de contenido
            if "injury report" in title_low and link:
                article_text = _fetch_article_body_text(link)
                if article_text:
                    full_text = f"[{source_name}] {title}\n{article_text}"
                    content_hash = hashlib.md5(article_text.encode("utf-8")).hexdigest()[:10]
                    item_id = f"{source_name}:{guid}:{content_hash}"

            items.append({
                "id": item_id,
                "title": title,
                "text": full_text,
            })
    except Exception as e:
        print(f"[RSS WARN] Error leyendo {source_name}: {e}")
    return items


def poll_rss_once(client, seed_only: bool = False, force: bool = False) -> int:
    import news_parser as np_mod

    seen = _load_seen_rss()
    new_count = 0
    now = time.time()

    for source_name, url, min_interval in RSS_FEEDS:
        if not force and not seed_only and now < FEED_NEXT_ALLOWED.get(source_name, 0):
            continue
        FEED_NEXT_ALLOWED[source_name] = now + min_interval

        for item in _fetch_rss_items(source_name, url):
            if item["id"] in seen:
                continue
            seen.add(item["id"])
            new_count += 1
            if seed_only:
                continue

            print(f"[RSS] Nueva noticia: {item['title']}")
            res = np_mod.handle_incoming_news(
                client=client,
                news_text=item["text"],
                only_target_leagues=True,
                notify_telegram=True,
            )
            if res.get("status") == "PROCESSED":
                print(f"[RSS -> ALERTA BET365] {res.get('summary')}")

    _save_seen_rss(seen)
    return new_count


def start_background_threads(client) -> None:
    def _rss_loop():
        if not SEEN_RSS_FILE.exists():
            seeded = poll_rss_once(client, seed_only=True)
            print(f"[RSS] Inicializado con {seeded} titulares previos marcados como vistos.")
        while True:
            time.sleep(RSS_POLL_INTERVAL_SECONDS)
            try:
                poll_rss_once(client, seed_only=False)
            except Exception as e:
                print(f"[RSS WARN] Error en polling: {e}")

    def _sync_loop():
        while True:
            try:
                added, total = sync_baseline_slate(client, only_target_leagues=True, force_refresh_eu=False)
                if added > 0:
                    print(f"[SYNC] {added} partidos nuevos agregados a baseline_slate.json (total: {total}).")
            except Exception as e:
                print(f"[SYNC WARN] Error sincronizando slate: {e}")
            time.sleep(SLATE_SYNC_INTERVAL_SECONDS)

    threading.Thread(target=_rss_loop, name="rss-poller", daemon=True).start()
    threading.Thread(target=_sync_loop, name="slate-sync", daemon=True).start()


# ==========================================
# COMANDOS Y BOTONES DE TELEGRAM
# ==========================================
def handle_text_command(client, text: str) -> None:
    cmd = text.strip()
    low = cmd.lower()

    if low in ("/start", "/help"):
        leagues_label = ", ".join(pe.TARGET_LEAGUES).upper() if pe.TARGET_LEAGUES else "TODAS"
        send_message(
            f"🤖 <b>Comparador Polymarket + Casas EU -> Bet365 ({leagues_label})</b>\n\n"
            "<b>Comandos:</b>\n"
            "• <code>/cuotas</code> — Comparativo Polymarket + Pinnacle + Casas EU y Cuota Mínima Bet365\n"
            "• <code>/cuotas fresh</code> — Fuerza actualización en vivo de casas europeas (usa 1 crédito)\n"
            "• <code>/ev Equipo | cuota_bet365</code> — Evalúa una cuota de Bet365 contra todo el mercado (ej: <code>/ev Panathinaikos | 2.95</code>)\n"
            "• <code>/sync</code> — Actualiza <code>baseline_slate.json</code> con el consenso sin vig\n"
            "• <code>/rss</code> — Fuerza lectura de Eurohoops y BasketNews\n"
            "• <code>/alerta Equipo | fair_prob | Noticia</code> — Calcula alerta manual para Bet365\n"
            "• <code>/historial</code> — Últimas jugadas registradas"
        )
        return

    if low in ("/cuotas", "/mercados"):
        leagues_label = ", ".join(pe.TARGET_LEAGUES).upper() if pe.TARGET_LEAGUES else "TODOS LOS PARTIDOS"
        matches = pe.list_all_match_quotas(client, only_target_leagues=True, force_refresh_eu=False)
        send_message(format_all_quotas_message(matches, leagues_label))
        return

    if low in ("/cuotas fresh", "/cuotas vivo"):
        leagues_label = ", ".join(pe.TARGET_LEAGUES).upper() if pe.TARGET_LEAGUES else "TODOS LOS PARTIDOS"
        matches = pe.list_all_match_quotas(client, only_target_leagues=True, force_refresh_eu=True)
        send_message(format_all_quotas_message(matches, f"{leagues_label} (EN VIVO)"))
        return

    if low.startswith("/ev"):
        body = cmd[len("/ev"):].strip()
        parts = [p.strip() for p in body.split("|")]
        if len(parts) < 2:
            send_message("Formato inválido. Usá:\n<code>/ev Panathinaikos | 2.95</code>")
            return
        team_q = parts[0]
        try:
            odds_b365 = float(parts[1].replace(",", "."))
        except ValueError:
            send_message("La cuota debe ser un número decimal (ej: <code>2.95</code>).")
            return

        found = find_side_by_team(client, team_q, only_target_leagues=False)
        if not found:
            send_message(f"⚠️ No encontré ningún partido activo para <b>{html.escape(team_q)}</b>.")
            return

        match_obj, side_obj = found
        res = pe.calc_bet365_pricing(side_obj["fair_prob"], offered_odds=odds_b365)
        icon = "✅ JUGADA" if res["decision"] == "JUGADA" else "⛔ PASS"

        refs = []
        if side_obj.get("poly_implied_odds"):
            refs.append(f"Polymarket: <code>{side_obj['poly_implied_odds']:.2f}</code>")
        for b in side_obj.get("eu_books", []):
            refs.append(f"{html.escape(b['title'])}: <code>{b['odds']:.2f}</code>")
        refs_text = " | ".join(refs) if refs else "Sin referencias adicionales"

        send_message(
            f"{icon} — <b>{html.escape(side_obj['team'])}</b> ({html.escape(match_obj['question'])})\n\n"
            f"• <b>Consenso sin vig:</b> <code>{res['fair_prob']:.1%}</code> (Justa: <code>{res['cuota_justa']:.2f}</code>)\n"
            f"• <b>Cuota Mínima Bet365 (+{pe.DEFAULT_EV_MIN:.0%} EV):</b> <code>{res['cuota_minima']:.2f}</code>\n"
            f"• <b>Cuota ofrecida Bet365:</b> <code>{res['offered_odds']:.2f}</code>\n"
            f"• <b>EV estimado:</b> <code>{res['ev_real']:+.2%}</code>\n"
            f"• <b>Stake Kelly ({pe.DEFAULT_KELLY_FRACTION:.2f}x):</b> <code>{res['kelly_pct_real']:.2f}%</code> del bankroll\n\n"
            f"📊 <b>Mercado comparado:</b>\n{refs_text}"
        )
        return

    if low == "/sync":
        added, total = sync_baseline_slate(client, only_target_leagues=True, force_refresh_eu=True)
        send_message(
            f"🔄 <b>Sync completado</b>\n"
            f"Partidos nuevos agregados a <code>baseline_slate.json</code>: <b>{added}</b> (total: {total})."
        )
        return

    if low == "/rss":
        new_items = poll_rss_once(client, seed_only=False, force=True)
        send_message(f"📡 Chequeo RSS completado. Noticias nuevas evaluadas: <b>{new_items}</b>.")
        return

    if low == "/historial":
        entries = pe.load_alerts_log()
        if not entries:
            send_message("📭 Todavía no hay alertas registradas en <code>bet365_alerts_log.json</code>.")
            return
        lines = ["📋 <b>ÚLTIMAS ALERTAS BET365:</b>\n"]
        for e in entries[-10:]:
            lines.append(
                f"• <b>{html.escape(e.get('equipo', ''))}</b> ({html.escape(e.get('liga', ''))}) | "
                f"Prob: {e.get('fair_prob', 0):.1%} | Mín: <code>{e.get('cuota_minima', 0):.2f}</code> | "
                f"<b>{html.escape(e.get('decision', ''))}</b>"
            )
        send_message("\n".join(lines))
        return

    if low.startswith("/alerta"):
        body = cmd[len("/alerta"):].strip()
        parts = [p.strip() for p in body.split("|")]
        if len(parts) < 2:
            send_message("Formato inválido. Usá:\n<code>/alerta Trento | 0.32 | Baja confirmada</code>")
            return
        team = parts[0]
        try:
            fair_prob = float(parts[1].replace(",", "."))
        except ValueError:
            send_message("La probabilidad debe ser un decimal entre 0 y 1 (ej: <code>0.32</code>).")
            return
        origen = parts[2] if len(parts) >= 3 else "Manual"
        process_bet365_alert(client, team, fair_prob, origen_edge=origen, only_target_leagues=False)


def handle_callback(callback: dict) -> None:
    cb_id = callback["id"]
    data = callback.get("data", "")
    msg = callback.get("message", {})
    chat_id = str(msg.get("chat", {}).get("id", ""))
    message_id = msg.get("message_id")

    if chat_id != TG_CHAT_ID:
        answer_callback(cb_id, "No autorizado.")
        return

    parts = data.split(":")
    if len(parts) != 2:
        answer_callback(cb_id, "Botón inválido.")
        return

    action, proposal_id = parts
    proposal = PENDING_PROPOSALS.pop(proposal_id, None)
    if not proposal:
        answer_callback(cb_id, "Esta alerta ya fue procesada.")
        return

    if action == "pass":
        proposal["decision"] = "Descartada"
        pe.save_alert_log(proposal)
        answer_callback(cb_id, "Descartada.")
        edit_message(
            chat_id,
            message_id,
            f"❌ <b>DESCARTADA</b> — {html.escape(proposal['partido'])} ({html.escape(proposal['equipo'])})\n"
            f"Cuota mínima calculada: <code>{proposal['cuota_minima']:.2f}</code>",
        )
        return

    if action == "log":
        proposal["decision"] = "Jugada"
        pe.save_alert_log(proposal)
        answer_callback(cb_id, "Registrada en historial.")
        edit_message(
            chat_id,
            message_id,
            f"✅ <b>JUGADA REGISTRADA EN BET365</b>\n"
            f"🏀 {html.escape(proposal['partido'])} -> <b>{html.escape(proposal['equipo'])}</b>\n"
            f"🎯 Cuota mínima exigida: <code>{proposal['cuota_minima']:.2f}</code> (Prob: {proposal['fair_prob']:.1%})",
        )


# ==========================================
# LOOP PRINCIPAL
# ==========================================
def run_bot() -> None:
    client = pe.init_client()
    start_background_threads(client)
    leagues_label = ", ".join(pe.TARGET_LEAGUES).upper() if pe.TARGET_LEAGUES else "TODAS"
    print(f"🤖 Bot Comparador Polymarket + Casas EU -> Bet365 | Ligas: {leagues_label}")

    send_message(
        f"🟢 <b>Comparador Polymarket + Casas EU conectado</b> — Ligas: <b>{leagues_label}</b>\n"
        f"• Usá <code>/cuotas</code> para ver el comparativo completo y <code>/ev Equipo | cuota</code> para evaluar Bet365."
    )

    offset = 0
    while True:
        try:
            resp = httpx.get(
                f"{TG_API}/getUpdates",
                params={"timeout": 30, "offset": offset},
                timeout=35,
            )
            resp.raise_for_status()
            for upd in resp.json().get("result", []):
                offset = upd["update_id"] + 1
                if "callback_query" in upd:
                    handle_callback(upd["callback_query"])
                elif "message" in upd:
                    m = upd["message"]
                    if str(m.get("chat", {}).get("id", "")) == TG_CHAT_ID and m.get("text"):
                        handle_text_command(client, m["text"])
        except KeyboardInterrupt:
            print("\nBot detenido.")
            break
        except Exception as e:
            print(f"[WARN] Error en loop de Telegram: {e}")
            time.sleep(3)


if __name__ == "__main__":
    run_bot()