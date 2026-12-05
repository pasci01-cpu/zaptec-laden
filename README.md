# Zaptec · Laden Obfelden & Zorten

Status, Ladehistorie und Stromkosten der Zaptec-Ladestationen **Obfelden** und **Zorten**.

- **Online (GitHub Pages):** https://pasci01-cpu.github.io/zaptec-laden/ – passwortgeschützt.
  Ein GitHub-Actions-Job holt die Daten wöchentlich (Montag früh) über die Zaptec-API, berechnet die Kosten
  und veröffentlicht sie **AES-256-verschlüsselt** (Schlüssel = PBKDF2 aus dem Seiten-Passwort).
  Im Repository liegen keine Daten und keine Zugangsdaten.
- **Lokal (live):** `python3 app.py` → http://127.0.0.1:8765 (Zugangsdaten in `.env`, siehe `.env.example`).

## Einrichtung GitHub

Repository → Settings → Secrets and variables → Actions → *New repository secret*:

| Secret | Inhalt |
|---|---|
| `ZAPTEC_USERNAME` | Zaptec-Portal E-Mail |
| `ZAPTEC_PASSWORD` | Zaptec-Portal Passwort |
| `SITE_PASSWORD` | Passwort für die Webseite (lang & zufällig wählen) |

Danach: Actions → „Daten aktualisieren & veröffentlichen“ → *Run workflow*. Pages ist auf „GitHub Actions“ eingestellt.

## Kosten

Jede Sitzung wird anhand der stündlichen Zählerstände des Chargers zeitlich verteilt und minutengenau mit dem
öffentlichen Standard-Haushaltstarif der Gemeinde bewertet (Energie + Netz + Abgaben, inkl. MWST, ohne fixe Gebühren):

- Obfelden (EKZ): 2022–2025 HT (Mo–Fr 07–20) / NT, ab 2026 saisonal (kein HT/NT mehr)
- Zorten (Gemeinde Vaz/Obervaz Werke, „Privat Doppelt“): 2022–2027 Tag 07–22 / Nacht 22–07
- Frühere Jahre: ElCom-Durchschnittspreis (LINDAS); künftige Jahre: neuester Tarif als Schätzung

Tarife in `tariffs.json`. Neue Preisblätter prüfen: `python3 zaptec.py check-tariffs`.

## Befehle

```bash
python3 zaptec.py status
python3 zaptec.py sessions --from 2025-01-01 --csv sessions.csv
python3 zaptec.py tariffs
python3 zaptec.py check-tariffs
SITE_PASSWORD=… python3 build_site.py   # statische Seite lokal bauen (pip install cryptography)
```
