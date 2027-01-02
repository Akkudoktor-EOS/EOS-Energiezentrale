Passwörter aus Umgebungsvariablen (InfluxDB, Wallbox-Plugins NRGkick lokal und OCPP): Die Tokens von
Home Assistant (`SUPERVISOR_TOKEN`, `HASSIO_TOKEN`) werden nie gelesen, damit ihr Wert nicht an eine
eingetragene Adresse gehen kann, und neu eingetragene Variablennamen beginnen mit `EOS_`. Bereits
gespeicherte andere Namen gelten unverändert weiter; der Start vermerkt sie im Log, ohne Namen und Wert.
