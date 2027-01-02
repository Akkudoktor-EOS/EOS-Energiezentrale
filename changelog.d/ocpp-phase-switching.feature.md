OCPP 1.6J, Phasenumschaltung: Kann die Wallbox über OCPP zwischen einer und drei Phasen umschalten, lässt sich das in der
Einrichtung mit **Phasenumschaltung nutzen** einschalten (Vorgabe aus; nur bei dreiphasigem Anschluss). PV-Laden beginnt dann
ab etwa 1,4 kW statt 4,1 kW. Gewechselt wird nur ohne Ladestrom, und der Wechsel gilt erst nach Messwerten je Phase als
bestätigt; bis dahin lädt das Fahrzeug einphasig mit höchstens 6 A. Bleibt die Bestätigung aus oder meldet die Wallbox, dass
sie nicht umschalten kann, erscheint ein Hinweis, und das Laden läuft ohne weiteren Wechsel weiter. Ohne die Einstellung
ändert sich nichts. Geprüft am Simulator und mit einer openWB mit angepasster Software. Siehe `docs/PLUGINS.md`.
