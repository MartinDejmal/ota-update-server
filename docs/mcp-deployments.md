# MCP E · Nasazení na jednu stanici

[Etapa E](https://github.com/MartinDejmal/ota-update-server/issues/43) pracuje s
[registrovanou stanicí](mcp-proposals.md) a [existujícím vydáním](mcp-releases.md).
Používá stejné schvalování a databázi jako etapa C. Výchozí režim je stále
`MCP_MODE=off`. Není potřeba nová migrace ani připojený inbox.

**Úspěšné schválení znamená provedení administrativního příkazu.** Instalaci
oznam jako úspěšnou až po přijetí odpovídajícího výsledku `confirmed` od zařízení.

## Oprávnění pro pilot

Nastav [OAuth a lokální politiku](mcp-read.md). Povol jen vybraný produkt
a ID testovací stanice. Potřebná oprávnění musí mít klient v politice i v tokenu.

| Nástroj | Režim | Potřebná oprávnění |
|---|---|---|
| `ota_deployment_check` | read nebo propose | `ota:devices:read`, `ota:releases:read`, `ota:deployments:read` |
| `ota_deployment_create` | propose | Všechna tři čtecí oprávnění a `ota:deployments:create` |
| `ota_deployment_cancel` | propose | `ota:deployments:read` a `ota:deployments:cancel` |
| `ota_deployment_retry` | propose | `ota:deployments:read` a `ota:deployments:retry` |

Pro historii přidej `ota:history:read` a `ota:devices:read`. Při rušení a opakování
jsou údaje o aktuálním a cílovém firmwaru v odpovědi MCP viditelné jen
s odpovídajícími čtecími právy. Detail na webu používá samostatnou relaci správce.

## Postup pro agenta a správce

1. Pomocí `ota_device_get` a `ota_release_get` ověř správnou stanici a vydání.
   Následující příklady používají ilustrační UUID. Nahraď je skutečnými hodnotami.
   Zavolej `ota_deployment_check` s těmito argumenty.

```json
{
  "device_id": "20d82368-beb9-4738-8016-f661bd30b312",
  "release_id": "fba337ef-6d3e-4464-8143-b923a4dd9791"
}
```

2. Pokračuj jen při `allowed=true`. Kontrola nic nerezervuje. Pole `web_reason`
   zachycuje překážku z běžného webového přiřazení. Pole `reason` zahrnuje
   i podmínky pilotu MCP. Při `credentials_inactive` musí správce aktivovat
   přístup stanice. Při `ota_slot_size_unknown` vyčkej na check-in s velikostí
   slotu. `incompatible` znamená nesoulad produktu, revize hardwaru, čipu,
   rozložení OTA či podpisového profilu, nedostatečnou kapacitu nebo příliš
   nízký build. Stejný SHA-256 vrací `already_running`. Při
   `release_unavailable` zkontroluj vydání a artefakt. Při
   `active_deployment_exists` načti stávající nasazení.
3. Předej `ota_deployment_create` právě jednu dvojici ID, nové UUID4 a důvod
   o délce 1 až 256 znaků. Nejprve ověř hlášený a cílový build a SHA-256.

```json
{
  "device_id": "20d82368-beb9-4738-8016-f661bd30b312",
  "release_id": "fba337ef-6d3e-4464-8143-b923a4dd9791",
  "request_id": "0471d6e0-8d75-4f69-be4b-f298ae353f82",
  "reason": "Pilot SEN66 na stole, přechod z buildu 101 na 102"
}
```

4. Předej správci `review_url` a `expires_at`. Správce zkontroluje stanici,
   vydání, kompatibilitu, velikost, oba buildy a hashe. Při schválení server
   znovu prověří stav. Nový kontakt se stejnými hodnotami návrh nezneplatní.
   Při souběhu s ručním přiřazením může vzniknout jen jedno aktivní nasazení.
5. Přes `ota_change_get` s `change_id` ověř stav. `pending` čeká na rozhodnutí.
   Po `applied` použij `result.id` jako `deployment_id`. Výsledek návrhu
   zachycuje okamžik schválení. Při ztrátě odpovědi zopakuj nezměněný požadavek
   se stejným `request_id`. U `stale` nebo `expired` nejprve znovu načti stav.
6. Zjisti aktuální výsledek přes `ota_deployment_get` s `deployment_id`.
   Pomocí `ota_device_history` s `device_id` a `deployment_id` dohledáš nabídky,
   pokusy a události. U spící meteostanice přizpůsob kontrolu intervalu buzení.

| Výsledek `result_state` | Jak ho vyhodnotit |
|---|---|
| `pending`, `offered` | Čeká na kontakt nebo dostala nabídku. Offline stav sám o sobě neznamená chybu. |
| `started`, `image_verified` | Pokus začal nebo zařízení ověřilo obraz. Čekej na výsledek po restartu. |
| `confirmed` | Stanice potvrdila cílový firmware. Ověř odpovídající pokus a `confirmed_at`. |
| `unknown` | Výsledek chybí. Prověř další kontakt a skutečně hlášený firmware. |
| `failed`, `rolled_back` | Pokus selhal nebo se stanice vrátila k předchozímu firmwaru. Prověř historii. |

## Zrušení a řízené opakování

Každá akce vyžaduje vlastní `request_id`, `reason` a nové schválení správce.

- Pro `ota_deployment_cancel` předej `deployment_id`. Zrušení zastaví další
  nabídky. Převzatý obraz už může běžet a pozdější potvrzení zůstane v historii.
  Proto sleduj zvlášť `control_state` a `result_state`. Dokončené nasazení
  nelze zrušit.
- **Nevynucuj opakování automaticky.** Zkontroluj `retry_block`, `next_retry_at`,
  `timeout_due` a historii. Při `retry_backoff` obvykle stačí vyčkat. Čtení
  samo neukončuje pokus po časovém limitu. Teprve na výslovný pokyn obsluhy
  předej `ota_deployment_retry` ID nasazení a `expected_generation` rovné
  aktuálnímu `retry_generation` včetně případné nuly. Schválení může zkrátit
  čekací lhůtu a povolí jednu novou generaci. Přenos zahájí až zařízení.
- Při `attempt_active` nebo `retry_not_required` další pokus nevynucuj.
  Změna generace, výsledku či podmínek během schvalování vyžaduje nové
  posouzení. Opakování stejného návrhu generaci podruhé nezvýší.

## Ověření

V testovacím prostředí spusť `uv run --locked pytest -q tests/test_deployment_check.py tests/test_deployment_changes.py tests/test_mcp_proposals.py tests/test_mcp_deployment_lifecycle.py`.
Simulace používají syntetická data. Před produkčním použitím ověř přihlášení
u skutečného poskytovatele, síťovou dostupnost a potvrzení po restartu na
jedné fyzické stanici s možností lokální obnovy.
