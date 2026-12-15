#!/bin/zsh
set -eu
cd -- "${0:A:h}"
project="$PWD"
out="${AIRAM_BUILD_DIR:-$project/.build}"
out="${out:A}"
app="$out/로컬 램 크루지_EX.app"
mkdir -p "$app/Contents/MacOS"
clang -O2 -Wall -Wextra -Werror -arch arm64 -mmacosx-version-min=14.0 \
    Sources/GPUWiredLimit.c -o "$app/Contents/MacOS/GPUWiredLimit"
/usr/bin/codesign --force --sign - "$app/Contents/MacOS/GPUWiredLimit"
swiftc -O -j 4 -swift-version 5 -module-cache-path "$out/ModuleCache" \
    Sources/AppLanguage.swift Sources/OutsideWork.swift Sources/Memory.swift Sources/MemoryBoost.swift Sources/MemoryBoostView.swift Sources/Providers.swift Sources/Library.swift Sources/History.swift Sources/UsageHistory.swift Sources/MacValue.swift Sources/UsageStatisticsView.swift \
    Sources/ModelFiles.swift Sources/ServerTools.swift Sources/ManagementViews.swift Sources/AIActivity.swift Sources/Dashboard.swift Sources/Views.swift Sources/MonitorMotion.swift Sources/MemoryMenu.swift -lsqlite3 \
    -target arm64-apple-macos14.0 -o "$app/Contents/MacOS/AIRAMManager"
icons="$out/AppIcon.iconset"
mkdir -p "$icons" "$app/Contents/Resources"
if [[ ! -f "$out/AppIcon.icns" || ! -f "$out/MenuChip.png" || Resources/AppIcon.swift -nt "$out/AppIcon.icns" ]]; then
    swiftc -module-cache-path "$out/ModuleCache" Resources/AppIcon.swift -o "$out/make-app-icon"
    "$out/make-app-icon" "$out/AppIcon.png"
    "$out/make-app-icon" "$out/MenuChip.png" --menu-chip
    for size in 16 32 128 256 512; do
        double=$((size * 2))
        /usr/bin/sips -z "$size" "$size" "$out/AppIcon.png" --out "$icons/icon_${size}x${size}.png" >/dev/null
        /usr/bin/sips -z "$double" "$double" "$out/AppIcon.png" --out "$icons/icon_${size}x${size}@2x.png" >/dev/null
    done
    /usr/bin/iconutil -c icns "$icons" -o "$out/AppIcon.icns"
fi
cp -X "$out/AppIcon.icns" "$app/Contents/Resources/AppIcon.icns"
cp -X "$out/MenuChip.png" "$app/Contents/Resources/MenuChip.png"
cp -X Resources/MyMusicGacha.png "$app/Contents/Resources/MyMusicGacha.png"
for language in en ko; do
    mkdir -p "$app/Contents/Resources/$language.lproj"
    cp -X Resources/"$language.lproj/"*.strings "$app/Contents/Resources/$language.lproj/"
done
cp -X 연결/ram_lease.py "$app/Contents/Resources/"
cp -X Resources/Info.plist "$app/Contents/Info.plist"
/usr/libexec/PlistBuddy -c "Add :AIRAMSourceFolder string $project" "$app/Contents/Info.plist"
# File Provider can set FinderInfo on a freshly created .app in a synced folder.
# Touch only the build product and leave provenance and quarantine attributes intact.
if /usr/bin/xattr -p com.apple.FinderInfo "$app" >/dev/null 2>&1; then
    /usr/bin/xattr -d com.apple.FinderInfo "$app"
fi
/usr/bin/codesign --force --sign - "$app"
/usr/bin/codesign --verify --deep --strict "$app"
if [[ "${1:-}" != "--build-only" ]]; then
    /usr/bin/open "$app"
fi
