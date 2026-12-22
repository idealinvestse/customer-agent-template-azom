<?php
namespace AzomDK\Instruktioner;

defined( 'ABSPATH' ) || exit;

require_once __DIR__ . '/instructions.php';
require_once __DIR__ . '/icons.php';
require_once __DIR__ . '/catalog.php';
require_once __DIR__ . '/fallback.php';
require_once __DIR__ . '/handbook.php';

function guide_library(): array {
    static $data = null;
    if ( null !== $data ) {
        return $data;
    }
    $data = [];
    foreach ( [ 'biler', 'kilder', 'produkter' ] as $part ) {
        $json = file_get_contents( __DIR__ . '/data/' . $part . '.json' );
        $data[ $part ] = json_decode( (string) $json, true );
        if ( empty( $data[ $part ] ) ) {
            $data = [];
            return $data;
        }
    }
    return $data;
}

function guide_data(): array {
    static $data = null;
    if ( null === $data ) {
        $library = guide_library();
        $data = $library ? live_guides( $library ) : [];
    }
    return $data;
}

function render_guide(): string {
    static $rendered = null;
    if ( null !== $rendered ) {
        return $rendered;
    }
    $paths = installation_paths();
    $controls = guide_settings();
    $catalog = guide_data();
    $static_guide = direct_instructions( $catalog );
    $contact = esc_url( home_url( '/contact/' ) );
    $nav = [
        'montering'   => [ 'tool', 'Montering', 'Montering' ],
        'stik'        => [ 'plug', 'Find stikket', 'Stik' ],
        'opsaetning'  => [ 'settings', 'Opsætning og billeder', 'Opsætning' ],
        'fejlfinding' => [ 'help', 'Fejlfinding', 'Fejl' ],
        'downloads'   => [ 'book', 'Manualer og downloads', 'Manualer' ],
    ];
    ob_start();
    ?>
    <main id="azig" lang="da" aria-labelledby="azig-title" data-memory="<?php echo (int) $controls['memory']; ?>" data-related="<?php echo (int) $controls['related']; ?>" class="<?php echo $static_guide ? 'ag-direct' . ( str_contains( $static_guide, '<ol>' ) ? '' : ' ag-locked' ) : ''; ?>">
        <a class="ag-skip" href="#montering">Gå til vejledningen</a>
        <div class="ag-hero">
            <img class="ag-hero-photo" alt="" src="<?php echo esc_url( asset( 'bilradio.webp' ) ); ?>" width="2098" height="749" fetchpriority="high">
            <div class="ag-inner">
                <div class="ag-hero-copy">
                    <div class="ag-eyebrow">AZOM Brugersupport</div>
                    <h1 id="azig-title"><?php echo esc_html( $controls['headline'] ); ?></h1>
                    <p><?php echo esc_html( $controls['intro'] ); ?></p>
                    <div class="ag-finder ag-interactive" role="search" aria-label="Find monteringsguide">
                        <label class="ag-sr" for="azig-search">Bilmodel, AZOM-model, tilbehør eller varenummer</label>
                        <div class="ag-searchbox">
                            <?php echo icon( 'search', 23 ); ?>
                            <input id="azig-search" type="search" role="combobox" aria-expanded="false" aria-autocomplete="list" aria-controls="azig-list" autocomplete="off" spellcheck="false" maxlength="80" enterkeyhint="search" placeholder="<?php echo esc_attr( $controls['search'] ); ?>">
                            <button class="ag-clear" type="button" aria-label="Ryd søgefelt" hidden><?php echo icon( 'close' ); ?></button>
                            <button class="ag-go" type="button" aria-label="Find guide"><span>Find guide</span><?php echo icon( 'arrow' ); ?></button>
                        </div>
                        <div class="ag-popup" hidden>
                            <div id="azig-list" role="listbox" aria-label="Vejledninger"></div>
                            <div class="ag-empty" hidden>
                                <strong>Vi fandt ikke den model</strong>
                                <p>Prøv fx “V70” eller varenummeret fra din ordrebekræftelse.</p>
                                <a href="#enheder">Vælg enhedstype</a>
                                <a href="<?php echo $contact; ?>">Spørg AZOM</a>
                            </div>
                        </div>
                        <span class="ag-sr" role="status" id="azig-count"></span>
                    </div>
                    <div class="ag-quick ag-interactive">
                        <span>Prøv fx</span>
                        <?php foreach ( $controls['quick'] as $q ) : ?>
                            <button type="button" data-search="<?php echo esc_attr( $q ); ?>"><?php echo esc_html( $q ); ?></button>
                        <?php endforeach; ?>
                    </div>
                    <noscript><p>Med JavaScript kan du også søge efter din bil eller dit tilbehør.</p></noscript>
                </div>
            </div>
        </div>

        <nav class="ag-nav" aria-label="På denne side">
            <div class="ag-inner">
                <?php foreach ( $nav as $id => [ $glyph, $name, $short ] ) : ?>
                    <a href="#<?php echo esc_attr( $id ); ?>"><?php echo icon( $glyph ); ?><span class="ag-wide-label"><?php echo esc_html( $name ); ?></span><span class="ag-short-label"><?php echo esc_html( $short ); ?></span></a>
                <?php endforeach; ?>
            </div>
        </nav>

        <div class="ag-inner ag-body">
            <?php if ( '' !== $controls['notice'] ) : ?>
                <p class="ag-editor-note"><strong>Fra AZOM</strong> · <?php echo esc_html( $controls['notice'] ); ?></p>
            <?php endif; ?>
            <section id="montering" aria-label="Montering">
                <?php if ( $static_guide ) : ?>
                    <div class="ag-direct-text ag-fallback"><?php echo $static_guide; ?><p><a href="<?php echo $contact; ?>">Kontakt AZOM</a></p></div>
                <?php endif; ?>
                <div id="azig-model" tabindex="-1" hidden>
                    <div class="ag-model-head">
                        <div><div class="ag-eyebrow" id="azig-model-label">Din bil</div><h2 id="azig-model-name"></h2></div>
                        <button class="ag-text" id="azig-change" type="button"><?php echo icon( 'search', 17 ); ?> Skift model</button>
                    </div>
                    <p id="azig-product" hidden></p>
                    <a class="ag-text" id="azig-manual" hidden><?php echo icon( 'file', 18 ); ?> Åbn produktets manual (PDF)</a>
                    <div id="azig-choices" hidden></div>
                    <div id="azig-guidance" hidden>
                        <h3 id="azig-before">Tjek før du begynder</h3>
                        <ul id="azig-checks"></ul>
                        <div id="azig-references"></div>
                        <p id="azig-scope" class="ag-muted"></p>
                    </div>
                    <a id="azig-stop" class="ag-cta" href="<?php echo $contact; ?>" hidden>Kontakt AZOM før montering <?php echo icon( 'arrow', 18 ); ?></a>
                    <button class="ag-text ag-reset" type="button" id="azig-reset">Vis generel guide</button>
                </div>

                <div class="ag-columns">
                    <div class="ag-work">
                        <div class="ag-heading">
                            <h2 tabindex="-1" id="azig-plan-title">Montering trin for trin</h2>
                            <div class="ag-progress ag-interactive">
                                <span id="azig-done" role="status">0 af 6 trin</span>
                                <progress max="6" value="0" aria-label="Afsluttede trin"></progress>
                            </div>
                        </div>
                        <noscript>
                            <p><strong>Vigtigt</strong> · Har du en VLX 9″ til Volvo XC60 2008–17 eller en e-Golf, så vent med monteringen og <a href="<?php echo $contact; ?>">kontakt AZOM</a>.</p>
                            <?php foreach ( $paths as $key => $path ) : ?>
                                <a href="#azig-<?php echo esc_attr( $key ); ?>"><?php echo esc_html( $path['name'] ); ?></a>
                            <?php endforeach; ?>
                        </noscript>
                        <?php foreach ( $paths as $key => $path ) : ?>
                            <div class="ag-plan" data-plan="<?php echo esc_attr( $key ); ?>" id="azig-<?php echo esc_attr( $key ); ?>">
                                <h3 class="ag-fallback"><?php echo esc_html( $path['name'] ); ?></h3>
                                <?php foreach ( $path['steps'] as $i => $step ) :
                                    $task = array_shift( $step ); ?>
                                    <details class="ag-step" <?php echo 0 === $i ? 'open' : ''; ?>>
                                        <summary>
                                            <span class="ag-num"><span><?php echo (int) $i + 1; ?></span><?php echo icon( 'tick', 18 ); ?></span>
                                            <span><?php echo esc_html( $task ); ?></span>
                                            <?php echo icon( 'down' ); ?>
                                        </summary>
                                        <div class="ag-step-content">
                                            <ul>
                                                <?php foreach ( $step as $line ) : ?>
                                                    <li><?php echo esc_html( $line ); ?></li>
                                                <?php endforeach; ?>
                                            </ul>
                                            <?php if ( 0 === $i ) : ?>
                                                <div class="ag-caution"><?php echo icon( 'warn', 19 ); ?><p><strong>Sikkerhed først.</strong> Arbejd kun i en parkeret bil. Stop ved ukendte stik, airbags eller højspænding. Følg altid bilens og sættets vejledning.</p></div>
                                            <?php endif; ?>
                                            <div class="ag-step-controls ag-interactive">
                                                <label><input type="checkbox" autocomplete="off"><span>Trin <?php echo (int) $i + 1; ?> udført</span></label>
                                                <?php if ( $i + 1 < count( $path['steps'] ) ) : ?>
                                                    <button class="ag-text ag-next" type="button">Næste trin <?php echo icon( 'arrow', 17 ); ?></button>
                                                <?php else : ?>
                                                    <a class="ag-text" href="#fejlfinding">Har du problemer? <?php echo icon( 'arrow', 17 ); ?></a>
                                                <?php endif; ?>
                                            </div>
                                        </div>
                                    </details>
                                <?php endforeach; ?>
                            </div>
                        <?php endforeach; ?>
                        <div class="ag-plan" data-plan="accessory" id="azig-accessory" hidden></div>
                        <div class="ag-progress-foot ag-interactive">
                            <span id="azig-memory"></span>
                            <button class="ag-text" type="button" id="azig-restart" hidden>Nulstil trin</button>
                        </div>
                    </div>

                    <div class="ag-aside ag-interactive" id="enheder" role="group" aria-label="Din enhed">
                        <div class="ag-device ag-accessory-side" hidden>
                            <h2>Før du starter</h2>
                            <p>Hav sættets vejledning ved hånden. Parkér sikkert, og stop ved ukendte stik, airbags eller højspænding.</p>
                            <button type="button" class="ag-text" id="azig-other"><?php echo icon( 'search', 16 ); ?> Find en anden vare</button>
                        </div>
                        <div class="ag-device">
                            <h2>Hvad skal du montere?</h2>
                            <div class="ag-types">
                                <?php foreach ( $paths as $key => $path ) : ?>
                                    <button type="button" data-device="<?php echo esc_attr( $key ); ?>" aria-pressed="<?php echo 'radio' === $key ? 'true' : 'false'; ?>">
                                        <img src="<?php echo esc_url( asset( $key . '.webp' ) ); ?>" alt="" width="90" height="54">
                                        <span><strong><?php echo esc_html( $path['name'] ); ?></strong><small><?php echo esc_html( $path['note'] ); ?></small></span>
                                        <span class="ag-choice"><?php echo icon( 'tick', 14 ); ?></span>
                                    </button>
                                <?php endforeach; ?>
                            </div>
                        </div>
                        <div class="ag-actions">
                            <button class="ag-print" type="button"><?php echo icon( 'print', 18 ); ?> Udskriv guide</button>
                            <button class="ag-share" type="button"><?php echo icon( 'link', 18 ); ?> Kopiér link</button>
                        </div>
                        <div id="azig-feedback" role="status"></div>
                        <div id="azig-related" hidden>
                            <h3><?php echo icon( 'book', 19 ); ?> Hjælp til din montering</h3>
                            <div class="ag-guide-links"></div>
                        </div>
                    </div>
                </div>
            </section>

            <section id="stik" class="ag-section" aria-labelledby="azig-stik">
                <h2 id="azig-stik">Find stikket på din radio</h2>
                <p>Vælg den bagside, der ligner din radio. Vælg derefter et stik for at se placering og funktion.</p>
                <?php connector_board(); ?>
                <h3 class="ag-parts-title">Genkend tilbehøret</h3>
                <div class="ag-parts">
                    <?php foreach ( connectors() as $key => [ $name, $caption, $intro, $tip ] ) : ?>
                        <details>
                            <summary>
                                <img src="<?php echo esc_url( asset( $key . '.webp' ) ); ?>" width="220" height="124" loading="lazy" alt="">
                                <span><strong><?php echo esc_html( $name ); ?></strong><small><?php echo esc_html( $caption ); ?></small></span>
                                <?php echo icon( 'down', 18 ); ?>
                            </summary>
                            <div class="ag-copy">
                                <p><?php echo esc_html( $intro ); ?></p><p><?php echo esc_html( $tip ); ?></p>
                                <?php guide_links( [ 'quadlock' => [ 'iso', 'can' ], 'fakra' => [ 'wifi', 'fm' ], 'dab' => [ 'dab' ], 'kamera' => [ 'bakkamera', 'signal' ] ][ $key ] ); ?>
                                <?php if ( 'fakra' === $key ) : ?>
                                    <a href="https://www.youtube.com/watch?v=ZyVjG2l3tvk">Se placering af GPS-antenne · 5 min. på engelsk <?php echo icon( 'external', 15 ); ?></a>
                                <?php endif; ?>
                            </div>
                        </details>
                    <?php endforeach; ?>
                </div>
                <?php if ( $controls['catalog'] && ! empty( $catalog['recent'] ) ) : ?>
                    <div class="ag-catalog ag-interactive">
                        <div class="ag-catalog-head">
                            <h3 id="azig-latest">Senest tilføjede varer</h3>
                            <button class="ag-text" type="button" id="azig-expand" aria-expanded="false" aria-controls="azig-items">Vis alle <?php echo count( $catalog['recent'] ); ?> varer <?php echo icon( 'down', 16 ); ?></button>
                        </div>
                        <div id="azig-filter" hidden>
                            <label for="azig-filter-field">Søg efter produkt eller varenummer</label>
                            <input type="search" id="azig-filter-field" maxlength="80" autocomplete="off" placeholder="Fx DAB+, bakkamera eller MX4">
                            <span role="status" id="azig-total"></span>
                        </div>
                        <div id="azig-items" aria-labelledby="azig-latest"></div>
                    </div>
                <?php endif; ?>
            </section>
            <?php handbook_view(); ?>
            <div class="ag-lower">
                <section id="telefon" class="ag-section" aria-labelledby="azig-phone">
                    <h2 id="azig-phone">CarPlay og Android Auto</h2>
                    <p>På AZOM kan appen hedde Car Link, Car Link 2.0, ZLINK eller Tlink5. Kontrollér, om din version kræver en adapter.</p>
                    <?php guide_links( [ 'mobil' ] ); ?>
                    <details class="ag-row" open>
                        <summary>Apple CarPlay <?php echo icon( 'down' ); ?></summary>
                        <div class="ag-copy">
                            <ol>
                                <li>Slå Siri til. Åbn CarPlay-funktionen på din AZOM-enhed.</li>
                                <li>Brug USB-porten til data og et egnet kabel. Til trådløs CarPlay skal Wi-Fi og Bluetooth være slået til.</li>
                                <li>Vælg enheden under Indstillinger → Generelt → CarPlay på din iPhone. Godkend forbindelsen.</li>
                            </ol>
                            <a href="https://support.apple.com/da-dk/108415">Apples danske vejledning <?php echo icon( 'external', 16 ); ?></a>
                        </div>
                    </details>
                    <details class="ag-row">
                        <summary>Android Auto <?php echo icon( 'down' ); ?></summary>
                        <div class="ag-copy">
                            <ol>
                                <li>Åbn Android Auto-funktionen på radioen. Lås telefonen op.</li>
                                <li>Brug et USB-datakabel på under en meter uden hub eller forlænger. Ved trådløs forbindelse skal du slå Bluetooth, Wi-Fi og placering til og parre telefonen via Bluetooth.</li>
                                <li>Godkend beskederne på telefonen. Vælg Android Auto på radioen, og prøv navigation og lyd.</li>
                            </ol>
                            <a href="https://support.google.com/androidauto/answer/6348029?hl=da">Googles danske vejledning <?php echo icon( 'external', 16 ); ?></a>
                        </div>
                    </details>
                </section>
                <section id="fejlfinding" class="ag-section" aria-labelledby="azig-trouble">
                    <h2 id="azig-trouble">Fejlfinding</h2>
                    <p>Vælg det, du oplever.</p>
                    <?php foreach ( troubleshooting() as $key => [ $title, $answer ] ) : ?>
                        <details class="ag-row" id="azig-<?php echo esc_attr( $key ); ?>">
                            <summary><?php echo esc_html( $title ); ?><?php echo icon( 'plus' ); ?></summary>
                            <div class="ag-copy">
                                <p><?php echo esc_html( $answer ); ?></p>
                                <?php guide_links( [
                                    'stroem' => [ 'koeling', 'iso' ], 'sluk' => [ 'batteri' ], 'lyd' => [ 'lyd', 'mikrofon' ],
                                    'rat' => [ 'can', 'rat' ], 'signal' => [ 'dab', 'fm', 'wifi' ], 'sort' => [ 'signal' ], 'mobil' => [ 'mobil' ],
                                ][ $key ] ?? [] ); ?>
                                <?php if ( 'mobil' === $key ) : ?>
                                    <a href="https://support.apple.com/da-dk/105109">Hjælp til CarPlay</a> ·
                                    <a href="https://support.google.com/androidauto/answer/6348190?hl=da">Hjælp til Android Auto</a>
                                <?php endif; ?>
                            </div>
                        </details>
                    <?php endforeach; ?>
                </section>
            </div>

            <section id="downloads" class="ag-section" aria-labelledby="azig-download">
                <h2 id="azig-download">Manualer og downloads</h2>
                <?php manual_library(); ?>
                <div class="ag-downloads">
                    <a class="ag-file" href="<?php echo esc_url( asset( 'azom-tjekliste.pdf' ) ); ?>" download="AZOM-tjekliste.pdf">
                        <?php echo icon( 'file', 26 ); ?>
                        <span><strong>Hent tjeklisten til bilen</strong><small>Udfyld på skærmen eller print · PDF, 1 side</small></span>
                        <?php echo icon( 'download', 21 ); ?>
                    </a>
                    <button class="ag-file ag-print ag-interactive" type="button">
                        <?php echo icon( 'print', 26 ); ?>
                        <span><strong>Gem din guide som PDF</strong><small>Vælg “Gem som PDF” i udskriftsvinduet</small></span>
                        <?php echo icon( 'arrow' ); ?>
                    </button>
                </div>
                <details class="ag-sources ag-row">
                    <summary>Billedguider til udvalgte biler <?php echo icon( 'down' ); ?></summary>
                    <div class="ag-copy">
                        <p>Brug billederne til at genkende front og beslag. Eksterne vejledninger viser producentens eget sæt. Følg kun diagrammet til din bil og din AZOM-enhed ved tilslutning. Vejledninger mærket "Til montøren" er til professionel montering.</p>
                        <div class="ag-links">
                            <?php foreach ( guide_data()['kilder'] ?? [] as [ $label, $note, $url ] ) : ?>
                                <a href="<?php echo esc_url( $url ); ?>"><strong><?php echo esc_html( $label ); ?></strong> <small><?php echo esc_html( $note ); ?></small></a>
                            <?php endforeach; ?>
                        </div>
                    </div>
                </details>
            </section>

            <section class="ag-support" aria-labelledby="azig-support">
                <div>
                    <h2 id="azig-support"><?php echo icon( 'support', 25 ); ?> Er du i tvivl?</h2>
                    <p>Oplys bilmodel, årgang, AZOM-varenummer og hvad du har prøvet. Hav et foto af fronten og eventuelle synlige stik klar. Skjul nummerplade og personlige oplysninger.</p>
                    <p><a href="<?php echo esc_url( 'mailto:' . $controls['email'] ); ?>"><?php echo esc_html( $controls['email'] ); ?></a> · <a href="https://www.facebook.com/AzomDanmark/">AZOM på Facebook</a></p>
                    <button class="ag-copy-help ag-interactive" type="button"><?php echo icon( 'copy', 16 ); ?> Kopiér en huskeliste til support</button>
                    <span id="azig-copy-status" role="status"></span>
                    <textarea id="azig-note" aria-label="Huskeliste til support" readonly hidden></textarea>
                </div>
                <a class="ag-cta" href="<?php echo $contact; ?>">Kontakt AZOM <?php echo icon( 'arrow', 18 ); ?></a>
            </section>
            <a class="ag-top" href="#azig"><?php echo icon( 'up', 17 ); ?> Til toppen</a>
        </div>
        <dialog id="azig-picture" aria-labelledby="azig-caption">
            <div class="ag-photo-head">
                <h3 id="azig-caption"></h3>
                <button type="button" aria-label="Luk billede"><?php echo icon( 'close' ); ?></button>
            </div>
            <div class="ag-preview"></div>
            <div class="ag-photo-foot">
                <button type="button" class="ag-text" id="azig-zoom" aria-pressed="false"><?php echo icon( 'zoom', 18 ); ?> <span>Zoom ind</span></button>
                <a><?php echo icon( 'external', 16 ); ?> Åbn i fuld størrelse</a>
            </div>
        </dialog>
        <?php if ( collect_usage() ) : ?>
            <script id="azig-stats" type="application/json"><?php echo wp_json_encode( metrics_config( $catalog ), JSON_HEX_TAG | JSON_HEX_AMP | JSON_UNESCAPED_SLASHES ); ?></script>
        <?php endif; ?>
        <script id="azig-data" type="application/json"><?php echo wp_json_encode( $catalog, JSON_HEX_TAG | JSON_HEX_AMP | JSON_UNESCAPED_UNICODE | JSON_UNESCAPED_SLASHES ); ?></script>
    </main>
    <?php
    $rendered = (string) ob_get_clean();
    return $rendered;
}
