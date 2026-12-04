#!/usr/bin/env bash
# publish-plugin.sh — build + drift-check + publish the zcode plugin for the
# vesma integration pack into the marketplace repo
# (https://github.com/Korrnals/zcode-plugins.git, plugin tree plugins/vesma/).
#
# Source of truth: integrations/skills/*.md (flat files; YAML frontmatter
# FIRST — pinned invariant, known bug pattern: the frontmatter delimiter
# must be the first line of every built SKILL.md). Each <stem>.md builds to
# skills/<stem>/SKILL.md.
#
# The plugin VERSION lives in TWO places that must always match:
#   1. marketplace.json -> plugins[] entry with name == "vesma" -> "version"
#   2. plugins/vesma/.zcode-plugin/plugin.json -> "version"
#
# Market-owned content is NEVER touched by a sync: the umbrella connector
# skill skills/vesma/ is sourced from the marketplace repo's tools/templates/
# and has no counterpart in this repo — it is reported as "market-owned,
# kept" and is never deleted or overwritten. A repo skill whose frontmatter
# name would collide with a market-only skill dir is refused loudly.
#
# Modes:
#   --check (default)  read-only drift report against an existing clone
#                      (--marketplace-clone <path>; ZCode's live clone is
#                      fine — read-only use). Writes nothing outside a temp
#                      build dir under $HOME. A completed drift report exits 0
#                      (IN SYNC or DRIFT); build/verification failures exit 1.
#   --publish          full sync + version bump + commit + push + push
#                      verification. The marketplace repo is cloned FRESH
#                      into a throwaway dir under $HOME — ZCode's own live
#                      clone is NEVER touched; --marketplace-clone is
#                      refused in this mode.
#
# Identity (GCW CR-032): commits are authored AND committed as
#   Korrnals <Korrnals@users.noreply.github.com>
# No other identity may be invented. The script never prints or stores git
# credentials; a push failure (auth or otherwise) ends the run LOUDLY with
# a pointer to the GWS release channel — the marketplace push belongs to
# the release-role monopoly and is NOT retried in a loop.
#
# Usage:
#   scripts/publish-plugin.sh --check --marketplace-clone <path>
#   scripts/publish-plugin.sh --publish [--minor|--patch] [--vesma-version X.Y.Z]
#   scripts/publish-plugin.sh --help
#
# Exit codes: 0 = success (including a --check that reports DRIFT — the
# summary line is the signal); 1 = failure (fail-loud, no silent skips,
# no `|| true`); 2 = usage error.

set -euo pipefail

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------
REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
SKILLS_SRC="$REPO_ROOT/integrations/skills"
PYPROJECT="$REPO_ROOT/pyproject.toml"

MARKET_REPO_URL="https://github.com/Korrnals/zcode-plugins.git"
MARKET_BRANCH="main"
PLUGIN_TREE="plugins/vesma"
PLUGIN_NAME="vesma"
MARKETPLACE_JSON="marketplace.json"
PLUGIN_JSON="$PLUGIN_TREE/.zcode-plugin/plugin.json"
SKILLS_IN_MARKET="$PLUGIN_TREE/skills"

AUTHOR_NAME="Korrnals"
AUTHOR_EMAIL="Korrnals@users.noreply.github.com"
AUTHOR_ID="$AUTHOR_NAME <$AUTHOR_EMAIL>"

MODE="check"
CLONE_ARG=""
BUMP="patch"
VESMA_VERSION_ARG=""

BUILD_DIR=""
PUBLISH_TMPROOT=""

# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------
die() { printf 'ERROR: %s\n' "$*" >&2; exit 1; }
die_usage() { printf 'ERROR: %s\n' "$*" >&2; exit 2; }

usage() {
  sed -n '2,47p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'
}

log_file_open() {
  LOG_FILE="$HOME/vesma-plugin-$MODE-$(date +%Y%m%d-%H%M%S).log"
  # Logs live under $HOME, never /tmp (terminal-safety canon).
  exec > >(tee "$LOG_FILE") 2>&1
  echo "log: $LOG_FILE"
}

require_deps() {
  local cmd
  for cmd in git rsync python3; do
    command -v "$cmd" >/dev/null 2>&1 || die "required command not found: $cmd"
  done
}

# bump_version <x.y.z> <minor|patch> -> prints the bumped version (pure bash)
bump_version() {
  local ver="$1" mode="$2" ma mi pa
  [[ "$ver" =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]] || die "not a x.y.z version: '$ver'"
  IFS='.' read -r ma mi pa <<< "$ver"
  case "$mode" in
    minor) printf '%s.%s.0' "$ma" "$((10#$mi + 1))" ;;
    patch) printf '%s.%s.%s' "$ma" "$mi" "$((10#$pa + 1))" ;;
    *) die_usage "internal: bad bump mode '$mode'" ;;
  esac
}

# vesma_source_version -> the vesma version stamped into the commit message;
# explicit --vesma-version wins, otherwise derived from pyproject.toml.
vesma_source_version() {
  local v="$VESMA_VERSION_ARG"
  if [[ -z "$v" ]]; then
    [[ -f "$PYPROJECT" ]] || die "pyproject.toml not found at $PYPROJECT"
    v="$(sed -n 's/^version = "\(.*\)"$/\1/p' "$PYPROJECT" | head -1)"
    [[ -n "$v" ]] || die "cannot derive vesma version from $PYPROJECT"
  fi
  [[ "$v" =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]] || die "not a x.y.z vesma version: '$v'"
  printf '%s' "$v"
}

# ---------------------------------------------------------------------------
# Build: integrations/skills/*.md -> $BUILD_DIR/skills/<stem>/SKILL.md
# Fills globals: STEMS[] (ordered), FM_NAME[stem], and aborts on violations.
# ---------------------------------------------------------------------------
build_skills() {
  BUILD_DIR="$(mktemp -d "$HOME/.vesma-plugin-build.XXXXXX")"
  # Both temp roots die together; unset vars expand empty under set -u.
  trap 'rm -rf "${BUILD_DIR:-}" "${PUBLISH_TMPROOT:-}"' EXIT

  shopt -s nullglob
  local files=("$SKILLS_SRC"/*.md)
  shopt -u nullglob
  (( ${#files[@]} > 0 )) || die "no skills found in $SKILLS_SRC"

  local f stem first fm
  declare -gA FM_NAME=()
  STEMS=()
  for f in "${files[@]}"; do
    stem="$(basename "$f" .md)"
    # UMBRELLA-SHADOW GUARD: the market-owned umbrella connector skill
    # skills/vesma/ has NO repo counterpart — a repo file whose stem equals
    # the plugin name would pass the frontmatter collision gate and
    # silently overwrite it on sync.
    [[ "$stem" != "$PLUGIN_NAME" ]] || \
      die "repo skill '${stem}.md' would shadow the market-owned umbrella skill 'skills/${PLUGIN_NAME}/' — rename it"
    mkdir -p "$BUILD_DIR/skills/$stem"
    cp "$f" "$BUILD_DIR/skills/$stem/SKILL.md"

    # PINNED INVARIANT: the YAML frontmatter delimiter must be the first
    # line — exactly "---". (Known bug pattern: integration stamps inserted
    # BEFORE the frontmatter break zcode skill parsing.)
    IFS= read -r first < "$BUILD_DIR/skills/$stem/SKILL.md" || \
      die "empty built skill file: $stem"
    [[ "$first" == "---" ]] || \
      die "frontmatter invariant violated: $stem/SKILL.md does not start with '---' (first line: '$first')"

    fm="$(awk 'NR==1{next} /^---$/{exit} /^name:/{sub(/^name:[[:space:]]*/,""); print; exit}' \
      "$BUILD_DIR/skills/$stem/SKILL.md")"
    [[ -n "$fm" ]] || die "frontmatter of $stem.md has no 'name:' field"
    [[ -z "${FM_NAME[$fm]+x}" ]] || \
      die "duplicate frontmatter name '$fm' (in $stem.md and ${FM_NAME[$fm]}.md)"
    FM_NAME[$fm]="$stem"
    STEMS+=("$stem")
  done
  echo "build: ${#STEMS[@]} skills assembled; frontmatter invariant OK (${#STEMS[@]}/${#STEMS[@]} start with '---')"
}

# ---------------------------------------------------------------------------
# Marketplace state readers/writers (python3 for JSON safety; canonical form
# is json.dumps(indent=2, ensure_ascii=False) + trailing newline — the gate
# refuses a whole-file rewrite if the original deviates from it, so a version
# bump can never reformat unrelated content).
# ---------------------------------------------------------------------------
market_plugin_version() { # $1 = clone root -> prints marketplace version
  python3 -I - "$1/$MARKETPLACE_JSON" "$PLUGIN_NAME" <<'PY'
import json, sys
path, name = sys.argv[1], sys.argv[2]
d = json.load(open(path, encoding="utf-8"))
for p in d.get("plugins", []):
    if p.get("name") == name:
        v = p.get("version")
        if not v:
            sys.exit(f"ERROR: '{name}' entry in {path} has no version field")
        print(v)
        sys.exit(0)
sys.exit(f"ERROR: no '{name}' entry in {path}")
PY
}

plugin_json_version() { # $1 = clone root -> prints plugin.json version
  python3 -I - "$1/$PLUGIN_JSON" <<'PY'
import json, sys
d = json.load(open(sys.argv[1], encoding="utf-8"))
v = d.get("version")
if not v:
    sys.exit(f"ERROR: {sys.argv[1]} has no version field")
print(v)
PY
}

set_plugin_versions() { # $1 = clone root, $2 = new version (writes BOTH files)
  python3 -I - "$1" "$MARKETPLACE_JSON" "$PLUGIN_JSON" "$PLUGIN_NAME" "$2" <<'PY'
import json, sys
root, mj, pj, name, ver = sys.argv[1:6]

def canon(d):
    return json.dumps(d, indent=2, ensure_ascii=False) + "\n"

def rewrite(path, mutate):
    raw = open(path, encoding="utf-8").read()
    d = json.loads(raw)
    if canon(d) != raw:
        sys.exit(f"ERROR: {path} deviates from canonical json.dumps(indent=2) "
                 f"formatting; refusing a whole-file rewrite")
    mutate(d)
    open(path, "w", encoding="utf-8").write(canon(d))

mp = f"{root}/{mj}"
def fix_market(d):
    for p in d.get("plugins", []):
        if p.get("name") == name:
            p["version"] = ver
            return
    sys.exit(f"ERROR: no '{name}' entry in {mp}")
rewrite(mp, fix_market)
rewrite(f"{root}/{pj}", lambda d: d.__setitem__("version", ver))
print(f"versions: both locations set to {ver}")
PY
}

# ---------------------------------------------------------------------------
# Drift computation against a clone. Fills globals:
#   S_STATUS[stem]=identical|differs|missing, SYNC_STEMS[] (changed set),
#   MARKET_OWNED[] (market dirs with no repo counterpart)
# ---------------------------------------------------------------------------
compute_drift() { # $1 = clone root
  local root="$1" stem d
  declare -gA S_STATUS=()
  declare -gA IS_STEM=()
  SYNC_STEMS=()
  MARKET_OWNED=()
  for stem in "${STEMS[@]}"; do IS_STEM[$stem]=1; done

  for stem in "${STEMS[@]}"; do
    if [[ ! -f "$root/$SKILLS_IN_MARKET/$stem/SKILL.md" ]]; then
      S_STATUS[$stem]=missing
      SYNC_STEMS+=("$stem")
    elif cmp -s "$BUILD_DIR/skills/$stem/SKILL.md" "$root/$SKILLS_IN_MARKET/$stem/SKILL.md"; then
      S_STATUS[$stem]=identical
    else
      S_STATUS[$stem]=differs
      SYNC_STEMS+=("$stem")
    fi
  done

  shopt -s nullglob
  for d in "$root/$SKILLS_IN_MARKET"/*/; do
    stem="$(basename "$d")"
    [[ -n "${IS_STEM[$stem]+x}" ]] || MARKET_OWNED+=("$stem")
  done
  shopt -u nullglob

  # Collision gate: a repo skill must never overwrite a market-only skill
  # dir under a different frontmatter name.
  local fm
  for stem in "${STEMS[@]}"; do
    fm="${FM_NAME[$stem]}"
    if [[ "$fm" != "$stem" && -d "$root/$SKILLS_IN_MARKET/$fm" && -z "${IS_STEM[$fm]+x}" ]]; then
      die "repo skill $stem.md (frontmatter name '$fm') would overwrite market-only skill dir '$fm' with a different name — refusing"
    fi
  done
}

drift_counts() { # sets DIFFS, MISSES, IDENTICALS
  DIFFS=0; MISSES=0; IDENTICALS=0
  local stem
  for stem in "${STEMS[@]}"; do
    case "${S_STATUS[$stem]}" in
      differs) DIFFS=$((DIFFS + 1)) ;;
      missing) MISSES=$((MISSES + 1)) ;;
      identical) IDENTICALS=$((IDENTICALS + 1)) ;;
    esac
  done
}

print_drift_report() { # $1 = clone root
  local root="$1" stem
  echo "market-owned, kept: ${MARKET_OWNED[*]:-<none>}"
  echo "per-skill drift:"
  for stem in "${STEMS[@]}"; do
    printf '  %-28s %s\n' "$stem" "${S_STATUS[$stem]}"
  done
  drift_counts
  local mv pv equal
  mv="$(market_plugin_version "$root")"
  pv="$(plugin_json_version "$root")"
  if [[ "$mv" == "$pv" ]]; then equal="consistent"; else equal="MISMATCH"; fi
  echo "versions: marketplace.json=$mv plugin.json=$pv ($equal)"
}

print_summary_line() { # $1 = clone root
  local mv pv
  mv="$(market_plugin_version "$1")"
  pv="$(plugin_json_version "$1")"
  drift_counts
  if (( DIFFS == 0 && MISSES == 0 )) && [[ "$mv" == "$pv" ]]; then
    echo "RESULT: IN SYNC — ${#STEMS[@]}/${#STEMS[@]} skills identical, version $mv consistent in both locations."
  else
    if [[ "$mv" != "$pv" ]]; then
      echo "RESULT: DRIFT: $((DIFFS + MISSES)) skills, version $mv≠$pv"
    else
      echo "RESULT: DRIFT: $((DIFFS + MISSES)) skills (versions consistent: $mv)"
    fi
  fi
}

validate_clone() { # $1 = clone root
  local root="$1"
  [[ -d "$root" ]] || die "marketplace clone not found: $root"
  [[ -f "$root/$MARKETPLACE_JSON" ]] || die "not a zcode-plugins clone (no $MARKETPLACE_JSON): $root"
  [[ -f "$root/$PLUGIN_JSON" ]] || die "not a zcode-plugins clone (no $PLUGIN_JSON): $root"
  [[ -d "$root/$SKILLS_IN_MARKET" ]] || die "not a zcode-plugins clone (no $SKILLS_IN_MARKET/): $root"
}

# ---------------------------------------------------------------------------
# Modes
# ---------------------------------------------------------------------------
run_check() {
  [[ -n "$CLONE_ARG" ]] || die_usage "--check requires --marketplace-clone <path> (read-only use; ZCode's live clone is fine)"
  validate_clone "$CLONE_ARG"

  echo "== zcode plugin drift check (read-only) =="
  if head_sha="$(git -C "$CLONE_ARG" rev-parse HEAD 2>/dev/null)"; then
    echo "clone: $CLONE_ARG (HEAD ${head_sha:0:12})"
  else
    echo "clone: $CLONE_ARG (HEAD unknown — not a git worktree; WARNING, expected a marketplace git clone)"
  fi
  compute_drift "$CLONE_ARG"
  print_drift_report "$CLONE_ARG"
  print_summary_line "$CLONE_ARG"
}

run_publish() {
  [[ -z "$CLONE_ARG" ]] || die_usage "--marketplace-clone is only valid with --check; --publish ALWAYS clones the marketplace repo fresh (ZCode's live clone is never touched)"

  # DIRTY-TREE GUARD (TL gate): publish builds from the CURRENT worktree
  # state, so uncommitted changes under the skills source would publish
  # bytes that exist on no branch — stamped with a version commit. Refuse
  # unless the skills source is clean in a real git checkout. (--check
  # deliberately has NO such gate: read-only checks on arbitrary trees are
  # legitimate.)
  git -C "$REPO_ROOT" rev-parse --git-dir >/dev/null 2>&1 || \
    die "publish requires a git checkout of the vesma repo ($REPO_ROOT is not a git worktree)"
  if [[ -n "$(git -C "$REPO_ROOT" status --porcelain -- "$SKILLS_SRC" "$PYPROJECT")" ]]; then
    die "uncommitted changes under $SKILLS_SRC or in pyproject.toml — publish from a clean, merged checkout (the published bytes must exist on main; the commit message is stamped from pyproject.toml)"
  fi

  # Publish provenance: the exact vesma HEAD this build came from (echoed in
  # the summary), and a NON-fatal warning when publishing off main (release
  # canon says merged main; a feature-branch publish is possible but must be
  # a conscious choice).
  local vesma_head vesma_branch
  vesma_head="$(git -C "$REPO_ROOT" rev-parse HEAD)"
  vesma_branch="$(git -C "$REPO_ROOT" rev-parse --abbrev-ref HEAD)"
  if [[ "$vesma_branch" != "main" ]]; then
    echo "WARNING: publishing from branch '$vesma_branch' (not main) — release canon says merged main; continuing"
  fi

  # Fresh clone under $HOME — never /tmp, never ZCode's live clone.
  PUBLISH_TMPROOT="$(mktemp -d "$HOME/.vesma-plugin-publish.XXXXXX")"
  local clone="$PUBLISH_TMPROOT/zcode-plugins"
  echo "cloning marketplace repo (fresh) into $clone"
  if ! GIT_TERMINAL_PROMPT=0 git clone "$MARKET_REPO_URL" "$clone"; then
    die "git clone of $MARKET_REPO_URL failed — publishing requires access to the marketplace repo; hand this run to the GWS (Git Workflow Specialist) release channel"
  fi
  validate_clone "$clone"
  [[ "$(git -C "$clone" rev-parse --abbrev-ref HEAD)" == "$MARKET_BRANCH" ]] || \
    die "cloned default branch is not '$MARKET_BRANCH' — refusing to publish"
  [[ "$clone" == "$PUBLISH_TMPROOT/"* ]] || die "internal: clone escaped the throwaway root"

  compute_drift "$clone"
  local stem

  # Version bump: next version is ALWAYS computed from the marketplace's
  # current value; the two locations must agree BEFORE the bump.
  local old_ver new_ver src_ver pv
  old_ver="$(market_plugin_version "$clone")"
  pv="$(plugin_json_version "$clone")"
  [[ "$old_ver" == "$pv" ]] || \
    die "version locations already disagree (marketplace.json=$old_ver ≠ plugin.json=$pv); refusing to bump an inconsistent state — fix the marketplace repo manually first"
  new_ver="$(bump_version "$old_ver" "$BUMP")"
  src_ver="$(vesma_source_version)"

  # Sync: copy ONLY the changed repo skills; market-owned dirs survive
  # (--delete is scoped to the per-stem mirror, never the whole tree).
  local added=() changed=()
  for stem in "${SYNC_STEMS[@]}"; do
    mkdir -p "$clone/$SKILLS_IN_MARKET/$stem"
    rsync -a --delete "$BUILD_DIR/skills/$stem/" "$clone/$SKILLS_IN_MARKET/$stem/"
    if [[ "${S_STATUS[$stem]}" == "missing" ]]; then added+=("$stem"); else changed+=("$stem"); fi
    echo "synced (${S_STATUS[$stem]}): $stem"
  done
  echo "market-owned, kept: ${MARKET_OWNED[*]:-<none>}"

  set_plugin_versions "$clone" "$new_ver"

  # Stage ONLY the touched paths.
  local -A expect=()
  expect["$MARKETPLACE_JSON"]=1
  expect["$PLUGIN_JSON"]=1
  for stem in "${SYNC_STEMS[@]}"; do expect["$SKILLS_IN_MARKET/$stem/SKILL.md"]=1; done
  local add_args=()
  add_args=("$MARKETPLACE_JSON" "$PLUGIN_JSON")
  for stem in "${SYNC_STEMS[@]}"; do add_args+=("$SKILLS_IN_MARKET/$stem"); done
  git -C "$clone" add -- "${add_args[@]}"

  # Fail-loud gate: the worktree may contain EXACTLY the expected changes.
  local line path
  local -A seen=()
  while IFS= read -r line; do
    [[ -n "$line" ]] || continue
    path="${line:3}"
    [[ -n "${expect[$path]+x}" ]] || die "unexpected path changed during publish: $path"
    seen[$path]=1
  done < <(git -C "$clone" status --porcelain=v1)
  for path in "${!expect[@]}"; do
    [[ -n "${seen[$path]+x}" ]] || die "expected change did not land: $path"
  done

  # Commit: conventional subject + added/changed bullets; identity forced to
  # Korrnals (CR-032) for BOTH author and committer.
  local body=""
  if (( ${#added[@]} > 0 )); then body+="- added: ${added[*]}"$'\n'; fi
  if (( ${#changed[@]} > 0 )); then body+="- changed: ${changed[*]}"$'\n'; fi
  [[ -n "$body" ]] || body="- skills: no content changes (version bump only)"$'\n'
  git -C "$clone" \
    -c user.name="$AUTHOR_NAME" -c user.email="$AUTHOR_EMAIL" \
    -c core.hooksPath=/dev/null \
    commit --author="$AUTHOR_ID" \
    -m "chore(vesma): release plugin $new_ver — skills sync from vesma $src_ver" \
    -m "$body" >/dev/null

  # Identity assertion — an ambient git config must not leak in.
  local ident
  ident="$(git -C "$clone" log -1 --format='%an|%ae|%cn|%ce')"
  [[ "$ident" == "$AUTHOR_NAME|$AUTHOR_EMAIL|$AUTHOR_NAME|$AUTHOR_EMAIL" ]] || \
    die "commit identity assertion failed: got '$ident', expected '$AUTHOR_ID' for author and committer"

  # Push: ONE attempt, no retry loop. Credentials are never printed/stored;
  # GIT_TERMINAL_PROMPT=0 forbids interactive credential prompts.
  if ! GIT_TERMINAL_PROMPT=0 git -C "$clone" push origin "$MARKET_BRANCH"; then
    # The EXIT trap would delete the fresh clone WITH the prepared commit —
    # preserve it first so the GWS release channel can hand it over.
    # mktemp -d + a fixed child name is unique BY CONSTRUCTION: a date-based
    # name collides within one second, and mv into the existing dir would
    # NEST the throwaway root inside the previous preserved dir (wrong path
    # in the failure message).
    local preserved_root kept_root
    preserved_root="$(mktemp -d "$HOME/vesma-plugin-failed.XXXXXXXX")" || {
      kept_root="$PUBLISH_TMPROOT"
      PUBLISH_TMPROOT="" # the trap must delete NOTHING
      die "git push failed AND creating the preservation dir failed — the prepared commit is KEPT (not auto-deleted) at the throwaway root $kept_root; hand it to the GWS (Git Workflow Specialist) release channel, then remove that directory manually. This script stores no credentials."
    }
    if mv "$PUBLISH_TMPROOT" "$preserved_root/clone"; then
      PUBLISH_TMPROOT="" # the trap must delete NOTHING
      die "git push failed. If this is an authentication failure: publishing the marketplace repo belongs to the GWS (Git Workflow Specialist) release channel — the prepared commit is PRESERVED at $preserved_root/clone (clone with commit; hand it over there), do NOT retry ad hoc. This script stores no credentials."
    fi
    kept_root="$PUBLISH_TMPROOT"
    PUBLISH_TMPROOT="" # the trap must delete NOTHING
    if ! rmdir "$preserved_root" 2>/dev/null; then
      echo "WARNING: leftover empty preservation dir: $preserved_root (remove manually)"
    fi
    die "git push failed AND preserving the prepared clone failed — it is KEPT (not auto-deleted) at the throwaway root $kept_root; hand it to the GWS (Git Workflow Specialist) release channel, then remove that directory manually. This script stores no credentials."
  fi

  # VERIFY the push landed: origin/main sha must equal local HEAD sha.
  local remote_sha local_sha
  remote_sha="$(GIT_TERMINAL_PROMPT=0 git -C "$clone" ls-remote origin "refs/heads/$MARKET_BRANCH" | awk '{print $1}')"
  local_sha="$(git -C "$clone" rev-parse HEAD)"
  [[ -n "$remote_sha" && "$remote_sha" == "$local_sha" ]] || \
    die "push verification FAILED: origin/$MARKET_BRANCH=$remote_sha but local HEAD=$local_sha — RELEASE INCOMPLETE, investigate before any retry"

  drift_counts
  echo "== publish summary =="
  echo "version: $old_ver → $new_ver (both locations)"
  echo "skills synced: ${#SYNC_STEMS[@]} (added: ${added[*]:-none}; changed: ${changed[*]:-none}; unchanged: $IDENTICALS)"
  echo "market-owned, kept: ${MARKET_OWNED[*]:-<none>}"
  echo "commit: $(git -C "$clone" rev-parse HEAD) ($AUTHOR_ID)"
  echo "vesma HEAD: $vesma_head"
  echo "push: verified — origin/$MARKET_BRANCH == local HEAD"
  echo "note: ZCode clients pick up the new plugin version on their next marketplace refresh."
}

# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------
main() {
  while [[ $# -gt 0 ]]; do
    case "$1" in
      --check) MODE="check" ;;
      --publish) MODE="publish" ;;
      --marketplace-clone)
        [[ $# -ge 2 ]] || die_usage "--marketplace-clone requires a path"
        CLONE_ARG="$2"; shift ;;
      --minor|--patch)
        if [[ -n "${BUMP_SET:-}" && "$BUMP" != "${1#--}" ]]; then
          die_usage "--minor and --patch are mutually exclusive"
        fi
        BUMP="${1#--}"; BUMP_SET=1 ;;
      --vesma-version)
        [[ $# -ge 2 ]] || die_usage "--vesma-version requires a x.y.z value"
        # Format is validated AT PARSE TIME: a bad user-supplied value is a
        # usage error (exit 2), not a late runtime failure. (vesma_source_
        # version keeps its own check as defense-in-depth — that path also
        # covers the pyproject-derived value, which is not user input.)
        [[ "$2" =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]] || \
          die_usage "--vesma-version expects a x.y.z version (e.g. 6.16.0), got: '$2'"
        VESMA_VERSION_ARG="$2"; shift ;;
      --help|-h) usage; exit 0 ;;
      *) usage >&2; die_usage "unknown argument: $1" ;;
    esac
    shift
  done
  [[ "$BUMP" == "minor" || "$BUMP" == "patch" ]] || die "internal: bad bump default"

  require_deps
  [[ -d "$SKILLS_SRC" ]] || die "skills source dir not found: $SKILLS_SRC"
  # The log captures all git stderr — keep it private (0600 via tee + umask).
  umask 077
  log_file_open

  echo "== publish-plugin: mode=$MODE bump=$BUMP =="
  build_skills

  if [[ "$MODE" == "check" ]]; then
    run_check
  else
    run_publish
  fi
}

main "$@"
