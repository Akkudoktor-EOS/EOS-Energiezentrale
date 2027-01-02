OCPP 1.6J, Ladestart: Startet die Wallbox den Ladevorgang erst nach mehr als 8 Sekunden (z. B. openWB, die Befehle in ihrem
10-Sekunden-Takt verarbeitet), meldet die Energiezentrale nicht mehr fälschlich `ocpp_start_unconfirmed` und setzt den Strom
nicht mehr auf 0 A zurück. Sie prüft den Start jetzt in den folgenden Zyklen und meldet ihn erst nach 30 Sekunden als Fehler.
Das Warten hält die übrige Regelung, etwa des Speichers, nicht mehr auf.
