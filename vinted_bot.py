"""
Vinted -> Discord Benachrichtigungs-Bot
Fragt deine Vinted-Suchen ab und schickt neue Artikel in deinen Discord-Kanal.
Laeuft auf GitHub Actions. Einstellungen: searches.txt (Suchen) und das
GitHub-Secret DISCORD_WEBHOOK.
"""
import json
import os
import random
import sys
import time
from urllib.parse import urlparse, parse_qsl

try:
    from curl_cffi import requests as http  # sieht fuer Vinted aus wie ein echter Chrome
    IMPERSONATE = {"impersonate": "chrome"}
except ImportError:  # Fallback
    import requests as http
    IMPERSONATE = {}

BASE = os.environ.get("VINTED_DOMAIN", "https://www.vinted.de").rstrip("/")
WEBHOOK = os.environ.get("DISCORD_WEBHOOK", "").strip()
RUN_MINUTES = float(os.environ.get("RUN_MINUTES", "9"))   # wie lange ein Durchlauf laeuft
INTERVAL = float(os.environ.get("INTERVAL_SECONDS", "90"))  # Abstand zwischen Abfragen
STATE_FILE = "seen.json"
SEARCH_FILE = "searches.txt"
MAX_SEEN = 3000

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")

# Diese Filter aus einer Vinted-Such-URL werden an die API weitergegeben
LIST_KEYS = {"catalog", "brand_ids", "size_ids", "status_ids", "color_ids",
             "material_ids", "video_game_platform_ids", "catalog_ids"}
PLAIN_KEYS = {"search_text", "price_from", "price_to", "currency", "order"}


def load_searches():
    if not os.path.exists(SEARCH_FILE):
        sys.exit("searches.txt fehlt.")
    searches = []
    with open(SEARCH_FILE, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            searches.append(line)
    if not searches:
        sys.exit("In searches.txt steht noch keine Suche.")
    return searches


def search_to_params(line):
    """Macht aus einer Vinted-Such-URL (oder einfachem Suchwort) API-Parameter."""
    params = {}
    if line.startswith("http"):
        lists = {}
        for key, value in parse_qsl(urlparse(line).query, keep_blank_values=False):
            key = key.replace("[]", "")
            if key == "catalog":
                key = "catalog_ids"
            if key in LIST_KEYS:
                lists.setdefault(key, []).append(value)
            elif key in PLAIN_KEYS:
                params[key] = value
        for key, values in lists.items():
            params[key] = ",".join(values)
    else:
        params["search_text"] = line
    params["order"] = "newest_first"  # immer die neuesten zuerst
    params["per_page"] = "30"
    params["page"] = "1"
    return params


def load_state():
    try:
        with open(STATE_FILE, encoding="utf-8") as f:
            data = json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        data = {}
    data.setdefault("seen", {})          # pro Suche: Liste gesehener IDs
    data.setdefault("error_notified", False)
    return data


def save_state(state):
    for key in state["seen"]:
        state["seen"][key] = state["seen"][key][-MAX_SEEN:]
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=1)


class Vinted:
    def __init__(self):
        self.s = http.Session()
        self.s.headers.update({"User-Agent": UA, "Accept-Language": "de-DE,de;q=0.9"})

    def refresh(self):
        # Startseite laden, damit Vinted die noetigen Cookies setzt
        self.s.get(BASE + "/", timeout=30, **IMPERSONATE)

    def items(self, params):
        url = BASE + "/api/v2/catalog/items"
        for attempt in range(2):
            r = self.s.get(url, params=params, timeout=30,
                           headers={"Accept": "application/json"}, **IMPERSONATE)
            if r.status_code == 401 and attempt == 0:
                self.refresh()
                continue
            if r.status_code != 200:
                raise RuntimeError(f"Vinted antwortet mit Status {r.status_code}")
            return r.json().get("items", [])
        return []


def price_text(item):
    p = item.get("price")
    if isinstance(p, dict):
        return f"{p.get('amount', '?')} {p.get('currency_code', '€')}".replace("EUR", "€")
    return f"{p} {item.get('currency', '€')}".replace("EUR", "€")


def total_text(item):
    t = item.get("total_item_price")
    if isinstance(t, dict) and t.get("amount"):
        return f"{t['amount']} {t.get('currency_code', '€')}".replace("EUR", "€")
    return None


def send_discord(payload):
    if not WEBHOOK:
        print("Kein DISCORD_WEBHOOK gesetzt – Nachricht nur im Log:", payload)
        return
    for _ in range(3):
        r = http.post(WEBHOOK, json=payload, timeout=30)
        if r.status_code == 429:  # Discord-Limit: kurz warten
            try:
                wait = float(r.json().get("retry_after", 2))
            except Exception:
                wait = 2
            time.sleep(wait + 0.5)
            continue
        if r.status_code >= 300:
            print("Discord-Fehler:", r.status_code, r.text[:200])
        return


def notify_item(item, search_label):
    url = item.get("url") or f"{BASE}/items/{item.get('id')}"
    if url.startswith("/"):
        url = BASE + url
    fields = [{"name": "Preis", "value": price_text(item), "inline": True}]
    total = total_text(item)
    if total:
        fields.append({"name": "Mit Käuferschutz", "value": total, "inline": True})
    if item.get("size_title"):
        fields.append({"name": "Größe", "value": item["size_title"], "inline": True})
    if item.get("brand_title"):
        fields.append({"name": "Marke", "value": item["brand_title"], "inline": True})
    if item.get("status"):
        fields.append({"name": "Zustand", "value": str(item["status"]), "inline": True})
    user = (item.get("user") or {}).get("login")
    if user:
        fields.append({"name": "Verkäufer", "value": user, "inline": True})

    embed = {
        "title": (item.get("title") or "Neuer Artikel")[:250],
        "url": url,
        "color": 0x09B1BA,
        "fields": fields,
        "footer": {"text": f"Suche: {search_label[:100]}"},
    }
    photo = (item.get("photo") or {}).get("url")
    if photo:
        embed["image"] = {"url": photo}
    send_discord({"username": "Vinted Bot", "embeds": [embed]})


def check_once(vinted, searches, state):
    new_total = 0
    for line in searches:
        params = search_to_params(line)
        label = params.get("search_text") or line
        items = vinted.items(params)
        seen = state["seen"].get(line)
        ids = [str(i.get("id")) for i in items if i.get("id")]
        if seen is None:
            # Erster Durchlauf fuer diese Suche: nur merken, nichts schicken
            state["seen"][line] = ids
            print(f"[{label}] Erster Durchlauf – {len(ids)} Artikel gemerkt.")
            continue
        seen_set = set(seen)
        new_items = [i for i in items if str(i.get("id")) not in seen_set]
        for item in reversed(new_items):  # aelteste zuerst schicken
            notify_item(item, label)
            seen.append(str(item.get("id")))
            time.sleep(0.6)
        new_total += len(new_items)
        if new_items:
            print(f"[{label}] {len(new_items)} neue Artikel geschickt.")
        time.sleep(random.uniform(2, 5))  # kleine Pause zwischen Suchen
    return new_total


def main():
    searches = load_searches()
    state = load_state()
    vinted = Vinted()
    end = time.time() + RUN_MINUTES * 60
    errors = 0
    try:
        vinted.refresh()
        while True:
            try:
                check_once(vinted, searches, state)
                errors = 0
                if state["error_notified"]:
                    state["error_notified"] = False
                    send_discord({"username": "Vinted Bot",
                                  "content": "✅ Der Bot läuft wieder."})
            except Exception as e:  # z. B. von Vinted blockiert
                errors += 1
                print("Fehler:", e)
                if errors >= 3 and not state["error_notified"]:
                    state["error_notified"] = True
                    send_discord({"username": "Vinted Bot",
                                  "content": f"⚠️ Der Bot kommt gerade nicht an Vinted ran ({e}). "
                                             "Ich versuche es weiter."})
                vinted = Vinted()
                try:
                    vinted.refresh()
                except Exception:
                    pass
            save_state(state)
            if time.time() + INTERVAL > end:
                break
            time.sleep(INTERVAL + random.uniform(-15, 15))
    finally:
        save_state(state)


if __name__ == "__main__":
    main()
