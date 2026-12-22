<?php
// Only synthetic GD patterns in pytest's initially empty private directory.
use function Azom\Product\{cover_plan,cover_ready,cover_srcset,make_cover_copy};
if (PHP_SAPI!=='cli' || $argc!==2 || !is_dir($argv[1]) || count(scandir($argv[1]))!==2) exit(3);
define('ABSPATH',__DIR__);
define('ROOT',realpath($argv[1]));
define('ORIGIN','https://store.invalid/uploads');
function check($ok,$msg) { if (!$ok) throw new Exception($msg); }
function wp_get_upload_dir() {return ['basedir'=>ROOT,'baseurl'=>ORIGIN];}
function get_attached_file($id,$unfiltered=true) {return ROOT.'/test/product.png';}
function wp_get_attachment_metadata($id) {
    return ['width'=>750,'height'=>400,'sizes'=>[
        ['file'=>'palette.png','width'=>600,'height'=>400],['file'=>'small.jpg','width'=>300,'height'=>400]
    ]];
}
function wp_mkdir_p($dir) {return mkdir($dir);}
function add_action($name,$callback) { $GLOBALS['hooks'][$name]=$callback; }
function wp_delete_file_from_directory($path,$dir) {
    check($dir===ROOT.'/azom-produktsida' && dirname($path)===$dir,'unexpected cleanup directory');
    unlink($path);
}
require dirname(__DIR__,2).'/wordpress-plugin/azom-produktsida/includes/mobile-images.php';

mkdir(ROOT.'/test');
foreach (['product.png'=>750,'palette.png'=>600,'small.jpg'=>300] as $name=>$width) {
    $src=ROOT.'/test/'.$name;
    $gd=$width===600?imagecreate(600,400):imagecreatetruecolor($width,400);
    $transparent=imagecolorallocate($gd,255,255,255);
    imagefill($gd,0,0,$transparent);
    if ($width===600) imagecolortransparent($gd,$transparent);
    $dark=imagecolorallocate($gd,28,47,63);
    for ($i=30;$i<$width-20;$i+=18) imagefilledrectangle($gd,$i,40,$i+8,320,$dark);
    if ($width===300) imagejpeg($gd,$src,100);
    else imagepng($gd,$src,0);
    unset($gd);
}
$set=ORIGIN.'/test/product.png 750w, '.ORIGIN.'/test/palette.png 600w, '.ORIGIN.'/test/small.jpg 300w';
$picture=['srcset'=>$set,'attachment'=>12];
$plan=cover_plan(12,$set);
check(isset($plan[ORIGIN.'/test/product.png'],$plan[ORIGIN.'/test/palette.png']),'known metadata');
check(cover_srcset($picture)==='' && !file_exists(ROOT.'/azom-produktsida'),'no writes while viewing');
foreach (['https://other.invalid/uploads/test/product.png',ORIGIN.'/test/../test/product.png',
          ORIGIN.'/test/%2Fproduct.png',ORIGIN.'/test/product.png?test',ORIGIN.'/test/missing.png'] as $url) {
    check(!cover_plan(12,$url.' 750w'),'foreign or malformed source');
}
foreach ($plan as $part) {
    $before=hash_file('sha256',$part['source']);
    check(make_cover_copy($part) && cover_ready($part),'encode and verify');
    check($before===hash_file('sha256',$part['source']),'source untouched');
    $image=imagecreatefromwebp($part['path']);
    check(imagesx($image)===$part['width'] && imagesy($image)===400,'dimensions');
    if ($part['width']===600) check((imagecolorat($image,2,2)>>24)===127,'palette transparency');
    check(make_cover_copy($part),'idempotent');
}
check(substr_count(cover_srcset($picture),'.webp ')===count($plan),'same responsive candidates');
$first=reset($plan);
check(!cover_ready(['bytes'=>32]+$first),'reject a larger file');
check(!cover_ready(['width'=>999]+$first),'reject incorrect resolution');
check(!cover_ready(['height'=>999]+$first),'reject wrong height');
file_put_contents($first['path'],'');
clearstatcache();
check(!cover_ready($first) && str_contains(cover_srcset($picture),'product.png 750w'),'empty copy fallback');
check(make_cover_copy($first),'replace an invalid copy');
touch($first['source'],time()+120);
clearstatcache();
check(str_contains(cover_srcset($picture),'product.png 750w'),'source changed');
$foreign=ROOT.'/azom-produktsida/12-other.webp';
file_put_contents($foreign,'unrelated');
$hooks['delete_attachment'](1);
check(is_file($first['path']),'unrelated attachment');
$hooks['delete_attachment'](12);
check(is_file($foreign) && !file_exists($first['path']),'only remove owned copies');
echo "mobile image tests passed\n";
