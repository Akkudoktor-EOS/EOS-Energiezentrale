# Changelog-Einträge

Jede Änderung, die in einen Release gehört, steht hier in einer eigenen Datei. `CHANGELOG.md`
bleibt im Pull Request unverändert: PRs, die denselben Abschnitt ändern, geraten in Konflikt.

## Dateiname

`<name>.<kategorie>.md`, zum Beispiel `wallbox-wiederholter-stopp.fix.md`.

- `<name>`: Kleinbuchstaben, Ziffern, `.`, `_` und `-`, am Anfang ein Buchstabe oder eine Ziffer.
  Der Branchname ohne `feature/` oder `bug/` passt meist. Die Einträge einer Kategorie werden
  nach dem Namen sortiert.
- `<kategorie>`:

| Kategorie | Überschrift im Changelog |
|---|---|
| `feature` | Features |
| `fix` | Bugfixes |
| `breaking` | Breaking Changes (erhöht immer die Major-Version) |
| `security` | Security |

## Text

Auf Deutsch das tatsächliche Verhalten beschreiben: was sich für Nutzer ändert und was sie tun
müssen. Mehrere Zeilen und Absätze sind möglich.

- Nur den Text schreiben, ohne `-` am Anfang und ohne Überschrift.
- Eine Datei ist ein Eintrag. Unabhängige Änderungen bekommen eigene Dateien.

Beispiel, `changelog.d/wallbox-wiederholter-stopp.fix.md`:

```markdown
Wallbox, wiederholter Stopp: Die Regelung schickt einen bestätigten Stopp nicht mehr bei jedem
Zyklus erneut.
```

Prüfen mit `python tools/release.py validate`. Veröffentlichte Dateien entfernt
`python tools/release.py clean-draft` nach einem stabilen Release, siehe
[docs/CI.md](../docs/CI.md#aufräumen-nach-einem-stabilen-release).
