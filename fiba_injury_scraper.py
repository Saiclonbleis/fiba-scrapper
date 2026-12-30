import hashlib
import html
import json
import os
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Literal

import feedparser
import requests
from bs4 import BeautifulSoup
from google import genai
from google.genai import types
from pydantic import BaseModel, Field

# ==========================================
# CONFIGURACIÓN
# ==========================================
GEMINI_MODEL = "gemini-2.5-flash"
SEEN_FILE = Path("seen_news.json")
ALERTS_LOG = Path("fiba_alerts.jsonl")
MAX_SEEN_ITEMS = 2000  # Evita que seen_news.json crezca indefinidamente

GEMINI_API_KEY = os.getenv("GEMINI_API_KEY", "")
TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "")
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "")

FEEDS = [
    {"name": "Eurohoops_EL", "league": "Euroliga", "tier": 2, "url": "https://www.eurohoops.net/en/euroleague/feed/"},
    {"name": "Eurohoops_EC", "league": "EuroCup", "tier": 2, "url": "https://www.eurohoops.net/en/eurocup/feed/"},
    {"name": "BasketNews", "league": "Euroliga", "tier": 2, "url": "https://basketnews.com/rss/"},
    {"name": "BasquetPlus", "league": "LNB", "tier": 2, "url": "https://www.basquetplus.com/rss.xml"},
    {"name": "WebBasketball", "league": "LNB", "tier": 2, "url": "https://www.webasketball.com.ar/feed/"},
]

KEYWORDS = [
    # Inglés (Euroliga / EuroCup)
    "injury", "injured", "out", "doubtful", "questionable", "sidelined",
    "miss", "misses", "ruled out", "surgery", "ankle", "knee", "hamstring",
    "illness", "return", "returns", "available", "waived", "part ways",
    "game-time decision", "gtd", "indefinitely",
    # Español (LNB / Euroliga / EuroCup)
    "lesión", "lesion", "lesionado", "baja", "desgarro", "esguince",
    "duda", "descartado", "operado", "cirugía", "corte", "cortado",
    "desvinculado", "recambio", "temporal", "no viaja", "sanción",
    "suspendido", "vuelve", "regresa", "alta médica",
]

NBA_NOISE_TERMS = (
    "nba", "wnba", "g-league", "gleague", "ncaa", "ncaab",
    "lakers", "warriors", "knicks", "bulls", "nuggets", "pelicans",
    "celtics", "spurs", "grizzlies", "mavericks", "clippers", "bucks",
    "sixers", "76ers", "raptors", "rockets", "thunder", "timberwolves",
    "cavaliers", "pacers", "hornets", "wizards", "pistons", "blazers",
    "suns", "heat", "magic", "hawks", "nets", "jazz", "kings",
    "lebron", "bronny", "stephen curry", "demar derozan", "josh hart",
    "karl-anthony towns", "victor wembanyama", "luka doncic", "nikola jokic",
)

KEYWORD_REGEX = re.compile(
    r"\b(?:" + "|".join(re.escape(k) for k in KEYWORDS) + r")\b",
    flags=re.IGNORECASE,
)
NBA_NOISE_REGEX = re.compile(
    r"\b(?:" + "|".join(re.escape(t) for t in NBA_NOISE_TERMS) + r")\b",
    flags=re.IGNORECASE,
)

# ==========================================
# ESQUEMA JSON ESTRICTO (PYDANTIC)
# ==========================================
class InjuryAlert(BaseModel):
    es_relevante: bool = Field(description="True si reporta una baja, duda, corte, recambio o regreso de un jugador.")
    liga: Literal["Euroliga", "EuroCup", "LNB", "Otra"]
    equipo: str = Field(description="Nombre oficial actual (temporada 2026-27) del equipo afectado.")
    jugador: str = Field(description="Nombre del jugador afectado (o nombres separados por coma si son del mismo equipo).")
    tipo_novedad: Literal["lesion", "corte_extranjero", "recambio_temporal", "sancion", "regreso", "otro"]
    probabilidad_ausencia: int = Field(
        description="100 si está confirmado afuera/cortado, 75 si es Doubtful/muy difícil, 50 si es Questionable/duda, 0 si regresa."
    )
    tier_fuente: int = Field(
        description="1 si cita parte médico oficial o comunicado del club, 2 si es medio especializado, 3 si es rumor."
    )
    resumen_corto: str = Field(description="Resumen de 1 línea en español con el dato clave para pricing.")


class InjuryReportBatch(BaseModel):
    alertas: list[InjuryAlert] = Field(
        default_factory=list,
        description="Lista de alertas relevantes detectadas en la nota (una por equipo afectado). Vacía si no hay novedades relevantes.",
    )


# ==========================================
# NOTIFICACIÓN POR TELEGRAM
# ==========================================
def send_telegram_alert(record: dict) -> None:
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        print("[WARN] Credenciales de Telegram no configuradas.")
        return

    prob = record["probabilidad_ausencia"]
    tier = record["tier_fuente"]
    badge = (
        "🔴 OUT 100%"
        if prob >= 90
        else ("🟠 DOUBTFUL 75%" if prob >= 70 else ("🟡 DUDA 50%" if prob > 0 else "🟢 REGRESO"))
    )
    tier_label = {1: "Tier 1 (Oficial)", 2: "Tier 2 (Medio)", 3: "Tier 3 (Rumor)"}.get(tier, f"Tier {tier}")

    msg = (
        f"🚨 <b>ALERTA FIBA [{html.escape(record['liga'])}]</b>\n"
        f"<b>{html.escape(record['equipo'])}</b> — {html.escape(record['jugador'])}\n"
        f"Estado: <b>{badge}</b> | Tipo: <code>{html.escape(record['tipo_novedad'])}</code>\n"
        f"Fuente: {html.escape(record['source'])} ({tier_label})\n\n"
        f"📝 {html.escape(record['resumen_corto'])}\n\n"
        f"🔗 <a href=\"{html.escape(record['url'])}\">Ver nota original</a>"
    )

    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
    payload = {
        "chat_id": TELEGRAM_CHAT_ID,
        "text": msg,
        "parse_mode": "HTML",
        "disable_web_page_preview": True,
    }
    try:
        resp = requests.post(url, json=payload, timeout=10)
        resp.raise_for_status()
    except Exception as e:
        print(f"[ERROR Telegram] {e}")


# ==========================================
# FUNCIONES AUXILIARES
# ==========================================
def load_seen() -> list[str]:
    if SEEN_FILE.exists():
        return json.loads(SEEN_FILE.read_text(encoding="utf-8"))
    return []


def save_seen(seen_list: list[str]) -> None:
    SEEN_FILE.write_text(json.dumps(seen_list[-MAX_SEEN_ITEMS:], indent=2), encoding="utf-8")


def is_nba_noise(text: str) -> bool:
    return bool(NBA_NOISE_REGEX.search(text or ""))


def matches_keywords(text: str) -> bool:
    return bool(KEYWORD_REGEX.search(text or ""))


def fetch_article_snippet(url: str, max_chars: int = 2500) -> str:
    try:
        resp = requests.get(url, timeout=10, headers={"User-Agent": "Mozilla/5.0"})
        resp.raise_for_status()
        soup = BeautifulSoup(resp.text, "html.parser")
        blocks = [el.get_text(" ", strip=True) for el in soup.find_all(["p", "li"])]
        body = "\n".join(b for b in blocks if len(b) > 25)
        return body[:max_chars]
    except Exception:
        return ""


def classify_with_gemini(
    client: genai.Client,
    title: str,
    summary: str,
    body: str,
    default_league: str,
    default_tier: int,
) -> list[InjuryAlert]:
    prompt = f"""
Sos un analista cuantitativo de básquet FIBA (Euroliga, EuroCup y Liga Nacional Argentina - LNB).
Analizá la siguiente noticia y extraé todas las novedades de disponibilidad de jugadores que impacten en apuestas para la temporada 2026-27.

Liga esperada por fuente: {default_league}
Tier base de la fuente: {default_tier}

TÍTULO: {title}
RESUMEN: {summary}
CUERPO: {body}

Reglas estrictas:
- Si la nota trata sobre NBA, NCAA, ligas domésticas europeas (ACB, BSL, LBA, ABA League) o es solo crónica de partido, rumor de mercado a futuro o entrevista sin bajas/regresos confirmados, devolvé alertas = [].
- Clasificá liga únicamente como "Euroliga", "EuroCup" o "LNB" según la competición del partido afectado (Beşiktaş, Dubai Basketball, Valencia Basket y Hapoel Tel Aviv juegan Euroliga 2026-27).
- Asigná el equipo ACTUAL de la temporada 2026-27 según el contexto de la nota (por ejemplo: Devin Booker, Marko Gudurić y Leandro Bolmaro juegan en Olimpia Milano; Shane Larkin y Trent Forrest en Fenerbahçe; Mike James en Anadolu Efes; TJ Shorts y Nikola Mirotić en Valencia Basket; Carsen Edwards y Jonas Valančiūnas en Žalgiris; Vasilije Micić y Zach LeDay en Hapoel Tel Aviv).
- Si la nota es un parte médico agrupado con varios equipos (ej. Injury Report diario), devolvé un ítem en 'alertas' por cada equipo afectado, agrupando en 'jugador' a los lesionados de ese mismo club.
- Si menciona un comunicado oficial del club o Injury Report oficial de Euroliga/EuroCup/LNB, subí tier_fuente a 1.
- Asigná probabilidad_ausencia: 100 (Out/descartado/cortado), 75 (Doubtful), 50 (Questionable/duda), 0 (regresa/alta).
"""
    response = client.models.generate_content(
        model=GEMINI_MODEL,
        contents=prompt,
        config=types.GenerateContentConfig(
            response_mime_type="application/json",
            response_schema=InjuryReportBatch,
            temperature=0.0,
        ),
    )
    batch = InjuryReportBatch.model_validate_json(response.text)
    return [a for a in batch.alertas if a.es_relevante and a.liga in ("Euroliga", "EuroCup", "LNB")]


def log_alert(record: dict) -> None:
    with ALERTS_LOG.open("a", encoding="utf-8") as f:
        f.write(json.dumps(record, ensure_ascii=False) + "\n")


# ==========================================
# EJECUCIÓN ÚNICA (PARA CRON / GITHUB ACTIONS)
# ==========================================
def run_once() -> None:
    if not GEMINI_API_KEY:
        raise RuntimeError("Falta configurar la variable de entorno GEMINI_API_KEY.")

    client = genai.Client(api_key=GEMINI_API_KEY)
    seen_list = load_seen()
    seen_set = set(seen_list)
    now_iso = datetime.now(timezone.utc).isoformat()
    new_alerts = 0

    for feed_cfg in FEEDS:
        parsed = feedparser.parse(feed_cfg["url"])
        for entry in parsed.entries[:15]:
            link = entry.get("link", "")
            title = entry.get("title", "")
            summary = BeautifulSoup(entry.get("summary", ""), "html.parser").get_text(" ", strip=True)
            header_text = f"{title} {summary}"

            # 1. Descartar ruido NBA/NCAA antes de gastar requests o Gemini
            if is_nba_noise(header_text):
                continue

            is_daily_report = "injury report" in title.lower() or "parte médico" in title.lower()

            if is_daily_report:
                # Para partes diarios con URL fija, versionar por hash del contenido actualizado
                if not matches_keywords(header_text):
                    continue
                body = fetch_article_snippet(link)
                uid = hashlib.md5(f"{link}|{body[:1500]}".encode("utf-8")).hexdigest()
                if uid in seen_set:
                    continue
                seen_set.add(uid)
                seen_list.append(uid)
            else:
                uid = hashlib.md5((link or title).encode("utf-8")).hexdigest()
                if uid in seen_set:
                    continue
                seen_set.add(uid)
                seen_list.append(uid)

                if not matches_keywords(header_text):
                    continue
                body = fetch_article_snippet(link)

            try:
                alerts = classify_with_gemini(
                    client=client,
                    title=title,
                    summary=summary,
                    body=body,
                    default_league=feed_cfg["league"],
                    default_tier=feed_cfg["tier"],
                )
            except Exception as e:
                print(f"[ERROR Gemini] {title}: {e}")
                continue

            for alert in alerts:
                record = {
                    "captured_at_utc": now_iso,
                    "source": feed_cfg["name"],
                    "url": link,
                    "title": title,
                    **alert.model_dump(),
                }
                log_alert(record)
                send_telegram_alert(record)
                new_alerts += 1
                print(f"🚨 ALERTA [{alert.liga}] {alert.equipo} - {alert.jugador} ({alert.probabilidad_ausencia}% out)")

    save_seen(seen_list)
    print(f"[{now_iso}] Escaneo finalizado. Alertas nuevas: {new_alerts}")


if __name__ == "__main__":
    run_once()
