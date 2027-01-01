# 🎬 MontaggioVacanze & Manifest Studio

Crea automaticamente il video MP4 delle vacanze da una cartella di foto e video, con musica, mappe animate,
luoghi in italiano, capitoli e un editor web locale per rifinire la selezione. Funziona su **Linux, macOS e
Windows** con Python 3.10+, senza dipendenze di sistema: FFmpeg arriva da `imageio-ffmpeg`, la grafica da Pillow.
Compatibile con **OpenCV 4.x e 5.x**.

| File | Ruolo |
|---|---|
| `montaggio_vacanze.py` | Motore CLI: scansione, metadati, geolocalizzazione, analisi AI, deduplicazione, rendering MP4 |
| `manifest_editor_web.py` | Web app locale (solo standard library) per progetti, selezione media ed editor foto stile Shotwell |
| `lingue/en.json` | Traduzione inglese dell'interfaccia web (l'italiano è nel codice); un file per ogni lingua in più |
| `setup_venv.sh` | Crea/aggiorna `.venv` e verifica tutte le dipendenze |
| `install_systemd_service.sh` | Facoltativo: installa la web app come servizio `systemd` sempre attivo |
| `tests/test_smoke.py` | Test automatici (pytest) di tutte le funzioni critiche |

## Avvio rapido

```bash
./setup_venv.sh                      # crea .venv, installa e verifica le dipendenze
source .venv/bin/activate            # Windows (Git Bash): source .venv/Scripts/activate

# 1) tutto in automatico
python montaggio_vacanze.py --media-dir ~/Foto/Sardegna --music-dir ~/Musica/Estate \
       -o ~/Video/sardegna.mp4 --title "Sardegna 2026"

# 2) analisi -> revisione nel browser -> render
python montaggio_vacanze.py --media-dir ~/Foto/Sardegna --music-dir ~/Musica/Estate \
       -o ~/Video/sardegna.mp4 --title "Sardegna 2026" --dry-run --export-manifest sardegna.json
python manifest_editor_web.py        # http://127.0.0.1:8090 (si apre da solo in sessione desktop)
python montaggio_vacanze.py --from-manifest sardegna.json --preview   # anteprima 720p veloce
python montaggio_vacanze.py --from-manifest sardegna.json --preview --preview-res 360   # anteprima 360p, ancora piu' rapida
python montaggio_vacanze.py --from-manifest sardegna.json             # render finale 1080p
python montaggio_vacanze.py --from-manifest sardegna.json --format 4k         # oppure 2k, youtube

# test
python -m pytest -q tests/
```

Servizio sempre attivo (Linux con systemd): `./install_systemd_service.sh` (servizio utente, nessun sudo) oppure
`./install_systemd_service.sh --system --host 0.0.0.0` per la rete locale. `--print` mostra l'unità senza installarla,
`--uninstall` la rimuove.

## Cosa fa `montaggio_vacanze.py`

1. **Scansione e metadati**: cartella media con le sottocartelle (`--no-recursive` per leggere solo la cartella; file nascosti
   ignorati) di foto `.jpg .jpeg .png .heic .heif .webp .bmp .tiff`, foto RAW `.cr2 .nef .arw .dng ...` solo con `--include-raw`
   (servono `rawpy` ed `exifread`, installati da setup_venv.sh; un RAW con accanto il JPEG dello stesso scatto viene saltato)
   e video `.mp4 .mov .m4v .avi .mkv .webm .3gp`. Foto: `DateTimeOriginal/Digitized/DateTime`, `OffsetTimeOriginal`, GPS
   (lat, lon, data/ora UTC convertita nel fuso delle coordinate con `timezonefinder` + `zoneinfo`; se l'orario EXIF manca
   o differisce più di 120 s vince il GPS, tranne quando EXIF meno `OffsetTimeOriginal` coincide con l'UTC del GPS: allora
   l'EXIF è l'ora locale reale e resta, così le foto scattate in mare non prendono il fuso nautico delle coordinate,
   v5.8.2; alla Ri-analisi gli orari già in cache vengono rivalutati). Video via `ffmpeg -i`, con priorità a `com.apple.quicktime.creationdate`
   rispetto a `creation_time`.
2. **Coerenza spazio-temporale**: gemelli foto/video (Live Photo) allineati se discordano più di 300 s. Il nome simile
   (IMG_1234.HEIC / IMG_1234.MOV) da solo non basta, perché telefoni e fotocamere diversi riusano gli stessi nomi: con
   `--name-match strict` (default) servono anche stessa cartella, stesso dispositivo (EXIF Make/Model o tag QuickTime/Android),
   GPS a meno di 1 km e, se entrambi gli orari sono affidabili, orari vicini. `loose` = vecchio comportamento, `off` = mai.
   I media senza GPS ereditano il luogo dal media più vicino nel tempo **dello stesso dispositivo** entro
   `--infer-location-min` (120 min) oppure di un altro dispositivo solo entro `--infer-location-other-min` (20 min, 0 = mai);
   se si è in viaggio tra due luoghi lontani non si indovina. I luoghi dedotti sono marcati `≈` (note e card della web app,
   `location_source = dedotto_tempo`). "Teletrasporti"
   A→B→A (oltre 30 km in meno di 8 h, oppure oltre 900 km/h) riancorati alla mediana del cluster GPS compatibile
   (`--no-fix-anomalies` per segnalarli soltanto).
3. **Luoghi in italiano** (`LocalItalianGeoDB`): al primo avvio scarica GeoNames `cities500` + `alternateNamesV2`, salva i
   nomi italiani in `geonames_it.sqlite` e indicizza con `cKDTree` su sfera 3D; Paesi tradotti con `babel`. Comune,
   quartiere (`district`: suburb > quarter > neighbourhood > frazione) e municipio/circoscrizione (`subdivision`) vengono dai
   confini amministrativi di OSM Nominatim (`accept-language=it,en`, `name:it` per i POI, zoom 18, 1 richiesta/s, cache
   permanente a celle di ~45 m). Dalla v5.9.1 i nomi sono sempre in caratteri latini: se OSM non ha il nome italiano
   usa quello inglese, che diventa il nome italiano GeoNames quando coincide (es. "Addis Ababa" → "Addis Abeba");
   i nomi in altri alfabeti (amarico, greco, cirillico…) vengono scartati e il comune ricade su GeoNames;
   dalla v5.9.3, se il nome non è italiano, si cerca la traduzione nell'oggetto città di OSM (`name:it`) e poi
   nell'etichetta italiana di Wikidata (anche per i POI senza `name:it`), con cache permanente; dalla v5.14.1 la prima richiesta
   è solo in italiano (in Italia il nome locale è già italiano: "Fortezza del Priamar", non "Priamar Fortress"),
   l'inglese si chiede solo per i nomi non latini, e anche i POI GeoNames passano da Wikidata (P1566); offline si usa GeoNames, dove i quartieri (PPLX) non vengono più scambiati per comuni.
   Se il dispositivo dichiara una precisione GPS scarsa (>100 m niente POI, >300 m niente quartiere) l'etichetta resta
   sul comune. POI turistici da Nominatim (solo se il punto cade nell'oggetto) o dai dump GeoNames per Paese;
   mari da Natural Earth (`In navigazione • Mar Tirreno`). `location_name` (etichetta sul video) è separato da
   `city_name` (tappe, mappe, capitoli). `--offline` disattiva tutte le richieste online.
4. **Analisi AI**: volti e sorrisi con YuNet (`cv2.FaceDetectorYN`, Haar solo se esiste in OpenCV 4), animali con
   MobileNetV2 ONNX, nitidezza (sul volto se presente) ed esposizione; punteggio di qualità.
5. **Deduplicazione** (`--keep-duplicates` per disattivarla): `_v1` batte l'originale, il video batte la foto della stessa
   scena (stesso prefisso o entro 15 s con dHash ≤ 13), tra le raffiche entro 120 s (dHash ≤ 9) resta la migliore.
6. **Foto**: raddrizzamento orizzonte 0.7°–7.5° con ritaglio senza bordi neri (`--no-straighten`); dalla v5.9.4 si
   basa su orizzonte, verticali e orizzontali insieme, compensa la prospettiva e nel dubbio non tocca la foto (per
   aggiornare un progetto esistente basta 🔄 Ri-analizza: la timeline e le correzioni fatte a mano restano). Editor non
   distruttivo dal manifest (`rotate_deg`, `straighten_deg`, `adj_auto`, `adj_shadows`, `adj_exposure`, `adj_contrast`,
   `adj_saturation`, `adj_temperature`, `adj_sharpness`, `adj_skin`), Ken Burns con easing e safe-frame sui volti; le foto orizzontali e quadrate
   (4:3, 3:2, 1:1) sono ritagliate a riempire il 16:9 centrando sui volti, le verticali restano intere su sfondo
   `--vertical-bg dark|blur|black` (senza bordo).
- Dettaglio dei luoghi nella fascia del video: `--place-detail localita|quartiere|citta|paese`
  (es. "Villa Ada • Parioli, Roma, Italia" → "Parioli, Roma, Italia" → "Roma, Italia" → "Italia"); nella web app
  e' il menu "📍 Luoghi" del progetto e vale per anteprime e render senza ri-analizzare. Le etichette scritte a mano restano invariate.
7. **Video**: decodifica diretta via pipe ffmpeg (niente stretch da SAR o rotazioni sbagliate), verticali sempre
   verticali con `--vertical-crop`, highlights automatici oltre `--max-video-dur` (default 10 s), audio originale con ducking.
   **Colori** (v5.19): i video HDR (HLG/Dolby Vision 8.4 e PQ) e Display P3 degli iPhone sono convertiti da soli nei colori
   normali (BT.709), prima uscivano slavati; Nikon W300 e Sony RX10 IV sono già BT.709 e tengono i loro colori. Vale per
   miniature, anteprime e render, anche nei progetti già fatti, senza ri-analizzare. **Definizione** (v5.19): ridimensionamento
   Lanczos e nitidezza `--video-sharpness no|leggera|normale|forte` (menu "🎞 Nitidezza video" del progetto), più forte quando
   il video viene ingrandito, per esempio da 1080p a 4K; render normali a crf 18 invece di 20 (file più grandi).
8. **Montaggio**: slide iniziale con sottotitolo dal periodo ("luglio - agosto 2026"), mappe animate tra tappe reali
   (`--map-min-items`, `--map-min-km`, `--no-map`), overlay luogo + data (stesso font), slide finale con km/tappe/foto/video,
   capitoli MP4 + `*_capitoli.txt` (`--no-chapters`).
9. **Musica**: silenzi iniziali/finali rimossi (`--no-trim-silence`), normalizzazione, crossfade 1.5 s, foto adattate a
   3–5 s per far coincidere video e musica (selezione stratificata per giorno/luogo se le foto sono troppe), beat-sync sui
   bassi (`--no-beat-sync`).
10. **Rendering**: un unico `VideoClip` con crossfade NumPy, encoder GPU reale (`h264_nvenc`, `h264_videotoolbox`,
    `h264_qsv`, `h264_amf`) con fallback `libx264` (`--cpu`, `--preset`), `--preview` 1280×720 a 15 fps,
    `--debug`, `--log-file [percorso]` con avanzamento ogni 10% ed ETA.

Tutte le opzioni: `python montaggio_vacanze.py --help`.

## Manifest Studio (web app)

`python manifest_editor_web.py [--host 127.0.0.1] [--port 8090] [--workdir CARTELLA] [--no-remember] [--no-browser]`

- **📂 Progetti** (v5.4): all'avvio la web app chiede quale progetto aprire. Si sceglie dall'elenco della cartella
  progetti, si cambia cartella (**📁 Cambia cartella…**, con le cartelle recenti) o si apre un `.json` da qualsiasi
  cartella (**📄 Apri un file .json…**). La cartella scelta viene ricordata ai riavvii in
  `~/.config/montaggio_vacanze_claude/studio.json`; `--workdir` (default `~/MontaggioVacanze-dati/progetti`) è solo la cartella iniziale (`--no-remember` per non
  ricordarla).
- **📦 Cartella dati separata dal codice** (v5.8): i progetti `.json`, i backup `.bak` e (di default) i video prodotti
  stanno in **`~/MontaggioVacanze-dati/progetti`**, non nella cartella del codice, che così resta pulita per git
  (c'è anche un `.gitignore`). Si cambia con `--workdir`, con la variabile `MONTAGGIO_DATA_DIR` (usa
  `$MONTAGGIO_DATA_DIR/progetti`) o dalla web app (📁 Cambia cartella…). La web app rifiuta la cartella del codice come
  cartella progetti; se all'avvio trova ancora progetti lì, la finestra **📂 Scegli il progetto** mostra un avviso con
  **Sposta qui**, che li sposta (con `.bak`, video, anteprime, log e capitoli accanto) e aggiorna l'output. Da riga di
  comando: `python manifest_editor_web.py --migra-progetti [--workdir DEST]`.
- **🗂 Radici media** (v5.8, per usare gli stessi progetti su più PC): nella finestra Scegli il progetto si danno dei
  nomi alle cartelle di foto, musica e video di **questo** PC (es. `FOTO` = `/media/walter/HD/Foto`; sull'altro PC
  `FOTO` = `/mnt/nas/Foto`). Il manifest salva in `portable` le cartelle media/MP3/output rispetto a queste radici, e
  ogni PC le traduce nei propri percorsi all'apertura; foto e video si ritrovano tramite `rel_path` dentro la cartella
  media. Senza radici basta scegliere con **Sfoglia…** dove sta la cartella media su questo PC: il badge
  «⚠ non trovata su questo PC» segnala il problema e dopo la scelta i file vengono ritrovati da soli. Le radici sono
  salvate in `studio.json` (chiave `media_roots`) o nella variabile `MONTAGGIO_MEDIA_ROOTS="FOTO=/x;MUSICA=/y"`.
- **🎬 Cartella dei video finali** (v5.11): nella finestra 🗂 Radici media si sceglie dove i nuovi progetti salvano il
  video su **questo** PC (chiave `output_dir` di `studio.json` o variabile `MONTAGGIO_OUTPUT_DIR`); se è vuota, il video va
  accanto al progetto. I progetti già creati tengono il loro output, salvo quando quella cartella non esiste su questo PC:
  allora si usa la cartella dei video, con lo stesso nome di file. Se la cartella dei video non è disponibile (disco o
  condivisione di rete non montati) anteprima e render si fermano con un errore, invece di crearla sul disco di sistema.
- **📁＋ Nuova cartella** (v5.8): nel selettore delle cartelle si può creare una cartella nuova dentro quella aperta.
- **Cartella media** (v5.6): nel browser, in Nuovo Progetto e nel pannello del progetto ci sono le caselle **Includi
  sottocartelle** e **Escludi RAW** (entrambe spuntate di default); il browser mostra quanti file ci sono nella cartella, nelle
  sottocartelle e quanti RAW, e quanti ne verranno letti. Se le cambi su un progetto esistente usa **📋 Aggiorna lista**.
- **📋 Aggiorna lista** (v5.14, accanto alla cartella media): da usare dopo aver rinominato, spostato, ruotato, aggiunto o
  tolto file fuori dal programma. I file rinominati vengono riconosciuti e tengono analisi e modifiche; quelli modificati
  (per esempio ruotati con ffmpeg) sono gli unici a essere riletti, tenendo selezione, note, luogo e orario anche se ffmpeg
  ha perso data e GPS; i nuovi vengono analizzati e messi al loro posto, quelli eliminati tolti. Selezione, durate, ordine e
  mappe del resto non cambiano. Se accanto a un video c'è una sua copia
  (`VID_1.mp4` e `VID_1_ruotato.mp4`), la copia entra in lista esclusa. Se manca più di metà dei file (disco non montato)
  la lista non viene toccata. Da riga di comando: `python montaggio_vacanze.py --refresh-manifest progetto.json`.
- **Rotazione dei video** (v5.14): aprendo un video, **↺ Ruota -90°** / **↻ Ruota +90°** lo girano nella miniatura, nelle
  anteprime e nel video finale (`rotate_deg` nel manifest); il file originale non viene toccato, quindi ffmpeg non serve più.
- **🙂 Ammorbidisci visi** (v5.16): cursore da 0 a 1 tra le regolazioni della foto (`adj_skin` nel manifest). Leviga rughe e pori
  di tutti i visi, lasciando nitidi occhi, bocca, capelli e sfondo; vale nell'anteprima e nel video finale, il file originale
  non cambia. I visi piccoli (sotto il 3% del lato lungo) non vengono toccati: se non ce n'è nessuno adatto, il pannello lo dice.
- **🔍 Nitidezza** (v5.18): cursore da 0 a 1 tra le regolazioni della foto (`adj_sharpness` nel manifest), a zero di partenza.
  Rafforza i dettagli senza toccare cielo e zone lisce e limitando gli aloni sui bordi; la pelle levigata con 🙂 Ammorbidisci
  visi resta morbida. Aiuta le foto un po' morbide o ritagliate, non recupera quelle mosse o fuori fuoco.
- **🔄 Ri-analizza** (v5.15) rilegge tutti i media e aggiorna i nomi dei luoghi **senza toccare il montaggio**: selezione, durate,
  ordine, mappe, note e correzioni restano. Nelle mappe cambia solo il nome della città, se è stato corretto; le etichette
  scritte a mano non cambiano mai, e senza rete restano i nomi già presenti. I file nuovi, rinominati o tolti sono trattati
  come in 📋 Aggiorna lista. Durante l'operazione la scheda del progetto è bloccata. Da riga di comando: `--reanalyze-manifest progetto.json`.
- **✨ Nuova timeline** (v5.15) propone da capo selezione, durate, ordine e mappe e le salva in un **nuovo progetto**:
  `viaggio.json` → `viaggio_V2.json`, poi `_V3`… (anche il video di uscita prende lo stesso numero). Il progetto di partenza
  non viene modificato. Si riportano titoli, musica, opzioni, filtro media, luoghi aggiunti e le correzioni ai singoli file (orari,
  località scritte a mano, rotazione, ritaglio, colori); non le scelte di montaggio (incluse/escluse, durate, mappe a mano).
  Da riga di comando: `--new-timeline progetto.json`.
- **＋ Nuovo Progetto** chiede la cartella del progetto e la cartella media (con analisi automatica). La cartella media di un progetto aperto si cambia con **Sfoglia…** accanto a 📁 Media.
- Browser delle cartelle del server per Media, MP3 e Output, con scorciatoie e conteggio media/mp3/mp4.
- Badge live sull'output (`✓ Nuovo file` / `⚠ Esiste già`), **▶ Apri MP4**, conferma prima di sovrascrivere
  (`Sovrascrivi` / `Usa _v2.mp4` / `Annulla`).
- Durata MP3 live e **⏱ Adatta foto MP3 (3-5s)**; salvataggio automatico con backup `.bak`.
- Griglia con barra `✓ NEL VIDEO` / `✕ ESCLUSA`, filtri con contatori, ricerca, azioni su tutte le schede mostrate, località e durata
  modificabili sul posto.
- Lightbox con editor stile Shotwell (rotazioni, Auto, Originale tenendo premuto, cursori con doppio clic per azzerare,
  Ripristina, ✂ Ritaglia con proporzioni libere/16:9/4:3/3:2/1:1/9:16) e anteprima calcolata dal server con lo stesso
  codice del render. Tastiera: ← → Spazio Esc. Su tablet: pulsante ✓ Nel video / ✕ Esclusa sopra la foto e scorrimento
  col dito per cambiare foto.
- **🕒 Data e ora** (v5.3): nel lightbox di foto e video si può scrivere l'orario giusto e scegliere **Solo questo file**
  oppure **Tutta la fotocamera** (sposta tutti i file di quel dispositivo della stessa differenza: utile quando
  l'orologio della fotocamera era sbagliato), oppure **⇠ Sposta prima / Sposta dopo ⇢** per cambiare posizione nella
  timeline. **Questa fotocamera, in un periodo…** (v5.17) sposta solo i file scattati da quella fotocamera in un giorno o in
  un intervallo, per esempio quando l'orologio non si era sincronizzato con il GPS o con il telefono. Il pulsante **🕒 Orari fotocamere** elenca i dispositivi e permette di scrivere la correzione (`+1h`,
  `-2h30m`, `+0:42`, `+1d`) per tutto il viaggio o, con **＋ Periodo**, per un giorno o da/a; **📷 Da una foto** calcola lo scarto dall'ora
  giusta di una foto e l'anteprima mostra gli orari prima e dopo accanto agli scatti delle altre fotocamere. Il periodo si
  riferisce all'orario originale e vale al posto della correzione di tutto il viaggio; se due periodi si sovrappongono
  vale il secondo; un orario impostato a mano vince sempre. La timeline si riordina subito; i file originali non vengono toccati (manifest:
  `time_offsets`, `time_ranges`, `timestamp_orig`, `timestamp_manual`) e le correzioni restano anche dopo **🔄 Ri-analizza**;
  per ricalcolare le mappe tra le tappe serve **✨ Nuova timeline**. Da riga di comando: `--time-offset "Canon EOS 200D=+1h"`.
- **⛔ Filtro media** (v5.7): sceglie quali media entrano nel video senza toccarli uno a uno. Si imposta il
  **periodo** (dal/al, ora facoltativa), si escludono **giorni** con un clic, **fasce orarie**, **fotocamere/telefoni**,
  **foto o video**, **sottocartelle** e, se serve, i media **senza data**; il riepilogo dice subito quanti restano. Con il
  filtro attivo la griglia, i contatori e la ricerca mostrano **solo i media che ci rientrano** (v5.20); gli altri restano nel
  progetto e si trovano nella vista «Fuori filtro», con la barra arancione **⛔ FUORI FILTRO** e il motivo; **+ Forza** ne mette una nel video comunque. Il filtro è salvato nel progetto (`media_filter`; per file
  `filter_override`), vale per anteprime e render, usa l'orario corretto 🕒 e si può cambiare o togliere quando si
  vuole. Dopo averlo cambiato: **⏱ Adatta foto MP3** ricalcola le durate, **✨ Nuova timeline** ripesca, in un nuovo progetto, le
  foto scartate per la durata della musica e rifà le mappe solo sui media rimasti. Da riga di comando: `--date-from
  2026-08-10 --date-to 2026-08-20T18:00 --exclude-day 2026-08-15`.
- **🗺＋ Mappe a scelta** (v5.5): il pulsante 🗺＋ su ogni scheda inserisce una mappa animata subito dopo
  quell'elemento (cioè tra quella foto e la successiva). Partenza e arrivo si propongono dai luoghi delle due foto
  (o dalla più vicina con GPS) e si cambiano nel pannello **🗺 Mappa** del lightbox, che mostra l'anteprima vera
  della clip. Stesso luogo in partenza e arrivo = mappa "siamo qui" con un segnaposto; con **➕ Un luogo che non è
  nelle foto** si aggiungono luoghi con nome e coordinate (copiate da Google Maps). Le mappe inserite a mano
  (`map_manual` nel manifest) restano al loro posto dopo **🔄 Ri-analizza**, sostituiscono una mappa automatica nello
  stesso punto e vengono rese anche con le mappe automatiche disattivate. Tutto offline (confini Natural Earth).
- **Formato e 🎬 RENDER** (v5.13): nella barra in alto, sempre visibile, un menu con il formato e un solo pulsante. 360p e 720p
  sono anteprime veloci (file `*_preview.mp4`), gli altri il video finale. Il formato finale resta salvato nel progetto
  (`output_format`; da riga di comando `--format`), la scelta di un'anteprima no.

  | Formato | Risoluzione | Quando usarlo |
  |---|---|---|
  | 360p, 720p | 640×360, 1280×720 | anteprime a 15 fps per controllare il montaggio |
  | 1080p (predefinito) | 1920×1080 | il più veloce, va bene ovunque |
  | 2K | 2560×1440 | monitor QHD |
  | 4K | 3840×2160 | TV 4K |
  | YouTube | 3840×2160 | file da caricare: impostazioni consigliate da YouTube |

  Il formato YouTube segue la [guida ufficiale](https://support.google.com/youtube/answer/1722171): H.264 High, GOP chiuso
  di mezzo secondo, 2 B-frame, colori BT.709, audio AAC 384 kbit/s a 48 kHz, faststart senza edit list, qualità più alta
  del 4K normale (CRF 17 invece di 20). Esce in 4K anche se foto e video sono Full HD, perché YouTube
  assegna ai caricamenti 4K un bitrate molto più alto. 2K, 4K e YouTube richiedono più tempo, memoria e spazio.
- Analisi, anteprime e render finale con barra di avanzamento, log, Annulla e player con download.

### Lingua dell'interfaccia

La web app segue la **lingua impostata nel browser** (header `Accept-Language`): italiano o inglese; con qualunque altra
lingua si apre in inglese. Per forzarne una basta aggiungere `?lang=it` o `?lang=en` all'indirizzo. Sono tradotti anche
note, motivi di esclusione ed errori; i progetti salvati restano identici in tutte le lingue. Restano in italiano il log
dell'elaborazione e i testi dentro il video.

Per aggiungere una lingua: copiare `lingue/en.json` in `lingue/<codice>.json` (es. `fr.json`) e tradurre i valori, senza
toccare chiavi e segnaposto `{0}`. Chi aggiunge un testo all'interfaccia lo scrive in italiano con `T("…")` (o
`` T`… ${valore}` ``) e lo mette nei cataloghi: `tests/test_user_language.py` segnala quelli mancanti.

## Cache e file scaricati

Tutto in `~/.cache/montaggio_vacanze_claude/` (cambiabile con la variabile `MONTAGGIO_CACHE_DIR`): `scan_cache_v5.sqlite`,
`geonames_it.sqlite`, `osm_poi_cache.sqlite`, GeoJSON Natural Earth, modelli ONNX in `models/`, miniature in
`web_thumbs_v3/`. Senza rete il programma funziona comunque: le etichette diventano coordinate, le mappe restano senza
sagome dei Paesi e l'analisi AI si limita a nitidezza ed esposizione.
