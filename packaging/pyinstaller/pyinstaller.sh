#!/bin/bash

# Build script for SSHPilot PyInstaller bundle
# This script activates the Homebrew virtual environment and builds the bundle

set -e  # Exit on any error

echo "🚀 Building SSHPilot PyInstaller bundle..."

# Must be run from the project root (paths below are root-relative)
if [ ! -f "packaging/pyinstaller/sshpilot.spec" ]; then
    echo "❌ Error: packaging/pyinstaller/sshpilot.spec not found. Please run this script from the project root directory."
    exit 1
fi

# Check if virtual environment exists, create if not
if [ ! -d ".venv-homebrew" ]; then
    echo "📦 Creating Homebrew virtual environment..."
    
    # Detect architecture and set Homebrew path
    ARCH=$(uname -m)
    if [ "$ARCH" = "arm64" ]; then
        # Apple Silicon Mac
        HOMEBREW_PREFIX="/opt/homebrew"
        echo "🍎 Detected Apple Silicon Mac (ARM64)"
    else
        # Intel Mac
        HOMEBREW_PREFIX="/usr/local"
        echo "💻 Detected Intel Mac (x86_64)"
    fi
    
    # Check if Homebrew Python is available
    PYTHON_PATH="$HOMEBREW_PREFIX/opt/python@3.13/bin/python3.13"
    if [ ! -f "$PYTHON_PATH" ]; then
        echo "❌ Homebrew Python 3.13 not found at $PYTHON_PATH"
        echo "Please install it with:"
        echo "   brew install python@3.13"
        exit 1
    fi
    
    echo "🐍 Using Python from: $PYTHON_PATH"

    # Create virtual environment using Homebrew Python
    "$PYTHON_PATH" -m venv .venv-homebrew
    echo "✅ Virtual environment created successfully"

    # Activate and install PyInstaller + hooks-contrib (certifi, cryptography,
    # lxml, Cryptodome, argon2, …). hooks-contrib is a separate package.
    echo "📦 Installing PyInstaller and pyinstaller-hooks-contrib..."
    source .venv-homebrew/bin/activate
    pip install "PyInstaller" "pyinstaller-hooks-contrib"
    echo "✅ PyInstaller installed successfully"
else
    echo "📦 Activating existing Homebrew virtual environment..."
    source .venv-homebrew/bin/activate
    # Ensure hooks-contrib is present even on reused venvs (older builds only
    # installed PyInstaller).
    pip install -q "PyInstaller" "pyinstaller-hooks-contrib"
fi

echo "🔨 Running PyInstaller..."
python -m PyInstaller --clean --noconfirm packaging/pyinstaller/sshpilot.spec

# Check if build was successful
if [ -d "dist/SSHPilot.app" ]; then
    echo "✅ Build successful! Bundle created at: dist/SSHPilot.app"

    # GI typelibs dlopen bare sonames from Contents/Frameworks/ (not a nested
    # Frameworks/Frameworks/). Fail the build if GtkSourceView is missing —
    # otherwise the SSH config editor crashes with "must be an interface".
    FRAMEWORKS_DIR="dist/SSHPilot.app/Contents/Frameworks"
    echo "🔍 Verifying GtkSourceView dylib in Frameworks root..."
    if ! ls "$FRAMEWORKS_DIR"/libgtksourceview-5*.dylib >/dev/null 2>&1; then
        echo "❌ libgtksourceview-5*.dylib not found in $FRAMEWORKS_DIR"
        echo "   Nested copies under Frameworks/Frameworks/ are not loaded by GI."
        find dist/SSHPilot.app -name '*gtksourceview*' 2>/dev/null || true
        exit 1
    fi
    # Typelib references libgtksourceview-5.0.dylib; ensure that ABI name exists
    # even if PyInstaller only copied the versioned real file.
    if [ ! -e "$FRAMEWORKS_DIR/libgtksourceview-5.0.dylib" ]; then
        VERSIONED="$(ls "$FRAMEWORKS_DIR"/libgtksourceview-5.*.dylib 2>/dev/null | head -1 || true)"
        if [ -n "$VERSIONED" ]; then
            ln -sf "$(basename "$VERSIONED")" "$FRAMEWORKS_DIR/libgtksourceview-5.0.dylib"
            echo "✅ Created ABI symlink libgtksourceview-5.0.dylib -> $(basename "$VERSIONED")"
        else
            echo "❌ Could not create libgtksourceview-5.0.dylib ABI name"
            exit 1
        fi
    fi
    echo "✅ GtkSourceView dylib present: $(ls "$FRAMEWORKS_DIR"/libgtksourceview-5*.dylib)"

    # Bundle sshpass into the correct location expected by hook-gtk_runtime.py
    # (Contents/Resources/bin/ — NOT Contents/MacOS/ which PyInstaller's binaries[] uses)
    echo "🔑 Bundling sshpass..."
    SSHPASS_SRC="$(command -v sshpass 2>/dev/null || true)"
    if [ -n "$SSHPASS_SRC" ] && [ -f "$SSHPASS_SRC" ]; then
        SSHPASS_DEST_DIR="dist/SSHPilot.app/Contents/Resources/bin"
        mkdir -p "$SSHPASS_DEST_DIR"
        cp "$SSHPASS_SRC" "$SSHPASS_DEST_DIR/sshpass"
        chmod +x "$SSHPASS_DEST_DIR/sshpass"
        echo "✅ sshpass bundled at: $SSHPASS_DEST_DIR/sshpass"
    else
        echo "⚠️  sshpass not found in PATH; bundle will require system sshpass"
    fi

    # Vulkan variant (SSHPILOT_MACOS_VULKAN=1; the workflow builds GTK with
    # Vulkan for it): ship MoltenVK, the Vulkan driver for Metal. The loader
    # (libvulkan, linked by GTK and collected like any dylib) searches the
    # bundle's Contents/Resources/vulkan/icd.d first, so no environment
    # variable is needed and nothing leaks into programs the app starts. The
    # manifest's library_path is relative to the manifest itself.
    if [ "${SSHPILOT_MACOS_VULKAN:-0}" = "1" ]; then
        echo "🌋 Bundling MoltenVK for the Vulkan renderer..."
        MVK_PREFIX="$(brew --prefix molten-vk)"
        MVK_LIB="$MVK_PREFIX/lib/libMoltenVK.dylib"
        MVK_ICD="$MVK_PREFIX/etc/vulkan/icd.d/MoltenVK_icd.json"
        if [ ! -f "$MVK_LIB" ] || [ ! -f "$MVK_ICD" ]; then
            echo "❌ MoltenVK not found under $MVK_PREFIX"
            exit 1
        fi
        if ! otool -L "$FRAMEWORKS_DIR"/libgtk-4*.dylib | grep -q libvulkan; then
            echo "❌ The bundled GTK does not link libvulkan: it was built without Vulkan"
            exit 1
        fi
        cp "$MVK_LIB" "$FRAMEWORKS_DIR/libMoltenVK.dylib"
        ICD_DIR="dist/SSHPilot.app/Contents/Resources/vulkan/icd.d"
        mkdir -p "$ICD_DIR"
        python - "$MVK_ICD" "$ICD_DIR/MoltenVK_icd.json" <<'PY'
import json, sys
manifest = json.load(open(sys.argv[1]))
manifest["ICD"]["library_path"] = "../../../Frameworks/libMoltenVK.dylib"
json.dump(manifest, open(sys.argv[2], "w"), indent=2)
PY
        cat "$ICD_DIR/MoltenVK_icd.json"
        echo "✅ MoltenVK bundled ($(basename "$MVK_PREFIX") $(brew list --versions molten-vk | cut -d' ' -f2))"
    fi

    # Close the dylib dependency graph before signing. PyInstaller rewrites a
    # dependency it could not resolve at analysis time to @rpath/... anyway and
    # ships the bundle regardless, which is how libadwaita went out referencing
    # a libappstream.5.dylib that was never copied: GTK then failed to load and
    # the app died at launch with "could not create new GType ... (subclass of
    # void)" (GH #1266). Copy in whatever is missing, repoint build-machine
    # paths at the bundle, and fail the build if anything is still unresolved.
    echo "🔗 Verifying bundled libraries resolve inside the app..."
    if ! python packaging/pyinstaller/dylib_closure.py "dist/SSHPilot.app"; then
        echo "❌ Bundle has unresolved dynamic library dependencies — it would"
        echo "   crash on launch. Install the missing Homebrew formula in the"
        echo "   build environment (see the list above) and rebuild."
        exit 1
    fi

    # Ad-hoc sign LAST — after sshpass + the GtkSourceView symlink — so the
    # signature seals the final bundle. Signing earlier (e.g. in the spec) then
    # modifying the bundle yields an inconsistent signature and the dreaded
    # "app is damaged and can't be opened" error on downloaded copies.
    #
    # This is ad-hoc (--sign -): no Developer ID, so it can't be notarized and
    # Gatekeeper still shows "unidentified developer" on first open (right-click
    # ▸ Open, or `xattr -dr com.apple.quarantine SSHPilot.app`). A *valid*
    # ad-hoc signature is what keeps users on that recoverable path instead of
    # the "damaged" dead-end. --deep is fine for ad-hoc; it would need replacing
    # with inside-out signing + entitlements only if real notarization is added.
    echo "🔐 Ad-hoc code signing app bundle..."
    codesign --sign - --force --deep --timestamp=none "dist/SSHPilot.app"
    if codesign --verify --strict --verbose=2 "dist/SSHPilot.app"; then
        echo "✅ App bundle signed (ad-hoc) and signature verified"
    else
        echo "❌ codesign --verify failed — downloaded builds will show 'app is damaged'"
        exit 1
    fi

    # Create DMG file using create-dmg
    echo "📦 Creating DMG file..."
    
    # Check if create-dmg is installed
    if ! command -v create-dmg &> /dev/null; then
        echo "❌ create-dmg is not installed. Please install it with:"
        echo "   brew install create-dmg"
        echo ""
        echo "🎉 SSHPilot bundle is ready!"
        echo "📍 Location: $(pwd)/dist/SSHPilot.app"
        echo "🚀 You can now run: open dist/SSHPilot.app"
        exit 0
    fi
    
    # Read version from __init__.py
    VERSION=$(grep -o '__version__ = "[^"]*"' src/sshpilot/__init__.py | cut -d'"' -f2)
    if [ -z "$VERSION" ]; then
        echo "⚠️  Could not read version from src/sshpilot/__init__.py, using date instead"
        VERSION=$(date +%Y%m%d)
    fi
    
    # Detect architecture for DMG naming
    ARCH=$(uname -m)
    if [ "$ARCH" = "arm64" ]; then
        ARCH_NAME="aarch64"
    else
        ARCH_NAME="x86_64"
    fi
    
    echo "DEBUG: Detected version: $VERSION"
    echo "DEBUG: Detected architecture: $ARCH ($ARCH_NAME)"
    VARIANT_SUFFIX=""
    if [ "${SSHPILOT_MACOS_VULKAN:-0}" = "1" ]; then
        VARIANT_SUFFIX="-vulkan"
    fi
    DMG_NAME="sshPilot-macOS-${VERSION}-${ARCH_NAME}${VARIANT_SUFFIX}.dmg"
    DMG_PATH="dist/${DMG_NAME}"
    echo "DEBUG: DMG will be created as: $DMG_PATH"
    
    # Remove existing DMG if it exists
    if [ -f "$DMG_PATH" ]; then
        rm "$DMG_PATH"
    fi

    # Create DMG using create-dmg
    echo "🎨 Creating DMG with create-dmg..."
    if create-dmg \
        --volname "sshPilot" \
        --volicon "packaging/macos/sshpilot.icns" \
        --window-pos 200 120 \
        --window-size 800 400 \
        --icon-size 100 \
        --icon "SSHPilot.app" 200 190 \
        --hide-extension "SSHPilot.app" \
        --app-drop-link 600 185 \
        --skip-jenkins \
        "$DMG_PATH" \
        "dist/SSHPilot.app"; then
        if [ -f "$DMG_PATH" ]; then
            echo "✅ DMG created successfully!"
            echo ""
            echo "🎉 SSHPilot bundle and DMG are ready!"
            echo "📍 Bundle: $(pwd)/dist/SSHPilot.app"
            echo "📍 DMG: $(pwd)/$DMG_PATH"
            echo "🚀 You can now run: open dist/SSHPilot.app"
            echo "📁 Or mount the DMG: open $DMG_PATH"
        else
            echo "⚠️ DMG command succeeded, but file not found."
            echo ""
            echo "🎉 SSHPilot bundle is ready!"
            echo "📍 Location: $(pwd)/dist/SSHPilot.app"
            echo "🚀 You can now run: open dist/SSHPilot.app"
        fi
    else
        echo "❌ Failed to create DMG with create-dmg"
        echo "⚠️  DMG creation failed, but bundle was created successfully."
        echo ""
        echo "🎉 SSHPilot bundle is ready!"
        echo "📍 Location: $(pwd)/dist/SSHPilot.app"
        echo "🚀 You can now run: open dist/SSHPilot.app"
    fi
else
    echo "❌ Build failed! Bundle not found at dist/SSHPilot.app"
    exit 1
fi
