<?php
declare(strict_types=1);

namespace Azom\Mekede;

use RuntimeException;

defined('ABSPATH') || exit;

final class Media
{
    /** Re-encode in memory before it can enter uploads or a model. Strip EXIF and trailing bytes. */
    public static function clean(string $bytes, int $maxEdge = 2200): string
    {
        if (!function_exists('imagecreatefromstring') || !function_exists('imagejpeg')) {
            throw new RuntimeException('PHP-tillägget GD med JPEG-stöd krävs för bilderna.');
        }
        $info = strlen($bytes) <= 10485760 ? @getimagesizefromstring($bytes) : false;
        if (!$info || !in_array($info[2], [IMAGETYPE_JPEG, IMAGETYPE_PNG, IMAGETYPE_WEBP, IMAGETYPE_GIF], true)
            || min($info[0], $info[1]) < 48 || max($info[0], $info[1]) > 20000 || $info[0] * $info[1] > 17000000) {
            throw new RuntimeException('Bilden är för liten, för stor eller har ett format som inte stöds.');
        }
        [$w, $h] = $info;
        $scale = min(1.0, $maxEdge / max($w, $h));
        $width = max(1, (int) round($w * $scale));
        $height = max(1, (int) round($h * $scale));
        $limit = wp_convert_hr_to_bytes((string) ini_get('memory_limit'));
        if ($limit > 0 && memory_get_usage(true) + ($w * $h + $width * $height) * 6 + 16777216 > $limit) {
            throw new RuntimeException('Det saknas ledigt bildminne. Välj ett mindre original.');
        }
        $image = @imagecreatefromstring($bytes);
        if (!$image) {
            throw new RuntimeException('Bilden gick inte att avkoda.');
        }
        $out = imagecreatetruecolor($width, $height);
        imagefill($out, 0, 0, imagecolorallocate($out, 255, 255, 255));
        if (!imagecopyresampled($out, $image, 0, 0, 0, 0, $width, $height, $w, $h)) {
            throw new RuntimeException('Bilden gick inte att förminska.');
        }
        unset($image);
        ob_start();
        try {
            $ok = imagejpeg($out, null, 92);
            $result = ob_get_contents();
        } finally {
            ob_end_clean();
        }
        if (!$ok || !$result || strlen($result) > AI::MAX_IMAGE_BYTES) {
            throw new RuntimeException('Bilden gick inte att förbereda inom storleksgränsen.');
        }
        return $result;
    }

    /** Source-content dedup within a product, including recovery after a queue interruption. */
    public static function attach(string $jpeg, string $externalId, string $origin, string $alt): int
    {
        if (!preg_match('/^\d{1,12}$/D', $externalId) || ($origin !== 'generated' && Source::asset($origin) !== $origin)
            || strlen($jpeg) > AI::MAX_IMAGE_BYTES || !str_starts_with($jpeg, "\xff\xd8\xff")) {
            throw new RuntimeException('Bildkällan kunde inte verifieras.');
        }
        $content = hash('sha256', $jpeg);
        $hash = hash('sha256', $externalId . '|' . $origin . '|' . $content);
        $found = get_posts([
            'post_type' => 'attachment', 'post_status' => ['private', 'inherit'], 'numberposts' => 3,
            'fields' => 'ids', 'meta_key' => '_azmk_image_digest', 'meta_value' => $hash, 'orderby' => 'ID', 'order' => 'DESC',
        ]);
        foreach ($found as $attachment) {
            $id = (int) $attachment;
            $path = self::verifiedPath($id, $externalId);
            if ($path && get_post_meta($id, '_azmk_origin', true) === $origin
                && hash_equals($content, (string) @hash_file('sha256', $path))) {
                return $id;
            }
        }
        require_once ABSPATH . 'wp-admin/includes/file.php';
        require_once ABSPATH . 'wp-admin/includes/image.php';
        require_once ABSPATH . 'wp-admin/includes/media.php';
        $name = 'azom-' . bin2hex(random_bytes(18)) . '.jpg';
        $path = wp_tempnam($name);
        if (!$path) {
            throw new RuntimeException('Kunde inte skapa en temporär bildfil.');
        }
        try {
            if (file_put_contents($path, $jpeg, LOCK_EX) !== strlen($jpeg)) {
                throw new RuntimeException('Bilden kunde inte sparas.');
            }
            $id = media_handle_sideload([
                'name' => $name, 'size' => strlen($jpeg), 'tmp_name' => $path, 'type' => 'image/jpeg', 'error' => UPLOAD_ERR_OK,
            ], 0, sanitize_text_field($alt), [
                'post_title' => sanitize_text_field($alt),
                'post_content' => '', 'post_excerpt' => '', 'post_status' => 'private',
                'meta_input' => [
                    '_azmk_image_digest' => $hash, '_azmk_origin' => $origin, '_azmk_product' => $externalId,
                    '_wp_attachment_image_alt' => sanitize_text_field($alt),
                ],
            ]);
        } finally {
            if (is_file($path)) {
                wp_delete_file($path);
            }
        }
        if (is_wp_error($id) || !$id || !wp_attachment_is_image($id)) {
            throw new RuntimeException('Mediebiblioteket kunde inte ta emot bilden. Kontrollera ledigt utrymme.');
        }
        return (int) $id;
    }

    /** Only the explicitly selected subset may inherit a published product's status. */
    public static function release(int $wc, string $externalId, array $approved): void
    {
        if (get_post_status($wc) !== 'publish' || get_post_meta($wc, '_azom_mekede_external_id', true) !== $externalId) {
            return;
        }
        foreach (array_unique($approved) as $attachment) {
            $id = (int) $attachment;
            if ($id && get_post_meta($id, '_azmk_product', true) === $externalId && get_post_status($id) === 'private') {
                wp_update_post(['ID' => $id, 'post_parent' => $wc, 'post_status' => 'inherit']);
            }
        }
    }

    private static function verifiedPath(int $attachment, string $externalId): ?string
    {
        if ($attachment < 1 || !wp_attachment_is_image($attachment)) {
            return null;
        }
        $uploads = wp_get_upload_dir();
        $base = realpath($uploads['basedir']);
        $path = realpath((string) get_attached_file($attachment));
        if (!$base || !$path || !str_starts_with($path, $base . DIRECTORY_SEPARATOR)
            || !is_file($path) || !is_readable($path) || filesize($path) > AI::MAX_IMAGE_BYTES || get_post_mime_type($attachment) !== 'image/jpeg'
            || get_post_meta($attachment, '_azmk_product', true) !== $externalId) {
            return null;
        }
        return $path;
    }

    public static function reference(int $attachment, string $externalId): string
    {
        $path = self::verifiedPath($attachment, $externalId);
        if (!$path) {
            throw new RuntimeException('Välj en bekräftad originalbild från den här produkten.');
        }
        $url = (string) get_post_meta($attachment, '_azmk_origin', true);
        $bytes = @file_get_contents($path, false, null, 0, AI::MAX_IMAGE_BYTES + 1);
        $digest = hash('sha256', $externalId . '|' . $url . '|' . hash('sha256', (string) $bytes));
        if (!$url || Source::asset($url) !== $url || !$bytes || strlen($bytes) > AI::MAX_IMAGE_BYTES
            || !hash_equals((string) get_post_meta($attachment, '_azmk_image_digest', true), $digest)) {
            throw new RuntimeException('Originalbilden har ändrats. Välj ett nytt underlag.');
        }
        return self::clean($bytes, 1536);
    }

    public static function references(array $source, int $photo): array
    {
        // Optional evidence shares one time budget, including robots, redirects and
        // supplier wait. Reserve the rest of the PHP request for the actual model.
        $deadline = microtime(true) + 18;
        $images = [];
        $links = [];
        if ($photo) {
            $images[] = self::reference($photo, $source['external_id']);
            $links[] = (string) get_post_meta($photo, '_azmk_origin', true);
        }
        $urls = array_values(array_diff(array_unique(array_merge($source['spec_images'], $source['detail_images'])), $links));
        $skipped = 0;
        $urls = array_slice($urls, 0, AI::MAX_REFERENCES + 1);
        foreach ($urls as $index => $url) {
            if (count($images) >= AI::MAX_REFERENCES) {
                break;
            }
            try {
                $images[] = self::clean(Fetch::photo($url, $deadline), 2048);
                $links[] = $url;
            } catch (RuntimeException $error) {
                if ($error instanceof FetchFailure && $error->retryAfter) {
                    $skipped += min(count($urls) - $index, AI::MAX_REFERENCES - count($images));
                    break;
                }
                $skipped++;
            }
        }
        return [$images, $links, $skipped];
    }
}
