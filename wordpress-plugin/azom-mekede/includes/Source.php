<?php
declare(strict_types=1);

namespace Azom\Mekede;

use DOMDocument;
use DOMElement;
use DOMNode;
use DOMXPath;

/** Pure, offline reader for MEKEDE's catalogue. Never fetch or execute source content here. */
final class Source
{
    /** Shared with copy validation so a generated text cannot supply compatibility on its own. */
    public const MAKES = [
        'Mercedes-Benz', 'Mercedes Benz', 'Mercedes', 'Benz', 'Land Rover', 'Great Wall', 'Volkswagen', 'VW',
        'Alfa Romeo', 'Audi', 'BMW', 'Buick', 'BYD', 'Cadillac', 'Changan', 'Chery', 'Chevrolet', 'Chrysler',
        'Citroen', 'Citroën', 'Dacia', 'Dodge', 'Dongfeng', 'Fiat', 'Ford', 'GAZ', 'Geely', 'GMC', 'Haval',
        'Honda', 'Hummer', 'Hyundai', 'Infiniti', 'Isuzu', 'JAC', 'Jeep', 'Kia', 'Lada', 'Lexus', 'Lifan',
        'Mazda', 'MG', 'Mitsubishi', 'Nissan', 'Opel', 'Peugeot', 'Polestar', 'Porsche', 'Renault', 'Roewe',
        'Saab', 'Seat', 'Skoda', 'Škoda', 'SsangYong', 'Subaru', 'Suzuki', 'Tesla', 'Toyota', 'Voleex', 'Volvo',
        'Wuling', 'Zhonghua', 'Zotye', 'Besturn', 'FAW',
    ];

    private const ORIGIN = 'https://www.mekede.com';
    private const HOST = '~^(?:https?:)?//(?:www\.)?mekede\.com(?=/|[?#]|$)~i';
    private const ARTICLE = '~/([1-9]\d{0,11})\.html$~i';
    private const MAX_LINKS = 1000;
    private const MAX_IMAGES = 128;
    private const MAX_SPECS = 48;
    private const UNIT = 'host device|head unit|car stereo|car radio|android (?:car )?player';
    private const INCH = '(?:inch(?:es)?|tommer|["″”＂])';
    private const CHECK_KIND = 'Kontrollera om produkten är en spelare eller ett tillbehör.';

    private function __construct(private DOMXPath $dom, private string $url)
    {
    }

    /** Only public catalogue paths are eligible. Upgrade the site's legacy HTTP links. */
    public static function canonical(string $url, string $base = self::ORIGIN . '/'): string
    {
        return self::resolve($url, $base, false);
    }

    /** No external CDNs, SVG, dynamic image proxies, video posters or contact icons. */
    public static function asset(string $url, string $base = self::ORIGIN . '/'): string
    {
        return self::resolve($url, $base, true);
    }

    private static function resolve(string $url, string $base, bool $image): string
    {
        if (strlen($url) > 1024 || strlen($base) > 1024 || preg_match('/[\x00-\x1f\x7f\\\\]/', $url . $base)) {
            return '';
        }
        $url = trim(explode('#', $url, 2)[0]);
        if ($url === '' || !preg_match(self::HOST, $base)) {
            return '';
        }
        if (preg_match(self::HOST, $url)) {
            $url = preg_replace(self::HOST, '', $url);
            $base = self::ORIGIN . '/';
        } elseif (str_starts_with($url, '//') || str_contains($url, ':')) {
            return '';
        }
        [$path, $query] = array_pad(explode('?', $url, 2), 2, '');
        if (!str_starts_with($path, '/')) {
            $parent = parse_url($base, PHP_URL_PATH) ?: '/';
            $path = $path === '' ? $parent : substr($parent, 0, strrpos($parent, '/') + 1) . $path;
        }
        $parts = [];
        foreach (explode('/', $path) as $raw) {
            if ($raw === '' || $raw === '.') {
                continue;
            }
            if ($raw === '..' && $parts) {
                array_pop($parts);
                continue;
            }
            $part = rawurldecode($raw);
            if (count($parts) >= 8 || strlen($part) > 192 || $part !== trim($part)
                || !preg_match('/^[\pL\pN_()+-][\pL\pN_.()+ -]*$/uD', $part)) {
                return '';
            }
            $parts[] = $part;
        }
        $section = $parts[0] ?? '';
        $file = end($parts) ?: '';
        if ($image) {
            if ($section !== 'uploads' || !preg_match('/\.(?:jpe?g|png|webp|gif)$/iD', $file)
                || preg_match('/(?:^|[-_])(?:nopic|placeholder|loading|spacer|blank|logo|qrcode)[-_.]/i', $file)
                || preg_match('/\.(?:ph\w*|svg|html?|js)(?:[.\/]|$)/i', implode('/', $parts))) {
                return '';
            }
            return self::ORIGIN . '/' . implode('/', array_map('rawurlencode', $parts));
        }
        if ($path === '/robots.txt' && $query === '') {
            return self::ORIGIN . '/robots.txt';
        }
        if (count($parts) > 4 || $section === 'ID8'
            || preg_match('/^(?:about(?:us)?|contact(?:us)?|news|factory|video|support\w*|download\w*|uploads|static|images|category-(?:one|two|three|four))$/i', $section)) {
            return '';
        }
        $leaf = '';
        if (preg_match('/^(?:[1-9]\d{0,11}|list(?:_\d{1,9}){1,2}|index(?:_\d{1,6})?)\.html$/iD', $file)) {
            $leaf = array_pop($parts);
            if (strtolower($leaf) === 'index.html') {
                $leaf = '';
            }
        }
        foreach ($parts as $part) {
            if (preg_match('/\.(?!\d)/', $part)) {
                return '';
            }
        }
        $page = '';
        foreach (explode('&', $query) as $arg) {
            if ($arg === '' || preg_match('/^(?:utm_\w+|gclid|fbclid)=/i', $arg)) {
                continue;
            }
            if ($leaf !== '' || $page !== '' || !preg_match('/^page=([1-9]\d{0,4})$/D', $arg, $match)) {
                return '';
            }
            $page = $match[1] === '1' ? '' : '?' . $arg;
        }
        $directory = $parts ? implode('/', array_map('rawurlencode', $parts)) . '/' : '';
        return self::ORIGIN . '/' . $directory . $leaf . $page;
    }

    /** @return array{links:list<array<string,string>>, product:?array} */
    public static function parse(string $html, string $url): array
    {
        $empty = ['links' => [], 'product' => null];
        $url = self::canonical($url);
        if ($url === '' || $html === '' || strlen($html) > 2 * 1024 * 1024 || substr_count($html, '<') > 40000
            || stripos($html, '<!ENTITY') !== false || !preg_match('//u', $html)) {
            return $empty;
        }
        if (!class_exists(DOMDocument::class)) {
            throw new \RuntimeException('PHP-tillägget DOM krävs för att läsa MEKEDE:s katalog.');
        }
        $document = new DOMDocument();
        $flags = LIBXML_NONET | LIBXML_NOERROR | LIBXML_NOWARNING | LIBXML_COMPACT;
        if (!$document->loadHTML('<?xml encoding="UTF-8">' . $html, $flags)) {
            return $empty;
        }
        $dom = new DOMXPath($document);
        foreach ($dom->query('//script|//style|//template|//noscript|//iframe|//object|//svg|//form') as $node) {
            $node->parentNode?->removeChild($node);
        }
        $reader = new self($dom, $url);
        if (preg_match(self::ARTICLE, $url, $match)) {
            $root = $dom->query('//*[@id="detailed"]')->item(0);
            if (!$root) {
                return $empty;
            }
            $links = $reader->links($root);
            $product = $reader->product($root, $match[1]);
            return $product ? compact('links', 'product') : $empty;
        }
        return ['links' => $reader->links(), 'product' => null];
    }

    private static function hasClass(string $class): string
    {
        return 'contains(concat(" ",normalize-space(@class)," ")," ' . $class . ' ")';
    }

    private static function section(string $url): string
    {
        return rawurldecode(explode('/', trim((string) parse_url($url, PHP_URL_PATH), '/'))[0]);
    }

    private static function label(string $value): string
    {
        return ltrim(self::clean($value, 180), " /-");
    }

    private function links(?DOMNode $detail = null): array
    {
        $links = [];
        $categories = [];
        // On this site each top-level <a> is followed by a <p> of child makes.
        // The support section also contains plausible model names and must be skipped as a group.
        if (!$detail) {
            $parent = '';
            foreach ($this->dom->query('//*[' . self::hasClass('list_type') . ']//a[@href]') as $item) {
                $child = $item->parentNode?->nodeName === 'p';
                $url = self::canonical($item->getAttribute('href'), $this->url);
                $title = self::label($item->textContent);
                if (!$child) {
                    $parent = $url !== '' && !preg_match('/^(support|about us|news|contact us|factory)$/i', $title) ? $title : '';
                }
                if ($parent === '' || $title === '' || $url === '' || $url === self::ORIGIN . '/'
                    || !str_ends_with($url, '/')) {
                    continue;
                }
                $category = $child ? $parent . ' / ' . $title : $title;
                $categories[$url] = self::link($url, 'index', $title, $category);
                if (count($categories) >= self::MAX_LINKS) {
                    break;
                }
            }
            $directory = self::ORIGIN . '/' . rawurlencode(self::section($this->url)) . '/';
            $category = $categories[$directory]['category'] ?? '';
            $pagination = self::hasClass('pagination') . ' or ' . self::hasClass('page_style_dh');
            foreach ($this->dom->query('//*[' . $pagination . ']//a[@href]|//a[@rel="next"]') as $item) {
                $url = self::canonical($item->getAttribute('href'), $this->url);
                if ($url !== '' && $url !== $this->url && self::section($url) === self::section($this->url)
                    && !preg_match(self::ARTICLE, $url)) {
                    $links[$url] = self::link($url, 'index', self::label($item->textContent), $category);
                    if (count($links) >= self::MAX_LINKS) {
                        break;
                    }
                }
            }
        }
        // Never follow the site's repeated banners, footer, support links or unrelated news.
        $cards = $detail ? './/*[@data-title]//a[@href]' : '//*[' . self::hasClass('list_pro') . ']//a[@href]';
        foreach ($this->dom->query($cards, $detail) as $item) {
            $url = self::canonical($item->getAttribute('href'), $this->url);
            if ($url === $this->url || !preg_match(self::ARTICLE, $url)) {
                continue;
            }
            $directory = substr($url, 0, strrpos($url, '/') + 1);
            $category = $categories[$directory]['category'] ?? '';
            $img = $item->getElementsByTagName('img')->item(0);
            $title = self::label($item->textContent) ?: self::label($img?->getAttribute('alt') ?? '');
            $image = $img ? $this->imageUrl($img) : '';
            $links[$url] = self::link($url, 'product', $title, $category, $image);
            if (count($links) >= self::MAX_LINKS) {
                break;
            }
        }
        unset($categories[$this->url]);
        return array_slice(array_values($links + $categories), 0, self::MAX_LINKS);
    }

    private static function link(string $url, string $kind, string $title, string $category, string $image = ''): array
    {
        return compact('url', 'kind', 'title', 'category', 'image')
            + ['product_kind' => self::kind($url, $category, $title)];
    }

    /** A detail page without a breadcrumb still inherits its listing's accessory rules. */
    public static function withCategory(array $source, string $category): array
    {
        if ($source['category'] === '' && $category !== '') {
            $source['category'] = $category;
            $source['kind'] = self::kind($source['url'], $category, $source['title']);
            if ($source['kind'] !== 'unknown') {
                $source['warnings'] = array_values(array_diff($source['warnings'], [self::CHECK_KIND]));
            }
        }
        return $source;
    }

    private static function kind(string $url, string $category, string $title): string
    {
        $section = self::section($url);
        // A 04 frame kit often has the exact same title as a 02 head unit.
        if (preg_match('/^(?:bc11|bc12|bc16|q6|q7|q9|[a-z ]+04|Great Wall|Wireless)$/i', $section)
            || preg_match('/accessor|frame\s*\+\s*cables/i', $category)) {
            return 'accessory';
        }
        // A bundled camera does not turn a head unit into a camera. The reverse order
        // ("camera for car stereo") still describes an accessory, even in a player folder.
        $main = preg_split('/(?:\s+(?:with|including|includes)\s+|\s*\+\s*)/i', $title, 2)[0];
        if (!preg_match('/\b(?:' . self::UNIT . ')\b/i', $main)) {
            $main = $title;
        }
        if (preg_match('/\b(?:adapter|dongle|camera|cables?|frame|harness|bracket|tpms|obd|microphone|antenna|amplifier)\b/i', $main)) {
            return 'accessory';
        }
        if (preg_match('/^(?:qqw10|qa10|q(?:3|4|5|11|12)|Products|bc(?:[3-9]|10|13|14|15|19)|[a-z ]+0[123]|7inch|For Skoda|GAZ|mn[-_].*|audi(?:3d)?|bmw3d|id8|Qualcomm_Series_BENZ|BMW BIG SCREEN Series)$/i', $section)
            // Some regional warehouse pages omit the parent breadcrumb on the detail page.
            || preg_match('/^(?:q8|bc18|bc22|bmw|mp5|-{0,2}Audi A[34]|-?For (?:BMW|Benz) Series|For M700S(?: 02)?|MTK8259 with 360 camera Series -BMW)$/iD', $section)
            || preg_match('/\b(?:' . self::UNIT . '|big screen|vertical screen|dudu\d+|m[267]00s)\b/i', $category . ' ' . $title)) {
            return 'player';
        }
        return 'unknown';
    }

    private function product(DOMNode $root, string $id): ?array
    {
        $category = '';
        $title = self::label($this->dom->evaluate('string((.//h1)[1])', $root));
        foreach ($this->dom->query('.//*[' . self::hasClass('location') . ']//a[@href]', $root) as $crumb) {
            $href = self::canonical($crumb->getAttribute('href'), $this->url);
            if (preg_match(self::ARTICLE, $href, $match)) {
                if ($match[1] !== $id) {
                    return null;
                }
                $title = $title ?: self::label($crumb->textContent);
            } elseif ($href !== '' && $href !== self::ORIGIN . '/') {
                $category = self::label($crumb->textContent);
            }
        }
        if ($title === '' || preg_match('/^(?:404|not found|product list|page not found|error)$/i', $title)) {
            return null;
        }
        $kind = self::kind($this->url, $category, $title);
        ['brand' => $brand, 'model' => $model, 'years' => $years, 'warnings' => $warnings] = self::fitment($title);
        $specs = [];
        $lines = [$title];
        $photos = ['gallery' => [], 'spec_images' => [], 'detail_images' => []];
        foreach ($this->dom->query('./img|./a/img', $root) as $image) {
            $this->addImage($photos['gallery'], $image, $warnings);
        }
        $hasParameterText = false;
        $panels = $this->dom->query('.//*[@data-title and not(ancestor::*[@data-title])]', $root);
        foreach ($panels as $number => $panel) {
            if ($number >= 32) {
                $warnings[] = 'Sidan innehåller för många avsnitt. Kontrollera källan.';
                break;
            }
            $name = $panel->getAttribute('data-title');
            if (preg_match('/gallery|photos/i', $name)) {
                $group = 'gallery';
            } elseif (preg_match('/parameter|specification|what car fit|compatib|fitment/i', $name)) {
                $group = 'spec_images';
            } elseif (preg_match('/feature|description|overview/i', $name)) {
                $group = 'detail_images';
            } else {
                continue; // Exclude the video player, sharing buttons and their thumbnails.
            }
            foreach ($this->dom->query('.//img|.//a[@href and not(.//img)]', $panel) as $image) {
                $this->addImage($photos[$group], $image, $warnings);
            }
            if ($group === 'gallery') {
                continue;
            }
            $before = count($specs);
            $this->readPanel($panel, $specs, $lines, $warnings);
            if ($group === 'spec_images' && count($specs) > $before) {
                $hasParameterText = true;
            }
        }
        if (!$panels->length && !$photos['gallery']) {
            return null;
        }
        // A parameter chart copied to the gallery still belongs in the evidence panel.
        $photos['gallery'] = array_diff_key($photos['gallery'], $photos['spec_images']);
        if (!$photos['gallery']) {
            $warnings[] = 'Produktbilder saknas i galleriet.';
        }
        $text = self::truncate(implode("\n", array_unique($lines)), 8192);
        $hasStructuredSpecs = (bool) $specs;
        self::visibleSpecs($text, $specs, $warnings);
        if (!$hasParameterText && ($photos['spec_images'] || (!$hasStructuredSpecs && $photos['detail_images']))) {
            $warnings[] = 'Kontrollera specifikationerna i bilderna. Bildtexten har inte lästs av.';
        } elseif (!$specs && !$photos['spec_images'] && !$photos['detail_images']) {
            $warnings[] = 'Källan saknar läsbara tekniska specifikationer.';
        }
        if (preg_match('/customized car models|continuously updated|model list/i', $title)) {
            $warnings[] = 'Sidan kan visa flera modeller. Kontrollera vilken variant utkastet gäller.';
        }
        if ($kind === 'unknown') {
            $warnings[] = self::CHECK_KIND;
        }
        $conflicts = [];
        foreach (array_keys($warnings) as $key) {
            if (is_string($key) && str_starts_with($key, 'conflict-')) {
                $conflicts[] = substr($key, strlen('conflict-'));
            }
        }
        $all = $photos['gallery'] + $photos['spec_images'] + $photos['detail_images'];
        if (count($all) > self::MAX_IMAGES) {
            $warnings[] = 'Bildlistan är för lång. Granska resterande bilder hos MEKEDE.';
        }
        $all = array_slice($all, 0, self::MAX_IMAGES, true);
        return [
            'external_id' => $id,
            'url' => $this->url,
            'title' => $title,
            'category' => $category,
            'kind' => $kind,
            'brand' => $brand,
            'model' => $model,
            'years' => $years,
            'specs' => $specs,
            'spec_conflicts' => $conflicts,
            'images' => array_keys($all),
            'text' => $text,
            'warnings' => array_values(array_unique($warnings)),
        ] + array_map(static fn(array $group) => array_keys(array_intersect_key($group, $all)), $photos);
    }

    private function imageUrl(DOMElement $node): string
    {
        $parent = $node->parentNode;
        if ($parent instanceof DOMElement && $parent->tagName === 'a') {
            $full = self::asset($parent->getAttribute('href'), $this->url);
            if ($full !== '') {
                return $full;
            }
        }
        foreach (['href', 'data-original', 'data-src', '_src', 'src'] as $name) {
            $url = self::asset($node->getAttribute($name), $this->url);
            if ($url !== '') {
                return $url;
            }
        }
        return '';
    }

    private function addImage(array &$group, DOMElement $node, array &$warnings): void
    {
        $url = $this->imageUrl($node);
        if ($url === '') {
            return;
        }
        if (count($group) >= self::MAX_IMAGES) {
            $warnings['images'] = 'Bildlistan är för lång. Granska resterande bilder hos MEKEDE.';
            return;
        }
        $group[$url] = true;
    }

    /** Read actual text only. Image filenames and alt text are not specification evidence. */
    private function readPanel(DOMNode $panel, array &$specs, array &$lines, array &$warnings): void
    {
        // Linked variants have their own facts. Do not mix their names or specifications into this article.
        foreach ($this->dom->query('.//a[@href]', $panel) as $link) {
            $link->parentNode?->removeChild($link);
        }
        foreach ($this->dom->query('.//tr|.//dt', $panel) as $number => $row) {
            if ($number >= 256 || count($specs) >= self::MAX_SPECS) {
                break;
            }
            if ($row->nodeName === 'dt') {
                $value = $this->dom->evaluate('string(following-sibling::*[1][self::dd])', $row);
                self::addSpec($specs, $row->textContent, $value, $warnings);
            } else {
                $cells = $this->dom->query('./th|./td', $row);
                if ($cells->length === 2 || $cells->length === 4) {
                    for ($i = 0; $i < $cells->length; $i += 2) {
                        self::addSpec($specs, $cells->item($i)->textContent, $cells->item($i + 1)->textContent, $warnings);
                    }
                }
            }
        }
        // Keep values on separate lines even when the supplier uses bare <br> tags.
        foreach ($this->dom->query('.//br|.//p|.//li|.//tr|.//dd|.//div|.//td|.//th|.//dt', $panel) as $i => $block) {
            if ($i >= 4096) {
                break;
            }
            $separator = in_array($block->nodeName, ['td', 'th', 'dt'], true) ? ' ' : "\n";
            if (in_array($block->nodeName, ['p', 'div', 'tr', 'li', 'dt'], true)) {
                $block->insertBefore($block->ownerDocument->createTextNode("\n"), $block->firstChild);
            }
            $block->appendChild($block->ownerDocument->createTextNode($separator));
        }
        foreach (preg_split('/[\r\n]+/', $panel->textContent, 512) as $raw) {
            $line = self::clean($raw, 480);
            if ($line === '' || preg_match('/\b(?:whatsapp|wechat|e-?mail|tel|phone|contact us)\b/i', $line)) {
                continue;
            }
            if (count($lines) < 120) {
                $lines[] = $line;
            }
            if (preg_match('/^([^:：]{1,60})[:：]\s*(.+)$/u', $line, $match)) {
                self::addSpec($specs, $match[1], $match[2], $warnings);
            }
        }
    }

    private static function addSpec(array &$specs, string $key, string $value, array &$warnings): void
    {
        $key = trim(self::clean($key, 80), " :");
        $value = self::clean($value, 240);
        if ($key === '' || $value === '' || count($specs) >= self::MAX_SPECS
            || !preg_match('/^\pL[\pL\pN ().+\/&_-]{0,59}$/uD', $key)
            || preg_match('/\b(?:tel|phone|contact|e-?mail|whatsapp|wechat|price|cost|shipping|stock|sales|web(?:site)?)\b/i', $key)) {
            return;
        }
        $key = match (strtolower($key)) {
            'cpu', 'processor' => 'Processor',
            'chipset' => 'Chipsæt',
            'ram', 'system ram' => 'RAM',
            'rom', 'storage', 'internal storage' => 'Lagerplads',
            'screen size', 'display size' => 'Skærmstørrelse',
            'resolution', 'screen resolution', 'display resolution' => 'Opløsning',
            'os', 'operating system' => 'Styresystem',
            'display', 'screen' => 'Skærm',
            'power', 'output power' => 'Effekt',
            'bluetooth', 'bluetooth version' => 'Bluetooth',
            'weight' => 'Vægt',
            'dimensions' => 'Mål',
            'model', 'model number' => 'Model',
            default => $key,
        };
        // Compare equivalent units across headings, prose and structured rows.
        if ($key === 'Skærmstørrelse' && preg_match('/^(\d{1,2}(?:[.,]\d{1,2})?)\s*' . self::INCH . '$/iuD', $value, $m)) {
            $value = str_replace('.', ',', $m[1]) . '″';
        } elseif ($key === 'Opløsning' && preg_match('/^(\d{3,4})\s*[x×*]\s*(\d{3,4})(?:\s*(?:px|pixels?))?$/iuD', $value, $m)) {
            $value = $m[1] . ' × ' . $m[2];
        } elseif ($key === 'Styresystem' && preg_match('/^Android\s*(\d{1,2}(?:\.\d{1,2})?)$/iD', $value, $m)) {
            $value = 'Android ' . $m[1];
        }
        if ($key === 'Opløsning' && self::physicalDimensions($value)) {
            $warnings[] = 'Upplösningen ser ut som ett fysiskt mått. Kontrollera antalet bildpunkter.';
        } elseif ((isset($specs[$key]) && $specs[$key] !== $value) || self::multipleValues($key, $value)) {
            self::conflict($key, $specs, $warnings);
        } elseif (!isset($warnings['conflict-' . $key])) {
            $specs[$key] = $value;
        }
    }

    private static function conflict(string $key, array &$specs, array &$warnings): void
    {
        unset($specs[$key]);
        $warnings['conflict-' . $key] = 'Källan anger flera värden för ' . $key . '. Kontrollera rätt variant.';
    }

    /** One row can contain a whole list of configurations, even in a two-column table. */
    public static function multipleValues(string $label, string $value): bool
    {
        $number = match ($label) {
            'RAM', 'Lagerplads' => '\d+\s*(?:[kmgt]b?)?',
            'Skærmstørrelse' => '\d{1,2}(?:[.,]\d{1,2})?\s*' . self::INCH . '?',
            'Styresystem' => '(?:Android\s*)?\d{1,2}(?:\.\d{1,2})?',
            'Opløsning' => '\d{3,4}\s*[x×*]\s*\d{3,4}',
            default => '',
        };
        return $number !== '' && preg_match('~(?<![\pL\d])' . $number
            . '\s*(?:[/|+;、–-]|,\s+|(?<=b),|\bor\b|\beller\b)\s*' . $number . '(?![\pL\d])~iu', $value) === 1;
    }

    /** Physical dimensions use the same multiplication sign as display resolution. */
    public static function physicalDimensions(string $line): bool
    {
        return preg_match('/\b(?:dimensions?|mål|width|height|depth|length)\b|\d\s*(?:[cm]m|millimet(?:er|re)s?|centimet(?:er|re)s?)\b'
            . '|\d+\s*[x×*]\s*\d+\s*[x×*]\s*\d+/iu', $line) === 1;
    }

    private static function visibleSpecs(string $text, array &$specs, array &$warnings): void
    {
        $pattern = '/(?<![\d.,])(\d{1,2}(?:[.,]\d{1,2})?(?:\s*[-–\/]\s*\d{1,2}(?:[.,]\d{1,2})?)?)\s*' . self::INCH . '/iu';
        $sizes = !isset($specs['Skærmstørrelse']) || preg_match('/^\d{1,2}(?:,\d{1,2})?″$/uD', $specs['Skærmstørrelse']);
        $resolutions = !isset($specs['Opløsning']) || preg_match('/^\d{3,4} × \d{3,4}$/uD', $specs['Opløsning']);
        foreach (explode("\n", $text) as $line) {
            if (self::physicalDimensions($line)) {
                continue;
            }
            if ($sizes && preg_match_all($pattern, $line, $matches)) {
                foreach ($matches[1] as $size) {
                    self::addSpec($specs, 'Skærmstørrelse', $size . '″', $warnings);
                }
            }
            if ($resolutions && preg_match_all('/\b(\d{3,4})\s*[x×*]\s*(\d{3,4})(?:\s*px)?\b/iu', $line, $matches, PREG_SET_ORDER)) {
                foreach ($matches as $resolution) {
                    self::addSpec($specs, 'Opløsning', $resolution[1] . ' × ' . $resolution[2], $warnings);
                }
            }
        }
        $android = '/\bAndroid\s*(\d{1,2}(?:\.\d{1,2})?(?:\s*(?:\/|\||or)\s*(?:Android\s*)?\d{1,2}(?:\.\d{1,2})?)?)\b/i';
        if ((!isset($specs['Styresystem']) || preg_match('/^Android \d{1,2}(?:\.\d{1,2})?$/D', $specs['Styresystem']))
            && preg_match_all($android, $text, $matches)) {
            foreach ($matches[1] as $version) {
                self::addSpec($specs, 'Styresystem', 'Android ' . $version, $warnings);
            }
        }
        // A bundled RAM + storage list is not proof of any one sale configuration.
        if (preg_match_all('/\b\d{1,2}\s*(?:GB?)?\s*\+\s*\d{2,4}\s*(?:GB?)?\b/i', $text, $pairs)
            && count(array_unique(preg_replace('/\s+|GB?/i', '', $pairs[0]))) > 1) {
            self::conflict('RAM', $specs, $warnings);
            self::conflict('Lagerplads', $specs, $warnings);
        }
    }

    /** Normalize only a complete supplier interval, including values saved by earlier scans. */
    public static function fitment(string $title): array
    {
        $warnings = [];
        [$brand, $model, $years] = self::vehicle($title, $warnings);
        if (preg_match('/\b(?:RHD|LHD|(?:left|right)[ -]hand(?:[ -]drive[r]?)?)\b|^(?:left|right)\s|[(（](?:left|right)[)）]/iu', $title)) {
            $warnings[] = 'Kontrollera rattens placering. Titeln skiljer på höger- och vänsterutförande.';
        }
        if (preg_match('/\b(?:CCC|CIC|NBT|NTG|MMI|EVO)\b|\b(?:with|without)\s+(?:original\s+)?(?:screen|mouse)\b/i', $title)) {
            $warnings[] = 'Kontrollera originalsystem, skärm och kontakt. Samma bilmodell kan ha flera utföranden.';
        }
        return compact('brand', 'model', 'years', 'warnings');
    }

    public static function normalizeYears(string $raw): string
    {
        $raw = trim($raw);
        if (preg_match('/\A((?:19|20)\d{2})\s*(?:(?:[-–—~]|to)\s*present|\+)\z/iu', $raw, $m)) {
            return $m[1] . '+';
        }
        if (preg_match('/\A((?:19|20)\d{2})\s*(?:[-–—~]|to)\s*((?:19|20)?\d{2})\z/iu', $raw, $m)) {
            return $m[1] . '-' . $m[2];
        }
        return $raw;
    }

    /** A title can be a model overview. Do not invent compatibility for a generic screen. */
    private static function vehicle(string $title, array &$warnings): array
    {
        // These are literal aliases, not inferences from a folder or another product.
        $title = preg_replace(['/\bMazda(?=[236]\b)/i', '/\bVW\s+Volkswagen\b/i'], ['Mazda ', 'Volkswagen'], $title);
        $pattern = '/(?<![\pL\d])(' . implode('|', self::MAKES) . ')(?![\pL\d])/iu';
        if (!preg_match_all($pattern, $title, $brands, PREG_OFFSET_CAPTURE)) {
            return ['', '', ''];
        }
        [$name, $start] = $brands[1][0];
        foreach (self::MAKES as $brand) {
            if (preg_match('/^' . $brand . '$/iuD', $name)) {
                break;
            }
        }
        $brand = match ($brand) {
            'Benz', 'Mercedes', 'Mercedes Benz' => 'Mercedes-Benz',
            'VW' => 'Volkswagen',
            default => $brand,
        };
        $tail = substr($title, $start + strlen($name));
        if ($brand === 'Tesla' && preg_match('/^\s*(?:style|screen)\b/i', $tail)) {
            return ['', '', ''];
        }
        if (preg_match('/(?:19|20)\d\d\s*[-–—]\s*\d(?:\d\d)?(?!\d)/u', $tail)) {
            $warnings[] = 'Årsintervallet verkar avkortat. Kontrollera passformen manuellt.';
            return [$brand, '', ''];
        }
        $range = '(?:19[6-9]\d|20[0-4]\d)(?:\s*(?:[-–—~]|to)\s*(?:19\d\d|20\d\d|\d\d|present)|\s*\+)?';
        $prefix = preg_match('/\A\s*[(（]?\s*(' . $range . ')\s*[)）]?\s*\z/iu', substr($title, 0, $start), $before);
        // In "Peugeot 2008 2014-2016" the first number is the car, not a second interval.
        $offset = $brand === 'Peugeot' && preg_match('/\A\s*2008(?=\s+[(（]?' . $range . '\b)/iu', $tail, $code)
            ? strlen($code[0]) : 0;
        $count = preg_match_all('/(?<![a-z0-9])(' . $range . ')(?![a-z0-9×])/iu', $tail, $years, PREG_OFFSET_CAPTURE, $offset);
        if (count($brands[1]) > 1 || $count + $prefix > 1) {
            $warnings[] = 'Titeln nämner flera fordon eller årsintervall. Kontrollera passformen manuellt.';
            return [count($brands[1]) > 1 ? '' : $brand, '', ''];
        }
        $year = self::normalizeYears($before[1] ?? $years[1][0][0] ?? '');
        if (preg_match('/\A(\d{4})-(\d{4})\z/', $year, $match) && $match[1] > $match[2]) {
            $warnings[] = 'Årsintervallet är omvänt. Kontrollera passformen manuellt.';
            return [$brand, '', ''];
        }
        $model = $count ? substr($tail, 0, $years[1][0][1]) : $tail;
        $model = preg_split('/(?:\d+(?:[.,]\d+)?\s*(?:inch|kg|["″”＂]|m\b)|\b(?:camera|frame|cables?|aux|adapter|(?:car )?(?:radio|stereo)|android|linux|mp[35]|multimedia|universal|screen|carplay|head unit|tpms|with|without)\b)/iu', $model, 2)[0];
        $model = preg_replace('/(?:,?\s+(?:models?\s+)?from|[(（](?:right|left|black|gray|grey|silver)[)）])\s*$/iu', '', $model);
        $model = trim(str_replace(['（', '）', '_'], ['(', ')', ' '], $model), " -/.,");
        // Remove a dangling parenthesis before "(2016-2018)" without breaking "(RHD)".
        $model = rtrim($model, ' (');
        return [$brand, self::clean($model, 80), $year];
    }

    private static function clean(string $value, int $limit): string
    {
        // Bound work before applying any pattern to a supplier-controlled field.
        $value = self::truncate($value, 3 * $limit);
        $value = preg_replace('~(?:https?://|www\.)\S+|(?<!\S)\S+@\S+|\[[^\[\]]{0,256}\]|[<>\[\]\pC]~iu', ' ', $value);
        return self::truncate(trim(preg_replace('/\s+/u', ' ', $value)), $limit);
    }

    /** UTF-8 byte limit. mbstring is optional on WordPress hosts. */
    private static function truncate(string $text, int $bytes): string
    {
        $text = substr($text, 0, $bytes);
        for ($i = 0; $i < 4; $i++) {
            if (preg_match('//u', $text)) {
                return $text;
            }
            $text = substr($text, 0, -1);
        }
        return '';
    }
}
