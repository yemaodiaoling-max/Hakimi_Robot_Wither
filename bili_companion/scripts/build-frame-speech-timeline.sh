#!/bin/sh
set -eu
cd "$(dirname "$0")/.."
mkdir -p build
temporary=$(mktemp build/frame-speech-timeline.XXXXXXXX)
trap 'rm -f "$temporary"' EXIT HUP INT TERM
"${CXX:-c++}" -std=c++17 -O2 -Wall -Wextra -Wpedantic \
    src/bili_companion/cognition/frame_speech_timeline.cpp -o "$temporary"
chmod 755 "$temporary"
mv -f "$temporary" build/frame-speech-timeline
