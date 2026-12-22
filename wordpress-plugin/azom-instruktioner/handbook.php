<?php
namespace AzomDK\Instruktioner;

defined( 'ABSPATH' ) || exit;

/** Reviewed, local copy. No external API or user-specific queries when the page loads. */
function original_handbook(): array {
    static $data = null;
    if ( null === $data ) {
        $data = json_decode( file_get_contents( __DIR__ . '/data/vejledninger.json' ), true ) ?: [];
    }
    return $data;
}

function handbook(): array {
    return apply_edits( original_handbook(), console_data()['topics'] );
}

function guide_links( array $keys ): void {
    static $titles = null;
    if ( null === $titles ) {
        $titles = [];
        foreach ( handbook()['groups'] ?? [] as $group ) {
            foreach ( $group['entries'] as $slug => $entry ) {
                $titles[ $slug ] = $entry['title'];
            }
        }
    }
    echo '<div class="ag-guide-links">';
    foreach ( $keys as $key ) {
        if ( isset( $titles[ $key ] ) ) {
            echo '<a href="#guide-' . esc_attr( $key ) . '">' . icon( 'arrow', 15 ) . esc_html( $titles[ $key ] ) . '</a>';
        }
    }
    echo '</div>';
}

/** Coordinates are percentages in the original illustration, never a wiring pinout. */
function rear_layouts(): array {
    return [
        'bag-a' => [ 'Sort · stik til højre', 646, 986,
            [ [ 'A', 76, 17 ], [ 'D', 48, 13 ], [ 'E / F', 43, 13 ], [ 'G', 39, 13 ], [ 'B', 54, 13 ], [ 'H', 33, 14 ], [ 'J', 31, 21 ], [ 'L', 53, 24 ] ] ],
        'bag-b' => [ 'Sort · stik til venstre', 728, 915,
            [ [ 'A', 27, 18 ], [ 'C', 56, 12 ], [ 'D / E', 61, 12 ], [ 'F', 67, 12 ], [ 'B', 49, 12 ], [ 'G', 76, 13 ], [ 'H', 77, 27 ], [ 'I', 52, 22 ] ] ],
        'bag-c' => [ 'Sølv · to stikrækker', 697, 753,
            [ [ 'Power Cable', 84, 46 ], [ 'Canbus', 64, 42 ], [ '4 / 6 pin', 58, 42 ], [ 'Camera Input', 51, 42 ], [ '4G Card', 60, 50 ], [ 'Radio', 31, 46 ], [ 'GPS', 33, 52 ], [ 'Fan', 40, 54 ] ] ],
        'bag-d' => [ 'Sølv · optisk lyd', 948, 945,
            [ [ 'Power', 67, 42 ], [ 'CAN', 42, 35 ], [ 'USB', 35, 35 ], [ 'Camera', 29, 35 ], [ '4G Card', 52, 35 ], [ 'Radio', 19, 35 ], [ 'GPS', 18, 42 ], [ 'Fan', 36, 44 ] ] ],
        'bag-e' => [ 'Sort · blæser til venstre', 1026, 873,
            [ [ 'Power', 44, 49 ], [ 'CAN', 63, 41 ], [ 'USB 1 / 2', 67, 41 ], [ 'Camera Input', 72, 41 ], [ 'MIC / RCA', 57, 41 ], [ 'Radio', 80, 46 ], [ 'GPS', 78, 60 ], [ 'Fan', 28, 51 ] ] ],
    ];
}

function connector_board(): void {
    $ports = [
        [ 'Strøm', 'Find hovedstikket med lås og sikring. Sammenlign det med det medfølgende kabelsæt. Lad særlige mellemstik være adskilt, når diagrammet viser det.', 'iso' ],
        [ 'CAN-bus', 'Det lille stik forbinder CAN-boksen med radioen, hvis boksen er med i sættet. Tjek også forbindelsen mellem boksen og hovedkablet.', 'can' ],
        [ 'USB', 'Sammenlign fire og seks poler. Før data- og tilbehørskabler til et sted, du kan nå efter montering. Mærk dem, før du lukker rammen.', 'mobil' ],
        [ 'Kamera', 'Find den særskilte kameraindgang til det gule RCA-stik. VIDEO OUT sender et billede ud. Et andet gult stik er ikke nødvendigvis en kameraindgang.', 'bakkamera' ],
        [ 'Lyd og RCA', 'Multikablet kan samle AUX, lydudgange, mikrofon og SIM-holder. Brug de enkelte mærker. På visse PLUS-modeller sidder MIC direkte på kabinettet.', 'rca' ],
        [ 'FM-radio', 'Her går bilens radioantenne ind. Sammenlign antennestik og eventuel Fakra-adapter. DAB+ bruger normalt sin egen USB-modtager.', 'fm' ],
        [ 'GPS', 'Følg GPS-mærket. En eventuel 4G-antenne har sin egen port. Prøv GPS-signalet i det fri med bilen parkeret.', 'wifi' ],
        [ 'Køling', 'Hold blæser og køleflader fri. Bind kablerne op, så de ikke kan ramme blæseren, når radioen skubbes ind.', 'koeling' ],
    ];
    $layouts = rear_layouts();
    ?>
    <div class="ag-board ag-interactive">
        <div class="ag-layouts" role="group" aria-label="Vælg den bagside, der ligner din radio">
            <?php foreach ( $layouts as $name => [ $title, $width, $height, $markers ] ) : ?>
                <button type="button" aria-pressed="<?php echo 'bag-a' === $name ? 'true' : 'false'; ?>"
                        data-layout="<?php echo esc_attr( $name ); ?>" data-markers="<?php echo esc_attr( wp_json_encode( $markers, 0 ) ); ?>"
                        data-width="<?php echo $width; ?>" data-height="<?php echo $height; ?>" data-image="<?php echo esc_url( asset( $name . '.webp' ) ); ?>">
                    <img loading="lazy" src="<?php echo esc_url( asset( $name . '-small.webp' ) ); ?>" width="66" height="46" alt="">
                    <span><?php echo esc_html( $title ); ?></span>
                </button>
            <?php endforeach; ?>
        </div>
        <div class="ag-board-main">
            <div class="ag-diagram">
                <a class="ag-enlarge" href="<?php echo esc_url( asset( 'bag-a.webp' ) ); ?>" data-picture="Sort · stik til højre">
                    <span class="ag-diagram-sheet">
                        <img loading="lazy" src="<?php echo esc_url( asset( 'bag-a.webp' ) ); ?>" width="646" height="986" alt="Sort radio med strømstik til højre">
                        <span class="ag-marker" aria-hidden="true"></span>
                    </span>
                    <span class="ag-zoom-label"><?php echo icon( 'zoom', 19 ); ?> Forstør diagram</span>
                </a>
            </div>
            <div class="ag-port-picker">
                <h3>Hvilket stik leder du efter?</h3>
                <div class="ag-ports" role="group" aria-label="Markér et stik på billedet">
                    <?php foreach ( $ports as $index => [ $title, $text, $slug ] ) : ?>
                        <button type="button" data-port="<?php echo $index; ?>" data-hint="<?php echo esc_attr( $text ); ?>" data-guide="<?php echo esc_attr( $slug ); ?>" aria-pressed="<?php echo $index ? 'false' : 'true'; ?>">
                            <span><?php echo esc_html( $title ); ?></span><small></small>
                        </button>
                    <?php endforeach; ?>
                </div>
                <div class="ag-port-info" role="status"><h3></h3><p></p><a href="#guide-iso">Se vejledningen <?php echo icon( 'arrow', 16 ); ?></a></div>
                <p class="ag-muted">Markeringen gælder kun den viste radio. Tjek dit eget diagram, hvis stik eller bogstaver afviger.</p>
            </div>
        </div>
    </div>
    <div class="ag-fallback ag-guide-links">
        <?php foreach ( $layouts as $name => [ $title ] ) : ?>
            <a href="<?php echo esc_url( asset( $name . '.webp' ) ); ?>"><?php echo esc_html( $title ); ?></a>
        <?php endforeach; ?>
    </div>
    <?php
}

function handbook_view(): void {
    $book = handbook();
    if ( empty( $book['groups'] ) ) {
        return;
    }
    $total = array_sum( array_map( static fn( $group ) => count( $group['entries'] ), $book['groups'] ) );
    ?>
    <section class="ag-section" id="opsaetning" aria-labelledby="azig-book">
        <div class="ag-book-head">
            <div><h2 id="azig-book">Opsætning og billedguider</h2><p>Vælg en opgave, eller søg i alle <?php echo $total; ?> vejledninger.</p></div>
            <label class="ag-topic-finder ag-interactive">
                <?php echo icon( 'search', 20 ); ?><span class="ag-sr">Søg i billedguider</span>
                <input type="search" id="azig-topic-search" placeholder="Fx CAN-bus, PIN eller mikrofon" maxlength="80" autocomplete="off">
            </label>
        </div>
        <div class="ag-book-grid">
            <div class="ag-groups ag-interactive" role="group" aria-label="Vælg emne">
                <?php foreach ( $book['groups'] as $group_id => $group ) : ?>
                    <button type="button" data-group="<?php echo esc_attr( $group_id ); ?>" aria-pressed="<?php echo 'kabler' === $group_id ? 'true' : 'false'; ?>">
                        <?php echo icon( $group['icon'], 20 ); ?><span><?php echo esc_html( $group['title'] ); ?></span><small><?php echo count( $group['entries'] ); ?></small>
                    </button>
                <?php endforeach; ?>
            </div>
            <div class="ag-book-body">
                <p id="azig-topic-count" role="status" class="ag-sr"></p>
                <div class="ag-no-topic" hidden>
                    <h3>Ingen vejledning fundet</h3>
                    <p>Prøv et ord fra skærmen eller mærkaten på dit kabel.</p>
                    <button type="button" class="ag-text">Ryd søgning <?php echo icon( 'close', 16 ); ?></button>
                </div>
                <?php foreach ( $book['groups'] as $group_id => $group ) : ?>
                    <div class="ag-topic-group" data-topics="<?php echo esc_attr( $group_id ); ?>">
                        <h3 class="ag-fallback"><?php echo esc_html( $group['title'] ); ?></h3>
                        <?php foreach ( $group['entries'] as $slug => $entry ) : ?>
                            <details id="guide-<?php echo esc_attr( $slug ); ?>" class="ag-topic" data-terms="<?php echo esc_attr( $entry['terms'] ); ?>">
                                <summary>
                                    <span><?php echo esc_html( $entry['title'] ); ?></span>
                                    <?php if ( $entry['photos'] ) : ?>
                                        <?php $photo_count = count( $entry['photos'] ); ?>
                                        <small><?php echo icon( 'camera', 16 ); ?> <?php echo $photo_count; ?><span class="ag-sr"><?php echo 1 === $photo_count ? ' billede' : ' billeder'; ?></span></small>
                                    <?php endif; ?>
                                    <?php echo icon( 'down', 19 ); ?>
                                </summary>
                                <div class="ag-topic-text">
                                    <p><?php echo esc_html( $entry['intro'] ); ?></p>
                                    <?php if ( $entry['warning'] ) : ?>
                                        <div class="ag-caution"><?php echo icon( 'warn', 19 ); ?><p><?php echo esc_html( $entry['warning'] ); ?></p></div>
                                    <?php endif; ?>
                                    <?php if ( ! empty( $entry['note'] ) ) : ?>
                                        <p class="ag-editor-note"><strong>Tip fra AZOM</strong> · <?php echo esc_html( $entry['note'] ); ?></p>
                                    <?php endif; ?>
                                    <?php if ( $entry['photos'] ) : ?>
                                        <div class="ag-pictures">
                                            <?php foreach ( $entry['photos'] as $name ) :
                                                $caption = $book['pictures'][ $name ]; ?>
                                                <a href="<?php echo esc_url( asset( $name . '.webp' ) ); ?>" data-picture="<?php echo esc_attr( $caption ); ?>">
                                                    <span><img loading="lazy" decoding="async" src="<?php echo esc_url( asset( $name . '-small.webp' ) ); ?>" width="230" height="138" alt=""><?php echo icon( 'zoom', 19 ); ?></span>
                                                    <?php echo esc_html( $caption ); ?>
                                                </a>
                                            <?php endforeach; ?>
                                        </div>
                                    <?php endif; ?>
                                    <ol><?php foreach ( $entry['steps'] as $step ) : ?><li><?php echo esc_html( $step ); ?></li><?php endforeach; ?></ol>
                                    <?php if ( $entry['links'] ) : ?>
                                        <div class="ag-resources">
                                            <?php foreach ( $entry['links'] as $link ) :
                                                [ $title, $href ] = $book['resources'][ $link ]; ?>
                                                <a href="<?php echo esc_url( $href ); ?>"><?php echo icon( 'external', 16 ); ?> <?php echo esc_html( $title ); ?></a>
                                            <?php endforeach; ?>
                                        </div>
                                    <?php endif; ?>
                                    <?php if ( $entry['see'] ) : ?>
                                        <h3 class="ag-more">Se også</h3>
                                        <?php guide_links( $entry['see'] ); ?>
                                    <?php endif; ?>
                                    <div class="ag-topic-actions ag-interactive">
                                        <button type="button" class="ag-text ag-topic-print"><?php echo icon( 'print', 17 ); ?> Udskriv emne</button>
                                        <button type="button" class="ag-text ag-topic-share"><?php echo icon( 'link', 17 ); ?> Kopiér link</button>
                                        <span role="status"></span>
                                    </div>
                                </div>
                            </details>
                        <?php endforeach; ?>
                    </div>
                <?php endforeach; ?>
            </div>
        </div>
    </section>
    <?php
}

function manual_library(): void {
    ?>
    <p>Vælg den udgave, der matcher både modelnavn, skærmmenu og stik. Du kan gemme PDF-filen på telefonen før montering.</p>
    <div class="ag-manuals">
        <?php foreach ( handbook()['manuals'] ?? [] as $id => [ $title, $meta, $source, $scope ] ) :
            $path = asset( 'azom-' . $id . '.pdf' ); ?>
            <article id="manual-<?php echo esc_attr( $id ); ?>">
                <div class="ag-doc-title"><?php echo icon( 'book', 23 ); ?><small>PDF · <?php echo esc_html( $meta ); ?></small></div>
                <h3><?php echo esc_html( $title ); ?></h3>
                <p><?php echo esc_html( $scope ); ?></p>
                <div class="ag-manual-actions">
                    <a href="<?php echo esc_url( $path ); ?>">Åbn PDF<span class="ag-sr"> · <?php echo esc_html( $title ); ?></span> <?php echo icon( 'arrow', 15 ); ?></a>
                    <a download href="<?php echo esc_url( $path ); ?>" aria-label="Hent <?php echo esc_attr( $title ); ?>"><?php echo icon( 'download', 18 ); ?></a>
                    <a href="<?php echo esc_url( $source ); ?>">Original<span class="ag-sr"> · <?php echo esc_html( $title ); ?> hos Google Drive</span> <?php echo icon( 'external', 14 ); ?></a>
                </div>
            </article>
        <?php endforeach; ?>
    </div>
    <div class="ag-caution"><?php echo icon( 'warn', 19 ); ?><p><strong>Inden du bruger et ledningsdiagram.</strong> Ældre manualer viser forskellige ben og omtaler nogle steder VIDEO OUT som kameraindgang. Følg mærkningen og det bekræftede diagram til din enhed. Få tvivl afklaret, før du tilslutter strøm. <a href="#guide-bakkamera">Se de tre kamerasignaler</a></p></div>
    <?php
}
