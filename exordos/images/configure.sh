#!/usr/bin/env bash

# Copyright 2025 Genesis Corporation
#
# All Rights Reserved.
#
#    Licensed under the Apache License, Version 2.0 (the "License"); you may
#    not use this file except in compliance with the License. You may obtain
#    a copy of the License at
#
#         http://www.apache.org/licenses/LICENSE-2.0
#
#    Unless required by applicable law or agreed to in writing, software
#    distributed under the License is distributed on an "AS IS" BASIS, WITHOUT
#    WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied. See the
#    License for the specific language governing permissions and limitations
#    under the License.

set -euo pipefail

write_meet_config() {
    local config=$1 host=$2 branding=$3 destination=$4
    awk '
        /^\/\/ BEGIN EXORDOS MEET$/ { managed = 1; next }
        /^\/\/ END EXORDOS MEET$/ { managed = 0; next }
        !managed { print }
    ' "$config" > "$destination"
    sed -i "s/___JITSI_FQDN___/$host/g" "$destination"
    {
        printf '%s\n' '// BEGIN EXORDOS MEET'
        printf "config.whiteboard = {enabled: true, collabServerBaseUrl: 'https://%s'};\n" "$host"
        if [[ "$branding" == true ]]; then
            printf '%s\n' "config.dynamicBrandingUrl = '/static/branding.json';"
        fi
        printf '%s\n' '// END EXORDOS MEET'
    } >> "$destination"
}

extract_certificate() {
    local deployment=$1 host=$2 chain=$3 key=$4
    awk '
        /^-----BEGIN CERTIFICATE-----$/ { certificate = 1 }
        certificate { print }
        /^-----END CERTIFICATE-----$/ { certificate = 0 }
    ' "$deployment" > "$chain"
    awk '
        /^-----BEGIN ([A-Z]+ )?PRIVATE KEY-----$/ { key = 1 }
        key { print }
        /^-----END ([A-Z]+ )?PRIVATE KEY-----$/ { key = 0 }
    ' "$deployment" > "$key"
    chmod 0600 "$key"

    openssl x509 -in "$chain" -noout -checkend 0 >/dev/null &&
        openssl x509 -in "$chain" -noout -checkhost "$host" |
            grep -Fxq "Hostname $host does match certificate" &&
        cmp -s <(openssl x509 -in "$chain" -noout -pubkey)             <(openssl pkey -in "$key" -pubout)
}

replace_file() {
    local source=$1 destination=$2 mode=$3 staged
    staged=$(mktemp "$destination.XXXXXXXX")
    if ! install -m "$mode" "$source" "$staged" || ! mv -fT "$staged" "$destination"; then
        rm -f "$staged"
        return 1
    fi
}

configure() {
    local deployment=/etc/exordos-jitsi/deployment.conf
    local host branding web_config state temporary fingerprint
    umask 077
    host=$(sed -n 's/^JITSI_HOST=//p' "$deployment")
    branding=$(sed -n 's/^JITSI_BRANDING=//p' "$deployment")
    if [[ ! "$host" =~ ^[a-zA-Z0-9][a-zA-Z0-9.-]*\.[a-zA-Z0-9]+$ ||
          ( "$branding" != true && "$branding" != false ) ]]; then
        echo 'Invalid Meet deployment settings.' >&2
        return 1
    fi

    temporary=$(mktemp -d)
    trap "$(printf 'rm -rf -- %q' "$temporary")" EXIT
    if ! extract_certificate "$deployment" "$host" "$temporary/chain" "$temporary/key"; then
        echo 'Meet certificate is expired, has the wrong name, or does not match its key.' >&2
        return 1
    fi

    if ! dpkg-query -s jitsi-meet | grep -qx 'Status: install ok installed' ||
       ! dpkg-query -s prosody | grep -qx 'Status: install ok installed'; then
        export DEBIAN_FRONTEND=noninteractive
        debconf-set-selections <<< "jicofo jitsi-videobridge/jvb-hostname string $host"
        debconf-set-selections <<< 'jitsi-meet-web-config jitsi-meet/cert-choice select Generate a new self-signed certificate'
        dpkg --configure -a
        apt-get -y --install-recommends install jitsi-meet prosody
    fi

    web_config="/etc/jitsi/meet/$host-config.js"
    write_meet_config "$web_config" "$host" "$branding" "$temporary/config.js"
    if ! cmp -s "$temporary/config.js" "$web_config"; then
        replace_file "$temporary/config.js" "$web_config" 0644
    fi
    rsync -a /opt/jitsi/static/ /usr/share/jitsi-meet/

    state=/var/lib/exordos-jitsi
    mkdir -p "$state"
    fingerprint=$(sha256sum < "$temporary/chain")
    if ! cmp -s "$temporary/chain" "/etc/jitsi/meet/$host.crt" ||
       ! cmp -s "$temporary/key" "/etc/jitsi/meet/$host.key" ||
       ! cmp -s "$temporary/chain" "/etc/coturn/certs/$host.fullchain.pem" ||
       ! cmp -s "$temporary/key" "/etc/coturn/certs/$host.privkey.pem" ||
       ! grep -Fxq "$fingerprint" "$state/applied-certificate" 2>/dev/null; then
        grep -q '^# jitsi-meet coturn config' /etc/turnserver.conf
        replace_file "$temporary/chain" "/etc/jitsi/meet/$host.crt" 0644
        replace_file "$temporary/key" "/etc/jitsi/meet/$host.key" 0600
        nginx -t
        systemctl reload-or-restart nginx.service
        /usr/share/jitsi-meet/scripts/coturn-le-update.sh "$host"
        printf '%s\n' "$fingerprint" > "$state/applied-certificate"
    fi

    systemctl start jicofo.service prosody.service jitsi-videobridge2.service coturn.service
}

if [[ "$0" == "$BASH_SOURCE" ]]; then
    configure
fi
