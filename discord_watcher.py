import csv
import io
import json
import os
import re
import unicodedata
from datetime import datetime, timezone
from pathlib import Path

import requests

API_BASE = "https://api.livetennisapi.com/api/public/v1"
SHEET_CSV_URL = (
    "https://docs.google.com/spreadsheets/d/e/"
    "2PACX-1vSM2zlCrbOCedzVXy4KY-LtZgcHqCjoHKEp_WK8lLhdfz7Txa6Fz8u1GpEcw3aHmw/pub?output=csv"
)
STATE_FILE = Path("sent_alerts.json")
ALERT_WINDOW_MIN = 15  # 15-minute heads-up


def norm(text: str) -> str:
    text = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode("ascii")
    return re.sub(r"[^a-z0-9\s]", "", text.lower()).strip()


def load_favorites() -> list[tuple[str, str]]:
    """Return list of (first_initial, last_name) for rows where Active == Y (or blank)."""
    resp = requests.get(SHEET_CSV_URL, timeout=15)
    resp.raise_for_status()
    favorites = []
    reader = csv.DictReader(io.StringIO(resp.text))
    for row in reader:
        raw_name = (row.get("Player") or "").strip()
        active = (row.get("Active") or "Y").strip().upper()
        if not raw_name or active not in ("Y", "YES", "1", "TRUE"):
            continue
        cleaned = norm(raw_name)
        parts = cleaned.split()
        if len(parts) >= 2:
            favorites.append((parts[0][0], parts[-1]))
        elif parts:
            favorites.append(("", parts[0]))
    return favorites


def is_favorite(full_name: str, favorites: list[tuple[str, str]]) -> bool:
    parts = norm(full_name).split()
    if not parts:
        return False
    first_initial = parts[0][0]
    last_name = parts[-1]
    for fav_init, fav_last in favorites:
        if last_name == fav_last and (not fav_init or first_initial == fav_init):
            return True
    return False


def fetch_matches(api_key: str, status: str) -> list[dict]:
    headers = {"X-API-Key": api_key}
    matches = []
    offset = 0
    while True:
        resp = requests.get(
            f"{API_BASE}/matches",
            headers=headers,
            params={"status": status, "gender": "women", "limit": 200, "offset": offset},
            timeout=20,
        )
        resp.raise_for_status()
        payload = resp.json()
        rows = payload.get("data") or []
        matches.extend(rows)
        meta = payload.get("meta") or {}
        if not meta.get("has_more") or not rows:
            break
        offset += len(rows)
    return matches


def get_players(match: dict) -> tuple[str, str]:
    players = match.get("players") or {}
    p1 = (players.get("p1") or {}).get("name") or "Player 1"
    p2 = (players.get("p2") or {}).get("name") or "Player 2"
    return p1, p2


def is_match_over(match: dict) -> bool:
    """True if either player already has 2 sets won (best-of-3 WTA)."""
    score = match.get("score") if isinstance(match.get("score"), dict) else match
    sets = score.get("sets") or [0, 0]
    if isinstance(sets, list) and len(sets) >= 2:
        try:
            if max(int(sets[0] or 0), int(sets[1] or 0)) >= 2:
                return True
        except (TypeError, ValueError):
            pass
    return False


def score_started(match: dict) -> bool:
    """True once the match has moved off 0-0 / empty score."""
    score = match.get("score") if isinstance(match.get("score"), dict) else match
    sets = score.get("sets") or [0, 0]
    games = score.get("games") or [[], []]
    points = score.get("points")

    if any(s for s in sets if s):
        return True
    for side_games in games:
        if isinstance(side_games, list) and any(g for g in side_games if g):
            return True
    if points not in (None, "", [], [0, 0], ["0", "0"], "0-0"):
        return True
    return False


def format_score(match: dict) -> str:
    score = match.get("score") if isinstance(match.get("score"), dict) else match
    games = score.get("games")
    points = score.get("points")
    parts = []
    if isinstance(games, list) and len(games) == 2 and all(isinstance(x, list) for x in games):
        set_pairs = [f"{a}-{b}" for a, b in zip(games[0], games[1])]
        if set_pairs:
            parts.append(", ".join(set_pairs))
    if isinstance(points, list) and len(points) == 2:
        parts.append(f"({points[0]}-{points[1]})")
    elif points not in (None, "", []):
        parts.append(f"({points})")
    return " ".join(parts) if parts else "0-0"


def send_discord(webhook_url: str, content: str) -> None:
    resp = requests.post(webhook_url, json={"content": content}, timeout=15)
    resp.raise_for_status()


def load_state() -> dict:
    if STATE_FILE.exists():
        return json.loads(STATE_FILE.read_text(encoding="utf-8"))
    return {}


def save_state(state: dict) -> None:
    if len(state) > 500:
        keys = list(state.keys())[-500:]
        state = {k: state[k] for k in keys}
    STATE_FILE.write_text(json.dumps(state, indent=2, sort_keys=True), encoding="utf-8")


def main() -> None:
    api_key = os.environ["LIVE_TENNIS_API_KEY"]
    webhook_url = os.environ["DISCORD_WEBHOOK_URL"]

    favorites = load_favorites()
    state = load_state()
    changed = False
    now = datetime.now(timezone.utc)

    # 1. Check upcoming matches (15-minute heads-up)
    for m in fetch_matches(api_key, "upcoming"):
        mid = str(m.get("id"))
        p1, p2 = get_players(m)
        if not (is_favorite(p1, favorites) or is_favorite(p2, favorites)):
            continue
        start_raw = m.get("start_time")
        if not start_raw:
            continue
        try:
            start_dt = datetime.fromisoformat(start_raw.replace("Z", "+00:00"))
        except ValueError:
            continue
        mins_away = (start_dt - now).total_seconds() / 60.0
        key = f"{mid}:soon"
        if 0 <= mins_away <= ALERT_WINDOW_MIN and key not in state:
            msg = f"⏰ **Starting in ~{int(round(mins_away))} min:** {p1} vs {p2}"
            send_discord(webhook_url, msg)
            state[key] = now.isoformat()
            changed = True

    # 2. Check live matches (warmup/live transition vs. underway)
    for m in fetch_matches(api_key, "live"):
        mid = str(m.get("id"))
        p1, p2 = get_players(m)
        if not (is_favorite(p1, favorites) or is_favorite(p2, favorites)):
            continue
        if is_match_over(m):
            continue

        live_key = f"{mid}:live"
        play_key = f"{mid}:first_point"
        started = score_started(m)

        if not started:
            if live_key not in state:
                msg = f"🎾 **Now Live / Warmup:** {p1} vs {p2}"
                send_discord(webhook_url, msg)
                state[live_key] = now.isoformat()
                changed = True
        else:
            if play_key not in state:
                score_str = format_score(m)
                label = "Underway" if live_key in state else "Underway (late catch)"
                msg = f"🟢 **{label}:** {p1} vs {p2} — `{score_str}`"
                send_discord(webhook_url, msg)
                state[live_key] = state.get(live_key, now.isoformat())
                state[play_key] = now.isoformat()
                changed = True

    if changed:
        save_state(state)
        print("New alerts sent; state updated.")
    else:
        print("No new alerts.")


if __name__ == "__main__":
    main()



if __name__ == "__main__":
    main()
