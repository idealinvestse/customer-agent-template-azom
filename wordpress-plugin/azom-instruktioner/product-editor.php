<?php
namespace AzomDK\Instruktioner;

defined( 'ABSPATH' ) || exit;

add_action( 'add_meta_boxes_product', static function () {
    add_meta_box( 'azom-dk-instruktioner', 'AZOM · Instruktioner', __NAMESPACE__ . '\editor_panel', 'product', 'normal', 'default' );
} );

function editor_panel( \WP_Post $post ): void {
    $id      = (int) $post->ID;
    $mode    = get_post_meta( $id, MODE_KEY, true );
    $car     = get_post_meta( $id, CAR_KEY, true );
    $library = guide_library();
    $options = guide_options();
    $row     = public_product( $post );
    if ( ! empty( $row['screen'] ) ) {
        unset( $options['radio'] );
    }
    wp_nonce_field( 'azom_guide_' . $id, '_azom_dk_guide_nonce' );
    ?>
    <p>Vejledningen opdateres automatisk, når varen gemmes. Lad felterne stå tomme, hvis du vil bruge standardguiden.</p>
    <?php if ( ! empty( $row['screen'] ) ) : ?>
        <p>Denne model kræver kontrol af den originale radio. Vejledninger til at fjerne radioen er derfor spærret.</p>
    <?php endif; ?>
    <?php if ( $row && $library ) :
        [ $entry, $matches ] = assemble_item( $row, $library );
        $mode_name = $entry['guide']['template'] ?? $entry['guide']['type'] ?? '';
        $labels = $matches ? array_map( static fn( $key ) => $library['biler'][ $key ]['title'], $matches ) : [ $options[ $mode_name ] ?? '' ];
        ?>
        <p><strong>Aktuel guide</strong> · <?php echo esc_html( implode( ', ', $labels ) ); ?>
        <a href="<?php echo esc_url( add_query_arg( 'vare', $id, home_url( '/instruktioner/' ) ) . '#montering' ); ?>" target="_blank" rel="noopener">Vis kundens vejledning ↗</a></p>
    <?php else : ?>
        <p>Varen har ingen offentlig guide. Kun synlige, udgivne varer i sortimentet medtages. Betalingslinks og personlige ordrer udelades.</p>
    <?php endif; ?>
    <p><label for="azig-product-mode"><strong>Vejledning</strong></label><br>
        <select id="azig-product-mode" name="azig_mode" class="widefat">
            <?php foreach ( $options as $key => $label ) : ?>
                <option value="<?php echo esc_attr( $key ); ?>" <?php selected( $mode, $key ); ?>><?php echo esc_html( $label ); ?></option>
            <?php endforeach; ?>
        </select>
    </p>
    <p><label for="azig-product-car"><strong>Bilens tjekpunkter</strong> · til radio eller skærm</label><br>
        <select id="azig-product-car" name="azig_car" class="widefat">
            <option value="">Automatisk</option>
            <?php foreach ( $library['biler'] ?? [] as $key => $profile ) :
                if ( ! in_array( $profile['type'], [ 'radio', 'skaerm' ], true ) || ! isset( $options[ $profile['type'] ] ) ) { continue; } ?>
                <option value="<?php echo esc_attr( $key ); ?>" <?php selected( $car, $key ); ?>><?php echo esc_html( $profile['title'] . ' · ' . $options[ $profile['type'] ] ); ?></option>
            <?php endforeach; ?>
        </select>
    </p>
    <p><label for="azig-product-tip"><strong>Ekstra tjekpunkt til kunden</strong> · valgfrit</label>
        <textarea name="azig_tip" id="azig-product-tip" rows="2" maxlength="400" class="widefat"><?php echo esc_textarea( get_post_meta( $id, TIP_KEY, true ) ); ?></textarea>
    </p>
    <p><label for="azig-product-pdf"><strong>Offentlig PDF fra butikkens mediebibliotek</strong> · valgfrit</label>
        <input type="text" name="azig_pdf" id="azig-product-pdf" class="widefat" value="<?php echo esc_attr( get_post_meta( $id, PDF_KEY, true ) ); ?>" placeholder="https://azom.dk/wp-content/uploads/2026/12/manual.pdf">
        <span class="description">En offentlig PDF med fx “manual” eller “vejledning” i filnavnet findes også automatisk i produktbeskrivelsen. En valgt PDF har forrang. Brug aldrig ordre- eller kundefiler.</span>
    </p>
    <?php $saved = (string) get_post_meta( $id, PDF_KEY, true );
    if ( $saved && ! verified_manual( $saved ) ) : ?>
        <p><strong>PDF vises ikke.</strong> Kontrollér, at filen stadig findes i mediebiblioteket, og at den tilknyttede side eller vare er offentlig.</p>
    <?php endif; ?>
    <?php if ( $row && $car && ! in_array( $car, $matches ?? [], true ) ) : ?>
        <p><strong>Bilens tjekpunkter er ikke aktive.</strong> Vælg den korrekte enhedstype og en bilprofil med samme type. Kontrollér også eventuelle salgsstop.</p>
    <?php endif; ?>
    <p>Et salgsstop kan ikke tilsidesættes her. Kontrollér guide og bilvariant efter ændringer.</p>
    <?php
}

add_action( 'save_post_product', __NAMESPACE__ . '\save_editor', 20 );
function save_editor( int $id ): void {
    $nonce = $_POST['_azom_dk_guide_nonce'] ?? '';
    if ( ! is_string( $nonce ) || ! wp_verify_nonce( sanitize_text_field( wp_unslash( $nonce ) ), 'azom_guide_' . $id )
        || ! current_user_can( 'edit_post', $id ) || wp_is_post_revision( $id ) || wp_is_post_autosave( $id ) ) {
        return;
    }
    foreach ( [ 'azig_mode', 'azig_car', 'azig_tip', 'azig_pdf' ] as $key ) {
        if ( ! isset( $_POST[ $key ] ) || ! is_string( $_POST[ $key ] ) ) {
            return;
        }
    }
    $mode = sanitize_key( wp_unslash( $_POST['azig_mode'] ) );
    $car  = sanitize_key( wp_unslash( $_POST['azig_car'] ) );
    if ( ! isset( guide_options()[ $mode ] ) || ! vehicle_matches_mode( $car, $mode, public_product( get_post( $id ) ) ) ) {
        add_filter( 'redirect_post_location', static fn( $url ) => add_query_arg( 'azig_profile_error', '1', $url ) );
        return;
    }
    $fields = [
        MODE_KEY => $mode,
        CAR_KEY  => $car,
        TIP_KEY  => wp_html_excerpt( sanitize_text_field( wp_unslash( $_POST['azig_tip'] ) ), 400 ),
    ];
    $raw_pdf = trim( wp_unslash( $_POST['azig_pdf'] ) );
    $pdf = verified_manual( $raw_pdf, true );
    if ( ! $raw_pdf || $pdf ) {
        $fields[ PDF_KEY ] = $pdf;
    } else {
        add_filter( 'redirect_post_location', static fn( $url ) => add_query_arg( 'azig_pdf_error', '1', $url ) );
    }
    foreach ( $fields as $key => $value ) {
        if ( '' === $value ) {
            delete_post_meta( $id, $key );
        } else {
            update_post_meta( $id, $key, wp_slash( $value ) );
        }
    }
}

add_action( 'admin_notices', static function () {
    if ( isset( $_GET['azig_profile_error'] ) && 'product' === get_current_screen()?->post_type ) {
        echo '<div class="notice notice-error"><p>AZOM gemte ikke guideændringerne. Vælg den enhedstype, der passer til bilprofilen, eller vælg Automatisk under Bilens tjekpunkter.</p></div>';
    }
    if ( isset( $_GET['azig_pdf_error'] ) && 'product' === get_current_screen()?->post_type ) {
        echo '<div class="notice notice-error"><p>AZOM gemte ikke den nye PDF-adresse. Vælg et direkte link til en offentlig PDF fra denne butiks mediebibliotek.</p></div>';
    }
} );
