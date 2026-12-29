#!/usr/bin/env bash
#
# Fetch the file with supported targets from EESSI/software-layer-scripts, at a particular commit
# (normally the one listed in bot/software_layer_scripts_commit).
#
# Usage: fetch_eessi_targets.sh <commit SHA> <output file>

set -euo pipefail

if [[ $# -ne 2 ]]; then
    echo "Usage: $0 <commit SHA> <output file>" >&2
    exit 1
fi
commit_sha=$1
output_file=$2

if [[ ! "${commit_sha}" =~ ^[0-9a-f]{40}$ ]]; then
    echo "::error::Not a commit SHA (check bot/software_layer_scripts_commit): '${commit_sha}'"
    exit 1
fi

url="https://raw.githubusercontent.com/EESSI/software-layer-scripts/${commit_sha}/common/config/eessi_targets.toml"
# print the command, so that it can be copy-pasted to reproduce a failure
curl_cmd="curl -sSfL --retry 3 -o eessi_targets.toml ${url}"
echo "Fetching supported targets file with: ${curl_cmd}"
curl -sSfL --retry 3 -o "${output_file}" "${url}"
