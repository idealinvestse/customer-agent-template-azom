# Azom – Minikorg

WooCommerce-tillägg för Azoms butikstema. Version 1.1.1 kräver PHP 8.1 eller senare, WooCommerce och tillgång till butikens Store API på samma domän. Testat med WooCommerce 11.4.1.

## Inställningar

Administratörer öppnar **Minikorg** i WordPress. Panelen öppnas från höger, använder danska och visar en knapp bredvid sökfältet som standard. Om sidhuvudet saknas används en flytande knapp. Förhandsvisningen använder exempeldata. Besökaren ser ändringarna när de har sparats och sidan hämtas på nytt.

- Under **Visning och beteende** väljer du språk, plats för knappen, automatisk öppning, sida, bredd, färg och hur tätt produkterna visas.
- Under **Varor och tillval** väljer du bilder, länkar, antal, borttagning och produktförslag. Förslag bygger på befintlig korsförsäljning i WooCommerce och är avstängda från början.
- Under **Summering och kassa** väljer du rabattfält, frakt, moms och länkar. Om du döljer rabattkoder försvinner både inmatningsfält och kodnamn. Redan beviljad rabatt ingår fortfarande i beloppet. Förhandsvisningen tar hänsyn till om WooCommerce har aktiverat moms och rabattkoder.
- Under **Kundtexter** redigerar du danska och norska var för sig. Ett tomt fält ger standardtexten. WooCommerce ansvarar för produktdata och egna felmeddelanden.

## Funktion och drift

När en vald färg kommer från en WooCommerce-variant med frågan ”*Vælg farve:” visas den som ”Farve” på danska och ”Farge” på norska. Minikorgen lägger bara till ett kolon. Produktens variantnamn, orderdata och priser lämnas oförändrade.

Panelen läser kundens befintliga varukorg via WooCommerce Store API. Antal och rabattkoder ändras med ett aktuellt Nonce-värde från WooCommerce. En skrivning med osäkert utfall följs av en läsning. Vid avbrott kan kunden gå till hela varukorgen. Undanta Store API och sidor med WooCommerce-session från eventuell helsidscache.

Radpriserna följer WooCommerces momsvisning för varukorgen. Vid priser exklusive moms redovisas tillkommande moms före totalen. Okänd frakt markeras och totalsumman visas då som preliminär. På varukorgs- och kassasidor hanteras redigering i ordinarie varukorg för att betalflödet ska behålla sitt tillstånd.

Om WooCommerce rapporterar exempelvis lagerfel leder huvudknappen till granskning av varukorgen. Om det saknas behörighet att ändra via Store API kan kunden redigera i den ordinarie korgen. Ett ogiltigt belopp ger en ny läsmöjlighet och en länk till varukorgen.

Flikarna meddelar varandra om ändringar. När kunden återvänder till en flik och före en ändring kontrolleras även WooCommerces varukorgscookie. Om uppgifterna hunnit ändras laddas korgen om och kunden får kontrollera den innan nästa försök. Detta är en kontroll i webbläsaren. WooCommerce ansvarar för samtidiga skrivningar som redan har skickats.

Tillägget använder temats sidhuvud och döljer dess tidigare minikorg. FunnelKits separata panel stängs av med ett filter på butikssidorna. Tillägget ändrar inga temafiler och hanterar inga betalningar. Om du stänger av minikorgen eller inaktiverar tillägget återgår butiken till tidigare visning. Den sparade inställningen `azom_minicart_v1` ligger kvar vid inaktivering.

## Kontroll efter uppdatering

Kontrollera startsidan, butiken, en produkt, instruktionerna samt varukorg och kassa på mobil och dator. Prova tom korg, lägg till en vara, byt sida, ändra antal, kontrollera pris och ta bort varan. Prova även tangentbord, stängning med Escape och att bara en knapp syns. Använd en isolerad testbutik för rabattkoder, fel vid nätverksavbrott och frakt utan valt fraktsätt.

I källprojektet kör du `python -m pytest tests/wp/test_azom_minicart.py`. PHP-testerna använder en lokal WordPress-fixtur. För att även köra interaktionstesterna behövs Node.js 20 eller senare med jsdom 26 tillgängligt för Node. Samtliga nätverkssvar i de testerna är simulerade.
