<?php
namespace AzomDK\Instruktioner;

defined( 'ABSPATH' ) || exit;

require_once __DIR__ . '/admin-library.php';
require_once __DIR__ . '/admin-reports.php';

function console_tabs(): array {
    return [
        'overview' => [ 'Översikt', 'dashboard' ], 'products' => [ 'Produkter', 'products' ],
        'guides' => [ 'Guider', 'book-alt' ], 'analytics' => [ 'Statistik', 'chart-bar' ],
        'links' => [ 'Länkar', 'admin-links' ], 'checks' => [ 'Kontroller', 'yes-alt' ],
        'settings' => [ 'Inställningar', 'admin-settings' ], 'history' => [ 'Historik', 'backup' ],
    ];
}

function console_icon( string $name ): string {
    return '<span class="dashicons dashicons-' . esc_attr( $name ) . '" aria-hidden="true"></span>';
}

function console_chip( string $label, string $state = 'info' ): string {
    return '<span class="azic-chip azic-' . esc_attr( $state ) . '">' . esc_html( $label ) . '</span>';
}

function admin_link( string $url, string $label, bool $primary = false, bool $external = false ): string {
    return '<a class="azic-btn' . ( $primary ? ' azic-primary' : '' ) . '" href="' . esc_url( $url ) . '"'
        . ( $external ? ' target="_blank" rel="noopener noreferrer"' : '' ) . '>' . esc_html( $label )
        . ( $external ? icon( 'external', 15 ) : '' ) . '</a>';
}

function copy_button( string $url, string $label = 'Kopiera länk' ): string {
    return '<button type="button" class="azic-btn azic-copy" data-copy="' . esc_attr( $url ) . '" aria-label="'
        . esc_attr( $label ) . '" title="' . esc_attr( $label ) . '">' . icon( 'copy', 16 ) . '</button>';
}

function console_form( string $operation, string $key = '', string $classes = '' ): void {
    echo '<form method="post" class="' . esc_attr( $classes ) . '" action="' . esc_url( admin_url( 'admin-post.php' ) ) . '">';
    echo '<input type="hidden" name="_wpnonce" value="' . esc_attr( wp_create_nonce( 'azig-' . $operation . '-' . $key ) ) . '">';
    foreach ( [ 'action' => 'azig_console', 'operation' => $operation, 'key' => $key,
        'revision' => console_data()['version'], 'release' => VERSION ] as $name => $value ) {
        echo '<input type="hidden" name="' . esc_attr( $name ) . '" value="' . esc_attr( (string) $value ) . '">';
    }
}

function console_messages(): void {
    $items = [
        'saved' => 'Ändringarna är sparade.', 'reviewed' => 'Guiden är markerad som granskad.',
        'cleared' => 'Den sparade statistiken har raderats.', 'unchanged' => 'Inga ändringar behövde sparas.',
        'stale' => 'En nyare version finns. Ladda om sidan och jämför innehållet innan du sparar igen.',
        'busy' => 'En annan ändring sparas just nu. Försök igen om en stund.',
        'manual' => 'PDF-filen måste vara en befintlig offentlig fil i butikens mediebibliotek.',
        'profile' => 'Bilprofilen passar inte den valda guidetypen. Kontrollera typ och modell.',
        'product' => 'Produkten går inte längre att redigera här.', 'hold' => 'Ett försäljningsstopp skyddar denna produkt.',
        'value' => 'Kontrollera fälten och försök igen.', 'email' => 'Ange en giltig e-postadress.',
        'steps' => 'Ange mellan 2 och 14 steg med ett steg per rad.', 'text' => 'En text är för lång eller ett obligatoriskt fält är tomt.',
        'quick' => 'Ange en till fyra sökgenvägar, separerade med kommatecken.',
        'shorter' => 'Bekräfta att äldre statistik får tas bort när lagringstiden förkortas.',
        'save' => 'Ändringen kunde inte sparas i WordPress. Ladda om och kontrollera värdena.',
        'clear' => 'Skriv RADERA för att bekräfta borttagningen.',
    ];
    $code = console_param( 'notice' );
    if ( isset( $items[ $code ] ) ) {
        $success = in_array( $code, [ 'saved', 'reviewed', 'cleared', 'unchanged' ], true );
        echo '<div role="status" class="azic-notice' . ( $success ? '' : ' azic-warning' ) . '">' . esc_html( $items[ $code ] ) . '</div>';
    }
}

function console_page(): void {
    if ( ! current_user_can( CONSOLE_CAP ) ) {
        wp_die( 'Behörighet saknas.', '', [ 'response' => 403 ] );
    }
    $tabs = console_tabs();
    $tab = console_param( 'tab' );
    $tab = isset( $tabs[ $tab ] ) ? $tab : 'overview';
    $data = console_data();
    prune_metrics( $data['settings']['retention'] );
    $page = get_page_by_path( SLUG, OBJECT, [ 'page' ] );
    $live = is_guide( $page ) && is_post_publicly_viewable( $page );
    $report = console_report( 'analytics' === $tab ? selected_period() : 30 );
    $catalog = in_array( $tab, [ 'settings', 'history', 'links', 'guides' ], true ) ? [] : guide_data();
    $products = console_products( $catalog );
    $topics = console_topics( $data, $report );
    $links = in_array( $tab, [ 'overview', 'checks', 'links' ], true ) ? console_links() : [];
    $checks = in_array( $tab, [ 'overview', 'checks' ], true ) ? audit_guide( $products, $topics, $links ) : [];
    ?>
    <div class="wrap" id="azig-console" lang="sv">
        <header class="azic-header">
            <div class="azic-brand"><?php echo icon( 'book', 26 ); ?></div>
            <div class="azic-name"><span>AZOM DK <b> / </b> Kundsupport</span><h1>Instruktioner</h1></div>
            <?php echo console_chip( $live ? 'Publicerad' : 'Ej publicerad', $live ? 'ok' : 'error' ); ?>
            <div class="azic-actions"><?php echo admin_link( guide_url(), 'Visa kundsidan', true, true ); ?></div>
        </header>
        <hr class="wp-header-end">
        <nav class="azic-tabs" aria-label="Instruktioner">
            <?php foreach ( $tabs as $slug => [ $title, $symbol ] ) : ?>
                <a href="<?php echo esc_url( console_url( $slug ) ); ?>" <?php echo $slug === $tab ? 'aria-current="page"' : ''; ?>>
                    <?php echo console_icon( $symbol ) . esc_html( $title ); ?>
                </a>
            <?php endforeach; ?>
        </nav>
        <?php console_messages(); ?>
        <div class="azic-toast" role="status" aria-live="polite"></div>
        <?php
        switch ( $tab ) {
            case 'products': render_products( $products ); break;
            case 'guides': render_topics( $topics ); break;
            case 'analytics': render_analytics( $report, $products, $topics ); break;
            case 'links': render_links( $links ); break;
            case 'checks': render_audit( $checks, $products, $topics ); break;
            case 'settings': render_settings( $data['settings'] ); break;
            case 'history': render_history(); break;
            default: render_overview( $report, $products, $topics, $checks, $catalog );
        }
        ?>
        <footer class="azic-footer"><span>AZOM Instruktioner · <?php echo esc_html( VERSION ); ?></span>
            <a href="<?php echo esc_url( console_url( 'history' ) ); ?>">Ändringar och versioner</a>
            <span>Butikstid · <?php echo esc_html( console_time( time() ) ); ?></span>
        </footer>
    </div>
    <?php
}

function console_card( string $title, $count, string $detail, string $glyph, string $href, string $color = 'green' ): void {
    ?>
    <a class="azic-card azic-kpi" href="<?php echo esc_url( $href ); ?>">
        <span class="azic-box azic-<?php echo esc_attr( $color ); ?>"><?php echo console_icon( $glyph ); ?></span>
        <span><?php echo esc_html( $title ); ?></span>
        <strong><?php echo esc_html( is_int( $count ) ? number_format( $count, 0, ',', ' ' ) : $count ); ?></strong>
        <small><?php echo esc_html( $detail ); ?></small>
    </a>
    <?php
}

function section_title( string $title, string $detail = '', string $action = '' ): void {
    echo '<div class="azic-head"><div><h2>' . esc_html( $title ) . '</h2>';
    if ( $detail ) {
        echo '<p>' . esc_html( $detail ) . '</p>';
    }
    echo '</div>' . $action . '</div>';
}

function render_overview( array $report, array $products, array $topics, array $checks, array $catalog ): void {
    $actions = array_values( array_filter( $checks, static fn( $c ) => 'ok' !== $c['state'] ) );
    $bad = count( array_filter( $actions, static fn( $c ) => 'error' === $c['state'] ) );
    $no_sku = count( product_subset( $products, 'nosku' ) );
    $stops = count( product_subset( $products, 'hold' ) );
    $negative = count( product_subset( $topics, 'negative' ) );
    $steps = array_sum( array_map( static fn( $row ) => count( $row['topic']['steps'] ), $topics ) );
    $lookup = [];
    foreach ( $topics as $key => $row ) {
        $lookup[] = [ $row['topic']['title'], $row['category'], 'Guider', console_url( 'guides', [ 'edit' => $key ] ), $row['topic']['terms'], $key ];
    }
    foreach ( $products as $id => $row ) {
        $item = $row['item'];
        $lookup[] = [ $item['name'] . ' ' . $item['variant'], $item['sku'], 'Produkter', console_url( 'products', [ 'edit' => $id ] ), $row['label'], (string) $id ];
    }
    foreach ( console_tabs() as $key => [ $label ] ) {
        $lookup[] = [ $label, 'Administration', 'Sida', console_url( $key ), '' ];
    }
    ?>
    <section class="azic-command azic-card">
        <div>
            <h2>Vad vill du arbeta med?</h2>
            <p>Sök en guide, en bilmodell eller ett artikelnummer.</p>
        </div>
        <div class="azic-lookup">
            <label><?php echo icon( 'search', 20 ); ?><input type="search" autocomplete="off" placeholder="Sök t.ex. CAN-bus eller Volvo V70" aria-label="Hitta i Instruktioner" aria-controls="azic-results" aria-expanded="false" aria-autocomplete="list" role="combobox"><kbd>/</kbd></label>
            <div id="azic-results" role="listbox" aria-label="Resultat" hidden></div>
            <script type="application/json" id="azic-lookup-data"><?php echo wp_json_encode( $lookup, JSON_HEX_TAG | JSON_HEX_AMP | JSON_UNESCAPED_UNICODE ); ?></script>
        </div>
    </section>
    <div class="azic-kpis">
        <?php
        console_card( 'Aktiva produkter', count( $catalog['recent'] ?? [] ), count( $catalog['biler'] ?? [] ) . ' bil- och enhetsprofiler', 'products', console_url( 'products' ) );
        console_card( 'Guider', count( $topics ), $steps . ' steg i ' . count( handbook()['groups'] ?? [] ) . ' avsnitt', 'book-alt', console_url( 'guides' ), 'blue' );
        console_card( 'Sidvisningar', $report['sum']['view'], 'Senaste ' . $report['days'] . ' dagarna', 'chart-bar', console_url( 'analytics' ), 'violet' );
        console_card( 'Godkända kontroller', ( count( $checks ) - count( $actions ) ) . ' / ' . count( $checks ),
            $bad ? $bad . ' fel behöver åtgärdas' : ( $actions ? count( $actions ) . ' att följa upp' : 'Inga kända problem' ),
            'yes-alt', console_url( 'checks' ), $actions ? 'amber' : 'green' );
        ?>
    </div>
    <div class="azic-split">
        <section class="azic-card">
            <?php section_title( 'Användning', 'Senaste ' . $report['days'] . ' dagarna', admin_link( console_url( 'analytics' ), 'Se statistik' ) ); ?>
            <?php usage_chart( $report ); ?>
        </section>
        <section class="azic-card">
            <?php section_title( 'Att följa upp', 'Färska kontroller och redaktionella råd' ); ?>
            <div class="azic-actions-list">
                <?php
                if ( $negative ) {
                    action_row( 'Läs kundernas omdömen', $negative . ( 1 === $negative ? ' guide' : ' guider' ) . ' har fått fler eller lika många nej som ja.', console_url( 'guides', [ 'filter' => 'negative' ] ), 'format-chat' );
                }
                foreach ( array_slice( $actions, 0, 3 ) as $action ) {
                    action_row( $action['label'], $action['detail'], $action['href'], 'error' === $action['state'] ? 'warning' : 'admin-links' );
                }
                if ( $no_sku ) {
                    action_row( 'Komplettera artikelnummer', $no_sku . ' varor kan bara hittas med namn eller modell.', console_url( 'products', [ 'filter' => 'nosku' ] ), 'tag' );
                }
                if ( $stops ) {
                    action_row( 'Kontrollera monteringsstopp', $stops . ( 1 === $stops ? ' vara visar' : ' varor visar' ) . ' en varning i stället för steg.', console_url( 'products', [ 'filter' => 'hold' ] ), 'shield' );
                }
                if ( ! $stops && ! $no_sku && ! $actions && ! $negative ) {
                    echo '<p>Inga aktiva varningar. Kontrollera gärna nya produkter efter en import.</p>';
                }
                ?>
            </div>
        </section>
    </div>
    <div class="azic-split">
        <section class="azic-card">
            <?php section_title( 'Senast tillagda produkter', 'Uppdateras från WooCommerce', admin_link( console_url( 'products' ), 'Alla produkter' ) ); ?>
            <div class="azic-actions-list">
                <?php foreach ( array_slice( $products, 0, 4, true ) as $id => $row ) {
                    $item = $row['item'];
                    action_row( $item['name'] . ' ' . $item['variant'], $row['label'], console_url( 'products', [ 'edit' => $id ] ), 'products' );
                } ?>
            </div>
        </section>
        <section class="azic-card">
            <?php section_title( 'Kundens genvägar', 'Öppna eller kopiera en direktlänk' ); ?>
            <?php foreach ( [ 'stik' => 'Hitta rätt kontakt', 'opsaetning' => 'Alla bildguider', 'fejlfinding' => 'Felsökning', 'downloads' => 'Manualer och checklista' ] as $hash => $label ) : ?>
                <div class="azic-linkrow"><a href="<?php echo esc_url( guide_url( $hash ) ); ?>" target="_blank" rel="noopener"><?php echo esc_html( $label ) . icon( 'external', 14 ); ?></a><?php echo copy_button( guide_url( $hash ), 'Kopiera ' . $label ); ?></div>
            <?php endforeach; ?>
        </section>
    </div>
    <?php
}

function action_row( string $title, string $sub, string $url, string $glyph ): void {
    echo '<a class="azic-action" href="' . esc_url( $url ) . '">' . console_icon( $glyph ) . '<span><strong>'
        . esc_html( $title ) . '</strong><small>' . esc_html( $sub ) . '</small></span>' . icon( 'arrow', 16 ) . '</a>';
}
