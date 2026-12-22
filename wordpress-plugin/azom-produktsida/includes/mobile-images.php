<?php
namespace Azom\Product;
defined('ABSPATH') || exit;

// Keep WordPress's actual responsive breakpoints. Only the editor may build copies.
// Neither a product view nor a dashboard preview writes files or attachment metadata.
function cover_plan(int $id,string $set): array {
    if (!$id || $set==='') return [];
    $uploads=wp_get_upload_dir();
    $file=get_attached_file($id,true);
    if (!empty($uploads['error']) || !$file || str_contains($file,'://')
        || empty($uploads['baseurl']) || empty($uploads['basedir'])) return [];
    $base=realpath($uploads['basedir']);
    if (!$base || !is_file($file) || !is_dir($base)) return [];
    $folder=realpath(dirname($file));
    if (!$folder || !str_starts_with($folder.DIRECTORY_SEPARATOR,$base.DIRECTORY_SEPARATOR)) return [];
    $cache=$base.'/azom-produktsida';
    if (is_link($cache)) return [];
    $url=rtrim($uploads['baseurl'],'/');
    $relative=str_replace('\\','/',substr($folder,strlen($base)));
    $metadata=wp_get_attachment_metadata($id);
    if (!is_array($metadata) || !is_array($metadata['sizes']??[])) return [];
    $allowed=array_column($metadata['sizes']??[],null,'file');
    $allowed[basename($file)]=$metadata;
    $plan=[];
    foreach (explode(', ',$set) as $entry) {
        if (!preg_match('~^(\S+) ([1-9]\d{2,3})w$~D',$entry,$m)) continue;
        $width=(int)$m[2];
        if ($width<250 || $width>1440 || dirname($m[1])!==$url.$relative) continue;
        $name=rawurldecode(basename($m[1]));
        if (!preg_match('~^[^/\\\\\x00]+\.(?:jpe?g|png)$~iD',$name)
            || (int)($allowed[$name]['width']??0)!==$width || (int)($allowed[$name]['height']??0)<1) continue;
        $source=$folder.'/'.$name;
        if (is_link($source) || !is_file($source) || !is_readable($source)) continue;
        $bytes=filesize($source);
        if ($bytes<8192 || $bytes>8388608) continue;
        $stamp=hash('sha256','webp86|'.$relative.'/'.$name.'|'.$width.'|'.$bytes.'|'.filemtime($source));
        $copy=$id.'-'.substr($stamp,0,24).'.webp';
        $plan[$m[1]]=['source'=>$source,'bytes'=>$bytes,'width'=>$width,'height'=>(int)$allowed[$name]['height'],
            'path'=>$cache.'/'.$copy,'url'=>$url.'/azom-produktsida/'.$copy];
    }
    return $plan;
}

function cover_ready(array $part): bool {
    $path=$part['path'];
    if (is_link($path) || !is_file($path) || !is_readable($path)) return false;
    $bytes=filesize($path);
    if ($bytes<32 || $bytes>$part['bytes']*.9) return false;
    $size=@getimagesize($path);
    return $size && $size[2]===IMAGETYPE_WEBP && $size[0]===$part['width'] && $size[1]===$part['height'];
}

function cover_srcset(array $image): string {
    $set=$image['srcset']??'';
    $replacements=[];
    foreach (cover_plan((int)($image['attachment']??0),$set) as $url=>$part) {
        if (cover_ready($part)) $replacements[$url.' ']=$part['url'].' ';
    }
    return $replacements ? strtr($set,$replacements) : '';
}

function cover_supported(): bool {
    foreach (['imagewebp','imagecreatefromwebp','imagecreatefromjpeg','imagecreatefrompng',
              'imageistruecolor','imagepalettetotruecolor','imagesavealpha'] as $name) {
        if (!function_exists($name)) return false;
    }
    return true;
}

// Encode the existing size at its native resolution, never resample or replace the source.
function make_cover_copy(array $part): bool {
    if (cover_ready($part)) return true;
    $src=$part['source'];
    $path=$part['path'];
    $dir=dirname($path);
    $size=@getimagesize($src);
    if (!$size || $size[0]!==$part['width'] || $size[1]!==$part['height'] || $size[0]*$size[1]>3000000
        || !in_array($size[2],[IMAGETYPE_JPEG,IMAGETYPE_PNG],true) || !cover_supported()) return false;
    $png=$size[2]===IMAGETYPE_PNG;
    if ($png && str_contains((string)@file_get_contents($src,false,null,0,2048),'acTL')) return false;
    if (!$png && function_exists('exif_read_data') && (@exif_read_data($src)['Orientation']??1)>1) return false;
    if (is_link($dir) || (!is_dir($dir) && !wp_mkdir_p($dir)) || !is_writable($dir)) return false;
    $temp=$dir.'/.'.bin2hex(random_bytes(12)).'.webp';
    try {
        $image=$png?@imagecreatefrompng($src):@imagecreatefromjpeg($src);
        if (!$image || (!imageistruecolor($image) && !imagepalettetotruecolor($image))) return false;
        if ($png) imagesavealpha($image,true);
        if (!@imagewebp($image,$temp,86) || !cover_ready(['path'=>$temp]+$part)) return false;
        unset($image);
        $verify=@imagecreatefromwebp($temp);
        if (!$verify || imagesy($verify)!==$size[1] || !@chmod($temp,0644)) return false;
        return @rename($temp,$path);
    } finally {
        if (is_file($temp)) @unlink($temp);
    }
}

// A deleted attachment must not leave a public mobile copy behind.
add_action('delete_attachment',static function ($id) {
    $uploads=wp_get_upload_dir();
    if (empty($uploads['basedir']) || (int)$id<1) return;
    $dir=$uploads['basedir'].'/azom-produktsida';
    if (is_link($dir) || !is_dir($dir)) return;
    foreach (glob($dir.'/'.(int)$id.'-*.webp')?:[] as $path) {
        if (!is_link($path) && preg_match('~^\d+-[a-f0-9]{24}\.webp$~D',basename($path))) {
            wp_delete_file_from_directory($path,$dir);
        }
    }
});
