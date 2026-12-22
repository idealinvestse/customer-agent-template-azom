<?php
namespace AzomDK\Instruktioner;

defined( 'ABSPATH' ) || exit;

function usage_chart( array $report ): void {
    $sum = $report['sum'];
    $enabled = guide_settings()['statistics'];
    $series = [];
    foreach ( $report['series'] as $date => $day ) {
        $series[ $date ] = totals( [ $day ] )['sum'];
    }
    if ( ! array_sum( $sum ) ) {
        ?>
        <div class="azic-empty">
            <span class="azic-box azic-blue"><?php echo console_icon( 'chart-area' ); ?></span>
            <strong><?php echo $enabled ? 'Inga händelser under perioden' : 'Statistiken är avstängd'; ?></strong>
            <p><?php echo $enabled ? 'När besökare tillåter statistik och använder guiden visas utvecklingen här. Dina egna administratörsbesök räknas inte.' : 'Du kan aktivera mätningen i inställningarna.'; ?></p>
            <?php echo admin_link( console_url( 'settings' ) . '#azic-privacy', 'Se mätinställningar' ); ?>
        </div>
        <?php
        return;
    }
    $metrics = [ 'view', 'topic', 'complete', 'miss', 'pdf', 'contact' ];
    $first = array_key_first( $series );
    $last = array_key_last( $series );
    ?>
    <div class="azic-chart">
        <label>Visa <select aria-label="Mätvärde i diagrammet"><?php foreach ( $metrics as $field ) {
            echo '<option value="' . esc_attr( $field ) . '">' . esc_html( METRIC_NAMES[ $field ] ) . '</option>';
        } ?></select></label>
        <?php foreach ( $metrics as $metric ) :
            $values = array_column( $series, $metric );
            $max = max( 1, max( $values ) );
            $past = $report['past'][ $metric ] ?? 0;
            ?>
            <div class="azic-plot" data-series="<?php echo esc_attr( $metric ); ?>" <?php echo 'view' === $metric ? '' : 'hidden'; ?>>
                <strong><?php echo (int) $sum[ $metric ]; ?></strong>
                <?php if ( $past ) : ?>
                    <small><?php echo esc_html( sprintf( '%+d', round( 100 * ( $sum[ $metric ] - $past ) / $past ) ) ); ?> % jämfört med föregående period</small>
                <?php endif; ?>
                <div class="azic-bars" role="img" aria-label="<?php echo esc_attr( METRIC_NAMES[ $metric ] . ' per dag. Högsta värde ' . max( $values ) . '. Exakta värden finns i tabellen.' ); ?>">
                    <?php foreach ( $series as $date => $day ) : ?>
                        <span title="<?php echo esc_attr( $date . ' · ' . $day[ $metric ] ); ?>"><i style="height:<?php echo (float) round( 100 * $day[ $metric ] / $max, 2 ); ?>%"></i></span>
                    <?php endforeach; ?>
                </div>
                <div class="azic-chart-axis"><span><?php echo esc_html( $first ); ?></span><span><?php echo esc_html( $last ); ?></span></div>
            </div>
        <?php endforeach; ?>
        <details class="azic-expand"><summary>Visa dag för dag</summary>
            <div class="azic-table"><table><thead><tr><th>Dag</th><?php foreach ( $metrics as $field ) { echo '<th>' . esc_html( METRIC_NAMES[ $field ] ) . '</th>'; } ?></tr></thead><tbody>
            <?php foreach ( array_reverse( $series, true ) as $date => $day ) : ?>
                <tr><th scope="row"><?php echo esc_html( $date ); ?></th>
                <?php foreach ( $metrics as $field ) { echo '<td>' . (int) $day[ $field ] . '</td>'; } ?></tr>
            <?php endforeach; ?>
            </tbody></table></div>
        </details>
    </div>
    <?php
}

function render_analytics( array $r, array $products, array $topics ): void {
    $s = $r['sum'];
    $details = $r['details'];
    $searches = $s['search'] + $s['miss'];
    $answers = $s['yes'] + $s['no'];
    $period = $r['days'];
    $filters = '';
    foreach ( [ 7, 30, 90 ] as $days ) {
        if ( $days <= guide_settings()['retention'] ) {
            $filters .= admin_link( console_url( 'analytics', [ 'days' => $days ] ), $days . ' dagar', $days === $period );
        }
    }
    section_title( 'Användningsstatistik', 'Händelser med samtycke, summerade per dag i butikens tidszon.',
        '<div class="azic-actions">' . $filters . '</div>' );
    if ( ! guide_settings()['statistics'] ) {
        echo '<p class="azic-notice azic-warning">Insamlingen är pausad. Tidigare statistik ligger kvar under den valda lagringstiden.</p>';
    }
    ?>
    <div class="azic-kpis">
        <?php
        console_card( 'Sidvisningar', $s['view'], $s['topic'] . ' öppnade ämnen', 'visibility', '#azic-daily' );
        console_card( 'Sökningar', $searches, $s['miss'] . ' utan träff', 'search', '#azic-signals', 'blue' );
        console_card( 'Slutförda checklistor', $s['complete'], $s['start'] . ' påbörjade', 'yes-alt', '#azic-signals', 'violet' );
        console_card( 'Hjälpte guiden?', $answers ? round( 100 * $s['yes'] / $answers ) . ' % ja' : '–', $answers . ' svar', 'format-chat', '#azic-feedback', 'amber' );
        ?>
    </div>
    <div class="azic-split">
        <section class="azic-card" id="azic-daily">
            <?php section_title( 'Utveckling över tid', 'Avser ' . $period . ' dagar inklusive idag.' ); usage_chart( $r ); ?>
        </section>
        <section class="azic-card" id="azic-signals">
            <h3>Vad behöver följas upp?</h3>
            <?php if ( $s['miss'] ) : ?>
                <p><?php echo (int) round( 100 * $s['miss'] / $searches ); ?> % av sökningarna gav ingen träff. Kontrollera vanliga stavningar, modellnamn och sökord i guiderna.</p>
            <?php endif; ?>
            <?php foreach ( [ 'view', 'search', 'miss', 'start', 'complete', 'stop', 'pdf', 'zoom', 'share', 'print', 'contact' ] as $metric ) : ?>
                <div class="azic-pair"><span><?php echo esc_html( METRIC_NAMES[ $metric ] ); ?></span><strong><?php echo (int) $s[ $metric ]; ?></strong></div>
            <?php endforeach; ?>
        </section>
    </div>
    <section class="azic-card" id="azic-feedback">
        <?php section_title( 'Guider och kundomdömen', 'Omdömen visas bara för ämnen med registrerad aktivitet.', admin_link( console_url( 'guides' ), 'Alla guider' ) ); ?>
        <div class="azic-table"><table><thead><tr><th>Guide</th><th>Öppningar</th><th>Ja</th><th>Nej</th><th>Hjälpte</th></tr></thead><tbody>
        <?php $active = array_filter( $topics, static fn( $row ) => $row['views'] || $row['no'] || $row['yes'] );
        uasort( $active, static fn( $a, $b ) => $b['views'] <=> $a['views'] );
        foreach ( $active as $key => $topic ) :
            $responses = $topic['yes'] + $topic['no']; ?>
            <tr><td><a href="<?php echo esc_url( console_url( 'guides', [ 'edit' => $key ] ) ); ?>"><?php echo esc_html( $topic['topic']['title'] ); ?></a></td>
                <td><?php echo (int) $topic['views']; ?></td><td><?php echo (int) $topic['yes']; ?></td><td><?php echo (int) $topic['no']; ?></td>
                <td><?php echo $responses ? (int) round( 100 * $topic['yes'] / $responses ) . ' %' : '–'; ?></td>
            </tr>
        <?php endforeach; ?>
        <?php if ( ! $active ) : ?><tr><td colspan="5">Inga öppnade ämnen eller omdömen ännu.</td></tr><?php endif; ?>
        </tbody></table></div>
    </section>
    <div class="azic-columns">
        <?php foreach ( [ 'product' => 'Valda produkter', 'car' => 'Valda bilprofiler', 'pdf' => 'PDF-klick', 'device' => 'Vald enhetstyp' ] as $key => $title ) : ?>
            <section class="azic-card">
                <h3><?php echo esc_html( $title ); ?></h3>
                <?php if ( empty( $details[ $key ] ) ) : ?><p>Inga händelser under perioden.</p><?php endif; ?>
                <?php foreach ( array_slice( $details[ $key ] ?? [], 0, 10, true ) as $id => $count ) :
                    $title = match ( $key ) {
                        'product' => isset( $products[ $id ] ) ? $products[ $id ]['item']['name'] . ' · #' . $id : 'Tidigare produkt',
                        'car' => guide_library()['biler'][ $id ]['title'] ?? 'Tidigare profil',
                        'device' => guide_options()[ $id ] ?? 'Tillbehör',
                        default => original_handbook()['manuals'][ $id ][0] ?? ( 'tjekliste' === $id ? 'Checklista' : 'Produktmanual' ),
                    }; ?>
                    <div class="azic-pair"><span><?php echo esc_html( $title ); ?></span><strong><?php echo (int) $count; ?></strong></div>
                <?php endforeach; ?>
            </section>
        <?php endforeach; ?>
    </div>
    <section class="azic-card">
        <h3>Så räknas statistiken</h3>
        <p>En sidvisning, ett ämne eller ett produktval räknas högst en gång per laddad sida och val. Sökningar räknas efter en kort paus. En checklista påbörjas vid första markeringen och slutförs när samtliga steg är markerade. En återupptagen checklista kan därför ha börjat en annan dag.</p>
        <p>Siffrorna visar aktivitet, inte unika personer eller bekräftade installationer. PDF-klick visar intresse för filen. Uppgifterna saknar fritext, IP-adress och kund-ID. Besök utan samtycke och egna administratörsbesök ingår inte.</p>
        <?php console_form( 'export' ); ?>
        <input type="hidden" name="days" value="<?php echo (int) $period; ?>">
        <button class="azic-btn" type="submit"><?php echo icon( 'download', 16 ); ?> Exportera perioden som CSV</button></form>
    </section>
    <?php
}

function render_links( array $links ): void {
    $filters = [ '' => 'Alla länkar', 'check' => 'Att kontrollera', 'error' => 'Saknas', 'inspect' => 'Manuell kontroll',
        'unknown' => 'Ej testade', 'ok' => 'Godkända', 'verified' => 'Verifierade separat',
        'manuals' => 'PDF och original', 'cars' => 'Bilspecifikt' ];
    section_title( 'Länkar och manualer', 'Lokala filer kontrolleras när vyn öppnas. Externa länkar testas när du väljer det.' );
    ?>
    <section class="azic-card azic-list" data-limit="20" data-probe="<?php echo esc_attr( wp_create_nonce( 'azig-probe' ) ); ?>">
        <div class="azic-head">
            <div><h3><?php echo count( $links ); ?> källor och filer</h3><p id="azic-link-status" role="status">Länkar som inte kontrollerats på 30 dagar markeras för ny kontroll.</p></div>
            <div class="azic-actions"><button type="button" class="azic-btn azic-primary" data-batch>Testa urvalet</button>
                <button type="button" class="azic-btn" data-cancel hidden>Avbryt</button></div>
        </div>
        <p>Kontrollen läser början av svaret. Öppna länken för att kontrollera innehållet eller spela upp en film. Om en webbplats blockerar testet kan du bekräfta att du kontrollerat länken separat. Bekräftelsen gäller i 30 dagar eller till nästa test.</p>
        <?php library_filters( 'Sök titel, domän eller adress', $filters ); ?>
        <div class="azic-table"><table><thead><tr><th>Resurs</th><th>Typ</th><th>Senaste kontroll</th><th>Åtgärd</th></tr></thead><tbody>
        <?php foreach ( $links as $key => $link ) :
            $state = $link['status'];
            $flags = [ $state ];
            if ( ! empty( $link['confirmed'] ) ) { $flags[] = 'verified'; }
            if ( 'ok' !== $state || $link['time'] < time() - 30 * DAY_IN_SECONDS ) {
                $flags[] = 'check';
            }
            if ( in_array( $link['group'], [ 'PDF', 'Original' ], true ) ) { $flags[] = 'manuals'; }
            if ( str_starts_with( $key, 'car-' ) ) { $flags[] = 'cars'; }
            ?>
            <tr data-index="<?php echo esc_attr( $link['url'] ); ?>" data-flags="<?php echo esc_attr( implode( ' ', $flags ) ); ?>">
                <td><a class="azic-title" href="<?php echo esc_url( $link['url'] ); ?>" target="_blank" rel="noopener noreferrer"><?php echo esc_html( $link['label'] ) . ' ' . icon( 'external', 13 ); ?></a>
                    <small><?php echo esc_html( $link['host'] ); ?></small></td>
                <td><?php echo esc_html( $link['group'] ); ?></td>
                <td class="azic-result"><?php echo console_chip( $link['result'], $state ); ?><small><?php echo esc_html( console_time( $link['time'] ) ); ?></small></td>
                <td><div class="azic-actions"><?php if ( ! $link['file'] ) : ?>
                    <button class="azic-btn" type="button" data-test="<?php echo esc_attr( $key ); ?>">Testa</button>
                    <button class="azic-btn" type="button" data-verify="<?php echo esc_attr( link_review_key( $link ) ); ?>" <?php echo 'inspect' === $state ? '' : 'hidden'; ?>>Verifiera separat</button>
                    <?php endif; ?><?php echo copy_button( $link['url'], 'Kopiera ' . $link['label'] ); ?></div></td>
            </tr>
        <?php endforeach; ?>
        </tbody></table></div>
        <?php library_footer(); ?>
    </section>
    <?php
}

function render_audit( array $checks, array $products, array $topics ): void {
    section_title( 'Kontroller', 'Kontrollerna körs på nytt när sidan öppnas. Externa svar hämtas från senaste länktestet.',
        admin_link( console_url( 'checks' ), 'Kör kontroller igen', true ) );
    $status = [ 'ok' => 'Godkänd', 'inspect' => 'Följ upp', 'error' => 'Åtgärda' ];
    ?>
    <section class="azic-card"><h3>System och innehåll</h3>
        <div class="azic-checks">
            <?php foreach ( $checks as $row ) : ?>
                <a class="azic-check" href="<?php echo esc_url( $row['href'] ); ?>">
                    <?php echo console_chip( $status[ $row['state'] ], $row['state'] ); ?>
                    <span><strong><?php echo esc_html( $row['label'] ); ?></strong><small><?php echo esc_html( $row['detail'] ); ?></small></span>
                    <?php echo icon( 'arrow', 16 ); ?>
                </a>
            <?php endforeach; ?>
        </div>
    </section>
    <div class="azic-columns">
        <section class="azic-card"><h3>Produktkvalitet</h3>
            <?php foreach ( [ 'hold' => 'Monteringsstopp', 'gate' => 'MMI-kontroll', 'choice' => 'Val av bil', 'nosku' => 'Utan artikelnummer', 'generic' => 'Generella guider' ] as $key => $label ) : ?>
                <a class="azic-pair" href="<?php echo esc_url( console_url( 'products', [ 'filter' => $key ] ) ); ?>"><span><?php echo esc_html( $label ); ?></span><strong><?php echo count( product_subset( $products, $key ) ); ?></strong></a>
            <?php endforeach; ?>
        </section>
        <section class="azic-card"><h3>Redaktionell granskning</h3>
            <?php foreach ( [ 'reviewed' => 'Granskade', 'new' => 'Ej kvitterade', 'edited' => 'Anpassade', 'due' => 'Granska igen', 'negative' => 'Omdömen att läsa' ] as $key => $label ) : ?>
                <a class="azic-pair" href="<?php echo esc_url( console_url( 'guides', [ 'filter' => $key ] ) ); ?>"><span><?php echo esc_html( $label ); ?></span><strong><?php echo count( product_subset( $topics, $key ) ); ?></strong></a>
            <?php endforeach; ?>
        </section>
    </div>
    <?php
}

function console_switch( string $name, bool $checked, string $label, string $description ): void {
    ?>
    <label class="azic-switch">
        <span><strong><?php echo esc_html( $label ); ?></strong><small><?php echo esc_html( $description ); ?></small></span>
        <input type="checkbox" name="<?php echo esc_attr( $name ); ?>" value="1" <?php checked( $checked ); ?>>
    </label>
    <?php
}

function render_settings( array $settings ): void {
    section_title( 'Inställningar', 'Kundtexten visas på danska. Inställningarna gäller bara instruktionssidan.' );
    console_form( 'settings', '', 'azic-settings azic-dirty' );
    ?>
    <div class="azic-split">
        <div>
            <section class="azic-card azic-form">
                <h3>Inledning och sökning</h3>
                <?php
                editor_input( 'headline', 'Sidans rubrik', $settings['headline'], 46, '', 'text', true );
                editor_input( 'intro', 'Inledning', $settings['intro'], 138, '', 'textarea', true );
                editor_input( 'search', 'Hjälptext i sökfältet', $settings['search'], 50, '', 'text', true );
                editor_input( 'quick', 'Snabbsökningar', implode( ', ', $settings['quick'] ), 94, 'En till fyra sökningar. Separera med kommatecken, högst 22 tecken per sökning.', 'text', true );
                editor_input( 'notice', 'Aktuellt meddelande', $settings['notice'], 220, 'Visas ovanför monteringsstegen. Lämna tomt för att ta bort meddelandet.', 'textarea' );
                editor_input( 'email', 'Supportadress', $settings['email'], 90, 'Ange en offentlig adress. Inga mejl skickas härifrån.', 'email', true );
                ?>
            </section>
            <section class="azic-card">
                <h3>Funktioner på kundsidan</h3>
                <?php
                console_switch( 'catalog', $settings['catalog'], 'Produktlista', 'Visa de senaste produkterna och den fullständiga varulistan. Sökning och direktlänkar fungerar alltid.' );
                console_switch( 'related', $settings['related'], 'Rekommenderade guider', 'Visa genvägar som hör ihop med vald produkt eller enhet.' );
                console_switch( 'memory', $settings['memory'], 'Minns avbockade steg', 'Spara checklistans kryss i fliken under besöket. Den funktionen är separat från statistik.' );
                editor_select( 'review', 'Påminn om ny granskning efter', $settings['review'], [ 30 => '30 dagar', 90 => '90 dagar', 180 => '180 dagar', 365 => '365 dagar' ] );
                ?>
            </section>
        </div>
        <aside>
            <section class="azic-card">
                <h3>Förhandsgranskning</h3>
                <div class="azic-hero" lang="da">
                    <small>AZOM Brugersupport</small>
                    <strong data-demo="headline"><?php echo esc_html( $settings['headline'] ); ?></strong>
                    <p data-demo="intro"><?php echo esc_html( $settings['intro'] ); ?></p>
                    <div><span data-demo="search"><?php echo esc_html( $settings['search'] ); ?></span><?php echo icon( 'arrow', 16 ); ?></div>
                </div>
                <p>Kontrollera radbrytningar och svenska ord i kundtexten innan du sparar.</p>
            </section>
            <section class="azic-card" id="azic-privacy">
                <h3>Statistik och samtycke</h3>
                <?php
                console_switch( 'statistics', $settings['statistics'], 'Samla användningsstatistik', 'Kräver ett uttryckligt ja till statistik i butikens samtyckesverktyg. Egna administratörsbesök utesluts.' );
                console_switch( 'feedback', $settings['feedback'], 'Fråga om guiden hjälpte', 'Visa Ja och Nej efter varje ämne för besökare som har tillåtit statistik.' );
                editor_select( 'retention', 'Behåll dagssummor i', $settings['retention'], [ 30 => '30 dagar', 60 => '60 dagar', 90 => '90 dagar', 180 => '180 dagar' ] );
                ?>
                <label class="azic-retention" data-retention="<?php echo (int) $settings['retention']; ?>"><input type="checkbox" name="confirmed" value="1"> Jag godkänner att äldre statistik tas bort om tiden förkortas.</label>
                <p>Endast summerade händelser sparas i WordPress. Inga sökfraser, besökar-ID:n, IP-adresser eller orderuppgifter ingår. Äldre summor tas bort vid nästa statistik- eller panelanrop.</p>
                <?php echo admin_link( console_url( 'analytics' ), 'Visa statistiken' ); ?>
            </section>
        </aside>
    </div>
    <div class="azic-save">
        <span role="status">Inställningarna gäller azom.dk</span>
        <div class="azic-actions"><button class="azic-btn" type="reset">Ångra osparat</button>
            <button type="submit" class="azic-btn azic-primary">Spara inställningar</button></div>
    </div>
    </form>
    <section class="azic-card"><details class="azic-expand"><summary>Radera all användningsstatistik</summary>
        <p>Tar bort samtliga dagssummor och omdömen. Det går inte att ångra. Exportera först om du vill behålla statistiken. Inställningar, guider och produkter påverkas inte.</p>
        <?php console_form( 'clear', '', 'azic-confirm' ); ?>
        <label>Skriv RADERA <input name="verify" type="text" autocomplete="off" required pattern="RADERA"></label>
        <button type="submit" class="azic-btn azic-danger" data-confirm="Radera all statistik och alla omdömen permanent?">Radera permanent</button>
        </form></details>
    </section>
    <?php
}

function render_history(): void {
    section_title( 'Historik och uppdateringar', 'De 30 senaste ändringarna som gjorts i denna panel.' );
    $history = get_option( HISTORY_KEY, [] );
    ?>
    <div class="azic-split">
        <section class="azic-card">
            <h3>Ändringar i panelen</h3>
            <?php if ( ! $history ) : ?>
                <p>Inga sparade ändringar ännu. Här visas när en redaktör ändrar en guide, ett produktval eller en inställning.</p>
            <?php endif; ?>
            <?php foreach ( $history as $key => $entry ) :
                $author = get_userdata( $entry['user'] ); ?>
                <div class="azic-history">
                    <strong><?php echo esc_html( $entry['message'] ); ?></strong>
                    <small><?php echo esc_html( console_time( $entry['time'] ) . ' · ' . ( $author ? $author->display_name : 'Tidigare redaktör' ) . ' · ' . $entry['version'] ); ?></small>
                    <?php if ( null !== $entry['before'] && VERSION === $entry['version'] ) :
                        $previous = $entry['before']; ?>
                        <details class="azic-expand"><summary>Visa föregående version</summary>
                        <?php if ( ! $previous ) { echo '<p>Tilläggets oförändrade originaltext.</p>'; } ?>
                        <dl>
                            <?php foreach ( $previous as $field => $value ) :
                                if ( 'base' === $field ) { continue; }
                                $names = [ 'headline' => 'Rubrik', 'title' => 'Rubrik', 'intro' => 'Inledning', 'search' => 'Sökfält', 'quick' => 'Snabbsökning', 'notice' => 'Meddelande', 'email' => 'E-post', 'related' => 'Rekommendationer', 'catalog' => 'Produktlista', 'memory' => 'Minns kryss', 'statistics' => 'Statistik', 'feedback' => 'Omdömen', 'retention' => 'Lagringstid', 'review' => 'Granskningsintervall', 'keywords' => 'Extra sökord', 'note' => 'Tips', 'steps' => 'Steg' ];
                                $label = is_bool( $value ) ? ( $value ? 'På' : 'Av' ) : implode( ' · ', (array) $value ); ?>
                                <dt><?php echo esc_html( $names[ $field ] ?? $field ); ?></dt><dd><?php echo esc_html( $label ?: '–' ); ?></dd>
                            <?php endforeach; ?>
                        </dl>
                        <?php console_form( 'restore', $key, 'azic-confirm' ); ?>
                        <label><input required name="confirmed" type="checkbox" value="1"> Ersätt nuvarande <?php echo 'settings' === $entry['type'] ? 'inställningar. En kortare lagringstid tar bort äldre statistik.' : 'guideanpassning med denna version.'; ?></label>
                        <button class="azic-btn" type="submit" data-confirm="Återställ den valda versionen?">Återställ denna version</button></form>
                        </details>
                    <?php elseif ( 'product' === $entry['type'] ) : ?>
                        <a href="<?php echo esc_url( console_url( 'products', [ 'edit' => $entry['key'] ] ) ); ?>">Visa produktens guideval</a>
                    <?php endif; ?>
                </div>
            <?php endforeach; ?>
        </section>
        <aside>
            <section class="azic-card"><h3>Installerad version</h3>
                <p><?php echo console_chip( 'AZOM Instruktioner ' . VERSION, 'ok' ); ?></p>
                <p>Produktregistret uppdateras vid sidvisning från WooCommerce. Bilprofiler, säkerhetsvarningar och medföljande PDF-filer levereras med tillägget.</p>
                <?php echo admin_link( console_url( 'checks' ), 'Kontrollera installationen' ); ?>
            </section>
            <section class="azic-card"><h3>Versionsnyheter</h3>
            <p><strong>3.0.1</strong><br>Separat verifiering av blockerade länkar, förbättrad sökning och mobilvy. Oförändrade guider behåller sin granskning.</p>
            <p><strong>3.0.0</strong><br>Administration, redigering, historik, länkkontroller och samtyckesstyrda dagssummor.</p>
                <p><strong>2.0.1</strong><br>Sökbara bildguider, kontakter, manualer och separata utskrifter.</p>
                <p><strong>1.1.0</strong><br>Automatiska produktkopplingar och produktmanualer.</p>
                <?php if ( current_user_can( 'update_plugins' ) ) { echo admin_link( admin_url( 'update-core.php' ), 'WordPress-uppdateringar', false, true ); } ?>
            </section>
        </aside>
    </div>
    <?php
}
