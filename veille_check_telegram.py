# Veille sorties — wrapper pour cron "tous les 2 jours"
# 1) Exécute `veille_sorties.py check --jours 3` et formate un digest Telegram.
# 2) Met à jour le site GitHub Pages (docs/data.json) pour le mois courant + le mois suivant.
# Sort stdout VIDE si aucune nouveauté -> le cron n'envoie aucun message.
import json
import subprocess
import sys
from datetime import date

CWD = r"C:\Users\01TAM\veille_sorties"
ERR = CWD + r"\err.log"

def run_site(mois):
    """Met à jour docs/data.json pour un mois ; silencieux, échecs dans err.log."""
    try:
        subprocess.run(
            [sys.executable, "veille_sorties.py", "site", "--mois", mois,
             "--max-items", "60", "--max-series", "20"],
            cwd=CWD, capture_output=True, text=True, timeout=900,
        )
    except Exception as e:
        with open(ERR, "a", encoding="utf-8") as f:
            f.write(f"[site {mois}] {e}\n")

# Mois courant + mois suivant (le site couvre les deux)
today = date.today()
mois_courant = today.strftime("%Y-%m")
if today.month == 12:
    mois_suivant = f"{today.year + 1}-01"
else:
    mois_suivant = f"{today.year}-{today.month + 1:02d}"
run_site(mois_courant)
run_site(mois_suivant)

out = subprocess.run(
    [sys.executable, "veille_sorties.py", "check", "--jours", "3"],
    capture_output=True, text=True, cwd=CWD,
)
try:
    data = json.loads(out.stdout)
except Exception:
    print("ERREUR lecture check:", (out.stdout or "")[:200], (out.stderr or "")[:200])
    sys.exit(0)

alertes = data.get("alertes", [])
if not alertes:
    sys.exit(0)  # rien de neuf -> pas de message

periode = data.get("periode", {})
lines = [
    f"🎬 Veille sorties {periode.get('du', '?')} → {periode.get('au', '?')} : "
    f"{len(alertes)} nouveauté(s)"
]
for a in alertes[:20]:
    ex = f" [ex-cinéma {a['date_cinema']}]" if a.get("ex_cinema") and a.get("date_cinema") else ""
    badge = a.get("diffusion_badge") or a.get("type_sortie_label", "?")
    lines.append(
        f"• {a.get('titre', '?')} — {a.get('date_sortie', '?')}{ex} "
        f"({badge} / {a.get('type_sortie_label', '?')}) — 📺 {a.get('plateforme', '?')} — {a.get('genres', '?')}"
    )
if len(alertes) > 20:
    lines.append(f"… et {len(alertes) - 20} autres (voir bulletin complet)")
print("\n".join(lines))