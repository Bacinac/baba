#!/usr/bin/env bash
# Deploy BABA to one instance, or to all of them.
#
#   ./deploy/deploy.sh cabin            # one instance
#   ./deploy/deploy.sh prod nvidia     # several
#   ./deploy/deploy.sh all             # every instance in the inventory
#   ./deploy/deploy.sh --list          # show what's registered
#   ./deploy/deploy.sh --status        # show what each instance is RUNNING
#   ./deploy/deploy.sh --pull cabin     # take published images, don't build
#   ./deploy/deploy.sh --allow-unpushed …  # deploy a tree that isn't origin/main yet
#   ./deploy/deploy.sh --dry-run all   # print the plan, change nothing
#
# The instance list lives in deploy/hosts.conf — adding a box is a line there,
# never another copy of this script. Everything a deploy must get right (build
# the variant's base image before the services, keep the storage tiers owned by
# uid 1000, gate on health rather than on `up` returning, prune afterwards) is
# written once here, so no instance can quietly drift from the others.
#
# Source reaches a host only as a tar of THIS checkout's HEAD (`git archive`);
# an instance has no .git. The tar never carries .env, models, media, state or
# logs: config and data belong to the instance, code belongs here.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"
INVENTORY="$SCRIPT_DIR/hosts.conf"

DRY_RUN=0
PULL=0
ALLOW_UNPUSHED=0
DEPLOY_ALL=0
TARGETS=()

die() { printf '\033[31m✗ %s\033[0m\n' "$*" >&2; exit 1; }
say() { printf '\033[36m▶ %s\033[0m\n' "$*"; }
ok()  { printf '\033[32m✓ %s\033[0m\n' "$*"; }

[[ -f "$INVENTORY" ]] || die "inventory not found: $INVENTORY (start from hosts.conf.example)"

# --- the way onto an instance ---------------------------------------------
# An instance is reached through its Docker and nothing else: the inventory
# names a Docker endpoint, and a deploy needs no shell account there.
#
# The Engine API cannot run a command AS the instance, and a deploy has to: the
# checkout at its real path, the instance's own docker compose, its systemd.
# A privileged container in the instance's PID namespace may join the
# namespaces of PID 1, and what runs there is the instance's own root shell.
# The image is the one the stack already pins, so nothing new is pulled.
ENTER_IMAGE="$(sed -n 's/^ *image: *\(busybox:[^ ]*\) *$/\1/p' "$REPO_ROOT/docker-compose.yml" | head -n1)"
[[ -n "$ENTER_IMAGE" ]] || die "docker-compose.yml no longer pins a busybox image to enter an instance with"

# $1 = Docker endpoint, $2 = command for the instance's sh. Stdin passes
# through, so a caller with nothing to send redirects from /dev/null or the
# loop it runs in is drained. GUEST_WITHIN bounds a call that only asks.
guest() {
    ${GUEST_WITHIN:+timeout "$GUEST_WITHIN"} docker -H "$1" run --rm -i --privileged --pid=host --network none \
        "$ENTER_IMAGE" nsenter -t 1 -m -u -i -n -- sh -c "$2"
}

# What the inventory says of an instance, as the endpoint `guest` takes. A
# guest on Ponistra OS is named, not addressed: Ponistra checks the right to it
# and says where its Docker answers until the workspace restarts, so that is
# asked at every run and never written down.
endpoint_of() {
    case "$1" in
        ponistra://*) ponistra-docker "${1#ponistra://}";;
        *) printf '%s\n' "$1";;
    esac
}

# --- inventory ------------------------------------------------------------

inventory_rows() { grep -vE '^\s*(#|$)' "$INVENTORY"; }

list_hosts() {
    printf '%-10s %-24s %-8s %-18s %s\n' NAME DOCKER VARIANT PATH FLAGS
    inventory_rows | while read -r name where variant path flags; do
        printf '%-10s %-24s %-8s %-18s %s\n' "$name" "$where" "$variant" "$path" "$flags"
    done
}

# What each instance is actually RUNNING, next to what this checkout would ship.
# The stamp is revision.json, written by the deploy: an instance has no .git to
# ask, and the one a first clone left behind named a commit unrelated to the
# code in its containers.
status_hosts() {
    local here rev endpoint
    here=$(git -C "$REPO_ROOT" rev-parse --short=8 HEAD 2>/dev/null || echo '?')
    printf '%-10s %-12s %s\n' NAME RUNNING STATE
    while read -r name where variant path flags; do
        # </dev/null: without it the call drains the loop's stdin and only the
        # first host is ever reported — which would make this command lie by
        # omission.
        # `|| true`: under `set -e` a failed command substitution in an assignment
        # ends the script, so one unreachable box used to truncate the table after
        # it — the exact lie by omission the redirect above is there to prevent.
        endpoint=$(endpoint_of "$where" </dev/null 2>/dev/null || true)
        rev=$([[ -n "$endpoint" ]] && GUEST_WITHIN=30 guest "$endpoint" \
              "sed -n 's/.*\"sha\": *\"\([^\"]*\)\".*/\1/p' '$path/revision.json' 2>/dev/null" </dev/null 2>/dev/null || true)
        [[ -n "$rev" ]] || rev='unreachable'
        printf '%-10s %-12s %s\n' "$name" "$rev" \
            "$(if [[ "$rev" == unreachable ]]; then echo 'could not be asked'
               elif [[ "$rev" == "$here" ]]; then echo 'up to date'
               else echo "differs — this checkout is $here"; fi)"
    done < <(inventory_rows)
}

row_for() {
    local want="$1" name where variant path flags
    while read -r name where variant path flags; do
        [[ "$name" == "$want" ]] && { printf '%s\t%s\t%s\t%s\n' "$where" "$variant" "$path" "$flags"; return 0; }
    done < <(inventory_rows)
    return 1
}

# --- args -----------------------------------------------------------------

while [[ $# -gt 0 ]]; do
    case "$1" in
        --list) list_hosts; exit 0;;
        --status) status_hosts; exit 0;;
        --dry-run) DRY_RUN=1; shift;;
        --pull) PULL=1; shift;;
        --allow-unpushed) ALLOW_UNPUSHED=1; shift;;
        -h|--help) sed -n '2,20p' "$0" | sed 's/^# \{0,1\}//'; exit 0;;
        -*) die "unknown flag: $1";;
        all) DEPLOY_ALL=1
             while read -r n _; do TARGETS+=("$n"); done < <(inventory_rows); shift;;
        *) TARGETS+=("$1"); shift;;
    esac
done

(( ${#TARGETS[@]} )) || die "nothing to deploy — pass instance name(s), or 'all' (see --list)"

# --- one deploy at a time -------------------------------------------------
# Two deploys interleaving on one host race docker compose against itself and
# die on "container name already in use" — observed three times in two days,
# every time a second deploy was launched while the first still ran. Waiting
# is always correct here: the second deploy carries the newer commit and
# should simply go after the first finishes. Lock is per-checkout (flock on a
# repo-local file), released automatically when the process exits.
# Per INSTANCE, not per checkout. The race being prevented is two deploys
# interleaving on ONE host, and a single lock over the whole run made a slow
# box block a fast one: cabin builds over a 0.79 Mbit/s uplink, and a deploy
# waiting on it left production sitting behind a reference instance for twenty
# minutes with a fix already pushed.
lock_instance() {
    local name="$1" fd
    exec {fd}>"$REPO_ROOT/.deploy.lock.$name"
    if ! flock -n "$fd"; then
        say "$name: another deploy is on it — waiting"
        flock "$fd"
    fi
    # `exec {fd}>` opens at PROCESS scope, so the fd (and its flock) outlives
    # deploy_one and is inherited by the background half spawned below — which
    # then holds a foreground instance's lock for its whole run. That is how a
    # prod deploy sat blocked behind the nvidia/cabin background build. Record
    # every lock fd so the background spawn can close them first.
    LOCK_FDS+=("$fd")
}
LOCK_FDS=()

# --- the deploying checkout must BE origin/main --------------------------
# Bytes travel from here, but the authority is the pushed branch. Without this
# an instance could end up running a commit that exists on no one else's
# machine — unreviewable, unreproducible, and impossible to roll back to.
# --allow-unpushed is the deliberate escape hatch for a hotfix under fire.
require_pushed_head() {
    (( ALLOW_UNPUSHED )) && { say "skipping the origin/main check (--allow-unpushed)"; return 0; }
    git -C "$REPO_ROOT" fetch --quiet origin main 2>/dev/null \
        || die "cannot reach origin — deploying an unverified tree needs --allow-unpushed"
    local head origin dirty
    head="$(git -C "$REPO_ROOT" rev-parse HEAD)"
    origin="$(git -C "$REPO_ROOT" rev-parse origin/main)"
    [[ "$head" == "$origin" ]] \
        || die "HEAD ($(git -C "$REPO_ROOT" rev-parse --short HEAD)) is not origin/main ($(git -C "$REPO_ROOT" rev-parse --short origin/main)) — push (or pull) first, or use --allow-unpushed"
    # Uncommitted work is invisible to `git archive`, so a deploy would silently
    # omit it. Say so rather than let someone wonder why their edit did nothing.
    dirty="$(git -C "$REPO_ROOT" status --porcelain | head -5)"
    if [[ -n "$dirty" ]]; then
        c_warn_lines() { printf '\033[33m⚠ %s\033[0m\n' "$*" >&2; }
        c_warn_lines "uncommitted changes are NOT deployed (git archive ships HEAD):"
        printf '%s\n' "$dirty" | sed 's/^/    /' >&2
    fi
    ok "deploying origin/main @ $(git -C "$REPO_ROOT" rev-parse --short HEAD)"
}
require_pushed_head

# --- can the previous images be put back? ---------------------------------
# Decided HERE, not on the instance: the instance has no .git (source arrives as
# a tar), and this is the only machine that can read what changed between the
# revision it is running and the one being shipped. Anything that drops schema
# makes a rollback worse than the failure it would answer, and a revision we
# cannot resolve is not an argument that the swap is safe. So does retiring an
# .env key: remote.sh removes it before the build, and the previous images,
# which still read it, would come back up misconfigured.
retired_env_keys() {
    sed -n '/^ENVGEN_RETIRED_KEYS=(/,/^)/{/^ENVGEN_RETIRED_KEYS=(/d;/^)/d;p;}' \
        | tr -s ' \t' '\n' | sed '/^$/d' | sort -u
}

host_revision() {
    local endpoint="$1" path="$2" rev
    rev=$(GUEST_WITHIN=30 guest "$endpoint" \
        "sed -n 's/.*\"sha\": *\"\([^\"]*\)\".*/\1/p' '$path/revision.json' 2>/dev/null" </dev/null 2>/dev/null || true)
    if [[ -n "$rev" ]] && git -C "$REPO_ROOT" cat-file -e "${rev}^{commit}" 2>/dev/null; then
        printf '%s\n' "$rev"
    fi
}

shipped_files() {
    bash "$REPO_ROOT/scripts/export-tree.sh" "$1" | tar -t | grep -v '/$' | sort -u
}

# Shipped by the revision the instance runs, not by HEAD. A path that left the
# repository by becoming gitignored is the instance's own from then on, so it
# is never on this list.
retired_files() {
    local old new gone
    old=$(shipped_files "$1") && new=$(shipped_files HEAD) || return 1
    gone=$(comm -23 <(printf '%s\n' "$old") <(printf '%s\n' "$new"))
    [[ -n "$gone" ]] || return 0
    comm -23 <(printf '%s\n' "$gone") \
        <(printf '%s\n' "$gone" | git -C "$REPO_ROOT" check-ignore --no-index --stdin | sort -u || true)
}

rollback_verdict() {
    local host_rev="$1" destructive="" retired m
    if [[ -z "$host_rev" ]]; then
        printf '%s\t%s\n' "" "the revision this instance is running could not be read, so whether the schema moved is unknown"
        return 0
    fi
    while read -r m; do
        [[ -n "$m" ]] || continue
        grep -qiE '\bDROP[[:space:]]+(COLUMN|TABLE|TYPE)\b|\bDELETE[[:space:]]+FROM\b|\bTRUNCATE\b' \
            < <(git -C "$REPO_ROOT" show "HEAD:$m" 2>/dev/null) \
            && destructive+="$m "
    done < <(git -C "$REPO_ROOT" diff --name-only "$host_rev" HEAD -- db/migrations/ 2>/dev/null || true)
    retired=$(comm -13 \
        <(git -C "$REPO_ROOT" show "$host_rev:scripts/lib/envgen.sh" 2>/dev/null | retired_env_keys) \
        <(git -C "$REPO_ROOT" show "HEAD:scripts/lib/envgen.sh" | retired_env_keys) | tr '\n' ' ')
    if [[ -n "$destructive" ]]; then
        printf '%s\t%s\n' "$destructive" "this deploy drops schema the previous images still read"
    elif [[ -n "$retired" ]]; then
        printf '%s\t%s\n' "" "this deploy retires .env keys the previous images still read: ${retired% }"
    else
        printf '%s\t%s\n' "" ""
    fi
}

# --- one instance ---------------------------------------------------------

deploy_one() {
    local name="$1" row where endpoint variant path flags
    row="$(row_for "$name")" || die "unknown instance '$name' (see --list)"
    IFS=$'\t' read -r where variant path flags <<<"$row"
    [[ "$flags" == "-" ]] && flags=""   # inventory placeholder for "none"

    say "$name — $where ($variant${flags:+, flags=$flags})"
    if (( DRY_RUN )); then
        if (( PULL )); then
            echo "   would: ship committed tree → remove files the repo dropped → back up + verify the database → snapshot images → pull published images → up → health-gate → roll back on failure → prune"
        else
            echo "   would: ship committed tree → remove files the repo dropped → back up + verify the database → snapshot images → build base-$variant + services → up → health-gate → roll back on failure → prune"
        fi
        [[ ",$flags," == *,demo,* ]] && echo "   would: then rebuild and publish the public demo (deploy/demo.sh)"
        return 0
    fi
    lock_instance "$name"

    endpoint="$(endpoint_of "$where")" \
        || { printf '\033[31m✗ %s: no way onto %s\033[0m\n' "$name" "$where" >&2; return 1; }

    # 1 is the test's own answer; anything else is Docker failing to ask it.
    local reached=0
    GUEST_WITHIN=120 guest "$endpoint" "test -d '$path'" </dev/null || reached=$?
    if (( reached == 1 )); then
        printf '\033[31m✗ %s: %s does not exist on the instance\033[0m\n' "$name" "$path" >&2
        return 1
    elif (( reached )); then
        printf '\033[31m✗ %s: the Docker at %s did not answer (%s)\033[0m\n' "$name" "$endpoint" "$reached" >&2
        return 1
    fi

    local destructive no_rollback verdict host_rev retired
    host_rev="$(host_revision "$endpoint" "$path")"
    verdict="$(rollback_verdict "$host_rev")"
    IFS=$'\t' read -r destructive no_rollback <<<"$verdict"
    [[ -n "$no_rollback" ]] && say "$name — image rollback disabled: $no_rollback"

    {
        say "$name — shipping committed tree ($(git -C "$REPO_ROOT" rev-parse --short HEAD))"
        # `git archive` rather than rsync: no dependency to install on either
        # end, and it ships exactly what is COMMITTED — a deploy that quietly
        # carried an editor's half-finished buffer would be worse than one that
        # refuses. Everything the instance owns (.env, models, media, state,
        # logs, runtime go2rtc.yaml) is gitignored, so it is excluded by
        # construction rather than by a list that can fall out of date.
        # Extraction only overwrites, so what the repo dropped since the
        # revision the instance runs is removed right after it.
        # This is also how deploy/remote.sh — the half that runs over there —
        # gets there, so the instance always runs the version of it that belongs
        # to the commit being deployed.
        # The kit is a submodule, which `git archive` leaves empty; export-tree.sh
        # appends it at the commit HEAD records.
        # A .git left by an instance's first clone is removed: nothing there
        # reads it, and its `git log` names a commit unrelated to the one the
        # containers run.
        bash "$REPO_ROOT/scripts/export-tree.sh" HEAD \
            | guest "$endpoint" "tar -x -C '$path' && rm -rf -- '$path/.git'" \
            || { printf '\033[31m✗ %s: source sync failed\033[0m\n' "$name" >&2; return 1; }

        if [[ -z "$host_rev" ]]; then
            say "$name — the running revision is unknown, so files the repo dropped since stay on the host"
        elif ! retired="$(retired_files "$host_rev")"; then
            say "$name — the tree at ${host_rev:0:8} cannot be listed, so files the repo dropped since stay on the host"
        elif [[ -n "$retired" ]]; then
            say "$name — removing $(wc -l <<<"$retired") file(s) the repo no longer ships"
            printf '   %s\n' "${retired//$'\n'/$'\n'   }"
            guest "$endpoint" "cd '$path' && while IFS= read -r f; do
                    rm -f -- \"\$f\" || exit 1
                    d=\$(dirname -- \"\$f\"); [ \"\$d\" = . ] || rmdir -p --ignore-fail-on-non-empty -- \"\$d\" 2>/dev/null || true
                done" <<<"$retired" \
                || { printf '\033[31m✗ %s: removing retired files failed\033[0m\n' "$name" >&2; return 1; }
        fi

        # revision.json is git-derived and gitignored, so the archive cannot
        # carry it and the host has no .git to regenerate it from — the About
        # page would read "unknown · unknown · +local" and the instance could
        # not tell you which commit it runs. That is precisely the fact you
        # need to confirm a deploy landed, so ship it from here, where git is.
        # `dirty` is forced false: gen-revision.sh reports on the DEPLOYING
        # machine's working tree, but `git archive HEAD` can only ship committed
        # content — so the instance is byte-for-byte HEAD no matter what is
        # uncommitted here. Left as-is it stamped "+local" on provably clean
        # deploys, which also destroys the flag's only use: telling a modified
        # build apart from a reproducible one.
        # Staged, not stamped in place: the api bind-mounts revision.json and
        # reads it per request, so writing it here — before the build, the
        # recreate and the health gate — makes the About page claim a revision
        # the containers are not running yet, and keep claiming it forever if
        # the deploy then fails. The remote half moves it into place only once
        # everything is healthy.
        if ! { bash "$REPO_ROOT/scripts/gen-revision.sh" \
               && sed 's/"dirty": true/"dirty": false/' "$REPO_ROOT/revision.json" \
                  | guest "$endpoint" "cat > '$path/revision.json.pending'"; }; then
            printf '\033[31m✗ %s: could not stamp revision.json\033[0m\n' "$name" >&2
            return 1
        fi
    }

    # --- run the remote half DETACHED, then watch it ----------------------
    # A deploy restarts what it arrives through: the stream dies mid-recreate,
    # and a remote half that hung on it would die with it and leave the stack
    # half-up. That is how DIDA lost an instance on 2026-08-07. So it runs as a
    # transient unit of the instance's own systemd, not as a child of the
    # container that started it, which Docker would end with that container.
    # It finishes — health gate and rollback included — whatever happens to this
    # side, and losing the watcher below costs only the watching.
    # systemd refuses a unit that is still loaded, so a second deploy cannot
    # start on an instance while one runs there, whoever started it.
    local unit="baba-deploy.service"
    local log="/tmp/baba-deploy-$name.log"
    local launcher="/tmp/baba-launch-$name.sh"
    # The marker line is how the watcher below knows the run ended, and with what.
    # It is echoed by this wrapper rather than by remote.sh, so it is written even
    # when remote.sh dies on `set -e` half way through.
    if ! guest "$endpoint" "rm -f '$log'; cat > '$launcher'" <<EOF
#!/bin/sh
export VARIANT='$variant' TARGET_PATH='$path' FLAGS='$flags' PULL='$PULL'
export DESTRUCTIVE='$destructive' NO_ROLLBACK='$no_rollback'
bash '$path/deploy/remote.sh'
echo "BABA_DEPLOY_DONE_\$?"
EOF
    then
        printf '\033[31m✗ %s: could not stage the remote half\033[0m\n' "$name" >&2
        return 1
    fi

    # HOME: a system unit has none, and docker reads its registry sign-in there.
    guest "$endpoint" "systemd-run --quiet --collect --unit='$unit' --setenv=HOME=/root \
            sh -c \"sh '$launcher' > '$log' 2>&1\"" </dev/null \
        || { printf '\033[31m✗ %s: could not start the remote half (is a deploy already running there?)\033[0m\n' "$name" >&2; return 1; }

    say "$name — running detached as $unit; watching $log"
    # One stream follows the log until the unit ends; when the stream is lost it
    # is opened again after the last line read. A line every ten seconds is
    # shown, as a build prints thousands.
    # Up to ~90 min: a full rebuild over cabin's 0.79 Mbit/s uplink genuinely
    # takes that long, and giving up here loses only the WATCHER — which would
    # otherwise read as a failed deploy that is in fact still running.
    local rc="" line seen=0 shown=-10 gone=0
    local -a recent=()
    local began=$SECONDS
    while [[ -z "$rc" ]] && (( ! gone && SECONDS - began < 5400 )); do
        while IFS= read -r line; do
            case "$line" in
                BABA_DEPLOY_DONE_*) rc="${line#BABA_DEPLOY_DONE_}"; break;;
                BABA_DEPLOY_GONE) gone=1; break;;
            esac
            seen=$((seen + 1))
            recent+=("$line")
            # Sixty, because a failed `up` names its cause before the health
            # wait, the list of unhealthy containers and the list of migrations
            # that forbid a rollback: together those run to some forty lines.
            if (( ${#recent[@]} > 60 )); then recent=("${recent[@]:1}"); fi
            if (( SECONDS - shown >= 10 )); then
                printf '   %s\n' "$line"
                shown=$SECONDS
            fi
        done < <(guest "$endpoint" "pid=\$(systemctl show -p MainPID --value '$unit' 2>/dev/null)
            if [ \"\${pid:-0}\" -gt 0 ]; then
                exec tail -n +$((seen + 1)) -f --pid=\"\$pid\" '$log'
            fi
            tail -n +$((seen + 1)) '$log'
            echo BABA_DEPLOY_GONE" </dev/null 2>/dev/null || true)
        [[ -n "$rc" ]] || (( gone )) || sleep 10
    done
    if (( gone )); then
        printf '   %s\n' "${recent[@]}"
        printf '\033[31m✗ %s: the remote half is no longer running and never reported how it ended\033[0m\n' "$name" >&2
        return 1
    fi
    if [[ -z "$rc" ]]; then
        printf '\033[33m⚠ %s: stopped watching after 90 min — the remote half is detached and may still be running (%s on the instance)\033[0m\n' \
            "$name" "$log" >&2
        return 1
    fi
    if [[ "$rc" != "0" ]]; then
        printf '   %s\n' "${recent[@]}"
        printf '\033[31m✗ %s: remote deploy failed (rc=%s)\033[0m\n' "$name" "$rc" >&2
        return 1
    fi
    ok "$name deployed"
    if [[ ",$flags," == *,demo,* ]]; then
        say "refreshing the public demo"
        "$SCRIPT_DIR/demo.sh" || printf '\033[33m⚠ demo refresh FAILED (the deploy above is fine)\033[0m\n' >&2
    fi
}

# `all` puts the first instance in the inventory in front of you and lets the
# rest carry on behind. The inventory is ordered by what it costs to have
# stale: production first, the boxes that exist to prove the variant still
# builds after it. Naming instances explicitly keeps every one of them in the
# foreground — if you asked for that box by name, you want to watch it.
foreground=("${TARGETS[@]}")
background=()
if (( DEPLOY_ALL && ${#TARGETS[@]} > 1 )); then
    foreground=("${TARGETS[0]}")
    background=("${TARGETS[@]:1}")
fi

failed=()
for t in "${foreground[@]}"; do
    deploy_one "$t" || failed+=("$t")
done

if (( ${#background[@]} && ! DRY_RUN )); then
    # Every flag that changed what the foreground did has to travel with it, or
    # the background half quietly deploys under different rules than the half
    # you watched.
    args=()
    (( PULL )) && args+=(--pull)
    (( ALLOW_UNPUSHED )) && args+=(--allow-unpushed)
    log="$REPO_ROOT/.deploy.background.log"
    # Drop the foreground instances' lock fds before forking: the foreground is
    # done with them, and an inherited copy would keep a lock held for the whole
    # background run (see lock_instance). The background re-locks its own
    # instances fresh.
    for _lfd in "${LOCK_FDS[@]}"; do eval "exec ${_lfd}>&-"; done
    setsid nohup "$0" "${args[@]}" "${background[@]}" \
        >"$log" 2>&1 < /dev/null &
    say "${background[*]} continue in the background — $log"
elif (( ${#background[@]} )); then
    echo "   would: then deploy ${background[*]} in the background"
fi

if (( ${#failed[@]} )); then
    die "failed: ${failed[*]}"
fi
ok "done: ${foreground[*]}"
