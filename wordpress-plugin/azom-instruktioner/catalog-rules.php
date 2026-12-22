<?php
namespace AzomDK\Instruktioner;

defined( 'ABSPATH' ) || exit;

/** No descriptions, addresses, order details or customer-specific links go into the guide. */
function ordinary_item( string $title, string $slug, string $sku, string $copy ): bool {
    if ( '' === $title || '' === $slug || strlen( $title ) > 600 ) {
        return false;
    }
    $identity = rawurldecode( $slug ) . ' ' . $title . ' ' . $sku;
    $clean = preg_replace( '~\b(?:19|20)\d{2}\s*[-–—]\s*(?:19|20)\d{2}\b~u', ' ', rawurldecode( $slug ) . ' ' . $title );
    if ( preg_match( '~@|https?://|[<>]|\d{8,}|\b\d\d(?: \d\d){3}\b|\+45\s?\d~iu', $clean )
        || preg_match( '~@|https?://|[<>]~i', $sku ) ) {
        return false;
    }
    $private = '~(?:betalings?[\s_-]*(?:link|side|ordre|for|af)|betaling\b|payment[\s_-]*(?:link|for|order)|kunde[\s_-]*(?:ordre|bestilling|specifik|tilpasset|nummer)|(?:special|speciel|sær)[\s_-]*(?:ordre|bestilling)|personlig[\s_-]*(?:ordre|betaling)|aftalt[e]?[\s_-]*(?:bestilling|pris)|til[\s_-]+kunde\b|bestillings?[\s_-]*nr|(?:ordre|order)[\s:#_-]*(?:nr[.:\s_-]*)?\d|custom[\s_-]*(?:order|payment)|betal(?:e)?\s+for\s+den\s+aftalte)~iu';
    return ! preg_match( $private, $identity )
        && ! preg_match( '~(?:ekspres+[\s_-]*)?(?:fragt|frakt|shipping|forsendelse)|gift[\s_-]*card|gavekort|(?:^|[\s_-])porto\b~iu', $identity )
        && ! preg_match( '~(?:special[\s_-]*(?:bestilling|ordre)|betalings?[\s_-]*link|kunde[\s_-]*(?:ordre|bestilling|specifik)|(?:dette er|her kan du|link til).{0,30}betal(?:ing|e)\s+(?:for|af)|aftalte\s+bestilling)~iu', $copy );
}

/** Order matters: a camera converter is not a camera or a radio. */
function product_kind( string $title, array $categories ): string {
    // An included antenna or frame does not turn a radio into an accessory.
    $subject = preg_split( '~\s*(?:\||\s+med\s+|\s+inkl[.]?\s+|\s+\+\s+)\s*~iu', $title, 2 )[0];
    $part = preg_match( '~(?:adapter|konverter|ramme|kabel|ledning|holder|modul|fjernbetjening|antenne|beslag|tilbehør|mikrofon)~iu', $subject );
    if ( ! $part && preg_match( '~\bXP\s?90\b|digitalt bakspejl|multimedia bakspejl~iu', $title ) ) {
        return 'xp90';
    }
    if ( ! $part && preg_match( '~\bDAX\s?3\b|fritstående skærm|portable (?:carplay|display)~iu', $title ) ) {
        return 'dax3';
    }
    $device = in_array( 'spillere', $categories, true );
    $has_radio = preg_match( '~\b(?:multimedi[ea][- ]?(?:player|afspiller|bilradio|system)|android[- ]?bilradio|bilstereo|bilradio|head unit|autoradio)\b~iu', $title );
    if ( ! $part && ( $device || $has_radio || preg_match( '~skærm~iu', $title ) )
        && preg_match( '~(?:beholder (?:den )?original(?:e )?radio|originalradioen (?:bevares|bliver)|til originalradio|\b(?:iDrive|NBT|CCC|CIC)\b|erstatningsskærm|opgraderingsskærm)~iu', $title ) ) {
        return 'skaerm';
    }
    if ( ! $part && ! $has_radio && preg_match( '~multimedi[ea][- ]?skærm~iu', $title ) ) {
        return 'identify';
    }
    if ( ! $part && $has_radio && ( $device || ! in_array( 'tilbehor', $categories, true ) ) && ! preg_match( '~\b(?:til|for)\s+(?:azom[ -]?)?(?:bilradio|multimedieafspiller|bilstereo)\b~iu', $title ) ) {
        return 'radio';
    }
    $rules = [
        'frame'     => 'ramme|monteringsbeslag|fascia',
        'cam-adapt' => 'kamera.*(?:adapter|konverter|relæ|kabel)|(?:adapter|konverter|relæ|kabel).*kamera|camera.*adapter',
        'camera'    => 'bak[- ]?kamera|rear[- ]?view|reverse camera|360view',
        'dashcam'   => 'dash[- ]?cam|frontkamera|front camera',
        'phone'     => 'carplay|android auto',
        'dab'       => '\bdab(?:\+|\b)',
        'antenna'   => 'fakra|antenne|antenna',
        'steering'  => 'ratbetjening|ratknap|steering wheel',
        'amplifier' => 'fiber|most[- ]|bose|optisk|forstærker|harm[ao]n.kardon',
        'dsp'       => '\bDSP\b|lydprocessor',
        'harness'   => '\biso\b|quadlock|can[- ]?bus|ledningsnet|kabelsæt',
        'video'     => 'av[- ]?out|\brca\b',
        'remote'    => 'fjernbetjening|remote control',
        'obd'       => 'obd[- ]?(?:2|ii)\b',
        'pressure'  => 'dæktryk|\btpms\b',
        'mic'       => 'mikrofon|microphone',
        'cup'       => '\bMX90\b|kopvarmer',
    ];
    if ( ! $device || $part ) {
        foreach ( array_unique( [ $subject, $title ] ) as $candidate ) {
            foreach ( $rules as $kind => $pattern ) {
                if ( preg_match( '~' . $pattern . '~iu', $candidate ) ) {
                    return $kind;
                }
            }
        }
    }
    return 'identify';
}

/** Specific vehicle checks require the named variant, never a guess from a year alone. */
function matched_car( string $title ): string {
    $rules = [
        'e-golf'         => '\b(?:el?[- ]?golf|golf[- ]?elbil)\b',
        'golf-7'         => '^(?!.*\b(?:gte|sportsvan)\b).*\b(?:vw|volkswagen)\b.*\bgolf\s*(?:7\b|vii\b|mk7\b)(?![.,]\d)',
        'golf-5-6'       => '\b(?:vw|volkswagen)\b.*\bgolf\s*(?:5|6|v|vi|mk[56])\b',
        'golf-4'         => '\b(?:vw|volkswagen)\b.*\bgolf\s*(?:4|iv|mk4)\b',
        'passat-b5'      => '\bpassat\s*b5\b(?![.,]\d)',
        'passat-b6'      => '\bpassat\s*b[67]\b',
        'passat-b8'      => '\bpassat\s*b8\b',
        'transporter-t6' => '\btransporter\s*t6\b(?![.,]\d)',
        'ducato'         => '\bfiat\s+ducato\b',
        'audi-b8'        => '\baudi\b.*\b(?:a4|a5|s4|s5)\b.*\bb8\b',
        'audi-a3'        => '\baudi\b.*\b(?:a3|s3)\b.*\b8p\b',
        'bmw-e46'        => '\bbmw\b.*\be46\b',
        'bmw-f'          => '\bbmw\b.*\bf(?:20|21|22|23|30|31|32|33|34|35|36)\b',
        'bmw-f10'        => '\bbmw\b.*\bf(?:07|10|11)\b',
        'toyota-auris'   => '\b(?:toyota\s+)?auris\s+e15\b',
        'nissan'         => '\bqashqai\s+j11\b',
    ];
    $matches = [];
    foreach ( $rules as $key => $pattern ) {
        if ( preg_match( '~' . $pattern . '~iu', $title ) ) {
            $matches[] = $key;
        }
    }
    return 1 === count( $matches ) ? $matches[0] : '';
}

function stop_reason( int $id, string $title, string $sku, string $copy ): string {
    if ( 6717 === $id || '102017-1-1' === $sku || ( preg_match( '~\bxc\s?60\b~iu', $title ) && preg_match( '~\bvlx\b~i', $title ) ) ) {
        return 'volvo-xc60';
    }
    if ( preg_match( '~\b(?:salgs?[- ]?stop(?:p|pet)?|salget er (?:stoppet|sat på pause)|må ikke (?:monteres|installeres)|tilbagekaldt|försäljningsstopp|sales? stop|do not install)\b~iu', $title . ' ' . $copy ) ) {
        return 'hold';
    }
    return '';
}
