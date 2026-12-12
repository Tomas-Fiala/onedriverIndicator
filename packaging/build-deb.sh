#!/bin/sh
set -eu

project_dir=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)
cd "$project_dir"
version=$(sed -n 's/^Version: //p' packaging/control)
stage=$(mktemp -d)
trap 'rm -rf -- "$stage"' EXIT

name=onedriver-indicator
data_dir="$stage/usr/share/$name"
doc_dir="$stage/usr/share/doc/$name"
install -d "$stage/DEBIAN" "$stage/usr/bin" "$data_dir/icons" "$doc_dir"
install -m 644 packaging/control "$stage/DEBIAN/control"
install -m 755 onedriver-indicator.py "$data_dir/"
install -m 644 icons/*.png "$data_dir/icons/"
ln -s "../share/$name/onedriver-indicator.py" "$stage/usr/bin/$name"
install -Dm 644 "packaging/$name.desktop" "$stage/usr/share/applications/$name.desktop"
install -Dm 644 icons/onedriver-idle.png "$stage/usr/share/icons/hicolor/96x96/apps/$name.png"
install -m 644 README.md packaging/copyright "$doc_dir/"
gzip -9n -c packaging/changelog > "$doc_dir/changelog.gz"
chmod 644 "$doc_dir/changelog.gz"

chmod 755 "$stage"
find "$stage/usr" -type d -exec chmod 755 {} +
chmod 755 "$stage/DEBIAN"
mkdir -p dist
dpkg-deb --root-owner-group -Zxz --build "$stage" "dist/${name}_${version}_all.deb"
