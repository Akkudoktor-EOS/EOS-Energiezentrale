# Dokumentation aktuell halten

Doku gehört zum Änderungsumfang. Nur die Stellen ändern, die das neue Verhalten betreffen.

| Änderung | Mitpflegen |
|---|---|
| Für Nutzer sichtbare Funktion, Einrichtung | passende Themenseite in `docs/de/` und `docs/en/`, gleiche Abschnitte in beiden Sprachen (`setup`, `eos-setup`, `devices`, `control`, `costs`, `panel`, `troubleshooting`) |
| Installation, Voraussetzungen, Teststand unterstützter Geräte | zusätzlich `README.md` (Englisch) und `README.de.md` (Deutsch), inhaltlich gleich und kurz halten |
| Plugin, Plugin-Parameter, Plugin-API (`energy/sdk/`) | `docs/PLUGINS.md`, `energy/sdk/__init__.py`, `strings.json` + `translations/de.json`/`en.json`/`es.json` |
| Victron, Deye, Fronius, Huawei usw. | jeweilige Seite in `docs/` |
| EOS-Inbetriebnahme, EOS-API | `docs/de/eos-setup.md` und `docs/en/eos-setup.md`, `docs/EOS_COMPATIBILITY.md` |
| Logo, Marke, Symbole | `docs/BRANDING.md` (nur Englisch) |
| Logmeldungen, Diagnosen | `docs/LOGGING.md` |
| CI, Release, Prüfbefehle | `docs/CI.md`, `AGENTS.md`, `CONTRIBUTING.md` (Befehle identisch halten) |
| Entwicklungsumgebung, Teststruktur | `CONTRIBUTING.md` |
| Panel-Texte | `energy/i18n/de.json`, `en.json` und `es.json` (gleiche Schlüssel; Englisch ist Rückfall); Startmeldungen in `frontend/src/utils/startupMessages.ts` |
| HA-Config-Flow, Entitäten | `strings.json`, `translations/de.json`, `translations/en.json`, `translations/es.json` |
| Projektstruktur, Arbeitsweise | `CONTRIBUTING.md` (Quell-/Teststruktur), `AGENTS.md`, dieser Skill, `tests/tooling/test_architecture.py` |

Regeln:
- Dateipfade in Texten und Links stimmen mit dem Repository überein; relative Links in den
  READMEs und in `docs/` sowie die Abschnitte beider Sprachen prüft `tests/tooling/test_docs.py`,
  Links in allen übrigen Markdown-Dateien (etwa `CONTRIBUTING.md`, `AGENTS.md`) `scripts/checks.py`.
- Keine maschinenabhängigen absoluten Pfade, keine privaten Daten, keine Tester-Namen.
- Bei Umbenennungen und Verschiebungen alle Verweise mitziehen (`git grep -n "<alter Pfad>"`).
