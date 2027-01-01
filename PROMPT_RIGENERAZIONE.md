# Prompt: rigenerare da zero "MontaggioVacanze & Manifest Studio"

> Copia tutto il testo sotto la riga in un nuovo agente AI di programmazione. È autosufficiente: non serve
> avere il codice originale. Versione di riferimento dell'app: **5.7.0**, formato manifest **5**.

---

## 0. Ruolo e regole di lavoro

Sei uno sviluppatore Python senior. Devi scrivere da zero un'applicazione completa e funzionante,
**MontaggioVacanze & Manifest Studio**, che crea automaticamente il video MP4 delle vacanze da una cartella di foto e
video, con musica, mappe animate, luoghi in italiano e capitoli, più una web app locale per rivedere la selezione
prima del render.

Regole:
- Interfaccia, messaggi, log, commenti e documentazione **in italiano**.
- Python **3.10+**, multipiattaforma (Linux, macOS, Windows). Nessuna dipendenza di sistema: FFmpeg arriva dal
  pacchetto `imageio-ffmpeg`, la grafica da Pillow. Compatibile con **OpenCV 4.x e 5.x** (in OpenCV 5
  `cv2.CascadeClassifier` può non esistere: il codice non deve mai dipendere da Haar).
- Il programma deve funzionare **anche senza rete**: ogni download o richiesta online è facoltativo e degrada
  con eleganza (etichette = coordinate, mappe senza sagome dei Paesi, AI limitata a nitidezza/esposizione).
- Consegna esattamente questi file, nella stessa cartella:

| File | Ruolo |
|---|---|
| `montaggio_vacanze.py` | Motore CLI: scansione, metadati, geolocalizzazione, analisi AI, deduplicazione, rendering MP4 |
| `manifest_editor_web.py` | Web app locale (solo standard library + le librerie del motore) per progetti, selezione media ed editor foto |
| `setup_venv.sh` | Crea/aggiorna `.venv` accanto allo script e verifica tutte le dipendenze |
| `install_systemd_service.sh` | Installa la web app come servizio systemd sempre attivo |
| `tests/test_smoke.py` | Test pytest offline di tutte le funzioni critiche |
| `README.md` | Documentazione in italiano |

Lavora per passi: prima il motore e i suoi test, poi la web app, poi gli script, infine il README. Esegui i test
dopo ogni blocco e non dichiarare finito finché `python -m pytest -q tests/` non passa tutto.

## 1. Contesto di installazione (importante)

- Macchina di destinazione: un mini PC Linux con systemd, cartella `/home/walter/scripts/VideoVacanzeClaude`.
- La web app nuova ascolta di default sulla **porta 8092**.
- Sulla stessa macchina esiste già una **vecchia app, "MontaVideo-Gemini", come servizio systemd separato sulla
  porta 8088**. Non va toccata: niente stesso nome di servizio, niente stessa porta, niente file in comune.
  Il nuovo servizio si chiama di default `manifest-studio.service`.

## 2. Dipendenze (`setup_venv.sh`)

Pacchetti pip: `moviepy>=2.0.0`, `opencv-python-headless`, `pillow`, `pillow-heif`, `numpy`, `scipy`,
`timezonefinder`, `babel`, `imageio`, `imageio-ffmpeg`, più `pytest` (salvo `--no-tests`).

Lo script (`set -euo pipefail`):
- opzioni `--upgrade`, `--python PERCORSO`, `--with-tests` (default), `--no-tests`, `-h`; variabile `VENV_DIR`;
- cerca un interprete ≥ 3.10 tra `$PYTHON`, python3.13…python3.10, python3, python, py;
- crea `.venv` se manca (messaggio utile se manca `python3-venv`), trova il python del venv sia in `bin/` sia in
  `Scripts/` (Windows Git Bash);
- aggiorna pip/setuptools/wheel e installa i pacchetti;
- **verifica reale**: importa ogni modulo e ne stampa la versione, esegue `ffmpeg -version` dal binario di
  `imageio_ffmpeg.get_ffmpeg_exe()`, stampa la major di OpenCV e se esistono `FaceDetectorYN` e
  `CascadeClassifier`, importa `from moviepy import VideoClip, AudioArrayClip, CompositeAudioClip` (API MoviePy 2.x);
- rimette `chmod +x` sugli script (le cartelle di rete possono perdere il bit eseguibile);
- stampa i comandi rapidi.

## 3. Cache

Tutto sotto `~/.cache/montaggio_vacanze_geodb/`, sovrascrivibile con la variabile d'ambiente
`MONTAGGIO_CACHE_DIR` (i test la usano per una cache isolata): `scan_cache_v5.sqlite` (cache della scansione per
percorso+dimensione+mtime), `geonames_it.sqlite`, `osm_poi_cache.sqlite`, GeoJSON Natural Earth, modelli ONNX in
`models/`, miniature della web app in `web_thumbs_v3/`.

## 4. Il motore `montaggio_vacanze.py`

Costanti: `APP_NAME="MontaggioVacanze"`, `APP_VERSION="5.7.0"`, `MANIFEST_VERSION=5`, transizione 0.8 s,
slide titolo/fine 4 s, mappa 4 s, crossfade musica 1.5 s, audio 44100 Hz. Imposta
`OPENCV_LOG_LEVEL=ERROR` prima di importare cv2. Registra `pillow_heif` se presente.

### 4.1 Scansione e metadati
- `scan_media_dir(media_dir, recursive=True, include_raw=False)`: `rglob` (o solo la cartella con `--no-recursive`),
  file e cartelle nascosti ignorati. Foto RAW (`RAW_EXTS`: .dng .cr2 .cr3 .nef .arw .orf .rw2 .raf .pef ...) solo con
  `--include-raw` e se `rawpy` c'e'; un RAW con JPEG/HEIC dello stesso nome nella stessa cartella e' sempre saltato.
  RAW: pixel con `load_raw_rgb` (anteprima JPEG incorporata se >= 1600 px o >= max_side, ruotata con `sizes.flip`
  3/5/6 se non ha orientamento EXIF; altrimenti `postprocess(use_camera_wb=True, half_size se basta)`), metadati con
  `exifread` + dimensioni da rawpy. `rawpy`/`exifread` sono opzionali (setup_venv.sh li installa senza fallire).
  Opzioni manifest `recursive` (default true) e `include_raw` (default false).
  Foto: `.jpg .jpeg .png .heic .heif .webp .bmp .tiff .tif`. Video: `.mp4 .mov .m4v .avi .mkv .webm .3gp`. Audio: `.mp3`.
- Foto (EXIF via Pillow): `DateTimeOriginal` > `DateTimeDigitized` > `DateTime`, `OffsetTimeOriginal`, GPS (lat, lon,
  data/ora GPS in UTC, `GPSHPositioningError` come precisione orizzontale), Make/Model → campo `device`
  ("Apple" + "iPhone 13" → "Apple iPhone 13", senza ripetere la marca).
- L'ora UTC del GPS va convertita nel fuso delle coordinate con `timezonefinder` + `zoneinfo`. Se l'orario EXIF manca
  o differisce di più di 120 s dall'orario GPS convertito, **vince il GPS**. Ultimo ripiego: mtime del file.
- Ogni media registra `timestamp_source`: `exif`, `gps`, `quicktime_creationdate`, `creation_time`, `file_mtime`,
  `twin`, `reanchored`. Sono considerate affidabili solo `exif`, `gps`, `quicktime_creationdate`.
- Video: parsing dell'output di `ffmpeg -i` (durata, risoluzione, rotazione, SAR, audio presente, tag). Priorità a
  `com.apple.quicktime.creationdate` (ha il fuso) rispetto a `creation_time` (UTC). GPS da `location`/ISO 6709.
  Dispositivo dai tag QuickTime (`com.apple.quicktime.make/model`) o Android (`com.android.manufacturer/model`).
- Nessuna dipendenza da exiftool o ffprobe di sistema.

### 4.2 Coerenza spazio-temporale e abbinamento foto/video (funzione chiave)
Prefisso comune dei file: lo stem in minuscolo senza suffissi `_v2`, `-edited`, `_edit`, `_modificata`, `(1)`, `~2`.

`name_twin_match(a, b, mode="strict", tol_s=300) -> (bool, motivo)` decide se due media con lo stesso prefisso sono
**davvero** lo stesso scatto. Motivo: telefoni e fotocamere diversi riusano gli stessi nomi (IMG_1234), quindi il nome
da solo non basta. Opzione CLI `--name-match strict|loose|off` (default `strict`):
- `off`: mai gemelli per nome;
- `loose`: basta lo stesso prefisso (vecchio comportamento);
- `strict`: servono **stessa cartella relativa**, **dispositivo compatibile** (se entrambi noti devono coincidere,
  confronto normalizzato solo alfanumerico; se uno è sconosciuto si accetta), **GPS a meno di 1 km** se entrambi
  hanno GPS, **orari entro `tol_s`** se entrambi gli orari sono affidabili, e se il dispositivo è sconosciuto
  orari entro 26 h. Restituisci sempre un motivo leggibile in italiano ("cartelle diverse", "dispositivi diversi",
  "posizioni GPS lontane", "orari affidabili ma distanti"...).

`validate_and_fix_spatiotemporal_coherency(entries, fix=True, twin_tol_s=300, jump_km=30, pingpong_h=8,
max_kmh=900, name_match="strict")`:
1. **Gemelli foto/video (Live Photo)**: per ogni video con foto gemella valida, se l'orario differisce più di 300 s il
   video prende l'orario della foto (preferendo stesso dispositivo e orario GPS), `timestamp_source="twin"`; se il
   video non ha GPS eredita lat/lon/precisione con `location_source="gemello"`. Aggiungi una nota leggibile.
2. **"Teletrasporti"**: sui media con GPS ordinati per tempo, un elemento B tra A e C è anomalo se A→B→A (A-B e B-C
   oltre 30 km, A-C sotto 30 km, intervallo sotto 8 h) oppure se entrambe le tratte implicano oltre 900 km/h. Con
   `fix` l'orario di B viene riancorato alla **mediana** degli orari del cluster GPS compatibile (entro 30 km),
   `timestamp_source="reanchored"`, nota "Orario corretto (teletrasporto/ping-pong): gg/mm hh:mm → gg/mm hh:mm".
   Con `--no-fix-anomalies` solo nota "⚠ Possibile ..." e warning nel log. Senza cluster compatibile non si cambia nulla.
3. Gli elementi con `timestamp_manual` (orario impostato dall'utente) non vengono mai toccati da 1 e 2.

**Orari corretti dall'analisi (gemelli e teletrasporti, v5.14)**: `align_dt` sposta anche `timestamp_orig`, altrimenti ogni
ricalcolo da `timestamp_orig` (render, web app) rimetterebbe l'orario sbagliato; `keep_aligned_times` sistema i manifest vecchi in lettura.

**Correzioni d'orario dell'utente (fotocamera con orologio sbagliato), non distruttive.** `timestamp_orig` conserva
l'orario dei metadati; `timestamp = timestamp_manual` se presente, altrimenti `timestamp_orig + time_offsets[device]`
(chiave = `device` o "Dispositivo sconosciuto"). `parse_time_offset` accetta secondi, `+1h`, `-2h30m`, `+0:42`
(ore:minuti[:secondi]), `+1d`. `apply_time_corrections(entries, offsets)` è idempotente; in ri-analisi
`load_time_corrections(manifest)` rilegge `time_offsets` e i `timestamp_manual` (per `path`) e li applica **prima** di
coerenza, geolocalizzazione, ordinamento e mappe; `--time-offset "DISPOSITIVO=OFFSET"` (ripetibile) li sovrascrive.
Con `--from-manifest`, se le correzioni cambiano qualcosa, `sort_timeline` riordina per orario tenendo ogni mappa
subito prima dell'elemento che la seguiva.

**Correzioni per periodo** (`time_ranges`: lista di `{device, from, to, offset}`): valgono solo per i file di quella fotocamera con
`timestamp_orig` nel periodo (mai l'orario corretto, così il periodo non cambia dopo la correzione). Limiti come nel filtro media:
giorno intero o minuto incluso. Precedenza: `timestamp_manual`, poi l'ultimo periodo che contiene il file, poi `time_offsets`; il
periodo sostituisce `time_offsets`, non si somma, e `offset` 0 è valido. Un video gemello prende anche il `timestamp_orig` della foto
(stessa fotocamera) e `settle_aligned_times` sistema gli altri orari allineati, che ricalcolati devono restare uguali.
Valgono in ri-analisi, aggiornamento della lista, nuova timeline e render.

### 4.3 Geolocalizzazione in italiano (`LocalItalianGeoDB`)
- Al primo avvio scarica GeoNames `cities500.zip` + `alternateNamesV2.zip`, tiene solo i nomi italiani (lingua `it`,
  preferendo quelli preferiti/brevi), salva in `geonames_it.sqlite` e indicizza le città con `scipy.spatial.cKDTree`
  su coordinate 3D della sfera unitaria (conversione km↔corda). Paesi tradotti in italiano con `babel`.
- Le località GeoNames con feature code `PPLX, PPLH, PPLQ, PPLW, PPLCH` (sezioni/quartieri, storici, abbandonati)
  **non** devono mai diventare il comune; i PPLX servono come quartiere di ripiego offline (entro 1.2 km).
- **Online**, comune/quartiere/municipio vengono dai confini amministrativi di OSM Nominatim `/reverse`
  (`format=jsonv2`, `zoom=18`, `namedetails=1`, `accept-language=it,en`), al massimo **1 richiesta al secondo**, User-Agent
  dedicato, cache SQLite **permanente** a celle di circa 45 m (0.0004°), disattivazione automatica dopo errori ripetuti.
- (v5.9.1) Etichette **solo in caratteri latini** (`_is_latin` via `unicodedata`): i campi indirizzo non latini vengono
  scartati, il POI prova `name:it` > name > `name:en` > `int_name` > `name:latin`; se il comune OSM coincide con il nome
  internazionale GeoNames (`places.name`) entro 30 km si usa `name_it` ("Addis Ababa" → "Addis Abeba"); le risposte
  in cache con nomi non latini vengono richieste di nuovo (offline: campi non latini svuotati, ripiego su GeoNames).
- (v5.9.3) `italian_city_name(name, cc, lat, lon, gn_city)`: fuori dall'Italia, se il comune non e' gia' il `name_it`
  GeoNames, reverse Nominatim zoom 10 poi 13 (`extratags=1`): l'oggetto con lo stesso nome (confronto senza accenti,
  `_fold_name`) da' `name:it`, altrimenti l'etichetta `it` di Wikidata (`wbgetentities`, tag `wikidata`). I POI senza
  `name:it` portano `poi_wd` e usano l'etichetta Wikidata. Tabella cache `it_names (k, name, ts)`, anche negativi.
- (v5.14.1) Reverse zoom 18 prima con `accept-language=it` (fallback di Nominatim = nome locale, italiano in Italia);
  `it,en` solo se indirizzo o nome non sono latini (`_raw_has_non_latin`). POI: `name:it` > `name` locale > name
  localizzato > `name:en` > `int_name` > `name:latin`. Le voci `osm_rev` con POI e senza `"v": 2` (`OSM_REV_VERSION`)
  vengono richieste di nuovo. I POI GeoNames (nomi spesso inglesi) cercano su Wikidata l'elemento con
  `haswbstatement:P1566=<id>` e ne usano l'etichetta `it` (cache `it_names`, chiave `gnwd:<id>`).
- `parse_nominatim_reverse(data, lat, lon)` restituisce `{poi, district, subdivision, city, country, cc}`:
  comune = city > town > village > municipality; quartiere = suburb > quarter > neighbourhood > hamlet (frazione) >
  city_block; municipio/circoscrizione = city_district > borough, e un suburb che si chiama "Municipio …",
  "Circoscrizione …", "Quartiere IV", "Zona 3", arrondissement, Bezirk ecc. va spostato in `subdivision`.
  Quartiere uguale al comune → vuoto. Fuori dai centri abitati la frazione fa da comune; ultimo ripiego la county.
  POI solo se la categoria è turistica (tourism, natural, historic, leisure o tipi turistici noti), usando
  `name:it` se presente, e solo se il punto cade nel bounding box dell'oggetto (margine ~150 m).
- **Precisione GPS** dichiarata dal dispositivo: oltre 100 m niente POI, oltre 300 m niente quartiere (l'etichetta
  resta sul comune).
- POI di ripiego dai dump GeoNames per Paese (entro 600 m, feature code turistici). Mari dai poligoni Natural Earth
  `ne_10m_geography_marine_polys` (mirror raw.githubusercontent e jsDelivr), nomi tradotti in italiano: se la città
  più vicina è oltre 12 km e il punto è in mare → `"In navigazione • Mar Tirreno"`.
- `lookup(lat, lon, accuracy_m)` restituisce `{location_name, city_name, country, district, subdivision}` con
  `location_name = "[POI • ][Quartiere, ]Comune, Paese"`. **`location_name` (etichetta sul video) è separato da
  `city_name`** (usato per tappe, mappe e capitoli). Senza nessun dato: coordinate "41.902°N, 12.496°E".
- `--offline` disattiva tutte le richieste online (si usa solo il DB locale se c'è già).

`geolocate_entries(entries, geo, infer_same_min=120, infer_other_min=20)`: cache per (lat, lon arrotondati a 4
decimali, fascia di precisione); non sovrascrive `location_name` se l'utente l'ha modificato (`user_edits`);
`location_source="gps"` (o resta `"gemello"`).

**Media senza GPS** (`infer_location_from_time`): ereditano il luogo dal media con GPS più vicino nel tempo,
con priorità:
1. stesso dispositivo (se il dispositivo è sconosciuto, stessa cartella) entro `--infer-location-min` (120 min);
2. qualunque altra sorgente solo entro `--infer-location-other-min` (20 min; 0 = mai), perché gli orologi di telefoni
   diversi possono essere sfasati e le persone del gruppo possono essere altrove.
Se i due candidati prima/dopo distano oltre 3 km tra loro (in viaggio tra due luoghi), si deduce solo se uno è molto
più vicino nel tempo (gap minore ≤ 25% del maggiore oppure ≤ 5 min); altrimenti **non si indovina** e
`location_source=""`. I luoghi dedotti hanno `location_source="dedotto_tempo"` e la nota
"≈ Luogo dedotto da IMG_xxx.jpg (stessa sorgente|stessa cartella|altra sorgente, N min)"; la web app li mostra con `≈`.

### 4.4 Analisi AI e qualità
- Volti e sorrisi con YuNet (`cv2.FaceDetectorYN`, modello ONNX scaricato in `models/`); Haar solo se
  `CascadeClassifier` esiste (OpenCV 4). Sorriso stimato in modo leggero (es. dai landmark della bocca).
- Animali con MobileNetV2 ONNX (classi ImageNet degli animali) via `cv2.dnn`. Senza modello: probabilità 0, nessun errore.
- Nitidezza (varianza del Laplaciano, calcolata sul volto se presente) ed esposizione.
- `quality_score` combinato (nitidezza, esposizione, volti, sorriso, animali, bonus per le versioni `_v1`).
- `dhash` esadecimale per i confronti di somiglianza.

### 4.5 Deduplicazione (`--keep-duplicates` la disattiva)
1. Originale + `*_v1` → resta la `_v1` (in `strict` solo nella stessa cartella e con dispositivo compatibile).
2. Foto e video della stessa scena → **vince il video** (gemello valido secondo `name_twin_match` con tolleranza 120 s,
   oppure entro 15 s con distanza dHash ≤ 13). Foto dello stesso nome ma di altre sorgenti **non** vanno escluse.
3. Raffiche entro 120 s con dHash ≤ 9 → resta quella con qualità migliore.
Gli esclusi hanno `include=False` e `ai_note` con il motivo ("Esclusa: stessa scena del video ...").

### 4.6 Foto
- Raddrizzamento automatico dell'orizzonte tra 0.7° e 7.5° con **ritaglio di sicurezza senza bordi neri**
  (`--no-straighten` per disattivare). (v5.9.4) Segmenti LSD su immagine a 640 px (ripiego Canny + HoughLinesP,
  compatibile con le diverse forme dell'output di OpenCV 4/5) e tre indizi: linea d'orizzonte lunga ≥ 60% della
  larghezza con cielo liscio sopra; verticali; orizzontali. Verticali e orizzontali sono adattate con
  `angolo = inclinazione + prospettiva × posizione`, così la convergenza dei palazzi non passa per inclinazione.
  Si corregge solo con orizzonte affidabile, con almeno 6 verticali coerenti o con due indizi concordi entro 1°; se
  orizzonte e verticali si contraddicono, o c'è solo una linea isolata (battigia, tetto, strada), la foto non si tocca.
  Le analisi in cache senza `tilt_algo` = `TILT_ALGO_VERSION` ricalcolano solo l'inclinazione.
- Editor non distruttivo letto dal manifest: `rotate_deg` (0/90/180/270), `straighten_deg` (±15),
  `adj_auto` (None/True/False), `adj_shadows` (−0.5…1), `adj_exposure`, `adj_contrast`, `adj_saturation`,
  `adj_temperature` (−1…1), `adj_sharpness` e `adj_skin` (0…1). Auto = livelli automatici morbidi + CLAHE leggero. Le ombre schiariscono i toni scuri
  senza toccare le alte luci. Le coordinate del volto vanno trasformate coerentemente con rotazione e ritaglio.
  La stessa funzione (`apply_photo_edits_and_enhance`) serve sia al render sia all'anteprima della web app.
- Ken Burns con easing sinusoidale e safe-frame che tiene il volto in quadro.
- Foto orizzontali e quadrate (4:3, 3:2, 1:1) ritagliate a riempire il 16:9 (taglio centrato sui volti, teste sempre dentro); solo le verticali restano intere su sfondo `--vertical-bg dark|blur|black` (default blur), senza bordino bianco (nemmeno sui video verticali).

### 4.7 Video
- Decodifica diretta via pipe ffmpeg in RGB (`rawvideo`), con filtro SAR (`scale='trunc(iw*sar/2)*2':ih,setsar=1`) e
  rotazione automatica: niente stretch né rotazioni sbagliate. Pool di lettori riutilizzabili.
- Video verticali restano verticali, con crop sopra/sotto `--vertical-crop` (default 0.12).
- (v5.19) **Colore dei video**: `video_color()` legge matrice, primarie e transfer dalla riga dello stream; HLG, PQ e Display P3
  passano in BT.709 con una tabella 3D (`convert_to_bt709` → `.cube` in cache → filtro `lut3d`): bianco HDR 340 nit (con 203 il cielo degli iPhone usciva quasi bianco), alte luci
  compresse fino a 1000 nit, colori fuori gamma desaturati senza cambiare tinta. HD senza indicazioni = BT.709 (non BT.601).
  Stessi filtri (`video_convert_filters`) per render, fotogramma di analisi e miniature.
- (v5.19) **Definizione**: Lanczos, poi `unsharp` sulla sola luminanza con intensità legata all'ingrandimento
  (`video_sharpen_amount`), livello `--video-sharpness no|leggera|normale|forte` (manifest `video_sharpness`). libx264 crf 18.
- Oltre `--max-video-dur` (default 10 s; 0 = intero) si cerca automaticamente il momento migliore (movimento,
  nitidezza, volti) salvo `--no-highlights`; `video_start`/`video_end` nel manifest.
- Audio originale del video mixato con **ducking** della musica (`--duck-level` 0.3, `--video-audio-volume`,
  `--no-video-audio`).
- (v5.14) `rotate_deg` vale anche per i video: `transpose`/`hflip,vflip` dopo il filtro SAR (`ROTATE_FILTERS`), con
  dimensioni, orientamento e volto ruotati prima di calcolare crop e layout.

### 4.8 Montaggio
- Slide iniziale con titolo e sottotitolo automatico dal periodo ("luglio 2026", "luglio - agosto 2026",
  "dicembre 2025 - gennaio 2026", mesi in italiano).
- Tappe = città con almeno `--map-min-items` media (3); mappa animata tra tappe consecutive distanti almeno
  `--map-min-km` (30 km), con sagome dei Paesi Natural Earth se disponibili, linea animata, segnaposto, nomi e km
  (`--no-map` per disattivare). Le mappe sono elementi `kind="map"` del manifest.
- Overlay su ogni media: luogo (con icona pin) + data in italiano. (v5.9.2) Luogo e data/ora hanno lo **stesso font**
  (regolare, non grassetto), corpo, colore e linea di base; il luogo si rimpicciolisce solo se non ci sta in larghezza.
- Slide finale con km percorsi, numero di tappe, foto e video.
- Capitoli MP4 (FFMETADATA1) a ogni cambio di città + file `*_capitoli.txt` (`--no-chapters`).

### 4.9 Musica
- MP3 da una cartella (o un singolo file), ordinati per nome; decodifica con ffmpeg.
- Rimozione dei silenzi iniziali/finali (`--no-trim-silence`), normalizzazione RMS (−16 dB, picco ≤ 0.97),
  crossfade di 1.5 s tra brani.
- Budget di durata: le foto durano tra `--min-photo-dur` (3) e `--max-photo-dur` (5) s per far coincidere video e
  musica; se le foto sono troppe si fa una **selezione stratificata per giorno/luogo** (escludendo le peggiori).
- Beat-sync sui bassi: rilevamento dei colpi di grancassa e spostamento dei tagli sul beat entro 0.35 s
  (`--no-beat-sync`).

### 4.10 Rendering
- Un unico `VideoClip` MoviePy 2.x il cui `frame_function` compone i segmenti (slide, foto, video, mappe) con
  crossfade in NumPy; i frame RGB vanno a ffmpeg via pipe (yuv420p, `+faststart`, capitoli, audio WAV mixato codificato AAC 192k).
- Encoder GPU reale verificato con un piccolo encode di prova: `h264_nvenc`, `h264_qsv`, `h264_amf` (Linux/Windows),
  `h264_videotoolbox` (macOS), con fallback `libx264` (`--cpu`, `--preset`, CRF 20; 26 in anteprima).
- `--format 1080p|2k|4k|youtube` (manifest `output_format`): 1920×1080, 2560×1440, 3840×2160; `youtube` = 3840×2160 con le
  impostazioni di https://support.google.com/youtube/answer/1722171 (CRF 17, GOP chiuso fps/2, 2 B-frame, AAC 384k 48 kHz,
  niente edit list). Vince su `--resolution`; un `--resolution` esplicito da CLI vince sul formato salvato nel manifest.
- Tutti gli MP4 sono convertiti e marcati BT.709 a gamma limitata. Misure fisse in pixel (mappe, ombre) scalate con
  l'altezza sopra 1080 (`px_scale`), cache dei fotogrammi ridotte in proporzione (`cache_slots`).
- `--resolution 1920x1080`, `--fps 30`. `--preview` = 1280×720 a 15 fps ultrafast; `--preview-res 360|720`
  (360 = 640×360, ancora più rapida).
- Avanzamento: classe `ProgressLogger` che stampa ogni 10% con ETA; se la variabile `MV_PROGRESS_FINE=1` stampa
  righe più fitte nel formato esatto `[PROGRESS] <fase> <pct>% ETA <h:mm:ss>`. A fine render stampa
  `[OUTPUT] <percorso mp4>`. La web app interpreta queste due righe.
- `--debug`, `--log-file [PERCORSO]` (senza valore: file accanto all'output).

### 4.11 CLI completa
```
--media-dir DIR            --music-dir DIR|FILE      -o/--output vacanze.mp4
--no-recursive             --include-raw
--title TXT                --subtitle TXT
--min-photo-dur 3.0        --max-photo-dur 5.0       --max-video-dur 10.0   --no-highlights
--keep-duplicates          --no-straighten           --no-fix-anomalies     --offline
--name-match strict|loose|off                         --infer-location-min 120   --infer-location-other-min 20
--time-offset "DISPOSITIVO=+1h" (ripetibile)
--no-map  --map-min-items 3  --map-min-km 30          --vertical-bg dark|blur|black   --vertical-crop 0.12
--video-sharpness no|leggera|normale|forte
--no-chapters  --no-trim-silence  --no-beat-sync      --no-video-audio  --video-audio-volume 1.0  --duck-level 0.3
--format 1080p|2k|4k|youtube  --resolution 1920x1080  --fps 30  --cpu  --preset medium  --preview  --preview-res 360|720
--dry-run  --export-manifest JSON  --from-manifest JSON  --refresh-manifest JSON  --reanalyze-manifest JSON  --new-timeline JSON  --debug  --log-file [PERCORSO]  --version
```
Flussi:
- tutto automatico: `--media-dir ... --music-dir ... -o out.mp4 --title "..."`;
- solo analisi: `--dry-run --export-manifest progetto.json`;
- render da manifest: `--from-manifest progetto.json [--preview]`. Le opzioni salvate nel manifest si applicano solo
  dove l'utente non ha passato un valore esplicito da CLI.
- Se si ri-analizza su un manifest esistente, le modifiche manuali vanno conservate (`merge_user_edits`).
- aggiornamento della lista (v5.14): `--refresh-manifest progetto.json` (`refresh_manifest`). Ogni elemento ha la firma
  `file_size`/`file_mtime`; se manca si usa la cache dell'analisi o uno sguardo veloce (metadati + un fotogramma, dhash).
  Ordine: stesso percorso uguale / modificato, stessa firma sotto un altro nome (anche nomi scambiati), stesso contenuto,
  nome imparentato + stesso scatto. Si analizzano solo file modificati e nuovi. Data, GPS e dispositivo persi si riprendono
  dall'elemento precedente (e vanno in cache per la ri-analisi). Se l'immagine è girata si azzerano rotazione, ritaglio e
  raddrizzamento manuali. Nessun ricalcolo di selezione, durate e mappe; oltre metà dei file mancanti = errore senza
  modifiche. Alla fine stampa `[REFRESH] {"renamed":..,"changed":..,"added":..,"removed":..,"reset":..}`.
  Test in `tests/test_user_refresh.py`.
- ri-analisi non distruttiva (v5.15): `--reanalyze-manifest progetto.json` = `refresh_manifest(..., reanalyze=True)`. Rilegge anche i
  file uguali (`_update_analysis`: solo dati dell'analisi) e ricalcola i luoghi (`_relocate`: etichette a mano intatte, nome vecchio
  se OSM non risponde, città rinominate anche nelle mappe). Selezione, durate, ordine, mappe e orari non cambiano; `[REFRESH]` ha
  anche `places`.
- nuova timeline (v5.15): `--new-timeline progetto.json [--export-manifest nuovo.json]`: analisi completa scritta in
  `versioned_path` (`_V2`, `_V3`…, sempre dopo l'ultima versione presente), originale intatto, output con lo stesso numero. Riporta
  impostazioni e correzioni ai singoli media, non `TIMELINE_EDITS` (include, duration, note, filter_override) né le mappe a mano.
  Test in `tests/test_user_timeline.py`.

## 5. Formato del manifest (JSON, UTF-8, `ensure_ascii=False`, indent 1)

```json
{
 "app": "MontaggioVacanze", "version": 5, "created": "2026-07-20T18:00:00",
 "media_dir": "/assoluto", "music_dir": "/assoluto", "output": "/assoluto/video.mp4",
 "title": "Sardegna 2026", "subtitle": "",
 "options": { "min_photo_dur": 3.0, "max_photo_dur": 5.0, "max_video_dur": 10.0, "highlights": true,
   "keep_duplicates": false, "straighten": true, "fix_anomalies": true, "offline": false, "name_match": "strict",
   "infer_location_min": 120.0, "infer_location_other_min": 20.0, "map": true, "map_min_items": 3, "map_min_km": 30.0,
   "vertical_bg": "blur", "vertical_crop": 0.12, "trim_silence": true, "beat_sync": true, "chapters": true,
   "fps": 30.0, "resolution": "1920x1080", "output_format": "", "preset": "medium", "cpu": false, "video_audio": true, "duck_level": 0.3 },
 "music": [ {"path": "...", "name": "...", "duration": 180.2, "trim_start": 0.4, "...": "..."} ],
 "stats": { "km": 0, "stops": 0, "photos": 0, "videos": 0 },
 "time_offsets": { "Canon EOS 200D": -7200 },
 "time_ranges": [ { "device": "Canon EOS 200D", "from": "2026-07-27", "to": "2026-07-27", "offset": 7200 } ],
 "entries": [ { ...TimelineEntry... } ]
}
```

`TimelineEntry` (dataclass, serializzata con `asdict`, `from_dict` che ignora chiavi sconosciute e normalizza/limita
i valori: rotazione al multiplo di 90 più vicino, cursori nei loro intervalli):
- identità: `id`, `kind` (`photo|video|map`), `path` (assoluto), `rel_path`, `prefix`, `is_v1`, `device`;
- tempo: `timestamp` (ISO, ora locale del luogo, senza fuso, già corretto), `timestamp_source`, `timestamp_orig`
  (orario dei metadati), `timestamp_manual` (orario impostato a mano, o null);
- luogo: `lat`, `lon`, `gps_accuracy_m`, `location_name`, `city_name`, `country`, `district`, `subdivision`,
  `location_source` (`gps|gemello|dedotto_tempo|""`);
- selezione: `include`, `duration`, `note`, `ai_note`, `user_edits` (elenco dei campi modificati a mano);
- dimensioni: `width`, `height`, `is_vertical`;
- AI: `quality_score`, `sharpness`, `exposure`, `face_count`, `smile_score`, `animal_prob`, `face_center` [x,y]
  normalizzato, `face_box` [x,y,w,h] normalizzato, `dhash`, `auto_tilt_deg`;
- video: `video_duration`, `video_start`, `video_end`, `has_audio`;
- editor: `rotate_deg`, `straighten_deg`, `adj_auto`, `adj_shadows`, `adj_exposure`, `adj_contrast`,
  `adj_saturation`, `adj_temperature`, `adj_sharpness`, `adj_skin`;
- mappe: `map_from`, `map_to` (`{name, lat, lon, country}`), `distance_km`.
- `resolved_path(media_dir)`: se `path` non esiste prova `media_dir/rel_path` (cartelle spostate).

Salvataggio atomico (file `.tmp` + `os.replace`) con backup `.bak` del file precedente.

**Percorsi portabili e cartella dati (v5.8).** `write_manifest_json` (usata da CLI e web app) aggiunge
`"portable": {"media_dir"|"music_dir"|"output": {"root": "FOTO", "rel": "2025/Sicilia"}}` rispetto alla radice media più
specifica di questo PC (`load_media_roots()`: `studio.json` chiave `media_roots` + `MONTAGGIO_MEDIA_ROOTS="N=/p;M=/q"`,
nomi `[A-Za-z0-9_-]` in maiuscolo); se il percorso non sta sotto nessuna radice locale e non esiste qui, il riferimento
precedente si conserva (manifest arrivato da un altro PC). `read_manifest_json`/`localize_manifest_dict` (usate da
`load_manifest`, `load_time_corrections`, e dalla web app per `/api/manifest`, `/api/manifests`, `/api/run`) ricostruiscono
media_dir/music_dir/output dalle radici locali, poi ribasano ogni foto/video su `media_dir/rel_path` se il file manca
o sta fuori da media_dir mentre sotto media_dir esiste (le mappe non si toccano), e i brani mancanti per nome sotto
music_dir. Cartella dati: `MONTAGGIO_DATA_DIR` → `data_dir` in studio.json → `~/MontaggioVacanze-dati`; progetti in
`<dati>/progetti`. `is_inside_code_dir()` impedisce di usare la cartella del codice; `migrate_projects(src, dst)` sposta
progetti, `.bak` e file prodotti con lo stesso nome base dell'output senza mai sovrascrivere (`_2`, `_3`…).

## 6. Web app `manifest_editor_web.py` (Manifest Studio)

`python manifest_editor_web.py [--host 127.0.0.1] [--port 8092] [--workdir CARTELLA] [--no-browser] [--verbose]`

- Solo standard library: `http.server.ThreadingHTTPServer` (thread demone, `allow_reuse_address`), più le librerie già
  usate dal motore, che importa come modulo (`import montaggio_vacanze as mv`) per usare le stesse funzioni.
- `make_server(host, port, workdir, quiet, remember=False)` deve esistere ed essere usabile dai test con porta 0. Con
  `remember=True` (default da riga di comando, disattivabile con `--no-remember`) riparte dall'ultima cartella progetti
  scelta nella UI, salvata in `$MONTAGGIO_STUDIO_SETTINGS` o `~/.config/montaggio_vacanze_claude/studio.json`
  (`workdir` + `recent`, max 8); `--workdir` e' solo la cartella iniziale.
- Apre il browser da solo solo se c'è una sessione desktop (mai via SSH; DISPLAY/WAYLAND su Linux; sempre su macOS/Windows) e non
  c'è `--no-browser`. Ctrl+C annulla l'eventuale job e chiude.
- I progetti sono i file `.json` nella cartella di lavoro. Nomi progetto validati (niente path traversal).

API (JSON `{"ok": ..., "error": ...}`; errori 400/404/500 con messaggio in italiano):

| Metodo | Percorso | Funzione |
|---|---|---|
| GET | `/` | pagina unica HTML/CSS/JS, dark mode, incorporata nel file Python |
| GET | `/api/info` | versione, workdir, piattaforma |
| GET | `/api/manifests` | elenco progetti con conteggi e data, `workdir`, `recent` |
| GET/POST | `/api/workdir` | legge / cambia la cartella progetti (`{path, create}`), aggiorna anche il cwd dei job |
| POST | `/api/open-project` | `{path}` di un .json progetto ovunque: la cartella progetti diventa la sua |
| GET/POST | `/api/manifest?name=` | legge / salva un progetto (salvataggio con backup `.bak`) |
| POST | `/api/new-project` | crea il progetto (nome, media_dir, music_dir, output, titolo, opzioni) e avvia l'analisi |
| POST | `/api/run` | `mode` = `reanalyze` (ri-analisi che conserva la timeline; `analyze` è lo stesso, salvo progetto ancora vuoto = prima analisi), `new-timeline` (nuovo progetto `_Vn`, il cui nome è in `name` di `/api/job`), `refresh` (aggiorna la lista; il riepilogo è in `result` di `/api/job`), `preview` (720p, file `*_preview.mp4`), `preview360`, `render` (formato scelto nel progetto, con `output` facoltativo; crea la cartella padre) |
| GET | `/api/job?since=N` | stato del job: status idle/running/done/error/cancelled, progress, stage, ETA, righe di log nuove, output, output_exists |
| POST | `/api/cancel` | annulla il job (kill del gruppo di processi; su Windows CTRL_BREAK) |
| GET | `/api/browse?kind=media|music|output&path=` | browser delle cartelle del server con scorciatoie (Home, Progetto, Scrivania, Scaricati, Video, Immagini, /mnt, /media, lettere di unità su Windows, /Volumes su macOS) e conteggio rapido media/mp3/mp4 con limite di tempo |
| GET | `/api/check-output?path=` | dice se l'MP4 esiste già e propone il primo nome libero `_v2.mp4`, `_v3.mp4`... |
| GET | `/api/mp3-duration?dir=` | numero di MP3, durata totale e per file |
| GET | `/api/thumb?path=&size=&...` | miniatura JPEG (64-2400 px): per le foto applica i parametri dell'editor passati in query con la stessa funzione del render; per i video un fotogramma al tempo `t`; cache su disco |
| GET/HEAD | `/api/video?path=` | streaming MP4/video con supporto **HTTP Range** (206) per il player HTML5 |

I job girano come sottoprocesso `python montaggio_vacanze.py ...` (uno alla volta, `PYTHONUNBUFFERED=1`,
`MV_PROGRESS_FINE=1`, sessione/gruppo separato), log letto in un thread; le opzioni del progetto diventano flag CLI.

Interfaccia (tutto in italiano):
- All'avvio si apre il dialogo **📂 Scegli il progetto** (nessun progetto aperto in automatico): elenco progetti della
  cartella (titolo, nome, cartella media, inclusi/totale, data), **📁 Cambia cartella…**, cartelle recenti,
  **📄 Apri un file .json…** (il browser con kind `project`/`workdir` elenca i .json che sono progetti), **＋ Nuovo
  Progetto**. Header: pulsante **📂 Progetti** + select con opzione `— scegli progetto —`.
- Cartella media (browser, Nuovo Progetto e pannello del progetto): caselle **Includi sottocartelle** (spuntata) e
  **Escludi RAW** (spuntata) -> opzioni `recursive`/`include_raw`; nel browser i conteggi «Qui / nelle N sottocartelle /
  RAW» e «Verranno letti ...» (`quick_counts` restituisce media_here, media_sub, raw_here, raw_sub, subdirs).
- **＋ Nuovo Progetto** (campo Cartella progetto, cartella media obbligatoria, analisi automatica) e **🔄 Ri-analizza**
  (timeline e modifiche manuali restano), **✨ Nuova timeline** (proposta automatica in `_Vn.json`, poi aperta). Durante i job che
  riscrivono il progetto la scheda è `inert` e il server rifiuta i salvataggi. **📋 Aggiorna lista** accanto alla cartella media (v5.14): job `refresh`, avviso con il riepilogo.
- (v5.14) Lightbox dei video: **↺/↻ Ruota**; il riquadro è girato via CSS e riproduci/pausa e posizione stanno nel pannello.
- Campi Media, MP3 e Output con il browser delle cartelle. Badge live sull'output (`✓ Nuovo file` / `⚠ Esiste già`),
  **▶ Apri MP4**, conferma prima di sovrascrivere (`Sovrascrivi` / `Usa _v2.mp4` / `Annulla`).
- Durata MP3 live e pulsante **⏱ Adatta foto MP3 (3-5s)** che distribuisce le durate delle foto per coprire la musica.
- Salvataggio automatico (debounce) con indicatore di stato.
- Griglia di card con barra `✓ NEL VIDEO` / `✕ ESCLUSA` cliccabile, filtri con contatori (tutte, incluse, escluse,
  foto, video, mappe, con volti, senza GPS, dedotte ≈ ...), ricerca testuale, azioni sulle schede mostrate (includi/escludi
  mostrati, con il numero), località e durata modificabili sul posto (ogni modifica aggiunge il campo a `user_edits`). Le card
  mostrano luogo (con `≈` se dedotto), data, dispositivo, note e motivo AI di esclusione.
- Lightbox con navigazione ← → Spazio (includi/escludi) Esc, player per i video, ed **editor foto stile Shotwell**:
  rotazioni ±90°, Auto, "Originale" tenendo premuto il pulsante, cursori Raddrizza/Esposizione/Contrasto/Saturazione/
  Temperatura/Ombre con doppio clic per azzerare, Ripristina; anteprima calcolata dal server.
- (v5.9) Per tablet: pulsante grande **✓ Nel video / ✕ Esclusa** sopra la foto e **Escludi/Includi dal video** nel
  pannello (stessa funzione dello Spazio), scorrimento col dito sulla foto per passare alla precedente/successiva.
- (v5.9) **✂ Ritaglia…** (solo foto): campo manifest `crop_rect` = `[x, y, w, h]` normalizzato 0..1 sull'immagine già
  ruotata e raddrizzata (in `EDIT_FIELDS`, conservato alla Ri-analisi via `user_edits`); applicato in
  `apply_photo_edits_and_enhance` dopo il raddrizzamento, aggiornando le coordinate dei volti (volto fuori ritaglio =
  nessun volto). Riquadro trascinabile con pallini touch (pointer events), proporzioni Libero/16:9/4:3/3:2/1:1/9:16,
  Applica/Annulla/Rimuovi; durante il ritaglio l'anteprima usa `&nocrop=1`. Ruotare di 90° cancella il ritaglio.
  Nel render la foto ritagliata segue le regole normali (verticale intera su sfondo, altrimenti riempie il 16:9).
- (v5.16) **🙂 Ammorbidisci visi** (solo foto, `adj_skin`): `soften_faces` cerca i volti con YuNet (lato 1280) sull'immagine già
  ruotata, raddrizzata e ritagliata, prima dei colori. Per ogni volto largo almeno il 3% del lato lungo: filtro bilaterale a
  dimensione di lavoro fissa (volto ≤ 320 px, così anteprima e render coincidono), maschera sfumata = ellisse del viso ×
  somiglianza Lab col colore delle guance, meno occhi, sopracciglia, narici e bocca (dai 5 punti di YuNet).
  `/api/faces` conta i visi adatti; se sono zero il pannello lo scrive sotto i cursori.
- (v5.18) **🔍 Nitidezza** (solo foto, `adj_sharpness`): `sharpen_image`, ultimo passo dopo i colori. Maschera di contrasto sulla
  sola luminanza con sigma = lato lungo / 1600 (anteprima e render coincidono), pesata con l'energia locale del dettaglio
  (cielo e grana restano come sono) e limitata a minimo/massimo locali ± 10 toni (niente aloni). La maschera della pelle
  restituita da `soften_faces` esclude i visi ammorbiditi (del tutto da `adj_skin` 0,5 in su).
- (v5.10) **Lingua dell'interfaccia** dal browser: `pick_language(Accept-Language)` sceglie tra italiano (testi nel codice)
  e i cataloghi `lingue/<codice>.json`, inglese come ripiego, italiano senza header; `?lang=xx` forza. Nella pagina
  `T("…")`/`` T`…${x}` `` per i testi (sezione `ui`, chiave = testo italiano con `{0}`), `TD(…)` per i testi italiani
  salvati nel manifest o inviati dal server (sezione `data`). Nel manifest note e chiavi restano **sempre in italiano**.
- **🕒 Data e ora** nel lightbox (foto e video): campo `datetime-local`, **Solo questo file** (`timestamp_manual`),
  **Tutta la fotocamera** (`time_offsets[device] = nuovo - timestamp_orig`), **⇠ Sposta prima / Sposta dopo ⇢**
  (orario manuale a metà tra i due vicini, o ±1 s), annulla per file e per fotocamera, posizione "n di N". Pulsante
  **🕒 Orari fotocamere** con tabella dispositivi (file, intervallo orari originali, correzione testuale) e "Applica e
  riordina". Filtro "Orario corretto" e icona 🕒 sulla data delle card. Dopo ogni modifica la timeline si riordina
  in JS con la stessa logica di Python (mappe agganciate all'elemento successivo) e un avviso suggerisce Nuova timeline
  per ricalcolare le mappe. Le frecce e lo Spazio non vengono intercettati mentre si scrive nei campi data/numero.
  La finestra lavora su una bozza: una riga per fotocamera (tutto il viaggio) più righe **＋ Periodo** (un giorno o da/a), **📷 Da una
  foto** (scarto = ora giusta - originale), avviso di sovrapposizione, anteprima prima/dopo con gli scatti vicini delle altre
  fotocamere; il progetto cambia solo con "Applica e riordina". Dal lightbox: **Questa fotocamera, in un periodo…** apre la finestra
  con il giorno e lo scarto già compilati.
- **⛔ Filtro media** (v5.7, manifest `media_filter` = `{enabled, date_from, date_to, exclude_days[], exclude_ranges[{from,to}],
  exclude_devices[], exclude_kinds["photo"|"video"], exclude_folders[], exclude_undated}`; per elemento `filter_override`).
  Date "YYYY-MM-DD" = giorno intero, "YYYY-MM-DDTHH:MM" = minuto intero incluso; confronto sull'orario corretto. Python:
  `normalize_media_filter`, `media_filter_active`, `media_filter_reason(e, f)` (motivo in italiano, "" = passa; mappe e
  `filter_override` passano sempre), `apply_media_filter` (include=False solo in memoria, ritorna gli elementi toccati),
  `restore_media_filter`, `drop_orphan_auto_maps`. In analisi il filtro si applica dopo `merge_user_edits` e prima di
  mappe e budget musica, poi i media filtrati tornano `include` (durata = per_photo) e `media_filter` + `custom_places`
  del manifest precedente vengono riscritti. Nel render da manifest si applica il filtro e si saltano le mappe automatiche
  rimaste senza media prima o dopo. CLI `--date-from`, `--date-to`, `--exclude-day` (ripetibile). Web: pulsante
  "⛔ Filtro media (N fuori)", modale con periodo (date + ora facoltativa), chip dei giorni con conteggi (clic = escludi),
  fasce `datetime-local`, chip fotocamere / tipo / cartelle, "Escludi i media senza data", riepilogo live, Applica /
  Rimuovi filtro; schede con barra "⛔ FUORI FILTRO" + "+ Forza" e motivo nella nota; filtro rapido "Fuori filtro"; con il filtro attivo tutte
  le altre viste (contatori e ricerca compresi, "Tutti" diventa "Nel filtro") nascondono i media fuori filtro e le mappe
  automatiche rimaste orfane;
  `inVideo(e) = include && !filterReason(e)` usato per conteggi, stima e "Adatta foto MP3"; `/api/manifests` conta
  gli elementi nel video con lo stesso filtro (`count_in_video`). Test in `tests/test_user_filter.py`.
- Pulsante Analisi; nella barra in alto un solo menu formato (360p e 720p = anteprime, non salvate nel progetto; 1080p, 2K, 4K, YouTube =
  `output_format`) e alla sua destra un solo pulsante RENDER; barra di avanzamento, fase, ETA, log scorrevole,
  Annulla e player finale con link di download. Al ricaricamento della pagina, se un job è in corso, riprende a seguirlo.

- v5.8: preferenze in comune con la CLI (`mv.settings_path/load_settings/save_settings`); cartella iniziale
  `--workdir` o `<dati>/progetti` (mai la cartella del codice: se indicata, si usa la cartella dati con un avviso);
  `/api/manifests` riporta `legacy` (progetti rimasti nella cartella del codice) → avviso con **Sposta qui**
  (`POST /api/migrate`); `GET/POST /api/media-roots` e finestra **🗂 Radici media**; `POST /api/mkdir {parent,name}` e
  pulsante **📁＋ Nuova cartella** nel selettore; `/api/manifest` restituisce il manifest adattato a questo PC più
  `_local` (`media_dir_exists`, `missing`, `media`), che il salvataggio toglie; badge «⚠ non trovata su questo PC»
  accanto a 📁 Media; cambiando la cartella media il progetto viene salvato e riaperto (file ritrovati via `rel_path`).
  (v5.11) `mv.load_output_dir()` = `MONTAGGIO_OUTPUT_DIR` o `output_dir` in `studio.json`: cartella predefinita dei video per
  PC, in `GET/POST /api/media-roots` e nella finestra Radici media; mai creata dall'app se manca (disco non montato → errore).
  `--migra-progetti [DA]` sposta i progetti da riga di comando. `.gitignore` nella cartella del codice.

## 7. Servizio systemd (`install_systemd_service.sh`)

```
./install_systemd_service.sh [--user|--system] [--host 127.0.0.1] [--port 8092] [--workdir DIR] [--name manifest-studio]
./install_systemd_service.sh --uninstall [--user|--system] [--name ...]
./install_systemd_service.sh --print
```
- `--user` (default): `~/.config/systemd/user`, nessun sudo, `WantedBy=default.target`, abilita il linger
  (`loginctl enable-linger`) per partire anche senza login.
- `--system`: `/etc/systemd/system` con sudo, `User=`/`Group=` dell'utente corrente, `WantedBy=multi-user.target`.
- Unità: `Type=simple`, `WorkingDirectory=$WORKDIR`, `Environment=PYTHONUNBUFFERED=1`, `OPENCV_LOG_LEVEL=ERROR`,
  `HOME`, `ExecStart="<dir>/.venv/bin/python" "<dir>/manifest_editor_web.py" --host H --port P --workdir "W" --no-browser`,
  `Restart=always`, `RestartSec=3`, `KillMode=mixed`, `TimeoutStopSec=15`, `Nice=5`, `After/Wants=network-online.target`.
- `--workdir` di default `${MONTAGGIO_DATA_DIR:-~/MontaggioVacanze-dati}/progetti` (creata se manca); rifiuta una
  cartella dentro quella del codice.
- Prima di installare verifica che esistano `.venv` e l'app e che `import montaggio_vacanze` funzioni.
- `--print` mostra l'unità senza installarla; `--uninstall` fa `disable --now`, rimuove il file e `daemon-reload`.
- Alla fine mostra lo stato e i comandi utili (status, journalctl, restart, rimozione) e l'URL (con IP di rete se
  `--host 0.0.0.0`).
- **Non deve mai toccare il servizio del vecchio MontaVideo-Gemini (porta 8088)**: nome di default diverso
  (`manifest-studio`) e porta 8092. Sulla macchina va installato con
  `./install_systemd_service.sh --system --host 0.0.0.0` (oppure `--user`), da `/home/walter/scripts/VideoVacanzeClaude`.

## 8. Test (`tests/test_smoke.py`, pytest, completamente offline, circa 10 s)

All'inizio imposta `MONTAGGIO_CACHE_DIR` su una cartella temporanea prima di importare i moduli. Genera i media di
prova al volo (immagini NumPy/Pillow con EXIF scritti da Pillow, video brevi con l'ffmpeg di imageio, MP3 sintetici).
Almeno questi test (33 nell'originale):
1. sintassi e import dei due moduli; gli script `--help` funzionano e sono eseguibili;
2. rilevatore volti senza `CascadeClassifier` (monkeypatch) e rilevatore animali offline senza crash;
3. trasformazione delle coordinate del volto con rotazioni 90/180/270 e andata/ritorno;
4. ombre che schiariscono i toni scuri ma non le alte luci; ogni cursore Shotwell nella direzione giusta;
5. ritaglio del raddrizzamento senza bordi neri; stima dell'inclinazione dell'orizzonte su un'immagine sintetica;
   compatibilità con le diverse forme dell'array di `HoughLinesP` (parametrizzato);
6. teletrasporto ping-pong riancorato; con `fix=False` solo avviso;
7. allineamento di foto/video gemelli;
8. **stesso nome da sorgenti diverse NON è un gemello** (cartelle o dispositivi diversi, GPS lontani, orari affidabili
   distanti), mentre `loose` li abbina;
9. la deduplicazione non elimina foto di altre sorgenti con lo stesso nome;
10. **luogo dedotto**: preferisce stesso dispositivo e orario vicino, rifiuta altra sorgente oltre 20 min, non
    indovina quando si è in viaggio tra due luoghi lontani, marca `dedotto_tempo` e la nota con `≈`;
11. `parse_nominatim_reverse` con risposte finte: comune, quartiere, municipio spostato in `subdivision`, POI solo se
    vicino, frazione come località fuori dai centri;
12. `LocalItalianGeoDB` con un DB locale minimale e Nominatim simulato: usa i quartieri OSM, ignora POI e quartiere se
    la precisione GPS è scarsa, PPLX non diventano comuni;
13. deduplicazione: preferisce il video e la `_v1`; raffiche;
14. rilevamento dei limiti di silenzio su array e su file; beat dei bassi e budget di durata;
15. sottotitolo del periodo e andata/ritorno del manifest (inclusi i nuovi campi e i valori fuori intervallo);
16. web app su porta 0: pagina indice, elenco progetti, browse, check-output, video con Range 206, thumb con
    parametri dell'editor e salvataggio del manifest;
17. **end-to-end offline**: cartella con poche foto + un video + un MP3 sintetici → `--dry-run --export-manifest`
    → `--from-manifest --preview --offline` → MP4 valido con durata attesa e stream video+audio.
18. correzioni d'orario: `parse_time_offset`, offset per dispositivo + orario manuale + riordino con mappe, orario
    manuale non toccato dai gemelli, conservazione in ri-analisi e `--time-offset`, controlli presenti nella pagina.

## 9. Criteri di accettazione

1. `bash setup_venv.sh` termina con "Dipendenze verificate." su Linux pulito con Python ≥ 3.10.
2. `.venv/bin/python -m pytest -q tests/` passa al 100% senza rete.
3. `python montaggio_vacanze.py --help` e `python manifest_editor_web.py --help` funzionano; `--version` stampa
   `MontaggioVacanze 5.7.0`.
4. Il flusso completo (analisi → revisione nella web app → anteprima 360p/720p → render finale) produce un MP4 H.264
   con audio AAC, capitoli e `*_capitoli.txt`, sia con encoder GPU sia con `--cpu`.
5. Con `--offline` o senza rete tutto funziona (etichette a coordinate se manca il DB, nessuna eccezione).
6. Foto con lo stesso nome provenienti da telefoni diversi non vengono abbinate né escluse a vicenda; i luoghi dedotti
   sono marcati `≈` e mai inventati quando si è in viaggio tra due posti lontani.
7. Le etichette dei luoghi sono in italiano, con quartiere e POI solo quando affidabili.
8. La web app risponde su `http://127.0.0.1:8092/` (o `0.0.0.0:8092` come servizio), salva con backup `.bak`,
   conserva le modifiche manuali alla ri-analisi, e l'anteprima dell'editor coincide con il render.
9. `./install_systemd_service.sh --print` mostra un'unità corretta; installato, il servizio `manifest-studio` parte al
   boot, si riavvia da solo e **convive con il vecchio servizio MontaVideo-Gemini sulla 8088** senza toccarlo.
10. Codice leggibile, con docstring in italiano, nessun segreto o percorso personale hardcoded (a parte i default
    documentati), log chiari e messaggi d'errore utili.
11. `README.md` in italiano con: tabella dei file, avvio rapido, servizio systemd, spiegazione di ogni fase del motore,
    descrizione della web app, cache e funzionamento offline.
