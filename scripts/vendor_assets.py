"""Build or verify the self-hosted fonts and icon sprite from the pinned npm packages."""

import argparse
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
STATIC = ROOT / 'chat' / 'static'
PACKAGES = ROOT / 'node_modules'
SANS = '@fontsource-variable/sofia-sans'
CONDENSED = '@fontsource-variable/sofia-sans-condensed'
COPIES = {
    f'{SANS}/files/sofia-sans-latin-wght-normal.woff2': 'fonts/sofia-sans-latin.woff2',
    f'{SANS}/files/sofia-sans-latin-ext-wght-normal.woff2': 'fonts/sofia-sans-latin-ext.woff2',
    f'{CONDENSED}/files/sofia-sans-condensed-latin-wght-normal.woff2':
        'fonts/sofia-sans-condensed-latin.woff2',
    f'{CONDENSED}/files/sofia-sans-condensed-latin-ext-wght-normal.woff2':
        'fonts/sofia-sans-condensed-latin-ext.woff2',
    f'{SANS}/LICENSE': 'fonts/sofia-sans-LICENSE.txt',
    'bootstrap-icons/LICENSE': 'icons-LICENSE.txt',
}
ICONS = """
arrow-counterclockwise arrow-down arrow-left arrow-right at bar-chart bell bookmark bookmark-fill
box-arrow-right brush camera camera-video camera-video-off chat-left-text check2 check2-all
chevron-right circle-half clipboard clock controller dice-5 display door-open download emoji-smile
eraser flag fullscreen gear hand-index-thumb hash headphones image link-45deg list lock mic
mic-fill mic-mute-fill moon pause-fill pencil people person person-plus person-x pin-angle
pin-angle-fill pip play-fill plus-lg qr-code question-circle reply search send-fill shield-check
slash-circle sliders star star-fill stop-fill sun telephone telephone-x-fill three-dots
three-dots-vertical trash volume-mute volume-up x-lg
""".split()


def icon_sprite():
    symbols = []
    for name in ICONS:
        source = (PACKAGES / 'bootstrap-icons' / 'icons' / f'{name}.svg').read_text()
        match = re.fullmatch(r'<svg [^>]*viewBox="([^"]+)"[^>]*>\s*(.*?)\s*</svg>\s*', source, re.S)
        body = re.sub(r'\s*\n\s*', '', match[2])
        symbols.append(
            f'<symbol id="{name}" viewBox="{match[1]}" fill="currentColor">{body}</symbol>')
    content = '\n'.join(symbols)
    return f'<svg xmlns="http://www.w3.org/2000/svg">\n{content}\n</svg>\n'.encode()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--check', action='store_true', help='Verify without changing assets')
    args = parser.parse_args()
    expected = {target: (PACKAGES / source).read_bytes() for source, target in COPIES.items()}
    expected['icons.svg'] = icon_sprite()
    mismatches = []
    for target, content in expected.items():
        destination = STATIC / target
        if args.check:
            if not destination.is_file() or destination.read_bytes() != content:
                mismatches.append(target)
        else:
            destination.parent.mkdir(parents=True, exist_ok=True)
            destination.write_bytes(content)
    if mismatches:
        parser.exit(
            1, 'Vendor assets differ from package-lock.json: ' + ', '.join(mismatches) + '\n',
        )
    print('Vendor assets verified.' if args.check else 'Vendor assets updated.')


if __name__ == '__main__':
    main()
