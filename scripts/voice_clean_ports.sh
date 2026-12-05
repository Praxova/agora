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

# Voice-stack port janitor.
#
# Stale processes on the shim's port (8002) and the audio service's
# port (8003) survive GUI crashes and console-killed launches; the
# next attempt then complains "port already in use" (shim) or
# "Audio service unreachable: [Errno 111]" (GUI's voice client
# attempting to connect to a dead socket left by the previous run's
# subprocess manager).
#
# This script SIGTERMs anything listening on those ports, waits
# briefly, then SIGKILLs survivors. Safe to run between every voice-
# stack debug attempt. Prints what it kills so you can spot
# accidental zombies that you didn't expect to be there.
#
# Usage:
#   scripts/voice_clean_ports.sh                # both ports
#   scripts/voice_clean_ports.sh 8002           # one port only
#   scripts/voice_clean_ports.sh 8002 8003 8000 # add Unmute too if wanted
#
# Exit status:
#   0 — ports clean (either no process to kill or kill succeeded)
#   1 — something refused to die even after SIGKILL (very unusual)
#
# Implementation note: we use ``fuser`` (util-linux) rather than
# ``lsof`` because ``fuser`` is present on a barebones Ubuntu
# install and accepts the ``PORT/tcp`` form directly. If you don't
# have ``fuser`` available, ``sudo apt-get install psmisc`` provides
# it (~50 KB).

set -u

if ! command -v fuser >/dev/null 2>&1; then
    echo "voice_clean_ports: fuser not found — install psmisc " \
        "(apt-get install psmisc)" >&2
    exit 1
fi

PORTS=("$@")
if [ "${#PORTS[@]}" -eq 0 ]; then
    PORTS=(8002 8003)
fi

EXIT_CODE=0

for PORT in "${PORTS[@]}"; do
    PIDS=$(fuser "${PORT}/tcp" 2>/dev/null | tr -d ' ')
    if [ -z "${PIDS}" ]; then
        echo "voice_clean_ports: ${PORT}/tcp clean"
        continue
    fi

    # Show what we're about to kill — operator-visible accountability.
    # `ps` may show multiple lines if `fuser` returned a PID space-list.
    echo "voice_clean_ports: ${PORT}/tcp held by:"
    # shellcheck disable=SC2086  # word-splitting intentional for ps -p
    ps -o pid,user,start,cmd -p ${PIDS} 2>/dev/null \
        | sed 's/^/  /' || true

    # SIGTERM first, give it 2 s to exit cleanly.
    fuser -k -TERM "${PORT}/tcp" >/dev/null 2>&1
    sleep 2

    # Anything still alive? Hard-kill.
    SURVIVORS=$(fuser "${PORT}/tcp" 2>/dev/null | tr -d ' ')
    if [ -n "${SURVIVORS}" ]; then
        echo "voice_clean_ports: ${PORT}/tcp still held after SIGTERM " \
            "— sending SIGKILL"
        fuser -k -KILL "${PORT}/tcp" >/dev/null 2>&1
        sleep 1
        STILL=$(fuser "${PORT}/tcp" 2>/dev/null | tr -d ' ')
        if [ -n "${STILL}" ]; then
            echo "voice_clean_ports: ${PORT}/tcp STILL held after SIGKILL — " \
                "manual intervention required" >&2
            EXIT_CODE=1
            continue
        fi
    fi

    echo "voice_clean_ports: ${PORT}/tcp freed"
done

exit "${EXIT_CODE}"
