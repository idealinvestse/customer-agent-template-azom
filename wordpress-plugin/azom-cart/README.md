# Azom – Varukorg

Fristående WordPress-tillägg för WooCommerce och Azoms Udesly-tema. Kräver PHP 8.1 eller senare. Testat med WooCommerce 11.4.1. Tillägget använder varukorgssidan som WooCommerce har valt och behåller den befintliga kassan.

## Ställ in i WordPress

Öppna **Varukorg** i admin med behörigheten `manage_options`.

Använd menyn högst upp för att hoppa mellan sektioner och spara från valfri plats. **Ångra ändringar** återgår till värdena när sidan öppnades. Under **Texter** kan du söka på svenska fältnamn, standardtexter och egna formuleringar i båda språken. Sökningen ändrar aldrig butikens kundspråk. Ofullständiga och dubbla tillbehörskopplingar markeras före sparande.

Med automatisk uppdatering skickas snabba ändringar rad för rad. Ett klick på kassan inväntar bekräftade ändringar. Vid ett avvisat antal stannar kunden kvar. En borttagen rabattkod ger en varning och korgen kontrolleras på nytt.

1. Välj danska eller norska (bokmål) som kundspråk. Inställningarna är på svenska. Texterna sparas separat för varje språk. Lämna ett fält tomt för standardtext. Produktnamn, valutor och WooCommerces egna meddelanden följer butiken.
2. Välj standard eller kompakt layout, knappfärg, hörnradie och vad kunden ska se i varje rad. Förhandsvisningen använder en exempelprodukt. Växla till tom korg för att granska uppmaningen att fortsätta handla.
3. Välj direkt eller manuell uppdatering, ångra, rabattfält, orderöversikt på dator och fast kassarad på mobil. Kunden kan alltid ta bort en vara. Med skript avstängda sparas ändringar med vanliga formulär.
4. Kontrollera länkarna för butik, kontakt, leverans och köpvillkor. Välj en annan publicerad sida om du vill. Går leverans och villkor till samma sida visas en gemensam länk under översikten.
5. Koppla huvudprodukt till tillbehör med produktnamn eller ID. Ange högst 40 egna par och välj hur många som visas, från ett till fyra. De egna förslagen prioriteras före [WooCommerces korsförsäljningar](https://woocommerce.com/document/related-products-up-sells-and-cross-sells/). Kunden väljer själv efter att ha läst produktsidan. Redan valda, dolda, restnoterade eller slutsålda produkter filtreras bort. Avsnittet döljs när förslag saknas.
6. Klicka på **Spara ändringar**. En gammal flik eller ett avkortat formulär får inte skriva över nya inställningar.

**Frakt och moms** beräknas av WooCommerce. För en fysisk vara utan aktiv fraktmetod visas en preliminär summa med länk till leveransvillkoren om en sådan finns. Vid aktiv men ännu okänd frakt visas att priset beräknas i kassan. Först när samtliga paket har ett valt alternativ visas beloppet. Eventuell inkluderad moms kan specificeras om WooCommerce beräknar den. Inställningarna här ändrar aldrig priser, skattesatser eller fraktmetoder.

## Varför sidan ser ut så här

En granskning av `page-cart.php` i temat `azom-no-woocommerce-26-1-5` visade att mallen skriver ut en egen varukorg från rad 197. Vid tom korg visades två huvudrubriker (200 och 245). Priserna i 234–238 var svåra att skilja åt på mobil. Länkarna i 272, 287 och 295 gick till ett annat företags e-postadress respektive Webflow. Den nya vyn ersätter hela det avsnittet och använder butikens egna länkar.

- [Baymards användartester av antalreglage](https://baymard.com/research-articles/auto-update-users-quantity-changes) motiverar plus och minus, direkt inmatning och automatisk uppdatering.
- [Tydliga kostnader](https://baymard.com/blog/reduce-cart-abandonment) och [ett diskret rabattfält](https://baymard.com/blog/ecommerce-cro) ger orderöversikten dess upplägg.
- [Baymards studie om rekommendationer i korgen](https://baymard.com/research-articles/product-recommendations-cart) ligger bakom urvalet av tillbehör. Kontrollera alltid passformen före koppling.
- [W3C om statusmeddelanden](https://www.w3.org/WAI/WCAG22/Understanding/status-messages.html) ligger bakom återkopplingen när innehållet ändras.

## Drift och kontroll

- `azom-cart.php` och `shell.php` kontrollerar sidtypen och avgränsningen i källan och i den renderade mallen. Sidhuvud, sidfot, samtycke, befintliga WooCommerce-anrop och Minikorg hör till den befintliga sidan. Om mallen inte känns igen lämnas den kvar. Kontrollera efter temabyte att `#azc` förekommer exakt en gång på varukorgssidan.
- `includes/actions.php` använder WooCommerce-sessionen, WordPress nonce för formulärskydd, versionskontroll av korgen och WooCommerces lagergränser. Vid osäker anslutning erbjuds omladdning. Inget köp genomförs av tillägget. Undanta alltid varukorg och kassa från sidcache.
- Kontrollera med en testprodukt att antal, orderbelopp och minikorg följs åt. Testa felaktig kod, sista borttagna varan, ångra, en inaktuell flik, tangentbord och mobil. Kontrollera att länken till kassan är butikens ordinarie. Offlineproverna i projektet körs med `python -m pytest -q -o addopts="" tests/wp/test_azom_cart.py`.
- Stäng av **Använd Azoms varukorg** och spara för att återgå till temats tidigare vy. Alternativt kan hela tillägget inaktiveras under **Tillägg**. Varken varukorgen eller sparade inställningar raderas. Återställning i admin kräver separat bekräftelse och ersätter även egna texter och tillbehörskopplingar.
