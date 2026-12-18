"""Copy or verify the self-hosted assets from the pinned npm packages."""

import argparse
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
VENDOR = ROOT / 'chat' / 'static' / 'vendor'
PACKAGES = ROOT / 'node_modules'
ASSETS = {
    'bootstrap/dist/css/bootstrap.min.css': 'bootstrap.min.css',
    'bootstrap/dist/js/bootstrap.bundle.min.js': 'bootstrap.bundle.min.js',
    'bootstrap/LICENSE': 'bootstrap-LICENSE.txt',
    '@popperjs/core/LICENSE.md': 'popper-LICENSE.md',
    'bootstrap-icons/font/bootstrap-icons.min.css': 'bootstrap-icons.min.css',
    'bootstrap-icons/font/fonts/bootstrap-icons.woff': 'fonts/bootstrap-icons.woff',
    'bootstrap-icons/font/fonts/bootstrap-icons.woff2': 'fonts/bootstrap-icons.woff2',
    'bootstrap-icons/LICENSE': 'bootstrap-icons-LICENSE.txt',
}


def expected_content(source):
    data = source.read_bytes()
    if source.suffix in ('.js', '.css'):
        lines = data.splitlines(keepends=True)
        # Source maps are omitted from deployment. Remove only their trailing reference.
        if lines and b'sourceMappingURL=' in lines[-1]:
            data = b''.join(lines[:-1])
    return data


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--check', action='store_true', help='Verify without changing assets')
    args = parser.parse_args()
    mismatches = []
    for source, target in ASSETS.items():
        expected = expected_content(PACKAGES / source)
        destination = VENDOR / target
        if args.check:
            if not destination.is_file() or destination.read_bytes() != expected:
                mismatches.append(target)
        else:
            destination.parent.mkdir(parents=True, exist_ok=True)
            destination.write_bytes(expected)
    if mismatches:
        parser.exit(
            1, 'Vendor assets differ from package-lock.json: ' + ', '.join(mismatches) + '\n',
        )
    print('Vendor assets verified.' if args.check else 'Vendor assets updated.')


if __name__ == '__main__':
    main()
