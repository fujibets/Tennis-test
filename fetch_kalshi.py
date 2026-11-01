import os
import requests
import pandas as pd
from datetime import datetime, timezone

CSV_FILENAME = "kalshi_wta_odds.csv"
VIG_MULTIPLIER = 1.045  # Standard retail overround

def prob_to_american(p: float) -> str:
    """Converts probability to American odds format."""
    if p >= 0.99:
        return "-10000"
    if p <= 0.01:
        return "+10000"
    if p >= 0.50:
        val = int(round(-(p / (1.0 - p)) * 100))
        return f"{val}"
    else:
        val = int(round(((1.0 - p) / p) * 100))
        return f"+{val}"

def get_live_tennis_scoreboard():
    """
    Pulls live match statuses directly from an independent sports scoreboard API.
    Does NOT rely on Kalshi for match state or timing.
    """
    try:
        url = "https://site.api.espn.com/apis/site/v2/sports/tennis/wta/scoreboard"
        resp = requests.get(url, timeout=10)
        if resp.status_code == 200:
            return resp.json().get("events", [])
    except Exception as e:
        print(f"Scoreboard query failed: {e}")
    return []

def is_match_active_or_done(player_a: str, player_b: str, live_events: list) -> bool:
    """
    Returns True if the external scoreboard confirms the match has hit the court
    or is already finished. Returns False if it is strictly scheduled/pre-match.
    """
    p1 = player_a.lower().split()[-1] if player_a else ""
    p2 = player_b.lower().split()[-1] if player_b else ""

    for ev in live_events:
        ev_name = ev.get("name", "").lower()
        if p1 and p2 and p1 in ev_name and p2 in ev_name:
            status = ev.get("status", {}).get("type", {}).get("name", "").lower()
            if status in ["status_in_progress", "status_final", "status_delayed_live"]:
                return True
            return False
            
    return False

def run_collector():
    now_utc = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
    
    # 1. Fetch independent live tennis states first
    live_events = get_live_tennis_scoreboard()

    # 2. Pull market lines from Kalshi
    url = "https://external-api.kalshi.com/trade-api/v2/events"
    params = {"status": "open", "limit": 200}

    try:
        res = requests.get(url, params=params, timeout=15)
        res.raise_for_status()
        events = res.json().get("events", [])
    except Exception as e:
        print(f"[{now_utc}] Connection error to Kalshi: {e}")
        return

    rows = []

    for event in events:
        title = event.get("title", "")
        category = event.get("category", "").lower()
        subcat = event.get("sub_title", "").lower()
        ticker = event.get("ticker", "")

        is_tennis = any("tennis" in x for x in [title.lower(), category, subcat]) or "WTA" in ticker
        is_wta = "wta" in title.lower() or "wta" in ticker.lower()

        if is_tennis and is_wta:
            markets = event.get("markets", [])
            for m in markets:
                player_a = m.get("title", "Player A")
                player_b = "Opponent"
                if " vs " in title:
                    parts = title.split(" vs ")
                    player_a = parts[0].replace("WTA -", "").strip()
                    player_b = parts[1].strip()

                # Scoreboard cross-check: Reject if match is live or over
                if is_match_active_or_done(player_a, player_b, live_events):
                    print(f"Rejected {player_a} vs {player_b}: Scoreboard marks match active/complete.")
                    continue

                yes_bid = m.get("yes_bid") or 0
                yes_ask = m.get("yes_ask") or 0

                if yes_bid > 0 and yes_ask > 0:
                    prob_a = (yes_bid + yes_ask) / 200.0
                elif yes_bid > 0:
                    prob_a = yes_bid / 100.0
                elif yes_ask > 0:
                    prob_a = yes_ask / 100.0
                else:
                    prob_a = 0.50

                prob_b = 1.0 - prob_a
                juiced_a = min(prob_a * VIG_MULTIPLIER, 0.99)
                juiced_b = min(prob_b * VIG_MULTIPLIER, 0.99)

                rows.append({
                    "Timestamp (UTC)": now_utc,
                    "Match ID": m.get("ticker", ticker),
                    "Tournament / Match": title,
                    "Player A": player_a,
                    "Fair ML (A)": prob_to_american(prob_a),
                    "Vigged ML (A)": prob_to_american(juiced_a),
                    "Player B": player_b,
                    "Fair ML (B)": prob_to_american(prob_b),
                    "Vigged ML (B)": prob_to_american(juiced_b),
                    "Raw Kalshi (A)": f"{yes_bid}¢ / {yes_ask}¢",
                    "Close Time": m.get("close_time", "")
                })

    if not rows:
        print(f"[{now_utc}] No pre-match WTA lines found. Logging heartbeat.")
        rows.append({
            "Timestamp (UTC)": now_utc,
            "Match ID": "HEARTBEAT",
            "Tournament / Match": "No active pre-match WTA markets",
            "Player A": "-",
            "Fair ML (A)": "-",
            "Vigged ML (A)": "-",
            "Player B": "-",
            "Fair ML (B)": "-",
            "Vigged ML (B)": "-",
            "Raw Kalshi (A)": "-",
            "Close Time": "-"
        })

    new_df = pd.DataFrame(rows)

    if os.path.exists(CSV_FILENAME):
        existing_df = pd.read_csv(CSV_FILENAME)
        combined_df = pd.concat([existing_df, new_df], ignore_index=True)
    else:
        combined_df = new_df

    combined_df.to_csv(CSV_FILENAME, index=False)
    print(f"[{now_utc}] Recorded {len(rows)} verified pre-match rows to {CSV_FILENAME}.")

if __name__ == "__main__":
    run_collector()
