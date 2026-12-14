# Zadání pro dev agenta · OTA klient pro existující ESP32

> V určeném repozitáři firmware přidej volitelný klient OTA API v1 pro jeden zvolený PlatformIO environment. Začni částmi A a B. Výchozí sestavení ponech s vypnutým klientem. Dodej samostatně testovatelný režim CHECK_ONLY, dokumentaci konfigurace přes USB a důkazy o zachování původní funkčnosti. Část C připrav jako samostatnou změnu po splnění jejích předpokladů. Neměň OTA server ani chování jiných variant.

Doplň do zadání URL repozitáře, revizi, environment, skutečnou desku a zdroj napájení. Pro první pokus doporučuji **SEN66 na stole se stabilním napájením**. Už udržuje Wi-Fi kvůli MQTT. Pro měření dopadu na deep sleep použij následně T-Display. Postup správce je v [registraci zařízení](device-onboarding.md), přesný JSON v [API v1](api.md) a pravidla odolnosti při resetu v [ESP32](esp32.md).

## A. Změř výchozí stav a vyber místo integrace

1. Přečti pokyny projektu. Ulož SHA a výstup `pio pkg list -e <env>`, sestav `pio run -e <env>` a `pio run -e <env> -t size`. Zopakuj pro ostatní podporované varianty. Zaznamenej skutečně použité verze platformy, Arduino core, ESP-IDF a knihoven. Při integraci neaktualizuj závislosti plošně.
2. Zkontroluj vygenerovaný `partitions.bin` a mapu skutečné desky. Ověř flash, `otadata`, dva app sloty, volné místo v NVS a prostor pro podepsanou aplikaci v obou slotech. Při rozdílu nebo chybějícím slotu popiš samostatný servisní přechod přes USB se zálohou a obnovou. Automaticky nepřerozděluj flash, neformátuj data a nevypaluj eFuse.
3. Změř velikost binárky, volnou haldu a největší volný blok při aktivním síťovém provozu, nejdelší prodlevu smyčky, časy měření a odeslání. U spící desky navíc dobu bdění a počet zapnutí rádia. Uchovej záznam bez tajemství pro srovnání po změně.
4. Najdi stávající OTA upload, jeho zámek, ukončení zápisu a první boot. Zkontroluj, zda core nepotvrdí čekající obraz před `setup()`. Ověř dostupný zdroj UTC pro TLS. Při chybě času klient odlož, nezaváděj blokující čekání na NTP.

### SEN66 MQTT na ESP32-C3

Výchozí revize [22892d3](https://github.com/MartinDejmal/sharp-sen66-mqtt-display/tree/22892d3d63700c98f61f521b8756706893df8f48). Ověř aktuální [platformio.ini](https://github.com/MartinDejmal/sharp-sen66-mqtt-display/blob/22892d3d63700c98f61f521b8756706893df8f48/platformio.ini) a [src/main.cpp](https://github.com/MartinDejmal/sharp-sen66-mqtt-display/blob/22892d3d63700c98f61f521b8756706893df8f48/src/main.cpp).

- Sestav `pio run -e esp32-c3-devkitm-1`. ArduinoJson 7, platforma `espressif32@^6.9.0` dovoluje různé verze. INI neurčuje vlastní partition CSV. Velikost slotu zjisti za běhu. Použij `chip=esp32c3` a [testovací profil](device-onboarding.md).
- V `setup()` pouze inicializuj lokální stav. V `loop()` po obsluze displeje krátce zavolej plánovač. První kontrolu naplánuj po inicializaci periferií a připojení STA, pak například každých 15 minut pomocí rozdílu `millis()` odolného vůči přetečení. Restart a reconnect nesmí spouštět smyčku požadavků.
- Respektuj `otaAllowedNow()` a `WIFI_STA_CONNECTED`. V captive AP nic neposílej. Pro HTTPS vyhraď samostatného klienta s omezeným časem v úloze s nízkou prioritou. Předej jí kopii vstupů a výsledek vrať frontou. Nesahej z ní na MQTT klienta, UI ani globální konfiguraci. Na C3 nespoléhej na druhé jádro.
- Zachovej `wifiProvisioning.process()`, `webServer.handleClient()`, `mqtt.loop()`, HA discovery a availability, obnovu senzoru, warmup, stale timeout, TMEP a obnovu Sharp LCD. Nepřebírej displej při běžné kontrole. Sjednoť vlastnictví zápisu s `handleOtaUpload()`, `handleOtaDone()` a `otaInProgress`. Odmítnutý druhý požadavek nesmí ukončit první.
- Ověř MQTT zprávy i jejich intervaly, ruční OTA s původním ověřením, přechod STA → AP → STA, odpojený SEN66 a obnovu. Nepřidávej deep sleep. Bez měření baterie vynech `battery_mv`.

### T-Display Camping Monitor na ESP32 a ESP32-S3

Výchozí revize [2d6649a](https://github.com/MartinDejmal/t-display-camping-monitor/tree/2d6649af51dda6ed5d5874152d7d597e7967f607). Projdi [prostředí](https://github.com/MartinDejmal/t-display-camping-monitor/blob/2d6649af51dda6ed5d5874152d7d597e7967f607/platformio.ini), [oddíly](https://github.com/MartinDejmal/t-display-camping-monitor/blob/2d6649af51dda6ed5d5874152d7d597e7967f607/partitions.csv), [smyčku](https://github.com/MartinDejmal/t-display-camping-monitor/blob/2d6649af51dda6ed5d5874152d7d597e7967f607/src/main.cpp), [Service](https://github.com/MartinDejmal/t-display-camping-monitor/blob/2d6649af51dda6ed5d5874152d7d597e7967f607/src/service.cpp) a [OtaGuard](https://github.com/MartinDejmal/t-display-camping-monitor/blob/2d6649af51dda6ed5d5874152d7d597e7967f607/src/ota_guard.cpp).

| Environment | chip | Návrh hardware_revision | Omezení |
| --- | --- | --- | --- |
| ttgo-t-display-service | esp32 | ttgo-bench | První test na stole, vynucený servis není důkaz napájení |
| ttgo-t-display | esp32 | ttgo-base | Bez prokázaného servisního napájení klient zůstane neaktivní |
| ttgo-t-display-usb-sense | esp32 | ttgo-sense33 | Pouze s odpovídajícím zapojením detekce USB |
| lilygo-t-display-s3 | esp32s3 | lilygo-s3 | Samostatný obraz a profil, ověř skutečnou tabulku |

- Navržený produkt `tdlogger`, layout `td-part1-rec2-cfg2` jen při shodě s CSV a datovým formátem. CSV uvádí 2 × `0x160000` (1 441 792 B na aplikaci), historii `0x130000` a NVS `0x5000`. Změř, zda se vejde TLS, podpis i journal. Zachovej ArduinoJson 6 a kontrolu `FIRMWARE_FAMILY` včetně variant USB, BENCH, RECORD, PART, CONFIG a případného SENSE.
- Plánuj po `sampleDue()` pouze při `power.external()`, běžícím servisu, připojené STA a mimo `service.updating()` a `ota.trial()`. Pouhá dostupnost servisního AP nestačí. Na baterii zachovej původní NTP, interval měření, tlačítka a uspávání. Žádné další probuzení, Wi-Fi ani čekání na doručení výsledku. Stav offline po hodině bez kontaktu je v tomto režimu očekávaný.
- Sdílej zámek zápisu s `Service::upload()` a promítni aktivní přenos do rozhodnutí o zastavení služby a `sleepNow()`. Při odpojení USB ukonči kontrolu, při zápisu dodrž minimálně stávající ochranu `OTA_MIN_BATTERY_V`. Při neznámé rezervě přenos přeruš. Po úklidu umožni původní sleep. Zachovej historii LittleFS, CSV, nastavení, tlačítka a zamezení zápisu vzorků během trial bootu.
- **OtaGuard používá NVS a návrat po resetu z aplikace.** Tato revize výslovně uvádí vypnutý automatický rollback IDF. Zachovej lokální ochranu a její watchdog. Pro část C navrhni jediný koordinovaný postup potvrzení s bootloaderem a prokaž návrat i při pádu před `setup()`. Samotné zavolání `ota.confirm()` pro serverové potvrzení nestačí.

U jiné meteostanice použij existující síťové okno po měření a pokusu o jeho odeslání, před vypnutím rádia. Při 15minutovém cyklu stačí jeden check-in za probuzení. Není-li síť dostupná, původní plán spánku má přednost.

## B. První změna · registrace a kontrola nabídky

- Izoluj modul například do `src/ota_client/`. Rozhraní může tvořit `begin()` pro lokální obnovu, krátké `tick(now, snapshot)` a `busy()` pro koordinaci. Odděl čisté rozhodování od HTTPS, času, NVS a flash. Pro testy nahraď tyto adaptéry. Výchozí `OFF` nesmí zavádět síťové operace, úlohy ani zápisy do NVS. `CHECK_ONLY` vůbec nekompiluje cestu aktivace vzdáleného obrazu.
- Dodej lokální nástroj a servisní příkaz přes USB pro zápis, výměnu a odstranění tokenu. Token čti skrytě nebo ze stdin bez echa. Povol konfiguraci pouze v explicitním servisním režimu. Do odděleného namespace NVS ulož URL, token a vazbu slotu na identitu obrazu a SHA-256 souboru A. Ověř zápis a po restartu vypiš jen stav konfigurace. Nezapisuj tajemství do repozitáře, build flags, sdíleného BIN, logu, MQTT, webového exportu ani argumentů procesu.
- Do sestavení vlož kladný monotónní build a pět polí kompatibility. Při USB i ruční webové aktualizaci obnov vazbu na přesné bajty artefaktu. Při neznámé identitě přeskoč check-in a vyžádej servisní spárování. Hash ELF ani digest vrácený frameworkem automaticky neodpovídají SHA-256 distribuovaného souboru.
- Použij HTTPS s validací CA a hostname, bez redirectů. Omez požadavek na 5 s včetně připojení a čtení, omez paměť pro odpověď. Pošli `POST /api/v1/check-in` s `Authorization: Bearer <token>`, JSON a poli dle [příkladu](api.md#post-check-in). `ota_slot_size` čti z `esp_ota_get_next_update_partition(nullptr)->size` po kontrole ukazatele a odlišnosti od běžícího slotu. UUIDv4 generuj pro každý nový kontakt. Při opakování téhož požadavku zachovej UUID i celý obsah. V etapě 3 vždy `events: []`.
- Zpracuj pouze 200 s odpovídajícím `request_id`. Při `ota=null` ukonči cyklus. U `offered` ověř UUID, expiraci, HTTPS origin a cestu pro dané release ID, všech pět polí, vyšší build, odlišný platný hash, velikost v rozsahu slotu, místní blokace a napájení. Při chybě povinných údajů nabídku ignoruj. Další výstupní pole toleruj. Ulož jen diagnostiku rozhodnutí bez tokenu. **Zde první změna končí**, i když URL existuje.
- Při 401 zastav opakování do opravy tokenu, při 409/422 diagnostikuj konflikt bez opakované smyčky. U 429/503 respektuj `Retry-After` a další povolené síťové okno. Při chybě DNS, TLS, timeoutu či neúplném JSON uvolni prostředky a pokračuj v původním programu. Nedrž rádio kvůli retry.

## C. Druhá změna · instalace a výsledek

Povol `INSTALL` až po ověření etapy 4, ověřovacího klíče, rollbacku konkrétního bootloaderu, dostupného místa a bezpečného napájení. Při nesplnění ponech CHECK_ONLY a výslovně popiš překážku. Zajisti stejné ověření důvěryhodnosti obrazu u všech povolených cest zápisu v produkčním profilu. Ruční upload nesmí umožnit obejít podpis.

1. Po opakované lokální kontrole získej společný zámek. Ulož do odolného journalu UUID pokusu, nabídku, přiřazení, vydání, zdroj, cíl, sloty a fázi. Při plné frontě nezačínej. `POST /api/v1/attempts` pošli s `attempt_id`, `offer_id` a `from_firmware` z původního kontaktu. Ztracenou odpověď řeš opakováním stejných dat. Pokračuj jen při 201 nebo opakovaném 200 s odpovídajícím ID a stavem `started`.
2. Přidej k ověřené URL `?attempt_id=<uuid>`. GET se stejnou Bearer autorizací musí vrátit 200, octet-stream, přesnou délku a žádnou kompresi. Streamuj po blocích do neaktivního slotu přes `esp_ota_begin/write/end`. Hlídej čas bez dat 10 s, celý přenos včetně ověření 180 s, watchdog a energii. Bez resume. Při chybě ukonči otevřený zápis, uvolni zámek a zachovej původní boot.
3. Před přepnutím ověř skutečný počet bajtů, SHA-256 celého souboru, kryptografický podpis důvěryhodným klíčem, projekt, variantu a verzi obrazu. Samotný profil ani úspěšný upload na server podpis nedokazují. Zapiš vazbu cílového slotu a `activation_pending` před `esp_ota_set_boot_partition`. U Arduino wrapperu ověř, zda již finalizace nemění boot slot.
4. Po restartu před sleepem vyhodnoť skutečný slot, journal a stav bootloaderu. Ověř čitelnost konfigurace, periferie, úložiště a lokální inicializaci sítě. Nedostupný MQTT nebo OTA server sám nezpůsobí rollback. Po úspěchu potvrď obraz bootloaderu a trvale připrav `confirmed`. Při chybě zajisti návrat, `rolled_back` hlásí původní obraz až po prokázaném odmítnutí cíle. Přerušení před aktivací není důkaz rollbacku. Po resetu mezi potvrzením a zápisem výsledku rekonstruuj výsledek podle [journalu](esp32.md).
5. Události ukládej před odesláním, minimálně 16 záznamů. `failed` vyžaduje `error_code`. Po vadném podpisu, hashi či rollbacku lokálně blokuj release ID. Přes další check-in nebo `POST /api/v1/ota-events` posílej stejné `event_id`, `attempt_id`, rostoucí `sequence` pro nové události a skutečné `running_firmware`. Maž jen potvrzená ID v `accepted_event_ids`. Při výpadku zachovej terminální výsledek i po restartu. Nemigruj konfiguraci nevratně.

## Akceptace a předání

| Test | Požadovaný výsledek |
| --- | --- |
| OFF, chybí token, chybí slot nebo je poškozená vazba | Původní funkce běží, žádný OTA request ani přepnutí slotu |
| A bez přiřazení → B přiřazeno → zrušeno | Na třech nových kontaktech null → správný manifest → null. V CHECK_ONLY nula pokusů, zápisů aplikace a restartů |
| Chybná CA, cizí URL, stará nabídka, jiný čip, malý slot, stejný hash, pokles napájení | Žádná instalace ani únik tokenu, obsluha zařízení pokračuje |
| Výpadek serveru, opakovaný kontakt a ruční upload | Bez souběžných zápisů, resetu watchdogem, vynechaných měření kvůli kontrole či rostoucí spotřeby paměti |
| INSTALL na stole, A → B, výpadek sítě po bootu | B běží, po obnovení spojení jediný potvrzený výsledek a správný last_confirmed_firmware |
| Přerušený stream, vadný podpis, reset před aktivací, vadný první boot | Každý scénář samostatně. Zachovaná data, funkční A, bez falešného potvrzení a bez opakované instalační smyčky |

Dodej testy parseru a rozhodování s falešným transportem, výsledky sestavení všech prostředí a tabulku měření před/po z části A. Uveď přesný postup USB konfigurace, vypnutí klienta, ruční obnovy a opakování pilotu. V PR odděl automaticky ověřené výsledky, fyzické testy a dosud neověřené předpoklady. Neoznačuj simulaci za důkaz rollbacku.

Podklady pro konkrétní verzi toolchainu ověř v [PlatformIO Espressif 32](https://docs.platformio.org/en/latest/platforms/espressif32.html) a [ESP-IDF OTA](https://docs.espressif.com/projects/esp-idf/en/stable/esp32/api-reference/system/ota.html).
