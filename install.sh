#!/usr/bin/env bash
# Set up worklog-relay on Linux or WSL. Safe to run again: it never overwrites settings.
#
#   ./install.sh [--project NAME] [--bin DIR] [--summary]
#
#   --project NAME   also create projects/NAME.toml from the example
#   --bin DIR        where to link task-report and task-create (default: ~/.local/bin)
#   --summary        install the anthropic package for Claude-written Work Done summaries
set -eu

ROOT=$(cd "$(dirname "$(realpath "$0")")" && pwd)
BIN="$HOME/.local/bin"
PROJECT=""
SUMMARY=""

usage() { sed -n '2,8p' "$0" | sed 's/^# \{0,1\}//'; exit "${1:-0}"; }

while [ $# -gt 0 ]; do
  case $1 in
    --project) PROJECT=${2:?--project needs a name}; shift 2 ;;
    --bin) BIN=${2:?--bin needs a folder}; shift 2 ;;
    --summary) SUMMARY=1; shift ;;
    -h|--help) usage ;;
    *) echo "Unknown option: $1" >&2; usage 2 ;;
  esac
done

if [ -n "$PROJECT" ] && ! printf '%s' "$PROJECT" | grep -Eq '^[A-Za-z0-9_.-]+$'; then
  echo "Project names may contain only letters, digits, '.', '_' and '-'." >&2
  exit 2
fi

step() { printf '  %s\n' "$*"; }

echo "Checking requirements"
command -v git >/dev/null || { echo "Git is required." >&2; exit 1; }
command -v python3 >/dev/null || { echo "Python 3.9 or newer is required (python3)." >&2; exit 1; }
python3 -c 'import sys; sys.exit(sys.version_info < (3, 9))' \
  || { echo "Python 3.9 or newer is required; found $(python3 -V 2>&1)." >&2; exit 1; }
step "$(python3 -V 2>&1), $(git --version)"
if ! python3 -c 'import tomllib' 2>/dev/null && ! python3 -c 'import tomli' 2>/dev/null; then
  step "Installing tomli (needed to read TOML settings on Python < 3.11)"
  python3 -m pip install --user --quiet tomli \
    || { echo "Could not install tomli. Install it yourself, e.g. 'python3 -m pip install tomli' or 'sudo apt install python3-tomli', then rerun." >&2; exit 1; }
fi

if [ -n "$SUMMARY" ]; then
  step "Installing anthropic (Claude summaries)"
  python3 -m pip install --user --quiet anthropic \
    || { echo "Could not install anthropic. Install it yourself (python3 -m pip install anthropic), then rerun." >&2; exit 1; }
fi

echo "Preparing $ROOT"
chmod +x "$ROOT/task-report" "$ROOT/task-create"
mkdir -p "$ROOT/.local" "$ROOT/projects"
chmod 700 "$ROOT/.local"
step ".local/ (credentials and state, private to you)"

copy_example() {
  if [ -e "$ROOT/$2" ]; then
    step "$2 exists, left unchanged"
  else
    cp "$ROOT/$1" "$ROOT/$2"
    step "created $2 from $1"
  fi
}
copy_example defaults.example.toml defaults.toml
[ -n "$PROJECT" ] && copy_example project.example.toml "projects/$PROJECT.toml"

echo "Linking commands into $BIN"
mkdir -p "$BIN"
for cmd in task-report task-create; do
  target="$BIN/$cmd"
  if [ -e "$target" ] && [ ! -L "$target" ]; then
    echo "$target exists and is not a link; remove it or use --bin DIR." >&2
    exit 1
  fi
  ln -sfn "$ROOT/$cmd" "$target"
  step "$cmd -> $ROOT/$cmd"
done

case ":$PATH:" in
  *":$BIN:"*) ;;
  *) echo
     echo "Note: $BIN is not on your PATH. Add this line to ~/.bashrc or ~/.profile:"
     echo "  export PATH=\"$BIN:\$PATH\"" ;;
esac

cat <<EOF

Done. Next steps (details in README.md, "Configuration"):
  1. Edit defaults.toml: jira_site, timezone, reporter, issue types.
  2. Create projects/NAME.toml: ./install.sh --project NAME, then set repo, project key and the rest.
  3. Create .local/jira.json with your Jira email and API token, then: chmod 600 .local/*.json
  4. Optional, Google Chat: save the OAuth client as .local/google.json and run: task-report authorize
  4b. Optional, Claude summaries: ./install.sh --summary, then sign in with: ant auth login (or set ANTHROPIC_API_KEY)
  5. Check the setup offline: bash tests/workflow.sh
EOF
