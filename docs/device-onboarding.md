# Přidání ESP32 a ověření první nabídky

Cílem je dostat na jediné testovací zařízení nabídku správné binárky a zase ji zrušit. Firmware při testu používá režim `CHECK_ONLY` ze [zadání pro vývojáře](platformio-client.md). Nezapisuje do aplikačního slotu ani nerestartuje.

**Nejdřív ověřte nasazenou verzi.** Registrace a check-in vyžadují [etapu 3, PR #30](https://github.com/MartinDejmal/ota-update-server/pull/30). Samotná etapa 2 umí spravovat binárky. Po přihlášení otevřete `/api/v1/admin/openapi.json` a zkontrolujte cesty pro zařízení, přiřazení a check-in. V etapě 3 posílejte pouze `events: []`. Pro instalaci musí být nasazené a otestované také pokusy, download, události a retry z etapy 4 (#14–17).

## 1. Připravte dvojici obrazů

- Podle [README](../README.md) nastavte `PUBLIC_BASE_URL`, HTTPS proxy, databázi a správce. Ověřte `GET /health/ready` → 200 a z ESP32 dostupnost DNS, platný čas a důvěru v CA.
- Vyberte konkrétní desku a PlatformIO environment. Vytvořte výchozí aplikaci A s klientem a novější B pro stejnou variantu. Každou po sestavení archivujte zvlášť, další build přepíše `.pio/build/<env>/firmware.bin`. Pro první kontakt stačí A. Pro nabídku je nutná i B.
- Ke každé uložte commit, environment, číselný `build`, verzi z ESP app descriptoru, přesnou velikost a SHA-256 finálního aplikačního souboru po případném podpisu. Nepoužívejte sloučený flash image, bootloader, filesystem ani tabulku oddílů. A nemusí být v katalogu.
- Následující příklad předpokládá SEN66, A = 101 a B = 102. Identifikátory jsou návrh pro izolovaný test. `ab-c3-v1` použijte až po ověření tabulky. `lab-check-only` je označení testu bez aktivace. Pro ostrý provoz zaveďte samostatný profil se skutečným ověřovacím klíčem.

## 2. Zaregistrujte jeden fyzický kus

### Postup ve webové správě od etapy 5

1. Přihlaste se na `/admin/login`. V části **Stanice → Registrovat stanici** vyplňte jméno a pět polí kompatibility podle sestavení A. Minimální napětí ponechte prázdné, pokud deska baterii neměří.
2. Uložte zobrazený token přímo do zabezpečeného nástroje pro nastavení stanice. Po skrytí nebo obnovení stránky ho server znovu nevydá. Při ztrátě použijte **Vytvořit nový token** v detailu stanice. Ověřte první kontakt obrazu A podle kroku 3.
3. V části **Firmware → Nahrát vydání** zadejte stejný profil, vyšší build a přesnou verzi z obrazu B. Vyberte aplikační BIN. Po nahrání porovnejte SHA-256 a velikost s archivem. V detailu klikněte na **Přiřadit stanici**, vyberte testovací kus a potvrďte přiřazení.
4. V detailu stanice vyhledejte nabídku a zkontrolujte cílový build a hash v podrobnostech. V režimu CHECK_ONLY dál očekávejte pozorovaný build A. V části **Nasazení → Detail nasazení** vyplňte důvod a zvolte **Zrušit přiřazení**. Příští nový kontakt už nemá obsahovat nabídku.
5. U klienta v režimu INSTALL ověřujte výsledek podle hlášení stanice. Při chybě nejdřív prověřte příčinu, pak v detailu nasazení případně zvolte **Odblokovat pokus**. Odblokování na serveru neruší lokální blokaci vydání v ESP32.

### Alternativa přes API a simulátor

Pro simulaci na samostatné registraci použijte následující bloky v **jedné interaktivní relaci** Pythonu (`uv run python` v checkoutu serveru s vývojovými závislostmi). Běží na počítači správce. Použijte vlastní adresu, důvěryhodný terminál bez záznamu a vlastní údaje. Skript používá stejné přihlášení jako web. Nepředává heslo zařízení.

```python
import getpass, hashlib, json, re
from pathlib import Path
import httpx

base = "https://ota.example.cz"
admin = httpx.Client(base_url=base, timeout=30, follow_redirects=False)
page = admin.get("/admin/login").raise_for_status()
csrf = re.search(r'name="csrf_token" value="([^"]+)"', page.text)[1]
login = admin.post(
    "/admin/login",
    data={
        "username": input("Správce: "),
        "password": getpass.getpass(),
        "csrf_token": csrf,
    },
)
if login.status_code != 303:
    raise RuntimeError(f"Přihlášení selhalo ({login.status_code})")

headers = {"X-CSRF-Token": admin.cookies["__Host-ota_csrf"]}
api = "/api/v1/admin"
compat = dict(
    product="sharp-sen66",
    hardware_revision="c3-devkitm1-v1",
    chip="esp32c3",
    ota_layout="ab-c3-v1",
    signing_profile="lab-check-only",
)
device = (
    admin.post(f"{api}/devices", headers=headers, json={"name": "sen66-stul-01", **compat})
    .raise_for_status()
    .json()
)
device_id = device["id"]
print(device_id)
```

Odpověď 201 obsahuje `id` a **jednorázově zobrazený** `token`. Předejte `device.pop("token")` přímo zabezpečenému lokálnímu nástroji pro konfiguraci přes USB dle zadání klienta. Samotné volání `pop` v konzoli hodnotu vypíše. Dokud nástroj ve firmware chybí, lze ověřit API simulací níže. Znovu nespouštějte registraci téhož kusu. Při ztrátě odpovědi vyhledejte ID přes `GET /api/v1/admin/devices` a proveďte rotaci.

Pět hodnot z `compat` musí přesně odpovídat lokálnímu profilu FW i vydání. Použijte 1–64 znaků z `[A-Za-z0-9._-]`. Jméno je popisek. Identitu určuje token. Volitelný `min_ota_battery_mv` patří jen k zařízení s ověřeným měřením. Při nastaveném prahu server bez údaje o napětí vrátí `battery_unknown`, pod prahem `battery_low`. Lokální ochrana napájení platí vždy.

## 3. Ověřte výchozí stav

Nahrajte A přes USB po záloze dat. Uložte token a vazbu skutečně spuštěného slotu na hash A, zapněte `CHECK_ONLY`. Po prvním `POST /api/v1/check-in` očekávejte HTTP 200, `decision=no_assignment` a `ota=null`. Ověřte detail v relaci správce.

```python
def detail():
    return admin.get(f"{api}/devices/{device_id}").raise_for_status().json()


print(detail())
```

Zkontrolujte `last_seen_at`, `observed_firmware` (build a hash A) a `ota_slot_size` v bajtech. U nového kusu je `last_confirmed_firmware` stále null.

**Volitelná simulace bez desky** používá samostatnou testovací registraci místo fyzické stanice. Vytvoří skutečný záznam v historii. Před předáním tokenu spusťte následující blok nad archivem A. Kapacitu převezměte z rozložení jeho neaktivního slotu.

```python
from uuid import uuid4

a = Path("A.bin").read_bytes()
slot = int(input("Kapacita slotu v bajtech: "))


def simulate():
    body = {
        "request_id": str(uuid4()),
        "events": [],
        "ota_slot_size": slot,
        "firmware": {"build": 101, "sha256": hashlib.sha256(a).hexdigest()},
    }
    return (
        httpx.post(
            base + "/api/v1/check-in",
            json=body,
            timeout=5,
            headers={"Authorization": "Bearer " + device["token"]},
        )
        .raise_for_status()
        .json()
    )


print(simulate())
```

## 4. Nahrajte B a přiřaďte ji

Server porovnává `version` s popisem uvnitř ESP obrazu. Makro `FW_VERSION` zobrazované na displeji se může lišit. Níže se čte stejné pole prvního segmentu jako v [kontrole serveru](../app/firmware/artifacts.py). Pro každé vydání rezervujte jedinečnou dvojici produkt a build (1 až 2147483647), i napříč variantami produktu.

```python
b = Path("B.bin").read_bytes()
version = b[48:80].split(b"\0", 1)[0].decode("utf-8")
if not version or len(b) > detail()["ota_slot_size"]:
    raise ValueError("Chybí verze nebo obraz přesahuje slot")

metadata = {**compat, "build": 102, "version": version}
release = (
    admin.post(
        f"{api}/releases",
        headers=headers,
        files={
            "file": ("B.bin", b, "application/octet-stream"),
            "metadata": (None, json.dumps(metadata)),
        },
    )
    .raise_for_status()
    .json()
)
if (release["sha256"], release["size"]) != (hashlib.sha256(b).hexdigest(), len(b)):
    raise ValueError("Nesouhlasí uložený artefakt")

deployment = (
    admin.post(
        f"{api}/deployments",
        headers=headers,
        json={"device_id": device_id, "release_id": release["id"]},
    )
    .raise_for_status()
    .json()
)
print(release["id"], deployment["id"])
```

Obě operace vracejí 201. Upload sám nic nenabízí. Počkejte na další kontakt nebo v simulaci znovu zavolejte `print(simulate())`. Nové rozhodnutí vyžaduje nové UUID. Očekávejte `offered`, správná ID přiřazení a vydání, hash, velikost a build B. Stanice musí dál běžet na A. Nabídka platí 10 minut. Chybnou nabídku ihned zrušte.

## 5. Ukončete test

```python
cancel = admin.post(
    f"{api}/deployments/{deployment['id']}/cancel",
    headers=headers,
    json={"reason": "Konec testu nabídky"},
).raise_for_status()
```

Další nový kontakt musí vrátit `ota=null`. U simulátoru ještě odvolejte token pomocí `admin.post(f"{api}/devices/{device_id}/revoke-token", headers=headers).raise_for_status()` (204). U fyzického zařízení při výměně použijte `POST /api/v1/admin/devices/{id}/rotate-token` se stejnou CSRF hlavičkou, nový token uložte přes USB. Starý okamžitě přestává fungovat, historie zůstává.

```python
logout = admin.post("/admin/logout", data={"csrf_token": headers["X-CSRF-Token"]})
admin.close()
```

Ukončete interpret. Při chybě čtěte `error.code` a `trace_id`. Při 401 zkontrolujte token nebo relaci, při 403 obnovte přihlášení a CSRF, při 409 ověřte existující build, aktivní přiřazení a UUID, při 422 porovnejte metadata s obrazem a [API](api.md). Při výpadku po zápisu nejprve ověřte stav přes GET.
