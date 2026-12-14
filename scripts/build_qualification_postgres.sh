#!/usr/bin/env bash
# Build the exact release-gate server, independently of a package manager's
# moving PostgreSQL package. Caller supplies new absolute artifact paths.
set -euo pipefail

if [[ $# != 3 || "$2" != /* || "$3" != /* ]]; then
    echo "Usage: $0 VERSION ABSOLUTE_NEW_PREFIX ABSOLUTE_EMPTY_BUILD_DIRECTORY" >&2
    exit 2
fi
qualification_version="$1"
qualification_prefix="$2"
qualification_build="$3"
case "$qualification_version" in
    18.6) qualification_expected_hash=555610c24d53e4316da5b7d3fc25c279d96856d5e0e23ee308c328c5fa881d9f ;;
    # 16.13 is the source of the data transfer rehearsal only.
    16.13) qualification_expected_hash=dc2ddbbd245c0265a689408e3d2f2f3f9ba2da96bd19318214b313cdd9797287 ;;
    *) echo "Unsupported qualification PostgreSQL version: $qualification_version" >&2; exit 2 ;;
esac
if [[ -e "$qualification_prefix" || -e "$qualification_build" ]]; then
    echo "Qualification prefix and build directory must not already exist" >&2
    exit 2
fi
mkdir -p "$qualification_build"
cd "$qualification_build"
curl --fail --silent --show-error --location --proto '=https' --tlsv1.2 \
    -o "postgresql-$qualification_version.tar.bz2" \
    "https://ftp.postgresql.org/pub/source/v$qualification_version/postgresql-$qualification_version.tar.bz2"
qualification_hash="$(shasum -a 256 "postgresql-$qualification_version.tar.bz2")"
if [[ "${qualification_hash%% *}" != "$qualification_expected_hash" ]]; then
    echo "PostgreSQL $qualification_version source checksum mismatch" >&2
    exit 1
fi
tar -xjf "postgresql-$qualification_version.tar.bz2"
cd "postgresql-$qualification_version"
./configure --prefix="$qualification_prefix" --without-readline --without-icu --with-ssl=openssl
make -s -j 4
make -s install
"$qualification_prefix/bin/postgres" --version
