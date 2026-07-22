"""
Str8Vibin — a Coup-style bluffing/deduction game.

Single-file Flask app: in-memory shared game state (fine for a handful of
players on a LAN / tailnet funnel), REST-ish JSON API, polling JS frontend.

Run:
    python app.py
Then have each player open http://<host>:5000/ on their own device.
"""

import os
import random
import threading
import uuid
from flask import Flask, request, jsonify, render_template_string, send_from_directory

app = Flask(__name__)

# Folder for your own role portraits, expected next to this file:
#   ./images/Duke.png, ./images/Assassin.jpg, ./images/Captain.webp,
#   ./images/Ambassador.png, ./images/Contessa.gif  (case-insensitive, any of these extensions)
# Override with the STR8VIBIN_IMAGES_DIR env var if you'd rather point elsewhere
# (e.g. an absolute /images folder).
IMAGES_DIR = os.environ.get(
    "STR8VIBIN_IMAGES_DIR",
    os.path.join(os.path.dirname(os.path.abspath(__file__)), "images"),
)
IMAGE_EXTS = (".png", ".jpg", ".jpeg", ".webp", ".gif")
LOCK = threading.Lock()

ROLES = ["Duke", "Assassin", "Captain", "Ambassador", "Contessa"]

# Which role a counter-claim must belong to, keyed by action name.
# e.g. foreign_aid can be countered by someone claiming Duke.
COUNTER_ROLES = {
    "foreign_aid": ["Duke"],
    "assassinate": ["Contessa"],
    "steal": ["Captain", "Ambassador"],
}

# Which role must be claimed to perform an action (None = no claim needed,
# i.e. cannot be challenged).
ACTION_ROLE = {
    "income": None,
    "foreign_aid": None,
    "coup": None,
    "tax": "Duke",
    "assassinate": "Assassin",
    "steal": "Captain",
    "exchange": "Ambassador",
}

COUNTERABLE = {"foreign_aid", "assassinate", "steal"}
CHALLENGEABLE = {"tax", "assassinate", "steal", "exchange"}


def new_game_state():
    return {
        "phase": "lobby",  # lobby -> playing -> game_over
        "players": {},      # pid -> player dict, insertion order preserved
        "order": [],         # list of pids, turn order
        "turn_idx": 0,
        "deck": [],
        "pending": None,     # see below
        "log": [],
        "winner": None,
    }


GAME = new_game_state()


def log(msg):
    GAME["log"].append(msg)
    GAME["log"][:] = GAME["log"][-60:]


def new_player(name):
    return {
        "id": uuid.uuid4().hex[:8],
        "name": name,
        "coins": 2,
        "cards": [],       # list of role strings still face-down
        "revealed": [],    # list of role strings revealed (lost influence)
        "connected": True,
    }


def alive(pid):
    p = GAME["players"][pid]
    return len(p["cards"]) > 0


def alive_order():
    return [pid for pid in GAME["order"] if alive(pid)]


def current_pid():
    return GAME["order"][GAME["turn_idx"]]


def advance_turn():
    n = len(GAME["order"])
    for _ in range(n):
        GAME["turn_idx"] = (GAME["turn_idx"] + 1) % n
        if alive(GAME["order"][GAME["turn_idx"]]):
            break
    check_winner()


def check_winner():
    living = alive_order()
    if len(living) == 1:
        GAME["phase"] = "game_over"
        GAME["winner"] = living[0]
        log(f"{GAME['players'][living[0]]['name']} wins!")


def draw_card():
    if not GAME["deck"]:
        return None
    return GAME["deck"].pop()


def return_and_redraw(pid, role):
    """Shuffle a proven-true claimed card back into the deck and draw a new one."""
    p = GAME["players"][pid]
    p["cards"].remove(role)
    GAME["deck"].append(role)
    random.shuffle(GAME["deck"])
    p["cards"].append(draw_card())


def require_loss(pid, resume):
    """
    Make `pid` lose one card of influence, then continue the game via `resume`.

    If they only have one card left, it's lost automatically and `resume`
    runs right away. If they have a real choice, we park the game in a
    'lose_card' pending state — the client must call /lose_card to pick —
    and `resume` is stashed to run once that choice comes in.
    """
    p = GAME["players"][pid]
    if len(p["cards"]) <= 1:
        if p["cards"]:
            lost = p["cards"].pop()
            p["revealed"].append(lost)
            log(f"{p['name']} loses their last card ({lost}) and is eliminated.")
        check_winner()
        if GAME["phase"] == "game_over":
            GAME["pending"] = None
            return
        resume()
    else:
        GAME["pending"] = new_pending("lose_card", who=pid)
        GAME["_resume"] = resume


def start_game():
    n = len(GAME["players"])
    GAME["deck"] = ROLES * 3
    random.shuffle(GAME["deck"])
    for pid in GAME["order"]:
        p = GAME["players"][pid]
        p["cards"] = [draw_card(), draw_card()]
        p["coins"] = 2
    GAME["phase"] = "playing"
    GAME["turn_idx"] = 0
    log("Game started. " + GAME["players"][current_pid()]["name"] + " goes first.")


def new_pending(kind, **kw):
    """
    kind: 'action_response' | 'counter_response' | 'lose_card' | 'exchange_choice'
    """
    d = {"kind": kind}
    d.update(kw)
    return d


def start_action_response(action, actor, target, claimed_role):
    others = [pid for pid in alive_order() if pid != actor]
    GAME["pending"] = new_pending(
        "action_response",
        action=action,
        actor=actor,
        target=target,
        claimed_role=claimed_role,
        responses={pid: None for pid in others},  # None / 'pass' / 'challenge' / 'counter'
        counter_claim=None,
    )


def start_counter_response(counterer, counter_role):
    p = GAME["pending"]
    others = [pid for pid in alive_order() if pid != counterer]
    GAME["pending"] = new_pending(
        "counter_response",
        action=p["action"],
        actor=p["actor"],
        target=p["target"],
        claimed_role=p["claimed_role"],
        counterer=counterer,
        counter_role=counter_role,
        responses={pid: None for pid in others},
    )


def apply_action_effects(action, actor, target):
    a = GAME["players"][actor]
    if action == "income":
        a["coins"] += 1
        log(f"{a['name']} takes income (+1 coin).")
    elif action == "foreign_aid":
        a["coins"] += 2
        log(f"{a['name']} takes foreign aid (+2 coins).")
    elif action == "tax":
        a["coins"] += 3
        log(f"{a['name']} taxes as Duke (+3 coins).")
    elif action == "steal":
        t = GAME["players"][target]
        amt = min(2, t["coins"])
        t["coins"] -= amt
        a["coins"] += amt
        log(f"{a['name']} steals {amt} coin(s) from {t['name']}.")
    elif action == "exchange":
        drawn = [draw_card(), draw_card()]
        drawn = [c for c in drawn if c is not None]
        a["cards"].extend(drawn)
        GAME["pending"] = new_pending("exchange_choice", actor=actor, options=list(a["cards"]))
        log(f"{a['name']} exchanges with the deck and must choose cards to keep.")
        return  # don't clear pending / advance turn yet


def finish_pending_and_advance():
    GAME["pending"] = None
    if GAME["phase"] != "game_over":
        advance_turn()


def resolve_action_success(action, actor, target):
    if action == "assassinate":
        t = GAME["players"][target]
        log(f"{GAME['players'][actor]['name']}'s assassination hits {t['name']}.")
        require_loss(target, finish_pending_and_advance)
        return
    apply_action_effects(action, actor, target)
    if GAME["pending"] is not None and GAME["pending"]["kind"] == "exchange_choice":
        return  # exchange needs actor's card choice before turn advances
    if GAME["phase"] != "game_over":
        finish_pending_and_advance()


def all_responded(pending):
    return all(v is not None for v in pending["responses"].values())


def resolve_if_ready():
    """
    A challenge or counter resolves immediately once declared — it doesn't
    wait for the remaining players to respond. Only an uncontested pass
    needs everyone: the action only proceeds cleanly once every other
    alive player has passed.
    """
    p = GAME["pending"]
    if p is None or p["kind"] not in ("action_response", "counter_response"):
        return

    challenger = next((pid for pid, r in p["responses"].items() if r == "challenge"), None)
    counterer = next((pid for pid, r in p["responses"].items() if r == "counter"), None)

    if challenger is None and counterer is None and not all_responded(p):
        return  # still waiting on more passes, no challenge/counter yet

    if p["kind"] == "action_response":
        if challenger:
            resolve_challenge(challenger, p["actor"], p["claimed_role"],
                               on_true=lambda: resolve_action_success(p["action"], p["actor"], p["target"]),
                               on_false=lambda: finish_pending_and_advance())
        elif counterer:
            start_counter_response(counterer, p["counter_role_choice"][counterer])
        else:
            resolve_action_success(p["action"], p["actor"], p["target"])

    elif p["kind"] == "counter_response":
        if challenger:
            resolve_challenge(challenger, p["counterer"], p["counter_role"],
                               on_true=lambda: finish_pending_and_advance(),
                               on_false=lambda: resolve_action_success(p["action"], p["actor"], p["target"]))
        else:
            log(f"{GAME['players'][p['counterer']]['name']}'s counter succeeds; action is blocked.")
            finish_pending_and_advance()


def resolve_challenge(challenger, claimant, claimed_role, on_true, on_false):
    """
    on_true runs if the claimant proves the claim (challenger loses a card).
    on_false runs if the claimant can't back up the claim (claimant loses a card).
    """
    c = GAME["players"][claimant]
    ch = GAME["players"][challenger]
    if claimed_role in c["cards"]:
        log(f"{c['name']} reveals {claimed_role} — the challenge by {ch['name']} fails.")
        return_and_redraw(claimant, claimed_role)
        require_loss(challenger, on_true)
    else:
        log(f"{c['name']} cannot reveal {claimed_role} — the challenge by {ch['name']} succeeds!")
        require_loss(claimant, on_false)


def public_state(viewer_pid):
    players_out = []
    for pid in GAME["order"]:
        p = GAME["players"][pid]
        entry = {
            "id": pid,
            "name": p["name"],
            "coins": p["coins"],
            "card_count": len(p["cards"]),
            "revealed": p["revealed"],
            "alive": alive(pid),
            "is_you": pid == viewer_pid,
        }
        if pid == viewer_pid:
            entry["cards"] = p["cards"]
        players_out.append(entry)

    pending_out = None
    p = GAME["pending"]
    if p:
        pending_out = {k: v for k, v in p.items()}
        for key in ("action", "actor", "target", "claimed_role", "counterer", "counter_role", "who", "kind"):
            pass  # already plain values, safe to send as-is

    return {
        "phase": GAME["phase"],
        "players": players_out,
        "current_turn": current_pid() if GAME["order"] and GAME["phase"] == "playing" else None,
        "pending": pending_out,
        "log": GAME["log"][-25:],
        "winner": GAME["players"][GAME["winner"]]["name"] if GAME["winner"] else None,
        "roles": ROLES,
        "deck_size": len(GAME["deck"]),
        # False only when a non-empty player_id was given and it's not a known
        # player (e.g. the game was reset since this browser last joined).
        "player_recognized": (not viewer_pid) or (viewer_pid in GAME["players"]),
    }


# ---------------------------------------------------------------- routes --

def find_role_image(role):
    """Case-insensitive lookup of a role portrait file in IMAGES_DIR."""
    if not os.path.isdir(IMAGES_DIR):
        return None
    target = role.lower()
    try:
        for fname in os.listdir(IMAGES_DIR):
            stem, ext = os.path.splitext(fname)
            if stem.lower() == target and ext.lower() in IMAGE_EXTS:
                return fname
    except OSError:
        return None
    return None


@app.route("/card-image/<role>")
def card_image(role):
    fname = find_role_image(role)
    if not fname:
        return ("", 404)
    return send_from_directory(IMAGES_DIR, fname)


@app.route("/")
def home():
    return render_template_string(PAGE)


@app.route("/join", methods=["POST"])
def join():
    with LOCK:
        if GAME["phase"] != "lobby":
            return jsonify({"error": "Game already in progress."}), 400
        if len(GAME["players"]) >= 6:
            return jsonify({"error": "Lobby full (6 max)."}), 400
        name = (request.json or {}).get("name", "").strip()[:20] or "Player"
        p = new_player(name)
        GAME["players"][p["id"]] = p
        GAME["order"].append(p["id"])
        log(f"{name} joined.")
        return jsonify({"player_id": p["id"]})


@app.route("/start", methods=["POST"])
def start():
    with LOCK:
        if GAME["phase"] != "lobby":
            return jsonify({"error": "Already started."}), 400
        if not (2 <= len(GAME["players"]) <= 6):
            return jsonify({"error": "Need 2-6 players to start."}), 400
        start_game()
        return jsonify({"ok": True})


@app.route("/state")
def state():
    pid = request.args.get("player_id", "")
    with LOCK:
        return jsonify(public_state(pid))


@app.route("/action", methods=["POST"])
def action():
    data = request.json or {}
    pid = data.get("player_id")
    act = data.get("action")
    target = data.get("target") or None

    with LOCK:
        if GAME["phase"] != "playing":
            return jsonify({"error": "Game not in progress."}), 400
        if GAME["pending"] is not None:
            return jsonify({"error": "An action is already being resolved."}), 400
        if pid != current_pid():
            return jsonify({"error": "Not your turn."}), 400
        if act not in ACTION_ROLE:
            return jsonify({"error": "Unknown action."}), 400

        actor = GAME["players"][pid]
        if actor["coins"] >= 10 and act != "coup":
            return jsonify({"error": "You have 10+ coins — you must coup."}), 400
        if act == "coup" and actor["coins"] < 7:
            return jsonify({"error": "Not enough coins to coup (need 7)."}), 400
        if act == "assassinate" and actor["coins"] < 3:
            return jsonify({"error": "Not enough coins to assassinate (need 3)."}), 400
        if act in ("coup", "assassinate", "steal") and not target:
            return jsonify({"error": "This action needs a target."}), 400
        if target and (target not in GAME["players"] or not alive(target)):
            return jsonify({"error": "Invalid target."}), 400
        if target == pid:
            return jsonify({"error": "You can't target yourself."}), 400

        claimed_role = ACTION_ROLE[act]

        if act == "coup":
            actor["coins"] -= 7
            t = GAME["players"][target]
            log(f"{actor['name']} launches a coup against {t['name']}.")
            require_loss(target, finish_pending_and_advance)
            return jsonify({"ok": True})

        if act == "assassinate":
            actor["coins"] -= 3  # paid up front, per the rules

        if act == "income":
            apply_action_effects("income", pid, None)
            finish_pending_and_advance()
            return jsonify({"ok": True})

        # foreign_aid / tax / steal / assassinate / exchange: open a response window
        start_action_response(act, pid, target, claimed_role)
        log(f"{actor['name']} attempts {act.replace('_',' ')}" +
            (f" (claiming {claimed_role})" if claimed_role else "") +
            (f" targeting {GAME['players'][target]['name']}" if target else "") + ".")
        return jsonify({"ok": True})


@app.route("/respond", methods=["POST"])
def respond():
    data = request.json or {}
    pid = data.get("player_id")
    resp = data.get("response")  # 'pass' | 'challenge' | 'counter'
    counter_role = data.get("counter_role")

    with LOCK:
        p = GAME["pending"]
        if not p or p["kind"] not in ("action_response", "counter_response"):
            return jsonify({"error": "Nothing to respond to."}), 400
        if pid not in p["responses"]:
            return jsonify({"error": "You can't respond right now."}), 400
        if p["responses"][pid] is not None:
            return jsonify({"error": "You already responded."}), 400

        if resp == "counter":
            if p["kind"] != "action_response" or p["action"] not in COUNTERABLE:
                return jsonify({"error": "This can't be countered."}), 400
            if counter_role not in COUNTER_ROLES[p["action"]]:
                return jsonify({"error": "Invalid counter claim."}), 400
            p.setdefault("counter_role_choice", {})[pid] = counter_role

        if resp not in ("pass", "challenge", "counter"):
            return jsonify({"error": "Invalid response."}), 400

        p["responses"][pid] = resp
        name = GAME["players"][pid]["name"]
        verb = {"pass": "passes", "challenge": "challenges!", "counter": f"counters (claims {counter_role})!"}[resp]
        log(f"{name} {verb}")

        resolve_if_ready()
        return jsonify({"ok": True})


@app.route("/lose_card", methods=["POST"])
def lose_card_route():
    data = request.json or {}
    pid = data.get("player_id")
    card = data.get("card")

    with LOCK:
        p = GAME["pending"]
        if not p or p["kind"] != "lose_card" or p["who"] != pid:
            return jsonify({"error": "Nothing to resolve."}), 400
        player = GAME["players"][pid]
        if card not in player["cards"]:
            return jsonify({"error": "You don't have that card."}), 400

        player["cards"].remove(card)
        player["revealed"].append(card)
        log(f"{player['name']} reveals and loses {card}.")
        check_winner()

        GAME["pending"] = None
        if GAME["phase"] == "game_over":
            GAME.pop("_resume", None)
            return jsonify({"ok": True})

        resume = GAME.pop("_resume")
        resume()
        return jsonify({"ok": True})


@app.route("/exchange_choice", methods=["POST"])
def exchange_choice():
    data = request.json or {}
    pid = data.get("player_id")
    keep = data.get("keep")  # list of role strings to keep (length = original hand size)

    with LOCK:
        p = GAME["pending"]
        if not p or p["kind"] != "exchange_choice" or p["actor"] != pid:
            return jsonify({"error": "Nothing to resolve."}), 400
        player = GAME["players"][pid]
        pool = list(player["cards"])
        keep_count = len(pool) - 2  # original hand size before the draw
        if not isinstance(keep, list) or len(keep) != keep_count:
            return jsonify({"error": f"You must keep exactly {keep_count} card(s)."}), 400
        pool_copy = list(pool)
        for c in keep:
            if c not in pool_copy:
                return jsonify({"error": "Invalid selection."}), 400
            pool_copy.remove(c)
        returned = pool_copy
        player["cards"] = list(keep)
        GAME["deck"].extend(returned)
        random.shuffle(GAME["deck"])
        log(f"{player['name']} finishes their exchange.")
        finish_pending_and_advance()
        return jsonify({"ok": True})


@app.route("/leave", methods=["POST"])
def leave():
    """
    Drop this browser's player identity. If the game hasn't started yet,
    the player is removed from the lobby entirely so the seat count stays
    accurate. If a game is already in progress, we leave their in-game
    state alone (removing them mid-game would break turn order) — this
    just lets the browser disconnect and rejoin fresh from the join screen.
    """
    data = request.json or {}
    pid = data.get("player_id")
    with LOCK:
        if pid in GAME["players"] and GAME["phase"] == "lobby":
            name = GAME["players"][pid]["name"]
            del GAME["players"][pid]
            GAME["order"].remove(pid)
            log(f"{name} left the lobby.")
        return jsonify({"ok": True})


@app.route("/reset", methods=["POST"])
def reset():
    with LOCK:
        GAME.clear()
        GAME.update(new_game_state())
        return jsonify({"ok": True})


PAGE = r"""
<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Str8Vibin</title>
<style>
  :root {
    --bg: #14171c; --panel: #1d2129; --panel2: #262b35; --line: #333947;
    --text: #e9ecf1; --muted: #9aa3b2; --accent: #6ee7b7; --accent2: #f2b45b;
    --danger: #f27a7a; --info: #7aa8f2;
  }
  * { box-sizing: border-box; }
  body {
    margin: 0; font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
    background: var(--bg); color: var(--text); min-height: 100vh;
  }
  .wrap { max-width: 900px; margin: 0 auto; padding: 20px 16px 60px; }
  h1 { font-size: 1.5rem; letter-spacing: 0.02em; margin: 0 0 4px; }
  .sub { color: var(--muted); margin-bottom: 20px; font-size: 0.9rem; }
  .card-box {
    background: var(--panel); border: 1px solid var(--line); border-radius: 12px;
    padding: 16px; margin-bottom: 16px;
  }
  input[type=text] {
    background: var(--panel2); border: 1px solid var(--line); color: var(--text);
    padding: 10px 12px; border-radius: 8px; font-size: 1rem; width: 100%;
  }
  button {
    background: var(--accent); color: #0b1210; border: none; border-radius: 8px;
    padding: 10px 14px; font-weight: 600; font-size: 0.9rem; cursor: pointer;
    margin: 4px 6px 4px 0;
  }
  button.secondary { background: var(--panel2); color: var(--text); border: 1px solid var(--line); }
  button.danger { background: var(--danger); color: #2a0a0a; }
  button.info { background: var(--info); color: #071226; }
  button:disabled { opacity: 0.4; cursor: not-allowed; }
  .players { display: grid; grid-template-columns: repeat(auto-fill,minmax(180px,1fr)); gap: 10px; }
  .player {
    background: var(--panel2); border: 1px solid var(--line); border-radius: 10px; padding: 10px 12px;
  }
  .player.turn { border-color: var(--accent); box-shadow: 0 0 0 1px var(--accent); }
  .player.dead { opacity: 0.4; }
  .player .name { font-weight: 600; }
  .player .coins { color: var(--accent2); font-size: 0.85rem; }
  .player .cards { font-size: 0.8rem; color: var(--muted); margin-top: 4px; }
  .my-cards { display: flex; gap: 8px; margin: 10px 0; flex-wrap: wrap; }
  .my-card {
    background: linear-gradient(160deg, #2a3040, #1c2028); border: 1px solid var(--line);
    border-radius: 10px; padding: 10px 12px 12px; min-width: 100px; text-align: center; font-weight: 700;
  }
  .my-card.dead { opacity: 0.5; }
  .my-card.dead .card-label { text-decoration: line-through; }
  .card-portrait {
    width: 100%; max-width: 96px; aspect-ratio: 3/4; object-fit: cover;
    border-radius: 6px; display: block; margin: 0 auto 6px; background: var(--panel);
  }
  .card-label { font-size: 0.85rem; }
  .role-icon {
    width: 18px; height: 18px; object-fit: cover; border-radius: 3px;
    vertical-align: -4px; margin-right: 5px;
  }
  .revealed-icons { display: inline-flex; gap: 3px; vertical-align: middle; margin-left: 4px; }
  .revealed-icons img { width: 16px; height: 16px; object-fit: cover; border-radius: 3px; opacity: 0.7; }
  .log { max-height: 200px; overflow-y: auto; font-size: 0.85rem; color: var(--muted); line-height: 1.5; }
  .log div:last-child { color: var(--text); }
  select {
    background: var(--panel2); border: 1px solid var(--line); color: var(--text);
    padding: 8px 10px; border-radius: 8px; margin-right: 6px;
  }
  .row { display: flex; flex-wrap: wrap; align-items: center; gap: 6px; }
  .badge {
    display: inline-block; background: var(--panel2); border: 1px solid var(--line);
    border-radius: 999px; padding: 2px 10px; font-size: 0.75rem; color: var(--muted); margin-left: 6px;
  }
  .err { color: var(--danger); font-size: 0.85rem; margin-top: 6px; min-height: 1.2em; }
  .pending-box { border-color: var(--accent2); }
  h3 { margin: 0 0 8px; font-size: 1rem; }
</style>
</head>
<body>
<div class="wrap">
  <h1>Str8Vibin</h1>
  <div class="sub">a bluffing &amp; deduction card game</div>

  <div id="join-box" class="card-box">
    <h3>Join the game</h3>
    <input id="name-input" type="text" placeholder="Your name" maxlength="20">
    <div style="margin-top:10px;"><button onclick="doJoin()">Join</button></div>
    <div class="err" id="join-err"></div>
  </div>

  <div id="lobby-box" class="card-box" style="display:none;">
    <h3>Lobby</h3>
    <div id="lobby-players" class="players"></div>
    <div style="margin-top:12px;">
      <button onclick="doStart()">Start game</button>
      <span class="badge">2–6 players</span>
    </div>
    <div class="err" id="lobby-err"></div>
    <div style="margin-top:10px;">
      <a href="#" onclick="doLeave(); return false;" style="color:var(--muted); font-size:0.85rem;">Not you? Leave and join with a different name</a>
    </div>
  </div>

  <div id="game-box" style="display:none;">
    <div class="card-box">
      <h3>Players</h3>
      <div id="players" class="players"></div>
    </div>

    <div class="card-box">
      <h3>Your hand <span class="badge" id="coin-badge"></span></h3>
      <div id="my-cards" class="my-cards"></div>
    </div>

    <div class="card-box" id="turn-box">
      <h3 id="turn-title"></h3>
      <div id="turn-controls"></div>
      <div class="err" id="action-err"></div>
    </div>

    <div class="card-box">
      <h3>Log</h3>
      <div id="log" class="log"></div>
    </div>

    <div style="text-align:center; margin-top:4px;">
      <a href="#" onclick="doLeave(); return false;" style="color:var(--muted); font-size:0.8rem;">Disconnect this browser (your seat stays in the game)</a>
    </div>
  </div>

  <div id="over-box" class="card-box" style="display:none;">
    <h3 id="winner-title"></h3>
    <button onclick="doReset()">New game</button>
  </div>
</div>

<script>
let playerId = localStorage.getItem('str8vibin_pid');
let myName = localStorage.getItem('str8vibin_name');

async function api(path, body) {
  const res = await fetch(path, {
    method: 'POST', headers: {'Content-Type': 'application/json'},
    body: JSON.stringify(body || {})
  });
  const data = await res.json();
  if (!res.ok) throw new Error(data.error || 'Request failed');
  return data;
}

async function doJoin() {
  const name = document.getElementById('name-input').value.trim();
  if (!name) return;
  try {
    const data = await api('/join', {name});
    playerId = data.player_id;
    myName = name;
    localStorage.setItem('str8vibin_pid', playerId);
    localStorage.setItem('str8vibin_name', name);
    document.getElementById('join-err').textContent = '';
  } catch (e) {
    document.getElementById('join-err').textContent = e.message;
  }
}

async function doStart() {
  try {
    await api('/start');
  } catch (e) {
    document.getElementById('lobby-err').textContent = e.message;
  }
}

async function doReset() {
  await api('/reset');
  localStorage.removeItem('str8vibin_pid');
  localStorage.removeItem('str8vibin_name');
  playerId = null;
  location.reload();
}

async function doLeave() {
  try { await api('/leave', {player_id: playerId}); } catch (e) { /* best effort */ }
  localStorage.removeItem('str8vibin_pid');
  localStorage.removeItem('str8vibin_name');
  playerId = null;
  myName = null;
  poll();
}

function forgetStoredPlayer() {
  localStorage.removeItem('str8vibin_pid');
  localStorage.removeItem('str8vibin_name');
  playerId = null;
  myName = null;
}

function el(tag, cls, text) {
  const e = document.createElement(tag);
  if (cls) e.className = cls;
  if (text !== undefined) e.textContent = text;
  return e;
}

// Big portrait + label, used for cards in your hand.
function roleCard(role, cls) {
  const wrap = el('div', 'my-card' + (cls ? ' ' + cls : ''));
  const img = document.createElement('img');
  img.className = 'card-portrait';
  img.src = '/card-image/' + encodeURIComponent(role);
  img.alt = role;
  img.onerror = () => { img.remove(); };
  wrap.appendChild(img);
  wrap.appendChild(el('div', 'card-label', role));
  return wrap;
}

// Small inline icon, used in buttons and next to text mentioning a role.
function roleIcon(role) {
  const img = document.createElement('img');
  img.className = 'role-icon';
  img.src = '/card-image/' + encodeURIComponent(role);
  img.alt = '';
  img.onerror = () => { img.remove(); };
  return img;
}

function roleButton(cls, role, label) {
  const b = el('button', cls);
  b.appendChild(roleIcon(role));
  b.appendChild(document.createTextNode(label));
  return b;
}

function renderPlayers(container, players, showAll) {
  container.innerHTML = '';
  players.forEach(p => {
    const div = el('div', 'player' + (p.is_you ? ' me' : '') + (!p.alive ? ' dead' : ''));
    div.id = 'pl-' + p.id;
    div.appendChild(el('div', 'name', p.name + (p.is_you ? ' (you)' : '')));
    div.appendChild(el('div', 'coins', p.coins + ' coins'));
    div.appendChild(el('div', 'cards', p.card_count + ' card(s) left' +
      (p.revealed.length ? ' · lost: ' + p.revealed.join(', ') : '')));
    container.appendChild(div);
  });
}

function targetOptions(state, excludeSelf) {
  return state.players.filter(p => p.alive && !(excludeSelf && p.is_you));
}

let lastErr = '';
function setErr(id, msg) { document.getElementById(id).textContent = msg; }

async function respond(resp, counterRole) {
  try {
    await api('/respond', {player_id: playerId, response: resp, counter_role: counterRole});
  } catch (e) { setErr('action-err', e.message); }
}

async function doAction(action, target) {
  try {
    await api('/action', {player_id: playerId, action, target});
  } catch (e) { setErr('action-err', e.message); }
}

async function loseCard(card) {
  try { await api('/lose_card', {player_id: playerId, card}); }
  catch (e) { setErr('action-err', e.message); }
}

let exchangeSelection = [];
async function submitExchange(keepCount, pool) {
  if (exchangeSelection.length !== keepCount) return;
  try { await api('/exchange_choice', {player_id: playerId, keep: exchangeSelection}); exchangeSelection = []; }
  catch (e) { setErr('action-err', e.message); }
}

function renderTurnControls(state) {
  const box = document.getElementById('turn-controls');
  box.innerHTML = '';
  const title = document.getElementById('turn-title');
  const me = state.players.find(p => p.is_you);
  const pending = state.pending;

  // Someone needs to resolve losing a card
  if (pending && pending.kind === 'lose_card') {
    const who = state.players.find(p => p.id === pending.who);
    if (who && who.is_you) {
      title.textContent = 'Choose a card to reveal and lose';
      me.cards.forEach(c => {
        const b = roleButton('danger', c, c);
        b.onclick = () => loseCard(c);
        box.appendChild(b);
      });
    } else {
      title.textContent = (who ? who.name : 'A player') + ' is choosing a card to lose...';
    }
    return;
  }

  // Exchange: actor picks cards to keep
  if (pending && pending.kind === 'exchange_choice') {
    const actor = state.players.find(p => p.id === pending.actor);
    if (actor && actor.is_you) {
      const keepCount = me.cards.length - 2;
      title.textContent = `Choose ${keepCount} card(s) to keep`;
      me.cards.forEach(c => {
        const selected = exchangeSelection.includes(c);
        const b = roleButton(selected ? '' : 'secondary', c, c);
        b.onclick = () => {
          const idx = exchangeSelection.indexOf(c);
          if (idx >= 0) exchangeSelection.splice(idx, 1);
          else if (exchangeSelection.length < keepCount) exchangeSelection.push(c);
          renderTurnControls(state);
        };
        box.appendChild(b);
      });
      const submit = el('button', 'info', `Confirm (${exchangeSelection.length}/${keepCount})`);
      submit.disabled = exchangeSelection.length !== keepCount;
      submit.onclick = () => submitExchange(keepCount);
      box.appendChild(el('div'));
      box.appendChild(submit);
    } else {
      title.textContent = (actor ? actor.name : 'A player') + ' is exchanging cards...';
    }
    return;
  }

  // Action or counter response window
  if (pending && (pending.kind === 'action_response' || pending.kind === 'counter_response')) {
    const actorName = state.players.find(p => p.id === pending.actor)?.name;
    const targetName = pending.target ? state.players.find(p => p.id === pending.target)?.name : null;
    const verb = pending.action.replace('_', ' ');

    if (pending.kind === 'action_response') {
      title.textContent = `${actorName} attempts ${verb}` + (pending.claimed_role ? ` (claims ${pending.claimed_role})` : '') +
        (targetName ? ` → ${targetName}` : '');
    } else {
      const counterName = state.players.find(p => p.id === pending.counterer)?.name;
      title.textContent = `${counterName} counters ${verb} (claims ${pending.counter_role})`;
    }

    const myResp = pending.responses ? pending.responses[playerId] : undefined;
    const iAmInvolved = pending.responses && (playerId in pending.responses);

    if (!iAmInvolved) {
      box.appendChild(el('div', null, 'Waiting on other players...'));
      return;
    }
    if (myResp) {
      box.appendChild(el('div', null, `You responded: ${myResp}. Waiting on others...`));
      return;
    }

    const passBtn = el('button', 'secondary', 'Pass');
    passBtn.onclick = () => respond('pass');
    box.appendChild(passBtn);

    const challengeBtn = el('button', 'danger', 'Challenge');
    challengeBtn.onclick = () => respond('challenge');
    box.appendChild(challengeBtn);

    if (pending.kind === 'action_response' && ['foreign_aid','assassinate','steal'].includes(pending.action)) {
      const roles = {foreign_aid: ['Duke'], assassinate: ['Contessa'], steal: ['Captain','Ambassador']}[pending.action];
      roles.forEach(r => {
        const b = roleButton('info', r, 'Counter as ' + r);
        b.onclick = () => respond('counter', r);
        box.appendChild(b);
      });
    }
    return;
  }

  // Normal turn: it's someone's turn to act
  if (state.current_turn === playerId) {
    title.textContent = 'Your turn';
    const others = targetOptions(state, true);
    const mkTargetSelect = () => {
      const sel = document.createElement('select');
      others.forEach(p => {
        const opt = document.createElement('option');
        opt.value = p.id; opt.textContent = p.name;
        sel.appendChild(opt);
      });
      return sel;
    };

    const mustCoup = me.coins >= 10;

    const incomeBtn = el('button', null, 'Income (+1)');
    incomeBtn.disabled = mustCoup;
    incomeBtn.onclick = () => doAction('income', null);
    box.appendChild(incomeBtn);

    const aidBtn = el('button', null, 'Foreign Aid (+2)');
    aidBtn.disabled = mustCoup;
    aidBtn.onclick = () => doAction('foreign_aid', null);
    box.appendChild(aidBtn);

    const taxBtn = roleButton(null, 'Duke', 'Tax — Duke (+3)');
    taxBtn.disabled = mustCoup;
    taxBtn.onclick = () => doAction('tax', null);
    box.appendChild(taxBtn);

    if (others.length) {
      box.appendChild(document.createElement('br'));
      const coupSel = mkTargetSelect();
      const coupBtn = el('button', 'danger', 'Coup (7 coins)');
      coupBtn.disabled = me.coins < 7;
      coupBtn.onclick = () => doAction('coup', coupSel.value);
      box.appendChild(coupSel); box.appendChild(coupBtn);

      box.appendChild(document.createElement('br'));
      const assSel = mkTargetSelect();
      const assBtn = roleButton('danger', 'Assassin', 'Assassinate — 3 coins');
      assBtn.disabled = mustCoup || me.coins < 3;
      assBtn.onclick = () => doAction('assassinate', assSel.value);
      box.appendChild(assSel); box.appendChild(assBtn);

      box.appendChild(document.createElement('br'));
      const stealSel = mkTargetSelect();
      const stealBtn = roleButton(null, 'Captain', 'Steal — Captain');
      stealBtn.disabled = mustCoup;
      stealBtn.onclick = () => doAction('steal', stealSel.value);
      box.appendChild(stealSel); box.appendChild(stealBtn);
    }

    box.appendChild(document.createElement('br'));
    const exBtn = roleButton(null, 'Ambassador', 'Exchange — Ambassador');
    exBtn.disabled = mustCoup;
    exBtn.onclick = () => doAction('exchange', null);
    box.appendChild(exBtn);

    if (mustCoup) box.appendChild(el('div', 'err', 'You have 10+ coins — you must coup.'));
  } else {
    const turnPlayer = state.players.find(p => p.id === state.current_turn);
    title.textContent = (turnPlayer ? turnPlayer.name : 'Someone') + "'s turn — waiting...";
  }
}

async function poll() {
  if (!playerId) {
    document.getElementById('join-box').style.display = 'block';
    document.getElementById('lobby-box').style.display = 'none';
    document.getElementById('game-box').style.display = 'none';
    document.getElementById('over-box').style.display = 'none';
    return;
  }
  let state;
  try {
    const res = await fetch('/state?player_id=' + encodeURIComponent(playerId));
    state = await res.json();
  } catch (e) { return; }

  if (!state.player_recognized) {
    // The server no longer knows this player (e.g. someone reset the game) —
    // drop the stale identity and show the join screen instead of trying to
    // render a state that no longer includes us.
    forgetStoredPlayer();
    document.getElementById('join-box').style.display = 'block';
    document.getElementById('lobby-box').style.display = 'none';
    document.getElementById('game-box').style.display = 'none';
    document.getElementById('over-box').style.display = 'none';
    return;
  }

  document.getElementById('join-box').style.display = 'none';

  if (state.phase === 'lobby') {
    document.getElementById('lobby-box').style.display = 'block';
    document.getElementById('game-box').style.display = 'none';
    document.getElementById('over-box').style.display = 'none';
    renderPlayers(document.getElementById('lobby-players'), state.players, true);
    return;
  }

  if (state.phase === 'game_over') {
    document.getElementById('lobby-box').style.display = 'none';
    document.getElementById('game-box').style.display = 'none';
    document.getElementById('over-box').style.display = 'block';
    document.getElementById('winner-title').textContent = '🏆 ' + state.winner + ' wins!';
    return;
  }

  document.getElementById('lobby-box').style.display = 'none';
  document.getElementById('game-box').style.display = 'block';
  document.getElementById('over-box').style.display = 'none';

  const playersEl = document.getElementById('players');
  playersEl.innerHTML = '';
  state.players.forEach(p => {
    const div = el('div', 'player' + (p.id === state.current_turn ? ' turn' : '') + (!p.alive ? ' dead' : ''));
    div.appendChild(el('div', 'name', p.name + (p.is_you ? ' (you)' : '')));
    div.appendChild(el('div', 'coins', p.coins + ' coins'));
    const cardsLine = el('div', 'cards', p.card_count + ' card(s) left');
    if (p.revealed.length) {
      cardsLine.appendChild(document.createTextNode(' · lost: '));
      const icons = el('span', 'revealed-icons');
      p.revealed.forEach(r => icons.appendChild(roleIcon(r)));
      cardsLine.appendChild(icons);
      cardsLine.appendChild(document.createTextNode(' ' + p.revealed.join(', ')));
    }
    div.appendChild(cardsLine);
    playersEl.appendChild(div);
  });

  const me = state.players.find(p => p.is_you);
  document.getElementById('coin-badge').textContent = me ? me.coins + ' coins' : '';
  const myCardsEl = document.getElementById('my-cards');
  myCardsEl.innerHTML = '';
  if (me) {
    me.cards.forEach(c => myCardsEl.appendChild(roleCard(c)));
    me.revealed.forEach(c => myCardsEl.appendChild(roleCard(c, 'dead')));
  }

  renderTurnControls(state);

  const logEl = document.getElementById('log');
  logEl.innerHTML = '';
  state.log.forEach(line => logEl.appendChild(el('div', null, line)));
  logEl.scrollTop = logEl.scrollHeight;
}

setInterval(poll, 1200);
poll();
</script>
</body>
</html>
"""

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=5000, debug=False, threaded=True)