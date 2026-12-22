<?php
namespace AzomDK\Instruktioner;

defined( 'ABSPATH' ) || exit;

/** Decorative SVG paths share one stroke and inherit each control's colour. */
function icon( string $name, int $size = 20 ): string {
    static $paths = [
        'audio' => 'M4 10v4m4-8v12m4-16v20m4-16v12m4-8v4',
        'settings' => 'M3 6h3m4 0h11M3 12h10m4 0h4M3 18h4m4 0h10M10 6a2 2 0 1 1-4 0 2 2 0 1 1 4 0Zm7 6a2 2 0 1 1-4 0 2 2 0 1 1 4 0Zm-6 6a2 2 0 1 1-4 0 2 2 0 1 1 4 0Z',
        'zoom' => 'M17.5 10.5a7 7 0 1 1-14 0 7 7 0 0 1 14 0Zm-2 5 5.5 5.5M7 10.5h7m-3.5-3.5v7',
        'book' => 'M12 6C9 4 5 3.5 2 4v15c3-.5 7 0 10 2 3-2 7-2.5 10-2V4c-3-.5-7 0-10 2Zm0 0v15',
        'camera' => 'M4 6h3l2-3h6l2 3h3a2 2 0 0 1 2 2v10a2 2 0 0 1-2 2H4a2 2 0 0 1-2-2V8a2 2 0 0 1 2-2Zm12 7a4 4 0 1 1-8 0 4 4 0 1 1 8 0Z',
        'search' => 'M21 21l-4.9-4.9 M18 10.5a7.5 7.5 0 1 1-15 0 7.5 7.5 0 1 1 15 0Z',
        'arrow' => 'M4 12h16m-7-7 7 7-7 7',
        'back' => 'M20 12H4m7-7-7 7 7 7',
        'close' => 'M6 6l12 12M6 18 18 6',
        'tick' => 'M4 12l5 5L20 6',
        'down' => 'M5.5 9 12 15.5 18.5 9',
        'plus' => 'M5 12h14M12 5v14',
        'up' => 'M12 20V4m-7 7 7-7 7 7',
        'tool' => 'M14.4 6.4 18.5 2.3A6.2 6.2 0 0 0 10 9.9L3.1 16.8a2.9 2.9 0 0 0 4.1 4.1l6.9-6.9a6.2 6.2 0 0 0 7.6-8.5l-4.1 4.1-3.2-3.2Z M5.4 18.6h.01',
        'plug' => 'm14 7 4-4m-1 7 4-4m-11 0 8 8m-7-7-3 3a4.25 4.25 0 0 0 6 6l3-3M8 16l-4 4M2 18l4 4',
        'phone' => 'M7 2h10a1.5 1.5 0 0 1 1.5 1.5v17A1.5 1.5 0 0 1 17 22H7a1.5 1.5 0 0 1-1.5-1.5v-17A1.5 1.5 0 0 1 7 2Zm4 16.5h2',
        'help' => 'M22 12a10 10 0 1 1-20 0 10 10 0 1 1 20 0ZM9.1 9a3 3 0 1 1 4.4 2.65C12.6 12.2 12 12.65 12 14m0 3h.01',
        'download' => 'M12 3v12m-5-5 5 5 5-5 M3 15v4a2 2 0 0 0 2 2h14a2 2 0 0 0 2-2v-4',
        'car' => 'M3 16v-4l2.5-6a2 2 0 0 1 2-1.2h9a2 2 0 0 1 2 1.2l2.5 6v5H3v-1Zm1-5h16M6 14h2m8 0h2M4 18v2m16-2v2M2 9h2m16 0h2',
        'warn' => 'M10.4 4a1.85 1.85 0 0 1 3.2 0l8 14a1.85 1.85 0 0 1-1.6 2.8H4A1.85 1.85 0 0 1 2.4 18l8-14ZM12 9v5m0 3h.01',
        'external' => 'M14 4h6v6m0-6-10 10m0-9H5a1 1 0 0 0-1 1v13a1 1 0 0 0 1 1h13a1 1 0 0 0 1-1v-5',
        'checklist' => 'M9 5H6a1 1 0 0 0-1 1v15h14V6a1 1 0 0 0-1-1h-3M9 3h6v4H9z m-1 10 2.5 2.5L16 10',
        'print' => 'M6 9V3h12v6M6 18H3v-8a1 1 0 0 1 1-1h16a1 1 0 0 1 1 1v8h-3M6 15h12v6H6z M17 12h.2',
        'file' => 'M6 2h8l5 5v15H5V2h1Zm8 0v6h5M8 12h8m-8 4h6',
        'copy' => 'M8 8h13v13H8zM15 5V3H3v12h2',
        'support' => 'M3 14v-3a9 9 0 0 1 18 0v4M3 12h4v7H5a2 2 0 0 1-2-2zm18 0h-4v7h2a2 2 0 0 0 2-2zm-2 7c-.8 2-3 3-7 3',
        'link' => 'M10 14a5 5 0 0 0 7 0l3-3a5 5 0 0 0-7-7l-1.8 1.8M14 10a5 5 0 0 0-7 0l-3 3a5 5 0 0 0 7 7l1.8-1.8',
        'screen' => 'M3 4h18a1 1 0 0 1 1 1v12a1 1 0 0 1-1 1H3a1 1 0 0 1-1-1V5a1 1 0 0 1 1-1Zm5 17h8',
    ];
    return sprintf(
        '<svg aria-hidden="true" focusable="false" width="%1$d" height="%1$d" fill="none" stroke="currentColor" stroke-width="1.85" stroke-linecap="round" stroke-linejoin="round" viewBox="0 0 24 24"><path d="%2$s"/></svg>',
        $size, $paths[ $name ]
    );
}
