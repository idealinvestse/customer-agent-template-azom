# Azom DK – bilder och rörelse

**Syfte**  
Beskriva vad tillägget ändrar i den danska butiken och hur man kontrollerar bilder, rörelse och återgång.

**Målgrupp**  
Oscar och Jonatan vid granskning och drift samt utvecklare som testar mot WordPress lokalt.

**Läs först**  
[Aktuellt läge](../../docs/CURRENT_STATE.md), [WordPress-drift](../../docs/WORDPRESS_OPS.md) och [staging och godkännande](../../docs/runbooks/wp-ops-staging-mirror.md).

## Omfattning

Version 1.2.2 är ett fristående tillägg för den danska butikens kundsidor. Tillägget kräver PHP 8.1 och WordPress 6.9 eller senare. Det använder [WordPress HTML-filter](https://developer.wordpress.org/reference/hooks/wp_template_enhancement_output_buffer/) och [HTML API](https://developer.wordpress.org/reference/classes/wp_html_tag_processor/).

Tillägget matchar temat `azom-no-woocommerce-26-1-5` på `azom.dk`, `www.azom.dk`, `staging.azom.dk` och `azomdk.staging.intelliserve.se`. Det gäller vanliga sidvisningar med GET. Admin, förhandsvisningar, konto, kassa, flöden, Ajax och JSON undantas. Tillägget gör inga egna anrop till leverantörer, lagrar inga personuppgifter och ändrar inga produkter, originalbilder, priser eller order.

## Inställningar i WordPress

Öppna [Inställningar → Bilder och rörelse](https://azom.dk/wp-admin/options-general.php?page=azom-dk-storefront) som administratör. Det finns 53 strömbrytare, 40 reglage med sifferfält och en meny för rörelsekurvan. Befintliga val från 1.1.0 läses in automatiskt. Informationskortens nya tidsreglage ärver den tidigare tiden för sidhuvudet.

- **Översikt** styr rörelse i hela tillägget. Ställ in speltid för dator från 992 px och för mindre skärmar separat. 80 % av 200 ms är 160 ms. Att stänga av en skärmklass pausar rörelser där. Rörelsekurvan har fyra lägen. Webflow har egna kurvor för meny och bildspel.
- **Sidtyper** styr rörelser på startsida, i katalog, på produkter, i instruktioner, i varukorgen och på övriga kundsidor. Minivarukorgen följer sidan där den öppnas. Temat och andra tillägg kan ha egna effekter.
- **Navigering**, **Kort och rullning**, **Galleri och guider** och **Varukorg** innehåller tider, avstånd, toning och styrka. Tider anges i millisekunder före justering för skärmstorlek. Väntetiden före laddningsindikatorn påverkas inte av speltid.
- **Bildladdning** styr bland annat WebP, breddgräns, förladdning och antal inledande kort som undantas från extra fördröjning i butiken. Huvudknappen för rörelse påverkar inte bildladdningen.
- **Förhandsvisning** visar 15 illustrerade exempel. Välj dator eller mobil och tryck på Spela. Mobilmeny använder alltid mobiltiden. När du byter exempel återgår panelen till tidigare skärmval. Tiderna avrundas till hela millisekunder efter skalning, precis som i butiken. Exemplen tar hänsyn till minskad rörelse oavsett sidtyp. På små skärmar öppnas förhandsvisningen och snabbvalen med varsin knapp.
- **Snabbval** justerar aktiva rörelsevärden. Avstängda reglage, bildval och val av sidtyper behålls. Välj mellan Diskret, Snabb, Mjuk och Standard. Panelen markerar ett snabbval bara när aktiva värden pekar ut en enda profil. Om alla jämförda reglage är avstängda visas ingen markering. Använd pilen vid en rad för att återställa just den inställningen.
- **Exportera JSON** sparar panelens aktuella val inklusive eventuella osparade värden. **Importera JSON** läser en export lokalt och kräver samma uppsättning reglage. Granska ändringarna med **Visa bara osparade**. **Släng utkast** återgår till de senast inlästa inställningarna.

**Spara ändringar** publicerar valen. **Ångra senaste sparningen** och **Återställ alla** sparar direkt efter bekräftelse. Kontrollerna kräver behörigheten manage_options, WordPress formulärskydd och en aktuell version av inställningarna. WordPress lagrar valen i azom_dk_storefront_controls och azom_dk_storefront_controls_previous. CSS och skript för panelen laddas enbart på administratörssidan.

## Vad kunden märker med standardvärden

- **Navigering.** I webbläsare med stöd för övergångar mellan dokument tonas innehållet över på 150 ms när bägge sidorna tillåter det. Menyn ligger kvar. Länkar, bakåtknapp och fokus behåller webbläsarens vanliga funktion. Mobilmenyn öppnas på 190 ms. På smala skärmar får ikonen för bilmärke en egen yta på 24 × 24 pixlar bredvid texten.
- **Startsida.** När `azom-dk-seo` redan förladdar bakgrunden behåller den ansvaret. Annars väljer skärmstorlek och pixeltäthet en läsbar lokal bakgrund i `uploads/2026/01/` på sida 3918. Förladdning och CSS använder samma villkor. Saknas en variant används närmaste större tillgängliga fil. Om originalet saknas eller är tomt behålls temats bakgrund.
- **Produktkort.** När WordPress erbjuder en bild med rätt proportioner vid 768 eller 1 024 pixlar behålls den även om storleksuppgiften för originalfilen är föråldrad. Med standardvärden används högst 1 024 pixlar i korten när den varianten finns. Produktens zoom behåller sin egen källa. Befintliga `srcset`, prioriterade bilder och uttryckliga val av direktladdning respekteras.
- **WebP.** På startsidan, i katalogen och på produktsidor använder korten befintliga, verifierade kopior från [Azom Produktsida](../azom-produktsida/README.md) när de finns. `<picture>` anger WebP som första val. Vanliga bildkandidater ligger kvar i `<img>`. Om en cachad sida pekar på en borttagen WebP-kopia kan webbläsaren välja om via reservbilden. Inga bilder skapas vid sidvisning.
- **Rullning.** Kort förblir synliga även vid snabb rullning. En kort rörelse på 6 px ersätter flera långa entréer. Bakgrunder längre ned laddas när området närmar sig skärmen. Om skriptet blockeras eller `IntersectionObserver` saknas visas bakgrunderna på vanligt sätt.
- **Första visningen.** Produkt- och guidesidan reserverar plats för sidhuvudet, 127 px till och med 991 px och 141 px på större skärmar. Efter start använder de sina egna mätningar. Guidens sökfält, snabbval och mobila enhetsväljare får plats innan de blir interaktiva. Om guidens skript inte startar återgår sidan till det statiska innehållet vid `DOMContentLoaded`.
- **Galleri och guide.** En ny bild tonas fram när den laddats. Vid fel på en responsiv variant försöker galleriet med originalkällan. Vid kvarstående fel finns en förklaring på danska. Guidens markering döljs när rätt diagram saknas och framhävs på plats vid byte av kontakt. Befintliga tillägg äger val, zoom, svep och tangentbord.
- **Minskad rörelse.** `prefers-reduced-motion: reduce` stänger av tilläggets rörelser. Webflows meny, sökning, vanliga länkar och andra kontroller behåller sin funktion.

## Begränsningar

Bildanpassningen använder de bilage-ID:n som WordPress och WooCommerce redan behandlar. Den gör en gemensam hämtning av metadata och skapar inga nya bildfiler. Om en bild saknar matchande metadata behålls källan. Ofullständiga storleksvarianter hoppas över. Äldre gallerier som bara byter `src` får ingen låst uppsättning bildkandidater. Kontrollera reglerna på nytt efter byte av tema, sid-ID eller bakgrund.

När Elementor stänger av WordPress ordinarie utmatningsfilter kontrollerar tillägget om butikens publika SEO-filter `AzomDK\Search\enhance` är registrerat. Då kan bilden och navigeringen behandlas även om ytterligare ett tillägg hanterar HTML-svaret. Vid strömmande svar utan SEO-filtret uteblir HTML-ändringarna. Kontrollera i sidkällan att `.nav02.w-nav` har `data-duration="190"` och att en enda förladdning för startbilden matchar skärmen. Tillägget laddas inte i Elementors redigeringsvy eller på felsidor med status 404.

## Lokal kontroll

Kör från projektroten i en miljö med projektberoenden, lokal WordPress- och PHP-miljö, Node.js samt Playwright med respektive webbläsare. Kommandona nedan använder bash. I PowerShell kan miljövariablerna sättas med `$env:AZOM_USE_MOCK = "1"`, `$env:AZOM_WP_SANDBOX = "1"` och `$env:PYTHONPATH = "skills"`.

```bash
export AZOM_USE_MOCK=1 AZOM_WP_SANDBOX=1 PYTHONPATH=skills
python -m pytest -q -o addopts="" tests/wp/test_azom_storefront.py
python tests/wp/azom_storefront_browser.py --engine chromium
python tests/wp/azom_storefront_browser.py --engine webkit
python tests/wp/azom_storefront_browser.py --engine firefox
```

Förväntat resultat är godkända tester utan överhoppade kontroller och 14 godkända bredder per motor. Webbläsartesterna levererar alla svar lokalt för `shop.test`, inklusive avsiktliga bildfel. De testar också minskad rörelse, avstängt eller fördröjt JavaScript, bildval, borttagna WebP-kopior, mobilmenyns marginaler, zoom, svep, tangentbord och dialoger.

## Godkännande och återgång

1. Verifiera den namngivna ändringen i sandlådan och matcha filernas SHA-256 mot det granskade paketet. Bekräfta webbplatsens värd, miljö och basversion. Om `azom-site-azom-dk` redan finns måste dess befintliga innehåll granskas och bevaras.
2. Följ [aktuell driftrutin](../../docs/CURRENT_STATE.md). Om servern kräver staging ska Jonatan eller Oscar först godkänna samma ändring på en [isolerad spegel](../../docs/runbooks/wp-ops-staging-mirror.md). Kontrollera slutadressen efter omdirigeringar. En värd som leder till produktion kan inte användas som testmiljö.
3. Kontrollera startsida, butik, kategori, äldre och ny produkt, instruktioner, kontakt, sidfot och varukorg. Kontrollera även att kontosidan och kassan saknar tilläggets resurser. Prova snabba bildbyten och tillbaka-knappen, långsamt nät, mobilmeny, tangentbord, minskad rörelse och bilder som returnerar 404.
4. Jämför samma skärm och cacheläge med och utan tillägget. Kontrollera en enda förladdad startbild, bildval via `currentSrc`, faktiska överförda byte, serverns svarstid, största synliga innehåll (LCP), layoutförskjutningar (CLS) och svar på interaktioner (INP). Bekräfta att betalningsmärken, meny och köpknappar syns direkt och går att använda.
5. Oscar godkänner den exakta produktionsändringen i driftverktyget. Vid ändrad SHA-256 krävs ny granskning. Kontrollera säkerhetskopian i Change Vault och Bridge före publiceringen och spara ändrings-ID:t. Följ de automatiska kontrollerna och upprepa kundkontrollerna som utloggad efter publicering.

## Publicerad version på azom.dk den 20 december 2026

Version 1.2.2 ersatte 1.2.1 via WordPress i mappen `azom-dk-motion-controls`. Mjuk var aktivt före och efter uppdateringen. Inget av de 53 valen ändrades. Vid byte av skärmbredd eller systemets rörelseinställning uppdateras både HTML och de tider som Webflow sparar för menyn och bildspelet. Datorläget börjar vid 992 px. Testa breddbyte åt båda håll utan omladdning och kontrollera att menyn fungerar även om sidan öppnades med minskad rörelse.

## Tidigare version den 19 december 2026

Version 1.2.1 använder samma WordPress-mapp som 1.1.0. Installationspaketet innehåller mappen azom-dk-motion-controls med PHP-startfilen azom-site-azom-dk.php. Den lokala källmappen heter azom-site-azom-dk. Den äldre, avstängda versionen 1.0.4 på servern ligger också i en mapp med det namnet. Kontrollera alltid den aktiva sökvägen före uppdatering. Det fristående tillägget installerades via WordPress. Ingen Change Vault-post skapades för den manuella installationen.

## Backa en aktivering

**För att återgå till 1.2.1** exporterar du först dagens val. Kontrollera att 1.2.2 är aktiv och att paketet `azom-dk-motion-controls-1.2.1.zip` har SHA-256 `7a33403b3c17b57467f922fcd3105ef28f7736330f471481bbf38dd9b50d44bd`. I WordPress väljer du **Tillägg → Lägg till tillägg → Ladda upp tillägg**. Kontrollera att samma tillägg jämförs i båda kolumnerna och att versionerna är 1.2.2 och 1.2.1. Välj **Replace current with uploaded**. Kontrollera aktiv version, sparade värden och utloggad butik. Båda versionerna använder samma inställningar. **Ångra senaste sparningen** gäller enbart inställningarna.

**För att återgå till 1.1.0** exporterar du först dagens val. Kontrollera att den installerade versionen fortfarande är 1.2.1. Under Tillägg → Lägg till tillägg laddar du upp det sparade paketet azom-dk-motion-controls-1.1.0.zip. Kontrollera SHA-256 26e5215dad10d8859f91292b944bc46c5da4076a61392bc59661affaffe50be6, samma mapp och samma namn. Välj att ersätta det befintliga tillägget. Kontrollera aktiv version och testa som utloggad. Den äldre versionen känner bara igen de ursprungliga 35 valen. Nya fält kan försvinna om man sparar i den äldre panelen.

**För att återgå till 1.0.4** öppnar du [Installerade tillägg](https://azom.dk/wp-admin/plugins.php). Aktivera först **Azom DK – Bilder och rörelse** 1.0.4 och avaktivera sedan **Azom DK – Bilder och rörelse med reglage**. Under överlappningen har den nya versionen företräde. Kontrollera att menyvärdet är 190 ms och att butikens stilmall har version 1.0.4. Låt databasen vara kvar.

**För att stänga av båda versionerna**

1. Öppna [Installerade tillägg på azom.dk](https://azom.dk/wp-admin/plugins.php?s=Azom+DK). Välj **Deactivate** (danska **Deaktiver**) på **Azom DK – Bilder och rörelse med reglage** och kontrollera att även **Azom DK – Bilder och rörelse** är inaktivt. Låt det separata danska söktillägget, WooCommerce och övriga tillägg vara aktiva.
2. Töm eventuell HTML-cache för de berörda sidorna. Kontrollera som utloggad att startsidan, butiken, produktgalleriet, instruktionerna och varukorgen fungerar. Sök i sidkällan efter `azom-dk-storefront`. Inga träffar ska finnas efter avaktivering. Tidigare bildval från SEO-tillägget ska finnas kvar.
3. Om administratören inte når tilläggssidan kan behörig driftansvarig stoppa presentationsändringen med `define('AZOM_DK_STOREFRONT_DISABLED', true);` i WordPress-konfigurationen innan WordPress startas. Kontrollera resultatet på samma sätt. Ta bort stoppet först efter ny granskning.

Tillägget skriver inga produkter, ordrar eller bilder. Vid en förstagångsinstallation räcker avaktivering för att återställa butikens föregående beteende. Vid ett versionsbyte via Bridge använder Oscar sparat ändrings-ID för att backa filerna i Change Vault. Kontrollera att filerna fortfarande matchar ändringen och att inga senare versioner skrivs över. En databasåterställning kan påverka nya köp och behövs inte för den här presentationsändringen.
