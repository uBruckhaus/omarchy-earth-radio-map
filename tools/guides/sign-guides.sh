#!/bin/sh
# Sign guides/index.json for the radio apps (SPEC §10.1): writes guides/index.json.sig.
#   sign-guides.sh [GUIDES_DIR]       (default: ./guides)
# KEY: the Ed25519 private key (default ~/.ssh/radio-guides; ssh-keygen asks for its passphrase).
# The continent files are covered by their sha256 in index.json, so only the index is signed.
# Afterwards the signature is checked against KEY.pub (principal guides@radio, namespace radio-guides).
set -eu
DIR=${1:-guides}
KEY=${KEY:-$HOME/.ssh/radio-guides}
INDEX="$DIR/index.json"
[ -f "$INDEX" ] || { echo "no $INDEX (run mkguides.py first)" >&2; exit 1; }
[ -f "$KEY" ] || { echo "no signing key $KEY" >&2; exit 1; }
rm -f "$INDEX.sig"
ssh-keygen -q -Y sign -f "$KEY" -n radio-guides -- "$INDEX"
if [ -f "$KEY.pub" ]; then
    SIGNERS=$(mktemp)
    trap 'rm -f "$SIGNERS"' EXIT
    printf 'guides@radio namespaces="radio-guides" %s\n' "$(cut -d' ' -f1,2 "$KEY.pub")" > "$SIGNERS"
    ssh-keygen -Y verify -f "$SIGNERS" -I guides@radio -n radio-guides -s "$INDEX.sig" < "$INDEX"
fi
echo "signed: $INDEX.sig"
