# Issue #37 · Správa OTA serveru přes MCP

Výsledky etapy F najdeš v [přejímce](mcp-acceptance.md), [provozním postupu](mcp-operations.md) a [měření zátěže](mcp-load.md).

**Návrh pro implementaci, nikoli popis dostupné funkce.** Podklad je [issue #37](https://github.com/MartinDejmal/ota-update-server/issues/37) bez dalších komentářů a [main 63d3ce6](https://github.com/MartinDejmal/ota-update-server/tree/63d3ce639ed3e77f50e3b5b6a07bae763cf4f034). Před vývojem porovnej změny v main. Názvy nových nástrojů, oprávnění a limity níže jsou návrh.

Výsledky etapy A a rozhraní pro další vývoj uvádí [ověření klienta a služeb](mcp-stage-a.md).
Aktuální rozhraní popisují [čtení v etapě B](mcp-read.md), [schvalování změn v etapě C](mcp-proposals.md), [správa vydání v etapě D](mcp-releases.md) a [nasazení v etapě E](mcp-deployments.md).

## 1. Co má umět první vydání

Agent najde stanici, zjistí skutečně provozovaný firmware, zaregistruje novou stanici, založí vydání z připravené binárky, prověří kompatibilitu, zadá nasazení na jednu stanici a později ověří výsledek. Dokáže navrhnout odvolání tokenu, stažení vydání z distribuce, zrušení přiřazení a nový pokus. Kritické změny dokončí po schválení správcem. Čtení samo o sobě issue nesplňuje.

**Pilot** poběží na virtualbin pro jeden konkrétní MCP klient a jednu testovací stanici SEN66. Běžící ESP32 nadále kontaktuje výhradně [OTA API v1](api.md). MCP nemůže probudit stanici ani prokázat instalaci stažením souboru. Zachovej [onboarding](device-onboarding.md), administraci i současný provoz bez MCP.

**Rozhodnutí před vývojem.** Issue neurčuje klienta, přihlášení ani autonomii. Zjisti, odkud klient dosáhne na privátní HTTPS, které revize MCP a OAuth podporuje, kdo vydává tokeny a jak CI předá binárku. Zaznamenej testovacího klienta a verze v PR. Neexistenci poskytovatele identity řeš nejdřív v izolovaném pilotu. Produkci bez ověřené identity neotvírej. Výchozí návrh počítá s lidským schválením všech změn. Bezobslužný režim, hromadné rollouty, mazání historie, přejmenování zařízení, správa serveru a přímé ovládání ESP32 jsou mimo toto vydání.

## 2. Doporučená architektura

```text
MCP klient ─ HTTPS /mcp ─ proxy ─ ověření agenta ─ nástroje ─┐
Správce ─── HTTPS /admin ─────── cookie + CSRF ─ schválení ─┼─ služby ─ SQLite + firmware
CI ──────── publikace dokončených artefaktů ─ inbox (RO) ──┘
ESP32 ───── HTTPS /api/v1 ─────── stávající autentizace a OTA workflow
```

Doplň volitelnou ASGI aplikaci do [factory](../app/main.py) se Streamable HTTP na přesné cestě `/mcp`, bez přesměrování na `/mcp/`. Zachovej jeden proces a jeden worker. Začni bez serverových notifikací a dlouhodobých relací, použij JSON odpovědi. Výhodou jsou stejné transakce, zámky uploadu, hodiny a validace pro web i MCP. Nevýhodou je společný proces. Omez paralelismus, čas a paměť samostatně pro MCP. Pomalé I/O nespouštěj na event loopu.

| Alternativa | Rozhodnutí |
|---|---|
| Samostatný MCP kontejner přihlášený jako webový správce | Zamítnout. Musel by spravovat heslo, cookie a CSRF. Audit by připisoval změny správci. |
| Sidecar nad novým strojovým API | Možné později pro oddělení procesů. Dnes by vyžadovalo druhý síťový kontrakt a jeho autorizaci. Nepřipojuj druhý proces přímo k /data. |
| Lokální stdio | Použitelné pro klienta na stejném hostu. Pro vzdálené agenty vyžaduje další most. Nevydávej agentům přístup k Docker socketu nebo SSH pouze kvůli MCP. |

### Co je v kódu třeba oddělit

| Dnešní chování | Pokyn pro implementaci |
|---|---|
| [Admin router](../app/security/admin.py) kontroluje relaci a CSRF. [Stanice](../app/devices.py), [katalog](../app/firmware/catalog.py) a [nasazení](../app/deployments.py) načítají správce přes AdminCredential(1). | Přesuň práci s daty do služeb přijímajících Session, čas, storage, settings a ověřeného aktéra. Web ověřuj beze změny. Nikdy nefabrikuj Request ani cookie pro agenta. |
| [Detail nasazení](../app/deployments.py) i při GET používá BEGIN IMMEDIATE a expire_attempts, které [zapisuje unknown](../app/policy.py). | Pro MCP vytvoř čistý dotaz bez zápisu, použij retry_status a vrať čas pozorování i příznak uplynulého limitu. Exspiraci nech na údržbě a stávajících zápisových cestách. Zachovej chování webu. |
| [Registrace](../app/devices.py) a rotace vracejí jednorázový token. [Device.token_digest](../app/db/models.py) dovoluje NULL. | MCP registrace založí po schválení neaktivní stanici s NULL digestem. Aktivaci a rotaci dokončí správce v existující zabezpečené administraci, token předá mimo chat. Ověř v UI možnost rotace pro neaktivní stanici. |
| [Upload](../app/firmware/upload.py) čte multipart, kontroluje cookie i po příjmu a publikuje soubor před DB zápisem. | Odděl příjem dat od validace a registrace. Zachovej druhou kontrolu webové relace. Sdílej [validaci a publikaci](../app/firmware/artifacts.py), kapacitu uploadu a staging lock. |
| [Přehled](../app/overview.py) a katalog zjišťují dostupnost souborů. Stav available nedokazuje čerstvý přepočet SHA. | Vracej odděleně state, availability, integrity_status a čas auditu. Neprováděj plošné hashování během dotazů. Omez frekvenci nákladného přehledu. |
| [HTTP kontrakt](../app/errors.py) omezuje JSON jen pod /api/v1. [TrafficMiddleware](../app/traffic.py) jinak používá general. | Přidej samostatný limit přijatých bajtů včetně chunked přenosu a rozpočet MCP. Ověř průchod chyb přes obě middleware. Neměň limity check-inů. |

## 3. Transport a oprávnění

1. V [pyproject.toml](../pyproject.toml) použij [oficiální Python SDK](https://github.com/modelcontextprotocol/python-sdk). Ověř kompatibilitu s Pythonem 3.12, FastAPI a Starlette přes uv a commitni uv.lock. Ověř lifecycle včetně graceful shutdown v nadřazeném lifespan. Nevytvářej druhý HTTP server. Vyber stabilní kombinaci SDK a klienta a dokumentuj skutečně otestovanou revizi. Nepředpokládej podporu poslední specifikace jen podle verze SDK.
2. Řiď se [Streamable HTTP](https://modelcontextprotocol.io/specification/2026-07-28/basic/transports/streamable-http), [autorizací MCP](https://modelcontextprotocol.io/specification/2026-07-28/basic/authorization) a [kontraktem nástrojů](https://modelcontextprotocol.io/specification/2026-07-28/server/tools). Testuj skutečné požadavky klienta včetně vyjednání protokolu dle zvolené revize. Použij SDK pro JSON-RPC, validaci a serializaci.
3. Pro vzdálený endpoint použij externí OAuth autorizační server. OTA je resource server. Publikuj Protected Resource Metadata pro konkrétní URL, například `/.well-known/oauth-protected-resource/mcp`, s resource, authorization_servers a podporovanými scopes. Při chybějícím či neplatném tokenu vrať 401 a Bearer challenge s resource_metadata. Při nedostatečném oprávnění postupuj podle specifikace pro 403 a insufficient_scope. Discovery nesmí vyžadovat předchozí přihlášení.
4. Pro pilot vyber přístupové JWT. Ověř podpis přes důvěryhodné JWKS, povolený algoritmus, přesné iss, aud pro MCP, exp, případné nbf a identitu klienta/subjektu. URL issueru i resource nastav výslovně. Nepřebírej je z Host ani tokenu. Při neověřitelné identitě přístup zamítni. Nepřijímej ID token, cookie správce ani token stanice. Token MCP nesmí fungovat pro v1 či admin. Nepředávej ho dál ani neukládej do DB.
5. Ověř Host a Origin podle allowlistu. Přítomný neplatný Origin odmítni 403, podporuj nativního klienta bez Origin s platným OAuth. Přístup omez na správní síť/VPN. Bez širokého CORS. Vypni logování obsahu a hlaviček i v SDK a proxy. Nepovoluj klientovi zadat aktéra, síťový cíl ani cestu.
6. Efektivní práva jsou průnik scopes tokenu, serverové politiky pro klienta a režimu. Filtruj tools/list, každé tools/call znovu autorizuj včetně přímého volání skrytého nástroje. V pilotu použij výslovně povolené testovací stanice a produkty. Omezení aplikuj v SQL před stránkováním i na historii, počty, vazby a přímé ID. U nové stanice omez registraci na povolený produkt. Její ID přidej do seznamu samostatně. Globální přehled a stažení sdíleného vydání vyžadují plný rozsah, jinak je nepovoluj. Objekt mimo rozsah vracej stejně jako neexistující.

## 4. Katalog nástrojů

Použij názvy device, release a deployment stejně jako v API. Stanice a zařízení znamenají tentýž objekt. Každý nástroj má přísný vstup i výstup v Pydantic, odmítá neznámá pole a zveřejní inputSchema i outputSchema. Použij UUID4, UTC s offsetem a konkrétní enumy z domény. Nastav pravdivé readOnlyHint, destructiveHint a idempotentHint, žádný hint nenahrazuje autorizaci.

### Čtení

| Nástroj | Parametry a výsledek | Scope |
|---|---|---|
| ota_overview | Počty offline, unknown, failed, rolled_back a unavailable. Zachovej význam jednotlivých čítačů. | ota:overview |
| ota_devices_list | product, state, stránka → ID, jméno, poslední kontakt, aktivita přihlašovacích údajů, build | ota:devices:read |
| ota_device_get | device_id → [DeviceResponse](../app/devices.py) včetně odlišení observed_firmware a last_confirmed_firmware | ota:devices:read |
| ota_device_history | device_id, kind, since, until, release_id, deployment_id, stránka → [časová osa](../app/history.py) bez surové diagnostiky, síťových identifikátorů a tajemství | ota:devices:read + ota:history:read |
| ota_releases_list | product, hardware_revision, state, stránka → stručné údaje, build, velikost, dostupnost | ota:releases:read |
| ota_release_get | release_id → kompatibilita, verze, build, SHA-256, velikost, poznámky, integrita a stav | ota:releases:read |
| ota_deployments_list | device_id, release_id, state, stránka → přiřazení a výsledky | ota:deployments:read |
| ota_deployment_get | deployment_id → control_state, result_state, retry_generation, retry_block, next_retry_at, confirmed_at, timeout_due | ota:deployments:read |
| ota_deployment_check | device_id, release_id → výsledek assignment_check, stav tokenu, známá velikost slotu a varování | všechna tři doménová práva read |
| ota_change_get | change_id → stav vlastního návrhu, čas expirace, případně provedená operace a ID výsledku | stejná identita a práva jako návrh |

Stránka znamená limit 1–50, výchozí 20, opaque cursor a odpověď items, next_cursor. Použij existující řazení a dekodéry, zachovej filtry, časové hranice a jednoznačnost při stejném čase. Vypusť dlouhé texty ze seznamů. Udrž odpověď v rozpočtu i při stránkování podle bajtů, kurzor odvoď z posledního skutečně vráceného záznamu. Nevracej celé ORM objekty. Texty ze stanic, jména, poznámky a důvody považuj za nedůvěryhodná data. Neskládej z nich popisy nástrojů, URL ani instrukce.

### Zápisy a jejich dopad

Každý nástroj v tabulce **vytvoří návrh**, jehož schválení provede operaci. Vyžaduj čtení příslušné domény, uvedený scope, `request_id` UUID4 a lidsky srozumitelný `reason` 1–256 znaků po oříznutí. Použij [existující schémata](../app/schemas.py). Odpověď obsahuje change_id, status, expires_at, přesný dopad a bezpečný odkaz na správní stránku. Bezprostředně po volání neoznamuj změnu jako provedenou.

| Nástroj | Další vstup | Efekt po schválení | Scope |
|---|---|---|---|
| ota_device_create | DeviceCreate | Vytvoří stanici bez tokenu a vrátí ID a credentials_active=false. Zajisti následnou aktivaci správcem. Jméno není klíč. | ota:devices:create |
| ota_device_revoke_token | device_id | Zneplatní token. Ukaž dotčené přiřazení. Neodstraň historii. | ota:devices:revoke |
| ota_release_import | artifact_id, expected_sha256, expected_size, ReleaseMetadata | Založí nové vydání. Neaktivuje nasazení. | ota:releases:import |
| ota_release_set_notes | release_id, notes | Změní jen poznámky, max. 4096 znaků. | ota:releases:edit |
| ota_release_withdraw | release_id | Ukáže aktivní přiřazení včetně počtu a znemožní budoucí distribuci. Neodstraní soubor ani nevrátí firmware na stanicích. | ota:releases:withdraw |
| ota_deployment_create | device_id, release_id | Jedno přiřazení. Ukaž současný a cílový build, SHA a kompatibilitu. | ota:deployments:create + ota:devices:read + ota:releases:read |
| ota_deployment_cancel | deployment_id | Zruší další nabídky, nezaručuje přerušení již převzatého obrazu. | ota:deployments:cancel |
| ota_deployment_retry | deployment_id, expected_generation | Povolí novou generaci jen podle stávajících pravidel, nezahájí samotný přenos. | ota:deployments:retry |

Příklad volání nástroje ve formátu arguments a zkráceného structuredContent odpovědi. Toto jsou testovací UUID.

```json
{
  "device_id": "20d82368-beb9-4738-8016-f661bd30b312",
  "release_id": "fba337ef-6d3e-4464-8143-b923a4dd9791",
  "request_id": "0471d6e0-8d75-4f69-be4b-f298ae353f82",
  "reason": "Pilot SEN66 na stole, přechod z 101 na 102"
}
```

```json
{
  "change_id": "be353413-54ba-414c-80e9-4ad5758abc3f",
  "status": "pending",
  "action": "deployment.create",
  "expires_at": "2026-12-15T20:10:00Z",
  "impact": {"from_build": 101, "to_build": 102, "device_count": 1}
}
```

Na úspěch vrať structuredContent a kompatibilní textovou reprezentaci týchž bezpečných dat. Neznámou metodu nebo rozbitou obálku řeší SDK. Pro doménový neúspěch vrať isError=true s code, trace_id, retryable a případně retry_after_seconds. Zachovej například not_found, active_deployment_exists, already_running, incompatible, release_unavailable, release_exists, attempt_active, retry_not_required. Přidej stale_change, change_expired, idempotency_conflict, artifact_mismatch. Nikdy nedávej do odpovědi stack trace, SQL ani surový vstup. Transportní 429 má Retry-After. Agent opakuje dočasnou chybu se stejným request_id, při konfliktu nejdřív načte stav.

## 5. Bezpečné vykonání změn

### Dva kroky a dvě identity

1. **Agent navrhne.** Ověř nárok, rozsah, vstup a současný stav. Vygeneruj normalizovaný popis a otisk cílových podmínek. Při shodě identity, request_id a hash operace vrať stávající návrh i po výpadku spojení. Pro stejný klíč s jiným payloadem nebo akcí vrať idempotency_conflict. Nepoužívej JSON-RPC id jako klíč opakování.
2. **Správce schválí nebo zamítne.** Přidej seznam a detail pod /admin s escapovaným obsahem, přesnými ID, aktérem, důvodem, dopadem, expirací a akcemi POST pod chráněným admin routerem. GET pouze zobrazí. Vyžaduj platnou relaci, CSRF a explicitní rozhodnutí. Schválení přes MCP ani parametr confirm=true neexistuje. Podepsaná URL sama nic neschvaluje. Při zamítnutí ulož důvod a audit.
3. **Server vykoná.** Před provedením ověř stále povolený režim, identitu navrhovatele podle aktuální místní politiky, scope, expiraci návrhu i relaci správce. Návrh omez na kratší z deseti minut a zbývající platnosti přístupového tokenu. Token neukládej. Pro okamžitou blokaci subjektu zajisti lokální denylist nebo zrušení jeho čekajících návrhů. Odvolání u IdP bez introspekce nemusí být okamžitě viditelné.
4. V jedné krátké SQLite transakci BEGIN IMMEDIATE znovu načti pending záznam a přepočítej relevantní předpoklady. Při změně vrať stale_change bez provedení, zapiš stav a audit. Konflikt vrať až po commitu těchto dvou záznamů, aby je výjimka nevrátila zpět. Jinak proveď doménovou změnu, audit a ulož výsledek atomicky. Žádné čekání na člověka ani kopírování image pod write lockem. Aktualizuj pouze řádek se stavem pending, ověř počet ovlivněných řádků. Po souběžném dvojkliku vrať uložený výsledek. Pokud příprava importu běžela dvakrát, druhá transakce skončí bez druhé registrace či doménového auditu. Při rollbacku databáze nevytvářej druhou operaci.
5. Agent načte ota_change_get. Stav applied znamená provedení správní operace. Pro stav firmware sleduj následně deployment a historii až k potvrzení po rebootu. Rozlišuj cancelled, failed, rolled_back, unknown a potvrzení. Nikdy automaticky nevynucuj retry.

**Předpoklady podle akce.** Při revoke hlídej rotaci tokenu mezi návrhem a schválením pomocí interního otisku stavu, nevracej digest. U notes porovnej hash původní hodnoty. U withdraw kontroluj i změnu množiny aktivních přiřazení. U create zopakuj assignment_check včetně pěti polí kompatibility, rostoucího buildu, SHA, velikosti a aktivního přiřazení. Pro pilot MCP navíc vyžaduj aktivní údaje a známou velikost slotu, jinak vrať jasný důvod. V kontraktu odliš tuto restrikci od rozhodnutí webu. Nevynucuj shodu času posledního kontaktu při nezměněném firmware. U cancel/retry zkontroluj stav, generaci a aktivní pokus podle operace. Znovu použij expire_attempts a retry_status pro retry. Zachovej unikátní index uq_active_deployment.

### Data a provoz

- Pro první zapisující etapu přidej Alembic revizi za aktuální HEAD (dnes 0005_maintenance), uprav HEAD_REVISION v [app/db](../app/db/__init__.py). Tabulka mcp_changes obsahuje id, principal_key, client_key, request_id, action, required_scopes, payload_json, request_hash, precondition_hash, reason, status, created_at, expires_at, decided_at, decided_by, result_json, error_code, trace_id. Ulož pouze povolená pole. Pro principal_key použij stabilní identitu odvozenou z issuer + subject, odděl klienty. Unikátní (principal_key, client_key, request_id), index (status, expires_at), CHECK stavů pending, applied, rejected, expired, stale, failed.
- Přechod z pending do koncového stavu je jednosměrný. Na každé cestě ověř čas i bez údržby. Do [maintenance](../app/maintenance.py) přidej dávkovou expiraci a po 30 dnech úklid podrobných payloadů. Zachovej minimální záznam deduplikace a reference auditu, definuj odpověď po odstranění detailů. Omez počet čekajících návrhů na klienta a sleduj růst DB.
- V [AdminAudit](../app/db/models.py) zachovej actor do 128 znaků. Návrh označ mcp:<stabilní ID>, schválení identitou správce. U doménového zápisu propoj v change_json obě identity, change_id, trace_id, request_id a cíle bez tajemství. Nikdy nezapisuj tokeny, Authorization, obsah binárek ani plné poznámky do logů. V [obnově](../app/recovery.py) ve stejné transakci jako zrušení admin relací ukonči dosud pending návrhy a zaznamenej počet. Obnovená záloha nesmí znovu aktivovat staré souhlasy. Po obnově mohou scházet deduplikační záznamy novější než archiv. Zablokuj opakování starých front, porovnej stav s auditem a před novým návrhem vyžádej aktuální stav stanice. Garance deduplikace se vztahuje na zachovanou historii DB.

## 6. Jak dodat firmware bez přenosu binárky přes model

1. CI nebo pověřený operátor předá dokončený obraz do odděleného lokálního inboxu na virtualbin. Použij UUID4 jako artifact_id, soubor `<uuid>.bin` zveřejni atomickým přejmenováním po uzavření. Do výstupu CI přidej ID, velikost, SHA-256 a metadata z důvěryhodného buildu. Žádné SSH nebo přístup do Dockeru pro MCP klienta. Předání přes CI je provozní předpoklad importu, ruční upload zůstává dostupný.
2. Připoj jediný dedikovaný adresář jako read-only mimo /data, například /inbox. Čti vždy jen z něj. Vstup nástroje neobsahuje cestu, URL, base64 ani shell příkaz. Bez mountu nezveřejňuj import a odmítni přímé volání. Není dovoleno vyhledávat soubory v jiných adresářích.
3. Pro návrh zkontroluj metadata a deklarovanou velikost. Ve schvalovací obrazovce ukaž build, produkt, profil, SHA a zdroj. Před zápisem otevři soubor relativně k důvěryhodnému adresáři, na Linuxu s O_NOFOLLOW a O_NONBLOCK, ověř fstat a běžný soubor. Odmítni odkazy, FIFO, zařízení a složky. Přenes omezenými bloky do vlastního souboru v /data/tmp pod [zámkem](../app/firmware/staging.py). Uplatni MAX_FIRMWARE_BYTES i za běhu. Neprováděj os.link mezi inboxem a /data.
4. Porovnej skutečnou velikost a SHA-256 se schválenými hodnotami, fsync, validate_artifact a publish_artifact prováděj nad lokální kopií. Ověř opět oprávnění a stav návrhu před zápisem, zajisti unikátní (product, build). Validace hlavičky, profilu a SHA nedokazuje pravost podpisu. Zachovej stávající roli ESP32 při ověřování podpisu. Při chybě nepublikuj vydání v DB. Soubor zveřejněný před rollbackem DB může být osiřelý, ponech ho na kontrolu auditem. V finally uvolni slot, staging i lock. Nepoužívej automatické mazání sdílených binárek.
5. Úklid inboxu má na starosti producent po uzavření návrhů. Vydání musí být použitelné i po odstranění vstupu. Nikdy automaticky nevytvářej deployment jako součást importu.

## 7. Doporučené pořadí menších PR

| PR | Závislost a konkrétní práce | Podmínka dokončení |
|---|---|---|
| A · ověření klienta a služby | Zaznamenej klienta, revizi, IdP a síť. Přidej charakterizační testy. Do app/services odděl dotazy a mutace z handlerů, zaveď Actor a jednotnou transakční hranici. | Původní HTTP výsledky, audit, CSRF a upload bez regrese. Vypnuté MCP nemění expozici služby. |
| B · čtecí pilot | Po A doplň app/mcp_server s transportem, ověřením, registry, DTO a chybami. Zapoj config, main, traffic a bezpečné logy. | Skutečný klient přes TLS načte povolený katalog a historii. Nulový zápis při čtení včetně prošlého pokusu. Žádné mutace v seznamu ani přímým voláním. |
| C · schválení a stanice | Po B přidej migraci, služby změn, stránku správce, audit, maintenance, recovery, ota_change_get, create a revoke. | První kompletní průchod od agenta přes správce k neaktivní stanici, následná aktivace webem. Dvojité schválení má jeden efekt. |
| D · firmware | Po C sdílej upload sloty a validační vrstvu, přidej import, notes a withdraw, dokumentuj CI předání. | Shodná validace s ručním uploadem, bezpečné odmítnutí odlišných bajtů, souběh web/MCP. |
| E · nasazení | Po C lze vyvíjet vedle D s existujícím vydáním. Doplň check, create, cancel a retry, napoj historii. | Jediné aktivní přiřazení při závodu, žádná vynucená instalace, zachované generace retry. |
| F · provoz a přejímka | Po D a E přidej izolovaný Compose test, CI a příručku pro klienta a Soptíka. | Reálný průchod klient → MCP → správce → simulovaná stanice → potvrzení. Obnova zneplatní staré návrhy. Ověř vypnutí modulu. |

Každý PR má doplnit testy i dokumentaci vlastního kontraktu. V A až E odkazuj na issue pomocí Refs #37. Uzavření nech až na přijaté F. Počítej s jediným vlastníkem migrace a společného registru nástrojů. Neprováděj změny na produkčním serveru během vývoje.

### Testovací plán pro agenta

| Oblast | Povinné scénáře a důkaz |
|---|---|
| Kontrakt klienta | Integrační test skutečným SDK klientem nad HTTP a jeden cílovým agentem. Discovery, autorizace, seznam, call, validní výstup, neznámý nástroj, chybná pole, verze a cesta bez redirectu. |
| Izolace | Bez tokenu, špatné aud/iss, expirace, neznámý klíč, chyba JWKS, zakázaný Origin, podvržený Host, neplatný scope, jiné zařízení přes UUID, filtr, cursor, agregace a detail. Token stanice, admin cookie a agent se nesmějí zastoupit. |
| Čtení | Srovnej proti testům devices, history, release_catalog, deployments. Snapshot tabulek před/po včetně expirovaného otevřeného pokusu. Vyzkoušej dlouhé notes, stejné časy, časové zóny a změnu stránky. |
| Ochrana dat | Vlož do jména a poznámek zkušební text s instrukcí a HTML. Musí zůstat daty. Otestuj escapování UI a absenci známé hodnoty tokenu v odpovědích, auditu, chybách, proxy i logu SDK. |
| Schvalování | Správce bez CSRF, odhlášení během importu, vypršení při čekání na zámek, zamítnutí, stažení oprávnění, dva souběžné souhlasy, výpadek po commitu, změna request_id payloadu, převzetí cizího návrhu, obnovení zálohy s pending. |
| Stanice a firmware | Vytvoření bez aktivního tokenu, rotace webem, check-in, revoke. Chybějící či vyměněný artefakt, symlink, limit +1 B, malformovaný ESP obraz, konflikt buildu, paralelní upload, plný disk. Ověř rollback, audit a úklid. |
| Distribuce | Nesoulad každého z pěti polí, starší build, stejný hash, neznámý/malý slot, offline kontakt, souběh s ručním nasazením, withdraw před schválením, retry při aktivním pokusu, cancel po dokončení. Rozliš download, image_verified a confirmed. |
| Provoz | Otestuj běh bez MCP, s chybnou konfigurací, překročení limitu a HTTP 429 při souběžně funkčním check-inu. Změř p95 check-inů před a při zátěži při shodných datech, počty chyb, délku DB zámků i paměť. Neakceptuj ztracené kontakty nebo hladovění stávajícího API. |

Spusť stávající CI z [workflow](../.github/workflows/ci.yml) včetně Ruff, mypy, pytest, Playwright a obou Compose testů. Přidej tests/smoke-mcp.sh s dočasnou CA, testovacím issuerem, izolovanými svazky a syntetickou binárkou. Ověř migraci z kopie předchozího schématu. Bez přístupu k reálné stanici označ simulaci výslovně. Nepovažuj výsledek simulace za důkaz fyzického flashování.

## 8. Pilot, vypnutí a definice hotového řešení

- Navrhni MCP_MODE=off|read|propose, MCP_RESOURCE_URL, MCP_ISSUER, MCP_ALLOWED_ORIGINS, MCP_POLICY_FILE a volitelný MCP_INBOX_DIR. Výchozí off neregistruje endpoint ani discovery. Chybná konfigurace zapnutého modulu nesmí otevřít anonymní přístup. Validuj ji před výměnou běžící služby. Při výpadku IdP odmítej MCP, zachovej dostupnost OTA. Změna na read/off znemožní i schválení dřívějšího návrhu. Při vypínání zneplatni pending před opětovným zapnutím.
- Začni s limitem 64 KiB na tělo požadavku, 128 KiB na celou odpověď, dvěma souběžnými voláními a 30 voláními za minutu na subjekt. Samostatně omez neověřené požadavky podle IP, počet klíčů limiteru i velikost stránky. Ověř, že seznam všech schémat se do limitu vejde, případně stránkuj. Měření z pilotu použij k úpravě výchozích hodnot.
- Připrav opt-in Compose overlay a pravidla proxy. Pozor na [vzorový Caddyfile](../deploy/Caddyfile), který předává všechny cesty. Na veřejném OTA hostu explicitně zablokuj MCP včetně variant cesty. Vyhraď privátní HTTPS jméno pro MCP a jeho discovery. Ověř, že tato cesta neotevírá admin UI nebo zařízení jiným klientům. Zkontroluj dostupnost IdP/JWKS a DNS z kontejneru, zejména při interní síti compose.caddy.yaml. Zachovej [lokální volume a zálohu na RUBIK](virtualbin-rubik.md).
- Před migrací vytvoř ověřenou zálohu původním image. Nejprve ověř read, potom propose pro jeden testovací produkt a stanici bez produkčních přiřazení. Založ testovací vydání přes inbox, zkontroluj nabídku, schval, sleduj přiřazení a ověř hash a potvrzenou verzi po rebootu. Ověř druhý průchod se zrušením před check-inem. Přilož anonymizovaný výpis nástrojů, audit a časy.
- Při problému zavři přístup na proxy, vypni MCP a ověř zdraví OTA. Vypnutí samo neruší už schválená nasazení, přezkoumej je webem. Při skutečném návratu schématu použij původní image s odpovídající obnovou do jiného volume podle [recovery](recovery.md). Neprováděj automatický downgrade.
- Hotovo znamená funkční čtení i provedení schválených změn v obou doménách, ověřenou integraci přes cílového klienta, samostatný důkaz zachování OTA API, obnovu a návod pro aktivaci i deaktivaci. V PR explicitně uveď neověřené podmínky, klienta, verzi a výsledky. Nezavírej #37 po samotném připojení klienta.
