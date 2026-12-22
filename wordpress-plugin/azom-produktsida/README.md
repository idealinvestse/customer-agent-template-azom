# Azom Produktsida 1.5.3

**Syfte** – Utforma produktsidor i Azoms WooCommerce-butik och förhandsgranska dem före publicering.  
**Målgrupp** – Butiksansvariga som kan hantera WooCommerce och redigera produkterna samt utvecklare som underhåller tillägget.  
**Läs först** – [WordPress-drift](../../docs/WORDPRESS_OPS.md) och [driftmanual för staging](../../docs/runbooks/wp-ops-staging-mirror.md).

## Börja med en produkt

1. Öppna **[Produktsida](https://azom.dk/wp-admin/admin.php?page=azom-produktsida)** i WordPress vänstermeny. Sök på namn, artikelnummer eller id. [MX4 för VW, Skoda och Seat](https://azom.dk/wp-admin/admin.php?page=azom-produktsida&product_id=9464) är ett bra exempel med filmer, flera tillbehör och en lång billista.
2. Jämför layouter i **Förhandsvisa**. Redigeraren öppnar mobilvyn 390 × 844. Under **Skärm** kan du också välja 320 × 568, 360 × 740, 375 × 667, 412 × 915, surfplatta 768 × 1 024 eller dator med bredden 1 024 eller 1 366. Välj **Förstora** för mer utrymme. Återgå till **Aktuell inställning** för att se vilket val som gäller kunden.
3. Prova en layout för endast den valda varan under **Produkt**. Layouten för en produkt går före den första matchande kategorin i listan. Därefter gäller **Butik**. Välj **Ärv inställning** för att ta bort ett undantag. Ändringar under **Utseende** gäller alla varor som använder den layouten.
4. Redigera med danska eller norska som visningsspråk. Under **Butik** styr du vilken språkversion kunderna får. **Redigera språk** byter arbetsvy för redaktören. Katalogens ursprungliga texter, recensioner och valutainställningar ligger kvar. Administrationsvyn är på svenska.
5. Klicka på **Spara ändringar** när du är nöjd. Då sparas butikens val och den öppna produktens inställningar, inklusive båda språken. Öppna varan i butiken för att kontrollera hela sidan. Spara före produktbyte. Om en nyare version redan sparats behöver du läsa in den innan du fortsätter.

Förhandsvisningen använder den valda butikens produkt och tema. Den uppdateras av osparade ändringar och kan inte göra köp. Meny, sidfot, spårning, externa spelare och tredjepartsrecensioner är avstängda i förhandsvisningen. Markörer visar var omdömena hamnar. Testa själva bildspelet, variantval och köp i en testbutik.

Med **Visa skärmhöjd** reserverar de nya mobilvyerna ungefär samma utrymme för meny och brödsmulor som i den danska butiken. Se efter hur långt kunden kommer på första skärmen. Avmarkera för en längre arbetsyta. **Visa köprad** simulerar läget när kunden har skrollat förbi köpknappen. Att byta skärm eller exempel påverkar bara förhandsvisningen.

Under **Visa exempel** kan du granska ett särskilt steg. Prova först [MX4](https://azom.dk/wp-admin/admin.php?page=azom-produktsida&product_id=9464) i Fokus. Välj **Produktsida** för att återgå till hela sidan.

| Exempel | Vad du ser |
| --- | --- |
| Tillbehör i snabbvy | Bild, förklaring och köpval för det första tillbehöret med en snabbvy. På en enkel produkt ser du även vad ett exemplar och tillbehöret kostar tillsammans. |
| Granska och ändra val | Köpöversikten med upp till två tillbehör och reglage för antal när det är tillåtet. |
| Produktval i köpöversikten | Knappar för färg, modell eller typ. Prova [DNX](https://azom.dk/wp-admin/admin.php?page=azom-produktsida&product_id=7718), [RFX](https://azom.dk/wp-admin/admin.php?page=azom-produktsida&product_id=5037) eller [däcktrycksmonitorn](https://azom.dk/wp-admin/admin.php?page=azom-produktsida&product_id=3169). |
| Filtrerade tillbehör | En grupp på en produkt med minst fem tillbehör. I butiken är alla grupper synliga från början. |
| Tillval från produkttexten | Utdrag med genvägar till tillbehör från egenskaper och aktuellt DAB+-pris. |
| Bildvisare med förstoring | Första bilden, förstoringslägen och bläddring på vald skärmstorlek. |
| Produktbeskrivning | Innehållsmeny, text, modellistor och specifikationer i den valda bredden. Butikens extra ingress och länkar kan tillkomma på den publika sidan. |
| Kontroll av två kameraval | Utdrag ur tillbehörslistan med adapter, backkamera och en påminnelse för kunden. Prova på MX4. |
| Bilmodeller | Bilens modellista med eventuella anmärkningar och sökfält. |
| Min bil i Bilfinder | Ett exempel på genvägen från Bilfinders bilval. Kundens bil och Bilfinders varningar visas i butiken. |
| Köpknapp och delpriser | Huvudknapp, delpriser och summa för en enkel produkt med upp till två tillbehör. Kunden börjar alltid utan tillval. |
| Två exemplar | Styckpris och summa för en enkel produkt som går att köpa i två exemplar. Variantpriser visas i butiken efter att kunden valt variant. |
| Frakt och retur | Frågor och svar från butikens villkorssida. Om språket eller sidans struktur skiljer sig får du ett meddelande om det. |
| Efter tillägg i varukorgen | Bekräftelsens utseende för ett exemplar. I butiken hämtas antal, variant, val och tillbehör från den godkända varukorgshändelsen. |

## Välj utseende och köpväg

| Layout | Startläge | Passar när |
| --- | --- | --- |
| Fokus | Öppen tillbehörslista, passformshjälp och köprad på mobil | Kunden behöver kontrollera bilmodell och anslutningar. Förvalt på azom.dk. |
| Paket | Öppet bildrutnät och genväg till tillbehören | Kunden vill jämföra flera möjliga tillval. |
| Studio | Stor bild, filmer före beskrivningen och **Köp nu** | Kunden vill se produkten i användning. |
| Original | Butikens tidigare produktmall med dess egna knappar, flikar och texter | Du vill behålla det tidigare utseendet. Filtret för garantiuppgifter i listpunkter gäller även här. |

Under **Utseende** väljer du bland annat mobilens första vy, bilder, zoom, färg, hörn, rubrik, säljpunkter, lagerstatus, artikelnummer, knappar, antal, beskrivning, filmer, köprad, recensioner och relaterade produkter. De nya layouterna samlar produktfakta och synliga WooCommerce-attribut i **Beskrivelse**. Tillbehören kommer före de fullständiga kundomdömena.

**Köpknappar** kan väljas per layout eller produkt. Basen är WooCommerces varukorg. Lägg till passformshjälp, genväg till tillbehör eller **Köp nu**. Den sista vägen tar kunden till kassan efter ett godkänt varukorgsval. Varor som redan ligger i varukorgen följer med.

Under **Utseende → Tillbehör och köpöversikt** styr du genvägar, filter, korta förklaringar, snabbvyer och delpriser. **Köphjälp och snabbvyer** innehåller bland annat totalsumman vid antalsfältet, modellistan, genvägen från Bilfinder, ämnet på kontaktsidan, hjälp vid osäkra årtal, kabeltipsen för MX4, hjälpen vid saknade färgval och snabbvyn för frakt och retur.

## Anpassa mobilen

Välj layout under **Utseende → Redigera och förhandsvisa** och öppna **Mobil och köprad**. Ändringar i en layout gäller alla produkter som använder den. I Fokus är **Köp i fokus** förvalt för nya inställningar. Sparade val behålls. För den tidigare mobilvyn i Fokus väljer du **Namn, bild och köp**. Välj **Original** om du vill använda hela temats mall.

| Val | Vad kunden märker |
| --- | --- |
| Köp i fokus | Bilden anpassas till skärmhöjden. På korta skärmar kommer köpknappen före genvägarna. Passformsvarningar behåller sin plats före köpet. |
| Samla miniatyrerna | Kunden kan svepa mellan bilderna eller trycka på bildräknaren för att visa alla miniatyrer. Gäller i Köp i fokus med bildväljare. |
| Tillbehör före säljpunkter | Den öppna listan kommer tidigare på mobilen i Köp i fokus. På smala skärmar får namnet och förklaringen en egen rad ovanför pris och valknapp. |
| Genväg före köpknappen | När knappen ligger längre ner kan köpraden visa pris och en genväg. Synliga färgval och varningar får företräde. |
| Lägg i varukorgen från köpraden | Efter att kunden passerat köpknappen går det att lägga till varorna direkt. Saknas en variant eller är antalet ogiltigt får kunden hjälp att rätta valet. Avmarkera för enbart genvägar. |
| Knappar för färg och modell | Visar två till fyra enkla alternativ från Advanced Product Fields. Kunden kan välja direkt och använda piltangenter. Avmarkera för den vanliga vallistan. |
| Välj färg, modell eller typ i köpöversikten | Efter att kunden passerat köpknappen kan ett saknat val göras direkt från köpraden. När valet är gjort öppnar färg, modell, typ eller länken till valda tillbehör samma översikt. Att markera ett alternativ lägger inget i korgen. |

Köpraden visar beloppet för hela valet före frakt, även när delsumman under antalsfältet är avstängd. Den använder samma WooCommerce-formulär som den vanliga varukorgsknappen. **Köp nu** är ett separat val. Köpraden lämnar plats åt ordinarie köpknapp, öppna dialogrutor, kakval, textinmatning och andra produkter längst ner på sidan.

På korta mobilskärmar lämnar **Köp i fokus** utrymme för butikens genväg till kakinställningar. Förhandsvisningen reserverar motsvarande avstånd. När två modellknappar upprepar en automatisk underrubrik med samma bilmärke, modeller och årsintervall samlas uppgifterna i knapparna på korta skärmar. Modellkoderna finns kvar. En egen underrubrik under **Produkt → Produkttext och passform** syns alltid. Om modellknapparna är avstängda eller inte kan visas behålls den vanliga texten.

Under **Galleri och innehåll** kan du styra bildförstoring, tryck på bilden och den utökade bildvisaren separat. Den utökade visaren använder originalbilden. Tryck på en detalj eller välj 2× eller 3× och dra för att granska till exempel en kontakt. Välj 1× för att svepa till nästa foto. Piltangenterna byter bild eller flyttar den förstorade bilden när bildytan har fokus. Använd +, − eller 0 för att ändra förstoringen. Esc stänger. **Endast pilar och antal** döljer även miniatyrerna i bildvisaren. Stäng av utökad förstoring för att behålla den enkla visaren.

Den stora produktbilden använder WordPress bildstorlekar när sådana finns. Under **Färger och synlighet** kan du låta bilder på relaterade produkter vänta tills de närmar sig skärmen.

**Frakt och retur** hämtar på begäran de två första relevanta frågeavsnitten från [butikens villkorssida](https://azom.dk/terms-of-use/). Kunden kan läsa svaren utan att förlora valen på produktsidan. Endast text används. Om sidan är otillgänglig eller språket inte matchar visas en länk till hela sidan. En egen villkorsadress under **Butik → Butikslänkar** används som vanlig länk.

## Färg, modell och bekräftelse

Prova [DNX för Avensis](https://azom.dk/wp-admin/admin.php?page=azom-produktsida&product_id=7718) för ett obligatoriskt färgval, [RFX för Audi](https://azom.dk/wp-admin/admin.php?page=azom-produktsida&product_id=5037) för två modeller och [KLG](https://azom.dk/wp-admin/admin.php?page=azom-produktsida&product_id=3370) för WooCommerce-varianter. Knapparna behåller produktens befintliga alternativ och eventuella standardvärde. Det ordinarie fältet skickar valet till WooCommerce. Egna villkor och pristillägg får behålla sitt ordinarie fält. Vid särskilda prisfält i formuläret hanterar butiken priset och kunden får länkar till tillbehören. Ett tillbehör som kräver egna fält har alltid sin egen köpväg.

Produktval i köpöversikten kräver visning av delpriser och snabbvyn för val. Enkla vallistor kräver också knappar för färg och modell. Knapparna i översikten speglar en grupp med två till fyra kontrollerade alternativ. En WooCommerce-färg behöver en matchande, tillgänglig variant innan köpknappen kan aktiveras. Om alternativen har ändrats eller är mer komplexa används det ordinarie formuläret. När en vara saknar valbara tillbehör kan kunden fortfarande ändra en verifierad färg eller typ från köpraden.

Under **Utseende → Köphjälp och snabbvyer** finns två separata val.

- Visa antal och val i bekräftelsen efter tillägg. Bekräftelsen visas en gång på produktsidan. Den gäller varor som lagts i kundens korg och försvinner om motsvarande varurad saknas.
- Visa färg, modell och typ i minikorgen, varukorgen och kassan. Inställningen kompletterar nya varurader från produktsidans formulär med fasta val som kan verifieras mot katalogen. Den visar aldrig egna textfält, uppladdningar eller råa fältvärden. Befintliga etiketter undantas. De globala inställningarna i Advanced Product Fields påverkas inte.

**Kontroll → Olika färgnamn i text och köpval** visar kända skillnader mellan färgnamnen i katalogen och köpformuläret. Vid kontrollen den 18 december 2026 nämnde DNX för Avensis ”hvid/sølv” medan alternativen var ”Sort” och ”Grå/hvid”. Med färghjälpen på hänvisar de nya layouterna till köpknappen i stället för det avvikande påståendet. Verifiera benämningen innan du ändrar katalogen. DNT för Mazda 3 saknade däremot färgval och behöll sin kontaktlänk.

## Snabbare huvudbild på mobil

**Utseende → Galleri och innehåll** styr om layouten använder lättare kopior. Funktionen är på från början i Fokus, Paket och Studio. Första bilden använder tillgängliga WebP-kopior på skärmar upp till 900 CSS-pixlar. Webbläsaren väljer rätt storlek utifrån skärmens bredd och pixeltäthet. De andra bilderna, bildförstoringen och Original använder butikens vanliga filer.

Öppna **Produkt → Huvudbild på mobil** efter ett bildbyte. Välj **Skapa mobilbilder** för att förbereda de storlekar som finns i WordPress. Alla produkter som delar bilden får tillgång till kopiorna direkt. Ingen ändring av produkttext, bild i mediebiblioteket eller osparade layoutval görs. Du behöver rätt att redigera produkten och bilden samt ladda upp filer.

Kopiorna behåller pixelmåtten. Webbläsaren kan få olika format av samma bild. Endast kopior som blir minst 10 procent mindre används. Besökaren får ordinarie bild om en kopia saknas. Om en publicerad kopia inte kan läsas försöker galleriet en gång med WordPress bildlista.

## Tillbehör som kunden själv väljer

I **Utseende → Tillbehör och köpöversikt** finns sex knappar för att prova olika köplägen. De påverkar bara förhandsvisningen. Ställ in funktionen för varje layout och ändra danska eller norska knapptexter under **Texter**. Följande inställningar är på från början i Fokus, Paket och Studio. Original använder fortfarande temats egen produktsida.

1. **Pris i snabbvyn** visar summan före frakt om kunden lägger till tillbehöret. Öppnar kunden ett valt tillbehör visas i stället summan efter en eventuell borttagning. Summan tar hänsyn till antal, vald variant och övriga tillbehör. Den döljs när pris eller antal saknas.
2. **Märkning av tillval** förtydligar DAB+ och CarPlay / Android Auto vid rubriken när produktbeskrivningen uttryckligen anger tillval. Funktionen ändrar inga produktnamn eller beskrivningar i WooCommerce.
3. **Kameraråd** visas först när kunden valt både ny backkamera (201014) och adapter till originalkameran (201022). Kunden kan behålla båda. Rådet syns i listan och i köpöversikten.
4. **Text på huvudknappen** följer kundens tillval. Ställ in texterna under **Texter → Lägg i varukorg** och **Köp med tillbehör**.
5. **Köpöversikt** öppnas från länken vid köpknappen eller från köpraden. Kunden kan ta bort en rad, ångra den senaste borttagningen och ändra antalet huvudprodukter inom WooCommerces gränser. Vid behov leder knappen till det obligatoriska valet i formuläret. Stäng med krysset eller Esc för att fortsätta där du var. Med översikten avstängd går länken till delpriserna i listan.
6. **Filter efter behov** visas från fem tillbehör i minst två grupper. Ljud och mobil samlar DAB+, DSP och CarPlay. Kamera samlar kameror och adaptern för originalkamera. Övriga produkter har en egen grupp. Valda tillbehör behåller sin plats i summan vid filterbyte. Kunden ser hur många val som finns i andra grupper. En länk från modellistan kan visa en dold kabel igen.
7. **Tillval i texten** öppnar samma snabbvy från tillvalsmärkningen och DAB+-priset som från tillbehörslistan. Tillbehöret måste finnas bland de valbara varorna. Valet syns på både genvägen och varuraden. Det går att välja, ta bort och ångra utan att lämna beskrivningen.

Gemensamma tillbehör i översikten behöver **Välj och köp tillsammans** och visning av delpriser. Priset i snabbvyn och tillval i texten kräver gemensamt köp och snabbvy för tillbehör. Kamerarådet behöver bara gemensamt köp och båda tillbehören. Kontrollera alltid att de ryms under valt antal tillbehör.

### Välj vilka tillbehör som ska visas

- Välj öppen lista, öppet rutnät, hopfälld lista eller dölj. Ange ett tak mellan 1 och 12 bland de tillgängliga valen.
- Under **Produkt** kan du prioritera, sortera och utesluta artiklar eller styra hela listan manuellt. Automatik använder först dina val, därefter WooCommerces korsförsäljning och sist tillval som stöds av produkttexten. Under **Butik → Automatiska tillbehör** kan varje typ stängas av. Kontrollera alltid anslutning och bilmodell.
- Bara tillgängliga artiklar föreslås. Specialbeställningar och restorder filtreras bort från förslagen. Om Azom DK SEO är aktivt används även dess lista över enskilda betalningslänkar. Det skyddar mot äldre beställningar med vanliga artikelnamn. Själva länkarna påverkas inte. En trådbunden kamera är det automatiska kameravalet för DAX3. För vissa VW-, Skoda- och Seat-spelare anges när en adapter avser bilens originalkamera.
- Kunden väljer aktivt sina tillbehör. Vid gemensamt köp läggs **ett exemplar av varje valt tillbehör** till, även när kunden köper två spelare. Summan före frakt använder den valda varianten och antalet huvudprodukter. Slutbelopp, rabatter, frakt och lager avgörs i WooCommerce.
- I snabbvyn kan kunden välja eller ta bort ett tillbehör utan att lämna produktsidan. Med delpriser påslagna visar köpraden en genväg till valen. Kunden kan ta bort en rad i taget. Utan tillbehör visas totalsumman vid antalsfältet från två exemplar. Varor som WooCommerce begränsar till ett exemplar behåller sin gräns.
- För att ändra texten om exempelvis [DAB+](https://azom.dk/wp-admin/admin.php?page=azom-produktsida&product_id=3166), öppna själva tillbehöret. Under **Produkt → Produkttext och passform → När produkten visas som tillbehör** kan du skriva en kort rad och en längre förklaring per språk. Ändringen följer med på alla sidor där tillbehöret föreslås. Tomma fält använder tillgänglig standardtext. Om både förklaring och beskrivning saknas leder länken direkt till produkten.
- Välj separat snabbköp eller länk till varan om kunden behöver en annan köpväg. Artiklar som kräver mer information kan få en länk i stället för en separat köpknapp.

## Texter, filmer och kontroll

Öppna **Produkt → Produkttext och passform**. Ange kort namn, underrubrik, ingress, säljpunkter, passform, extra avsnitt eller en ersättande brödtext. Tomma fält använder butikens uppgifter. Använd `{namn}`, `{modell}`, `{passform}` och `{sku}` för att hämta uppgifter från varan. Förslagen bygger på befintlig produkttext. Egna beskrivningar är ren text med stycken. En egen beskrivning ersätter också eventuella automatiska kapitel och billistor. Använd ett extra avsnitt om du vill behålla dem.

**[Kontroll](https://azom.dk/wp-admin/admin.php?page=azom-produktsida#kontroll)** visar skilda garantitider i år, hämtade från WooCommerces korttext och beskrivning. Sök på modell, artikelnummer eller id. Jämför båda värdena direkt i listan. **Granska** öppnar WooCommerce i en ny flik. Kontrollera avtalsunderlag före eventuell rättning. Tillägget beslutar ingen garantitid och skriver aldrig om källtexterna. Listpunkter med garantilöften utesluts från presentationen. En varning visar berörda radnummer när du skriver egna säljpunkter. Löptext och villkorssidor behöver granskas separat.

- Långa beskrivningar kan få genvägar till bilmodeller, funktioner, specifikationer och förpackning. I identifierade billistor med minst fem rader kan kunden söka på exempelvis `VW Golf 2015`. Sökningen hanterar enskilda årsmodeller, intervall och öppna intervall som `2005+`. Samma sökning finns kvar när kunden växlar mellan snabbvyn och beskrivningen. En träff hjälper kunden att hitta rätt rad. Läs även eventuella adapterkrav.
- När Bilfinder redan visar **Min bil** kan kunden använda **Find min bil i listen**. Genvägen kräver att snabbvyn och sökningen är på, att Bilfinders uppgifter stämmer med bilvalet och att det finns en rad att visa. Bilfinders varningar är kvar. Kunden startar sökningen själv. Om kunden tar bort bilen i Bilfinder rensas den sökning som genvägen fyllde i. Produktsida lagrar inga egna bilval.
- **Kontroll → Bilmodeller utan slutår** uppmärksammar öppna årsintervall. Den 18 december 2026 var Ford Fiesta och Transit angivna som 2005+ på [REX](https://azom.dk/?post_type=product&p=3398) och Mazda 3/Axela som 2014+ på [DNT](https://azom.dk/?post_type=product&p=3371). Bilfinder visade bara respektive startår. Be om bekräftelse innan du utvidgar intervallen. Vid öppna årtal och uttryckliga krav på kontakt kan kunden följa en länk för att kontrollera årsmodellen.
- För frågor om passform kan kontaktsidan öppnas med ämnet **Bilkompatibilitet** valt. Kopplingen kräver Azom Kontakt och ordinarie sökväg `/contact/`. Endast ämnet läggs till i länken. Inget formulär skickas automatiskt. Om kunden exempelvis söker efter `Peugeot 307 2006` på [MX3](https://azom.dk/?post_type=product&p=9280) bevaras uppmaningen att kontakta butiken när uppgift om årsmodell saknas.
- Prova `Caddy 2015` och `Caddy 2018` på [MX4](https://azom.dk/?post_type=product&p=9464). Båda hittar modellen. För den senare visas en länk till det 52-poliga ISO-kablage som nämns för årsmodeller från 2017. Kunden behöver kontrollera bilens kontakt. Endast identifierade MX4-modeller med uppgift om kabeln får förslaget. Länken kräver att rätt artikel (#7272) finns i tillbehörslistan.
- **Kontroll → Färguppgifter utan variantval** visar produkter där texten hänvisar till en färg som kunden saknar möjlighet att välja. På nya layouter kan kunden få en länk till butiken för hjälp. Granska utförandena i WooCommerce innan du lägger in val. Vid kontrollen den 18 december gällde det [Mazda DNT](https://azom.dk/?post_type=product&p=3371). För [Toyota Avensis](https://azom.dk/?post_type=product&p=7718) finns ett obligatoriskt färgval i Advanced Product Fields. Granska den under **Olika färgnamn i text och köpval**.
- I **Kontroll** finns också dubbla variantval, gamla prisuppgifter och kända importerade länkar. Under **Utseende** styr du länkrättning och aktuellt DAB+-pris. Den senare inställningen gäller tydliga hänvisningar till 500 kr. eller 500 NOK i en dansk butik. Den använder artikel `201016` och döljer det gamla beloppet när artikeln inte kan köpas. Under **Butik → Butikslänkar** anger du lokala sökvägar och dansk kontaktadress för ramval på DNX.
- Under **Produkt** kan du lägga till, ersätta eller dölja filmer. Ange högst åtta YouTube-länkar eller video-id:n. Automatik kombinerar egna filmer, länkar i produkten och matchade filmer från azom.no utan dubbletter. Den fasta kopplingen kräver samma produkt-id och artikelnummer eller, när artikelnummer saknas, matchande modell. Kontrollera att filmen visar rätt utrustning. Vissa filmer är demonstrationer på andra modeller.
- När kunden väljer en film används YouTubes integritetsförbättrade inbäddning. Om butikens samtyckessignal nekar inbäddning fungerar länken till YouTube fortfarande. Inga spelare laddas vid första sidvisningen.

## Produktbeskrivning på dator

I **Fokus**, **Paket** och **Studio** ligger innehållsmenyn överst i beskrivningen och skrollar bort med rubriken. En eventuell ingress från Azom DK SEO och produkttexten får varsin rad med upp till 1 060 px bredd. Stycken har en egen gräns för radlängden. I **Original** styr temat fortfarande layouten.

Öppna **Utseende → Galleri och innehåll** och välj **Visa beskrivningen på dator**. Prova exempelvis [MX4](https://azom.dk/wp-admin/admin.php?page=azom-produktsida&product_id=9464) och välj **Förstora** för en större förhandsvisning. Byt skärm för att jämföra dator och mobil.

Från 901 px kan listor med minst sex bilmodeller, specifikationer eller delar i paketet visas i två spalter. Varje punkt hålls ihop. När kunden filtrerar bort modeller samlas sökträffarna i en spalt. Kryssa ur **Visa långa listor med bilmodeller, specifikationer och paketinnehåll i två spalter på dator** för en sammanhängande lista på alla skärmar. Inställningen är på från början och gäller per layout.

## Drift och återgång

Tillägget är byggt för Azoms Udesly-mall `single-product.php` med WooCommerce, WordPress 6.5 eller senare och PHP 8.1 eller senare. Installera mappen `azom-produktsida` under `wp-content/plugins` och aktivera tillägget. Det behåller butikens sidhuvud, sidfot, ordinarie köpformulär och strukturerade produktdata. Om mallens avgränsningar eller formulär saknas används temats version. Testa igen efter ändringar i temat, Wiser, Azom Instruktioner eller WooCommerce.

- **Ångra osparade ändringar** läser in den sparade versionen. **Återställ föregående version** byter tillbaka hela tilläggets inställningar, även produktspecifika val. WordPress-alternativen är `azom_produkt_v1` och `azom_produkt_v1_previous`.
- För att visa Original i hela butiken måste även layoutundantagen ärva butikens val. Inaktivering återgår direkt till hela temamallen, inklusive dess ursprungliga säljpunkter. Se över garantiflaggorna först.
- Den 18 december 2026 fick fyra danska färgvarianter kompletterande attribut efter kontroll mot den norska katalogen. KLG (#3370) fick `3385 Sort` och `3386 Grå/hvid`. MX90 (#3143) fick `3153 Sort` och `3154 Hvid`. De äldre svenska nycklarna behölls. Dessa WooCommerce-uppgifter är fristående från layoutinställningar. Säkerhetskopian `before-colour-fix.json` och versionspaketen finns i serverns privata katalog `azom-dk-backups/azom-produktsida-20261218-a1` utanför webbrot.
- Inför uppdateringen från 1.0.3 sparades den tidigare tilläggskoden, inställningarna och filkontrollsummorna i serverns privata katalog `azom-dk-backups/azom-produktsida-20261218-b1`. Den här uppdateringen ändrar presentationen. Den sparar inga nya produkttexter, variantuppgifter eller villkor i WooCommerce.
- Säkerhetskopian före mobiluppdateringen finns under `azom-dk-backups/azom-produktsida-20261218-mobile1` utanför webbrot. `pre-mobile.tar.gz` och `pre-mobile.sha256` avser 1.1.3 inklusive de senaste videokopplingarna för produkt 4629 och 4777. Inga nya produktuppgifter eller butiksvillkor sparades vid mobiluppdateringen.

Före bytet till 1.5.1 sparades den aktiva versionen 1.5.0 i `azom-dk-backups/azom-produktsida-20261218-desktop1/before.tar.gz` utanför webbrot. Kontrollsummor för tilläggets filer och sparade inställningar finns i samma katalog.

### Bilder och drift för 1.5.0

PHP med GD och WebP-stöd behövs för att skapa kopior. Knappen visas för lokala JPEG- eller PNG-filer med lämpliga storlekar i WordPress bildlista. Tillägget provar storlekar från 250 till 1 440 pixlars bredd. Källfiler mellan 8 KiB och 8 MiB med högst tre miljoner pixlar kan komprimeras. Varje kopia avkodas och verifieras innan den publiceras. Filerna ligger i katalogen `azom-produktsida` under WordPress uppladdningskatalog. Varken produktbesök eller förhandsvisningar skapar nya bilder.

Om filnamn, filstorlek eller ändringstid ändras används den vanliga bilden tills en ny kopia finns. Vid borttagning av en mediefil rensas tilläggets kopior för samma bild-id. Vid återgång till tidigare layout eller tilläggsversion kan kopiorna ligga kvar.

Den privata säkerhetskopian `azom-produktsida-20261218-mobile2` finns utanför webbrot. `before.tar.gz` innehåller Produktsida 1.3.1 och `minicart/before.tar.gz` innehåller Minikorg 1.1.0. Filkontrollsummor finns bredvid kopiorna. `sources.sha256` och `pictures.sha256` gäller källfilerna respektive WebP-kopiorna. Kontrollera alltid senare ändringar innan en eventuell återgång.

## Verifiering

Kör `python -m pytest -q tests/wp/test_azom_produktsida.py -o addopts=""` från projektroten. Använd PHP 8.1+ med GD och WebP, Node.js 20+ och jsdom 26 för samtliga tester. Kontrollera att testerna körs och inte hoppas över. PHP-testet provar bland annat 24 kombinationer av nya layouter, språk och knappar. Bildtestet använder syntetiska bilder och kontrollerar bland annat transparens, storlek, byte av källa och rensning. DOM-testet provar köpval, varianter, antal, pris, galleri, modellsökning, omdömen, filmval, köprad, dubbla tryck, återgång till sidan och inläsning av fraktvillkor.

Vid kontrollen 18 december 2026 fanns 142 produkter i redigeraren, 56 med motstridiga garantitider och 97 med gamla DAB+-belopp. Alla 99 spelare hade förslag på tillbehör. 91 hade igenkända modellistor, varav 28 med sökfält. På sju MX4-produkter fanns totalt 13 hänvisningar till ISO-kabeln. 98 produkter hade tillsammans 190 kopplingar till 12 unika filmer. Det är en ögonblicksbild av azom.dk. Vid ny driftsättning bör du testa en enkel spelare, en vara med färgval, en slutsåld vara, ett tillbehör och en lång billista. Testa varukorg och kassa med isolerade testdata.

### Datorvy och förhandsvisning i 1.5.3

Den 18 december 2026 jämfördes beskrivningarnas HTML före och efter uppdateringen i en isolerad rendering av 142 publicerade produkter som använder tillägget. Innehållet var oförändrat och alla 570 lokala länkar i innehållsmenyerna hade ett mål. Kontrollsummorna för båda sparade inställningarna var oförändrade.

På azom.dk provades 12 produkter vid 320, 390, 768, 900, 901, 960, 1 024, 1 152, 1 280, 1 366, 1 440 och 1 920 px som utloggad besökare. Samtliga 144 kombinationer klarade kontrollerna av sidbredd och skrollning genom beskrivningen. På MX4 var läsytan 1 060 px vid skärmbredden 1 440 px. Alla 15 lägen under **Visa exempel** laddade i redigeraren för samma produkt. Inga ändringar sparades i redigeraren.

Kontrollera även i butiken som utloggad. Azom DK SEO kan lägga till en ingress före `<div class="azp-copy-body">`. Den ska få en egen rad. På [MX4](https://azom.dk/?post_type=product&p=9464#azp-description) ska innehållsmenyn skrolla bort och lämna hela texten synlig. Prova sökningen `Caddy 2018` och rensa den igen. På [DAB+-tillbehöret](https://azom.dk/?post_type=product&p=3166#azp-reviews) ska betyg och recensionsknapp rymmas i samma ruta när fönstret ändrar storlek.

Testa **Visa beskrivningen på dator** som inloggad redaktör. Kontrollera även att hela sidan visas när du byter tillbaka till **Produktsida**. Förhandsvisningen kodar HTML-taggar med `JSON_HEX_TAG` under överföringen. Det förhindrar att butikens filter för kakmedgivande lägger till skript i JSON-svaret. Webbläsaren avkodar svaret till en isolerad förhandsvisning.

### Mobil och köp på azom.dk med version 1.5.0

Den 18 december 2026 kontrollerades 142 publicerade produkter via WordPress. I 18 fall användes hela produktmallen, bland annat för varorna med produktval. Övriga produkter kontrollerades med tilläggets renderare och ett testformulär. Kontrollen omfattade 381 förhandsvisningar, 97 produkter med filter, 96 med tillval i texten och tio med produktval i köpöversikten. Inga tillbehör var förvalda. De 56 avvikande garantitiderna låg kvar för granskning. Inga garantilöften hittades i säljpunkterna.

På azom.dk klarade 32 produkter 13 skärmstorlekar i Chromium, WebKit och Firefox. Alla 1 248 kombinationer passerade. Kontrollen omfattade bland annat sidbredd, tryckytor, öppna tillbehör före omdömen och slutsålda produkter. Vid 966 tillfällen syntes den fasta köpraden efter skroll. Ett tryck mitt på knappen träffade då rätt kontroll. Även 123 interaktionskontroller och 90 bildkontroller passerade, inklusive ett simulerat nätverksfel för mobilbilden. Testerna använde simulerade skärmar och pekinmatning. Fysiska telefoner ingick inte.

I testbutiken provades 60 kombinationer av layout, språk, exempel och behörigheter. I den svenska redigeraren provades också bildknappen, avstängda funktioner, sparande, avvisning av en gammal version och återställning efter uppgradering. På azom.dk användes WP-CLI för att kontrollera redigeraren och förhandsvisningen utan att spara nya inställningar.

De 142 produkterna använder 125 olika huvudbilder. 553 mindre bildfiler skapades och verifierades. Åtta prövade storlekar behöll sin vanliga fil. I Chromium vid 390 CSS-pixlar och dubbel pixeltäthet hämtades en huvudbild på MX4. Bildfilen gick från 440 953 till 55 246 byte. Det är filstorleken för den bild som valdes i just detta test. Laddtid och konvertering i verklig trafik har inte mätts.

För godkända lästester på azom.dk används Node.js och `playwright-core` med motsvarande webbläsare installerade. Vid kontrollen användes version 1.55.1. Testet kräver ett aktivt val av webbplats och tilläggsversion och startar i en tom webbläsarprofil. Det gör inga varukorgsskrivningar. Ersätt `chromium` med `webkit` eller `firefox` för övriga webbläsarmotorer.

```bash
node tests/wp/azom_produktsida_browser.cjs --live-azom-dk chromium 1.5.0 9464,3370,3143,3398,3371,7718,9280,3393,7206,6717,3166,3449,4777,11022,5037,4629,3469,7272,4584,6168,6132,3174,4685,10236,3369,6516,3334,3264,3169,3195,3158,3191 layout
node tests/wp/azom_produktsida_browser.cjs --live-azom-dk chromium 1.5.0 9464,3334,3370,7718,3143,3169,6717,5037,6516,3398,3369,3264 touch
node tests/wp/azom_produktsida_browser.cjs --live-azom-dk chromium 1.5.0 9464,3370,5037,7718,3394,3449,3143 images
node tests/wp/azom_produktsida_browser.cjs --live-azom-dk chromium 1.5.0 9464,7718,5037 fallback
```

Varukorgstesterna kördes separat på azom.dk. Varje test började med en tom gästkorg. Efter kontroll av produktsidan, minikorgen, varukorgen och kassan tömdes den och kontrollerades igen. Ingen beställning skickades. Beloppen är varusummor inklusive moms vid testtillfället.

| Vara | Kontroll på mobil | DKK |
| --- | --- | ---: |
| MX4 (#9464) | Välj CarPlay, filtrera på kamera, välj DAB+ från beskrivningen, ta bort CarPlay och ångra. | 5 007 |
| KLG (#3370) | Välj Grå/hvid och DAB+. Kontrollera variant 3386 och en tydlig färgetikett i minikorgen. | 3 898 |
| DNX (#7718) | Välj DAB+ före Grå/hvid via köpöversikten. | 3 318 |
| RFX (#5037) | Byt till Audi Q5 (2010–2016) via köpraden och välj DAB+. | 5 328 |
| Däcktrycksmonitor (#3169) | Byt till Intern och öka antalet till två. | 1 298 |
| MX90 (#3143) | Välj Hvid. Kontrollera variant 3154 och ordinarie JPEG där WebP ger för liten besparing. | 649 |

### Tidigare köpval med version 1.3.1

Version 1.3.1 kontrollerades med 142 publicerade produkter och 302 exempel i WordPress. I katalogtestet hade 98 produkter valbara tillbehör, 97 förtydligad märkning av tillval och 11 både backkamera och adapter. Alla 56 tidigare garantikonflikter låg kvar för manuell kontroll.

Webbläsartestet på azom.dk omfattade 29 produkter i 11 fönsterstorlekar. Samtliga 319 kombinationer klarade kontrollerna. På 20 produkter med valbara tillbehör testades även snabbvy, delpriser, borttagning, ångra och återgång från köpöversikten i samtliga storlekar. De 28 köpbara produkterna hade köpknappen inom skärmhöjden i alla sex stående mobilformat efter kakvalet. På KLG provades dessutom laddningsläget och ett eget färgval. På MX4 provades Tab, Enter och Esc.

Testet använde webbläsarfönster i CSS-pixlar. Stående mobilformat var 320 × 568, 360 × 640, 375 × 667, 390 × 844, 412 × 915 och 430 × 932. Övriga storlekar var 568 × 320, 844 × 390, 768 × 1 024, 1 024 × 810 och 1 440 × 900. Tester på fysiska telefoner och mätning av faktisk konvertering återstår.

För att upprepa urvalet, sök på följande produkt-id i **Produktsida**.

`9464, 3370, 3143, 3398, 3371, 7718, 9280, 3393, 7206, 6717, 3166, 3449, 4777, 11022, 5037, 4629, 3469, 7272, 4584, 6168, 6132, 3174, 4685, 10236, 3369, 6516, 3334, 3264, 3169`

För att upprepa köptesterna, använd en separat gästsession och börja med en tom korg. Kontrollera varuraderna i minikorgen, varukorgen och kassans orderöversikt. Ta sedan bort testvarorna och kontrollera att korgen är tom. Avsluta före beställning. Beloppen nedan avser varusumman i DKK vid kontrolltillfället.

| Testprodukt | Gör så här | Förväntad varusumma |
| --- | --- | ---: |
| [MX4](https://azom.dk/?post_type=product&p=9464) | Välj DAB+. Öppna Dit valg, öka till två spelare, ta bort DAB+ och ångra. Kontrollera två spelare och en mottagare. | 7 607 |
| [DNX](https://azom.dk/?post_type=product&p=7718) | Välj DAB+ före färgen. Följ uppmaningen till färgvalet och välj Grå/hvid. | 3 318 |
| [KLG](https://azom.dk/?post_type=product&p=3370) | Vänta tills färgerna är tillgängliga. Välj Grå/hvid och DAB+. Antalet spelare ska vara låst till en. | 3 898 |
| [RFX](https://azom.dk/?post_type=product&p=5037) | Välj Audi Q5 (2010–2016), CarPlay och DAB+. Prova att gå tillbaka till modellvalet från översikten. | 6 367 |
| [DAX3](https://azom.dk/?post_type=product&p=7206) | Välj och ta bort backkameran i översikten. Lägg bara spelaren i korgen. | 2 529 |
| [Däcktrycksmonitor](https://azom.dk/?post_type=product&p=3169) | Välj Intern och lägg till produkten via den fasta köpraden. | 649 |

Alla sex flöden gav förväntat belopp. Vid val av färg, modell eller typ syntes värdet en gång på varje ställe, inklusive bekräftelsen på produktsidan. Ingen order eller betalning gjordes. Redigerarens formulär och förhandsvisningar kontrollerades via WordPress på servern. Webbinloggningen krävde captcha. Sparade inställningar, priser och garantivillkor ändrades inte.

Den privata säkerhetskopian `azom-produktsida-20261218-flow1` innehåller version 1.2.5 i `before.tar.gz` och dess kontrollsummor i `before.sha256`. Kontrollera aktuell kod och aktuella ändringar före en eventuell återgång.

### Tidigare mobilkontroll på azom.dk den 18 december 2026

I version 1.2.5 kontrollerades 29 produkter i tio fönsterstorlekar. Samtliga 290 kombinationer klarade kontrollerna av sidobredd, tryckytor, köpval, öppna tillbehör, delpriser och snabbvyer där de fanns. Utöver de fem mobilformaten nedan ingick 360 × 640, liggande mobil 568 × 320, 768 × 1 024, 1 024 × 810 och 1 440 × 900.

På MX4 (#9464), KLG (#3370), DAX3 (#7206), DAB+ (#3166) och DNX (#7718) jämfördes den ordinarie varukorgsknappens position i Fokus. Antalet knappar som fick plats inom första skärmhöjden mättes från sidans överkant i Chromium.

| Mobilformat i CSS-pixlar | Före, 1.1.3 | Efter, 1.2.5 |
| --- | ---: | ---: |
| 320 × 568 | 0 av 5 | 5 av 5 |
| 360 × 740 | 2 av 5 | 5 av 5 |
| 375 × 667 | 1 av 5 | 5 av 5 |
| 390 × 844 | 4 av 5 | 5 av 5 |
| 412 × 915 | 5 av 5 | 5 av 5 |
| **Totalt** | **12 av 25** | **25 av 25** |

I den större kontrollen av 1.2.5 fick knappen plats på samtliga 28 köpbara produkter i sex stående mobilformat. Den slutsålda produkten saknade köpknapp. Efter kakvalet låg genvägen till kakinställningar fri från de kontrollerade köpvalen i alla 174 stående vyer. Kontrollera även långa kategorinamn vid kommande ändringar av navigationslänkarna. Testet gäller sidans utformning vid mättillfället. En öppen kakbanner, fysiska enheter och faktisk konvertering ingår inte i måttet.

I isolerade gästkorgar provades köpval på MX4, KLG, DNX, RFX (#5037) och däcktrycksmätaren (#3169). För DNX kontrollerades också att färgen visades en gång på rätt rad i kassan. Testkorgarna tömdes. Ingen beställning skickades.

## Underlag för utformningen

- Informationen hålls samlad i en öppen beskrivning. [Baymards användartester av horisontella flikar](https://baymard.com/research-articles/avoid-horizontal-tabs) visar hur innehåll kan förbises. [Nielsen Norman Group om produktsidor](https://www.nngroup.com/articles/ecommerce-product-pages/) ger stöd för tydliga rubriker och lättöverskådlig information.
- Tillbehör har pris, bild och namn nära köpvalet. [Baymards studie om produktförslag](https://baymard.com/research-articles/product-page-suggestions-information) beskriver vilken information kunder behöver för att kunna bedöma ett tillval.
- Variantval och lagersaldo följer [WooCommerces produktmodell](https://woocommerce.com/document/variable-product/). Den fasta köpraden och knapparna har utformats med [W3C:s råd om synligt fokus](https://www.w3.org/WAI/WCAG22/Understanding/focus-not-obscured-minimum.html) och [tryckytor](https://www.w3.org/WAI/WCAG22/Understanding/target-size-minimum.html) som underlag.
- Att vänta med spelaren minskar mängden innehåll som behöver laddas direkt. Se [web.dev om inbäddningar](https://web.dev/articles/iframe-lazy-loading) och [YouTubes vägledning](https://support.google.com/youtube/answer/171780?hl=en).
