#!/bin/sh
set -eu

directory=$(dirname -- "$0")
stdlib=/usr/local/lib/python3.14

apply_patch() {
    module=$stdlib/$1
    printf '%s  %s\n' "$3" "$module" | sha256sum -c -
    patch --batch --forward --fuzz=0 "$module" "$directory/$2"
    printf '%s  %s\n' "$4" "$module" | sha256sum -c -
}

# GH-163469 is the signed 3.14 backport for CVE-2026-147483.
apply_patch http/client.py cpython-http-response.patch \
    922e97c46c5aa11c8e740b04fa6067a70387e990515f2eede82f9ba4463b8efd \
    3b84db73b3554288c19dde9d73df2fb92803e68af6b4357e99c70ed4097aa44a

# GH-161575 is the proposed 3.14 backport for CVE-2026-19552.
apply_patch ssl.py cpython-tls-hostname.patch \
    dc44dc9a0b041790b2527e3613bc97e7f268ac369cef2e69ad563e7bda5ecf2a \
    2b3ca918832caf77076ba0b16c3954515f43166cf55ef13530d0a294d3ec8826
