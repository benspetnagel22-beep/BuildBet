# build_a_bet_with_bankroll.py
import os
import time
import requests
import streamlit as st
import pandas as pd
from datetime import datetime
from bs4 import BeautifulSoup
from urllib.parse import quote_plus

# -----------------------
# CONFIG
# -----------------------
st.set_page_config(page_title="Build A Bet", layout="wide", page_icon="🏆")

API_KEY = os.getenv("API_SPORTS_KEY") or "YOUR_API_KEY_HERE"  # <-- put your key locally
HEADERS = {"x-apisports-key": API_KEY}
PLACEHOLDER_IMG = "https://upload.wikimedia.org/wikipedia/commons/8/89/Portrait_Placeholder.png"

# -----------------------
# HELPERS / API WRAPPERS
# -----------------------
def safe_request(url, params=None, headers=HEADERS, timeout=10):
    try:
        r = requests.get(url, params=params, headers=headers, timeout=timeout)
        r.raise_for_status()
        return r
    except Exception as e:
        st.session_state.setdefault("_errors", []).append(f"Request error for {url}: {e}")
        return None

def parse_iso_to_local(iso_dt):
    try:
        dt = datetime.fromisoformat(iso_dt.replace("Z", "+00:00"))
        return dt.strftime("%b %d • %I:%M %p")
    except:
        return iso_dt

def fetch_fixtures_by_league(league_id, season="2025"):
    url = "https://v1.api-sports.io/fixtures"
    params = {"league": league_id, "season": season, "timezone":"America/New_York"}
    r = safe_request(url, params=params)
    if not r:
        return []
    data = r.json().get("response", [])
    fixtures = []
    for item in data:
        f = item.get("fixture", {})
        teams = item.get("teams", {})
        fixtures.append({
            "id": f.get("id"),
            "home": teams.get("home", {}).get("name"),
            "away": teams.get("away", {}).get("name"),
            "home_id": teams.get("home", {}).get("id"),
            "away_id": teams.get("away", {}).get("id"),
            "date": f.get("date"),
            "status": f.get("status", {}).get("short")
        })
    return fixtures

def fetch_odds_for_fixture(fixture_id):
    url = "https://v1.api-sports.io/odds"
    params = {"fixture": fixture_id}
    r = safe_request(url, params=params)
    if not r: return []
    return r.json().get("response", [])

def fetch_players_for_team(team_id, season="2025"):
    url = "https://v1.api-sports.io/players"
    params = {"team": team_id, "season": season}
    r = safe_request(url, params=params)
    if not r: return []
    data = r.json().get("response", [])
    players = []
    for p in data:
        player_info = p.get("player", {})
        players.append({
            "id": player_info.get("id"),
            "name": player_info.get("name"),
            "firstname": player_info.get("firstname"),
            "lastname": player_info.get("lastname"),
            "age": player_info.get("age"),
            "position": player_info.get("position"),
            "statistics": p.get("statistics", [])
        })
    unique = {pl["name"]: pl for pl in players}
    return list(unique.values())

def fetch_espn_headshot_by_name(player_name):
    """Best-effort ESPN headshot fetch. Returns URL or placeholder."""
    try:
        q = quote_plus(player_name)
        search_url = f"https://search.espn.com/results?q={q}"
        r = requests.get(search_url, timeout=6)
        if r.status_code != 200: return PLACEHOLDER_IMG
        soup = BeautifulSoup(r.text, "html.parser")
        profile_link = None
        for a in soup.find_all("a", href=True):
            href = a["href"]
            if "/player/_/id/" in href or "/player/" in href.lower():
                profile_link = href
                break
        if not profile_link:
            img = soup.find("img")
            if img and img.get("src"): return img.get("src")
            return PLACEHOLDER_IMG
        if profile_link.startswith("//"): profile_link = "https:" + profile_link
        elif profile_link.startswith("/"): profile_link = "https://www.espn.com" + profile_link
        r2 = requests.get(profile_link, timeout=6)
        if r2.status_code != 200: return PLACEHOLDER_IMG
        soup2 = BeautifulSoup(r2.text, "html.parser")
        meta_img = soup2.find("meta", property="og:image")
        if meta_img and meta_img.get("content"): return meta_img.get("content")
        for img in soup2.find_all("img"):
            src = img.get("src") or ""
            alt = (img.get("alt") or "").lower()
            cls = " ".join(img.get("class") or []).lower()
            if "headshot" in src or "headshot" in alt or "headshot" in cls or "player" in cls:
                return src
        return PLACEHOLDER_IMG
    except Exception:
        return PLACEHOLDER_IMG

# -----------------------
# BANKROLL & BET SLIP LOGIC (session-state)
# -----------------------
if "bankroll" not in st.session_state:
    st.session_state["bankroll"] = 100.0   # default starting bankroll in units/dollars
if "betslip" not in st.session_state:
    st.session_state["betslip"] = []      # list of dicts: {'desc','odds_decimal','stake','potential_return','fixture_id'}

def decimal_from_american(american):
    # Convert American odds (string or number) to decimal. Accepts "+150" or "-110" or numeric.
    try:
        o = float(str(american).replace("+",""))
        if str(american).startswith("-"):
            return 1 + (100.0 / abs(o))
        else:
            return 1 + (o / 100.0)
    except Exception:
        try:
            return float(american)
        except:
            return 0.0

def add_to_betslip(desc, odds_american, stake, fixture_id):
    odds_decimal = decimal_from_american(odds_american)
    potential = round(stake * odds_decimal, 2)
    st.session_state["betslip"].append({
        "desc": desc,
        "odds_american": odds_american,
        "odds_decimal": odds_decimal,
        "stake": stake,
        "potential_return": potential,
        "fixture_id": fixture_id
    })

def clear_betslip():
    st.session_state["betslip"] = []

def settle_betslip(win=True):
    # Simple settle: if win True, bankroll += (return - stake total), else bankroll -= stake total
    total_stake = sum(b["stake"] for b in st.session_state["betslip"])
    total_return = sum(b["potential_return"] for b in st.session_state["betslip"])
    if win:
        profit = total_return - total_stake
        st.session_state["bankroll"] += profit
    else:
        st.session_state["bankroll"] -= total_stake
    clear_betslip()

# -----------------------
# PROP GENERATOR (stat-driven heuristics)
# -----------------------
def extract_numeric_stat(stat_obj, keys):
    """
    Given a stats object from API-Sports, try to find a numeric value from a list of possible keys.
    Returns first found numeric or None.
    """
    for k in keys:
        v = stat_obj.get(k)
        if v is None: continue
        try:
            return float(v)
        except:
            pass
    return None

def compute_player_recent_metric(player):
    """
    Basic aggregator: look for useful stat keys depending on sport/position.
    This is a heuristic fallback — API stats vary by sport.
    Returns dict with a metric name and value for building lines.
    """
    stats = player.get("statistics") or []
    if not stats:
        return None
    # try first statistics block
    s0 = stats[0].get("games", {}) if isinstance(stats[0], dict) else stats[0]
    # flatten some common keys
    candidate_keys = ["goals","goals_total","goals_assists","shots","points","rating",
                      "goals_per90","minutes","passes","assists","tackles","appearances",
                      "avg_points","passing_yards","rushing_yards","receiving_yards","minutes_played"]
    # stats structure can be nested; attempt multiple places
    potential = None
    # Search top-level of stats[0]
    for k in candidate_keys:
        v = stats[0].get(k)
        if v is not None:
            try:
                potential = float(v)
                return {"metric_key": k, "value": potential}
            except:
                pass
    # search inside a 'games' or 'team' block
    for block_key in ["games", "team", "statistics"]:
        block = stats[0].get(block_key, {})
        if isinstance(block, dict):
            for k in candidate_keys:
                if k in block:
                    try:
                        return {"metric_key": k, "value": float(block[k])}
                    except:
                        pass
    return None

def generate_stat_props(players, fixture_id, team_name, max_props=6):
    """
    For each player, try to generate 1 prop suggestion based on available stat metric.
    This will:
    - compute a 'line' from the metric (e.g., average or a small bump)
    - format an example american odds (placeholder using simple heuristics)
    """
    props = []
    count = 0
    for p in players:
        if count >= max_props:
            break
        metric = compute_player_recent_metric(p)
        if not metric:
            # still include some players with fallback rudimentary props
            # but prefer those with a position or age > 0
            desc = f"{p['name']} Anytime Contribution (+120)"
            odds = "+120"
            reason = "Limited season stats available; suggestion is heuristic based on role."
            photo = fetch_espn_headshot_by_name(p["name"])
            props.append({"player": p["name"], "desc": desc, "odds": odds, "reason": reason, "photo": photo})
            count += 1
            continue

        key = metric["metric_key"]
        val = metric["value"]
        # create a line slightly above the metric to suggest an OVER
        line = round(val * 0.9, 1) if val > 0 else round(1.5, 1)
        # example odds: if metric is high, odds nearer -110, else +115 etc.
        odds = "-110" if val >= line * 1.1 else "+115"
        desc = f"{p['name']} Over {line} ({key})"
        reason = f"Season metric {key} = {val}. Line set at {line} based on recent form."
        photo = fetch_espn_headshot_by_name(p["name"])
        props.append({"player": p["name"], "desc": desc, "odds": odds, "reason": reason, "photo": photo})
        count += 1
        time.sleep(0.03)  # polite delay for image fetches
    return props

# -----------------------
# APP FLOW (UI)
# -----------------------
LEAGUES = {"NFL":3, "NBA":12, "MLB":1, "CFB":6}

if "page" not in st.session_state:
    st.session_state["page"] = "home"
if "sport" not in st.session_state:
    st.session_state["sport"] = None
if "selected_fixture" not in st.session_state:
    st.session_state["selected_fixture"] = None

# Header
st.markdown("""
    <div style="text-align:center;">
        <h1 style="color:#00BFFF;">🏗 Build A Bet</h1>
        <p style="color:gray;">A free betting simulator — pick a sport, choose a game, build a bet</p>
    </div>
""", unsafe_allow_html=True)

# HOME
if st.session_state["page"] == "home":
    st.markdown("### What sport would you like to bet on?")
    c1,c2,c3,c4 = st.columns(4)
    with c1:
        if st.button("🏈 NFL"): st.session_state.update({"sport":"NFL","page":"games"}); st.experimental_rerun()
    with c2:
        if st.button("🏀 NBA"): st.session_state.update({"sport":"NBA","page":"games"}); st.experimental_rerun()
    with c3:
        if st.button("⚾️ MLB"): st.session_state.update({"sport":"MLB","page":"games"}); st.experimental_rerun()
    with c4:
        if st.button("🏟 CFB"): st.session_state.update({"sport":"CFB","page":"games"}); st.experimental_rerun()

    st.markdown("---")
    st.markdown("**Bankroll:**")
    st.metric(label="Bankroll (units)", value=f"{st.session_state['bankroll']:.2f}")
    st.markdown("**Bet slip** (saved in session):")
    if st.session_state["betslip"]:
        df = pd.DataFrame(st.session_state["betslip"]).drop(columns=["fixture_id"])
        st.dataframe(df)
        if st.button("Clear bet slip"):
            clear_betslip()
    else:
        st.info("No bets added yet. Add bets from the Best Bets page.")

# GAMES
elif st.session_state["page"] == "games":
    sport = st.session_state["sport"]
    st.header(f"{sport} — Fixtures")
    league_id = LEAGUES.get(sport)
    if not league_id:
        st.error("League mapping missing.")
    else:
        fixtures = fetch_fixtures_by_league(league_id)
        if not fixtures:
            st.info("No fixtures found (or API limit).")
        else:
            for fx in fixtures:
                dt = parse_iso_to_local(fx.get("date") or "")
                st.markdown("---")
                cols = st.columns([1, 6, 1])
                with cols[0]:
                    st.write("")  # placeholder for team logos
                with cols[1]:
                    st.markdown(f"**{fx['away']} @ {fx['home']}**")
                    st.caption(f"🕒 {dt} • status: {fx.get('status')}")
                    if st.button("See Best Bets", key=f"bets_{fx['id']}"):
                        st.session_state["selected_fixture"] = fx
                        st.session_state["page"] = "bets"
                        st.experimental_rerun()
                with cols[2]:
                    st.write("")

    if st.button("⬅ Back to Home"):
        st.session_state["page"] = "home"
        st.experimental_rerun()

# BETS + PLAYER PROPS + BETSLIP INTERACTION
elif st.session_state["page"] == "bets":
    fx = st.session_state["selected_fixture"]
    if not fx:
        st.error("No fixture selected.")
    else:
        st.header(f"💰 Best Bets • {fx['away']} @ {fx['home']}")
        st.markdown("Fetching live odds & player data...")

        # Odds section
        odds = fetch_odds_for_fixture(fx["id"])
        odds_displayed = False
        if odds:
            try:
                primary = odds[0].get("bookmakers", [])[0]
                st.subheader("Live Markets (sample)")
                st.write(f"Bookmaker: **{primary.get('title','Unknown')}**")
                for market in primary.get("markets", [])[:6]:
                    st.markdown(f"**{market.get('key')}**")
                    for v in market.get("values", [])[:4]:
                        st.write(f"- {v.get('value')} — {v.get('odd')}")
                odds_displayed = True
            except Exception:
                st.warning("Could not parse odds structure.")
        if not odds_displayed:
            st.info("No odds available from the API for this fixture yet.")

        st.markdown("---")
        st.subheader("Player Props (stat-driven suggestions)")

        # Fetch rosters and compute props
        home_players = fetch_players_for_team(fx.get("home_id")) if fx.get("home_id") else []
        away_players = fetch_players_for_team(fx.get("away_id")) if fx.get("away_id") else []

        home_props = generate_stat_props(home_players, fx["id"], fx["home"], max_props=6)
        away_props = generate_stat_props(away_players, fx["id"], fx["away"], max_props=6)

        def show_props_with_actions(team_title, props, fixture_id):
            st.markdown(f"#### {team_title}")
            if not props:
                st.write("No props available.")
                return
            for i, p in enumerate(props):
                cols = st.columns([1, 5, 2])
                with cols[0]:
                    st.image(p.get("photo") or PLACEHOLDER_IMG, width=90)
                with cols[1]:
                    st.markdown(f"**{p['player']}**")
                    st.write(p['desc'])
                    st.caption(p['reason'])
                with cols[2]:
                    # stake input and add button
                    stake = st.number_input(f"Stake #{i}_{team_title}", min_value=0.0, value=1.0, step=0.5, key=f"stake_{fixture_id}_{i}")
                    if st.button("Add to bet slip", key=f"add_{fixture_id}_{team_title}_{i}"):
                        add_to_betslip(p['desc'], p['odds'], float(stake), fixture_id)
                        st.success(f"Added {p['player']} — stake {stake}")

        show_props_with_actions(fx["home"], home_props, fx["id"])
        st.markdown("---")
        show_props_with_actions(fx["away"], away_props, fx["id"])

        st.markdown("---")
        st.subheader("Bet Slip")
        if st.session_state["betslip"]:
            df = pd.DataFrame(st.session_state["betslip"])
            st.dataframe(df[["desc","odds_american","stake","potential_return"]])
            col_a, col_b, col_c = st.columns(3)
            with col_a:
                if st.button("Clear bet slip"):
                    clear_betslip()
            with col_b:
                if st.button("Simulate ALL Win"):
                    settle_betslip(win=True)
                    st.success("Bets settled as WIN. Bankroll updated.")
            with col_c:
                if st.button("Simulate ALL Lose"):
                    settle_betslip(win=False)
                    st.success("Bets settled as LOSS. Bankroll updated.")
        else:
            st.info("Your bet slip is empty. Add props above.")

        st.markdown("---")
        st.markdown("**Bankroll**")
        st.metric(label="Bankroll (units/dollars)", value=f"{st.session_state['bankroll']:.2f}")

        if st.button("⬅ Back to Games"):
            st.session_state["page"] = "games"
            st.experimental_rerun()
