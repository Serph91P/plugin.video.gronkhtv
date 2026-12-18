# gronkh.tv plugin for Kodi

`plugin.video.gronkhtv` ist ein Kodi-Addon fuer das GronkhTV-Archiv und die von GronkhTV beworbenen Twitch-Livestreams.

## Funktionen

- Aktuelle, meistgesehene und alle Archiv-Streams
- Suche, Spiele-Filter und Kapitel
- Let's Plays nach Folgen, Serien und Staffeln durchsuchen; öffentliche Playlists öffnen
- Favoriten, Wiedergabefortschritt und bestätigte Wiedergabe der nächsten Folge
- GronkhTV-Anmeldung mit optionaler Zwei-Faktor-Authentifizierung
- Kontositzung fuer API-Anfragen und geschuetzte HLS-Wiedergabe
- Twitch-Livestreams ueber `plugin.video.twitch`

## Konto einrichten

1. Im Addon den Ordner **Konto** oeffnen.
2. **Bei GronkhTV anmelden** waehlen.
3. Login oder E-Mail-Adresse und Passwort eingeben.
4. Falls GronkhTV danach fragt, den Zwei-Faktor-Code eingeben.

Das Passwort wird nicht gespeichert. Das Addon speichert nur die von GronkhTV gesetzten Sitzungscookies im Kodi-Profil und setzt die Datei auf restriktive Zugriffsrechte. Ueber **Von GronkhTV abmelden** wird die lokale Sitzung entfernt.

Die Option **Kontositzung fuer Archiv-Wiedergabe verwenden** uebergibt die Sitzung auch an InputStream Adaptive. Ist keine gueltige Kontositzung vorhanden, bleiben oeffentlich erreichbare Archiv-Inhalte nutzbar.

## Let's Plays und Playlists

Öffne **Let's Plays** im Hauptmenü. Dort kannst du Videos durchsuchen, nach Aufrufen sortieren, nach einem Titel suchen oder über **Nach Tags**, **Nach Serien** und **Nach Spielen** einsteigen. Die Spiele werden den Serien zugeordnet, unabhängig von den Kapiteln im **Streamarchiv**. Bei einem Tagfilter kann eine Seite leer sein; über **Nächste Seite** geht es weiter, solange der Server weitere Ergebnisse meldet.

**Neu hochgeladen** zeigt eine begrenzte Auswahl aus den ersten fünf Suchseiten, gruppiert nach Serie oder eindeutig zugeordneter öffentlicher Playlist. Das angezeigte Datum ist der Videoupload in UTC, nicht die Veröffentlichung oder der Zeitpunkt der Aufnahme in eine Playlist.

**Playlists** zeigt öffentliche Listen. Listen ohne Staffeln öffnen direkt ihre Videos. Je nach Liste führt das Kontextmenü **Zur Staffel**, **Zur Serie** oder **Zur Playlist**. Nach dem natürlichen Ende wird die nächste Folge mit Titel angeboten, wenn sie sich eindeutig aus der Liste oder aus der offiziellen Staffel des Videos bestimmen lässt. Die Wiedergabe startet erst nach Bestätigung.

Für Details und Wiedergabe von Let's Plays verwende deine bestehende GronkhTV-Anmeldung; zur Wiedergabe müssen Kontowiedergabe und InputStream Adaptive verfügbar sein. Folgen werden über ihre Video-ID geöffnet. Stream-Aufzeichnungen in Playlists verwenden weiterhin die Archiv-Wiedergabe.

## Live-Streams

Der Ordner **Live** zeigt die aktuell von GronkhTV beworbenen Twitch-Kanaele. Die Wiedergabe erfolgt ueber das offizielle Kodi-Addon `plugin.video.twitch`. Twitch-Anmeldung, Abonnements, Turbo, Qualitaetseinstellungen und andere Twitch-Kontovorteile werden deshalb im Twitch-Addon verwaltet.

## Abhaengigkeiten

- Kodi 21 Omega oder neuer
- InputStream Helper
- Twitch Kodi-Addon ab Version 3.0.2

Die Abhaengigkeiten werden ueber `addon.xml` deklariert und von Kodi installiert.

## Entwicklung

```bash
python -m pytest -q
kodi-addon-checker plugin.video.gronkhtv --branch=omega
```

Repository: https://github.com/Serph91P/plugin.video.gronkhtv

_Diese Website und das Addon gehoeren nicht zu GronkhTV und stehen in keiner Beziehung zu GronkhTV._

_Kodi ist eine registrierte Marke der XBMC Foundation. Dieses Addon steht in keiner Beziehung zu Kodi, Team Kodi oder der XBMC Foundation._
