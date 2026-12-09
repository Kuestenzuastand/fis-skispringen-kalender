# 🎿 FIS Skispringen – Auto-Update Kalender (ICS)

Dieser Generator erstellt automatisch aktualisierte `.ics`-Kalender für **FIS Skispringen**:

- **Weltcup (`WC`)**
- **Nordische Ski-WM (`WSC`)**
- **Skiflug-WM (`SFWC`)**
- **Olympische Winterspiele (`OWG`)**

Alle **Herren-, Damen- und Mixed-Team-Wettbewerbe** inklusive **Qualifikationen** werden über die aktuelle und kommende Saison automatisch zusammengeführt:

- **Exakte Startzeiten:** Fehlende Uhrzeiten in der FIS-Datenbank werden direkt aus den offiziellen **FIS Event-Program-PDFs** ausgelesen und über die Schanzen-Zeitzone exakt in UTC umgerechnet (deine Kalender-App zeigt jedes Springen automatisch in deiner lokalen Uhrzeit an).
- **1-Klick-Live-Ticker:** Jeder anstehende Termin enthält den direkten Link zum offiziellen FIS-Live-Ticker (`live.fis-ski.com`).
- **Spoilerfreie Top-10-Ergebnisse:** Abgeschlossene Springen erhalten automatisch die Top 10 (inkl. Weiten & Punkten) in der Termin-Beschreibung – der Titel bleibt spoilerfrei.
- **Gesamtweltcup (Top 10):** Aktueller Stand für Herren und Damen direkt auf der Übersichtsseite und beim jeweils letzten abgeschlossenen sowie nächsten anstehenden Weltcup im Kalender.

---

## 🚀 Einmalig kostenlos auf GitHub einrichten (ca. 2 Minuten)

1. **Neues öffentliches GitHub-Repository erstellen** (z. B. `fis-skispringen-kalender`) auf https://github.com/new.
2. **Projekt hochladen** (im Projektordner im Terminal ausführen):
   ```powershell
   git init -b main
   git add .
   git commit -m "Initial: FIS Skispringen Auto-Kalender"
   git remote add origin https://github.com/<DEIN-USERNAME>/fis-skispringen-kalender.git
   git push -u origin main
   ```
3. **GitHub Pages aktivieren:**
   - Im GitHub-Repo auf **Settings → Pages** gehen
   - Unter *Build and deployment → Source* wählen: **Deploy from a branch**
   - Branch: **`main`**, Ordner: **`/docs`** → **Save**
4. **Fertig!** Nach ~1 Minute ist deine Kalender-Seite live unter:
   - Übersicht: `https://<DEIN-USERNAME>.github.io/fis-skispringen-kalender/`
   - **Komplett-Kalender (Abo-Link):** `https://<DEIN-USERNAME>.github.io/fis-skispringen-kalender/skispringen.ics`
   - Ohne Qualifikationen: `https://<DEIN-USERNAME>.github.io/fis-skispringen-kalender/skispringen-ohne-quali.ics`
   - Nur Herren (+ Mixed): `https://<DEIN-USERNAME>.github.io/fis-skispringen-kalender/skispringen-herren.ics`
   - Nur Damen (+ Mixed): `https://<DEIN-USERNAME>.github.io/fis-skispringen-kalender/skispringen-damen.ics`

Die GitHub Action läuft danach **2× täglich vollautomatisch** (und lässt sich unter *Actions → Skispringen-Kalender aktualisieren → Run workflow* jederzeit manuell starten).

---

## 📅 Kalender abonnieren (nicht nur importieren!)

> **Wichtig:** Immer **per URL abonnieren**, niemals nur die Datei herunterladen – nur so kommen neue Uhrzeiten, Verschiebungen und zukünftige Saisons automatisch an.

- **Google Kalender (Web):** Links neben *„Weitere Kalender“* auf **`+`** → **Per URL** → `.ics`-URL einfügen → *Kalender hinzufügen*.
- **Apple Kalender (iPhone/iPad):** *Kalender-App → Kalender → Kalender hinzufügen → Kalenderabonnement hinzufügen* → `.ics`-URL einfügen.
- **Apple Kalender (Mac):** *Ablage → Neues Kalenderabonnement…* → `.ics`-URL einfügen.
- **Outlook (Web/Desktop):** *Kalender hinzufügen → Aus dem Internet abonnieren* → `.ics`-URL einfügen.

---

## 💻 Lokal ausführen

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
python generate_ics.py
```

Die erzeugten `.ics`-Dateien und die Vorschauseite landen im Ordner `docs/`.
