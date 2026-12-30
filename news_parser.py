import json
import re
import unicodedata
from pathlib import Path
from statistics import NormalDist

import polymarket_executor as pe
import telegram_bot as tb

SIGMA_MARGIN_FIBA = 10.8
MIN_IMPACT_PTS = 1.2
MAX_COMBINED_IMPACT_PTS = 8.5  # Tope de seguridad si se acumulan varias bajas en un mismo parte

STATUS_WEIGHTS = {
    "OUT": 1.00,
    "DOUBTFUL": 0.75,
    "QUESTIONABLE": 0.50,
    "AVAILABLE": 0.00,
}

BASE_DIR = Path(__file__).parent
SLATE_FILE = BASE_DIR / "baseline_slate.json"
IMPACT_FILE = BASE_DIR / "player_impact.json"


def load_json(path: Path):
    return json.loads(path.read_text(encoding="utf-8"))


def normalize_text(text: str) -> str:
    nfkd = unicodedata.normalize("NFKD", text or "")
    clean = "".join(c for c in nfkd if not unicodedata.combining(c))
    return re.sub(r"\s+", " ", clean).strip().lower()


def _same_team(team_a: str, team_b: str) -> bool:
    ca = pe.canonical_club(team_a)
    cb = pe.canonical_club(team_b)
    return bool(ca and cb and ca == cb)


def _detect_clubs_in_segment(seg_norm: str) -> set[str]:
    """Detecta todos los clubes canónicos nombrados explícitamente en una oración."""
    cleaned = re.sub(r"['’]s\b", "", seg_norm)
    cleaned = re.sub(r"\bmilans\b", "milan", cleaned)
    found_clubs = set()
    for canon, aliases in pe.CANONICAL_CLUBS.items():
        for a in aliases:
            if re.search(rf"\b{re.escape(a)}\b", cleaned):
                found_clubs.add(canon)
                break
    return found_clubs


def detect_status(text_norm: str) -> str | None:
    patterns = [
        ("OUT", r"\b(ruled out|is out|are out|will miss|sidelined|not play|won't play|out indefinitely|out for|descartado|baja confirmada|no jugara)\b"),
        ("DOUBTFUL", r"\b(doubtful|unlikely to play|muy en duda|casi descartado)\b"),
        ("QUESTIONABLE", r"\b(questionable|game-time decision|gtd|en duda|es duda|day-to-day)\b"),
        ("AVAILABLE", r"\b(available|cleared to play|will play|returns|back in action|disponible|recuperado)\b"),
    ]
    for status, pat in patterns:
        if re.search(pat, text_norm):
            return status
    return None


def extract_all_injury_mentions(raw_text: str, impact_db: dict) -> list[dict]:
    """
    Extrae menciones jugador + estado médico validando que el club del jugador
    coincida con los clubes nombrados en la misma oración.
    """
    segments = re.split(r"[\n\r]+|(?<=[.;])\s+", raw_text or "")
    found = []
    seen_players = set()

    for seg in segments:
        seg_norm = normalize_text(seg)
        if not seg_norm:
            continue
        status = detect_status(seg_norm)
        if not status:
            continue

        mentioned_clubs = _detect_clubs_in_segment(seg_norm)

        for team, players in impact_db.items():
            team_canon = pe.canonical_club(team)
            for player_name, pts in players.items():
                if player_name in seen_players:
                    continue
                p_norm = normalize_text(player_name)
                last_name = p_norm.split()[-1]

                matched = (p_norm in seg_norm) or (
                    len(last_name) >= 5
                    and re.search(rf"\b{re.escape(last_name)}\b", seg_norm)
                    and team_canon in mentioned_clubs
                )
                if not matched:
                    continue

                # Bloqueo anti-roster desactualizado: si la oración nombra clubes y el del JSON no está, descartar
                if mentioned_clubs and team_canon not in mentioned_clubs:
                    print(
                        f"[WARN ROSTER] {player_name} figura en '{team}' en player_impact.json, "
                        f"pero la noticia menciona {sorted(mentioned_clubs)}. Se ignora."
                    )
                    continue

                seen_players.add(player_name)
                pts_f = float(pts)
                weight = STATUS_WEIGHTS.get(status, 0.0)
                found.append({
                    "team": team,
                    "team_canon": team_canon,
                    "mentioned_clubs": mentioned_clubs,
                    "player": player_name,
                    "status": status,
                    "weight": weight,
                    "pts_impact": pts_f,
                    "effective_pts": round(pts_f * weight, 2),
                    "snippet": seg.strip()[:220],
                })

    return found


def adjust_match_probability(match: dict, injured_team: str, effective_pts: float) -> dict:
    dist = NormalDist(mu=0.0, sigma=SIGMA_MARGIN_FIBA)
    base_home_prob = min(max(float(match["home_fair_prob"]), 0.02), 0.98)
    base_home_margin = dist.inv_cdf(base_home_prob)

    if _same_team(injured_team, match["home"]):
        new_home_margin = base_home_margin - effective_pts
        new_home_prob = dist.cdf(new_home_margin)
        team_to_buy = match["away"]
        new_fair_prob = round(1.0 - new_home_prob, 4)
        base_buy_prob = round(1.0 - base_home_prob, 4)
    elif _same_team(injured_team, match["away"]):
        new_home_margin = base_home_margin + effective_pts
        new_home_prob = dist.cdf(new_home_margin)
        team_to_buy = match["home"]
        new_fair_prob = round(new_home_prob, 4)
        base_buy_prob = round(base_home_prob, 4)
    else:
        raise ValueError(f"El equipo {injured_team} no pertenece al partido {match}")

    return {
        "team_to_buy": team_to_buy,
        "base_buy_prob": base_buy_prob,
        "new_fair_prob": new_fair_prob,
        "prob_shift_pp": round((new_fair_prob - base_buy_prob) * 100, 2),
    }


def _find_matching_slate_game(slate: list[dict], team_canon: str, mentioned_clubs: set[str]) -> dict | None:
    candidates = [
        m for m in slate
        if pe.canonical_club(m["home"]) == team_canon or pe.canonical_club(m["away"]) == team_canon
    ]
    if not candidates:
        return None
    # Si la oración nombra también al rival (ej. Milano y Virtus), exigir coincidencia exacta de cruce
    if len(mentioned_clubs) >= 2:
        for m in candidates:
            pair = {pe.canonical_club(m["home"]), pe.canonical_club(m["away"])}
            if mentioned_clubs.issubset(pair):
                return m
        return None
    return candidates[0]


def handle_incoming_news(
    client,
    news_text: str,
    only_target_leagues: bool = True,
    notify_telegram: bool = True,
) -> dict:
    if not SLATE_FILE.exists() or not IMPACT_FILE.exists():
        return {"status": "IGNORED", "reason": "Falta baseline_slate.json o player_impact.json."}

    slate = load_json(SLATE_FILE)
    impact_db = load_json(IMPACT_FILE)

    mentions = extract_all_injury_mentions(news_text, impact_db)
    if not mentions:
        return {"status": "IGNORED", "reason": "Sin jugadores clave válidos con estado médico relevante."}

    # Agrupar bajas por equipo afectado para consolidar múltiples lesiones en una sola alerta
    grouped_by_team: dict[str, list[dict]] = {}
    for m_item in mentions:
        if m_item["effective_pts"] < MIN_IMPACT_PTS:
            continue
        grouped_by_team.setdefault(m_item["team_canon"], []).append(m_item)

    processed_alerts = []
    for team_canon, items in grouped_by_team.items():
        all_mentioned = set().union(*(i["mentioned_clubs"] for i in items))
        match = _find_matching_slate_game(slate, team_canon, all_mentioned)
        if not match:
            continue

        total_effective_pts = round(
            min(sum(i["effective_pts"] for i in items), MAX_COMBINED_IMPACT_PTS),
            2,
        )
        team_label = items[0]["team"]
        adj = adjust_match_probability(match, team_label, total_effective_pts)
        if abs(adj["prob_shift_pp"]) < pe.MIN_EDGE_PP:
            continue

        pricing = pe.calc_bet365_pricing(adj["new_fair_prob"])
        players_desc = ", ".join(f"{i['player']} ({i['status']}, -{i['effective_pts']})" for i in items)
        summary_text = (
            f"{team_label}: {players_desc} [Total: -{total_effective_pts} pts] | "
            f"{adj['team_to_buy']}: {adj['base_buy_prob']:.1%} -> {adj['new_fair_prob']:.1%} ({adj['prob_shift_pp']:+.1f} pp)\n"
            f"Detalle: {items[0]['snippet']}"
        )

        if notify_telegram and client is not None:
            tb.process_bet365_alert(
                client=client,
                team_to_buy=adj["team_to_buy"],
                fair_prob=adj["new_fair_prob"],
                origen_edge="Noticia",
                news_text=summary_text,
                only_target_leagues=only_target_leagues,
            )

        processed_alerts.append({
            "team": team_label,
            "players": items,
            "adjustment": adj,
            "pricing": pricing,
            "summary": summary_text,
        })

    if not processed_alerts:
        return {"status": "IGNORED", "reason": "Ninguna baja superó el umbral de impacto/slate."}

    return {
        "status": "PROCESSED",
        "count": len(processed_alerts),
        "alerts": processed_alerts,
        "summary": " | ".join(a["summary"] for a in processed_alerts),
    }