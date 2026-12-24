#!/usr/bin/env bash
# Routing calibration, frozen: running this script writes nothing and exits 2,
# which its SessionEnd caller reads as a valid no-op. An existing artifact stays
# as it is. The function below stays callable for tests and manual inspection:
# 0 = artifact updated, 2 = valid no-op (no scores), 1 = hard failure.

set -uo pipefail

if [[ "${BASH_SOURCE[0]:-$0}" == "$0" ]]; then
    exit 2
fi

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]:-$0}")" && pwd)"
# shellcheck source=/dev/null
source "${SCRIPT_DIR}/../hooks/lib-interspect.sh"

interspect_write_routing_calibration_main() {
    command -v jq >/dev/null 2>&1 || return 1
    command -v sqlite3 >/dev/null 2>&1 || return 1
    _interspect_ensure_db >/dev/null 2>&1 || return 1

    local status
    _interspect_write_routing_calibration
    status=$?
    case "$status" in
        0) return 0 ;;
        2) return 2 ;;
        *) return 1 ;;
    esac
}
