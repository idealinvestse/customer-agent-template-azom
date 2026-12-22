# Instruktioner för azom.dk

**Syfte**  
Drift och underhåll av den danska monteringsguiden och länkarna i Brugersupport.

**Målgrupp**  
Den som förvaltar Azoms danska WordPress-butik eller kontrollerar ett nytt tillbehör.

**Läs först**  
[Projektets aktuella läge](../../docs/CURRENT_STATE.md) och [WordPress-drift](../../docs/WORDPRESS_OPS.md).

## Så fungerar sidan

WordPress-sidan [Instruktioner](https://azom.dk/instruktioner/) ska ligga på toppnivån med sluggen `instruktioner` och kortkoden `[azom_instruktioner]`. Tillägget kräver PHP 8.1 med DOM och WordPress 6.9 eller senare. Det använder befintliga WordPress-tabeller och lokala skript.

Udesly-temat har flera kopior av samma sidfot i mallarna. Tillägget bearbetar bara den första kolumnen med rubriken BRUGERSUPPORT. Kontakt tas bort i den kolumnen. Instruktioner leder till den publicerade sidan. Downloads får ett ankare till nedladdningsavsnittet om det gamla målet fortfarande är `/setup-guide/`. Övriga kolumner och en eventuell ny adress för Downloads bevaras. En annan mallstruktur lämnas orörd om den inte kan identifieras.

Den danska sidans egna stilar och skript laddas endast på guiden. Sidhuvudet har kvar butikens varukorg. Den flytande kopian döljs på guiden för att lämna plats åt bockar och knappar. Sökningen arbetar lokalt. Guidens markeringar lagras i flikens `sessionStorage` per bil, produkt och enhetstyp. Delningslänkar använder valen `bil`, `vare` och `type`. De innehåller varken fritext, bockar eller kunduppgifter. Knappen för support kopierar en mall. Kunden väljer själv om den ska skickas.

## Hantera Instruktioner i WordPress

Öppna [Instruktioner i administrationen](https://azom.dk/wp-admin/admin.php?page=azom-instruktioner) med behörigheten `manage_options`. Panelen är svensk. Skriv innehållet som ska visas för kunder på danska.

- **Översikt** ger genvägar till avvikelser, produktval och kundsidan. Tryck på `/` för att söka en produkt, ett ämne eller en vy. Välj med piltangenterna och Enter.
- **Produkter** visar vilka guider kunderna kan hitta. Filtrera på exempelvis monteringsstopp, modellval eller saknat artikelnummer. Öppna en vara för att ändra guideval, bilprofil, extra kontrollpunkt eller offentlig PDF. Ändringar kräver även rätt att redigera produkten. Bekräfta resultatet med **Visa kundguide**.
- **Guider** låter dig förhandsgranska, publicera och granska varje ämne. Redigera rubrik, inledning, steg, tips och sökord. Bilder, källor, hänvisningar och säkerhetsvarningar styrs av grundmaterialet. Om grundmaterialet ändras visas det nya originalet tills du jämfört den pausade anpassningen och sparat igen. En ändrad guide behöver granskas på nytt. Standardintervallet för nästa granskning är 180 dagar.
- **Statistik** har 7, 30 eller 90 dagar, beroende på lagringstiden. Se sökningar som saknar träff, öppnade ämnen, omdömen, val av produkt och bil, checklistor och klick. CSV innehåller dag, händelse, kategorinyckel och antal. Tidszonen följer WordPress.
- **Länkar** kontrollerar lokala manualer och bilbilder när vyn öppnas. Välj en länk eller filtrera listan och välj **Testa urvalet**. WordPress hämtar en begränsad del av varje svar från en fördefinierad källa. HTTP 404 och 410 markeras som saknade. Vid nätfel eller blockering kan du öppna länken, kontrollera innehåll och modell och välja **Verifiera separat**. Det ursprungliga testresultatet står kvar. Bekräftelsen gäller i 30 dagar och upphör vid ett nytt test eller en ändrad adress.
- **Kontroller** samlar sidans publiceringsstatus, kortkod, sortiment, bilprofiler, hänvisningar, bilder, PDF-val, stopp, länkkontroller, ändrade guider och stöd för samtycke. Följ åtgärdslänken i den berörda raden.
- **Inställningar** styr rubrik, introduktion, sökfält, en till fyra genvägar, servicemeddelande, supportadress, produktlista, relaterade ämnen, minne för bockar, granskning, mätning, omdömen och lagringstid.
- **Historik** visar versioner och de senaste 30 ändringarna från panelen med tid och administratör. Tidigare inställningar och ämnestexter från samma tilläggsversion kan återställas med bekräftelse. Produktval ändras i produktvyn. Borttagna dagssummor kan inte återställas här.

Om någon annan har sparat en ny version, öppna den i en ny flik och jämför före nästa ändring. En spärrad bilvariant eller en skärm som kräver originalradion får aldrig ges steg för att ta ut radion.

### Mätning och lagring

- Mätning och omdömen är aktiverade i grundinställningarna. Webbläsaren och servern kräver uttryckligt tillstånd för statistik via WP Consent API och respekterar CookieYes, Do Not Track och Global Privacy Control. Inget skickas före samtycke. Vid återkallelse töms kön och omdömesknapparna försvinner. Administratörer och butikschefer får inget mätskript på den vanliga sidan.
- Tillägget räknar händelser och sparar endast summerade antal. Kund-ID, IP-adress, sökfraser, kontaktuppgifter, URL:er och orderuppgifter ingår inte i statistiken. Antal och klick kan inte användas som ett mått på unika personer eller bekräftade installationer. Tidigare besök räknas inte i efterhand.
- Den lokala POST-rutten `azom-guides/v1/count` tar emot tillåtna händelser med en tidsbegränsad signatur som är gemensam för sidan. Håll eventuell extern helsidescache kortare än ett dygn och rensa den när butiken ändrar inställningar. Undanta inloggade användare från publik cache.
- Inställningar, ändringshistorik och länkresultat ligger i `azig_controls_v1`, `azig_changes_v1` och `azig_link_checks_v1` i WordPress alternativtabell. Dagssummor använder `azig_totals_ÅÅÅÅMMDD`. Grundvärdet är 90 dagar. Gallring sker vid nästa panelbesök eller godkända statistikanrop. Kortare lagringstid kräver bekräftelse och gallrar genast. Exportera före radering. Avaktivering av tillägget bevarar inställningar och statistik.

## Hitta och dela instruktioner i version 3.0.1

- [Hitta kontakten](https://azom.dk/instruktioner/#stik) visar fem radiobaksidor. Välj den som stämmer med enheten, välj en av åtta funktioner och förstora bilden. Bokstäver och kontaktlägen gäller bara för den valda bilden.
- [Inställningar och bildguider](https://azom.dk/instruktioner/#opsaetning) innehåller 32 ämnen för kontakter, kameror, ljud, appar, system och husbil. Sök på ett symtom eller en meny. Kunden kan öppna ett ämne, dela länken och skriva ut det separat. Exempel är [kamerans tre signaler](https://azom.dk/instruktioner/#guide-bakkamera), [CAN-bus](https://azom.dk/instruktioner/#guide-can) och [XBO](https://azom.dk/instruktioner/#guide-xbo).
- [Manualer](https://azom.dk/instruktioner/#downloads) innehåller lokala kopior av Standard 2.0, PLUS, XBO och den äldre Standard, en länk till respektive original samt den ifyllbara checklistan. Kunden kan spara PDF-filen i förväg.
- Utan JavaScript renderar PHP direktlänkens anvisning eller varning. Förväxlade bil- och varuval, ogiltiga värden och dubbla parametrar ska blockera monteringen. En produkts enhetstyp har företräde framför ett manuellt typval i en länk. Om en bilvariant kräver en fråga eller ett stopp ska en länk till ett ämne aldrig gå runt det steget.

## Publicera och ändra en produkt

Guiden läser den publicerade WooCommerce-katalogen när någon öppnar sidan. Den behöver ingen schemalagd körning, AI-tjänst eller separat publicering av WordPress-inlägg. Den hämtar aktuella produktadresser och artikelnummer. Produktsidans **Vejledninger** eller Udesly-mallens **Se vejledning** leder till guidens produktval. En direktlänk som [exemplet för DAB+](https://azom.dk/instruktioner/?vare=3166#montering) använder produktens WordPress-ID. En egen länkmålsinställning i produktsidans mall bevaras.

1. Publicera produkten som synlig i både katalog och sökning. Ange beskrivande namn, kategori, modellvariant och gärna artikelnummer. I kategorierna `spillere` och `tilbehor` får även okända varianter en försiktig förberedelseguide. Andra avdelningar behöver en känd produkttyp eller ett uttryckligt val.
2. Öppna **AZOM · Instruktioner** i WordPress produktredigerare. **Automatisk** är förvalt. Om en vara behöver andra kontrollpunkter kan du själv välja vägledning och bilprofil, ange ett kort publikt råd eller välja **Vis ikke i Instruktioner**. Lagra aldrig kund- eller orderuppgifter här.
3. Ladda upp produkthandboken till WordPress mediebibliotek. En direktlänk i texten eller utdraget till en offentlig PDF under `/wp-content/uploads/` kan identifieras automatiskt. Använd ett filnamn som `MX4-manual.pdf` eller `DAB-vejledning.pdf`. Filen måste finnas lokalt och ha en giltig PDF-signatur. Lösenord, frågesträngar, externa adresser, dolda eller privata överordnade poster utesluts. Ett felaktigt manuellt länkmål ger en varning och tidigare sparat värde behålls. Öppna länken och kontrollera att filen är rätt för varianten.
4. Spara produkten och kontrollera kundvyn. Utkast, privata, dolda och lösenordsskyddade produkter samt kända mönster för frakt, individuella betalningar och specialbeställningar hoppas över. Använd dold synlighet för personliga betalningslänkar. Vid försäljningsstopp visas en varning utan monteringssteg. En eventuell extern helsidescache behöver ogiltigförklara guiden vid katalogändringar.

Vid leveransen matchade den danska katalogen 99 spelare, skärmar och speglar samt 35 tillbehör. Den sökbara varningen för en stoppad vara ingår i de 134 träffarna. Översikten visar de 133 övriga. Variationer hör till huvudprodukten. Antalen ändras med sortimentet.

## Underhålla granskade guider

Reglerna i `catalog-rules.php` och `catalog.php` väljer mellan granskade instruktioner. Produktens beskrivning kopieras inte som monteringssteg. Nya bilspecifika metoder, kabelscheman och specialfall behöver mänsklig kontroll. De 57 sökprofilerna omfattar bilfamiljer och fristående enheter. Flera produkter kan dela profil. Sökningen bekräftar aldrig att en produkt passar en viss bil.

1. Jämför ändrade varor med den danska produkttexten och tillverkarens aktuella monteringsunderlag. Kontrollera även avvikelser i de [norska](https://azom.no/product-sitemap.xml) och [svenska](https://azom.se/sitemap.xml) sortimenten. Ta inte med individuella betalningsposter eller frakt.
2. För en permanent granskad koppling innehåller `data/produkter.json` produkt-ID, kortnamn, variant och `originalTitle` med normaliserad originaltitel. Vid en titeländring omprövas kopplingen. Vanliga nya produkter behöver ingen redigering i JSON.
3. Granska `data/biler.json`. Fältet `terms` ger sökträffar. `checks` beskriver vad kunden behöver kontrollera. `refs` ska peka på granskade källor i `data/kilder.json`. Ange modellvariant, språk och PDF-sida. Bilder i den danska mediakatalogen öppnas i en dialog. Diagram från andra tillverkare är till för identifiering.
4. Vid försäljningsstopp ska profilen använda `hold` och visa hur kunden får hjälp. Verifiera särskilt VLX till XC60, skillnaden mellan Golf 7 och e-Golf och MMI-begränsningen för Audi RFX med artikelnummer 103017. Ändra säkerhetsval i `assets/guide.js` och motsvarande tester om en variant ändras.
5. Ändra åtgärdsstegen i `instructions.php` och `accessories.php` och håll checklistan i `assets/azom-tjekliste.pdf` aktuell. Om ordningen byts, byt även prefixet för kryssens lagringsnyckel. Höj tilläggets version och `VERSION` vid en ny leverans.
6. Förvalta ämnena i `data/vejledninger.json`. Behåll befintliga nycklar så att delade länkar fungerar. `terms` är sökord, `photos` och `links` hänvisar till bildtexter och källor och `see` länkar till andra ämnen. Kontrollera även genvägarna i `assets/guide.js`. För varje bild finns en WebP i full storlek och en med suffixet `-small`. Ändras en radiobaksida måste de åtta markeringarna i `handbook.php` kontrolleras på nytt.
7. Vid ändrade manualer, jämför originalet, uppdatera den lokala PDF-filen och rätta språk och sidantal. Läs [underlaget för de sex avsnitten](UNDERLAG.md) innan du ändrar ett omstritt kopplingsråd.

## Testa och återgå

Kör från projektroten i en lokal miljö med `AZOM_USE_MOCK=1`.

```sh
python -m pytest -q tests/wp/test_azom_instruktioner.py
php tests/wp/azom_instruktioner_smoke.php
php tests/wp/azom_instruktioner_catalog.php
php tests/wp/azom_instruktioner_console.php
```

Nio tester ska gå igenom. PHP-testerna ska skriva `Guide and footer checks passed`, `Catalogue checks passed` och `Dashboard checks passed`. Med Playwright och Chromium installerade kan du också köra `python tests/wp/azom_instruktioner_browser.py`. Ange vid behov sökvägar med `--php` och `--chromium`. Testet använder lokala filer och stoppar nätverksanrop. Kontrollera även sidfoten på startsida, produktsida och kontaktsida. Testa produktlänkar, bildvisning, direktlänkar till spärrade produkter, utskrift, mobil och tangentbordsstyrning.

För att återgå kan butikens administratör sätta sidan som utkast och avaktivera tillägget. Temats ursprungliga sidfot blir synlig igen. Återgången återställer också den gamla brutna länken till `/setup-guide/`. Varken temat eller produkterna behöver återställas.
