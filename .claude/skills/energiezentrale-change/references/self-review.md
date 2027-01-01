# Selbstprüfung und PR-Text

Einmal am Ende der Aufgabe und vor jedem weiteren Push, nicht vor jedem Commit.

## 1. Unabhängiger Prüfer (bei Codeänderungen)
Sub-Agent mit frischem Kontext starten. Er bekommt nur:
- Worktree, Zielbranch und Diff-Befehl (`git diff origin/main...HEAD`),
- den Auftrag: Fehler suchen, die diese Änderung einführt, auch in Aufrufern und Funktionen mit
  gemeinsamem Zustand (Konfiguration, gespeicherte Daten, Dienste, Panel); Fehlerpfade und
  Neustart einschließen; jeden Fehler durch einen fehlschlagenden Test oder Lauf belegen;
  nichts ändern oder pushen.

Belegte Fehler beheben, dann ein neuer Prüfer, bis eine Runde nichts findet. Nach drei Runden mit
neuen Fehlern den Nutzer fragen. Fehler, die auch `main` hat, nur melden.

## 2. Selbstprüfung des Diffs
- **Standards:** `AGENTS.md`, `CONTRIBUTING.md` und dieser Skill. Verstoß gegen eine Regel = `hard`,
  beheben und erneut prüfen. Geschmacks- und Umfangsfragen = `judgement`, im PR nennen.
- **Spec:** Issue oder Auftrag. Fehlendes, Halbes und nicht Beauftragtes zählt als offen.

## 3. PR-Text
Nach `.github/pull_request_template.md`, „AI-assisted“ angekreuzt. „I reviewed the complete diff
myself“ kreuzt nur der Mensch an. Bisheriges Verhalten, das sich ändert, steht unter
**Breaking:**. Am Ende:

```markdown
## Self-review

Reviewed: <git rev-parse HEAD>
Base: main
Standards: 0 hard, <m> judgement
Spec: <k> open (source: <#Issue | task | none>)
Bug review: <r> rounds, <f> fixed, <u> unproven

- <eine Zeile je offenem Punkt mit Grund>

Assisted-by: <Werkzeug> (<Modell-ID>)
```

Reihenfolge: committen, diesen Commit prüfen, pushen, PR-Text sofort ersetzen (`gh pr edit <nr> --body-file …`).
