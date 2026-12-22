<?php
namespace AzomDK\Instruktioner;

defined( 'ABSPATH' ) || exit;

function library_filters( string $placeholder, array $choices ): void {
    $filter = console_param( 'filter' );
    ?>
    <div class="azic-filters">
        <label class="azic-find"><?php echo icon( 'search', 18 ); ?><input type="search" aria-label="<?php echo esc_attr( $placeholder ); ?>" placeholder="<?php echo esc_attr( $placeholder ); ?>" autocomplete="off"></label>
        <select aria-label="Filtrera lista">
            <?php foreach ( $choices as $key => $label ) : ?>
                <option value="<?php echo esc_attr( $key ); ?>" <?php selected( $filter, $key ); ?>><?php echo esc_html( $label ); ?></option>
            <?php endforeach; ?>
        </select>
        <span class="azic-found" role="status"></span>
    </div>
    <?php
}

function library_footer(): void {
    echo '<div class="azic-list-empty" hidden>Inga träffar. <button type="button" class="azic-clear">Rensa filtren</button></div>';
    echo '<div class="azic-pages" hidden><button type="button" class="azic-btn" data-page="-1">Föregående</button><span></span><button type="button" class="azic-btn" data-page="1">Nästa</button></div>';
}

function console_flags( array $flags ): string {
    $chips = '';
    foreach ( $flags as $key => $text ) {
        $state = match ( $key ) {
            'conflict', 'badpdf', 'hold' => 'error',
            'gate', 'choice', 'due', 'negative', 'generic' => 'inspect',
            'new', 'nosku' => 'neutral',
            'reviewed', 'pdf' => 'ok',
            default => 'info',
        };
        $chips .= console_chip( $text, $state );
    }
    return $chips ?: console_chip( 'Automatisk', 'ok' );
}

function render_products( array $products ): void {
    $edit = console_param( 'edit' );
    if ( $edit && isset( $products[ $edit ] ) ) {
        render_product_editor( (int) $edit, $products[ $edit ] );
        return;
    }
    if ( $edit ) {
        echo '<p class="azic-notice azic-warning">Produkten har ingen aktiv guide. Kontrollera vara och synlighet i WooCommerce.</p>';
    }
    section_title( 'Produkter', 'Offentliga varor som matchar guidens regler. Även varningar och villkor visas här.',
        admin_link( admin_url( 'edit.php?post_type=product' ), 'WooCommerce', false, true ) );
    $filters = [ '' => 'Alla produkter' ];
    foreach ( [ 'hold' => 'Monteringsstopp', 'choice' => 'Kräver bilval', 'gate' => 'Kontroll av MMI',
        'generic' => 'Generell guide', 'nosku' => 'Utan artikelnummer', 'manual' => 'Egna val',
        'pdf' => 'Produkt-PDF', 'badpdf' => 'Ogiltig PDF', 'conflict' => 'Profilkonflikt' ] as $key => $label ) {
        $filters[ $key ] = $label . ' (' . count( product_subset( $products, $key ) ) . ')';
    }
    ?>
    <section class="azic-card azic-list" data-limit="20">
        <?php library_filters( 'Sök namn, bilmodell eller artikelnummer', $filters ); ?>
        <div class="azic-table"><table><thead><tr><th>Produkt</th><th>Guide eller bilprofil</th><th>Status</th><th>Öppna</th></tr></thead><tbody>
        <?php foreach ( $products as $id => $row ) :
            $item = $row['item'];
            $url = guide_url( 'montering', $id );
            $link = console_url( 'products', [ 'edit' => $id ] );
            ?>
            <tr data-flags="<?php echo esc_attr( implode( ' ', array_keys( $row['flags'] ) ) ); ?>" data-sku="<?php echo esc_attr( $item['sku'] ); ?>" data-index="<?php echo (int) $id; ?>">
                <td><a class="azic-title" href="<?php echo esc_url( $link ); ?>"><?php echo esc_html( $item['name'] . ' ' . $item['variant'] ); ?></a>
                    <small><?php echo esc_html( $item['sku'] ?: 'Utan artikelnummer' ); ?> · #<?php echo (int) $id; ?></small></td>
                <td data-label="Guide"><?php echo esc_html( $row['label'] ); ?></td>
                <td><div class="azic-tags"><?php echo console_flags( $row['flags'] ); ?></div></td>
                <td><div class="azic-actions"><?php echo admin_link( $link, 'Hantera' ) . copy_button( $url, 'Kopiera guidelänk för ' . $item['name'] ); ?></div></td>
            </tr>
        <?php endforeach; ?>
        </tbody></table></div>
        <?php library_footer(); ?>
    </section>
    <?php
}

function editor_input( string $name, string $label, string $value, int $limit, string $hint = '', string $type = 'text', bool $required = false ): void {
    $attr = ' name="' . esc_attr( $name ) . '" id="azic-' . esc_attr( $name ) . '" maxlength="' . $limit . '"'
        . ( $required ? ' required' : '' ) . ( $hint ? ' aria-describedby="hint-' . esc_attr( $name ) . '"' : '' );
    echo '<div class="azic-field"><label for="azic-' . esc_attr( $name ) . '">' . esc_html( $label ) . '</label>';
    if ( 'textarea' === $type ) {
        echo '<textarea' . $attr . ' rows="' . ( 'steps' === $name ? '12' : '3' ) . '">' . esc_textarea( $value ) . '</textarea>';
    } else {
        echo '<input type="' . esc_attr( $type ) . '"' . $attr . ' value="' . esc_attr( $value ) . '">';
    }
    if ( $hint ) {
        echo '<small id="hint-' . esc_attr( $name ) . '">' . esc_html( $hint ) . '</small>';
    }
    echo '</div>';
}

function editor_select( string $name, string $label, $value, array $options ): void {
    echo '<label class="azic-field"><span>' . esc_html( $label ) . '</span><select name="' . esc_attr( $name ) . '">';
    foreach ( $options as $key => $text ) {
        echo '<option value="' . esc_attr( (string) $key ) . '" ' . selected( $value, $key, false ) . '>' . esc_html( $text ) . '</option>';
    }
    echo '</select></label>';
}

function render_product_editor( int $id, array $row ): void {
    $entry = public_product( get_post( $id ) );
    $item = $row['item'];
    $url = guide_url( 'montering', $id );
    $fields = product_controls( $id );
    $choices = guide_options();
    unset( $choices['off'] );
    if ( ! empty( $entry['screen'] ) ) {
        unset( $choices['radio'] );
    }
    $cars = [ '' => 'Automatisk' ];
    foreach ( guide_library()['biler'] ?? [] as $key => $profile ) {
        if ( in_array( $profile['type'], [ 'radio', 'skaerm' ], true ) && isset( $choices[ $profile['type'] ] ) ) {
            $cars[ $key ] = $profile['title'] . ' · ' . $choices[ $profile['type'] ];
        }
    }
    echo admin_link( console_url( 'products' ), '← Alla produkter' );
    section_title( $item['name'] . ' ' . $item['variant'], 'Produkt #' . $id . ' · ' . ( $item['sku'] ?: 'Utan artikelnummer' ),
        '<div class="azic-actions">' . admin_link( $url, 'Visa kundguide', true, true ) . copy_button( $url ) . '</div>' );
    ?>
    <div class="azic-split">
        <section class="azic-card">
            <h3>Produktens instruktioner</h3>
            <p>Ändringarna gäller bara denna vara. Kundtexten ska vara på danska.</p>
            <?php if ( ! empty( $entry['screen'] ) ) : ?>
                <p class="azic-notice">Kontrollera originalradion. För den här modellen är guider som beskriver hur radion tas bort spärrade.</p>
            <?php endif; ?>
            <?php if ( ! $entry || ! current_user_can( 'edit_post', $id ) || $entry['stop'] ) : ?>
                <div class="azic-notice azic-warning">Guideval är låsta för den här varan. Kontrollera behörighet eller aktivt försäljningsstopp.</div>
            <?php else :
                console_form( 'product', (string) $id, 'azic-form azic-dirty' );
                echo '<input type="hidden" name="product_token" value="' . esc_attr( product_edit_token( $id ) ) . '">';
                editor_select( 'kind', 'Guidetyp', $fields[ MODE_KEY ], $choices );
                editor_select( 'vehicle', 'Bilprofil', $fields[ CAR_KEY ], $cars );
                editor_input( 'tip', 'Extra kontrollpunkt på danska', $fields[ TIP_KEY ], 400, 'Visas för kunden. Undvik uppgifter om kunder eller beställningar.', 'textarea' );
                editor_input( 'manual', 'Produktmanual', $fields[ PDF_KEY ], 410, 'Direktlänk till en offentlig PDF i mediebiblioteket. Lämna tomt för automatisk sökning i produkttexten.' );
                ?>
                <div class="azic-actions"><button type="submit" class="azic-btn azic-primary">Spara guideval</button>
                <?php echo admin_link( get_edit_post_link( $id, 'raw' ), 'Redigera produkt', false, true ); ?></div>
                </form>
            <?php endif; ?>
        </section>
        <aside class="azic-card">
            <h3>Det här visas nu</h3>
            <div class="azic-tags"><?php echo console_flags( $row['flags'] ); ?></div>
            <p><strong><?php echo esc_html( $row['label'] ); ?></strong></p>
            <?php if ( $item['tip'] ?? '' ) : ?><p><?php echo esc_html( $item['tip'] ); ?></p><?php endif; ?>
            <?php if ( $row['matches'] ) : ?>
                <?php foreach ( $row['matches'] as $slug => $name ) :
                    $href = add_query_arg( 'bil', $slug, $url ); ?>
                    <div class="azic-linkrow"><a href="<?php echo esc_url( $href ); ?>" target="_blank" rel="noopener"><?php echo esc_html( $name ); ?></a><?php echo copy_button( $href ); ?></div>
                <?php endforeach; ?>
            <?php endif; ?>
            <div class="azic-actions">
                <?php echo admin_link( home_url( $item['path'] ), 'Visa produkt', false, true ); ?>
                <?php if ( ! empty( $item['manual'] ) ) { echo admin_link( $item['manual'], 'Öppna PDF', false, true ); } ?>
            </div>
            <p>En produkt kan kräva att kunden väljer bil eller kontrollerar originalutrustningen innan stegen visas. Testa kundguiden när du har sparat.</p>
        </aside>
    </div>
    <?php
}

function render_topics( array $topics ): void {
    $id = console_param( 'edit' );
    if ( isset( $topics[ $id ] ) ) {
        render_topic_editor( $id, $topics[ $id ] );
        return;
    }
    $options = [ '' => 'Alla avsnitt' ];
    foreach ( handbook()['groups'] ?? [] as $group => $category ) {
        $options[ $group ] = $category['title'];
    }
    $options += [ 'new' => 'Ej kvitterade', 'reviewed' => 'Granskade', 'edited' => 'Anpassade',
        'due' => 'Granska igen', 'attention' => 'Behöver granskas igen', 'negative' => 'Se omdömen' ];
    section_title( 'Guider och bilder', 'Ändra en guide, lägg till sökord eller bekräfta att innehållet är aktuellt.',
        admin_link( guide_url( 'opsaetning' ), 'Öppna bildguider', false, true ) );
    ?>
    <section class="azic-card azic-list" data-limit="12">
        <?php library_filters( 'Sök ämne, meny eller sökord', $options ); ?>
        <div class="azic-topic-list">
            <?php foreach ( $topics as $key => $row ) :
                $entry = $row['topic'];
                $flags = array_merge( [ $row['group'] ], array_keys( $row['flags'] ) );
                if ( array_intersect( $flags, [ 'conflict', 'due' ] ) ) {
                    $flags[] = 'attention';
                }
                $link = console_url( 'guides', [ 'edit' => $key ] );
                ?>
                <article data-flags="<?php echo esc_attr( implode( ' ', $flags ) ); ?>" data-index="<?php echo esc_attr( $entry['terms'] ); ?>">
                    <div class="azic-topic-top">
                        <?php if ( $entry['photos'] ) : ?>
                            <img loading="lazy" alt="" width="58" height="58" src="<?php echo esc_url( asset( $entry['photos'][0] . '-small.webp' ) ); ?>">
                        <?php else : ?>
                            <span class="azic-box azic-blue"><?php echo icon( 'book', 22 ); ?></span>
                        <?php endif; ?>
                        <div><small><?php echo esc_html( $row['category'] ); ?></small>
                            <h3><a href="<?php echo esc_url( $link ); ?>"><?php echo esc_html( $entry['title'] ); ?></a></h3>
                        </div>
                    </div>
                    <p><?php echo count( $entry['steps'] ); ?> steg · <?php echo count( $entry['photos'] ); ?> bilder · <?php echo count( $entry['links'] ); ?> länkar</p>
                    <div class="azic-tags"><?php echo console_flags( $row['flags'] ); ?></div>
                    <div class="azic-actions"><?php echo admin_link( $link, 'Redigera' ) . admin_link( guide_url( 'guide-' . $key ), 'Visa', false, true )
                        . copy_button( guide_url( 'guide-' . $key ), 'Kopiera ' . $entry['title'] ); ?></div>
                </article>
            <?php endforeach; ?>
        </div>
        <?php library_footer(); ?>
    </section>
    <?php
}

function render_topic_editor( string $key, array $row ): void {
    $entry = $row['topic'];
    $href = guide_url( 'guide-' . $key );
    $original = guide_topics( original_handbook() )[ $key ];
    $stale = isset( $row['flags']['conflict'] );
    echo admin_link( console_url( 'guides' ), '← Alla guider' );
    section_title( $entry['title'], $row['category'] . ' · ' . count( $entry['steps'] ) . ' steg',
        '<div class="azic-actions">' . admin_link( $href, 'Visa kundguide', true, true ) . copy_button( $href ) . '</div>' );
    if ( $stale ) {
        echo '<div class="azic-notice azic-warning">Originalet har ändrats. Den äldre anpassningen är pausad. Jämför innehållet innan du sparar igen.</div>';
    }
    ?>
    <div class="azic-split">
        <section class="azic-card">
            <h3>Dansk kundtext</h3>
            <p>Förhandsgranska texten innan du publicerar. Befintliga säkerhetsvarningar, bilder och källor ligger kvar.</p>
            <?php
            console_form( 'topic', $key, 'azic-form azic-dirty azic-edit-article' );
            editor_input( 'title', 'Rubrik', $entry['title'], 98, '', 'text', true );
            editor_input( 'intro', 'Inledning', $entry['intro'], 690, '', 'textarea', true );
            editor_input( 'steps', 'Instruktioner', implode( "\n", $entry['steps'] ), 15414, 'Ett steg per rad utan numrering. Använd 2–14 steg, högst 1 100 tecken per steg.', 'textarea', true );
            editor_input( 'note', 'Tips från AZOM', $entry['note'] ?? '', 440, 'Valfritt. Visas före bilderna och stegen.', 'textarea' );
            editor_input( 'keywords', 'Extra sökord', $stale ? '' : ( $row['edit']['keywords'] ?? '' ), 165, 'Lägg till modellbeteckningar eller andra ord kunderna använder.' );
            ?>
            <div class="azic-actions"><button type="submit" class="azic-btn azic-primary">Publicera ändringar</button>
                <button type="button" class="azic-btn" data-preview>Förhandsgranska text</button>
            </div>
            </form>
            <details class="azic-expand"><summary>Jämför med originalet</summary>
                <h4><?php echo esc_html( $original['title'] ); ?></h4>
                <p><?php echo esc_html( $original['intro'] ); ?></p>
                <ol><?php foreach ( $original['steps'] as $s ) { echo '<li>' . esc_html( $s ) . '</li>'; } ?></ol>
                <p><strong>Sökord</strong> · <?php echo esc_html( $original['terms'] ); ?></p>
                <?php if ( $stale ) : ?>
                    <h4>Pausad anpassning</h4>
                    <?php foreach ( [ 'title', 'intro', 'steps', 'note', 'keywords' ] as $field ) {
                        if ( isset( $row['edit'][ $field ] ) ) {
                            echo '<p>' . esc_html( implode( ' ', (array) $row['edit'][ $field ] ) ) . '</p>';
                        }
                    } ?>
                <?php endif; ?>
                <?php if ( $row['edit'] ) :
                    console_form( 'original', $key, 'azic-confirm' ); ?>
                    <button class="azic-btn azic-danger" type="submit" data-confirm="Återgå till originaltexten? Den sparade anpassningen ersätts.">Återgå till original</button></form>
                <?php endif; ?>
            </details>
        </section>
        <aside>
            <section class="azic-card">
                <h3>Granskning</h3>
                <div class="azic-tags"><?php echo console_flags( $row['flags'] ); ?></div>
                <p><?php echo $row['stamp'] ? 'Senast granskad ' . esc_html( console_time( $row['stamp'] ) ) : 'Ingen granskning har registrerats i den här panelen.'; ?></p>
                <p>Senaste 30 dagarna · <?php echo (int) $row['views']; ?> öppningar · <?php echo (int) $row['yes']; ?> ja · <?php echo (int) $row['no']; ?> nej</p>
                <?php if ( ! $stale ) :
                    console_form( 'review', $key ); ?>
                    <button class="azic-btn" type="submit">Markera publicerad guide som granskad</button></form>
                <?php endif; ?>
            </section>
            <section class="azic-card">
                <h3>Bilder och källor</h3>
                <?php if ( $entry['warning'] ) : ?><div class="azic-notice azic-warning" data-warning><?php echo esc_html( $entry['warning'] ); ?></div><?php endif; ?>
                <div class="azic-gallery">
                    <?php foreach ( $entry['photos'] as $photo ) :
                        $caption = handbook()['pictures'][ $photo ]; ?>
                        <a target="_blank" rel="noopener" href="<?php echo esc_url( asset( $photo . '.webp' ) ); ?>"><img loading="lazy" src="<?php echo esc_url( asset( $photo . '-small.webp' ) ); ?>" alt="<?php echo esc_attr( $caption ); ?>"></a>
                    <?php endforeach; ?>
                </div>
                <?php foreach ( $entry['links'] as $link ) :
                    [ $name, $url ] = handbook()['resources'][ $link ]; ?>
                    <div class="azic-linkrow"><a href="<?php echo esc_url( $url ); ?>" target="_blank" rel="noopener noreferrer"><?php echo esc_html( $name ) . icon( 'external', 15 ); ?></a></div>
                <?php endforeach; ?>
                <?php if ( ! $entry['links'] && ! $entry['photos'] ) { echo '<p>Se källmaterialet i de medföljande manualerna.</p>'; } ?>
                <?php echo admin_link( console_url( 'links' ), 'Alla länkar' ); ?>
            </section>
        </aside>
    </div>
    <dialog id="azic-preview" aria-labelledby="azic-preview-title">
        <header><span>Förhandsgranskning · ej publicerad</span><button type="button" class="azic-btn" data-close>Stäng</button></header>
        <div lang="da"><h3 id="azic-preview-title"></h3><p data-intro></p><div data-caution></div><p data-tip></p><ol></ol></div>
    </dialog>
    <?php
}
