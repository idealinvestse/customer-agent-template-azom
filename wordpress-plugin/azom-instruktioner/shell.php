<?php
namespace AzomDK\Instruktioner;

defined( 'ABSPATH' ) || exit;

$azig_template = original_template();
$azig_guide    = render_guide();
if ( $azig_template && is_file( $azig_template ) && __FILE__ !== $azig_template ) {
    ob_start();
    include $azig_template;
    $azig_output = (string) ob_get_clean();
    $azig_page   = with_guide_body( $azig_output, $azig_guide );
    if ( null !== $azig_page ) {
        echo $azig_page;
        return;
    }
    if ( str_contains( $azig_output, 'id="azig"' ) ) {
        echo $azig_output;
        return;
    }
    // A changed export may no longer use .main. Reuse the already-rendered head/scripts.
    $azig_body_start = strpos( $azig_output, '<body' );
    if ( false !== $azig_body_start ) {
        $azig_body_end = strpos( $azig_output, '>', $azig_body_start );
        if ( false !== $azig_body_end ) {
            echo substr_replace( $azig_output, $azig_guide, $azig_body_end + 1, 0 );
            return;
        }
    }
}
get_header();
echo $azig_guide;
get_footer();
