# Azom Kassa

Version 1.2.1 för Azoms Udesly-tema med klassisk WooCommerce-kassa. Administratören öppnar **Kassa** i WordPress. Inga nycklar eller kunduppgifter ska anges här. Aktivering ändrar inga betalmetoder, fraktzoner, skatter eller beställningar.

## Granska och spara

1. Börja i **Översikt**. Butikskontrollen visar avvikelser först. Klicka på rubriken för att öppna rätt inställning i en ny flik. Ladda om översikten när du har sparat dina ändringar i båda flikarna.
2. Under **Kundtexter** kan du filtrera på **Bara egna texter** och välja **Använd standard** för en enskild text. Att byta språk i redigeraren påverkar bara redigeringen och förhandsvisningen. Språket för Azoms kassatexter väljer du under **Översikt**.
3. Växla mellan exempelvyerna och prova **Visa mobilvy**. På telefonen tar **Tillbaka** dig från förhandsvisningen till fältet du arbetade med.
4. Klicka på antalet osparade ändringar för att jämföra varje nytt värde med det sparade. Klicka på fältnamnet för att redigera eller välj **Ångra** för en enskild ändring. **Ångra allt** kan göras om tills du ändrar ett nytt värde.
5. Välj **Spara ändringar** eller tryck **Ctrl+S** eller **⌘+S**. Alla flikar sparas tillsammans. Om någon redan har sparat en ny version finns ditt utkast kvar på skärmen. Kopiera det innan du laddar om sidan. Utan JavaScript fungerar det vanliga sparformuläret.

## När kunden ändrar varukorgen i en annan flik

Kassan använder WooCommerces vanliga uppdatering av orderöversikten när Azoms varukorg skickar en ändringssignal eller när kunden återvänder till en flik med ändrad varukorg. Kontrollera antal och total på nytt. Knappen **Prøv igen** hämtar en ny översikt efter ett avbrott. Den skickar aldrig ett köp. När sista varan tas bort och WooCommerce bekräftar att varukorgen är tom går kunden tillbaka till varukorgen. Vid en ogiltig säkerhetskontroll sköter WooCommerce återhämtningen.

I Azoms vanliga WooCommerce-formulär jämför servern en kontrollsumma av de visade varuraderna, rabattkoderna, leveransvalen, valutan och totalen med WooCommerces omräkning. Om de skiljer sig måste kunden granska ordern igen. Kustoms inbäddade formulär, expressköp, returer och betalning av befintliga order har egna flöden. Det går att ändra statusmeddelandena under **Kundtexter**.

## Ställ in kassan

- **Översikt** visar installerade betalmoduler, driftläge och en butikskontroll med genvägar till WooCommerce. En grön kontroll gäller den sparade inställningen. Kontrollera alltid verkliga leveransadresser och betalningar i testmiljön.
- **Butikskontrollen** matchar postnummer 1050, 3700, 8000 och 9000 mot aktiva fraktsätt. Den kontrollerar även prisvisningen och standardsatsen på 25 % för 1050. Kontrollera viktgränser, prisvillkor och enskilda varors momsklass separat. För Kustom 2.21 och senare kontrolleras att båda API-fälten är ifyllda i valt läge. Giltigheten kräver ett provköp i testbutiken.
- **Utseende** styr sidhuvud, steg, färg, hörn, täthet, produktbilder, artikelnummer och kundservice. Formuläret har en tydlig läsordning. På breda skärmar kan ordern visas bredvid formuläret. [Bakgrund om kassaformulär](https://baymard.com/research-articles/avoid-multi-column-forms).
- **Kundtexter** har sökning och separata utkast för danska och norska (bokmål). Töm ett fält för att få tillbaka standardtexten. WooCommerce, fältredigeraren och betaltjänsten styr sina egna översättningar, villkor och valideringar. Den importerade norska standardmeningen vid villkorskryssrutan visas på danska vid danskt språkval. Egna formuleringar och villkorslänken lämnas kvar.
- **Kustom Checkout** och **Klarna Payments** har egna designval. Förhandsvisningen är en illustration med exempeldata. Paletterna kan sparas som utkast. Slå på respektive val och spara för att skicka färger till nya och uppdaterade sessioner. Kontrasten kontrolleras när du sparar.
- **Test och drift** beskriver provköp och återställning. För att backa, avmarkera **Använd Azoms kassa** och spara eller inaktivera tillägget. Den gamla temamallen och dess skript återkommer då. Återställning av standardvärden tar bort egna texter och sätter på Azoms kassa igen. Betalinställningarna påverkas inte.

## Huvudspår för azom.dk

1. Kontrollera med [Kustom för WooCommerce](https://docs.kustom.co/partners/woocommerce/) att det danska avtalet täcker DKK och önskade betalmetoder, inklusive Klarna. Lägg separata testuppgifter i **WooCommerce → Inställningar → Betalningar → Kustom Checkout** i en isolerad testbutik. Följ [Krokedils konfiguration](https://docs.krokedil.com/kustom-checkout-for-woocommerce/setup-and-configuration/configuration/). Välj inbäddad kassa och sätt Kustom först i listan i testbutiken. Verifiera övriga betalalternativ.
2. Kontrollera gästköp, danska adresser, två decimaler, priser, moms, rabatter, frakt, villkor och vald integritetssida. Säkerställ ett giltigt fraktsätt per leveranszon även om [Kustom Shipping Assistant](https://docs.krokedil.com/kustom-checkout-for-woocommerce/setup-and-configuration/kustom-shipping-assistant/) ska användas. Tjänsten behöver separat konfiguration.
3. Prova vänster, höger eller staplad placering när orderöversikten finns utanför betalrutan. På mobil följer Kustom sin egen mall. [Kustoms designval](https://docs.kustom.co/checkout/checkout-options/) omfattar sju färger och hörnradie. Tillägget använder [Krokedils filter](https://docs.krokedil.com/kustom-checkout-for-woocommerce/customization/hooks-action-filter/) för enbart dessa alternativ i kassasessioner före order. Innehållet i leverantörens iframe och dess säkerhetssteg tillhör leverantören.
4. Kontrollera [orderhantering](https://docs.krokedil.com/kustom-checkout-for-woocommerce/setup-and-configuration/order-management/) före byte. Kustom har inbyggt stöd från 2.19.0. I 2.25.2 avbryts dess initiering om den separata modulen Klarna Order Management är laddad. Inventera äldre order och prova debitering, avbokning och återbetalning i testbutik innan någon modul stängs av.

## Alternativ med WooCommerces formulär

För [Klarna Payments](https://docs.klarna.com/platform/woocommerce/payments/klarna-payments-module/) behövs en separat integration. Kontrollera först om Klarna redan erbjuds inne i Kustom. Undvik dubbla val. Installera [Klarna för WooCommerce](https://wordpress.org/plugins/klarna-payments-for-woocommerce/) i testbutiken vid behov och följ [konfigurationen](https://docs.krokedil.com/klarna-for-woocommerce/setup-and-configuration/configuration/). Prova med WooCommerces formulär. Azom skickar vid eget val fyra [färgalternativ](https://docs.klarna.com/acquirer/klarna/api/payments/) för text, detaljer och ramar till kompatibla sessioner. Kontrollera vad den aktuella betalrutan tillämpar. [Expressköp](https://docs.klarna.com/platform/woocommerce/express-checkout/configure-and-styling/), [inloggning](https://docs.klarna.com/platform/woocommerce/sign-in-with-klarna/configure-and-styling/) och produktmeddelanden konfigureras separat hos leverantören.

## Kontroll före öppning

- Använd en avskild testbutik med testuppgifter och syntetiska kunder. Kontrollera HTTPS, permanenta länkar, [återanrop](https://docs.kustom.co/checkout/callbacks/) och undantag från sidcache för varukorg, kassa, orderbekräftelse och dynamiska anrop. Skydd, optimering och samtyckesverktyg måste fungera ihop med betalningen.
- Prova mobil, dator, tangentbord, gäst, olika adresser, inga fraktalternativ, kupong, ändrat antal, slutsåld vara, gratisorder, byte av betalsätt och omladdning. Kontrollera fokusordningen runt Kustoms dolda WooCommerce-formulär i en riktig session.
- Kör [testfall för betalning](https://docs.klarna.com/platform/woocommerce/resources/developer-tools/testing-payments/before-you-test/) för godkänd, nekad, väntande och avbruten betalning. Bekräfta exakt en order, rätt totalsumma, orderstatus, lager, kvitto och ett köpevent efter godkänt köp. Kontrollera upprepade återanrop samt [debitering och återbetalning](https://docs.klarna.com/platform/woocommerce/payments/post-purchase-management/). Vid fel, följ [Kustoms felsökning](https://docs.krokedil.com/kustom-checkout-for-woocommerce/troubleshooting/troubleshooting-the-checkout-flow/) eller [Klarnas felsökning](https://docs.klarna.com/platform/woocommerce/payments/troubleshooting/).
- Kontrollera aktuellt versionsstöd. Kustom 2.25.2 och Klarna 4.14.3 anger testning till WooCommerce 11.3.2 i sina tilläggsfiler. WooCommerce 11.4.1 behöver ett riktigt integrationstest. Aktivera betalning i produktion först efter godkända provköp med separat beslut och rätt produktionsuppgifter.

## Teknisk avgränsning

Vyn kör [WooCommerces kortkod](https://woocommerce.com/document/woocommerce-shortcodes/page-shortcodes/) en gång på sidmallen `page-checkout.php` som innehåller `udesly_wc_webflow_checkout(`. Den lämnar kassablock, orderbetalning, leverantörsreturer och kvittosidor till befintlig kod. På denna kassa kopplas temats modifiering av extrafält och PayPal-länk bort. WooCommerces ordinarie meddelanden och fraktrader används även vid uppdatering. [Kustoms mall](https://docs.krokedil.com/kustom-checkout-for-woocommerce/customization/checkout-page-template/) äger betalflödet. Färgfiltren gäller kompatibla sessioner när de är aktiverade, även vid AJAX.

Kör `python -m pytest -q -o addopts="" tests/wp/test_azom_checkout.py` från projektroten med PHP 8.1+ för fristående test av språk, länkar, avstängning, anropsfilter, returer och ändrade order. Node.js 20+ med jsdom 26 behövs för webbläsarhändelserna. Testerna gör inga nätverksanrop.

Kontrollera även två flikar i testbutiken. Ändra antal i varukorgen och återgå till kassan. Jämför orderöversikt, minikorg, frakt och belopp. Växla mellan betald order och gratisorder med en rabattkod. Kontrollera att rubrik, betalningsvarning och köpknapp uppdateras tillsammans. Prova avbruten uppdatering och därefter **Prøv igen**. Förhandsvisningen gissar ett startläge utifrån registrerade betalmetoder. En återanvänd betalningssession kan visa tidigare färger tills leverantören uppdaterar den.
