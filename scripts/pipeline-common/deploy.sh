# Source from the checkout root before resolving pipeline inputs.
# A promoted branch contains exactly one sector. Local and ephemeral
# renders continue to use an environment directory.
deploy_root() {
    local environment="${1:?environment}" region="${2:-}" target
    if [[ -f hydrator.metadata ]]; then
        target=$(jq -er '.sector' hydrator.metadata) || return 1
        if [[ "$target" != "environment/$environment/"* || "$target" != "${GITHUB_BRANCH:-}" ]]; then
            echo "Unexpected deployment target: $target" >&2
            return 1
        fi
        jq -e --arg env "$environment" --arg region "$region" '
            length > 0 and all(.[]; .environment == $env) and
            ($region == "" or .[$region].aws_region == $region)
        ' deploy/region-definitions.json >/dev/null || return 1
        echo deploy
    elif [[ ${GITHUB_BRANCH:-} == environment/* ]]; then
        echo "Missing sector metadata" >&2
        return 1
    else
        echo "deploy/$environment"
    fi
}
