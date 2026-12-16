# Měření souběhu MCP a OTA

Samostatný lokální probe pro [#44](https://github.com/MartinDejmal/ota-update-server/issues/44)
porovnává dostupnost check-inů bez MCP provozu a při zahlcení MCP. Neprovádí změny
produkce. Výsledky nejsou důkazem fyzického flashování SEN66 ani kapacity virtualbinu.

## Reprodukce

Z kořene checkoutu po `uv sync --locked`:

```powershell
.venv/Scripts/python.exe -m tests.mcp_load --output "$env:TEMP/ota-mcp-load-results.json"
```

Na Linuxu:

```sh
uv run python -m tests.mcp_load --output /tmp/ota-mcp-load-results.json
```

Volitelné parametry jsou `--seconds 5..22` (výchozí 20) a `--devices` (výchozí
1000, nejméně 50). Délka je záměrně kratší než první minutové okno: 5 check-inů/s
včetně warm-upu zůstává pod nezměněným výchozím limitem 120 kontaktů/min/IP.
Probe není součástí výchozího pytest ani časovým prahem v CI. Při chybě kontaktu,
chybějícím uloženém kontaktu, nečekané chybě MCP, chybějícím Retry-After nebo
nefunkčním přenosu skončí neúspěchem. V zatíženém rameni požaduje současně
úspěšná MCP volání i HTTP 429. Poměr p95 se pouze vykazuje; pevný práh by na
sdíleném vývojovém stroji nebyl spolehlivý.

## Metoda

Probe vytvoří dočasnou SQLite databázi na aktuálním schématu, 1000 syntetických
stanic, jedno vydání a jedno aktivní přiřazení. Jediná stanice má lokálně
vygenerovaný token. Obě ramena začínají nezávislou kopií téhož uzavřeného seedu,
stejným firmwarem a warm-up kontaktem. Každé rameno spustí nový proces Uvicornu
s jedním workerem a zapnutým MCP read. Listener je pouze na náhodném portu
127.0.0.1. Klient posílá přesný Host `ota.test`; spojení používá lokální HTTP.

Klient posílá 100 různých check-in request_id v předem naplánovaném rytmu 5/s.
Zatížené rameno navíc nabízí 24 MCP tools/call požadavků/s: osm souběžných
pracovníků v dávkách po třetině sekundy, `ota_devices_list(limit=50)`, šestnáct
povolených subjektů. Zůstávají platné všechny výchozí rozpočty aplikace, včetně
600 MCP požadavků/min/IP, 30/min/subjekt a dvou souběžných MCP požadavků. Vyšší
počet subjektů zamezuje tomu, aby po první sekundě běžely pouze levné odmítavé
odpovědi jednoho subjektu. Tato záměrná dávková zátěž překračuje dva sloty;
nejde o model běžného tempa jednoho asistenta.

Ověření podpisu RSA-2048, issueru, audience, platnosti tokenu, scopes a lokální
politiky probíhá skutečným `Auth.authenticate`. Pouze důvěryhodný JWKS cache je
v procesu probe předvyplněn dočasným veřejným klíčem. Probe nekontaktuje IdP,
neobchází autentizaci a nikdy nevypisuje tokeny ani soukromý klíč. TLS, výpadek
IdP a skutečný SDK klient mají samostatné integrační testy a Compose smoke;
toto je měření aplikace, nikoli nový důkaz těchto vlastností.

V polovině každého ramene během stejné zátěže stanice zahájí pokus, stáhne
106496 B syntetických dat a klient ověří SHA-256. Následující kontakty smějí
vracet `attempt_active`; stále musejí vracet HTTP 200 a být uloženy. Obraz
není platnou podepsanou ESP binárkou: seed byl vložen přímo pro měření distribuční
cesty. Registrace/import a reboot/confirmed jsou předmětem samostatného smoke.

- Latence: čas od odeslání kontaktu do celé odpovědi v klientovi, bez plánované
  prodlevy mezi kontakty. Zvlášť se měří zpoždění plánovače. p95 je nearest-rank
  (`ceil(0.95 * N)`), ne interpolace; max se také zachovává.
- Paměť: aktuální RSS pouze serverového procesu vzorkované po 50 ms, na Windows
  WorkingSetSize a na Linuxu `/proc/self/statm`; klient ani rodič nejsou zahrnuti.
- Čekání na writer: od SQLAlchemy before_cursor_execute do after_cursor_execute
  pro `BEGIN IMMEDIATE`, tedy včetně drobné režie instrumentace.
- Držení writeru: od úspěšného `BEGIN IMMEDIATE` po návrat skutečného DBAPI
  commit/rollback, včetně commitu/fsync. Jde o konzervativní dobu transakce,
  nikoli kernelový trace přesného okamžiku odemčení. Zahrnuje warm-up, kontakty,
  start pokusu a přenos; nevztahuje se na implicitní zápisové transakce bez
  explicitního BEGIN IMMEDIATE. Stejná instrumentace běží v obou ramenech.
- Po ukončení serveru probe ověří přesně 101 uložených kontaktů v každém rameni,
  takže úspěšná HTTP odpověď sama nezastupuje důkaz zápisu.

## Naměřený lokální běh

Běh 2026-12-16, Windows 11 build 26300 x64, CPython 3.12.12, SQLite 3.50.4;
základ checkoutu `c20d1fd` plus pracovní změny etapy F. MCP SDK 2.3.0,
FastAPI 0.168.0, Uvicorn 0.57.0, SQLAlchemy 2.1.10, HTTPX 0.29.0.
Výchozí příkaz výše, 20 s na rameno, 1000 stanic. Čísla jsou anonymní
souhrn skutečného běhu, nikoli odhad.

| Metrika | Bez MCP provozu | MCP souběh |
|---|---:|---:|
| Měřené check-iny HTTP 200 / chyby | 100 / 0 | 100 / 0 |
| Uložené kontakty včetně warm-up | 101 | 101 |
| Check-in p95 / max (ms) | 7.869 / 9.729 | 32.835 / 52.507 |
| Zpoždění plánovače p95 / max (ms) | 14.548 / 16.718 | 16.158 / 22.205 |
| Writer BEGIN čekání p95 / max (ms), N=103 | 0.056 / 0.125 | 0.166 / 6.242 |
| Writer držení p95 / max (ms), N=103 | 3.895 / 16.589 | 8.020 / 17.564 |
| Server RSS p95 / max (MiB) | 123.098 / 123.098 | 126.023 / 126.039 |
| RSS vzorky | 319 | 329 |
| MCP úspěšné / HTTP 429 | 0 / 0 | 422 / 59 |
| Z toho mcp_busy / rate_limited | 0 / 0 | 58 / 1 |
| Start pokusu / download | 201 / 200 | 201 / 200 |
| Přenesené bajty / shoda SHA | 106496 / ano | 106496 / ano |

Všech 59 odpovědí 429 mělo platný Retry-After. Nenastala transportní chyba,
ztracený kontakt ani nečekaná doménová chyba MCP. **Latence přesto regresovala:**
p95 vzrostlo o 24.966 ms, tedy na 4.173násobek; writer držení p95 vzrostlo
o 4.125 ms a nejvyšší vzorkované RSS o 2.941 MiB. Krátký běh nevykázal
hladovění OTA, ale nepotvrzuje nulový dopad MCP ani splnění dosud neurčeného
produkčního SLA. Tyto výsledky jsou důvodem limity nezvyšovat a před pilotem
provést stejné měření na cílovém hostu. Pro přísnější požadavek na p95 je nutné
prověřit menší rozpočet, levnější dotazy nebo procesní izolaci a znovu měřit.

## Proč ponechat výchozí limity

Dva souběžné MCP sloty a omezená stránka omezují počet současných SQL dotazů,
DTO a serializací ve společném procesu. Limit 30/min/subjekt omezuje jednotlivého
klienta, další IP rozpočet omezuje i autentizaci a odmítané požadavky. Rozpočty
check-inů jsou oddělené a probe je nemění. HTTP 429 s Retry-After je očekávaná
odezva na zahlcení, nikoli chyba OTA. Probe jej sám ignoruje, aby udržel tlak;
skutečný klient má respektovat Retry-After.

64 KiB vstupu, 128 KiB celé odpovědi a nejvýše 50 položek chrání paměť; jsou
nezávisle ověřeny kontraktními testy. Tento probe používá běžné krátké DTO a
neprokazuje maximální spotřebu při každém rozpočtu. Měření neopravňuje limity
zvyšovat. Pro pilot ponechat výchozí hodnoty a sledovat p95, chyby a 429 na
cílovém hostu. Před přijetím produkční kapacity zopakovat s cílovým počtem
stanic a historie, maximálními notes, souběhem návrhů/importu/schválení,
backupem a firmwaremi skutečných velikostí.

## Omezení přejímky

Je to krátký lokální párový experiment, vždy idle před zátěží, bez náhodného
pořadí nebo statistického intervalu spolehlivosti. Čerstvé procesy a totožný seed
omezují rozdíl dat, ale ne vliv cache OS, sdíleného CPU, antiviru ani disku.
RSS zachycuje vzorky a může minout krátké špičky. Výsledek neprokazuje dlouhodobý
růst paměti, chování při souběhu zapisujících MCP operací, obnovu, privátní síť,
Caddy/TLS, fyzické zařízení ani bezpečný provoz na virtualbinu. Jedno zařízení
vytváří všechny kontakty; jiné počty stanic/produktů/historie mohou měnit cenu
SQL i zatížení writeru. Pro srovnání verzí uchovat výstup, verzi checkoutu a
opakovat stejné parametry na stejném hostu.
