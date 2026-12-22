<?php
namespace AzomDK\Instruktioner;

defined( 'ABSPATH' ) || exit;

/**
 * Each entry has a Danish title, a preparation note and three ordered steps.
 * These are maintained procedures. Product descriptions must never become instructions.
 */
function accessory_paths(): array {
    return [
        'frame' => [
            'Montering af ramme',
            'Sammenlign rammen med hele midterkonsollen, også knapper og ventilationsdyser.',
            [ 'Prøv rammen uden at trykke den fast', 'Hold den foran den originale konsol. Mål åbningen, og sammenlign hjørner, dybde og placering af skruer og clips.' ],
            [ 'Kontrollér beslagene', 'Følg bilens anvisning, hvis et panel skal løsnes. Sammenlign beslag og eventuelle afstandsstykker på begge sider. Stop, hvis der skal bores, skæres eller flyttes sikkerhedsudstyr.' ],
            [ 'Tjek betjeningen', 'Når enheden er fastgjort efter sættets vejledning, skal knapper, havariblink, luftdyser og klimastyring være frie. Rammen skal sidde plant uden at blive trukket på plads med skruerne.' ],
        ],
        'cam-adapt' => [
            'Adapter til kamera',
            'Tjek, om du beholder bilens originale kamera. Stikform og farve fortæller ikke, hvilket videosignal du har.',
            [ 'Identificér signalet', 'Find kameraets signalformat og radioens kameraindgang i de to vejledninger. Notér fx RGB, CVBS eller AHD. En passiv adapter ændrer ikke signaltypen.' ],
            [ 'Sammenlign indgang og udgang', 'Læg adapteren ved siden af diagrammet. Følg mærkerne fra kamera til radio. Få spænding, forsyning og eventuelt baksignal bekræftet. Undlad at tilslutte direkte til baklygten.' ],
            [ 'Kontrollér billedskift', 'Sørg for, at bilen ikke kan rulle, og hold området frit. Følg bilens anvisning. Meld tilbage, om skærmen skifter til sort, eller om den bliver i den normale menu.' ],
        ],
        'camera' => [
            'Bakkamera',
            'Kontrollér placering, signalformat og strømforsyning. Også trådløse kameraer kan have brug for strøm ved kameraet.',
            [ 'Vælg en placering', 'Kontrollér udsynet fra kameraet, før du fastgør noget. Det må ikke dække nummerplade, lygter eller bilens sensorer. Åbn og luk bagklappen, mens du tjekker pladsen.' ],
            [ 'Afklar forbindelsen', 'Sammenlign kameraets udgang med radioens kameraindgang. Ved trådløse sæt skal sender og modtager høre sammen. Få hjælp til fast strøm, baksignal og kabler gennem bagklappen.' ],
            [ 'Test mens bilen holder stille', 'Sikr bilen mod at rulle, og hold området frit. Følg bilens anvisning. Kontrollér billedretningen med et fast pejlemærke og tjek, at normal visning vender tilbage. Stol aldrig alene på billedet.' ],
        ],
        'dashcam' => [
            'Frontkamera og dashcam',
            'Kontrollér, om kameraet er til kabinen eller til udvendig montering, og om det kræver en bestemt optageapp.',
            [ 'Prøv synsfeltet', 'Brug livevisning, hvis den findes. Placer kameraet uden at blokere udsyn, sensorer eller airbags. Tjek kameraets orientering, før du fjerner beskyttelsesfolie fra beslaget.' ],
            [ 'Afklar strøm og lagring', 'Brug kun den angivne tilslutning. Kontrollér kravene til et eventuelt hukommelseskort. Lad en fagperson trække kabler ved stolper, gardinairbags eller fast strøm.' ],
            [ 'Lav en prøveoptagelse', 'Hold bilen parkeret. Optag et kort klip, afspil det, og kontrollér tid, billede og lagring. Se også, om kameraet slukker som beskrevet.' ],
        ],
        'phone' => [
            'CarPlay og Android Auto',
            'Tjek, om pakken er en indbygget funktion i din radio eller en fysisk adapter til en eksisterende enhed.',
            [ 'Find den rigtige forbindelse', 'Ved en indbygget løsning åbner du funktionen på skærmen. Ved en separat adapter skal du først tjekke model og version. Brug den dataport, som er angivet i sættets vejledning.' ],
            [ 'Tilslut én telefon', 'Brug et USB-datakabel ved kablet forbindelse. Ved trådløs tilslutning skal Bluetooth og Wi-Fi være slået til. Se afsnittet om telefonen for trinnene på iPhone eller Android.' ],
            [ 'Test forbindelsen', 'Godkend på telefonen. Prøv navigation, musik og mikrofon, mens bilen holder stille. Sluk og start igen efter bilens anvisning, og tjek at telefonen genopretter forbindelsen.' ],
        ],
        'dab' => [
            'DAB+ og rudeantenne',
            'Find modtager, antenne og den rigtige USB-port. Lad antennens beskyttelsesfolie sidde, mens du prøver placeringen.',
            [ 'Find et egnet sted på ruden', 'Følg antennens mål og orientering. Undgå varmetråde og områder, der er skærmet af metal. Hold antenne og kabel fri af udsyn og gardinairbags.' ],
            [ 'Placér antennen og modtageren', 'Følg antennens vejledning til rengøring og eventuel kontaktflade. Få hjælp, hvis en stolpe skal åbnes. Forbind antennen med modtageren og brug den angivne USB-port.' ],
            [ 'Søg efter stationer', 'Parkér udendørs. Åbn DAB-funktionen på radioen, og start en fuld kanalsøgning. Hvis der ikke vises stationer, så tjek først, om modtageren er registreret.' ],
        ],
        'antenna' => [
            'Radioantenne og adapter',
            'Sammenlign antallet af antennestik, deres låse og mærkningen. En Fakra-forbindelse kan have flere funktioner.',
            [ 'Find antennetypen', 'Kontrollér, om adapteren gælder FM, GPS eller en anden antenne. Ved FM skal du afklare, om en aktiv antenne kræver en bestemt strømforsyning.' ],
            [ 'Kontrollér låsen', 'Følg bilens og adapterens diagram ved tilslutning. Tving ikke låsetapper sammen. Få en montør til at afklare eventuelle løse ledninger.' ],
            [ 'Sammenlign modtagelsen', 'Parkér i det fri. Sammenlign de samme radiostationer eller GPS-signalet med udgangspunktet, før du lukker panelet.' ],
        ],
        'steering' => [
            'Ratbetjening',
            'Notér, hvilke knapper der virker med originalradioen, herunder lydstyrke og telefon.',
            [ 'Identificér interfacet', 'Match originalradio, bilens årgang og AZOM-model med adapterens dokumentation. Se efter et eventuelt separat forbindelseskabel.' ],
            [ 'Følg den angivne rækkefølge', 'Kontrollér adapterens diagram, før strømmen tilsluttes igen. Brug kun den profil, der er angivet til din bil. Undlad at skifte tilfældigt mellem CAN-profiler.' ],
            [ 'Prøv knapperne enkeltvis', 'Test korte og lange tryk, mens bilen er parkeret. Notér forskellen mellem en knap, der ikke reagerer, og en knap, der udløser en forkert funktion.' ],
        ],
        'amplifier' => [
            'Original forstærker og fiber',
            'Lad en fagperson håndtere optiske forbindelser. Denne guide hjælper dig med at afklare det rigtige interface.',
            [ 'Identificér bilens lydsystem', 'Fotografér systemnavn og mærkning på de synlige dele. Kontrollér med bilens udstyrsliste, om der er en separat forstærker.' ],
            [ 'Afklar adapter og placering', 'Oplys montøren om radio, forstærker og eventuel fiber. Få bekræftet stik, signaltype og kabellængde, før noget afmonteres.' ],
            [ 'Lyt til hver højttaler', 'Prøv balance og fader ved lav lydstyrke efter montering. Kontrollér også opkald, advarselslyde og eventuelle parkeringssensorer.' ],
        ],
        'dsp' => [
            'DSP og lydindstillinger',
            'Afklar, om lydprocessoren er indbygget, eller om pakken indeholder et separat modul.',
            [ 'Notér de nuværende indstillinger', 'Tag et foto af lydmenuen. Prøv venstre og højre side ved lav lydstyrke, så du har noget at sammenligne med.' ],
            [ 'Kontrollér lydvejen', 'Ved indbygget DSP bruges radioens lydmenu. Har du ekstern forstærker eller et separat modul, skal indgang og udgang passe sammen. Få en montør til at bekræfte diagrammet.' ],
            [ 'Justér lidt ad gangen', 'Brug den samme musik, og ændr én indstilling ad gangen. Stop ved støj eller forvrængning. Gem først indstillingerne, når alle højttalere virker.' ],
        ],
        'harness' => [
            'ISO, Quadlock og CAN-boks',
            'Kontrollér antal ben, låsebøjle og mærkning på begge sider af kabelsættet.',
            [ 'Sammenlign stikkene', 'Tag et foto af hvert synligt stik. Kontrollér, at diagrammet viser din originalradio og AZOM-model. Ét fysisk match er ikke nok.' ],
            [ 'Kontrollér forbindelserne', 'Følg bilens anvisning for at afbryde 12 V. Brug kun det mærkede stik til en eventuel CAN-boks. Stik skal låse uden modstand. Undgå at klippe eller bytte ledninger.' ],
            [ 'Kontrollér tændingsstyring', 'Følg bilens procedure for at genoprette strømmen. Prøv ratbetjening, lyd og slukning med bilens normale forsinkelse. Få hjælp, hvis radioen bliver ved med at være tændt.' ],
        ],
        'video' => [
            'AV- og RCA-adapter',
            'Se efter IN og OUT i vejledningen. Stikkenes farver alene fortæller ikke, hvor signalet skal hen.',
            [ 'Afklar hvad du vil forbinde', 'Notér hvilken enhed der skal afgive signal, og hvilken der skal modtage det. Kontrollér om adapteren gælder lyd eller billede.' ],
            [ 'Følg mærkningen', 'Kontrollér stiktype, antal ben og signalformat i diagrammet. Brug kun en udgang til en passende indgang. Stop ved ukendte stik.' ],
            [ 'Test én kilde ad gangen', 'Vælg den korrekte indgang på modtageren, mens bilen er parkeret. Begynd med lav lyd. Omgå ikke sikkerhedsspærrer for video.' ],
        ],
        'remote' => [
            'Trådløs fjernbetjening',
            'Kontrollér, om modellen bruger en separat modtager eller parres direkte med radioen.',
            [ 'Klargør fjernbetjeningen', 'Kontrollér batteri, polaritet og eventuel transportfolie. Hold løse batterier utilgængelige for børn.' ],
            [ 'Opret forbindelsen', 'Tilslut kun den angivne modtager, hvis sættet kræver den. Følg vejledningens rækkefølge for parring, og hav kun én fjernbetjening i parringstilstand.' ],
            [ 'Prøv knapper og placering', 'Test lydstyrke og skift af nummer. Fastgør først fjernbetjeningen, når den ikke blokerer betjening, udsyn eller airbags.' ],
        ],
        'obd' => [
            'OBD2 med din AZOM-radio',
            'Brug adapteren til at aflæse oplysninger, mens bilen er parkeret. Slet ikke fejlkoder.',
            [ 'Find diagnosestikket', 'Slå placeringen op i bilens instruktionsbog. Kontrollér, at adapteren ikke kan komme i vejen for pedaler eller knæ. Følg bilens krav til tænding.' ],
            [ 'Forbind til den rigtige enhed', 'Følg adapterens vejledning til parring. Vælg den samme adapter i den kompatible diagnoseapp på radioen. Kontrollér forbindelsen i appen.' ],
            [ 'Gem oplysningerne', 'Notér koden og teksten, før du kontakter et værksted. En kode er ikke en diagnose. Ved advarselslamper skal du følge bilens instruktioner.' ],
        ],
        'pressure' => [
            'Dæktryksmonitor',
            'Find de korrekte tryk for bilens hjul og belastning i bilens instruktionsbog eller på mærkaten i bilen.',
            [ 'Kontrollér kolde dæk', 'Mål trykket med en egnet måler, mens dækkene er kolde. Notér trykket og hjulets placering. En ekstra monitor erstatter ikke manuel kontrol.' ],
            [ 'Identificér sensorerne', 'Kontrollér mærker for for og bag samt højre og venstre. Følg vejledningen til din sensortype. Lad et dækværksted montere indvendige sensorer eller ændre ventiler.' ],
            [ 'Sammenlign hjulene', 'Kontrollér, at hver hjulposition viser en værdi. Ved tryktab eller en advarsel skal du følge bilens anvisning og få årsagen undersøgt.' ],
        ],
        'mic' => [
            'Mikrofon og opkald',
            'Kontrollér, om din enhed har en særskilt indgang til ekstern mikrofon. Et lydstik kan have flere funktioner.',
            [ 'Prøv placeringen', 'Sæt mikrofonen tæt på taleretningen, væk fra luftdyser og uden for airbaggenes udløsningsområder. Undgå blokering af udsyn.' ],
            [ 'Kontrollér indgangen', 'Brug kun den mikrofonindgang, som diagrammet angiver. Få hjælp, hvis ledningen skal føres ved stolper eller loft. Vælg ekstern mikrofon, hvis radioen kræver det.' ],
            [ 'Foretag et prøveopkald', 'Hold bilen parkeret. Prøv først med blæseren slukket og derefter med normal ventilation. Justér placeringen, hvis der er vindstøj eller ekko.' ],
        ],
        'cup' => [
            'Kopvarmer og køler',
            'Sammenlign mærkningen på produktet og den medfølgende strømforsyning. Brug en stabil plads uden for de bevægelige dele i kabinen.',
            [ 'Kontrollér pladsen', 'Prøv med en tom beholder i en parkeret bil. Tjek stabiliteten og sørg for, at gearvælger og andre betjeningsknapper kan bruges frit.' ],
            [ 'Brug den medfølgende strømforsyning', 'Følg produktets anvisning, hold ventilationen fri, og beskyt stikket mod væske. Sørg for, at ledningen ikke kan komme i klemme.' ],
            [ 'Afslut sikkert', 'Kontrollér temperaturen før brug. Sluk og tag stikket ud som anvist, før du forlader bilen eller rengør enheden.' ],
        ],
        'identify' => [
            'Forbered monteringen',
            'Vi har endnu ikke en specifik monteringsvejledning til denne variant. Brug disse tre tjek, før du går videre.',
            [ 'Find modelbetegnelsen', 'Sammenlign mærkaten på enheden med din ordre, og notér eventuel version. Har du bilspecifikt udstyr, så notér også bilens model og årgang.' ],
            [ 'Kontrollér indholdet', 'Læg delene ved siden af pakkelisten. Tag et foto af udstyret, mærkningen og de synlige stik. Vent med at afmontere eller tilslutte noget.' ],
            [ 'Få vejledningen bekræftet', 'Brug produktets egen vejledning til den præcise variant. Hvis den mangler, så kontakt AZOM med dine oplysninger og spørg efter det rigtige diagram.' ],
        ],
    ];
}
