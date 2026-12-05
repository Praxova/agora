#!/usr/bin/env bash
# Copyright 2026 Praxova
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

# Install Agora desktop launcher
# Run: bash assets/install-desktop.sh

set -e

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
DESKTOP_FILE="$SCRIPT_DIR/agora.desktop"
ICON_FILE="$SCRIPT_DIR/agora.svg"

TARGET_DIR="$HOME/.local/share/applications"
ICON_DIR="$HOME/.local/share/icons/hicolor/scalable/apps"

echo "Installing Agora desktop launcher..."

# Install icon
mkdir -p "$ICON_DIR"
cp "$ICON_FILE" "$ICON_DIR/agora.svg"
echo "  Icon → $ICON_DIR/agora.svg"

# Install desktop file (rewrite Icon path to standard location)
mkdir -p "$TARGET_DIR"
sed "s|Icon=.*|Icon=agora|" "$DESKTOP_FILE" > "$TARGET_DIR/agora.desktop"
chmod +x "$TARGET_DIR/agora.desktop"
echo "  Launcher → $TARGET_DIR/agora.desktop"

# Validate if desktop-file-validate is available
if command -v desktop-file-validate &>/dev/null; then
    if desktop-file-validate "$TARGET_DIR/agora.desktop"; then
        echo "  Validation: OK"
    else
        echo "  Validation: warnings (non-fatal)"
    fi
fi

# Update desktop database
if command -v update-desktop-database &>/dev/null; then
    update-desktop-database "$TARGET_DIR" 2>/dev/null || true
fi

# Update icon cache
if command -v gtk-update-icon-cache &>/dev/null; then
    gtk-update-icon-cache -f "$HOME/.local/share/icons/hicolor" 2>/dev/null || true
fi

echo ""
echo "Done! Agora should appear in your application launcher."
echo "If it doesn't show immediately, log out and back in."
