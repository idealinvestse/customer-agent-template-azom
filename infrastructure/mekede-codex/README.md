# Codex på azom.dk

**Syfte** är att låta ägaren ansluta sitt ChatGPT-konto från Produktstudion utan att installera något på datorn.

**Målgrupp** är Oscar och den som sköter Ubuntu-servern för azom.dk.

**Läs först** [Produktstudions handbok](../../wordpress-plugin/azom-mekede/README.md) och [WooCommerce-översikten](../../docs/WOO_WORDPRESS.md).

## Vad som ingår

Produktstudion 1.3.0 använder [Codex App Server](https://learn.chatgpt.com/docs/app-server) i Codex CLI [0.179.0](https://github.com/openai/codex/releases/tag/rust-v0.179.0). Codex äger inloggningen och förnyar den. WordPress hanterar valet av kontoanslutning och modell, budget, bildförslag och produktutkast. Inloggningen i terminalen under ett annat Linux-konto är separat.

| Del | Plats och åtkomst |
| --- | --- |
| Program och kontrakt | `/opt/azom-mekede-codex/`, ägs av root. `0.179.0/bin/codex` är den låsta körfilen. `empty/` är en tom, skrivskyddad arbetskatalog. |
| Lokal kontakt | Systemd öppnar `/run/azom-mekede-codex.sock` för `oscar:www-data`, läge 0660. Ingen TCP-port eller publik sökväg behövs. |
| Bindning till sajten | `/etc/azom-mekede-codex/bridge.key`, root 0400. En härledd nyckel signerar lokala anrop. Vid ändring av WordPress säkerhetsnycklar behöver den skapas om. |
| Konto | `/var/lib/azom-mekede-codex/`, enbart systemanvändaren `azmk-codex`, läge 0700. Katalogen innehåller känsliga uppgifter. Undanta den från vanliga exporter och oskyddade säkerhetskopior. |
| Tillfälliga filer | `/run/azom-mekede-codex/`, läge 0700. Varje körning får en egen katalog. Tjänsten skickar inga anropsdata till journalen. |

Endast den verifierade administratören `oscar` med användar-ID 1 på den enskilda sajten `https://azom.dk/` får ansluta och starta manuella jobb. Ägaren måste också ha rätt att hantera WooCommerce. För automatisk behandling krävs ett separat aktivt val, en giltig kontoanslutning och gränser. Vid nya installationer ska WordPress-identitet, domän och Linux-rättigheter kontrolleras för den aktuella butiken.

**Anslut med Codex** använder `account/login/start` med `chatgptDeviceCode`. Godkänn enbart den egna koden hos OpenAI och återgå till samma webbläsarflik inom 14 minuter. Det kan behövas ett aktivt val för [enhetsinloggning i ChatGPT](https://learn.chatgpt.com/docs/auth#login-on-headless-devices). Om försöket avbryts eller går ut tas den tillfälliga profilen bort. Kopiera aldrig Codex kontofiler, OAuth-värden eller engångskoder till WordPress, support eller loggar.

## Så fungerar bildjobbet

1. Ägaren väljer Codex som bildtjänst och sätter dags- och månadsgränser för bildförsök. Ett konto som Codex identifierar som gratis får använda textfunktionen om kontot har rätt till den. Bildgenerering spärras för det kontot. **Uppdatera modeller** kontrollerar kontot på nytt.
2. WordPress reserverar ett försök och skickar ett verifierat originalfoto till `image`. En ny, tillfällig Codex-process får en fast instruktion om en enda redigering med [det inbyggda bildverktyget](https://learn.chatgpt.com/docs/image-generation?surface=cli). Inga sökvägar, egna instruktioner eller API-nycklar följer med. Ingen körmiljö för kommandon väljs. Verktyget använder kontots Codex-kvot. Ett försök i journalen anger ett startat jobb. OpenAI mäter den faktiska förbrukningen.
3. Tjänsten returnerar ett slumpmässigt jobb-id direkt. Samma rad i WordPress-kön väntar som `image_wait` och hämtar resultatet med `image_result`. Tjänsten kontrollerar jobb-id, konto och modell. Nästa kökörning behöver varken skicka fotot igen eller göra en ny reservation. Även ett avbrutet försök räknas.
4. En bildkörning får ta högst fem minuter. Tjänsten behåller högst ett ohämtat resultat i minnet i högst en timme från start. Codex extra bildfil ligger under den tillfälliga körningskatalogen och rensas när processen avslutas. Vid omstart eller utgången väntetid kan jobbet behöva granskas och beställas på nytt av ägaren.
5. Endast en slutförd bildhändelse i rätt tråd och anrop accepteras. Resultatet måste innehålla en kvadratisk PNG, 512–2 048 pixlar per sida och högst 4 MiB. Servern läser aldrig en bild från en sökväg i ett modellsvar. WordPress kontrollerar formatet igen, rensar bilden och skapar en privat bilaga. Granska alltid produkten mot originalfotot. AI kan ha ändrat detaljer även vid en redigering.

## Kontrollera drift

Kör följande i en behörig terminal på azom.dk. Det sista kommandot förutsätter aktivt tillägg. Det läser lokal anslutningsstatus utan att starta inloggning eller ett modelljobb.

```bash
cd /var/www/azom.dk
/opt/azom-mekede-codex/0.179.0/bin/codex --version
systemctl is-enabled azom-mekede-codex.socket
systemctl is-active azom-mekede-codex.socket
wp --skip-themes --user=oscar eval 'echo Azom\Mekede\Codex::panel()["state"], PHP_EOL;'
wp --skip-themes azom-mekede status
```

Förväntat resultat är `codex-cli 0.179.0`, `enabled`, `active` och vanligtvis `disconnected` före inloggning eller `connected` efteråt. `pending` betyder att ägaren behöver slutföra försöket i ursprungsfliken. `offline` betyder att anslutningen inte kunde verifieras. Kontrollera tjänstens status, filrättigheter och sajtbindning. Vid `hidden` ska du kontrollera domän, användar-ID, behörigheter och multisite. En sparad anslutning är ingen garanti för återstående kvot. **Uppdatera modeller** kontrollerar kontot genom Codex.

## Återskapa tjänsten vid ett godkänt serverbyte

Utgå från Ubuntu 24.04 x86-64 med systemd, Python 3.12 och PHP 8.3 med mbstring. Kör som administratör från roten av en betrodd kopia av projektet. Kontrollera först att katalogerna och systemanvändaren nedan är lediga. Kommandona gäller en ny installation på just azom.dk. Ett befintligt konto får aldrig ersättas av installationsstegen.

1. Kör testerna i [WooCommerce-översikten](../../docs/WOO_WORDPRESS.md) på en lokal testmiljö. Granska den [officiella utgåvan](https://github.com/openai/codex/releases/tag/rust-v0.179.0) och lås paketets kontrollsumma. Lägg alla serverfiler utanför webbrotens katalog.
2. Installera program, tjänstefiler och kontrakt i ett nytt katalogträd. Programmet körs som en egen användare utan inloggningsskal.

```bash
set -eu
base=/opt/azom-mekede-codex
src=infrastructure/mekede-codex
test ! -e "$base"
test ! -e /etc/azom-mekede-codex
test ! -e /var/lib/azom-mekede-codex
test ! -e /etc/systemd/system/azom-mekede-codex.service
test ! -e /etc/systemd/system/azom-mekede-codex.socket
useradd --system --user-group --no-create-home --home-dir /var/lib/azom-mekede-codex --shell /usr/sbin/nologin azmk-codex
install -d -m 0755 "$base" "$base/0.179.0"
install -d -m 0555 "$base/empty"
curl -q --proto '=https' --proto-redir '=https' -fLsS -o "$base/package.tar.gz" https://github.com/openai/codex/releases/download/rust-v0.179.0/codex-package-x86_64-unknown-linux-musl.tar.gz
echo "415bdd1152999b6d54c36986fb8f0b6fcf0ed6dfd1fdeab6f3137273cf1eb3cf  $base/package.tar.gz" | sha256sum -c -
tar --no-same-owner -xzf "$base/package.tar.gz" -C "$base/0.179.0"
"$base/0.179.0/bin/codex" --version
install -m 0644 "$src/broker.py" "$src/codex_rpc.py" "$base/"
php "$src/contract.php" > "$base/contract.json"
chmod 0644 "$base/contract.json"
install -m 0644 "$src/azom-mekede-codex.service" "$src/azom-mekede-codex.socket" /etc/systemd/system/
systemd-analyze verify /etc/systemd/system/azom-mekede-codex.service /etc/systemd/system/azom-mekede-codex.socket
```

Kontrollera att SHA-256 godkänns och att versionsnumret stämmer. På azom.dk pekar också `/usr/local/bin/codex` på samma körfil. Tjänsten använder alltid den absoluta sökvägen.

3. Generera sajtbindningen lokalt med WordPress som webbplatsens ägare. Kör utan spårning av skalet. Nyckeln ska aldrig visas i terminalen. Vid byte av WordPress säkerhetsnycklar körs detta steg igen i ett godkänt underhållsfönster med tjänsten stoppad. Kontrollera behörigheterna efter bytet.

```bash
set -eu
set +x
cd /var/www/azom.dk
umask 077
install -d -m 0700 /etc/azom-mekede-codex
runuser -u oscar -- wp --no-color --skip-plugins --skip-themes eval 'if (home_url("/") !== "https://azom.dk/" || site_url("/") !== "https://azom.dk/" || get_current_blog_id() !== 1 || get_user_by("id",1)->user_login !== "oscar") { exit(42); } echo hash_hmac("sha256","azom-mekede/codex/v1/1/https://azom.dk/",wp_salt("secure_auth"));' > /etc/azom-mekede-codex/bridge.new
grep -qxE '[a-f0-9]{64}' /etc/azom-mekede-codex/bridge.new
chmod 0400 /etc/azom-mekede-codex/bridge.new
mv /etc/azom-mekede-codex/bridge.new /etc/azom-mekede-codex/bridge.key
systemctl daemon-reload
systemctl enable --now azom-mekede-codex.socket
systemctl start azom-mekede-codex.service
```

4. Installera motsvarande WordPress-paket. Kontrollera drift enligt ovan. Låt ägaren själv ansluta sitt konto.

## Uppdatering och avveckling

- Håll programversionen låst. Testa själva körfilen i en isolerad miljö före versionsbyte. Textjobb kräver en [isolerad verktygsuppsättning](https://github.com/openai/codex/blob/rust-v0.179.0/codex-rs/app-server-protocol/src/protocol/v2/thread.rs) utan verktyg. För bildjobb krävs en separat process eftersom detta läge även tar bort [bildverktyget](https://github.com/openai/codex/blob/rust-v0.179.0/codex-rs/ext/image-generation/src/tool.rs). Behåll operativsystemets begränsningar, tomma körmiljöer, avstängda exekveringsverktyg, skrivskydd och kontroll av varje verktygshändelse. Båda lägena kräver en tillfällig tråd utan ärvda instruktioner.
- Kontrollera att ingen inloggning eller bildkörning pågår före en omstart. Installera motsvarande version av `broker.py` och `codex_rpc.py` tillsammans före WordPress-paketet. Från och med 1.3.0 måste servern stödja både `image` och `image_result` för bildjobb med Codex.
- Om instruktioner eller schema i `AICopy` ändras ska du bygga om `contract.json` med `contract.php`. Ett avvikande kontrakt stoppar produktjobbet. Servern accepterar bara produktunderlag med noll till fyra bilder. Den accepterar inga egna instruktioner eller kommandon från WordPress.
- Stäng av AI och automatik, låt pågående jobb avslutas och koppla från kontot i Produktstudion före avveckling. Stäng därefter av enheterna med `systemctl disable --now azom-mekede-codex.socket` och `systemctl stop azom-mekede-codex.service`. Vid en återgång till äldre WordPress-kod måste du först byta bort Codex med AI avstängd och kontrollera att utkastspärren är aktiv.
