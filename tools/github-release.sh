#!/usr/bin/env bash
# tools/github-release.sh TAG TARGET TITLE NOTES_FILE PRERELEASE FILE...
#
# Makes the release page in $GITHUB_REPOSITORY as the design asks (release-json.md section 6:
# "created as a draft and published (made immutable) only after every asset reads back"):
#   1. no release for TAG: create a draft (no tag is made yet) with TARGET, TITLE, the notes;
#   2. a draft: upload each FILE it lacks; one it has with other bytes stops the run;
#   3. check that the draft holds exactly FILE..., by name, size and SHA-256 digest;
#   4. publish it (the tag is made then, at TARGET; with immutable releases on it locks).
# A published release is never changed: its assets are compared and the run stops on any
# difference. So a re-run after a partial publish only finishes what is missing.
# PRERELEASE is true or false. Env: GH_TOKEN, GITHUB_REPOSITORY. Needs gh, jq, sha256sum.
set -euo pipefail

TAG=${1:?usage: github-release.sh TAG TARGET TITLE NOTES_FILE PRERELEASE FILE...}
TARGET=${2:?}
TITLE=${3:?}
NOTES=${4:?}
PRE=${5:?}
shift 5
(($# > 0)) || { echo "::error::github-release: no files" >&2; exit 1; }
: "${GITHUB_REPOSITORY:?}"

die() { echo "::error::github-release: $*" >&2; exit 1; }
[[ $TAG =~ ^(v|drop-)[0-9][0-9a-z.-]*$ ]] || die "bad tag $TAG"
[[ $PRE == true || $PRE == false ]] || die "PRERELEASE is true or false"

# The release of TAG, draft or not, or nothing. Drafts are not found by tag name through the
# API, so read the newest 100 releases.
release() {
    gh api "repos/$GITHUB_REPOSITORY/releases?per_page=100" \
        | jq -c --arg t "$TAG" '[.[] | select(.tag_name == $t)] | if length > 1 then error("two releases named " + $t) else .[0] // empty end'
}

# GitHub's release list can be a moment behind a change this script just made (rehearsal test 4:
# a draft was missing 0.3 s after its creation). settle FILTER [jq args]: read the release into R
# until jq FILTER is true, PV_LIST_TRIES times (default 20), PV_LIST_SLEEP seconds (default 3)
# apart. Non-zero if it never is; R then holds the last answer.
settle() {
    local n
    for ((n = 1; ; n++)); do
        R=$(release)
        [[ -n $R ]] && jq -e "$@" >/dev/null <<<"$R" && return 0
        ((n < ${PV_LIST_TRIES:-20})) || return 1
        sleep "${PV_LIST_SLEEP:-3}"
    done
}

R=$(release)
if [[ -z $R ]]; then
    args=(--draft --target "$TARGET" --title "$TITLE" --notes-file "$NOTES")
    [[ $PRE == true ]] && args+=(--prerelease)
    gh release create "$TAG" "${args[@]}" >/dev/null
    echo "created draft $TAG (target $TARGET)"
    settle true || die "the draft $TAG is not listed after creating it"
fi
DRAFT=$(jq -r .draft <<<"$R")

for f in "$@"; do
    name=$(basename "$f")
    want="sha256:$(sha256sum "$f" | cut -d' ' -f1)"
    size=$(stat -c %s "$f")
    have=$(jq -c --arg n "$name" '.assets[] | select(.name == $n)' <<<"$R")
    if [[ -z $have ]]; then
        [[ $DRAFT == true ]] || die "published release $TAG lacks $name; a published release cannot change"
        gh release upload "$TAG" "$f" >/dev/null
        echo "uploaded $name"
    elif [[ $(jq -r .digest <<<"$have") == "$want" && $(jq -r .size <<<"$have") == "$size" ]]; then
        echo "already there: $name"
    else
        die "$TAG already holds $name with other bytes"
    fi
done

# exactly these files, by name, size and digest
expect=$(for f in "$@"; do
    printf '%s\t%s\tsha256:%s\n' "$(basename "$f")" "$(stat -c %s "$f")" "$(sha256sum "$f" | cut -d' ' -f1)"
done | sort)
listed='.assets[] | [.name, (.size | tostring), (.digest // "none")] | @tsv'
settle --arg e "$expect" "[$listed] | sort == (\$e | split(\"\\n\") | sort)" || true
got=$(jq -r "$listed" <<<"$R" | sort)
[[ $expect == "$got" ]] || die "the assets of $TAG are not exactly the release's files:
$(diff <(echo "$expect") <(echo "$got") || true)"

if [[ $(jq -r .draft <<<"$R") == true ]]; then
    gh release edit "$TAG" --draft=false >/dev/null
    settle '.draft == false' || die "$TAG is still a draft"
    echo "published $TAG ($(jq -r '.html_url' <<<"$R"))"
else
    echo "already published: $TAG, assets match"
fi
# a published page that is not locked stops the run before the update files go out (review L5);
# immutable releases are switched on in Settings > General > Releases (README.md). GitHub does
# not say whether the lock shows at once (review 2, L5): look again for up to PV_IMMUTABLE_WAIT
# seconds (default 60), and say how long it took (REHEARSAL.md test 11). A re-run after a
# timeout only finds the page published and checks the lock again.
waited=0
until [[ $(jq -r '.immutable' <<<"$R") == true ]]; do
    (( waited < ${PV_IMMUTABLE_WAIT:-60} )) \
        || die "$TAG is published but not immutable ($(jq -r '.immutable' <<<"$R")) after ${waited}s: switch on immutable releases, then start this publish again"
    sleep 5
    waited=$((waited + 5))
    R=$(release)
done
echo "immutable: $TAG (after ${waited}s)"
