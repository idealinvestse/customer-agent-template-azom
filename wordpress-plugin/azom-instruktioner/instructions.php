<?php
namespace AzomDK\Instruktioner;

defined( 'ABSPATH' ) || exit;

// The first line is the task, followed by checks in working order.
function installation_paths(): array {
    $power = [
        'Afbryd strømmen sikkert',
        'Parkér sikkert, træk parkeringsbremsen, sluk tændingen, og læg nøglen væk. Find en eventuel radiokode, og tjek bilens krav til ventetid og genindlæring.',
        'Følg bilproducentens anvisning for at afbryde 12 V-systemet, før du løsner stik. Hvis du mangler anvisningen eller er usikker, skal du stoppe og få hjælp af en fagperson.',
        'Rør aldrig ved airbagstik, orange højspændingskabler eller andre højspændingsdele. Lad et kvalificeret værksted håndtere dem.',
    ];
    $test = [
        'Test lyd og bilens funktioner',
        'Fastgør enheden midlertidigt som anvist. Alle sikkerhedsstik, kontrollamper og klimapaneler skal være tilsluttet, før du følger bilens procedure for at genoprette strømmen.',
        'Hold bilen parkeret. Prøv FM og telefon ved lav lydstyrke. Brug balance og fader til at lytte til hver højttaler. Afprøv mikrofon, ratknapper, klimaanlæg og eventuelle parkeringslyde.',
        'Test kun kamera efter bilens anvisning, med bilen sikret mod at rulle og området frit. Stop ved en ny advarselslampe, varme, lugt eller en sikring, der springer. Få bilen kontrolleret før kørsel.',
    ];
    $finish = [
        'Saml fronten, og tjek igen',
        'Sluk bilen. Skal du ændre et stik, skal du først afbryde strømmen efter bilens anvisning. Læg kablerne i bløde buer uden at blokere ventilationen.',
        'Skub enheden på plads uden at bruge skruerne til at trække den ind. Mærker du modstand, så se efter et klemt kabel. Fastgør som angivet i sættets vejledning.',
        'Kontrollér, at alle knapper virker, og at radioen slukker efter bilens normale forsinkelse. Start igen, mens bilen holder stille, og tjek at den husker indstillingerne.',
    ];
    return [
        'radio' => [
            'name' => 'Indbygget bilradio',
            'note' => 'Erstatter den originale radio',
            'steps' => [
                [
                    'Gør bilen og værktøjet klar',
                    'Tag et billede af hele midterkonsollen, mens bilen holder stille. Notér, om ratknapper, lyd i alle højttalere og eventuelt bakkamera virker, før du går i gang.',
                    'Læg plastværktøj, en blød klud, en bakke til skruer og de bits eller radionøgler, som bilens vejledning viser, frem.',
                    'Sammenlign ramme, stik og adaptere med din AZOM-model. Find bilens og radioens vejledninger. Mangler du noget, så lad originalradioen sidde.',
                ],
                $power,
                [
                    'Løsn rammen og den gamle radio',
                    'Beskyt konsollen med kluden. Find skjulte skruer og clips i billedguiden til din bil. Løsn ét fæste ad gangen med det angivne værktøj. Stop ved modstand.',
                    'Gem skruerne i grupper. Støt radioen, og tag et billede af hvert stik, før du løsner det. Åbn låsebøjlen eller tryk udløseren ind som vist i bilens vejledning. Træk i stikhuset, aldrig i ledningerne.',
                    'Er klimabetjening eller en airbagindikator en del af rammen, må du ikke lade panelet hænge i kablerne eller tænde bilen med panelet frakoblet.',
                ],
                [
                    'Forbind kabelsættet og antennerne',
                    'Læg sættets ledningsnet mellem bilens stik og den nye radio. Sammenlign mærkning og låsetapper med diagrammet til præcis din model. Stik skal passe uden kraft.',
                    'Har sættet en løs CAN-boks, forbindes den kun til det mærkede stik på det tilhørende kabelsæt. Nogle udgaver har den indbygget. Klip aldrig i bilens ledninger, og byt ikke ledninger efter farve.',
                    'Tilslut de valgte antenner og tilbehør efter mærkningen. Før USB til et tilgængeligt sted. Hold kabler fri af skarpe kanter, rat, pedaler, gearvælger og airbaggenes udløsningsområder.',
                ],
                $test,
                $finish,
            ],
        ],
        'skaerm' => [
            'name' => 'Ny skærm',
            'note' => 'Originalradioen bliver siddende',
            'steps' => [
                [
                    'Identificér det originale system',
                    'Vælg kun denne guide, hvis din AZOM-skærm skal arbejde sammen med bilens originale radio. Fotografér hovedmenuen, drejeknappen og systemversionen.',
                    'Prøv original lyd, eventuel AUX-indgang, ratknapper og kamera, mens bilen holder stille. Få skærmtype og lydvej bekræftet ud fra sættets diagram.',
                ],
                $power,
                [
                    'Frigør skærmen og mærk stikkene',
                    'Beskyt fronten, og følg bilens anvisning for netop din skærm og paneltype. Støt skærmen, og tag billeder af stikkenes placering og låse.',
                    'Hold originalradioen i kredsløbet som vist i vejledningen. Stands, hvis displaystik, eventuel fiber eller antal stik afviger. En skærm med samme mål kan bruge et andet signal.',
                ],
                [
                    'Tilslut skærmbilledet og lyden',
                    'Sammenlign stikkene til den originale skærm, den nye skærm og et eventuelt mellemstik med diagrammet til sættet. Følg mærkerne for indgang og udgang. Undlad at ændre eller tvinge stikkene.',
                    'Følg lydvejen i diagrammet. Bruger din variant AUX, skal originalradioen kunne vælge AUX. Vælg ingen tilfældig bilprofil i fabriksindstillingerne.',
                    'Hold kabler fri af varme, bevægelige dele og airbags. Få en montør til at håndtere optiske forbindelser.',
                ],
                $test,
                [
                    'Skift mellem de to systemer',
                    'Brug den angivne knap på din model til at skifte til originalmenuen og tilbage. Kontrollér både bilens og den nye skærms lyd, betjening, beskeder og kamera.',
                    'Virker det hele, så sluk og fastgør skærm og paneler efter vejledningen. Kontrollér, at skærmen slukker som forventet og starter igen uden advarsler.',
                ],
            ],
        ],
        'dax3' => [
            'name' => 'Fritstående skærm',
            'note' => 'DAX3 med egen fod',
            'steps' => [
                [
                    'Find en sikker placering',
                    'Lad originalradioen sidde. Stil skærmen på foden uden at fjerne beskyttelsesfilmen. Prøv fra førersædet, om du kan se vejen og nå alle betjeningsknapper.',
                    'Skærm og fod skal være helt uden for airbaggenes udløsningsområder. Kontrollér også udsynet fra frontkameraet, hvis du vil bruge det.',
                ],
                [
                    'Montér foden og tilslut strøm',
                    'Rengør og tør den egnede flade efter beslagets anvisning. Fastgør foden med det medfølgende materiale, og overhold den angivne hærdetid.',
                    'Brug kun den medfølgende strømforsyning i et egnet udtag. Før ledningen væk fra rat, pedaler, udsyn og airbags. Fast strøm til parkering kræver særskilt afklaring.',
                ],
                [
                    'Få lyden over i bilens højttalere',
                    'Ved kabel forbinder du skærmens AUX OUT med bilradioens AUX-indgang. Vælg AUX på radioen, og start med lav lydstyrke.',
                    'Ved FM vælger du en ledig frekvens og indstiller både skærmens sender og bilens radio til samme frekvens. Brug kun én lydvej ad gangen.',
                ],
                [
                    'Par telefonen og kontrollér beslaget',
                    'Åbn CarPlay eller Android Auto på skærmen. Følg afsnittet om telefonen nedenfor. Kontrollér tale, musik og vejvisning, mens bilen holder stille.',
                    'Prøv at slukke bilen. Hvis udtaget stadig leverer strøm, skal du afbryde strømforsyningen efter brug som beskrevet i vejledningen. Kør først, når skærmen sidder stabilt.',
                ],
            ],
        ],
        'xp90' => [
            'name' => 'Digitalt bakspejl',
            'note' => 'XP90 med kamera',
            'steps' => [
                [
                    'Kontrollér spejlfoden',
                    'Sammenlign beslag og spejlfod med din bil. Hvis du har regnsensor, kamera eller førerassistentsystemer bag spejlet, skal et værksted afklare placeringen først.',
                    'Afmontér ikke en limet spejlfod, og flyt ikke bilens sensorer. Lad originalradioen være.',
                ],
                [
                    'Kontrollér udsyn og fastgørelse',
                    'Følg vejledningen til dit specifikke beslag. Kontrollér fra førersædet, at du kan indstille spejlet, og at det giver frit udsyn både frem og tilbage.',
                    'Prøv begge solskærme, og tjek at spejlet sidder stabilt. Brug ikke et løst eller forkert beslag.',
                ],
                [
                    'Afklar strøm og kamera',
                    'Brug kun strømforsyning og stik til din version af XP90. Har sættet fast tilslutning eller kabeltræk ved loft, stolper, gardinairbags eller bagklap, så lad et værksted udføre det.',
                    'Bekræft, at et eventuelt bakkamera har det rigtige signal og strømkrav. Tilslut aldrig kameraet direkte efter ledningsfarver.',
                ],
                [
                    'Prøv spejl og skærm hver for sig',
                    'Hold bilen parkeret og sikret. Tjek spejlets normale udsyn, frontkameraets retning og et eventuelt bagkameras billede efter bilens anvisning.',
                    'Kontrollér også udsynet med skærmen slukket. Brug ikke bilen med blokeret udsyn, løs montering eller fejl i bilens sikkerhedssystemer.',
                ],
            ],
        ],
    ];
}

function connectors(): array {
    return [
        'quadlock' => [
            'ISO, Quadlock og CAN',
            'Sammenlign både stik og lås',
            'Det store stik fører bl.a. strøm og lyd. Billedet viser et 52-polet eksempel. Tjek stikkets form, låsebøjle og mærkning. Et stik, der passer fysisk, kan stadig have en anden funktion.',
            'En CAN-boks oversætter bilens signaler, fx tænding og ratknapper. Match boks og kabelsæt med bilen. Ved manglende lyd med BOSE, JBL eller anden original forstærker skal du få den rigtige adapter bekræftet.',
        ],
        'fakra' => [
            'FM og GPS',
            'Find den rigtige antenne',
            'Her ser du et dobbelt Fakra-stik til FM. Tæl antennetilslutningerne på bilen, og tjek om den originale antenne skal have strøm via en særlig adapter.',
            'GPS bruger en separat antenne. Prøv placeringen med frit signal under en ikke-metallisk flade. Hold den væk fra airbags, og test signalet i det fri, mens bilen holder stille, før du fastgør den.',
        ],
        'dab' => [
            'DAB+ via USB',
            'Modtager og rudeantenne',
            'Tjek om du har både USB-modtager og antenne. Prøv placeringen, før du tager folien af. Brug antennens egne mål, og vælg en ren, tør del af ruden uden varmetråde.',
            'Placér aldrig kabel eller antenne i vejen for en gardinairbag. Hvis stolpen skal åbnes, så få professionel hjælp. Tilslut modtageren som anvist, åbn DAB+, og start en ny kanalsøgning.',
        ],
        'kamera' => [
            'Bakkamera',
            'Tjek signal og strømkrav',
            'Et originalt kamera kan kræve en adapter, fx fra RGB til CVBS. Kontrollér signalformat, strømkrav og indgang på radioen. En ens stikfarve bekræfter ingen af delene.',
            'Skifter skærmen uden at vise et billede, så tjek kameraets format og den mærkede videoindgang. Skifter den slet ikke, skal montøren kontrollere baksignalet. Undgå prøvetilslutning til baklygten.',
        ],
    ];
}

function troubleshooting(): array {
    return [
        'stroem' => [
            'Radioen tænder ikke',
            'Sluk bilen. Kontrollér efter bilens vejledning, at strømmen er afbrudt, før du rører ved stik. Sammenlign låsebøjle, hovedstik og eventuel CAN-boks med diagrammet. Stop ved sikringsfejl, og brug aldrig en større sikring.',
        ],
        'sluk' => [
            'Radioen slukker ikke eller mister indstillinger',
            'Sammenlign med bilens normale forsinkelse efter låsning. Fortsætter radioen, så stop brugen og få strømstyring og CAN-boks kontrolleret, før batteriet aflades. Byt ikke rød og gul ledning på forsøgsbasis.',
        ],
        'lyd' => [
            'Skærmen virker, men der er ingen lyd',
            'Prøv FM ved lav lydstyrke og tjek lydløs, balance og fader. Virker FM, så kontrollér telefonens lydudgang eller originalradioens AUX. Er kun baghøjttalerne tavse, så få adapteren til fabriksforstærkeren kontrolleret.',
        ],
        'rat' => [
            'Ratknapper eller parkeringslyde mangler',
            'Notér præcis, hvilke knapper eller lyde der mangler. Sammenlign mærkningen på dit interface med kabelsættet. Nogle biler kræver en separat adapter. Få den bekræftet i stedet for at prøve tilfældige CAN-profiler.',
        ],
        'signal' => [
            'DAB+, FM eller GPS har dårligt signal',
            'Test udendørs med bilen parkeret. Ved DAB+ skal du tjekke USB-modtageren og lave en ny kanalsøgning. Ved FM skal du tjekke Fakra-adapteren. Ved GPS skal du kontrollere, at antennen ikke er afskærmet af metal.',
        ],
        'sort' => [
            'Bakkameraet viser sort skærm',
            'Notér, om skærmen skifter til kameravisning eller bliver i den normale menu. Det skelner mellem manglende videosignal og manglende skiftesignal. Få kameraets format og eventuelle adapter kontrolleret. Stol aldrig alene på kamerabilledet.',
        ],
        'mobil' => [
            'Telefonen oplader, men opretter ikke forbindelse',
            'Prøv et andet datakabel og den USB-port, der er mærket til telefonen. Tjek, om CarPlay eller Android Auto er med i din version. Frakobl andre telefoner, genstart begge enheder, og opret forbindelsen igen, mens bilen holder stille.',
        ],
        'advarsel' => [
            'En advarselslampe lyser efter monteringen',
            'Sluk bilen, og stop arbejdet. Notér teksten eller tag et billede af lampen. Undlad at nulstille fejlkoder eller røre airbagstik. Få bilen undersøgt af et kvalificeret værksted før kørsel.',
        ],
    ];
}
