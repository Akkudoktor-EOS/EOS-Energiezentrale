Netzmonitor: Die Minutensuche nimmt die Adresse des Shelly Pro 3EM jetzt aus dem Geräteregister von
Home Assistant und liest nicht mehr die Daten der Shelly-Integration. Ein Name auf `.local` wird
direkt verwendet. Verlangt der Zähler ein Passwort, bietet der Netzmonitor die Minutensuche erst
nach einem Versuch nicht mehr an, bis die Integration neu geladen wird.
